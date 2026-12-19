"""Early environment isolation and store-launch refusal before replacement."""
import os
import shutil
import sys
from pathlib import Path

import pytest

from vnflight.credentials import CredentialError
from vnflight import launch_isolation
from vnflight.launch_isolation import isolated_launch_command, materialize_plan, plan_launch
from test_session_launch import launch_fixture, running_bridge, sleepers


def test_store_isolation_requires_explicit_shipped_runtime():
    with pytest.raises(CredentialError, match='shipped executable'):
        isolated_launch_command('steam://rungameid/123')
    assert isolated_launch_command('steam://rungameid/123', '"C:/Game/Game.exe"') == '"C:/Game/Game.exe"'


@pytest.mark.parametrize('name', ['Owned Story', 'A Long Owned Title', 'OWN', 'Owned'])
@pytest.mark.parametrize('handoff', [None, 'launch_file'])
def test_packaged_launch_plan_preserves_slot_and_strips_executable_quotes(tmp_path, name, handoff):
    exe = tmp_path / 'Owned Games' / (name + '.exe')
    (exe.parent / 'game').mkdir(parents=True)
    exe.touch()
    plan = plan_launch('steam://rungameid/1', configured='"' + str(exe) + '"',
        handoff=handoff, save_slot='owned', project_container=tmp_path / 'private',
        multipersistent_directory=tmp_path / 'multipersistent')
    assert plan['parts'][0] == str(exe)
    assert plan['parts'][1:] == ['--savedir', str(tmp_path / 'private' / 'primary')]
    assert 'copy_project' not in plan and 'project' not in plan['storage_roots']
    assert plan['environment']['VNFLIGHT_SAVE_SLOT'] == 'owned'
    assert plan['save_isolation'] == 'slot_exclusive' and not plan['concurrent_safe']
    assert plan['environment']['RENPY_PATH_TO_SAVES'] == str(tmp_path / 'private' / 'primary')
    assert not (tmp_path / 'private').exists()


def test_sdk_plan_copies_inputs_without_importing_player_saves(tmp_path):
    source = tmp_path / 'Owned Project'
    (source / 'game' / 'saves').mkdir(parents=True)
    marker = source / 'game' / 'saves' / 'persistent'
    marker.write_bytes(b'player data')
    executable = tmp_path/'renpy.exe'
    executable.touch()
    plan = plan_launch('"' + str(executable) + '" "' + str(source) + '"', save_slot='owned', handoff='environment',
        project_container=tmp_path / 'private', multipersistent_directory=tmp_path / 'multipersistent')
    assert plan['save_isolation'] == 'full' and plan['concurrent_safe']
    assert 'VNFLIGHT_SAVE_SLOT' not in plan['environment']
    assert Path(plan['parts'][1]) / 'game' / 'saves' == Path(plan['save_root'])
    assert 'RENPY_SEARCHPATH' not in plan['environment']
    (source/'game/script.rpy').write_text('label start: pass')
    materialize_plan(plan)
    assert (Path(plan['copy_project'])/'game/script.rpy').exists()
    assert not (Path(plan['copy_project'])/'game/saves/persistent').exists()
    assert marker.read_bytes() == b'player data'


@pytest.mark.parametrize('extra', [0, 1])
def test_a_private_save_folder_too_long_for_windows_is_refused_at_planning(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)  # The Windows rule, on any host.
    source = tmp_path / 'probe'
    (source / 'game').mkdir(parents=True)
    executable = tmp_path / 'renpy.exe'
    executable.touch()
    # The engine writes <saves>/sync/persistent.<seconds>.tmp: 259 characters
    # fit, 260 do not.
    base = tmp_path / 'private'
    fixed = len(str(base / 'x' / 'probe' / 'game' / 'saves' / 'sync' / 'persistent.0000000000.tmp')) - 1
    container = base / ('d' * (259 - fixed + extra))

    def plan():
        return plan_launch('"' + str(executable) + '" "' + str(source) + '"', save_slot='owned',
                           handoff='environment', project_container=container,
                           multipersistent_directory=tmp_path / 'multipersistent')
    if not extra:
        assert plan()['save_isolation'] == 'full'
        return
    with pytest.raises(CredentialError) as refused:
        plan()
    message = str(refused.value)
    assert 'too long for Windows' in message and 'paths of 260 characters' in message, message
    assert 'VNFLIGHT_DATA_DIR' in message and 'shorter by at least 1,' in message, message
    assert not base.exists()  # Refused before anything was created.


