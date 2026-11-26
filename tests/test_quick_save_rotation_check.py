"""A quick save checks where the engine's rotation moved each older quick save, per save location.

The rotation is each SDK's own loadsave.cycle_saves, FileLocation.rename and
MultiLocation rename/newest/list (pinned engine excerpts) over real files in
two save locations.
"""
import contextlib
import os
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_shim_static import load_shim_functions
from vnflight import format as fmt
from vnflight import tool_text
from vnflight.shim_schema import reason_category


# Every SDK with MultiLocation saves.
VERSIONS = ["6.99.4", "7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2"]


@pytest.fixture
def mcp_text():
    previous = fmt._TEXT_INTERFACE[0]
    fmt._TEXT_INTERFACE[0] = "mcp"
    yield
    fmt._TEXT_INTERFACE[0] = previous


def sdk_functions(version, path, names, env, owner=None):
    """The SDK's own definitions, compiled from the pinned excerpts into env."""
    found = []
    for name in names:
        key = "{}:{}{}".format(path, owner + "." if owner else "", name)
        exec(compile(sdk_fact(version, key), "{} {}".format(version, key), "exec"), env)
        # Methods are not module globals: MultiLocation.list calls the builtin list.
        found.append(env.pop(name) if owner else env[name])
    return found


def engine(version, tmp_path, refuse_rename_to=None):
    """Two active save locations driven by the SDK's own rotation code."""
    def rename(old, new):
        if refuse_rename_to and new.endswith(refuse_rename_to):
            raise PermissionError("rename refused: " + new)
        os.rename(old, new)
    native_os = NS(path=os.path, rename=rename, unlink=os.unlink)
    config = NS(save=True, has_quicksave=True, quicksave_slots=2)
    renpy = NS(config=config, store=NS(save_name="new"), util=NS(expose_file=lambda path: None),
               version_tuple=tuple(int(part) for part in version.split(".")[:3]))
    env = dict(os=native_os, renpy=renpy, disk_lock=threading.RLock(), tmp=".1700000000.tmp",
               SyncfsLock=contextlib.nullcontext, clear_slot=lambda slot: None)
    names = ["safe_rename", "rename_save", "cycle_saves"]
    loadsave = dict(zip(names, sdk_functions(version, "loadsave.py", names, env)))
    (file_rename,) = sdk_functions(version, "savelocation.py", ["rename"], dict(env), "FileLocation")
    multi = sdk_functions(version, "savelocation.py", ["rename", "newest", "list", "active_locations"],
                          dict(env), "MultiLocation")

    # 6.99's newest compares None > -1, False on Python 2: the same as -1 here.
    missing = -1 if version.startswith("6.") else None

    class FileLocation:
        active = True
        rename = file_rename

        def __init__(self, folder):
            self.folder = folder
            folder.mkdir()

        def filename(self, slot):
            return str(self.folder / (slot + ".save"))

        def list(self):
            return [path.name[:-len(".save")] for path in self.folder.glob("*.save")]

        def mtime(self, slot):
            path = Path(self.filename(slot))
            return path.stat().st_mtime if path.exists() else missing

        def scan(self):
            pass
        sync = scan

    class MultiLocation:
        rename, newest, list, active_locations = multi

        def __init__(self, locations):
            self.locations = locations

        def save(self, slot, record):
            raise AssertionError("the verified writer is stubbed")

        def scan(self):
            pass

    a, b = FileLocation(tmp_path / "A"), FileLocation(tmp_path / "B")
    location = env["location"] = MultiLocation([a, b])

    def metadata(slot):
        store = location.newest(slot)
        return {"_save_name": Path(store.filename(slot)).read_text(encoding="utf-8")} if store else {}
    renpy.loadsave = NS(location=location, list_slots=location.list, slot_json=metadata,
                        cycle_saves=loadsave["cycle_saves"])
    renpy.savelocation = NS(disk_lock=env["disk_lock"], FileLocation=FileLocation, tmp=env["tmp"])
    events = []
    ns = load_shim_functions("_vnf_cmd_save", namespace={
        "renpy": renpy, "_vnf_os": os, "_vnf_text": str, "_vnf_log": lambda *a: None,
        "_vnf_receipt": lambda **kw: dict(type="command_result", **kw),
        "_vnf_client": NS(push_event=events.append)})
    written = []

    def verified(slot, name, overwrite, backend_checked=False):
        written.append(slot)
        for store in (a, b):
            Path(store.filename(slot)).write_text(name, encoding="utf-8")
    ns["_vnf_verified_save"] = verified

    def save():
        result = ns["_vnf_cmd_save"]("save", {})
        return result if result is not None else events[-1]
    return save, a, b, metadata, written


def put(store, slot, text, mtime):
    path = store.filename(slot)
    Path(path).write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def files(store):
    return {name: Path(store.filename(name)).read_text(encoding="utf-8") for name in sorted(store.list())}


@pytest.mark.parametrize("version", VERSIONS)
def test_a_refused_rename_stops_before_the_new_quick_save(mcp_text, tmp_path, version):
    save, a, b, metadata, written = engine(version, tmp_path, refuse_rename_to="quick-2.save")
    put(a, "quick-1", "prior quick save", 1600000000)
    result = save()
    assert written == []
    assert result["success"] is False and result["reason"] == "quick_save_rotation_failed"
    assert reason_category(result["reason"]) == "unconfirmed" and result["mutation_may_have_applied"] is True
    assert "overwritten" not in result and "The game's save code did not run" in result["error"]
    if files(a).get("quick-1") == "prior quick save":
        # 6.99 raises before anything moved: the earlier save is still in quick-1.
        assert "missing_quick_slots" not in result and "native_error" in result
    else:
        # 7.x+ give up and delete the earlier save, some returning normally.
        assert files(a) == {} and files(b) == {}
        assert result["missing_quick_slots"] == ["quick-1"]
        assert "The save that was in quick-1 is no longer in any quick slot." in result["error"]
    text = tool_text.render_tool_text("save", result)
    assert "Quick-saved" not in text and "deleted" not in text


