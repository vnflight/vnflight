"""Scratch files with actual SDK writers, including swallowed rename failures."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace as NS
import zipfile

import pytest

from test_shim_static import load_shim_functions
from test_save_path_budget import save_system
from engine_inventory import sdk_fact


def system(tmp_path, engine="7.5.2", *, prior=True, count=2, failure=None):
    renpy = NS(version="owned SDK fixture", config=NS(developer=True, save=True), emscripten=False,
               exports=NS(fsdecode=os.fsdecode), savetoken=NS(sign_data=lambda data: b"fixture"),
               util=NS(expose_file=lambda path: None))
    lock = threading.RLock()
    injected = []
    native_os = NS(path=os.path, unlink=os.unlink, rename=os.rename)
    writer_env = dict(os=native_os, shutil=shutil, zipfile=zipfile, renpy=renpy)
    for name in ("safe_rename", "SaveRecord"):
        exec(compile(sdk_fact(engine, "loadsave.py:" + name), "SDK " + engine, "exec"), writer_env)
    # Run the native FileLocation/MultiLocation saving order, with only their
    # filesystem discovery and persistent-data scanners replaced.
    def method(class_name):
        env = dict(disk_lock=lock, renpy=renpy, pause_syncfs_count=0)
        source = sdk_fact(engine, "savelocation.py:sync_support") + '\n' + sdk_fact(
            engine, "savelocation.py:" + class_name + ".save")
        exec(compile(source, "SDK " + engine, "exec"), env)
        return env["save"]
    class FileLocation:
        save = method("FileLocation")
        def __init__(self, root):
            self.root = root
        def filename(self, slot):
            return str(self.root / (slot + ".save"))
        def sync(self):
            pass
        def scan(self):
            pass
    class MultiLocation:
        save = method("MultiLocation")
        def active_locations(self):
            return entries
        def newest(self, slot):
            def modified(entry):
                if isinstance(entry, FileLocation):
                    path = Path(entry.filename(slot))
                    return path.stat().st_mtime if path.exists() else None
                return entry.mtime(slot)
            copies = [(modified(entry), entry) for entry in self.active_locations()]
            return max((row for row in copies if row[0] is not None),
                       key=lambda row: row[0], default=(None, None))[1]
        def scan(self):
            if failure == "final_scan":
                injected.append("final_scan")
                raise OSError("final scan failed")
    entries = []
    old = {}
    for index in range(count):
        root = tmp_path / ("location-" + str(index))
        root.mkdir()
        entry = FileLocation(root)
        entries.append(entry)
        if prior:
            old[Path(entry.filename("named-checkpoint"))] = ("player-before-" + str(index)).encode()
    for path, data in old.items():
        path.write_bytes(data)
    location = MultiLocation()
    record_box, calls = [], []
    def save(slot, extra_info):
        calls.append(slot)
        if failure == "serialization":
            injected.append("serialization")
            raise ValueError("cannot pickle game value")
        if failure == "declined":
            injected.append("declined")
            return
        record = writer_env["SaveRecord"](b"", extra_info, b'{"_save_name":"owned"}', b"owned frozen state")
        record_box.append(record)
        location.save(slot, record)
        location.scan()
    renpy.loadsave = NS(location=location, save=save)
    renpy.savelocation = NS(disk_lock=lock, FileLocation=FileLocation)
    def rename(source, destination):
        assert Path(destination).name.startswith(".v"), "Native unsafe rename touched the real save"
        if failure == "native_rename" or (failure == "second_write" and Path(destination).parent == entries[-1].root):
            injected.append(failure)
            raise OSError("injected native rename failure")
        return os.rename(source, destination)
    native_os.rename = rename
    ns = load_shim_functions("_vnf_verified_save", "_vnf_replace_save_file", namespace={
        "renpy": renpy, "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str,
    })
    replace = ns["_vnf_replace_save_file"]
    def promotion(source, destination):
        if failure == "promotion":
            injected.append("promotion")
            raise OSError("injected atomic replacement failure")
        if (failure == "rollback" and Path(destination).parent == entries[-1].root):
            injected.append("rollback")
            raise OSError("second destination unavailable")
        if failure == "rollback" and Path(source).read_bytes() == old.get(Path(destination)):
            injected.append("rollback")
            raise OSError("restoration temporarily locked")
        return replace(source, destination)
    ns["_vnf_replace_save_file"] = promotion
    def run(overwrite=True):
        original_attributes = dict(vars(location))
        result = ns["_vnf_verified_save"]("named-checkpoint", "Owned checkpoint", overwrite)
        assert vars(location) == original_attributes
        assert all("write_file" not in vars(record) for record in record_box)
        # Another thread can acquire the engine lock after every outcome.
        acquired = []
        def probe():
            ok = lock.acquire(timeout=1)
            acquired.append(ok)
            if ok:
                lock.release()
        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(2)
        assert acquired == [True]
        return result
    return NS(run=run, ns=ns, old=old, entries=entries, location=location,
              records=record_box, calls=calls, injected=injected)


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.2.3", "8.5.2"])
@pytest.mark.parametrize("prior", [False, True])
def test_real_native_archives_replace_all_locations_and_preserve_copy_optimization(tmp_path, engine, prior):
    fixture = system(tmp_path, engine, prior=prior)
    assert fixture.run() is None
    data = []
    for entry in fixture.entries:
        path = Path(entry.filename("named-checkpoint"))
        with zipfile.ZipFile(path) as archive:
            assert archive.read("log") == b"owned frozen state"
            assert archive.read("extra_info") == b"Owned checkpoint"
        data.append(path.read_bytes())
        assert list(entry.root.iterdir()) == [path]
    assert data[0] == data[1]
    assert Path(fixture.records[0].first_filename).is_file()


def duplicate_destination(fixture, spelling="slash"):
    """Keep the native location callbacks, with two spellings of one file."""
    first = fixture.entries[0]
    alias = type(first)(first.root)
    if spelling == "slash":
        # Legacy Windows bootstrap joins basedir + '/game', whereas --savedir
        # retains backslashes. Repeated slashes exercise the same alias on POSIX.
        separator = "/" if os.name == "nt" else "//"
        alias.filename = lambda slot: str(first.root) + separator + slot + ".save"
    elif spelling == "dot":
        alias.filename = lambda slot: os.path.join(str(first.root), ".", slot + ".save")
    fixture.entries.insert(1, alias)
    callbacks = []
    for entry in fixture.entries:
        native_save = entry.save
        def save(slot, record, entry=entry, native_save=native_save):
            callbacks.append(("save", entry))
            return native_save(slot, record)
        entry.save = save
        entry.scan = lambda entry=entry: callbacks.append(("scan", entry))
    first_path = first.filename("named-checkpoint")
    alias_path = alias.filename("named-checkpoint")
    assert (first_path == alias_path) == (spelling == "same")
    assert os.path.normcase(os.path.abspath(first_path)) == os.path.normcase(os.path.abspath(alias_path))
    return callbacks


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.2.3", "8.5.2"])
@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("spelling", ["same", "slash", "dot"])
def test_native_duplicate_destinations_keep_callbacks_and_verify_one_write(tmp_path, engine, prior, spelling):
    fixture = system(tmp_path, engine, prior=prior)
    callbacks = duplicate_destination(fixture, spelling)
    promotions = []
    replace = fixture.ns["_vnf_replace_save_file"]
    def promote(source, destination):
        promotions.append(destination)
        replace(source, destination)
    fixture.ns["_vnf_replace_save_file"] = promote
    assert fixture.run() is None
    assert callbacks == [(kind, entry) for entry in fixture.entries for kind in ("save", "scan")]
    unique = [fixture.entries[0], fixture.entries[-1]]
    assert promotions == [entry.filename("named-checkpoint") for entry in unique]
    for entry in unique:
        path = Path(entry.filename("named-checkpoint"))
        with zipfile.ZipFile(path) as archive:
            assert archive.testzip() is None and archive.read("log") == b"owned frozen state"
        assert list(entry.root.iterdir()) == [path]


def assert_files_restored_after_game_code(result):
    """The native save ran its game callbacks before failing."""
    assert result["reason"] == "save_failed_after_game_code" and not result["success"]
    assert result["save_files_unchanged"] is True and "execution_applied" not in result
    assert result["mutation_may_have_applied"] is True and result["retry_safe"] is False


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.2.3", "8.5.2"])
def test_native_duplicate_destination_does_not_authorize_overwrite(tmp_path, engine):
    fixture = system(tmp_path, engine)
    callbacks = duplicate_destination(fixture)
    result = fixture.run(overwrite=False)
    assert_files_restored_after_game_code(result)
    assert callbacks == []
    assert all(path.read_bytes() == data for path, data in fixture.old.items())


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.2.3", "8.5.2"])
@pytest.mark.parametrize("prior", [False, True])
def test_native_duplicate_write_detects_intervening_change_without_replacing_it(tmp_path, engine, prior):
    fixture = system(tmp_path, engine, prior=prior)
    callbacks = duplicate_destination(fixture)
    first, alias, last = fixture.entries
    path = Path(first.filename("named-checkpoint"))
    scan = first.scan
    def changed_scan():
        scan()
        path.write_bytes(b"changed after the first native location")
    first.scan = changed_scan
    result = fixture.run()
    assert result["reason"] == "save_write_unconfirmed" and result["mutation_may_have_applied"]
    assert not result["retry_safe"]
    assert callbacks == [("save", first), ("scan", first), ("save", alias)]
    assert path.read_bytes() == b"changed after the first native location"
    assert result["unresolved_locations"] == [str(path)]
    assert len(result["recovery_files"]) == int(prior)
    if prior:
        assert Path(result["recovery_files"][0]).read_bytes() == fixture.old[path]
        assert Path(last.filename("named-checkpoint")).read_bytes() == fixture.old[Path(last.filename("named-checkpoint"))]
    else:
        assert not Path(last.filename("named-checkpoint")).exists()


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.2.3", "8.5.2"])
@pytest.mark.parametrize("prior", [False, True])
def test_native_duplicate_destination_downstream_failure_rolls_back_once(tmp_path, engine, prior):
    fixture = system(tmp_path, engine, prior=prior, failure="second_write")
    callbacks = duplicate_destination(fixture)
    first, alias, last = fixture.entries
    result = fixture.run()
    assert "second_write" in fixture.injected
    assert_files_restored_after_game_code(result)
    assert callbacks == [("save", first), ("scan", first), ("save", alias), ("scan", alias), ("save", last)]
    for entry in (first, last):
        path = Path(entry.filename("named-checkpoint"))
        if prior:
            assert path.read_bytes() == fixture.old[path]
            assert list(entry.root.iterdir()) == [path]
        else:
            assert not list(entry.root.iterdir())


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("failure", ["native_rename", "second_write", "promotion", "final_scan", "serialization", "declined"])
@pytest.mark.parametrize("prior", [False, True])
def test_failed_save_never_loses_old_slot_or_reports_success(tmp_path, engine, failure, prior):
    fixture = system(tmp_path, engine, prior=prior, failure=failure)
    result = fixture.run()
    assert failure in fixture.injected
    # A save that returned without writing was still called: its game code
    # may have run before it declined.
    assert_files_restored_after_game_code(result)
    for entry in fixture.entries:
        path = Path(entry.filename("named-checkpoint"))
        if prior:
            assert path.read_bytes() == fixture.old[path]
            assert list(entry.root.iterdir()) == [path]
        else:
            assert not list(entry.root.iterdir())


def test_failed_restoration_retains_old_bytes_and_reports_terminal_uncertainty(tmp_path):
    fixture = system(tmp_path, failure="rollback")
    result = fixture.run()
    assert result["reason"] == "save_write_unconfirmed" and result["mutation_may_have_applied"]
    assert not result["retry_safe"] and result["pending"] is False
    assert len(result["recovery_files"]) == len(result["unresolved_locations"]) == 1
    original = Path(result["unresolved_locations"][0])
    assert Path(result["recovery_files"][0]).read_bytes() == fixture.old[original]
    assert original.read_bytes() != fixture.old[original]
    other = Path(fixture.entries[1].filename("named-checkpoint"))
    assert other.read_bytes() == fixture.old[other]


def test_overwrite_is_rechecked_after_serialization(tmp_path):
    fixture = system(tmp_path)
    result = fixture.run(overwrite=False)
    assert_files_restored_after_game_code(result)
    assert all(path.read_bytes() == value for path, value in fixture.old.items())


def another_writer_lands_first(fixture, key):
    """An independent save completes after the final check, just before promotion."""
    real = fixture.ns[key]
    def promote(source, destination):
        if not os.path.exists(destination):
            with open(destination, "xb") as target, zipfile.ZipFile(target, "w") as other:
                other.writestr("log", b"independent checkpoint")
        return real(source, destination)
    fixture.ns[key] = promote


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.2.3", "8.5.2"])
def test_a_save_landing_before_promotion_is_kept_without_overwrite(tmp_path, engine):
    fixture = system(tmp_path, engine, prior=False, count=1)
    another_writer_lands_first(fixture, "_vnf_create_save_file")
    result = fixture.run(overwrite=False)
    assert_files_restored_after_game_code(result)
    assert "overwrite was not authorized" in result["native_error"]
    target = Path(fixture.entries[0].filename("named-checkpoint"))
    with zipfile.ZipFile(target) as archive:
        assert archive.read("log") == b"independent checkpoint"
    assert list(target.parent.iterdir()) == [target]  # No staging file is left behind.


def test_a_save_landing_before_promotion_is_replaced_with_overwrite(tmp_path):
    fixture = system(tmp_path, prior=False, count=1)
    another_writer_lands_first(fixture, "_vnf_replace_save_file")
    assert fixture.run(overwrite=True) is None
    target = Path(fixture.entries[0].filename("named-checkpoint"))
    with zipfile.ZipFile(target) as archive:
        assert archive.read("log") == b"owned frozen state"


def windows_rename(source, destination):
    """Windows rename semantics on any host: an existing target is never replaced."""
    if os.path.lexists(destination):
        raise FileExistsError(17, "Cannot create a file when that file already exists", destination)
    os.replace(source, destination)


def as_platform(platform, function):
    """Call function with os.name reporting platform, restored before any
    assertion: pytest's own failure report must see the real platform."""
    def call(*args):
        real = os.name
        os.name = platform
        try:
            return function(*args)
        finally:
            os.name = real
    return call


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_create_save_file_never_replaces_an_existing_file(tmp_path, monkeypatch, platform):
    create = as_platform(platform, load_shim_functions("_vnf_create_save_file")["_vnf_create_save_file"])
    # The rename it may use behaves like the simulated platform's, whatever the host.
    monkeypatch.setattr(os, "rename", windows_rename if platform == "nt" else os.replace)
    stage, target = tmp_path / ".vstage", tmp_path / "1-1.save"
    stage.write_bytes(b"ours")
    target.write_bytes(b"theirs")
    with pytest.raises(OSError):
        create(str(stage), str(target))
    assert target.read_bytes() == b"theirs" and stage.read_bytes() == b"ours"
    target.unlink()
    assert create(str(stage), str(target)) is True
    assert target.read_bytes() == b"ours" and not stage.exists()


