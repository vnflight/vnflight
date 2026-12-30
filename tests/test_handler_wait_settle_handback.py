"""Wait, story-pause, settle, handback, and pacing handler contract tests."""
from format_helpers import patch_text_interface


import time

import pytest
from vnflight.presentation import presentation_snapshot
from vnflight import format as vnflight_format


# ---------------------------------------------------------------------------
# Mock client
# ---------------------------------------------------------------------------

from host_spec_helpers import MockClient, MockWaitResult, _state_with_decision


from handler_suite_helpers import (
    _last_wait_call,
    _menu_state,
    _wait_kwargs,
    client,
    ctx,
)


def test_handle_wait_treats_none_timeout_as_default(ctx):
    from vnflight.handlers import handle_wait

    handle_wait(ctx, {"timeout": None})

    assert _wait_kwargs(ctx.client) == {"timeout": 60, "min_wait": 0}
    # A wait with no caller callback still carries the lifecycle-preemption
    # hook, which stays inert until stop/launch asks the lane back.
    hook = _last_wait_call(ctx.client)["on_events"]
    assert hook([]) is None
    ctx._presentation_lane_preempt.set()
    assert hook([]) is True


def test_handle_wait_forwards_nonce_and_surfaces_transaction(ctx, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight.handlers import handle_wait

    ctx.client._wait_result = MockWaitResult(
        events=[{"type": "dialogue", "text": "Recovered."}],
        transaction={
            "action_nonce": "action-7", "action_id": 7,
            "transaction_state": "applied", "pending": True,
        },
    )

    result = handle_wait(ctx, {"action_nonce": "action-7", "timeout": 2})

    assert _wait_kwargs(ctx.client) == {
        "timeout": 2, "min_wait": 0, "action_nonce": "action-7",
    }
    assert result["transaction_state"] == "applied"
    assert result["action_id"] == 7
    assert result["_data"]["transaction"]["action_nonce"] == "action-7"
    assert 'wait(action_nonce="action-7")' in result["warning"]


def test_handle_wait_omits_recovery_guidance_for_settled_nonce(ctx):
    from vnflight.handlers import handle_wait

    ctx.client._wait_result = MockWaitResult(
        events=[{"type": "dialogue", "text": "Recovered."}],
        transaction={
            "action_nonce": "action-8", "action_id": 8,
            "transaction_state": "settled", "pending": False,
        },
    )

    result = handle_wait(ctx, {"action_nonce": "action-8", "timeout": 2})

    assert result["transaction_state"] == "settled"
    assert "warning" not in result


def test_empty_settled_nonce_wait_explains_ordinary_successor(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(transaction={
        "action_nonce": "action-empty",
        "action_id": 9,
        "transaction_state": "settled",
        "pending": False,
    })

    result = handle_wait(ctx, {
        "action_nonce": "action-empty",
        "timeout": 0,
        "_result_deadline": 0,
    })

    rendered = render_tool_result_text(result)
    assert result["transaction_state"] == "settled"
    assert "Nothing new since your last action. Use wait for what comes next." in rendered
    assert "(no new events)" not in rendered


@pytest.mark.parametrize("travel_disabled", [False, True])
def test_empty_settled_nonce_wait_on_disabled_options_names_other_controls(ctx, travel_disabled):
    """The only option is greyed out and the way on is a HUD
    button; waiting brings nothing more, so the brief must not suggest it."""
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        transaction={
            "action_nonce": "action-dead-end",
            "action_id": 10,
            "transaction_state": "settled",
            "pending": False,
        },
        pending={
            "type": "choice_request",
            "id": "dead-end",
            "choices": [{"label": "All I can do now is turn back.", "disabled": True}],
        },
        screen={
            "screens": ["quick_menu"],
            "buttons": [{
                "label": "Travel", "screen": "quick_menu", "actions": ["Jump"],
                "disabled": travel_disabled,
            }],
        },
    )

    result = handle_wait(ctx, {
        "action_nonce": "action-dead-end",
        "timeout": 0,
        "_result_deadline": 0,
    })

    rendered = render_tool_result_text(result)
    other_controls = (
        "Nothing more is coming from this action. Every listed option is "
        "disabled; use {} on one of the other controls shown.".format(vnflight_format.tool_ref("act"))
    )
    if travel_disabled:
        assert other_controls not in rendered
        assert ("Nothing more is coming from this action. Every listed option is disabled "
                "and no other control on screen is usable.") in rendered
    else:
        assert other_controls in rendered
        assert "Use wait" not in rendered


@pytest.mark.parametrize("transaction", [
    {
        "action_nonce": "action-pending",
        "action_id": 11,
        "transaction_state": "accepted",
        "pending": True,
    },
    None,
])
def test_empty_unsettled_nonce_wait_explains_scoped_retry(ctx, transaction, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(transaction=transaction)

    result = handle_wait(ctx, {
        "action_nonce": "action-pending",
        "timeout": 0,
        "_result_deadline": 0,
    })

    rendered = render_tool_result_text(result)
    assert "The transaction is still settling" in rendered
    assert 'wait(action_nonce="action-pending")' in rendered
    assert "(no new events)" not in rendered


def test_empty_admission_open_nonce_wait_points_to_current_scene(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(transaction={
        "action_nonce": "action-open",
        "action_id": 12,
        "transaction_state": "applied",
        "pending": True,
        "admission_open": True,
    })

    rendered = render_tool_result_text(handle_wait(ctx, {
        "action_nonce": "action-open",
        "timeout": 0,
        "_result_deadline": 0,
    }))

    assert "no longer blocks new actions" in rendered
    assert "Use wait" in rendered
    assert "wait(action_nonce=" not in rendered
    assert "still settling" not in rendered


def test_failed_nonce_wait_surfaces_error_beside_visible_story(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[{"type": "dialogue", "text": "The console rejects it."}],
        transaction={
            "action_nonce": "action-failed",
            "action_id": 13,
            "transaction_state": "failed",
            "pending": False,
            "error": "No matching interaction.",
        },
    )

    result = handle_wait(ctx, {
        "action_nonce": "action-failed",
        "timeout": 0,
        "_result_deadline": 0,
    })
    rendered = render_tool_result_text(result)

    assert "The console rejects it." in rendered
    assert "Transaction failed: No matching interaction." in rendered
    assert result["ok"] is False
    assert result["success"] is False


@pytest.mark.parametrize("surface", ["story", "pending"])
def test_json_settled_nonce_with_visible_output_has_no_empty_receipt(ctx, surface):
    from vnflight.handlers import handle_wait

    kwargs = {
        "transaction": {
            "action_nonce": "json-settled",
            "action_id": 10,
            "transaction_state": "settled",
            "pending": False,
        },
    }
    if surface == "story":
        kwargs["events"] = [{
            "type": "narration", "text": "Visible structured story.",
        }]
    else:
        kwargs["pending"] = {
            "type": "choice_request",
            "id": "json-successor",
            "choices": ["Continue"],
        }
    ctx.client._wait_result = MockWaitResult(**kwargs)

    result = handle_wait(ctx, {
        "action_nonce": "json-settled",
        "timeout": 0,
        "format": "json",
    })

    assert "brief" not in result
    if surface == "story":
        assert result["story"]
    else:
        assert result["pending"]


def test_scoped_wait_drains_terminal_story_to_ordinary_successor(ctx):
    """Start settled before its first story choice appeared."""
    from vnflight import handlers

    scoped = MockWaitResult(
        events=[{"type": "narration", "text": "ARIA confirms the anomaly."}],
        transaction={
            "action_nonce": "start-1",
            "action_id": 17,
            "transaction_state": "settled",
            "pending": False,
        },
    )
    successor = MockWaitResult(pending={
        "type": "choice_request",
        "id": "specialization",
        "choices": ["Signal processing", "Systems engineering"],
    })
    responses = [scoped, successor]

    def sequenced_wait(timeout=60, **kwargs):
        ctx.client.calls.append(("wait", {"timeout": timeout, **kwargs}))
        return responses.pop(0)

    ctx.client.wait = sequenced_wait
    result = handlers.handle_wait(ctx, {
        "action_nonce": "start-1",
        "timeout": 2,
        "_story_transition_idle_timeout": 1,
    })

    wait_calls = [payload for name, payload in ctx.client.calls if name == "wait"]
    assert wait_calls[0]["action_nonce"] == "start-1"
    assert wait_calls[1]["ordinary_only"] is True
    assert wait_calls[1]["ordinary_action_id"] == 17
    assert "action_nonce" not in wait_calls[1]
    assert "ARIA confirms" in result["text"]
    assert "Signal processing" in result["pending"]
    assert result["transaction_state"] == "settled"
    assert handlers._pending_request_id(result) == "specialization"


def test_empty_scoped_receipt_drains_to_first_successor_story(ctx):
    """Settlement may publish before the action's first visible output."""
    from vnflight import handlers

    scoped = MockWaitResult(transaction={
        "action_nonce": "start-empty",
        "action_id": 18,
        "transaction_state": "settled",
        "pending": False,
    })
    successor = MockWaitResult(pending={
        "type": "choice_request",
        "id": "specialization",
        "choices": ["Signal processing", "Systems engineering"],
    })
    responses = [scoped, successor]

    def sequenced_wait(timeout=60, **kwargs):
        ctx.client.calls.append(("wait", {"timeout": timeout, **kwargs}))
        return responses.pop(0)

    ctx.client.wait = sequenced_wait
    result = handlers.handle_wait(ctx, {
        "action_nonce": "start-empty",
        "timeout": 2,
        "_story_transition_idle_timeout": 1,
    })

    wait_calls = [payload for name, payload in ctx.client.calls if name == "wait"]
    assert len(wait_calls) == 2
    assert wait_calls[1]["ordinary_only"] is True
    assert wait_calls[1]["ordinary_action_id"] == 18
    assert "Signal processing" in result["pending"]
    assert result["transaction_state"] == "settled"


def test_empty_story_tail_stops_after_two_empty_probe_chunks(ctx, monkeypatch):
    from vnflight import handlers, wait_handlers

    calls = []

    def empty_wait(_ctx, params):
        calls.append(dict(params))
        return {"text": "(no new events)", "_data": {}}

    monkeypatch.setattr(wait_handlers, "handle_wait", empty_wait)
    result = {"text": "(no new events)", "_data": {}}

    handlers._drain_story_gap_after_choice_action(
        ctx,
        result,
        {
            "_allow_empty_story_tail": True,
            "_ordinary_only": True,
            "_story_transition_idle_timeout": 30,
        },
        result,
    )

    assert len(calls) == 2
    assert all(call["_ordinary_only"] is True for call in calls)


def test_scoped_tail_stops_before_foreign_action_menu(ctx):
    """A newer action's decision cannot precede its retained story rows."""
    from vnflight import handlers

    scoped = MockWaitResult(
        events=[{"type": "narration", "text": "Current action settles."}],
        transaction={
            "action_nonce": "current-action",
            "action_id": 11,
            "transaction_state": "settled",
            "pending": False,
        },
    )
    ownership_boundary = MockWaitResult(
        events=[{"type": "narration", "text": "Current action tail."}],
        foreign_action_boundary=True,
    )
    responses = [scoped, ownership_boundary]

    def sequenced_wait(timeout=60, **kwargs):
        ctx.client.calls.append(("wait", {"timeout": timeout, **kwargs}))
        return responses.pop(0)

    ctx.client.wait = sequenced_wait
    # A globally live menu exists, but belongs after the foreign story that
    # the client retained for its own transaction receipt.
    ctx.client._game_state = {
        "interactions": [{
            "type": "choice",
            "id": "foreign-menu",
            "choices": [{"label": "Foreign choice", "value": 0}],
        }],
    }

    result = handlers.handle_wait(ctx, {
        "action_nonce": "current-action",
        "timeout": 2,
        "_story_transition_idle_timeout": 1,
    })

    assert len(responses) == 0
    assert "Current action settles" in result["text"]
    assert "Current action tail" in result["text"]
    assert "Foreign choice" not in handlers.render_tool_result_text(result)
    assert not result.get("pending")
    assert result["_foreign_action_boundary"] is True


def test_foreign_action_boundary_performs_no_live_state_or_screen_merge(ctx):
    from vnflight import handlers

    ctx.client._wait_result = MockWaitResult(
        events=[{"type": "narration", "text": "Owned prefix."}],
        foreign_action_boundary=True,
    )
    ctx.client._game_state = {
        "interactions": [{
            "type": "choice",
            "id": "foreign-menu",
            "choices": [{"label": "Foreign choice", "value": 0}],
        }],
    }
    ctx.client._state = {
        "status": "waiting_for_input",
        "screen": {
            "buttons": [{"label": "Foreign button", "screen": "menu"}],
            "passive_overlay_text": ["Foreign overlay"],
        },
    }

    result = handlers.handle_wait(ctx, {"timeout": 1})
    rendered = handlers.render_tool_result_text(result)

    assert "Owned prefix" in rendered
    assert "Foreign choice" not in rendered
    assert "Foreign button" not in rendered
    assert "Foreign overlay" not in rendered
    assert not any(name == "game_state" for name, _payload in ctx.client.calls)
    assert not any(name == "_get" for name, _payload in ctx.client.calls)


def test_foreign_boundary_flushes_booked_overlay_without_live_sampling(ctx):
    from vnflight import handlers

    ctx.client._wait_result = MockWaitResult(
        events=[{
            "type": "screen_content",
            "_seq": 74,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["CURRENT ACTION TERMINAL ROW"],
            "overlay_texts": ["CURRENT ACTION TERMINAL ROW"],
            "overlay_texts_by_screen": {
                "terminal": ["CURRENT ACTION TERMINAL ROW"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "overlay_retained_screens": ["terminal"],
        }],
        foreign_action_boundary=True,
    )

    result = handlers.handle_wait(ctx, {"timeout": 1})
    rendered = handlers.render_tool_result_text(result)

    assert "CURRENT ACTION TERMINAL ROW" in rendered
    assert "(no new events)" not in rendered
    assert ctx.overlay.pending_deliveries == []
    assert not any(name == "game_state" for name, _payload in ctx.client.calls)
    assert not any(name == "_get" for name, _payload in ctx.client.calls)


def test_title_return_suppresses_store_reset_against_frozen_final_state(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {"type": "narration", "text": "ENDING: TOGETHER"},
            {"type": "ending", "basis": "inferred"},
            {"type": "left_to_title"},
            {
                "type": "stats_update",
                "changed": {
                    "signal_strength": 80,
                    "evidence_count": 0,
                    "aria_integrity": 100,
                },
                "previous": {
                    "signal_strength": 80,
                    "evidence_count": 16,
                    "aria_integrity": 67,
                },
            },
        ],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {
            "signal_strength": 80,
            "evidence_count": 16,
            "aria_integrity": 67,
        },
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }

    result = handle_wait(ctx, {"timeout": 1})
    rendered = render_tool_result_text(result)

    assert "ENDING: TOGETHER" in rendered
    assert "stats updated" not in rendered
    assert "signal_strength: 80" not in rendered
    assert "evidence_count: 0" not in rendered
    assert rendered.count("[Returned to the title.]") == 1
    assert "GAME ENDED" not in rendered
    assert "Stream closed" not in rendered


def test_title_return_preserves_legitimate_incremental_inventory(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {"type": "narration", "text": "ENDING: TOGETHER"},
            {
                "type": "inventory_update",
                "inventory": [{"name": "old"}, {"name": "final proof"}],
                "changed": [{"name": "final proof"}],
                "removed": [],
            },
        ],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {},
        "inventory": [{"name": "old"}, {"name": "final proof"}],
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }

    rendered = render_tool_result_text(handle_wait(ctx, {"timeout": 1}))

    assert "[inventory updated] final proof" in rendered
    assert "[inventory updated] old" not in rendered


def test_title_return_preserves_inventory_chain_ending_at_frozen_state(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {
                "type": "inventory_update",
                "inventory": [{"name": "old"}, {"name": "first"}],
                "changed": [{"name": "first"}],
                "removed": [],
            },
            {
                "type": "inventory_update",
                "inventory": [
                    {"name": "old"},
                    {"name": "first"},
                    {"name": "second"},
                ],
                "changed": [{"name": "second"}],
                "removed": [],
            },
        ],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {},
        "inventory": [
            {"name": "old"},
            {"name": "first"},
            {"name": "second"},
        ],
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }

    rendered = render_tool_result_text(handle_wait(ctx, {"timeout": 1}))

    assert "[inventory updated] first (+1), second (+1)" in rendered


def test_title_return_empty_full_snapshot_clears_earlier_inventory(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {
                "type": "inventory_update",
                "inventory": [{"name": "last item"}],
            },
            {
                "type": "inventory_update",
                "inventory": [],
            },
        ],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {},
        "inventory": [],
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }

    rendered = render_tool_result_text(handle_wait(ctx, {"timeout": 1}))

    assert "inventory updated" not in rendered
    assert "last item" not in rendered


def test_title_return_suppresses_proven_post_terminal_inventory_reset(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {"type": "narration", "text": "ENDING: TOGETHER"},
            {
                "type": "inventory_update",
                "inventory": [],
                "changed": [],
                "removed": [{"name": "final proof"}],
                "post_terminal": True,
            },
        ],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {},
        "inventory": [{"name": "final proof"}],
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }

    rendered = render_tool_result_text(handle_wait(ctx, {"timeout": 1}))

    assert "inventory updated" not in rendered
    assert "final proof (removed)" not in rendered


