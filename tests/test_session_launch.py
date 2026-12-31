"""Reservation-first launch failures through real HTTP and private session files."""
from vnflight.cli import _cli_state_key
import json
import os
import sys
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from credential_helpers import provision, shim_request
from test_session_runtime import running_bridge, sleepers
from vnflight import lib, session_runtime
from vnflight.client import BridgeClient
from vnflight.credentials import (Credential, CredentialBinding, CredentialError,
                                  build_child_env, new_session, update_session)
from vnflight.process_ownership import owned_process_state
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def test_empty_pointer_environment_is_unset(launch_fixture, monkeypatch):
    monkeypatch.setenv('VNFLIGHT_MOVE_HOST_POINTER', '')
    launched, message, _slot = launch_fixture.launch()
    assert launched, message


@pytest.mark.parametrize('store', [False, True])
def test_launch_carries_operator_pointer_opt_out(launch_fixture, monkeypatch, store):
    fx = launch_fixture
    monkeypatch.setenv('VNFLIGHT_MOVE_HOST_POINTER', '0')
    if store:
        fx.game['launch_cmd'] = 'steam://run/fixture'
    launched, message, _slot = fx.launch()
    assert launched, message
    if store:
        payload = json.loads((fx.install / 'game/vnflight_launch.json').read_text(encoding='utf-8'))
        assert payload['move_host_pointer'] is False
    else:
        assert fx.spawns[-1]['environment']['VNFLIGHT_MOVE_HOST_POINTER'] == '0'