@pytest.mark.parametrize("missing", ["EPERM", "EOPNOTSUPP", "no_link_function"])
def test_create_save_file_without_hard_links_moves_nothing(tmp_path, monkeypatch, missing):
    """No placeholder-then-rename: another writer's save landing meanwhile is never replaced."""
    import errno
    create = as_platform("posix", load_shim_functions("_vnf_create_save_file")["_vnf_create_save_file"])
    if missing == "no_link_function":
        monkeypatch.delattr(os, "link")
    else:
        def no_links(source, destination):
            raise OSError(getattr(errno, missing), "hard links unsupported")
        monkeypatch.setattr(os, "link", no_links)
    renamed = []
    monkeypatch.setattr(os, "rename", lambda *args: renamed.append(args))
    stage, target = tmp_path / ".vstage", tmp_path / "1-1.save"
    stage.write_bytes(b"ours")
    assert create(str(stage), str(target)) is False
    assert not target.exists() and stage.read_bytes() == b"ours" and renamed == []
    target.write_bytes(b"theirs")  # A slot taken meanwhile still refuses as taken.
    if missing != "no_link_function":
        with pytest.raises(OSError):
            create(str(stage), str(target))
    assert target.read_bytes() == b"theirs"


@pytest.mark.parametrize("engine", ["6.99.4", "8.5.2"])
def test_a_new_save_without_hard_links_refuses_unless_overwrite_is_given(tmp_path, engine):
    for name in ("refused", "allowed"):
        (tmp_path / name).mkdir()
    fixture = system(tmp_path / "refused", engine, prior=False, count=1)
    fixture.ns["_vnf_create_save_file"] = lambda source, destination: False
    result = fixture.run(overwrite=False)
    assert result["reason"] == "save_no_replace_unavailable" and result["success"] is False
    assert result["save_files_unchanged"] is True and result["mutation_may_have_applied"] is True
    assert "overwrite" in result["error"]
    assert list(fixture.entries[0].root.iterdir()) == []  # No save, no staging file.
    fixture = system(tmp_path / "allowed", engine, prior=False, count=1)
    fixture.ns["_vnf_create_save_file"] = lambda source, destination: False
    assert fixture.run(overwrite=True) is None