def test_title_return_suppresses_untagged_racing_inventory_reset(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {"type": "narration", "text": "ENDING: TOGETHER"},
            {
                "type": "inventory_update",
                "inventory": [],
                "changed": [],
                "removed": [{"name": "final proof"}],
            },
        ],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {},
        "inventory": [{"name": "final proof"}],
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }

    rendered = render_tool_result_text(handle_wait(ctx, {"timeout": 1}))

    assert "inventory updated" not in rendered
    assert "final proof (removed)" not in rendered


def test_scoped_title_controls_are_current_state_on_every_wait(ctx):
    """The title is persistent state on an open stream, not a once-only
    ending presentation: each scoped wait offers its current controls."""
    from vnflight.handlers import (
        _reset_timeline_context,
        handle_wait,
        render_tool_result_text,
    )

    ctx.client._wait_result = MockWaitResult(
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
        transaction={
            "action_nonce": "ending-once",
            "action_id": 44,
            "reset_generation": 3,
            "transaction_state": "applied",
            "pending": True,
        },
    )
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {},
    }
    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
    }
    params = {"action_nonce": "ending-once", "timeout": 0}

    first = render_tool_result_text(handle_wait(ctx, params))
    second = render_tool_result_text(handle_wait(ctx, params))

    assert "Start" in first
    assert "Stream closed" not in first
    assert "Start" in second
    assert "has not finished the action" in second

    ctx.client.last_presentation = {"old": "presentation"}
    ctx.client.last_decision_state = {"old": "state"}
    _reset_timeline_context(ctx)
    assert ctx.client.last_presentation is None
    assert ctx.client.last_decision_state is None
    fresh = render_tool_result_text(handle_wait(ctx, params))
    assert "Start" in fresh