class WaitClock:
    """session_runtime's clock for fixture launches: only waits advance it.

    The fixture's 1 s connect budget is meant to bound the launch's own polling
    waits. Measured on the wall clock it also paid for the HTTP, fsync and
    process-identity work between them, which outlasted 1 s on a loaded full
    suite and failed launches whose game had already connected.
    """
    def __init__(self):
        self.waited = 0.0
        self.start = time.monotonic()

    def monotonic(self):
        return self.start + self.waited

    def sleep(self, seconds):
        time.sleep(seconds)
        self.waited += seconds

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def launch_fixture(running_bridge, tmp_path, monkeypatch, sleepers):
    monkeypatch.setattr(session_runtime, "time", WaitClock())
    url = "http://127.0.0.1:" + str(running_bridge.server_port)
    binding = CredentialBinding(url, running_bridge.bridge_launch_id)
    admin = BridgeClient(url, credential=Credential("admin", binding, "fixture-admin"))
    code, minted = admin._request("POST", url + "/launchers", {})
    assert code == 201
    document = new_session(binding, "agent")
    document["launcher_token"] = minted["launcher_token"]
    path = tmp_path / "data" / "sessions" / "agent.json"
    update_session(path, lambda _: None, initial=document)
    environment = build_child_env({}, kind="agent", data_dir=tmp_path / "data", session_file=path)
    runtime = session_runtime.open_session(environment=environment)
    install = tmp_path / "install"
    (install / "game").mkdir(parents=True)
    (install / 'game/vnflight.rpy').write_text('# owned activated fixture shim', encoding='utf-8')
    (install / 'game' / lib.INSTALL_RECEIPT_NAME).write_text(json.dumps(dict(
        version=1, always_on=True, manage_adapters=False,
        shim_sha256=lib._shim_fingerprint(install / 'game/vnflight.rpy'), adapter_sources=[])), encoding='utf-8')
    (install / "fixture.exe").touch()
    game = {"id": "fixture", "launch_cmd": '"' + str(install / "fixture.exe") + '"'}
    fixture = SimpleNamespace(runtime=runtime, install=install, game=game, spawns=[],
                              clock=session_runtime.time,
                              mode="ready", server=running_bridge, admin=admin)
    monkeypatch.setattr(lib, "shim_report", lambda *a: (None, ""))
    monkeypatch.setattr(lib, "shim_status", lambda *a, **kw: dict(checked=True, ok=True, unchecked=[]))
    monkeypatch.setattr(lib, "discover_games", lambda *a: [game])
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a: install)
    plan_launch = session_runtime.plan_launch
    def sleeper_plan(*args, **kwargs):
        plan = plan_launch(*args, **kwargs)
        # This fixture launches a real Python sleeper in place of the game;
        # its registration proves the launch ID, wherever the runtime lives.
        fixture.launch_plan = plan
        return plan
    monkeypatch.setattr(session_runtime, 'plan_launch', sleeper_plan)

    def spawn(parts, **kwargs):
        fixture.spawns.append(kwargs)
        identity, record = runtime.selected()
        client = runtime.client()
        # A native launch may only happen after durable intent and HTTP reserve.
        code, status = runtime.reservation_status(identity)
        assert code == 200 and status["state"] == "pending"
        if fixture.launch_plan['handoff'] == 'launch_file':
            payload = json.loads(Path(record["launch_file"]["path"]).read_text(encoding="utf-8"))
            assert payload["launch_id"] == identity
            shim_token = payload['shim_token']
            assert payload['game_id'] == record['game_id']
        else:
            assert fixture.launch_plan['handoff'] == 'environment'
            assert 'launch_file' not in record
            shim_token = kwargs["environment"]["VNFLIGHT_SHIM_TOKEN"]
            assert json.loads(kwargs['environment']['VNFLIGHT_GAME_ID']) == record['game_id']
            assert 'VNFLIGHT_SLOT_TOKEN' not in kwargs['environment']
        import hashlib
        assert hashlib.sha256(shim_token.encode()).hexdigest() == record['shim_token_hash']
        assert shim_token != record['slot_token']
        client.fixture_shim_token = shim_token
        if fixture.mode == "spawn_failure":
            return None, "fixture executable missing"
        process = sleepers()
        fixture.process = process
        if kwargs.get('on_spawn'):
            from vnflight.process_ownership import capture_spawned_process
            kwargs['on_spawn'](capture_spawned_process(process))
        if fixture.mode != "no_claim":
            protocol = SHIM_PROTOCOL_VERSION if fixture.mode != "bad_protocol" else -1
            code, result = shim_request(client, "POST", url + "/slots/assign", {
                "game_id": record["game_id"], "game_pid": process.pid, "launch_id": identity,
                "shim_protocol_version": protocol, "shim_instance": "fixture-shim"})
            assert code == (409 if fixture.mode == "bad_protocol" else 200), result
            if fixture.mode not in ("no_events", "bad_protocol"):
                from urllib.request import Request, build_opener, ProxyHandler
                request = Request(client._url("/event"), data=json.dumps({"type": "context", "context": "main_menu", "_shim_instance": "fixture-shim", "_source_lane": "story", "_source_seq": 1}).encode(), headers={"Content-Type": "application/json", "X-VNFlight-Shim-Token": shim_token, "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION)})
                with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
                    assert response.status == 200
        if fixture.mode in ("failed_receipt", "unrelated_receipt"):
            receipt = lib._launch_receipt_path(install / "game" / "vnflight_launch.json", identity)
            receipt.write_text(json.dumps({"launch_id": identity if fixture.mode == "failed_receipt" else "other",
                "status": "failed", "reason": "fixture shim startup failure"}), encoding="utf-8")
        return process.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", spawn)
    monkeypatch.setattr(lib, "_open_windows_protocol_url", lambda command: spawn([command]))
    def launch(**kwargs):
        return lib.launch_game("fixture", url, str(install), False, False,
            lib.ClientState(str(tmp_path / "continuation")), session_runtime=runtime,
            connect_timeout=kwargs.pop("connect_timeout", 1), **kwargs)
    fixture.launch = launch
    try:
        yield fixture
    finally:
        for identity, record in list(runtime.refresh()["reservations"].items()):
            if "process" in record or record["status"] == "pending":
                if record.get("launch_resources") and not record.get("process"):
                    # This fixture launched only the tracked sleeper, not a store child.
                    if getattr(fixture, "process", None) and fixture.process.poll() is None:
                        fixture.process.kill()
                        fixture.process.wait(timeout=30)
                    from vnflight.launch_execution import release_plan
                    release_plan(runtime, identity, cleanup_confirmed=True)
                session_runtime.stop_reservation(runtime, identity, quit_wait=0)


@pytest.mark.parametrize("foreign_name", ["fixture", "Fixture", "other"])
def test_launch_never_discovers_or_replaces_a_foreign_reservation(launch_fixture, sleepers, foreign_name):
    foreign_process = sleepers()
    foreign = provision(launch_fixture.server, foreign_name, game_pid=foreign_process.pid)
    ok, message, slot = launch_fixture.launch()
    assert ok, message
    assert slot != foreign.credential.binding.slot_id
    assert foreign_process.poll() is None
    assert foreign.state() is not None


@pytest.mark.skipif(os.name != 'nt', reason='Windows native protocol dispatcher')
def test_store_handoff_failure_cancels_reservation(launch_fixture, monkeypatch):
    launch_fixture.game['launch_cmd'] = 'steam://run/fixture?a=1&b=2'
    def refuse(command):
        raise OSError('No URL handler installed')
    monkeypatch.setattr(lib, '_open_windows_protocol_url', refuse)
    with pytest.raises(CredentialError, match='No URL handler installed'):
        launch_fixture.launch()
    records = list(launch_fixture.runtime.refresh()['reservations'].values())
    assert len(records) == 1 and records[0]['status'] == 'cancelled'


@pytest.mark.skipif(os.name != 'nt', reason='Windows native protocol dispatcher')
def test_store_handoff_without_launcher_pid_uses_claimed_game_identity(launch_fixture):
    launch_fixture.game['launch_cmd'] = 'steam://run/fixture?a=1&b=2'
    ok, message, _ = launch_fixture.launch()
    assert ok, message
    records = list(launch_fixture.runtime.refresh()['reservations'].values())
    assert records[0]['process']['pid'] == launch_fixture.process.pid


def test_posix_store_opener_never_becomes_owned_game(launch_fixture, monkeypatch):
    fx = launch_fixture
    fx.game['launch_cmd'] = 'steam://run/fixture'
    # Exercise the POSIX handoff branch on every CI host, with the existing
    # real bridge + tracked sleeper fixture rather than launching a store.
    monkeypatch.setattr(session_runtime, 'os', SimpleNamespace(**dict(vars(os), name='posix')))
    native_spawn = lib._launch_subprocess
    captured = []
    def opener(argv, **kwargs):
        captured.append(kwargs.get('on_spawn'))
        assert kwargs['enable_shim'] is False
        assert 'VNFLIGHT_SHIM_TOKEN' not in kwargs['environment']
        return native_spawn(argv, **kwargs)
    monkeypatch.setattr(lib, '_launch_subprocess', opener)
    launched, message, _slot = fx.launch()
    assert launched, message
    assert captured == [None]
    assert fx.runtime.selected()[1]['process']['pid'] == fx.process.pid  # registration only


def test_replace_stops_only_own_recorded_process(launch_fixture, sleepers):
    ok, message, first_slot = launch_fixture.launch()
    assert ok, message
    first_process = launch_fixture.process
    foreign_process = sleepers()
    foreign = provision(launch_fixture.server, "fixture", game_pid=foreign_process.pid)
    ok, message, second_slot = launch_fixture.launch()
    assert ok, message
    assert first_slot != second_slot
    first_process.wait(timeout=5)
    assert foreign_process.poll() is None
    assert foreign.state() is not None
    assert launch_fixture.process.poll() is None


@pytest.mark.parametrize('outcome', ['cancelled', 'unconfirmed', 'selection_changed'])
def test_failed_pre_spawn_replacement_preserves_the_right_selection(launch_fixture, monkeypatch, outcome):
    from vnflight import launch_execution
    fx = launch_fixture
    launched, message, _slot = fx.launch()
    assert launched, message
    old_id, old_record = fx.runtime.selected()
    old_process = fx.process
    assert fx.runtime.client().free_slot(old_record['slot_id'])[0]
    peer_id = None
    if outcome == 'selection_changed':
        peer_id, _, _ = fx.runtime.reserve_game('other')
        assert fx.runtime.client('launcher')._request('POST', fx.runtime.binding.bridge_url +
            '/reservations/' + peer_id + '/cancel', {})[0] == 200
        fx.runtime.mutate(lambda doc: (doc['reservations'][peer_id].update(status='cancelled'),
                                      doc.update(active_reservation=old_id)))
    attempts = []
    query = session_runtime.owned_process_state
    request = BridgeClient._request
    def refuse_before_spawn(plan, runtime, identity, spawn, **kwargs):
        attempts.append(identity)
        if outcome == 'selection_changed':
            runtime.mutate(lambda doc: doc.update(active_reservation=peer_id))
        raise CredentialError('fixture pre-spawn refusal')
    def transport(client, method, url, body=None, **kwargs):
        if (outcome == 'unconfirmed' and attempts
                and url.endswith('/reservations/' + attempts[-1] + '/cancel')):
            return 0, {}
        return request(client, method, url, body, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(session_runtime, 'owned_process_state', lambda record:
            'unknown' if record['pid'] == old_process.pid else query(record))
        patch.setattr(session_runtime, 'terminate_owned_process',
                      lambda *a: pytest.fail('uncertain old identity grants no signal'))
        patch.setattr(launch_execution, 'execute_plan', refuse_before_spawn)
        patch.setattr(BridgeClient, '_request', transport)
        with pytest.raises(CredentialError, match='fixture pre-spawn refusal'):
            fx.launch(replace=True)
        assert len(attempts) == 1 and len(fx.spawns) == 1
        failed_id = attempts[0]
        document = fx.runtime.refresh()
        assert document['reservations'][failed_id]['status'] == (
            'pending' if outcome == 'unconfirmed' else 'cancelled')
        expected = {'cancelled': old_id, 'unconfirmed': failed_id,
                    'selection_changed': peer_id}[outcome]
        assert document['active_reservation'] == fx.runtime.selected()[0] == expected
        retained = document['reservations'][old_id]
        assert retained['status'] == 'ended' and retained['cleanup_pending']
        assert retained['process'] == old_record['process']
        assert Path(retained['launch_resources']['claim']).is_file()
        assert old_process.poll() is None


def test_replacement_isolates_an_old_inflight_read_and_checkpoint(launch_fixture, tmp_path):
    """Port the old relaunch fence case to monotonic reservation IDs.

    A read already in flight may finish for the ended slot, but cannot bind,
    overwrite continuation for, or issue commands to the successor.
    """
    import threading
    from vnflight import cli
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    runtime = launch_fixture.runtime
    old = runtime.client()
    old_slot = old.credential.binding.slot_id
    launch_fixture.server.slots.get(old_slot).push_event({"type": "narration", "text": "old story"})
    entered, release = threading.Event(), threading.Event()
    errors = []
    get = old._get
    def delayed(*args, **kwargs):
        response = get(*args, **kwargs)
        entered.set()
        assert release.wait(30)
        return response
    old._get = delayed
    old_state = lib.ClientState(str(tmp_path / "continuation-race"))
    def waiter():
        try:
            old.poll(timeout=1, one_shot=True)
            cli._save_session(old, SimpleNamespace(), old_state)
        except BaseException as exc:
            errors.append(exc)
    worker = threading.Thread(target=waiter)
    worker.start()
    try:
        assert entered.wait(10), errors
        launched, message, _slot = launch_fixture.launch()
        assert launched, message
        successor = runtime.client()
        assert successor.credential.binding.slot_id > old_slot
        successor.cursor = 73
        state = lib.ClientState(str(tmp_path / "continuation-race"))
        cli._save_session(successor, SimpleNamespace(), state)
        key = _cli_state_key(successor)
        before = state.data[key]
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive() and not errors
    assert lib.ClientState(str(tmp_path / "continuation-race")).data[key] == before
    code, archived = get("/state")
    assert code == 200 and archived["reservation_ended"]
    assert archived["pending_request"] is None and archived["screen"] is None
    assert any(row.get("text") == "old story" for row in archived["transcript"])
    assert launch_fixture.server.slots.get(old_slot) is None
    assert old._post("/command", {"name": "quit", "nonce": "stale-owner"})[0] == 410
    assert launch_fixture.process.poll() is None
    assert launch_fixture.server.slots.get(successor.credential.binding.slot_id).pending_command is None


@pytest.mark.parametrize("mode", ["no_claim", "no_events"])
def test_partial_launch_retains_ownership_and_refuses_implicit_retry(launch_fixture, mode):
    launch_fixture.mode = mode
    started = launch_fixture.clock.monotonic()
    ok, message, slot = launch_fixture.launch(connect_timeout=.25)
    assert not ok and slot is not None
    assert "may still be starting" in message and "`wait`" in message
    assert 'stale shim' not in message
    assert ("shim registered" in message) is (mode == "no_events")
    assert launch_fixture.clock.monotonic() - started < 5
    _, record = launch_fixture.runtime.selected()
    assert owned_process_state(record["process"]) == "alive"
    assert "launch_file" not in record
    if mode == "no_claim":
        with pytest.raises(CredentialError, match="earlier launch remains unconfirmed"):
            launch_fixture.launch()
        assert len(launch_fixture.spawns) == 1


def test_spawn_failure_cancels_reservation_and_removes_owned_handshake(launch_fixture):
    launch_fixture.mode = "spawn_failure"
    with pytest.raises(CredentialError, match="fixture executable missing"):
        launch_fixture.launch()
    identity, record = launch_fixture.runtime.selected()
    assert record["status"] == "cancelled"
    assert "process" not in record and "launch_file" not in record
    assert not (launch_fixture.install / "game" / "vnflight_launch.json").exists()
    assert launch_fixture.runtime.reservation_status(identity)[1]["state"] == "cancelled"


@pytest.mark.parametrize("mode", ["bad_protocol", "failed_receipt"])
def test_registration_failure_is_reported_before_timeout_even_with_ready_state(launch_fixture, mode):
    launch_fixture.mode = mode
    if mode == "failed_receipt":
        launch_fixture.game["launch_cmd"] = "steam://run/fixture"
    started = launch_fixture.clock.monotonic()
    ok, message, slot = launch_fixture.launch(connect_timeout=30)
    assert not ok and 'registration failed' in message
    assert slot == launch_fixture.runtime.selected()[1]['slot_id']
    assert launch_fixture.clock.monotonic() - started < 5
    assert launch_fixture.process.poll() is None
    assert "process" in launch_fixture.runtime.selected()[1] or mode == "failed_receipt"
    if mode == "bad_protocol":
        assert "expected protocol " + str(SHIM_PROTOCOL_VERSION) in message
        assert "received protocol -1" in message
        assert "install-shim" in message and "restart" in message


def test_stop_by_game_is_repeatable_after_relaunches(launch_fixture):
    fx = launch_fixture
    launched, message, _slot = fx.launch()
    assert launched, message
    first_id, _ = fx.runtime.selected()
    first_process = fx.process
    launched, message, _slot = fx.launch()
    assert launched, message
    second_id, second = fx.runtime.selected()
    second_process = fx.process
    assert first_id != second_id and first_process.poll() is not None
    assert fx.runtime.selected("fixture")[0] == second_id
    assert session_runtime.stop_reservation(fx.runtime, "fixture", quit_wait=0) == second["slot_id"]
    assert second_process.poll() is not None
    assert session_runtime.stop_reservation(fx.runtime, "fixture", quit_wait=0) == second["slot_id"]
    assert fx.runtime.selected(first_id)[0] == first_id


def test_other_launch_receipt_cannot_override_our_ready_registration(launch_fixture):
    launch_fixture.mode = "unrelated_receipt"
    launch_fixture.game["launch_cmd"] = "steam://run/fixture"
    ok, message, slot = launch_fixture.launch()
    assert ok, message
    assert slot is not None


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeout_refuses_before_reserve_or_spawn(launch_fixture, timeout):
    ok, message, slot = launch_fixture.launch(connect_timeout=timeout)
    assert not ok and slot is None
    assert "timeout" in message.lower()
    assert not launch_fixture.spawns
    assert launch_fixture.runtime.refresh()["reservations"] == {}


def test_replacement_preflights_all_ownership_before_stopping_any_game(launch_fixture, sleepers):
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    owned = launch_fixture.process
    foreign_process = sleepers()
    foreign = provision(launch_fixture.server, "fixture", game_pid=foreign_process.pid)
    credential = foreign.credential
    launch_fixture.runtime.mutate(lambda document: document["reservations"].update({
        credential.binding.game_launch_id: dict(game_id="fixture", slot_id=credential.binding.slot_id,
            slot_token=credential.token, status="claimed")}))
    with pytest.raises(CredentialError, match="delegated"):
        launch_fixture.launch()
    assert owned.poll() is None
    assert foreign_process.poll() is None


@pytest.mark.parametrize("claimed", [False, True])
def test_foreign_install_handoff_is_not_overwritten(launch_fixture, sleepers, claimed):
    other = sleepers()
    path = launch_fixture.install / "game" / "vnflight_launch.json"
    document = {"bridge_url": "http://127.0.0.1:1", "slot_token": "foreign",
                "launch_id": "foreign-launch", "written_at": time.time(), "ttl": 900}
    if claimed:
        document["claimed_by"] = other.pid
    path.write_text(json.dumps(document), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(CredentialError, match="installation has"):
        launch_fixture.launch()
    assert not launch_fixture.spawns
    assert launch_fixture.runtime.refresh()["reservations"] == {}
    assert path.read_bytes() == before
    assert other.poll() is None


def test_writer_rechecks_ownership_after_preflight(launch_fixture, monkeypatch):
    launch_fixture.game["launch_cmd"] = "steam://run/fixture"
    path = launch_fixture.install / "game" / "vnflight_launch.json"
    original = lib._write_launch_file
    captured = []
    def concurrent_writer(*args, **kwargs):
        path.write_text(json.dumps({"launch_id": "racing-launch", "written_at": time.time(),
                                   "slot_token": "foreign", "ttl": 900}), encoding="utf-8")
        captured.append(path.read_bytes())
        return original(*args, **kwargs)
    monkeypatch.setattr(lib, "_write_launch_file", concurrent_writer)
    with pytest.raises(CredentialError, match="unclaimed launch"):
        launch_fixture.launch()
    assert not launch_fixture.spawns
    assert path.read_bytes() == captured[0]


@pytest.mark.parametrize("settings", [None, {"infer_endings": False, "auto_advance": True}])
def test_launch_applies_game_bridge_configuration(launch_fixture, settings):
    if settings:
        launch_fixture.game["bridge_config"] = settings
    ok, message, slot = launch_fixture.launch()
    assert ok, message
    configured = launch_fixture.runtime.client().state()["config"]
    if settings:
        assert all(configured[key] == value for key, value in settings.items())
    else:
        assert configured["infer_endings"] is None


def test_rejected_setup_keeps_owned_game_for_explicit_cleanup(launch_fixture, monkeypatch):
    launch_fixture.game["bridge_config"] = {"infer_endings": False}
    monkeypatch.setattr(BridgeClient, "set_config", lambda *a, **kw: {"ok": False})
    ok, message, slot = launch_fixture.launch()
    assert not ok and slot is not None and "configuration" in message
    assert launch_fixture.process.poll() is None
    assert launch_fixture.runtime.selected()[1]["status"] == "claimed"


@pytest.mark.parametrize("debug", [False, True])
def test_isolated_environment_handoff_avoids_shared_launch_file_and_parent_credentials(launch_fixture, monkeypatch, debug):
    for key, value in {"VNFLIGHT_BRIDGE_URL": "http://127.0.0.1:1", "VNFLIGHT_SAVE_SLOT": "player",
                       "VNFLIGHT_ADMIN_TOKEN": "parent-admin", "VNFLIGHT_TOKEN": "legacy",
                       "VNFLIGHT_SESSION_ENVELOPE": "parent-file"}.items():
        monkeypatch.setenv(key, value)
    ok, message, slot = launch_fixture.launch(save_slot="isolated", debug=debug)
    assert ok, message
    identity, record = launch_fixture.runtime.selected()
    environment = launch_fixture.spawns[0]["environment"]
    assert "launch_file" not in record
    assert not (launch_fixture.install / "game/vnflight_launch.json").exists()
    assert environment["VNFLIGHT_BRIDGE_URL"] == launch_fixture.runtime.binding.bridge_url
    assert environment["VNFLIGHT_SHIM_TOKEN"] != record["slot_token"]
    assert json.loads(environment["VNFLIGHT_GAME_ID"]) == record["game_id"]
    assert environment["VNFLIGHT_LAUNCH_ID"] == identity
    assert environment["VNFLIGHT_SAVE_SLOT"] == "isolated"
    assert not any(key in environment for key in ("VNFLIGHT_ADMIN_TOKEN", "VNFLIGHT_TOKEN", "VNFLIGHT_SESSION_ENVELOPE"))


def test_connection_result_persists_continuation_but_not_secrets(launch_fixture):
    diagnostics = {}
    launched, message, _slot = launch_fixture.launch(diagnostics=diagnostics)
    assert launched, message
    assert diagnostics["connected_after_s"] >= 0
    assert diagnostics["session_file"] == str(launch_fixture.runtime.path)
    continuation = Path(launch_fixture.runtime.data_dir).parent / "continuation" / ".vnflight_state.json"
    stored = json.loads(continuation.read_text(encoding="utf-8"))
    identity, record = launch_fixture.runtime.selected()
    assert stored[launch_fixture.runtime.binding.bridge_url + "/" + str(record["slot_id"])]["cursor"] == 0
    assert record["slot_token"] not in continuation.read_text(encoding="utf-8")
    assert "process" in record and "launch_file" not in record


def test_alias_uses_canonical_game_identity_before_reserving(launch_fixture, monkeypatch):
    launch_fixture.game["id"] = "Friendly_Alias"
    launch_fixture.game["game_dir"] = "fixture"
    # Config identity is authoritative even when the install folder differs.
    original = lib.launch_game
    ok, message, slot = original("Friendly_Alias", launch_fixture.runtime.binding.bridge_url,
        str(launch_fixture.install), False, False, lib.ClientState(str(launch_fixture.runtime.data_dir)),
        session_runtime=launch_fixture.runtime, connect_timeout=1)
    assert ok, message
    assert launch_fixture.runtime.selected()[1]["game_id"] == "friendly_alias"
    assert launch_fixture.runtime.client().state()["event_counter"] > 0


def test_direct_executable_can_register_using_environment_without_install_lookup(launch_fixture, monkeypatch):
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a: None)
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    assert not (launch_fixture.install / "game" / "vnflight_launch.json").exists()
    assert "launch_file" not in launch_fixture.runtime.selected()[1]


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows read-only handoff attribute")
def test_store_preflight_refuses_real_readonly_launch_file(launch_fixture):
    import stat
    target = launch_fixture.install / "game" / "vnflight_launch.json"
    target.write_text("{}", encoding="utf-8")
    target.chmod(stat.S_IREAD)
    launch_fixture.game["launch_cmd"] = "steam://rungameid/fixture"
    try:
        with pytest.raises(CredentialError, match="not writable"):
            session_runtime.prepare_session_launch("fixture", str(launch_fixture.install), 1)
        assert not launch_fixture.spawns
        assert not launch_fixture.runtime.refresh()["reservations"]
        assert target.read_text(encoding="utf-8") == "{}"
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.parametrize("flag", ["auto_advance", "fast_forward"])
def test_rejected_launch_mode_preserves_the_connected_game(launch_fixture, monkeypatch, flag):
    monkeypatch.setattr(BridgeClient, "_send_command", lambda *a, **kw: (False, "fixture refusal"))
    # Call the public entry point with the same prepared native fixture.
    options = dict(fast_forward=False, auto_advance=False)
    options[flag] = True
    # Reach the deliberately refused mode command before checking preservation;
    # startup latency and expired connect windows have separate tests.
    ok, message, slot = lib.launch_game("fixture", launch_fixture.runtime.binding.bridge_url,
        str(launch_fixture.install), client_state=lib.ClientState(str(launch_fixture.runtime.data_dir)),
        session_runtime=launch_fixture.runtime, connect_timeout=5, **options)
    assert not ok and slot is not None and "setup failed" in message
    assert launch_fixture.process.poll() is None
    assert "process" in launch_fixture.runtime.selected()[1]


def test_store_preflight_refuses_before_teardown(launch_fixture, monkeypatch):
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    previous = launch_fixture.process
    launch_fixture.game["launch_cmd"] = "steam://run/fixture"
    monkeypatch.setattr(lib, "_probe_launch_file_writable", lambda *a: "Cannot write store handshake")
    ok, message, slot = launch_fixture.launch()
    assert not ok and slot is None and "handshake" in message
    assert len(launch_fixture.spawns) == 1
    assert previous.poll() is None



def test_a_replacement_target_windows_cannot_start_leaves_the_running_game(launch_fixture, monkeypatch):
    # A text file named .exe passed preflight on its suffix: the running
    # game was stopped, then Windows refused the spawn (error 216).
    from vnflight import launch_isolation
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)  # The Windows rule, on any host.
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    previous = launch_fixture.process
    (launch_fixture.install / 'fixture.exe').write_text('fixture, not an exe', encoding='utf-8')
    ok, message, slot = launch_fixture.launch()
    assert not ok and slot is None and 'Windows cannot start' in message, message
    assert len(launch_fixture.spawns) == 1
    assert previous.poll() is None


@pytest.mark.parametrize('handoff', [None, 'environment'])
@pytest.mark.parametrize('mode', [0o644, 0o755])
def test_a_replacement_target_posix_cannot_execute_leaves_the_running_game(
        launch_fixture, monkeypatch, handoff, mode):
    # A Demo.sh without the execute bit passed preflight on its suffix: the
    # running game was stopped, then the spawn failed with EACCES. POSIX
    # executes every target but a Python script itself, so preflight asks the
    # resolved file for its execute permission before anything is stopped.
    from vnflight import launch_isolation
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', False)  # The POSIX rule, on any host.
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    previous = launch_fixture.process
    if os.name == 'nt':  # Windows grants every file X_OK; ask its POSIX mode instead.
        monkeypatch.setattr(launch_isolation, '_posix_executable', lambda path: bool(mode & 0o100))
    stopped = []
    terminate = session_runtime.terminate_owned_process
    monkeypatch.setattr(session_runtime, 'terminate_owned_process',
                        lambda *a, **kw: stopped.append(a) or terminate(*a, **kw))
    script = launch_fixture.install / 'Demo.sh'
    script.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    script.chmod(mode)
    launch_fixture.game['launch_cmd'] = '"' + str(script) + '"'
    if handoff:
        launch_fixture.game['handoff'] = handoff
    ok, message, slot = launch_fixture.launch()
    if mode & 0o100:
        assert ok, message
        previous.wait(timeout=5)
        assert len(launch_fixture.spawns) == 2 and stopped
        return
    assert not ok and slot is None and 'execute permission' in message and str(script) in message, message
    assert len(launch_fixture.spawns) == 1 and not stopped
    assert previous.poll() is None


def test_a_real_program_with_an_unusual_suffix_replaces_the_running_game(launch_fixture):
    # The image check reads the file: this host's own Python, copied as
    # game.bin, is admitted (on Windows by the real check), and replaces
    # the running game.
    import shutil
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    previous = launch_fixture.process
    program = launch_fixture.install / 'game.bin'
    shutil.copyfile(sys.executable, program)
    program.chmod(0o755)
    launch_fixture.game.update(launch_cmd='"' + str(program) + '"', handoff='environment')
    ok, message, slot = launch_fixture.launch()
    assert ok, message
    assert launch_fixture.launch_plan['parts'][0] == str(program)
    assert len(launch_fixture.spawns) == 2
    previous.wait(timeout=5)
    assert launch_fixture.process.poll() is None


@pytest.mark.parametrize('found', ['testgame.py', 'testgame.cmd'])
def test_a_bare_name_found_through_pathext_is_judged_by_the_file_found(launch_fixture, monkeypatch, found):
    # PATHEXT turned a bare name into testgame.py: preflight exempted the
    # script, the plan chose no interpreter from the extensionless name, and
    # the replacement stopped the running game before Windows refused the
    # spawn (error 193). A script is never looked up on PATH; a batch file
    # found there is the file the replacement runs.
    import shutil
    from vnflight import launch_isolation
    monkeypatch.setattr(launch_isolation, '_WINDOWS_PATHS', True)  # The Windows rule, on any host.
    on_path = launch_fixture.install.parent / 'bin-on-path'
    on_path.mkdir()
    program = on_path / found
    program.write_text('rem fixture', encoding='utf-8')
    program.chmod(0o755)
    monkeypatch.setenv('PATH', str(on_path) + os.pathsep + os.environ.get('PATH', ''))
    monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD;.PY')
    if os.name != 'nt':  # The Windows PATHEXT lookup, where shutil.which has none.
        lookup = shutil.which
        monkeypatch.setattr(shutil, 'which', lambda name, *a, **kw: (
            str(program) if name == 'testgame' else lookup(name, *a, **kw)))
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    previous = launch_fixture.process
    launch_fixture.game.update(launch_cmd='testgame', handoff='environment')
    ok, message, slot = launch_fixture.launch()
    if found.endswith('.py'):
        assert not ok and slot is None and 'Python script' in message, message
        assert len(launch_fixture.spawns) == 1
        assert previous.poll() is None
        return
    assert ok, message
    assert [os.path.normcase(part) for part in launch_fixture.launch_plan['parts']] == [
        os.path.normcase(os.path.abspath(str(program)))]
    previous.wait(timeout=5)
    assert launch_fixture.process.poll() is None

def test_ready_claim_does_not_consult_old_registration_rejection(launch_fixture, monkeypatch):
    monkeypatch.setattr(BridgeClient, "registration_rejection",
        lambda *a, **kw: pytest.fail("Confirmed exact claim must supersede earlier diagnostic"))
    launched, message, _slot = launch_fixture.launch()
    assert launched, message


def test_failure_receipt_arriving_during_ready_read_is_not_hidden(launch_fixture, monkeypatch):
    launch_fixture.game["launch_cmd"] = "steam://run/fixture"
    original = BridgeClient.state
    def state(client, *args, **kwargs):
        response = original(client, *args, **kwargs)
        identity = client.credential.binding.game_launch_id
        receipt = lib._launch_receipt_path(launch_fixture.install / "game" / "vnflight_launch.json", identity)
        receipt.write_text(json.dumps({"launch_id": identity, "status": "failed", "reason": "late receipt"}), encoding="utf-8")
        return response
    monkeypatch.setattr(BridgeClient, "state", state)
    ok, message, slot = launch_fixture.launch()
    assert not ok and 'late receipt' in message and slot is not None
    assert launch_fixture.process.poll() is None


def test_store_timeout_keeps_claim_intent_without_guessing_a_stale_shim(launch_fixture):
    launch_fixture.game["launch_cmd"] = "steam://run/fixture"
    launch_fixture.mode = "no_claim"
    ok, message, slot = launch_fixture.launch(connect_timeout=.1)
    assert not ok and slot is not None
    assert 'has not registered within' in message and 'stale shim' not in message
    assert Path(launch_fixture.runtime.selected()[1]["launch_file"]["path"]).exists()
    assert "process" not in launch_fixture.runtime.selected()[1]  # URL launcher isn't the game.


def test_bridge_loss_before_replacement_leaves_owned_game_alone(launch_fixture, monkeypatch):
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    previous = launch_fixture.process
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda *a, **kw: None)
    with pytest.raises(CredentialError, match="binding changed"):
        launch_fixture.launch()
    assert previous.poll() is None
    assert len(launch_fixture.spawns) == 1


@pytest.mark.parametrize("status", [None, {}, {"shim_protocol_version": -1}])
def test_launch_refuses_unavailable_or_incompatible_bridge_before_spawning(launch_fixture, monkeypatch, status):
    if status is not None:
        status = dict(status, bridge_launch_id=launch_fixture.runtime.binding.bridge_launch_id)
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda *a, **kw: status)
    with pytest.raises(CredentialError, match="binding changed|protocol does not match"):
        launch_fixture.launch()
    assert not launch_fixture.spawns
    assert launch_fixture.runtime.refresh()["reservations"] == {}


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("valid_launcher", [False, True])
def test_cleanup_lost_reservation_acceptance(launch_fixture, monkeypatch, accepted, valid_launcher):
    fixture = launch_fixture
    original = BridgeClient._request
    identities = []

    def lose_response(client, method, url, body=None, **kwargs):
        if method == "POST" and url.endswith("/reservations"):
            identities.append(body["game_launch_id"])
            if accepted:
                original(client, method, url, body, **kwargs)
            return None, None
        return original(client, method, url, body, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(BridgeClient, "_request", lose_response)
        with pytest.raises(CredentialError, match="unconfirmed"):
            fixture.launch()
    assert len(identities) == 2 and identities[0] == identities[1]
    assert not fixture.spawns
    identity, record = fixture.runtime.selected()
    assert record["slot_id"] is None
    if not valid_launcher:
        token = fixture.runtime.refresh()["launcher_token"]
        fixture.runtime.mutate(lambda document: document.update(launcher_token="wrong-launcher"))
        try:
            refused_runtime = session_runtime.open_session(
                session_file=str(fixture.runtime.path), principal="agent",
                environment={"VNFLIGHT_DATA_DIR": str(fixture.runtime.data_dir),
                             "VNFLIGHT_SESSION_ENVELOPE": str(fixture.runtime.path)})
            with pytest.raises(CredentialError, match="unresolved"):
                session_runtime.stop_reservation(refused_runtime, identity, quit_wait=0)
            assert fixture.runtime.selected(identity)[1]["slot_id"] is None
            assert fixture.runtime.selected(identity)[1]["status"] == "pending"
            assert not fixture.spawns
        finally:
            fixture.runtime.mutate(lambda document: document.update(launcher_token=token))
    session_runtime.stop_reservation(fixture.runtime, identity, quit_wait=0)
    _, final = fixture.runtime.selected(identity)
    assert final["status"] == "ended"
    assert len(fixture.runtime.refresh()["reservations"]) == 1
    code, status = fixture.runtime.reservation_status(identity)
    assert code == 200 and status["state"] == "ended"
    assert not fixture.spawns


def test_relaunch_after_own_game_crashes_keeps_foreign_game(launch_fixture, sleepers):
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    dead = launch_fixture.process
    old_id, _ = launch_fixture.runtime.selected()
    dead.kill()
    dead.wait(timeout=30)
    other = sleepers()
    foreign = provision(launch_fixture.server, "fixture", game_pid=other.pid)
    ok, message, slot = launch_fixture.launch()
    assert ok, message
    assert launch_fixture.process.poll() is None
    assert launch_fixture.runtime.refresh()["reservations"][old_id]["status"] == "ended"
    assert other.poll() is None and foreign.state() is not None


def test_relaunch_retires_two_owned_reservations_only(launch_fixture, sleepers):
    from vnflight.process_ownership import read_owned_process
    launched, message, _slot = launch_fixture.launch()
    assert launched, message
    first = launch_fixture.process
    first_id, _ = launch_fixture.runtime.selected()
    second, outsider = sleepers(), sleepers()
    extra = provision(launch_fixture.server, "fixture", game_pid=second.pid)
    foreign = provision(launch_fixture.server, "fixture", game_pid=outsider.pid)
    credential = extra.credential
    launch_fixture.runtime.mutate(lambda document: document["reservations"].update({
        credential.binding.game_launch_id: dict(game_id="fixture", slot_id=credential.binding.slot_id,
            slot_token=credential.token, status="claimed", process=read_owned_process(second.pid))}))
    ok, message, slot = launch_fixture.launch()
    assert ok, message
    first.wait(timeout=5)
    second.wait(timeout=5)
    records = launch_fixture.runtime.refresh()["reservations"]
    assert records[first_id]["status"] == "ended"
    assert records[credential.binding.game_launch_id]["status"] == "ended"
    assert outsider.poll() is None and foreign.state() is not None
    assert launch_fixture.process.poll() is None


def test_a_game_that_registered_then_died_is_not_reported_as_starting(launch_fixture, monkeypatch):
    launch_fixture.mode = "no_events"
    with monkeypatch.context() as patch:
        patch.setattr(session_runtime, "owned_process_state", lambda process: "dead")
        ok, message, slot = launch_fixture.launch(connect_timeout=.25)
    assert not ok and slot is not None
    assert "registered, then exited" in message and "may still be starting" not in message


def test_a_registered_game_is_recorded_once_while_its_first_state_is_awaited(launch_fixture, monkeypatch):
    from vnflight import launch_execution
    launch_fixture.mode = "no_events"
    confirmed = []
    original = launch_execution.confirm_plan_process
    monkeypatch.setattr(launch_execution, "confirm_plan_process",
                        lambda *args: confirmed.append(1) or original(*args))
    ok, message, slot = launch_fixture.launch(connect_timeout=1)
    assert not ok and slot is not None
    # Each poll after the claim used to repeat the fsynced record writes.
    assert len(confirmed) == 1


def test_a_game_that_died_at_registration_names_its_game_log(launch_fixture, monkeypatch):
    from vnflight import launch_execution
    launch_fixture.mode = "no_events"
    with monkeypatch.context() as patch:
        patch.setattr(launch_execution, "owned_process_state", lambda process: "dead")
        ok, message, slot = launch_fixture.launch(connect_timeout=.25)
    assert not ok and slot is not None
    assert "registered, then exited" in message and "_stdout.log" in message


def test_a_game_without_its_shim_is_told_to_install_it(launch_fixture, monkeypatch):
    launch_fixture.mode = "no_claim"
    with monkeypatch.context() as patch:
        calls = []
        # Present when the launch was checked, missing by the deadline.
        patch.setattr(lib, "shim_report", lambda *a: (calls.append(1) and None or (
            None if len(calls) == 1 else "fixture has no installed vnflight shim."), None))
        ok, message, slot = launch_fixture.launch(connect_timeout=.25)
    assert not ok and slot is not None
    assert "shim is not installed" in message and "may still be starting" not in message


def test_slow_start_guidance_uses_the_reading_interface():
    from vnflight.format import set_text_interface, _TEXT_INTERFACE
    slow = dict(slot_id=3, timeout=30, registered=False, game_id="tq", store=False)
    previous = _TEXT_INTERFACE[0]
    try:
        set_text_interface("mcp")
        mcp = session_runtime.slow_start_message(slow)
        set_text_interface("cli")
        cli_text = session_runtime.slow_start_message(slow)
    finally:
        set_text_interface(previous)
    assert "wait()" in mcp and 'launch(game_id="tq", timeout=...)' in mcp and "--" not in mcp
    # Every call printed for MCP names only arguments its tool schema declares.
    import re
    from vnflight.mcp import _TOOLS
    schemas = {tool["name"]: tool["parameters"].get("properties", {}) for tool in _TOOLS}
    calls = re.findall(r"\b(launch|stop|wait)\(([^)]*)\)", mcp)
    assert {name for name, _ in calls} == {"launch", "stop", "wait"}
    for name, arguments in calls:
        for argument in re.findall(r"(\w+)=", arguments):
            assert argument in schemas[name], (name, argument)
    assert "`launch tq --timeout SECONDS`" in cli_text and "--no-auto" in cli_text and "wait()" not in cli_text
    store = session_runtime.slow_start_message(dict(slow, store=True))
    assert "store client may still be starting it" in store


def test_store_launch_refuses_a_copy_already_running_outside_vnflight(launch_fixture, monkeypatch):
    # The store client would only bring that window forward; the copy read
    # its launch file at startup and would never join, so the launch would
    # only time out as a slow start.
    from vnflight import process_ownership
    fx = launch_fixture
    fx.game['launch_cmd'] = 'steam://run/fixture'
    (fx.install / 'fixture.py').touch()  # A distributed Ren'Py game's root launcher pair.
    (fx.install / 'renpy').mkdir()
    runtime_dir = fx.install / 'lib' / 'windows-i686'
    runtime_dir.mkdir(parents=True)
    for name in ('fixture.exe', 'pythonw.exe', 'zsync.exe'):
        (runtime_dir / name).touch()
    censused = []
    def census(roots, project=None, **kwargs):
        censused.append(sorted(Path(root) for root in roots))
        return 'alive'
    monkeypatch.setattr(process_ownership, 'runtime_process_state', census)
    with pytest.raises(CredentialError, match='already running, not under a current vnflight launch'):
        fx.launch()
    # Only the game's own executables: never a generic runtime or the bundled zsync tool.
    assert censused == [sorted([fx.install / 'fixture.exe', runtime_dir / 'fixture.exe'])]
    assert fx.spawns == []
    records = list(fx.runtime.refresh()['reservations'].values())
    assert len(records) == 1 and records[0]['status'] == 'cancelled'
    assert not (fx.install / 'game' / 'vnflight_launch.json').exists()
    # Its claim was released: once the copy is closed, the same launch works.
    monkeypatch.setattr(process_ownership, 'runtime_process_state', lambda *a, **kw: 'dead')
    ok, message, _ = fx.launch()
    assert ok, message



def test_store_launch_ignores_tools_running_from_the_install_folder(launch_fixture, monkeypatch):
    # A bundled utility (zsync, an uninstaller) running from the folder with
    # the game closed must not block the launch.
    from vnflight import process_ownership
    fx = launch_fixture
    fx.game['launch_cmd'] = 'steam://run/fixture'
    (fx.install / 'fixture.py').touch()
    (fx.install / 'renpy').mkdir()
    (fx.install / 'unins000.exe').touch()
    (fx.install / 'lib' / 'py3-windows-x86_64').mkdir(parents=True)
    (fx.install / 'lib' / 'py3-windows-x86_64' / 'zsync.exe').touch()
    tools = {fx.install / 'unins000.exe', fx.install / 'lib' / 'py3-windows-x86_64' / 'zsync.exe'}
    def census(roots, project=None, **kwargs):
        # A running tool is alive only for a census that names its file.
        return 'alive' if tools & {Path(root) for root in roots} else 'dead'
    monkeypatch.setattr(process_ownership, 'runtime_process_state', census)
    ok, message, _ = fx.launch()
    assert ok, message


def _renpy_layout(root, *names):
    for name in ('renpy/common/00start.rpy', 'game/script.rpy') + names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).touch()
    return root


