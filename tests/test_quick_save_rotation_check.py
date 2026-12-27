"""A quick save checks where the engine's rotation moved each older quick save, per save location.

The rotation is each SDK's own loadsave.cycle_saves, FileLocation.rename and
MultiLocation rename/newest/list (pinned engine excerpts) over real files in
two save locations.
"""
from vnflight import lifecycle_handlers
import contextlib
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_shim_static import load_shim_functions
from vnflight import format as fmt
from vnflight import tool_text
from vnflight.shim_schema import reason_category
from test_shared_save_ownership import TAG, shared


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


def engine(version, tmp_path, refuse_rename_to=None, owner=lambda text: None):
    """Two active save locations driven by the SDK's own rotation code.

    A save file holds its save name; owner(name) is the vnflight tag its
    metadata records, or None for the player's own save.
    """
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
    multi = sdk_functions(version, "savelocation.py", ["rename", "newest", "list", "active_locations", "add", "save"],
                          dict(env), "MultiLocation")

    # 6.99's newest compares None > -1, False on Python 2: the same as -1 here.
    missing = -1 if version.startswith("6.") else None

    class FileLocation:
        active = True
        rename = file_rename

        def __init__(self, folder):
            self.directory = str(folder)
            self.folder.mkdir(exist_ok=True)

        # Every path comes from directory, as in the SDK's FileLocation.
        folder = property(lambda self: Path(self.directory))

        def filename(self, slot):
            return str(self.folder / (slot + ".save"))

        def list(self):
            return [path.name[:-len(".save")] for path in self.folder.glob("*.save")]

        def mtime(self, slot):
            path = Path(self.filename(slot))
            return path.stat().st_mtime if path.exists() else missing

        def json(self, slot):
            # FileLocation.json: this location's own file, None when absent.
            path = Path(self.filename(slot))
            return read_metadata(path) if path.exists() else None

        def save(self, slot, record):
            # The engine's own save (an autosave): here the record is the save name.
            Path(self.filename(slot)).write_text(record, encoding="utf-8")

        def scan(self):
            pass
        sync = scan

    class MultiLocation:
        # The SDK's own save writes every active location (an autosave, the
        # game's Save screen); vnflight's commands use the stubbed verified writer.
        rename, newest, list, active_locations, add, save = multi

        def __init__(self, locations=None):
            # The SDK's MultiLocation() starts empty; the fixture passes two.
            self.locations = list(locations or [])

        def scan(self):
            pass

    a, b = FileLocation(tmp_path / "A"), FileLocation(tmp_path / "B")
    location = env["location"] = MultiLocation([a, b])

    def read_metadata(path):
        name = path.read_text(encoding="utf-8")
        info = {"_save_name": name}
        if owner(name):
            info["_vnf_owner"] = owner(name)
        return info

    def metadata(slot):
        store = env["location"].newest(slot)
        return read_metadata(Path(store.filename(slot))) if store else {}

    class LoadSave:
        # renpy.loadsave.location is the module global the SDK's own
        # cycle_saves and rename_save use: one binding, as in the engine.
        location = property(lambda self: env["location"], lambda self, value: env.__setitem__("location", value))
        slot_json = staticmethod(metadata)
        cycle_saves = staticmethod(loadsave["cycle_saves"])

        def list_slots(self):
            return env["location"].list()
    renpy.loadsave = LoadSave()
    renpy.savelocation = NS(disk_lock=env["disk_lock"], FileLocation=FileLocation, tmp=env["tmp"],
                            MultiLocation=MultiLocation, quit=lambda: None, run_scan_thread=lambda: None,
                            threading=NS(Thread=lambda target: NS(start=lambda: None)))
    events = []
    ns = load_shim_functions("_vnf_cmd_save", namespace={
        "renpy": renpy, "_vnf_os": os, "_vnf_text": str, "_vnf_log": lambda *a: None,
        "_vnf_receipt": lambda **kw: dict(type="command_result", **kw),
        "_vnf_client": NS(push_event=events.append)})
    written = []

    def verified(slot, name, overwrite, backend_checked=False, approved=None):
        # The engine's save writes every active location.
        written.append(slot)
        for store in renpy.loadsave.location.active_locations():
            Path(store.filename(slot)).write_text(name, encoding="utf-8")
            if approved is not None and "committed" in approved:
                path = ns["_vnf_save_destination"](store.filename(slot))
                approved["committed"][path] = ns["_vnf_save_digest"](path)
    ns["_vnf_verified_save"] = verified
    # The fixture's native files store just the name instead of a ZIP.
    ns["_vnf_held_save_metadata"] = lambda path: read_metadata(Path(path))

    def save(**args):
        result = ns["_vnf_cmd_save"]("save", args)
        return result if result is not None else events[-1]
    save.ns = ns  # For tests that share the save store.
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



