"""Early environment isolation and store-launch refusal before replacement."""
import os
from pathlib import Path

import pytest

from vnflight.credentials import CredentialError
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


def test_store_refusal_preserves_running_game(launch_fixture):
    f = launch_fixture
    assert f.launch()[0]
    old = f.process
    f.game['launch_cmd'] = 'steam://rungameid/123'
    ok, reason, slot = f.launch(save_slot='private')
    assert not ok and 'isolated_launch' in reason
    assert old.poll() is None and len(f.spawns) == 1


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
    exe.touch()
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
    runtime.touch()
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
    roots = {str(Path(root).resolve()) for root in plan['adoption_roots']}
    assert {str(venv.parent.resolve()), str(base.parent.resolve())} <= roots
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


def test_bare_program_name_keeps_the_declared_custom_path(tmp_path):
    # A PATH-resolved program (no separator, no executable suffix) is not
    # a file under the project; its declared handoff still governs it.
    from vnflight.launch_isolation import classify_launch
    assert classify_launch('mygame --fullscreen', handoff='environment',
                           project_root=tmp_path)['kind'] == 'declared_custom'
    with pytest.raises(CredentialError, match='Unsupported launcher'):
        classify_launch('mygame', project_root=tmp_path)
