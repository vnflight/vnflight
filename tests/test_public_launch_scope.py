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


@pytest.mark.parametrize('command,store', [('steam://run/owned',True), ('goggalaxy://launch/owned',True), ('"{}/Owned game/Game.exe"',False)])
def test_launch_identity_uses_exactly_one_channel(command, store, tmp_path):
    env={'VNFLIGHT_LAUNCH_ID':'owned','vnflight_slot_token':'private','PATH':'keep'}
    handoff = 'launch_file' if store else 'environment'
    if not store:
        (tmp_path/'Owned game').mkdir()
        (tmp_path/'Owned game'/'Game.exe').touch()
        command = command.format(tmp_path.as_posix())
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


def _local_autosave(folder, name="auto-1-LT1.save", *, metadata=None, raw=None):
    import hashlib
    import json
    path = folder / name
    owner = hashlib.sha256(b"earlier-slot").hexdigest()[:32]
    info = {"_vnf_owner": owner, "_renpy_version": [7, 2, 2, 491]}
    info.update(metadata or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("json", raw if raw is not None else json.dumps(info))
        archive.writestr("log", b"never deserialize")
    return path


@pytest.mark.parametrize("name", [
    "auto-2", "quick-1", "1-named_trip", "1-vnf" + "e"*32 + "_namedh_trip_" + "a"*32,
    "1-vnf" + "e"*32 + "_n" + "f"*32])
def test_pre_signing_mirror_from_an_earlier_slot_allows_plan_and_spawn(installation, tmp_path, name):
    source = Path(installation("earlier-slot")["source_game_dir"])
    mirror = _local_autosave(source / "saves", name + "-LT1.save")
    before = mirror.read_bytes(), mirror.stat().st_mtime_ns
    plan = installation("next")
    session = LaunchSession(tmp_path / "session.json", "one")
    started = []
    execution.execute_plan(plan, session, "one", lambda *_: (started.append(True), "no process"))
    assert started == [True]
    assert (mirror.read_bytes(), mirror.stat().st_mtime_ns) == before


@pytest.mark.parametrize("bad", [
    {"metadata": {"_vnf_owner": None}},
    {"metadata": {"_vnf_owner": "bad"}},
    {"metadata": {"_renpy_version": [7, 6, 0, 0]}},
    {"metadata": {"_renpy_version": [True, 1, 0, 0]}},
    {"raw": b"{"},
    {"raw": b'{"_vnf_owner":null,"_vnf_owner":"' + b'a'*32 + b'","_renpy_version":[7,2,2,491]}'},
    {"metadata": {"extra": "x" * 70000}},
    {"name": "quick-1-LT1.save", "metadata": {"_vnf_owner": None}},
    {"name": "1-named_trip-LT1.save", "metadata": {"_vnf_owner": None}},
    {"name": "1-vnfabc_named_trip-LT1.save"},
    {"name": "1-namedh_trip-LT1.save"},
    {"name": "quick-0-LT1.save"},
    {"name": "auto-copy-LT1.save"},
])
def test_one_tagged_mirror_never_excuses_a_second_unverified_file(installation, tmp_path, bad):
    plan = installation("slot")
    folder = Path(plan["source_game_dir"]) / "saves"
    _local_autosave(folder, "auto-2-LT1.save")
    other = _local_autosave(folder, **bad)
    before = other.read_bytes(), other.stat().st_mtime_ns
    with pytest.raises(CredentialError, match="unsigned_install_saves"):
        installation("next")
    session = LaunchSession(tmp_path / "session.json", "one")
    with pytest.raises(CredentialError, match="unsigned_install_saves"):
        execution.execute_plan(plan, session, "one", lambda *_: pytest.fail("unsafe spawn"))
    assert (other.read_bytes(), other.stat().st_mtime_ns) == before


def test_install_with_signing_support_still_protects_a_tagged_unsigned_file(installation):
    root = Path(installation("slot")["source_game_dir"]).parent
    _local_autosave(root / "game/saves")
    (root / "renpy").mkdir()
    (root / "renpy/savetoken.py").write_text("# owned engine shape marker")
    with pytest.raises(CredentialError, match="unsigned_install_saves"):
        installation("slot")
