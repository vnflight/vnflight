"""Launch-time isolation that must precede Ren'Py's early Python code."""
from pathlib import Path
import os
import sys
import shutil
import json
import re
import zipfile
import zlib
from fnmatch import fnmatchcase

from .credentials import (CredentialError, _replace_private_file, validate_save_slot, is_path_link,
                          game_base_environment)


_LAUNCH_HANDOFF = {
    'native_executable': 'environment',
    'declared_custom': 'environment',
    'store_url': 'launch_file',
}
_NATIVE_SUFFIXES = {'nt': {'.exe', '.py'}, 'posix': {'.exe', '.sh', '.py', ''}}
# Scripts a Windows spawn hands to an interpreter: Python (only a named script,
# never one found on PATH) through plan_launch,
# a batch file through CreateProcess's command interpreter. Any other target,
# whatever its suffix, runs only if it is a program image (.vbs and other
# PATHEXT types need a shell association, which a direct spawn never uses).
_WINDOWS_INTERPRETED = frozenset(('.py', '.bat', '.cmd'))
# Include URLs passed as options or inside a quoted shell command. Colons in
# ordinary values (lang:en, file:data) and Windows drive letters are not URLs.
_PROTOCOL_ARGUMENT = re.compile(
    r'[A-Za-z][A-Za-z0-9+.-]+://|'
    r'(?<![A-Za-z0-9+.-])(?:steam|goggalaxy|heroic|itch|lutris|com\.epicgames\.launcher):', re.I)


def classify_launch(command, *, handoff=None, project_root='.', private=False):
    """Resolve the launch kind and its identity channel once, before admission.

    Inference trusts only platform runtime types in a Ren'Py layout. A custom
    environment declaration is an operator assertion that the child directly
    owns the game; it cannot authorize a protocol handoff for a private slot.
    This inspects file metadata only, never the contents of game scripts.
    """
    from .lib import _parse_launch_cmd, _protocol_launch_url
    if handoff not in (None, 'environment', 'launch_file'):
        raise CredentialError('handoff must be environment or launch_file')
    parts = _parse_launch_cmd(command)
    if private and any(_PROTOCOL_ARGUMENT.search(part) for part in parts):
        raise CredentialError('Unsupported launcher command: isolated launches require a shipped executable; '
                              'protocol URLs in launch arguments cannot preserve private isolation')
    first = Path(os.path.abspath(Path(project_root) / parts[0])) if parts else None
    exists = bool(first and first.is_file())
    program = None  # A bare program name's file on PATH, which the spawn runs.
    if _protocol_launch_url(command) is not None:
        if handoff == 'environment':
            raise CredentialError('A store URL requires launch_file handoff')
        kind = 'store_url'
    else:
        if handoff == 'launch_file':
            raise CredentialError('launch_file handoff requires a single store URL')
        scheme = bool(parts and re.match(r'^[A-Za-z][A-Za-z0-9+.-]+:', parts[0]))
        path_shaped = bool(parts and ('/' in parts[0] or '\\' in parts[0]))
        if parts and not exists and path_shaped and not scheme:
            # A path that names no file: say so, rather than refusing the
            # command's shape (a typo then read as a handoff problem). This
            # holds for a declared environment handoff too: the spawn resolves
            # a relative path against the same project root, so a command
            # checked here never fails later for a missing executable, after
            # a replacement launch has already stopped the running game.
            raise CredentialError(
                "Launch executable not found: '{}'. Check the launch path in vnflight.json, "
                "and quote a path that contains spaces.".format(first))
        if handoff == 'environment' and not private and parts and not exists and not path_shaped and not scheme:
            # A bare program name is looked up on PATH now, and the spawn runs
            # exactly the file found here (plan_launch): the operating
            # system's own lookup differs (Windows CreateProcess adds only
            # .exe, never a PATHEXT .cmd), and a spawn that cannot run its
            # program fails after a replacement launch has already stopped
            # the running game. A script is opened by the interpreter in the
            # project root, where it is not. (A private launch needs an
            # existing file; it is refused below.)
            program = None if first.suffix.lower() == '.py' else shutil.which(parts[0])
            if program is None:
                raise CredentialError(
                    "Launch executable not found: '{}' is neither in the project folder nor on PATH. "
                    "Check the launch command in vnflight.json.".format(parts[0]))
            program = os.path.abspath(program)
            if Path(program).suffix.lower() == '.py':
                # A Windows PATHEXT that lists .py finds a script for a bare
                # name; scripts are never looked up on PATH (above).
                raise CredentialError(
                    "Launch executable '{}' is the Python script {} on PATH; a script is run only from "
                    "the project folder. Name the script by its path in the launch command in "
                    "vnflight.json.".format(parts[0], program))
        native = bool(exists and first.suffix.lower() in _NATIVE_SUFFIXES['nt' if _WINDOWS_PATHS else 'posix']
                      and (first.suffix or os.access(first, os.X_OK))
                      and ((first.parent / 'game').is_dir() or (first.parent / 'renpy').is_dir()))
        if not parts or (handoff is None and not native):
            raise CredentialError('Unsupported launcher command. Configure handoff=environment for a direct game executable, or use a single store URL.')
        # The file the spawn runs, named or found on PATH, is checked here: a
        # suffix says nothing about the contents (a text file named .exe, a
        # DOS .com image 64-bit Windows refuses), and a spawn Windows refuses
        # fails after a replacement launch has already stopped the running game.
        # POSIX runs every target but a Python script itself, which needs the
        # execute permission (a Demo.sh without it failed with EACCES).
        target = Path(program) if program else (first if exists else None)
        if target is not None and not _directly_runnable(target):
            if _WINDOWS_PATHS:
                raise CredentialError(
                    "Launch executable '{}'{} is a file Windows cannot start as a program. "
                    "Name a game executable, or a .bat or .cmd file, in the launch command in vnflight.json.".format(
                        parts[0] if program else target, ' ({} on PATH)'.format(program) if program else ''))
            raise CredentialError(
                "Launch executable '{}' is not executable: it lacks the execute permission. "
                "Run chmod +x on it, or name another file in the launch command in vnflight.json.".format(target))
        if re.match(r'^[A-Za-z][A-Za-z0-9+.-]+:', parts[0]) and not exists:
            raise CredentialError('Unsupported launcher command: expected a direct executable')
        kind = 'native_executable' if native else 'declared_custom'
    selected = _LAUNCH_HANDOFF[kind]
    if private and (selected != 'environment' or not exists):
        raise CredentialError('Isolated launches require environment handoff to an existing shipped executable')
    return dict(kind=kind, handoff=selected, parts=parts, executable=first, program=program)