def test_wait_caches_custom_screen_only_after_rendering_it(ctx):
    from vnflight.handlers import handle_wait
    from vnflight.settle import screen_signature

    screen = {
        "screens": ["echo_terminal_choice"],
        "_seq": 42,
        "buttons": [{
            "label": "Ask about the signal",
            "screen": "echo_terminal_choice",
            "actions": ["Return"],
        }],
    }
    ctx.client._wait_result = MockWaitResult(screen=screen)

    result = handle_wait(ctx, {"timeout": 0})

    assert "Ask about the signal" in result["buttons"]
    assert ctx.client._last_delivered_actionable_screen == screen
    assert ctx.client._last_delivered_actionable_screen_signature == (
        screen_signature(screen)
    )


def test_wait_does_not_cache_quick_menu_as_actionable_screen(ctx):
    from vnflight.handlers import handle_wait

    ctx.client._last_delivered_actionable_screen = {"_seq": 1}
    ctx.client._last_delivered_actionable_screen_signature = ("old",)
    ctx.client._wait_result = MockWaitResult(
        pending={
            "type": "choice_request",
            "id": "story-choice",
            "choices": ["Continue"],
        },
        screen={
            "screens": ["say"],
            "buttons": [{
                "label": "Q.Save",
                "screen": "quick_menu",
                "actions": ["QuickSave"],
            }],
        },
    )

    result = handle_wait(ctx, {"timeout": 0})

    assert "Continue" in result["pending"]
    assert ctx.client._last_delivered_actionable_screen is None
    assert ctx.client._last_delivered_actionable_screen_signature == ()


def test_wait_does_not_stop_on_a_navigation_only_quick_menu(ctx):
    """MCP side of the quick-menu rule: Q.Load (a FileLoad from QuickLoad())
    on the focus fallback is chrome, not a screen decision."""
    from vnflight.handlers import handle_wait
    from vnflight.lifecycle import has_actionable_screen_buttons

    screen = {
        "screens": ["say", "quick_menu"],
        "buttons": [
            {"label": "Q.Save", "screen": "_focus_list",
             "actions": ["FileTakeScreenshot", "FileSave"]},
            {"label": "Q.Load", "screen": "_focus_list", "actions": ["FileLoad"]},
            {"label": "Skip", "screen": "_focus_list", "actions": ["Skip"]},
        ],
    }
    assert has_actionable_screen_buttons(screen) is False
    ctx.client._wait_result = MockWaitResult(events=[], pending=None, screen=screen)

    result = handle_wait(ctx, {"timeout": 0})

    assert result.get("status") != "screen_actions"
    assert ctx.client._last_delivered_actionable_screen is None


