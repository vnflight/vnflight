"""vnflight library -- reusable functions for game discovery, launch, and management.

This module contains non-CLI-specific functionality: shim status reporting,
process management, admin HTTP helpers, and public re-exports for the
decomposed launch-lock, client-state, and game-discovery modules.
"""

from __future__ import annotations

from .process_ownership import pid_state
from .jsonl_store import JsonlStore

import hashlib
import json
import math
import os
import platform
import re
import shlex
import stat
import subprocess
import sys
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
from .launch_lock import (
    LAUNCH_FILE_NAME,
    LAUNCH_RECEIPT_PREFIX,
    LAUNCH_CLAIM_WAIT,
    LAUNCH_CLAIM_POLL,
    LAUNCH_CLAIM_FRESH_HORIZON,
    LAUNCH_LOCK_SUFFIX,
    LAUNCH_LOCK_POLL,
    LAUNCH_LOCK_ACQUIRE_WAIT,
    _launch_tmp_counter,
    _launch_write_locks,
    _launch_write_locks_guard,
    _launch_file_game_dir,
    _launch_file_awaiting_claim,
    _launch_receipt_path,
    _prune_stale_launch_receipts,
    _launch_tmp_path,
    _launch_write_lock,
    _try_launch_file_lock,
    _acquire_launch_lockfile,
    _release_launch_lockfile,
    _remove_launch_file_if_owned,
    _await_launch_claim,
    _write_launch_file,
    _write_launch_payload,
    _probe_launch_file_writable,
)
from .client_state import (
    STATE_FILENAME,
    ContinuationInvalidated,
    ClientState,
)
from .game_discovery import (
    CONFIG_FILENAME,
    IS_WINDOWS,
    winreg,
    _GAME_SCRIPT_SUFFIXES,
    _CONFIG_NUMBER,
    _CONFIG_FILE_FIELDS,
    _CONFIG_GAME_FIELDS,
    MODS_MANIFEST_KEY,
    MODS_SNAPSHOT_KEY,
    BRIDGE_CONFIG_KEYS,
    OPERATOR_SETTING_REASONS,
    _find_project_root,
    shim_source_path,
    _config_validation_error,
    _config_json_pairs,
    _load_config_with_error,
    _load_config,
    pinned_mods_snapshot,
    ModResolution,
    _resolve_manifest_path,
    _explicit_adapter_metadata,
    resolve_game_mods,
    describe_game_mods,
    _briefing_summary,
    _read_briefing_file,
    _read_briefing,
    resolve_operator_policy,
    playback_profile_settings,
    _operator_binding_policy,
    _operator_setting,
    extract_bridge_config,
    discover_games,
    _build_auto_launch_cmd,
    _discover_sdks,
    _protocol_launch_url,
    split_windows_command_line,
    _parse_launch_cmd,
    _find_steam_game_path,
    _find_gog_game_path,
    _is_renpy_sdk_dir,
    _configured_game_dir,
    _missing_configured_game_dir,
    _find_game_install_path_any,
    _find_game_install_path,
    install_path_problem,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_BRIDGE_URL = "http://127.0.0.1:8385"
# Why a default profile's auto-advance keys were not applied at launch;
# shared by CLI and MCP launch ("(kept the launch's auto-advance)").
LAUNCH_AUTO_ADVANCE_REASON = "the launch's auto-advance"
# How long launch_game waits for a freshly spawned bridge to answer. The
# 1.6 MB single-file artifact imports in 4-5 s idle and slower under load;
# the MCP launch handler reserves this plus its setup phase out of the
# transport budget so a slow start is never killed before its receipt.
BRIDGE_READINESS_TIMEOUT_S = 25.0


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
            return "python3 " + shlex.quote(path)
        if re.search(r"[$`]", path) and "'" not in path:
            return "python '" + path + "'"
        return "python " + (f'"{path}"' if re.search(r"[\s&|<>^()%!,;=`'$@{}]", path) else path)
    root = _find_project_root()
    if (root / "dist" / "vnflight.py").exists():
        return "python dist/vnflight.py" if os.name == "nt" else "python3 dist/vnflight.py"
    return "python vnflight.py" if os.name == "nt" else "python3 vnflight.py"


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
    """Keep installation and stale-shim detection on the same activation setting."""
    return (game_cfg or {}).get("always_on") is True


def _expected_fingerprints(source: Path, always_on: bool) -> set:
    """Fingerprints an installed file may legitimately have.

    ``--always-on`` games (see ``always_on`` in the config) get one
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