@pytest.mark.parametrize('extra', [0, 1])
def test_a_store_slot_folder_is_budgeted_for_its_own_persistent_file(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)  # The Windows rule, on any host.
    # A store install keeps only its slot folder as a save location: the
    # engine's persistent file goes there, not into a sync folder below it.
    exe = tmp_path / 'Owned' / 'Owned.exe'
    (exe.parent / 'game').mkdir(parents=True)
    exe.touch()
    base = tmp_path / 'private'
    fixed = len(str(base / 'x' / 'primary' / 'vnflight' / 'owned' / 'persistent.0000000000.tmp')) - 1
    container = base / ('d' * (259 - fixed + extra))

    def plan():
        return plan_launch('steam://rungameid/1', configured='"' + str(exe) + '"', save_slot='owned',
                           project_container=container, multipersistent_directory=tmp_path / 'multipersistent')
    if not extra:
        assert plan()['save_isolation'] == 'slot_exclusive'
        return
    with pytest.raises(CredentialError, match='paths of 260 characters'):
        plan()
    assert not base.exists()


def test_a_store_save_slot_launch_keeps_shared_saves_and_says_so(launch_fixture):
    # A store client cannot be handed private storage; without an
    # isolated_launch the save slot names the owner of shared saves.
    f = launch_fixture
    f.game['launch_cmd'] = 'steam://rungameid/123'
    ok, message, slot = f.launch(save_slot='private')
    assert ok and "cannot be isolated" in message and "'private'" in message


@pytest.mark.parametrize('handoff', [None, 'launch_file'])
def test_store_override_gets_early_private_environment(launch_fixture, monkeypatch, handoff):
    f = launch_fixture
    f.game.update(launch_cmd='steam://rungameid/123', isolated_launch='"' + str(f.install/'fixture.exe') + '"')
    f.game['handoff'] = handoff
    monkeypatch.setenv('RENPY_MULTIPERSISTENT', 'player')
    ok, reason, slot = f.launch(save_slot='private')
    assert ok, reason
    env = f.spawns[0]['environment']
    assert env['RENPY_MULTIPERSISTENT'] != 'player'
    assert Path(env['RENPY_MULTIPERSISTENT']).is_dir()
    assert env['VNFLIGHT_SAVE_SLOT'] == 'private'
    assert os.environ['RENPY_MULTIPERSISTENT'] == 'player'


def test_unverified_packaged_isolation_refuses_before_replacing(launch_fixture, monkeypatch):
    from vnflight import lib
    assert launch_fixture.launch()[0]
    old = launch_fixture.process
    monkeypatch.setattr(lib, 'shim_status', lambda *a, **kw: dict(checked=False, ok=True))
    with pytest.raises(CredentialError, match='verified current shim'):
        launch_fixture.launch(save_slot='private')
    assert old.poll() is None and len(launch_fixture.spawns) == 1


@pytest.mark.parametrize('sdk', [False, True])
def test_shared_searchpath_is_refused_before_creating_storage(tmp_path, sdk):
    source = tmp_path / 'game-source'
    (source / 'game').mkdir(parents=True)
    command = '"' + str(source/'run.exe') + '"'
    if sdk:
        command += ' "' + str(source) + '"'
    with pytest.raises(CredentialError, match='RENPY_SEARCHPATH'):
        plan_launch(command, save_slot='test', environment={'RENPY_SEARCHPATH':str(source/'game')},
            project_container=tmp_path/'private', multipersistent_directory=tmp_path/'private/mp')
    assert not (tmp_path/'private').exists()


