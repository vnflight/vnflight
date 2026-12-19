"""Session diagnostics and idempotent selectors must retain their evidence."""
import json
from types import SimpleNamespace as NS

import pytest

from vnflight import handlers, session_runtime
from vnflight.credentials import CredentialError


def test_registration_receipt_retains_protocol_and_reinstall_guidance():
    message = session_runtime._registration_failure_message(dict(
        reason="shim_protocol_mismatch", shim_protocol_version=21))
    assert "received protocol 21" in message
    assert "expected protocol" not in message  # the receipt did not prove one
    assert "install-shim" in message and "restart" in message


@pytest.mark.parametrize("statuses,expected", [
    (("claimed", "claimed"), None),
    (("ended", "claimed"), "second"),
    (("claimed", "ended"), "first"),
    (("ended", "ended"), "second"),
    (("expired", "cancelled"), "second"),
])
def test_game_selector_prefers_live_and_only_falls_back_to_latest_retired(statuses, expected):
    document = dict(active_reservation="first", reservations={
        key: dict(game_id="fixture", slot_id=index, status=status)
        for index, (key, status) in enumerate(zip(("first", "second"), statuses), 1)})
    if expected is None:
        with pytest.raises(CredentialError, match="unique"):
            session_runtime._session_selection(document, "fixture")
    else:
        assert session_runtime._session_selection(document, "FiXtUrE") == expected
    assert session_runtime._session_selection(document, "1") == "first"


@pytest.mark.parametrize("prefix", ["", "Cleanup diagnostic\n"])
@pytest.mark.parametrize("body_success", [False, True])
def test_stop_exposes_json_error_without_detaching_on_failed_exit(monkeypatch, prefix, body_success):
    body = dict(success=body_success, game_launch_id="bound", slot_id=1,
                error="Cleanup is unconfirmed; retain the session", reason="cleanup_pending")
    raw = prefix + json.dumps(body, indent=2)
    monkeypatch.setattr(handlers, "_run_cli", lambda *a, **kw: dict(error=raw, output=raw))
    monkeypatch.setattr(handlers, "_reconcile_applied_timeline_jump",
                        lambda *a, **kw: pytest.fail("failed stop detached its reservation"))
    ctx = NS(client=NS(credential=NS(binding=NS(game_launch_id="bound"))))
    monkeypatch.setattr(handlers, "_bridge_args", lambda *a: [])
    result = handlers.handle_stop(ctx, dict(game="fixture"))
    assert result["error"] == body["error"] and result["reason"] == "cleanup_pending"
    assert result["ok"] is False and result["success"] is False
    assert "output" not in result


def test_ambiguous_stop_output_is_not_used_as_a_receipt(monkeypatch):
    raw = '{"error": "first"}\n{"error": "second"}'
    original = dict(error=raw, output=raw)
    monkeypatch.setattr(handlers, "_run_cli", lambda *a, **kw: original)
    monkeypatch.setattr(handlers, "_bridge_args", lambda *a: [])
    assert handlers.handle_stop(NS(), dict(game="fixture")) == original


@pytest.mark.parametrize("identity,ok", [
    ("bound", True), ("other", True), ("bound", False), ("other", False)])
def test_stop_only_detaches_a_successful_matching_receipt(monkeypatch, identity, ok):
    raw = "Cleanup diagnostic\n" + json.dumps(dict(
        success=ok, game_launch_id=identity, slot_id=1))
    monkeypatch.setattr(handlers, "_run_cli", lambda *a, **kw: dict(ok=ok, output=raw))
    monkeypatch.setattr(handlers, "_bridge_args", lambda *a: [])
    detached = []
    monkeypatch.setattr(handlers, "_reconcile_applied_timeline_jump",
                        lambda *a, **kw: detached.append(kw))
    ctx = NS(client=NS(credential=NS(binding=NS(game_launch_id="bound"))))
    result = handlers.handle_stop(ctx, dict(game="fixture"))
    assert result["ok"] is ok
    assert bool(detached) == (ok and identity == "bound")


def test_stop_with_a_misspelled_selector_stops_nothing():
    # stop(game_id=...) once fell through to stopping the bound game.
    from types import SimpleNamespace as NS
    from vnflight import handlers
    ctx = handlers.HandlerContext(NS(bridge_url='http://127.0.0.1:9', slot_prefix='/bound'))
    calls = []
    ctx.hooks.run_cli = lambda *args, **kwargs: calls.append(args) or {}
    for params in ({'game_id': 'other'}, {'slot': '2'}):
        result = handlers.handle_stop(ctx, params)
        assert result['reason'] == 'invalid_arguments' and not calls


import pytest as _pytest


@_pytest.mark.parametrize('tool,args', [('act', {'target': 'Go'}), ('adjust', {'target': 'Volume', 'value': 1}),
                                        ('drag', {'source': 'a', 'target': 'b'})])
@_pytest.mark.parametrize('key,value', [('timeout', float('inf')), ('result_timeout', float('nan')),
                                        ('timeout', -1)])
def test_an_unbounded_timeout_refuses_before_the_game_is_touched(tool, args, key, value):
    # timeout=inf once ran the action in the game and then reported "not sent".
    from unittest.mock import MagicMock
    from vnflight import handlers

    client = MagicMock()
    result = handlers._dispatch_tool(handlers.HandlerContext(client), tool, dict(args, **{key: value}))
    assert result['reason'] == 'invalid_timeout'
    sent = [name for name, _a, _k in client.method_calls
            if any(word in name for word in ('request', 'command', 'act', 'adjust', 'drag', 'wait'))]
    assert sent == []


def test_an_auto_skip_recovery_without_its_value_is_refused_not_read():
    # Run as a read-only query it reported an unconfirmed change as nothing applied.
    from unittest.mock import MagicMock
    from vnflight import handlers
    client = MagicMock()
    result = handlers.handle_auto_skip(handlers.HandlerContext(client), {'command_nonce': 'n1'})
    assert result['reason'] == 'invalid_arguments' and 'same command_nonce' in result['error']
    assert not [name for name, _a, _k in client.method_calls if 'command' in name or 'request' in name]


def _stop_call(arguments):
    import jsonschema
    from types import SimpleNamespace as NS
    from vnflight import handlers, mcp
    schema = next(tool["parameters"] for tool in mcp._TOOLS if tool["name"] == "stop")
    jsonschema.validate(arguments, schema)
    calls = []
    ctx = handlers.HandlerContext(NS(slot_prefix="/bound", bridge_url=None))
    ctx.hooks.run_cli = lambda *args, **kwargs: calls.append(args) or {"ok": True}
    handlers.handle_stop(ctx, mcp.normalize_tool_arguments(arguments))
    return calls


def test_stop_selectors_empty_omitted_named_and_format():
    import jsonschema
    # Only an omitted selector means the bound game.
    assert _stop_call({"game": ""}) == []
    assert _stop_call({})[0][-2:] == ("--", "bound")
    assert _stop_call({"game": "other"})[0][-2:] == ("--", "other")
    # The documented per-call format is accepted; a misspelled selector is not.
    assert _stop_call({"game": "other", "format": "json"})[0][-2:] == ("--", "other")
    with _pytest.raises(jsonschema.ValidationError):
        _stop_call({"game_id": "other"})