def test_same_timestamp_write_is_verified_by_content(tmp_path):
    fixture = system(tmp_path)
    old_times = {path: path.stat().st_mtime for path in fixture.old}
    replace = fixture.ns["_vnf_replace_save_file"]
    def promote(source, destination):
        replace(source, destination)
        old = old_times[Path(destination)]
        os.utime(destination, (old, old))
    fixture.ns["_vnf_replace_save_file"] = promote
    assert fixture.run() is None
    assert all(path.read_bytes() != old for path, old in fixture.old.items())


def test_original_instance_save_hook_is_restored(tmp_path):
    fixture = system(tmp_path)
    original = fixture.location.save
    called = []
    def shadow(slot, record):
        called.append(slot)
        return original(slot, record)
    fixture.location.save = shadow
    assert fixture.run() is None
    assert fixture.location.save is shadow and called == ["named-checkpoint"]


def test_unverifiable_backend_refuses_before_native_save():
    called = []
    ns = load_shim_functions("_vnf_verified_save", namespace={
        "renpy": NS(loadsave=NS(location=object(), save=lambda *a, **kw: called.append(True)))})
    result = ns["_vnf_verified_save"]("owned", "Owned", True)
    assert result["reason"] == "save_backend_unverifiable"
    assert not result["mutation_may_have_applied"] and not called


