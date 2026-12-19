"""A misspelled checkpoint selector cannot become a different load."""
import copy
import time

import pytest

from test_handlers import MockClient
from vnflight import handlers, mcp


def guarded_context():
    client = MockClient()
    ctx = handlers.HandlerContext(client)
    client.cursor = 73
    client.last_request_id = "live-menu"
    client._prefetched_events = [{"type": "narration", "text": "unread"}]
    ctx.overlay.text_snapshot = ["live screen"]
    ctx.overlay.pending_deliveries = [{"text": "unread delivery"}]
    hooks = []
    ctx.hooks.after_command = lambda *args: hooks.append(args)
    return ctx, hooks


# A named load's underscore keys are the frontend's bookkeeping (MCP drops any
# a caller sends); only a raw command's own args refuse them.
@pytest.mark.parametrize("route, args", [
    (route, args)
    for route in ("direct", "generic", "public", "public_generic")
    for args in ({"names": "checkpoint"}, {"slot": "named-checkpoint", "name": "checkpoint"},
                 {"slots": "named-checkpoint"}, {"overwrite": True}, {"_unknown_selector": "checkpoint"})
    if not ("_unknown_selector" in args and route in ("direct", "public"))
])
def test_unknown_load_arguments_refuse_without_transport_or_state_loss(route, args):
    ctx, hooks = guarded_context()
    before = copy.deepcopy(ctx.overlay, {id(ctx.overlay.lock): ctx.overlay.lock})
    if route == "direct":
        result = handlers.handle_load(ctx, args)
    elif route == "generic":
        result = handlers.handle_command(ctx, {"name": "load", "args": args})
    else:
        name, params = ("load", args) if route == "public" else (
            "command", {"name": "load", "args": args})
        result = handlers.handle_tool(ctx, name, params)
    assert result["reason"] == "invalid_load_arguments"
    assert result["success"] is result["ok"] is result["execution_applied"] is False
    assert result["mutation_may_have_applied"] is False
    assert result["retry_safe"] is True
    assert "Nothing was loaded" in result["error"]
    if "slot" in args and "name" in args:
        assert "either slot or name, not both" in result["error"]
    else:
        assert "slot" in result["error"] and "returned by save" in result["error"]
    assert ctx.client.calls == []
    assert hooks == []
    assert ctx.client.cursor == 73
    assert ctx.client.last_request_id == "live-menu"
    assert ctx.client._prefetched_events == [{"type": "narration", "text": "unread"}]
    assert ctx.overlay == before


@pytest.mark.parametrize("args", [None, [], "checkpoint", {"_deadline": 0},
                                  {"_transport_deadline": 0}])
def test_generic_load_does_not_discard_malformed_or_reserved_arguments(args):
    ctx, hooks = guarded_context()
    result = handlers.handle_command(ctx, {"name": "load", "args": args})
    assert result["reason"] == "invalid_load_arguments"
    assert ctx.client.calls == [] and hooks == []


@pytest.mark.parametrize("args, expected", [({}, {}),
                                              ({"slot": "named-checkpoint"},
                                               {"slot": "named-checkpoint"})])
@pytest.mark.parametrize("generic", [False, True])
def test_valid_load_keeps_latest_and_explicit_physical_slot(args, expected, generic):
    client = MockClient()
    ctx = handlers.HandlerContext(client)
    deadline = time.monotonic() + 100
    if generic:
        result = handlers.handle_command(ctx, {
            "name": "load", "args": {**args, "format": "json"},
            "command_nonce": "same-attempt", "_transport_deadline": deadline,
        })
    else:
        result = handlers.handle_load(ctx, {
            **args, "format": "json", "command_nonce": "same-attempt",
            "_transport_deadline": deadline, "_result_deadline": deadline,
            "_response_deadline": deadline,
        })
    assert result["ok"] is True
    assert client.calls[0] == ("command", ("load", {
        **expected, "_nonce": "same-attempt", "_deadline": deadline,
    }))


def test_load_schema_closes_unknown_selector_keys():
    tool = next(tool for tool in mcp._TOOLS if tool["name"] == "load")
    assert tool["parameters"]["additionalProperties"] is False
    assert set(tool["parameters"]["properties"]) == {"slot", "name", "other", "command_nonce", "format"}
    assert "physical slot returned by save" in tool["description"]


@pytest.mark.parametrize("command", ["save", "load"])
def test_named_save_and_load_accept_the_frontends_bookkeeping(command):
    params = {"slot": "checkpoint", "format": "json", "_reply_format": "debug",
              "_transport_deadline": 1.0, "_result_deadline": 1.0, "_response_deadline": 1.0}
    assert handlers._validate_slot_command_arguments(params, command) is None
    # A raw command's own args may carry none of them.
    refused = handlers._validate_slot_command_arguments(params, command, internal=False)
    assert refused is not None and "_reply_format" in refused["error"]
