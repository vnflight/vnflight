"""Credential-model-1 resolution and private session storage.

Resolution is pure: callers load files and select eligible operator/session records.
No helper discovers credentials, contacts a bridge, or reads the process environment.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import math
import os
import stat
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlsplit
from .process_ownership import _valid_owned_record

_session_held_locks = threading.local()


def reject_token_arguments(parser, argv):
    """Keep accidental secrets out of argparse's unknown-argument diagnostics."""
    for arg in argv:
        if arg == "--":
            break
        if arg.partition("=")[0] in ("--token", "--reservation-token", "--replacement-token"):
            parser.error("Use --session-file or typed credential files for authentication")


def is_path_link(path):
    """Reject links/reparse points also on Python versions before is_junction."""
    try:
        entry = Path(path).lstat()
    except (FileNotFoundError, NotADirectoryError):
        # An entry below a non-directory ancestor cannot exist either.
        # Other lookup failures must still propagate to the caller.
        return False
    return (stat.S_ISLNK(entry.st_mode) or bool(getattr(entry, 'st_reparse_tag', 0))
            or bool(getattr(entry, 'st_file_attributes', 0) & 0x400))


class CredentialError(ValueError):
    """Invalid authority or binding; messages never include secrets."""


class SessionFormatError(CredentialError):
    """Malformed or unsupported session; never recover by overwriting it."""


class SessionLockTimeout(TimeoutError):
    pass


class Principal(str, Enum):
    OPERATOR = "operator"
    AGENT = "agent"


class CredentialRole(str, Enum):
    ADMIN = "admin"
    LAUNCHER = "launcher"
    SLOT = "slot"


def _credential_text(value, name):
    if not isinstance(value, str) or not value or value != value.strip() or any(
        ord(c) < 32 or ord(c) == 127 for c in value
    ):
        raise CredentialError("Invalid " + name)
    return value


def is_loopback_address(address) -> bool:
    """Loopback by one rule on every Python: an IPv4-mapped IPv6 address
    (``::ffff:127.0.0.1``) is loopback exactly when its IPv4 address is.

    ``ipaddress`` unwraps mapped addresses only from Python 3.13 and in later
    security releases of older branches; the shim's literal check has always
    accepted them.
    """
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped if mapped is not None else address).is_loopback


