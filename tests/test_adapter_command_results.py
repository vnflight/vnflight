"""A faulty adapter result must settle its command without repeating effects."""
import pytest
from types import SimpleNamespace
import time

from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge, shim
from test_shim_static import load_shim_functions
from vnflight.action_outcome import action_verdict


@pytest.mark.parametrize("returned", [
    None, True, ["wrong shape"],
    {"success": True},
    {"type": "travel_status", "success": True},
    {"command": "another_command", "nonce": "foreign", "success": True},
])
def test_adapter_result_is_owned_and_releases_the_real_bridge_fifo(bridge, returned):
    peer = CounterPeer(bridge)
    calls = []
    def handler(name, args):
        calls.append(name)
        return returned
    ns = peer.namespace
    ns["_vnf_add_command_handler"]("owned_result", handler)
    command = dict(name="owned_result", nonce="first", args={})
    assert peer.client._post("/command", command)[0] == 200
    assert peer.client._post("/command", dict(name="owned_noop", nonce="second"))[0] == 200
    assert peer.dispatch()
    receipt = ns["_vnf_command_result_cache"].get("first")
    assert receipt is not None, "A missing receipt repeats the adapter's side effects every lease"
    assert receipt["type"] == "command_result" and receipt["command"] == "owned_result"
    assert receipt["nonce"] == "first"
    if not isinstance(returned, dict):
        assert receipt["success"] is False and receipt["execution_pending"] is False
        assert receipt["reason"] == "adapter_no_result"
        assert action_verdict(receipt).kind == "unconfirmed"
        assert receipt["retry_safe"] is False
    else:
        assert receipt["success"] is True
    assert peer.dispatch() and peer.dispatches == ["first", "second"]
    assert not peer.state.pending_commands
    # Model a lost acknowledgement/redelivery of the original queued command.
    assert ns["_vnf_buffer_polled_command"](command, ns["_vnf_runtime"].command_poll_epoch)
    ns["_vnf_execute_pending_command"]()
    assert calls == ["owned_result"]
    assert ns["_vnf_command_result_cache"]["first"] == receipt


@pytest.mark.parametrize("kind", ["native", "back"])
def test_owned_native_queue_can_defer_without_being_mislabelled(bridge, kind):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    runtime = ns["_vnf_runtime"]
    runtime._vnf_native_action_queue = None
    ns.update(_vnf_native_pending=lambda: False, _vnf_time=time,
              renpy=SimpleNamespace(game=SimpleNamespace(context=lambda: "context"),
                  display=SimpleNamespace(focus=SimpleNamespace(focus_list=[]))))
    ns.update(load_shim_functions("_vnf_queue_native_command", "_vnf_queue_back_action", namespace=ns))
    calls = []
    action = object()
    def handler(name, args):
        calls.append(name)
        if kind == "back":
            return ns["_vnf_queue_back_action"](action, args)
        return ns["_vnf_queue_native_command"](name, args, action, kind="owned_test")
    name = "back" if kind == "back" else "owned_result"
    ns["_vnf_add_command_handler"](name, handler)
    assert peer.client._post("/command", dict(name=name, nonce="first"))[0] == 200
    assert peer.dispatch()
    assert runtime._vnf_native_action_queue is action, (calls, ns["_vnf_command_result_cache"])
    if kind == "back":
        assert "first" not in ns["_vnf_command_result_cache"]
        with peer.state._lock:
            peer.state._recent_command_nonces["first"]["reserved_at"] = 0
        assert peer.dispatch()
    else:
        assert ns["_vnf_command_result_cache"]["first"]["execution_pending"] is True
        assert ns["_vnf_buffer_polled_command"](dict(name=name, nonce="first"),
            runtime.command_poll_epoch)
        ns["_vnf_execute_pending_command"]()
    assert calls == [name] and runtime._vnf_native_action_queue is action
    assert ns["_vnf_command_result_cache"].get("first", {}).get("execution_pending") is not False
    receipt = dict(type="command_result", command=name, nonce="first", success=False)
    if kind == "back":
        receipt.update((key, runtime._vnf_back_pending[key])
                       for key in ("instance_id", "reset_generation"))
    code, body = shim(peer.client, "POST", "event", receipt)
    assert code == 200, body
    assert not peer.state.pending_commands


def test_another_native_owner_cannot_hide_a_missing_adapter_result(bridge):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    ns["_vnf_runtime"].native_command_pending = dict(name="advance", nonce="other")
    ns["_vnf_add_command_handler"]("owned_result", lambda name, args: None)
    assert peer.client._post("/command", dict(name="owned_result", nonce="first"))[0] == 200
    assert peer.dispatch()
    receipt = ns["_vnf_command_result_cache"]["first"]
    assert receipt["reason"] == "adapter_no_result" and receipt["nonce"] == "first"
    assert not peer.state.pending_commands


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("identity", [{}, {"nonce": None}, {"nonce": "first"}])
def test_handler_that_publishes_its_own_result_never_gets_a_second_receipt(bridge, sync, identity):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    published = []
    client = ns["_vnf_client"]
    transport = client.push_event_sync
    def record(event, **kwargs):
        published.append(dict(event))
        return transport(event)
    client.push_event = client.push_event_sync = record
    def handler(name, args):
        publish = client.push_event_sync if sync else client.push_event
        publish(dict(identity, type="command_result", command=name, success=True))
        return None
    ns["_vnf_add_command_handler"]("owned_result", handler)
    assert peer.client._post("/command", dict(name="owned_result", nonce="first"))[0] == 200
    assert peer.dispatch()
    finals = [event for event in published if event.get("execution_pending") is not True]
    assert len(finals) == 1 and finals[0]["success"] is True
    assert finals[0]["nonce"] == "first"
    assert not peer.state.pending_commands
