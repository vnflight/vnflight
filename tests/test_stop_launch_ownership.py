"""Stop, launch and bridge shutdown act only on what they have confirmed."""
import hashlib
import json
import os
import socket
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from vnflight import launch_execution, lib, mcp, process_ownership
from vnflight import session_runtime as sr
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError
from vnflight.reservations import ReservationAuthority, ReservationError

ADMIN = [("x-vnflight-admin-token", "local-admin")]
URL = "http://127.0.0.1:1"


def reserve(authority):
    token = authority.mint_launcher(ADMIN)["launcher_token"]
    return authority.create([("x-vnflight-launcher-token", token)], game_id="fixture", game_launch_id="one",
                            slot_token="fixture-slot", shim_token_hash=hashlib.sha256(b"fixture-shim").hexdigest())


@pytest.mark.parametrize("failures, bridge_gone, freed", [
    (0, False, True), (2, False, True), (9, False, False), (9, True, True)])
@pytest.mark.parametrize("code", [503, 0])
def test_stop_does_not_succeed_while_its_reservation_is_unconfirmed(monkeypatch, failures, bridge_gone, freed, code):
    authority = ReservationAuthority("bridge", "local-admin")
    slot = [("x-slot-token", "fixture-slot")]
    record = dict(status="pending", game_id="fixture", slot_id=reserve(authority)[1]["slot_id"],
                  process=dict(pid=1234, created_at=100))
    document = dict(reservations={"one": record})
    reads = []

    def status(identity):
        reads.append(identity)
        if 2 <= len(reads) < 2 + failures:
            return code, {"error": "busy"}
        return 200, authority.status(slot, identity)
    runtime = NS(binding=NS(bridge_url=URL, bridge_launch_id="bridge"), refresh=lambda: document,
                 mutate=lambda change: change(document), selected=lambda key: ("one", record),
                 reservation_status=status,
                 client=lambda **kw: NS(free_slot=lambda number: (True, authority.end(slot, number))))
    monkeypatch.setattr(sr, "probe_bridge", lambda url: (
        None if bridge_gone and len(reads) >= 2 else dict(bridge_launch_id="bridge")))
    monkeypatch.setattr(sr, "owned_process_state", lambda process: "dead")
    monkeypatch.setattr(sr, "terminate_owned_process", lambda process: True)
    monkeypatch.setattr(sr.time, "sleep", lambda seconds: None)
    if freed:
        assert sr.stop_reservation(runtime, "one") == record["slot_id"]
        assert record["status"] == "ended"
        assert authority.close_if_empty() is not bridge_gone
    else:
        with pytest.raises(CredentialError, match="record retained"):
            sr.stop_reservation(runtime, "one")
        assert record["status"] != "ended"


@pytest.mark.parametrize("view, ready", [
    (dict(status="idle", event_counter=1), True),
    (dict(status="ended", event_counter=1, process="exiting"), False),
    (dict(status="ended", event_counter=1, reservation_ended=True), False),
])
def test_a_game_that_already_ended_is_not_launched(monkeypatch, tmp_path, view, ready):
    client = BridgeClient(URL)
    client.credential = NS(binding=NS(slot_id=1))
    client._request = lambda *args, **kw: (200, dict(state="claimed"))
    client._get = lambda route, **kw: (200, dict(view))
    document = dict(reservations={}, active_reservation=None)

    def reserve_game(game):
        document["reservations"]["one"] = dict(game_id=game, slot_id=1, status="pending")
        return "one", "unused", client
    runtime = NS(binding=NS(bridge_url=URL, bridge_launch_id="bridge"), data_dir=tmp_path, path=tmp_path / "unused",
                 _shim_tokens={"one": "fixture"}, refresh=lambda: document, mutate=lambda change: change(document),
                 reserve_game=reserve_game, client=lambda role: None)
    prepared = dict(game={}, command="unused", timeout=1, root=tmp_path, install_root=tmp_path, canonical="fixture",
                    store_launch=False, shim_note=None, launch_plan=dict(installation=str(tmp_path), handoff="direct"))
    monkeypatch.setattr(sr, "prepare_launch_options", lambda *args, **kw: ({}, [], False))
    monkeypatch.setattr(sr, "check_install_handoff", lambda *args, **kw: None)
    monkeypatch.setattr(sr, "probe_bridge", lambda *args, **kw: dict(
        bridge_launch_id="bridge", shim_protocol_version=sr.SHIM_PROTOCOL_VERSION))
    monkeypatch.setattr(launch_execution, "registered_plan_process", lambda *args, **kw: (dict(pid=1234), "alive"))
    monkeypatch.setattr(launch_execution, "confirm_plan_process", lambda *args, **kw: None)
    monkeypatch.setattr(launch_execution, "execute_plan", lambda *args, **kw: (1234, None))
    monkeypatch.setattr(lib, "_launch_subprocess", Mock(side_effect=AssertionError("no spawn")))
    ok, message, slot = sr.launch_in_session(runtime, "fixture", str(tmp_path), Mock(data={}), prepared=prepared,
                                             auto_advance=False, diagnostics={})
    assert (ok, slot) == (ready, 1)
    assert ("exited before it was ready" in message) is not ready


