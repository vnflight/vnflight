"""vnflight library -- reusable functions for game discovery, launch, and management.

This module contains non-CLI-specific functionality: configuration loading,
game discovery, process management, and the persistent client state class.
It has no dependency on .format (a higher layer).  The shared game-id
matching helpers live in .client (a lower layer in the build order); where
BridgeClient itself is needed it is imported locally inside the function
body to keep module import time down.
"""

from __future__ import annotations

from .process_ownership import pid_state
from .jsonl_store import JsonlStore

import contextlib
import hashlib
import itertools
import json
import math
import os
import platform
import re
import secrets
import shlex
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Single shared definitions — duplicating these here would fork behavior in
# the single-file build, where the later copy silently shadows the earlier
# one (build_vnflight.py now fails on duplicate top-level names).
from .log_retention import note_owned_log, prune_owned_logs
from .client import (
    normalize_bridge_url,
    bridge_urlopen,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_BRIDGE_URL = "http://127.0.0.1:8385"
STATE_FILENAME = ".vnflight_state.json"
CONFIG_FILENAME = "vnflight.json"
# Why a default profile's auto-advance keys were not applied at launch;
# shared by CLI and MCP launch ("(kept the launch's auto-advance)").
LAUNCH_AUTO_ADVANCE_REASON = "the launch's auto-advance"
# How long launch_game waits for a freshly spawned bridge to answer. The
# 1.6 MB single-file artifact imports in 4-5 s idle and slower under load;
# the MCP launch handler reserves this plus its setup phase out of the
# transport budget so a slow start is never killed before its receipt.
BRIDGE_READINESS_TIMEOUT_S = 25.0
# Launch-file handshake: written into the game's game/ directory at launch
# so launcher-mediated games (steam://, goggalaxy://) — which do NOT inherit
# the vnflight launcher's environment — still learn the bridge URL, slot
# token, and save slot for THIS launch.  The shim reads it at init.
LAUNCH_FILE_NAME = "vnflight_launch.json"
LAUNCH_RECEIPT_PREFIX = "vnflight_registration_"
# Claim protocol (see ``_write_launch_file``).  A game needs several seconds
# to boot far enough to read the launch file; two launches of the SAME game
# started close together would otherwise both read whichever file won the
# race.  The shim stamps ``claimed_by`` once it has adopted a file, and the
# writer waits for that stamp before overwriting.
LAUNCH_CLAIM_WAIT = 45.0  # seconds to wait for the previous launch's claim
LAUNCH_CLAIM_POLL = 0.5  # seconds between re-reads while waiting
LAUNCH_CLAIM_FRESH_HORIZON = 900.0  # matches the shim's default handoff TTL
# Writer-vs-writer serialization (see ``_write_launch_file``).  The claim
# protocol above serializes a writer against a BOOTING GAME; these serialize
# two WRITERS — two threads of a threaded launcher, or two processes.
LAUNCH_LOCK_SUFFIX = ".lock"  # sits next to the launch file
LAUNCH_LOCK_POLL = 0.1  # seconds between non-blocking OS-lock retries
# A contender may have arrived behind a writer doing the full claim wait.
# Keep acquisition bounded so an unexpected filesystem-lock failure cannot
# wedge launches forever; timeout degrades to the existing explicit warning.
LAUNCH_LOCK_ACQUIRE_WAIT = LAUNCH_CLAIM_WAIT + 20.0

IS_WINDOWS = platform.system() == "Windows"

if IS_WINDOWS:
    try:
        import winreg
    except ImportError:
        winreg = None
else:
    winreg = None



def _coerce_expected_setting_value(key: str, requested: Any, declared=None) -> Any:
    """Use the setting domain, never the possibly mod-edited previous value."""
    import math
    from .setting_types import SETTING_TYPES
    kind = SETTING_TYPES.get(key, declared)
    if kind == "bool":
        if isinstance(requested, bool):
            return requested
        word = str(requested).strip().lower()
        if word not in {"true", "1", "yes", "false", "0", "no"}:
            raise ValueError("Expected a boolean")
        return word in {"true", "1", "yes"}
    if kind in {"int", "float"}:
        number = float(requested)
        if isinstance(requested, bool) or not math.isfinite(number):
            raise ValueError("Expected a finite number")
        if kind == "int" and number != int(number):
            raise ValueError("Expected a whole number")
        return int(number) if kind == "int" else number
    if kind == "enum" and key in SETTING_TYPES and isinstance(requested, str):
        return requested.lower()
    if kind in {"size", "names"} and isinstance(requested, (tuple, list)):
        return list(requested)
    return requested


def _validated_setting_application_receipt(
    applied: Any,
    expected_changes: Dict[str, Any],
) -> Tuple[Optional[List[dict]], Optional[str]]:
    """Validate a successful batch-set receipt before describing its result.

    The shim returns one complete row per submitted key. Missing, duplicate,
    partial, or malformed rows cannot prove that a profile was already in
    effect, even when the surrounding command result says ``success``.
    """
    expected_keys = set(expected_changes)
    if not isinstance(applied, list):
        return None, "the applied receipt is not a list"
    if len(applied) != len(expected_keys):
        return None, (
            "the applied receipt has {} row(s), expected {}".format(
                len(applied), len(expected_keys))
        )
    seen = set()
    for entry in applied:
        if not isinstance(entry, dict):
            return None, "the applied receipt contains a non-object row"
        if not {"key", "old_value", "value"} <= set(entry):
            return None, "the applied receipt contains an incomplete row"
        key = entry.get("key")
        if key not in expected_keys:
            return None, "the applied receipt contains an unexpected key"
        if key in seen:
            return None, "the applied receipt contains a duplicate key"
        try:
            expected_value = _coerce_expected_setting_value(
                key, expected_changes[key], entry.get("setting_type"))
        except (TypeError, ValueError):
            return None, "the submitted value cannot match the live setting type"
        if (entry.get("value") != expected_value
                or isinstance(entry.get("value"), bool) != isinstance(expected_value, bool)):
            return None, "the applied receipt contains an unexpected value"
        seen.add(key)
    if seen != expected_keys:
        return None, "the applied receipt omits a submitted key"
    return applied, None


# ---------------------------------------------------------------------------
# HTTP helper (for admin endpoints not covered by BridgeClient)
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    data: Optional[dict] = None,
    timeout: float = 5.0,
) -> Tuple[int, Any]:
    """
    Perform an HTTP request.  Returns (status_code, parsed_json_or_None).
    """
    headers = {"Content-Type": "application/json"}
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with bridge_urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw}
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8")
            return exc.code, json.loads(err_body)
        except Exception:
            return exc.code, {"error": str(exc)}
    except urllib.error.URLError as exc:
        return 0, {"error": f"Connection failed: {exc.reason}"}
    except Exception as exc:
        return 0, {"error": str(exc)}


def _slot_free_detail(data: Any) -> str:
    if isinstance(data, dict):
        detail = data.get("message") or data.get("error") or data.get("_raw")
        if detail:
            return str(detail)
    return "slot free request failed"


