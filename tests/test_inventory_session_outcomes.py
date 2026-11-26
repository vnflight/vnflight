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