def agent_saves(name):
    """This launcher slot's saves are the ones its agent wrote."""
    return TAG if name.startswith("agent") else None


def snapshot(tmp_path):
    """Every file under both save locations: bytes and modification time."""
    return {str(path.relative_to(tmp_path)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(tmp_path.rglob("*")) if path.is_file()}


def shared_engine(version, tmp_path):
    save, a, b, metadata, written = engine(version, tmp_path, owner=agent_saves)
    shared(save.ns)
    return save, a, b, metadata, written


@pytest.mark.parametrize("version", VERSIONS)
def test_a_quick_save_refuses_when_an_older_copy_it_rotates_out_is_the_players(mcp_text, tmp_path, version):
    # A's newer quick-2 is this slot's and is what the engine loads, but B's
    # rotation renames B's quick-1 onto B's quick-2: the player's only copy.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    put(a, "quick-2", "agent newer checkpoint", 1700000300)
    put(b, "quick-2", "player only copy", 1700000100)
    put(b, "quick-1", "agent previous checkpoint", 1700000200)
    assert metadata("quick-2")["_vnf_owner"] == TAG
    before = snapshot(tmp_path)
    result = save()
    assert result["success"] is False and result["reason"] == "save_not_own" and written == []
    assert result["slot"] == "quick-2" and result["save_owner"] == "player"
    assert reason_category(result["reason"]) is not None
    assert "would delete it" in result["error"]
    # The refusal names the copy the game does not show.
    assert result["hidden_copy"] is True
    assert ("Another save folder holds an older copy of save slot 'quick-2', the player's own save "
            '"player only copy", which the game does not show') in result["error"]
    assert snapshot(tmp_path) == before
    # The explicit choice lets the game's rotation run as usual, and the
    # reply names the hidden copy it replaced.
    result = save(other=True)
    assert result["success"] is True and written == ["quick-1"]
    assert files(a) == {"quick-1": "new", "quick-2": "agent newer checkpoint"}
    assert files(b) == {"quick-1": "new", "quick-2": "agent previous checkpoint"}
    assert result["replaced_copies"] == [dict(slot="quick-2", owner="player", name="player only copy")]
    assert "dropped_slot" not in result
    text = tool_text._save_text(result)
    assert ("An older copy of slot \"quick-2\" in another save folder, the player's save \"player only copy\", "
            "was replaced too.") in text


@pytest.mark.parametrize("version", VERSIONS)
def test_a_quick_save_rotates_when_every_copy_it_replaces_is_this_slots(tmp_path, version):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    # A has no quick-1, so its rotation keeps A's quick-2, the player's save
    # the engine loads: only B's quick-2, this slot's, is replaced.
    put(a, "quick-2", "player copy kept by the rotation", 1700000300)
    put(b, "quick-2", "agent oldest copy", 1700000100)
    put(b, "quick-1", "agent previous checkpoint", 1700000200)
    assert "_vnf_owner" not in metadata("quick-2")
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    assert files(a) == {"quick-1": "new", "quick-2": "player copy kept by the rotation"}
    assert files(b) == {"quick-1": "new", "quick-2": "agent previous checkpoint"}


@pytest.mark.parametrize("version", VERSIONS)
def test_a_single_quick_slot_checks_every_copy_it_replaces(mcp_text, tmp_path, version):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    save.ns["renpy"].config.quicksave_slots = 1
    put(a, "quick-1", "agent newer checkpoint", 1700000300)
    put(b, "quick-1", "player only copy", 1700000100)
    before = snapshot(tmp_path)
    result = save()
    assert result["reason"] == "save_not_own" and result["slot"] == "quick-1" and written == []
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("version", VERSIONS)
def test_an_overwrite_checks_every_copy_of_the_slot(mcp_text, tmp_path, version):
    # The write replaces the slot in every location; the newest copy being
    # this slot's does not make the older one in the other location its own.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    put(a, "1-3", "agent newer save", 1700000300)
    put(b, "1-3", "player only copy", 1700000100)
    before = snapshot(tmp_path)
    result = save(slot="3", overwrite=True)
    assert result["reason"] == "save_not_own" and result["save_owner"] == "player" and written == []
    assert result["hidden_copy"] is True and result["existing_name"] == "agent newer save"
    assert ("Another save folder holds an older copy of save slot '1-3', the player's own save "
            '"player only copy", which the game does not show (it shows a newer copy). '
            "Pass other=true as well to replace it.") == result["error"]
    result = save(slot="3")
    assert result["reason"] == "save_exists" and result["other_save"] is True and written == []
    assert result["hidden_copy"] is True and "older copy of save slot '1-3'" in result["error"]
    assert snapshot(tmp_path) == before
    result = save(slot="3", overwrite=True, other=True)
    assert result["success"] is True and result["overwritten"] is True and written == ["1-3"]
    assert result["previous_name"] == "agent newer save"
    assert result["replaced_copies"] == [dict(slot="1-3", owner="player", name="player only copy")]
    # Every copy this slot owns is replaced with overwrite alone.
    put(b, "1-4", "agent older save", 1700000100)
    put(a, "1-4", "agent newer save", 1700000300)
    result = save(slot="4", overwrite=True)
    assert result["success"] is True and written[-1] == "1-4" and "replaced_copies" not in result


@pytest.mark.parametrize("version", VERSIONS)
def test_a_shown_save_that_is_not_yours_keeps_the_plain_refusal(mcp_text, tmp_path, version):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    put(a, "1-3", "player newer save", 1700000300)
    put(b, "1-3", "agent older save", 1700000100)
    result = save(slot="3", overwrite=True)
    assert result["reason"] == "save_not_own" and "hidden_copy" not in result
    assert result["error"].startswith("Save slot '1-3' holds the player's own save, not one of yours.")
    result = save(slot="3", overwrite=True, other=True)
    # The replaced save is the one the game showed: previous_name names it.
    assert result["success"] is True and result["previous_name"] == "player newer save"
    assert "replaced_copies" not in result


def listing(save):
    """saves() over the same save store, as this launcher slot sees it."""
    events = []
    ns = load_shim_functions("_vnf_cmd_saves", namespace=dict(
        renpy=save.ns["renpy"], basestring=str, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_SET_TYPE=set,
        _VNF_CONTROL_EXCEPTIONS=(), _vnf_text=str, _vnf_os=os, _vnf_receipt=lambda **kw: kw,
        _vnf_client=NS(push_event=events.append)))
    ns["_vnf_bare_quick_load_target"] = lambda: (None, None, None)
    shared(ns)
    ns["_vnf_cmd_saves"]("saves", {})
    return events[-1]


@pytest.mark.parametrize("version", VERSIONS)
def test_the_listing_marks_a_slot_whose_older_copy_is_not_yours(mcp_text, monkeypatch, tmp_path, version):
    # saves() and save(overwrite=true) describe the same copies: the slot is
    # listed as yours (the game shows your save and load() loads it), with a
    # note that an older copy elsewhere is the player's.
    from vnflight import handlers
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    put(a, "1-3", "agent newer save", 1700000300)
    put(b, "1-3", "player only copy", 1700000100)
    put(a, "1-4", "agent save", 1700000300)
    put(b, "1-4", "agent save", 1700000300)
    result = listing(save)
    rows = {row["slot"]: row for row in result["saves"]}
    assert rows["1-3"]["owner"] == "own" and rows["1-3"]["other_copies"] == "player"
    assert rows["1-3"]["name"] == "agent newer save" and result["own_total"] == 2
    assert "other_copies" not in rows["1-4"]
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", lambda *args, **kwargs: dict(result))
    text = handlers.handle_saves(None, {})["text"].splitlines()
    assert ("\"1-3\" — agent newer save (an older copy in another save folder is the player's; "
            "save(slot=..., overwrite=true, other=true) replaces it too)") in text
    assert '"1-4" — agent save' in text
    assert save(slot="3", overwrite=True)["hidden_copy"] is True


def renamed_quick_slot(page, name):
    """A supported config.file_slotname_callback that has QuickSave write quick-2."""
    return page + "-" + str(int(name) + 1) if name else page + "-"


def upper_renamed_quick_slot(page, name):
    """The same callback spelling the written slot QUICK-2: one file with quick-2 or two, by filesystem."""
    return page.upper() + "-" + str(int(name) + 1) if name else page + "-"


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("callback", [None, renamed_quick_slot])
def test_a_quick_save_that_would_destroy_the_players_save_refuses_and_changes_nothing(
        mcp_text, tmp_path, version, callback):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    config = save.ns["renpy"].config
    config.quicksave_slots = 2
    if callback:
        # The rotation moves the player's only quick-1 onto quick-2, and the
        # final write then lands on quick-2.
        config.file_slotname_callback = callback
        put(a, "quick-1", "player only copy", 1700000100)
    else:
        # The rotation moves this slot's quick-1 onto the player's quick-2.
        put(a, "quick-1", "agent checkpoint", 1700000200)
        put(a, "quick-2", "player only copy", 1700000100)
    before = snapshot(tmp_path)
    result = save()
    assert result["success"] is False and result["reason"] == "save_not_own" and written == []
    assert result["save_owner"] == "player" and result["slot"] == ("quick-1" if callback else "quick-2")
    assert "the player's own save" in result["error"] and "would delete it" in result["error"]
    assert snapshot(tmp_path) == before
    # The explicit choice runs the game's Quick Save; the reply says what went.
    result = save(other=True)
    assert result["success"] is True
    if callback:
        assert written == [callback("quick", "1")] and files(a) == {"quick-2": "new"}
        assert result["overwritten"] is True and result["previous_name"] == "player only copy"
        assert "It replaced the earlier save" in " ".join(tool_text._save_text(result))
    else:
        assert written == ["quick-1"] and files(a) == {"quick-1": "new", "quick-2": "agent checkpoint"}
        assert result["overwritten"] is False and result["dropped_slot"] == "quick-2"


@pytest.mark.parametrize("version", VERSIONS)
def test_with_the_slot_name_callback_this_slots_quick_save_is_replaced_and_reported(mcp_text, tmp_path, version):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    config = save.ns["renpy"].config
    config.quicksave_slots = 2
    config.file_slotname_callback = renamed_quick_slot
    put(a, "quick-1", "agent checkpoint", 1700000100)
    result = save()
    assert result["success"] is True and written == ["quick-2"] and files(a) == {"quick-2": "new"}
    assert result["overwritten"] is True and result["previous_name"] == "agent checkpoint"


@pytest.mark.parametrize("version", VERSIONS)
def test_a_quick_save_rotates_with_the_engines_own_loadsave(tmp_path, version):
    # The game's QuickSave calls renpy.renpy.loadsave.cycle_saves. A game can
    # put its own object at the store's renpy.loadsave (here one without
    # cycle_saves); the quick save still rotates with the engine's.
    save, a, b, metadata, written = engine(version, tmp_path)
    renpy = save.ns["renpy"]
    native = renpy.loadsave

    class GameLoadSave:
        location = property(lambda self: native.location)
        slot_json = staticmethod(native.slot_json)
        list_slots = staticmethod(native.list_slots)
    renpy.renpy = NS(loadsave=native)
    renpy.loadsave = GameLoadSave()
    put(a, "quick-1", "prior quick save", 1600000000)
    put(b, "quick-1", "prior quick save", 1600000000)
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    for store in (a, b):
        assert files(store) == {"quick-1": "new", "quick-2": "prior quick save"}


class CaseUnknownLocation:
    """A save location the game added: it cannot say which names are one file."""
    active = True

    def __init__(self, missing=None):
        self.saves = {}
        self.missing = missing  # 6.99's newest compares mtimes as Python 2 did: -1 here.

    def list(self):
        return list(self.saves)

    def mtime(self, slot):
        return 1.0 if slot in self.saves else self.missing

    def json(self, slot):
        return {"_save_name": self.saves[slot]} if slot in self.saves else None

    def rename(self, old, new):
        if old in self.saves:
            self.saves[new] = self.saves.pop(old)

    def scan(self):
        pass


def refused_and_unchanged(save, tmp_path, written, spellings, **args):
    """The quick save refuses before anything moves, naming both spellings."""
    before = snapshot(tmp_path)
    result = save(**args)
    assert result["success"] is False and result["reason"] == "existing_saves_unverifiable" and written == []
    assert reason_category(result["reason"]) is not None
    assert all("'{}'".format(spelling) in result["error"] for spelling in spellings), result["error"]
    assert "differ only in letter case or Unicode form" in result["error"]
    assert "Nothing was saved; save with a name instead" in result["error"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("other", [False, True])
def test_quick_save_names_that_differ_only_in_case_refuse_before_the_rotation(mcp_text, tmp_path, version, other):
    # The rotation's quick-2 and the final write's QUICK-2 are one file or two
    # depending on the filesystem: the quick save cannot know what it replaces.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    save.ns["renpy"].config.file_slotname_callback = upper_renamed_quick_slot
    put(a, "quick-1", "player only copy", 1700000100)
    refused_and_unchanged(save, tmp_path, written, ("quick-2.save", "QUICK-2.save"), other=other)


@pytest.mark.parametrize("version", VERSIONS)
def test_two_quick_save_names_a_location_gives_one_file_name_refuse(mcp_text, tmp_path, version):
    # A location whose file names lose a difference between slot names (a
    # lossy file name encoding on Python 2, say) writes both to one file.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    type(a).filename = lambda self, slot: str(self.folder / (slot.lower() + ".save"))
    save.ns["renpy"].config.file_slotname_callback = upper_renamed_quick_slot
    put(a, "quick-1", "player only copy", 1700000100)
    refused_and_unchanged(save, tmp_path, written, ("quick-2", "QUICK-2"), other=True)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_name_a_location_the_game_added_lists_in_another_case_refuses_before_the_rotation(
        mcp_text, tmp_path, version):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    cloud = CaseUnknownLocation(-1 if version.startswith("6.") else None)
    cloud.saves["QUICK-2"] = "player cloud save"
    save.ns["renpy"].loadsave.location.locations.append(cloud)
    put(a, "quick-1", "agent checkpoint", 1700000100)
    refused_and_unchanged(save, tmp_path, written, ("quick-2", "QUICK-2"), other=True)
    assert cloud.saves == {"QUICK-2": "player cloud save"}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("other", [False, True])
def test_unicode_names_python_lowercases_alike_refuse_where_the_folder_keeps_them_apart(
        mcp_text, tmp_path, version, other):
    # Python lowercases U+0130 to i + U+0307; NTFS and Linux keep the two
    # names apart. Taking them for one file reported replacing the agent's
    # checkpoint while the write replaced the player's.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    save.ns["renpy"].config.file_slotname_callback = lambda page, name: "i̇-2" if name else "İ-"
    put(a, "İ-2", "agent checkpoint", 1700000100)
    put(a, "i̇-2", "player only copy", 1700000200)
    assert not os.path.samefile(a.filename("İ-2"), a.filename("i̇-2"))
    refused_and_unchanged(save, tmp_path, written, ("İ-2.save", "i̇-2.save"), other=other)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_sharp_s_name_whose_upper_case_is_longer_refuses(mcp_text, tmp_path, version):
    # Upper-casing sharp s gives SS: some filesystems fold the two names
    # into one file, others (NTFS, Linux) keep them apart.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    save.ns["renpy"].config.file_slotname_callback = lambda page, name: "STRASSE-2" if name else "straße-"
    put(a, "straße-2", "agent checkpoint", 1700000100)
    refused_and_unchanged(save, tmp_path, written, ("straße-2.save", "STRASSE-2.save"), other=True)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_stock_quick_save_beside_other_files_rotates(tmp_path, version):
    # Names in the folder that share no fold with a quick save name, sharp s
    # and case-only twins of each other included, do not stop it.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    put(a, "quick-1", "agent checkpoint", 1700000100)
    for name in ("persistent", "0straße.txt", "quick-3.save", "QUICK-30.save", "1-1.save"):
        Path(a.directory, name).write_text("other file", encoding="utf-8")
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    assert files(a)["quick-1"] == "new" and files(a)["quick-2"] == "agent checkpoint"


class MountedOs:
    """os as a Linux process sees a Windows drive under /mnt/c: the path down to
    the mount is case-sensitive, names below it are not (this test's
    temporary folder plays the drive, on any host)."""
    name = "posix"

    def __init__(self, mount):
        self.mount = str(mount)
        self.path = NS(**dict(vars(os.path).items(), exists=self.exists, samefile=self.samefile))

    def __getattr__(self, name):
        return getattr(os, name)

    def resolve(self, path):
        """The file a path names: exact above the mount, any case below it; None when none."""
        path = os.path.abspath(path)
        if not path.startswith(self.mount):
            return None if path.lower().startswith(self.mount.lower()) else path
        real = self.mount
        for part in [part for part in path[len(self.mount):].split(os.sep) if part]:
            found = [name for name in (os.listdir(real) if os.path.isdir(real) else ())
                     if name.lower() == part.lower()]
            if not found:
                return None
            real = os.path.join(real, found[0])
        return real

    def exists(self, path):
        real = self.resolve(path)
        return real is not None and os.path.exists(real)

    def samefile(self, first, second):
        return os.path.samefile(self.resolve(first), self.resolve(second))


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("other", [False, True])
def test_a_case_insensitive_folder_below_a_case_sensitive_path_keeps_the_players_quick_save(
        mcp_text, tmp_path, version, other):
    # A Linux game on a Windows drive: quick-2 and QUICK-2 are one file in the
    # save folder, though the path above it is case-sensitive. The game's
    # Quick Save writes QUICK-2, the file its rotation just moved the
    # player's quick-1 onto.
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    save.ns["_vnf_os"] = MountedOs(tmp_path)
    save.ns["renpy"].config.file_slotname_callback = lambda page, name: "QUICK-2" if name else "quick-"
    put(a, "quick-1", "player only copy", 1600000000)
    Path(b.directory, "persistent").write_bytes(b"player persistent")
    refused_and_unchanged(save, tmp_path, written, ("quick-2.save", "QUICK-2.save"), other=other)


def case_sensitive_folder(path):
    """An empty folder, made case-sensitive where Windows allows it; True when it is."""
    path.mkdir()
    if os.name == "nt":
        # Needs no admin rights, but the Windows feature behind WSL.
        subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(path), "enable"],
                       capture_output=True, check=False)
    probe = path / "probe"
    probe.write_text("probe", encoding="utf-8")
    sensitive = not (path / "PROBE").exists()
    probe.unlink()
    return sensitive


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
@pytest.mark.parametrize("folder", ["as_is"] + (["case_sensitive"] if os.name == "nt" else []))
def test_a_real_folder_keeps_the_players_save_whatever_its_case_rule(mcp_text, tmp_path, version, folder):
    # The agent's quick-2 and the player's QUICK-2: two files in a
    # case-sensitive folder (Linux, or a Windows folder WSL shares), one
    # elsewhere. The game's Quick Save writes QUICK-2 either way.
    root = tmp_path / "store"
    if folder == "case_sensitive":
        sensitive = case_sensitive_folder(root)
    else:
        root.mkdir()
        (root / "probe").write_text("probe", encoding="utf-8")
        sensitive = not (root / "PROBE").exists()
        (root / "probe").unlink()
    save, a, b, metadata, written = shared_engine(version, root)
    save.ns["renpy"].config.file_slotname_callback = lambda page, name: "QUICK-2" if name else "quick-"
    put(a, "quick-2", "agent checkpoint", 1600000000)
    if sensitive:
        put(a, "QUICK-2", "player only copy", 1600000100)
        assert not os.path.samefile(a.filename("quick-2"), a.filename("QUICK-2"))
        assert files(a) == {"QUICK-2": "player only copy", "quick-2": "agent checkpoint"}
    for other in (False, True):
        if sensitive:
            refused_and_unchanged(save, root, written, ("quick-2.save", "QUICK-2.save"), other=other)
        else:
            # Where both names open one file, the existing spelling check refuses first.
            before = snapshot(root)
            result = save(other=other)
            assert result["success"] is False and result["reason"] == "save_case_collision" and written == []
            assert snapshot(root) == before


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("folder", ["as_is"] + (["case_sensitive"] if os.name == "nt" else []))
def test_save_folders_that_differ_only_in_case_refuse_every_save_before_anything_moves(
        mcp_text, tmp_path, version, folder):
    # A shared store with save folders A and a: two folders where names are
    # case-sensitive, one elsewhere. The save writer could take one for the
    # other after the rotation had moved both folders' quick saves, so every
    # save refuses first. (Folders A and B, as in the other tests, save.)
    root = tmp_path / "store"
    sensitive = case_sensitive_folder(root) if folder == "case_sensitive" else False
    if folder != "case_sensitive":
        root.mkdir()
    save, a, b, metadata, written = shared_engine(version, root)
    twin = type(a)(Path(a.directory).with_name("a"))
    save.ns["renpy"].loadsave.location.locations[:] = [a, twin]
    for store in ((a, twin) if sensitive else (a,)):
        put(store, "quick-1", "agent previous checkpoint", 1600000100)
        put(store, "quick-2", "agent oldest checkpoint", 1600000000)
        put(store, "1-3", "agent save", 1600000000)
    if sensitive:
        assert not os.path.samefile(a.directory, twin.directory)
    before = snapshot(root)
    for args in ({}, {"other": True}, {"slot": "3", "overwrite": True}, {"slot": "4", "name": "camp"}):
        result = save(**args)
        assert result["success"] is False and result["reason"] == "existing_saves_unverifiable" and written == []
        assert "differ only in letter case or Unicode form" in result["error"] and "Nothing was saved" in result["error"]
        assert snapshot(root) == before


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
@pytest.mark.parametrize("folder", ["as_is"] + (["case_sensitive"] if os.name == "nt" else []))
def test_a_players_quick_save_in_another_case_stops_even_a_stock_quick_save(mcp_text, tmp_path, version, folder):
    # Stock names, but the folder already holds the player's QUICK-2: the
    # rotation's quick-2 is that file or another, by filesystem. The quick
    # save refuses before its first rename.
    root = tmp_path / "store"
    if folder == "case_sensitive":
        sensitive = case_sensitive_folder(root)
    else:
        root.mkdir()
    save, a, b, metadata, written = shared_engine(version, root)
    put(a, "quick-1", "agent checkpoint", 1600000000)
    put(a, "QUICK-2", "player only copy", 1600000100)
    if folder == "case_sensitive" and sensitive:
        put(a, "quick-2", "agent older checkpoint", 1590000000)
    for other in (False, True):
        refused_and_unchanged(save, root, written, ("quick-2.save", "QUICK-2.save"), other=other)
    assert Path(a.filename("QUICK-2")).read_text(encoding="utf-8") == "player only copy"