class Shutdown:
    """Bridge stops against a real reservation authority and scripted replies."""

    def __init__(self, monkeypatch, terminate, reply=lambda operation, answer: answer):
        self.authority = ReservationAuthority("bridge", "local-admin")
        document = dict(reservations={})

        def request(method, url, body):
            if body["operation"] == "close":
                answer = dict(closed=self.authority.close_if_empty(body["stop_id"]))
            else:
                self.authority.reopen(body["stop_id"])
                answer = dict(closed=False)
            return reply(body["operation"], (200, answer))
        self.runtime = NS(binding=NS(bridge_url=URL, bridge_launch_id="bridge"), path="unused.json",
                          data_dir="unused", credentials=NS(admin=True), refresh=lambda: document,
                          reconcile_reservations=lambda: document,
                          client=lambda role: NS(list_slots=lambda: [], _request=request))
        owner = dict(version=1, bridge_url=URL, bridge_launch_id="bridge", process={})
        monkeypatch.setattr(sr, "_bridge_owner_path", lambda *args: NS(read_text=lambda **kw: json.dumps(owner)))
        monkeypatch.setattr(sr, "probe_bridge", lambda url: dict(bridge_launch_id="bridge"))
        monkeypatch.setattr(sr, "terminate_owned_process", lambda process: terminate(self))
        monkeypatch.setattr(sr, "prune_operator_sessions", lambda *args: None)
        monkeypatch.setattr(sr.time, "sleep", lambda seconds: None)

    def stop(self):
        sr.stop_session_bridge(self.runtime)

    def admits(self):
        try:
            return reserve(self.authority)[1]["state"] == "pending"
        except ReservationError as refused:
            assert refused.code == "bridge_closing"
            return False


def test_a_failed_stop_does_not_reopen_the_bridge_under_another(monkeypatch):
    calls = []

    def terminate(bridge):
        calls.append(1)
        if len(calls) == 2:
            return False  # The second stop could not verify the process.
        with pytest.raises(CredentialError):
            bridge.stop()
        assert not bridge.admits()
        return True
    bridge = Shutdown(monkeypatch, terminate)
    bridge.stop()
    assert len(calls) == 2 and not bridge.admits()


@pytest.mark.parametrize("lost, stopped", [(1, True), (9, False)])
def test_a_lost_close_reply_never_leaves_the_bridge_closed(monkeypatch, lost, stopped):
    replies = []

    def reply(operation, answer):
        replies.append(operation)
        return (0, {"error": "timed out"}) if operation == "close" and len(replies) <= lost else answer
    bridge = Shutdown(monkeypatch, lambda bridge: True, reply)
    if stopped:
        bridge.stop()
        return
    with pytest.raises(CredentialError, match="did not confirm"):
        bridge.stop()
    assert bridge.admits()


def handoff(tmp_path, **claim):
    game = tmp_path / "game"
    game.mkdir()
    (game / lib.LAUNCH_FILE_NAME).write_text(json.dumps(dict(launch_id="old", **claim)), encoding="utf-8")
    return NS(refresh=lambda: dict(reservations={}))


@pytest.mark.parametrize("age, blocked", [(7200, False), (60, True)])
def test_a_launch_file_from_before_this_boot_blocks_nothing(monkeypatch, tmp_path, age, blocked):
    runtime = handoff(tmp_path, claimed_by=4321, claimed_at=time.time() - age)
    monkeypatch.setattr(process_ownership, "boot_started_at", lambda: time.time() - 3600)

    def unreadable(pid):
        raise PermissionError("protected process")
    monkeypatch.setattr(sr, "read_owned_process", unreadable)
    if not blocked:
        sr.check_install_handoff(runtime, tmp_path)
        return
    with pytest.raises(CredentialError, match="delete that file"):
        sr.check_install_handoff(runtime, tmp_path)