@pytest.mark.parametrize('command', [
    'steam -applaunch 123', 'steam.exe -applaunch 123',
    'xdg-open steam://run/123', 'lutris:rungame/x',
    '"C:/Games/GalaxyClient.exe" /command=runGame',
    'steam://run/123 unexpected', 'steam.sh -applaunch 123',
    'steam.bat -applaunch 123', 'env X=1 steam -applaunch 123',
    'cmd /c start steam://run/123', 'explorer.exe steam://run/123',
    'rundll32 url.dll,FileProtocolHandler steam://run/123',
    'gio open steam://run/123', 'sh -c "steam -applaunch 123"',
    'flatpak run com.valvesoftware.Steam', 'Heroic.AppImage'])
def test_unsupported_launcher_cannot_receive_identity(command):
    from vnflight.launch_isolation import launch_channel
    # A launcher path that does not exist here is refused as not found.
    with pytest.raises(CredentialError, match='Unsupported launcher|Launch executable not found'):
        launch_channel(command)


@pytest.mark.parametrize('name', ['open.exe', 'heroic.exe', 'Lutris.exe'])
def test_existing_game_executable_can_have_a_launcher_like_name(tmp_path, name):
    from vnflight.launch_isolation import launch_channel
    executable = tmp_path / name
    executable.touch()
    (tmp_path / 'game').mkdir()
    assert launch_channel('"' + str(executable) + '"')['environment']


@pytest.mark.parametrize('command', ['VN-2:Game.exe', 'heroic:game', 'itch:game', 'steam:123'])
def test_unrecognised_scheme_cannot_receive_identity(command):
    from vnflight.launch_isolation import launch_channel
    with pytest.raises(CredentialError):
        launch_channel(command)


def test_store_opener_environment_stays_scrubbed(monkeypatch):
    from vnflight import lib
    captured=[]
    monkeypatch.setattr(lib.subprocess, 'Popen', lambda cmd, **kw:
        captured.append(kw['env']) or type('Process', (), {'pid':123})())
    assert lib._launch_subprocess(['xdg-open','steam://run/123'], enable_shim=False,
        environment={'VNFLIGHT_ENABLED':'1','VNFLIGHT_SLOT_TOKEN':'placeholder','PATH':'kept'})[0] == 123
    assert captured == [{'PATH':'kept'}]


@pytest.mark.parametrize('name', ['open', 'lutris', 'heroic'])
def test_existing_dispatcher_is_not_a_shipped_game(tmp_path, name):
    from vnflight.launch_isolation import launch_channel
    executable = tmp_path / name
    executable.touch()
    with pytest.raises(CredentialError):
        launch_channel('"' + str(executable) + '" --launch game')


