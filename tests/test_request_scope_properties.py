"""Native request endings, including control-flow exits and wire reissues."""
import time
import ast
from types import SimpleNamespace as NS

from hypothesis import given, settings, strategies as st

from test_shim_static import exec_shim_nodes, parse_shim_python, function_node
from vnflight.bridge import GameState


class Jump(BaseException):
    pass


def test_native_wrappers_own_request_scope():
    tree = parse_shim_python()
    # Every synchronous publication is owned until its native call unwinds.
    # Resync/visibility/parent-resume reissue the owner's existing scope;
    # screen input has an asynchronous field-removal lifetime instead.
    owners = []
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                call = item.context_expr
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_VNFRequestScope":
                    owners.append(call.args[0].value)
    assert sorted(owners) == ["choice_request", "input_request"]
    for name, owner in (("_wrapper_inner", "request_scope"),
                        ("_vnf_input_after_draw", "scope")):
        node = function_node(tree, name)
        calls = [call for call in ast.walk(node) if isinstance(call, ast.Call)]
        assert any(isinstance(call.func, ast.Attribute) and call.func.attr == "publish"
                   and isinstance(call.func.value, ast.Name) and call.func.value.id == owner for call in calls)
        assert not any(isinstance(call.func, ast.Name) and call.func.id == "_vnf_publish_request" for call in calls)


@settings(max_examples=80, deadline=None)
@given(reissues=st.integers(0, 5), jump=st.booleans(), successor=st.booleans(),
       kind=st.sampled_from(["choice_request", "input_request"]))
def test_scope_ends_logical_request_once(reissues, jump, successor, kind):
    bridge = GameState()
    endings = []
    serial = [0]

    def publish(kind, **kwargs):
        serial[0] += 1
        request_id = "wire-%d" % serial[0]
        bridge.set_pending_request(dict(type=kind, id=request_id,
            logical_request_id=kwargs.get("logical_request_id") or request_id, **{
                k: v for k, v in kwargs.items() if k != "logical_request_id"}))
        return request_id

    def end(event):
        endings.append(event)
        bridge.push_event(event)

    ns = exec_shim_nodes([], dict(_vnf_time=time,
        _vnf_client=NS(push_request=publish, push_event_sync=end, cancel_request_retry=lambda rid: None)))
    scope = ns["_VNFRequestScope"](kind)
    resolved = "choice_resolved" if kind == "choice_request" else "input_resolved"
    try:
        with scope:
            original = scope.publish(choices=["North", "South"])
            for _ in range(reissues):
                scope.publish(choices=["North", "South"], logical_request_id=original)
            if successor:
                publish("choice_request", choices=["Unrelated menu"])
            if jump:
                raise Jump()
            scope.finish(dict(type=resolved, value="North", resolved_by="user", success=True))
            scope.finish(dict(type=resolved, value="North", resolved_by="user", success=True))
    except Jump:
        assert jump
    assert len(endings) == 1
    assert endings[0]["type"] == ("choice_withdrawn" if jump and kind == "choice_request" else resolved)
    assert endings[0]["success"] is not jump
    assert endings[0]["logical_request_id"] == original
    pending = bridge.get_state()["pending_request"]
    assert bool(pending) == successor
    if successor:
        assert pending["choices"] == ["Unrelated menu"]


@given(reissues=st.integers(1, 6), withdrawn=st.booleans())
def test_original_wire_ending_retires_only_its_logical_reissues(reissues, withdrawn):
    state = GameState()
    state.set_pending_request(dict(type="choice_request", id="original", choices=["A"]))
    for i in range(reissues):
        state.set_pending_request(dict(type="choice_request", id="wire-%d" % i,
            logical_request_id="original", choices=["A"]))
    event = dict(type="choice_withdrawn" if withdrawn else "choice_resolved", request_id="original")
    state.push_event(event)
    assert state.get_state()["pending_request"] is None
    state.set_pending_request(dict(type="choice_request", id="next", choices=["A"]))
    state.push_event(event)
    assert state.get_state()["pending_request"]["id"] == "next"


def test_withdrawn_request_is_not_reported_as_successfully_resolved():
    state = GameState()
    state.set_pending_request(dict(type="choice_request", id="withdrawn", choices=["A"]))
    decision = state.get_state()["decision"]
    state.push_event(dict(type="choice_withdrawn", request_id="withdrawn"))
    ok, message, outcome = state.submit_command_with_ack({
        "name": "act", "nonce": "late-withdrawn", "reset_generation": state.reset_generation,
        "args": {"index": 1, "decision": decision}})
    assert not ok and outcome["reason"] == "timeline_superseded"
    assert state.consume_command() is None
    assert state.requests_by_id["withdrawn"]["resolution"]["type"] == "choice_withdrawn"
