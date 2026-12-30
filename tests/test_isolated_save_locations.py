"""An isolated launch reads and writes only the private save folder vnflight set up.

A game can add a save location of its own (a store's cloud folder) in its init
or later at runtime. In an isolated launch it is left out of the engine's
location list, which the game's own Save/Load screens, Quick Save and autosave
use too; a shared launch keeps every location. Driven by each SDK's own
MultiLocation code (add, list, newest, rename, active_locations) and cycle_saves.
"""
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_quick_save_rotation_check import VERSIONS, case_sensitive_folder, engine, files, put, sdk_functions
from test_shim_static import load_shim_functions


class CloudLocation:
    """A save location a store build adds itself, not a native FileLocation."""
    active = True

    def __init__(self):
        self.saves = {}

    def list(self):
        return list(self.saves)

    def mtime(self, slot):
        return 1.0 if slot in self.saves else None

    def rename(self, old, new):
        if old in self.saves:
            self.saves[new] = self.saves.pop(old)

    def scan(self):
        pass


def snapshot(root):
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(root.rglob("*")) if path.is_file()}


def isolated(version, tmp_path, *, private=True):
    """A launch whose private save folder is A; B and the cloud are the game's own locations."""
    save, a, b, metadata, written = engine(version, tmp_path)
    ns = save.ns
    renpy = ns["renpy"]
    location = renpy.loadsave.location
    location.locations = [a]
    # The folder vnflight redirected config.savedir to; a game may change
    # config.savedir later without changing which folder is the run's.
    renpy.config.savedir = b.directory
    ns["_vnf_private_saves"] = lambda: private
    ns["_vnf_original_savedir"] = str(tmp_path / "player") if private else None
    ns["private_savedir"] = a.directory if private else None
    # As _vnf_private_save_backend leaves it: the run's FileLocation and the
    # class-level guard on where Ren'Py saves and loads.
    ns["private_location"] = a if private else None
    ns["_vnf_install_private_save_guard"]()
    events = []
    client, receipts = ns["_vnf_client"], ns["_vnf_client"].push_event
    client.slot_id = "slot-1"
    client.push_event = lambda event: (events.append(event), receipts(event))
    ns["_vnf_keep_saves_private"] = load_shim_functions("_vnf_keep_saves_private", namespace=ns)[
        "_vnf_keep_saves_private"]
    return save, ns, location, a, b, events, written


