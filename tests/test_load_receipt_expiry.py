"""Expired outcomes release the load observer. Native transfers still own it."""
import sys
import time

import pytest

from scripted_game import install_virtual_host_clock
from test_load_readiness import _bridge_reader
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool


@pytest.fixture(autouse=True)
def virtual_time(monkeypatch):
    """A slow machine must not spend a load's budget before it is submitted."""
    monkeypatch.setattr(sys.modules[__name__], "time", install_virtual_host_clock(monkeypatch))


def load(client, **args):
    return handle_tool(HandlerContext(client), "load",
                       dict(args, _transport_deadline=time.monotonic() + .2))


@pytest.fixture
def admitted(tmp_path, monkeypatch):
    state = GameState(storage_dir=str(tmp_path))
    client = BridgeClient("http://127.0.0.1:1")
    _bridge_reader(monkeypatch, client, state)
    posts = []

    def post(path, body, **kwargs):
        assert path in ("/command", "/command-result")
        posts.append((path, body))
        ok, message, ack = state.submit_command_with_ack(body, observe_only=path == "/command-result")
        return (200, dict(ack, message=message)) if ok else (409, dict(ack, error=message))

    monkeypatch.setattr(client, "_post", post)
    first = load(client, slot="first")
    assert first["pending"]
    nonce = first["command_nonce"]
    assert state.consume_command()["nonce"] == nonce
    posts.clear()
    return state, client, nonce, posts


def forget(state, cause):
    if cause == "eviction":
        for i in range(state._MAX_COMMAND_RESULT_NONCES + 1):
            cmd = dict(name="saves", nonce=f"read-{i}")
            assert state.submit_command_with_ack(cmd)[0]
            assert state.consume_command()["nonce"] == cmd["nonce"]
            state.push_event(dict(type="command_result", command="saves",
                                  nonce=cmd["nonce"], success=True, saves=[]))
        for i in range(state._max_transcript + 1):
            state.push_event(dict(type="narration", text=f"Line {i}"))
    elif cause == "keep_history":
        state.push_event(dict(type="narration", text="Still here"))
        assert state.reset(source=dict(keep_history=True, _source_lane="story",
                                       _source_seq=1, _shim_instance="owned"))
        assert state.transcript_floor == 1
    else:
        assert state.reset()


@pytest.mark.parametrize("cause", ["reset", "keep_history", "eviction"])
def test_forgotten_receipt_retires_as_unknown_without_reposting(admitted, cause):
    state, client, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=False, slot="first", error="Save missing"))
    forget(state, cause)
    outcome = load(client, command_nonce=nonce)
    assert outcome["reason"] in {"command_result_unavailable", "command_retry_identity_unavailable"}, outcome
    assert outcome["action_outcome"] == "unconfirmed" and outcome["pending"] is False
    assert outcome["mutation_may_have_applied"] and not outcome["retry_safe"]
    assert client._pending_load is None
    assert posts == [("/command-result", dict(name="load", nonce=nonce))]
    assert not state.pending_commands
    second = load(client, slot="second")
    assert second["pending"] and second["command_nonce"] != nonce
    assert state.consume_command()["args"] == {"slot": "second"}


def test_native_success_awaiting_begin_outlives_generic_result_eviction(admitted):
    state, client, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=True, slot="1-first", restore_id="restore"))
    forget(state, "eviction")
    assert load(client, command_nonce=nonce)["pending"]
    assert load(client, slot="second")["reason"] == "load_in_progress"
    state.push_event(dict(type="game_resumed", reason="load", command_nonce=nonce, restore_id="restore"))
    state.push_event(dict(type="load_ready", command_nonce=nonce, restore_id="restore",
                          screen_content={}, game_state={}, pending_request=None))
    result = load(client, command_nonce=nonce)
    assert result["confirmed"] and result["slot"] == "1-first", result
    assert all(path == "/command-result" for path, _ in posts)


@pytest.mark.parametrize("cause", ["reset", "keep_history"])
def test_reset_releases_observer_of_success_before_begin(admitted, cause):
    state, client, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=True, slot="1-first", restore_id="restore"))
    assert load(client, command_nonce=nonce)["reason"] == "load_presentation_pending"
    forget(state, cause)
    result = load(client, command_nonce=nonce)
    assert result["reason"] == "command_result_unavailable" and not result["pending"], result
    assert result["action_outcome"] == "unconfirmed" and not result["retry_safe"]
    assert client._pending_load is None
    assert posts == [("/command-result", dict(name="load", nonce=nonce))]
    assert load(client, slot="second")["command_nonce"] != nonce
    assert state.consume_command()["args"] == {"slot": "second"}