def test_adapter_ending_is_information_while_transaction_is_settling(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[
            {"type": "ending", "basis": "adapter", "node": "good_end",
             "label": "Good ending", "_seq": 4},
            {"type": "narration", "text": "The epilogue begins.", "_seq": 5},
        ],
        transaction={
            "action_nonce": "ending-1",
            "transaction_state": "applied",
            "pending": True,
        },
    )
    ctx.client._game_state = {
        "stats": {"evidence_count": 19},
    }
    ctx.client._state = {
        "status": "playing",
        "context": {"context": "game"},
    }

    result = handle_wait(ctx, {
        "action_nonce": "ending-1",
        "timeout": 1,
    })
    rendered = render_tool_result_text(result)

    assert "stream_closed" not in result
    assert [row["seq"] for row in result["endings"]] == [4]
    assert rendered.count("[Ending reached: Good ending.]") == 1
    assert "GAME ENDED" not in rendered
    assert "The epilogue begins" in rendered


def test_graph_terminal_progress_neither_ends_nor_closes_a_plain_wait(ctx):
    from vnflight.handlers import handle_wait, render_tool_result_text

    ctx.client._wait_result = MockWaitResult(
        events=[{"type": "narration", "text": "The epilogue continues."}],
    )
    ctx.client._game_state = {
        "game_terminal": True,
        "stats": {"evidence_count": 19},
    }
    ctx.client._state = {
        "status": "playing",
        "context": {"context": "game"},
    }

    result = handle_wait(ctx, {"timeout": 0})
    rendered = render_tool_result_text(result)

    assert "stream_closed" not in result and "ended" not in result
    assert "The epilogue continues." in rendered
    assert "GAME ENDED" not in rendered


def test_settled_ending_receipt_drains_card_then_real_end(ctx):
    from vnflight import handlers

    scoped = MockWaitResult(
        events=[{"type": "narration", "text": "The epilogue begins."}],
        transaction={
            "action_nonce": "ending-settled",
            "action_id": 44,
            "transaction_state": "settled",
            "pending": False,
        },
    )
    ending_card = MockWaitResult(events=[{
        "type": "narration", "text": "ECHOES OF TOMORROW",
    }])
    title = MockWaitResult(
        events=[{"type": "ending", "basis": "inferred"}, {"type": "left_to_title"}],
        screen={
            "main_menu": True,
            "screens": ["main_menu"],
            "buttons": [{"label": "Start", "screen": "main_menu"}],
        },
    )
    responses = [scoped, ending_card, title]

    def sequenced_wait(timeout=60, **kwargs):
        ctx.client.calls.append(("wait", {"timeout": timeout, **kwargs}))
        return responses.pop(0)

    ctx.client.wait = sequenced_wait
    ctx.client._game_state = {
        "progress_frozen": True,
        "stats": {"evidence_count": 19},
    }
    ctx.client._state = {
        "status": "playing",
        "context": {"context": "game"},
    }

    result = handlers.handle_wait(ctx, {
        "action_nonce": "ending-settled",
        "timeout": 3,
        "_story_transition_idle_timeout": 1,
    })
    rendered = handlers.render_tool_result_text(result)

    assert "The epilogue begins" in rendered
    assert "ECHOES OF TOMORROW" in rendered
    assert rendered.count("[Ending reached (inferred") == 1
    assert rendered.count("[Returned to the title.]") == 1
    assert "GAME ENDED" not in rendered and "stream_closed" not in result
    assert result["transaction_state"] == "settled"


@pytest.mark.parametrize(
    "transaction_state", ["accepted", "applied", "acceptance_unknown"])
def test_handle_wait_guides_nonterminal_nonce_without_derived_pending_flag(
    ctx, transaction_state, monkeypatch,
):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight.handlers import handle_wait

    ctx.client._wait_result = MockWaitResult(transaction={
        "action_nonce": "partial-receipt",
        "transaction_state": transaction_state,
    })

    result = handle_wait(
        ctx, {"action_nonce": "partial-receipt", "timeout": 2})

    assert 'wait(action_nonce="partial-receipt")' in result["warning"]


def test_handle_wait_refetches_hud_controls_after_choice_frame(ctx):
    from vnflight.handlers import handle_wait

    pending = {
        "type": "choice_request", "id": "room-menu",
        "choices": ["Wait", "Leave"],
    }
    base = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Wait", "action_strs": ["Return('wait')"]},
        {"source": "choice", "type": "choice", "index": 2,
         "display_label": "Leave", "action_strs": ["Return('leave')"]},
    ]
    enriched = base + [
        {"source": "button", "type": "other", "index": 3,
         "display_label": "KIT", "action_strs": ["Show('kit')"]},
        {"source": "button", "type": "other", "index": 4,
         "display_label": "LOG", "action_strs": ["Show('log')"]},
    ]
    samples = iter((
        {"interactions": base},
        {
            "interactions": enriched,
            "screen_buttons": [
                {"label": "KIT", "screen": "observatory_hud",
                 "action_strs": ["Show('kit')"]},
                {"label": "LOG", "screen": "observatory_hud",
                 "action_strs": ["Show('log')"]},
            ],
        },
    ))

    def game_state(*, timeout=2.0):
        return next(samples)

    ctx.client.game_state = game_state
    ctx.client._wait_result = MockWaitResult(pending=pending)

    result = handle_wait(ctx, {"timeout": 2})

    assert "KIT" in result["pending"]
    assert "LOG" in result["pending"]
    assert [button["label"] for button in result["_buttons_raw"]] == [
        "KIT", "LOG",
    ]


def test_handle_wait_drops_stale_overlay_when_fresh_menu_outlives_screen_read(ctx):
    from vnflight.handlers import handle_wait

    pending = {
        "type": "choice_request", "id": "reopened-menu",
        "choices": ["Continue", "Leave"],
        "interactions": [
            {"source": "choice", "type": "choice", "index": 1,
             "display_label": "Continue", "action_strs": ["Return('continue')"]},
            {"source": "choice", "type": "choice", "index": 2,
             "display_label": "Leave", "action_strs": ["Return('leave')"]},
        ],
    }
    samples = iter((
        {"_seq": 10, "_source_id": "shim", "_source_seq": 10},
        {"_seq": 12, "_source_id": "shim", "_source_seq": 12,
         "choices": ["Continue", "Leave"], "interactions": [
            {"source": "choice", "type": "choice", "index": 1,
             "display_label": "Continue", "action_strs": ["Return('continue')"]},
            {"source": "choice", "type": "choice", "index": 2,
             "display_label": "Leave", "action_strs": ["Return('leave')"]},
        ]},
    ))
    ctx.client.game_state = lambda **_kwargs: next(samples)
    stale_overlay = {
        "_seq": 11, "_source_id": "shim", "_source_seq": 11,
        "overlay_active": True, "buttons": [{"label": "Close"}],
    }
    ctx.client._wait_result = MockWaitResult(
        pending=pending, screen=stale_overlay)
    # The bridge's stateful endpoint normally returns its last cached screen,
    # not None, when a later noncritical screen_content POST was lost.
    ctx.client._screen = stale_overlay

    result = handle_wait(ctx, {"timeout": 2})

    assert "Continue" in result["pending"]
    assert "Leave" in result["pending"]
    assert "Close" not in result.get("buttons", "")