@pytest.mark.parametrize("version", VERSIONS)
def test_a_game_that_disabled_quick_saves_is_named_in_the_refusal(mcp_text, tmp_path, version):
    # The engine has cycle_saves; the game set it to None in its init, which
    # disables its own Quick Save too.
    save, a, b, metadata, written = engine(version, tmp_path)
    save.ns["renpy"].loadsave.cycle_saves = None
    put(a, "quick-1", "prior quick save", 1600000000)
    before = snapshot(tmp_path)
    result = save()
    assert result["success"] is False and result["reason"] == "save_backend_unverifiable" and written == []
    assert result["backend_check"] == "quick_save_disabled_by_game"
    # Only the standard rotation is known to be off: the game may still have a
    # single-slot quick save of its own.
    assert result["error"] == ("This game has disabled standard quick-save rotation. Nothing was saved. "
                               "Use a named save instead.")
    assert snapshot(tmp_path) == before
    # A save with a name still works.
    assert save(slot="3", name="camp")["success"] is True and written == ["1-3"]


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('occupied', [False, True])
def test_shared_rotation_never_deletes_a_newly_synced_destination(tmp_path, version, occupied):
    save, a, b, metadata, written = shared_engine(version, tmp_path)
    put(a, 'quick-1', 'agent source', 1700000200)
    if occupied:
        put(a, 'quick-2', 'agent oldest', 1700000100)
    sdk = save.ns['renpy'].loadsave
    original = sdk.cycle_saves

    def sync(prefix, count):
        put(a, 'quick-2', 'player save!', 1700000100)
        original(prefix, count)

    sdk.cycle_saves = sync
    rename = a.rename
    result = save()
    assert a.rename == rename
    assert not result['success'] and not written
    assert files(a) == {'quick-1': 'agent source', 'quick-2': 'player save!'}