def _slot_free_already_gone(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    code = str(
        data.get("error_code")
        or data.get("code")
        or data.get("reason")
        or ""
    ).lower()
    if code in {"slot_not_found", "no_slot_to_free", "already_freed"}:
        return True
    text = str(data.get("message") or data.get("error") or data.get("_raw") or "")
    lowered = text.lower()
    return "no slot" in lowered and "to free" in lowered


def _expected_shim_game_id(game: Optional[dict], fallback_game_id: str) -> str:
    """The configured identity is passed to the shim by the launch handoff."""
    return str((game or {}).get("id") or fallback_game_id).lower()


def user_data_dir() -> Path:
    """Per-user vnflight data directory (state, fallback logs).

    Runtime state must not live inside the package directory: for pip
    installs that is site-packages, which may be read-only and is wiped
    on reinstall.  Override with VNFLIGHT_DATA_DIR.
    """
    env = os.environ.get("VNFLIGHT_DATA_DIR")
    if env:
        return Path(env)
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA")
        base_path = Path(base) if base else Path.home() / "AppData" / "Local"
        return base_path / "vnflight"
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "vnflight"
    base = os.environ.get("XDG_DATA_HOME")
    base_path = Path(base) if base else Path.home() / ".local" / "share"
    return base_path / "vnflight"


def _package_dir() -> Path:
    """Directory of this module — the legacy runtime-state location."""
    return Path(__file__).resolve().parent


def _single_file_artifact() -> Optional[Path]:
    """Path of the generated vnflight CLI entry point, or None (package).

    In the package checkout this code runs as ``vnflight.lib``; in the
    imported runtime every module body shares the runtime's globals. The
    small launcher records its own path before importing that runtime.
    Deployment-aware subprocess spawns (CLI re-invocation, owned bridge)
    must use this file directly: there is no importable ``vnflight``
    package to ``-m`` into in a flat single-file deployment.
    """
    if __package__:
        return None
    try:
        candidate = Path(globals().get("_VNFLIGHT_ENTRY_POINT", __file__)).resolve()
    except (OSError, ValueError):
        return None
    if candidate.is_file():
        return candidate
    return None


def cli_command_hint() -> str:
    """How to invoke the CLI from a shell, the way the docs spell it.

    Flat release folder: ``python vnflight.py``.  Clone: the artifact lives
    in dist/, so ``python dist/vnflight.py`` from the repo root.  When the
    running script is the artifact itself, say its path relative to the
    current directory. A package that installs its own launcher names it in
    VNFLIGHT_COMMAND; hints then use that text as given.
    """
    command = os.environ.get("VNFLIGHT_COMMAND", "").strip()
    if command:
        return command
    artifact = _single_file_artifact()
    if artifact is not None:
        try:
            path = artifact.relative_to(Path.cwd().resolve()).as_posix()
        except ValueError:
            # Forward slashes: Git Bash strips unquoted backslashes, and Python
            # on Windows accepts C:/... paths.
            path = artifact.as_posix()
        # Quoted so a hint under a path with spaces or shell metacharacters
        # still works when copied. PowerShell expands $ and ` inside
        # double quotes, so such paths get its literal single quotes (also
        # literal in POSIX shells; cmd, rarely used by agents, cannot take them).
        if os.name != "nt":
            return "python " + shlex.quote(path)
        if re.search(r"[$`]", path) and "'" not in path:
            return "python '" + path + "'"
        return "python " + (f'"{path}"' if re.search(r"[\s&|<>^()%!,;=`'$@{}]", path) else path)
    root = _find_project_root()
    if (root / "dist" / "vnflight.py").exists():
        return "python dist/vnflight.py"
    return "python vnflight.py"


def default_state_dir() -> str:
    """Directory for the persistent CLI state file.

    Prefers the per-user data dir; falls back to the historical
    package-adjacent location only if the data dir cannot be created.
    """
    data_dir = user_data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return str(_package_dir())
    return str(data_dir)


class ContinuationInvalidated(RuntimeError):
    """A stop fenced this checkpoint while the command ran; not a storage fault."""


class ClientState:
    """Persists cursor and session info across CLI invocations."""

    _DISPLAY_CACHE_LIMIT = 128
    _DISPLAY_CACHE_FIELDS = frozenset({
        "presented_decision", "actionable_snapshot", "last_choices",
        "rendered_epoch", "last_request_id",
    })

    def __init__(
        self,
        state_dir: str,
        disabled: bool = False,
    ):
        self.disabled = disabled
        self.path = os.path.join(state_dir, STATE_FILENAME)
        self.data: dict = {}
        self._pending_mutations: List[Tuple[str, Tuple[str, ...], Any]] = []
        self._invocation_key: Optional[str] = None
        self._invocation_epoch = 0
        if not disabled:
            self._load()

    def _record_mutation(
        self, operation: str, path: Tuple[str, ...], value: Any = None,
    ) -> None:
        self._pending_mutations.append((operation, path, value))

    @contextlib.contextmanager
    def invocation(self, bridge_url: str, *, slot: Optional[str] = None,
                   timeout: float = 5.0):
        """Own one resolved slot, or the bridge for a global operation.

        Every opener holds the persistent admission gate. Failed slot-lock
        attempts close their descriptors before releasing it. This lets us
        remove idle slot locks under the same gate without stranding waiters
        on an old inode. A global operation also waits for all live slots.
        """
        if self.disabled:
            yield
            return
        bridge_url = normalize_bridge_url(bridge_url)
        key = hashlib.sha256(bridge_url.encode("utf-8")).hexdigest()[:24]
        directory = Path(self.path).absolute().parent
        directory.mkdir(parents=True, exist_ok=True)
        gate = directory.resolve() / ("cli-" + key + ".lock")
        prefix = "cli-" + key + "-slot-"
        scope = bridge_url + ("/" + slot.strip("/") if slot else "")
        slot_path = gate.with_name(prefix + hashlib.sha256(scope.encode()).hexdigest() + ".lock")
        deadline = time.monotonic() + max(0, timeout)
        held: List[Tuple[int, Path]] = []

        def plain_file(info):
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and not getattr(info, 'st_file_attributes', 0) & 0x400)

        def attempt(path: Path, *, create=True) -> Optional[int]:
            try:
                before = path.lstat()
            except FileNotFoundError:
                before = None
            if before is not None and not plain_file(before):
                raise OSError("CLI lock is not a private regular file: " + str(path))
            fd = os.open(str(path), os.O_RDWR | (os.O_CREAT if create else 0)
                         | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                opened, current = os.fstat(fd), path.lstat()
                if (not plain_file(opened) or not plain_file(current)
                        or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
                    raise OSError("CLI lock changed while opening: " + str(path))
                if _try_launch_file_lock(fd):
                    # Windows can lock byte zero of an empty file. Write the
                    # marker only after acquisition, never through a live lock.
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    return fd
            except BaseException:
                os.close(fd)
                raise
            os.close(fd)
            return None

        def release_slot(fd, path):
            """Caller holds admission; close before unlinking on Windows."""
            info = None
            try:
                info = os.fstat(fd)
                os.lseek(fd, 0, os.SEEK_SET)
                if not plain_file(info) or os.read(fd, 2) != b'\0':
                    info = None
            except OSError:
                info = None
            finally:
                _release_launch_lockfile(fd, path)
            if info is not None:
                try:
                    current = path.lstat()
                    if (plain_file(current) and current.st_size == 1
                            and (current.st_dev, current.st_ino, current.st_mtime_ns)
                            == (info.st_dev, info.st_ino, info.st_mtime_ns)):
                        path.unlink()
                except OSError:
                    pass  # Another admission can reap a temporarily locked file.

        def slot_paths():
            # Recognize our full keys and the two older formats, not arbitrary
            # similarly named files. Never walk a directory or reparse point.
            return sorted(path for path in gate.parent.glob(prefix + '*.lock')
                          if re.fullmatch(r'(?:[0-9a-f]{2}|[0-9a-f]{24}|[0-9a-f]{64})',
                                          path.name[len(prefix):-5]))

        def reap_idle(paths):
            ready = True
            for path in paths:
                try:
                    fd = attempt(path, create=False)
                except OSError:
                    continue  # Maintenance never removes an unverified file.
                if fd is not None:
                    release_slot(fd, path)
                elif len(path.name[len(prefix):-5]) != 64:
                    # A still-running older CLI has no exact scope to inspect.
                    # Let it finish before admitting a potentially identical slot.
                    ready = False
            return ready

        try:
            while True:
                gate_fd = attempt(gate)
                if gate_fd is not None:
                    held.append((gate_fd, gate))
                    existing = slot_paths()
                    if slot is None or reap_idle(existing):
                        paths = [slot_path] if slot is not None else existing
                        for path in paths:
                            fd = attempt(path)
                            if fd is None:
                                break
                            held.append((fd, path))
                        else:
                            if slot is not None:
                                _release_launch_lockfile(gate_fd, gate)
                                held.pop(0)
                            break
                for fd, path in reversed(held):
                    _release_launch_lockfile(fd, path)
                held.clear()
                if time.monotonic() >= deadline:
                    raise RuntimeError("Another CLI invocation owns this continuation; timed out waiting for its lock. Retry when it finishes.")
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            self._load()
            if slot is not None:
                self._invocation_key = scope
                self._invocation_epoch = self.data.get("_cli_control_epochs", {}).get(scope, 0)
            yield
        finally:
            self._invocation_key = None
            for fd, path in reversed(held):
                _release_launch_lockfile(fd, path)
            # Acquire admission again before sweeping, even after an interrupted
            # release. Never infer current OS ownership from the old held list.
            # If someone else already owns admission, its sweep can clean up.
            try:
                cleanup_gate = attempt(gate)
            except OSError:
                cleanup_gate = None
            if cleanup_gate is not None:
                try:
                    reap_idle(slot_paths())
                except OSError:
                    pass  # Cleanup failure must not change the operation's result.
                finally:
                    _release_launch_lockfile(cleanup_gate, gate)

    def invalidate_continuation(self, key: str) -> None:
        """Fence an in-flight reader's later checkpoint after a stop."""
        self._record_mutation("invalidate_continuation", (key,))

    def _load(self) -> None:
        target = Path(self.path)
        if not target.exists():
            self.data = {}
            return
        with _launch_write_lock(target):
            fd, _warning = _acquire_launch_lockfile(Path(self.path + '.lock'), LAUNCH_LOCK_ACQUIRE_WAIT)
            if fd is None:
                raise RuntimeError('Could not lock client state for reading')
            try:
                self.data = self._read_state_locked(target)
            finally:
                _release_launch_lockfile(fd, Path(self.path + '.lock'))

    @staticmethod
    def _read_state_locked(target):
        """Validate before any command can consume a saved continuation."""
        try:
            with target.open('r', encoding='utf-8') as stream:
                value = json.load(stream)
            if not isinstance(value, dict) or any(not isinstance(row, dict) for row in value.values()):
                raise ValueError('Invalid state sections')
            for key, row in value.items():
                if key == '_cli_control_epochs':
                    if any(type(epoch) is not int or epoch < 0 for epoch in row.values()):
                        raise ValueError('Invalid control epochs')
                    continue
                if 'cursor' in row and (type(row['cursor']) is not int or row['cursor'] < 0):
                    raise ValueError('Invalid cursor')
                for name in ('uncertain_act_commands', 'accepted_act_commands', 'action_started',
                             'action_unknown_streak', 'retained_drag_commands', 'drag_commands',
                             'retired_actions', 'delivered_action_events'):
                    if name in row and not isinstance(row[name], dict):
                        raise ValueError('Invalid continuation ledger')
                for name in ('deferred_events', 'delivered_input_results', 'active_actions'):
                    if name in row and not isinstance(row[name], list):
                        raise ValueError('Invalid continuation rows')
                if any(not isinstance(item, list) or len(item) != 2
                       or not isinstance(item[0], str)
                       or (item[1] is not None and type(item[1]) not in (str, int))
                       for item in row.get('active_actions', [])):
                    raise ValueError('Invalid active action')
                epoch = row.get('rendered_epoch')
                if epoch is not None and (not isinstance(epoch, list) or len(epoch) != 2
                        or (epoch[0] is not None and not isinstance(epoch[0], str))
                        or (epoch[1] is not None and (type(epoch[1]) is not int or epoch[1] < 0))):
                    raise ValueError('Invalid rendered epoch')
                if any(not isinstance(item, dict) for item in row.get('deferred_events', [])):
                    raise ValueError('Invalid event row')
                if any(not isinstance(item, str) or not item for item in row.get('delivered_input_results', [])):
                    raise ValueError('Invalid delivered input identity')
                for name in ('uncertain_act_commands', 'accepted_act_commands', 'retained_drag_commands', 'drag_commands'):
                    if any(not isinstance(item, dict) for item in row.get(name, {}).values()):
                        raise ValueError('Invalid ledger row')
                if any(not isinstance(nonce, str) or not nonce or type(value) not in (int, float)
                       or not 0 <= value <= sys.float_info.max
                       for nonce, value in row.get('action_started', {}).items()):
                    raise ValueError('Invalid action start time')
                if any(not isinstance(nonce, str) or not nonce or type(value) is not int or value < 0
                       for nonce, value in row.get('action_unknown_streak', {}).items()):
                    raise ValueError('Invalid action lookup streak')
                floors = row.get('action_boundary_floors', {})
                if not isinstance(floors, dict) or any(
                        not isinstance(nonce, str) or not nonce or type(value) is not int or value <= 0
                        for nonce, value in floors.items()):
                    raise ValueError('Invalid action boundary floor')
                timeline = row.get('presentation_timeline', {})
                seqs = timeline.get('rescued_seqs', []) if isinstance(timeline, dict) else None
                sources = timeline.get('source_sequences', {}) if isinstance(timeline, dict) else None
                if (not isinstance(seqs, list) or any(type(seq) is not int or seq < 0 for seq in seqs)
                        or not isinstance(sources, dict)
                        or any(not isinstance(source, str) or type(seq) is not int or seq < 0
                               for source, seq in sources.items())):
                    raise ValueError('Invalid presentation timeline')
                for name in ('pending_input', 'pending_load', 'presented_decision', 'actionable_snapshot'):
                    if row.get(name) is not None and not isinstance(row[name], dict):
                        raise ValueError('Invalid saved identity')
                for name in ('instance_id', 'last_request_id'):
                    if row.get(name) is not None and not isinstance(row[name], str):
                        raise ValueError('Invalid saved request')
                reset_id, reset_scope = row.get('pending_reset_id'), row.get('pending_reset_scope')
                if reset_id is not None or reset_scope is not None:
                    def valid_scope(scope):
                        return (isinstance(scope, dict) and set(scope) == {'instance_id', 'reset_generation'}
                                and isinstance(scope['instance_id'], str) and bool(scope['instance_id'])
                                and type(scope['reset_generation']) is int and scope['reset_generation'] >= 0)
                    if (not isinstance(reset_id, str) or not reset_id or len(reset_id) > 256
                            or not isinstance(reset_scope, dict)
                            or not (valid_scope(reset_scope) or all(
                                key.isdecimal() and valid_scope(scope) for key, scope in reset_scope.items()))):
                        raise ValueError('Invalid saved reset identity')
                for name in ('instance_reset_generation', 'reset_gap_cursor', 'reset_gap_held_min',
                             'reset_read_held_min'):
                    if row.get(name) is not None and (type(row[name]) is not int or row[name] < 0):
                        raise ValueError('Invalid continuation sequence')
                if row.get('last_choices') is not None and (not isinstance(row['last_choices'], list)
                        or any(not isinstance(item, (str, dict)) for item in row['last_choices'])):
                    raise ValueError('Invalid saved choices')
            return value
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeError, RecursionError):
            quarantine = target.with_name(target.name + '.corrupt-' + secrets.token_hex(8))
            os.replace(target, quarantine)
            print('Invalid CLI state was preserved at ' + str(quarantine) +
                  '; continuation was reset. Observe the game before issuing another input.', file=sys.stderr)
            return {}

    def save(self) -> None:
        if self.disabled:
            return
        target = Path(self.path)
        lock_path = Path(self.path + ".lock")
        thread_lock = _launch_write_lock(target)
        lock_fd: Optional[int] = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with thread_lock:
                lock_fd, _warning = _acquire_launch_lockfile(
                    lock_path, LAUNCH_LOCK_ACQUIRE_WAIT,
                )
                if lock_fd is None:
                    raise RuntimeError("Could not lock client state; checkpoint was not saved")
                persisted = self._read_state_locked(target)

                if self._invocation_key is not None:
                    epoch = persisted.get("_cli_control_epochs", {}).get(self._invocation_key, 0)
                    if epoch != self._invocation_epoch:
                        raise ContinuationInvalidated("CLI continuation was invalidated by stop; stale checkpoint was not saved.")

                if not self._pending_mutations:
                    # A read-only invocation (or a reset with no matching
                    # keys) has nothing to publish. Its snapshot may predate
                    # another bridge's writes to this shared state file.
                    merged = persisted
                else:
                    merged = persisted
                    for operation, path, value in self._pending_mutations:
                        if operation == "invalidate_continuation":
                            epochs = merged.setdefault("_cli_control_epochs", {})
                            epochs[path[0]] = epochs.get(path[0], 0) + 1
                            for name in self._DISPLAY_CACHE_FIELDS:
                                merged.get(path[0], {}).pop(name, None)
                            continue
                        if operation == "set_root":
                            merged = dict(value)
                            continue
                        parent = merged
                        for key in path[:-1]:
                            child = parent.get(key)
                            if not isinstance(child, dict):
                                child = {}
                                parent[key] = child
                            parent = child
                        key = path[-1]
                        if operation == "set":
                            parent[key] = value
                        elif operation == "delete":
                            parent.pop(key, None)
                        # JSON preserves insertion order. A changed continuation
                        # is recent without introducing another timestamp ledger.
                        if len(path) > 1 and not path[0].startswith("_"):
                            merged[path[0]] = merged.pop(path[0])
                cached = [key for key, row in merged.items()
                          if any(row.get(name) for name in self._DISPLAY_CACHE_FIELDS)]
                for key in cached[:-self._DISPLAY_CACHE_LIMIT]:
                    for name in self._DISPLAY_CACHE_FIELDS:
                        merged[key].pop(name, None)
                # Keep cursors, undelivered rows, and uncertainty evidence even
                # after a display cache expires. A future act must read state.
                self._cleanup_stages(target)
                fd, stage = JsonlStore.stage(str(target))
                tmp = Path(stage)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(merged, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                for attempt in range(5):
                    try:
                        os.replace(str(tmp), str(target))
                        break
                    except PermissionError:
                        if attempt == 4:
                            raise
                        time.sleep(0.05 * (attempt + 1))
                self.data = merged
                self._pending_mutations.clear()
        finally:
            if 'tmp' in locals():
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            _release_launch_lockfile(lock_fd, lock_path)

    @staticmethod
    def _cleanup_stages(target: Path) -> None:
        """Reap attributable dead checkpoints, never locks or live writers."""
        try:
            JsonlStore.cleanup_stages(str(target.parent))
            # Older checkpoint names predate creation-identity tags. A live
            # or unqueryable PID is insufficient authority to remove those.
            pattern = re.compile(re.escape(target.name) + r"\.tmp-(\d+)-\d+\Z")
            for entry in os.scandir(target.parent):
                match = pattern.fullmatch(entry.name)
                if (match and entry.is_file(follow_symlinks=False)
                        and pid_state(int(match[1])) == "dead"):
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass  # Housekeeping must not prevent a continuation checkpoint.

    def get_cursor(self, bridge_url: str) -> int:
        return self.data.get(bridge_url, {}).get("cursor", 0)

    def has_cursor(self, bridge_url: str) -> bool:
        """Distinguish a saved continuation (including zero) from first attach."""
        return "cursor" in self.data.get(bridge_url, {})

    def set_cursor(self, bridge_url: str, cursor: int) -> None:
        if bridge_url not in self.data:
            self.data[bridge_url] = {}
        self.data[bridge_url]["cursor"] = cursor
        self._record_mutation("set", (bridge_url, "cursor"), cursor)

    def get_last_request_id(self, bridge_url: str) -> Optional[str]:
        return self.data.get(bridge_url, {}).get("last_request_id")

    def get_deferred_events(self, bridge_url: str) -> list:
        """Story rows a previous invocation polled past but never showed."""
        events = self.data.get(bridge_url, {}).get("deferred_events")
        return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []

    def set_deferred_events(self, bridge_url: str, events: list) -> None:
        if bridge_url not in self.data:
            self.data[bridge_url] = {}
        events = [e for e in (events or []) if isinstance(e, dict)]
        self.data[bridge_url]["deferred_events"] = events
        self._record_mutation("set", (bridge_url, "deferred_events"), events)

    def get_delivered_action_events(self, bridge_url: str) -> dict:
        """The client's delivered-action-events ledger from the last
        invocation: ``{"reset_generation": int|None,
        "ownership": [[generation|None, action_id, seq], ...]}``.

        An act's scoped receipt drain delivers the act's story rows and
        records them here without advancing the ordinary cursor; the
        ordinary poll filters by this ledger.  Without it every ``wait``
        after an act re-read the story the act had already printed."""
        payload = self.data.get(bridge_url, {}).get("delivered_action_events")
        if not isinstance(payload, dict):
            return {"reset_generation": None, "ownership": []}
        ownership = payload.get("ownership")
        return {
            "reset_generation": payload.get("reset_generation"),
            "ownership": [
                list(item) for item in (ownership or [])
                if isinstance(item, (list, tuple)) and len(item) == 3
            ],
        }

    def set_delivered_action_events(self, bridge_url: str, payload: dict) -> None:
        if bridge_url not in self.data:
            self.data[bridge_url] = {}
        payload = payload if isinstance(payload, dict) else {}
        clean = {
            "reset_generation": payload.get("reset_generation"),
            "ownership": [
                list(item) for item in (payload.get("ownership") or [])
                if isinstance(item, (list, tuple)) and len(item) == 3
            ],
        }
        self.data[bridge_url]["delivered_action_events"] = clean
        self._record_mutation(
            "set", (bridge_url, "delivered_action_events"), clean,
        )

    def set_last_request_id(self, bridge_url: str, rid: Optional[str]) -> None:
        if bridge_url not in self.data:
            self.data[bridge_url] = {}
        self.data[bridge_url]["last_request_id"] = rid
        self._record_mutation(
            "set", (bridge_url, "last_request_id"), rid,
        )













    def set_continuation_metadata(self, key: str, values: dict) -> None:
        for name, value in values.items():
            self.data.setdefault(key, {})[name] = value
            self._record_mutation("set", (key, name), value)

    def delete_continuation_metadata(self, key: str, name: str) -> None:
        self.data.get(key, {}).pop(name, None)
        self._record_mutation("delete", (key, name))

    def clear_row(self, key: str) -> None:
        """Reset exactly one continuation row (a session key keeps its '#owner')."""
        value = self.data.get(key)
        for field in list(value or ()):
            value.pop(field, None)
            self._record_mutation("delete", (key, field))

    def clear(self, bridge_url: Optional[str] = None) -> None:
        """Reset continuation state. Ownership lives in separate session files."""
        base = normalize_bridge_url(bridge_url) if bridge_url else None
        for key, value in list(self.data.items()):
            # A session's slot-less row is "<bridge>#<owner>" (cli._cli_state_key).
            if base is not None and key != base and not key.startswith((base + "/", base + "#")):
                continue
            for field in list(value):
                value.pop(field, None)
                self._record_mutation("delete", (key, field))






# ---------------------------------------------------------------------------
# File utilities
# ---------------------------------------------------------------------------


def _get_file_hash(path: Path) -> str:
    """Return SHA-256 hash of a file."""
    if not path.exists() or not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Game path resolution
# ---------------------------------------------------------------------------


def _find_steam_game_path(app_id: str) -> Optional[Path]:
    """Find installation path for a Steam game by App ID."""
    if IS_WINDOWS and winreg:
        # Check 64-bit and 32-bit registry locations
        paths = [
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App {app_id}",
            rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Steam App {app_id}",
        ]
        for p in paths:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, p) as key:
                    val, _ = winreg.QueryValueEx(key, "InstallLocation")
                    if val:
                        return Path(val)
            except Exception:
                continue
    elif platform.system() in ("Linux", "Darwin"):
        # Search for Steam installation
        if platform.system() == "Darwin":
            steam_roots = [Path.home() / "Library" / "Application Support" / "Steam"]
        else:
            steam_roots = [
                Path.home() / ".steam" / "steam",
                Path.home() / ".local" / "share" / "Steam",
                Path.home()
                / ".var"
                / "app"
                / "com.valvesoftware.Steam"
                / ".steam"
                / "steam",  # Flatpak
            ]

        for root in steam_roots:
            if not (root / "steamapps").is_dir():
                continue

            # 1. Check libraries defined in libraryfolders.vdf
            vdf = root / "steamapps" / "libraryfolders.vdf"
            lib_paths = [root]
            if vdf.exists():
                try:
                    content = vdf.read_text(encoding="utf-8")
                    # Extract "path" values using regex
                    lib_paths.extend(
                        [Path(p) for p in re.findall(r'"path"\s+"([^"]+)"', content)]
                    )
                except Exception:
                    pass

            # 2. Look for the manifest in each library
            for lib in lib_paths:
                manifest = lib / "steamapps" / f"appmanifest_{app_id}.acf"
                if manifest.exists():
                    try:
                        m_content = manifest.read_text(encoding="utf-8")
                        m = re.search(r'"installdir"\s+"([^"]+)"', m_content)
                        if m:
                            return lib / "steamapps" / "common" / m.group(1)
                    except Exception:
                        pass
    return None


def _find_gog_game_path(game_id: str) -> Optional[Path]:
    """Find installation path for a GOG game by Game ID."""
    if not IS_WINDOWS or not winreg:
        return None
    paths = [
        rf"SOFTWARE\GOG.com\Games\{game_id}",
        rf"SOFTWARE\WOW6432Node\GOG.com\Games\{game_id}",
    ]
    for p in paths:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, p) as key:
                val, _ = winreg.QueryValueEx(key, "path")
                if val:
                    return Path(val)
        except Exception:
            continue
    return None