def test_handle_wait_keeps_overlay_when_fresh_menu_does_not_match_pending(ctx):
    from vnflight.handlers import handle_wait

    pending = {
        "type": "choice_request", "id": "covered-menu",
        "choices": ["Old A", "Old B"],
        "interactions": [
            {"source": "choice", "type": "choice", "index": 1,
             "display_label": "Old A", "action_strs": ["Return('a')"]},
            {"source": "choice", "type": "choice", "index": 2,
             "display_label": "Old B", "action_strs": ["Return('b')"]},
        ],
    }
    samples = iter(({"_seq": 10, "_source_id": "shim", "_source_seq": 10},
                   {"_seq": 12, "_source_id": "shim", "_source_seq": 12,
                    "choices": ["New X", "New Y"], "interactions": [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "New X", "action_strs": ["Return('x')"]},
        {"source": "choice", "type": "choice", "index": 2,
         "display_label": "New Y", "action_strs": ["Return('y')"]},
    ]}))
    ctx.client.game_state = lambda **_kwargs: next(samples)
    ctx.client._wait_result = MockWaitResult(
        pending=pending,
        screen={"_seq": 11, "_source_id": "shim", "_source_seq": 11,
                "overlay_active": True,
                "buttons": [{"label": "Close"}]},
    )
    ctx.client._screen = None

    result = handle_wait(ctx, {"timeout": 2})

    assert "Old A" not in result.get("pending", "")
    assert "New X" not in result.get("pending", "")
    assert "Close" in result.get("buttons", "")


@pytest.mark.parametrize("fresh_interactions", [
    [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Old A", "action_strs": ["Return('changed')"]},
        {"source": "choice", "type": "choice", "index": 2,
         "display_label": "Old B", "action_strs": ["Return('b')"]},
    ],
    [
        {"source": "choice", "type": "choice", "index": 2,
         "display_label": "Old B", "action_strs": ["Return('b')"]},
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Old A", "action_strs": ["Return('a')"]},
    ],
    [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Old A"},
        {"source": "choice", "type": "choice", "index": 2,
         "display_label": "Old B", "action_strs": ["Return('b')"]},
    ],
])
def test_overlay_reopen_rejects_unproven_action_surfaces(
    ctx, fresh_interactions,
):
    from vnflight.handlers import handle_wait

    pending = {
        "type": "choice_request", "id": "covered-menu",
        "choices": ["Old A", "Old B"],
        "interactions": [
            {"source": "choice", "type": "choice", "index": 1,
             "display_label": "Old A", "action_strs": ["Return('a')"]},
            {"source": "choice", "type": "choice", "index": 2,
             "display_label": "Old B", "action_strs": ["Return('b')"]},
        ],
    }
    samples = iter((
        {"_seq": 20, "_source_id": "shim", "_source_seq": 20},
        {"_seq": 22, "_source_id": "shim", "_source_seq": 22,
         "choices": ["Old A", "Old B"],
         "interactions": fresh_interactions},
    ))
    ctx.client.game_state = lambda **_kwargs: next(samples)
    ctx.client._wait_result = MockWaitResult(
        pending=pending,
        screen={"_seq": 21, "_source_id": "shim", "_source_seq": 21,
                "overlay_active": True,
                "buttons": [{"label": "Close"}]},
    )
    ctx.client._screen = None

    result = handle_wait(ctx, {"timeout": 2})

    assert "Old A" not in result.get("pending", "")
    assert "Close" in result.get("buttons", "")


def test_overlay_reopen_rejects_matching_but_pre_overlay_game_state(ctx):
    from vnflight.handlers import handle_wait

    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Continue", "action_strs": ["Return('go')"]},
    ]
    pending = {
        "type": "choice_request", "id": "covered-menu",
        "choices": ["Continue"], "interactions": interactions,
    }
    cached = {"_seq": 30, "_source_id": "shim", "_source_seq": 30,
              "choices": ["Continue"],
              "interactions": interactions}
    ctx.client.game_state = lambda **_kwargs: cached
    ctx.client._wait_result = MockWaitResult(
        pending=pending,
        screen={"_seq": 31, "_source_id": "shim", "_source_seq": 31,
                "overlay_active": True,
                "buttons": [{"label": "Close"}]},
    )
    ctx.client._screen = None

    result = handle_wait(ctx, {"timeout": 2})

    assert "Continue" not in result.get("pending", "")
    assert "Close" in result.get("buttons", "")


def test_overlay_reopen_accepts_first_already_post_close_game_state(ctx):
    from vnflight.handlers import handle_wait

    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Continue", "action_strs": ["Return('go')"]},
    ]
    pending = {
        "type": "choice_request", "id": "reopened-menu",
        "choices": ["Continue"], "interactions": interactions,
    }
    reopened = {"_seq": 32, "_source_id": "shim", "_source_seq": 32,
                "choices": ["Continue"],
                "interactions": interactions}
    ctx.client.game_state = lambda **_kwargs: reopened
    ctx.client._wait_result = MockWaitResult(
        pending=pending,
        screen={"_seq": 31, "_source_id": "shim", "_source_seq": 31,
                "overlay_active": True,
                "buttons": [{"label": "Close"}]},
    )
    ctx.client._screen = None

    result = handle_wait(ctx, {"timeout": 2})

    assert "Continue" in result.get("pending", "")
    assert "Close" not in result.get("buttons", "")


def test_overlay_reopen_does_not_compare_bridge_seq_across_source_epochs():
    from vnflight.handlers import _game_state_proves_overlay_closed

    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Continue", "action_strs": ["Return('go')"]},
    ]
    pending = {
        "type": "choice_request", "choices": ["Continue"],
        "interactions": interactions,
    }

    assert not _game_state_proves_overlay_closed(
        pending,
        {"_seq": 99, "_source_id": "new", "_source_seq": 1,
         "choices": ["Continue"], "interactions": interactions},
        overlay_screen={
            "_seq": 3, "_source_id": "old", "_source_seq": 3,
            "overlay_active": True,
        },
        previous_game_state=None,
    )


def test_overlay_reopen_rejects_present_unsequenced_overlay(ctx):
    from vnflight.handlers import handle_wait

    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Continue", "action_strs": ["Return('go')"]},
    ]
    pending = {
        "type": "choice_request", "id": "covered-menu",
        "choices": ["Continue"], "interactions": interactions,
    }
    samples = iter((
        {"_source_id": "shim", "_source_seq": 10},
        {"_source_id": "shim", "_source_seq": 12,
         "choices": ["Continue"], "interactions": interactions},
    ))
    legacy_overlay = {
        "overlay_active": True, "buttons": [{"label": "New Close"}],
    }
    ctx.client.game_state = lambda **_kwargs: next(samples)
    ctx.client._wait_result = MockWaitResult(
        pending=pending,
        screen={"_source_id": "shim", "_source_seq": 11,
                "overlay_active": True,
                "buttons": [{"label": "Old Close"}]},
    )
    ctx.client._screen = legacy_overlay

    result = handle_wait(ctx, {"timeout": 2})

    assert "Continue" not in result.get("pending", "")
    assert "New Close" in result.get("buttons", "")


@pytest.mark.parametrize("refresh", [lambda: {}, lambda: (_ for _ in ()).throw(
    OSError("state unavailable"))])
def test_handle_wait_keeps_overlay_without_positive_reopen_evidence(ctx, refresh):
    from vnflight.handlers import handle_wait

    pending = {
        "type": "choice_request", "id": "covered-menu",
        "choices": ["Continue"],
    }
    samples = iter(({},))

    def game_state(**_kwargs):
        try:
            return next(samples)
        except StopIteration:
            return refresh()

    ctx.client.game_state = game_state
    ctx.client._wait_result = MockWaitResult(
        pending=pending,
        screen={
            "overlay_active": True,
            "buttons": [{"label": "Close", "screen": "modal"}],
        },
    )
    ctx.client._screen = None

    result = handle_wait(ctx, {"timeout": 2})

    assert "Continue" not in result.get("pending", "")
    assert "Close" in result.get("buttons", "")