@pytest.mark.parametrize('change', ['hidden', 'wrong_owner', 'extra_location'])
def test_rotation_only_replaces_an_authorized_file_in_an_authorized_store(tmp_path, change):
    save, a, b, metadata, written = shared_engine('8.5.2', tmp_path)
    sdk = save.ns['renpy'].loadsave
    active = sdk.location.active_locations
    if change == 'extra_location':
        a = type(a)(tmp_path / 'C')
        a.active = False
        sdk.location.locations.append(a)
        cycle = sdk.cycle_saves

        def activate(prefix, kept):
            a.active = True
            return cycle(prefix, kept)

        sdk.cycle_saves = activate
    else:
        lookup = save.ns['_vnf_location_copy']

        def during_lookup(entry, slot, tag, loaded):
            if entry is not a or slot != 'quick-2':
                return lookup(entry, slot, tag, loaded)
            target = Path(entry.filename(slot))
            away = target.rename(tmp_path / 'away')
            try:
                if change == 'wrong_owner':
                    put(entry, slot, 'agent transient', 1700000100)
                return lookup(entry, slot, tag, loaded)
            finally:
                away.replace(target)

        save.ns['_vnf_location_copy'] = during_lookup
    put(a, 'quick-1', 'agent source', 1700000200)
    put(a, 'quick-2', 'player original', 1700000100)
    before = snapshot(tmp_path)
    result = save()
    assert sdk.location.active_locations == active
    assert snapshot(tmp_path) == before
    assert not result['success'] and not written