def test_this_boot_started_in_the_past():
    booted = process_ownership.boot_started_at()
    assert booted is None or 0 < booted < time.time()


@pytest.mark.parametrize("gone, census, uncertain", [
    (True, "alive", True), (True, "dead", False), (True, "unknown", False), (False, "alive", False)])
def test_a_game_that_restarted_itself_is_not_reported_stopped(monkeypatch, tmp_path, gone, census, uncertain):
    game = dict(pid=1234, created_at=100)
    record = dict(launch_resources=dict(claim=str(tmp_path / "claim.json")))
    runtime = NS(refresh=lambda: dict(reservations={"one": record}))
    monkeypatch.setattr(launch_execution, "_read_install_claim", lambda path: dict(owner="me", game=game))
    monkeypatch.setattr(launch_execution, "_claim_owner", lambda *args: "me")
    monkeypatch.setattr(launch_execution, "_owned_identity_state", lambda claimed, stopped: "alive")
    monkeypatch.setattr(launch_execution, "_native_state", lambda claim: census)
    monkeypatch.setattr(launch_execution, "_EXITING_CHILD_WAIT_S", 0)
    blockers = {}
    assert launch_execution.stopped_plan_cleanup_uncertain(
        runtime, "one", stopped_process=game, blockers=blockers, gone_before_stop=gone) is uncertain
    assert blockers == (dict(runtime="alive") if uncertain else {})


@pytest.mark.parametrize("receipt, own", [
    (dict(game_launch_id="another-launch"), False), ({}, False),
    (dict(cleanup_unconfirmed=True), False), (dict(cleanup_unconfirmed=False), True)])
def test_stopping_another_game_keeps_the_cancelled_calls_state_read(monkeypatch, tmp_path, receipt, own):
    from test_mcp_cancellation import _scripted_server
    from test_mcp_capabilities import provisioned_mcp_runtime
    from vnflight import reader_continuation
    provisioned_mcp_runtime.__wrapped__(monkeypatch, tmp_path)
    monkeypatch.setattr(lib, "_load_config_with_error", lambda *args: ({}, None))
    monkeypatch.setattr(reader_continuation, "attach_reader", lambda *args, **kw: None)
    monkeypatch.setattr(mcp.BridgeClient, "_request", lambda *args, **kw: (503, {}))
    ran = []

    def results(ctx, name):
        ran.append(name)
        if name == "stop":
            bound = ctx.client.credential.binding.game_launch_id
            return dict(ok=True, tool=name, **receipt,
                        **(dict(game_launch_id=bound) if "cleanup_unconfirmed" in receipt else {}))
        return dict(ok=True, tool=name)
    calls = [("set_format", dict(format="json")), ("wait", {}), ("stop", dict(game="2")),
             ("act", dict(target="1")), ("act", dict(target="1"))]
    replies = _scripted_server(monkeypatch, calls, results, cancelled=(1,), capabilities="play,lifecycle")
    refused = [reply.get("reason") for reply in replies].count("cancelled_state_refresh_required")
    assert ("act" in ran) is own and bool(refused) is not own


def test_a_close_delayed_past_its_reopen_does_not_apply(monkeypatch):
    bridge = Shutdown(monkeypatch, lambda bridge: False)
    admin = bridge.runtime.client("admin")
    send, late = admin._request, []

    def request(method, url, body):
        if body["operation"] == "close" and not late:
            late.append(lambda: send(method, url, body))
            return 0, dict(reason="request_timeout")
        return send(method, url, body)
    admin._request = request
    bridge.runtime.client = lambda role: admin
    with pytest.raises(CredentialError, match="nothing stopped"):
        bridge.stop()
    assert late[0]() == (200, dict(closed=False))
    assert bridge.admits()


@pytest.fixture
def silent_bridge():
    """A listener that accepts every request and never answers."""
    held, done = [], threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(.1)

        def accept():
            while not done.is_set():
                try:
                    held.append(listener.accept()[0])
                except TimeoutError:
                    continue
        worker = threading.Thread(target=accept, daemon=True)
        worker.start()
        try:
            yield "http://127.0.0.1:" + str(listener.getsockname()[1])
        finally:
            done.set()
            worker.join(2)
            for connection in held:
                connection.close()