def test_handle_wait_bounds_all_post_wait_composition_reads(ctx, simulated_host_time):
    from vnflight.handlers import handle_wait

    time = simulated_host_time

    pending = {
        "type": "choice_request", "id": "quick-menu",
        "choices": ["Continue"],
    }
    seen_timeouts = []

    def slow_game_state(*, timeout=2.0):
        seen_timeouts.append(timeout)
        time.sleep(timeout)
        return None

    ctx.client.game_state = slow_game_state
    ctx.client._wait_result = MockWaitResult(pending=pending)
    started = time.monotonic()

    handle_wait(ctx, {"timeout": 0.05})

    assert time.monotonic() - started < 2.3
    assert seen_timeouts and max(seen_timeouts) <= 2.01


def test_screen_reads_use_client_timeout_contract(ctx):
    from vnflight.handlers import _get_screen

    seen = []

    def get(path, timeout=5.0):
        seen.append((path, timeout))
        return 200, {"screen": {"buttons": [{"label": "Ready"}]}}

    ctx.client._get = get

    assert _get_screen(ctx, timeout=0.05) == {
        "buttons": [{"label": "Ready"}],
    }
    assert seen == [("/screen", 0.05)]


def test_hooks_no_longer_accept_unbounded_screen_workers():
    from vnflight.handlers import Hooks

    with pytest.raises(TypeError):
        Hooks(get_screen=lambda _client: None)


def test_state_render_carries_exact_actionable_snapshot(ctx):
    from vnflight.client import actionable_state_snapshot
    from vnflight.handlers import handle_state

    ctx.client._state = _menu_state(
        "Continue", "Wait", request_id="successor-menu")

    rendered = handle_state(ctx, {"brief": True})

    assert rendered["_pending_raw"]["id"] == "successor-menu"
    assert presentation_snapshot(rendered) == actionable_state_snapshot(
        ctx.client._state)


def test_fresh_timeline_marker_resets_delivery_ledgers_once(ctx):
    from vnflight.handlers import _observe_timeline_boundaries

    ctx.overlay.pending_deliveries = [{"id": 1, "text": "old"}]
    ctx.overlay.durable_receipts = {("source", "4", 0): None}
    ctx.overlay.transcript_rescued_seqs = {9}
    ctx.client._prefetched_events = [{"type": "narration", "text": "old"}]
    ctx.client._delivered_action_events = {(7, 11)}
    ctx.client.last_request_id = "old-menu"

    marker = {
        "type": "game_started",
        "_source_id": "shim-a",
        "_source_seq": 10,
        "_seq": 1,
    }
    _observe_timeline_boundaries(ctx, [marker])

    assert ctx.overlay.pending_deliveries == []
    assert ctx.overlay.durable_receipts == {}
    assert ctx.overlay.transcript_rescued_seqs == {9}  # Bridge sequences are monotonic.
    # Unread story before a restart stays for the next wait, as one batch shows it.
    assert ctx.client._prefetched_events == [{"type": "narration", "text": "old"}]
    assert ctx.client._delivered_action_events == {(7, 11)}
    assert ctx.client.last_request_id is None

    # A scoped replay of the same lifecycle marker must not erase rows from
    # the already-running new timeline.
    ctx.overlay.pending_deliveries = [{"id": 2, "text": "new"}]
    _observe_timeline_boundaries(ctx, [marker])
    assert ctx.overlay.pending_deliveries == [{"id": 2, "text": "new"}]


def test_lifecycle_handler_reset_preserves_fresh_client_action_ownership(ctx):
    from vnflight.handlers import _observe_timeline_boundaries

    marker = {
        "type": "game_started", "_source_id": "new-run",
        "_source_seq": 1, "_seq": 10,
    }
    row = {
        "type": "dialogue", "text": "Fresh.",
        "action_id": 7, "_seq": 11,
    }
    ctx.client._delivered_action_events = {(7, 11)}

    _observe_timeline_boundaries(ctx, [marker, row])
    rescued = ctx.client.claim_undelivered_action_events([row])

    assert rescued == []


@pytest.mark.parametrize('applied', [False, True])
def test_main_menu_start_discards_old_timeline_prefetch_only_after_application(ctx, applied):
    from vnflight.handlers import handle_act

    ctx.client._state = {
        "status": "running",
        "context": {"context": "main_menu"},
        "game_state": {
            "interactions": [{
                "type": "navigation",
                "display_label": "Start",
                "index": 1,
            }],
            "screen_buttons": [{
                "label": "Start", "screen": "menu", "index": 1,
            }],
        },
    }
    ctx.client._prefetched_events = [{
        "type": "narration", "text": "old ending",
    }]
    ctx.client._delivered_action_events = {(17, 81)}
    ctx.overlay.pending_deliveries = [{"id": 1, "text": "old terminal"}]
    if applied:
        ctx.client._act_transaction_result = {
            'ok': True, 'success': True, 'transaction_state': 'applied',
            'action_nonce': 'confirmed-start', 'resolved_as': 'button',
        }

    result = handle_act(ctx, {"target": "Start", "wait": False})

    assert result.get("ok") is True
    assert ctx.client._prefetched_events == ([] if applied else [
        {'type': 'narration', 'text': 'old ending'}])
    assert ctx.client._delivered_action_events == {(17, 81)}
    assert ctx.overlay.pending_deliveries == ([] if applied else [
        {'id': 1, 'text': 'old terminal'}])


def test_string_act_rejects_target_hidden_from_rendered_surface(ctx):
    from vnflight.handlers import handle_act

    ctx.client._state = {
        "status": "screen_actions",
        "context": {"context": "main_menu"},
        "game_state": {
            "interactions": [{
                "source": "button",
                "type": "navigation",
                "display_label": "Start",
                "index": 1,
                "disabled": False,
            }],
            "screen_buttons": [{
                "label": "Start", "screen": "menu", "index": 1,
            }],
        },
    }

    result = handle_act(ctx, {"target": "Storm Tests", "wait": False})

    assert result["_target_not_visible_at_act"] is True
    assert "not in the rendered choices or controls" in result["error"]
    assert not [call for call in ctx.client.calls if call[0] == "act"]


def test_string_act_reconfirms_caller_visible_control_after_scrape_gap(
    ctx, monkeypatch,
):
    import importlib

    from vnflight.client import actionable_state_snapshot
    from vnflight.handlers import handle_act

    handlers_module = importlib.import_module("vnflight.handlers")

    def state_with(label):
        return {
            "status": "screen_actions",
            "game_state": {
                "interactions": [{
                    "source": "button",
                    "type": "other",
                    "display_label": label,
                    "index": 1,
                    "action_strs": ["Show('kit')"],
                    "disabled": False,
                }],
                "screen_buttons": [{
                    "label": label,
                    "screen": "observatory_hud",
                    "index": 1,
                    "action_strs": ["Show('kit')"],
                }],
            },
        }

    visible = state_with("KIT")
    missing = state_with("LOG")
    # The first live read and the ordinary pre-submission read both miss KIT.
    # Only the bounded reconfirmation loop sees it return.
    samples = iter((missing, missing, visible, visible, visible))
    ctx.client.last_actionable_snapshot = actionable_state_snapshot(visible)

    def read_state(*, timeout=3.0):
        ctx.client.calls.append(("state", {"timeout": timeout}))
        try:
            result = next(samples)
        except StopIteration:
            result = visible
        ctx.client.last_actionable_snapshot = actionable_state_snapshot(result)
        return _state_with_decision(result)

    ctx.client.state = read_state
    ctx.client._game_state = visible["game_state"]
    monkeypatch.setattr(handlers_module.time, "sleep", lambda _delay: None)

    result = handle_act(ctx, {
        "target": "KIT", "wait": False, "result_timeout": 5,
    })

    assert result.get("ok") is True
    assert ("act", "KIT") in ctx.client.calls
    act_index = ctx.client.calls.index(("act", "KIT"))
    assert sum(call[0] == "state" for call in ctx.client.calls[:act_index]) >= 3


