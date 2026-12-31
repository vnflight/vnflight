"""Owned bridge storage and explicit orphan cleanup through actual subprocesses."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from vnflight import session_runtime
from vnflight.credentials import Credential, CredentialBinding, CredentialError
from vnflight.client import BridgeClient
from vnflight.process_ownership import owned_process_state, read_owned_process, terminate_owned_process
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


@pytest.mark.parametrize('launch_id', ['..', '.', '../other', 'A' * 48, 'f' * 47, 'f' * 49])
def test_private_cleanup_rejects_a_corrupt_storage_identity(tmp_path, launch_id):
    from types import SimpleNamespace as NS
    # Invalid paths are rejected even if every other cleanup proof is present.
    bridge = tmp_path / 'bridge'
    bridge.mkdir()
    sentinel = bridge / 'must-stay'
    sentinel.write_text('owned elsewhere', encoding='utf-8')
    runtime = NS(path=tmp_path / 'sessions' / 'agent.json', data_dir=tmp_path,
                 binding=NS(bridge_launch_id=launch_id))
    assert session_runtime.cleanup_private_runtime(runtime, {}) is False
    assert sentinel.read_text(encoding='utf-8') == 'owned elsewhere'


@pytest.fixture
def dead_creator():
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        identity = read_owned_process(process.pid)
    finally:
        process.terminate()
        process.wait(timeout=30)
    return identity


def test_private_prune_preserves_unrepresentable_process_identity(tmp_path, dead_creator):
    from vnflight.credentials import agent_session_path, new_session, update_session
    binding = CredentialBinding('http://127.0.0.1:12345', 'a' * 48)
    path = agent_session_path(tmp_path, 'corrupt-owner')
    update_session(path, lambda _: None, initial=new_session(binding, 'agent'))
    owner_path = path.with_suffix('.bridge.json')
    owner_path.write_text(json.dumps(dict(private=True, bridge_launch_id=binding.bridge_launch_id,
        creator_process=dead_creator,
        process=dict(pid=42, created_at=10**400, executable='owned-fixture.exe'))), encoding='utf-8')
    assert session_runtime.prune_private_runtimes(tmp_path) == 0
    assert path.exists() and owner_path.exists()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _assert_same_creator_process(captured, current):
    if 'linux_start_ticks' in captured:
        # btime can follow wall-clock corrections. Linux authority instead uses
        # boot id and kernel start ticks; retain every other recorded fact here.
        required = {'pid', 'linux_boot_id', 'linux_start_ticks', 'linux_uid', 'executable'}
        assert required <= set(captured) == set(current)
        assert {k: v for k, v in captured.items() if k != 'created_at'} == {
            k: v for k, v in current.items() if k != 'created_at'}
    else:
        assert captured == current


def test_creator_identity_survives_a_diagnostic_boot_time_jump(monkeypatch):
    from types import SimpleNamespace as NS
    from vnflight import process_ownership as ownership
    clock = {'boot': 1000}
    fields = ['S'] + ['0'] * 18 + ['2345']
    def read(path):
        if path == '/proc/123/stat':
            return '123 (owned python) ' + ' '.join(fields)
        if path == '/proc/stat':
            return 'btime %d\n' % clock['boot']
        if path == '/proc/sys/kernel/random/boot_id':
            return 'owned-boot'
        raise AssertionError(path)
    monkeypatch.setattr(ownership, 'Path', lambda path: NS(is_dir=lambda: str(path) == '/proc',
        read_text=lambda **kw: read(str(path)), stat=lambda: NS(st_uid=1000)))
    monkeypatch.setattr(ownership, 'os', NS(name='posix', readlink=lambda _: '/owned/python', sysconf=lambda _: 100))
    captured = ownership.read_owned_process(123)
    clock['boot'] += 7
    current = ownership.read_owned_process(123)
    assert current['created_at'] - captured['created_at'] == 7
    assert captured != current  # The original whole-record assertion fails.
    _assert_same_creator_process(captured, current)
    assert ownership.owned_process_state(captured) == 'alive'
    for key, value in {'pid': 124, 'linux_boot_id': 'other-boot', 'linux_start_ticks': 2346,
                       'linux_uid': 1001, 'executable': '/other/python'}.items():
        with pytest.raises(AssertionError):
            _assert_same_creator_process(captured, dict(current, **{key: value}))
    # Other hosts still require their captured creation timestamp exactly.
    with pytest.raises(AssertionError):
        _assert_same_creator_process(dict(pid=123, created_at=1000, executable='/owned/python'),
                                     dict(pid=123, created_at=1007, executable='/owned/python'))


def test_prune_requires_both_creator_and_private_bridge_to_have_exited(tmp_path, monkeypatch):
    ready = tmp_path / 'ready.json'
    script = '''
import json, sys
from pathlib import Path
from vnflight.session_runtime import create_private_runtime
from vnflight.process_ownership import terminate_owned_process
runtime, _, bridge, record = create_private_runtime(int(sys.argv[1]))
try:
    Path(sys.argv[2]).write_text(json.dumps(dict(path=str(runtime.path), process=record)), encoding='utf-8')
    sys.stdin.read(1)
finally:
    terminate_owned_process(record)
    bridge.wait(timeout=10)
'''
    environment = dict(os.environ, VNFLIGHT_DATA_DIR=str(tmp_path))
    environment['PYTHONPATH'] = str(Path(session_runtime.__file__).parents[1]) + os.pathsep + environment.get('PYTHONPATH', '')
    creator = subprocess.Popen([sys.executable, '-c', script, str(free_port()), str(ready)],
        env=environment, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    record = None
    try:
        deadline = time.monotonic() + 20
        saved = None
        while creator.poll() is None and time.monotonic() < deadline:
            try:
                saved = json.loads(ready.read_text(encoding='utf-8'))
                break
            except (OSError, ValueError):
                pass
            time.sleep(.05)
        assert saved is not None, 'Private creator did not publish its owned bridge'
        from vnflight.process_ownership import adopt_spawned_process, capture_spawned_process
        path, record = Path(saved['path']), saved['process']
        owner = json.loads(path.with_suffix('.bridge.json').read_text(encoding='utf-8'))
        adopted_creator = adopt_spawned_process(
            capture_spawned_process(creator),
            owner['creator_process']['pid'],
        )
        assert adopted_creator is not None
        current_creator = read_owned_process(adopted_creator['pid'])
        _assert_same_creator_process(owner['creator_process'], current_creator)
        assert owned_process_state(owner['creator_process']) == 'alive'
        assert session_runtime.prune_private_runtimes(tmp_path) == 0
        assert terminate_owned_process(record)
        assert session_runtime.prune_private_runtimes(tmp_path) == 0
        assert path.exists(), 'A live MCP must keep its crashed bridge session'
        with monkeypatch.context() as scoped:
            scoped.setattr(session_runtime, 'owned_process_state',
                lambda identity: 'unknown' if identity == owner['creator_process'] else owned_process_state(identity))
            assert session_runtime.prune_private_runtimes(tmp_path) == 0
            assert path.exists(), 'An unknown creator must retain its session'
        creator.stdin.close()
        creator.wait(timeout=10)
        assert creator.returncode == 0, creator.stderr.read().decode('utf-8', errors='replace')
        with monkeypatch.context() as scoped:
            scoped.setattr(session_runtime, 'owned_process_state',
                lambda identity: 'unknown' if identity == record else owned_process_state(identity))
            assert session_runtime.prune_private_runtimes(tmp_path) == 0
            assert path.exists(), 'An unknown bridge must retain its session'
        assert session_runtime.prune_private_runtimes(tmp_path) == 1
        assert not path.exists()
        assert session_runtime.prune_private_runtimes(tmp_path) == 0
    finally:
        if not creator.stdin.closed:
            creator.stdin.close()
        if record is not None:
            terminate_owned_process(record)
        try:
            creator.wait(timeout=10)
        except subprocess.TimeoutExpired:
            creator.terminate()
            creator.wait(timeout=30)


def test_private_prune_contains_deeply_corrupt_owner_document(tmp_path):
    from vnflight.credentials import agent_session_path
    path = agent_session_path(tmp_path, 'corrupt-json').with_suffix('.bridge.json')
    path.parent.mkdir(parents=True)
    path.write_text('[' * 10000 + '0' + ']' * 10000, encoding='utf-8')
    assert session_runtime.prune_private_runtimes(tmp_path) == 0
    assert path.exists()


@pytest.mark.parametrize("bridge_alive", [True, False])
def test_private_orphan_cleanup_needs_only_exact_owner_record(tmp_path, monkeypatch, bridge_alive):
    data = tmp_path / "data"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(data))
    monkeypatch.chdir(elsewhere)
    read_identity = session_runtime.read_owned_process
    # An inaccessible creator must not prevent startup. Its unknown identity
    # forbids opportunistic pruning; explicit owner cleanup still works.
    monkeypatch.setattr(session_runtime, 'read_owned_process',
        lambda pid: (_ for _ in ()).throw(OSError('unavailable')) if pid == os.getpid() else read_identity(pid))
    runtime, owner, process, record = session_runtime.create_private_runtime(free_port())
    try:
        assert not list(elsewhere.iterdir())
        logs = list((data / "bridge").glob("startup_*.log"))
        assert len(logs) == 1
        assert owner.token not in logs[0].read_text(encoding="utf-8")
        assert not list(data.rglob("*.admin.json"))
        if not bridge_alive:
            assert terminate_owned_process(record)
        operator = session_runtime.open_session(session_file=runtime.path, principal="operator", allow_offline=True,
            environment={"VNFLIGHT_DATA_DIR": str(data)})
        session_runtime.stop_session_bridge(operator)
        process.wait(timeout=10)
        assert owned_process_state(record) == "dead"
        assert not runtime.path.with_suffix(".bridge.json").exists()
        assert not runtime.path.exists()
        assert not (data / 'bridge' / 'private' / runtime.binding.bridge_launch_id).exists()
    finally:
        terminate_owned_process(record)
        process.wait(timeout=10)


def test_private_orphan_with_pending_reservation_is_not_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path))
    runtime, owner, process, record = session_runtime.create_private_runtime(free_port())
    launcher = runtime.client("launcher")
    try:
        code, pending = launcher._request("POST", launcher.bridge_url + "/reservations",
            {"game_id": "fixture", "game_launch_id": "pending", "slot_token": "private-test-slot", "shim_token_hash": __import__("hashlib").sha256(b"owned-shim").hexdigest()})
        assert code == 201
        operator = session_runtime.open_session(session_file=runtime.path, principal="operator",
            environment={"VNFLIGHT_DATA_DIR": str(tmp_path)})
        with pytest.raises(CredentialError, match="not confirmed empty"):
            session_runtime.stop_session_bridge(operator)
        assert process.poll() is None
        assert launcher._request("POST", launcher.bridge_url + "/reservations/pending/cancel", {})[0] == 200
        session_runtime.stop_session_bridge(operator)
        process.wait(timeout=10)
    finally:
        terminate_owned_process(record)
        process.wait(timeout=10)


@pytest.mark.parametrize('resource', ['claim', 'launch_file', 'cleanup_pending'])
def test_private_cleanup_retains_unresolved_handoff(tmp_path, monkeypatch, resource):
    monkeypatch.setenv('VNFLIGHT_DATA_DIR', str(tmp_path))
    runtime, owner, process, record = session_runtime.create_private_runtime(free_port())
    try:
        identity, _, _ = runtime.reserve_game('owned')
        launcher = runtime.client('launcher')
        assert launcher._request('POST', launcher.bridge_url + '/reservations/' + identity + '/cancel', {})[0] == 200
        def terminal_with_unresolved_handoff(document):
            saved = document['reservations'][identity]
            saved['status'] = 'ended'
            if resource == 'claim':
                saved['launch_resources'] = dict(claim=str(tmp_path/'unresolved.claim'), storage_roots={})
            elif resource == 'cleanup_pending':
                saved['cleanup_pending'] = True
            else:
                saved['launch_file'] = dict(path=str(tmp_path/'unresolved.json'), game_launch_id=identity)
        runtime.mutate(terminal_with_unresolved_handoff)
        operator = session_runtime.open_session(session_file=runtime.path, principal='operator',
            environment={'VNFLIGHT_DATA_DIR': str(tmp_path)})
        with pytest.raises(CredentialError, match=('still has games' if resource == 'cleanup_pending' else 'private storage retained')):
            session_runtime.stop_session_bridge(operator)
        if resource != 'cleanup_pending':
            process.wait(timeout=10)
        else:
            assert process.poll() is None
        assert runtime.path.exists() and runtime.path.with_suffix('.bridge.json').exists()
        assert session_runtime.cleanup_private_runtime(runtime, record) is False
    finally:
        terminate_owned_process(record)
        process.wait(timeout=10)


def test_bridge_journal_root_survives_a_change_of_caller_directory(tmp_path, monkeypatch):
    import os
    from vnflight.credentials import Credential
    data = tmp_path / "data"
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(data))
    paths = []
    port = free_port()
    url = "http://127.0.0.1:" + str(port)
    for index in range(2):
        caller = tmp_path / ("caller" + str(index))
        caller.mkdir()
        monkeypatch.chdir(caller)
        admin, process_record, process = session_runtime.start_session_bridge(url, data)
        try:
            owner = BridgeClient(url, credential=admin)
            code, minted = owner._request("POST", url + "/launchers", {})
            assert code == 201
            launcher = BridgeClient(url, credential=Credential("launcher", admin.binding, minted["launcher_token"]))
            identity = "storage-" + str(index)
            code, pending = launcher._request("POST", url + "/reservations", {
                "game_id": "fixture", "game_launch_id": identity, "slot_token": identity, "shim_token_hash": __import__("hashlib").sha256(("shim-"+identity).encode()).hexdigest()})
            assert code == 201
            game = BridgeClient(url, credential=Credential("slot", CredentialBinding(url,
                admin.binding.bridge_launch_id, identity, pending["slot_id"]), identity))
            from credential_helpers import shim_request
            game.fixture_shim_token = "shim-" + identity
            assert shim_request(game, "POST", url + "/slots/assign", {"game_id": "fixture", "game_pid": os.getpid(),
                "launch_id": identity, "shim_protocol_version": SHIM_PROTOCOL_VERSION, "shim_instance": "fixture-shim"})[0] == 200
            state = game.state()
            assert game._request("POST", game._url("/command"), {"name": "act", "args": {"index": 1},
                "nonce": identity, "reset_generation": state["reset_generation"]})[0] == 200
            assert game.free_slot(pending["slot_id"])[0]
            assert not list(caller.iterdir())
            archives = list((data / "bridge" / "logs").rglob("transaction_archives.jsonl"))
            assert len(archives) == 1
            paths.append(archives[0])
            assert "storage-0" in archives[0].read_text(encoding="utf-8")
        finally:
            terminate_owned_process(process_record)
            process.wait(timeout=10)
    assert paths[0] == paths[1]


@pytest.mark.parametrize('below_root', [False, True])
def test_configured_data_root_may_resolve_a_link_but_children_may_not(tmp_path, below_root):
    from vnflight.session_runtime import _paths_below_data_root
    import os
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'link'
    if os.name == 'nt':
        from test_tool_safety_guards import junction
        junction(link, target)
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        root = tmp_path if below_root else link
        paths = _paths_below_data_root(root, link/'owned')
        assert paths is None if below_root else paths == [target/'owned']
        assert target.is_dir()
    finally:
        if os.name == 'nt':
            os.rmdir(link)
        else:
            link.unlink()
