"""Credential preparation: real storage/process boundaries, no production activation."""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from vnflight import credentials as c


def test_link_probe_below_regular_file_is_absent(tmp_path):
    executable = tmp_path / 'game'
    executable.write_bytes(b'owned executable stand-in')
    assert c.is_path_link(executable / 'saves') is False
    assert c.is_path_link(executable / 'nested' / 'saves') is False
    assert executable.read_bytes() == b'owned executable stand-in'


@pytest.mark.parametrize('error_number', [errno.EACCES, errno.EIO, errno.ELOOP],
                         ids=['permission', 'io', 'link_loop'])
def test_link_probe_does_not_hide_lookup_failures(tmp_path, monkeypatch, error_number):
    target = tmp_path / 'saves'
    failure = OSError(error_number, 'lookup failed')
    def fail_lookup(path):
        assert path == target
        raise failure
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'lstat', fail_lookup)
        with pytest.raises(OSError) as caught:
            c.is_path_link(target)
    assert caught.value is failure


def binding(bridge="bridge-a", game="game-a", slot=1):
    return c.CredentialBinding("http://localhost:8385/", bridge, game, slot)


def credential(role="slot", token="private-secret", target=None):
    target = target or binding()
    if role != "slot":
        target = target.bridge_only()
    return c.Credential(role, target, token)


def record(name="game-a"):
    return {"game_id": name, "slot_id": None, "slot_token": "secret-" + name,
            "status": "pending"}


@pytest.mark.parametrize('process', [
    dict(pid=42, created_at=1234.5, executable='C:/Owned/game.exe'),
    dict(pid=42, created_at=1234.5, executable='/owned/game', linux_uid=1000,
         linux_start_ticks=12345, linux_boot_id='fixture-boot'),
])
def test_spawn_identity_survives_session_round_trip(tmp_path, process):
    path = tmp_path / 'session.json'
    initial = c.new_session(binding())
    initial['reservations']['game-a'] = record()
    c.update_session(path, lambda doc: doc['reservations']['game-a'].update(process=process), initial=initial)
    assert c.load_session(path)['reservations']['game-a']['process'] == process


@pytest.mark.parametrize('key,value', [
    ('cleanup_pending', 1), ('cleanup_pending', 'yes'),
    ('exit_observation', {'pid': 42}), ('exit_observation', None),
])
def test_invalid_exit_evidence_is_refused(key, value):
    initial = c.new_session(binding())
    initial['reservations']['game-a'] = dict(record(), **{key: value})
    with pytest.raises(c.SessionFormatError):
        c.validate_session(initial)