def test_string_act_rejects_hidden_control_while_choice_is_pending(ctx):
    from vnflight.handlers import handle_act

    ctx.client._state = {
        "status": "choice",
        "pending": {
            "type": "choice",
            "choices": [
                {"label": "Ask about the signal", "index": 1},
            ],
        },
        "game_state": {
            "interactions": [{
                "source": "choice",
                "type": "choice",
                "display_label": "Ask about the signal",
                "index": 1,
                "disabled": False,
            }],
        },
    }

    result = handle_act(ctx, {"target": "Q.Load", "wait": False})

    assert result["_target_not_visible_at_act"] is True
    assert not [call for call in ctx.client.calls if call[0] == "act"]


def test_string_act_rejects_sole_control_hidden_by_transform(ctx):
    from vnflight.handlers import handle_act

    ctx.client._state = {
        "status": "screen_actions",
        "game_state": {"interactions": []},
    }

    result = handle_act(ctx, {"target": "Storm Tests", "wait": False})

    assert result["_target_not_visible_at_act"] is True
    assert not [call for call in ctx.client.calls if call[0] == "act"]


def test_plain_wait_does_not_surface_previous_transaction(ctx):
    from vnflight.handlers import handle_wait

    ctx.client._wait_result = MockWaitResult(
        events=[],
        transaction={
            "action_nonce": "old-action", "action_id": 7,
            "transaction_state": "settled", "pending": False,
        },
    )

    result = handle_wait(ctx, {"timeout": 0})

    assert "transaction" not in result
    assert "transaction_state" not in result
    assert "transaction" not in result["_data"]


def test_plain_wait_surfaces_transaction_rejection(ctx):
    from vnflight.handlers import handle_wait

    ctx.client._wait_result = MockWaitResult(
        events=[],
        transaction={
            "action_nonce": "unknown-action",
            "transaction_state": "rejected",
            "pending": False,
            "reason": "nonce_payload_mismatch",
        },
    )

    result = handle_wait(ctx, {"timeout": 0})

    assert result["transaction_state"] == "rejected"
    assert result["transaction"]["reason"] == "nonce_payload_mismatch"
    assert result["_data"]["transaction"]["reason"] == "nonce_payload_mismatch"


def test_failed_transaction_overrides_optimistic_submission_booleans():
    from vnflight.handlers import _apply_transaction_to_output

    result = {
        "ok": True,
        "success": True,
        "status": "accepted",
        "message": "Command 'act' submitted.",
        "pending": True,
    }
    _apply_transaction_to_output(result, {
        "action_nonce": "action-8",
        "transaction_state": "failed",
        "pending": False,
        "error": "No matching interaction.",
    })

    assert result["ok"] is False
    assert result["success"] is False
    assert result["transaction_state"] == "failed"
    assert result["status"] == "failed"
    assert result["message"] == "Command 'act' failed."
    assert result["pending"] is False
    assert result["transaction_pending"] is False


def test_followup_state_promotion_preserves_delivered_status():
    from vnflight.handlers import _merge_newer_render

    result = {
        "text": "The warning lamp changes.",
        "status": "(stats updated: signal_strength: 60)",
    }

    _merge_newer_render(result, {
        "pending": "--- CHOICE REQUIRED ---\n1: Continue.",
        "_footer": "Signal: 60%",
    }, keep_story=True)

    assert result["status"] == "(stats updated: signal_strength: 60)"


def test_followup_promotion_drops_no_events_sentinel_before_story_merge():
    from vnflight.handlers import (
        _merge_newer_render,
        render_tool_result_text,
    )

    result = {"text": "(no new events)"}
    _merge_newer_render(result, {
        "screen_text": "ARIA IS WORKING ON SOMETHING.",
        "pending": "--- CHOICE REQUIRED ---\n1: Inspect.",
    }, keep_story=True)

    rendered = render_tool_result_text(result)
    assert "ARIA IS WORKING ON SOMETHING." in rendered
    assert "Inspect." in rendered
    assert "(no new events)" not in rendered
    assert all(
        section.get("text") != "(no new events)"
        for section in result.get("_story_render_sections", [])
    )


def test_followup_promotion_drops_sentinel_from_existing_section_plan():
    from vnflight.handlers import (
        _merge_newer_render,
        render_tool_result_text,
    )

    result = {
        "text": "(no new events)",
        "_story_render_sections": [{
            "channel": "text", "text": "(no new events)",
        }],
    }
    _merge_newer_render(result, {
        "text": "The successor scene arrives.",
    }, keep_story=True)

    rendered = render_tool_result_text(result)
    assert rendered == "The successor scene arrives."


def test_followup_promotion_joins_distinct_status_occurrences_in_order():
    from vnflight.handlers import _merge_newer_render

    result = {"status": "(stats updated: signal_strength: 60)"}
    _merge_newer_render(result, {
        "status": "[inventory updated] sealed drive",
    }, keep_story=True)

    assert result["status"].splitlines() == [
        "(stats updated: signal_strength: 60)",
        "[inventory updated] sealed drive",
    ]


def test_terminal_failure_preserves_formatted_status_occurrence():
    from vnflight.handlers import _apply_transaction_to_output

    result = {"status": "(stats updated: time_remaining: 280)"}
    _apply_transaction_to_output(result, {
        "transaction_state": "failed",
        "pending": False,
        "error": "No matching interaction.",
    })

    assert result["status"] == "(stats updated: time_remaining: 280)"


def test_followup_promotion_preserves_and_merges_structured_status():
    from vnflight.handlers import _merge_newer_render

    result = {"status": {
        "stats": [{"stat": "signal_strength", "value": 80, "delta": -10}],
        "inventory": ["old drive"],
        "resolved": [{"label": "Inspect", "by": "agent"}],
    }}
    _merge_newer_render(result, {"status": {
        "stats": [
            {"stat": "signal_strength", "value": 60, "delta": -20},
            {"stat": "aria_integrity", "value": 90},
        ],
        "inventory": ["sealed drive"],
        "resolved": [{"label": "Leave", "by": "agent"}],
    }}, keep_story=True)

    assert result["status"] == {
        "stats": [
            {"stat": "signal_strength", "value": 60, "delta": -20},
            {"stat": "aria_integrity", "value": 90},
        ],
        "inventory": ["sealed drive"],
        "resolved": [
            {"label": "Inspect", "by": "agent"},
            {"label": "Leave", "by": "agent"},
        ],
    }


@pytest.mark.parametrize('text', [False, True])
def test_identical_status_replay_is_not_double_counted(text):
    from vnflight.handlers import _merge_newer_render

    status = {"stats": [
        {"stat": "time_remaining", "value": 280, "delta": -20},
    ]}
    if text:
        status = '(stats updated: time_remaining: 280 (-20))'
    result = {"status": status}
    _merge_newer_render(result, {"status": status}, keep_story=True)

    assert result["status"] == status