def _directly_runnable(path):
    """Whether the spawn can start this resolved target: a script handed to
    its interpreter, else a file the platform itself executes."""
    suffix = Path(path).suffix.lower()
    if _WINDOWS_PATHS:
        return suffix in _WINDOWS_INTERPRETED or _windows_program_image(path)
    return suffix == '.py' or _posix_executable(path)


def _posix_executable(path):
    """Whether POSIX grants this process the permission to execute the file."""
    return os.access(path, os.X_OK)


def _windows_program_image(path):
    """Whether Windows can start this file as a 32- or 64-bit program image."""
    if os.name != 'nt':
        return False
    import ctypes
    image_type = ctypes.c_uint32()
    return bool(ctypes.windll.kernel32.GetBinaryTypeW(str(path), ctypes.byref(image_type))
                and image_type.value in (0, 6))  # SCS_32BIT_BINARY, SCS_64BIT_BINARY


def launch_channel(command, *, handoff=None, project_root='.'):
    resolved = classify_launch(command, handoff=handoff, project_root=project_root)
    return dict(launch_file=resolved['handoff'] == 'launch_file',
                environment=resolved['handoff'] == 'environment')


def handoff_environment(handoff, environment):
    if handoff == 'environment':
        return dict(environment)
    if handoff != 'launch_file':
        raise CredentialError('Unknown launch identity handoff')
    return game_base_environment(environment)


def launch_environment(command, environment, *, handoff=None, project_root='.'):
    channel = launch_channel(command, handoff=handoff, project_root=project_root)
    return handoff_environment('environment' if channel['environment'] else 'launch_file', environment)


def _project_argument(parts, project_root):
    for index, value in enumerate(parts[1:], start=1):
        source = Path(os.path.abspath(Path(project_root) / value))
        if (source / 'game').is_dir():
            return index, source
    return None


def prepare_direct_project(parts, save_container, environment, project_root):
    """An SDK project shell keeps both native save locations in one private tree."""
    argument = _project_argument(parts, project_root)
    if argument is not None:
        index, source = argument
        name = source.name
        if os.path.normcase(name) in {os.path.normcase(reserved) for reserved in
                                      ('multipersistent', 'platform', 'debug_logs')}:
            # These names are the container's own stores (MultiPersistent,
            # APPDATA home, logs); a project there would be pruned with them.
            name = 'project-' + name
        shadow = Path(save_container).absolute() / name
        saves = shadow / 'game' / 'saves'
        environment['RENPY_PATH_TO_SAVES'] = str(saves)
        argv = list(parts)
        argv[index] = str(shadow)
        return argv + ['--savedir', str(saves)], str(saves), str(source / 'game')
    return None


def _process_scopes(plan, native_roots, python_roots, script, project):
    """Recovery census scopes: distinguish this install's game after a crash.

    These scopes serve only claim recovery (is a game from this install still
    running?), never adoption: a registered process is adopted by its launch
    ID. An ordinary shipped runtime may leave a native child with no project
    argv. Shared SDK runtimes and interpreters need an exact argv path, or
    another project (or the recovering CLI) would look like a surviving game.
    Use the final project path for both private and in-place SDK launches.
    None of these census scopes grants signal authority.
    """
    private_project = plan.get('copy_project')
    plan['census_scopes'] = [dict(roots=native_roots, project=private_project or project)]
    if python_roots:
        plan['census_scopes'].append(dict(roots=python_roots,
            project=private_project or project or str(script)))


def private_storage_container(base, game_id, save_slot):
    """Choose a short new namespace without relocating any existing saves.

    The old layout repeated a 64-character game hash and the full slot name
    above the engine's own save-slot directory. Keep that path if it already
    exists, including an interrupted build that later ownership checks must
    validate. Fresh slots use one opaque key for the pair. Planning stays
    read-only; normal storage markers still verify every owned root at launch.
    """
    import hashlib
    save_slot = validate_save_slot(save_slot)
    root = Path(base) / 'isolated'
    game_key = hashlib.sha256(str(game_id).encode('utf-8')).hexdigest()
    legacy = root / game_key / save_slot
    pair = json.dumps([str(game_id), save_slot], ensure_ascii=True, separators=(',', ':'))
    compact = root / ('p-' + hashlib.sha256(pair.encode('ascii')).hexdigest()[:32])
    # lexists also retains a broken link for the existing fail-closed launch
    # guards instead of silently switching that slot to a fresh directory.
    if os.path.lexists(legacy):
        if os.path.lexists(compact):
            raise CredentialError('Both legacy and compact private storage exist for this save slot; '
                                  'inspect the two locations before launching')
        return legacy
    return compact