def test_relative_native_path_and_colon_arguments_use_project_root(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    (root / 'game').mkdir(parents=True)
    (root / 'Game.exe').touch()
    monkeypatch.chdir(tmp_path)
    plan = plan_launch('Game.exe lang:en file:data steam://argument', project_root=root)
    assert plan['handoff'] == 'environment'
    assert plan['parts'][1:] == ['lang:en', 'file:data', 'steam://argument']


def test_configured_handoff_is_validated_and_reaches_discovery(tmp_path):
    import json
    from vnflight.lib import discover_games
    (tmp_path / 'CustomRuntime.exe').touch()
    (tmp_path / 'vnflight.json').write_text(json.dumps({'games': {'owned': {
        'launch': 'CustomRuntime.exe', 'handoff': 'environment'}}}), encoding='utf-8')
    game = next(game for game in discover_games(str(tmp_path)) if game['id'] == 'owned')
    assert game['handoff'] == 'environment'
    assert plan_launch(game['launch_cmd'], handoff=game['handoff'], project_root=tmp_path)['handoff'] == 'environment'
    with pytest.raises(CredentialError):
        plan_launch('steam://run/1', handoff='environment')
    with pytest.raises(CredentialError):
        plan_launch('Game.exe', handoff='launch_file')


@pytest.mark.parametrize('name', ['wscript', 'cscript', 'conhost', 'wsl', 'wine', 'legendary', 'itch.exe'])
def test_unconfigured_non_native_program_cannot_receive_credentials(tmp_path, name):
    executable = tmp_path / name
    executable.touch()
    with pytest.raises(CredentialError, match='Unsupported launcher'):
        plan_launch('"' + str(executable) + '" anything', project_root=tmp_path)


@pytest.mark.parametrize('folder', ['game', 'renpy'])
@pytest.mark.parametrize('command', ['cmd /c start steam://run/1', 'steam -applaunch 1', 'powershell -c anything'])
@pytest.mark.parametrize('isolated', [False, True])
def test_native_directory_does_not_authorize_a_path_launcher(tmp_path, folder, command, isolated):
    (tmp_path / folder).mkdir()
    args = dict(project_root=tmp_path)
    if isolated:
        args.update(configured=command, save_slot='owned',
                    multipersistent_directory=tmp_path/'mp')
    with pytest.raises(CredentialError, match='Unsupported launcher'):
        plan_launch('steam://run/1' if isolated else command, **args)
    assert not (tmp_path/'mp').exists()


@pytest.mark.parametrize('url', ['heroic://launch/game', 'itch://games/1', 'steam://rungameid/1',
                               'goggalaxy://launchGame/1', 'com.epicgames.launcher://game'])
@pytest.mark.parametrize('quote', ['', '"', "'"])
def test_private_slots_never_use_store_handoff(tmp_path, url, quote):
    selected = quote + url + quote
    for alternative in (None, selected):
        with pytest.raises(CredentialError, match='shipped executable'):
            plan_launch(selected, configured=alternative, save_slot='owned',
                        multipersistent_directory=tmp_path/'mp', project_root=tmp_path)
    assert not (tmp_path/'mp').exists()


def test_launch_entries_have_independent_handoffs_and_resolved_program(tmp_path):
    exe = tmp_path/'custom.app/Contents/MacOS/game'
    exe.parent.mkdir(parents=True)
    shutil.copyfile(sys.executable, exe)
    with pytest.raises(CredentialError, match='handoff'):
        plan_launch('ignored', configured=str(exe.relative_to(tmp_path)), handoff='environment',
                    save_slot='owned', multipersistent_directory=tmp_path/'mp', project_root=tmp_path)
    plan = plan_launch('steam://rungameid/1', configured=str(exe.relative_to(tmp_path)),
                       handoff='launch_file', isolated_handoff='environment', save_slot='owned',
                       multipersistent_directory=tmp_path/'mp', project_root=tmp_path)
    assert plan['parts'][0] == str(exe)
    assert plan['handoff'] == 'environment'
    with pytest.raises(CredentialError, match='existing shipped executable'):
        plan_launch('missing.exe', handoff='environment', save_slot='owned',
                    multipersistent_directory=tmp_path/'mp', project_root=tmp_path)


@pytest.mark.parametrize('name,allowed', [
    ('Game.exe', True), ('Game.EXE', True), ('run.py', True), ('run.PY', True),
    ('start.bat', False), ('start.CMD', False), ('Game.lnk', False),
    ('Game.url', False), ('run.ps1', False), ('unknown.bin', False),
    ('renpy.sh', os.name == 'posix'), ('renpy', os.name == 'posix'),
])
def test_inferred_launch_requires_a_supported_runtime_type(tmp_path, name, allowed):
    """A game directory is not proof that an arbitrary file runs the game."""
    (tmp_path/'game').mkdir()
    runtime = tmp_path/name
    runtime.touch()
    if os.name == 'posix':
        runtime.chmod(0o700)
    for isolated in (False, True):
        args = dict(project_root=tmp_path)
        if isolated:
            args.update(configured=name, save_slot='owned', multipersistent_directory=tmp_path/'mp')
        if allowed:
            plan = plan_launch(name, **args)
            assert plan['handoff'] == 'environment'
        else:
            with pytest.raises(CredentialError, match='Unsupported launcher'):
                plan_launch(name, **args)
    assert not (tmp_path/'mp').exists()


@pytest.mark.parametrize('arguments', [
    '/c start steam://run/1', '"STEAM://run/1"', '--open=heroic://launch/game',
    'itch://games/1', 'com.epicgames.launcher://apps/game', 'file:///game.exe',
    '"start steam://run/1"', 'steam:rungameid/1', '"start;steam://run/1"',
])
def test_private_launch_refuses_protocol_arguments_even_when_declared(tmp_path, arguments):
    runtime = tmp_path/'custom.exe'
    runtime.touch()
    command = '"' + str(runtime) + '" ' + arguments
    for configured in (None, command):
        with pytest.raises(CredentialError, match='protocol URLs'):
            plan_launch(command, configured=configured, handoff='environment',
                        isolated_handoff='environment', save_slot='owned',
                        project_root=tmp_path, multipersistent_directory=tmp_path/'mp')
    assert not (tmp_path/'mp').exists()


def test_declared_custom_private_launch_preserves_non_url_arguments(tmp_path):
    runtime = tmp_path/'custom.runtime'
    shutil.copyfile(sys.executable, runtime)
    plan = plan_launch('"' + str(runtime) + '" lang:en file:data',
                       handoff='environment', save_slot='owned', project_root=tmp_path,
                       multipersistent_directory=tmp_path/'mp')
    assert plan['handoff'] == 'environment'
    assert plan['parts'][:3] == [str(runtime), 'lang:en', 'file:data']


def test_store_url_suffix_never_selects_python_runtime(tmp_path):
    from vnflight.lib import _parse_launch_cmd
    for suffix in ('.py', '.PY'):
        command = 'steam://run/owned' + suffix
        plan = plan_launch(command, project_root=tmp_path)
        assert plan['handoff'] == 'launch_file'
        assert plan['parts'] == _parse_launch_cmd(command)


def test_python_venv_launch_keeps_environment_and_admits_base_interpreter(tmp_path, monkeypatch):
    import sys
    source = tmp_path / 'owned'
    (source / 'game').mkdir(parents=True)
    script = source / 'run.py'
    script.touch()
    venv = tmp_path / 'venv' / 'Scripts' / 'python.exe'
    base = tmp_path / 'base' / 'python.exe'
    for executable in (venv, base):
        executable.parent.mkdir(parents=True)
        executable.touch()
    monkeypatch.setattr(sys, 'executable', str(venv))
    monkeypatch.setattr(sys, '_base_executable', str(base))
    plan = plan_launch('"' + str(script) + '"', handoff='environment', save_slot='agent',
        project_root=source, multipersistent_directory=tmp_path/'private'/'mp')
    assert plan['parts'][:2] == [str(venv), str(script)]
    assert 'adoption_roots' not in plan  # Adoption is by launch ID, not folder.
    assert plan['census_scopes'] == [
        dict(roots=[str(source.resolve())], project=None),
        dict(roots=[str(venv.parent.resolve()), str(base.parent.resolve())], project=str(script))]


@pytest.mark.parametrize('command', ['C:/nonexistent/fake.exe', 'missing/Game.exe --arg',
                                     '"C:/My Games/x/Game.exe" "C:/My Games/x"'])
def test_missing_executable_is_reported_as_not_found(tmp_path, command):
    # A typo used to read "Unsupported launcher command.
    # Configure handoff=environment ...", and following that hint only then
    # revealed "executable not found".
    from vnflight.launch_isolation import classify_launch
    with pytest.raises(CredentialError, match="Launch executable not found: '.*Game.exe'|"
                                              "Launch executable not found: '.*fake.exe'"):
        classify_launch(command, project_root=tmp_path)


def test_bare_program_name_keeps_the_declared_custom_path(tmp_path, monkeypatch):
    # A PATH-resolved program (no separator, no executable suffix) is not
    # a file under the project; its declared handoff still governs it.
    from vnflight.launch_isolation import classify_launch
    on_path = tmp_path / 'bin'
    on_path.mkdir()
    program = on_path / ('mygame.exe' if os.name == 'nt' else 'mygame')
    program.touch()
    program.chmod(0o755)
    monkeypatch.setenv('PATH', str(on_path))
    project = tmp_path / 'project'
    project.mkdir()
    assert classify_launch('mygame --fullscreen', handoff='environment',
                           project_root=project)['kind'] == 'declared_custom'
    with pytest.raises(CredentialError, match='Unsupported launcher'):
        classify_launch('mygame', project_root=tmp_path)


@pytest.mark.parametrize('command', ['bin/gone.exe', r'bin\gone.exe', '{root}/bin/gone.exe', 'missing-launch-command', 'run.py'])
def test_declared_environment_handoff_needs_an_executable_that_exists(tmp_path, monkeypatch, command):
    # Checked at preflight, before a replacement launch stops a running game:
    # a relative or absolute path names a file, a bare name resolves on PATH,
    # and a script exists in the project root the interpreter opens it from.
    from vnflight.launch_isolation import classify_launch
    on_path = tmp_path / 'bin-on-path'
    on_path.mkdir()
    (on_path / 'run.py').touch()
    monkeypatch.setenv('PATH', str(on_path))
    project = tmp_path / 'project'
    project.mkdir()
    with pytest.raises(CredentialError, match='not found'):
        classify_launch(command.format(root=project.as_posix()), handoff='environment', project_root=project)


def test_a_program_found_on_path_is_the_file_the_spawn_runs(tmp_path, monkeypatch):
    # Preflight found a bare name on PATH as a batch file (PATHEXT on
    # Windows); the spawn ran the bare name, which Windows CreateProcess
    # cannot find, after a replacement launch had already stopped the
    # running game. The plan now runs the very file preflight found.
    import shutil
    import subprocess
    import time
    from vnflight import lib
    on_path = tmp_path / 'bin-on-path'
    on_path.mkdir()
    marker = tmp_path / 'started.txt'
    if os.name == 'nt':
        program = on_path / 'owned-path-wrapper.cmd'
        program.write_bytes(b'@echo started> "%~1"\r\n')
        monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD')
    else:
        program = on_path / 'owned-path-wrapper'
        program.write_text('#!/bin/sh\necho started > "$1"\n', encoding='utf-8')
        program.chmod(0o755)
    monkeypatch.setenv('PATH', str(on_path) + os.pathsep + os.environ.get('PATH', ''))
    project = tmp_path / 'project'
    project.mkdir()
    plan = plan_launch('owned-path-wrapper "{}"'.format(marker), environment={}, project_root=project,
                       handoff='environment')
    assert plan['parts'] == [os.path.abspath(shutil.which('owned-path-wrapper')), str(marker)]
    held = []
    pid, error = lib._launch_subprocess(plan['parts'], cwd=str(project), environment=dict(os.environ),
                                        retain=held)
    assert pid and not error, error
    try:
        held[0].wait(timeout=30)
    except subprocess.TimeoutExpired:
        held[0].kill()  # The exact wrapper this test started.
        raise
    assert marker.read_text().strip() == 'started'


def test_a_path_program_windows_cannot_start_is_refused_at_preflight(tmp_path, monkeypatch):
    # A PATHEXT type such as .vbs runs only through a shell association,
    # which a direct spawn never uses: refused before anything is stopped.
    from vnflight.launch_isolation import classify_launch
    on_path = tmp_path / 'bin-on-path'
    on_path.mkdir()
    program = on_path / 'owned-helper.vbs'
    program.write_text('WScript.Quit 0\n', encoding='utf-8')
    program.chmod(0o755)
    monkeypatch.setenv('PATH', str(on_path))
    monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD;.VBS')
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)
    project = tmp_path / 'project'
    project.mkdir()
    with pytest.raises(CredentialError, match='Windows cannot start'):
        classify_launch('owned-helper.vbs', handoff='environment', project_root=project)


