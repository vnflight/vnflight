"""Independent real HTTP servers in one process: state, authority and lifecycle."""
from vnflight import bridge_http
from vnflight import slot_manager
import http.client
import json
import os
import threading
from contextlib import contextmanager

from vnflight import bridge
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


@contextmanager
def running(directory, identity, *, strict=True):
    manager = bridge.SlotManager(storage_dir=str(directory), admin_token=identity + "-admin",
                                 require_token=strict)
    server = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler,
        manager=manager, bridge_launch_id=identity, keep_alive=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, thread
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def request(server, method, path, body=None, token=None, role="slot"):
    connection = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers[{"slot": "X-Slot-Token", "admin": "X-VNFLIGHT-Admin-Token",
                     "launcher": "X-VNFLIGHT-Launcher-Token", "shim": "X-VNFlight-Shim-Token"}[role]] = token
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def assign(server, token, name):
    status, minted = request(server, "POST", "/launchers", {},
                             token=server.slots.admin_token, role="admin")
    assert status == 201, minted
    status, reservation = request(server, "POST", "/reservations", {
        "game_id": name, "game_launch_id": name + "-launch", "slot_token": token, "shim_token_hash": __import__("hashlib").sha256(("shim-"+token).encode()).hexdigest()},
        token=minted["launcher_token"], role="launcher")
    assert status == 201, reservation
    status, response = request(server, "POST", "/slots/assign", {
        "game_id": name, "game_pid": os.getpid(), "launch_id": name + "-launch",
        "shim_protocol_version": SHIM_PROTOCOL_VERSION, "shim_instance": "fixture-shim"}, token="shim-"+token, role="shim")
    assert status == 200, response
    return response["slot_id"]


def test_servers_cannot_read_authorize_or_free_each_others_slots(tmp_path, monkeypatch):
    with running(tmp_path / "a", "bridge-a") as (a, _), running(tmp_path / "b", "bridge-b") as (b, _):
        assert assign(a, "a-slot", "same-game") == assign(b, "b-slot", "same-game") == 1
        a.slots.get(1).push_event({"type": "narration", "text": "only A"})
        b.slots.get(1).push_event({"type": "narration", "text": "only B"})
        monkeypatch.setenv("VNFLIGHT_BRIDGE_LAUNCH_ID", "later-environment")
        for own, foreign, own_token, foreign_token, identity, story in (
            (a, b, "a-slot", "b-slot", "bridge-a", "only A"),
            (b, a, "b-slot", "a-slot", "bridge-b", "only B"),
        ):
            assert request(own, "GET", "/status")[1]["launch_id"] == identity
            assert request(own, "GET", "/1/state", token=foreign_token)[0] == 403
            assert request(own, "GET", "/1/state", token=foreign.slots.admin_token)[0] == 403
            assert request(own, "POST", "/slots/free/1", {}, token=foreign_token)[0] == 403
            status, state = request(own, "GET", "/1/state", token=own_token)
            assert status == 200
            assert [row["text"] for row in state["transcript"] if row.get("type") == "narration"] == [story]
        assert request(a, "POST", "/slots/free/1", {}, token="a-slot")[0] == 200
        assert a.slots.get(1) is None and b.slots.get(1) is not None
        assert request(b, "GET", "/1/state", token="b-slot")[0] == 200


def test_shutdown_uses_own_slot_table_and_does_not_stop_other_server(tmp_path):
    with running(tmp_path / "a", "a") as (a, a_thread), running(tmp_path / "b", "b") as (b, b_thread):
        assign(b, "b-slot", "busy")
        a.shutdown_grace_seconds = .01
        bridge._schedule_shutdown(a)
        a_thread.join(timeout=3)
        assert not a_thread.is_alive()  # B's game cannot keep empty A alive.
        assert b_thread.is_alive()
        assert request(b, "GET", "/1/state", token="b-slot")[0] == 200