def _engine_reads_ansi_paths(executable):
    """Ren'Py 6 and 7 run Python 2, which reads argv and environment in the
    Windows ANSI code page; Ren'Py 8 (Python 3) reads them as Unicode.

    Decided from the shipped runtime folders (lib/py2-*, lib/python2.7,
    lib/pythonlib2.7 against lib/py3-*, lib/python3.*), never game code.
    """
    executable = Path(executable)
    lib = executable.parent.parent if executable.parent.parent.name.lower() == 'lib' else executable.parent / 'lib'
    try:
        names = [entry.name.lower() for entry in lib.iterdir() if entry.is_dir()]
    except OSError:
        return False
    if any(name.startswith(('py3-', 'python3')) for name in names):
        return False
    return any(name.startswith('py2-') or name in ('python2.7', 'pythonlib2.7') for name in names)


def _refuse_unreadable_private_paths(executable, paths):
    """Refuse clearly where Python 2 could not read a private path.

    A profile path with, for example, CJK characters under a Western code
    page made the save redirect fail or the engine exit, reported only as a
    generic launch failure.
    """
    if os.name != 'nt' or not _engine_reads_ansi_paths(executable):
        return
    for path in paths:
        try:
            str(path).encode('mbcs')
        except UnicodeEncodeError:
            raise CredentialError(
                "This game runs Ren'Py 6 or 7, which cannot read the private save path " + str(path)
                + " (characters outside the Windows ANSI code page). Set VNFLIGHT_DATA_DIR to a folder "
                "whose path uses only those characters, then launch again.") from None


# The longest file the engine itself writes in a save folder: persistent data
# staged as persistent.<seconds>.tmp (renpy/savelocation.py). A project copy
# keeps the engine's own save locations, so also the sync folder Ren'Py 8.1+
# adds under the save folder (common/00sync.rpy); a store install's slot folder
# is the one location the shim keeps (_vnf_isolate_save_locations).
_ENGINE_PERSISTENT_WRITE = 'persistent.0000000000.tmp'
_WINDOWS_MAX_PATH = 260  # Including the terminating NUL.
_WINDOWS_PATHS = os.name == 'nt'


def _refuse_long_private_paths(save_root, *, sync_folder):
    """Refuse a private save folder whose engine writes Windows cannot open.

    Past MAX_PATH the game crashed on its first persistent write (a save, a
    return to the title) with "No such file or directory", or failed to start.
    """
    if not _WINDOWS_PATHS or str(save_root).startswith('\\\\?\\'):
        return
    deepest = Path(save_root, *(('sync',) if sync_folder else ()), _ENGINE_PERSISTENT_WRITE)
    length = len(str(deepest).encode('utf-16-le')) // 2
    if length >= _WINDOWS_MAX_PATH:
        raise CredentialError(
            "The private save folder {} is too long for Windows: the game writes files there with "
            "paths of {} characters, and Windows allows {}. Set VNFLIGHT_DATA_DIR to a folder whose "
            "path is shorter by at least {}, then launch again.".format(
                save_root, length, _WINDOWS_MAX_PATH - 1, length - _WINDOWS_MAX_PATH + 1))