def child(code, *args, env=None):
    child_env = dict(os.environ if env is None else env)
    child_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    return subprocess.Popen([sys.executable, "-c", code, *map(str, args)], env=child_env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(process):
    try:
        out, err = process.communicate(timeout=15)
    except BaseException:
        process.kill()
        process.communicate()
        raise
    assert process.returncode == 0, err
    return out


def test_resolution_and_secret_redaction():
    slot = credential()
    result = c.resolve_credentials("agent", binding(), stored={"slot": slot},
                                  environment={"VNFLIGHT_SLOT_CAPABILITY": slot.token})
    assert result.slot == slot
    assert slot.token not in repr(result)
    replacement = credential(token="explicit")
    assert c.resolve_credentials("agent", binding(), explicit={"slot": replacement},
                                 stored={"slot": slot}).slot == replacement
    filled = c.resolve_credentials("agent", binding(), stored={"slot": binding()},
                                   environment={"VNFLIGHT_SLOT_CAPABILITY": "new"})
    assert filled.slot.token == "new"


@pytest.mark.parametrize("kwargs", [
    {"explicit": {"slot": None}},
    {"explicit": {"slot": credential(target=binding(bridge="other"))}},
    {"explicit": {"slot": credential(target=binding(game="other"))}},
    {"explicit": {"slot": credential(target=binding(slot=2))}},
    {"explicit": {"slot": credential("launcher")}},
    {"environment": {"VNFLIGHT_SLOT_CAPABILITY": "wrong"}},
    {"environment": {"VNFLIGHT_SLOT_CAPABILITY": ""}},
    {"environment": {"VNFLIGHT_TOKEN": "retired"}},
    {"environment": {"VNFLIGHT_ADMIN_TOKEN": "admin"}},
    {"explicit": {"admin": credential("admin")}},
])
def test_invalid_input_never_falls_back(kwargs):
    with pytest.raises(c.CredentialError) as caught:
        c.resolve_credentials("agent", binding(), stored={"slot": credential()}, **kwargs)
    assert "private-secret" not in str(caught.value)


def test_agent_rejects_shared_operator_record():
    with pytest.raises(c.CredentialError):
        c.resolve_credentials("agent", binding(), stored={"admin": credential("admin")})
    assert c.resolve_credentials("operator", binding(), stored={
        "admin": credential("admin"), "slot": credential()}).admin is not None
    with pytest.raises(c.CredentialError):
        c.resolve_credentials("agent", binding(), environment={"VNFLIGHT_SLOT_CAPABILITY": "x"})
    with pytest.raises(c.CredentialError):
        c.resolve_credentials("operator", binding(), environment={"VNFLIGHT_PRINCIPAL": "agent"})


def test_session_selection_and_explicit_credential_file(tmp_path):
    session = c.new_session(binding())
    session["reservations"] = {"game-a": record(), "game-b": record("game-b")}
    assert c.session_credentials(session) == {}
    session["active_reservation"] = "game-a"
    assert c.session_credentials(session) == {}  # not reserved at the bridge yet
    session["reservations"]["game-a"].update(slot_id=1, status="claimed")
    session["reservations"]["game-b"].update(slot_id=2, status="ended")
    assert c.session_credentials(session)["slot"].binding == binding()
    assert c.session_credentials(session, "game-b")["slot"].binding.slot_id == 2
    with pytest.raises(c.CredentialError):
        c.session_credentials(session, "absent")
    path = tmp_path / "credential.json"
    path.write_text(json.dumps({"role": "launcher", "bridge_url": "http://localhost:8385",
        "bridge_launch_id": "bridge-a", "token": "secret"}), encoding="utf-8")
    assert c.load_credential_file(path).role == c.CredentialRole.LAUNCHER
    path.write_text('{"token":"secret","token":"other"}', encoding="utf-8")
    with pytest.raises(c.CredentialError):
        c.load_credential_file(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
def test_real_windows_sharing_violation_retries(tmp_path):
    import ctypes
    from ctypes import wintypes
    import threading
    path = tmp_path / "session.json"
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # Permit reading, but not deletion/replace, until the reader closes its handle.
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value
    timer = threading.Timer(.12, lambda: kernel.CloseHandle(handle))
    timer.start()
    try:
        c.update_session(path, lambda value: value.update(launcher_token="after-close"))
    finally:
        timer.join()
    assert c.load_session(path)["launcher_token"] == "after-close"


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
def test_concurrent_session_readers_do_not_block_atomic_replacement(tmp_path):
    path = tmp_path / "session.json"
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    stop = tmp_path / 'stop'
    code = '''import json,sys,time
from pathlib import Path
from vnflight.credentials import load_session
path,stop,ready=map(Path,sys.argv[1:])
ready.touch()
reads=0
deadline=time.monotonic()+20
while not stop.exists() and time.monotonic()<deadline:
    doc=load_session(path)
    assert doc['principal']=='operator'
    reads+=1
assert reads>0
print(reads)
'''
    children = [child(code, path, stop, tmp_path / ('ready-' + str(i))) for i in range(3)]
    try:
        deadline = time.monotonic() + 10
        while not all((tmp_path / ('ready-' + str(i))).exists() for i in range(3)):
            assert time.monotonic() < deadline, 'reader startup timed out'
            time.sleep(.01)
        for i in range(50):
            c.update_session(path, lambda doc: doc.update(launcher_token='revision-' + str(i)))
    finally:
        stop.touch()
        results = [finish(process) for process in children]
    assert all(int(result.strip()) > 0 for result in results)
    assert c.load_session(path)['launcher_token'] == 'revision-49'


def test_read_under_existing_session_lock_does_not_reacquire_it(tmp_path):
    path = tmp_path / 'session.json'
    c.update_session(path, lambda doc: None, initial=c.new_session(binding()))
    with c.session_lock(path):
        assert c.load_session(path)['principal'] == 'operator'


@pytest.mark.parametrize("url", ["http://example.com", "https://127.0.0.1", "http://127.0.0.1/x",
    "http://user:secret@localhost", "http://127.0.0.1:0", "http://127.0.0.1?x=1"])
def test_targets_refuse_nonlocal_or_ambiguous_urls(url):
    with pytest.raises(c.CredentialError):
        c.CredentialBinding(url, "b")


def test_typed_file_binding_and_paths(tmp_path):
    document = {"role": "slot", "token": "x", "bridge_url": "http://localhost:8385",
                "bridge_launch_id": "b", "game_launch_id": "g", "slot_id": 1}
    assert c.credential_from_document(document).binding.bridge_url == "http://127.0.0.1:8385"
    document["admin"] = "leak"
    with pytest.raises(c.CredentialError):
        c.credential_from_document(document)
    assert c.operator_session_path(tmp_path, binding()) != c.operator_session_path(tmp_path, binding("new"))
    assert c.operator_session_path(tmp_path, binding()) == c.operator_session_path(tmp_path,
        c.CredentialBinding("http://127.0.0.1:8385", "bridge-a"))
    assert c.agent_session_path(tmp_path, "../../x").parent == tmp_path / "sessions" / "agents"


def test_real_child_environment_is_sanitized(tmp_path):
    parent = dict(os.environ, VNFLIGHT_ADMIN_TOKEN="admin", VNFLIGHT_SLOT_TOKEN="old",
                  VNFLIGHT_TOKEN="legacy", VNFLIGHT_SESSION_ENVELOPE="old-file")
    before = parent.copy()
    env = c.build_child_env(parent, kind="agent", data_dir=tmp_path, session_file=tmp_path / "session.json")
    result = json.loads(finish(child("import os,json; print(json.dumps(dict(os.environ)))", env=env)))
    assert result["VNFLIGHT_PRINCIPAL"] == "agent"
    assert result["VNFLIGHT_DATA_DIR"] == str(tmp_path)
    assert not {"VNFLIGHT_ADMIN_TOKEN", "VNFLIGHT_TOKEN", "VNFLIGHT_SLOT_TOKEN"} & result.keys()
    game_env = c.build_child_env(env, kind="game", shim_token="game", game_id="fixture", game_launch_id="launch",
                                 bridge_url="http://localhost:8385")
    result = json.loads(finish(child("import os,json; print(json.dumps(dict(os.environ)))", env=game_env)))
    assert result["VNFLIGHT_SHIM_TOKEN"] == "game"
    assert json.loads(result["VNFLIGHT_GAME_ID"]) == "fixture"
    assert "VNFLIGHT_SLOT_TOKEN" not in result
    assert not {"VNFLIGHT_PRINCIPAL", "VNFLIGHT_SESSION_ENVELOPE", "VNFLIGHT_ADMIN_TOKEN",
                "VNFLIGHT_DATA_DIR"} & result.keys()
    assert parent == before


def test_game_environment_is_fully_owned_by_launch():
    shim_keys = {"VNFLIGHT_BRIDGE_URL", "VNFLIGHT_SAVE_SLOT", "VNFLIGHT_DEBUG",
                 "VNFLIGHT_DEBUG_LOGS", "VNFLIGHT_ENABLED", "VNFLIGHT_MOVE_HOST_POINTER",
                 "VNFLIGHT_LAUNCH_ID", "VNFLIGHT_SHIM_TOKEN", "VNFLIGHT_GAME_ID", "VNFLIGHT_STRICT_ACTION_BINDINGS",
                 "VNFLIGHT_EXTERNAL_LINKS"}
    parent = {key.lower(): "stray" for key in shim_keys}
    before = parent.copy()
    defaults = c.build_child_env(parent, kind="game", shim_token="own", game_id="fixture", game_launch_id="g",
                                bridge_url="http://localhost:8385")
    assert defaults == {"VNFLIGHT_BRIDGE_URL": "http://127.0.0.1:8385",
                        "VNFLIGHT_SHIM_TOKEN": "own", "VNFLIGHT_GAME_ID": '"fixture"', "VNFLIGHT_LAUNCH_ID": "g",
                        "VNFLIGHT_ENABLED": "1", "VNFLIGHT_DEBUG": "0",
                        "VNFLIGHT_STRICT_ACTION_BINDINGS": "0", "VNFLIGHT_EXTERNAL_LINKS": "return"}
    configured = c.build_child_env(parent, kind="game", shim_token="own", game_id="fixture", game_launch_id="g",
        bridge_url="http://localhost:8385", save_slot="agent-1", enabled=False, debug=True,
        debug_logs="own-log", move_host_pointer=False)
    assert set(configured) == shim_keys
    assert configured["VNFLIGHT_SAVE_SLOT"] == "agent-1"
    assert configured["VNFLIGHT_DEBUG_LOGS"] == "own-log"
    assert configured["VNFLIGHT_MOVE_HOST_POINTER"] == "0"
    assert configured["VNFLIGHT_ENABLED"] == "0"
    assert configured["VNFLIGHT_DEBUG"] == "1"
    assert parent == before
    with pytest.raises(c.CredentialError):
        c.build_child_env(parent, kind="game", shim_token="own", game_id="fixture", game_launch_id="g")


@pytest.mark.parametrize("secret", [" bad ", "", "mismatched"])
def test_invalid_environment_refuses_even_with_explicit_credential(secret):
    with pytest.raises(c.CredentialError):
        c.resolve_credentials("agent", binding(), explicit={"slot": credential()},
            environment={"VNFLIGHT_SLOT_CAPABILITY": secret}, stored={"slot": credential()})


def test_crashed_writer_temporary_is_cleaned_without_touching_neighbors(tmp_path):
    path = tmp_path / "s.json"
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    original = path.read_bytes()
    process = child('''import os,sys
from vnflight import credentials as c
c.os.replace = lambda *args: os._exit(41)
c.update_session(sys.argv[1], lambda s: s.update(launcher_token='interrupted'))
''', path)
    process.communicate(timeout=15)
    assert process.returncode == 41
    stale, = tmp_path.glob("s.json.*.tmp")
    old = time.time() - 600
    os.utime(stale, (old, old))
    recent = tmp_path / "s.json.abcdefgh.tmp"
    recent.write_text("keep")
    neighbor = tmp_path / "other.json.abcdefgh.tmp"
    neighbor.write_text("keep")
    os.utime(neighbor, (old, old))
    directory = tmp_path / "s.json.12345678.tmp"
    directory.mkdir()
    os.utime(directory, (old, old))
    assert path.read_bytes() == original
    c.update_session(path, lambda value: None)
    assert not stale.exists()
    assert recent.read_text() == neighbor.read_text() == "keep"
    assert directory.is_dir()
    assert path.read_bytes() == original


def test_private_writer_crash_cleanup_keeps_live_and_foreign_files(tmp_path):
    path = tmp_path / "operator.json"
    c.write_private_document(path, {"token": "original"})
    process = child('''import os,sys
from vnflight import credentials as c
c.os.replace = lambda *args: os._exit(41)
c.write_private_document(sys.argv[1], {'token': 'interrupted'})
''', path)
    process.communicate(timeout=15)
    assert process.returncode == 41
    stale, = tmp_path.glob("operator.json.*.tmp")
    old = time.time() - 600
    legacy = tmp_path / "operator.json.tmp-abcdefgh"
    legacy.write_text("old private document")
    for candidate in (stale, legacy):
        os.utime(candidate, (old, old))
    recent = tmp_path / "operator.json.tmp-12345678"
    recent.write_text("keep recent")
    foreign = tmp_path / "other.json.tmp-abcdefgh"
    foreign.write_text("keep foreign")
    os.utime(foreign, (old, old))
    directory = tmp_path / "operator.json.tmp-87654321"
    directory.mkdir()
    os.utime(directory, (old, old))
    c.write_private_document(path, {"token": "replacement"})
    assert not stale.exists() and not legacy.exists()
    assert recent.read_text() == "keep recent"
    assert foreign.read_text() == "keep foreign"
    assert directory.is_dir()
    assert json.loads(path.read_text())["token"] == "replacement"


def test_directory_sync_follows_replace_and_failure_is_not_retried(tmp_path, monkeypatch):
    path = tmp_path / "s.json"
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    calls = []
    replace = os.replace
    def recorded_replace(source, target):
        calls.append("replace")
        replace(source, target)
    def failed_sync(directory):
        calls.append("sync")
        raise PermissionError("directory sync failed")
    monkeypatch.setattr(c.os, "replace", recorded_replace)
    monkeypatch.setattr(c, "_session_sync_directory", failed_sync)
    with pytest.raises(PermissionError):
        c.update_session(path, lambda value: value.update(launcher_token="written"))
    assert calls == ["replace", "sync"]
    assert c.load_session(path)["launcher_token"] == "written"


def test_posix_directory_sync_syscalls(tmp_path, monkeypatch):
    from types import SimpleNamespace
    calls = []
    proxy = SimpleNamespace(name="posix", O_RDONLY=0, O_DIRECTORY=123,
        open=lambda path, flags: calls.append((path, flags)) or 42,
        fsync=lambda fd: calls.append(("sync", fd)),
        close=lambda fd: calls.append(("close", fd)))
    monkeypatch.setattr(c, "os", proxy)
    c._session_sync_directory(tmp_path)
    assert calls == [(tmp_path, 123), ("sync", 42), ("close", 42)]


def test_round_trip_and_missing_files(tmp_path):
    path = tmp_path / "private" / "session.json"
    with pytest.raises(FileNotFoundError):
        c.load_session(path)
    with pytest.raises(FileNotFoundError):
        c.update_session(path, lambda value: None)
    initial = c.new_session(binding())
    c.update_session(path, lambda value: value["reservations"].update({"game-a": record()}), initial=initial)
    assert c.load_session(path)["reservations"]["game-a"] == record()
    before = path.read_bytes()
    with pytest.raises(c.SessionFormatError):
        c.update_session(path, lambda value: value["bridge"].update(bridge_launch_id="other"))
    assert path.read_bytes() == before
    with pytest.raises(c.SessionFormatError):
        c.update_session(path, lambda value: None, initial=c.new_session(binding("wrong")))
    def failed_mutation(value):
        value["reservations"].clear()
        raise RuntimeError("interrupted update")
    with pytest.raises(RuntimeError):
        c.update_session(path, failed_mutation)
    assert path.read_bytes() == before


@pytest.mark.parametrize("change", [
    lambda s: s.update(version=True),
    lambda s: s.update(active_reservation="missing"),
    lambda s: s.update(admin_token="must-not-store-admin"),
    lambda s: s["reservations"]["g"].update(slot_id=True),
    lambda s: s["reservations"]["g"].update(status="claimed"),
    lambda s: s["reservations"]["g"].update(process={"pid": 1}),
    lambda s: s["reservations"]["g"].update(launch_file={"path": "relative", "game_launch_id": "g"}),
])
def test_session_rejects_ambiguous_ownership_records(change):
    session = c.new_session(binding())
    session["reservations"]["g"] = record()
    change(session)
    with pytest.raises(c.SessionFormatError):
        c.validate_session(session)


@pytest.mark.parametrize("raw", [b'{', b'\xff', b'{"version":1,"version":2}', b'{"version":99}'])
def test_corrupt_state_never_overwritten(tmp_path, raw):
    path = tmp_path / "s.json"
    path.write_bytes(raw)
    with pytest.raises(c.SessionFormatError):
        c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    assert path.read_bytes() == raw


@pytest.mark.parametrize("failures", [2, 5])
def test_replace_retry_preserves_old_data(tmp_path, monkeypatch, failures):
    path = tmp_path / "s.json"
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    before = path.read_bytes()
    real_replace = os.replace
    calls = []
    def replace(source, target):
        calls.append(1)
        if len(calls) <= failures:
            raise PermissionError("sharing violation")
        real_replace(source, target)
    monkeypatch.setattr(c.os, "replace", replace)
    change = lambda value: value.update(launcher_token="new")
    if failures == 5:
        with pytest.raises(PermissionError):
            c.update_session(path, change)
        assert path.read_bytes() == before
    else:
        c.update_session(path, change)
        assert c.load_session(path)["launcher_token"] == "new"
    assert len(calls) == min(failures + 1, 5)
    assert not list(tmp_path.glob("*.tmp"))


def test_real_lock_deadline_and_independent_session(tmp_path):
    path = tmp_path / "s.json"
    code = '''import sys
from vnflight.credentials import session_lock
with session_lock(sys.argv[1]):
 print('locked', flush=True)
 sys.stdin.read()
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    process = subprocess.Popen([sys.executable, "-c", code, str(path)], env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "locked"
        start = time.monotonic()
        with pytest.raises(c.SessionLockTimeout):
            c.update_session(path, lambda value: None, initial=c.new_session(binding()), timeout=.2)
        assert time.monotonic() - start < 2
        assert not path.exists()
        c.update_session(tmp_path / "other.json", lambda value: None, initial=c.new_session(binding()))
    finally:
        finish(process)  # communicate closes stdin and releases the child lock
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))


@pytest.mark.parametrize('initialized', [False, True])
def test_concurrent_writers_preserve_each_others_records(tmp_path, initialized):
    path = tmp_path / "s.json"
    initial = c.new_session(binding())
    if initialized:
        c.update_session(path, lambda value: None, initial=initial)
    code = '''import sys,time,json
from vnflight.credentials import update_session
def add(value):
 time.sleep(.1)
 value['reservations'][sys.argv[2]] = dict(game_id='g', slot_id=None, slot_token='x', status='pending')
update_session(sys.argv[1], add, initial=json.loads(sys.argv[3]))
'''
    processes = [child(code, path, str(i), json.dumps(initial)) for i in range(4)]
    for process in processes:
        finish(process)
    assert set(c.load_session(path)["reservations"]) == {"0", "1", "2", "3"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions run on POSIX hosts")
def test_posix_session_permissions(tmp_path):
    path = tmp_path / "sessions" / "s.json"
    root_mode = tmp_path.stat().st_mode
    c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert tmp_path.stat().st_mode == root_mode
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    os.chmod(shared, 0o755)
    with pytest.raises(PermissionError):
        c.update_session(shared / "s.json", lambda value: None, initial=c.new_session(binding()))
    assert shared.stat().st_mode & 0o777 == 0o755
