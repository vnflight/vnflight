"""A save store with a location the game added: vnflight checks only its own write."""
from pathlib import Path
import shutil
from types import SimpleNamespace as NS
import zipfile

import pytest

from test_inventory_save_writes import system
from test_shim_static import load_shim_functions


class CopyingLocation:
    """A game-added location that copies the engine's first written file."""

    def __init__(self, root, use_writer=False):
        self.root = root
        self.use_writer = use_writer

    def target(self, slot):
        # The fixture's rename guard admits only ".v" staging names.
        return str(self.root / (".v" + slot + "-cloud.save"))

    def save(self, slot, record):
        if self.use_writer:
            record.write_file(self.target(slot))
        else:
            shutil.copyfile(record.first_filename, self.target(slot))

    def scan(self):
        pass

    # The engine's location API, as a MultiLocation calls it.
    def mtime(self, slot):
        path = Path(self.target(slot))
        return path.stat().st_mtime if path.is_file() else None

    def unlink(self, slot):
        Path(self.target(slot)).unlink()


def game_location_system(tmp_path, *, private, use_writer=False, engine="8.5.2", failure=None):
    fixture = system(tmp_path, engine, prior=False, failure=failure)
    cloud_root = tmp_path / "cloud"
    cloud_root.mkdir()
    cloud = CopyingLocation(cloud_root, use_writer=use_writer)
    fixture.entries.append(cloud)
    fixture.ns["_vnf_private_saves"] = lambda: private
    return fixture, cloud


@pytest.mark.parametrize("use_writer", [False, True])
@pytest.mark.parametrize("engine", ["7.5.2", "8.5.2"])
def test_shared_store_with_a_game_location_saves_and_checks_native_files(tmp_path, use_writer, engine):
    fixture, cloud = game_location_system(tmp_path, private=False, use_writer=use_writer, engine=engine)
    assert fixture.run() is None
    native = [Path(entry.filename("named-checkpoint")) for entry in fixture.entries[:-1]]
    for path in native:
        with zipfile.ZipFile(path) as archive:
            assert archive.read("log") == b"owned frozen state"
    copy = Path(cloud.target("named-checkpoint"))
    assert copy.is_file()
    with zipfile.ZipFile(copy) as archive:
        assert archive.read("log") == b"owned frozen state"


def test_private_store_with_a_game_location_refuses_before_game_code(tmp_path):
    fixture, cloud = game_location_system(tmp_path, private=True)
    result = fixture.run()
    assert result["reason"] == "save_backend_unverifiable"
    assert result["mutation_may_have_applied"] is False
    # The agent learns why, and where to look for saves it can load.
    assert "save location of its own" in result["error"] and "saves()" in result["error"]
    assert "autosaves" not in result["error"]  # A game can turn them off.
    assert fixture.calls == [] and list(cloud.root.iterdir()) == []


def test_store_without_a_native_file_location_refuses():
    class Other:
        active = True
    ns = load_shim_functions("_vnf_file_save_locations", "_vnf_active_save_locations", namespace={
        "renpy": NS(savelocation=NS(FileLocation=type("FileLocation", (), {})))})
    store = NS(active_locations=lambda: [Other()])
    assert ns["_vnf_file_save_locations"](store) is None


def test_native_locations_are_the_checked_ones_in_a_shared_store():
    native_type = type("FileLocation", (), {})
    first, second, extra = native_type(), native_type(), object()
    ns = load_shim_functions("_vnf_file_save_locations", "_vnf_active_save_locations", "_vnf_private_saves",
                             namespace={"renpy": NS(savelocation=NS(FileLocation=native_type)),
                                        "_vnf_runtime": NS(_vnf_original_savedir=None),
                                        "_vnf_os_module": NS(environ={})})
    store = NS(active_locations=lambda: [first, extra, second])
    assert ns["_vnf_file_save_locations"](store) == [first, second]
    ns["_vnf_os_module"].environ["VNFLIGHT_PRIVATE_SAVES"] = "1"
    assert ns["_vnf_file_save_locations"](store) is None
    ns["_vnf_os_module"].environ.clear()
    ns["_vnf_runtime"]._vnf_original_savedir = "player saves"
    assert ns["_vnf_file_save_locations"](store) is None
    assert ns["_vnf_file_save_locations"](NS(active_locations=lambda: [first])) == [first]


def test_isolated_launch_plans_mark_the_save_store_private(tmp_path):
    from vnflight.launch_isolation import plan_launch
    exe = tmp_path / "Owned" / "Owned.exe"
    (exe.parent / "game").mkdir(parents=True)
    exe.touch()
    shared = plan_launch('"' + str(exe) + '"', handoff="environment")
    assert "VNFLIGHT_PRIVATE_SAVES" not in shared["environment"]
    private = plan_launch("steam://rungameid/1", configured='"' + str(exe) + '"', save_slot="owned",
                          project_container=tmp_path / "private",
                          multipersistent_directory=tmp_path / "multipersistent")
    assert private["environment"]["VNFLIGHT_PRIVATE_SAVES"] == "1"


@pytest.mark.parametrize("use_writer", [False, True])
def test_a_failed_save_retains_unverifiable_game_location_copies(tmp_path, use_writer):
    fixture, cloud = game_location_system(tmp_path, private=False, use_writer=use_writer, failure="final_scan")
    result = fixture.run()
    assert result["reason"] == "save_write_unconfirmed" and not result.get("save_files_unchanged")
    assert result["unresolved_locations"] == ["a save location the game added (CopyingLocation)"]
    assert Path(cloud.target("named-checkpoint")).exists()
    assert not any(Path(entry.filename("named-checkpoint")).exists() for entry in fixture.entries[:-1])