def plan_launch(command, *, configured=None, environment=None, project_root='.',
                save_slot=None, multipersistent_directory=None, project_container=None,
                install_root=None, handoff=None, isolated_handoff=None):
    """Shared parsing and storage contract for CLI, MCP and integration launches.

    Packaged games retain the shim's exclusive save location; moving only the
    native primary savedir is insufficient. Only a private SDK project shell
    permits concurrent slots. This function never launches or replaces a game.
    """
    env = dict(environment or {})
    if save_slot is not None:
        if env.get('RENPY_SEARCHPATH'):
            raise CredentialError('Isolated launch cannot share an external RENPY_SEARCHPATH')
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        # The shim keeps this launch's save store to native file locations.
        env['VNFLIGHT_PRIVATE_SAVES'] = '1'
        save_slot = validate_save_slot(save_slot)
        command = isolated_launch_command(command, configured)
        if configured is not None:
            handoff = isolated_handoff  # Each launch entry owns its declaration.
        if multipersistent_directory is None:
            raise CredentialError('An isolated launch requires a MultiPersistent directory')
    launch = classify_launch(command, handoff=handoff, project_root=project_root,
                             private=save_slot is not None)
    parts = list(launch['parts'])
    executable = launch['executable']
    if launch['handoff'] == 'environment' and executable.is_file():
        parts[0] = str(executable)
    elif launch['program']:
        parts[0] = launch['program']  # The file preflight found on PATH, never a second lookup.
    # The file the spawn runs, as preflight resolved it, decides its interpreter.
    script = launch['handoff'] == 'environment' and Path(parts[0]).suffix.lower() == '.py'
    if script:
        parts.insert(0, sys.executable)
    python_roots = ([str(Path(name).resolve().parent) for name in
                    (sys.executable, getattr(sys, '_base_executable', None)) if name] if script else [])
    project_argument = _project_argument(parts, project_root) if launch['handoff'] == 'environment' else None
    if project_argument is not None:
        # Recovery can run from another cwd. Its argv discriminator must match
        # the actual absolute argument supplied to the launched process.
        parts[project_argument[0]] = str(project_argument[1])
    native_roots = [str(executable.parent.resolve())]
    installation = Path(install_root) if install_root and save_slot is None else executable.parent
    if (installation / 'game').is_dir():
        installation = installation / 'game'
    plan = dict(command=command, handoff=launch['handoff'],
                parts=parts, environment=env, save_isolation='native',
                concurrent_safe=False, save_root=None, source_game_dir=None,
                installation=os.path.normcase(os.path.realpath(installation)), storage_roots={},
                write_roots=[])
    if save_slot is None:
        if install_root:
            # SDK launchers may exec/spawn lib/<platform>/renpy. The project
            # folder identifies the install but does not replace its runtime.
            # Keep a shared runtime only with the SDK's project discriminator;
            # a declared wrapper must not count its entire Python/shell install
            # (including this CLI) as a surviving game.
            install_roots = [str(Path(install_root).resolve())]
            native_roots = (list(dict.fromkeys(native_roots + install_roots))
                            if project_argument else install_roots)
        _process_scopes(plan, native_roots, python_roots, executable,
                        str(project_argument[1]) if project_argument else None)
        return plan
    container = Path(project_container or Path(multipersistent_directory).parent).absolute()
    _refuse_unreadable_private_paths(executable, (container, Path(multipersistent_directory).absolute()))
    plan['storage_container'] = str(container)
    platform_home = container / 'platform'
    # Older bootstraps ignore RENPY_PATH_TO_SAVES for script backups. These
    # overrides apply only to the launched child, before any engine code runs.
    if os.name == 'nt':
        env.update(APPDATA=str(platform_home/'roaming'), LOCALAPPDATA=str(platform_home/'local'))
    else:
        env.update(HOME=str(platform_home), XDG_DATA_HOME=str(platform_home/'data'),
                   XDG_CONFIG_HOME=str(platform_home/'config'), XDG_CACHE_HOME=str(platform_home/'cache'))
    env['RENPY_MULTIPERSISTENT'] = str(Path(multipersistent_directory).absolute())
    env['VNFLIGHT_DEBUG_LOGS'] = str(container / 'debug_logs')
    primary = container / 'primary'
    env['RENPY_PATH_TO_SAVES'] = str(primary)
    env['VNFLIGHT_SAVE_SLOT'] = save_slot
    plan['save_isolation'] = 'slot_exclusive'
    plan['save_root'] = str(primary / 'vnflight' / save_slot)
    prepared = prepare_direct_project(parts, container, env, project_root)
    if prepared is not None:
        plan['parts'], plan['save_root'], plan['source_game_dir'] = prepared
        plan.update(save_isolation='full', concurrent_safe=True)
        env.pop('VNFLIGHT_SAVE_SLOT', None)
        source = Path(plan['source_game_dir']).parent
        project = Path(plan['save_root']).parent.parent
    else:
        # The environment protects early startup; the argument fixes the exact
        # savedir without reading a game's config.save_directory/source.
        source = executable.parent
        plan['source_game_dir'] = str(source / 'game')
        plan['parts'] = parts + ['--savedir', str(primary)]
        preflight_packaged_saves(source)
    _refuse_long_private_paths(plan['save_root'], sync_folder=plan['save_isolation'] == 'full')
    plan['installation'] = os.path.normcase(os.path.realpath(source / 'game'))
    if prepared is not None:
        plan['copy_source'] = str(source)
        plan['copy_project'] = str(project)
    plan['storage_roots'] = dict(primary=env['RENPY_PATH_TO_SAVES'],
        saves=plan['save_root'], multipersistent=env['RENPY_MULTIPERSISTENT'], logs=env['VNFLIGHT_DEBUG_LOGS'])
    if prepared is not None:
        plan['storage_roots']['project'] = str(project)
    plan['storage_roots']['platform'] = str(platform_home)
    plan['write_roots'] = sorted(set(plan['storage_roots'].values()))
    _process_scopes(plan, native_roots, python_roots, executable,
                    str(project_argument[1]) if project_argument else None)
    # Planning is read-only. Creation belongs to execute_plan after exclusivity.
    return plan


def engine_versions(source):
    """Declared major/minor pairs from SDK metadata, without importing it."""
    engine = Path(source)/'renpy'
    versions = []
    for name in ('vc_version.py', '__init__.py'):
        try:
            text = (engine/name).read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            continue
        versions.extend((int(a), int(b)) for a,b in re.findall(
            r"(?m)^\s*version\s*=\s*['\"](\d+)\.(\d+)\.", text))
        versions.extend((int(a), int(b)) for a,b in re.findall(
            r'(?m)^\s*version_tuple\s*=\s*\(\s*(\d+)\s*,\s*(\d+)\s*,', text))
    return versions


def engine_save_signing(source, *, unknown=True):
    """Read engine metadata only; unknown packaging gets the protective check.

    Never import engine/game Python or deserialize compiled code. Older dual
    Python engines can declare both 7.x and 8.x tuples; either signing-capable
    version means the guard applies.
    """
    engine = Path(source)/'renpy'
    if (any((engine/('savetoken'+suffix)).exists() for suffix in ('.py', '.pyc', '.pyo'))
            or any((engine/'__pycache__').glob('savetoken.*.pyc'))):
        return True
    versions = engine_versions(source)
    if versions:
        return any(v >= (8, 1) or (7, 6) <= v < (8, 0) for v in versions)
    # Compiled-only pre-signing distributions have no savetoken module. Do
    # not deserialize bytecode merely to recover their version. An absent or
    # unrecognisable engine still gets the protective check.
    compiled_engine = (any((engine/('__init__'+suffix)).is_file()
                           for suffix in ('.pyc', '.pyo'))
                       or any((engine/'__pycache__').glob('__init__.*.pyc')))
    return False if compiled_engine else unknown