def test_renpy_game_executables_are_the_confirmed_launcher_and_game_binaries(tmp_path):
    root = _renpy_layout(tmp_path / 'Game', 'Game.py', 'Game.exe', 'Game-32.exe', 'Game.sh', 'unins000.exe',
        'lib/py3-windows-x86_64/python.exe', 'lib/py3-windows-x86_64/pythonw.exe',
        'lib/py3-windows-x86_64/zsync.exe', 'lib/py3-linux-x86_64/Game', 'lib/py3-linux-x86_64/python',
        'lib/py3-linux-x86_64/zsyncmake', 'lib/windows-i686/Game.exe', 'lib/python3.9/os.py')
    found = {path.relative_to(root).as_posix() for path in session_runtime.renpy_game_executables(root)}
    assert found == {'Game.exe', 'Game-32.exe', 'lib/py3-linux-x86_64/Game', 'lib/windows-i686/Game.exe'}


@pytest.mark.parametrize('layout', ['tool_beside_game', 'tool_only_no_renpy', 'no_launcher'])
def test_ambiguous_layouts_name_no_game_executable(tmp_path, layout):
    # A refusal needs a confirmed game: a support tool's own .py/.exe pair
    # beside the game, or a folder that is not a Ren'Py layout, names nothing.
    root = tmp_path / 'Game'
    if layout == 'tool_beside_game':
        _renpy_layout(root, 'Game.py', 'Game.exe', 'support-check.py', 'support-check.exe')
    elif layout == 'tool_only_no_renpy':
        for name in ('support-check.py', 'support-check.exe'):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).touch()
    else:
        _renpy_layout(root, 'Game.exe')
    assert session_runtime.renpy_game_executables(root) == []


