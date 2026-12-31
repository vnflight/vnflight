"""Session authority through real HTTP and process ownership boundaries."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from credential_helpers import shim_request, agent_environment, provision
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from vnflight.credentials import CredentialError, load_session, update_session
from vnflight.process_ownership import owned_process_state, read_owned_process
from vnflight.session_runtime import open_session, stop_reservation


@pytest.fixture
def running_bridge(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path / "bridge"), admin_token="fixture-admin")
    server = ThreadedHTTPServer(("127.0.0.1", 0), BridgeHandler, manager=manager)
    # Keep the real listener and teardown, without a half-second shutdown poll
    # for every fixture. This does not change any client or game deadline.
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def sleepers():
    children = []
    def spawn():
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        children.append(child)
        return child
    try:
        yield spawn
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=30)


def runtime_for(client, directory, process):
    env = agent_environment(client, directory, {}, process=read_owned_process(process.pid))
    return open_session(environment=env, principal="agent")


def test_stop_never_adopts_successor_of_registered_pid(running_bridge, tmp_path, sleepers, monkeypatch):
    from vnflight import launch_execution as claims
    successor = sleepers()
    client = provision(running_bridge, 'old-game', game_pid=successor.pid)
    runtime = runtime_for(client, tmp_path/'session', successor)
    identity, row = runtime.selected()
    game = running_bridge.slots.get(row['slot_id'])
    captured = dict(game.game_process)
    captured['created_at'] -= 60
    if 'linux_start_ticks' in captured:
        captured['linux_start_ticks'] -= 1
    game.game_process = captured  # Simulate the registered owner exiting and PID reuse.
    monkeypatch.setattr(claims, '_install_claim_directory', lambda: tmp_path/'claims')
    claim_path = tmp_path/'claims/owned.json'
    # Production acquires this lock before creating or updating a claim. It
    # also creates the private claim directory under a normal POSIX umask.
    with claims.session_lock(claims._claim_lock()):
        claims._write_claim(claim_path, dict(version=1, owner=claims._claim_owner(runtime, identity)))
    def forget(doc):
        record = doc['reservations'][identity]
        record.pop('process', None)
        record['launch_resources'] = dict(claim=str(claim_path), storage_roots={})
    runtime.mutate(forget)
    stop_reservation(runtime, identity, quit_wait=0, release_install=False)
    assert successor.poll() is None
    assert runtime.selected(identity)[1]['status'] == 'ended'


def test_registration_captures_identity_once_and_mod_event_cannot_replace_it(running_bridge, sleepers):
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    owner, other = sleepers(), sleepers()
    client = provision(running_bridge, 'owner', game_pid=owner.pid)
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    captured, registered = dict(game.game_process), game.registered_at
    game.push_event(dict(type='mod_loaded', pid=other.pid))
    assert game.game_pid == owner.pid
    assert game.game_process == captured
    # A repeated claim must not refresh the original registration boundary.
    code, response = shim_request(client, 'POST', client.bridge_url + '/slots/assign', dict(
        game_id='owner', game_pid=owner.pid, launch_id=client.credential.binding.game_launch_id,
        shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance=game._shim_transport.instance))
    assert code == 200, response
    assert game.game_process == captured and game.registered_at == registered


def test_stop_only_kills_its_recorded_process(running_bridge, tmp_path, sleepers):
    owner, other = sleepers(), sleepers()
    a = provision(running_bridge, "owner", game_pid=owner.pid)
    b = provision(running_bridge, "other", game_pid=other.pid)
    runtime = runtime_for(a, tmp_path / "agent-a", owner)
    # A shared per-user record is deliberately poisoned with B. It must not be read.
    from vnflight.lib import ClientState
    state = ClientState(str(runtime.data_dir))
    state.data[runtime.binding.bridge_url] = {"game_pid": other.pid, "admin_token": "fixture-admin"}
    state.save()
    assert stop_reservation(runtime, str(a.credential.binding.slot_id), quit_wait=0) == a.credential.binding.slot_id
    owner.wait(timeout=5)
    assert other.poll() is None
    assert b.state() is not None
    assert runtime.refresh()["reservations"][a.credential.binding.game_launch_id]["status"] == "ended"


def test_live_refusal_vetoes_even_verified_owned_kill(running_bridge, tmp_path, sleepers):
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    identity = client.credential.binding.game_launch_id
    update_session(runtime.path, lambda doc: doc["reservations"][identity].update(slot_token="wrong-slot-secret"))
    with pytest.raises(CredentialError, match="no local signal"):
        stop_reservation(runtime, identity, quit_wait=0)
    assert owner.poll() is None
    assert running_bridge.slots.get(client.credential.binding.slot_id).pending_command is None


@pytest.mark.parametrize("result", ["transient", "retired", "reject", "persistent"])
def test_stop_free_retries_only_same_reservation(
        running_bridge, tmp_path, sleepers, monkeypatch, result):
    from vnflight.client import BridgeClient
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    identity = client.credential.binding.game_launch_id
    slot_id = client.credential.binding.slot_id
    original_free = BridgeClient.free_slot
    calls, replacements = [], []

    def free(scoped_client, slot):
        assert scoped_client.credential.binding.game_launch_id == identity
        calls.append(slot)
        if result == "transient" and len(calls) > 1:
            return original_free(scoped_client, slot)
        if result == "retired":
            assert original_free(scoped_client, slot)[0]
            replacement = provision(running_bridge, "replacement", game_pid=sleepers().pid)
            replacements.append(replacement)
        return False, {"error_class": "reject" if result == "reject" else "retry",
                       "reason": "free_effect_unavailable"}

    monkeypatch.setattr(BridgeClient, "free_slot", free)
    if result in ("reject", "persistent"):
        with pytest.raises(CredentialError, match="free is unconfirmed"):
            stop_reservation(runtime, identity, quit_wait=0)
        assert runtime.selected()[1]["status"] != "ended"
        assert running_bridge.slots.get(slot_id) is not None
    else:
        stop_reservation(runtime, identity, quit_wait=0)
        assert runtime.selected()[1]["status"] == "ended"
    assert len(calls) == {"transient": 2, "retired": 1, "reject": 1, "persistent": 4}[result]
    if replacements:
        assert replacements[0].state() is not None
        assert running_bridge.slots.get(slot_id) is None
        assert running_bridge.slots.get(replacements[0].credential.binding.slot_id) is not None


def test_ended_reservation_allows_only_its_verified_owned_cleanup(running_bridge, tmp_path, sleepers):
    owner, other = sleepers(), sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    assert client.free_slot(client.credential.binding.slot_id)[0]
    stop_reservation(runtime, client.credential.binding.game_launch_id, quit_wait=0)
    owner.wait(timeout=5)
    assert other.poll() is None


def test_stop_reconciles_autofree_between_status_and_free(
        running_bridge, tmp_path, sleepers, monkeypatch):
    from vnflight.client import BridgeClient
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    identity = client.credential.binding.game_launch_id
    slot_id = client.credential.binding.slot_id
    original_free = BridgeClient.free_slot
    calls, replacements = [], []

    def free(scoped_client, slot):
        assert scoped_client.credential.binding.game_launch_id == identity
        calls.append(slot)
        # Simulate the bridge's automatic free winning after stop's status read.
        assert original_free(scoped_client, slot)[0]
        replacement = provision(running_bridge, "replacement", game_pid=sleepers().pid)
        replacements.append(replacement)
        result = original_free(scoped_client, slot)
        assert result[0] is False and scoped_client.last_http_status == 410
        return result

    monkeypatch.setattr(BridgeClient, "free_slot", free)
    assert stop_reservation(runtime, identity, quit_wait=0) == slot_id
    assert calls == [slot_id]
    assert runtime.selected(identity)[1]["status"] == "ended"
    assert "process" not in runtime.selected(identity)[1]
    assert replacements[0].state() is not None
    assert running_bridge.slots.get(slot_id) is None


@pytest.mark.parametrize('ownership', ['delegated', 'dead', 'reused'])
def test_retired_reservation_allows_local_cleanup_without_signalling_foreign_process(
        running_bridge, tmp_path, sleepers, monkeypatch, ownership):
    child = sleepers()
    client = provision(running_bridge, 'retired', game_pid=child.pid)
    runtime = (open_session(environment=agent_environment(client, tmp_path / 'agent', {}))
               if ownership == 'delegated' else runtime_for(client, tmp_path / 'agent', child))
    identity = client.credential.binding.game_launch_id
    if ownership == 'dead':
        child.kill()
        child.wait(timeout=30)
    elif ownership == 'reused':
        monkeypatch.setattr('vnflight.session_runtime.owned_process_state', lambda record: 'mismatch')
    assert client.free_slot(client.credential.binding.slot_id)[0]
    authority = running_bridge.slots.authority
    now = authority._clock() + 86401
    monkeypatch.setattr(authority, '_clock', lambda: now)
    code, status = runtime.reservation_status(identity)
    assert code == 410 and status['error'] == 'reservation_retired'
    assert 'ended' in status['remediation']
    stop_reservation(runtime, identity, quit_wait=0)
    assert runtime.selected(identity)[1]['status'] == 'ended'
    assert 'process' not in runtime.selected(identity)[1]
    if ownership != 'dead':
        assert child.poll() is None


def test_retired_pending_intent_without_slot_can_be_cleaned(running_bridge, tmp_path, monkeypatch):
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding
    client = provision(running_bridge, 'pending', claim=False)
    runtime = open_session(environment=agent_environment(client, tmp_path / 'agent', {}))
    identity = client.credential.binding.game_launch_id
    authority = running_bridge.slots.authority
    # Use a real launcher token minted by the bridge for a separate pending intent.
    binding = CredentialBinding(runtime.binding.bridge_url, runtime.binding.bridge_launch_id)
    admin = BridgeClient(binding.bridge_url, credential=Credential('admin', binding, 'fixture-admin'))
    _, minted = admin._request('POST', binding.bridge_url + '/launchers', {})
    launcher = BridgeClient(binding.bridge_url, credential=Credential('launcher', binding, minted['launcher_token']))
    fresh = identity + '-pending'
    assert launcher._request('POST', binding.bridge_url + '/reservations', dict(
        game_id='pending', game_launch_id=fresh, slot_token='retired-pending-token', shim_token_hash=__import__('hashlib').sha256(b'pending-shim').hexdigest()))[0] == 201
    def save(doc):
        doc['launcher_token'] = minted['launcher_token']
        doc['reservations'][fresh] = dict(game_id='pending', slot_id=None,
            slot_token='retired-pending-token', status='pending')
        doc['active_reservation'] = fresh
    runtime.mutate(save)
    runtime = open_session(session_file=runtime.path, principal='agent',
                           environment={'VNFLIGHT_SESSION_ENVELOPE': str(runtime.path)})
    now = authority._clock() + 900 + 86401
    monkeypatch.setattr(authority, '_clock', lambda: now)
    stop_reservation(runtime, fresh, quit_wait=0)
    assert runtime.selected(fresh)[1]['status'] == 'ended'


def test_delegated_quit_accepts_ended_reservation_before_process_exits(
        running_bridge, tmp_path, sleepers, monkeypatch):
    child = sleepers()
    client = provision(running_bridge, "delegated", game_pid=child.pid)
    environment = agent_environment(client, tmp_path / "delegate", {})
    runtime = open_session(environment=environment, principal="agent")
    identity = client.credential.binding.game_launch_id
    assert "process" not in runtime.document["reservations"][identity]
    def quit_and_end(self, command, **kwargs):
        assert command == "quit"
        assert client.free_slot(client.credential.binding.slot_id)[0]
        self.last_http_status = 200
        return True
    monkeypatch.setattr(type(client), "_send_command", quit_and_end)
    assert stop_reservation(runtime, identity) == client.credential.binding.slot_id
    assert runtime.refresh()["reservations"][identity]["status"] == "ended"
    assert child.poll() is None  # Delegation never grants a local signal.


def test_mismatched_process_identity_is_retained_and_never_killed(running_bridge, tmp_path, sleepers):
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    identity = client.credential.binding.game_launch_id
    recorded = load_session(runtime.path)["reservations"][identity]["process"]
    mismatch = ({"linux_start_ticks": recorded["linux_start_ticks"] + 1}
                if "linux_start_ticks" in recorded else {"executable": recorded["executable"] + "-wrong"})
    update_session(runtime.path, lambda doc: doc["reservations"][identity]["process"].update(mismatch))
    warnings = []
    assert stop_reservation(runtime, identity, quit_wait=0, warnings=warnings) == client.credential.binding.slot_id
    assert len(warnings) == 1 and "unconfirmed" in warnings[0]
    assert owner.poll() is None
    assert "process" in load_session(runtime.path)["reservations"][identity]
    assert running_bridge.slots.get(client.credential.binding.slot_id) is None


def test_agent_cannot_discover_operator_admin(running_bridge, tmp_path):
    client = provision(running_bridge, "owner")
    environment = agent_environment(client, tmp_path / "agent", {})
    environment["VNFLIGHT_ADMIN_TOKEN"] = "fixture-admin"
    with pytest.raises(CredentialError, match="Agents cannot receive"):
        open_session(environment=environment, principal="agent")


def test_override_audits_once_without_blocking_other_slots(running_bridge):
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding
    first, second = provision(running_bridge, 'first'), provision(running_bridge, 'second')
    admin = BridgeClient(first.bridge_url, credential=Credential('admin',
        CredentialBinding(first.bridge_url, running_bridge.bridge_launch_id), 'fixture-admin'))
    admin.admin_override = True
    entered, release = threading.Event(), threading.Event()
    rows, result = [], []
    def audit(row):
        rows.append(row)
        entered.set()
        assert release.wait(5)
    running_bridge.slots.authority._audit = audit
    worker = threading.Thread(target=lambda: result.append(admin._request('POST',
        first._url('/command'), {'name': 'ping'}, timeout=5)))
    worker.start()
    try:
        assert entered.wait(3)
        assert second.state(timeout=1) is not None
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and len(rows) == 1
    assert result[0][0] == 200, result


def test_ended_unknown_process_record_retires_without_signalling(running_bridge, tmp_path, sleepers, monkeypatch):
    from vnflight import session_runtime
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    assert client.free_slot(client.credential.binding.slot_id)[0]
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda _: "unknown")
    monkeypatch.setattr(session_runtime, "terminate_owned_process", lambda _: pytest.fail("must not signal unknown process"))
    stop_reservation(runtime, client.credential.binding.game_launch_id, quit_wait=0)
    assert owner.poll() is None


@pytest.mark.parametrize('owner_state', ['dead', 'alive', 'unknown'])
def test_stop_missing_registered_pid_releases_slot_but_never_guesses_kill_authority(
        running_bridge, tmp_path, sleepers, monkeypatch, owner_state):
    from vnflight import session_runtime
    owner = sleepers()
    client = provision(running_bridge, 'shutdown-race', game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / 'agent', owner)
    identity, record = runtime.selected()
    runtime.mutate(lambda doc: doc['reservations'][identity].update(
        launch_resources={'claim': None, 'storage_roots': {}}))
    status = runtime.reservation_status

    def missing_pid(selected):
        code, body = status(selected)
        body.pop('game_pid', None)  # Slot disappears after the status snapshot.
        return code, body

    monkeypatch.setattr(runtime, 'reservation_status', missing_pid)
    if owner_state == 'dead':
        owner.kill()
        owner.wait(timeout=30)
        stop_reservation(runtime, identity, quit_wait=0, release_install=False)
        assert runtime.selected(identity)[1]['status'] == 'ended'
        assert running_bridge.slots.get(record['slot_id']) is None
    else:
        if owner_state == 'unknown':
            monkeypatch.setattr(session_runtime, 'owned_process_state', lambda _: 'unknown')
        monkeypatch.setattr(session_runtime, 'terminate_owned_process',
                            lambda _: pytest.fail('Uncertain registration must not signal a process'))
        warnings = []
        assert stop_reservation(runtime, identity, quit_wait=0, release_install=False,
                                warnings=warnings) == record['slot_id']
        assert len(warnings) == 1 and 'identity' in warnings[0]
        assert owner.poll() is None
        assert runtime.selected(identity)[1]['status'] == 'ended'
        assert runtime.selected(identity)[1]['cleanup_pending'] is True
        assert runtime.selected(identity)[1]['process'] == record['process']
        assert running_bridge.slots.get(record['slot_id']) is None


@pytest.mark.parametrize("failure", ["unknown_claim", "unreadable_claim"])
def test_stop_uncertain_registered_child_retains_claim_after_releasing_slot(
        running_bridge, tmp_path, sleepers, monkeypatch, failure):
    from vnflight import session_runtime, launch_execution
    owner, child = sleepers(), sleepers()
    client = provision(running_bridge, "handoff", game_pid=child.pid)
    runtime = runtime_for(client, tmp_path / "session", owner)
    identity, record = runtime.selected()
    claim = tmp_path / "retained-install-claim.json"
    claim.write_text('{"owned": "cleanup proof must survive"}')
    runtime.mutate(lambda doc: doc['reservations'][identity].update(
        launch_resources=dict(claim=str(claim), storage_roots={})))
    before = runtime.selected()[1]
    if failure == "unreadable_claim":
        def unavailable(*args):
            raise PermissionError("owned claim is temporarily inaccessible")
        monkeypatch.setattr(launch_execution, "registered_plan_process", unavailable)
    monkeypatch.setattr(session_runtime, "terminate_owned_process",
                        lambda _: pytest.fail("uncertain handoff must not signal either process"))
    for name in ("release_plan", "release_stopped_plan"):
        monkeypatch.setattr(launch_execution, name,
                            lambda *a, **kw: pytest.fail("uncertain handoff must retain its install claim"))
    warnings = []
    assert stop_reservation(runtime, identity, quit_wait=0, warnings=warnings) == record['slot_id']
    # A refusal keeps its own reason (here the claim's unknown format).
    expected = "claim format is unknown" if failure == "unknown_claim" else "identity is uncertain"
    assert len(warnings) == 1 and expected in warnings[0] and "no local signal was sent" in warnings[0]
    assert runtime.selected()[1] == dict(
        before, status='ended', cleanup_pending=True, stop_requested=True, was_claimed=True
    )
    assert claim.read_text() == '{"owned": "cleanup proof must survive"}'
    assert owner.poll() is None and child.poll() is None
    assert running_bridge.slots.get(record['slot_id']) is None


@pytest.mark.parametrize("census", ["alive", "unknown"])
def test_unconfirmed_delegated_quit_releases_slot_and_retires_queued_quit(
        running_bridge, tmp_path, sleepers, monkeypatch, census):
    from vnflight import session_runtime
    owner = sleepers()
    client = provision(running_bridge, "delegated-quit", game_pid=owner.pid)
    runtime = open_session(environment=agent_environment(client, tmp_path / "delegate", {}),
                           principal="agent")
    identity, record = runtime.selected()
    game = running_bridge.slots.get(record['slot_id'])
    monkeypatch.setattr(session_runtime, "terminate_owned_process",
                        lambda _: pytest.fail("delegation must never grant kill authority"))
    if census == "unknown":
        def unavailable(pid):
            raise PermissionError("process census is temporarily unavailable")
        monkeypatch.setattr(session_runtime, "read_owned_process", unavailable)
    warnings = []
    assert stop_reservation(runtime, identity, quit_wait=0, warnings=warnings) == record['slot_id']
    assert len(warnings) == 1 and "Native quit" in warnings[0] and "unconfirmed" in warnings[0]
    assert owner.poll() is None and not game.pending_commands
    retained = runtime.selected()[1]
    assert retained['cleanup_pending'] is True
    assert all(retained[key] == value for key, value in dict(record, status='ended').items())
    if census == 'alive':
        assert retained['exit_observation']['pid'] == owner.pid
    assert 'process' not in retained  # Observation grants no signal authority.
    assert runtime.reservation_status(identity)[1]['state'] == 'ended'


def test_revoked_reservation_is_visible_to_state_and_wait_without_spinning(running_bridge):
    from vnflight.handlers import HandlerContext, handle_state, handle_wait
    client = provision(running_bridge, "ended")
    assert client.free_slot(client.credential.binding.slot_id)[0]
    context = HandlerContext(client=client)
    for operation, params in ((handle_state, {}), (handle_wait, {"timeout": 60})):
        started = time.monotonic()
        result = operation(context, params)
        assert time.monotonic() - started < 5
        # A closed stream is a fact, not an error: no live controls remain.
        assert result.get("ok") is not False, result
        assert result["stream_closed"] is True, result
        assert result["controls"] == []
        assert result["_data"]["reservation_ended"] is True
        if operation is handle_wait:
            assert [row["type"] for row in result["lifecycle"]] == ["reservation_ended"]
            assert result["lifecycle"][0]["process"] == "unconfirmed"
            assert "game exit unconfirmed" in result["text"]
        else:
            assert result["status"] == "ended"


def test_slow_authorized_read_does_not_block_other_slot_or_free(running_bridge, monkeypatch):
    first = provision(running_bridge, "first")
    other = provision(running_bridge, "other")
    game = running_bridge.slots.get(first.credential.binding.slot_id)
    game.push_event({"type": "narration", "text": "original reservation"})
    entered, release = threading.Event(), threading.Event()
    read_state = game.get_state
    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return read_state(*args, **kwargs)
    monkeypatch.setattr(game, "get_state", blocked)
    received = []
    reader = threading.Thread(target=lambda: received.append(first.state(timeout=10)), daemon=True)
    reader.start()
    try:
        assert entered.wait(5)
        assert other.state(timeout=2) is not None
        # Do not share the client instance being used by the reader thread.
        from vnflight.client import BridgeClient
        owner = BridgeClient(first.bridge_url, credential=first.credential)
        assert owner.free_slot(first.credential.binding.slot_id)[0]
    finally:
        release.set()
        reader.join(timeout=10)
    assert not reader.is_alive()
    # The blocked read completes after the free, so it may already carry the
    # bridge's final reservation_ended row; the story itself is unchanged.
    story = [row for row in received[0]["transcript"] if row.get("type") != "reservation_ended"]
    assert story[-1]["text"] == "original reservation"
    code, final = first._get("/state")
    assert code == 200 and final["reservation_ended"] is True
    # The bridge's reservation_ended row is the final row at free.
    assert final["transcript"][-1]["type"] == "reservation_ended"
    assert final["transcript"][-1]["process"] == "unconfirmed"
    assert final["transcript"][-2]["text"] == "original reservation"
    assert final["pending_request"] is None and final["screen"] is None
    assert first._post("/act", {"target": "1", "nonce": "after-free"})[0] == 410
    assert running_bridge.slots.get(first.credential.binding.slot_id) is None


def _native_launch_fixture(running_bridge, tmp_path, monkeypatch):
    """An agent session and a fake native game that registers like the shim."""
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding, build_child_env, new_session
    from vnflight.lib import ClientState
    from vnflight.session_runtime import launch_in_session
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    url = "http://127.0.0.1:" + str(running_bridge.server_port)
    binding = CredentialBinding(url, running_bridge.bridge_launch_id)
    admin = BridgeClient(url, credential=Credential("admin", binding, "fixture-admin"))
    code, minted = admin._request("POST", url + "/launchers", {})
    assert code == 201
    path = tmp_path / "agent" / "sessions" / "launch.json"
    document = new_session(binding, "agent")
    document["launcher_token"] = minted["launcher_token"]
    update_session(path, lambda _: None, initial=document)
    environment = build_child_env({}, kind="agent", data_dir=tmp_path / "agent", session_file=path)
    runtime = open_session(environment=environment)
    install = tmp_path / "game-install"
    (install / "game").mkdir(parents=True)
    script = install / "fake_native.py"
    script.write_text('''import json, os, time, urllib.request
from pathlib import Path
bridge = os.environ['VNFLIGHT_BRIDGE_URL']
headers = {'X-VNFlight-Shim-Token': os.environ['VNFLIGHT_SHIM_TOKEN'],
           'Content-Type': 'application/json', 'X-VNFlight-Shim-Protocol': '%s'}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def call(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    with opener.open(urllib.request.Request(bridge + path, data=data, headers=headers), timeout=5) as response:
        return json.load(response)
claim = call('/slots/assign', {'game_id': json.loads(os.environ['VNFLIGHT_GAME_ID']), 'game_pid': os.getpid(),
    'launch_id': os.environ['VNFLIGHT_LAUNCH_ID'], 'shim_instance': 'fixture-shim', 'shim_protocol_version': %s})
prefix = '/' + str(claim['slot_id'])
Path('observed-environment.json').write_text(json.dumps({
    'admin': 'VNFLIGHT_ADMIN_TOKEN' in os.environ,
    'session': 'VNFLIGHT_SESSION_ENVELOPE' in os.environ,
    'save_slot': os.environ.get('VNFLIGHT_SAVE_SLOT'), 'bridge': bridge}))
call(prefix + '/event', {'type': 'context', 'context': 'main_menu', '_shim_instance': 'fixture-shim', '_source_lane': 'story', '_source_seq': 1})
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    command = call(prefix + '/command').get('command')
    if command and command.get('name') == 'quit':
        break
    time.sleep(.05)
''' % (SHIM_PROTOCOL_VERSION, SHIM_PROTOCOL_VERSION), encoding="utf-8")
    monkeypatch.setenv("VNFLIGHT_ADMIN_TOKEN", "parent-admin-must-not-leak")
    monkeypatch.setenv("VNFLIGHT_SAVE_SLOT", "wrong-parent-slot")
    monkeypatch.setenv("VNFLIGHT_BRIDGE_URL", "http://127.0.0.1:1")
    from vnflight import lib
    monkeypatch.setattr(lib, 'shim_status', lambda *a, **kw: dict(checked=True, ok=True))
    prepared = lambda: dict(game={'id': 'fixture'}, command='"' + str(script) + '"', timeout=15,
        root=install, install_root=install, canonical="fixture", store_launch=False, shim_note="")
    return runtime, install, prepared, url


def test_a_stop_while_preparing_leaves_nothing_that_blocks_the_next_launch(running_bridge, tmp_path, monkeypatch):
    # Once the claim was kept for a stop during preparation, the stand-down's cancel got 410 reservation_ended,
    # was not treated as terminal, and the record stayed cleanup_pending: the
    # next launch was refused as "delegated reservation" until a second stop.
    from vnflight import launch_execution
    from vnflight.lib import ClientState
    from vnflight.session_runtime import launch_in_session
    runtime, install, prepared, url = _native_launch_fixture(running_bridge, tmp_path, monkeypatch)
    real_execute = launch_execution.execute_plan
    stopped = {}
    def execute_with_a_stop_while_preparing(plan, session, identity, spawn, *, before_spawn=None):
        def prepare_then_stop():
            if before_spawn:
                before_spawn()
            if not stopped:
                stop_reservation(session, identity, quit_wait=0)
                stopped['identity'] = identity
        return real_execute(plan, session, identity, spawn, before_spawn=prepare_then_stop)
    monkeypatch.setattr(launch_execution, 'execute_plan', execute_with_a_stop_while_preparing)
    state = ClientState(str(tmp_path / "client"))
    try:
        with pytest.raises(CredentialError, match='stopped before the game started'):
            launch_in_session(runtime, "fixture", str(install), state, save_slot="agent-slot", prepared=prepared())
        record = runtime.refresh()["reservations"][stopped['identity']]
        assert record["status"] in ("cancelled", "ended") and not record.get("cleanup_pending")
        assert not (record.get("launch_resources") or {}).get("claim")
        ok, message, slot = launch_in_session(runtime, "fixture", str(install), state,
                                              save_slot="agent-slot", prepared=prepared())
        assert ok, message
    finally:
        if runtime.refresh()["active_reservation"]:
            stop_reservation(runtime, runtime.document["active_reservation"], quit_wait=.5)


def test_a_reservation_ended_elsewhere_stops_the_launch_before_its_spawn(running_bridge, tmp_path, monkeypatch):
    # A delegated agent's stop ends the reservation at the
    # bridge but writes stop_requested only to its own session file. The
    # launch now asks the bridge at admission and stands down.
    from vnflight import launch_execution
    from vnflight.lib import ClientState
    from vnflight.session_runtime import launch_in_session
    runtime, install, prepared, url = _native_launch_fixture(running_bridge, tmp_path, monkeypatch)
    real_execute = launch_execution.execute_plan
    spawned = []
    def execute_with_a_stop_elsewhere(plan, session, identity, spawn, *, before_spawn=None):
        def prepare_then_end_elsewhere():
            if before_spawn:
                before_spawn()
            code, _ = session.client("launcher")._request(
                "POST", url + "/reservations/" + identity + "/cancel", {})
            assert code == 200
        return real_execute(plan, session, identity, lambda *a: spawned.append(a) or spawn(*a),
                            before_spawn=prepare_then_end_elsewhere)
    monkeypatch.setattr(launch_execution, 'execute_plan', execute_with_a_stop_elsewhere)
    try:
        with pytest.raises(CredentialError, match='stopped before the game started'):
            launch_in_session(runtime, "fixture", str(install), ClientState(str(tmp_path / "client")),
                              save_slot="agent-slot", prepared=prepared())
        assert spawned == []
    finally:
        if runtime.refresh()["active_reservation"]:
            stop_reservation(runtime, runtime.document["active_reservation"], quit_wait=.5)


def test_launch_reserves_before_native_claim_and_sanitizes_child(running_bridge, tmp_path, monkeypatch):
    import json
    from vnflight.lib import ClientState
    from vnflight.session_runtime import launch_in_session
    runtime, install, prepared, url = _native_launch_fixture(running_bridge, tmp_path, monkeypatch)
    prepared = prepared()
    state = ClientState(str(tmp_path / "client"))
    # The CLI keeps one row per session ("<bridge>/<slot>#<session>");
    # a launch resets those rows too, not only the plain scope.
    for candidate in range(1, 65):
        state.set_cursor(url + "/" + str(candidate) + "#session", 7)
    try:
        ok, message, slot = launch_in_session(runtime, "fixture", str(install),
            state, save_slot="agent-slot", prepared=prepared)
        assert ok, message
        assert slot is not None and slot < 65
        assert state.get_cursor(url + "/" + str(slot) + "#session") == 0
        observed = json.loads((install / "observed-environment.json").read_text())
        assert observed == dict(admin=False, session=False, save_slot="agent-slot", bridge=url)
        identity, record = runtime.selected()
        assert record["status"] == "claimed"
        assert owned_process_state(record["process"]) == "alive"
        assert running_bridge.slots.get(slot).registration_launch_id == identity
    finally:
        if runtime.refresh()["active_reservation"]:
            stop_reservation(runtime, runtime.document["active_reservation"], quit_wait=.5)


@pytest.mark.parametrize("bridge_state", ["offline", "replaced", "live"])
def test_dead_owned_game_cleanup_does_not_require_shared_pid_state(running_bridge, tmp_path, sleepers, monkeypatch, bridge_state):
    from vnflight import session_runtime
    owner, foreign = sleepers(), sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    owner.kill()
    owner.wait(timeout=30)
    if bridge_state != "live":
        monkeypatch.setattr(session_runtime, "probe_bridge", lambda *a, **kw:
            None if bridge_state == "offline" else {"bridge_launch_id": "replacement"})
    stop_reservation(runtime, client.credential.binding.game_launch_id, quit_wait=0)
    record = runtime.selected()[1]
    assert record["status"] == "ended" and "process" not in record
    assert foreign.poll() is None


@pytest.mark.parametrize("replacement", [False, True])
def test_stop_removes_only_owned_launch_handshake(running_bridge, tmp_path, sleepers, replacement):
    import json
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    identity = client.credential.binding.game_launch_id
    path = tmp_path / "vnflight_launch.json"
    content = dict(launch_id="other" if replacement else identity,
                   shim_token="other" if replacement else client.fixture_shim_token,
                   bridge_url="http://127.0.0.1:1" if replacement else client.bridge_url)
    path.write_text(json.dumps(content), encoding="utf-8")
    runtime.mutate(lambda doc: doc["reservations"][identity].update(
        launch_file=dict(path=str(path), game_launch_id=identity)))
    stop_reservation(runtime, identity, quit_wait=0)
    assert path.exists() is replacement
    if replacement:
        assert json.loads(path.read_text()) == content
    assert "launch_file" not in runtime.selected()[1]


def test_failed_exact_kill_retains_ownership(running_bridge, tmp_path, sleepers, monkeypatch):
    from vnflight import session_runtime
    owner = sleepers()
    client = provision(running_bridge, "owner", game_pid=owner.pid)
    runtime = runtime_for(client, tmp_path / "agent", owner)
    before = runtime.selected()[1]["process"]
    monkeypatch.setattr(session_runtime, "terminate_owned_process", lambda record: False)
    warnings = []
    stop_reservation(runtime, client.credential.binding.game_launch_id, quit_wait=0, warnings=warnings)
    assert len(warnings) == 1 and "exit is unconfirmed" in warnings[0]
    assert owner.poll() is None
    assert runtime.selected()[1]["process"] == before
    assert running_bridge.slots.get(client.credential.binding.slot_id) is None


@pytest.mark.parametrize("response", ["absent", "foreign", "incompatible"])
def test_bridge_startup_failure_never_kills_foreign_responder(tmp_path, monkeypatch, response):
    from vnflight import session_runtime, lib
    children, records = [], []
    popen = subprocess.Popen
    def spawn(command, **kwargs):
        child = popen([sys.executable, "-c", "import time; time.sleep(90)"],
                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        children.append(child)
        records.append(read_owned_process(child.pid))
        return child
    foreign = popen([sys.executable, "-c", "import time; time.sleep(90)"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    monkeypatch.setattr(session_runtime.subprocess, "Popen", spawn)
    monkeypatch.setattr(lib, "BRIDGE_READINESS_TIMEOUT_S", .15)
    def probe(*args, **kwargs):
        if response == "incompatible":
            raise CredentialError("incompatible fixture protocol")
        return None if response == "absent" else {"bridge_launch_id": "foreign", "bridge_pid": foreign.pid}
    monkeypatch.setattr(session_runtime, "probe_bridge", probe)
    try:
        with pytest.raises(CredentialError) as raised:
            session_runtime.start_session_bridge("http://127.0.0.1:1", tmp_path)
        if response == "absent":
            assert "did not become ready" in str(raised.value)
            assert "startup log" in str(raised.value)
            assert "unconfirmed" not in str(raised.value)
        assert len(records) == 1 and owned_process_state(records[0]) == "dead"
        assert foreign.poll() is None
    finally:
        foreign.kill()
        foreign.wait(timeout=30)
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=30)


@pytest.mark.parametrize('failure', ['prune', 'capture', 'identity_refuses', 'identity_raises'])
@pytest.mark.parametrize('venv_launch', [False, True])
def test_every_post_spawn_failure_reaps_retained_child(tmp_path, monkeypatch, failure, venv_launch,
                                                      bridge_venv):
    from vnflight import session_runtime, process_ownership, log_retention
    from types import SimpleNamespace
    if venv_launch:
        if os.name != 'nt':
            pytest.skip('Windows venv launcher ownership')
        monkeypatch.setattr(session_runtime, 'sys', SimpleNamespace(
            executable=str(bridge_venv / 'Scripts/python.exe'),
            _base_executable=sys._base_executable, prefix=str(bridge_venv),
            base_prefix=sys.base_prefix, implementation=sys.implementation))
    popen, children = subprocess.Popen, []
    marker = tmp_path / 'child.json'
    def spawn(command, **kwargs):
        # Existence is the readiness signal: publish only after JSON is complete.
        code = ('import json,os,sys,time; from pathlib import Path; '
                'p=Path({!r}); pending=p.with_suffix(".pending"); '
                'pending.write_text(json.dumps([os.getpid(),sys.prefix])); '
                'pending.replace(p); time.sleep(90)').format(str(marker))
        child = popen([command[0], '-c', code], env=kwargs['env'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        children.append(child)
        deadline = time.monotonic() + 5
        import json
        while True:
            try:
                pid, prefix = json.loads(marker.read_text())
                break
            except (FileNotFoundError, PermissionError):
                # A Windows indexer can briefly lock the published marker.
                # Readability, not just existence, is the observed event.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
        assert pid == child.pid, 'Popen owns a launcher, not the runtime'
        if venv_launch:
            assert Path(prefix) == bridge_venv
        return child
    class StartupFailure(RuntimeError):
        pass
    def fail(*args, **kwargs):
        raise StartupFailure('original startup failure')
    monkeypatch.setattr(session_runtime.subprocess, 'Popen', spawn)
    monkeypatch.setattr(session_runtime, 'probe_bridge', fail)
    if failure == 'prune':
        monkeypatch.setattr(log_retention, 'prune_owned_logs', fail)
    elif failure == 'capture':
        monkeypatch.setattr(process_ownership, 'capture_spawned_process', fail)
    elif failure == 'identity_refuses':
        monkeypatch.setattr(session_runtime, 'terminate_owned_process', lambda _: False)
    else:
        monkeypatch.setattr(session_runtime, 'terminate_owned_process', fail)
    try:
        with pytest.raises(StartupFailure, match='original startup failure'):
            session_runtime.start_session_bridge('http://127.0.0.1:1', tmp_path)
        assert len(children) == 1 and children[0].poll() is not None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=30)


@pytest.fixture(scope='module')
def bridge_venv(tmp_path_factory):
    import venv
    root = tmp_path_factory.mktemp('bridge-venv')
    venv.EnvBuilder(with_pip=False).create(root)
    return root


@pytest.mark.parametrize("bridge", [None, {"bridge_launch_id": "replacement"}])
def test_agent_session_recovery_names_an_available_next_step(running_bridge, tmp_path, monkeypatch, bridge):
    from vnflight import session_runtime
    client = provision(running_bridge, "owner")
    environment = agent_environment(client, tmp_path / "agent", {})
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda _: bridge)
    with pytest.raises(CredentialError) as error:
        open_session(environment=environment, principal="agent")
    assert "--session-file" not in str(error.value)
    assert "operator" in str(error.value)


@pytest.mark.parametrize("persists", [False, True])
def test_one_stop_rechecks_unclaimed_store_handoff(running_bridge, tmp_path, monkeypatch, persists):
    from vnflight import launch_execution
    client = provision(running_bridge, "pending", claim=False)
    runtime = open_session(environment=agent_environment(client, tmp_path / "agent", {}))
    identity = client.credential.binding.game_launch_id
    runtime.mutate(lambda doc: doc["reservations"][identity].update(
        launch_file=dict(path=str(tmp_path / "vnflight_launch.json"), game_launch_id=identity)))
    checks = []
    def census(*args, **kwargs):
        checks.append(True)
        if persists or len(checks) < 5:
            kwargs["blockers"].update(launcher="alive")
            return True
        return False
    monkeypatch.setattr(launch_execution, "stopped_plan_cleanup_uncertain", census)
    warnings = []
    stop_reservation(runtime, identity, quit_wait=0, warnings=warnings)
    if persists:
        assert 1 < len(checks) <= 12
    else:
        assert len(checks) == 5
    assert any("launcher=alive" in note for note in warnings) is persists
    assert bool(runtime.selected(identity)[1].get("cleanup_pending")) is persists


@pytest.mark.parametrize("at_release", [False, True])
def test_store_claim_during_stop_gets_quit_and_process_cleanup(
        running_bridge, tmp_path, sleepers, monkeypatch, at_release):
    from vnflight import launch_execution
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    owner = sleepers()
    client = provision(running_bridge, "pending", claim=False)
    runtime = open_session(environment=agent_environment(client, tmp_path / "agent", {}))
    identity = client.credential.binding.game_launch_id
    runtime.mutate(lambda doc: doc["reservations"][identity].update(
        launch_resources={"claim": None, "storage_roots": {}},
        launch_file=dict(path=str(tmp_path / "vnflight_launch.json"), game_launch_id=identity)))
    confirmed = []
    def census(*args, **kwargs):
        if kwargs.get("stopped_process"):
            return False
        code, result = shim_request(client, "POST", client.bridge_url + "/slots/assign", {
            "game_id": "pending", "game_pid": owner.pid, "launch_id": identity,
            "shim_instance": client.fixture_shim_instance, "shim_protocol_version": SHIM_PROTOCOL_VERSION})
        assert code == 200, result
        # A clear census goes straight to the final read before free_slot.
        return not at_release
    monkeypatch.setattr(launch_execution, "stopped_plan_cleanup_uncertain", census)
    monkeypatch.setattr(launch_execution, "confirm_plan_process",
                        lambda rt, key, process: confirmed.append(process["pid"]))
    sent = []
    send = type(client)._send_command
    def observe(self, name, **kwargs):
        sent.append(name)
        return send(self, name, **kwargs)
    monkeypatch.setattr(type(client), "_send_command", observe)
    if at_release:
        with pytest.raises(CredentialError, match="registered just before release"):
            stop_reservation(runtime, identity, quit_wait=0)
        assert not confirmed and "quit" not in sent and owner.poll() is None
        assert runtime.reservation_status(identity)[1]["state"] == "claimed"
    stop_reservation(runtime, identity, quit_wait=0)
    assert confirmed == [owner.pid] and "quit" in sent
    assert owner.poll() is not None
    assert runtime.selected(identity)[1]["status"] == "ended"


@pytest.mark.parametrize("code", [0, 503, 410])
def test_store_census_status_gap(running_bridge, tmp_path, monkeypatch, code):
    from vnflight import launch_execution
    client = provision(running_bridge, "pending", claim=False)
    runtime = open_session(environment=agent_environment(client, tmp_path / "agent", {}))
    identity = client.credential.binding.game_launch_id
    runtime.mutate(lambda doc: doc["reservations"][identity].update(
        launch_file=dict(path=str(tmp_path / "vnflight_launch.json"), game_launch_id=identity)))
    status = runtime.reservation_status
    checks = []
    def poll(key, *, deadline=None):
        if deadline is not None:
            return code, {"error": "reservation_retired"} if code == 410 else {}
        return status(key)
    def census(*args, **kwargs):
        checks.append(True)
        return len(checks) == 1
    monkeypatch.setattr(runtime, "reservation_status", poll)
    monkeypatch.setattr(launch_execution, "stopped_plan_cleanup_uncertain", census)
    if code == 410:
        with pytest.raises(CredentialError, match="Reservation changed"):
            stop_reservation(runtime, identity, quit_wait=0)
        assert len(checks) == 1
    else:
        stop_reservation(runtime, identity, quit_wait=0)
        assert len(checks) == 2
        assert runtime.selected(identity)[1]["status"] == "ended"


def test_public_cli_cannot_stop_another_envelope(running_bridge, tmp_path):
    import sys

    client_a = provision(running_bridge, "a")
    client_b = provision(running_bridge, "b")
    env_a = agent_environment(client_a, tmp_path / "agent-a", {})
    env_b = agent_environment(client_b, tmp_path / "agent-b", {})
    rt_b = open_session(environment=env_b)
    child_env = dict(os.environ, **env_a)
    child_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    result = subprocess.run(
        [sys.executable, "-m", "vnflight.cli", "--session-file", str(rt_b.path), "--json", "stop", "b"],
        env=child_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode != 0 and "provisioned envelope" in result.stdout + result.stderr
    identity, _ = rt_b.selected()
    code, status = rt_b.reservation_status(identity)
    assert code == 200 and status["state"] == "claimed"


def _wire_shim_http(server, method, path, body=None, *, role=None, token=None):
    import http.client
    import json
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    headers = {"Content-Type": "application/json", "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION)}
    if role:
        headers[{
            "slot": "X-Slot-Token",
            "shim": "X-VNFlight-Shim-Token",
            "admin": "X-VNFlight-Admin-Token",
            "launcher": "X-VNFlight-Launcher-Token",
        }[role]] = token
    try:
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _setup_shim_peers(running_bridge):
    import hashlib
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    code, launcher = _wire_shim_http(running_bridge, "POST", "/launchers", {}, role="admin", token=running_bridge.slots.admin_token)
    assert code == 201
    code, reservation = _wire_shim_http(
        running_bridge,
        "POST",
        "/reservations",
        {
            "game_id": "rw",
            "game_launch_id": "launch",
            "slot_token": "agent-secret",
            "shim_token_hash": hashlib.sha256(b"shim-secret").hexdigest(),
        },
        role="launcher",
        token=launcher["launcher_token"],
    )
    assert code == 201
    claim = {
        "game_id": "rw",
        "game_pid": os.getpid(),
        "launch_id": "launch",
        "shim_instance": "original",
        "shim_protocol_version": SHIM_PROTOCOL_VERSION,
    }
    assert _wire_shim_http(running_bridge, "POST", "/slots/assign", claim, role="shim", token="shim-secret")[0] == 200
    return running_bridge, reservation["slot_id"], claim


@pytest.mark.parametrize("route", ["state", "status", "transcript", "transaction", "input-result"])
def test_shim_token_denied_on_agent_read_routes_and_allowed_on_pending(running_bridge, route):
    server, slot, _ = _setup_shim_peers(running_bridge)
    assert _wire_shim_http(server, "GET", f"/{slot}/{route}", role="shim", token="shim-secret")[0] == 403
    assert _wire_shim_http(server, "GET", f"/{slot}/pending", role="shim", token="shim-secret")[0] == 200


def test_shim_reload_retains_agent_credential_hash_and_denies_slot_free(running_bridge):
    import hashlib

    server, slot, claim = _setup_shim_peers(running_bridge)
    assert _wire_shim_http(
        server, "POST", "/slots/assign", dict(claim, shim_instance="replacement", replaces=["original"]), role="shim", token="shim-secret"
    )[0] == 200
    game = server.slots.get(slot)
    assert game.credential_hash == hashlib.sha256(b"agent-secret").hexdigest()
    assert _wire_shim_http(server, "GET", f"/{slot}/state", role="slot", token="agent-secret")[0] == 200
    assert _wire_shim_http(server, "POST", f"/slots/free/{slot}", {}, role="shim", token="shim-secret")[0] == 403


def test_forged_slot_assign_and_event_leave_shim_instance_and_transcript_untouched(running_bridge):
    server, slot, claim = _setup_shim_peers(running_bridge)
    forged = dict(claim, shim_instance="forged", replaces=["original"])
    assert _wire_shim_http(server, "POST", "/slots/assign", forged, role="slot", token="agent-secret")[0] == 403
    game = server.slots.get(slot)
    assert game._shim_transport.instance == "original"
    for kind in ("narration", "game_ended"):
        event = {"type": kind, "text": "forged", "_shim_instance": "original", "_source_lane": "story", "_source_seq": 1}
        assert _wire_shim_http(server, "POST", f"/{slot}/event", event, role="slot", token="agent-secret")[0] == 403
    assert server.slots.get(slot) is game and not game.transcript


def test_shim_secret_absent_from_operator_session_file_after_reserve(running_bridge, tmp_path):
    import hashlib
    import json
    from vnflight.credentials import CredentialBinding
    from vnflight.session_runtime import persist_operator_bridge

    url = f"http://127.0.0.1:{running_bridge.server_port}"
    persist_operator_bridge(tmp_path, CredentialBinding(url, running_bridge.bridge_launch_id), running_bridge.slots.admin_token)
    runtime = open_session(bridge_url=url, environment={"VNFLIGHT_DATA_DIR": str(tmp_path)})
    identity, agent_secret, _client = runtime.reserve_game("configured-alias")
    environment = runtime.shim_environment(identity)
    shim_secret = environment["VNFLIGHT_SHIM_TOKEN"]
    assert shim_secret != agent_secret and "VNFLIGHT_SLOT_TOKEN" not in environment
    assert json.loads(environment["VNFLIGHT_GAME_ID"]) == "configured-alias"
    assert shim_secret not in runtime.path.read_text(encoding="utf-8")
    assert runtime.document["reservations"][identity]["shim_token_hash"] == hashlib.sha256(shim_secret.encode()).hexdigest()


def test_eviction_before_handler_setup_is_quiet_and_releases_worker(running_bridge, capsys):
    import socket
    from vnflight.bridge import BridgeHandler

    entered, release, finished = (threading.Event() for _ in range(3))
    first_thread = []
    running_bridge._header_limit = 1
    running_bridge._request_slots = threading.BoundedSemaphore(2)

    class HeldHandler(BridgeHandler):
        def setup(self):
            if not entered.is_set():
                first_thread.append(threading.get_ident())
                entered.set()
                assert release.wait(3)
            super().setup()

    original = running_bridge.process_request_thread

    def observed(*args):
        try:
            return original(*args)
        finally:
            if first_thread == [threading.get_ident()]:
                finished.set()

    running_bridge.RequestHandlerClass = HeldHandler
    running_bridge.process_request_thread = observed
    with socket.create_connection(running_bridge.server_address, timeout=2):
        assert entered.wait(2)
        try:
            with socket.create_connection(running_bridge.server_address, timeout=2) as second:
                second.sendall(b"GET /status HTTP/1.1\r\nHost: localhost\r\n\r\n")
                assert b"200" in second.recv(4096)
                release.set()
                assert finished.wait(2)
        finally:
            release.set()
    assert "Traceback" not in capsys.readouterr().err
    # Both permits together: one could come from the healthy request alone.
    held = [running_bridge._request_slots.acquire(timeout=2) for _ in range(2)]
    for _ in filter(None, held):
        running_bridge._request_slots.release()
    assert held == [True, True]


def test_eviction_during_reader_timeout_setup_is_eof():
    import socket
    from vnflight.bridge import _DeadlineSocketReader

    with socket.socket() as connection:
        connection.close()
        assert _DeadlineSocketReader(connection, time.monotonic() + 2).readinto(bytearray(1)) == 0


@pytest.mark.parametrize("error", [RuntimeError("owned bug"), OSError("owned I/O fault")])
def test_unrelated_handler_fault_is_still_reported(running_bridge, capsys, error):
    import socket

    with socket.socket() as connection:
        connection.close()
        try:
            raise error
        except Exception:
            running_bridge.handle_error(connection, ("127.0.0.1", 1))
    assert str(error) in capsys.readouterr().err


def test_unknown_tokens_cannot_displace_authorized_registration_error_over_http(running_bridge):
    from types import SimpleNamespace
    from credential_helpers import provision, shim_request

    manager = running_bridge.slots
    manager._MAX_REGISTRATION_REJECTIONS = 6
    manager._MAX_UNAUTHENTICATED_REGISTRATION_REJECTIONS = 2
    client = provision(running_bridge, "owned", claim=False)
    url = "http://127.0.0.1:" + str(running_bridge.server_port)
    identity = client.credential.binding.game_launch_id
    assert (
        shim_request(
            client,
            "POST",
            url + "/slots/assign",
            dict(game_id="owned", launch_id=identity, shim_instance="fixture", shim_protocol_version=-1, game_pid=1),
        )[0]
        == 409
    )
    query = "/registration-rejection?game_launch_id=" + identity
    before = client._request("GET", url + query)
    assert before[0] == 200
    for index in range(12):
        stranger = SimpleNamespace(fixture_shim_token="FAKE-unknown-" + str(index))
        assert (
            shim_request(
                stranger,
                "POST",
                url + "/slots/assign",
                dict(game_id="unknown", launch_id="unknown-" + str(index)),
            )[0]
            == 403
        )
    assert client._request("GET", url + query) == before
    assert len(manager._registration_rejections) <= 3
    code, reply = shim_request(stranger, "GET", url + "/registration-rejection?game_launch_id=unknown-11")
    assert code == 200
    assert reply["registration_rejection"]["reason"] == "reservation_credential_required"
    assert "_authorized" not in reply["registration_rejection"]
    assert shim_request(stranger, "GET", url + query)[0] == 403
