"""CLI shim and adapter installation, temporary staging cleanup, and mod-fetch commands."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import os
import platform
import shutil
import stat
import sys
import tempfile
from .mod_fetch import fetch_mods_manifest
from .adapter_provenance import (
    RECEIPT_LIMIT, adapter_record, valid_adapter_records,
)
from pathlib import Path
from typing import Any, Optional
from .format import (
    _bold, _dim, _green, _red, _yellow,
)
from .lib import (
    CONFIG_FILENAME, ClientState, _find_game_install_path, install_path_problem,
    _find_project_root, shim_source_path, _get_file_hash, _expected_fingerprints,
    _obsolete_adapter_files, _ALWAYS_ON_FROM, _ALWAYS_ON_TO, _shim_fingerprint,
    INSTALL_RECEIPT_NAME, read_install_receipt, _load_config_with_error, game_wants_always_on,
    pinned_mods_snapshot, resolve_game_mods,
)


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


def _launch_path_problem(entry, games_dir) -> Optional[str]:
    """A launch command that names a missing executable, as launch reports it."""
    from .credentials import CredentialError
    from .game_discovery import _parse_launch_cmd
    command = entry.get("launch") if isinstance(entry, dict) else None
    parts = _parse_launch_cmd(command) if isinstance(command, str) else []
    if not parts or not re.search(r"[\\/]", parts[0]) or re.match(r"[A-Za-z][A-Za-z0-9+.-]+:", parts[0]):
        return None
    path = (Path(games_dir) if games_dir else _find_project_root()) / parts[0]
    if path.exists():
        return None
    return (f"Launch executable not found: '{path}'. Check the launch path in {CONFIG_FILENAME}, "
            "and quote a path that contains spaces.")


def _install_script_set(replacements, obsolete, *, generated=()) -> None:
    """Prepare all files first; roll back changes on errors or interruption.

    This is not a crash-atomic directory transaction. Keep backups if rollback
    itself fails, and name them in the error rather than claiming success.
    Obsolete adapters may be the player's own files: a successful install
    keeps their copies and prints where they are.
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
            # Nonrecursive: never remove recovery files, even after a failed install.
            try:
                retained.rmdir()
            except OSError:
                if committed:
                    print("  Moved obsolete adapters to: {}".format(retained))
                else:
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
            problem = _launch_path_problem(config["games"][game_id], games_dir)
        if not problem:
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
            print(f"  [remove] {obsolete.name} (adapter no longer configured; a backup is kept beside game/)")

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
        if isinstance(exc, PermissionError):
            print(_red(f"Installation failed: cannot replace {exc.filename2 or exc.filename or target_game_dir}. "
                       "Close the game (and anything else using it), check that you may write there, "
                       f"then run install-shim {display_id} again."))
        else:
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
                "  For games that Steam, GOG Galaxy or another launcher starts, re-run with --always-on."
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

from .cli import _output