def test_control_exception_restores_written_slot_and_propagates(tmp_path):
    fixture = system(tmp_path)
    class NativeControl(Exception):
        pass
    native_save = fixture.ns["renpy"].loadsave.save
    def save(slot, **kw):
        native_save(slot, **kw)
        raise NativeControl()
    fixture.ns["renpy"].loadsave.save = save
    fixture.ns["_VNF_CONTROL_EXCEPTIONS"] = (NativeControl,)
    with pytest.raises(NativeControl):
        fixture.run()
    assert all(path.read_bytes() == old for path, old in fixture.old.items())
    assert "save" not in vars(fixture.location)


@pytest.mark.parametrize("character", list('<>:"|?*') + ["\n", "\t", "\x01"])
def test_invalid_portable_slot_refuses_before_serialization(character):
    fixture = save_system()
    assert fixture.save(slot="named-" + character + "slot")["success"] is False
    assert fixture.calls == []


@pytest.mark.parametrize("ending", [".", " "])
def test_trailing_slot_alias_refuses_before_serialization(ending):
    fixture = save_system()
    assert fixture.save(slot="named-slot" + ending)["success"] is False
    assert fixture.calls == []


@pytest.mark.parametrize('timing', ['initial', 'cached', 'absent', 'replacement', 'second', 'last_moment', 'late_sync', 'double_sync', 'hidden', 'wrong_owner', 'control'])
def test_shared_overwrite_stays_bound_to_the_versions_approved_before_serialization(tmp_path, timing):
    fixture = system(tmp_path, engine='7.5.2', prior=False, count=2)
    renpy = fixture.ns['renpy']
    renpy.store = NS()
    slot = '1-1'
    paths = [Path(entry.filename(slot)) for entry in fixture.entries]
    tag = 'a' * 32

    def write(path, owned=False):
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('log', b'previous' if owned else b'player state')
            metadata = {'_vnf_owner': tag} if owned else {}
            archive.writestr('json', json.dumps(metadata))

    def metadata(path):
        with zipfile.ZipFile(path) as archive:
            return json.loads(archive.read('json'))

    if timing in ('initial', 'cached', 'hidden', 'wrong_owner'):
        write(paths[0])
    elif timing in ('replacement', 'second', 'late_sync', 'double_sync', 'control'):
        write(paths[0], owned=True)
    for entry, path in zip(fixture.entries, paths):
        entry.json = lambda slot, path=path: metadata(path)
    renpy.loadsave.list_slots = lambda: [slot] if paths[0].exists() else []
    renpy.loadsave.slot_json = lambda slot: {'_vnf_owner': tag} if timing == 'cached' else metadata(paths[0])
    original = renpy.loadsave.save

    def serialize(slot, extra_info):
        if timing in ('absent', 'replacement', 'second'):
            write(paths[1 if timing == 'second' else 0])
        original(slot, extra_info)

    renpy.loadsave.save = serialize
    events = []
    ns = load_shim_functions('_vnf_cmd_save', '_vnf_verified_save', namespace=dict(
        renpy=renpy, _vnf_os=os, _vnf_client=NS(push_event=events.append),
        _vnf_receipt=lambda **kw: kw, _vnf_log=lambda *a: None))
    ns['_vnf_shared_save_tag'] = lambda: tag
    if timing in ('hidden', 'wrong_owner'):
        lookup = ns['_vnf_location_copy']

        def during_lookup(entry, slot, tag, loaded):
            if entry is not fixture.entries[0]:
                return lookup(entry, slot, tag, loaded)
            original = paths[0].rename(tmp_path / 'away')
            try:
                if timing == 'wrong_owner':
                    write(paths[0], owned=True)
                return lookup(entry, slot, tag, loaded)
            finally:
                original.replace(paths[0])

        ns['_vnf_location_copy'] = during_lookup
    if timing == 'last_moment':
        another_writer_lands_first(NS(ns=ns), '_vnf_create_save_file')
    if timing in ('late_sync', 'double_sync'):
        replace = ns['_vnf_replace_save_file']

        def sync_just_before_move(source, destination):
            write(paths[0])
            replace(source, destination)
            if timing == 'double_sync':
                paths[0].write_bytes(b'another sync')

        ns['_vnf_replace_save_file'] = sync_just_before_move
    result = ns['_vnf_cmd_save']('save', dict(slot=slot, overwrite=True)) or events[-1]
    if timing == 'double_sync':
        assert paths[0].read_bytes() == b'another sync'
        assert result['reason'] == 'save_write_unconfirmed'
        assert {zipfile.ZipFile(p).read('log') for p in result['recovery_files']} == {b'player state', b'previous'}
        return
    if timing == 'cached':
        assert result['reason'] == 'save_not_own'
    assert result['success'] is (timing == 'control'), result
    expected = {'control': b'owned frozen state', 'second': b'previous',
                'last_moment': b'independent checkpoint'}
    with zipfile.ZipFile(paths[0]) as archive:
        assert archive.read('log') == expected.get(timing, b'player state')
    if timing == 'second':
        with zipfile.ZipFile(paths[1]) as archive:
            assert archive.read('log') == b'player state'


