"""A local observation fault cannot lose an admitted command's retry identity."""
import time

import pytest

from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge
from vnflight.handlers import HandlerContext, handle_tool


@pytest.mark.parametrize("stage", ["post_reply", "receipt_wait"])
@pytest.mark.parametrize("entrypoint", ["client", "handler"])
def test_post_submission_exception_retains_nonce_and_never_repeats_effects(bridge, monkeypatch, stage, entrypoint):
    peer = CounterPeer(bridge)
    original_post = peer.client._post
    original_wait = peer.client._wait_command_result
    def post(path, data, **kwargs):
        result = original_post(path, data, **kwargs)
        if path == "/command":
            assert result[0] == 200
            raise RuntimeError("fault after bridge admission")
        return result
    def wait(*args, **kwargs):
        raise RuntimeError("fault during command observation")
    monkeypatch.setattr(peer.client, "_post" if stage == "post_reply" else "_wait_command_result",
                        post if stage == "post_reply" else wait)
    if entrypoint == "handler":
        result = handle_tool(HandlerContext(client=peer.client), "command",
            dict(name="owned_counter", args={"amount": 1}))
        assert result["action_outcome"] == "unconfirmed"
    else:
        result = peer.client.command("owned_counter", amount=1)
    assert result["outcome_unconfirmed"] and result["mutation_may_have_applied"]
    assert result["retry_safe"] is False and "command_nonce" in result["error"]
    nonce = result["command_nonce"]
    assert nonce and nonce in peer.client._command_receipt_watches
    assert peer.dispatch() and peer.effects == [1]
    assert peer.dispatches == [nonce]
    monkeypatch.setattr(peer.client, "_post", original_post)
    monkeypatch.setattr(peer.client, "_wait_command_result", original_wait)
    recovered = peer.client.command("owned_counter", _nonce=nonce,
                                    _deadline=time.monotonic() + 2)
    assert recovered["success"] and recovered["nonce"] == nonce
    assert not peer.dispatch() and peer.effects == [1]


def test_a_failed_continuation_write_does_not_claim_submission(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    def fail():
        raise OSError("owned checkpoint write failure")
    monkeypatch.setattr(peer.client, "_continuation_writer", fail, raising=False)
    with pytest.raises(OSError, match="checkpoint"):
        peer.client.command("owned_counter", amount=1)
    assert not peer.dispatch() and not peer.effects


def test_failed_observation_of_an_older_nonce_keeps_its_uncertainty(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    original_post = peer.client._post
    def fail(path, data, **kwargs):
        if path == "/command-result":
            raise RuntimeError("owned observation fault")
        return original_post(path, data, **kwargs)
    monkeypatch.setattr(peer.client, "_post", fail)
    result = peer.client.command("owned_counter", _nonce="original-counter")
    assert result["command_nonce"] == "original-counter" and result["outcome_unconfirmed"]
    assert not peer.dispatch() and peer.effects == [1]


@pytest.mark.parametrize("matching", [True, False])
def test_postprocessing_fault_retains_only_the_matching_terminal_receipt(bridge, monkeypatch, matching):
    peer = CounterPeer(bridge)
    original_send = peer.client._send_command
    receipt = dict(type="command_result", command="owned_counter", success=True,
                   nonce="requested" if matching else "unrelated")
    monkeypatch.setattr(peer.client, "_post", lambda *a, **kw: (200, dict(command_result=receipt)))
    def send(*args, **kwargs):
        original_send(*args, **kwargs)
        raise RuntimeError("local reply processing failed")
    monkeypatch.setattr(peer.client, "_send_command", send)
    result = peer.client.command("owned_counter", _fresh_nonce="requested", amount=1)
    if matching:
        assert result["success"] and result["nonce"] == "requested"
        assert "retained" in result["warning"]
    else:
        assert result["outcome_unconfirmed"] and result["command_nonce"] == "requested"


def test_postprocessing_fault_cannot_erase_a_definite_refusal(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    original_send = peer.client._send_command
    monkeypatch.setattr(peer.client, "_post", lambda *a, **kw: (409, dict(
        accepted=False, mutation_may_have_applied=False, reason="owned_refusal")))
    def send(*args, **kwargs):
        original_send(*args, **kwargs)
        raise RuntimeError("local refusal processing failed")
    monkeypatch.setattr(peer.client, "_send_command", send)
    result = peer.client.command("owned_counter", amount=1)
    assert result["reason"] == "owned_refusal"
    assert result["accepted"] is result["mutation_may_have_applied"] is False
    assert not result.get("outcome_unconfirmed") and result["command_nonce"]


def test_generic_command_scope_does_not_replace_an_outer_act_scope(bridge, monkeypatch):
    from vnflight.action_outcome import ACTION_SUBMISSION, ActionSubmission
    peer = CounterPeer(bridge)
    outer = ActionSubmission(command=dict(name="act", nonce="outer-act"))
    def command(*args, **kwargs):
        assert ACTION_SUBMISSION.get() is not outer
        return dict(success=True)
    monkeypatch.setattr(peer.client, "_command", command)
    token = ACTION_SUBMISSION.set(outer)
    try:
        assert peer.client.command("owned_counter")["success"]
        assert ACTION_SUBMISSION.get() is outer
        assert outer.command == dict(name="act", nonce="outer-act")
    finally:
        ACTION_SUBMISSION.reset(token)
