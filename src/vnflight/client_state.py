"""Persistent client state tracking cursor, slot, and continuation leases."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .client import normalize_bridge_url
from .jsonl_store import JsonlStore
from .process_ownership import pid_state
from .launch_lock import (
    LAUNCH_LOCK_ACQUIRE_WAIT,
    _acquire_launch_lockfile,
    _launch_write_lock,
    _release_launch_lockfile,
    _try_launch_file_lock,
)

STATE_FILENAME = ".vnflight_state.json"


class ContinuationInvalidated(RuntimeError):
    """A stop fenced this checkpoint while the command ran; not a storage fault."""


class ClientState:
    """Persists cursor and session info across CLI invocations."""

    _DISPLAY_CACHE_LIMIT = 128
    _DISPLAY_CACHE_FIELDS = frozenset({
        "presented_decision", "polled_input_prompt", "actionable_snapshot", "last_choices",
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
                             'action_unknown_streak', 'retained_drag_commands',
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
                for name in ('uncertain_act_commands', 'accepted_act_commands', 'retained_drag_commands'):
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
                for name in ('pending_input', 'pending_load', 'presented_decision', 'polled_input_prompt', 'actionable_snapshot'):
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
