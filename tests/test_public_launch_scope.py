"""Public installed games are exclusive in-place launches, never game copies."""
import os
from pathlib import Path
import zipfile

import pytest

from vnflight.credentials import CredentialError
from vnflight import launch_execution as execution, launch_isolation as isolation
from test_launch_execution import installation, LaunchSession


def test_packaged_execute_never_materializes_an_install(installation, tmp_path, monkeypatch):
    plan = installation('one')
    source = Path(plan['source_game_dir'])
    archive = source/'archive.rpa'
    archive.write_bytes(b'owned stand-in archive')
    def no_copy(*args, **kwargs):
        pytest.fail('Installed games must not be copied or hardlinked')
    monkeypatch.setattr(isolation.shutil, 'copy2', no_copy)
    monkeypatch.setattr(isolation.os, 'link', no_copy)
    session = LaunchSession(tmp_path/'session.json', 'one')
    execution.execute_plan(plan, session, 'one', lambda *_:(None, 'owned no-spawn result'))
    assert not list((tmp_path/'one').rglob('*.rpa'))
    assert archive.read_bytes() == b'owned stand-in archive' and archive.stat().st_nlink == 1
    with pytest.raises(CredentialError, match='no private project'):
        execution.remove_private_storage(tmp_path/'one', project_only=True)
    assert (tmp_path/'one/.vnflight-storage.json').exists()


@pytest.mark.parametrize('signed', [False, True])
def test_token_startup_preflight_is_read_only(installation, tmp_path, signed):
    plan = installation('one')
    source = Path(plan['source_game_dir'])
    (source.parent/'renpy').mkdir()
    (source.parent/'renpy/savetoken.py').write_text('# owned engine shape marker')
    save = source/'saves/checkpoint.save'
    with zipfile.ZipFile(save, 'w') as archive:
        archive.writestr('log', b'never deserialize')
        if signed:
            archive.writestr('signatures', b'owned signature marker')
    before = save.read_bytes(), save.stat().st_mtime_ns
    session = LaunchSession(tmp_path/'session.json', 'one')
    if signed:
        execution.execute_plan(plan, session, 'one', lambda *_:(None, 'not started'))
    else:
        with pytest.raises(CredentialError, match='unsigned_install_saves'):
            installation('two')
        # Catch a save appearing after planning as well, before spawn.
        with pytest.raises(CredentialError, match='unsigned_install_saves'):
            execution.execute_plan(plan, session, 'one', lambda *_:pytest.fail('unsafe spawn'))
    assert (save.read_bytes(), save.stat().st_mtime_ns) == before
    assert not execution.list_claims()


def test_storage_root_environment_cannot_redirect_existing_slots(installation, tmp_path, monkeypatch):
    original = installation('existing')
    monkeypatch.setenv('VNFLIGHT_STORAGE_ROOT', str(tmp_path/'obsolete-root'))
    assert installation('existing') == original


@pytest.mark.parametrize('version,signing', [('7.5.2',False),('7.6.0',True),('8.0.3',False),('8.1.0',True)])
def test_signing_metadata_without_importing_engine(tmp_path, version, signing):
    engine = tmp_path/'renpy'
    engine.mkdir()
    (engine/'vc_version.py').write_text('version = '+repr(version)+'\nraise Exception("never execute")')
    assert isolation.engine_save_signing(tmp_path) is signing


@pytest.mark.parametrize('packaging', ['savetoken.pyo','__pycache__/savetoken.cpython-312.pyc','unknown.bin'])
def test_unknown_or_compiled_packaging_checks_unsigned_saves(tmp_path, packaging):
    engine = tmp_path/'renpy'/packaging
    engine.parent.mkdir(parents=True)
    engine.write_bytes(b'never deserialize')
    local = tmp_path/'game/saves'
    local.mkdir(parents=True)
    with zipfile.ZipFile(local/'owned.save','w') as save:
        save.writestr('log',b'owned')
    with pytest.raises(CredentialError,match='unsigned_install_saves'):
        isolation.preflight_packaged_saves(tmp_path)


@pytest.mark.parametrize('suffix', ['.pyc', '.pyo', '/__pycache__'])
def test_compiled_pre_signing_engine_does_not_refuse_unsigned_saves(tmp_path, suffix):
    engine=tmp_path/'renpy'
    path=engine/('__pycache__/__init__.cpython-312.pyc' if suffix.startswith('/') else '__init__'+suffix)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'engine presence only; never execute')
    assert isolation.engine_save_signing(tmp_path) is False
    (engine/'savetoken.pyo').write_bytes(b'engine presence only')
    assert isolation.engine_save_signing(tmp_path) is True


@pytest.mark.parametrize('command,store', [('steam://run/owned',True), ('goggalaxy://launch/owned',True), ('"C:/Owned game/Game.exe"',False)])
def test_launch_identity_uses_exactly_one_channel(command, store):
    env={'VNFLIGHT_LAUNCH_ID':'owned','vnflight_slot_token':'private','PATH':'keep'}
    handoff = 'launch_file' if store else 'environment'
    assert isolation.launch_channel(command, handoff=handoff)==dict(launch_file=store,environment=not store)
    result=isolation.launch_environment(command,env,handoff=handoff)
    assert result==({'PATH':'keep'} if store else env)
    assert env['VNFLIGHT_LAUNCH_ID']=='owned'


@pytest.mark.parametrize('command', ['steam://run/owned', 'goggalaxy://launch/owned'])
def test_store_spawn_strips_identity_added_after_planning(installation, tmp_path, command):
    plan=isolation.plan_launch(command, project_root=tmp_path, install_root=tmp_path/'install')
    plan['environment'].update(VNFLIGHT_LAUNCH_ID='late-identity', VNFLIGHT_SLOT_TOKEN='late-secret', PATH='keep')
    session=LaunchSession(tmp_path/'session.json','store')
    observed=[]
    def spawn(argv,env):
        observed.append(env)
        return None,'owned no-spawn result'
    execution.execute_plan(plan,session,'store',spawn)
    assert observed==[{'PATH':'keep'}]
    assert not execution.list_claims()