@pytest.mark.skipif(not hasattr(os, 'symlink'), reason='needs symlinks')
@pytest.mark.parametrize('target', ['system/python3', 'Game/lib/py3-linux-x86_64/python'])
def test_a_game_named_link_never_counts(tmp_path, target):
    # Outside the install (the system interpreter) or inside it (a bundled
    # generic python): a game-named alias is left to the handshake.
    root = _renpy_layout(tmp_path / 'Game', 'Game.py', 'lib/py3-linux-x86_64/python')
    (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / target).touch()
    try:
        os.symlink(tmp_path / target, root / 'lib/py3-linux-x86_64/Game')
    except OSError as exc:
        # Only a missing Windows symlink privilege (ERROR_PRIVILEGE_NOT_HELD)
        # is the declared skip; any other failure (a full disk, say) fails.
        if getattr(exc, 'winerror', None) != 1314:
            raise
        pytest.skip('symlink creation is not permitted here')
    assert session_runtime.renpy_game_executables(root) == []


def test_a_game_named_link_never_counts_on_any_host(tmp_path, monkeypatch):
    from pathlib import Path as _Path
    root = _renpy_layout(tmp_path / 'Game', 'Game.py', 'Game.exe', 'lib/py3-linux-x86_64/Game')
    alias = root / 'lib/py3-linux-x86_64/Game'
    real = _Path.is_symlink
    monkeypatch.setattr(_Path, 'is_symlink', lambda self: self == alias or real(self))
    assert session_runtime.renpy_game_executables(root) == [root / 'Game.exe']