def test_partial_structured_status_replay_does_not_double_count_overlap():
    from vnflight.handlers import _merge_newer_render

    time_entry = {
        "stat": "time_remaining", "value": 280, "delta": -20,
    }
    result = {"status": {"stats": [time_entry]}}
    _merge_newer_render(result, {"status": {"stats": [
        time_entry,
        {"stat": "aria_integrity", "value": 90, "delta": -10},
    ]}}, keep_story=True)

    assert result["status"]["stats"] == [
        time_entry,
        {"stat": "aria_integrity", "value": 90, "delta": -10},
    ]


def test_overlapping_same_stat_windows_use_latest_aggregate():
    from vnflight.handlers import _merge_newer_render

    result = {"status": {"stats": [
        {"stat": "time_remaining", "value": 280, "delta": -20},
    ]}}
    _merge_newer_render(result, {"status": {"stats": [
        {"stat": "time_remaining", "value": 270, "delta": -20},
    ]}}, keep_story=True)

    assert result["status"]["stats"] == [
        {"stat": "time_remaining", "value": 270, "delta": -20},
    ]


def test_terminal_failure_preserves_structured_status_without_crashing():
    from vnflight.handlers import _apply_transaction_to_output

    status = {"stats": [
        {"stat": "time_remaining", "value": 280, "delta": -20},
    ]}
    result = {"status": status}
    _apply_transaction_to_output(result, {
        "transaction_state": "failed",
        "pending": False,
        "error": "No matching interaction.",
    })

    assert result["status"] == status
    assert result["ok"] is False


def test_wait_after_action_is_a_rescrape_hint_not_a_story_entry():
    """The flag split.

    `_wait_after_action` means "the UI rebuilds after this click, re-scrape
    the frame".  It still routes the act through the wait path, but it is NOT
    "this is a Start-like story entry" -- reading it that way is what made an
    Echoes panel toggle wait out the whole act budget.  A mod that
    really means story flow says `_story_entry`, which the shim reports as
    `story_entry` on the act's command_result.
    """
    from vnflight import handlers

    result = {
        "resolved_as": "button",
        "label": "Done",
        "screen": "class_chooser",
        "action_names": ["function"],
        "wait_after_action": True,
    }

    assert handlers._button_action_uses_wait_path(result) is True
    assert handlers._button_action_is_story_entry(result) is False

    assert handlers._button_action_is_story_entry(
        dict(result, story_entry=True)) is True
    assert handlers._button_action_is_story_entry(
        {"resolved_as": "button", "label": "Start"}) is True


def test_story_entry_button_act_drains_transition_batches_to_decision(simulated_host_time):
    from vnflight.handlers import HandlerContext, handle_act

    class SequencedWaitClient(MockClient):
        def __init__(self):
            super().__init__()
            self._act_result = {
                "ok": True,
                "success": True,
                "resolved_as": "button",
                "interaction_type": "other",
                # an adapter marks the class-chooser Done
                # button `_story_entry` (the day plays out before the next
                # decision) as well as `_wait_after_action` (the UI rebuilds).
                "wait_after_action": True,
                "story_entry": True,
                "label": "Done",
                "screen": "class_chooser",
            }
            self._game_state = {"interactions": [{"id": "Done", "display_label": "Done",
                "source": "button", "type": "other", "screen": "class_chooser", "index": 1}]}
            self._wait_results = [
                MockWaitResult(
                    events=[
                        {
                            "type": "narration",
                            "text": "The carriage is attacked by bandits.",
                        }
                    ],
                    screen={
                        "type": "screen_content",
                        "screens": ["class_chooser"],
                        "buttons": [{"label": "Done", "screen": "class_chooser"}],
                    },
                ),
                MockWaitResult(events=[{"type": "show", "name": "death arrow"}]),
                MockWaitResult(
                    events=[
                        {
                            "type": "narration",
                            "text": "The wound turns into a fatal one.",
                        }
                    ],
                ),
                MockWaitResult(
                    screen={
                        "type": "screen_content",
                        "screens": ["end_menu_screen"],
                        "buttons": [
                            {"label": "Load Game", "screen": "end_menu_screen"},
                            {"label": "Quit", "screen": "end_menu_screen"},
                        ],
                    },
                ),
            ]

        def wait(self, timeout=60, **kw):
            self.calls.append(("wait", {"timeout": timeout, **kw}))
            if self._wait_results:
                return self._wait_results.pop(0)
            simulated_host_time.sleep(min(0.05, max(0.005, float(timeout))))
            return MockWaitResult()

    ctx = HandlerContext(client=SequencedWaitClient())

    result = handle_act(
        ctx,
        {
            "target": "Done",
            "wait": True,
            "timeout": 2.0,
            "_story_transition_idle_timeout": 0.01,
        },
    )

    assert "attacked by bandits" in result["text"]
    assert "fatal one" in result["text"]
    assert "Load Game" in result["buttons"]
    assert "Quit" in result["buttons"]
    assert "Done" not in result["buttons"]


def test_story_entry_keeps_early_overlay_rows_before_later_narration(simulated_host_time):
    """The Start drain must not rewrite text outside the sequence plan."""
    from vnflight.handlers import (
        HandlerContext,
        handle_act,
        render_tool_result_text,
    )

    class OpeningClient(MockClient):
        def __init__(self):
            super().__init__()
            self._game_state = {"interactions": [{"id": "Start", "display_label": "Start",
                "source": "button", "type": "other", "screen": "menu", "index": 1}]}
            self._act_result = {
                "ok": True,
                "success": True,
                "resolved_as": "button",
                "interaction_type": "other",
                "wait_after_action": True,
                "label": "Start",
                "screen": "menu",
            }
            self._wait_results = [
                MockWaitResult(events=[{
                    "type": "screen_content",
                    "_seq": 74,
                    "passive_overlay_snapshot": True,
                    "passive_overlay_delta": ["SYSTEM BOOT... OK"],
                    "overlay_texts": ["SYSTEM BOOT... OK"],
                    "overlay_texts_by_screen": {
                        "terminal": ["SYSTEM BOOT... OK"],
                    },
                    "overlay_screens": ["terminal"],
                    "overlay_generations": {"terminal": "1"},
                    "overlay_retained_screens": ["terminal"],
                }]),
                MockWaitResult(events=[{
                    "type": "narration",
                    "text": "The cursor blinks.",
                    "_seq": 113,
                }]),
                MockWaitResult(events=[{
                    "type": "narration",
                    "text": "Another night.",
                    "_seq": 125,
                }]),
                MockWaitResult(screen={
                    "type": "screen_content",
                    "screens": ["ending"],
                    "buttons": [{"label": "Continue", "screen": "ending"}],
                }),
            ]

        def wait(self, timeout=60, **kw):
            self.calls.append(("wait", {"timeout": timeout, **kw}))
            if self._wait_results:
                return self._wait_results.pop(0)
            simulated_host_time.sleep(min(0.05, max(0.005, float(timeout))))
            return MockWaitResult()

    result = handle_act(
        HandlerContext(client=OpeningClient()),
        {
            "target": "Start",
            "wait": True,
            "timeout": 2.0,
            "_story_transition_idle_timeout": 0.01,
        },
    )

    rendered = render_tool_result_text(result)
    assert rendered.index("SYSTEM BOOT... OK") < rendered.index(
        "The cursor blinks.")
    assert rendered.index("The cursor blinks.") < rendered.index(
        "Another night.")
    assert rendered.count("SYSTEM BOOT... OK") == 1