def credential_bridge_url(value: str) -> str:
    """Canonical literal loopback HTTP target, without DNS or network side effects.

    localhost aliases 127.0.0.1. Other hostnames require a future, explicit transport
    validation layer; this pure resolver refuses to assume they resolve to loopback.
    """
    try:
        parsed = urlsplit(_credential_text(value, "bridge URL"))
        if (parsed.scheme != "http" or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError()
        host = parsed.hostname
        if host == "localhost":
            host = "127.0.0.1"
        address = ipaddress.ip_address(host)
        if not is_loopback_address(address) or "%" in host:
            raise ValueError()
        port = parsed.port if parsed.port is not None else 80
        if port < 1:
            raise ValueError()
        host = "[{}]".format(address.compressed) if address.version == 6 else str(address)
        return "http://{}:{}".format(host, port)
    except (ValueError, TypeError):
        raise CredentialError("Expected a literal loopback HTTP bridge URL") from None


@dataclass(frozen=True)
class CredentialBinding:
    bridge_url: str
    bridge_launch_id: str
    game_launch_id: str | None = None
    slot_id: int | None = None

    def __post_init__(self):
        object.__setattr__(self, "bridge_url", credential_bridge_url(self.bridge_url))
        _credential_text(self.bridge_launch_id, "bridge launch identity")
        if self.game_launch_id is not None:
            _credential_text(self.game_launch_id, "game launch identity")
        if self.slot_id is not None and (type(self.slot_id) is not int or self.slot_id < 1):
            raise CredentialError("Invalid slot id")
        if self.slot_id is not None and self.game_launch_id is None:
            raise CredentialError("Slot id needs a game launch identity")

    def bridge_only(self):
        return CredentialBinding(self.bridge_url, self.bridge_launch_id)


@dataclass(frozen=True)
class Credential:
    role: CredentialRole
    binding: CredentialBinding
    token: str = field(repr=False)

    def __post_init__(self):
        try:
            object.__setattr__(self, "role", CredentialRole(self.role))
        except ValueError:
            raise CredentialError("Unknown credential role") from None
        if not isinstance(self.binding, CredentialBinding):
            raise CredentialError("Missing credential binding")
        _credential_text(self.token, "credential secret")
        if self.role == CredentialRole.SLOT:
            if self.binding.game_launch_id is None or self.binding.slot_id is None:
                raise CredentialError("Slot credential needs a full reservation binding")
        elif self.binding != self.binding.bridge_only():
            raise CredentialError("Bridge role cannot carry a reservation binding")


@dataclass(frozen=True)
class ResolvedCredentials:
    principal: Principal
    binding: CredentialBinding
    admin: Credential | None = None
    launcher: Credential | None = None
    slot: Credential | None = None


def credential_from_document(document: Mapping) -> Credential:
    """Parse an already loaded typed credential-file document."""
    try:
        role = CredentialRole(document["role"])
        expected = {"role", "token", "bridge_url", "bridge_launch_id"}
        if role == CredentialRole.SLOT:
            expected |= {"game_launch_id", "slot_id"}
        if set(document) != expected:
            raise ValueError()
        return Credential(role, CredentialBinding(
            document["bridge_url"], document["bridge_launch_id"],
            document.get("game_launch_id"), document.get("slot_id")), document["token"])
    except (KeyError, TypeError, ValueError):
        raise CredentialError("Invalid typed credential document") from None


def resolve_credentials(principal, binding, explicit=None, environment=None, stored=None):
    """Resolve role->Credential mappings, never paths or shared global state.

    `stored` must already be selected for this principal: agent callers supply only
    their session. Values are Credential objects, or CredentialBinding for a role
    whose secret has not been stored yet. Environment secrets require that binding
    and must match any existing secret. Invalid input never triggers fallback.
    """
    try:
        principal = Principal(principal)
    except ValueError:
        raise CredentialError("Unknown principal") from None
    if not isinstance(binding, CredentialBinding):
        raise CredentialError("Missing target binding")
    explicit = dict(explicit or {})
    stored = dict(stored or {})
    environment = dict(environment or {})
    if environment.get("VNFLIGHT_PRINCIPAL", principal.value) != principal.value:
        raise CredentialError("Principal conflicts with the process marker")
    if "VNFLIGHT_TOKEN" in environment:
        raise CredentialError("VNFLIGHT_TOKEN is retired; use a provisioned session")
    roles = {r.value for r in CredentialRole}
    if (set(explicit) | set(stored)) - roles:
        raise CredentialError("Unknown credential role input")
    if principal == Principal.AGENT and (
        "admin" in explicit or "admin" in stored or "VNFLIGHT_ADMIN_TOKEN" in environment
    ):
        raise CredentialError("Agent resolution cannot accept admin credentials")
    selected = {}
    for role in CredentialRole:
        env_key = "VNFLIGHT_SLOT_CAPABILITY" if role == CredentialRole.SLOT else (
            "VNFLIGHT_" + role.value.upper() + "_TOKEN")
        target = binding if role == CredentialRole.SLOT else binding.bridge_only()
        if env_key in environment:
            value = stored.get(role.value)
            if not isinstance(value, (Credential, CredentialBinding)):
                raise CredentialError("Environment credential needs a bound record")
            token = _credential_text(environment[env_key], "environment secret")
            if isinstance(value, CredentialBinding):
                value = Credential(role, value, token)
            elif token != value.token:
                raise CredentialError("Environment secret conflicts with its bound record")
            if value.role != role or value.binding != target:
                raise CredentialError("Environment credential does not match target")
        if role.value in explicit:
            value = explicit[role.value]
        elif env_key in environment:
            pass  # Already validated, even if an explicit input would supersede it.
        elif role.value in stored:
            value = stored[role.value]
        else:
            continue
        if not isinstance(value, Credential) or value.role != role or value.binding != target:
            raise CredentialError("Credential role or binding does not match target")
        selected[role.value] = value
    return ResolvedCredentials(principal, binding, **selected)


def operator_session_directory(data_dir, bridge_url: str) -> Path:
    return (Path(data_dir).absolute() / "sessions" / "operator" /
            hashlib.sha256(bridge_url.encode("utf-8")).hexdigest())


def operator_session_path(data_dir, binding: CredentialBinding) -> Path:
    filename = hashlib.sha256(binding.bridge_launch_id.encode("utf-8")).hexdigest() + ".json"
    return operator_session_directory(data_dir, binding.bridge_url) / filename


def agent_session_path(data_dir, session_id: str) -> Path:
    # Caller supplies an opaque session identity; hash prevents path traversal.
    _credential_text(session_id, "session identity")
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return Path(data_dir).absolute() / "sessions" / "agents" / (name + ".json")


def validate_save_slot(value):
    """One portable namespace for launch, restore and shim environment values."""
    if (not isinstance(value, str) or not 0 < len(value) <= 128 or
            not all(c.isascii() and (c.isalnum() or c in '_-') for c in value)):
        raise CredentialError('Invalid save slot')
    value = value.lower()
    if value in {'con', 'prn', 'aux', 'nul'} or value in {
            prefix + str(i) for prefix in ('com', 'lpt') for i in range(1, 10)}:
        raise CredentialError('Save slot is a reserved device name')
    return value


_GAME_ENVIRONMENT_KEYS = frozenset("""
    PATH PATHEXT SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC OS
    TEMP TMP TMPDIR HOME USER LOGNAME USERNAME USERPROFILE HOMEDRIVE HOMEPATH
    APPDATA LOCALAPPDATA PROGRAMDATA ALLUSERSPROFILE PUBLIC
    PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 COMMONPROGRAMFILES
    COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432 NUMBER_OF_PROCESSORS
    PROCESSOR_ARCHITECTURE PROCESSOR_ARCHITEW6432 USERDOMAIN SESSIONNAME COMPUTERNAME
    LANG LANGUAGE LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES LC_MONETARY LC_NUMERIC
    LC_TIME LC_ADDRESS LC_IDENTIFICATION LC_MEASUREMENT LC_NAME LC_PAPER LC_TELEPHONE TZ
    DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_RUNTIME_DIR XDG_SESSION_TYPE
    XDG_CURRENT_DESKTOP DESKTOP_SESSION
    XDG_DATA_DIRS XDG_CONFIG_DIRS XDG_DATA_HOME XDG_CONFIG_HOME XDG_CACHE_HOME XDG_STATE_HOME
    DBUS_SESSION_BUS_ADDRESS DBUS_SYSTEM_BUS_ADDRESS
    LD_LIBRARY_PATH LD_PRELOAD DYLD_LIBRARY_PATH DYLD_FALLBACK_LIBRARY_PATH
    NIX_LD NIX_LD_LIBRARY_PATH NIX_SSL_CERT_FILE LOCALE_ARCHIVE
    SSL_CERT_FILE SSL_CERT_DIR PYTHONDONTWRITEBYTECODE PYTHONNOUSERSITE
    PYTHONIOENCODING PYTHONUTF8 __CF_USER_TEXT_ENCODING SECURITYSESSIONID
    SDL_VIDEODRIVER SDL_AUDIODRIVER SDL_RENDER_DRIVER SDL_GAMECONTROLLERCONFIG
    SDL_VIDEO_X11_NET_WM_BYPASS_COMPOSITOR SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS
    PULSE_SERVER PULSE_SINK PULSE_SOURCE PIPEWIRE_REMOTE ALSA_CONFIG_PATH
    LIBGL_ALWAYS_SOFTWARE LIBGL_DRIVERS_PATH MESA_LOADER_DRIVER_OVERRIDE
    DRI_PRIME __NV_PRIME_RENDER_OFFLOAD __GLX_VENDOR_LIBRARY_NAME
    __EGL_VENDOR_LIBRARY_FILENAMES __EGL_VENDOR_LIBRARY_DIRS
    EGL_PLATFORM EGL_LOG_LEVEL EGL_DRIVER GBM_BACKENDS_PATH GBM_DRIVERS_PATH
    GALLIUM_DRIVER VK_ICD_FILENAMES VK_DRIVER_FILES VK_LAYER_PATH
    RENPY_RENDERER RENPY_GL_ENVIRON RENPY_LESS_MEMORY RENPY_LESS_MOUSE
    WINEPREFIX WINELOADER WINESERVER WINEDLLOVERRIDES WINEDEBUG
    STEAMAPPID STEAMGAMEID STEAMOVERLAYGAMEID STEAMENV STEAM_RUNTIME
    STEAM_COMPAT_CLIENT_INSTALL_PATH STEAM_COMPAT_DATA_PATH
""".split())
_GAME_ENVIRONMENT_PREFIXES = ("RENPY_", "SDL_", "PROTON_")


def game_base_environment(parent: Mapping[str, str]) -> dict[str, str]:
    """Inherit OS/display/runtime inputs, never an agent's ambient credentials."""
    return {key: value for key, value in parent.items()
            if key.upper() in _GAME_ENVIRONMENT_KEYS
            or key.upper().startswith(_GAME_ENVIRONMENT_PREFIXES)}


def build_child_env(parent: Mapping[str, str], *, kind: str, data_dir=None,
                    session_file=None, shim_token=None, game_launch_id=None, game_id=None,
                    bridge_url=None, save_slot=None, enabled=None, debug=None,
                    debug_logs=None, move_host_pointer=None, strict_action_bindings=None,
                    external_links=None, save_owner=None):
    """Sanitize a copy, then add only the intended agent or game credential inputs."""
    remove = {
        "VNFLIGHT_TOKEN", "VNFLIGHT_ADMIN_TOKEN", "VNFLIGHT_LAUNCHER_TOKEN",
        "VNFLIGHT_SLOT_CAPABILITY", "VNFLIGHT_SLOT_TOKEN", "VNFLIGHT_SESSION_ENVELOPE",
        "VNFLIGHT_PRINCIPAL", "VNFLIGHT_ADMIN_TOKEN_FILE", "VNFLIGHT_LAUNCHER_TOKEN_FILE",
        "VNFLIGHT_SLOT_TOKEN_FILE", "VNFLIGHT_LAUNCH_ID", "VNFLIGHT_BRIDGE_LAUNCH_ID",
        "VNFLIGHT_DATA_DIR",
        "VNFLIGHT_BRIDGE_URL", "VNFLIGHT_SAVE_SLOT", "VNFLIGHT_ENABLED",
        "VNFLIGHT_DEBUG", "VNFLIGHT_DEBUG_LOGS", "VNFLIGHT_MOVE_HOST_POINTER",
        "VNFLIGHT_STRICT_ACTION_BINDINGS", "VNFLIGHT_EXTERNAL_LINKS",
        "VNFLIGHT_SHIM_TOKEN", "VNFLIGHT_GAME_ID", "VNFLIGHT_SAVE_OWNER",
    }
    result = (game_base_environment(parent) if kind == "game"
              else {k: v for k, v in parent.items() if k.upper() not in remove})
    if kind == "agent":
        game_options = (shim_token, game_launch_id, game_id, bridge_url, save_slot, enabled,
                        debug, debug_logs, move_host_pointer, strict_action_bindings, external_links,
                        save_owner)
        if data_dir is None or session_file is None or any(v is not None for v in game_options):
            raise CredentialError("Agent child needs data root and session path only")
        result.update(VNFLIGHT_PRINCIPAL="agent",
                      VNFLIGHT_DATA_DIR=str(Path(data_dir).absolute()),
                      VNFLIGHT_SESSION_ENVELOPE=str(Path(session_file).absolute()))
    elif kind == "game":
        if data_dir is not None or session_file is not None:
            raise CredentialError("Game child cannot receive a client session")
        result.update(VNFLIGHT_SHIM_TOKEN=_credential_text(shim_token, "shim secret"),
                      VNFLIGHT_LAUNCH_ID=_credential_text(game_launch_id, "game launch identity"),
                      # ASCII JSON survives Python 2's Windows environment code page.
                      VNFLIGHT_GAME_ID=json.dumps(_credential_text(game_id, "game identity"), ensure_ascii=True),
                      VNFLIGHT_BRIDGE_URL=credential_bridge_url(bridge_url))
        for key, value, default in (("VNFLIGHT_ENABLED", enabled, True),
                                    ("VNFLIGHT_DEBUG", debug, False),
                                    ("VNFLIGHT_STRICT_ACTION_BINDINGS", strict_action_bindings, False)):
            if value is None:
                value = default
            if type(value) is not bool:
                raise CredentialError("Game flags must be boolean")
            result[key] = "1" if value else "0"
        if move_host_pointer is not None:
            if type(move_host_pointer) is not bool:
                raise CredentialError("Pointer flag must be boolean")
            result["VNFLIGHT_MOVE_HOST_POINTER"] = "1" if move_host_pointer else "0"
        if external_links is None:
            external_links = "return"
        if external_links not in ("return", "open"):
            raise CredentialError("external_links must be return or open")
        result["VNFLIGHT_EXTERNAL_LINKS"] = external_links
        if save_slot is not None:
            result["VNFLIGHT_SAVE_SLOT"] = validate_save_slot(save_slot)
        if save_owner is not None:
            # The launcher's slot that owns this launch's saves in a shared
            # save folder, the same across its relaunches.
            result["VNFLIGHT_SAVE_OWNER"] = validate_save_slot(save_owner)
        if debug_logs is not None:
            result["VNFLIGHT_DEBUG_LOGS"] = _credential_text(debug_logs, "debug logs")
    else:
        raise CredentialError("Unknown child kind")
    return result


def new_session(binding: CredentialBinding, principal=Principal.OPERATOR) -> dict:
    return {"version": 2, "principal": Principal(principal).value,
            "bridge": {"url": binding.bridge_url,
            "bridge_launch_id": binding.bridge_launch_id}, "reservations": {},
            "active_reservation": None}


def validate_session(value) -> dict:
    """Validate and copy principal-bound storage; no secrets in errors."""
    try:
        if not isinstance(value, dict) or set(value) - {
            "version", "principal", "bridge", "launcher_token", "reservations", "active_reservation"
        } or type(value["version"]) is not int or value["version"] != 2:
            raise ValueError()
        if value["principal"] not in ("operator", "agent"):
            raise ValueError()
        bridge = value["bridge"]
        if set(bridge) != {"url", "bridge_launch_id"}:
            raise ValueError()
        binding = CredentialBinding(bridge["url"], bridge["bridge_launch_id"])
        if bridge["url"] != binding.bridge_url:
            raise ValueError()
        if "launcher_token" in value:
            _credential_text(value["launcher_token"], "launcher secret")
        reservations = value["reservations"]
        if not isinstance(reservations, dict):
            raise ValueError()
        for identity, record in reservations.items():
            _credential_text(identity, "game launch identity")
            if set(record) - {"game_id", "slot_id", "slot_token", "shim_token_hash", "status", "was_claimed", "process", "launch_file", "launch_resources", "installation", "cleanup_pending", "exit_observation", "cleanup_abandoned", "stop_requested", "launched_children", "provisional_children", "older_engine"}:
                raise ValueError()
            for child_field in ('launched_children', 'provisional_children'):
                if child_field in record and (
                        not isinstance(record[child_field], list) or len(record[child_field]) > 32
                        or not all(_valid_owned_record(child, persisted=True) for child in record[child_field])):
                    raise ValueError()
            if 'older_engine' in record and type(record['older_engine']) is not bool:
                raise ValueError()
            if 'stop_requested' in record and type(record['stop_requested']) is not bool:
                raise ValueError()
            if 'was_claimed' in record and type(record['was_claimed']) is not bool:
                raise ValueError()
            if 'cleanup_abandoned' in record:
                abandoned = record['cleanup_abandoned']
                if (not isinstance(abandoned, dict) or set(abandoned) != {'at', 'last_observation', 'reason'}
                        or type(abandoned['at']) not in (int, float) or not math.isfinite(abandoned['at'])
                        or not isinstance(abandoned['reason'], str) or not abandoned['reason']
                        or (abandoned['last_observation'] is not None
                            and not _valid_owned_record(abandoned['last_observation'], persisted=True))):
                    raise ValueError()
            if 'cleanup_pending' in record and type(record['cleanup_pending']) is not bool:
                raise ValueError()
            if 'exit_observation' in record and not _valid_owned_record(record['exit_observation'], persisted=True):
                raise ValueError()
            if 'installation' in record and (not isinstance(record['installation'], str)
                                             or not Path(record['installation']).is_absolute()):
                raise ValueError()
            if 'shim_token_hash' in record and (
                    not isinstance(record['shim_token_hash'], str) or len(record['shim_token_hash']) != 64
                    or any(c not in '0123456789abcdef' for c in record['shim_token_hash'])):
                raise ValueError()
            if 'launch_resources' in record:
                resources = record['launch_resources']
                if (not isinstance(resources, dict) or set(resources) != {'claim', 'storage_roots'}
                        or not isinstance(resources['storage_roots'], dict)):
                    raise ValueError()
                for directory in list(resources['storage_roots'].values()) + ([resources['claim']] if resources['claim'] is not None else []):
                    if not isinstance(directory, str) or not Path(directory).is_absolute():
                        raise ValueError()
            _credential_text(record["game_id"], "game id")
            _credential_text(record["slot_token"], "slot secret")
            if record["status"] not in ("pending", "claimed", "ended", "cancelled", "expired"):
                raise ValueError()
            CredentialBinding(binding.bridge_url, binding.bridge_launch_id, identity, record["slot_id"])
            if record["slot_id"] is None and record["status"] == "claimed":
                raise ValueError()
            if "process" in record:
                if not _valid_owned_record(record["process"], persisted=True):
                    raise ValueError()
            if "launch_file" in record:
                launch = record["launch_file"]
                if set(launch) != {"path", "game_launch_id"} or launch["game_launch_id"] != identity:
                    raise ValueError()
                if not Path(_credential_text(launch["path"], "launch file")).is_absolute():
                    raise ValueError()
        active = value["active_reservation"]
        if active is not None and (not isinstance(active, str) or active not in reservations):
            raise ValueError()
        return copy.deepcopy(value)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise SessionFormatError("Invalid or unsupported credential session (expected principal-bound version 2; re-provision sessions)") from None


TERMINAL_RESERVATION_STATES = ("ended", "cancelled", "expired")


def record_is_settled(record) -> bool:
    """A validated session row that is terminal, with no live process and no
    unverified exit (``cleanup_pending``). Every terminal-row sweep requires
    this part; none may skip it."""
    return (record["status"] in TERMINAL_RESERVATION_STATES
            and not record.get("process")
            and not record.get("launched_children")
            and not record.get("provisional_children")
            and not record.get("cleanup_pending"))


def record_install_claim(record):
    """The installation claim a row still holds, if any."""
    return (record.get("launch_resources") or {}).get("claim")


def record_has_no_handoff(record) -> bool:
    """The row holds neither its launch handshake file nor an install claim.

    Retention, history pruning and private-runtime cleanup require this as
    well as record_is_settled; the stop sweeps say why they do not."""
    return not record.get("launch_file") and not record_install_claim(record)


def _session_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SessionFormatError("Duplicate field in credential session")
        result[key] = value
    return result


def _read_private_json_unlocked(path):
    with Path(path).open("r", encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_session_json_pairs)


def _read_private_json(path):
    # Windows replacement may refuse even FILE_SHARE_DELETE readers. Coordinate
    # our readers with the writer's persistent lock; POSIX rename needs no lock.
    # Externally supplied files without our lock are read without creating one.
    lock_key = os.path.normcase(str(Path(path).resolve()))
    held = getattr(_session_held_locks, "paths", ())
    if os.name == "nt" and lock_key not in held and Path(str(path) + ".lock").exists():
        with session_lock(path, create=False):
            return _read_private_json_unlocked(path)
    return _read_private_json_unlocked(path)


def load_session(path) -> dict:
    # No file creation, fallback, or long-lived read handle.
    try:
        value = _read_private_json(path)
    except (UnicodeError, json.JSONDecodeError):
        raise SessionFormatError("Invalid credential session JSON") from None
    return validate_session(value)


def load_credential_file(path) -> Credential:
    """Explicit file input only; no path or role discovery."""
    try:
        value = _read_private_json(path)
    except (UnicodeError, json.JSONDecodeError):
        raise CredentialError("Invalid typed credential JSON") from None
    return credential_from_document(value)


def session_credentials(session, game_launch_id=None) -> dict:
    """Select an explicit reservation or the saved active selection, never scan tokens.

    A pre-reservation pending record with no slot id remains storage only. It cannot
    become a gameplay credential until the reservation response supplies that id.
    """
    session = validate_session(session)
    bridge = session["bridge"]
    target = CredentialBinding(bridge["url"], bridge["bridge_launch_id"])
    result = {}
    if "launcher_token" in session:
        result["launcher"] = Credential("launcher", target, session["launcher_token"])
    selected = game_launch_id if game_launch_id is not None else session["active_reservation"]
    if selected is not None:
        record = session["reservations"].get(selected)
        if record is None:
            raise CredentialError("Reservation is not present in the selected session")
        if record["slot_id"] is not None:
            result["slot"] = Credential("slot", CredentialBinding(
                target.bridge_url, target.bridge_launch_id, selected, record["slot_id"]),
                record["slot_token"])
    return result


def _session_private_directory(path: Path):
    # Create missing ancestors privately, but never chmod an existing data override.
    missing = []
    current = path
    while not current.exists():
        if current.parent == current:
            raise CredentialError("Credential data directory has no accessible filesystem root: " + str(current))
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
        _session_sync_directory(directory.parent)
    if os.name != "nt" and path.stat().st_mode & 0o077:
        # An explicit session path can name a shared directory. Never chmod that
        # directory (or a data-root override) on the caller's behalf.
        raise PermissionError("Credential session directory must be private")


def restrict_private_file(path):
    """Restrict a new, still-empty credential file before writing any secrets."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    import ctypes
    from ctypes import wintypes
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    convert.restype = wintypes.BOOL
    apply = security.SetFileSecurityW
    apply.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    apply.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    # Protected DACL: the file owner and SYSTEM only, no game-folder inheritance.
    if not convert("D:P(A;;FA;;;OW)(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not apply(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


@contextmanager
def _session_file_lock(path, timeout: float = 5.0, *, create=True, clock=None, sleep=None):
    """One OS lock; mutation callers coordinate its lifetime through admission."""
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Invalid session lock timeout")
    now_fn = time.monotonic if clock is None else clock
    sleep_fn = time.sleep if sleep is None else sleep
    path = Path(path)
    if create:
        _session_private_directory(path.parent)
    lock_path = Path(str(path) + '.lock')
    if is_path_link(lock_path):
        raise CredentialError('Linked credential lock')
    fd = os.open(lock_path, os.O_RDWR | (os.O_CREAT if create else 0)
                 | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    acquired = False
    try:
        opened, current = os.fstat(fd), lock_path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or is_path_link(lock_path)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise CredentialError('Unverified credential lock')
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        deadline = now_fn() + timeout
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                import errno
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - now_fn()
                if remaining <= 0:
                    raise SessionLockTimeout("Credential session is busy") from None
                sleep_fn(min(0.05, remaining))
        # Windows byte-range locks can cover an empty file. Initialize only
        # after acquisition: another opener may have locked byte zero since
        # our size check, making an otherwise harmless marker write fail.
        if create and os.fstat(fd).st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"0")
        held = getattr(_session_held_locks, "paths", None)
        if held is None:
            held = _session_held_locks.paths = set()
        lock_key = os.path.normcase(str(path.resolve()))
        held.add(lock_key)
        try:
            yield fd
        finally:
            held.remove(lock_key)
    finally:
        try:
            if acquired:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def session_lock(path, timeout: float = 5.0, *, create=True, clock=None, sleep=None):
    """Wait without holding an unopened writer's place on a disposable inode."""
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError('Invalid session lock timeout')
    now_fn = time.monotonic if clock is None else clock
    sleep_fn = time.sleep if sleep is None else sleep
    path = Path(path)
    if path.name == '.credential-admission':
        raise CredentialError('Reserved credential coordination path')
    if not create:
        # Only read-only Windows callers use this path. Keep external reads
        # non-creating; an open reader also prevents Windows unlinking its lock.
        with _session_file_lock(path, timeout, create=False, clock=clock, sleep=sleep):
            yield
        return
    gate = path.parent / '.credential-admission'
    deadline = now_fn() + timeout
    while True:
        lease = None
        entered = False
        try:
            with _session_file_lock(gate, max(0, deadline - now_fn()), clock=clock, sleep=sleep):
                lease = _session_file_lock(path, 0, clock=clock, sleep=sleep)
                lease.__enter__()
                entered = True
            break
        except SessionLockTimeout:
            if entered:
                lease.__exit__(None, None, None)
            remaining = deadline - now_fn()
            if remaining <= 0:
                raise SessionLockTimeout('Credential session is busy') from None
            sleep_fn(min(.05, remaining))
        except BaseException:
            if entered:
                lease.__exit__(None, None, None)
            raise
    try:
        yield
    finally:
        lease.__exit__(None, None, None)


def prune_session_lock(path):
    """Remove only an idle, recognized lock whose document is absent.

    Every mutation opener first owns admission and closes a failed attempt
    before releasing it. Close our handle under that gate before Windows unlink;
    waiting writers must reopen the current inode on their next attempt.
    """
    path = Path(path)
    lock_path = Path(str(path) + '.lock')
    try:
        parent = path.parent.resolve(strict=True)
        root_info = parent.stat()
        with _session_file_lock(path.parent / '.credential-admission', 0):
            if os.path.lexists(path):
                return False
            with _session_file_lock(path, 0, create=False) as fd:
                info = os.fstat(fd)
                os.lseek(fd, 0, os.SEEK_SET)
                if info.st_size != 1 or os.read(fd, 2) != b'0':
                    return False
            current = lock_path.lstat()
            current_parent = path.parent.resolve(strict=True)
            now_root = current_parent.stat()
            if (current_parent != parent or is_path_link(lock_path) or os.path.lexists(path)
                    or (now_root.st_dev, now_root.st_ino) != (root_info.st_dev, root_info.st_ino)
                    or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                    or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                    != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
                return False
            lock_path.unlink()
            return True
    except (OSError, CredentialError):
        return False


def _session_sync_directory(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _session_cleanup_temporaries(path: Path, *, now_wall=None):
    """Under this session's lock, remove only old regular files of its writer format."""
    cutoff = (time.time() if now_wall is None else now_wall) - 300
    prefix = path.name + "."
    with os.scandir(path.parent) as entries:
        for entry in entries:
            if entry.name.startswith(prefix) and entry.name.endswith(".tmp"):
                random_part = entry.name[len(prefix):-4]
            elif entry.name.startswith(path.name + ".tmp-"):
                # Earlier private-document writes used this format. Remove
                # their crash leftovers too, under the same lock and age rule.
                random_part = entry.name[len(path.name + ".tmp-"):]
            else:
                continue
            # tempfile's eight-character suffix; exclude other session names and dirs.
            if len(random_part) != 8 or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in random_part):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    os.unlink(entry.path)
            except FileNotFoundError:
                pass


# Waits between tries, 2.75 s in all: a scanner or indexer can hold a file for
# a second or two, and a writer waiting for the session lock allows 5 s.
_REPLACE_RETRY_DELAYS = tuple(0.05 * step for step in range(1, 11))


def _replace_private_file(temporary, target, *, sleep=None, retry=True, replace_fn=None):
    """os.replace, waiting out a reader that briefly blocks it on Windows."""
    sleep_fn = time.sleep if sleep is None else sleep
    do_replace = os.replace if replace_fn is None else replace_fn
    for delay in _REPLACE_RETRY_DELAYS + (None,):
        try:
            do_replace(temporary, target)
            return
        except PermissionError:
            if not retry or delay is None:
                raise
            sleep_fn(delay)


def update_session(path, mutate: Callable[[dict], None], *, initial=None, timeout=5.0,
                   clock=None, wall_clock=None, sleep=None) -> dict:
    """Locked read-modify-write; initial is for an explicitly provisioned missing file."""
    path = Path(path)
    with session_lock(path, timeout, clock=clock, sleep=sleep):
        try:
            try:
                value = validate_session(_read_private_json_unlocked(path))
            except (UnicodeError, json.JSONDecodeError):
                raise SessionFormatError("Invalid credential session JSON") from None
        except FileNotFoundError:
            if initial is None:
                raise
            value = validate_session(initial)
        original_bridge = copy.deepcopy(value["bridge"])
        original_principal = value["principal"]
        if initial is not None and validate_session(initial)["bridge"] != original_bridge:
            raise SessionFormatError("Existing session belongs to another bridge")
        if initial is not None and validate_session(initial)["principal"] != original_principal:
            raise SessionFormatError("Existing session belongs to another principal")
        mutate(value)
        value = validate_session(value)
        if value["bridge"] != original_bridge:
            raise SessionFormatError("Cannot replace a session's bridge binding")
        if value["principal"] != original_principal:
            raise SessionFormatError("Cannot replace a session's principal")
        now_wall = None if wall_clock is None else wall_clock()
        _session_cleanup_temporaries(path, now_wall=now_wall)
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                restrict_private_file(temporary)
                json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            _replace_private_file(temporary, path, sleep=sleep)
            # A directory-sync error is an ambiguous durable outcome, not a reason
            # to retry a rename that has already consumed the temporary file.
            _session_sync_directory(path.parent)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        return value


def write_private_document(path, document, *, lock_path=None, clock=None, wall_clock=None, sleep=None):
    """Atomic protected write for typed operator credentials and bridge ownership.

    Callers validate their separate document schemas. Session mutations must use
    update_session instead: replacing a stale session snapshot would lose records.
    """
    path = Path(path).absolute()
    guard = Path(lock_path or path).absolute()
    held = os.path.normcase(str(guard.resolve())) in getattr(_session_held_locks, 'paths', set())
    with (nullcontext() if held else session_lock(guard, clock=clock, sleep=sleep)):
        now_wall = None if wall_clock is None else wall_clock()
        _session_cleanup_temporaries(path, now_wall=now_wall)
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                restrict_private_file(temporary)
                json.dump(document, stream, ensure_ascii=True)
                stream.flush()
                os.fsync(stream.fileno())
            _replace_private_file(temporary, path, sleep=sleep)
            _session_sync_directory(path.parent)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