@pytest.mark.parametrize("versions,unsupported", [
    ("version_tuple = (6, 13, 11, 0)", True),
    ("version = '6.99.4'", False),
    ("version = '6.13.11'\nversion_tuple = (7, 5, 2, 0)", False),
    ("", False),
])
def test_unregistered_game_reports_only_confirmed_old_engine(launch_fixture, versions, unsupported):
    fx = launch_fixture
    engine = fx.install / "renpy"
    engine.mkdir()
    (engine / "__init__.py").write_text(versions + "\nraise Exception('never execute')")
    fx.mode = "no_claim"
    ok, message, slot = fx.launch(connect_timeout=.1)
    assert not ok and slot is not None
    assert "has not registered" in message
    assert ("Ren'Py 6.99" in message and "Python 2.7" in message) == unsupported
    assert ("may still be starting" in message) != unsupported

    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
    ctx = HandlerContext(client=fx.runtime.client())
    for name, args in (("state", {}), ("wait", {"timeout": .25})):
        result = handle_tool(ctx, name, args)
        assert result["reason"] == ("unsupported_engine" if unsupported else "reservation_pending")
        assert result["retry_safe"] is not unsupported
        assert ("Ren'Py 6.99" in result["error"]) == unsupported
        assert ("Wait briefly" in result["error"]) != unsupported
        assert render_tool_result_text(result).count("has not registered") == 1
