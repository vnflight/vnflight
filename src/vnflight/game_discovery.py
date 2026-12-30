"""Project root, configuration, adapter catalog, SDK, and game-path discovery."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CONFIG_FILENAME = "vnflight.json"
IS_WINDOWS = platform.system() == "Windows"

if IS_WINDOWS:
    try:
        import winreg
    except ImportError:
        winreg = None
else:
    winreg = None


def _protocol_launch_url(launch_cmd: str) -> Optional[str]:
    """A protocol handoff is one URL, never an executable with URL arguments."""
    value = launch_cmd.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    # Two or more scheme characters distinguish a URI from a Windows drive.
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]+://[^\s\"']+", value):
        return value
    return None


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
    # Default seconds of flowing story per act()/wait() (handlers._story_window).
    "story_window_seconds": _CONFIG_NUMBER,
}
_CONFIG_GAME_FIELDS = {
    **dict.fromkeys(("name", "launch", "isolated_launch", "game_dir", "briefing",
                     "briefing_text", "default_profile", "debug_logs", "adapters",
                     "handoff", "isolated_handoff", "external_links"), str),
    **dict.fromkeys(("debug", "always_on", "move_host_pointer", "infer_endings",
                     "strict_action_bindings"), bool),
    "mods": list, "install_shim_flags": list,
    "story_window_seconds": _CONFIG_NUMBER,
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
            if any(flag != "--no-mods"
                   for flag in entry.get("install_shim_flags", [])):
                return (f"{prefix}.install_shim_flags must be a list containing only "
                        "the --no-mods flag")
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
            hint = (". In Windows paths write / or \\\\, not a single \\"
                    if isinstance(exc, json.JSONDecodeError) and "escape" in exc.msg else "")
            return None, f"{config_path}: {exc}{hint}"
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