@pytest.mark.parametrize("version", VERSIONS)
def test_locations_the_game_added_in_its_init_are_left_out(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    cloud = CloudLocation()
    # The game's init added a second folder and its cloud location.
    location.add(b)
    location.add(cloud)
    put(b, "quick-1", "player quick save", 1600000000)
    cloud.saves["quick-1"] = "player cloud save"
    # The shim's last init block.
    removed = ns["_vnf_isolate_save_locations"]()
    assert removed == [b, cloud] and location.locations == [a]
    assert location.active_locations() == [a] and "quick-1" not in location.list()
    before = snapshot(tmp_path / "B")
    put(a, "quick-1", "agent quick save", 1700000000)
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    assert files(a) == {"quick-1": "new", "quick-2": "agent quick save"}
    # Neither the game's folder nor its cloud saw the rotation or the write.
    assert snapshot(tmp_path / "B") == before and cloud.saves == {"quick-1": "player cloud save"}
    # The agent is told once, naming each location.
    ns["_vnf_keep_saves_private"]()
    ns["_vnf_keep_saves_private"]()
    notes = [event["text"] for event in events if event.get("source") == "vnflight"]
    assert notes == [
        "[vnflight: this game's own save location FileLocation ({}) is not used in this isolated run.]".format(
            b.directory),
        "[vnflight: this game's own save location CloudLocation is not used in this isolated run.]"]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_location_the_game_adds_at_runtime_is_left_out_at_once(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    ns["_vnf_isolate_save_locations"]()  # End of init: nothing to leave out yet.
    assert location.locations == [a] and not [event for event in events if event.get("source")]
    # Later the game adds its location through the engine's own API: the
    # engine's next autosave or Quick Save must not reach it.
    location.add(b)
    assert location.locations == [a] and location.active_locations() == [a]
    # A location appended past the API is left out before vnflight's next save.
    cloud = CloudLocation()
    location.locations.append(cloud)
    put(a, "quick-1", "agent quick save", 1700000000)
    assert save()["success"] is True
    assert location.locations == [a] and cloud.saves == {} and not snapshot(Path(b.directory))


@pytest.mark.parametrize("version", VERSIONS)
def test_the_listing_shows_only_the_private_saves(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    put(a, "1-1", "agent save", 1700000000)
    put(b, "1-2", "player save", 1700000000)
    location.locations.append(b)
    listed = []
    listing = load_shim_functions("_vnf_cmd_saves", namespace=dict(
        renpy=ns["renpy"], basestring=str, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_SET_TYPE=set,
        _VNF_NATIVE_LIST_TYPE=list, _VNF_CONTROL_EXCEPTIONS=(), _vnf_text=str, _vnf_os=os,
        _vnf_os_module=os, _vnf_receipt=lambda **kw: kw, _vnf_client=NS(push_event=listed.append),
        _vnf_private_saves=lambda: True, _vnf_original_savedir=ns["_vnf_original_savedir"],
        private_savedir=ns["private_savedir"], _vnf_log=lambda *args: None))
    listing["_vnf_bare_quick_load_target"] = lambda: (None, None, None)
    listing["_vnf_cmd_saves"]("saves", {})
    assert [row["slot"] for row in listed[-1]["saves"]] == ["1-1"]
    # An isolated launch's saves are all its own: no ownership groups.
    assert "own_total" not in listed[-1] and location.locations == [a]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_shared_launch_keeps_every_location(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path, private=False)
    location.add(b)
    assert ns["_vnf_isolate_save_locations"]() == [] and location.locations == [a, b]
    ns["_vnf_keep_saves_private"]()
    assert not [event for event in events if event.get("source")]


def test_the_private_location_is_known_by_its_path_not_its_class(tmp_path):
    native = type("FileLocation", (), {})
    ns = load_shim_functions("_vnf_private_location", namespace={
        "renpy": NS(savelocation=NS(FileLocation=native), config=NS(savedir=str(tmp_path / "game" / "saves"))),
        "_vnf_os_module": os, "_vnf_runtime": NS(private_savedir=str(tmp_path / "private"))})
    def file_location(path):
        entry = native()
        entry.directory = str(path)
        return entry
    assert ns["_vnf_private_location"](file_location(tmp_path / "private")) is True
    assert ns["_vnf_private_location"](file_location(tmp_path / "private" / ".." / "private")) is True
    assert ns["_vnf_private_location"](file_location(tmp_path / "game" / "saves")) is False
    # Another case is another spelling: on a case-sensitive folder it is another folder.
    assert ns["_vnf_private_location"](file_location(tmp_path / "PRIVATE")) is False
    # A location of another class at the same path, or one without a path, is not ours.
    other = type("CloudLocation", (), {})()
    other.directory = str(tmp_path / "private")
    assert ns["_vnf_private_location"](other) is False
    assert ns["_vnf_private_location"](native()) is False
    # Not isolated: no folder is the run's own.
    ns["_vnf_runtime"].private_savedir = None
    assert ns["_vnf_private_location"](file_location(tmp_path / "private")) is False


def test_the_isolation_runs_at_the_end_of_init_periodically_and_before_vnflight_save_tools():
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding="utf-8")
    # The shim's last init block ends with it.
    assert source.rstrip().endswith("_vnf_isolate_save_locations()")
    assert "_register_periodic(_vnf_keep_saves_private, 1.0)" in source
    for name in ("_vnf_cmd_save", "_vnf_cmd_saves", "_vnf_cmd_load"):
        body = source.split("    def " + name + "(", 1)[1].split("\n    def ", 1)[0]
        first = body.index("_vnf_isolate_save_locations()")
        assert first < body.index("list_slots()") and first < body.index("_vnf_shared_save_tag()")


def directories(store):
    return [entry.directory for entry in store.locations]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_store_ren_py_builds_is_private_and_guarded_before_game_callbacks(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    renpy = ns["renpy"]
    init = load_shim_functions("_vnf_init_save_location", namespace=ns)["_vnf_init_save_location"]
    # The game changed config.savedir in its init; Ren'Py then builds the
    # store again (8.x after game init, or a game calling savelocation.init).
    outside = tmp_path / "outside"
    outside.mkdir()
    renpy.config.savedir = str(outside)
    init()
    store = renpy.loadsave.location
    assert store is not location and directories(store) == [a.directory]
    # A start callback adds the game's folder before any periodic sweep: the
    # store's own add leaves it out, so the next save reaches only the run's folder.
    store.add(type(a)(outside))
    assert directories(store) == [a.directory]
    assert save()["success"] is True and written == ["quick-1"]
    assert files(a) == {"quick-1": "new"} and list(outside.iterdir()) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_a_store_without_the_private_folder_gets_it_back(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    renpy = ns["renpy"]
    (tmp_path / "outside").mkdir()  # The game's own folder, which the constructor leaves alone.
    outside = type(a)(tmp_path / "outside")
    # Rebuilt from the game's own config.savedir: only the outside folder.
    location.locations[:] = [outside]
    assert ns["_vnf_isolate_save_locations"]() == [outside]
    assert directories(renpy.loadsave.location) == [a.directory]
    # A game that replaced the store object gets the private store back.
    cloud = CloudLocation()
    renpy.loadsave.location = cloud
    assert ns["_vnf_isolate_save_locations"]() == [cloud]
    assert directories(renpy.loadsave.location) == [a.directory]
    renpy.loadsave.location.add(b)
    assert directories(renpy.loadsave.location) == [a.directory]
    assert save()["success"] is True and files(a) == {"quick-1": "new"}
    assert not snapshot(Path(b.directory)) and list(Path(outside.directory).iterdir()) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("game", ["append", "replace", "file_location"])
def test_the_engines_own_saves_and_loads_use_the_private_folder_at_once(tmp_path, version, game):
    # Inside one game callback, before any sweep: the game appends its folder
    # to the live store, installs a store of its own, or saves through a
    # FileLocation of its own, and the engine autosaves at once.
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    renpy = ns["renpy"]
    (tmp_path / "outside").mkdir()  # The game's own folder, which the constructor leaves alone.
    outside = type(a)(tmp_path / "outside")
    store = location
    if game == "append":
        location.locations.append(outside)
    elif game == "replace":
        store = renpy.loadsave.location = type(location)()
        store.add(outside)
    if game == "file_location":
        outside.save("auto-1", "autosave")
    else:
        store.save("auto-1", "autosave")
    assert files(a) == {"auto-1": "autosave"} and not snapshot(Path(outside.directory))
    # A newer save of the same name that exists only outside is not what a load reads.
    put(outside, "auto-1", "the game's own newer save", 1900000000)
    assert renpy.loadsave.location.newest("auto-1") is a and store.newest("auto-1") is a
    assert renpy.loadsave.slot_json("auto-1")["_save_name"] == "autosave"
    assert "auto-1" in renpy.loadsave.location.list() and store.newest("auto-9") is None


@pytest.mark.parametrize("version", VERSIONS)
def test_a_shared_run_saves_and_loads_natively(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path, private=False)
    location.locations.append(b)
    location.save("auto-1", "autosave")
    assert files(a) == {"auto-1": "autosave"} and files(b) == {"auto-1": "autosave"}
    put(b, "auto-1", "newer", 1900000000)
    assert location.newest("auto-1") is b


def give_file_changes(file_type):
    """The rest of FileLocation's file changes, as every SDK makes them (save and rename are the fixture's)."""
    def copy(self, old, new):
        if os.path.exists(self.filename(old)):
            Path(self.filename(new)).write_bytes(Path(self.filename(old)).read_bytes())

    def unlink(self, slot):
        if os.path.exists(self.filename(slot)):
            os.unlink(self.filename(slot))

    def save_persistent(self, data):
        Path(self.directory, "persistent").write_bytes(data)

    def unlink_persistent(self):
        if os.path.exists(os.path.join(self.directory, "persistent")):
            os.unlink(os.path.join(self.directory, "persistent"))
    for method in (copy, unlink, save_persistent, unlink_persistent):
        setattr(file_type, method.__name__, method)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_native_quick_save_through_a_file_location_of_the_games_rotates_only_the_private_folder(
        tmp_path, version):
    # A game callback installs a FileLocation of its own as the store and runs
    # its Quick Save in the same frame, before any sweep: the SDK's own
    # cycle_saves renames there, then the save writes there.
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    renpy = ns["renpy"]
    (tmp_path / "outside").mkdir()  # The game's own folder, which the constructor leaves alone.
    outside = type(a)(tmp_path / "outside")
    put(a, "quick-1", "last private", 1600000000)
    put(outside, "quick-1", "player last quick save", 1600000000)
    put(outside, "quick-2", "player only backup", 1590000000)
    before = snapshot(tmp_path / "outside")
    renpy.loadsave.location = outside
    renpy.loadsave.cycle_saves("quick-", 2)
    renpy.loadsave.location.save("quick-1", "new")
    # The whole operation ran on the private folder: the rotation too.
    assert snapshot(tmp_path / "outside") == before
    assert files(a) == {"quick-1": "new", "quick-2": "last private"}


@pytest.mark.parametrize("version", VERSIONS)
def test_every_file_change_of_an_outside_file_location_lands_in_the_private_folder(tmp_path, version):
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    give_file_changes(type(a))
    ns["_vnf_install_private_save_guard"]()
    (tmp_path / "outside").mkdir()  # The game's own folder, which the constructor leaves alone.
    outside = type(a)(tmp_path / "outside")
    put(outside, "1-1", "player save", 1600000000)
    Path(outside.directory, "persistent").write_bytes(b"player persistent")
    put(a, "1-1", "agent save", 1600000000)
    before = snapshot(tmp_path / "outside")
    outside.copy("1-1", "1-2")
    outside.rename("1-2", "1-3")
    outside.unlink("1-1")
    outside.save_persistent(b"agent persistent")
    assert snapshot(tmp_path / "outside") == before
    assert files(a) == {"1-3": "agent save"}
    assert Path(a.directory, "persistent").read_bytes() == b"agent persistent"
    outside.unlink_persistent()
    assert snapshot(tmp_path / "outside") == before and not Path(a.directory, "persistent").exists()
    # A shared run changes the outside folder natively.
    ns["private_savedir"] = None
    outside.unlink("1-1")
    outside.unlink_persistent()
    assert files(outside) == {} and not Path(outside.directory, "persistent").exists()


def give_sdk_constructor(version, ns, file_type):
    """The SDK's own FileLocation constructor (folder, writability test, fields), guarded again."""
    env = dict(os=os, renpy=NS(util=NS(expose_directory=lambda path: None),
                               persistent=NS(persistent_mtime=0)))
    (file_type.__init__,) = sdk_functions(version, "savelocation.py", ["__init__"], env, "FileLocation")
    ns["_vnf_install_private_save_guard"]()


@pytest.mark.parametrize("version", VERSIONS)
def test_constructing_an_outside_file_location_leaves_that_folder_alone(tmp_path, version):
    # Every SDK's constructor creates the folder and writes and deletes
    # text.txt in it, a player's file of that name included.
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    give_sdk_constructor(version, ns, type(a))
    ns["renpy"].config.quicksave_slots = 3
    outside_folder = tmp_path / "outside"
    outside_folder.mkdir()
    for folder in (Path(a.directory), outside_folder):
        Path(folder, "text.txt").write_text("player note", encoding="utf-8")
    put(a, "quick-1", "agent checkpoint 1", 1600000000)
    put(a, "quick-2", "agent checkpoint 2", 1590000000)
    Path(outside_folder, "quick-1.save").write_text("player quick save", encoding="utf-8")
    outside_before = snapshot(outside_folder)
    outside = type(a)(str(outside_folder))
    assert snapshot(outside_folder) == outside_before
    assert outside.directory == str(outside_folder) and outside.persistent == str(outside_folder / "persistent")
    missing = type(a)(str(tmp_path / "missing"))
    assert not (tmp_path / "missing").exists() and missing.directory == str(tmp_path / "missing")
    # The game adds it to the store and appends it past the API; the
    # Quick Save rotates the private folder once, the outside one not at all.
    location.add(outside)
    location.locations.append(outside)
    result = save()
    assert result["success"] is True and written == ["quick-1"]
    assert files(a) == {"quick-1": "new", "quick-2": "agent checkpoint 1", "quick-3": "agent checkpoint 2"}
    assert Path(a.directory, "text.txt").read_text(encoding="utf-8") == "player note"
    assert snapshot(outside_folder) == outside_before
    # A shared run builds the location natively: the SDK's own test runs there.
    ns["private_savedir"] = None
    type(a)(str(outside_folder))
    assert not (outside_folder / "text.txt").exists()


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("folder", ["as_is"] + (["case_sensitive"] if os.name == "nt" else []))
def test_the_private_folder_in_another_case_is_left_alone_and_rotates_once(tmp_path, version, folder):
    # The game builds a location for the private folder's name in another
    # case: another folder where names are case-sensitive (Linux, a Windows
    # folder WSL shares), the same folder elsewhere. Either way it is not
    # taken for the private one: no writability test there, and one native
    # Quick Save rotates the private folder once and nothing else.
    root = tmp_path / "store"
    sensitive = case_sensitive_folder(root) if folder == "case_sensitive" else (root.mkdir() or None)
    save, ns, location, a, b, events, written = isolated(version, root)
    give_sdk_constructor(version, ns, type(a))
    ns["renpy"].config.quicksave_slots = 3
    other_folder = Path(a.directory).with_name(Path(a.directory).name.lower())
    assert str(other_folder) != a.directory
    if sensitive is None:
        probe = root / "probe"
        probe.write_text("probe", encoding="utf-8")
        sensitive = not (root / "PROBE").exists()
        probe.unlink()
    if sensitive:
        other_folder.mkdir()
        assert not os.path.samefile(other_folder, a.directory)
        for number in (1, 2, 3):
            Path(other_folder, "quick-{}.save".format(number)).write_text(
                "player backup {}".format(number), encoding="utf-8")
    Path(a.directory, "text.txt").write_text("private note", encoding="utf-8")
    Path(other_folder, "text.txt").write_text("player note", encoding="utf-8")
    put(a, "quick-1", "agent checkpoint 1", 1600000000)
    put(a, "quick-2", "agent checkpoint 2", 1590000000)
    other_before = snapshot(other_folder)
    other = type(a)(str(other_folder))
    assert snapshot(other_folder) == other_before
    location.add(other)
    location.locations.append(other)
    # The game's own Quick Save: the engine's rotation and save over the store.
    renpy = ns["renpy"]
    renpy.loadsave.cycle_saves("quick-", 3)
    renpy.loadsave.location.save("quick-1", "new")
    expected = {"quick-1": "new", "quick-2": "agent checkpoint 1", "quick-3": "agent checkpoint 2"}
    assert files(a) == expected
    assert Path(a.directory, "text.txt").exists() and Path(other_folder, "text.txt").exists()
    if sensitive:
        assert snapshot(other_folder) == other_before
    # vnflight's quick save rotates it once more, again only the private folder.
    assert save()["success"] is True
    assert files(a) == {"quick-1": "new", "quick-2": "new", "quick-3": "agent checkpoint 1"}
    if sensitive:
        assert snapshot(other_folder) == other_before


@pytest.mark.parametrize("version", VERSIONS)
def test_bare_location_reads_the_private_checkpoint_inside_a_game_callback(tmp_path, version):
    _, ns, _, private, outside, _, _ = isolated(version, tmp_path)
    put(private, "quick-1", "private checkpoint", 1600000000)
    put(outside, "quick-1", "outside checkpoint", 1700000000)
    put(outside, "1-2", "outside only", 1700000000)
    # The fixture has the SDK listing and metadata interface. Supply a native
    # load method that reads the exact file selected by the guard.
    def load(self, slot):
        return Path(self.filename(slot)).read_bytes()
    type(private).load = load
    ns["_vnf_install_private_save_guard"]()
    ns["renpy"].loadsave.location = outside
    assert outside.list() == ["quick-1"]
    assert outside.json("quick-1")["_save_name"] == "private checkpoint"
    assert outside.load("quick-1") == b"private checkpoint"
    ns["private_savedir"] = None
    assert outside.load("quick-1") == b"outside checkpoint"


@pytest.mark.parametrize("version", VERSIONS)
def test_a_debug_checkpoint_stays_in_the_private_folder_when_the_game_moved_config_savedir(tmp_path, version):
    # isolated() leaves config.savedir at the game's own folder B, as a game
    # that reassigns it does: the archive and the load's staging use the
    # private folder recorded at launch.
    save, ns, location, a, b, events, written = isolated(version, tmp_path)
    give_file_changes(type(a))
    ns["_vnf_install_private_save_guard"]()
    before = snapshot(tmp_path / "B")
    result = save(slot="_vnf_dbg_checkpoint", name="debug")
    assert result["success"] is True and written == ["_vnf_dbg_checkpoint"]
    archive = Path(a.directory, "vnflight", "_debug", "_vnf_dbg_checkpoint.save")
    assert archive.read_text(encoding="utf-8") == "debug" and files(a) == {}
    assert snapshot(tmp_path / "B") == before
    # A second checkpoint of that name is found in the private archive.
    again = save(slot="_vnf_dbg_checkpoint", name="debug 2")
    assert again["success"] is False and again["reason"] == "save_exists"
    assert snapshot(tmp_path / "B") == before


def test_full_project_uses_planned_directory_even_after_store_replacement(tmp_path, monkeypatch):
    import os
    import sys
    from types import SimpleNamespace
    from vnflight.launch_isolation import plan_launch

    source = tmp_path / "source"
    (source / "game").mkdir(parents=True)
    plan = plan_launch('"{}" "{}"'.format(sys.executable, source), handoff="environment",
                       save_slot="agent", project_container=tmp_path / "private",
                       multipersistent_directory=tmp_path / "private" / "multi")
    assert plan["save_isolation"] == "full"
    for key, value in plan["environment"].items():
        monkeypatch.setenv(key, value)
    root = Path(plan["save_root"])
    root.mkdir(exist_ok=True, parents=True)
    save, _, outside, _, _ = engine("8.5.2", tmp_path)
    ns = save.ns
    sdk = ns["renpy"]
    sdk.config.savedir = str(root)
    ns.update(_vnf_os_module=os, vnf_player=SimpleNamespace(enabled=True, save_slot=""),
              _vnf_original_savedir=None, private_savedir=None, private_location=None)
    helpers = load_shim_functions("_vnf_apply_initial_save_slot", "_vnf_apply_save_slot",
        "_vnf_rebuild_save_location", "_vnf_init_save_location", "_vnf_private_saves",
        "_vnf_shared_save_tag", namespace=ns)
    sdk.savelocation.init = helpers["_vnf_init_save_location"]
    ns.update({k: helpers[k] for k in ("_vnf_private_saves", "_vnf_shared_save_tag")})
    put(outside, "quick-1", "player", 1700000000)
    put(outside, "quick-2", "older", 1650000000)
    before = snapshot(tmp_path / "B")
    helpers["_vnf_apply_initial_save_slot"]()
    sdk.config.savedir = outside.directory
    sdk.loadsave.location.add(outside)
    (root / "quick-1.save").write_text("first", encoding="utf-8")
    assert save()["success"]
    assert snapshot(tmp_path / "B") == before
    assert (root / "quick-2.save").read_text() == "first"
    sdk.loadsave.location = sdk.savelocation.MultiLocation([outside])
    assert save()["success"]
    assert snapshot(tmp_path / "B") == before
    assert (root / "quick-2.save").read_text() == "new"


def test_legacy_encoded_secondary_location_keeps_native_directory(tmp_path):
    _, ns, _, a, _, _, _ = isolated('7.5.2', tmp_path)
    give_sdk_constructor('7.5.2', ns, type(a))
    outside = tmp_path / "caf\u00e9"
    directory = str(outside).encode("latin1", "backslashreplace")
    ns["renpy"].exports = NS(fsdecode=lambda s: str(outside) if s == directory else s)
    secondary = type(a)(directory)
    assert secondary.directory == directory
    assert secondary.persistent == str(outside / "persistent")
    assert not outside.exists()


def test_legacy_encoded_shared_checkpoint_uses_same_directory():
    renpy = NS(config=NS(savedir=b'caf\xe9'), loadsave=NS(location=None),
               exports=NS(fsdecode=lambda s: s.decode('cp1252')), savegame_suffix='.save')
    ns = load_shim_functions('_vnf_debug_paths', '_vnf_save_root', namespace={'renpy': renpy})
    archive, primary = ns['_vnf_debug_paths']('_vnf_dbg_1')
    assert archive == os.path.join('caf\u00e9', 'vnflight', '_debug', '_vnf_dbg_1.save')
    assert primary == os.path.join('caf\u00e9', '_vnf_dbg_1.save')