@pytest.mark.parametrize('explicit_path', [False, True])
def test_windows_rejects_a_nonlaunchable_project_file_before_replacement(tmp_path, monkeypatch, explicit_path):
    target = tmp_path / 'notes.txt'
    target.write_text('fixture')
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)
    with pytest.raises(CredentialError, match='Windows cannot start'):
        plan_launch(str(target) if explicit_path else target.name, project_root=tmp_path,
                    environment={}, handoff='environment')


# A raw DOS .com image is as unstartable on 64-bit Windows as a text file.
_NOT_PROGRAM_IMAGES = [('invalid.exe', b'fixture, not an exe'), ('invalid.com', bytes([0xB4, 0x4C, 0xCD, 0x21]))]


# A Ren'Py layout's .exe is inferred as the game without a declared handoff.
@pytest.mark.parametrize('name, contents, named, handoff', [
    case + where for case in _NOT_PROGRAM_IMAGES
    for where in [('path', 'environment'), ('project', 'environment'), ('on_path', 'environment')]
] + [_NOT_PROGRAM_IMAGES[0] + where for where in [('path', None), ('project', None)]])
def test_windows_refuses_a_target_that_is_no_program_image_before_replacement(
        tmp_path, monkeypatch, name, contents, named, handoff):
    # A text file named invalid.exe passed preflight on its suffix alone: a
    # replacement launch stopped the running game, then Windows refused the
    # spawn (error 216). Whatever its suffix, a target that is not a script
    # for an interpreter must be a program image, named or found on PATH.
    from vnflight.launch_isolation import classify_launch
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)  # The Windows rule, on any host.
    project = tmp_path / 'project'
    (project / 'game').mkdir(parents=True)  # A Ren'Py layout: inferred as the game's executable.
    folder = tmp_path / 'bin-on-path' if named == 'on_path' else project
    folder.mkdir(exist_ok=True)
    target = folder / name
    target.write_bytes(contents)
    target.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path / 'bin-on-path'))
    monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD')
    with pytest.raises(CredentialError, match='Windows cannot start') as refused:
        classify_launch(str(target) if named == 'path' else name, handoff=handoff, project_root=project)
    assert str(target) in str(refused.value)