_GAME_SCRIPT_SUFFIXES = (".rpy", ".rpyc", ".rpa", ".rpym", ".rpymc")


def _is_renpy_sdk_dir(path: Path) -> bool:
    """True for a Ren'Py SDK folder or its launcher project, never a game.

    An SDK has the renpy/ package beside its launcher/ project, or beside
    renpy.exe / renpy.sh / renpy.py with no game scripts of its own (some
    SDK copies ship an empty game/).  Our own installed files do not count
    as game scripts: an earlier mistaken install-shim may have left them.
    """
    try:
        path = Path(path)
        if path.name.lower() == "launcher" and _is_renpy_sdk_dir(path.parent):
            return True
        if not (path / "renpy").is_dir():
            return False
        if (path / "launcher" / "game").is_dir():
            return True
        if not any((path / name).is_file() for name in ("renpy.exe", "renpy.sh", "renpy.py")):
            return False
        game = path / "game"
        if not game.is_dir():
            return True
        for f in game.rglob("*"):
            if (f.suffix.lower() in _GAME_SCRIPT_SUFFIXES
                    and not f.name.lower().startswith("vnflight")):
                return False
        return True
    except OSError:
        return False


def _find_game_install_path(game_id: str, games_dir: Optional[str]) -> Optional[Path]:
    """Find installation directory for a game; never a Ren'Py SDK folder
    (``install_path_problem`` says why one was refused)."""
    path = _find_game_install_path_any(game_id, games_dir)
    if path is not None and _is_renpy_sdk_dir(path):
        return None
    return path


def install_path_problem(game_id: str, games_dir: Optional[str]) -> Optional[str]:
    """Why *game_id* resolves to a Ren'Py SDK folder instead of a game, or None.

    The usual cause is a project path after renpy.exe that does not exist:
    a typo, or an unquoted path with spaces.  Resolution used to fall back
    to the executable's folder, so install-shim wrote into the SDK.
    """
    try:
        missing = _missing_configured_game_dir(game_id, games_dir)
        path = None if missing else _find_game_install_path_any(game_id, games_dir)
    except Exception:  # noqa: BLE001 -- the caller keeps its own message
        return None
    if missing:
        return (f"The game_dir configured for '{game_id}' in {CONFIG_FILENAME} does not exist: "
                f"'{missing}'. Restore that directory or correct game_dir; nothing was looked "
                "up elsewhere.")
    if path is None or not _is_renpy_sdk_dir(path):
        return None
    game = next((g for g in discover_games(games_dir) if g["id"] == game_id), None)
    parts = _parse_launch_cmd((game or {}).get("launch_cmd", "")) if game else []
    root = Path(games_dir) if games_dir else _find_project_root()
    missing = [str(root / part) for part in parts[1:] if not (root / part).exists()]
    text = f"'{path}' is a Ren'Py SDK folder, not a game."
    if missing:
        checked = ", ".join(f"'{m}'" for m in missing)
        text += (f" The launch command for '{game_id}' in {CONFIG_FILENAME} names no "
                 f"existing project directory (checked {checked}).")
    elif game:
        text += (f" The launch command for '{game_id}' in {CONFIG_FILENAME} must name "
                 "the project directory after renpy.exe.")
    else:
        text += " Pass the game's project directory or its id from " + CONFIG_FILENAME + "."
    if game:
        text += (" Check the spelling, and quote a path that contains spaces: "
                 '"launch": "<sdk>/renpy.exe \\"my game\\"".')
    return text


def _configured_game_dir(game: Optional[dict], games_dir: Optional[str]) -> Optional[Path]:
    """The installation a config entry names with ``game_dir``, or None."""
    if not game or not game.get("game_dir"):
        return None
    root = Path(games_dir) if games_dir else _find_project_root()
    return root / game["game_dir"]


def _missing_configured_game_dir(game_id: str, games_dir: Optional[str]) -> Optional[Path]:
    """The configured ``game_dir`` of *game_id* when that directory is absent."""
    game = next((g for g in discover_games(games_dir) if g["id"] == game_id), None)
    explicit = _configured_game_dir(game, games_dir)
    return explicit if explicit is not None and not explicit.exists() else None


def _find_game_install_path_any(game_id: str, games_dir: Optional[str]) -> Optional[Path]:
    """Find installation directory for a game (an SDK folder included).

    A configured ``game_dir`` is binding: it resolves to that directory or
    to nothing (``install_path_problem`` names the missing path).  Store,
    launch-command and same-named-folder discovery apply only to entries
    without one, so a missing directory never redirects to another copy.
    """
    games = discover_games(games_dir)
    game = next((g for g in games if g["id"] == game_id), None)

    explicit = _configured_game_dir(game, games_dir)
    if explicit is not None:
        return explicit if explicit.exists() else None

    if game:
        launch_cmd = game.get("launch_cmd", "")
        # Check for Steam URL
        steam_match = re.search(r"steam://rungameid/(\d+)", launch_cmd)
        if steam_match:
            return _find_steam_game_path(steam_match.group(1))

        # Check for GOG URL
        gog_match = re.search(r"goggalaxy://launchGame/(\d+)", launch_cmd)
        if gog_match:
            return _find_gog_game_path(gog_match.group(1))

    if not game:
        # Not configured: the id may be a game directory itself.
        if Path(game_id).is_dir():
            return Path(game_id).resolve()
        return None

    launch_cmd = game.get("launch_cmd", "")
    if not launch_cmd:
        # Check if it's a local subdirectory in the project root
        root = Path(games_dir) if games_dir else _find_project_root()
        local_path = root / game_id
        if local_path.is_dir():
            return local_path
        return None

    # Fallback: try to parse the launch command.  A Ren'Py SDK launch is
    # "<sdk>/renpy.exe <project dir>": the project DIRECTORY is the install
    # path, never the executable's parent (that is the SDK, which has a
    # game/ dir of its own -- an absolute SDK path used to get the shim
    # installed there).  Only an executable-only launch (a packaged game)
    # resolves to the executable's parent.
    parts = _parse_launch_cmd(launch_cmd)
    if parts:
        root = Path(games_dir) if games_dir else _find_project_root()

        def _existing(part: str) -> Optional[Path]:
            # Config-relative only.  The template promises that launch
            # paths are relative to vnflight.json, and launch_game runs the
            # command with the config directory as its cwd, so that is the
            # one place a relative part can mean anything.  Trying the
            # shell's cwd first (as this once did) made `install-shim` run
            # from another checkout write the shim into THAT checkout's
            # game when both had a "../my_game".  An absolute part joins
            # through unchanged (pathlib discards the root on the left).
            p = root / part
            return p if p.exists() else None

        found = [(part, _existing(part)) for part in parts[:3]]
        for _part, p in found:
            if p is not None and p.is_dir():
                return p
        for _part, p in found:
            if p is not None and p.is_file():
                return p.parent

    return None


# ---------------------------------------------------------------------------
# Launch-file handshake
# ---------------------------------------------------------------------------


def _launch_file_game_dir(install_root: Optional[Path]) -> Optional[Path]:
    """Locate the game's ``game/`` directory for the launch file."""
    if not install_root:
        return None
    game_dir = install_root / "game"
    if game_dir.is_dir():
        return game_dir
    if platform.system() == "Darwin":
        # Mirror install-shim's .app bundle probing.
        bundles = (
            [install_root]
            if install_root.suffix == ".app"
            else list(install_root.glob("*.app"))
        )
        for app in bundles:
            for sub in (
                "Contents/Resources/autorun/game",
                "Contents/Resources/game",
            ):
                cand = app / sub
                if cand.is_dir():
                    return cand
    return None


#: The one line ``install-shim --always-on`` rewrites in the INSTALLED copy.
_ALWAYS_ON_FROM = 'self.enabled = _vnf_os_module.environ.get("VNFLIGHT_ENABLED") == "1"'
_ALWAYS_ON_TO = "self.enabled = True  # patched by install-shim --always-on"


def _shim_fingerprint(path: Path) -> str:
    """SHA-256 of a shim's text with line endings normalised.

    Not ``_get_file_hash``: raw bytes are the wrong comparison here. The
    installer rewrites the file through ``Path.write_text`` for ``--always-on``
    (which re-terminates every line), and this repo checks out with CRLF
    translation — so a byte hash reports "drifted" for files that are identical
    code. What we care about is whether the game is running the same SOURCE.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def game_wants_always_on(game_cfg: Optional[dict]) -> bool:
    """Whether a game entry asks for the always-on shim.

    ``"always_on": true`` is the primary spelling; the older
    ``"install_shim_flags": ["--always-on"]`` keeps working.  Both
    install-shim and the stale-shim check go through here, so the two
    never disagree about what the installed copy should look like.
    """
    cfg = game_cfg or {}
    if cfg.get("always_on") is True:
        return True
    flags = cfg.get("install_shim_flags") or []
    return isinstance(flags, (list, tuple)) and "--always-on" in flags


def _expected_fingerprints(source: Path, always_on: bool) -> set:
    """Fingerprints an installed file may legitimately have.

    ``--always-on`` games (see ``install_shim_flags`` in the config) get one
    line rewritten at install time, so their correct installed shim does NOT
    match the source byte-for-byte. When always-on is required, only the
    patched form is valid.
    """
    try:
        text = source.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    out = {hashlib.sha256(norm.encode("utf-8")).hexdigest()}
    if always_on and _ALWAYS_ON_FROM in norm:
        patched = norm.replace(_ALWAYS_ON_FROM, _ALWAYS_ON_TO, 1)
        out = {hashlib.sha256(patched.encode("utf-8")).hexdigest()}
    return out


def _obsolete_adapter_files(game_dir: Path, wanted_targets) -> List[Path]:
    """Find only immediate files in the installer's reserved adapter namespace."""
    normalize = str.casefold if IS_WINDOWS else lambda name: name
    wanted = {normalize(str(name)) for name in wanted_targets}
    obsolete = []
    for path in game_dir.iterdir():
        if not re.fullmatch(r"vnf_[A-Za-z0-9_-]+\.rpyc?", path.name, re.IGNORECASE if IS_WINDOWS else 0):
            continue
        source_name = path.name[:-1] if path.suffix.lower() == '.rpyc' else path.name
        same_file = False
        for target in wanted_targets:
            candidate = game_dir / str(target)
            if path.suffix.lower() == '.rpyc':
                candidate = candidate.with_suffix('.rpyc')
            # Only another spelling of a configured name (case-insensitive
            # file systems) is that entry; a hard link under a different
            # name is a separate entry and stays obsolete.
            if path.name.casefold() != candidate.name.casefold():
                continue
            try:
                if path.samefile(candidate):
                    same_file = True
                    break
            except OSError:
                pass
        if not same_file and normalize(source_name) not in wanted and (path.is_file() or path.is_symlink()):
            obsolete.append(path)
    return sorted(obsolete, key=lambda path: path.name)


