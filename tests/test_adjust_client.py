"""Adjust uses displayed control authority and the ordinary durable action lane."""
import copy

import pytest

from vnflight import cli, handlers, mcp
from vnflight.client import BridgeClient, interaction_fingerprint
from vnflight.handlers import HandlerContext, handle_tool
from test_handlers import MockClient, _state_with_decision
from test_adjust_projection import snapshot, slider
from test_mcp_capabilities import provisioned_mcp_runtime


@pytest.mark.parametrize("value", [None, True, False, "60", float("nan"), float("inf"), -float("inf"), 10 ** 400])
def test_bad_values_refuse_before_any_client_io(value):
    client = MockClient()
    answer = handle_tool(HandlerContext(client=client), "adjust", {"target": "1", "value": value})
    assert answer["reason"] == "invalid_adjustment_value"
    assert not answer["execution_applied"]
    assert not client.calls


def handler_context():
    class AdjustClient(MockClient):
        def act_transaction(self, target, **kwargs):
            self.adjust_submission = dict(target=target, **kwargs)
            kwargs.pop("operation", None)
            kwargs.pop("value", None)
            return super().act_transaction(target, **kwargs)
    client = AdjustClient()
    client._state = snapshot()
    client._state["game_state"]["interactions"][0]["binding_revision"] = "binding-power-1"
    client._act_result = dict(ok=True, success=True, resolved_as="button",
                             interaction_type="adjust", operation="adjust", execution_applied=True,
                             requested_value=60, applied_value=60, observed_value=55,
                             readback_status="observed", units="adjustment_position")
    return HandlerContext(client=client)


@pytest.mark.parametrize("target", ["3", "Power", "bar:power"])
def test_public_adjust_resolves_number_label_id_and_binding(target):
    ctx = handler_context()
    state = handle_tool(ctx, "state", {"format": "json"})
    assert state["controls"][-1]["number"] == 3
    result = handle_tool(ctx, "adjust", {"target": target, "value": 60, "wait": False})
    assert not result.get("error"), result
    submission = ctx.client.adjust_submission
    assert submission["operation"] == "adjust"
    assert submission["value"] == 60
    assert submission["target"] == "bar:power"
    assert submission["expected_interaction"]["binding_revision"] == "binding-power-1"
    assert submission["expected_decision"]


@pytest.mark.parametrize("tool,target", [("act", "3"), ("act", "Power"), ("adjust", "1"), ("adjust", "Continue")])
def test_public_operation_mismatch_never_submits(tool, target):
    ctx = handler_context()
    handle_tool(ctx, "state", {"format": "json"})
    result = handle_tool(ctx, tool, {"target": target, "value": 60, "wait": False})
    assert result["reason"] == "unsupported_operation"
    assert not hasattr(ctx.client, "adjust_submission")


def test_stale_numbered_bar_refuses_without_submission():
    ctx = handler_context()
    handle_tool(ctx, "state", {"format": "json"})
    ctx.client._state["game_state"]["interactions"][0]["binding_revision"] = "replacement"
    result = handle_tool(ctx, "adjust", {"target": "3", "value": 60, "wait": False})
    assert result["reason"] == "stale_numbered_surface"
    assert not hasattr(ctx.client, "adjust_submission")


def client_wire(monkeypatch, failure=False):
    client = BridgeClient()
    state = _state_with_decision(dict(snapshot(), instance_id="game", reset_generation=1))
    client._observe_instance(state)
    posts = []
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, copy.deepcopy(state)))
    def post(path, body, **kwargs):
        assert path == "/command"
        posts.append(copy.deepcopy(body))
        if failure:
            return 0, None
        return 200, dict(ok=True, action_nonce=body["nonce"], action_id=1, transaction_state="accepted")
    monkeypatch.setattr(client, "_post", post)
    return client, state, posts


def test_wire_keeps_act_transaction_and_selected_evidence(monkeypatch):
    client, state, posts = client_wire(monkeypatch)
    row = state["game_state"]["interactions"][0]
    result = client.act_transaction("bar:power", operation="adjust", value=60,
                                    action_nonce="adjust-once", expected_decision=state["decision"],
                                    expected_interaction=interaction_fingerprint(row))
    assert result["transaction_state"] == "accepted"
    body = posts[0]
    assert body["name"] == "act"
    assert body["args"]["operation"] == "adjust"
    assert body["args"]["id"] == "bar:power"
    assert body["args"]["value"] == 60
    assert body["args"]["expected_interaction"] == interaction_fingerprint(row)


def test_uncertain_adjust_retry_reuses_exact_payload_and_rejects_value_change(monkeypatch):
    client, state, posts = client_wire(monkeypatch, failure=True)
    result = client.act_transaction("bar:power", operation="adjust", value=60, action_nonce="same")
    assert result["transaction_state"] == "acceptance_unknown"
    client.act_transaction("bar:power", operation="adjust", value=60, action_nonce="same")
    assert len(posts) == 4 and all(body == posts[0] for body in posts)
    for changes in (dict(value=70), dict(operation="act"), dict(target="different")):
        args = dict(target="bar:power", operation="adjust", value=60, action_nonce="same")
        args.update(changes)
        assert client.act_transaction(**args)["reason"] == "nonce_payload_mismatch"
    assert len(posts) == 4


