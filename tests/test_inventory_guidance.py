"""Current-menu ownership and actionable guidance, including real HTTP reads."""
from vnflight import act_handlers as _act_handlers
from format_helpers import patch_text_interface
import argparse
import copy
import time
from types import SimpleNamespace as NS

import pytest

from test_presented_label_followups import context, menu
from test_session_runtime import running_bridge
from vnflight import cli, handlers
from vnflight.format import build_state_data, format_state_text, presented_controls
from vnflight import format as vnflight_format


@pytest.mark.parametrize("fmt", ["text", "json", "quiet"])
@pytest.mark.parametrize("captured", [False, True])
def test_successor_menu_never_borrows_previous_scrape(running_bridge, fmt, captured):
    state, ctx = context(running_bridge)
    menu(state, "old", ["OLD ALPHA", "OLD BETA"])
    with state._lock:
        state.current_game_state["choice_request_id"] = "old"
    state.push_event(dict(type="choice_resolved", request_id="old"))
    menu(state, "new", ["NEW GAMMA", "NEW DELTA"], scrape=False)
    if captured:
        with state._lock:
            state.pending_request["interactions"] = [
                dict(id="new:" + str(i), display_label=label, source="choice",
                     type="choice", index=i, choice_index=i)
                for i, label in enumerate(["NEW GAMMA", "NEW DELTA"], 1)]
    raw = ctx.client.state()
    before = copy.deepcopy(raw)
    data = build_state_data(raw)
    output = format_state_text(data, fmt=fmt, include_details=False)
    assert [row["label"] for row in presented_controls(data, output)] == ["NEW GAMMA", "NEW DELTA"]
    assert "OLD ALPHA" not in str(handlers.strip_internal_result_fields(output))
    assert "NEW GAMMA" in str(output)
    assert raw == before


@pytest.mark.parametrize("next_step", [None, "Use the Confirm name button to continue."])
def test_screen_input_confirmation_survives_mcp_and_cli_text(next_step, capsys):
    result = dict(ok=True, confirmed=True, success=True, screen_open=True,
                  pending="INPUT REQUIRED: use input_text", next_step=next_step)
    text = handlers.render_tool_result_text(result)
    assert (next_step or "Act on its confirm control") in text
    cli._emit_cli_result(argparse.Namespace(format="text", quiet=False, json=False), result)
    output = capsys.readouterr().out
    assert (next_step or "Act on its confirm control") in output


@pytest.mark.parametrize("mode", ["afm", "external"])
def test_restored_line_is_a_decision_not_a_full_wait_timeout(running_bridge, mode, monkeypatch, simulated_host_time):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    # This fixture's shim runs no commands, so a wait's release of the hold
    # could only time out; the release has its own tests (test_rollback_landing).
    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(_wait_handlers, '_release_rewind_hold', lambda ctx, deadline=None: None)
    monkeypatch.setattr(_act_handlers, '_release_rewind_hold', lambda ctx, deadline=None: None)
    from screen_snapshot_helpers import snapshot_pipeline
    from test_screen_snapshot_texts import tick
    from test_rewind_native_interactions import session as rollback_session

    state, ctx = context(running_bridge)
    state.push_event(dict(type="context", context="in_game"))
    fixture = snapshot_pipeline()
    fixture.client._post_async = lambda path, event: state.push_event(event)
    ns = fixture.ns
    ns["vnf_player"].auto_advance = True
    ns["vnf_player"].dialogue_advance_mode = mode
    ns["renpy"].game.preferences = NS(afm_enable=False)
    tick(fixture, {})
    state.push_event(dict(type="narration", text="Before the rollback."))
    handlers.handle_tool(ctx, "wait", {"timeout": 0})

    # Obtain the hold from the real rollback completion, then let the real
    # scraper derive and publish its status. Hard-coding the old null pause
    # reason here would test an obsolete producer, not today's shim.
    rollback, _, _, _ = rollback_session()
    rollback["_vnf_runtime"] = ns["_vnf_runtime"]
    rollback["_vnf_client"] = NS(push_event_sync=state.push_event)
    rollback["_vnf_finish_rollback_resume"]()
    state.push_event(dict(type="narration", text="Restored visible line."))
    tick(fixture, {}, force=False)
    # Both the first delivery and an idle second wait must stop at this line.
    for _ in range(2):
        started = simulated_host_time.monotonic()
        result = handlers.handle_tool(ctx, "wait", {"timeout": 8})
        assert simulated_host_time.monotonic() - started < 3
        assert "advance()" in result["pacing_guidance"], result
        assert "call wait()" not in result.get("warning", "")
    result = handlers.handle_tool(ctx, "state", {"brief": False})
    assert result["playback_status"]["pause_reason"] == "held_for_advance"
    assert "advance()" in result["pacing_guidance"]
    assert "advance()" in handlers.render_tool_result_text(result)

    ns["_vnf_runtime"].rewind_hold = None
    tick(fixture, {}, force=False)
    resumed = handlers.handle_tool(ctx, "state", {"brief": False})
    assert resumed["playback_status"]["pause_reason"] is None
    assert "pacing_guidance" not in resumed