def test_close_stops_only_its_own_watchdog(tmp_path):
    with running(tmp_path / "a", "a") as (a, _), running(tmp_path / "b", "b") as (b, _):
        a.slots.start_pid_watchdog(interval=60)
        b.slots.start_pid_watchdog(interval=60)
        a.shutdown()
        a.server_close()
        assert not a.slots._pid_watchdog_thread.is_alive()
        assert b.slots._pid_watchdog_thread.is_alive()
        assert request(b, "GET", "/status")[0] == 200


def test_default_identity_and_auth_policy_are_instance_local(tmp_path, monkeypatch):
    monkeypatch.delenv("VNFLIGHT_BRIDGE_LAUNCH_ID", raising=False)
    first = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler)
    second = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler)
    try:
        assert first.bridge_launch_id != second.bridge_launch_id
        assert first.slots is not second.slots
        assert first.allowed_hosts is not second.allowed_hosts
        assert first.slots.require_token is True
        assert second.slots.require_token is True
        assert first.slots.authority is not second.slots.authority
        first.allowed_hosts.add("one.localhost")
        assert not second.allowed_hosts
    finally:
        first.server_close()
        second.server_close()



def test_restart_archive_keeps_original_binding_and_cannot_control_new_slot(tmp_path):
    from test_bridge_http import _apply_act, _settle_act
    directory = tmp_path / "durable"
    with running(directory, "before") as (old, _):
        slot = assign(old, "old-secret", "same")
        game = old.slots.get(slot)
        _apply_act(game, "shared-nonce")
        game.push_event({"type": "narration", "text": "old consequence"})
        _settle_act(game, "shared-nonce", 1)
        query = "/{}/transaction?action_nonce=shared-nonce&bridge_launch_id=before&game_launch_id=same-launch".format(slot)
        assert request(old, "POST", "/slots/free/" + str(slot), {}, token="old-secret")[0] == 200
        code, final = request(old, "GET", query, token="old-secret")
        assert code == 200, final
        assert "old consequence" in json.dumps(final)
    with running(directory, "after") as (current, _):
        new_slot = assign(current, "new-secret", "same")
        assert new_slot > slot
        new_game = current.slots.get(new_slot)
        _apply_act(new_game, "shared-nonce")
        new_game.push_event({"type": "narration", "text": "new consequence"})
        _settle_act(new_game, "shared-nonce", 2)
        code, history = request(current, "GET", query, token="old-secret")
        assert code == 200, history
        assert "old consequence" in json.dumps(history)
        assert "new consequence" not in json.dumps(history)
        end = history["transaction"]["delivery_end"]
        assert request(current, "GET", query + "&ack=" + str(end), token="old-secret")[0] == 200
        assert request(current, "GET", "/{}/state".format(new_slot), token="old-secret")[0] == 403
        assert request(current, "POST", "/slots/free/" + str(new_slot), {}, token="old-secret")[0] == 403
        assert request(current, "GET", query.replace("before", "after"), token="old-secret")[0] == 403
        assert request(current, "GET", "/{}/transaction?action_nonce=shared-nonce".format(slot), token="old-secret")[0] in (400, 403)
        assert request(current, "GET", "/{}/state".format(new_slot), token="new-secret")[0] == 200


def test_http_free_schedules_non_keepalive_shutdown(tmp_path):
    with running(tmp_path / 'free', 'free') as (server, thread):
        assign(server, 'owned-slot', 'owned')
        server.shutdown_grace_seconds = .01
        assert request(server, 'POST', '/slots/free/1', {}, token='owned-slot')[0] == 200
        thread.join(timeout=3)
        assert not thread.is_alive()


def test_watchdog_reap_schedules_non_keepalive_shutdown(tmp_path, monkeypatch):
    with running(tmp_path / 'reaped', 'reaped') as (server, thread):
        assign(server, 'owned-slot', 'owned')
        (monkeypatch.setattr(slot_manager, 'owned_process_state', lambda identity: 'dead'), monkeypatch.setattr(bridge_http, 'owned_process_state', lambda identity: 'dead'))
        server.shutdown_grace_seconds = .01
        server.slots.start_pid_watchdog(interval=.01,
            on_empty=lambda: bridge._schedule_shutdown(server))
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert server.slots.is_empty()