# On PATH a Windows lookup finds only PATHEXT names; a script runs from the project.
@pytest.mark.parametrize('name, on_path', [
    (name, False) for name in ['Game.exe', 'Game.com', 'Game', 'Game.bin', 'run.bat', 'run.cmd', 'run.py']
] + [(name, True) for name in ['Game.exe', 'Game.com', 'run.bat', 'run.cmd']])
def test_windows_asks_the_file_whether_it_is_a_program_unless_an_interpreter_runs_it(
        tmp_path, monkeypatch, name, on_path):
    # One check for every suffix: only a script handed to its interpreter
    # (Python, or cmd.exe for a batch file) is admitted without being a
    # program image.
    from vnflight.launch_isolation import classify_launch
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)
    asked = []
    monkeypatch.setattr(launch_isolation, '_windows_program_image', lambda path: asked.append(Path(path)) or True)
    project = tmp_path / 'project'
    project.mkdir()
    folder = tmp_path / 'bin-on-path'
    folder.mkdir()
    target = (folder if on_path else project) / name
    target.write_text('stand-in', encoding='utf-8')
    target.chmod(0o755)
    monkeypatch.setenv('PATH', str(folder))
    monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD')
    classify_launch(name if on_path else str(target), handoff='environment', project_root=project)
    interpreted = name.endswith(('.bat', '.cmd', '.py'))
    assert [path.resolve() for path in asked] == ([] if interpreted else [target.resolve()])