def stoppable(record, slot, status, url=URL):
    document = dict(reservations={"one": record})
    return NS(binding=NS(bridge_url=url, bridge_launch_id="bridge"), path="unused", refresh=lambda: document,
              selected=lambda key: ("one", record), mutate=lambda change: change(document),
              client=lambda **kw: slot, reservation_status=status)


@pytest.mark.parametrize("answered", [1, 2])
def test_a_bridge_that_stopped_answering_still_holds_its_reservation(monkeypatch, silent_bridge, answered):
    authority, slot = ReservationAuthority("bridge", "local-admin"), [("x-slot-token", "fixture-slot")]
    record = dict(status="pending", game_id="fixture", slot_id=reserve(authority)[1]["slot_id"],
                  process=dict(pid=1234, created_at=100))
    reads, probes, probe = [], [], sr.probe_bridge

    def status(identity):
        reads.append(identity)
        return (503, dict(error="busy")) if len(reads) > 1 else (200, authority.status(slot, identity))

    def answer(url):
        probes.append(url)
        return dict(bridge_launch_id="bridge") if len(probes) <= answered else probe(url, timeout=.3)
    monkeypatch.setattr(sr, "probe_bridge", answer)
    monkeypatch.setattr(sr, "owned_process_state", lambda process: "dead")
    monkeypatch.setattr(sr, "terminate_owned_process", lambda process: True)
    runtime = stoppable(record, NS(free_slot=lambda number: (True, authority.end(slot, number))), status, silent_bridge)
    with pytest.raises(CredentialError):
        sr.stop_reservation(runtime, "one", retained_raises=True)
    assert record["status"] != "ended" and record.get("process") and not authority.is_empty()


@pytest.mark.parametrize("phase", ["offline", "quit", "online"])
@pytest.mark.parametrize("census", ["alive", "dead"])
def test_a_restarted_game_keeps_its_installation_claim(monkeypatch, tmp_path, phase, census):
    game = dict(pid=1234, created_at=100, executable=str(tmp_path / "fixture.exe"))
    record = dict(status="claimed", was_claimed=True, game_id="fixture", slot_id=1, process=game,
                  launch_resources=dict(claim=str(tmp_path / "claim")))
    state, removed = ["alive" if phase == "quit" else "dead"], []

    def leave(*args, **kw):
        state[0] = "dead"
        return NS(response=dict(ok=True))
    slot = NS(last_http_status=200, _send_command=leave, free_slot=lambda number: (True, {}),
              _request=lambda *args, **kw: (200, dict(cleanup=dict(pending=True, basis="installation"))))
    runtime = stoppable(record, slot, lambda identity: (200, dict(state="claimed", game_pid=1234)))
    claim = dict(owner=launch_execution._claim_owner(runtime, "one"), game=game, phase="registered",
                 census_scopes=[dict(roots=[str(tmp_path)], project=str(tmp_path))])
    monkeypatch.setattr(sr, "probe_bridge", lambda url: (
        None if phase == "offline" else dict(bridge_launch_id="bridge")))
    monkeypatch.setattr(sr, "owned_process_state", lambda process: state[0])
    monkeypatch.setattr(sr, "terminate_owned_process", lambda process: True)
    monkeypatch.setattr(launch_execution, "_registry_lock", nullcontext)
    monkeypatch.setattr(launch_execution, "_read_install_claim", lambda path: claim)
    monkeypatch.setattr(launch_execution, "_unlink_claim", removed.append)
    monkeypatch.setattr(launch_execution, "runtime_process_state", lambda *args, **kw: census)
    monkeypatch.setattr(launch_execution, "_EXITING_CHILD_WAIT_S", 0)
    if census == "dead":
        assert sr.stop_reservation(runtime, "one", retained_raises=True, warnings=[]) == 1
        assert removed and record["status"] == "ended"
        return
    with pytest.raises(sr.StopIncomplete):
        sr.stop_reservation(runtime, "one", retained_raises=True, warnings=[])
    assert not removed


def test_a_readable_claimant_outranks_the_boot_estimate(monkeypatch, tmp_path):
    claimed_at = time.time()
    runtime = handoff(tmp_path, claimed_by=os.getpid(), claimed_at=claimed_at)
    monkeypatch.setattr(process_ownership, "boot_started_at", lambda: claimed_at + 120)
    with pytest.raises(CredentialError, match="another running"):
        sr.check_install_handoff(runtime, tmp_path)