INSTALL_RECEIPT_NAME = ".vnflight-install.json"


def read_install_receipt(game_dir: Path) -> dict | None:
    """Read operator installation intent, bound to the installed shim bytes.

    This is metadata, not a credential or an attestation that the shim is
    current. Callers still compare the installed source with this core.
    """
    from .adapter_provenance import RECEIPT_LIMIT, valid_adapter_records
    path = game_dir / INSTALL_RECEIPT_NAME
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file() or path.stat().st_size > RECEIPT_LIMIT:
        raise ValueError("Invalid installation receipt; run install-shim again")
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except RecursionError as exc:
        raise ValueError("Invalid installation receipt; run install-shim again") from exc
    if (not isinstance(row, dict) or type(row.get("version")) is not int or row["version"] != 1
            or set(row) - {"version", "always_on", "manage_adapters", "shim_sha256", "adapter_sources"}
            or type(row.get("always_on")) is not bool or type(row.get("manage_adapters")) is not bool
            or not valid_adapter_records(row.get("adapter_sources", []))
            or not isinstance(row.get("shim_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", row["shim_sha256"]) is None
            or row["shim_sha256"] != _shim_fingerprint(game_dir / "vnflight.rpy")):
        raise ValueError("Installation receipt does not match this shim; run install-shim again")
    return row


def shim_status(game_id: str, games_dir: Optional[str] = None, *, install_root=None) -> dict:
    """Compare the shim + mods INSTALLED in a game against the repo copies.

    A game keeps its own copy of ``vnflight.rpy`` (plus per-game mods), so the
    repo can move on while a game silently keeps running an old one. That is not
    hypothetical: on 2026-08-01 Mystic Café was four days behind and every
    ``act(..., wait:true)`` ran to its timeout ceiling while the click still
    landed — the game was missing the very commit that hardened the interaction
    path the wait settles on. Two separate investigations were spent on the
    symptom because nothing compared these files.

    Resolution deliberately mirrors ``cmd_install_shim`` (same config lookup,
    same ``_get_file_hash``) so the check can never disagree with the installer
    about which files belong to a game.

    Returns a dict — never raises, a broken check must not block a launch::

        {"checked": bool,          # False => could not determine (see "reason")
         "ok": bool,               # True  => everything matches
         "reason": str | None,     # why the check could not run
         "stale": [name, ...],     # installed but different from the repo
         "missing": [name, ...],   # configured but absent from the game
         "unchecked": [name, ...],  # configured but its SOURCE is absent here,
                                    # so nothing was compared (never silent)
         "files": [{"name","state","installed","expected"}, ...]}
    """
    result: dict = {"checked": False, "ok": True, "reason": None,
                    "stale": [], "missing": [], "unchecked": [], "files": []}
    try:
        root = Path(games_dir) if games_dir else _find_project_root()
        source_shim = shim_source_path(games_dir)
        if not source_shim.exists():
            result["reason"] = f"source shim not found at {source_shim}"
            return result
        install_root = Path(install_root) if install_root is not None else _find_game_install_path(game_id, games_dir)
        game_dir = _launch_file_game_dir(install_root)
        if not game_dir:
            result["reason"] = ((install_root is None and install_path_problem(game_id, games_dir))
                                or f"could not locate the game/ directory for {game_id!r}")
            return result

        wanted: list = [(source_shim, "vnflight.rpy")]
        always_on = False
        try:
            receipt = read_install_receipt(game_dir)
        except (OSError, ValueError) as exc:
            result.update(checked=True, ok=False, stale=[INSTALL_RECEIPT_NAME], reason=str(exc))
            return result
        manage_adapters = receipt is None or receipt["manage_adapters"]
        if receipt:
            result["installation"] = {key: receipt[key] for key in ("always_on", "manage_adapters")}
        config, config_error = _load_config_with_error(games_dir)
        if config_error:
            # Mods unknown — still worth checking the core shim, but say so.
            result["reason"] = f"game config unreadable ({config_error}); mods not checked"
        elif manage_adapters:
            game_cfg = ((config or {}).get("games", {}) or {}).get(game_id, {}) or {}
            always_on = game_wants_always_on(game_cfg)
            # One truth for "which adapters belong to this game": the same
            # resolver install-shim uses (explicit list, or the mods-repo
            # manifest).  Hand-edited config: nothing can be assumed to be a
            # string, and a missing source used to crash the launch OUTSIDE
            # this function's guard.  The installer treats every problem as a
            # CONFIG ERROR; here a problem is REPORTED as unchecked, never
            # silently dropped (that would let a partial checkout approve an
            # arbitrary installed copy), and never blocks — see
            # stale_shim_error's fail-open rule.
            resolution = resolve_game_mods(config, game_id, game_cfg, root, shim_path=source_shim)
            for entry in resolution.entries:
                if entry["source"].exists():
                    wanted.append((entry["source"], entry["target"]))
                else:
                    # An explicit mod whose source is missing: the installer
                    # treats it as a config error; here it is visible as an
                    # unchecked target, not implied.
                    result["unchecked"].append(entry["target"])
            for problem in resolution.problems:
                result["unchecked"].append(f"<{problem}>")
            if not resolution.problems and game_id in ((config or {}).get("games") or {}):
                for obsolete in _obsolete_adapter_files(
                        game_dir, [entry['target'] for entry in resolution.entries]):
                    result['stale'].append(obsolete.name)
                    result['files'].append({'name': obsolete.name, 'state': 'obsolete',
                                            'installed': _get_file_hash(obsolete), 'expected': None})

        if receipt:
            always_on = receipt["always_on"]
        for src, name in wanted:
            installed = game_dir / name
            expected = _expected_fingerprints(
                src, always_on=(always_on and name == "vnflight.rpy")
            )
            if name == "vnflight.rpy" and not always_on and receipt is None:
                # --always-on is an installation choice as well as a config
                # setting. Both source-derived variants are current.
                expected |= _expected_fingerprints(src, always_on=True)
                expected |= _expected_fingerprints(src, always_on=False)
            if not installed.exists():
                result["missing"].append(name)
                result["files"].append({"name": name, "state": "missing",
                                        "installed": None,
                                        "expected": next(iter(expected), "")})
                continue
            got = _shim_fingerprint(installed)
            state = "ok" if got in expected else "stale"
            if state == "stale":
                result["stale"].append(name)
            result["files"].append({"name": name, "state": state,
                                    "installed": got,
                                    "expected": next(iter(expected), "")})
        result["checked"] = True
        result["ok"] = not result["stale"] and not result["missing"]
        if result["unchecked"]:
            note = ("could not verify "
                    + ", ".join(str(x) for x in result["unchecked"])
                    + " — mod source missing, or its config entry is malformed")
            result["reason"] = f"{result['reason']}; {note}" if result["reason"] else note
    except Exception as exc:  # noqa: BLE001 — a broken check must never block a launch
        result["reason"] = f"{type(exc).__name__}: {exc}"
    return result


def _env_enabled(name: str) -> bool:
    """True only for an explicitly affirmative value.

    A bare truthiness test made VNFLIGHT_ALLOW_STALE_SHIM=0 (and =false) DISABLE
    the safety gate — the opposite of what the operator wrote and of what the
    message documents.
    """
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


#: Set to 1 to launch anyway with a shim that does not match the repo (e.g. you
#: are deliberately testing a modified shim).
ALLOW_STALE_SHIM_ENV = "VNFLIGHT_ALLOW_STALE_SHIM"


def _shim_refusal(st: dict, game_id: str) -> Optional[str]:
    """Format a refusal from an already-computed status, or None to proceed."""
    if not st.get("checked") or st.get("ok"):
        return None
    missing_core = "vnflight.rpy" in st.get("missing", ())
    lines = ([f"REFUSED: {game_id} has no installed vnflight shim."]
             if missing_core else
             [f"REFUSED: {game_id} has a stale shim — the game's copy has drifted from the repo."])
    if st.get("reason"):
        lines.append(f"    {st['reason']}")
    for f in st["files"]:
        if f["state"] == "ok":
            continue
        got = (f["installed"] or "")[:8] or "-"
        exp = (f["expected"] or "")[:8] or "-"
        lines.append(f"    {f['state']:8} {f['name']:24} installed {got}  repo {exp}")
    lines.append(f"  fix:      {cli_command_hint()} install-shim {game_id}")
    if not missing_core:
        lines.append(f"  override: {ALLOW_STALE_SHIM_ENV}=1")
    return chr(10).join(lines)


def _shim_note(st: dict, game_id: str) -> Optional[str]:
    """Format a warning for anything the check could NOT verify, or None.

    Every fail-open path belongs here, not just unchecked mods: a missing
    source shim, an unresolvable game directory and an unreadable config all
    mean "we did not actually confirm this game is current", and each used to
    proceed in complete silence — which is the failure this whole gate exists
    to end.
    """
    if not st.get("checked"):
        reason = st.get("reason") or "reason unknown"
        return (f"WARNING: {game_id} shim NOT verified — {reason}. "
                f"Proceeding; run `{cli_command_hint()} install-shim {game_id}` "
                f"if the game misbehaves.")
    if st.get("unchecked"):
        # str() every item: this formatter runs OUTSIDE shim_status's exception
        # guard, so a stray non-string here would escape as a crashed launch.
        names = ", ".join(str(x) for x in st["unchecked"])
        return (f"WARNING: {game_id} shim check incomplete — "
                f"{names} not compared "
                f"(mod source missing from this checkout/release, or its "
                f"config entry is malformed).")
    if st.get("reason"):
        return f"WARNING: {game_id} shim check incomplete — {st['reason']}."
    return None


def shim_report(
    game_id: str, games_dir: Optional[str] = None
) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(refusal, warning)`` for a game from ONE filesystem scan.

    Launch paths should call this rather than ``stale_shim_error`` +
    ``shim_warning``: those each re-scan, doubling the work and leaving a window
    in which the two answers could disagree about the same launch.

    A refusal means do not start (see ``_shim_refusal``); a warning means
    proceed but say so. Both can be None, and a refusal never comes with a
    warning worth printing on top of it.
    """
    st = shim_status(game_id, games_dir)
    allow_modified = _env_enabled(ALLOW_STALE_SHIM_ENV) and "vnflight.rpy" not in st.get("missing", ())
    refusal = None if allow_modified else _shim_refusal(st, game_id)
    return refusal, _shim_note(st, game_id)


def stale_shim_error(game_id: str, games_dir: Optional[str] = None) -> Optional[str]:
    """Convenience wrapper: just the refusal. Prefer ``shim_report`` in launch
    paths, which gets the warning from the same scan."""
    return shim_report(game_id, games_dir)[0]


def shim_warning(game_id: str, games_dir: Optional[str] = None) -> Optional[str]:
    """Convenience wrapper: just the warning. See ``shim_report``."""
    return shim_report(game_id, games_dir)[1]


def _launch_file_awaiting_claim(
    target: Path, now: Optional[float] = None
) -> bool:
    """True when *target* holds a FRESH, UNCLAIMED launch file.

    That is the one state in which overwriting is unsafe: some game process
    was handed this file moments ago and has not yet booted far enough to
    read it.  Everything else — absent, unreadable, malformed, already
    claimed, or too old (a launch that never started, or a broken clock) —
    is fair game, because nothing is going to adopt it any more.
    """
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if "claimed_by" in data:
        return False  # a shim already adopted it; that launch is settled
    try:
        written_at = float(data.get("written_at") or 0)
    except (TypeError, ValueError):
        return False
    if written_at <= 0:
        return False
    age = (time.time() if now is None else now) - written_at
    # Symmetric horizon, mirroring the shim's freshness check: a timestamp
    # far in the future is a broken clock, not a live claim window.
    # The writer never sets a lifetime; a file's own "ttl" is ignored.
    horizon = 900
    if age > horizon or age < -horizon:
        return False
    return True


def _launch_receipt_path(launch_file_path: str | Path, launch_id: str) -> Path:
    """Return the process-owned registration receipt path for one launch."""
    target = Path(launch_file_path)
    return target.with_name(f"{LAUNCH_RECEIPT_PREFIX}{launch_id}.json")


def _prune_stale_launch_receipts(game_dir: Path) -> None:
    """Remove abandoned per-launch receipts after their live retry horizon."""
    cutoff = time.time() - LAUNCH_CLAIM_FRESH_HORIZON
    for path in game_dir.glob(f"{LAUNCH_RECEIPT_PREFIX}*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


_launch_tmp_counter = itertools.count()
_launch_write_locks: Dict[str, "threading.Lock"] = {}
_launch_write_locks_guard = threading.Lock()


def _launch_tmp_path(game_dir: Path) -> Path:
    """A tmp path that cannot collide with any other writer, anywhere.

    A pid-only suffix is NOT enough: a launcher may be threaded, so two writers in
    ONE process would share the path and interleave their writes into it.
    pid + thread ident + a process-wide counter is unique across processes,
    across threads, and across repeat calls on one thread (ident is recycled
    once a thread dies).
    """
    return game_dir / (
        LAUNCH_FILE_NAME
        + ".tmp-%d-%d-%d" % (
            os.getpid(), threading.get_ident(), next(_launch_tmp_counter)
        )
    )


def _launch_write_lock(target: Path) -> "threading.Lock":
    """The in-process lock guarding *target*, created on first use.

    Keyed on the normalized absolute path so two spellings of the same file
    (relative vs absolute, differing case on Windows) share one lock.
    """
    key = os.path.normcase(os.path.abspath(str(target)))
    with _launch_write_locks_guard:
        lock = _launch_write_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _launch_write_locks[key] = lock
        return lock


def _try_launch_file_lock(fd: int) -> bool:
    """Try to take the platform's non-blocking exclusive lock on *fd*."""
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError):
        return False
    return True


