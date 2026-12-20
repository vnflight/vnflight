"""vnflight CLI -- command-line interface for playing Ren'Py visual novels.

This module contains all CLI commands, argument parsing, game lifecycle
management, and session helpers.  It uses BridgeClient from client.py for
bridge communication, formatters from format.py for output rendering, and
reusable helpers from lib.py for configuration, discovery, and process
management.
"""

from __future__ import annotations

import argparse
import contextlib
import base64
import copy
import hashlib
import json
import math
import re
import os
import platform
import shutil
import shlex
import subprocess
import stat
import sys
import time
import tempfile
import uuid
from .credentials import reject_token_arguments, CredentialError
from .render_text import render_game_label, render_game_text
from .action_outcome import action_verdict, action_exit_code
from .session_runtime import (BridgeOffline, open_session, stop_reservation, stop_session_bridge, delegate_session,
                              StopIncomplete, stop_incomplete_result)
from . import __version__
from .mod_fetch import fetch_mods_manifest
from .adapter_provenance import RECEIPT_LIMIT, adapter_record, valid_adapter_records
from .delivery_ownership import ActionDeliveryOwnership
from .presented_table import (private_read, restore_shown_decision, set_binding, shown_decision_snapshot,
                              without_screen)
from .sections import restore_section_view
from .shim_schema import transport_health
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from .client import BridgeClient, normalize_bridge_url, preserve_prefetched_events, input_continuation_metadata, command_continuation_metadata, command_receipt_watches
from .client import PERSISTED_ACTION_RETIREMENTS, unclaimed_reservation_error, client_notice, transcript_gap
from .reset_outcomes import reset_lines, summarize_reset
from .tool_text import (answering_tool, notice_text, progress_report_lines, render_tool_text, resume_guidance,
                        returned_story_text, verdict_fallback)