@pytest.mark.parametrize('prior', [False, True])
def test_shared_rollback_keeps_an_intervening_sync_and_real_recovery_files(tmp_path, prior):
    fixture = system(tmp_path, '7.5.2', prior=False, count=2, failure='second_write')
    renpy = fixture.ns['renpy']
    renpy.store = NS()
    path = Path(fixture.entries[0].filename('1-1'))
    if prior:
        path.write_bytes(b'original')
    renpy.loadsave.list_slots = lambda: ['1-1'] if prior else []
    renpy.loadsave.slot_json = lambda slot: {}
    fixture.entries[0].json = renpy.loadsave.slot_json
    ns = load_shim_functions('_vnf_cmd_save', namespace=dict(
        renpy=renpy, _vnf_os=os, _vnf_receipt=lambda **kw: kw, _vnf_log=lambda *a: None))
    ns['_vnf_shared_save_tag'] = lambda: 'mine'
    original_move = ns['_vnf_replace_save_file']
    original_create = ns['_vnf_create_save_file']

    def move(source, target):
        if not prior and Path(source) == path:
            path.write_bytes(b'sync')
        original_move(source, target)

    def publish(source, target):
        restoring = Path(source).read_bytes() == b'original'
        created = original_create(source, target)
        if prior and restoring:
            path.write_bytes(b'sync')
        return created

    ns.update(_vnf_replace_save_file=move, _vnf_create_save_file=publish)
    result = ns['_vnf_cmd_save']('save', dict(slot='1-1', overwrite=prior, other=prior))
    assert path.read_bytes() == b'sync'
    assert result['reason'] == 'save_write_unconfirmed'
    if prior:
        assert [Path(f).read_bytes() for f in result['recovery_files']] == [b'original']