def _mirrored_save(path, archive):
    """Recognise only a slot-tagged save from a pre-signing SDK.

    Older engines can copy the same save record into game/saves. The
    original slot may be gone. Use the same ownership mark as the shim
    and never load the game log or infer ownership from a name alone.
    """
    # Native rotation names and the shim's full/compact display-name slots.
    if (not re.fullmatch(
            r'(?:(?:auto|quick)-[1-9][0-9]*|1-(?:vnf[0-9a-f]{32}_)?'
            r'(?:named_[a-z0-9_]{1,72}|namedh_[a-z0-9_]{1,38}_[0-9a-f]{32}|n[0-9a-f]{32}))-LT1[.]save',
            path.name)
            or is_path_link(path) or path.stat().st_nlink != 1):
        return False
    members = archive.namelist()
    if members.count('json') != 1 or members.count('log') != 1:
        return False
    member = archive.getinfo('json')
    limit = 64 * 1024
    if (member.file_size > limit or member.compress_size > limit or member.flag_bits & 1
            or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
        return False

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate save metadata field")
        return fields

    with archive.open(member) as stream:
        metadata = json.loads(stream.read(limit + 1).decode('utf-8'), object_pairs_hook=unique_fields)
    if not isinstance(metadata, dict):
        return False
    owner = metadata.get('_vnf_owner')
    version = metadata.get('_renpy_version')
    return (isinstance(owner, str) and re.fullmatch('[0-9a-f]{32}', owner) is not None
            and isinstance(version, list) and len(version) == 4
            and all(type(n) is int and n >= 0 for n in version)
            and (version[0] == 6 or version[0] == 7 and version[1] < 6
                 or version[:2] == [8, 0]))


def preflight_packaged_saves(source):
    """Do not let a fresh signing key upgrade the player's local saves.

    A known signing engine always requires signatures. With unknown packaging
    only a proven engine mirror gets an exception, checked per file.
    """
    source = Path(source)
    signing = engine_save_signing(source, unknown=None)
    if signing is False:
        return
    local = source/'game/saves'
    if is_path_link(local):
        raise CredentialError('Player save directory is linked; isolated startup cannot verify it safely')
    try:
        # Path.glob suppresses directory read errors. Only a missing
        # directory proves that there are no installed saves to verify.
        try:
            entries = os.scandir(local)
        except FileNotFoundError:
            return
        with entries:
            saves = [local / entry.name for entry in entries if entry.name.lower().endswith(".save")]
    except OSError as exc:
        raise CredentialError("Cannot verify installed saves in " + str(local)) from exc
    for path in saves:
        try:
            with zipfile.ZipFile(path) as archive:
                verified = ('signatures' in archive.namelist()
                            or signing is None and _mirrored_save(path, archive))
        except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error):
            verified = False
        if not verified:
            raise CredentialError('unsigned_install_saves: startup could re-sign a player save in ' +
                str(local) + '; nothing launched or changed. Use a separate operator-managed install.')


def isolated_launch_command(command, configured=None):
    """A store client cannot forward isolation env to an already-running process."""
    selected = configured if configured is not None else command
    if not isinstance(selected, str) or not selected.strip():
        raise CredentialError("Configure isolated_launch with the game's shipped executable")
    from .lib import _protocol_launch_url
    if _protocol_launch_url(selected) is not None:
        raise CredentialError("Isolated launches require the game's shipped executable; "
                              "set isolated_launch in the game configuration. Store URLs "
                              "cannot guarantee early MultiPersistent isolation.")
    return selected


_SPACE_RESERVE = 512 * 1024 * 1024

_RUNTIME_OUTPUT_PATTERNS = (
    'vnflight_launch.json', 'vnflight_launch.json.lock', 'vnflight_launch.json.tmp-*',
    'log.txt', 'errors.txt', 'traceback.txt', 'vnflight_anomalies.log', 'vnflight_anomalies.log.1',
    'vnflight_refusals.log', 'vnflight_refusals.log.1',
    '.vnflight-private-project.json', 'vnflight_debug_*.log', 'vnflight_debug_*.log.1',
    'vnflight_registration_*.json', 'vnflight_registration_*.json.registration-*',
)


# The player's save directories inside a project, as folded path parts:
# Ren'Py's own save and backup folders at the project root and in game/.
# Refresh never copies over or removes them and project pruning keeps them,
# both through this one definition.
PLAYER_SAVE_PREFIXES = (('saves',), ('saves_backup',), ('game', 'saves'), ('game', 'saves_backup'))
# Private trees a refresh never copies over or removes: the player's saves,
# Ren'Py's caches, and the SDK's engine and library folders, which are not
# the project's inputs.
_PROTECTED_PREFIXES = PLAYER_SAVE_PREFIXES + (('renpy',), ('lib',), ('cache',), ('game', 'cache'))
_PROTECTED_ANYWHERE = frozenset(('.git', '.vnflight', '__pycache__'))
_RUNTIME_OUTPUT_FOLDED = tuple(pattern.casefold() for pattern in _RUNTIME_OUTPUT_PATTERNS)