def _acquire_launch_lockfile(
    lock_path: Path, _claim_wait: float, *, timeout: Optional[float] = None
) -> Tuple[Optional[int], Optional[str]]:
    """Take the cross-process lock for a launch file.

    Returns ``(handle, warning)``.  ``handle`` is None when we could not take
    the lock; the caller then proceeds ANYWAY (a launch must never deadlock)
    with the returned warning, which — like the claim-timeout warning — is
    written to stand on its own, because callers branch on the returned path,
    not on warning text.

    The file is persistent; ownership is the OS advisory lock, not the
    pathname's existence.  POSIX ``flock`` and Windows byte-range locks are
    released automatically when the descriptor closes, including process
    death, so there is no stale file to identify or unlink.  That matters:
    check-then-unlink stale recovery cannot be made generation-safe when two
    contenders inspect the same abandoned pathname concurrently.
    """
    def unavailable(exc):
        return None, (
            f"the launch file WAS written, but without a cross-process "
            f"lock ({lock_path.name} could not be opened: {exc}); a second "
            f"launcher writing the same game at this moment could overwrite it"
        )

    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        return unavailable(exc)

    deadline = time.monotonic() + (LAUNCH_LOCK_ACQUIRE_WAIT if timeout is None else max(0, timeout))
    while not _try_launch_file_lock(fd):
        if time.monotonic() >= deadline:
            try:
                os.close(fd)
            except OSError:
                pass
            return None, (
                f"the launch file WAS written, but only after waiting for "
                f"another launcher process to release {lock_path.name}, which "
                f"it never did; that launch and this one may now disagree "
                f"about which bridge this game talks to"
            )
        time.sleep(LAUNCH_LOCK_POLL)
    # A byte-range lock can extend beyond EOF. Initialize its marker
    # only while owning the range, just like the CLI state lock.
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
    except OSError as exc:
        os.close(fd)
        return unavailable(exc)
    return fd, None


