"""Navigation tools render the screen they lead to as text, like act.

A Roadwarden travel-map back returned the raw bridge state as JSON (~70k
characters) and overflowed the agent's context twice; as text it is ~2k.
"""
import json

import pytest

from vnflight import mcp
from vnflight import format as vnflight_format


def navigation_result():
    raw_row = dict(id="x", label="I go to the main square.", action_strs=["Return value=3"])
    return {
        "type": "command_result", "command": "back", "success": True,
        "pending": "--- CHOICE REQUIRED ---\n  1: I go to the main square.\nUse act <N> or act \"<label>\" to respond.",
        "_footer": "Day 1/40 | Location: Ruined Village",
        # The raw bridge payload that made the JSON enormous.
        "game_state": {"interactions": [raw_row] * 400},
        "screen_content": {"texts": ["x" * 100] * 200},
        "pending_request": {"choices": [raw_row] * 300},
    }


@pytest.mark.parametrize("name", ["back", "back_all", "rewind", "replay", "advance", "load"])
def test_navigation_tools_render_text_by_default(name):
    shown = mcp._mcp_result_text(name, {}, navigation_result(), "text")
    assert shown.startswith("Action outcome:")
    assert "1: I go to the main square." in shown
    assert "game_state" not in shown and "pending_request" not in shown
    assert len(shown) < 2000


def test_json_format_is_still_explicit_json():
    shown = mcp._mcp_result_text("back", {"format": "debug"}, navigation_result(), "text")
    assert json.loads(shown)["command"] == "back"
    friendly = json.loads(mcp._mcp_result_text("back", {"format": "json"}, navigation_result(), "text"))
    assert friendly["action_outcome"] == "applied" and "type" not in friendly


def test_unconfirmed_rewind_shows_the_nonce_to_recover_with():
    result = {"type": "command_result", "command": "rewind", "success": False,
              "error": "The command outcome could not be observed: timeout. "
                       "Check the same command_nonce; do not submit a fresh retry.",
              "outcome_unknown": True, "transaction_state": "acceptance_unknown",
              "nonce": "c-42", "command_nonce": "c-42", "nonce_kind": "command",
              "nonce_guidance": "This command nonce can only recover the same rewind call."}
    shown = mcp._mcp_result_text("rewind", {}, result, "text")
    assert 'command_nonce="c-42"' in shown
    assert "only recover the same rewind call" in shown


def test_pending_command_shows_the_nonce():
    from vnflight import handlers
    result = {"type": "command_result", "command": "rewind", "success": True,
              "transaction_state": "accepted", "command_nonce": "c-7", "nonce_kind": "command"}
    assert 'command_nonce="c-7"' in handlers.render_tool_result_text(result)


@pytest.mark.parametrize("name", ["rewind", "replay", "advance"])
def test_successful_story_navigation_says_what_happened(name, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    result = {"type": "command_result", "command": name, "success": True,
              "message": "Rolled back one checkpoint."}
    shown = mcp._mcp_result_text(name, {}, result, "text")
    assert "(no new events)" not in shown
    # A rewind's landing is held: state() inspects it, wait() would resume pacing.
    assert "Rolled back one checkpoint." in shown and ("state()" if name == "rewind" else "wait()") in shown
