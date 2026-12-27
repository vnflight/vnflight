"""A batch close reports only confirmed steps and retains its stopping receipt."""
from vnflight import navigation_handlers
import copy
import json
import time
from argparse import Namespace
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from vnflight import cli, handlers, mcp
from vnflight.client import BridgeClient, _CommandSubmission
from test_handlers import MockClient
from test_shim_static import load_shim_functions


def unconfirmed_from_client(post_accepted):
    client = BridgeClient()
    client._get = lambda *args, **kwargs: (200, {"event_counter": 0})
    client._send_command = lambda *args, **kwargs: _CommandSubmission(
        post_accepted, "scripted transport boundary", not post_accepted)
    client._wait_command_result = lambda *args, **kwargs: None
    return client.command("back", _nonce="unconfirmed-close", overlays_only=True)


def run_sequence(results, params=None, client=None):
    client = client or MockClient()
    queue = list(results)
    calls = []

    def command(name, **args):
        calls.append((name, args))
        assert queue, "back_all submitted past its stopping result"
        return queue.pop(0)

    client.command = command
    with patch.object(navigation_handlers, "_BACK_ALL_SETTLE_S", 0):
        result = handlers.handle_tool(
            handlers.HandlerContext(client, output_format="json"), "back_all", params or {})
    return result, calls


@pytest.mark.parametrize("post_accepted", [False, True])
def test_actual_client_uncertainty_survives_public_mcp_and_cli(post_accepted, capsys):
    receipt = unconfirmed_from_client(post_accepted)
    original = copy.deepcopy(receipt)
    result, calls = run_sequence([{"success": True}, receipt])
    assert len(calls) == 2
    assert result["closed"] == 1
    assert result["stopped_by"] == "outcome_unconfirmed"
    assert result["stopped_command"] == original
    assert receipt == original
    mcp_result = json.loads(mcp._mcp_result_text("back_all", {"format": "debug"}, result, "json"))
    assert cli._emit_cli_result(Namespace(json=True, debug_json=True, quiet=False), result) == 3
    cli_result = json.loads(capsys.readouterr().out)
    for public in (mcp_result, cli_result):
        for key in ("confirmed", "acceptance_unknown", "mutation_may_have_applied",
                    "retry_safe", "command_nonce", "transaction_state", "reason"):
            assert public[key] == original[key]
        assert public["success"] is False
        assert public["closed"] == 1
        assert "retry with command_nonce" not in public["error"]
    text = handlers.render_tool_result_text(result)
    assert "unconfirmed-close" in text
    assert "not included in this count" in text
    assert "rerunning back_all would submit new close commands" in text
    assert "Stopped by a refusal" not in text
    assert "retry with command_nonce" not in result["error"]
    assert "retry with command_nonce" not in text
    # Default MCP text carries the same recovery facts as the CLI text.
    default_mcp = mcp._mcp_result_text("back_all", {}, result, "text")
    assert "unconfirmed-close" in default_mcp
    assert "rerunning back_all would submit new close commands" in default_mcp
    assert "retry with command_nonce" not in default_mcp


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("post_accepted", [False, True])
def test_actual_back_all_cli_preserves_unknown_outcome(json_mode, post_accepted, capsys):
    receipt = unconfirmed_from_client(post_accepted)
    client = MockClient()
    calls = []

    def command(name, **args):
        calls.append((name, args))
        return receipt

    client.command = command
    with patch.object(cli, "_make_session", return_value=client), \
         patch.object(cli, "_save_session"), \
         patch.object(navigation_handlers, "_BACK_ALL_SETTLE_S", 0):
        code = cli.cmd_back_all(Namespace(json=json_mode, quiet=False, wait=False), None)
    output = capsys.readouterr().out
    assert code == 3 and len(calls) == 1
    if json_mode:
        public = json.loads(output)
        assert public["action_outcome"] == "unconfirmed"
        assert public["command_nonce"] == "unconfirmed-close"
        assert public["acceptance_unknown"] is True
        assert public["retry_safe"] is False
        assert public["stopped_by"] == "outcome_unconfirmed"
        assert "retry with command_nonce" not in public["error"]
    else:
        assert "unconfirmed-close" in output
        assert "rerunning back_all would submit new close commands" in output
        assert "retry with command_nonce" not in output


@settings(max_examples=60, deadline=None)
@given(closed=st.integers(min_value=0, max_value=6),
       flag=st.sampled_from(["acceptance_unknown", "outcome_unknown", "outcome_unconfirmed",
                             "mutation_may_have_applied", "execution_pending"]),
       optimistic_ack=st.booleans())
def test_close_sequences_stop_at_first_unconfirmed_step(closed, flag, optimistic_ack):
    receipt = {"success": optimistic_ack, flag: True, "command_nonce": "last-close"}
    result, calls = run_sequence([{"success": True} for _ in range(closed)] + [receipt])
    assert len(calls) == closed + 1
    assert result["closed"] == closed
    assert result["stopped_by"] == "outcome_unconfirmed"
    assert result[flag] is True
    assert result["command_nonce"] == "last-close"
    assert result["success"] is False
    assert all(name == "back" and args.get("overlays_only") is True for name, args in calls)


@pytest.mark.parametrize("earlier", ["_transport_deadline", "_result_deadline"])
def test_earliest_deadline_bounds_every_step_and_followup_read(earlier):
    client = MockClient()
    seen = []
    read_state = client.state
    client.state = lambda **kwargs: (seen.append(kwargs["timeout"]), read_state(**kwargs))[1]
    deadlines = {"_result_deadline": time.monotonic() + 120, "_transport_deadline": time.monotonic() + 120}
    deadlines[earlier] = time.monotonic() + 1.0
    result, calls = run_sequence([
        {"success": False, "nothing_to_close": True},
    ], deadlines, client)
    assert calls[0][1]["_deadline"] == deadlines[earlier]
    assert seen and 0 < seen[0] <= 1.0
    assert result["stopped_by"] == "nothing_to_close"