def _release_launch_lockfile(
    lock: Optional[int], lock_path: Path
) -> None:
    """Release the OS lock and close its descriptor.  Never raises."""
    if lock is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(lock, 0, os.SEEK_SET)
            msvcrt.locking(lock, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(lock)
    except OSError:
        pass


def _remove_launch_file_if_owned(
    launch_file: str,
    bridge_url: str,
    shim_token: Optional[str] = None,
    *, token_hash: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Remove a handshake only if its current payload still belongs to us.

    ``vnflight_launch.json`` is one shared pathname per game.  An older slot
    therefore must not blindly unlink the path during teardown: a newer slot
    may already have written its own still-unclaimed handshake there.  Read
    and remove under the same writer locks used by ``_write_launch_file`` and
    require the current bridge URL and shim-secret digest to match the owner
    being stopped.

    Returns ``(removed, warning)``.  A missing or foreign file is a normal
    no-op; malformed/unreadable state and lock failures are reported but left
    untouched because ownership cannot be proved safely.
    """
    target = Path(launch_file)
    lock_path = target.parent / (LAUNCH_FILE_NAME + LAUNCH_LOCK_SUFFIX)
    with _launch_write_lock(target):
        lock, lock_warning = _acquire_launch_lockfile(lock_path, 0.0)
        if lock is None:
            return False, lock_warning
        try:
            try:
                with open(target, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except FileNotFoundError:
                return False, None
            except (OSError, ValueError) as exc:
                return False, (
                    f"could not verify ownership of {target}: {exc}"
                )
            if not isinstance(payload, dict):
                return False, (
                    f"could not verify ownership of {target}: invalid payload"
                )
            if str(payload.get("bridge_url") or "") != str(bridge_url):
                return False, None
            import hashlib
            expected_hash = token_hash or (hashlib.sha256(shim_token.encode('utf-8')).hexdigest()
                                           if shim_token else None)
            actual = payload.get('shim_token')
            if (expected_hash is None or not isinstance(actual, str)
                    or hashlib.sha256(actual.encode('utf-8')).hexdigest() != expected_hash):
                return False, None
            try:
                os.remove(str(target))
            except FileNotFoundError:
                return False, None
            except OSError as exc:
                return False, f"could not remove {target}: {exc}"
            return True, None
        finally:
            _release_launch_lockfile(lock, lock_path)


def _await_launch_claim(target: Path, wait: float) -> Optional[str]:
    """Wait for a fresh, unclaimed *target* to be claimed; warn on timeout.

    The deadline starts HERE — i.e. when the caller entered the critical
    section, not when it called ``_write_launch_file`` — so a writer that
    queued behind another writer still gets its full claim wait for the
    file that writer left behind.
    """
    deadline = time.monotonic() + max(wait, 0.0)
    while _launch_file_awaiting_claim(target):
        if time.monotonic() >= deadline:
            return (
                f"the launch file WAS written, but only after waiting "
                f"{max(wait, 0.0):.0f}s for the previous launch of this game "
                f"to claim the existing {LAUNCH_FILE_NAME}; if that game is "
                f"still booting it may now read THIS bridge's URL"
            )
        time.sleep(LAUNCH_CLAIM_POLL)
    return None


def _write_launch_file(
    install_root: Optional[Path],
    bridge_url: str,
    shim_token: Optional[str] = None,
    game_id: Optional[str] = None,
    save_slot: Optional[str] = None,
    claim_wait: Optional[float] = None,
    move_host_pointer: Optional[bool] = None,
    launch_id: Optional[str] = None,
    debug: Optional[bool] = None,
    debug_logs: Optional[str] = None,
    before_write=None,
    strict_action_bindings: Optional[bool] = None,
    external_links: str = "return",
    save_owner: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Atomically write ``game/vnflight_launch.json`` for the shim.

    Launcher-mediated games (steam://rungameid/..., goggalaxy://...) are
    started by the PLATFORM launcher, not by us — the environment set on
    the process we spawn (VNFLIGHT_BRIDGE_URL / VNFLIGHT_SHIM_TOKEN /
    VNFLIGHT_SAVE_SLOT) never reaches the game, so the shim would dial
    the default port tokenless and miss per-slot bridges entirely.  This
    file carries those values through the filesystem. An explicit native
    environment identity takes precedence. Direct executable and SDK launches
    do not write a launch file.

    CLAIM PROTOCOL.  There is exactly ONE such file per game, so two
    launches of the SAME game race: the second write can land inside the
    first game's multi-second Ren'Py boot window, and BOTH shims then read
    the second slot's bridge_url — one bridge sees no game, the other sees
    two.  The file therefore doubles as the serializer.  A shim that adopts
    a file rewrites it with ``claimed_by`` (its pid); this writer waits up
    to *claim_wait* seconds for a fresh, unclaimed file to pick up its
    claim before overwriting it.  Absent, malformed, already-claimed, and
    stale files (see ``_launch_file_awaiting_claim``) never wait.

    *claim_wait* defaults to ``LAUNCH_CLAIM_WAIT``; 0 disables waiting
    (the state is still inspected, so the caller still gets the warning).

    WRITER VS WRITER.  The claim protocol serializes a writer against a
    booting GAME; it does nothing about two WRITERS, which both observe a
    safe state and both write — and a threaded launcher can start slots
    near-simultaneously.  So the whole inspect/wait/write section runs
    under two locks: a per-target ``threading.Lock`` (in-process, covering
    launcher threads) and an OS advisory lock on a persistent file next to the
    target (cross-process, covering two CLIs or a CLI and a launcher).  After waiting for
    the writer lock, a contender re-runs the claim loop against the previous
    writer's now-present fresh file.  Its full *claim_wait* starts only after
    it owns the writer lock, not when it called this function.

    Returns ``(path, warning)``: the written file path (None on failure)
    and a human-readable warning.  Note both can be set at once — waiting
    out the deadline writes anyway and warns — so the warning text is
    written to stand on its own rather than to imply "not written".
    """
    game_dir = _launch_file_game_dir(install_root)
    if game_dir is None:
        where = f" under {install_root}" if install_root else ""
        return None, f"could not locate the game's game/ directory{where}"
    target = game_dir / LAUNCH_FILE_NAME
    wait = max(
        LAUNCH_CLAIM_WAIT if claim_wait is None else float(claim_wait), 0.0
    )
    lock_path = game_dir / (LAUNCH_FILE_NAME + LAUNCH_LOCK_SUFFIX)
    notes: List[str] = []
    with _launch_write_lock(target):
        lock, lock_warning = (_acquire_launch_lockfile(lock_path, wait, timeout=5)
                              if before_write is not None else _acquire_launch_lockfile(lock_path, wait))
        if lock_warning:
            notes.append(lock_warning)
        try:
            if before_write is not None:
                from .credentials import CredentialError
                if lock is None:
                    raise CredentialError("Launch handshake is busy; no file written and no game spawned")
                # Activation checks current ownership under the writer lock,
                # so a concurrent launch cannot pass two stale preflights.
                before_write()
                claim_warning = None
            else:
                claim_warning = _await_launch_claim(target, wait)
            if claim_warning:
                notes.append(claim_warning)
            _prune_stale_launch_receipts(game_dir)
            path, write_warning = _write_launch_payload(
                game_dir,
                target,
                bridge_url,
                shim_token,
                save_slot,
                move_host_pointer,
                launch_id,
                debug=debug,
                debug_logs=debug_logs,
                strict_action_bindings=strict_action_bindings,
                external_links=external_links,
                game_id=game_id,
                save_owner=save_owner,
            )
        finally:
            _release_launch_lockfile(lock, lock_path)
    if write_warning:
        notes.append(write_warning)
    return path, ("; ".join(notes) if notes else None)


def _write_launch_payload(
    game_dir: Path,
    target: Path,
    bridge_url: str,
    shim_token: Optional[str],
    save_slot: Optional[str],
    move_host_pointer: Optional[bool],
    launch_id: Optional[str],
    debug: Optional[bool] = None,
    debug_logs: Optional[str] = None,
    strict_action_bindings: Optional[bool] = None,
    game_id: Optional[str] = None,
    external_links: str = "return",
    save_owner: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """tmp-write + atomic replace of the launch file itself.

    Call only while holding the target's locks (see ``_write_launch_file``).
    """
    payload: Dict[str, Any] = {
        # ALWAYS include the bridge URL (even the default) — a fresh file
        # must fully describe this launch, not depend on leftover env.
        "bridge_url": bridge_url,
        "written_at": time.time(),
    }
    if shim_token:
        payload["shim_token"] = shim_token
    if game_id:
        payload["game_id"] = game_id
    if save_slot:
        payload["save_slot"] = save_slot
    if save_owner is not None:
        from .credentials import validate_save_slot
        # The launcher's slot that owns this launch's saves (shared saves).
        payload["save_owner"] = validate_save_slot(save_owner)
    if move_host_pointer is not None:
        payload["move_host_pointer"] = bool(move_host_pointer)
    if launch_id:
        payload["launch_id"] = launch_id
    if debug is not None:
        payload["debug"] = bool(debug)
    if debug_logs:
        payload["debug_logs"] = str(debug_logs)
    if strict_action_bindings is not None:
        if type(strict_action_bindings) is not bool:
            raise ValueError("strict_action_bindings must be a boolean")
        payload["strict_action_bindings"] = strict_action_bindings
    if external_links not in ("return", "open"):
        raise ValueError("external_links must be return or open")
    payload["external_links"] = external_links
    tmp = _launch_tmp_path(game_dir)
    replaced = False
    try:
        from .credentials import restrict_private_file
        # Create exclusively: never follow a planted temporary-file symlink.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            restrict_private_file(tmp)
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(target))
        replaced = True
    except OSError as exc:
        return None, f"could not write {target}: {exc}"
    finally:
        # Clean up after ANY failure, not just OSError — an unexpected
        # exception must not leave a half-written tmp file behind either.
        if not replaced:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return str(target), None


def _probe_launch_file_writable(
    install_root: Optional[Path],
) -> Optional[str]:
    """Non-destructively verify that a mediated launch can write its handoff."""
    game_dir = _launch_file_game_dir(install_root)
    if game_dir is None:
        where = f" under {install_root}" if install_root else ""
        return f"could not locate the game's game/ directory{where}"
    target = game_dir / LAUNCH_FILE_NAME
    probe = _launch_tmp_path(game_dir)
    replaced = probe.with_name(probe.name + ".replaced")
    # This is an advisory directory/target permission probe, not a handoff
    # writer. Its temp paths are process-unique, so waiting behind the real
    # launch serializer only turns legitimate same-game contention into a
    # false "not writable" result.
    try:
        if target.exists():
            try:
                mode = target.stat().st_mode
            except OSError as exc:
                return f"could not inspect {target}: {exc}"
            if (
                os.name == "nt"
                and (not (mode & stat.S_IWRITE) or not os.access(target, os.W_OK))
            ):
                return f"existing launch file is not writable: {target}"
        with open(probe, "wb") as f:
            f.write(b"{}")
        os.replace(str(probe), str(replaced))
    except OSError as exc:
        return f"could not write in {game_dir}: {exc}"
    finally:
        for path in (probe, replaced):
            try:
                path.unlink()
            except OSError:
                pass
    return None


# ---------------------------------------------------------------------------
# Configuration & game discovery
# ---------------------------------------------------------------------------
#
# Games are configured in ``vnflight.json`` at the project root.
# The config maps game IDs to opaque launch commands so the LLM never
# sees source paths.
#
# Example config:
#
#   {
#     "games": {
#       "echoes_of_tomorrow": {
#         "name": "Echoes of Tomorrow",
#         "launch": "renpy-8.5.2-sdk/renpy.exe echoes_of_tomorrow",
#         "briefing": "echoes_of_tomorrow/game_briefing.md"
#       },
#       "some_steam_game": {
#         "name": "Disco Elysium",
#         "launch": "steam://rungameid/632470",
#         "briefing_text": "An RPG about a detective with amnesia..."
#       }
#     }
#   }
#
# If no config exists, the tool falls back to auto-discovery (scans for
# directories containing ``game/vnflight.rpy`` and Ren'Py SDKs).


def _find_project_root() -> Path:
    """Walk up from this script to find the project root."""
    here = Path(__file__).resolve().parent
    candidates = [here, here.parent, here.parent.parent]
    # Three layouts share this code: the flat release (vnflight.py,
    # vnflight.rpy and vnflight.default.json in one folder), the clone
    # (the artifact under dist/, the shim and template one level up) and
    # the package (src/vnflight, two levels below the root).  Prefer an
    # explicit config across the whole search range, otherwise MCP
    # subprocesses load ``src`` as their root and see no games or timing
    # profiles; then the folder that carries the shim or the template, so
    # a fresh clone resolves its root before vnflight.json exists; then the
    # legacy bridge-directory marker.
    for candidate in candidates:
        if (candidate / CONFIG_FILENAME).exists():
            return candidate
    for candidate in candidates:
        if (candidate / "vnflight.rpy").exists() or (
                candidate / "vnflight.default.json").exists():
            return candidate
    for candidate in candidates:
        if (candidate / "bridge").is_dir():
            return candidate
    return here


def shim_source_path(games_dir: Optional[str] = None) -> Path:
    """The ``vnflight.rpy`` that ships next to this code.

    An explicit ``--games-dir`` that carries its own ``vnflight.rpy`` is a
    full project root and wins, as before.  A config directory without one
    (the released layout: ``vnflight.json`` and games somewhere, the code
    elsewhere) falls back to where the code lives: the directory of the
    single-file ``vnflight.py``, or the checkout root above ``src/vnflight``.
    """
    here = Path(__file__).resolve().parent
    candidates = []
    if games_dir:
        candidates.append(Path(games_dir))
    candidates += [here, here.parent, here.parent.parent]
    for candidate in candidates:
        source = candidate / "vnflight.rpy"
        if source.exists():
            return source
    return (Path(games_dir) if games_dir else _find_project_root()) / "vnflight.rpy"


_CONFIG_NUMBER = (int, float)
_CONFIG_FILE_FIELDS = {
    "games": dict, "profiles": dict, "mods_manifest": str, "mods_snapshot": dict,
    "bridge_script": None,  # Read by companion tools sharing this file; core ignores it.
    # Default seconds of flowing story per act()/wait() (handlers._story_window).
    "story_window_seconds": _CONFIG_NUMBER,
}
_CONFIG_GAME_FIELDS = {
    **dict.fromkeys(("name", "launch", "isolated_launch", "game_dir", "briefing",
                     "briefing_text", "default_profile", "debug_logs", "adapters",
                     "handoff", "isolated_handoff", "external_links"), str),
    **dict.fromkeys(("debug", "always_on", "move_host_pointer", "infer_endings",
                     "multi_instance", "strict_action_bindings"), bool),
    "mods": list, "install_shim_flags": list,
    "story_window_seconds": _CONFIG_NUMBER,
    # Companion tools that share this file own these values; core only
    # recognizes the names so a shared file still passes strict validation.
    **dict.fromkeys(("overlay", "default_hints", "hint_sets", "journal", "journal_scope")),
    # False when the game disables rollback (Roadwarden), so a tool that writes
    # the agent's prompt can say rewind is unavailable before it is needed.
    "rewind": bool,
}


def _config_validation_error(config: dict) -> Optional[str]:
    """Validate file-owned fields; runtime registries validate profile values."""
    if not isinstance(config, dict):
        return "expected a JSON object"

    def fields(row, schema, prefix=""):
        for key, value in row.items():
            if key.startswith("_"):
                continue  # Explicit comments/metadata, never active settings.
            field = prefix + key
            if key not in schema:
                return f"{field}: unknown configuration field"
            expected = schema[key]
            if expected is _CONFIG_NUMBER:
                # type() keeps true/false out; NaN and infinity are not seconds.
                if type(value) not in expected or not math.isfinite(value):
                    return f"{field} must be a number"
            elif expected is not None and type(value) is not expected:
                description = {str: "a string", bool: "a boolean (true or false)",
                               list: "a list", dict: "an object"}[expected]
                return f"{field} must be {description}"
        return None

    error = fields(config, _CONFIG_FILE_FIELDS)
    if error:
        return error
    for section in ("games", "profiles"):
        for name, entry in config.get(section, {}).items():
            if name.startswith("_"):
                continue  # Disabled examples are not live games/profiles.
            prefix = f"{section}.{name}"
            if not isinstance(entry, dict):
                return f"{prefix} must be an object"
            if section == "profiles":
                if name == "default":
                    # set_profile("default") restores engine defaults; a
                    # profile with that name would silently never apply.
                    return "profiles.default is reserved for restoring engine defaults; rename the profile"
                continue  # Adapter settings and supported value coercion are runtime-owned.
            error = fields(entry, _CONFIG_GAME_FIELDS, prefix + ".")
            if error:
                return error
            for key in ("handoff", "isolated_handoff"):
                if key in entry and entry[key] not in ("environment", "launch_file"):
                    return f"{prefix}.{key} must be environment or launch_file"
            if "external_links" in entry and entry["external_links"] not in ("return", "open"):
                return f"{prefix}.external_links must be return or open"
            if any(flag not in ("--always-on", "--no-mods")
                   for flag in entry.get("install_shim_flags", [])):
                return (f"{prefix}.install_shim_flags must be a list containing only "
                        "--always-on and --no-mods")
    if "mods_snapshot" in config:
        return fields(config["mods_snapshot"], {"url": str, "sha256": str}, "mods_snapshot.")
    return None


def _config_json_pairs(pairs):
    """Reject duplicate keys: last-wins could silently weaken a policy."""
    result = {}
    for key, value in pairs:
        if key in result and not key.startswith("_"):  # "_" keys are comments
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _load_config_with_error(
    games_dir: Optional[str] = None,
) -> Tuple[Optional[dict], Optional[str]]:
    """Load ``vnflight.json``.

    Returns (config, error).  ``error`` is set when the config file exists
    but could not be read/parsed, or its core fields are invalid.
    Callers surface it instead of quietly proceeding without the configuration.
    """
    root = Path(games_dir) if games_dir else _find_project_root()
    config_path = root / CONFIG_FILENAME
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8-sig") as f:
                config = json.load(f, object_pairs_hook=_config_json_pairs)
            error = _config_validation_error(config)
            if error:
                return None, f"{config_path}: {error}"
            return config, None
        except (ValueError, OSError) as exc:
            return None, f"{config_path}: {exc}"
    return None, None


def _load_config(games_dir: Optional[str] = None) -> Optional[dict]:
    """Load an existing config; only a missing file permits auto-discovery."""
    config, error = _load_config_with_error(games_dir)
    if error:
        raise ValueError(error)
    return config


# ---------------------------------------------------------------------------
# Game adapters ("mods"): explicit list, or a mods-repo manifest
# ---------------------------------------------------------------------------

MODS_MANIFEST_KEY = "mods_manifest"
MODS_SNAPSHOT_KEY = "mods_snapshot"


def pinned_mods_snapshot(config: Optional[dict]) -> Optional[Tuple[str, str]]:
    """The (url, sha256) pinned under the top-level ``mods_snapshot`` key.

    The template ships the snapshot a release was tested with.  Only
    ``fetch-mods`` reads it, and only when run without explicit
    arguments; nothing downloads it implicitly.  ``None`` when the key is
    missing or malformed (callers say which key to fix).
    """
    entry = (config or {}).get(MODS_SNAPSHOT_KEY)
    if not isinstance(entry, dict):
        return None
    url = entry.get("url")
    digest = entry.get("sha256")
    if not isinstance(url, str) or not isinstance(digest, str):
        return None
    url, digest = url.strip(), digest.strip().lower()
    if not url or not digest:
        return None
    return url, digest


class ModResolution:
    """Where a game's adapters come from and what they are.

    ``entries``: ``[{"source": Path, "target": str, "label": str,
    "sha256": Optional[str]}]`` ready to install/compare.
    ``origin``: ``"explicit"`` (the game entry's own ``mods`` list),
    ``"manifest"`` (the mods-repo manifest named by the top-level
    ``mods_manifest`` key) or ``"none"``.
    ``problems``: human-readable reasons for entries that could NOT be
    resolved (malformed entry, missing file, manifest unreadable, sha256
    mismatch).  Callers decide whether a problem blocks (install-shim) or
    is reported and skipped (the fail-open stale-shim check).
    """

    def __init__(self, origin: str, entries: List[dict], problems: List[str],
                 manifest_path: Optional[Path] = None):
        self.origin = origin
        self.entries = entries
        self.problems = problems
        self.manifest_path = manifest_path

    def summary(self) -> str:
        n = len(self.entries)
        noun = "adapter" if n == 1 else "adapters"
        if self.origin == "explicit":
            base = f"{n} {noun} (config)"
        elif self.origin == "manifest":
            base = f"{n} {noun} (manifest)"
        else:
            base = "no adapters"
        if self.problems:
            # Say what the problem is; a bare count sends the user to
            # install-shim just to read the reason.
            base += f", {len(self.problems)} problem(s): " + "; ".join(self.problems)
        return base


def _resolve_manifest_path(config: dict, root: Path) -> Optional[Path]:
    raw = (config or {}).get(MODS_MANIFEST_KEY)
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw.strip()).expanduser()
    if not p.is_absolute():
        p = root / p
    return p


def _explicit_adapter_metadata(source: Path, configured_manifest: Optional[Path]) -> Optional[dict]:
    """An explicit file selection retains that file's manifest API contract.

    Published adapters live beside manifest.json or one directory below it.
    Match the actual source path, never a game name or an installation target.
    """
    from .mod_fetch import ADAPTER_FILE_RE, check_manifest_version
    paths = [configured_manifest, source.parent / 'manifest.json', source.parent.parent / 'manifest.json']
    matches = []
    seen = set()
    for path in paths:
        if path is None or path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            manifest = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError(f'Cannot read adapter manifest {path}: {exc}') from exc
        if path == configured_manifest or isinstance(manifest, dict) and 'manifest_version' in manifest:
            # The configured manifest, or any that declares a version, is an
            # adapter manifest: one of another version may state its
            # contracts differently, so never read it as this version.
            try:
                check_manifest_version(manifest)
            except ValueError as exc:
                raise ValueError(f'mods manifest {path}: {exc}') from None
        games = manifest.get('games', {}) if isinstance(manifest, dict) else {}
        if not isinstance(games, dict):
            continue  # A neighbouring, unrelated manifest is not an adapter contract.
        for game in games.values():
            if not isinstance(game, dict) or not isinstance(game.get('mods', []), list):
                continue
            for entry in game.get('mods', []):
                if not isinstance(entry, dict):
                    continue
                name = entry.get('file')
                if isinstance(name, str) and ADAPTER_FILE_RE.fullmatch(name):
                    if (path.parent / name).resolve() == source.resolve():
                        matches.append(dict(entry, _manifest_path=path))
    if not matches:
        return None
    contracts = {(entry.get('requires_shim_api', 1), entry.get('sha256')) for entry in matches}
    if len(contracts) != 1:
        raise ValueError(f'Conflicting adapter contracts for {source}')
    return matches[0]


def resolve_game_mods(config: Optional[dict], game_id: str, game_cfg: dict,
                      root: Path, *, shim_path: Optional[Path] = None,
                      warn_legacy: bool = False) -> ModResolution:
    """Resolve a game's adapters.

    Order: a ``mods`` key on the game entry wins as written (an empty list
    means "none", the manifest is not consulted). Explicit sources retain
    matching manifest API requirements and hashes. Without a ``mods`` key,
    the manifest named by the top-level ``mods_manifest`` (absolute, or
    relative to ``vnflight.json``; never a URL) supplies the files for the
    game id, or for the id named by the entry's ``adapters`` key (so a
    second config entry for the same game reuses one manifest entry).
    Manifest files are verified against their sha256 before use; a mismatch
    or a missing file is a problem, not an install.
    """
    game_cfg = game_cfg or {}
    problems: List[str] = []
    entries: List[dict] = []
    targets = set()

    def add_entry(entry):
        # Adapter installations must also remain unambiguous on filesystems
        # that fold case. Check both manifest and explicit-list paths here.
        target = entry['target'].casefold()
        if target in targets:
            problems.append(f"duplicate adapter target for {game_id!r}: {entry['target']!r}")
            return
        targets.add(target)
        entries.append(entry)

    if "mods" in game_cfg:
        raw_mods = game_cfg.get("mods")
        if not isinstance(raw_mods, list):
            # Only an explicit [] means "no adapters"; null would otherwise
            # remove the installed ones as obsolete.
            return ModResolution("explicit", [], [f"'mods' for {game_id!r} is not a list"])
        for mod in raw_mods:
            if not isinstance(mod, dict):
                problems.append(f"malformed mod entry for {game_id!r}: {mod!r}")
                continue
            source = mod.get("source")
            target = mod.get("target")
            if not isinstance(target, str) or not re.fullmatch(r"vnf_[A-Za-z0-9_-]+\.rpy", target):
                problems.append(f"mod with invalid target for {game_id!r}: {target!r}")
                continue
            if not isinstance(source, str) or not source.strip():
                problems.append(f"mod {target!r} for {game_id!r} has no source")
                continue
            src = Path(source).expanduser()
            if not src.is_absolute():
                src = root / src
            from .mod_fetch import validate_shim_api
            expected = None
            try:
                metadata = _explicit_adapter_metadata(src, _resolve_manifest_path(config or {}, root))
                shim = shim_path or shim_source_path(str(root))
                if metadata is not None:
                    validate_shim_api(metadata, shim, warn_legacy=warn_legacy)
                    expected = metadata.get('sha256')
                    if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected):
                        raise ValueError('Matching adapter manifest requires a full SHA-256 digest')
                    if hashlib.sha256(src.read_bytes()).hexdigest().lower() != expected.lower():
                        raise ValueError(f'Adapter {source!r} does not match the manifest sha256')
                if metadata is None or 'requires_shim_api' in mod:
                    validate_shim_api(mod, shim, warn_legacy=warn_legacy)
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                problems.append(f"adapter for {game_id!r}: {exc}")
                continue
            add_entry({"source": src, "target": target, "label": source,
                            "sha256": expected,
                            "manifest_path": metadata.get('_manifest_path') if metadata else None})
        return ModResolution("explicit", entries, problems)

    manifest_path = _resolve_manifest_path(config or {}, root)
    if manifest_path is None:
        if "adapters" in game_cfg:
            # A selector without a manifest names nothing; installing would
            # remove the installed adapters as obsolete.
            return ModResolution("manifest", [], [
                f"'adapters' for {game_id!r} needs a top-level 'mods_manifest'"])
        return ModResolution("none", [], [])

    selector = game_cfg.get("adapters")
    if "adapters" in game_cfg and (not isinstance(selector, str) or not selector.strip()):
        return ModResolution("manifest", [], [f"'adapters' for {game_id!r} must name a manifest game id"],
                             manifest_path)
    key = selector if "adapters" in game_cfg else game_id
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"),
                              object_pairs_hook=_config_json_pairs)
    except FileNotFoundError:
        return ModResolution("manifest", [], [f"mods manifest not found: {manifest_path}"],
                             manifest_path)
    except (OSError, ValueError) as exc:
        return ModResolution("manifest", [], [f"mods manifest unreadable: {manifest_path}: {exc}"],
                             manifest_path)
    from .mod_fetch import check_manifest_version
    try:
        # Before anything is derived from it: an unknown format is not
        # "no adapters", and installing would remove the installed ones.
        check_manifest_version(manifest)
    except ValueError as exc:
        return ModResolution("manifest", [], [f"mods manifest {manifest_path}: {exc}"], manifest_path)
    games = manifest.get("games")
    if not isinstance(games, dict):
        # A malformed manifest is not "no adapters": installing would remove
        # the installed ones as obsolete.
        return ModResolution("manifest", [], [f"mods manifest has no 'games' object: {manifest_path}"],
                             manifest_path)
    entry = games.get(key)
    if key in games and not isinstance(entry, dict):
        return ModResolution("manifest", [], [f"mods manifest entry for {key!r} is not an object"],
                             manifest_path)
    if not isinstance(entry, dict):
        if "adapters" in game_cfg:
            # An explicit selector naming nothing is a broken config, not
            # "no adapters": installing would remove the real ones.
            return ModResolution("manifest", [], [
                f"'adapters' for {game_id!r} names {key!r}, which the mods manifest does not list"],
                manifest_path)
        # Not listed: a game the manifest does not know is simply a game
        # without adapters.
        return ModResolution("none", [], [], manifest_path)
    if not isinstance(entry.get("mods"), list):
        # Same rule as fetch-mods: a missing or null list is a broken entry,
        # not "no adapters"; installing would remove the installed ones.
        return ModResolution("manifest", [], [
            f"mods manifest entry for {key!r} needs a 'mods' list ([] for no adapters)"],
            manifest_path)
    for mod in entry["mods"]:
        if not isinstance(mod, dict):
            problems.append(f"malformed manifest entry for {key!r}: {mod!r}")
            continue
        from .mod_fetch import validate_shim_api
        try:
            validate_shim_api(mod, shim_path or shim_source_path(str(root)), warn_legacy=warn_legacy)
        except (OSError, ValueError) as exc:
            problems.append(f"adapter for {key!r}: {exc}")
            continue
        name = mod.get("file")
        target = mod.get("target")
        expected = mod.get("sha256")
        # Same rule as fetch-mods: a plain name or one folder level; never
        # "..", absolute or backslash paths.
        from .mod_fetch import ADAPTER_FILE_RE
        if not isinstance(name, str) or not ADAPTER_FILE_RE.fullmatch(name):
            problems.append(f"manifest entry for {key!r} has an invalid file name: {name!r}")
            continue
        if not isinstance(target, str) or not re.fullmatch(r"vnf_[A-Za-z0-9_-]+\.rpy", target):
            problems.append(f"manifest entry {name!r} for {key!r} has an invalid target: {target!r}")
            continue
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            problems.append(f"manifest entry {name!r} requires a full SHA-256 digest")
            continue
        src = manifest_path.parent / name
        if not src.exists():
            problems.append(f"adapter {name!r} listed for {key!r} is missing next to the manifest ({src})")
            continue
        if isinstance(expected, str) and expected.strip():
            actual = hashlib.sha256(src.read_bytes()).hexdigest()
            if actual.lower() != expected.strip().lower():
                problems.append(
                    f"adapter {name!r} for {key!r} does not match the manifest "
                    f"(sha256 {actual[:12]}... vs manifest {expected.strip()[:12]}...); "
                    "refusing to install it"
                )
                continue
        add_entry({"source": src, "target": target,
                        "label": f"{manifest_path.name}:{name}",
                        "manifest_path": manifest_path,
                        "sha256": expected if isinstance(expected, str) else None})
    return ModResolution("manifest", entries, problems, manifest_path)