@pytest.mark.parametrize('name', ['Demo.sh', 'Demo', 'Demo.exe', 'run.py'])
def test_posix_asks_the_file_for_execute_permission_unless_an_interpreter_runs_it(tmp_path, monkeypatch, name):
    # The same one resolved-target check as on Windows: only a Python script,
    # which the spawn hands to this interpreter, needs no execute permission.
    from vnflight.launch_isolation import classify_launch
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', False)  # The POSIX rule, on any host.
    asked = []
    monkeypatch.setattr(launch_isolation, '_posix_executable', lambda path: asked.append(Path(path)) or False)
    project = tmp_path / 'project'
    (project / 'game').mkdir(parents=True)
    target = project / name
    target.write_text('stand-in', encoding='utf-8')
    if name.endswith('.py'):
        assert classify_launch(str(target), project_root=project)['kind'] == 'native_executable'
        assert asked == []
        return
    with pytest.raises(CredentialError, match='execute permission'):
        classify_launch(str(target), handoff='environment', project_root=project)
    assert target in asked


def test_a_real_program_image_passes_under_any_name(tmp_path):
    # This host's own Python, renamed as a game executable and as a .com:
    # on Windows the real image check admits it, elsewhere no check applies.
    from vnflight.launch_isolation import classify_launch, _windows_program_image
    assert _windows_program_image(sys.executable) == (os.name == 'nt')
    for name in ('Game.exe', 'Game.com', 'Game.bin'):
        target = tmp_path / name
        shutil.copyfile(sys.executable, target)
        assert classify_launch(str(target), handoff='environment', project_root=tmp_path)['program'] is None