def test_uncertainty_is_not_erased_when_deadline_expires_or_state_fails():
    for state_fails in (False, True):
        receipt = unconfirmed_from_client(False)
        client = MockClient()
        now = time.monotonic()
        clock = [now]
        calls = []

        def command(name, **kwargs):
            calls.append(name)
            if not state_fails:
                clock[0] = now + 2
            return receipt

        client.command = command
        with patch.object(handlers.time, "monotonic", lambda: clock[0]), \
             patch.object(navigation_handlers, "handle_state", return_value={"error": "read unavailable"}) as read:
            out = handlers.handle_back_all(handlers.HandlerContext(client), {"_result_deadline": now + 1})
        assert len(calls) == 1
        assert read.call_count == int(state_fails)
        assert out["command_nonce"] == receipt["command_nonce"]
        assert out["acceptance_unknown"] is True
        assert out["stopped_by"] == "outcome_unconfirmed"
        assert out["closed"] == 0
        assert out["success"] is False


def test_definite_refusal_retains_reason_without_reclassifying_safe_boundary():
    receipt = {"success": False, "reason": "debug_required", "error": "Debug required",
               "confirmed": True, "retry_safe": False, "nonce": "refused-close"}
    result, calls = run_sequence([{"success": True}, receipt])
    assert len(calls) == 2
    assert result["closed"] == 1
    # A step that failed after a close is partial progress; the
    # step's reason stays in its retained receipt.
    assert result["stopped_by"] == "failure" and result["partial"] is True
    assert result["stopped_command"] == receipt
    assert "outcome_unconfirmed" not in result


@pytest.mark.parametrize("reason,owner", [
    ("choice_active", {"menu": True}),
    ("custom_called_screen", {"called_screen": "map"}),
    ("custom_modal", {"modal": "confirmation"}),
    ("nothing_to_close", {}),
])
def test_real_shim_boundary_is_a_clean_batch_stop(reason, owner, capsys):
    events = []
    facts = dict(overlay=None, modal=None, called_screen=None, game_menu=False, menu=False)
    facts.update(owner)
    ns = load_shim_functions("_vnf_cmd_back", namespace={
        "_vnf_client": NS(push_event=events.append),
        "_vnf_text": str,
        "_vnf_game_allows_rewind": lambda: True,
    })
    ns["_vnf_interaction_owner"] = lambda: facts
    ns["_vnf_cmd_back"]("back", {"overlays_only": True})
    assert len(events) == 1
    receipt = events[0]
    assert receipt["success"] is False and receipt["reason"] == reason
    result, calls = run_sequence([{"success": True}, receipt])
    assert len(calls) == 2 and result["closed"] == 1
    assert result["ok"] and result["success"] and "error" not in result
    assert result["stopped_by"] == reason
    assert result["stopped_command"] == receipt
    if reason != "nothing_to_close":
        assert result["hint"] == receipt["error"]
        assert result["hint"] in handlers.render_tool_result_text(result)
    assert cli._emit_cli_result(Namespace(json=True, quiet=False), result) == 0
    assert json.loads(capsys.readouterr().out)["stopped_by"] == reason


def test_real_executed_back_failure_preserves_execution_truth_and_recovery():
    events = []
    action = object()
    state = dict(phase="executed", instance_id="game", reset_generation=0,
                 action=action, nonce="executed-close")
    runtime = NS(_vnf_back_pending=state, _vnf_native_action_queue=action)
    def enqueue(path, event, **kwargs):
        events.append(dict(event))
        return object()
    ns = load_shim_functions("_vnf_publish_back_result", namespace={
        "_vnf_runtime": runtime, "_vnf_client": NS(_queue_post=enqueue),
        "_vnf_remember_command_result": lambda *a: None,
    })
    ns["_vnf_publish_back_result"](False, "Successor frame did not settle")
    assert events[0]["execution_applied"] is True
    result, calls = run_sequence([{"success": True}, events[0]])
    assert len(calls) == 2 and result["closed"] == 1
    assert result["execution_applied"] is True and result["success"] is False
    assert result["stopped_by"] == "outcome_unconfirmed"
    assert "command executed" in result["error"]
    assert "rerunning back_all would submit new close commands" in result["error"]
    assert result["stopped_command"] == events[0]


@settings(max_examples=45, deadline=None)
@given(reason=st.sampled_from(["choice_active", "custom_called_screen", "custom_modal"]),
       flag=st.sampled_from(["execution_applied", "execution_pending", "acceptance_unknown"]),
       closed=st.integers(min_value=0, max_value=6))
def test_uncertain_execution_overrides_clean_stop_metadata(reason, flag, closed):
    receipt = {"success": False, "reason": reason, flag: True, "nonce": "last"}
    result, calls = run_sequence([{"success": True}] * closed + [receipt])
    assert len(calls) == closed + 1 and result["closed"] == closed
    assert result["stopped_by"] == "outcome_unconfirmed" and not result["success"]
    assert result[flag] and result["stopped_command"] == receipt


def test_confirmed_applied_close_is_counted():
    result, _ = run_sequence([{"success": True, "execution_applied": True},
                              {"success": False, "nothing_to_close": True}])
    assert result["success"] and result["closed"] == 1