@pytest.mark.parametrize("replay", [None, "matching", "other"])
def test_delayed_begin_after_reset_requires_current_application_proof(admitted, replay):
    state, client, nonce, posts = admitted
    receipt = dict(type="command_result", command="load", nonce=nonce,
                   success=True, slot="1-first", restore_id="restore")
    state.push_event(dict(receipt))
    assert load(client, command_nonce=nonce)["applied"]
    assert state.reset()
    if replay:
        state.push_event(dict(receipt, restore_id="restore" if replay == "matching" else "different"))
        assert not state._load_applied_receipts
    state.push_event(dict(type="game_resumed", reason="load", command_nonce=nonce, restore_id="restore"))
    state.push_event(dict(type="load_ready", command_nonce=nonce, restore_id="restore",
                          screen_content={}, game_state={}, pending_request=None))
    result = load(client, command_nonce=nonce)
    if replay == "matching":
        assert result["confirmed"] and result["slot"] == "1-first", result
    elif replay == "other":
        assert not state.restoration["applied"] and not result.get("confirmed"), result
    else:
        assert result["pending"] and not result["applied"] and not result["confirmed"], result
    if replay != "other":
        state.push_event(dict(receipt))
        assert load(client, command_nonce=nonce)["confirmed"]
    assert not posts


@pytest.mark.parametrize("handoff", [False, True])
def test_dispatched_load_survives_its_own_reset_before_final_receipt(admitted, handoff):
    state, client, nonce, posts = admitted
    if handoff:
        state.push_event(dict(type="command_result", command="load", nonce=nonce,
                              success=True, execution_pending=True, slot="first"))
    assert state.reset()
    ok, _, ack = state.observe_command_result(dict(name="load", nonce=nonce))
    assert ok and ack["pending"], ack
    assert load(client, command_nonce=nonce)["pending"]
    assert load(client, slot="second")["reason"] == "load_in_progress"
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=False, slot="first", error="Final native failure"))
    assert load(client, command_nonce=nonce)["error"] == "Final native failure"
    assert client._pending_load is None
    assert all(path == "/command-result" for path, _ in posts)


@pytest.mark.parametrize("status", [0, 503])
def test_receipt_transport_failure_keeps_load_pending(admitted, monkeypatch, status):
    state, client, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=False, slot="first", error="Save missing"))
    assert state.reset()

    def lost(path, body, **kwargs):
        assert path == "/command-result"
        posts.append((path, body))
        return status, {"error": "Read interrupted"}

    monkeypatch.setattr(client, "_post", lost)
    assert load(client, command_nonce=nonce)["reason"] == "load_confirmation_pending"
    assert client._pending_load["nonce"] == nonce and len(posts) == 1
    assert load(client, slot="second")["reason"] == "load_in_progress"


def test_reset_during_incremental_poll_retires_expired_proof(admitted, monkeypatch):
    state, client, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=True, slot="1-first", restore_id="restore"))
    get = client._get

    def reset_after_first_read(*args, **kwargs):
        reply = get(*args, **kwargs)
        if not state.reset_generation:
            assert state.reset()
        return reply

    monkeypatch.setattr(client, "_get", reset_after_first_read)
    result = load(client, command_nonce=nonce)
    assert result["reason"] == "command_result_unavailable" and not result["pending"], result
    assert result["action_outcome"] == "unconfirmed"
    assert client._pending_load is None
    assert posts == [("/command-result", dict(name="load", nonce=nonce))]


def test_new_observer_retires_lost_native_transfer_after_eviction_then_reset(admitted, monkeypatch):
    state, original, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=True, slot="1-first", restore_id="restore"))
    forget(state, "eviction")
    observer = BridgeClient("http://127.0.0.1:1")
    _bridge_reader(monkeypatch, observer, state)
    monkeypatch.setattr(observer, "_post", original._post)
    assert load(observer, command_nonce=nonce)["pending"]
    assert state.reset()
    result = load(observer, command_nonce=nonce)
    assert result["action_outcome"] == "unconfirmed" and not result["pending"], result
    assert observer._pending_load is None
    assert all(path == "/command-result" for path, _ in posts)
    assert load(observer, slot="second")["command_nonce"] != nonce
    assert state.consume_command()["args"] == {"slot": "second"}


def test_observing_an_unknown_load_names_the_missing_record(admitted):
    state, client, nonce, posts = admitted
    state.push_event(dict(type="command_result", command="load", nonce=nonce,
                          success=False, slot="first", error="Save missing"))
    load(client, command_nonce=nonce)
    posts.clear()
    outcome = load(client, command_nonce="never-issued")
    assert "no retained command" in outcome["error"].lower(), outcome
    assert outcome["outcome_unconfirmed"] and not outcome["retry_safe"]
    assert posts == [("/command-result", dict(name="load", nonce="never-issued"))]