@pytest.mark.parametrize("version", VERSIONS)
def test_a_newer_oldest_save_in_another_location_is_not_reported_deleted(mcp_text, tmp_path, version):
    save, a, b, metadata, written = engine(version, tmp_path)
    put(a, "quick-1", "prior quick save", 1600000000)
    put(b, "quick-2", "oldest", 1700000000)
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    # B's quick-2 was not touched and is still the one the engine loads.
    assert files(b)["quick-2"] == "oldest" and metadata("quick-2")["_save_name"] == "oldest"
    assert files(a)["quick-2"] == "prior quick save"
    assert "dropped_slot" not in result and result["overwritten"] is False
    assert not any("deleted" in line for line in tool_text._save_text(result))


@pytest.mark.parametrize("version", VERSIONS)
def test_the_replaced_oldest_save_is_reported_deleted(mcp_text, tmp_path, version):
    save, a, b, metadata, written = engine(version, tmp_path)
    put(a, "quick-1", "prior quick save", 1600000000)
    put(a, "quick-2", "oldest", 1700000000)
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    assert metadata("quick-2")["_save_name"] == "prior quick save"
    assert result["dropped_slot"] == "quick-2" and result["dropped_name"] == "oldest"
    assert 'The oldest quick save "oldest" in slot "quick-2" was deleted to make room.' in tool_text._save_text(
        result)


@pytest.mark.parametrize("version", VERSIONS)
def test_an_ordinary_rotation_moves_the_earlier_quick_save(tmp_path, version):
    save, a, b, metadata, written = engine(version, tmp_path)
    put(a, "quick-1", "prior quick save", 1600000000)
    put(b, "quick-1", "prior quick save", 1600000000)
    result = save()
    assert result["success"] is True and result["overwritten"] is False and "dropped_slot" not in result
    for store in (a, b):
        assert files(store) == {"quick-1": "new", "quick-2": "prior quick save"}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("failing", ["A", "B"])
@pytest.mark.parametrize("different", [False, True])
def test_a_named_recovery_slot_loads_the_checkpoint_quick_1_loaded_before(mcp_text, tmp_path, version,
                                                                         failing, different):
    save, a, b, metadata, written = engine(version, tmp_path,
                                           refuse_rename_to=os.path.join(failing, "quick-2.save"))
    put(a, "quick-1", "checkpoint A", 1700000000)
    put(b, "quick-1", "older checkpoint B" if different else "checkpoint A",
        1600000000 if different else 1700000000)
    previous = metadata("quick-1")["_save_name"]
    assert previous == "checkpoint A"
    result = save()
    assert written == [] and result["success"] is False and result["reason"] == "quick_save_rotation_failed"
    assert "missing_quick_slots" not in result and "no longer in any quick slot" not in result["error"]
    # What the engine loads from every slot the receipt names is that checkpoint.
    for earlier, now in result.get("available_quick_saves", {}).items():
        assert earlier == "quick-1" and metadata(now)["_save_name"] == previous
    if failing == "A" and "native_error" not in result:
        # Only B rotated: quick-2 loads B's copy, never named as the recovery.
        assert "available_quick_saves" not in result
        assert result["unconfirmed_quick_saves"] == {"quick-1": "quick-2"}
        assert "Recovery of the previous quick-1 could not be confirmed." in result["error"]
        assert "still available" not in result["error"]
    if failing == "B" and "native_error" not in result:
        assert result["available_quick_saves"] == {"quick-1": "quick-2"}
        assert "The save from quick-1 is still available in quick-2." in result["error"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("slots", [0, 1])
def test_a_game_without_rotation_slots_still_writes_its_quick_save(tmp_path, version, slots):
    save, a, b, metadata, written = engine(version, tmp_path)
    ns = next(cell.cell_contents for cell in save.__closure__ if isinstance(cell.cell_contents, dict)
              and "_vnf_cmd_save" in cell.cell_contents)
    ns["renpy"].config.quicksave_slots = slots
    result = save()
    assert result["success"] is True and written == ["quick-1"] and result["quick_save_slots"] == slots
    assert result["next_quick_slot"] is None and "dropped_slot" not in result


@pytest.mark.parametrize("version", VERSIONS)
def test_an_older_copy_that_only_lost_precedence_is_not_reported_deleted(mcp_text, tmp_path, version):
    save, a, b, metadata, written = engine(version, tmp_path)
    put(a, "quick-1", "newer", 1700000000)
    put(b, "quick-2", "older", 1600000000)
    result = save()
    assert result["success"] is True and files(b)["quick-2"] == "older"
    assert metadata("quick-2")["_save_name"] == "newer"
    assert "dropped_slot" not in result
    assert not any("deleted" in line for line in tool_text._save_text(result))


@pytest.mark.parametrize("version", VERSIONS)
def test_files_that_cannot_be_told_apart_get_no_deletion_claim(mcp_text, tmp_path, version):
    save, a, b, metadata, written = engine(version, tmp_path)
    put(a, "quick-1", "ALPHA", 1600000000)
    put(a, "quick-2", "BRAVO", 1600000000)  # Same size and time as ALPHA.
    result = save()
    assert result["success"] is True and files(a)["quick-2"] == "ALPHA"
    assert "dropped_slot" not in result