def test_a_failed_save_over_a_game_location_copy_says_it_could_not_restore_it(tmp_path):
    fixture, cloud = game_location_system(tmp_path, private=False, failure="final_scan")
    Path(cloud.target("named-checkpoint")).write_bytes(b"player cloud copy")
    import os
    os.utime(cloud.target("named-checkpoint"), (1, 1))
    result = fixture.run(overwrite=True)
    assert result["reason"] == "save_write_unconfirmed"
    assert result["unresolved_locations"] == ["a save location the game added (CopyingLocation)"]


def test_a_save_without_overwrite_leaves_a_game_location_copy_alone(tmp_path):
    fixture, cloud = game_location_system(tmp_path, private=False)
    Path(cloud.target("named-checkpoint")).write_bytes(b"player cloud copy")
    result = fixture.run(overwrite=False)
    assert result["success"] is False and "overwrite was not authorized" in result["native_error"]
    assert Path(cloud.target("named-checkpoint")).read_bytes() == b"player cloud copy"


@pytest.mark.parametrize('when', ['before_native_failure', 'before_backend', 'after_backend'])
def test_failure_never_unlinks_a_synced_save(tmp_path, when):
    fixture, cloud = game_location_system(tmp_path, private=False, failure='final_scan')
    target = Path(cloud.target('named-checkpoint'))
    calls = []
    original = cloud.save

    def sync():
        target.write_bytes(b'foreign synced checkpoint')

    def save(slot, record):
        calls.append(slot)
        original(slot, record)
        if when == 'after_backend':
            sync()

    cloud.save = save
    promote = fixture.ns['_vnf_create_save_file']

    def before_native(stage, path):
        if when == 'before_native_failure':
            sync()
            raise OSError('native store unavailable')
        if when == 'before_backend':
            sync()
        return promote(stage, path)

    fixture.ns['_vnf_create_save_file'] = before_native
    result = fixture.run(overwrite=False)
    assert result['reason'] == 'save_write_unconfirmed' and not result.get('save_files_unchanged')
    assert calls == (['named-checkpoint'] if when == 'after_backend' else [])
    assert target.read_bytes() == b'foreign synced checkpoint'
    assert cloud.save is save


def test_a_game_store_need_not_support_patching(tmp_path):
    class Slotted:
        __slots__ = ('root', 'use_writer')
        target = CopyingLocation.target
        scan = CopyingLocation.scan
        mtime = CopyingLocation.mtime
        save = CopyingLocation.save

    fixture, cloud = game_location_system(tmp_path, private=False)
    other = Slotted()
    other.root, other.use_writer = cloud.root, False
    fixture.entries[-1] = other
    assert fixture.run(overwrite=False) is None
    assert Path(other.target('named-checkpoint')).is_file()


def test_a_cloud_sync_preserving_timestamp_does_not_inherit_owner(tmp_path):
    import os
    fixture, cloud = game_location_system(tmp_path, private=False)
    renpy = fixture.ns['renpy']
    renpy.store = NS()
    slot = '1-1'
    path = Path(cloud.target(slot))
    path.write_bytes(b'owned')
    stamp = path.stat().st_mtime_ns
    cloud.json = lambda slot: {'_vnf_owner': 'mine'} if path.read_bytes() == b'owned' else {}
    renpy.loadsave.list_slots = lambda: [slot]
    renpy.loadsave.slot_json = cloud.json
    original = renpy.loadsave.save

    def sync(slot, extra_info):
        path.write_bytes(b'player')
        os.utime(path, ns=(stamp, stamp))
        original(slot, extra_info)

    renpy.loadsave.save = sync
    ns = load_shim_functions('_vnf_cmd_save', namespace=dict(
        renpy=renpy, _vnf_os=os, _vnf_receipt=lambda **kw: kw, _vnf_log=lambda *a: None))
    ns['_vnf_shared_save_tag'] = lambda: 'mine'
    result = ns['_vnf_cmd_save']('save', dict(slot=slot, overwrite=True))
    assert not result['success'] and 'changed owner' in result['native_error']
    assert path.read_bytes() == b'player'


def test_quick_write_does_not_adopt_a_sync_during_rotation(tmp_path):
    import os
    fixture = system(tmp_path, '8.5.2', prior=False, count=1)
    renpy = fixture.ns['renpy']
    renpy.store = NS()
    renpy.config.quicksave_slots = 1
    target = Path(fixture.entries[0].filename('quick-1'))
    renpy.loadsave.cycle_saves = lambda prefix, kept: target.write_bytes(b'player')
    renpy.loadsave.list_slots = lambda: []
    ns = load_shim_functions('_vnf_cmd_save', namespace=dict(
        renpy=renpy, _vnf_os=os, _vnf_receipt=lambda **kw: kw, _vnf_log=lambda *a: None))
    ns['_vnf_shared_save_tag'] = lambda: 'mine'
    result = ns['_vnf_cmd_save']('save', {})
    assert not result['success'] and 'authorization' in result['native_error']
    assert target.read_bytes() == b'player'


def test_save_admission_propagates_control_transfers_from_the_store():
    class Transfer(Exception):
        pass

    def transfer():
        raise Transfer()

    ns = load_shim_functions('_vnf_cmd_save', namespace=dict(
        renpy=NS(store=NS(), config=NS(), loadsave=NS(location=None, list_slots=transfer)),
        _VNF_CONTROL_EXCEPTIONS=(Transfer,)))
    ns['_vnf_shared_save_tag'] = lambda: None
    with pytest.raises(Transfer):
        ns['_vnf_cmd_save']('save', {'slot': 'owned'})