def describe_game_mods(config: Optional[dict], game_id: str, game_cfg: dict,
                       root: Path) -> str:
    """One line for ``games``: where the adapters come from."""
    try:
        return resolve_game_mods(config, game_id, game_cfg, root).summary()
    except Exception as exc:  # noqa: BLE001 - listing must never fail on mods
        return f"adapters: error ({exc})"


def _briefing_summary(text: str) -> str:
    """The first non-heading line of a briefing, as a listing's short description."""
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:100]
    return ""


def _read_briefing_file(path: Path) -> Tuple[str, Optional[str]]:
    """(text, problem) of an optional briefing file.

    An unreadable briefing (not UTF-8, no permission, a folder) is its own
    game's problem: it comes back as that game's briefing_error instead of
    failing discovery, which would hide every other game.
    """
    try:
        return path.read_text(encoding="utf-8"), None
    except UnicodeDecodeError:
        return "", "The briefing file {} is not valid UTF-8; save it as UTF-8.".format(path)
    except OSError as exc:
        return "", "The briefing file {} could not be read ({}).".format(
            path, exc.strerror or type(exc).__name__)


def _read_briefing(root: Path, game_cfg: dict) -> Tuple[bool, str, str, Optional[str]]:
    """
    Read briefing text for a game entry.

    Returns (has_briefing, full_text, short_description, problem).
    """
    # Inline briefing text takes priority.
    inline = game_cfg.get("briefing_text", "")
    if inline:
        return True, inline, _briefing_summary(inline), None

    # Path-based briefing.
    briefing_rel = game_cfg.get("briefing", "")
    if briefing_rel:
        briefing_path = root / briefing_rel
        if briefing_path.exists():
            text, problem = _read_briefing_file(briefing_path)
            if problem:
                return False, "", "", problem
            return True, text, _briefing_summary(text), None

    return False, "", "", None


# Game-entry keys (vnflight.json "games" values) that map to bridge-side
# GameState runtime config, pushed via POST /config after the game connects.
# This is THE lookup for per-game bridge config — the CLI launch path
# (launch_game below) and any other launcher go through
# extract_bridge_config so the key list lives in exactly one place.
BRIDGE_CONFIG_KEYS: Tuple[str, ...] = ("infer_endings",)

OPERATOR_SETTING_REASONS = {
    "strict_action_bindings": "launch-only operator policy",
    "external_links": "launch-only operator policy",
}


def resolve_operator_policy(config: dict, game_cfg: dict, *, validate=True) -> dict:
    """Resolve launch-only policy, with explicit game values overriding profiles.

    The file loader validates game-entry fields. Discovery may defer inherited
    profile-policy validation so an unrelated invalid profile cannot prevent
    listing or launching a valid game. Launchers must use the default validation.
    """
    strict = _operator_binding_policy(config, game_cfg)
    if validate and type(strict) is not bool:
        raise ValueError("strict_action_bindings must be a boolean")
    external = _operator_setting(config, game_cfg, "external_links", "return")
    if validate and external not in ("return", "open"):
        raise ValueError("external_links must be return or open")
    return {"strict_action_bindings": strict, "external_links": external}


def playback_profile_settings(settings: dict) -> dict:
    """Copy playback settings without launch-only operator policy."""
    return {key: value for key, value in settings.items()
            if key not in OPERATOR_SETTING_REASONS}


def _operator_binding_policy(config: dict, game_cfg: dict):
    """Launch-local policy from the operator's game/default-profile config."""
    return _operator_setting(config, game_cfg, "strict_action_bindings", False)


def _operator_setting(config: dict, game_cfg: dict, name, default):
    if name in game_cfg:
        return game_cfg[name]
    if not game_cfg.get("default_profile"):
        return default
    profiles = config.get("profiles") or {}
    if not isinstance(profiles, dict):
        return profiles  # Selected launch validation rejects; listing stays usable.
    profile = profiles.get(game_cfg["default_profile"], {})
    return profile.get(name, default) if isinstance(profile, dict) else profile


def extract_bridge_config(game_cfg: dict) -> dict:
    """Return the bridge-side config overrides present in a game entry.

    e.g. ``"infer_endings": false`` turns off the generic inferred ending
    for a game whose title returns are not endings; ``true`` keeps it on
    even when the adapter declares its own ending events.
    """
    return {k: game_cfg[k] for k in BRIDGE_CONFIG_KEYS if k in game_cfg}


def discover_games(games_dir: Optional[str] = None) -> List[dict]:
    """
    Discover available games.

    First checks ``vnflight.json`` for explicit entries.  Falls back
    to scanning for directories containing ``game/vnflight.rpy``.
    """
    root = Path(games_dir) if games_dir else _find_project_root()
    config = _load_config(games_dir)

    games: List[dict] = []

    if config and "games" in config:
        # ---- Config-based discovery ----
        for game_id, game_cfg in config["games"].items():
            # The template carries a string-valued "_comment" under games
            # and "_example_*" entries: neither is a game.  A string
            # entry used to crash the listing ('str' has no .get).
            if not isinstance(game_cfg, dict) or str(game_id).startswith("_"):
                continue
            has_briefing, briefing, short_desc, briefing_error = _read_briefing(root, game_cfg)
            games.append(
                {
                    "id": game_id,
                    "name": game_cfg.get("name", game_id),
                    "launch_cmd": game_cfg.get("launch", ""),
                    "isolated_launch": game_cfg.get("isolated_launch"),
                    "handoff": game_cfg.get("handoff"),
                    "isolated_handoff": game_cfg.get("isolated_handoff"),
                    "game_dir": game_cfg.get("game_dir"),
                    # Optional per-game shim diagnostics: debug (bool) turns
                    # on the shim's command/action log; debug_logs is the
                    # directory it writes bounded log files into (default:
                    # the game's own directory). A launch may override debug.
                    "debug": game_cfg.get("debug"),
                    "debug_logs": game_cfg.get("debug_logs"),
                    # None: VNFLIGHT_MOVE_HOST_POINTER, else the shim default.
                    "move_host_pointer": game_cfg.get("move_host_pointer"),
                    **resolve_operator_policy(config, game_cfg, validate=False),
                    "has_briefing": has_briefing,
                    "briefing": briefing,
                    "short_desc": short_desc,
                    **({"briefing_error": briefing_error} if briefing_error else {}),
                    "bridge_config": extract_bridge_config(game_cfg),
                    # Where the adapters come from: the entry's own mods
                    # list, the mods-repo manifest, or none.
                    "mods": describe_game_mods(config, game_id, game_cfg, root),
                    "_source": "config",
                }
            )
    else:
        # ---- Auto-discovery fallback ----
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            marker = entry / "game" / "vnflight.rpy"
            if not marker.exists():
                continue

            briefing = ""
            short_desc = ""
            has_briefing = False
            briefing_error = None
            briefing_path = entry / "game_briefing.md"
            if briefing_path.exists():
                briefing, briefing_error = _read_briefing_file(briefing_path)
                has_briefing = briefing_error is None
                short_desc = _briefing_summary(briefing)

            # Build a default launch command from auto-detected SDK.
            launch_cmd = _build_auto_launch_cmd(root, str(entry))

            games.append(
                {
                    "id": entry.name,
                    "name": entry.name,
                    "launch_cmd": launch_cmd,
                    "has_briefing": has_briefing,
                    "briefing": briefing,
                    "short_desc": short_desc,
                    **({"briefing_error": briefing_error} if briefing_error else {}),
                    "_source": "auto",
                }
            )

    return games


def _build_auto_launch_cmd(root: Path, game_path: str) -> str:
    """Build a launch command string from auto-detected SDK + game path."""
    sdks = _discover_sdks(root)
    if not sdks:
        return ""
    sdk = sdks[0]
    exe = sdk["exe"]
    # Build a command relative to root if possible.
    try:
        rel_exe = os.path.relpath(exe, root)
        rel_game = os.path.relpath(game_path, root)
    except ValueError:
        rel_exe = exe
        rel_game = game_path
    if IS_WINDOWS:
        return subprocess.list2cmdline([rel_exe, rel_game])
    import shlex
    return shlex.join([rel_exe, rel_game])


def _discover_sdks(root: Path) -> List[dict]:
    """Scan for Ren'Py SDKs (directories matching renpy-*-sdk/)."""
    sdks: List[dict] = []

    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        match = re.fullmatch(r"renpy-([0-9]+(?:\.[0-9]+)*)-sdk", entry.name)
        if not match:
            continue

        exe = entry / ("renpy.exe" if IS_WINDOWS else "renpy.sh")
        if not exe.exists():
            exe = entry / "renpy.py"
            if not exe.exists():
                continue

        version = match.group(1)

        sdks.append(
            {
                "path": str(entry),
                "exe": str(exe),
                "version": version,
                "name": entry.name,
            }
        )

    sdks.sort(key=lambda s: tuple(int(part) for part in s["version"].split(".")), reverse=True)
    return sdks






# ---------------------------------------------------------------------------
# Process management (launch / stop)
# ---------------------------------------------------------------------------


