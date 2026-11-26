"""Driver view (Nov 2 2026): the default text shows the game, not vnflight.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from vnflight import format as vf_format
from vnflight.format import format_pending_text, set_text_interface
from vnflight.handlers import render_tool_result_text
from vnflight.mcp import _mcp_result_text
from vnflight import format as vnflight_format


def _choice(**extra):
    return dict({"type": "choice", "choices": [
        {"index": 1, "label": "Go north"}, {"index": 2, "label": "Go south"}]}, **extra)


def test_choice_menu_has_no_usage_hint():
    text = format_pending_text(_choice())
    assert "1: Go north" in text and "2: Go south" in text
    assert "Use act" not in text


def test_auto_advancing_menu_does_not_read_as_a_decision(monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    text = format_pending_text(_choice(auto_advancing=True))
    assert "CHOICE" not in text and "auto-advance" not in text
    assert "wait()" in text


def test_menu_without_enabled_choices_beside_controls_adds_no_guidance():
    pending = {"type": "choice", "choices": [{"index": 1, "label": "Locked", "disabled": True}],
               "actions": [{"label": "Travel", "category": "navigation"}]}
    assert "No enabled choices" not in format_pending_text(pending)


@pytest.fixture
def restore_interface():
    previous = vf_format._TEXT_INTERFACE[0]
    yield
    vf_format._TEXT_INTERFACE[0] = previous


@pytest.mark.parametrize("interface,present,absent", [
    ("mcp", 'input_text("your text")', " input \"your text\""),
    ("cli", " input \"your text\"", "input_text("),
])
def test_input_hint_names_only_the_interface_in_use(restore_interface, interface, present, absent):
    set_text_interface(interface)
    text = format_pending_text({"type": "input", "prompt": "Your name?"})
    assert present in text and absent not in text
    assert " in MCP" not in text and " in the CLI" not in text


def test_text_interface_rejects_unknown_names(restore_interface):
    with pytest.raises(ValueError):
        set_text_interface("gui")


_REFUSAL = {
    "success": False, "transaction_state": "rejected", "status": "failed",
    "error": "Did not act: the current screen could not be confirmed in time, so this action did not run.",
    "message": "Command 'act' failed.",
    "pending": "--- CHOICE REQUIRED ---\n  1: Go north",
}


def test_refusal_is_one_plain_line_then_the_screen():
    text = render_tool_result_text(dict(_REFUSAL))
    assert text.startswith("Did not act:")
    assert "✗" not in text and "Command 'act' failed." not in text
    assert "\n\nfailed\n" not in "\n\n" + text + "\n"
    assert "1: Go north" in text


def test_mcp_refusal_has_no_outcome_headline_but_unconfirmed_keeps_it():
    refused = _mcp_result_text("act", {}, dict(_REFUSAL), "text")
    assert not refused.startswith("Action outcome:")
    unconfirmed = _mcp_result_text("act", {}, {"success": False, "outcome_unknown": True,
                                               "error": "The outcome is unknown."}, "text")
    assert unconfirmed.startswith("Action outcome: unconfirmed.")


def test_real_error_keeps_the_error_marker():
    text = render_tool_result_text({"success": False, "transaction_state": "failed",
                                    "error": "The game raised an exception."})
    assert text.startswith("✗ ERROR: ")


def _late_input(**row):
    """A late hook receipt through the real wait projection, then the input result."""
    from vnflight.format import build_wait_data, format_wait_text
    event = dict({"type": "command_result", "late_command_result": True,
                  "command": "after_input_text", "nonce": "input-hook-abc-9", "success": True}, **row)
    projected = format_wait_text(build_wait_data([event]))
    return dict(projected, auto_confirm_unconfirmed=True, input_nonce="abc",
                auto_confirm_nonce="input-hook-abc-9")


def test_late_confirmed_click_of_the_same_input_reads_submitted():
    text = render_tool_result_text(_late_input(click_executed=True))
    assert text.startswith("Submitted.")
    assert "unconfirmed" not in text and "[Late result]" not in text


def test_a_late_probe_that_found_no_confirm_screen_keeps_the_warning_silently():
    # A hook that found no confirm screen succeeded without proof.
    # It also said nothing worth a "[Late result] … succeeded" line.
    text = render_tool_result_text(_late_input(handled=False, auto_confirm_skipped="no_confirm_screen"))
    assert "automatic confirmation is unconfirmed" in text
    assert "[Late result]" not in text and "Submitted." not in text


@pytest.mark.parametrize("row", [
    dict(click_executed=True, outcome_unconfirmed=True),
    dict(),
    dict(click_executed=True, nonce="input-hook-other-1"),
])
def test_late_success_without_confirmed_submission_keeps_the_warning(row):
    text = render_tool_result_text(_late_input(**row))
    assert "automatic confirmation is unconfirmed" in text
    assert "[Late result]" in text
    assert "Submitted." not in text


def test_projection_carries_confirmation_evidence():
    from vnflight.format import build_wait_data
    data = build_wait_data([{"type": "command_result", "late_command_result": True,
                             "command": "after_input_text", "nonce": "n", "success": True,
                             "click_executed": False, "handled": False,
                             "auto_confirm_skipped": "no_confirm_screen"}])
    row = data["command_results"][0]
    assert row["click_executed"] is False and row["handled"] is False
    assert row["auto_confirm_skipped"] == "no_confirm_screen"
