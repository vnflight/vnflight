"""Unsettled input_text results tell a text-mode agent what to do next."""
import pytest

from vnflight.handlers import _with_input_guidance, render_tool_result_text


@pytest.mark.parametrize("reason", ["input_outcome_unknown", "input_outcome_unverified",
                                    "input_outcome_mismatch"])
def test_reason_only_results_get_a_next_step_with_their_request_id(reason):
    result = _with_input_guidance({"ok": False, "success": False, "confirmed": False,
                                   "request_id": "req-7", "reason": reason})
    text = render_tool_result_text(result)
    assert "req-7" in result["warning"] and result["warning"] in text


def test_pending_message_names_the_request_id():
    result = _with_input_guidance({"ok": True, "success": False, "input_pending": True,
        "request_id": "req-7", "reason": "input_confirmation_pending",
        "message": "Input is not yet natively confirmed. Retry identical text with this request_id."})
    # Not accepted: the renderer would drop the message, so the warning carries it.
    assert "req-7" in result["warning"] and result["warning"] in render_tool_result_text(result)


def test_errors_and_successes_are_untouched():
    assert "warning" not in _with_input_guidance({"success": True, "request_id": "r"})
    refused = _with_input_guidance({"success": False, "error": "Typed text refused.", "reason": "input_outcome_unknown"})
    assert "warning" not in refused and "message" not in refused


def test_lost_post_result_shows_its_guidance():
    """A pending input whose POST was lost (accepted=False) still tells the agent what to do."""
    result = _with_input_guidance({"ok": True, "success": False, "confirmed": False, "accepted": False,
        "input_pending": True, "acceptance_unknown": True, "request_id": "req-7",
        "reason": "input_confirmation_pending",
        "message": "Input is not yet natively confirmed. Retry identical text with this request_id."})
    text = render_tool_result_text(result)
    assert "req-7" in result["warning"] and result["warning"] in text


def test_user_completed_input_says_so():
    result = _with_input_guidance({"ok": False, "success": False, "confirmed": True,
        "reason": "input_resolved_by_user", "request_id": "req-7",
        "message": "The user completed this input; the returned value is authoritative."})
    assert "user completed" in render_tool_result_text(result)