def _folded_parts(relative):
    """Path parts as the filesystem may compare them.

    Folding is applied on every host, so a protected tree is recognised
    whatever spelling the source or an older manifest used, including
    Windows' ignored trailing dots and spaces. On a case-sensitive volume
    this only declines to copy an oddly cased sibling of a protected folder.

    A part Windows could resolve to another name is returned as '..', which
    the refresh rule refuses: one that is empty, '.' or '..' once trailing
    dots and spaces are dropped, one with NTFS stream syntax (':'), and one
    shaped like an 8.3 short alias (SAVES~1).
    """
    parts = [part for part in re.split(r'[\\/]', str(relative)) if part not in ('', '.')]
    folded = []
    for part in parts:
        name = part.rstrip(' .').casefold()
        if name in ('', '.', '..') or ':' in part or _SHORT_ALIAS.match(name):
            name = '..'
        folded.append(name)
    return tuple(folded)


# An 8.3 short name: at most eight stem characters ending in ~digits, and an
# extension of at most three.
_SHORT_ALIAS = re.compile(r'^(?=[^.]{1,8}(?:\.|$))[^.]*~\d+(?:\.[^.]{1,3})?$')


def private_protected_prefixes(plan):
    """Folded relative prefixes of the plan's private storage inside its project."""
    project = plan.get('copy_project')
    prefixes = set(_PROTECTED_PREFIXES)
    if not project:
        return frozenset(prefixes)
    project = os.path.normcase(os.path.abspath(project))
    for name, root in (plan.get('storage_roots') or {}).items():
        if name == 'project' or not root:
            continue
        root = os.path.normcase(os.path.abspath(root))
        try:
            relative = os.path.relpath(root, project)
        except ValueError:  # Another drive: not inside the project.
            continue
        parts = _folded_parts(relative)
        if not parts:
            raise CredentialError('Private storage root coincides with the private project')
        if parts[0] != '..':
            prefixes.add(parts)
    return frozenset(prefixes)


def is_player_save_path(relative):
    """Is this project-relative path in or one of the player's save directories?"""
    parts = _folded_parts(relative)
    return any(parts[:len(prefix)] == prefix for prefix in PLAYER_SAVE_PREFIXES)


def refresh_may_manage(relative, protected=_PROTECTED_PREFIXES):
    """The one rule for which project-relative paths a refresh may copy or delete.

    Used when scanning the source, when reading an older refresh manifest,
    and before applying each copy or removal. A path is refused when it
    escapes the project, lies in or is a protected private tree (saves,
    caches, engine folders, any storage root the plan keeps in the project),
    passes a version-control or bytecode folder, or names a runtime output
    the game writes at the project root or in game/.
    """
    parts = _folded_parts(relative)
    if not parts or '..' in parts:
        return False
    if any(part in _PROTECTED_ANYWHERE for part in parts):
        return False
    if any(parts[:len(prefix)] == prefix for prefix in protected):
        return False
    if len(parts) == 1 or (len(parts) == 2 and parts[0] == 'game'):
        if any(fnmatchcase(parts[-1], pattern) for pattern in _RUNTIME_OUTPUT_FOLDED):
            return False
    return True


def _managed_names(names, protected):
    return {name: value for name, value in names.items() if refresh_may_manage(name, protected)}


def _refuse_unreadable_directory(error):
    """os.walk skips a directory it cannot list. A skipped input would read as
    removed, so the scan fails before any private input is changed."""
    raise CredentialError('Cannot read directory {} ({}); private inputs were retained'.format(
        error.filename, error.strerror or type(error).__name__)) from error


# Inputs whose bytes the engine executes. Their content is fingerprinted on
# every scan: an in-place update can keep size, times and file identity.
# Large assets (images, audio, archives) stay metadata-only.
_SCRIPT_SUFFIXES = frozenset(('.rpy', '.rpym', '.rpyc', '.rpymc', '.py', '.pyc', '.pyo'))


def _content_digest(path):
    import hashlib
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _source_manifest(source, project, protected=_PROTECTED_PREFIXES):
    """Metadata only: never evaluate game source or deserialize its archives."""
    rows = {}
    for directory, dirs, files in os.walk(source, onerror=_refuse_unreadable_directory, followlinks=False):
        base = Path(directory)
        relative = base.relative_to(source)
        dirs[:] = [name for name in dirs if refresh_may_manage((relative/name).as_posix(), protected)
                   and not project.resolve().is_relative_to((base/name).resolve())]
        # A linked directory can hide an unbounded/shared writable tree.
        if any(is_path_link(base/name) for name in dirs):
            raise CredentialError('Linked source directories require an explicit private source copy')
        for name in files:
            path = base/name
            key = path.relative_to(source).as_posix()
            if not refresh_may_manage(key, protected):
                continue
            if path.is_symlink():
                raise CredentialError('Linked source files require an explicit private source copy')
            stat = path.stat()
            rows[key] = dict(kind='copy', size=stat.st_size,
                mtime=stat.st_mtime_ns, ctime=stat.st_ctime_ns,
                device=stat.st_dev, inode=stat.st_ino)
            if path.suffix.lower() in _SCRIPT_SUFFIXES:
                rows[key]['sha256'] = _content_digest(path)
    return rows


def _project_child(project, relative):
    path = project/relative
    if not path.resolve().is_relative_to(project.resolve()) or path == project:
        raise CredentialError('Private manifest path escapes the project')
    return path