from .action_outcome import finalize_action_result
from .result_json import debug_wait_result, friendly_json_result, recorded_ended_by, recorded_game_status, recorded_status_line
from .lifecycle import has_actionable_screen_buttons, item_is_default_focus_chrome
from .format import (
    _bold,
    _cyan,
    _dim,
    _format_inspect_result,
    _get_latest_interactions,
    _get_latest_screen_buttons,
    _green,
    _has_choice_overlay,
    _normalize_interaction_disabled,
    _red,
    _yellow,
    format_event,
    format_events,
    format_interactions,
    format_pending_request,
    tool_ref,
)
from .handlers import (
    HandlerContext,
    _private_state_read,
    handle_tool,
    render_tool_result_text,
    rewind_landing_unread_note,
    story_landed_note,
    strip_internal_result_fields,
    wait_reached_stop,
)
from .lib import (
    CONFIG_FILENAME,
    LAUNCH_AUTO_ADVANCE_REASON,
    ContinuationInvalidated,
    DEFAULT_BRIDGE_URL,
    ClientState,
    _find_game_install_path,
    install_path_problem,
    _find_project_root,
    shim_source_path,
    _get_file_hash,
    _expected_fingerprints,
    _obsolete_adapter_files,
    _ALWAYS_ON_FROM,
    _ALWAYS_ON_TO,
    _shim_fingerprint,
    INSTALL_RECEIPT_NAME,
    read_install_receipt,
    _is_process_alive,
    _load_config,
    _load_config_with_error,
    _resolve_manifest_path,
    MODS_MANIFEST_KEY,
    cli_command_hint,
    game_wants_always_on,
    pinned_mods_snapshot,
    resolve_game_mods,
    _slot_free_already_gone,
    _slot_free_detail,
    _remove_launch_file_if_owned,
    default_state_dir,
    discover_games,
    generate_prompt,
    launch_game,
    stop_game,
)
from .save_scan import (
    format_save_scan_results,
    iter_save_files,
    scan_save_file,
    summarize_save_scan_results,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VERSION = __version__   # one constant, src/vnflight/__init__.py



def _confirm(prompt: str) -> bool:
    """Ask a yes/no question on stdin; no answer (closed stdin, EOF,
    Ctrl-C) means No, never a traceback."""
    _CONFIRM_UNANSWERED[0] = False
    if not sys.stdin.isatty():
        _CONFIRM_UNANSWERED[0] = True
        return False
    try:
        ans = input(prompt)
    except EOFError:
        # No answer to read: closed stdin, or NUL on Windows, which
        # isatty() reports as a console.
        print()
        _CONFIRM_UNANSWERED[0] = True
        return False
    except KeyboardInterrupt:
        print()
        return False
    return ans.strip().lower() in ("y", "yes")


# Set by _confirm when no answer could be read (non-terminal stdin or EOF).
_CONFIRM_UNANSWERED = [False]


def _aborted_text() -> str:
    """The line after an unconfirmed prompt; when no answer could be read,
    say how to confirm (an agent or script runs these commands)."""
    if not _CONFIRM_UNANSWERED[0]:
        return "Aborted."
    return "Aborted: no answer could be read from stdin. Re-run with --yes to confirm."


def cmd_fetch_mods(args: argparse.Namespace, client_state: ClientState) -> int:
    """Download a hash-verified adapter snapshot.

    Explicit ``url`` + ``--sha256`` win as written.  With neither, the
    snapshot pinned under ``mods_snapshot`` in vnflight.json (the one the
    release was tested with) is used, shown, and confirmed unless the
    global ``--yes`` is set.  Every download check stays in mod_fetch.
    """
    url, digest = args.url, args.sha256
    if url is None and digest is None:
        config, config_error = _load_config_with_error(
            getattr(args, "games_dir", None))
        if config_error:
            print(f"Adapter download refused: {config_error}", file=sys.stderr)
            return 1
        pinned = pinned_mods_snapshot(config)
        if pinned is None:
            print(
                "Adapter download refused: no manifest URL given and no "
                f"'mods_snapshot' entry (url + sha256) in {CONFIG_FILENAME}. "
                "Pass the HTTPS manifest URL and --sha256 explicitly, or copy "
                "the pinned 'mods_snapshot' block from vnflight.default.json.",
                file=sys.stderr,
            )
            return 1
        url, digest = pinned
        # stdout carries only the final JSON object (scripts parse it).
        print(f"Adapter snapshot pinned in {CONFIG_FILENAME} (mods_snapshot):", file=sys.stderr)
        print(f"  url:    {url}", file=sys.stderr)
        print(f"  sha256: {digest}", file=sys.stderr)
        print(f"  output: {args.output}", file=sys.stderr)
        if not getattr(args, "yes", False):
            if not _confirm("Download and verify this snapshot? [y/N]: "):
                print(_aborted_text(), file=sys.stderr)
                return 1
    elif url is None or digest is None:
        print(
            "Adapter download refused: give both the manifest URL and "
            "--sha256, or neither to use the snapshot pinned in "
            f"{CONFIG_FILENAME}.",
            file=sys.stderr,
        )
        return 1
    try:
        path = fetch_mods_manifest(url, digest, args.output,
                                   shim_path=shim_source_path(getattr(args, "games_dir", None)))
    except (OSError, ValueError) as exc:
        print(f"Adapter download failed: {exc}", file=sys.stderr)
        return 1
    # stdout stays one JSON object (scripts parse it); the wiring hint
    # goes to stderr.
    # Shown as JSON text, relative to the config folder when inside it:
    # a raw Windows path pasted into vnflight.json is an invalid \escape.
    config_root = Path(getattr(args, "games_dir", None) or _find_project_root())
    try:
        shown = Path(path).resolve().relative_to(config_root.resolve()).as_posix()
    except ValueError:
        shown = Path(path).resolve().as_posix()
    print(f'Snapshot verified. Set "mods_manifest": {json.dumps(shown)} in {CONFIG_FILENAME}, '
          "then run install-shim.", file=sys.stderr)
    print(json.dumps({"mods_manifest": str(path)}))
    return 0


def _discard_install_temporary(path: Path) -> None:
    """Remove this install's disposable file, including a copied read-only bit."""
    path = Path(path)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except PermissionError:
        info = path.lstat()
        flags = getattr(info, "st_file_attributes", 0)
        # Never change a linked file or a reparse target's attributes. Copies
        # needing rollback are removed from the disposable set by the caller.
        if (os.name != "nt" or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not flags & stat.FILE_ATTRIBUTE_READONLY
                or flags & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise
        path.chmod(info.st_mode | stat.S_IWUSR)
        path.unlink()


def _replace_installed_script(source: Path, target: Path, *, always_on=False) -> None:
    """Publish a complete file without modifying another hardlink's contents."""
    content = source.read_bytes()
    if always_on:
        old, new = _ALWAYS_ON_FROM.encode("utf-8"), _ALWAYS_ON_TO.encode("utf-8")
        if old not in content:
            raise ValueError("Cannot apply --always-on: shim enable marker is missing")
        content = content.replace(old, new, 1)
    fd, staged = tempfile.mkstemp(prefix=".vnflight-install-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copystat(source, staged)
        os.chmod(staged, os.stat(staged).st_mode | stat.S_IWUSR)
        os.replace(staged, target)
    finally:
        try:
            _discard_install_temporary(Path(staged))
        except OSError:
            pass  # Keep the original installation error; never mask it.


def _install_script_set(replacements, obsolete, *, generated=()) -> None:
    """Prepare all files first; roll back changes on errors or interruption.

    This is not a crash-atomic directory transaction. Keep backups if rollback
    itself fails, and name them in the error rather than claiming success.
    """
    temporary, backups, prepared, changed = set(), {}, [], []

    def temporary_path(target):
        fd, name = tempfile.mkstemp(prefix=".vnflight-install-", dir=str(target.parent))
        os.close(fd)
        path = Path(name)
        temporary.add(path)
        return path

    retained = None
    committed = False
    try:
        for source, target, always_on in replacements:
            staged = temporary_path(target)
            _replace_installed_script(source, staged, always_on=always_on)
            prepared.append((staged, target))
        for target, content in generated:
            staged = temporary_path(target)
            with staged.open("wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            prepared.append((staged, target))
        for target in [target for _, target in prepared] + list(obsolete):
            backup = None
            if target.exists():
                if target in obsolete and retained is None:
                    # Create only once recovery data is needed, outside game/.
                    retained = Path(tempfile.mkdtemp(prefix=".vnflight-adapter-backup-",
                                                    dir=str(obsolete[0].parent.parent)))
                backup = retained / target.name if target in obsolete else temporary_path(target)
                shutil.copy2(target, backup)
            backups[target] = backup
        try:
            for staged, target in prepared:
                changed.append(target)
                os.replace(staged, target)
            for target in obsolete:
                changed.append(target)
                target.unlink()
            committed = True
        except BaseException as exc:
            failed = []
            for target in reversed(changed):
                backup = backups[target]
                try:
                    if backup is None:
                        target.unlink(missing_ok=True)
                    else:
                        # A failed replace may have left the original untouched.
                        # Avoid manufacturing a rollback failure for that file.
                        if target.is_file() and target.read_bytes() == backup.read_bytes():
                            continue
                        os.replace(backup, target)
                except BaseException:
                    if backup is not None:
                        temporary.discard(backup)
                    failed.append("{} (backup: {})".format(target, backup or "originally absent"))
            if failed:
                raise OSError("Install failed: {}; rollback incomplete: {}".format(exc, "; ".join(failed))) from exc
            raise
    finally:
        for path in temporary:
            try:
                _discard_install_temporary(path)
            except OSError:
                pass  # Preserve the primary error and leave recoverable staging.
        if retained is not None:
            if committed:
                for backup in backups.values():
                    if backup is not None and backup.parent == retained:
                        try:
                            _discard_install_temporary(backup)
                        except OSError:
                            pass  # Keep and report anything we could not remove.
            # Nonrecursive: never remove recovery files, even after a failed install.
            try:
                retained.rmdir()
            except OSError:
                print("  Adapter recovery backups retained at: {}".format(retained), file=sys.stderr)


def cmd_install_shim(args: argparse.Namespace, client_state: ClientState) -> int:
    """Install the shim; a run that fails leaves no game/ folder it created."""
    rc = 1
    try:
        rc = _cmd_install_shim(args, client_state)
        return rc
    finally:
        created = getattr(args, "_created_game_dir", None)
        if rc != 0 and created is not None:  # failures and interruptions alike
            try:
                Path(created).rmdir()  # only if still empty
            except OSError:
                pass


def _install_plan_key(config: dict, game_id: str, game_cfg: object, root: Path,
                      shim_path: Path, no_mods: bool = False,
                      always_on: Optional[bool] = None) -> str:
    """What an install by this config entry writes: each adapter's target
    and content as the installer resolves them (an explicit list or the
    mods manifest), and whether the shim is always on. --no-mods leaves the
    installed adapters alone while an entry that manages adapters removes
    the ones it does not list, so the two never compare equal, even with
    an empty list. Command-line --no-mods and --always-on choices apply to
    every entry alike."""
    import warnings
    cfg = game_cfg if isinstance(game_cfg, dict) else {}
    flags = cfg.get("install_shim_flags") or []
    files, problems = [], []
    manages_adapters = not no_mods and not (isinstance(flags, (list, tuple)) and "--no-mods" in flags)
    if manages_adapters:
        with warnings.catch_warnings():
            # The install itself reports adapter warnings once.
            warnings.simplefilter("ignore")
            resolution = resolve_game_mods(config, game_id, cfg, root, shim_path=shim_path)
        problems = sorted(resolution.problems)
        for entry in resolution.entries:
            try:
                digest = hashlib.sha256(Path(entry["source"]).read_bytes()).hexdigest()
            except OSError:
                digest = None
            files.append([entry["target"].casefold(), digest])
    return json.dumps([manages_adapters, sorted(files), problems,
                       game_wants_always_on(cfg) if always_on is None else bool(always_on)])


def _cmd_install_shim(args: argparse.Namespace, client_state: ClientState) -> int:
    """Subcommand: install the vnflight.rpy shim (and game-specific mods) into a game."""
    game_id = args.game
    games_dir = args.games_dir
    yes = getattr(args, "yes", False)
    always_on = getattr(args, "always_on", None)
    no_mods = getattr(args, "no_mods", False)

    # 1. Locate source shim: the explicit root's own copy, else the one
    # that ships next to this code (a --games-dir holding only a config).
    root = Path(games_dir) if games_dir else _find_project_root()
    source_shim = shim_source_path(games_dir)
    if not source_shim.exists():
        print(_red(f"Error: Source shim not found at {source_shim}"))
        return 1

    # Validate before resolving a game: malformed config must not silently
    # turn a configured install into a core-only installation.
    config, config_error = _load_config_with_error(games_dir)
    if config_error:
        _output(args, f"Error: game config could not be read: {config_error}",
                {"error": f"game config could not be read: {config_error}"})
        return 1

    # 2. Locate target game
    game_path = _find_game_install_path(game_id, games_dir)
    if not game_path:
        problem = install_path_problem(game_id, games_dir)
        if not problem and game_id not in ((config or {}).get("games") or {}):
            problem = (f"No game '{game_id}' in {CONFIG_FILENAME}, and no such game directory. "
                       f'Add it under "games" in {CONFIG_FILENAME} (see docs/USER.md, The config '
                       "file), or pass the game's project directory.")
        elif not problem:
            problem = (f"Could not locate the installation of '{game_id}'. Set "
                       '"game_dir": "<the folder that contains game/>" for '
                       f"'{game_id}' in {CONFIG_FILENAME}.")
        print(_red(f"Error: {problem}"))
        return 1

    # 2b. Resolve the config entry (mods + per-game flags).  This must never
    # fail silently: a missed lookup used to skip the game's mods without a
    # word, leaving a half-installed setup.
    games_cfg = (config or {}).get("games", {})
    config_game_id: Optional[str] = game_id if game_id in games_cfg else None
    if config and config_game_id is None:
        # GOG/Steam-style invocations often pass the install directory
        # instead of the config id — match config entries by resolved
        # install path so their mods still install.
        matches = []
        for cfg_id in games_cfg:
            try:
                cfg_path = _find_game_install_path(cfg_id, games_dir)
            except Exception:
                cfg_path = None
            if not cfg_path:
                continue
            try:
                if cfg_path.resolve() == game_path.resolve():
                    matches.append(cfg_id)
            except OSError:
                continue
        # Several entries can name one installation. Pick one only when
        # they would install the same thing; otherwise the result would
        # depend on config order, so refuse before touching the game.
        plans = {_install_plan_key(config, cfg_id, games_cfg.get(cfg_id), root, source_shim,
                                   no_mods, always_on)
                 for cfg_id in matches} if len(matches) > 1 else ()
        if len(plans) > 1:
            names = ", ".join(f"'{cfg_id}'" for cfg_id in matches)
            problem = (f"'{game_id}' is the installation of several config entries "
                       f"({names}) that install different mods or settings. Re-run "
                       f"install-shim with one of those IDs instead of the directory.")
            _output(args, _red(f"Error: {problem}"),
                    {"error": problem, "candidates": list(matches)})
            return 1
        if matches:
            config_game_id = matches[0]
            print(_dim(
                f"  Matched config entry '{config_game_id}' by install path."
            ))
    game_cfg = games_cfg.get(config_game_id, {}) if config_game_id else {}
    display_id = config_game_id or game_id

    # Apply the per-game adapter installation policy.
    for flag in game_cfg.get("install_shim_flags", []) or []:
        if flag == "--no-mods":
            no_mods = True

    # Handle macOS .app bundles or games containing bundles
    target_game_dir = game_path / "game"
    if platform.system() == "Darwin" and not target_game_dir.is_dir():
        # Look for a .app bundle (the game itself or inside the folder)
        bundles = (
            [game_path] if game_path.suffix == ".app" else list(game_path.glob("*.app"))
        )
        for app in bundles:
            for sub in ["Contents/Resources/autorun/game", "Contents/Resources/game"]:
                cand = app / sub
                if cand.is_dir():
                    target_game_dir = cand
                    break
            if target_game_dir.is_dir():
                break

    # Check if game/ folder exists.  A missing game/ almost always means
    # the path is wrong (a from-zero run once created mods/game/ this way
    # because --yes answered the old "create it?" prompt), so creating it
    # takes an explicit flag rather than a confirmation.
    if not target_game_dir.is_dir():
        if not getattr(args, "create_game_dir", False):
            print(_red(
                f"Error: '{game_path}' has no 'game/' subdirectory, so it does "
                "not look like a Ren'Py game. Check the game's path in "
                f"{CONFIG_FILENAME}; if this really is the game, re-run with "
                "--create-game-dir."
            ))
            return 1
        print(_yellow(
            f"Warning: '{game_path}' has no 'game/' subdirectory; creating it "
            "(--create-game-dir)."
        ))
        os.makedirs(target_game_dir, exist_ok=True)
        args._created_game_dir = str(target_game_dir)

    target_shim = target_game_dir / "vnflight.rpy"
    try:
        receipt = read_install_receipt(target_game_dir)
    except (OSError, ValueError):
        receipt = None  # An explicit installation repairs its own metadata.
    if always_on is None and receipt:
        always_on = receipt["always_on"]
    if always_on is None and game_wants_always_on(game_cfg):
        always_on = True
    if target_shim.is_file() and always_on is None:
        # Installation activation is an owner choice, independent of resync.
        # Read bytes: a damaged copy need not decode, and repairing it is
        # exactly what this install is for.
        try:
            always_on = _ALWAYS_ON_TO.encode("utf-8") in target_shim.read_bytes()
        except OSError as exc:
            problem = (f"cannot read the installed shim to keep its activation setting ({exc}); "
                       "rerun with --always-on or --no-always-on")
            _output(args, _red(f"Error: {problem}"), {"error": problem})
            return 1

    # 3. Gather mod sources from the resolved config entry.  Every skip
    # reason is reported explicitly — install-shim is the first command a
    # new user runs and must never half-succeed silently.
    # Each mod_files entry: (source_path, target_filename, config_label)
    mod_files: list = []
    adapter_sources = []
    mods_note: Optional[str] = None
    mod_config_errors = 0
    if no_mods:
        mods_note = "mods skipped (--no-mods)"
    elif config is None:
        if config_error:
            mods_note = "mods skipped: game config could not be read (see above)"
        else:
            mods_note = (
                f"mods skipped: no {CONFIG_FILENAME} found near {root}"
            )
    elif config_game_id is None:
        mods_note = (
            f"mods skipped: no config entry matches '{game_id}' "
            f"in {CONFIG_FILENAME}"
        )
    else:
        # One truth for "which adapters belong to this game" (explicit
        # list, or the mods-repo manifest named by the top-level
        # mods_manifest key): the same resolver the stale-shim check uses.
        resolution = resolve_game_mods(config, config_game_id, game_cfg, root, shim_path=source_shim,
                                       warn_legacy=True)
        for problem in resolution.problems:
            print(_red(f"Error: {problem} (see {CONFIG_FILENAME})."))
            mod_config_errors += 1
        if resolution.origin == "manifest" and resolution.manifest_path:
            print(_dim(f"  Adapters from manifest: {resolution.manifest_path}"))
        if not resolution.entries and not resolution.problems:
            mods_note = f"no mods configured for '{config_game_id}'"
        for entry in resolution.entries:
            mod_source = entry["source"]
            mod_target_name = entry["target"]
            if not re.fullmatch(r"vnf_[A-Za-z0-9_-]+\.rpy", mod_target_name):
                print(
                    _red(
                        f"Error: Mod target '{mod_target_name}' must be a plain "
                        f"vnf_*.rpy filename with letters, digits, underscores or hyphens. "
                        f"Fix the 'target' in {CONFIG_FILENAME} or the manifest."
                    )
                )
                mod_config_errors += 1
                continue
            if not mod_source.exists():
                print(
                    _red(
                        f"Error: Mod source not found: {mod_source} "
                        f"(mapped for '{config_game_id}' in {CONFIG_FILENAME})."
                    )
                )
                mod_config_errors += 1
                continue
            mod_files.append((mod_source, mod_target_name, entry["label"]))
            try:
                provenance = adapter_record(mod_source, mod_target_name, entry.get('manifest_path'))
            except (OSError, ValueError) as exc:
                print(_red(f"Cannot record adapter source: {exc}"))
                mod_config_errors += 1
                continue
            adapter_sources.append(provenance)
            print(_dim('  Adapter source: ' + json.dumps(provenance, ensure_ascii=True, sort_keys=True)))
    if mods_note:
        style = _dim if (no_mods or "no mods configured" in mods_note) else _yellow
        print(style(f"  Note: {mods_note}"))

    # 3b. Any adapter problem refuses the whole install.  Installing the
    # shim plus "the adapters that verified" leaves a game half-adapted,
    # and the docs promise that a mismatch refuses the install.
    if mod_config_errors:
        print()
        print(_red(
            f"✗ Nothing installed for '{display_id}': {mod_config_errors} "
            "adapter problem(s) above. Fix them, or use --no-mods to install "
            "the core shim only."
        ))
        return 1

    try:
        obsolete_adapters = (_obsolete_adapter_files(
            target_game_dir, [name for _, name, _ in mod_files])
            if not no_mods and config_game_id is not None else [])
    except OSError as exc:
        print(_red(f"Cannot inspect installed adapters: {exc}"))
        return 1

    # 4. Per-file SHA-256 idempotency check
    shim_up_to_date = (
        target_shim.exists()
        and _shim_fingerprint(target_shim) in _expected_fingerprints(source_shim, always_on=always_on)
    )
    expected_shim = _expected_fingerprints(source_shim, always_on=bool(always_on))
    if not expected_shim:
        print(_red("Cannot read the source shim; nothing installed."))
        return 1
    intent = dict(version=1, always_on=bool(always_on), manage_adapters=not no_mods,
                  shim_sha256=next(iter(expected_shim)), adapter_sources=adapter_sources)
    receipt_bytes = (json.dumps(intent, sort_keys=True) + '\n').encode('utf-8')
    if (not valid_adapter_records(adapter_sources)
            or len(receipt_bytes) > RECEIPT_LIMIT):
        print(_red('Invalid or oversized adapter provenance; nothing installed.'))
        return 1
    mods_up_to_date = []
    for mod_source, mod_target_name, _label in mod_files:
        mod_target = target_game_dir / mod_target_name
        up = mod_target.exists() and _get_file_hash(mod_source) == _get_file_hash(
            mod_target
        )
        mods_up_to_date.append(up)

    if (shim_up_to_date and all(mods_up_to_date) and not mod_config_errors
            and not obsolete_adapters and receipt == intent):
        n_mods = len(mod_files)
        what = (
            f"shim + {n_mods} mod{'s' if n_mods != 1 else ''}"
            if mod_files
            else "shim"
        )
        print(_green(
            f"Everything is already up to date for '{display_id}' ({what})."
        ))
        return 0

    # 5. Confirmation
    if not yes:
        what = "shim + mods" if mod_files else "shim"
        print(f"Action: Install vnflight {what} for '{display_id}'")
        print(f"Target: {target_game_dir}")
        print()
        if shim_up_to_date:
            print(f"  [shim]  vnflight.rpy  (up to date)")
        else:
            status = "update" if target_shim.exists() else "install"
            print(f"  [shim]  vnflight.rpy  ({status})")
        for i, (mod_source, mod_target_name, mod_label) in enumerate(mod_files):
            if mods_up_to_date[i]:
                print(f"  [mod]   {mod_target_name}  (up to date)")
            else:
                status = (
                    "update"
                    if (target_game_dir / mod_target_name).exists()
                    else "install"
                )
                print(f"  [mod]   {mod_target_name}  ({status})  <-- {mod_label}")

        for obsolete in obsolete_adapters:
            print(f"  [remove] {obsolete.name} (adapter no longer configured)")

        if always_on:
            print(_dim("\n  The shim will be patched to always-on mode."))

        if not _confirm(_bold("\nConfirm installation? [y/N]: ")):
            print(_aborted_text())
            return 1

    # 6a. Invalidate compiled cache so Ren'Py recompiles the new .rpy
    # files on next launch.  Without this, Ren'Py can keep loading a
    # stale .rpyc / bytecode.rpyb that was compiled before this install,
    # making shim changes silently no-op.  Covers both the Ren'Py 7
    # layout (game/cache/bytecode.rpyb) and the Ren'Py 8 layout
    # (game/cache/bytecode-312.rpyb + py3analysis.rpyb + pyanalysis.rpyb
    # + screens.rpyb).  This runs BEFORE any file is replaced: a cache
    # file that cannot be removed (a running game holds it open on
    # Windows) refuses the install while the old files and receipt still
    # stand, so the next run is not "already up to date" and retries.
    any_updated = (not shim_up_to_date) or not all(mods_up_to_date) or bool(obsolete_adapters)
    if any_updated:
        invalidated, uncleared = [], []

        def _clear_compiled(path, shown):
            try:
                path.unlink()
            except FileNotFoundError:
                return
            except OSError as exc:
                uncleared.append(f"{shown} ({exc.strerror or exc})")
                return
            invalidated.append(shown)

        # Delete .rpyc for the installed .rpy files.
        for rpy_path in [target_shim] + [target_game_dir / name for _, name, _ in mod_files]:
            rpyc_path = rpy_path.with_suffix(".rpyc")
            if rpyc_path.exists():
                _clear_compiled(rpyc_path, rpyc_path.name)
        # Delete whole-project compiled caches; Ren'Py regenerates them
        # on launch.  Keep shaders.txt (non-python cache).
        cache_dir = target_game_dir / "cache"
        if cache_dir.is_dir():
            cache_names = {
                "pyanalysis.rpyb",
                "py3analysis.rpyb",
                "screens.rpyb",
            }
            cache_paths = [
                path for path in cache_dir.glob("bytecode*.rpyb")
                if path.is_file()
            ]
            cache_paths.extend(cache_dir / name for name in cache_names)
            for cache_path in cache_paths:
                if cache_path.exists():
                    _clear_compiled(cache_path, "cache/" + cache_path.name)
        if invalidated:
            print(_dim(f"    Cleared compiled cache: {', '.join(invalidated)}"))
        if uncleared:
            print()
            print(_red(
                f"✗ Nothing installed for '{display_id}': the old compiled cache could not "
                f"be removed: {', '.join(uncleared)}. Ren'Py would keep running the old "
                "compiled code. Close the game (and anything else using these files), "
                f"then run install-shim {display_id} again."
            ))
            return 1

    # 6. Prepare the complete update, then publish with failure rollback.
    errors = 0
    replacements = []
    if not shim_up_to_date:
        replacements.append((source_shim, target_shim, always_on))
    replacements.extend((source, target_game_dir / name, False)
                        for i, (source, name, _) in enumerate(mod_files) if not mods_up_to_date[i])
    try:
        _install_script_set(replacements, obsolete_adapters, generated=[
            (target_game_dir / INSTALL_RECEIPT_NAME,
             receipt_bytes)])
    except Exception as exc:
        print(_red(f"Installation failed: {exc}"))
        return 1
    if not shim_up_to_date:
        print(_green(f"  + Installed vnflight.rpy"))
        if always_on:
            print(_dim("    Patched: shim is always enabled (--always-on)."))

    # 7. Install mods
    for i, (mod_source, mod_target_name, _mod_label) in enumerate(mod_files):
        if mods_up_to_date[i]:
            continue
        print(_green(f"  + Installed {mod_target_name}"))

    # Only remove obsolete adapters after all requested copies succeeded.
    for obsolete in obsolete_adapters:
        print(_green(f"  - Removed obsolete adapter {obsolete.name}"))

    # 8. Summary notes
    if not always_on and not shim_up_to_date:
        print(_dim("\nNote: The shim is only active when VNFLIGHT_ENABLED=1 is set."))
        print(
            _dim(
                "  For GOG or platforms without env-var support, re-run with --always-on."
            )
        )

    # 9. Explicit final verdict — never end without saying what happened.
    total_errors = errors + mod_config_errors
    n_mods = len(mod_files)
    print()
    if total_errors:
        expected_mods = n_mods + mod_config_errors
        print(_red(
            f"✗ Install for '{display_id}' finished with {total_errors} "
            f"error(s): shim + {n_mods - errors}/{expected_mods} mods installed."
        ))
        return 1
    if mods_note and not (
        no_mods or mods_note.startswith("no mods configured")
    ):
        print(_yellow(
            f"⚠ Installed shim for '{display_id}' WITHOUT mods — {mods_note}."
        ))
        return 0
    if mods_note:
        print(_green(f"✓ Installed shim for '{display_id}' ({mods_note})."))
        return 0
    print(_green(
        f"✓ Installed shim + {n_mods} mod{'s' if n_mods != 1 else ''} "
        f"for '{display_id}'."
    ))
    return 0


# ---------------------------------------------------------------------------
# CLI command handlers
# ---------------------------------------------------------------------------


def _cli_runtime(args, *, create=False, allow_offline=False):
    runtime = getattr(args, "_credential_runtime", None)
    if runtime is None:
        runtime = open_session(bridge_url=getattr(args, "bridge", None),
            session_file=getattr(args, "session_file", None),
            selector=getattr(args, "target_slot", None),
            explicit_files={role: getattr(args, role + "_token_file", None) for role in ("admin", "launcher", "slot")},
            create=create, allow_offline=allow_offline)
        args._credential_runtime = runtime
        args.bridge = runtime.binding.bridge_url
    return runtime


def _select_cli_session(args, client_state):
    runtime = _cli_runtime(args)
    hint = getattr(args, "target_slot", None)
    if hasattr(args, "_cli_slot_prefix"):
        hint = args._cli_slot_prefix.strip("/")
    return runtime.client(selector=hint)


def _cli_state_key(session: BridgeClient) -> str:
    """The continuation row: bridge + slot + the session that reads it.

    An operator and the agent it delegated to share a reservation and often a
    data folder. One shared row let the operator's read move the agent's
    cursor and presented decision, so the agent's numeric act could pick a
    menu it never saw. Each session file keeps its own row.
    """
    key = session.bridge_url + session.slot_prefix
    runtime = getattr(session, "session_runtime", None)
    path = getattr(runtime, "path", None)
    if path is not None:
        # One file, one row, however it is spelled (case, "..", junctions).
        try:
            path = os.path.normcase(str(Path(path).resolve()))
        except OSError:
            path = os.path.normcase(str(path))
        owner = "{}|{}".format(getattr(getattr(runtime, "principal", None), "value", ""), path)
        key += "#" + hashlib.sha256(owner.encode("utf-8")).hexdigest()[:16]
    return key


def _stream_end(session):
    if getattr(session, "_stream_closed_seen", False) is not True:
        return None
    binding = getattr(getattr(session, "credential", None), "binding", None)
    return dict(process=getattr(session, "_stream_process", None),
                launch=getattr(binding, "game_launch_id", None),
                bridge=getattr(binding, "bridge_launch_id", None))


def _restore_stream_end(session, saved):
    end = saved.get("stream_end")
    binding = getattr(getattr(session, "credential", None), "binding", None)
    if (isinstance(end, dict) and end.get("launch") == getattr(binding, "game_launch_id", None)
            and end.get("bridge") == getattr(binding, "bridge_launch_id", None)):
        session._stream_closed_seen = True
        session._stream_process = end.get("process")


def _offline_stream_end(args, client_state):
    """Only a matching local reservation can replace the initial outage message."""
    from .credentials import load_session, operator_session_directory, session_credentials, Principal
    from .session_runtime import _session_selection
    from types import SimpleNamespace
    if any(getattr(args, name, None) for name in
           ("slot_token_file", "admin_token_file", "launcher_token_file")):
        return None
    path = args.session_file or os.environ.get("VNFLIGHT_SESSION_ENVELOPE")
    principal = Principal(os.environ.get("VNFLIGHT_PRINCIPAL", "operator"))
    implicit = not path
    if implicit:
        # Never fall back to an older launch if the newest file has no evidence.
        from .lib import user_data_dir
        url = args.bridge or DEFAULT_BRIDGE_URL
        directory = operator_session_directory(user_data_dir(), url)
        paths = [p for p in directory.glob("*.json") if len(p.stem) == 64]
        try:
            ranked = sorted((p.stat().st_mtime_ns, p) for p in paths)
        except OSError:
            return None
        if not ranked or (len(ranked) > 1 and ranked[-1][0] == ranked[-2][0]):
            return None
        path = ranked[-1][1]
    try:
        document = load_session(path)
        identity = _session_selection(document, args.target_slot)
        if identity is None:
            return None
        credential = session_credentials(document, identity).get("slot")
    except (OSError, CredentialError):
        return None
    if credential is None:
        return None
    binding = credential.binding
    if (binding.bridge_url != (args.bridge or document["bridge"]["url"])
            or document["principal"] != principal.value):
        return None
    # Read only local evidence. No bridge connection or command is attempted.
    session = SimpleNamespace(bridge_url=binding.bridge_url, slot_prefix="/" + str(binding.slot_id),
                              credential=credential, session_runtime=SimpleNamespace(path=path, principal=principal))
    key = _cli_state_key(session)
    if implicit and len(paths) > 1:
        # ClientState stores updated continuations last. Require agreement
        # with the newest operator file before attributing an offline exit.
        prefix = binding.bridge_url + session.slot_prefix + "#"
        if next((k for k in reversed(client_state.data) if k.startswith(prefix)), None) != key:
            return None
    saved = client_state.data.get(key, {})
    if any(saved.get(field) for field in ("active_actions", "uncertain_act_commands",
            "uncertain_command_submissions", "pending_load", "pending_input")):
        return None
    _restore_stream_end(session, saved)
    if getattr(session, "_stream_process", None) in ("gone", "exiting"):
        return session
    return None


def _make_session(args: argparse.Namespace, client_state: ClientState) -> BridgeClient:
    """Create a slot-bound client and restore its owned continuation."""
    session = _select_cli_session(args, client_state)
    # Before a submission the checkpoint must land, or nothing is sent.
    session._continuation_writer = lambda: _save_session(session, args, client_state, strict=True)
    state_key = _cli_state_key(session)
    # The live probe below validates the saved continuation (held rows included).
    saved = getattr(client_state, "data", {}).get(state_key, {})
    _restore_stream_end(session, saved)
    session._reset_gap_cursor = saved.get('reset_gap_cursor')
    session._reset_gap_held_min = saved.get('reset_gap_held_min')
    session._reset_read_held_min = saved.get('reset_read_held_min')
    session._pending_load = saved.get("pending_load")
    session._uncertain_command_submissions = command_continuation_metadata(saved.get('uncertain_command_submissions') or {})
    session._command_receipt_watches = command_receipt_watches(saved.get("command_receipt_watches") or {})
    session._uncertain_act_commands = saved.get("uncertain_act_commands") or {}
    session._accepted_act_commands = saved.get("accepted_act_commands") or {}
    session._retained_drag_commands = saved.get('retained_drag_commands') or {}
    if "drag_commands" in saved:
        raise CredentialError("Unsupported drag history. Start a new reservation before issuing commands.")
    session._auto_action_nonce_retired = {nonce: reason for nonce, reason in
        (saved.get("retired_actions") or {}).items() if reason in PERSISTED_ACTION_RETIREMENTS}
    session._pending_input = input_continuation_metadata(saved.get("pending_input"))
    session._delivered_input_results = saved.get("delivered_input_results") or []
    session.instance_id = saved.get("instance_id")
    session._instance_reset_generation = saved.get("instance_reset_generation")
    # Restore observations before probing the live epoch. The client's one
    # timeline transition policy can then retain them across an external load
    # while discarding the abandoned screen and transcript continuation.
    session.cursor = client_state.get_cursor(state_key)
    # Story below a same-stream load's boundary stays abandoned for the
    # call that reads it, not only for the call that observed the load.
    floor = saved.get("abandoned_story_floor")
    session._abandoned_story_floor = floor if type(floor) is int and floor > 0 else None
    # Rows a previous invocation polled past but never showed belong to the
    # same continuation: the live probe below applies the client's timeline
    # rule to them, exactly as for a connected client that still holds them
    # (an external load keeps unread endings; a new game drops old story).
    deferred = _client_state_deferred_events(client_state, state_key)
    if deferred:
        preserve_prefetched_events(session, deferred)
    _restore_delivered_ledger(session, client_state, state_key)
    # The reader's open/closed sections outlive a new game instance; the
    # sections it was shown are compared by content, so they may too.
    restore_section_view(session, saved.get("section_view"))
    if callable(getattr(session, "restore_text_follows", None)):
        session.restore_text_follows(saved.get("text_follows"))
    # Lines a load skipped while this call read nothing are told by the next
    # call, as MCP does.
    parked = saved.get("load_parked_unread")
    session._load_parked_unread = ([seq for seq in parked if type(seq) is int and seq > 0]
                                   if isinstance(parked, list) else None) or None
    # The earliest action id still valid for an unresolved nonce (a lifecycle
    # boundary seen while its id was unknown) is restored first: tracking
    # the nonce applies it, and a receipt older than it is not this timeline's.
    # (Its shape is checked when the client state is read.)
    session._action_boundary_floor_by_nonce.update(saved.get("action_boundary_floors") or {})
    for nonce, action_id in saved.get("active_actions", []):
        session._track_action_nonce(nonce, action_id)
    for nonce in session._uncertain_act_commands:
        session._track_action_nonce(nonce)
    for field, attribute in (('action_started', '_action_nonce_started'),
                             ('action_unknown_streak', '_action_nonce_unknown_streak')):
        getattr(session, attribute).update({nonce: value for nonce, value in
            (saved.get(field) or {}).items() if nonce in session._active_action_nonces})
    for nonce in session._active_action_nonces:
        number = (saved.get("action_numbers") or {}).get(nonce)
        if type(number) is int and number > 0:
            session._action_numbers_by_nonce[nonce] = number
        session._action_nonce_age_deadline(nonce)
    live = session.state() if callable(getattr(session, "state", None)) else {}
    identity = live.get("instance_id") if isinstance(live, dict) else None
    generation_changed = (saved.get("instance_reset_generation") is not None
                          and live.get("reset_generation") is not None
                          and saved["instance_reset_generation"] != live["reset_generation"])
    if identity and saved.get("instance_id") is not None and (
            saved.get("instance_id") != identity or generation_changed):
        # state() already kept the unread positions through _observe_instance,
        # with the client's stream rule (an archive recovery continues the
        # stream under a new instance id); the held rows were restored first.
        session._pending_input = None
        # state() already retained an unfinished same-instance load or retired
        # its ready restoration. Do not resurrect it from the saved checkpoint.
        # state() already reconciled act evidence through _observe_instance.
        # A load in this same stream retains the nonce for observation only;
        # replacing the instance or an unrelated reset clears it there.
        session._delivered_input_results = []
        # What was shown still fences a label act; its numbered table belongs
        # to the earlier timeline and is not restored.
        _restore_cli_shown_decision(session, saved, verified=False)
        # clear() normalizes a URL and would drop the session's "#owner".
        clear_row = getattr(client_state, "clear_row", None)
        if callable(clear_row):
            clear_row(state_key)
        else:  # minimal test doubles
            client_state.clear(state_key)
        session._cli_has_saved_cursor = True  # New stream: read from sequence zero.
        return session
    if not identity:
        # A failed probe is not evidence that this is the saved incarnation.
        # Keep its identity alongside its cursor so the first successful read
        # can invalidate the whole continuation before releasing any output.
        session.instance_id = saved.get("instance_id")
    session.cursor = client_state.get_cursor(state_key)
    has_cursor = getattr(client_state, "has_cursor", None)
    session._cli_has_saved_cursor = (
        bool(has_cursor(state_key)) if callable(has_cursor) else session.cursor > 0
    )
    set_binding(session, client_state.get_last_request_id(state_key))
    _restore_cli_shown_decision(session, saved, verified=True)
    if (identity and identity == saved.get("instance_id")
            and live.get("reset_generation") is not None
            and live["reset_generation"] == saved.get("instance_reset_generation")
            and saved.get("shown_screen_seq")):
        session.restore_prompt_hint(saved["shown_screen_seq"], live)
    session._cli_entry_last_shown = session.last_shown_decision
    session.rendered_receipts = list(saved.get("rendered_receipts") or [])[-64:]
    superseded = saved.get("act_superseded")
    session._act_superseded = dict(list(superseded.items())[-64:]) if isinstance(superseded, dict) else {}
    if "actionable_snapshot" in saved:
        set_binding(session, choices=saved.get("last_choices"), snapshot=saved.get("actionable_snapshot"))
    _restore_presentation_timeline(_cli_context(session), saved.get("presentation_timeline"))
    return session


def _presentation_timeline(ctx: HandlerContext) -> dict:
    """The handler's timeline position, saved as one unit for the next CLI call.

    A long-lived MCP context keeps both in memory. Without the observed
    lifecycle-marker positions, every CLI process would treat each retained
    rollback or load marker as new and reset the presentation again.
    """
    overlay = ctx.overlay
    return {"rescued_seqs": sorted(overlay.transcript_rescued_seqs),
            "source_sequences": dict(overlay.timeline_source_sequences)}


def _restore_presentation_timeline(ctx: HandlerContext, saved: Any) -> None:
    saved = saved if isinstance(saved, dict) else {}
    ctx.overlay.transcript_rescued_seqs = set(saved.get("rescued_seqs") or [])
    ctx.overlay.timeline_source_sequences = dict(saved.get("source_sequences") or {})


def _restore_cli_shown_decision(session: BridgeClient, saved: dict, *, verified: bool) -> None:
    try:
        restore_shown_decision(session, saved, verified=verified)
    except ValueError:
        # A malformed record shows nothing: numbered acts need a fresh read.
        restore_shown_decision(session, {}, verified=verified)


def _restore_delivered_ledger(session: BridgeClient, client_state: Any, state_key: str) -> None:
    """Rows an earlier invocation delivered through an act's scoped drain.

    The client filters the ordinary poll by this ledger instead of moving
    the cursor past those rows (a transaction's rows stay drainable by
    nonce).  The MCP server keeps the ledger in memory for its lifetime;
    the CLI keeps it in the session file, or every `wait` after an act
    re-reads the story the act already printed.
    """
    getter = getattr(client_state, "get_delivered_action_events", None)
    if getter is None:  # a minimal test double
        return
    try:
        payload = getter(state_key)
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    ownership: set[tuple[Optional[int], int, int]] = set()
    for item in payload.get("ownership") or []:
        try:
            gen, action_id, seq = item
            key = (
                None if gen is None else int(gen),
                int(action_id),
                int(seq),
            )
        except (TypeError, ValueError):
            continue
        # Negative source-only positions identify retired receipts. Zero
        # cannot distinguish two different corrections to one action.
        if key[1] > 0 and key[2] != 0:
            ownership.add(key)
    if not ownership:
        return
    generation = payload.get("reset_generation")
    if generation is not None:
        try:
            session._action_delivery_reset_generation = int(generation)
        except (TypeError, ValueError):
            pass
    session._delivered_action_event_ownership = ownership
    session._delivered_action_events = {
        (action_id, seq) for _gen, action_id, seq in ownership
    }


def _persist_delivered_ledger(session: BridgeClient, client_state: Any, state_key: str) -> None:
    ownership = getattr(session, "_delivered_action_event_ownership", None) or set()
    generation = getattr(session, "_action_delivery_reset_generation", None)
    payload = {
        "reset_generation": generation,
        "ownership": sorted(
            [
                [None if g is None else int(g), int(a), int(s)]
                for g, a, s in ownership if s != 0
            ],
            key=lambda item: (-1 if item[0] is None else item[0], item[1], item[2]),
        ),
    }
    setter = getattr(client_state, "set_delivered_action_events", None)
    if setter is not None:  # absent only on a minimal test double
        setter(state_key, payload)


def _client_state_deferred_events(client_state: Any, state_key: str) -> list:
    getter = getattr(client_state, "get_deferred_events", None)
    if getter is None:  # a minimal test double
        return []
    try:
        return list(getter(state_key) or [])
    except Exception:
        return []


def _save_session(
    session: BridgeClient, args: argparse.Namespace, client_state: ClientState,
    *, strict: bool = False,
) -> None:
    """Persist the continuation; after an action, a failed write is a note.

    A verb's own result is already decided (often already printed) when it
    saves: a failure there must not turn into a bare Errno and a second
    --json document. ``main`` reports it once, after the result.
    The pre-submission writer passes ``strict`` and still refuses to send.
    """
    try:
        _write_session(session, args, client_state)
    except (OSError, RuntimeError) as exc:
        if strict:
            raise
        if getattr(args, "_continuation_save_error", None) is None:
            args._continuation_save_error = str(exc) or type(exc).__name__
            args._continuation_fenced = isinstance(exc, ContinuationInvalidated)


def _report_continuation_save_error(args: argparse.Namespace, rc: int) -> int:
    """One stderr note when the command ran but its checkpoint was not saved."""
    error = getattr(args, "_continuation_save_error", None)
    if error is None:
        return rc
    if getattr(args, "_continuation_fenced", False):
        # A stop of this slot fenced the checkpoint while the command ran.
        print(_red("The command ran (its result is above); its CLI checkpoint was not saved because "
                   "the slot was stopped meanwhile ({}).".format(error)), file=sys.stderr)
    else:
        print(_red("The command ran (its result is above), but the CLI continuation could not be saved: "
                   "{}. The next CLI call may show story rows again or miss some; read state before "
                   "the next input.".format(error)), file=sys.stderr)
    return rc or 1


def _write_session(
    session: BridgeClient, args: argparse.Namespace, client_state: ClientState
) -> None:
    """Persist cursor, request ID and the unconsumed event stash.

    A verb that waited for a nonce-matched ``command_result`` may have
    polled past story rows; the client stashes those in
    ``_prefetched_events`` for its next poll and advances the cursor.  The
    MCP server is long-lived and drains that stash on its next wait; this
    process is about to exit.  Persist the stash itself so the next
    invocation restores it (``_make_session``) and its first poll shows
    those rows.  Rewinding the cursor instead is not enough: an explicit
    ``--slot`` wait attaches at the active decision and fast-forwards the
    cursor past them again, while the stash survives attachment.
    """
    state_key = _cli_state_key(session)
    client_state.set_cursor(state_key, session.cursor)
    setter = getattr(client_state, "set_deferred_events", None)
    if setter is not None:  # absent only on a minimal test double
        setter(state_key, list(getattr(session, "_prefetched_events", None) or []))
    _persist_delivered_ledger(session, client_state, state_key)
    client_state.set_last_request_id(state_key, session.last_request_id)
    if callable(getattr(client_state, "set_continuation_metadata", None)):
        client_state.set_continuation_metadata(state_key, {
            "instance_id": getattr(session, "instance_id", None),
            "instance_reset_generation": getattr(session, "_instance_reset_generation", None),
            "stream_end": _stream_end(session),
            "reset_gap_cursor": getattr(session, '_reset_gap_cursor', None),
            "reset_gap_held_min": getattr(session, '_reset_gap_held_min', None),
            "reset_read_held_min": getattr(session, '_reset_read_held_min', None),
            "abandoned_story_floor": getattr(session, "_abandoned_story_floor", None),
            "load_parked_unread": list(getattr(session, "_load_parked_unread", None) or []),
            **shown_decision_snapshot(session),
            "shown_screen_seq": (getattr(session, "_last_delivered_actionable_screen", None) or {}).get("_seq"),
            "rendered_receipts": list(getattr(session, "rendered_receipts", None) or [])[-64:],
            "act_superseded": dict(list((getattr(session, "_act_superseded", None) or {}).items())[-64:]),
            "pending_load": getattr(session, "_pending_load", None),
            "uncertain_command_submissions": command_continuation_metadata(getattr(session, '_uncertain_command_submissions', {})),
            "command_receipt_watches": command_receipt_watches(getattr(session, "_command_receipt_watches", {})),
            "uncertain_act_commands": getattr(session, "_uncertain_act_commands", {}),
            "accepted_act_commands": getattr(session, "_accepted_act_commands", {}),
            "action_numbers": getattr(session, "_action_numbers_by_nonce", {}),
            "action_started": getattr(session, "_action_nonce_started", {}),
            "action_unknown_streak": getattr(session, "_action_nonce_unknown_streak", {}),
            'retained_drag_commands': getattr(session, '_retained_drag_commands', {}),
            "retired_actions": {nonce: reason for nonce, reason in
                getattr(session, "_auto_action_nonce_retired", {}).items()
                if reason in PERSISTED_ACTION_RETIREMENTS},
            "pending_input": input_continuation_metadata(getattr(session, "_pending_input", None)),
            "delivered_input_results": getattr(session, "_delivered_input_results", []),
            "actionable_snapshot": session.last_actionable_snapshot,
            "last_choices": session.last_choices,
            "active_actions": [[nonce, session._action_ids_by_nonce.get(nonce)]
                               for nonce in getattr(session, "_active_action_nonces", [])],
            "action_boundary_floors": {nonce: floor for nonce, floor in
                getattr(session, "_action_boundary_floor_by_nonce", {}).items()
                if nonce in getattr(session, "_active_action_nonces", [])},
            "presentation_timeline": _presentation_timeline(_cli_context(session)),
            "section_view": getattr(session, "section_view", None),
            # A declared surface is held once across CLI calls too.
            "text_follows": (session.text_follows_checkpoint()
                             if callable(getattr(session, "text_follows_checkpoint", None)) else []),
        })
    client_state.save()


def _mark_current_events_seen_for_explicit_wait(
    session: BridgeClient,
    args: argparse.Namespace,
) -> None:
    """Attach once; subsequent CLI processes must drain their saved continuation."""
    if not getattr(args, "target_slot", None):
        return
    if getattr(session, "_cli_has_saved_cursor", False):
        return
    def _warn(error: str) -> None:
        _wait_trace(
            args,
            "mark_current_events_seen_failed",
            error=error,
        )

    session.attach_to_running_slot(warn=_warn)


def _output(args: argparse.Namespace, text: str = "", data: Any = None, *, confirmation: bool = False):
    """Print human-readable text or JSON depending on --json flag."""
    if args.json:
        if data is not None:
            print(json.dumps(data, indent=2, ensure_ascii=False, default=str), flush=True)
        else:
            print(json.dumps({"message": text}, ensure_ascii=False), flush=True)
    else:
        if text:
            if confirmation and getattr(args, "quiet", False):
                return
            print(text, flush=True)


def _bridge_is_up(session: Any) -> bool:
    """Probe bridge reachability (duck-typed for test fakes).

    Sessions without an ``is_up`` probe are treated as up so read-only
    commands keep their current behavior with minimal fakes.
    """
    probe = getattr(session, "is_up", None)
    if not callable(probe):
        return True
    try:
        return bool(probe())
    except Exception:
        return False


def _bridge_unreachable_error(args: argparse.Namespace, session: Any) -> int:
    """Report a dead bridge loudly and return a non-zero exit code.

    A dead bridge previously looked like quiet success ("no events",
    "no state", exit 0) because the HTTP client swallows connection
    errors. It is the one outage refusal every tool gives (R1-1): a CLI
    session is bound to a game, so "launch a game first" would replace it.
    """
    from .action_outcome import bridge_outage_refusal, reservation_ended_refusal
    from .presentation_lane import bridge_outage_message
    process = getattr(session, "_stream_process", None)
    if getattr(session, "_stream_closed_seen", False) is True and process in ("gone", "exiting"):
        ended = reservation_ended_refusal(process)
        return _emit_cli_result(args, ended)
    return _emit_cli_result(args, bridge_outage_refusal(
        error=bridge_outage_message(None, session.bridge_url), bridge=session.bridge_url))


def _slot_access_denied(session: Any) -> bool:
    """True when the session's last data request was rejected with 403."""
    return getattr(session, "last_http_status", None) in (401, 403, 410)


def _access_denied_error(args: argparse.Namespace, session: Any) -> int:
    """Report a 403 (reserved slot / require-token bridge) distinctly.

    A 403 used to collapse into {}/None in BridgeClient and render as
    "no game is connected. Check 'vnflight.py slots'" — misleading: the
    game is right there, the caller just lacks the slot's token.
    """
    slot = str(getattr(session, "slot_prefix", "") or "").lstrip("/")
    slot_part = f"slot '{slot}'" if slot else "the target slot"
    detail = getattr(session, "last_http_error", None)
    detail_part = f" Bridge said: {detail}" if detail else ""
    ended = getattr(session, "last_http_status", None) == 410
    msg = (f"Reservation ended for {slot_part}; use its owner session for cleanup."
           if ended else f"Access denied for {slot_part}; use a provisioned --session-file for this reservation.")
    msg += detail_part
    _output(
        args,
        _red(f"✗ {msg}"),
        {
            "success": False,
            "error": "reservation_ended" if ended else "access_denied",
            "message": msg,
            "bridge": session.bridge_url,
            "slot": slot or None,
        },
    )
    return 1


def _wait_trace(args: argparse.Namespace, event: str, **details: Any) -> None:
    """Emit compact wait-loop diagnostics without changing normal output."""
    if not (
        getattr(args, "trace_wait", False)
        or os.environ.get("VNFLIGHT_TRACE_WAIT")
    ):
        return
    payload = {"event": event}
    payload.update(details)
    print(
        "[wait-trace] " + json.dumps(payload, ensure_ascii=False, default=str),
        file=sys.stderr,
        flush=True,
    )


def _config_warnings(config: Optional[dict], games_dir: Optional[str]) -> list:
    """One-line warnings about a config that loads but cannot work as is."""
    warnings: list = []
    raw = (config or {}).get(MODS_MANIFEST_KEY)
    if isinstance(raw, str) and raw.strip():
        root = Path(games_dir) if games_dir else _find_project_root()
        path = _resolve_manifest_path(config or {}, root)
        if path is None or not path.exists():
            warnings.append(
                f"{MODS_MANIFEST_KEY}: '{raw}' does not exist; point it at an "
                "adapter manifest.json (fetch-mods downloads one) or remove "
                "the key. See docs/USER.md, Adapters."
            )
    return warnings


def cmd_games(args: argparse.Namespace, client_state: ClientState) -> int:
    config, _config_error = _load_config_with_error(args.games_dir)
    for warning in _config_warnings(config, args.games_dir):
        # stderr, so --json stdout stays one object.
        print(_yellow(f"Warning: {warning}"), file=sys.stderr)
    games = discover_games(args.games_dir)
    if not games:
        if config is not None:
            # A config that exists but lists no game (the untouched
            # template) is a normal first step, not an error.
            hint = (
                f'No games configured yet; add one under "games" in '
                f"{CONFIG_FILENAME} (see README, Quick Install)."
            )
            _output(args, _yellow(hint), {"games": [], "hint": hint})
            return 0
        root = Path(args.games_dir) if args.games_dir else _find_project_root()
        error = (
            f"No games found: there is no {CONFIG_FILENAME} in {root}. Copy "
            f"vnflight.default.json to {CONFIG_FILENAME} there and add your game "
            'under "games" (see docs/USER.md, The config file).'
        )
        _output(args, _red(error), {"games": [], "error": error})
        return 1

    if args.json:
        _output(
            args,
            data={
                "games": [
                    {
                        "id": g["id"],
                        "short_desc": g["short_desc"],
                        "has_briefing": g["has_briefing"],
                        **({"briefing_error": g["briefing_error"]} if g.get("briefing_error") else {}),
                        "mods": g.get("mods"),
                    }
                    for g in games
                ]
            },
        )
    else:
        # The listing an MCP agent reads (one wording set).
        print(render_tool_text("games", {"games": [
            {"id": g["id"], "short_desc": g["short_desc"], "mods": g.get("mods"),
             **({"briefing_error": g["briefing_error"]} if g.get("briefing_error") else {})}
            for g in games]}))
    return 0


def cmd_slots(args, client_state):
    client = _cli_runtime(args).client("admin")
    if getattr(args, "reap_stale", False):
        if not getattr(args, "admin_override", False):
            raise CredentialError("Administrative reaping requires --admin-override")
        client.admin_override = True
    slot_list = client.list_slots()
    if slot_list is None:
        if _slot_access_denied(client):
            return _access_denied_error(args, client)
        _output(
            args,
            _red("Could not reach bridge or bridge does not support slots."),
            {"success": False, "error": "unreachable"},
        )
        return 1
    if getattr(args, "reap_stale", False):
        results = _reap_stale_slots(client, slot_list)
        if args.json:
            _output(args, data={"slots": slot_list, "reap": results})
        else:
            if not results:
                print("No stale game slots to reap.")
            else:
                for result in results:
                    status = result["status"]
                    prefix = _green("freed") if result["freed"] else _yellow("kept")
                    reason = result.get("reason") or status
                    detail = result.get("detail")
                    line = (
                        f"{prefix}: slot {result['slot_id']} "
                        f"{result.get('game_id') or '?'} ({reason})"
                    )
                    if detail:
                        line += f": {detail}"
                    print(line)
        return 0 if all(result["ok"] for result in results) else 1
    if not slot_list:
        _output(args, "No active game slots.", {"slots": []})
        return 0
    if args.json:
        _output(args, data={"slots": slot_list})
    else:
        print(_bold("Active game slots:"))
        for s in slot_list:
            status = s.get("status", "?")
            pending = " [PENDING]" if s.get("has_pending_request") else ""
            print(
                f"  Slot {s['slot_id']:2d}  {_green(s.get('game_id', '?')):30s}  "
                f"{status}{pending}  (events: {s.get('event_counter', 0)})"
            )
    return 0


def _slot_stale_reason(slot: dict) -> str | None:
    status = slot.get("status")
    if status == "ended":
        return "ended"
    pid = slot.get("game_pid")
    if pid:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return None
        if not _is_process_alive(pid_int):
            return "dead_pid"
    return None


def _reap_stale_slots(client: BridgeClient, slot_list: list[dict]) -> list[dict]:
    results: list[dict] = []
    for slot in slot_list:
        reason = _slot_stale_reason(slot)
        if reason is None:
            continue
        slot_id = slot.get("slot_id")
        ok, data = client.free_slot(slot_id)
        if not ok and _slot_free_already_gone(data):
            ok = True
        results.append({
            "slot_id": slot_id,
            "game_id": slot.get("game_id"),
            "status": slot.get("status"),
            "game_pid": slot.get("game_pid"),
            "reason": reason,
            "freed": ok,
            "ok": ok,
            "detail": data.get("message") or data.get("error") or "",
        })
    return results


def cmd_briefing(args: argparse.Namespace, client_state: ClientState) -> int:
    games = discover_games(args.games_dir)
    game = next((g for g in games if g["id"] == args.game), None)
    if not game:
        _output(
            args,
            _red(f"Game '{args.game}' not found."),
            {"error": f"Game '{args.game}' not found."},
        )
        return 1
    if game.get("briefing_error"):
        _output(args, _red(game["briefing_error"]), {"error": game["briefing_error"]})
        return 1
    if not game["has_briefing"]:
        _output(
            args,
            _yellow(f"No briefing found for '{args.game}'."),
            {"error": f"No briefing for '{args.game}'"},
        )
        return 1

    if args.json:
        _output(args, data={"game": args.game, "briefing": game["briefing"]})
    else:
        print(game["briefing"])
    return 0


def _explicit_launch_flag_profile_overrides(
    args: argparse.Namespace,
) -> Dict[str, str]:
    """Profile keys that explicit launch flags must win over.

    ``launch <game> --fast-forward`` sends ``fast_forward_on`` right after
    the game connects; auto-applying a default profile whose
    ``fast_forward: false`` afterwards silently reverted the explicit flag
    (self-clobber).  Same interplay for the launch default vs the profile's
    ``auto_advance`` keys.  Returns {profile_key: flag} for every conflict.
    """
    skip_keys: Dict[str, str] = {}
    if getattr(args, "fast_forward", False):
        skip_keys["fast_forward"] = "--fast-forward"
    if getattr(args, "auto", False):
        # Named by what was kept, not by a flag: auto-advance is the launch
        # default.
        skip_keys["auto_advance"] = LAUNCH_AUTO_ADVANCE_REASON
        skip_keys["auto_advance_on_start"] = LAUNCH_AUTO_ADVANCE_REASON
    return skip_keys


def _auto_apply_default_profile(
    args: argparse.Namespace,
    session: BridgeClient,
    client_state: ClientState,
    *,
    emit: bool = True,
) -> Dict[str, Any]:
    """If the game has a default_profile in config, apply it silently.

    Profile keys that conflict with explicit launch flags are skipped so
    the flag the user just typed survives the auto-applied profile.
    """
    if getattr(args, "defer_default_profile", False):
        return {}
    config = _load_config(getattr(args, "games_dir", None))
    if not config:
        return {}
    game_cfg = (config.get("games") or {}).get(args.game, {})
    if not isinstance(game_cfg, dict):
        game_cfg = {}
    profile_name = game_cfg.get("default_profile")
    if not profile_name:
        return {}
    skip_keys = _explicit_launch_flag_profile_overrides(args)
    ok, msg, _data = _apply_profile(
        profile_name,
        session,
        args,
        client_state,
        quiet=True,
        skip_keys=skip_keys,
    )
    if ok:
        skipped = _data.get("skipped") or []
        kept_note = ""
        if skipped:
            kept_flags = sorted({entry["reason"] for entry in skipped})
            kept_note = f" (kept {', '.join(kept_flags)})"
        result = {
            "profile_applied": profile_name,
            "profile_skipped_keys": skipped,
        }
        note = None
        profile_cfg = (config.get("profiles") or {}).get(profile_name)
        if not getattr(args, "auto", True) and isinstance(profile_cfg, dict):
            # --no-auto lets the profile decide; say when it decided "on",
            # or the agent expects line-by-line play. Each
            # case names only the setting that is on.
            hint = cli_command_hint()
            label = render_game_label(profile_name)
            now = profile_cfg.get("auto_advance") is True
            on_start = profile_cfg.get("auto_advance_on_start") is True
            commands = [f"`{hint} set {key} false`" for key, on in (
                ("auto_advance", now), ("auto_advance_on_start", on_start)) if on]
            if now:
                note = f"Auto-advance is on from profile '{label}'."
            elif on_start:
                note = f"Profile '{label}' turns auto-advance on when a new game starts."
            if note:
                note += " For line-by-line play, run {}.".format(" and ".join(commands))
                result["auto_advance_note"] = note
        if emit:
            _output(
                args,
                _green(f"✓ Auto-applied profile '{profile_name}'{kept_note}")
                + (f"\n{note}" if note else ""),
                result,
            )
        return result
    else:
        result = {"profile_error": msg, "profile_name": profile_name}
        if emit:
            _output(
                args,
                _red(f"⚠ Default profile '{render_game_label(profile_name)}': {render_game_text(msg)}"),
                result,
            )
    return result


def _has_default_profile(args: argparse.Namespace) -> bool:
    """Return whether this launch has child-owned default-profile work."""
    if getattr(args, "defer_default_profile", False):
        return False
    config = _load_config(getattr(args, "games_dir", None))
    if not config:
        return False
    game_cfg = (config.get("games") or {}).get(args.game, {})
    return isinstance(game_cfg, dict) and bool(game_cfg.get("default_profile"))


def _checkpoint_launched_slot(args: argparse.Namespace, client_state: ClientState) -> None:
    """Read a game this session launched from its first line.

    Without a saved position, the first `--slot N wait` attaches at the
    current point (attach means "start from now") and skips the opening
    story, while the same wait without --slot read it. Best effort: a launch
    whose position cannot be saved keeps that attach behaviour.
    """
    try:
        session = _select_cli_session(args, client_state)
        key = _cli_state_key(session)
        has_cursor = getattr(client_state, "has_cursor", None)
        if callable(has_cursor) and not has_cursor(key):
            client_state.set_cursor(key, 0)
            client_state.save()
    except (OSError, RuntimeError, ValueError, CredentialError):
        pass


def _story_wait_budget(args):
    from .act_settle import STORY_WINDOW_LIMITS
    supplied = getattr(args, "timeout", None)
    return STORY_WINDOW_LIMITS[1] if supplied is None else supplied


def cmd_launch(args: argparse.Namespace, client_state: ClientState) -> int:
    launch_started = time.monotonic()
    fast_forward = getattr(args, "fast_forward", False)
    auto_advance = getattr(args, "auto", False)
    timeout = getattr(args, "timeout", None)
    save_slot = getattr(args, "save_slot", None)
    launch_diagnostics: Dict[str, Any] = {}
    success, msg, _slot_id = launch_game(
        args.game,
        args.bridge,
        args.games_dir,
        fast_forward,
        auto_advance,
        client_state,
        connect_timeout=timeout,
        runtime_factory=lambda: _cli_runtime(args, create=True),
        save_slot=save_slot,
        diagnostics=launch_diagnostics,
        debug=getattr(args, "shim_debug", None),
    )
    if success:
        if _slot_id is not None:
            # Bind post-launch display/wait to the slot we just created.
            # Otherwise a multi-game bridge can make the follow-up state
            # lookup ambiguous even though launch itself succeeded.
            setattr(args, "target_slot", str(_slot_id))
        # Registration is done; the follow-up reads and checkpoints this
        # slot's session row, so it owns the slot like any other command
        # (fresh state, stop fence) instead of writing a stale snapshot.
        invocation = getattr(client_state, "invocation", None)
        follow_up = contextlib.ExitStack()
        if callable(invocation) and _slot_id is not None and args.bridge:
            try:
                follow_up.enter_context(invocation(args.bridge, slot="/" + str(_slot_id)))
            except RuntimeError as exc:
                # The game is running; a bare error would invite a relaunch,
                # which replaces it. Report the launch and what was skipped.
                skipped = {"follow_up_skipped": True, "warning": str(exc)}
                note = f"Post-launch display/wait skipped: {exc}"
                if _has_default_profile(args):
                    # The default profile is applied only by that follow-up.
                    profile = (_load_config(getattr(args, "games_dir", None)).get("games") or {}).get(
                        args.game, {}).get("default_profile")
                    skipped.update(profile_skipped=profile)
                    note += f" The default profile was not applied; run `vnflight set --profile {profile}`."
                _output(args, _green(f"✓ {msg}") + "\n" + _yellow(note),
                        {"success": True, "message": msg, "slot_id": _slot_id, **skipped,
                         **launch_diagnostics})
                return 0
        with follow_up:
            _checkpoint_launched_slot(args, client_state)
            quiet = getattr(args, "quiet", False)
            quiet_profile_result: Dict[str, Any] = {}
            if quiet and _has_default_profile(args):
                # Quiet is an output policy, not a launch-policy switch. Apply the
                # configured profile before emitting the one JSON launch receipt.
                session = _make_session(args, client_state)
                quiet_profile_result = _auto_apply_default_profile(
                    args, session, client_state, emit=False,
                )
            # Suppress launch confirmation in quiet mode.
            if not quiet:
                _output(
                    args,
                    _green(f"✓ {msg}"),
                    {"success": True, "message": msg, **launch_diagnostics},
                )
            else:
                receipt = {
                    "success": True,
                    "message": msg,
                    "slot_id": _slot_id,
                }
                receipt.update(launch_diagnostics)
                receipt.update(quiet_profile_result)
                _output(args, data=receipt)
            if getattr(args, "wait", False):
                session = _make_session(args, client_state)
                if not quiet:
                    _auto_apply_default_profile(args, session, client_state)
                wait_started_at = time.monotonic()
                budget = _story_wait_budget(args)
                if timeout is not None:
                    budget = max(0.0, budget - (wait_started_at - launch_started))
                rc = _perform_wait(session, args, client_state, budget)
                if args.json:
                    # A separate, later JSON object rather than threading this
                    # through _perform_wait's many internal exit points -- it
                    # already emits the wait outcome itself.  first_choice_after_s
                    # is elapsed time regardless of outcome (success or timeout);
                    # callers that want "did it actually reach a choice" still
                    # read the preceding status/event JSON.
                    _output(
                        args,
                        data={
                            "first_choice_after_s": round(
                                time.monotonic() - wait_started_at, 3
                            ),
                        },
                    )
                return rc
            elif not getattr(args, "quiet", False):
                # Show the title screen's controls after launch (poll briefly):
                # the state view, which also binds them for the next act, so
                # an act names a control that is really on screen. Polls that
                # wait for the title show nothing, so they record nothing; only
                # the reply printed is delivered, like the state command's.
                session = _make_session(args, client_state)
                _auto_apply_default_profile(args, session, client_state)
                title = None
                probe = {}
                shown = False
                for _ in range(10):
                    time.sleep(0.5)
                    with private_read(session):
                        state = session.state()
                    ctx = (state.get("context") if state else None) or {}
                    title = ctx if ctx.get("context") == "main_menu" else None
                    probe = {}
                    if title is None:
                        continue
                    probe = _private_state_read(_cli_context(session, args), _cli_format(args)) or {}
                    # A frame with only disabled or info rows (a fade-in, a
                    # version label) is no title to act on yet: poll again.
                    if probe.get("controls") or has_actionable_screen_buttons(probe.get("_data")):
                        result = handle_tool(_cli_context(session, args), "state", {
                            "format": _cli_format(args), "brief": True})
                        if not args.json:
                            print()
                        _emit_cli_result(args, result, json_tool="state")
                        _save_session(session, args, client_state)
                        shown = True
                        break
                    if probe.get("unread_story"):
                        # Only wait reads queued story; more polls would sit
                        # out the remaining 4.5 s for the same answer.
                        break
                if not shown and title is not None:
                    # The last poll saw the title, but no control on it yet.
                    # Story still unread ahead of it (a studio card, a title
                    # line) is read with wait; state would only say so.
                    _save_session(session, args, client_state)
                    unread = bool(probe.get("unread_story"))
                    if args.json:
                        _output(args, data=dict({"context": title}, **(
                            {"unread_story": True} if unread else {})))
                    elif unread:
                        print()
                        print(_dim("The title screen is up, after some story. {} to read it and see "
                                   "the title's controls.".format(tool_ref("wait", verb="Call"))))
                    else:
                        print()
                        print(_dim("The title screen is up. {} to see its controls.".format(
                            tool_ref("state", verb="Read"))))
    elif isinstance(launch_diagnostics.get("prior_stop"), dict):
        # The prior game's stop stopped short: its verdict (refused before any
        # signal, unconfirmed after one) is this launch's.
        prior = launch_diagnostics["prior_stop"]
        return _emit_cli_result(args, dict(prior, error=msg, prior_stop=dict(prior)))
    else:
        error_data = {"success": False, "error": msg}
        error_data.update(launch_diagnostics)
        if _slot_id is not None:
            error_data.update({
                "partial_launch": True,
                "slot_id": _slot_id,
            })
            if launch_diagnostics.get("slow_start"):
                # The game may still come up in this reserved slot: its first
                # `--slot N wait` reads it from the start, as after a launch.
                setattr(args, "target_slot", str(_slot_id))
                _checkpoint_launched_slot(args, client_state)
        _output(args, _red(f"✗ {msg}"), error_data)
    return 0 if success else 1


def cmd_claims(args, client_state=None):
    from .credentials import Principal, load_session
    from .launch_execution import list_claims, reclaim_claim, remove_private_storage
    principal = os.environ.get('VNFLIGHT_PRINCIPAL', 'operator')
    envelope = getattr(args, 'session_file', None) or os.environ.get('VNFLIGHT_SESSION_ENVELOPE')
    if (principal != Principal.OPERATOR.value or
            envelope and load_session(envelope)['principal'] != Principal.OPERATOR.value):
        raise CredentialError('Launch claims are operator-only')
    if args.release:
        reclaim_claim(args.release, abandon_unverified=args.abandon_unverified)
    if args.remove_storage:
        remove_private_storage(args.remove_storage)
    if getattr(args, 'prune_project', None):
        remove_private_storage(args.prune_project, project_only=True)
    details = getattr(args, "all", False)
    rows = list_claims(details=details)
    if details or not rows:
        data = {"claims": rows}
        text = json.dumps(rows, indent=2)
    else:
        # Claims coordinate all data directories of this OS user.
        from collections import Counter
        phases = dict(Counter("unreadable" if row.get("unreadable") else
                              row.get("phase") or "unknown" for row in rows))
        text = ("{} launch claims across this OS account ({}). "
                "Run claims --all for IDs, paths and blockers.").format(
                    len(rows), ", ".join(f"{key}: {value}" for key, value in sorted(phases.items())))
        data = {"claim_count": len(rows), "phases": phases, "note": text}
    if args.remove_storage:
        data["removed_storage"] = args.remove_storage
        text = f"Removed private storage at {args.remove_storage}." + ("\n" + text if rows else "")
    _output(args, text, data)
    return 0


def cmd_stop(args, client_state):
    target = getattr(args, "game", None) or getattr(args, "target_slot", None)
    bridge_only = getattr(args, "bridge_only", False)
    abandon = getattr(args, 'abandon_unverified', False)
    if abandon and (bridge_only or not getattr(args, 'game', None)):
        return _emit_cli_result(args, {'error': '--abandon-unverified requires one named game or reservation'})
    if bool(target) == bool(bridge_only):
        message = "Specify a game or --slot to stop, or --bridge-only for an owned empty bridge"
        _output(args, _red(message), {"success": False, "error": message})
        return 1
    runtime = _cli_runtime(args, allow_offline=True)
    if abandon:
        from .session_runtime import abandon_unverified_cleanup
        outcome = {}
        identity, slot_id = abandon_unverified_cleanup(runtime, target, outcome)
        released = outcome.get('claim_released') is True
        _output(args, 'Cleanup abandoned for ' + identity + '. The game may still be running. '
                'No process was signalled. ' + ('The installation claim was explicitly released.'
                                                if released else 'No installation claim was held.'),
                dict(success=True, game_launch_id=identity, slot_id=slot_id, cleanup_abandoned=True,
                     claim_released=released))
        return 0
    if bridge_only:
        stop_session_bridge(runtime)
        _output(args, "Stopped owned bridge", {"success": True})
        return 0
    identity, before = runtime.selected(target)
    # A reservation that never started a game (a refused or unspawned launch)
    # is released, not "stopped": say so, so a real game elsewhere is not
    # taken for stopped. A store launch may have started one; it keeps the
    # ordinary wording.
    never_ran = (before.get("status") in ("pending", "cancelled", "expired")
                 and "process" not in before and "launch_file" not in before)
    warnings = []
    try:
        slot_id = stop_reservation(runtime, identity, warnings=warnings, retained_raises=True)
    except StopIncomplete as exc:
        # Phase-tagged: a refusal before any signal, unconfirmed after one.
        return _emit_cli_result(args, stop_incomplete_result(
            exc, game_launch_id=identity, slot_id=before.get("slot_id"),
            **({"session_file": str(runtime.path)} if getattr(runtime, "path", None) else {}),
            **({"warnings": warnings} if warnings else {})))
    if slot_id is not None:
        slot_key = runtime.binding.bridge_url + "/" + str(slot_id)
        # Every session's row for this reservation (see _cli_state_key), plus
        # the plain bridge/slot scope: the invocation fence that stops an
        # in-flight reader's stale checkpoint is keyed by that scope.
        session_rows = [key for key in list(getattr(client_state, "data", {}))
                        if key.startswith(slot_key + "#")]
        for key in [slot_key] + session_rows:
            client_state.invalidate_continuation(key)
            # Archive reads still use this reader's cursor and deferred rows.
            # The live instance probe discards them for a replacement game.
            if key != slot_key and client_state.data[key].get("instance_id"):
                continue
            client_state.set_cursor(key, 0)
            client_state.set_deferred_events(key, [])
            client_state.set_delivered_action_events(key, {})
        try:
            client_state.save()
        except OSError as exc:
            # The stop itself is done and recorded; this file only keeps the
            # CLI's reading position for the stopped game.
            warnings.append("The CLI's reading position could not be saved ("
                            + (exc.strerror or str(exc)) + "); the stop itself completed.")
    # A retained cleanup record means the game's exit is unconfirmed; say so
    # in the receipt, not only in a warning. After a signal
    # stop_reservation raised it above as the unconfirmed result.
    cleanup_unconfirmed = bool((runtime.refresh()["reservations"].get(identity) or {}).get("cleanup_pending"))
    receipt = {"success": True, "slot_id": slot_id, "game_launch_id": identity, "warnings": warnings}
    if cleanup_unconfirmed:
        receipt.update(cleanup_unconfirmed=True, retry_safe=False)
    elif never_ran:
        receipt["no_game_running"] = True
        from .launch_execution import local_session_running, stop_command_for
        elsewhere = local_session_running(runtime, before.get("game_id"))
        if elsewhere is not None:
            receipt["running_elsewhere"] = dict(game_id=before["game_id"], session_file=elsewhere[0],
                                                slot_id=elsewhere[1],
                                                stop_command=stop_command_for(elsewhere[0], before["game_id"]))
    # The stop text an MCP agent reads (one wording set).
    _output(args, render_tool_text("stop", receipt), receipt)
    return 0


def cmd_delegate(args, client_state):
    runtime = _cli_runtime(args)
    path = delegate_session(runtime, args.game, args.out_session_file)
    _output(args, "Provisioned session: " + path, {"success": True, "session_file": path})
    return 0


def cmd_prompt(args: argparse.Namespace, client_state: ClientState) -> int:
    games = discover_games(args.games_dir)
    game = next((g for g in games if g["id"] == args.game), None)
    if not game:
        _output(
            args,
            _red(f"Game '{args.game}' not found."),
            {"error": f"Game '{args.game}' not found."},
        )
        return 1

    prompt_text = generate_prompt(game, getattr(args, "games_dir", None))
    if args.json:
        _output(args, data={"game": args.game, "prompt": prompt_text})
    else:
        print(prompt_text)
    return 0


def _read_full_history(session: BridgeClient, identity: Optional[list] = None) -> Optional[list]:
    """The bridge's whole retained history for `poll --all`, or None on failure.

    A display read beside the session's read position: it never moves the
    cursor, the held rows or the delivered ledger. Only the ordinary poll
    moves those, under the client's one timeline rule, so a failed full
    read cannot rewind the cursor and a game change during it cannot carry
    the old game's held story into the new game's stream. `identity`, when
    given, receives the (instance_id, reset_generation) the rows belong to.
    """
    code, data = session._get("/state", params={}, timeout=3.0)
    session.poll_error = session._state_read_error(code, data)
    if code != 200 or not isinstance(data, dict):
        return None
    if data.get("transcript_truncated"):
        # The full state reply keeps only its newest rows within a size cap;
        # the bridge still retains the rest. Read the retained window with
        # its real floor, from the same timeline, instead of calling the
        # rows the cap left out expired.
        code, window = session._get("/transcript", params={"last": "0"}, timeout=3.0)
        if (code != 200 or not isinstance(window, dict) or not isinstance(window.get("transcript"), list)
                or window.get("instance_id") != data.get("instance_id")
                or window.get("reset_generation") != data.get("reset_generation")):
            session.poll_error = dict(
                ok=False, success=False, reason="history_read_incomplete", retry_safe=True,
                error="The full history is larger than one state read, and reading the rest "
                      "failed or met a game change; nothing was moved. Retry poll --all.")
            return None
        data = dict(data, transcript=window["transcript"], transcript_floor=window.get("transcript_floor"),
                    transcript_floor_reason=window.get("transcript_floor_reason"))
    if identity is not None:
        identity[:] = [data.get("instance_id"), data.get("reset_generation")]
    events = [e for e in data.get("transcript") or []
              if isinstance(e, dict) and not e.get("restored_snapshot")]
    floor = int(data.get("transcript_floor", 1) or 1)
    gap = transcript_gap(0, floor, data.get("transcript_floor_reason"))
    if gap:
        events = [client_notice(
            "gap", "[vnflight: transcript gap; events {} through {} are no longer available.]".format(*gap),
            floor - 1, gap_from=gap[0], gap_to=gap[1])] + events
    return events


def _same_game_instance(session: BridgeClient, identity: list) -> bool:
    """Whether rows read under `identity` share the session's sequence space."""
    if not identity or not identity[0] or session.instance_id is None:
        return True
    generation = getattr(session, "_instance_reset_generation", None)
    return identity[0] == session.instance_id and (
        identity[1] is None or generation is None or identity[1] == generation)


def cmd_poll(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    timeout = getattr(args, "wait_timeout", 0) or 0
    show_all = getattr(args, "all", False)
    history_identity: list = []
    history = _read_full_history(session, history_identity) if show_all else []

    # Poll is the diagnostic/raw stream. Advance its network cursor but keep
    # newly observed story for the next composed wait, across CLI invocations.
    # `--all` shows the full history, then reads on exactly like a plain poll
    # (waiting only when the history was empty) and shows what arrived since.
    events = []
    incomplete = None
    if history is not None:
        events = session.poll(timeout=0 if history else timeout, include_prefetched=False)
        parked = ActionDeliveryOwnership._take_held_events(session)
        preserve_prefetched_events(session, parked + events)
    if show_all and history is not None and not _same_game_instance(session, history_identity):
        # The game was replaced between the two reads: sequence numbers of
        # the two instances do not compare. Show the new instance's history
        # (up to what the poll consumed) and say the game restarted.
        history_identity = []
        again = _read_full_history(session, history_identity)
        if again is not None and _same_game_instance(session, history_identity):
            history = [{"type": "game_restarted", "_seq": 0,
                        "text": "[vnflight: the game restarted during this read; showing the new game's history.]"}
                       ] + [e for e in again if int(e.get("_seq", 0) or 0) <= session.cursor]
        else:
            # The new game's history could not be read (a failed read, or
            # yet another restart): not a full history. Show the rows this
            # poll received, say what they are, and exit nonzero.
            history = [{"type": "game_restarted", "_seq": 0,
                        "text": "[vnflight: the game restarted during this read; its earlier history could "
                                "not be read. Shown: only the rows received since.]"}]
            incomplete = dict(
                ok=False, success=False, reason="history_read_incomplete", retry_safe=True,
                error="The game restarted during poll --all and its history could not be read; only the "
                      "rows received since are shown. Retry poll --all for the full history.")
    _save_session(session, args, client_state)
    if show_all and history is not None:
        last = max((int(e.get("_seq", 0) or 0) for e in history), default=0)
        events = history + [e for e in events if int(e.get("_seq", 0) or 0) > last]

    if not events:
        if _slot_access_denied(session):
            return _access_denied_error(args, session)
        read_error = getattr(session, "poll_error", None)
        if isinstance(read_error, dict) and read_error.get("reason") == "history_read_incomplete":
            return _emit_cli_result(args, read_error)
        if isinstance(read_error, dict) and read_error.get("http_status"):
            if (read_error["http_status"] == 409
                    and read_error.get("error") == "reservation_not_claimed"):
                error = unclaimed_reservation_error(session)
                read_error = dict(error, ok=False, success=False, text=error["error"], status="starting")
            return _emit_cli_result(args, read_error)
        if not _bridge_is_up(session):
            return _bridge_unreachable_error(args, session)
        if isinstance(read_error, dict):
            return _emit_cli_result(args, read_error)
        _output(args, _dim("(no new events)"), {"events": [], "event_count": 0})
        return 0

    if args.json:
        _output(args, data=dict(incomplete or {}, events=events, event_count=len(events)))
    else:
        quiet = getattr(args, "quiet", False)
        verbose = getattr(args, "verbose", False)
        print(format_events(events, colour=True, quiet=quiet, verbose=verbose))
        if incomplete:
            print(_red(incomplete["error"]), file=sys.stderr)
    return 1 if incomplete else 0


def _public_screen_buttons(buttons: Optional[list[dict]]) -> list[dict]:
    """Strip raw Ren'Py object references from JSON screen button payloads."""
    public = []
    for button in buttons or []:
        if not isinstance(button, dict):
            continue
        if item_is_default_focus_chrome(button):
            continue
        public.append({
            key: value for key, value in button.items()
            if not str(key).startswith("_")
        })
    return public


def _public_interactions(interactions: Optional[list[dict]]) -> list[dict]:
    """Strip private fields and passive focus-list chrome from interactions."""
    public = []
    for interaction in interactions or []:
        if not isinstance(interaction, dict):
            continue
        if item_is_default_focus_chrome(interaction):
            continue
        public.append(strip_internal_result_fields(interaction))
    return public


def _public_wait_event(event: dict) -> dict:
    """Return the stable public shape for a wait JSON event."""
    public = strip_internal_result_fields(event)
    public.pop("timestamp", None)
    if public.get("type") == "choice_request":
        public.pop("interactions", None)
    elif public.get("type") == "screen_content":
        if "buttons" in public:
            public["buttons"] = _public_screen_buttons(public.get("buttons"))
        if "interactions" in public:
            public["interactions"] = _public_interactions(
                public.get("interactions")
            )
    return public


def _public_wait_events(events: list[dict]) -> list[dict]:
    return [
        _public_wait_event(event)
        for event in events
        if isinstance(event, dict)
    ]


def _diag_events_enabled(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "diag", False))


def _cli_context(session: BridgeClient, args=None) -> HandlerContext:
    ctx = getattr(session, "_cli_handler_context", None)
    if ctx is None:
        ctx = HandlerContext(session, allow_live_overlay_lookahead=False)
        session._cli_handler_context = ctx
    if args is not None:
        ctx.output_format = _cli_format(args)
        # Like MCP: config-backed settings (story_window_seconds) come from
        # the --games-dir config, not the package root's.
        if getattr(args, "games_dir", None) is not None:
            ctx.games_dir = args.games_dir
    return ctx


def _cli_format(args: argparse.Namespace) -> str:
    return "json" if getattr(args, "json", False) else ("quiet" if getattr(args, "quiet", False) else "text")


# What a result carries beyond its verdict: the decision now showing, story,
# warnings, and output an act's or command's drain took from the stream
# before its verdict (late command results, notices, stat changes). A
# command's own verdict line never replaces these; dropping them lost those
# rows for good.
_CLI_DETAIL_KEYS = (
    "pending", "buttons", "text", "screen_text", "binding_guidance", "binding_validation",
    "status", "command_result_note", "control_notice", "delivery_note", "overlay_note",
    "closure_note", "story", "warning", "pacing_guidance",
)


def _cli_has_details(result: dict, *, skip: Tuple[str, ...] = ()) -> bool:
    # binding_validation renders only on failure, so an applied result with
    # nothing else to show keeps its one-line confirmation.
    if action_verdict(result).accepted:
        skip += ("binding_validation",)
    return any(result.get(key) for key in _CLI_DETAIL_KEYS if key not in skip)


@dataclass(frozen=True)
class _CliVerdictLines:
    """A command's own one-line verdict around the shared result rendering.

    ``applied``/``failed`` map a result to that line, or to None to render
    the result itself. ``applied_shown``/``failed_shown`` name the fields
    that line already states; the details below it leave them out.
    ``details`` adapts an applied result's details, which then always render
    (back_all drops the count its line already gives).
    """
    applied: Optional[Callable[[dict], Optional[str]]] = None
    failed: Optional[Callable[[dict], Optional[str]]] = None
    applied_shown: Tuple[str, ...] = ()
    failed_shown: Tuple[str, ...] = ("error", "reason", "retry_guidance")
    details: Optional[Callable[[str], str]] = None


def _cli_json_data(args: argparse.Namespace, tool: Optional[str], result: Any, envelope: dict) -> dict:
    """--json prints the friendly projection MCP json uses; --debug-json the envelope."""
    if getattr(args, "debug_json", False):
        return debug_wait_result(envelope, result) if tool == "wait" else envelope
    if not getattr(args, "json", False):
        return envelope
    public = strip_internal_result_fields(finalize_action_result(result))
    if "diag_events" in envelope:
        public["diag_events"] = envelope["diag_events"]
    # The same projection as MCP json: the exit code carries success.
    return friendly_json_result(tool, public, ended_by=recorded_ended_by(result),
                                status_line=recorded_status_line(result),
                                game_status=recorded_game_status(result))


def _emit_cli_result(args: argparse.Namespace, result: Any, *, confirmation: bool = False,
                     lines: Optional[_CliVerdictLines] = None, tool: Optional[str] = None,
                     json_tool: Optional[str] = None) -> int:
    """Render one tool result: the one place for CLI guidance wording, refusals,
    notes, --json and the exit code. A command with its own verdict line
    (act, back_all, story navigation) passes ``lines``; an unconfirmed or
    pending outcome always renders through the shared wording. ``tool`` names
    the MCP tool whose text (``render_tool_text``) is the body, the same
    wording an MCP agent reads; ``json_tool`` names it for --json alone."""
    if not isinstance(result, dict):
        result = {"error": str(result)}
    result = _cli_result_guidance(result)
    verdict = action_verdict(result)
    public = strip_internal_result_fields(result)
    if _diag_events_enabled(args) and "diag_events" in result:
        public["diag_events"] = result["diag_events"]
    head_for = lines and (lines.applied if verdict.kind == "applied" else
                          lines.failed if verdict.kind in {"refused", "failed"} else None)
    head = head_for(result) if head_for else None
    shown = () if head is None else lines.applied_shown if verdict.accepted else lines.failed_shown
    if head is not None:
        adapt = lines.details if verdict.accepted else None
        text = ""
        if adapt or _cli_has_details(result, skip=shown):
            text = _render_cli_tool_result_text({k: v for k, v in result.items() if k not in shown})
            text = (adapt(text) if adapt else text).strip()
            if text == "(no new events)":
                text = ""
        if verdict.accepted:
            # The line confirms; --quiet keeps only what the game showed.
            head = "" if getattr(args, "quiet", False) else _green("✓ " + head)
        else:
            head = _red("✗ " + head)
        text = "\n".join(part for part in (head, text) if part)
        only_confirmation = not text
    elif head_for is not None:
        # The command shows its whole result instead of a verdict line.
        text = _render_cli_tool_result_text(result)
        only_confirmation = False
    else:
        try:
            text = (render_tool_text(tool, result) if tool is not None
                    else _render_cli_tool_result_text(result))
        except Exception as exc:
            # Like MCP: a value the text renderer cannot read falls back to JSON.
            text = "Text rendering failed ({}); the result follows as JSON.\n{}".format(
                type(exc).__name__, json.dumps(public, ensure_ascii=False, indent=2, default=str))
        if (confirmation and tool is not None and getattr(args, "quiet", False)
                and verdict.kind == "applied"):
            # --quiet hides the confirmation; notices and what the game showed stay.
            text = "\n\n".join(part for part in (
                notice_text(result, tool), returned_story_text(result)) if part) or "Command confirmed."
        if text == "(no new events)":
            # The one sentinel fallback MCP text uses too.
            text = verdict_fallback(result) or text
        elif verdict.kind == 'pending':
            text = "Accepted; completion is still pending.\n" + text
        if text == "(no new events)" and (result.get("success") or result.get("ok")):
            details = {k: v for k, v in public.items() if k not in {
                "type", "command", "success", "ok", "nonce", "command_nonce", "confirmed",
            }}
            text = json.dumps(details, ensure_ascii=False, indent=2) if details else "Command confirmed."
        if getattr(args, "quiet", False) and text == "Command confirmed.":
            text = ""
        # Only a bare confirmation may be hidden: never a notice (warning,
        # anomaly, visible transport health) or story the result carries.
        only_confirmation = confirmation and verdict.accepted and not (
            notice_text(result, tool or "") or returned_story_text(result))
    if result.get("error") and result.get("command_nonce") and "error" not in shown:
        text += "\nCommand nonce: " + str(result["command_nonce"])
    if result.get("retry_guidance") and "retry_guidance" not in shown:
        text += "\n" + result["retry_guidance"]
    resume = resume_guidance(tool or json_tool, result)
    if resume and resume not in text:
        text += "\n" + resume
    _output(args, text, _cli_json_data(args, json_tool or tool, result, {"success": verdict.accepted, **public}),
            confirmation=only_confirmation)
    return verdict.exit_code


# An unbounded wait ends only at a decision. A game idling on a line that
# needs a click (auto-advance off), or one with no main menu, never reaches
# one, so say once why the wait is still open instead of hanging silently.
_WAIT_STALL_NOTICE_S = 30.0
_WAIT_STALL_NOTICE = (
    "Still waiting: nothing new for {:.0f} s and no choice, prompt or menu yet. "
    "The game may be paused on a line that needs a click with auto-advance off, "
    "or have no main menu. Run `advance` or `autoplay`, or pass --timeout to "
    "bound the wait."
)


def _has_fresh_ending(result: dict) -> bool:
    """An ending not superseded by later confirmed gameplay or a load/rollback."""
    endings = [row.get("seq") for row in result.get("endings") or () if isinstance(row, dict)]
    if not endings:
        return False
    last = max((seq for seq in endings if isinstance(seq, int)), default=None)
    if last is None:
        return True
    return not any(isinstance(row, dict) and row.get("type") in ("gameplay_confirmed", "game_resumed")
                   and isinstance(row.get("seq"), int) and row["seq"] > last
                   for row in result.get("lifecycle") or ())


def _wait_result_has_story(result: dict) -> bool:
    """Did this wait deliver a story row of its own (by row, not by wording)?"""
    from .handlers import _rendered_has_story_text
    return bool(result.get("story") or _rendered_has_story_text(result))


# Notes a wait round may repeat from the command's own reply.
def _perform_wait(
    session: BridgeClient, args: argparse.Namespace, client_state: ClientState,
    timeout: Optional[float], initial_grace: float = 0.0,
) -> int:
    """Stream shared handler responses until a decision or the caller's deadline.

    The handler owns event consumption, settling, numbering and delivery.
    CLI owns only the process lifetime, output and durable session checkpoint.
    """
    ctx = _cli_context(session, args)
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    quiet_since = time.monotonic()
    stall_noted = False
    shown_transport = None
    last_round = None
    while True:
        # A failed lookup of an existing occurrence is not a new refusal.
        # Let the shared wait retain its nonce and execution uncertainty.
        pending_action = bool(getattr(session, "_active_action_nonces", None))
        if not pending_action and _slot_access_denied(session):
            return _access_denied_error(args, session)
        if not pending_action and not _bridge_is_up(session):
            return _bridge_unreachable_error(args, session)
        remaining = 60.0 if deadline is None else max(0.0, deadline - time.monotonic())
        if deadline is None and not stall_noted:
            # Return in time to give the stall notice when it is due.
            remaining = min(remaining, max(
                1.0, _WAIT_STALL_NOTICE_S - (time.monotonic() - quiet_since)))
        params = {"timeout": min(60.0, remaining), "format": _cli_format(args),
                  "_include_events": _diag_events_enabled(args) or getattr(args, "verbose", False)}
        if initial_grace:
            params["_min_wait"] = initial_grace
            initial_grace = 0.0
        if deadline is not None:
            params["_result_deadline"] = deadline
        result = handle_tool(ctx, "wait", params)
        result = _cli_result_guidance(result)
        if (result.get("stream_closed") and not result.get("closure_note")
                and result.get("reason") != "reservation_ended" and result.get("status") != "ended"):
            # A fresh CLI invocation needs the next step even when this
            # read also delivered the closing marker.
            from .action_outcome import _session_ended_text
            result["closure_note"] = _session_ended_text(result.get("process"))
        diagnostics = result.get("_diagnostic_events") or []
        if _diag_events_enabled(args):
            result["diag_events"] = diagnostics
            result["diag_event_count"] = len(diagnostics)
        if getattr(args, "verbose", False) and not args.json:
            metadata = [event for event in diagnostics if event.get("type") in {
                "scene", "context", "command_result", "bridge_down", "bridge_reconnected",
            }]
            detail = format_events(metadata, verbose=True)
            if detail.strip():
                print(detail, flush=True)
        from .action_outcome import action_exit_code
        if action_exit_code(result) == 3:
            _emit_cli_result(args, result, json_tool="wait")
            _save_session(session, args, client_state)
            return 3
        denied = _slot_access_denied(session)
        if result.get("stream_closed") and result.get("reason") == "reservation_ended":
            _emit_cli_result(args, result, json_tool="wait")
            _save_session(session, args, client_state)
            return action_exit_code(result) or 0
        if denied or not _bridge_is_up(session):
            # Render consumed story before reporting access or transport failure.
            if result.get("text") or result.get("story") or result.get("_outage_reported"):
                _emit_cli_result(args, result, json_tool="wait")
                _save_session(session, args, client_state)
            if denied:
                return _access_denied_error(args, session)
            if result.get("_outage_reported"):
                # Its warning already said the bridge stopped answering after
                # that story; a second "Nothing was done" would contradict it.
                return action_exit_code(result) or 1
            return _bridge_unreachable_error(args, session)
        transport_abort = transport_health(result.get("transport"))["aborts_inflight_waits"]
        if result.get("transport") is not None and result.get("transport") == shown_transport:
            # The sticky transport notice (e.g. a rejected-gap count) was
            # already printed; repeating it on every idle return would reset
            # the quiet timer and hide the stall notice.
            result = {key: value for key, value in result.items() if key != "transport"}
        elif result.get("transport") is not None:
            shown_transport = result["transport"]
        # Stop at a decision, a closed stream, or (unless asked to continue)
        # a newly delivered ending; the ending row itself is history.
        new_ending = (_has_fresh_ending(result)
                      and not getattr(args, "continue_after_ending", False))
        boundary = transport_abort or new_ending or wait_reached_stop(result)
        expired = deadline is not None and time.monotonic() >= deadline
        if (expired and not boundary and not result.get("error")
                and not any(result.get(key) for key in ("warning", "pacing_guidance", "closure_note",
                                                         "transaction", "action_nonce", "_interrupted"))):
            from .act_settle import act_story_handback_hint
            result["warning"] = act_story_handback_hint()
        if not (boundary or expired):
            # This command keeps waiting and receives the final lines itself.
            result.pop("closure_note", None)
            from .act_settle import strip_wait_again_notes
            # A note that only asks for the next wait ("No choice yet", "more
            # story may still follow") is this command's own next round:
            # printed here it split the story it streams.
            strip_wait_again_notes(result)
        # Use the same renderer as emission: late receipts, timer notices and
        # delivery gaps are visible output even when no story row arrived.
        rendered = _render_cli_tool_result_text(result).strip()
        visible = (any(result.get(k) for k in ("story", "screen_text", "status"))
                   or rendered != "(no new events)")
        if (visible and not (boundary or expired) and rendered == last_round
                and not _wait_result_has_story(result)):
            # The same note again (a hold this loop cannot pass): printing it
            # each round flooded the terminal and hid the stall notice
            # It is shown once; the quiet timer keeps running.
            visible = False
        if visible:
            last_round = rendered
        if visible or boundary or expired:
            _emit_cli_result(args, result, json_tool="wait")
        if visible or boundary:
            quiet_since = time.monotonic()
        elif (deadline is None and not stall_noted
              and time.monotonic() - quiet_since >= _WAIT_STALL_NOTICE_S):
            # stderr keeps --json stdout a clean stream of result objects.
            stall_noted = True
            if not getattr(args, "quiet", False):
                print(_WAIT_STALL_NOTICE.format(_WAIT_STALL_NOTICE_S),
                      file=sys.stderr, flush=True)
        _save_session(session, args, client_state)
        if boundary or expired:
            return action_exit_code(result) or (1 if transport_abort else 0)
        # A quiet unbounded wait remains alive. Avoid busy polling if a
        # diagnostic-only receipt caused the handler to return early.
        time.sleep(min(0.1, max(0.0, deadline-time.monotonic())) if deadline else 0.1)


def cmd_wait(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    if getattr(args, "action_nonce", None) is not None:
        # Observe this occurrence; never submit a new action or advance the
        # transcript cursor past its evidence before the shared handler reads it.
        result = handle_tool(_cli_context(session, args), "wait", dict(
            action_nonce=args.action_nonce, timeout=getattr(args, "timeout", None),
            format=_cli_format(args)))
        rc = _emit_cli_result(args, result, json_tool="wait")
        _save_session(session, args, client_state)
        return rc
    _mark_current_events_seen_for_explicit_wait(session, args)
    return _perform_wait(session, args, client_state, _story_wait_budget(args))


def cmd_autoplay(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    success, msg, receipt = _send_and_wait_command_result(session, "auto_advance_on", timeout=5.0)
    success = success and bool(receipt) and receipt.get("success") is True
    _save_session(session, args, client_state)
    if not success:
        return _emit_cli_result(args, receipt or dict(success=False, error=msg, outcome_unconfirmed=True))
    _output(args, _green("✓ Auto-advance enabled. Playing..."), confirmation=True)
    return _perform_wait(session, args, client_state, getattr(args, "timeout", None))


def _render_cli_tool_result_text(result: dict) -> str:
    return render_tool_result_text(result)


def _cli_result_guidance(result: dict) -> dict:
    """Add the CLI outcome fields; host guidance already names CLI commands,
    and the shim's guidance arrives in its CLI wording."""
    result = dict(result)
    from .action_outcome import action_outcome, action_recovery, unresolvable_action_guidance
    result["action_outcome"] = action_outcome(result)
    recovery = action_recovery(result)
    if recovery == "state" and result["action_outcome"] == "unconfirmed":
        guidance = unresolvable_action_guidance()
        warning = result.get("warning")
        if not isinstance(warning, str) or not warning:
            result["warning"] = guidance
        elif guidance not in warning:
            result["warning"] = warning + "\n" + guidance
    if result["action_outcome"] == "unconfirmed":
        result.setdefault("warning", "Action outcome unconfirmed. Check its outcome before acting again.")
        if "unconfirmed" not in result["warning"].lower():
            result["warning"] = "Action outcome unconfirmed. " + result["warning"]
        nonce = result.get("action_nonce") or (result.get("transaction") or {}).get("action_nonce")
        if recovery != "state" and nonce and "wait --action-nonce" not in result["warning"]:
            result["warning"] += f' Observe it with `wait --action-nonce {nonce}`.'
    return result


def cmd_act(args: argparse.Namespace, client_state: ClientState) -> int:
    return _cmd_control_action(args, client_state, "act")


def cmd_drag(args: argparse.Namespace, client_state: ClientState) -> int:
    return _cmd_control_action(args, client_state, "drag")


def cmd_adjust(args: argparse.Namespace, client_state: ClientState) -> int:
    return _cmd_control_action(args, client_state, "adjust")


def _cmd_control_action(args: argparse.Namespace, client_state: ClientState, operation: str) -> int:
    """Submit an action through the same resolver used by MCP act()."""
    session = _make_session(args, client_state)
    fmt = "json" if getattr(args, "json", False) else (
        "quiet" if getattr(args, "quiet", False) else "text"
    )
    params = {
        "target": getattr(args, "target", None),
        "wait": getattr(args, "wait", True),
        "timeout": getattr(args, "timeout", None),
        "format": fmt,
    }
    # CLI commands are separate processes, so provisional latest-screen
    # ownership cannot survive into the next command. Use the public
    # invocation scope but rely only on durable overlay events.
    ctx = _cli_context(session, args)
    if operation == "adjust":
        params["value"] = args.value
    elif operation == "drag":
        params.update(source=args.source, target=args.to)
    if getattr(args, "action_nonce", None) is not None:
        params["action_nonce"] = args.action_nonce
    if getattr(args, "by", "auto") != "auto":
        params["by"] = args.by
    view_before = copy.deepcopy(getattr(session, "section_view", None))
    result = handle_tool(ctx, operation, params)
    if (getattr(args, "wait", True) and isinstance(result, dict)
            and action_verdict(result).kind != "refused"):
        shown = result
        result = _cli_withhold_queued_story_decision(session, result)
        if result is not shown and isinstance(view_before, dict):
            # The withheld screen was never shown: what this reader got of
            # each section stays as before.
            view = getattr(session, "section_view", None)
            if isinstance(view, dict):
                for part in ("seen", "reveal"):
                    view[part] = view_before.get(part, {})

    def applied(result):
        if (operation in {"adjust", "drag"} or "wait" in result or result.get("brief")
                or _cli_has_details(result)):
            return None  # the result itself is the report
        label = result.get("label") or result.get("matched") or args.target
        resolved_as = result.get("resolved_as") or "action"
        return f"Acted ({render_game_label(resolved_as)}): {render_game_label(label)}"

    def failed(result):
        # A rejected act does not always carry an `error` (e.g. transaction_state
        # "rejected" with reason "state_unavailable" when no game is connected);
        # judging by `error` alone rendered it as "Acted" with exit 0.
        if operation == "drag" or _cli_has_details(result):
            return None
        prefix = "" if result.get("error") else (
            "Did not act: " if action_verdict(result).kind == "refused" else "Action failed: ")
        return prefix + render_game_text(result.get("error") or result.get("reason") or "action failed")

    rc = _emit_cli_result(args, result, lines=_CliVerdictLines(applied=applied, failed=failed),
                          json_tool=operation)
    _save_session(session, args, client_state)
    return rc


def _cli_withhold_queued_story_decision(session: BridgeClient, result: dict) -> dict:
    """Do not advertise a successor before the saved ordinary lane is read.

    Act's state/admission probes can park events after its scoped wait. A
    long-lived handler may recover them on the next call; this process must
    persist them and explicitly hand back to wait instead of offering a menu.
    No events are claimed here and no new I/O budget is opened.
    """
    from .handlers import decision_seq, queued_rows_precede_decision
    from .presented_table import retract_published, withhold_decision_behind_queued_rows
    # The shared reply applies this rule before binding (and never acknowledges
    # a timed decision it withholds); this guards results that did not pass it.
    if (not queued_rows_precede_decision(session, decision_seq(result))
            or not (result.get("pending") and not isinstance(result.get("pending"), bool)
                    or result.get("buttons") or result.get("closed_sections")
                    or result.get("_closed_sections"))):
        return result
    result = withhold_decision_behind_queued_rows(result)
    # handle_tool published its response before this frontend withheld it.
    # Neither that table nor the older menu grants a new numeric act now.
    # Nor was it shown: the label fence keeps the decision this invocation
    # started from.
    retract_published(session, getattr(session, "_cli_entry_last_shown", None))
    return result


def cmd_choices(args: argparse.Namespace, client_state: ClientState) -> int:
    """Return the same control projection as state, without its story/details."""
    session = _make_session(args, client_state)
    result = handle_tool(_cli_context(session, args), "state", {
        "format": _cli_format(args), "brief": False, "_suppress_details": True,
    })
    if _slot_access_denied(session):
        return _access_denied_error(args, session)
    if (result.get("_data") or {}).get("_state_unavailable") and not _bridge_is_up(session):
        return _bridge_unreachable_error(args, session)
    visible = {key: value for key, value in result.items()
               if key in {"pending", "buttons", "controls", "closed_sections", "overlay_note", "error", "reason"}}
    if result.get("stream_closed"):
        # Keep state's terminal wording or its instruction to drain final lines.
        visible = result
    elif not visible.get("pending") and not visible.get("buttons") and not visible.get("closed_sections"):
        if result.get("unread_story") or (result.get("_data") or {}).get("unread_story"):
            # state holds the decision until its story is read; "no choices"
            # would be untrue.
            visible["text"] = ("There is unread story. No decision is shown yet. "
                               "Call the CLI `wait` command to read it and receive the controls in order.")
        else:
            visible["text"] = "No choices or items available."
    rc = _emit_cli_result(args, visible, json_tool="state")
    _save_session(session, args, client_state)
    return rc




def cmd_sections(args: argparse.Namespace, client_state: ClientState) -> int:
    """The sections tool: show a section's rows, or open/close it in replies."""
    session = _make_session(args, client_state)
    result = handle_tool(_cli_context(session, args), "sections", {
        args.action: list(args.names), "format": _cli_format(args)})
    rc = _emit_cli_result(args, result, tool="sections")
    _save_session(session, args, client_state)
    return rc


def cmd_info(args: argparse.Namespace, client_state: ClientState) -> int:
    """The info tool: the game's status, stats, inventory and adapter blocks."""
    session = _make_session(args, client_state)
    params = {"format": _cli_format(args)}
    if args.node:
        params["node"] = args.node
    result = handle_tool(_cli_context(session, args), "info", params)
    rc = _emit_cli_result(args, result, tool="info")
    _save_session(session, args, client_state)
    return rc


def cmd_input(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    text = " ".join(args.text) if isinstance(args.text, list) else args.text
    params = {"text": text, "wait": bool(getattr(args, "wait", False)), "_confirm_input": True,
              "format": _cli_format(args)}
    if getattr(args, "timeout", None) is not None:
        params["timeout"] = args.timeout
    result = handle_tool(_cli_context(session, args), "input_text", params)
    rc = _emit_cli_result(args, result, json_tool="input_text")
    _save_session(session, args, client_state)
    return rc


def _parse_cmd_args(raw_args: List[str], *, command: str | None = None) -> dict:
    """
    Parse key=value pairs from CLI arguments into a dict.

    Auto-coerces values:  integers, floats, booleans, and JSON arrays/objects.
    """
    result: dict = {}
    for arg in raw_args:
        if "=" not in arg:
            continue
        key, _, val = arg.partition("=")
        key = key.strip()
        val = val.strip()

        # Strip surrounding quotes.
        if len(val) >= 2 and val[0] in ('"', "'") and val[-1] == val[0]:
            result[key] = val[1:-1]
            continue

        # Save selectors are text even when they look like a scalar. Use the
        # same command-aware parse when generating a reproducible retry.
        if key in {'save': {'slot', 'name'}, 'load': {'slot', 'name'}}.get(command, set()):
            result[key] = val
            continue

        # Auto-coerce.
        if val.lower() == "true":
            result[key] = True
        elif val.lower() == "false":
            result[key] = False
        elif val.lower() == "null" or val.lower() == "none":
            result[key] = None
        else:
            # Only canonical decimal numbers coerce. Identifiers such as 007,
            # NaN and 1_000 remain strings; the receiving command validates them.
            if re.fullmatch(r'-?(?:0|[1-9][0-9]*)', val):
                # Keep unreasonable magnitudes as strings for the receiving
                # command's validation, including Python's integer size limit.
                result[key] = int(val) if len(val) <= 128 else val
                continue
            if re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?', val):
                number = float(val)
                if math.isfinite(number):
                    result[key] = number
                    continue
            # Try JSON (for arrays/objects).
            if val.startswith(("{", "[")):
                try:
                    result[key] = json.loads(val)
                    continue
                except json.JSONDecodeError:
                    pass
            result[key] = val

    return result


def _send_and_wait_command_result(
    session: BridgeClient, command: str, cmd_args: Optional[Dict[str, Any]] = None,
    *, timeout: float = 5.0, reset_boundary: bool = False,
) -> tuple[bool, str, Optional[dict]]:
    """Compatibility envelope over the shared nonce/receipt implementation."""
    result = handle_tool(_cli_context(session), "command", {
        "name": command, "args": cmd_args or {},
        "_transport_deadline": time.monotonic() + timeout,
    })
    success = action_verdict(result).accepted
    return success, str(result.get("error") or result.get("message") or "Command confirmed"), result


def _apply_profile(profile: str, session: BridgeClient, args: argparse.Namespace,
                   client_state: ClientState, *, quiet: bool = False,
                   skip_keys: Optional[Dict[str, str]] = None) -> tuple:
    ctx = _cli_context(session, args)
    ctx.config = _load_config(getattr(args, "games_dir", None)) or {}
    result = handle_tool(ctx, "set_profile", {
        "profile": profile, "_profile_skip_keys": skip_keys or {},
    })
    ok = action_verdict(result).accepted
    message = str(result.get("error") or result.get("message") or "Profile applied")
    if ok and not quiet:
        # The set_profile text an MCP agent reads (one wording set).
        message = render_tool_text("set_profile", result)
    return ok, message, strip_internal_result_fields(result)


def cmd_set(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    if getattr(args, "profile", None) is not None:
        ok, message, result = _apply_profile(args.profile, session, args, client_state)
        _save_session(session, args, client_state)
        _output(args, render_game_text(message), {**result, "success": ok})
        return action_exit_code(result)
    if args.key is None:
        return _emit_cli_result(args, {"error": "Provide a key name, or use --profile"})
    values = {"key": args.key}
    if args.value is not None:
        values["value"] = _parse_cmd_args(["value=" + args.value])["value"]
        if values["value"] is None:
            return _emit_cli_result(args, {
                "error": "A setting cannot be set to none; give a value, or omit it to read the key.",
                "command": "set"})
    reading = args.value is None
    params = {"name": "set", "args": values}
    if reading:
        params["_transport_deadline"] = time.monotonic() + 5.0
    result = handle_tool(_cli_context(session, args), "command", params)
    if not reading:
        # An unconfirmed write gets the same-nonce retry command the error
        # asks for.
        result = _cli_command_retry_guidance(args, session, result, "set", values)
    _save_session(session, args, client_state)
    if reading and action_verdict(result).kind in {"pending", "unconfirmed"}:
        # Reading a setting never mutates: a lost reply is a failed read.
        return _emit_cli_result(args, dict(success=False, read_only=True, command="set",
            reason="query_unavailable", mutation_may_have_applied=False, retry_safe=True,
            error="The setting's value was not received. Retry the same read-only query."))
    if action_verdict(result).accepted:
        result.setdefault("message", "{} = {}".format(args.key, result.get("value")))
    return _emit_cli_result(args, result, tool="command")


def _cli_command_retry_guidance(args, session, result, command, values, raw_args=None):
    """Offer a same-payload command retry or resume an applied load's observation."""
    nonce = result.get("command_nonce")
    if not ((result.get("acceptance_unknown") or (command == "load" and result.get("pending")
             and result.get("presentation_ready") is False)) and nonce and not result.get("action_nonce")):
        return result
    result = dict(result)
    result.pop("retry_command", None)
    result.pop("retry_shell", None)
    runtime = getattr(session, "session_runtime", None)
    session_path = getattr(runtime, "path", None)
    if not session_path:
        result["retry_guidance"] = "Inspect state: no bound session file is available for a safe CLI retry."
        return result
    session_path = str(Path(session_path).resolve())
    if raw_args is None:
        raw_args = [str(key) + "=" + (value if isinstance(value, str) else
                    json.dumps(value, ensure_ascii=False)) for key, value in values.items()]
    # cmd auto-coerces scalar values. Never suggest a subtly different payload
    # for a dedicated save/load with a numeric-looking string, for example.
    if json.dumps(_parse_cmd_args(raw_args, command=command), sort_keys=True) != json.dumps(values, sort_keys=True):
        result["retry_guidance"] = "Inspect state: these arguments cannot be reproduced exactly by the CLI cmd parser."
        return result
    entry = Path(sys.argv[0]).resolve()
    if not entry.is_file():
        result["retry_guidance"] = "Inspect state: the original CLI entrypoint cannot be reproduced safely."
        return result
    if entry == Path(__file__).resolve() and __package__:
        # A source-module entry cannot run as a standalone script (relative
        # imports). Anchor its package path so a paste from another cwd still
        # executes this same source tree, with normal -m module semantics.
        bootstrap = "import runpy,sys; sys.path.insert(0, {!r}); runpy.run_module({!r}, run_name='__main__', alter_sys=True)".format(
            str(entry.parents[1]), __package__ + ".cli")
        invocation = [sys.executable, "-c", bootstrap]
    elif entry.suffix.lower() == ".exe":
        invocation = [str(entry)]
    else:
        invocation = [sys.executable, str(entry)]
    bridge = getattr(session, "bridge_url", None) or getattr(args, "bridge", None)
    slot = (getattr(session, "slot_prefix", "") or "").strip("/") or getattr(args, "target_slot", None)
    for option, value in (("bridge", bridge), ("slot", slot)):
        if value is not None:
            invocation.extend(["--" + option, str(value)])
    # The resolved session pins bridge_launch_id even when its original
    # selection came from defaults/environment instead of --session-file.
    invocation.extend(["--session-file", session_path])
    for option in ("admin_token_file", "launcher_token_file", "slot_token_file"):
        value = getattr(args, option, None)
        if value:
            invocation.extend(["--" + option.replace("_", "-"), str(Path(value).resolve())])
    if getattr(args, "admin_override", False):
        invocation.append("--admin-override")
    invocation.extend(["cmd", command, *raw_args, "--command-nonce", str(nonce)])
    if os.name == "nt":
        # Pass an explicit native command line through the PowerShell cmdlet;
        # its legacy direct-call binder otherwise strips JSON double quotes.
        # PowerShell also recognizes the four typographic single quotes as
        # delimiters. Double every such codepoint inside a literal.
        literal = lambda token: "'" + "".join(c * 2 if c in "'\u2018\u2019\u201a\u201b" else c for c in token) + "'"
        quoted = "$vnflightRetry = Start-Process -Wait -NoNewWindow -PassThru -FilePath " + literal(invocation[0])
        quoted += " -ArgumentList " + literal(subprocess.list2cmdline(invocation[1:]))
        quoted += "; $global:LASTEXITCODE = $vnflightRetry.ExitCode"
        shell = "PowerShell"
    else:
        quoted = shlex.join(invocation)
        shell = "POSIX shell"
    result["retry_command"] = quoted
    result["retry_shell"] = shell
    result["retry_guidance"] = "Retry the same command in " + shell + ": " + quoted
    if os.name == "nt":
        result["retry_guidance"] += ("\nThe retry status is in $LASTEXITCODE. "
            "To propagate it from a script, explicitly exit with that value at the script boundary.")
    return result


# How long a follow-up wait lets the game command it follows land first.
_FOLLOW_UP_WAIT_GRACE = {"back": 1.0, "back_all": 1.0, "advance": 0.3, "replay": 0.3}


def _resolved_command(tool: str, params: dict) -> str:
    """The game command a CLI action runs: a raw ``cmd <name>`` is that name."""
    if tool == "command":
        return str(params.get("name") or "")
    return tool


def _follow_up_wait(args: argparse.Namespace, command: str, result) -> Optional[float]:
    """Whether ``--wait`` runs a wait after this action: its initial grace, or None.

    One decision for the named command and its raw ``cmd`` twin. A rewind
    reads its own landing and keeps the game held there: a wait after it
    would release that hold, so none follows, even when the landing read did
    not arrive (the reply points to state() instead). A refused, failed or
    unresolved action keeps its screen, and no wait follows it.
    """
    if not getattr(args, "wait", False) or command == "rewind":
        return None
    if not isinstance(result, dict) or action_verdict(result).kind != "applied":
        return None
    return _FOLLOW_UP_WAIT_GRACE.get(command, 0.0)


def _composite_action(ctx, args: argparse.Namespace, tool: str, params: dict) -> dict:
    """Run the action of a command that may wait after it (``--wait``).

    With ``--wait`` the screen is shown once, by the wait that follows: the
    handler defers it (``_screen_deferred``: its reads record nothing) and
    an applied action's reply printed here carries no screen fields, only
    its outcome, story and notices. A refused or failed action keeps its
    screen; no wait follows it.
    """
    # A rewind reads its own landing: its reply keeps that screen, and no
    # further wait follows it (see _follow_up_wait).
    waits = bool(getattr(args, "wait", False)) and _resolved_command(tool, params) != "rewind"
    if waits:
        params = dict(params, _screen_deferred=True)
    result = handle_tool(ctx, tool, params)
    if waits and isinstance(result, dict) and action_verdict(result).kind == "applied":
        result = without_screen(result)
    return result


def cmd_cmd(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    name = args.command_name
    loose = [arg for arg in (args.command_args or []) if "=" not in arg]
    if loose:
        # Dropping these silently turned "cmd load 1-3" into "load the newest
        # save" and "cmd save 2-1" into "overwrite 1-1".
        return _emit_cli_result(args, {
            "error": "Command arguments must be key=value (for example slot={}); "
                     "not understood: {}".format(loose[0], " ".join(loose)),
            "command": name})
    values = _parse_cmd_args(args.command_args, command=name) if args.command_args else {}
    if name == "inventory_modify" and "action" in values:
        values = {"changes": [{"action": values.pop("action"), "item": values.pop("item", "")}]}
    if name == "stats_modify" and "changes" not in values:
        values = {"changes": values}
    params = {"name": name, "args": values}
    if getattr(args, "command_nonce", None) is not None:
        params["command_nonce"] = args.command_nonce
    result = _composite_action(_cli_context(session, args), args, "command", params)
    result.setdefault("command", name)
    result = _cli_command_retry_guidance(args, session, result, name,
                                         _parse_cmd_args(args.command_args or [], command=name),
                                         raw_args=args.command_args or [])
    rc = _emit_cli_result(args, result, tool=answering_tool("command", result))
    _save_session(session, args, client_state)
    grace = _follow_up_wait(args, name, result) if rc == 0 else None
    if grace is not None:
        return _perform_wait(session, args, client_state, _story_wait_budget(args),
                             initial_grace=grace)
    return rc


def cmd_back(args: argparse.Namespace, client_state: ClientState) -> int:
    """Close the current game-menu screen (equivalent to pressing Escape)."""
    return _cmd_story_navigation(
        args,
        client_state,
        command_name="back",
        description="Back (Return)",
        refused="Did not go back",
    )


def cmd_back_all(args: argparse.Namespace, client_state: ClientState) -> int:
    """Close overlay/menu screens until the story screen is back (bounded).

    Same handler as MCP ``back_all``: a loop over the shim's ``back`` with
    ``overlays_only`` set, so it refuses (``nothing_to_close``) instead of
    sending a bare Return into the story once nothing dismissable shows.
    """
    session = _make_session(args, client_state)
    ctx = _cli_context(session, args)
    result = _composite_action(ctx, args, "back_all", {})
    if isinstance(result, dict):
        result.setdefault("command", "back_all")

    def applied(result):
        closed = int(result.get("closed") or 0)
        line = f"Closed {closed} overlay{'' if closed == 1 else 's'}."
        warning = result.get("warning")
        return line + (f" {warning}" if isinstance(warning, str) and warning else "")

    def failed(result):
        closed = int(result.get("closed") or 0)
        error = result.get("error") or result.get("reason") or "back_all was not applied"
        # Like act: a refusal did not run; only a failure "failed".
        refused = action_verdict(result).kind == "refused"
        prefix = "Did not close overlays" if refused else "back_all failed"
        text = render_game_text(str(error))
        if not (refused and text.startswith("Did not ")):
            text = f"{prefix}: {text}"
        return text + (f" (closed {closed} first)" if closed else "")

    def details(text):
        # The handler appends a brief state read so the caller sees where it
        # landed; drop only the closed count its line repeats. A boundary hint
        # on that line says why it stopped.
        if text.startswith("back_all: closed"):
            first, _, rest = text.partition("\n")
            hint = first.split(". ", 1)[1] if ". " in first else ""
            text = "\n".join(part for part in (hint, rest) if part)
        return text

    rc = _emit_cli_result(args, result, lines=_CliVerdictLines(
        applied=applied, failed=failed, details=details, applied_shown=("warning",)), json_tool="back_all")
    _save_session(session, args, client_state)
    grace = _follow_up_wait(args, "back_all", result) if rc == 0 else None
    if grace is not None:
        return _perform_wait(session, args, client_state, _story_wait_budget(args),
                             initial_grace=grace)
    return rc


def _cmd_story_navigation(
    args: argparse.Namespace,
    client_state: ClientState,
    *,
    command_name: str,
    description: str,
    refused: str,
) -> int:
    """Run one story navigation command and report the shim's actual result.

    Routes through the same handler MCP uses (``handle_tool``), which waits
    for the nonce-matched ``command_result``.  Submission alone used to be
    reported as "queued" with exit 0, so a refusal the shim sent a moment
    later (``rollback_disabled_by_game``, ``nothing_to_close``, ...) was
    invisible to a CLI-driven agent.
    """
    session = _make_session(args, client_state)
    ctx = _cli_context(session, args)
    back = getattr(args, "to_choice", None)
    params = {} if back is None else {"to": "choice"} if back == 1 else {"to": "choice", "count": back}
    result = _composite_action(ctx, args, command_name, params)
    if isinstance(result, dict):
        result.setdefault("command", command_name)
        result = _cli_command_retry_guidance(args, session, result, command_name, params)

    def applied(result):
        message = result.get("message")
        line = f"{description} applied." + (
            f" {render_game_text(message)}" if isinstance(message, str) and message else "")
        if command_name == "rewind" and not isinstance(result.get("wait"), dict):
            # The landing read did not arrive; the game stays held there.
            line += " " + rewind_landing_unread_note()
        elif (command_name in ("replay", "advance") and not getattr(args, "wait", False)
              and not isinstance(result.get("wait"), dict)):
            # As the MCP reply says; with --wait the read follows right here.
            line += " " + story_landed_note()
        return line

    def failed(result):
        # An advance refused by a menu that became active meanwhile carries
        # that decision, or the guidance to read the story first; the details
        # below the line show it so the next act can be chosen from it.
        error = result.get("error") or result.get("reason") or f"{description} was not applied"
        if result.get("retry_guidance"):
            error += "\n" + result["retry_guidance"]
        # Like act: a refusal did not run ("Did not ..."); only a failure "failed".
        prefix = refused if action_verdict(result).kind == "refused" else f"{description} failed"
        text = render_game_text(str(error))
        if prefix == refused and text.startswith("Did not "):
            return text  # the refusal already says what did not happen
        return f"{prefix}: {text}"

    rc = _emit_cli_result(args, result, lines=_CliVerdictLines(applied=applied, failed=failed),
                          json_tool=command_name)
    _save_session(session, args, client_state)
    grace = _follow_up_wait(args, command_name, result) if rc == 0 else None
    if grace is not None:
        return _perform_wait(session, args, client_state, _story_wait_budget(args),
                             initial_grace=grace)
    return rc


def cmd_advance(args: argparse.Namespace, client_state: ClientState) -> int:
    """Advance one dialogue interaction without enabling auto-forward."""
    return _cmd_story_navigation(
        args,
        client_state,
        command_name="advance",
        description="Advance",
        refused="Did not advance",
    )


def cmd_rewind(args: argparse.Namespace, client_state: ClientState) -> int:
    """Move one normal dialogue/checkpoint backward."""
    return _cmd_story_navigation(
        args,
        client_state,
        command_name="rewind",
        description="Rewind",
        refused="Did not rewind",
    )


def cmd_replay(args: argparse.Namespace, client_state: ClientState) -> int:
    """Roll forward after a prior story rollback."""
    return _cmd_story_navigation(
        args,
        client_state,
        command_name="replay",
        description="Replay",
        refused="Did not replay",
    )


def cmd_state(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    result = handle_tool(_cli_context(session, args), "state", {
        "format": _cli_format(args)})
    if _slot_access_denied(session):
        return _access_denied_error(args, session)
    if (result.get("_data") or {}).get("_state_unavailable") and not result.get("error"):
        if not _bridge_is_up(session):
            return _bridge_unreachable_error(args, session)
        return _emit_cli_result(args, {"error": "no_state", "message": "No game is connected; check slots."})
    # --json is the projection MCP state json reads.
    rc = _emit_cli_result(args, result, json_tool="state")
    _save_session(session, args, client_state)
    return rc


def cmd_saves(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    result = handle_tool(_cli_context(session, args), "saves",
                         {"offset": args.offset, "limit": args.limit})
    rc = _emit_cli_result(args, result, tool="saves")
    _save_session(session, args, client_state)
    return rc


def cmd_save(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    values = {"overwrite": getattr(args, "overwrite", False)}
    if getattr(args, "other", False):
        values["other"] = True
    if args.slot is not None:
        values['slot'] = args.slot
    if args.name is not None:
        # As given, like MCP: the handler refuses a blank name.
        values['name'] = args.name
    # With neither, the game's quick save slot is written (and replaced).
    result = handle_tool(_cli_context(session, args), "save", values)
    result = _cli_command_retry_guidance(args, session, result, "save", values)
    if result.get("reason") == "save_exists" and result.get("other_save") is not True:
        # The shim words another's save itself, CLI flags included.
        result = dict(result, error="Save slot '{}' already exists. Choose another slot or pass --overwrite.".format(
            result.get("slot") or args.slot))
    rc = _emit_cli_result(args, result, confirmation=True, tool="save")
    _save_session(session, args, client_state)
    return rc


def cmd_save_scan(args: argparse.Namespace, client_state: ClientState) -> int:
    """Read-only scan for saves that may contain vnflight shim references."""
    root = Path(args.path).expanduser()
    if not root.exists():
        _output(
            args,
            _red(f"Path does not exist: {root}"),
            {"error": "path_not_found", "path": str(root)},
        )
        return 1
    unreadable = []
    results = [scan_save_file(p) for p in iter_save_files(root, args.recursive, errors=unreadable)]
    summary = summarize_save_scan_results(results, unreadable)
    data = {
        "path": str(root),
        "recursive": bool(args.recursive),
        **summary,
        "results": results,
    }
    _output(args, format_save_scan_results(root, results, unreadable), data)
    # One verdict: an unreadable folder, an unreadable save or a skipped entry
    # leaves the scan incomplete; a script must not read it as clean.
    return 1 if summary.get("incomplete") else 0


def cmd_load(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    values = {} if args.slot is None else {"slot": args.slot}
    if getattr(args, "name", None) is not None:
        values["name"] = args.name
    if getattr(args, "other", False):
        values["other"] = True
    result = _composite_action(_cli_context(session, args), args, "load", values)
    result = _cli_command_retry_guidance(args, session, result, "load", values)
    if not getattr(args, "json", False) and not getattr(args, "quiet", False) and isinstance(result, dict):
        # Same line as MCP: a bare load picks the newest quick save; name it.
        from .tool_text import loaded_slot_line
        line = loaded_slot_line(result)
        if line:
            print(line)
    rc = _emit_cli_result(args, result, confirmation=True, json_tool="load")
    _save_session(session, args, client_state)
    grace = _follow_up_wait(args, "load", result) if rc == 0 else None
    if grace is not None:
        return _perform_wait(session, args, client_state, _story_wait_budget(args),
                             initial_grace=grace)
    return rc


def cmd_history(args: argparse.Namespace, client_state: ClientState) -> int:
    show_all = getattr(args, "all", False)
    first_n = getattr(args, "first", None)
    last_n = getattr(args, "last", None)
    if any(value is not None and (type(value) is not int or value < 1) for value in (first_n, last_n)):
        return _emit_cli_result(args, {'ok': False, 'error': '--first and --last must be positive integers.'})
    session = _make_session(args, client_state)
    verbose = getattr(args, "verbose", False)
    quiet = getattr(args, "quiet", False)

    # Always fetch a generous buffer — slicing is done after filtering. For
    # --last, the MCP transcript's window rule: widen until N rows display or
    # the retained start is reached (receipts and hidden rows can fill a
    # window), and read all retained rows when a late-delivered row is in it.
    if show_all or first_n:
        events = session.transcript(last=9999)
    else:
        from .handlers import recent_transcript_window
        events = recent_transcript_window(session, last_n or 5, colour=False,
                                          quiet=quiet, verbose=verbose)[0]

    if events is None:
        return _emit_cli_result(args, getattr(session, "transcript_error", None) or {
            "error": "transcript_unavailable",
            "message": "Transcript read failed; retry with the same cursor."})

    if not events:
        if _slot_access_denied(session):
            return _access_denied_error(args, session)
        if not _bridge_is_up(session):
            return _bridge_unreachable_error(args, session)
        _output(args, _dim("(no transcript events)"), {"events": [], "event_count": 0})
        return 0

    if args.json:
        # --first/--last count displayable rows, as text mode does, so receipts
        # cannot crowd story out of "the last N". --all and diag_events stay raw.
        raw_events = events
        if not show_all:
            from .handlers import _rendered_transcript_entries
            displayable = _rendered_transcript_entries(events, colour=False, quiet=quiet, verbose=verbose)
            displayable = displayable[:first_n] if first_n else displayable[-(last_n or 5):]
            indexes = sorted(set(entry[0] for entry in displayable))
            events = [events[index] for index in indexes]
        public_events = _public_wait_events(events)
        data = {"events": public_events, "event_count": len(public_events)}
        if _diag_events_enabled(args):
            data["diag_events"] = raw_events
            data["diag_event_count"] = len(raw_events)
        _output(args, data=data)
    else:
        # Text mode: filter to displayable events, then slice.
        from .handlers import _rendered_transcript_entries
        displayable = _rendered_transcript_entries(events, colour=True, quiet=quiet, verbose=verbose)

        if not displayable:
            print(_dim("(no displayable events)"))
            return 0

        if show_all:
            pass  # show everything
        elif first_n:
            displayable = displayable[:first_n]
        else:
            displayable = displayable[-(last_n or 5) :]

        print("\n".join(fmt for _, _, fmt in displayable))
    return 0


def cmd_screenshot(args: argparse.Namespace, state: ClientState) -> int:
    session = _make_session(args, state)
    b64_data = session.screenshot(marks=False) if getattr(args, "no_marks", False) else session.screenshot()
    if not b64_data:
        if _slot_access_denied(session):
            return _access_denied_error(args, session)
        if not _bridge_is_up(session):
            return _bridge_unreachable_error(args, session)
        failure = getattr(session, "last_screenshot_failure", None)
        failure = failure if isinstance(failure, dict) else {}
        cause = failure.get("error")
        message = ("No screenshot: {}".format(cause) if isinstance(cause, str) and cause
                   else "No screenshot available")
        if args.json:
            print(json.dumps({"error": message, "reason": failure.get("reason") or "screenshot_unavailable"},
                             ensure_ascii=False))
        else:
            print(_red(message.rstrip(".") + "."))
        return 1

    output_path = args.output
    try:
        image_data = base64.b64decode(b64_data)
        _replace_file_contents(output_path, image_data)

        if args.json:
            print(
                json.dumps(
                    {"status": "success", "path": output_path}, ensure_ascii=False
                )
            )
        else:
            print(_green(f"✓ Screenshot saved to {output_path}"))
        return 0
    except Exception as e:
        if args.json:
            print(json.dumps({"error": str(e)}, ensure_ascii=False))
        else:
            print(_red(f"Failed to save screenshot: {e}"))
        return 1


def _replace_file_contents(path: str, data: bytes) -> None:
    """Write *data* to *path* without truncating it on a failed write.

    A temp file in the target's folder replaces it atomically, through a
    symlinked path and keeping an existing file's mode. Windows refuses the
    replace while a viewer holds the file open: retry briefly as
    ClientState.save does, then fall back to the old in-place write.
    """
    target = os.path.realpath(path)
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, temp_path = tempfile.mkstemp(prefix=".vnflight-screenshot-", suffix=".tmp",
                                     dir=os.path.dirname(target))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        with contextlib.suppress(OSError):
            os.chmod(temp_path, mode)
        for attempt in range(5):
            try:
                os.replace(temp_path, target)
                temp_path = None
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
        # Still locked: the in-place write the CLI always did.
        with open(target, "wb") as f:
            f.write(data)
    finally:
        if temp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)


def cmd_reset(args: argparse.Namespace, client_state: ClientState) -> int:
    bridge_too = getattr(args, "bridge_reset", False)

    msg_parts = ["Client state cleared"]
    result = None

    if bridge_too:
        session = _cli_runtime(args).client("admin")
        # Persist before submission: an interrupted CLI must join the same
        # reset, including when its first reply was lost after completion.
        saved = getattr(client_state, 'data', {}).get(args.bridge, {})
        session._pending_reset_id = saved.get('pending_reset_id')
        session._pending_reset_scope = saved.get('pending_reset_scope')
        if not session.prepare_reset():
            _output(args, _red('Could not read reset targets; no reset submitted.'),
                    {'success': False, 'error': 'Could not read reset targets; no reset submitted.'})
            return 1
        def save_reset_identity():
            client_state.set_continuation_metadata(args.bridge, {'pending_reset_id': session._pending_reset_id,
                                                               'pending_reset_scope': session._pending_reset_scope})
            client_state.save()
        session._continuation_writer = save_reset_identity
        save_reset_identity()
        if session.reset_bridge():
            result = session.last_reset_result or {}
            rows = result.get('slots', [result])
            previous = sum(row.get('deduplicated') is True for row in rows)
            fresh = sum(row.get('outcome') == 'reset' for row in rows)
            msg_parts.append('no bridge slots targeted' if result.get('outcome') == 'no_targets' else
                             'previous reset already applied; no fresh reset performed'
                             if previous and not fresh else
                             'bridge state reset (some slots had already applied this request)'
                             if previous else 'bridge state reset')
        else:
            save_reset_identity()
            result = session.last_reset_result or {}
            rows = result.get('slots')
            summary = summarize_reset(rows) if isinstance(rows, list) else result
            msg = ('Restart the bridge and observe the retained outcomes.' if summary.get('error_reason') == 'generation_transition_failed' else
                   'Reset is busy; retry the same reset.' if summary.get('error_reason') == 'reservation_busy' else
                   'Bridge reset is unconfirmed; rerun to reconcile the same reset.' if session._pending_reset_id else
                   'Some reset targets changed. Observe those slots before requesting another reset; completed slots need no retry.')
            lines = reset_lines(rows) if isinstance(rows, list) else []
            _output(args, _red('\n'.join(lines + [msg])), {"success": False, "error": msg, 'reset': result})
            return 1

    client_state.clear(args.bridge)
    client_state.save()
    msg = "; ".join(msg_parts) + "."
    lines = reset_lines(result['slots']) if result is not None and 'slots' in result else []
    _output(args, _green('\n'.join(lines + [msg])), {"success": True, "message": msg,
            **({'reset': result} if result is not None else {})}, confirmation=True)
    return 0


def cmd_resync(args: argparse.Namespace, client_state: ClientState) -> int:
    """Re-push the active choice menu to the bridge.

    Recovers from desync where the bridge lost the pending request
    but the game still has an active choice screen.
    """
    session = _make_session(args, client_state)
    success, msg, result = _send_and_wait_command_result(
        session, "resync", None, timeout=3.0,
    )
    _save_session(session, args, client_state)
    if not result:
        return _emit_cli_result(args, dict(success=False, outcome_unconfirmed=True,
            error="Resync was submitted but not confirmed"))
    if not success or not result.get("success", True):
        return _emit_cli_result(args, result)
    detail = result.get("message") or msg
    _output(args, _green(f"✓ Resync succeeded. {render_game_text(str(detail))}".rstrip()),
            {"success": True, "message": detail, "result": result}, confirmation=True)
    return 0


def cmd_inspect(args: argparse.Namespace, client_state: ClientState) -> int:
    """Inspect the game's UI state: screens, clickable regions, viewports."""
    session = _make_session(args, client_state)

    # A fresh CLI process may still observe earlier inspect receipts. Use the
    # shared nonce-matched path rather than accepting any result with this name.
    result_data = session.command("inspect", _deadline=time.monotonic() + 5.0)

    _save_session(session, args, client_state)

    # A lost query reply (command() reports it as acceptance-unknown) is a
    # failed read to retry, never an uncertain mutation; matches progress.
    if result_data is None or action_verdict(result_data).kind in {"pending", "unconfirmed"}:
        return _emit_cli_result(args, dict(success=False, read_only=True,
            reason="query_unavailable", mutation_may_have_applied=False, retry_safe=True,
            error="The inspect result was not received. Retry the same read-only query."))

    if not result_data.get("success"):
        return _emit_cli_result(args, result_data)

    if args.json:
        _output(args, data=result_data)
    else:
        colour = True
        verify = getattr(args, "verify", False)
        focus_only = getattr(args, "focus", False)
        text = _format_inspect_result(
            result_data, colour=colour, verify=verify, focus_only=focus_only
        )
        print(text)
    return 0


def cmd_recover(args: argparse.Namespace, client_state: ClientState) -> int:
    session = _make_session(args, client_state)
    result = handle_tool(_cli_context(session, args), "recover_transport", {
        "retry": getattr(args, "retry", False),
    })
    return _emit_cli_result(args, result, tool="recover_transport")


def cmd_progress(args: argparse.Namespace, client_state: ClientState) -> int:
    """Query game progress — story beats, choices, phase, endings."""
    session = _make_session(args, client_state)

    # The shared read-only path: a lost reply is a failed read to retry, not
    # an unconfirmed action (matches MCP progress).
    result_data = handle_tool(_cli_context(session), "progress", {
        "_transport_deadline": time.monotonic() + 5.0})
    success = action_verdict(result_data).accepted
    _save_session(session, args, client_state)
    if not success:
        return _emit_cli_result(args, result_data)

    if result_data is None:
        _output(
            args,
            _red("✗ Timed out. Progress tracking may not be installed for this game."),
            {"success": False, "error": "timeout"},
        )
        return 1

    if args.json:
        _output(args, data=result_data)
    else:
        # The progress report an MCP agent reads (one wording set).
        lines = progress_report_lines(result_data, graph=getattr(args, "graph", False))
        print("\n".join(lines) if lines else "(no progress data)")
    return 0


# Subcommands that must not receive the common override copies: they
# define their own --bridge/--slot with distinct semantics.
_NO_COMMON_OVERRIDE_SUBCOMMANDS = {"mcp", "bridge"}

# (sub_dest, global_dest) pairs for post-subcommand copies of common
# global flags.  Distinct dests are load-bearing (the 3c17347 pattern):
# a subparser argument sharing the global dest would apply its default
# and clobber the value the main parser already parsed
# ("vnflight.py --slot 1 state" must keep working).
_COMMON_OVERRIDE_DESTS = (
    ("sub_target_slot", "target_slot"),
    ("sub_bridge", "bridge"),
    ("sub_quiet", "quiet"),
    ("sub_json", "json"),
    ("sub_debug_json", "debug_json"),
    ("sub_yes", "yes"),
)


def _add_common_override_args(
    sub_parser: argparse.ArgumentParser,
    *,
    bridge: bool = True,
) -> None:
    """Accept the common global flags AFTER the subcommand too.

    `vnflight.py state --slot 1` was an argparse error ("unrecognized
    arguments") because --slot & friends were global-only — an
    ergonomics trap since flags usually work in either position.
    """
    sub_parser.add_argument("--yes", dest="sub_yes", action="store_true", default=None,
                            help="Answer yes to confirmations (same as global --yes)")
    sub_parser.add_argument(
        "--slot",
        dest="sub_target_slot",
        default=None,
        help="Target a specific game slot (same as the global --slot)",
    )
    if bridge:
        sub_parser.add_argument(
            "--bridge",
            dest="sub_bridge",
            default=None,
            help="Bridge server URL (same as the global --bridge)",
        )
    sub_parser.add_argument(
        "--quiet",
        dest="sub_quiet",
        action="store_true",
        default=None,
        help="Suppress confirmation headers (same as the global --quiet)",
    )
    sub_parser.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=None,
        help="Output structured JSON (same as the global --json)",
    )
    sub_parser.add_argument(
        "--debug-json",
        dest="sub_debug_json",
        action="store_true",
        default=None,
        help="Output the full JSON envelope (same as the global --debug-json)",
    )


def _merge_subcommand_override_flags(args: argparse.Namespace) -> None:
    """Fold post-subcommand flag copies into the global dests."""
    for sub_dest, dest in _COMMON_OVERRIDE_DESTS:
        value = getattr(args, sub_dest, None)
        if value is not None:
            setattr(args, dest, value)
    if getattr(args, "debug_json", False):
        # The full envelope is JSON output: every --json path applies.
        args.json = True


# Top-level help groups, mirroring docs/CLI.md.  Every registered verb must
# appear in exactly one group (tests/test_cli.py pins that); a verb left
# out lands in an "Ungrouped" section so it can never vanish from --help.
COMMAND_GROUPS: list = [
    ("Setup", ["games", "briefing", "install-shim", "fetch-mods", "launch",
               "stop", "delegate", "prompt", "mcp", "bridge"]),
    ("Playing", ["wait", "act", "adjust", "drag", "input", "state", "info", "sections", "choices", "saves", "save",
                 "load"]),
    ("Navigation and extras", ["back", "back_all", "advance", "rewind",
                               "replay", "autoplay", "cmd", "set", "history",
                               "screenshot", "progress"]),
    ("Diagnostics", ["slots", "claims", "poll", "reset", "resync", "inspect",
                     "save-scan", "recover"]),
]


def _format_command_groups(sub: argparse._SubParsersAction) -> str:
    """Render the registered verbs under COMMAND_GROUPS, argparse-aligned."""
    import textwrap

    helps = {action.dest: (action.help or "") for action in sub._choices_actions}
    grouped = {verb for _title, verbs in COMMAND_GROUPS for verb in verbs}
    groups = list(COMMAND_GROUPS)
    leftovers = [verb for verb in sub.choices if verb not in grouped]
    if leftovers:
        groups.append(("Ungrouped", leftovers))
    lines = ["commands:"]
    for title, verbs in groups:
        lines.append(f"  {title}:")
        for verb in verbs:
            if verb not in sub.choices:
                continue
            text = helps.get(verb, "")
            head = f"    {verb:<18}"
            if len(head) > 24:
                lines.append(head.rstrip())
                head = " " * 24
            lines.append(textwrap.fill(
                text, width=79, initial_indent=head,
                subsequent_indent=" " * 24) if text else head.rstrip())
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vnflight.py",
        usage="%(prog)s [global options] <command> ...",
        description="CLI tool for LLM agents to play Ren'Py visual novels.",
        epilog="Exit codes: 0 completed or accepted/pending; 1 refused/failed; 2 invalid CLI usage; 3 outcome unconfirmed. Never repeat an unconfirmed operation with a new identity.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    connection = parser.add_argument_group("Connection")
    output = parser.add_argument_group("Output")
    behaviour = parser.add_argument_group("Behaviour")

    connection.add_argument(
        "--bridge",
        default=None,
        help=f"Bridge server URL (default: {DEFAULT_BRIDGE_URL})",
    )
    connection.add_argument(
        "--slot",
        default=None,
        dest="target_slot",
        help=(
            "Target a specific game slot (slot ID or game_id). Use "
            "a game launch id already provisioned in the selected session."
        ),
    )
    for option in ("session-file", "admin-token-file", "launcher-token-file", "slot-token-file"):
        connection.add_argument("--" + option, default=None)
    connection.add_argument("--admin-override", action="store_true", help="Explicit audited operator override")
    connection.add_argument(
        "--games-dir", help="Project root holding vnflight.json (default: found next to the code)"
    )

    output.add_argument(
        "--json",
        action="store_true",
        help=(
            "Output structured JSON instead of human-readable text for the "
            "play and query verbs; setup verbs (install-shim, fetch-mods) "
            "always print text"
        ),
    )
    output.add_argument(
        "--debug-json",
        action="store_true",
        help=(
            "Like --json, but tool results keep the full JSON envelope "
            "(nonces, fingerprints, the transaction and the nested wait)"
        ),
    )
    output.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress confirmation headers and titles for a more serene experience",
    )
    output.add_argument(
        "--no-state", action="store_true",
        help="Don't persist the cursor or continuations, and skip the per-slot lock"
    )

    behaviour.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Automatically confirm all prompts (non-interactive mode)",
    )
    behaviour.add_argument(
        "--version", action="version", version=f"vnflight {VERSION}")
    behaviour.add_argument(
        "--trace-wait",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    # A child run by the MCP server words its guidance for the agent reading it.
    behaviour.add_argument(
        "--text-interface", choices=("cli", "mcp"), default=None, help=argparse.SUPPRESS)

    # The verb list is rendered grouped in the epilog (see COMMAND_GROUPS);
    # argparse's own flat listing is suppressed.  An unknown verb still gets
    # the standard "invalid choice ... (choose from ...)" error.
    sub = parser.add_subparsers(
        dest="command", metavar="<command>", help=argparse.SUPPRESS)

    # -- Game management --

    sub.add_parser("games", help="List available games")
    p_delegate = sub.add_parser("delegate", help="Provision an agent session from an operator reservation")
    p_delegate.add_argument("game")
    p_delegate.add_argument("--out-session-file", required=True)
    p_slots = sub.add_parser("slots", help="List active game slots on the bridge")
    p_slots.add_argument(
        "--reap-stale",
        action="store_true",
        help="Free ended slots and slots whose recorded game PID is no longer alive",
    )

    p_briefing = sub.add_parser("briefing", help="Show the spoiler-free briefing for a game")
    p_briefing.add_argument("game", help="Game ID (directory name)")

    p_launch = sub.add_parser("launch", help="Start the bridge server + Ren'Py game (a copy of the game "
                              "this session is already running is quit first; save before relaunching)")
    p_launch.add_argument(
        "game", help="Game ID (from vnflight.json or directory name)"
    )
    p_launch.add_argument(
        "--fast-forward",
        action="store_true",
        help="Enable fast-forward mode (instant text, no delays)",
    )
    p_launch.add_argument(
        "--no-auto",
        dest="auto",
        action="store_false",
        help="Leave auto-advance to the game's profile, for line-by-line play with advance",
    )
    p_launch.add_argument(
        "--wait",
        action="store_true",
        help="Wait for the game to reach a choice after launching",
    )
    p_launch.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Connection window in seconds, at most 900 (default: 30 direct, 90 store); --wait uses the remaining budget",
    )
    p_launch.add_argument(
        "--save-slot",
        default=None,
        help="Name for this playthrough's saves (e.g. 'agent_alice'): isolated saves, or for a Steam/GOG "
             "launch without isolated_launch, the owner of its saves in the shared folder",
    )
    p_launch.add_argument(
        "--debug",
        dest="shim_debug",
        action="store_true",
        default=None,
        help="Turn on the shim's command/action log for this launch "
             "(overrides the game's 'debug' config; files go to its "
             "'debug_logs' directory, with bounded files reused across launches)",
    )
    p_launch.add_argument(
        "--no-debug",
        dest="shim_debug",
        action="store_false",
        help="Turn the shim's debug log off for this launch",
    )
    p_launch.add_argument(
        "--defer-default-profile",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    p_claims = sub.add_parser('claims', help='Operator: inspect launch claims or release a proven-dead owner')
    p_claims.add_argument('--all', action='store_true', help='Show individual claims across this OS account')
    p_claims.add_argument('--release', metavar='CLAIM_ID')
    p_claims.add_argument('--prune-project', metavar='PRIVATE_ROOT',
        help='Remove unclaimed generated project inputs while retaining saves and persistent data')
    p_claims.add_argument('--remove-storage', metavar='PRIVATE_ROOT',
                          help='Permanently remove this recorded, unclaimed private container, including its checkpoints')
    p_claims.add_argument('--abandon-unverified', action='store_true',
                          help='Operator assertion: an unidentifiable old launch is stopped; never releases a known-live owner')
    p_stop = sub.add_parser("stop", help="Stop an explicitly selected game or an owned empty bridge")
    p_stop.add_argument('--abandon-unverified', action='store_true',
                        help='Operator only: abandon one unverified cleanup obligation without signalling; releases its install claim')
    p_stop.add_argument("--bridge-only", action="store_true",
                        help="Stop this client's recorded bridge, only if it has no slots")
    p_stop.add_argument(
        "game",
        nargs="?",
        default=None,
        help="Game ID or slot to stop; omission never stops games",
    )

    p_fetch = sub.add_parser(
        "fetch-mods",
        help=(
            "Download a hash-verified adapter snapshot (with no URL and no "
            "--sha256: the one pinned under mods_snapshot in vnflight.json)"
        ),
    )
    p_fetch.add_argument(
        "url", nargs="?", default=None,
        help="HTTPS manifest URL from a trusted repository (default: the pinned snapshot)",
    )
    p_fetch.add_argument(
        "--sha256", default=None,
        help="Trusted manifest SHA-256 digest (required with a URL)",
    )
    p_fetch.add_argument("--output", required=True, help="New snapshot directory (must not exist)")

    p_install = sub.add_parser(
        "install-shim", help="Install the vnflight.rpy shim into a game"
    )
    p_install.add_argument(
        "game", help="Game ID (from vnflight.json or directory name/path)"
    )
    p_install.add_argument(
        "--always-on",
        action=argparse.BooleanOptionalAction, default=None,
        help="Patch the shim to be always enabled (for GOG/platforms without env-var support)",
    )
    p_install.add_argument(
        "--no-mods",
        action="store_true",
        help="Install only the core shim, skip game-specific mods",
    )
    p_install.add_argument(
        "--create-game-dir",
        action="store_true",
        help=(
            "Create the game/ directory if the target has none. Without "
            "this flag a directory without game/ is refused, since it "
            "usually means the path is wrong."
        ),
    )

    p_prompt = sub.add_parser("prompt", help="Print a system prompt for an LLM agent")
    p_prompt.add_argument("game", help="Game ID (directory name)")

    # -- Gameplay --

    p_wait = sub.add_parser(
        "wait", help="Watch the story; stop when a choice is needed"
    )
    p_wait.add_argument("--action-nonce", help="Observe an existing action without resubmitting it (unconfirmed: exit 3)")
    p_wait.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Total budget in seconds (plain wait defaults to the story cap, normally 240 s)",
    )
    p_wait.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Include scene/show/hide and metadata events",
    )
    p_wait.add_argument(
        "--diag",
        action="store_true",
        help="With --json, also include raw current-window events as diag_events",
    )
    p_wait.add_argument(
        "--continue-after-ending",
        action="store_true",
        help="Keep watching after an ending is delivered (a closed stream still stops)",
    )

    p_autoplay = sub.add_parser(
        "autoplay", help="Enable auto-advance and watch the story unfold"
    )
    p_autoplay.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Event-wait budget in seconds; final screen settling may add time (default: none)",
    )

    p_poll = sub.add_parser(
        "poll",
        help="Diagnostic raw bridge event poll since last cursor",
        description=(
            "Poll raw bridge events since the CLI cursor. This is a "
            "diagnostic surface; use 'wait' for agent-facing play output."
        ),
    )
    p_poll.add_argument(
        "--wait",
        dest="wait_timeout",
        type=float,
        default=0,
        help="Block up to N seconds for new events",
    )
    p_poll.add_argument(
        "--all",
        action="store_true",
        help="Show all raw events (ignore cursor)",
    )
    p_poll.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Include scene/show/hide and metadata events",
    )

    p_act = sub.add_parser(
        "act",
        help="Pick a visible choice or screen button by number or label",
    )
    p_act.add_argument(
        "target",
        help=("Choice/button number, label, or choice ID. Numbers refer to the menu "
              "you last read; to make several choices in one shell line, use labels"),
    )
    p_act.add_argument("--by", choices=("auto", "number", "label"), default="auto",
                       help="Read the target as a displayed number only, a label only, or either (default)")
    p_act.add_argument(
        "--wait",
        action="store_true",
        default=True,
        help="Wait for next interaction after acting (default: on)",
    )
    p_act.add_argument(
        "--no-wait",
        action="store_false",
        dest="wait",
        help="Don't wait after acting",
    )
    p_act.add_argument(
        "--timeout", type=float, default=None,
        help="Action lifecycle timeout (up to 240 seconds with a 20-second story idle limit)"
    )
    # A reservation_busy refusal says "retry with the same action_nonce";
    # MCP act, CLI drag and CLI adjust already take one.
    p_act.add_argument("--action-nonce", help="Retry the same act occurrence")

    p_drag = sub.add_parser("drag", help="Drag a listed source onto a listed target")
    p_drag.add_argument("source", help="Source number, exact label or numbered row ID")
    p_drag.add_argument("--to", required=True, help="Target number, exact label or numbered row ID from the same state")
    p_drag.add_argument("--by", choices=("auto", "number", "label"), default="auto",
                        help="Read both endpoints as numbers only, labels only, or either (default)")
    p_drag.add_argument("--wait", action="store_true", default=True)
    p_drag.add_argument("--no-wait", action="store_false", dest="wait")
    p_drag.add_argument("--timeout", type=float, default=None,
                        help="Action lifecycle timeout (default: 60 seconds)")
    p_drag.add_argument("--action-nonce", help="Resume the same two-endpoint operation")

    p_adjust = sub.add_parser("adjust", help="Set an operable slider's adjustment position")
    p_adjust.add_argument("target", help="Slider number, label, or numbered row ID from state")
    p_adjust.add_argument("value", type=float, help="Finite adjustment position in the displayed units")
    p_adjust.add_argument("--by", choices=("auto", "number", "label"), default="auto",
                          help="Read the target as a displayed number only, a label only, or either (default)")
    p_adjust.add_argument("--wait", action="store_true", default=True,
                          help="Wait for the rebuilt slider readback (default: on)")
    p_adjust.add_argument("--no-wait", action="store_false", dest="wait")
    p_adjust.add_argument("--timeout", type=float, default=None,
                          help="Action lifecycle timeout (up to 240 seconds with a 20-second story idle limit)")
    p_adjust.add_argument("--action-nonce", help="Retry the same adjustment occurrence")

    sub.add_parser("choices", help="Show current choices")

    p_input = sub.add_parser("input", help="Provide text input")
    p_input.add_argument("text", nargs="+", help="Text to submit")
    p_input.add_argument(
        "--wait", action="store_true", help="Also wait for the next story interaction (input confirmation always waits)"
    )
    p_input.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_back = sub.add_parser("back", help="Close the current menu screen (Escape)")
    p_back.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_back.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_back_all = sub.add_parser(
        "back_all",
        help=(
            "Close overlay/menu screens until the story screen is back "
            "(bounded; a no-op when nothing is open)"
        ),
    )
    p_back_all.add_argument(
        "--wait", action="store_true", help="Wait for next interaction"
    )
    p_back_all.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_advance = sub.add_parser(
        "advance",
        help="Advance one dialogue interaction without auto-forward",
    )
    p_advance.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_advance.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_rewind = sub.add_parser(
        "rewind",
        help="Move one dialogue/checkpoint backward, or to the last choice",
    )
    p_rewind.add_argument("--to-choice", nargs="?", type=int, const=1, default=None, metavar="N",
                          help="Rewind to the last choice you made (N: that many choices back)")
    p_rewind.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_rewind.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_replay = sub.add_parser(
        "replay",
        help="Roll forward after rewind",
    )
    p_replay.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_replay.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_cmd = sub.add_parser(
        "cmd", help="Send a game command (next, auto_advance_on, etc.)"
    )
    p_cmd.add_argument(
        "command_name",
        metavar="name",
        help="Command name (next, rollback, auto_advance_on/off, skip_toggle, save, load, start, quit)",
    )
    p_cmd.add_argument(
        "command_args",
        nargs="*",
        metavar="key=value",
        help="Command arguments as key=value pairs",
    )
    p_cmd.add_argument("--command-nonce", help="Reconcile an unconfirmed command using its original nonce and identical arguments")
    p_cmd.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_cmd.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_recover = sub.add_parser("recover", help="Inspect suspended receipt delivery")
    p_recover.add_argument("--retry", action="store_true", help="Retry delivery of the original receipt; never replay a game action")

    p_set = sub.add_parser(
        "set", help="Get or set a runtime config value (e.g. auto_skip_single_choice)"
    )
    p_set.add_argument("key", nargs="?", default=None, help="Config key name")
    p_set.add_argument(
        "value", nargs="?", default=None, help="New value (omit to query current)"
    )
    p_set.add_argument(
        "--profile",
        "-p",
        default=None,
        help=("Apply a named profile from vnflight.json; the name \"default\" restores built-in values, "
              "keeping launch policy and visual settings"),
    )

    sub.add_parser("state", help="Show the current screen, its choices and the status line")

    p_info = sub.add_parser(
        "info",
        help="Show the game's status, stats, inventory and other information blocks",
        description=("Read-only game information the game shows outside the current screen. "
                     "`info` lists every block (large ones folded to a summary line); "
                     "`info INVENTORY` or `info STATS/Skills` shows one block in full. "
                     "Clicks nothing."))
    p_info.add_argument("node", nargs="?", metavar="NODE",
                        help="The block to show in full, as its header reads")

    p_sections = sub.add_parser(
        "sections",
        help="Show a screen section's rows, or set which sections replies fold",
        description=("Replies (act, wait, state, load, ...) may fold a long section into a "
                     "'--- NAME (closed) ---' header with an item count. `sections show NAME` lists "
                     "its rows and their numbers without clicking anything; `sections open NAME` and "
                     "`sections close NAME` set which sections later replies fold (open also lists "
                     "the rows)."),
    )
    p_sections.add_argument("action", choices=("show", "open", "close"),
                            help="show: list the rows now; open/close: replies show or fold them from now on")
    p_sections.add_argument("names", nargs="+", metavar="NAME",
                            help="Section name as its header reads, or its name without the hint in parentheses")

    p_saves = sub.add_parser("saves", help="List physical save slots and display names")
    p_saves.add_argument("--offset", type=int, default=0)
    p_saves.add_argument("--limit", type=int, default=50)

    p_save = sub.add_parser("save", help="Save the game to a save slot")
    p_save.add_argument(
        "slot", nargs="?", default=None,
        help="Save slot, e.g. 1-1; existing saves require --overwrite; not the bridge --slot. "
             "With no slot and no --name, writes the game's quick save, moving older quick saves down",
    )
    p_save.add_argument("--name", help="Optional name for the save")
    p_save.add_argument("--overwrite", action="store_true", help="Explicitly replace an existing save in this slot")
    p_save.add_argument("--other", action="store_true",
                        help="Allow replacing a save that is not yours (the player's or another vnflight slot's)")

    p_save_scan = sub.add_parser(
        "save-scan",
        help="Read-only scan for saves that may reference vnflight shim code",
    )
    p_save_scan.add_argument("path", help="Ren'Py .save file or directory to scan")
    p_save_scan.add_argument(
        "--recursive",
        "-r",
        action="store_true",
        help="Recurse into subdirectories when scanning a directory",
    )

    p_load = sub.add_parser("load", help="Load the game from a save slot")
    p_load.add_argument(
        "slot", nargs="?", default=None,
        help="Physical save slot, e.g. 1-1, not its display name or bridge --slot (default: the newest quick save, like the game's Quick Load; autosaves need their slot)",
    )
    p_load.add_argument("--name", help="Name used with save --name; cannot be combined with a slot")
    p_load.add_argument("--other", action="store_true",
                        help="Load a save that is not yours (the player's or another vnflight slot's)")
    p_load.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_load.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_history = sub.add_parser("history", help="Show recent transcript")
    p_history.add_argument("--last", type=int, default=None, help="Show last N events")
    p_history.add_argument(
        "--first", type=int, default=None, help="Show first N events"
    )
    p_history.add_argument("--all", action="store_true", help="Show all events")
    p_history.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Include scene/show/hide and metadata events",
    )
    p_history.add_argument(
        "--diag",
        action="store_true",
        help="With --json, also include raw transcript events as diag_events",
    )

    p_screenshot = sub.add_parser("screenshot", help="Capture a screenshot of the game")
    p_screenshot.add_argument("--no-marks", action="store_true", help="Leave the image unmarked")
    p_screenshot.add_argument(
        "--output",
        "-o",
        default="screenshot.png",
        help="Output filename (default: screenshot.png)",
    )

    p_reset = sub.add_parser("reset", help="Reset client state")
    p_reset.add_argument(
        "--bridge",
        dest="bridge_reset",
        action="store_true",
        help="Also reset the bridge server state",
    )

    sub.add_parser(
        "resync", help="Re-push active choice menu to the bridge (desync recovery)"
    )

    p_inspect = sub.add_parser(
        "inspect", help="Inspect game UI state (screens, focus, viewports)"
    )
    p_inspect.add_argument(
        "--focus", action="store_true", help="Show only the focus/clickable list"
    )
    p_inspect.add_argument(
        "--verify",
        action="store_true",
        help="Cross-reference scraped buttons vs focus list",
    )

    p_progress = sub.add_parser(
        "progress", help="Query game progress (story beats, choices, endings)"
    )
    p_progress.add_argument(
        "--graph",
        action="store_true",
        help="Show progress graph with visited/unvisited nodes",
    )

    p_mcp = sub.add_parser(
        "mcp", allow_abbrev=False, help="Start an MCP server for AI agents (Claude Desktop, Cursor, etc.)"
    )
    # Distinct dests from the global --bridge: argparse subparser
    # defaults would otherwise clobber a value parsed by the main parser
    # (``vnflight.py --bridge URL mcp`` must keep working).
    p_mcp.add_argument(
        "--bridge",
        dest="mcp_bridge",
        default=None,
        metavar="URL",
        help=(
            "Bridge server URL to connect this MCP session to "
            "(omit both bridge and session to start a private bridge)"
        ),
    )
    p_mcp.add_argument("--game", default=None, help="Game ID or slot to connect to")
    p_mcp.add_argument(
        "--slot",
        default=None,
        help="Specific bridge slot ID or game_id to bind this MCP session to",
    )
    p_mcp.add_argument(
        "--capabilities",
        default=None,
        help=(
            "Comma-separated MCP tool capabilities: play, lifecycle, "
            "diagnostic, admin, or all. Default: play"
        ),
    )
    p_mcp.add_argument(
        "--tools",
        default=None,
        help=(
            "Comma-separated exact MCP tool allowlist. Tools must also be "
            "enabled by --capabilities."
        ),
    )
    p_bridge = sub.add_parser(
        "bridge", help="Start the bridge server (standalone, blocks until stopped)"
    )
    p_bridge.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    p_bridge.add_argument("--port", type=int, default=8385, help="Port to bind (default: 8385)")
    p_bridge.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS,
                         help="Suppress routine HTTP request logs; retain bridge diagnostics")
    # Accept the common global flags after the subcommand too.  `reset`
    # keeps its historical `--bridge` (= also reset the bridge server),
    # so it only gets the non-conflicting copies.
    for name, sub_parser in sub.choices.items():
        if name in _NO_COMMON_OVERRIDE_SUBCOMMANDS:
            continue
        _add_common_override_args(sub_parser, bridge=(name != "reset"))

    # Keep the exit-code contract set above under the verb list.
    parser.epilog = _format_command_groups(sub) + "\n\n" + parser.epilog
    for child in sub.choices.values():
        for option in ("session-file", "admin-token-file", "launcher-token-file", "slot-token-file"):
            child.add_argument("--" + option, default=argparse.SUPPRESS)
        child.add_argument("--admin-override", action="store_true", default=argparse.SUPPRESS)
    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

COMMAND_MAP = {
    "fetch-mods": cmd_fetch_mods,
    "games": cmd_games,
    "slots": cmd_slots,
    "delegate": cmd_delegate,
    "briefing": cmd_briefing,
    "info": cmd_info,
    "launch": cmd_launch,
    "install-shim": cmd_install_shim,
    "stop": cmd_stop,
    "claims": cmd_claims,
    "prompt": cmd_prompt,
    "wait": cmd_wait,
    "autoplay": cmd_autoplay,
    "poll": cmd_poll,
    "act": cmd_act,
    "adjust": cmd_adjust,
    "drag": cmd_drag,
    "choices": cmd_choices,
    "input": cmd_input,
    "back": cmd_back,
    "back_all": cmd_back_all,
    "advance": cmd_advance,
    "rewind": cmd_rewind,
    "replay": cmd_replay,
    "cmd": cmd_cmd,
    "set": cmd_set,
    "state": cmd_state,
    "sections": cmd_sections,
    "save": cmd_save,
    "saves": cmd_saves,
    "save-scan": cmd_save_scan,
    "load": cmd_load,
    "history": cmd_history,
    "screenshot": cmd_screenshot,
    "reset": cmd_reset,
    "resync": cmd_resync,
    "inspect": cmd_inspect,
    "progress": cmd_progress,
    "recover": cmd_recover,
}


def main() -> int:
    parser = build_parser()
    reject_token_arguments(parser, sys.argv[1:])
    args, unknown = parser.parse_known_args()
    if unknown:
        parser.error("Unrecognized arguments. Use --help for supported options.")
    _merge_subcommand_override_flags(args)
    if args.bridge is not None:
        try:
            args.bridge = normalize_bridge_url(args.bridge)
        except ValueError as exc:
            # Usage error (exit 2), not a traceback.
            parser.error("--bridge: {}".format(exc))

    if not args.command:
        parser.print_help()
        return 0
    # The rule MCP applies: a timeout that is not a finite nonnegative number
    # is refused before anything runs (it used to become a zero-second wait).
    from .handlers import _timeout_argument_error
    invalid = _timeout_argument_error({"timeout": getattr(args, "timeout", None)})
    if invalid is not None:
        return _emit_cli_result(args, invalid)
    if getattr(args, "text_interface", None) and args.command != "mcp":
        from .format import set_text_interface
        set_text_interface(args.text_interface)

    # MCP server mode — starts a long-running server, bypasses normal flow.
    if args.command == "mcp":
        from .mcp import run_server
        # An omitted bridge remains None so MCP can bootstrap privately.
        # An explicit subcommand target takes precedence over the global one.
        bridge_url = getattr(args, "mcp_bridge", None) or (
            args.bridge if hasattr(args, "bridge") else None
        )
        try:
            run_server(
                bridge_url=bridge_url,
                game=args.game,
                slot=getattr(args, "slot", None) or getattr(args, "target_slot", None),
                session_file=getattr(args, "session_file", None),
                capabilities=getattr(args, "capabilities", None),
                tools=getattr(args, "tools", None),
                games_dir=getattr(args, "games_dir", None),
            )
        except CredentialError as exc:
            print("MCP startup refused: " + str(exc), file=sys.stderr)
            return 1
        return 0

    # Bridge server mode — starts the HTTP bridge, blocks until stopped.
    if args.command == "bridge":
        # Try package import first, then the generated runtime's namespace.
        _bridge_run = None
        try:
            from .bridge import run_bridge_server as _bridge_run
        except (ImportError, ModuleNotFoundError):
            pass
        if _bridge_run is None:
            _bridge_run = globals().get("run_bridge_server")
        if _bridge_run is None:
            print("Error: bridge server module not found", file=sys.stderr)
            return 1
        _bridge_run(
            host=args.host,
            port=args.port,
            verbose=not args.quiet,
            admin_token=None,
        )
        return 0

    # Runtime state lives in the per-user data dir (site-packages may be
    # read-only for pip installs).
    client_state = ClientState(default_state_dir(), disabled=args.no_state)

    handler = COMMAND_MAP.get(args.command)
    if handler is None:
        parser.print_help()
        return 1

    try:
        if args.command in {"slots", "games", "briefing", "install-shim", "fetch-mods", "prompt", "save-scan", "claims"}:
            # Setup and slot inventory do not consume a story continuation.
            return _report_continuation_save_error(args, handler(args, client_state))
        if args.command in {"stop", "launch", "delegate"}:
            # Launch must not lock unrelated readers while registering a new
            # slot. Stop fences the target checkpoint without waiting for its reader.
            return _report_continuation_save_error(args, handler(args, client_state))
        if args.command == "reset":
            if getattr(args, "bridge_reset", False):
                _cli_runtime(args)
            elif args.bridge is None:
                from .credentials import load_session
                path = getattr(args, "session_file", None) or os.environ.get("VNFLIGHT_SESSION_ENVELOPE")
                args.bridge = load_session(path)["bridge"]["url"] if path else DEFAULT_BRIDGE_URL
            with client_state.invocation(args.bridge):
                return _report_continuation_save_error(args, handler(args, client_state))
        try:
            probe = _select_cli_session(args, client_state)
        except BridgeOffline:
            if args.command in ("wait", "state", "poll", "act", "choices", "advance", "info",
                                "adjust", "drag", "input", "back", "back_all", "rewind", "replay",
                                "sections", "saves", "history", "screenshot", "inspect", "progress"):
                closed = _offline_stream_end(args, client_state)
                if closed is not None:
                    return _bridge_unreachable_error(args, closed)
            raise
        prefix = probe.slot_prefix
        selected = probe.resolve_slot_info(prefix.strip("/")) if prefix else None
        with client_state.invocation(args.bridge, slot=prefix or None):
            if prefix:
                # A failed read is the bridge's own answer (retired, busy),
                # not a slot change; a game that exited is the same slot.
                current = probe.resolve_slot_info(prefix.strip("/"), raise_errors=True)
                fields = ("slot_id", "game_id", "reservation_id", "launch_id")
                registered = ("game_pid", "registered_at")
                if selected is not None and current is not None and (
                    any(selected.get(field) != current.get(field) for field in fields)
                    or any(selected.get(field) is not None and current.get(field) is not None
                           and selected[field] != current[field] for field in registered)
                ):
                    raise RuntimeError("Selected slot changed while waiting for its CLI lock; retry with the current slot.")
            # Freeze dynamic/game aliases to the slot whose lock we own.
            args._cli_slot_prefix = prefix
            return _report_continuation_save_error(args, handler(args, client_state))
    except KeyboardInterrupt:
        print()
        return 130
    except Exception as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(_red(f"Error: {exc}"))
        # A checkpoint failure recorded before this error is still reported.
        return _report_continuation_save_error(args, 1)


if __name__ == "__main__":
    sys.exit(main())
