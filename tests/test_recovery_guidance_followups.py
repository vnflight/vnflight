"""Guidance describes the visible decision and both meanings of ambiguous digits."""
import json

import pytest

from vnflight import handlers, mcp
from vnflight.format import build_state_data, format_state_text
from vnflight import format as vnflight_format


@pytest.mark.parametrize("kind,verb", [("choice_request", "act()"),
                                     ("input_request", "input_text()")])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_rewind_hold_does_not_send_pending_decisions_to_advance(kind, verb, fmt, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    pending = dict(type=kind, id="restored", choices=["Continue"], prompt="Your name")
    data = build_state_data(dict(status="waiting", pending_request=pending,
        game_state=dict(playback_status=dict(pause_reason="held_for_advance"))))
    result = format_state_text(data, fmt=fmt)
    guidance = result["pacing_guidance"]
    assert verb in guidance
    assert "Use advance()" not in guidance
    assert "restored line" not in guidance


def test_a_held_line_points_past_a_screen_the_reply_cannot_read(monkeypatch):
    """A rewind can land on a page the game draws itself (LLTQ's defeat page,
    several rollback steps long): the guidance names the screenshot and the
    saves instead of promising a restored line."""
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])
    data = build_state_data(dict(status="waiting",
        game_state=dict(playback_status=dict(pause_reason="held_for_advance"))))
    guidance = format_state_text(data, fmt="json")["pacing_guidance"]
    assert "advance()" in guidance and "screenshot()" in guidance and "load()" in guidance
    assert "restored line" not in guidance


def test_ambiguous_digit_lists_numbered_choice_and_literal_label():
    rows = [dict(number=1, label="Leave town", id="choice:leave"),
            dict(number=4, label="1", id="keypad:one")]
    result = handlers._digit_target_refusal("1", rows)
    assert result["ambiguous_controls"] == rows
    assert all(row["id"] in result["error"] for row in rows)
    assert "that label" not in result["error"]


@pytest.mark.parametrize("name", ["act", "adjust", "drag", "input_text"])
@pytest.mark.parametrize("success", [False, True])
def test_mcp_text_action_without_wait_keeps_verdict_and_guidance(name, success):
    result = dict(ok=success, success=success, execution_applied=success,
        transaction_state="settled" if success else "rejected",
        text="The map is open." if success else "",
        error=None if success else "This choice is disabled. Choose another visible row.",
        transaction=dict(ok=True, transaction_state="settled" if success else "rejected",
                         resolved_as="button", label="Map"))
    text = mcp._mcp_result_text(name, {}, result, "text")
    # A refusal reads as its own sentence, without the outcome prefix (driver
    # view, Nov 2 2026); a confirmed action keeps its verdict.
    if success:
        assert text.startswith("Action outcome: applied.")
    else:
        assert text.startswith(result["error"]) and "Action outcome" not in text
    assert (result["text"] if success else result["error"]) in text
    assert '"ok":' not in text and '"transaction":' not in text
    assert json.loads(mcp._mcp_result_text(name, {"format": "debug"}, result, "text"))["ok"] is success
    assert json.loads(mcp._mcp_result_text(name, {"format": "json"}, result, "text"))["action_outcome"] == (
        "applied" if success else "refused")