def _is_process_alive(pid: int) -> bool:
    """Uncertain liveness must never authorize reaping or duplicate launch."""
    return pid_state(pid) != "dead"


def _launch_subprocess(
    cmd: List[str],
    cwd: Optional[str] = None,
    log_file: Optional[str] = None,
    extra_env: Optional[Dict[str, str]] = None,
    environment: Optional[Dict[str, str]] = None,
    enable_shim: bool = True,
    on_spawn=None,
    retain=None,
) -> Tuple[Optional[int], str]:
    """
    Launch a subprocess detached from the current terminal.

    *retain*, a list, receives the Popen object: while the caller keeps it
    (never polled), the child's PID cannot name another process.

    If *log_file* is given, stdout and stderr are redirected there.
    Otherwise output goes to ``os.devnull`` opened as a real file
    descriptor (more reliable than ``subprocess.DEVNULL`` on Windows
    when combined with ``CREATE_NEW_PROCESS_GROUP``).

    Returns (pid_or_None, error_message).
    """
    fh = None
    proc = None
    try:
        # Windows resolves argv[0] in the parent's directory, not Popen's cwd.
        # Preserve PATH lookup when the configured directory has no such file.
        if IS_WINDOWS and cwd and cmd and not os.path.isabs(cmd[0]):
            executable = Path(cwd) / cmd[0]
            if executable.is_file():
                cmd = [os.path.abspath(executable), *cmd[1:]]
        if log_file:
            from .log_retention import note_owned_log, prune_owned_logs
            os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
            prune_owned_logs(os.path.dirname(log_file) or ".")
            fh: Any = open(log_file, "w", encoding="utf-8")
            # Register after creation, including diagnostics from failed spawns.
            note_owned_log(log_file, handle=fh)
        else:
            fh = open(os.devnull, "w")

        # Pass environment variable to enable the shim
        from .credentials import game_base_environment
        env = game_base_environment(os.environ) if environment is None else dict(environment)
        # The game never needs a bridge credential (the shim authenticates
        # with its launch-file token); don't hand the caller's to game code.
        env.pop("VNFLIGHT_TOKEN", None)
        if enable_shim:
            env["VNFLIGHT_ENABLED"] = "1"
        if extra_env:
            env.update(extra_env)
        if not enable_shim:
            env = {key: value for key, value in env.items()
                   if not key.upper().startswith('VNFLIGHT_')}

        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": fh,
            "stderr": fh,
            "close_fds": True,
            "env": env,
        }
        if cwd:
            kwargs["cwd"] = cwd
        if IS_WINDOWS:
            # Both flags are needed for true detachment on Windows:
            # CREATE_NEW_PROCESS_GROUP prevents Ctrl+C propagation,
            # DETACHED_PROCESS prevents the child from dying when the
            # parent's console/shell session ends.
            DETACHED_PROCESS = 0x00000008
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS  # type: ignore[attr-defined]
            )
        else:
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **kwargs)
        if retain is not None:
            retain.append(proc)
        if on_spawn is not None:
            from .process_ownership import capture_spawned_process
            try:
                record = capture_spawned_process(proc)
            except (OSError, ValueError):
                record = None  # Never acquire authority later from the bare PID.
            on_spawn(record)
        return proc.pid, ""
    except FileNotFoundError as exc:
        if proc is not None:
            raise  # An ownership-file failure is not an executable failure.
        # The OS text is localized and names nothing; say which
        # executable was asked for.
        return None, f"executable not found: '{cmd[0]}' ({exc})"
    except Exception as exc:
        if proc is not None:
            # Spawn succeeded; a failed ownership write is uncertain, never
            # permission to cancel a reservation as though nothing started.
            raise
        return None, f"could not start '{cmd[0]}': {exc}"
    finally:
        if fh is not None:
            fh.close()


def _runtime_log_dir(root: Path) -> Path:
    """Directory for bridge/game stdout logs.

    Project checkouts keep logs under ``<root>/bridge/logs`` as before.
    When root fell back to the package directory (pip install into
    site-packages, no project around), route logs to the per-user data
    dir instead of writing next to the package.
    """
    try:
        if root.resolve() == _package_dir():
            return user_data_dir() / "logs"
    except OSError:
        pass
    return root / "bridge" / "logs"


def _protocol_launch_url(launch_cmd: str) -> Optional[str]:
    """A protocol handoff is one URL, never an executable with URL arguments."""
    value = launch_cmd.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    # Two or more scheme characters distinguish a URI from a Windows drive.
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]+://[^\s\"']+", value):
        return value
    return None


def _open_windows_protocol_url(launch_cmd: str) -> None:
    """Ask Windows to open one URL without passing it through a command shell.

    A successful handoff supplies no game PID. The claiming shim establishes
    process ownership later, just as it does for other store launches.
    """
    url = _protocol_launch_url(launch_cmd)
    if url is None:
        raise ValueError("Protocol launch requires one complete URL")
    # ShellExecute has no environment argument. Run it in a short-lived child
    # with a scrubbed copy, never mutate this multithreaded process environment.
    # No credential or session path appears in argv; the shim uses its handshake.
    from .launch_isolation import launch_environment
    environment = launch_environment(launch_cmd, os.environ)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", "import os,sys; os.startfile(sys.argv[1])", url],
            env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        # Handoff may already have happened. Preserve the owner's cleanup record.
        raise
    if result.returncode:
        raise OSError("Windows protocol handler refused the launch")


def _parse_launch_cmd(launch_cmd: str) -> List[str]:
    """
    Parse a launch command string into a list of arguments.

    Handles quoted arguments and protocol URLs (e.g., steam://, goggalaxy://).
    """
    if not launch_cmd:
        return []

    # Steam URLs or other protocol handlers.
    protocol_url = _protocol_launch_url(launch_cmd)
    if protocol_url is not None:
        if IS_WINDOWS:
            # Parsing never creates a shell command. Session launch dispatches
            # this through _open_windows_protocol_url instead of Popen.
            return [protocol_url]
        elif platform.system() == "Darwin":
            return ["open", protocol_url]
        else:
            return ["xdg-open", protocol_url]

    # Split respecting quotes.  POSIX-mode shlex treats a backslash as an
    # escape, which silently mangles Windows paths ("C:\\Games\\x" ->
    # "C:Gamesx"); on Windows split the way the started program will.
    if IS_WINDOWS:
        return split_windows_command_line(launch_cmd)
    import shlex

    try:
        return shlex.split(launch_cmd)
    except ValueError:
        return launch_cmd.split()


def split_windows_command_line(command: str, *, strict: bool = False) -> List[str]:
    """Split a command line by the CommandLineToArgvW rules.

    The program name ends at whitespace, or at its closing quote when quoted,
    with no backslash processing. In later arguments, 2n backslashes before
    a quote are n backslashes and the quote toggles quoting; 2n+1 are n
    backslashes and a literal quote; other backslashes are literal. A run of
    quotes emits a literal quote for every third (so ``""`` inside quotes is
    a literal quote that also ends the quoting). Single quotes are literal,
    so ``--savedir="C:\\a b\\saves"`` and ``C:\\O'Brien\\game.exe`` stay
    whole. Mirrors Wine's shell32 implementation, quote counting included.

    ``strict`` refuses (ValueError) a quote left open at the end, which
    CommandLineToArgvW accepts: the process census treats such a command
    line as malformed, so its process stays unknown.
    """
    text = command.lstrip(" \t")
    if not text:
        return []
    args = []
    index, length = 0, len(text)
    if text[0] == '"':
        end = text.find('"', 1)
        if end < 0 and strict:
            raise ValueError("No closing quotation")
        end = length if end < 0 else end
        args.append(text[1:end])
        index = end + 1
    else:
        while index < length and text[index] not in " \t":
            index += 1
        args.append(text[:index])
    while True:
        while index < length and text[index] in " \t":
            index += 1
        if index >= length:
            return args
        current, quotes = [], 0  # quotes: 0 outside, 1 inside a quoted part
        while index < length and (quotes or text[index] not in " \t"):
            char = text[index]
            if char == "\\":
                run = index
                while index < length and text[index] == "\\":
                    index += 1
                count = index - run
                if index >= length or text[index] != '"':
                    current.append("\\" * count)
                    continue
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')  # escaped quote
                else:
                    quotes += 1
            elif char == '"':
                quotes += 1
            else:
                current.append(char)
                index += 1
                continue
            index += 1
            while index < length and text[index] == '"':
                quotes += 1
                if quotes == 3:
                    current.append('"')
                    quotes = 0
                index += 1
            if quotes == 2:
                quotes = 0
        if quotes and strict:
            raise ValueError("No closing quotation")
        args.append("".join(current))


def launch_game(game_id, bridge_url, games_dir, fast_forward, auto_advance, client_state,
                connect_timeout=None, replace=True, save_slot=None, token=None,
                reservation_token=None, diagnostics=None, debug=None, replacement_token=None,
                session_runtime=None, runtime_factory=None):
    from .session_runtime import open_session, launch_in_session, prepare_session_launch
    from .credentials import CredentialError
    if any(value is not None for value in (token, reservation_token, replacement_token)):
        raise CredentialError("Raw launch tokens are retired; use a provisioned credential session")
    try:
        prepared = prepare_session_launch(game_id, games_dir, connect_timeout, isolated=bool(save_slot))
    except CredentialError as exc:
        return False, str(exc), None
    runtime = session_runtime or (runtime_factory() if runtime_factory else open_session(bridge_url=bridge_url, create=True))
    launch_details = diagnostics if diagnostics is not None else {}

    def replaced_note(result):
        # Launching a game this session is already running quits that copy.
        ok, message, slot = result
        notes = ["Stopped the earlier run of '{}' (slot {}); its unsaved progress is gone.".format(
            row['game_id'], row['slot_id']) for row in launch_details.get('replaced', ())]
        return (ok, "\n".join([message] + notes), slot) if notes else result
    try:
        return replaced_note(launch_in_session(runtime, game_id, games_dir, client_state,
            fast_forward=fast_forward, auto_advance=auto_advance, connect_timeout=connect_timeout,
            replace=replace, save_slot=save_slot, diagnostics=launch_details, debug=debug, prepared=prepared))
    except Exception as exc:
        from .session_runtime import StopIncomplete, stop_incomplete_result
        if isinstance(exc, StopIncomplete) and not launch_details.get('partial_launch'):
            # Replacing the prior game stopped short: the same phase-tagged
            # result as launch's MCP pre-stop, and nothing new was launched.
            prior = stop_incomplete_result(exc)
            launch_details['prior_stop'] = prior
            return False, "Did not launch the new game. " + prior["error"], None
        if launch_details.get('partial_launch'):
            return replaced_note((False, str(exc), launch_details['slot_id']))
        if launch_details.get('replaced') and isinstance(exc, (CredentialError, OSError)):
            # The earlier run was quit before this launch failed: say both.
            raise CredentialError(replaced_note((False, str(exc), None))[1]) from exc
        raise


def stop_game(bridge_url, client_state, *, bridge_only=False, session_runtime=None):
    from .session_runtime import open_session, stop_session_bridge
    from .credentials import CredentialError
    if not bridge_only:
        raise CredentialError("Specify a reservation; stop-all is not supported")
    runtime = session_runtime or open_session(bridge_url=bridge_url)
    stop_session_bridge(runtime)
    return True, "Stopped owned bridge"


def generate_prompt(game: dict, games_dir: Optional[str] = None) -> str:
    """Generate a system prompt for an LLM agent playing a game."""
    briefing = game.get("briefing", "").strip()
    game_id = game.get("id", "unknown")
    game_name = game.get("name", game_id)

    lines = [
        f'You are about to play "{game_name}", a Ren\'Py visual novel.',
        "",
    ]

    if briefing:
        lines.append(briefing)
        lines.append("")

    lines.extend(
        [
            "## Instructions",
            "",
            "You are playing this visual novel using the `vnflight.py` command-line tool.",
            "Your available commands are:",
            "",
            "  python vnflight.py wait            — Read the story until a choice, text prompt or screen needs you",
            "  python vnflight.py act <N|label>   — Pick a choice or screen button, then read on",
            "  python vnflight.py input <text>    — Answer a text prompt",
            "  python vnflight.py state           — The current screen, its choices and the status line",
            "  python vnflight.py info [NODE]     — Stats, inventory and other game information",
            "  python vnflight.py back / back_all — Close the open menu or panel / all of them",
            "  python vnflight.py advance         — One dialogue step",
            "  python vnflight.py rewind          — Step back one line; repeat to undo a choice",
            "  python vnflight.py save / load     — Quick save / load the newest quick save (--name NAME for a named one)",
            "  python vnflight.py adjust <N> <position> — Set a slider listed under SLIDERS",
            "  python vnflight.py drag <SOURCE> --to <TARGET> — Drag a listed item onto a target",
            "  python vnflight.py history         — Review recent dialogue",
            "",
            "## How to Play",
            "",
            "1. Start the game:",
            f"     python vnflight.py launch {game_id}",
            "     python vnflight.py act start",
            "",
            "2. Run wait, read the output, and when a CHOICE REQUIRED appears:",
            "     python vnflight.py act 1",
            "",
            "3. Repeat step 2 until the game ends.",
            "",
            "4. Screen buttons are listed with numbers too; pick them the same way:",
            '     python vnflight.py act "Continue"',
            "",
            "5. If a menu or panel is open, read it, then close it with back or back_all.",
            "",
            "## Important Rules",
            "",
            "- Read dialogue and narration carefully before making choices.",
            "- Consider character motivations and any evidence/stats provided.",
            "- Use 'info' to review your inventory and stats for difficult decisions.",
            "- Do NOT read any game source files (*.rpy, *.rpyc) — this would spoil the story.",
            "- All information you need comes through game events and this briefing.",
            "- Play authentically — make choices based on the narrative, not on trying",
            "  to find a 'best' ending.",
        ]
    )

    # The docs spell the clone command as `python dist/vnflight.py` and
    # the flat release as `python vnflight.py`; say the one that applies.
    hint = cli_command_hint()
    if games_dir:
        # The --games-dir the prompt was generated with: without it the
        # agent's launch line cannot find the game.
        hint += ' --games-dir "{}"'.format(Path(games_dir).resolve())
    lines = [line.replace("python vnflight.py", hint) for line in lines]
    return "\n".join(lines)