def test_explicit_vnflight_owner_cannot_rotate_default_owners_saves(tmp_path):
    from test_shared_save_ownership import shared, tag_ns

    default = tag_ns()['_vnf_save_tag']()
    owner = tag_ns(owner="vnflight")['_vnf_save_tag']()
    save, folder, _, _, written = engine('8.5.2', tmp_path, owner=lambda text: default)
    shared(save.ns, owner)
    put(folder, 'quick-1', 'default recent', 1700000200)
    put(folder, 'quick-2', 'default older', 1700000100)
    before = files(folder)
    assert not save()['success']
    assert files(folder) == before and not written


def test_a_stale_compact_alias_cannot_select_or_overwrite_a_different_save(tmp_path):
    from test_nativeop_load_traces import load_pipeline
    from test_shared_save_ownership import _save_slot_from_display_name

    save, folder, _, _, written = engine('8.5.2', tmp_path, owner=lambda text: TAG)
    shared(save.ns)
    derived = _save_slot_from_display_name('camp')
    _, compact = save.ns['_vnf_named_save_slots'](derived, TAG)
    put(folder, compact, 'river', 1700000000)
    sdk = save.ns['renpy'].loadsave
    sdk.slot_json = lambda slot: {'_vnf_owner': TAG, '_save_name': 'camp'}
    assert listing(save)['saves'][0]['name'] == 'river'
    result = save(slot=derived, name='camp', name_derived=True, overwrite=True)
    assert result['reason'] == 'save_alias_collision'
    assert not written and files(folder) == {compact: 'river'}

    ns, events, _, _, _, calls, _ = load_pipeline()
    ns['renpy'].store = NS()
    ns['renpy'].loadsave.list_slots = lambda: [compact]
    ns['renpy'].loadsave.slot_json = sdk.slot_json
    ns['renpy'].loadsave.location = sdk.location
    shared(ns)
    ns['_vnf_cmd_load']('load', dict(slot=derived, name_derived=True, display_name='camp', nonce='load'))
    assert not calls and events[-1]['reason'] == 'save_slot_not_found'


@pytest.mark.parametrize('other', [False, True])
def test_load_rechecks_the_compact_name_with_the_final_owner(other):
    from test_nativeop_load_traces import load_pipeline
    from test_shared_save_ownership import _save_slot_from_display_name

    ns, events, _, _, _, calls, _ = load_pipeline()
    ns['renpy'].store = NS()
    shared(ns)
    derived = _save_slot_from_display_name('camp')
    _, compact = ns['_vnf_named_save_slots'](derived, TAG)
    names = iter(['camp', 'river'])
    sdk = ns['renpy'].loadsave
    sdk.list_slots = lambda: [compact]
    sdk.location = NS(json=lambda slot: dict(_save_name=next(names), _vnf_owner=TAG))
    ns['_vnf_cmd_load']('load', dict(slot=derived, name_derived=True, display_name='camp',
                                        nonce='load', other=other))
    assert not calls and events[-1]['reason'] == 'save_slot_not_found'