def _managed_child(project, relative, protected):
    """A project path a refresh may write or remove, checked as it is applied."""
    if not refresh_may_manage(relative, protected):
        raise CredentialError('Refresh refused to change protected private path ' + str(relative))
    return _project_child(project, relative)


def _compiled_script_sources(name):
    """Sources a compiled script can come from; Ren'Py 8.1+ compiles foo_ren.py to foo.rpyc."""
    suffix = Path(name).suffix
    if suffix == '.rpymc':
        return (name[:-1],)
    if suffix == '.rpyc':
        return (name[:-1], name[:-5] + '_ren.py')
    return ()


def _preserve_private_script_cache(name, normalized_source_names):
    return (any(os.path.normcase(source) in normalized_source_names for source in _compiled_script_sources(name))
            and os.path.normcase(name) != os.path.normcase('game/vnflight.rpyc'))


def _make_writable(path):
    import stat
    mode = path.stat().st_mode
    if not mode & stat.S_IWRITE:
        os.chmod(path, mode | stat.S_IWRITE)


def _remove_managed_file(path):
    """Remove a retired managed file. A retry can find its path's type
    already changed by the interrupted refresh: a directory there is a
    current input now (never deleted here), and a file in place of a parent
    directory means the retired file is already gone."""
    if path.is_dir() and not is_path_link(path):
        return
    try:
        if path.is_file() and not is_path_link(path):
            _make_writable(path)
        path.unlink(missing_ok=True)
    except NotADirectoryError:
        pass