def test_a_real_program_with_an_unusual_suffix_is_planned_and_starts(tmp_path):
    # A copy of a real program (cmd.exe on Windows, sh elsewhere) named
    # game.bin passes preflight and is the file the spawn starts.
    import subprocess
    from vnflight import lib
    project = tmp_path / 'project'
    project.mkdir()
    program = project / 'game.bin'
    marker = tmp_path / 'started.txt'
    if os.name == 'nt':
        shutil.copyfile(os.path.join(os.environ['SystemRoot'], 'System32', 'cmd.exe'), program)
        command = '"{}" /c echo started> "{}"'.format(program, marker)
    else:
        shutil.copyfile(shutil.which('sh'), program)
        command = '"{}" -c "echo started > \\"$0\\"" "{}"'.format(program, marker)
    program.chmod(0o755)
    plan = plan_launch(command, environment={}, project_root=project, handoff='environment')
    assert plan['parts'][0] == str(program)
    held = []
    pid, error = lib._launch_subprocess(plan['parts'], cwd=str(project), environment=dict(os.environ),
                                        retain=held)
    assert pid and not error, error
    try:
        held[0].wait(timeout=30)
    except subprocess.TimeoutExpired:
        held[0].kill()  # The exact program this test started.
        raise
    assert marker.read_text().strip() == 'started'


@pytest.mark.parametrize('found', ['testgame.py', 'testgame.PY', 'testgame.bat', 'testgame.cmd', 'testgame.vbs'])
def test_the_file_found_through_pathext_decides_the_plan(tmp_path, monkeypatch, found):
    # One resolved file drives the check, the interpreter and the argv:
    # a script found on PATH is refused (scripts run only from the project),
    # a batch file runs as found, other PATHEXT types are no program.
    import shutil
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)
    on_path = tmp_path / 'bin-on-path'
    on_path.mkdir()
    program = on_path / found
    program.write_text('rem fixture', encoding='utf-8')
    program.chmod(0o755)
    monkeypatch.setenv('PATH', str(on_path))
    monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD;.PY;.VBS')
    if os.name != 'nt':  # The Windows PATHEXT lookup, where shutil.which has none.
        lookup = shutil.which
        monkeypatch.setattr(shutil, 'which', lambda name, *a, **kw: (
            str(program) if name == 'testgame' else lookup(name, *a, **kw)))
    project = tmp_path / 'project'
    project.mkdir()

    def plan():
        return plan_launch('testgame', environment={}, project_root=project, handoff='environment')
    suffix = Path(found).suffix.lower()
    if suffix in ('.py', '.vbs'):
        with pytest.raises(CredentialError, match='Python script' if suffix == '.py' else 'Windows cannot start'):
            plan()
        return
    found_path = os.path.abspath(shutil.which('testgame'))
    assert os.path.normcase(found_path) == os.path.normcase(str(program))
    assert plan()['parts'] == [found_path]
