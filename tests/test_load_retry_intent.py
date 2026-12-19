"""A load retry must prove the original selector, even after slot resolution."""
import time

import pytest

from test_command_eviction_http import CounterPeer
from test_command_recovery_contract_http import fresh
from test_input_retirement_http import bridge, shim  # noqa: F401
from test_shared_save_ownership import TAG, load_with
from vnflight.handlers import HandlerContext, handle_tool


NAMED = dict(slot="named-camp", name_derived=True, display_name="camp")
LITERAL = dict(slot="named-camp")
PHYSICAL = "1-vnf" + TAG + "_named_camp"


def load(client, *, budget=.4, **params):
    return handle_tool(HandlerContext(client), "load",
                       dict(params, _transport_deadline=time.monotonic() + budget))


def resolve(args):
    files = {PHYSICAL: dict(_save_name="camp", _vnf_owner=TAG),
             "named-camp": dict(_save_name="older", _vnf_owner=TAG)}
    calls, events = load_with(list(files), files, **args)
    assert len(calls) == 1, events
    return calls[0][1]


def restore(peer, nonce, slot, *, receipt_first=False):
    begin = dict(type="game_resumed", reason="load", restore_id="restore", command_nonce=nonce)
    applied = dict(type="command_result", command="load", nonce=nonce, success=True,
                   slot=slot, restore_id="restore", presentation_ready=False)
    for event in ([applied, begin] if receipt_first else [begin, applied]):
        assert shim(peer.client, "POST", "event", event)[0] == 200
    assert shim(peer.client, "POST", "event", dict(
        type="load_ready", restore_id="restore", command_nonce=nonce,
        screen_content=dict(screens=[], texts=["Camp"], main_menu=False, buttons=[]),
        game_state={}, pending_request=None))[0] == 200


@pytest.mark.parametrize("explicit", [False, True])
def test_changed_selector_cannot_redeliver_a_lost_named_load(bridge, monkeypatch, explicit):
    peer = CounterPeer(bridge)
    observer = fresh(peer)
    post, submissions = observer._post, []

    def drop_first(path, body, **kwargs):
        assert path == "/command"
        submissions.append(body)
        if len(submissions) == 1:
            return 0, {"error": "Lost before admission"}
        response = post(path, body, **kwargs)
        delivered = shim(peer.client, "GET", "command")[1]["command"]
        restore(peer, delivered["nonce"], resolve(delivered["args"]))
        return response

    monkeypatch.setattr(observer, "_post", drop_first)
    first = load(observer, name="camp")
    assert first["acceptance_unknown"] and not peer.state.pending_commands
    nonce = first["command_nonce"]
    assert resolve(LITERAL) == "named-camp"
    changed = load(observer, **LITERAL, **({"command_nonce": nonce} if explicit else {}))
    assert len(submissions) == 1 and changed["reason"] == "load_in_progress", changed
    # This POST also builds the shim fixture, resolves the selector and
    # publishes three restore events before the client can poll again.
    recovered = load(observer, name="camp", command_nonce=nonce, budget=5)
    assert recovered["confirmed"] and recovered["slot"] == PHYSICAL, recovered
    assert submissions == [submissions[0]] * 2 and not peer.state.pending_commands


def test_withdrawing_shared_permission_cannot_redeliver_a_lost_load(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    observer = fresh(peer)
    posts = []

    def lost(path, body, **kwargs):
        assert path == "/command"
        posts.append(body)
        return 0, {"error": "Lost before admission"}

    monkeypatch.setattr(observer, "_post", lost)
    first = load(observer, name="camp", other=True)
    assert first["acceptance_unknown"]
    nonce = first["command_nonce"]
    refused = load(observer, command_nonce=nonce, other=False)
    assert len(posts) == 1 and refused["reason"] == "load_in_progress", refused
    assert load(observer, command_nonce=nonce)["pending"]
    assert posts == [posts[0]] * 2 and posts[0]["args"]["other"] is True


@pytest.mark.parametrize("other", [False, True])
def test_default_false_on_a_nonce_read_still_observes_an_admitted_load(bridge, other):
    peer = CounterPeer(bridge)
    first = load(peer.client, name="camp", other=other)
    nonce = first["command_nonce"]
    delivered = shim(peer.client, "GET", "command")[1]["command"]
    restore(peer, nonce, resolve(delivered["args"]))
    for observer in (peer.client, fresh(peer)):
        result = load(observer, command_nonce=nonce, other=False)
        assert result["confirmed"] and result["slot"] == PHYSICAL, result
    assert not peer.state.pending_commands


@pytest.mark.parametrize("receipt_first", [False, True])
@pytest.mark.parametrize("superseded", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_stateless_retry_checks_intent_and_reports_resolved_file(
        bridge, named, receipt_first, superseded):
    peer = CounterPeer(bridge)
    client = peer.client
    original, changed = (dict(name="camp"), LITERAL) if named else (LITERAL, dict(name="camp"))
    nonce = load(client, other=True, **original)["command_nonce"]
    delivered = shim(client, "GET", "command")[1]["command"]
    slot = resolve(delivered["args"])
    assert slot == (PHYSICAL if named else "named-camp")
    restore(peer, nonce, slot, receipt_first=receipt_first)
    if superseded:
        assert client.reset_bridge()
    for wrong in (dict(changed, other=True), original, dict(slot=PHYSICAL, other=True)):
        refused = load(fresh(peer), command_nonce=nonce, **wrong)
        assert refused["reason"] == "load_retry_payload_mismatch", refused
    for args in (dict(original, other=True), {}):
        answer = load(fresh(peer), command_nonce=nonce, **args)
        assert answer["success"] and answer["slot"] == slot, answer
    assert not peer.state.pending_commands


def test_bridge_replay_and_queued_observation_bind_selector_kind(bridge):
    peer = CounterPeer(bridge)
    client = peer.client
    state = client.state()
    command = dict(name="load", nonce="camp", args=NAMED, instance_id=state["instance_id"],
                   reset_generation=state["reset_generation"])
    assert client._post("/command", command)[0] == 200
    for route in ("/command", "/command-result"):
        assert client._post(route, command)[0] == 200
        for args in (LITERAL, dict(NAMED, other=True), dict(NAMED, display_name="other")):
            code, result = client._post(route, dict(command, args=args))
            assert code == (400 if route == "/command" else 409), result
            assert result["reason"].endswith("retry_payload_mismatch"), result
    observer = fresh(peer)
    assert load(observer, command_nonce="camp")["pending"]
    assert load(observer, command_nonce="camp", **LITERAL)["reason"] == "load_in_progress"
    assert shim(client, "GET", "command")[1]["command"] == command