def materialize_plan(plan):
    """Refresh private owned/SDK project inputs. Never share file identities.

    Every launch checks a source manifest. Saves and runtime outputs are not
    source inputs, and are never refreshed or deleted by this operation:
    refresh_may_manage decides that for the scan, the stored manifest and
    every copy or removal alike.
    Packaged commercial installs never enter this function.
    """
    if not plan.get('copy_source'):
        return
    source, project = Path(plan['copy_source']), Path(plan['copy_project'])
    if not (source/'game').is_dir():
        raise CredentialError('Launch source game directory is missing; private inputs were retained')
    if project.resolve().is_relative_to(source.resolve()):
        raise CredentialError('Private project cannot be inside the source directory')
    project.mkdir(mode=0o700, parents=True, exist_ok=True)
    protected = private_protected_prefixes(plan)
    marker = project / '.vnflight-private-project.json'
    old = {}
    known = {}
    replay = set()
    had_marker = marker.exists()
    # Without a record of earlier inputs the project is swept for orphaned
    # compiled scripts. The staging manifest carries that duty, so a retry
    # after a failed attempt (which already wrote a marker) still sweeps.
    sweep_orphans = not had_marker
    if had_marker:
        metadata = json.loads(marker.read_text(encoding='utf-8'))
        if metadata.get('source') != os.path.realpath(source):
            raise CredentialError('Private project belongs to a different source')
        if metadata.get('version') != 2:
            raise CredentialError('Private project format changed; use claims --prune-project to refresh inputs without deleting saves')
        # A manifest written under an older rule may list protected paths
        # (a save folder spelled differently, say). They are not inputs:
        # never compared, replaced or counted for removal.
        old = _managed_names(metadata.get('files', {}), protected)
        known = dict(old)
        if metadata.get('state') != 'complete':
            # An interrupted refresh may already have replaced or deleted
            # some private files. Every file it may have touched ('touched',
            # recorded only once its changes to the project began, and kept
            # across retries) is reconciled with the source again, even if
            # the source is back to its completed identity. Every other file
            # compares with the last completed refresh as usual, so private
            # state the game wrote is not reverted. Its intended files and
            # outstanding removals still count for removal, through any
            # number of interrupted retries.
            intended = _managed_names(metadata.get('intended_files', {}), protected)
            replay = set(_managed_names(dict.fromkeys(metadata.get('touched', ())), protected))
            known.update(intended)
            known.update(_managed_names(dict.fromkeys(metadata.get('removals', ())), protected))
            sweep_orphans = metadata.get('sweep_orphans') is True
    rows = _source_manifest(source, project, protected)
    current_names = {os.path.normcase(name) for name in rows}
    # normcase is a platform convention, not a filesystem capability check.
    # On case-insensitive POSIX mounts prove aliases from actual file identity.
    folded = {}
    for name in rows:
        folded.setdefault(name.casefold(), []).append(name)
    for name in known:
        if os.path.normcase(name) in current_names:
            continue
        for candidate in folded.get(name.casefold(), ()):
            try:
                if _project_child(source, name).samefile(_project_child(source, candidate)):
                    current_names.add(os.path.normcase(name))
                    break
            except OSError:
                pass  # No identity proof: retain the ordinary removal policy.
    removed = {name for name in known if os.path.normcase(name) not in current_names}
    changed = []
    # What the private copy holds, per source input. A kept private compiled
    # file is recorded as the game's own cache, never as the source's bytes,
    # so once its editable source is gone the source's bytecode replaces it.
    recorded = dict(rows)
    for name, row in rows.items():
        target = _managed_child(project, name, protected)
        if _preserve_private_script_cache(name, current_names) and target.is_file():
            # Even a newly compiled source checkout must not replace the
            # private game's stable names. Its engine merges this old cache
            # into the edited source when recompiling.
            recorded[name] = dict(kind='private-cache')
            continue
        # The owned shim is checked by content on every launch, including a
        # damaged private copy. Reinstalling identical bytes keeps its rpyc.
        if name == 'game/vnflight.rpy':
            differs = not target.is_file() or (source/name).read_bytes() != target.read_bytes()
        else:
            differs = old.get(name) != row
        if differs or name in replay:
            changed.append(name)
    needed = sum(rows[name]['size'] for name in changed if rows[name]['kind'] == 'copy')
    if shutil.disk_usage(project).free < needed + _SPACE_RESERVE:
        raise CredentialError('Insufficient free space for private writable inputs plus 512 MiB reserve')
    from .credentials import write_private_document
    metadata = dict(version=2, source=os.path.realpath(source), state='staging', files=old,
                    intended_files=recorded, removals=sorted(removed), touched=sorted(replay),
                    sweep_orphans=sweep_orphans)
    write_private_document(marker, metadata)
    # Staged files never include saves; interrupted refresh is replayed at the
    # next launch. A prior staging tree is private and safe to remove.
    stage = project.parent / ('.' + project.name + '-inputs')
    if stage.exists():
        if is_path_link(stage):
            raise CredentialError('Private staging path is a link')
        shutil.rmtree(stage)
    stage.mkdir()
    try:
        for name in changed:
            target = _project_child(stage, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source/name, target)
            _make_writable(target)  # A read-only source bit must not block the next refresh.
        if _source_manifest(source, project, protected) != rows:
            raise CredentialError('Source changed during materialization; retry after the update finishes')
        # The project itself changes from here on: only now are these files
        # touched. An attempt that stopped earlier left them as they were.
        write_private_document(marker, dict(metadata, touched=sorted(set(changed) | removed | replay)))
        for name in removed:
            if _preserve_private_script_cache(name, current_names):
                continue
            _remove_managed_file(_managed_child(project, name, protected))
        if sweep_orphans:
            # No record of earlier inputs (a fresh project, or one pruned with
            # its compiled scripts kept): Ren'Py loads a .rpyc whose script is
            # gone, so drop compiled files that no current source accounts for.
            for directory, subdirs, files in os.walk(project, onerror=_refuse_unreadable_directory):
                here = Path(directory).relative_to(project)
                subdirs[:] = [d for d in subdirs if _folded_parts(d) not in (('saves',), ('saves_backup',), ('cache',))
                              and refresh_may_manage((here / d).as_posix(), protected)]
                for filename in files:
                    if Path(filename).suffix.lower() not in ('.rpyc', '.rpymc'):
                        continue
                    relative = Path(directory, filename).relative_to(project).as_posix()
                    if (refresh_may_manage(relative, protected)
                            and os.path.normcase(relative) not in current_names
                            and not _preserve_private_script_cache(relative, current_names)):
                        _remove_managed_file(_managed_child(project, relative, protected))
        # Ren'Py recompiles edited scripts using the previous rpyc's statement
        # names. Removing that file would invalidate existing private saves.
        # A removed source must still remove generated bytecode, or the engine
        # would keep executing the removed script. Our shim owns no save state.
        for name in set(changed) | removed:
            if name.endswith('_ren.py'):
                compiled = name[:-7] + '.rpyc'
                if (name in removed and os.path.normcase(compiled) not in current_names
                        and not _preserve_private_script_cache(compiled, current_names)):
                    _remove_managed_file(_managed_child(project, compiled, protected))
                continue
            if _preserve_private_script_cache(name + 'c', current_names):
                continue
            if Path(name).suffix in ('.rpy', '.rpym', '.py'):
                compiled = name + 'c'
                if (os.path.normcase(compiled) not in current_names
                        or (name in rows and compiled not in changed)):
                    _remove_managed_file(_managed_child(project, compiled, protected))
        for name in changed:
            target = _managed_child(project, name, protected)
            if target.is_dir():
                # Only empty directories left by removed managed inputs may
                # become files. Never recursively delete game-created state.
                pending, directories = [target], []
                while pending:
                    directory = pending.pop()
                    if is_path_link(directory):
                        raise ValueError('Private project cleanup encountered a filesystem link')
                    directories.append(directory)
                    pending.extend(child for child in directory.iterdir() if child.is_dir())
                for directory in reversed(directories):
                    _project_child(project, directory.relative_to(project).as_posix()).rmdir()
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and not is_path_link(target):
                _make_writable(target)  # Copied read-only by an earlier refresh.
            _replace_private_file(_project_child(stage, name), target)
        write_private_document(marker, dict(version=2, source=os.path.realpath(source),
            state='complete', files=recorded))
        plan['materialization'] = dict(copied_bytes=needed,
            shared_bytes=sum(row['size'] for row in rows.values() if row['kind']=='asset'),
            refreshed_files=len(changed))
    finally:
        # A held staged file must not fail a finished refresh, nor hide why
        # an unfinished one failed. The next refresh removes the leftovers.
        shutil.rmtree(stage, ignore_errors=True)


def verify_plan_shim(plan, game_id, repository, *, materialized=False):
    from .lib import shim_status
    directory = (Path(plan['copy_project']) / 'game' if materialized and plan.get('copy_project')
                 else Path(plan['source_game_dir']))
    checked = shim_status(game_id, str(repository), install_root=directory.parent)
    if not checked.get('checked') or not checked.get('ok') or checked.get('unchecked'):
        raise CredentialError('Isolated launch requires a verified current shim at ' + str(directory) +
                              '; install the matching shim and adapters in this copy')
    plan['shim_verification'] = {'game_id': game_id, 'repository': str(repository)}