def test_numeric_adjust_retry_keeps_original_identity_after_transport_loss(monkeypatch):
    client, state, posts = client_wire(monkeypatch, failure=True)
    state["game_state"]["interactions"][0]["index"] = 3
    first = client.act_transaction(3, operation="adjust", value=60, action_nonce="numeric-once")
    assert first["transaction_state"] == "acceptance_unknown"
    assert posts[0]["args"]["id"] == "bar:power"
    assert posts[0]["args"]["index"] == 3
    original = copy.deepcopy(posts[0])
    # Reconnect serialization must keep the original selector and identity.
    import json
    client._uncertain_act_commands = json.loads(json.dumps(client._uncertain_act_commands))
    state["game_state"]["interactions"][0]["id"] = "replacement"
    def no_new_resolution(*args, **kwargs):
        raise AssertionError("A retry must not reinterpret the old number")
    monkeypatch.setattr(client, "_get", no_new_resolution)
    retry = client.act_transaction(3, operation="adjust", value=60, action_nonce="numeric-once")
    assert retry["transaction_state"] == "acceptance_unknown"
    assert len(posts) == 4 and all(body == original for body in posts)
    for changes in (dict(value=70), dict(target=4), dict(operation="act")):
        args = dict(target=3, operation="adjust", value=60, action_nonce="numeric-once")
        args.update(changes)
        assert client.act_transaction(**args)["reason"] == "nonce_payload_mismatch"
    assert len(posts) == 4


def test_cli_and_mcp_expose_matching_adjust_contract():
    args = cli.build_parser().parse_args(["adjust", "3", "60", "--no-wait", "--action-nonce", "once"])
    assert args.target == "3" and args.value == 60 and args.wait is False and args.action_nonce == "once"
    tool = next(tool for tool in mcp._TOOLS if tool["name"] == "adjust")
    assert tool["parameters"]["required"] == ["target", "value"]
    assert tool["parameters"]["properties"]["value"]["type"] == "number"
    assert "adjust" in mcp._TRANSPORT_BOUNDED_TOOLS
    assert "adjust" in mcp._TOOLS_NEEDING_A_GAME


def test_cli_act_takes_the_retry_nonce_like_mcp():
    """The busy refusal asks for the same nonce."""
    args = cli.build_parser().parse_args(["act", "2", "--action-nonce", "once"])
    assert args.target == "2" and args.action_nonce == "once"
    tool = next(tool for tool in mcp._TOOLS if tool["name"] == "act")
    assert "action_nonce" in tool["parameters"]["properties"]


@pytest.mark.parametrize('target', ['c1', 'Left', 1])
@pytest.mark.parametrize('label', ['Left', 'c2'])
def test_plain_act_retry_never_borrows_a_nonce_for_another_target(monkeypatch, target, label):
    import json
    client, state, posts = client_wire(monkeypatch, failure=True)
    state['game_state']['interactions'] = [dict(id='c1', index=1, type='choice',
        source='choice', display_label=label, operations=['act']),
        dict(id='c2', index=2, type='choice', source='choice', display_label='Right', operations=['act'])]
    assert client.act_transaction(target, action_nonce='frozen')['transaction_state'] == 'acceptance_unknown'
    frozen = copy.deepcopy(posts[0])
    client._uncertain_act_commands = json.loads(json.dumps(client._uncertain_act_commands))
    state['game_state']['interactions'][0].update(id='new', display_label='Different')
    monkeypatch.setattr(client, '_get', lambda *a, **k: pytest.fail('A replay re-resolved its target'))
    for wrong in ('c2', 'Right', 2):
        assert client.act_transaction(wrong, action_nonce='frozen')['reason'] == 'nonce_payload_mismatch'
    assert len(posts) == 2
    assert 'frozen' in client._uncertain_act_commands
    assert client.act_transaction(target, action_nonce='frozen')['transaction_state'] == 'acceptance_unknown'
    assert len(posts) == 4 and all(body == frozen for body in posts)


def test_adjust_receipt_text_does_not_conflate_request_and_readback():
    result = dict(operation="adjust", requested_value=60, applied_value=60, observed_value=55,
                  readback_status="observed", execution_applied=True)
    text = handlers.render_tool_result_text(result)
    assert "requested 60; applied 60; observed position 55" in text
    text = handlers.render_tool_result_text(dict(operation="adjust", requested_value=60, transaction_state="accepted"))
    assert "execution is not yet confirmed" in text


def test_mcp_adjust_dispatch_carries_deadlines_and_finite_value(monkeypatch):
    from test_mcp_capabilities import _capture_tool_arguments
    arguments = _capture_tool_arguments(monkeypatch, mcp, "adjust", {"target": "3", "value": 60})
    assert arguments["target"] == "3" and arguments["value"] == 60
    assert arguments["_result_deadline"] == arguments["_transport_deadline"]
    assert arguments["_mcp_call_id"]
