"""Handler act recovery, successor binding, overlay underlay, and label-precedence tests."""
from vnflight import act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface

from credential_helpers import bound_act_command, scripted_credential

import threading
import time

import pytest
from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import ANY, patch
from vnflight.delivery_ownership import ActionDeliveryOwnership
from vnflight.presentation import presentation_snapshot
from vnflight import format as vnflight_format

from host_spec_helpers import (
    MockClient,
    MockWaitResult,
    ScriptedBridgeClient,
    _scraped_button_state,
    _script_button_states,
    _state_with_decision,
)
from handler_suite_helpers import (
    _MODAL_HUB_CHOICES,
    _MODAL_PANEL_ROWS,
    _last_wait_call,
    _menu_state,
    _modal_hub_pending,
    _modal_panel_game_state,
    _modal_panel_screen,
    _wait_kwargs,
    client,
    ctx,
    mock_credential_session,
)


class TestHandleAct:
    def test_join_story_text_preserves_unidentified_repeated_dialogue(self):
        from vnflight.handlers import _join_story_text

        previous = "Line one.\nLine two.\nLine three."
        new = "Line two.\nLine three.\nLine four."

        assert _join_story_text(previous, new) == (
            "Line one.\nLine two.\nLine three.\nLine two.\nLine three.\nLine four."
        )
        assert _join_story_text(previous, "") == previous
        assert _join_story_text("", new) == new

    def test_preserved_story_rejects_older_unprovenanced_co_terminal_snapshot(self):
        """A late state-history read must not replay the opening after an act."""
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        current_tail = (
            "On the next day, Elara sat down in the canteen.\n"
            "She did not notice when Marcus came in for coffee.\n"
            "[Dr. Chen] You look terrible. When did you last sleep?\n"
            "[Dr. Voss] Something happened on the night shift.\n"
            "Should I tell him?"
        )
        result = {
            "text": "The second signal decodes.\n" + current_tail,
            "_story_render_sections": [
                {
                    "channel": "text",
                    "text": "The second signal decodes.",
                    "occurrence_ids": ["source:200"],
                    "_bridge_seq": 200,
                },
                {
                    "channel": "text",
                    "text": current_tail,
                    "occurrence_ids": ["source:329"],
                    "_bridge_seq": 329,
                },
            ],
        }
        stale_snapshot = {
            "text": "The deep field sensors complete calibration.\n" + current_tail,
            "pending": "1. Tell him.\n2. Say nothing.",
            "_data": {
                "story": [{
                    "type": "narration",
                    "text": "The deep field sensors complete calibration.",
                }],
                "pending": {"type": "choice", "id": "canteen"},
            },
        }

        _merge_newer_render(result, stale_snapshot, keep_story=True)

        rendered = render_tool_result_text(result)
        assert rendered.count("The deep field sensors complete calibration.") == 0
        assert rendered.count("On the next day") == 1
        assert "1. Tell him." in rendered

    def test_preserved_story_rejects_sequenced_co_terminal_history_snapshot(self):
        """Transport sequence stamps do not make reconstructed history fresh."""
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        current_tail = (
            "On the next day, Elara sat down in the canteen.\n"
            "She did not notice when Marcus came in for coffee.\n"
            "[Dr. Chen] You look terrible. When did you last sleep?\n"
            "[Dr. Voss] Something happened on the night shift.\n"
            "Should I tell him?"
        )
        result = {
            "text": "The second signal decodes.\n" + current_tail,
            "_story_render_sections": [{
                "channel": "text",
                "text": "The second signal decodes.\n" + current_tail,
                "occurrence_ids": ["source:200"],
                "_bridge_seq": 200,
            }],
        }
        stale_snapshot = {
            "text": (
                "In twenty years of radio astronomy, I have never seen "
                "anything like this.\n" + current_tail
            ),
            "pending": "1. Tell him.\n2. Say nothing.",
            "_story_render_sections": [{
                "channel": "text",
                "text": (
                    "In twenty years of radio astronomy, I have never seen "
                    "anything like this.\n" + current_tail
                ),
                "occurrence_ids": ["source:330"],
                "_bridge_seq": 330,
            }],
            "_data": {
                "story": [{
                    "type": "narration",
                    "text": "In twenty years of radio astronomy...",
                    "_source_seq": 330,
                }],
                "pending": {"type": "choice", "id": "canteen"},
            },
        }

        _merge_newer_render(result, stale_snapshot, keep_story=True)

        rendered = render_tool_result_text(result)
        assert "In twenty years" not in rendered
        assert rendered.count("On the next day") == 1
        assert "1. Tell him." in rendered

    def test_no_active_choice_error_does_not_claim_changed_scene(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "success": False,
            "error": "No active choice request for choice resolution",
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The scene moves on."}],
            pending={
                "type": "choice_request",
                "id": "next-step",
                "choices": ["Continue onward."],
            },
        )
        old_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "old-step",
                "choices": ["I ask the guards to open the gate."],
            },
        }
        nav_only_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Inventory", "screen": "quick_menu"},
                    {"label": "Settings", "screen": "quick_menu"},
                ],
            },
        }
        live_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "next-step",
                "choices": ["Continue onward."],
            },
        }
        states = [old_state, old_state, nav_only_state, nav_only_state]

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            if states:
                return states.pop(0)
            if any(name == "wait" for name, _ in ctx.client.calls):
                # Recovery wait served its pending; /state carries the
                # same live request from here on.
                return dict(live_state)
            return nav_only_state

        ctx.client._state = old_state  # The menu already shown to this fixture caller.
        ctx.client.state = delayed_state

        result = handle_act(ctx, {
            "target": "1", "wait": True, "timeout": 1,
            "result_timeout": 5,
        })

        assert result["success"] is False
        assert not result.get("_recovered_after_advance")
        assert "No active choice request" in result["error"]
        assert "The scene moves on" not in result.get("text", "")

    def test_focus_list_continue_no_active_choice_recovers_as_autoadvance(
        self,
        ctx,
        monkeypatch,
    ):
        from vnflight import handlers
        from vnflight.handlers import handle_act

        ctx.client._act_result = {
            "success": False,
            "error": "No active choice request for choice resolution",
        }
        ctx.client._state = {
            "status": "screen_actions",
            "game_state": {
                "screen_buttons": [
                    {
                        "label": "[End this.]",
                        "screen": "_focus_list",
                        "actions": ["Return"],
                        "category": "choices",
                        "index": 1,
                    },
                ],
                "interactions": [
                    {
                        "source": "button",
                        "type": "choice",
                        "category": "choices",
                        "index": 1,
                        "display_label": "[End this.]",
                        "screen": "_focus_list",
                        "action_names": ["Return"],
                    },
                ],
            },
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The loop ends."}],
        )
        monkeypatch.setattr(
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            lambda *args, **kwargs: None,
        )

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert result["success"] is False
        assert not result.get("_recovered_after_advance")
        assert "No active choice request" in result["error"]
        assert "The loop ends" not in result.get("text", "")
        assert any(name == "act" for name, _call in ctx.client.action_calls)

    def test_choice_wait_polls_state_when_wait_keeps_pre_action_pending(self, ctx):
        from vnflight.handlers import handle_act
        old_pending = {
            "type": "choice_request",
            "id": "old-step",
            "choices": ["See you soon."],
        }
        new_pending = {
            "type": "choice_request",
            "id": "new-step",
            "choices": ["I go to the main square.", "I head to Bion."],
        }
        old_state = {
            "status": "waiting_for_input",
            "pending_request": old_pending,
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": new_pending,
        }
        ctx.client._state = old_state
        states = [old_state, new_state]
        submitted = [False]
        original_act = ctx.client.act
        def submit(*args, **kwargs):
            submitted[0] = True
            return original_act(*args, **kwargs)
        ctx.client.act = submit

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            return (states.pop(0) if states else new_state) if submitted[0] else old_state

        ctx.client.state = delayed_state
        ctx.client._wait_result = MockWaitResult(events=[], pending=old_pending)
        ctx.client._game_state = {"_seq": 1}

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 2})

        assert "I go to the main square" in result["pending"]
        assert "See you soon" not in result["pending"]
        assert "scene unchanged" not in result.get("text", "")

    def test_transient_error_does_not_recover_unchanged_state(self, ctx):
        from vnflight.handlers import handle_act
        pending = {
            "type": "choice_request",
            "id": "old-step",
            "choices": ["Only real choice."],
        }
        ctx.client._act_result = {
            "success": False,
            "error": "No interaction matching u'Bad target'.",
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=pending)
        old_state = {
            "status": "waiting_for_input",
            "pending_request": pending,
        }
        ctx.client._state = old_state

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 1})

        assert result["success"] is False
        assert result["error"].startswith("No interaction matching")
        assert "_recovered_after_advance" not in result

    def test_unknown_string_target_does_not_recover_current_state(self, ctx):
        from vnflight.handlers import handle_act
        pending = {
            "type": "choice_request",
            "id": "rohan",
            "choices": [
                "“I’m still looking for a seat.”",
                "I walk away.",
            ],
        }
        current_state = {
            "status": "waiting_for_input",
            "pending_request": pending,
        }
        ctx.client._act_result = {
            "success": False,
            "error": "No interaction matching u'Nell'.",
        }
        ctx.client._state = current_state
        ctx.client._wait_result = MockWaitResult(events=[], pending=pending)

        result = handle_act(ctx, {"target": "Nell", "wait": True, "timeout": 1})

        assert result["success"] is False
        assert result['reason'] == 'target_not_visible'
        assert not any(name == 'act' for name, _ in ctx.client.action_calls)
        assert "_recovered_after_advance" not in result
        assert "pending" not in result

    def test_act_with_no_pending_fails_explicitly_instead_of_quiet_prompt(
        self, ctx,
    ):
        """`act N` before any choice arrived used to be rewritten into a
        quiet success showing the just-arrived prompt — runner retry logic
        saw exit 0 / success and never re-submitted (silent-act-failure)."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "success": False,
            "error": "No active choice request for choice resolution",
        }
        # Pre-act state: game still advancing, nothing actionable at all.
        ctx.client._state = {"status": "running"}
        # The prompt that arrives moments later (what the old rescue path
        # returned as a success).
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The scene settles."}],
            pending={
                "type": "choice_request",
                "id": "arrived-later",
                "choices": ["First real choice."],
            },
        )

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 1})

        assert not result.get("success")
        assert "Did not act" in result["error"]
        # With the numeric snapshot contract the refusal now happens
        # BEFORE the shim ever sees the act (nothing was numbered), so
        # the shim cannot resolve the raw number against its live focus
        # list at all.
        assert "nothing is numbered" in result["error"]
        assert result["_nothing_numbered_at_act"] is True
        assert "_recovered_after_advance" not in result
        assert ctx.client.action_calls.count(("act", 1)) == 0

    def test_act_with_no_pending_string_target_fails_explicitly(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "success": False,
            "error": "No interaction matching u'Continue'.",
        }
        ctx.client._state = {"status": "running"}
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "Moments later."}],
            pending={
                "type": "choice_request",
                "id": "arrived-later",
                "choices": ["Continue onward."],
            },
        )

        result = handle_act(ctx, {"target": "Continue", "wait": True, "timeout": 1})

        assert result.get("success") is False
        assert "Did not act" in result["error"]
        assert result['_target_not_visible_at_act'] is True
        assert not any(name == 'act' for name, _ in ctx.client.action_calls)

    def test_bracketed_continue_cannot_act_on_an_empty_surface(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {'status': 'running'}
        # A later menu is queued, but a decorative label cannot bypass the
        # same visibility rule used for every other stale label act.
        ctx.client._wait_result = MockWaitResult(
            events=[{'type': 'narration', 'text': 'The scene already moved.'}],
            pending={'type': 'choice_request', 'id': 'next',
                     'choices': ['A real next choice.']})
        result = handle_act(ctx, {'target': '[End this.]', 'wait': True})
        assert result['success'] is False
        assert result['reason'] == 'target_not_visible'
        assert 'pending' not in result and '_recovered_after_advance' not in result
        assert not any(name in ('act', 'wait') for name, _ in ctx.client.calls)

    def test_numeric_continue_target_can_recover_after_autoadvance(self, ctx):
        from vnflight.handlers import handle_act
        # The agent previously saw a numbered single-continue prompt, but
        # by the time act(1) arrives the shim has already auto-resolved it.
        ctx.client.last_request_id = "auto-continue"
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The scene already moved."}],
            pending={
                "type": "choice_request",
                "id": "next",
                "choices": ["A real next choice."],
            },
        )

        def live_state():
            ctx.client.calls.append(("state", {}))
            if any(name == "wait" for name, _ in ctx.client.calls):
                return {
                    "status": "waiting_for_input",
                    "pending_request": {
                        "type": "choice_request",
                        "id": "next",
                        "choices": ["A real next choice."],
                    },
                }
            return {"status": "running"}

        ctx.client.state = live_state
        ctx.client._state = {"status": "running"}

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert result["success"] is False
        assert result["error"]
        assert result["_recovered_after_advance"] is True
        assert result["_numeric_autoadvance_race"] is True
        assert "No active choice request" in result["_original_error"]
        assert "The scene already moved" in result["text"]
        assert "A real next choice" in result["pending"]
        # Do not forward a raw number to the shim while narration is live; it
        # might hit an unrelated focus-list/nav button.
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_act_no_pending_gate_spares_races_with_visible_choices(self, ctx):
        """A visible pre-act choice permits submission, not invented success
        when the menu changes before execution."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "success": False,
            "error": "No active choice request for choice resolution",
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The scene moves on."}],
            pending={
                "type": "choice_request",
                "id": "next-step",
                "choices": ["Continue onward."],
            },
        )
        old_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "old-step",
                "choices": ["A visible choice."],
            },
        }
        nav_only_state = {"status": "running"}
        states = [old_state, old_state, nav_only_state, nav_only_state]

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            return states.pop(0) if states else nav_only_state

        ctx.client._state = old_state  # The menu already shown to this fixture caller.
        ctx.client.state = delayed_state

        result = handle_act(ctx, {
            "target": "1", "wait": True, "timeout": 1,
            "result_timeout": 5,
        })

        assert result["success"] is False
        assert not result.get("_recovered_after_advance")
        assert "_no_pending_at_act" not in result
        assert "No active choice request" in result["error"]

    def test_numeric_act_mid_narration_never_reaches_live_focus_list(self, ctx):
        """Live-observed failure: `act 1` during Echoes intro narration
        SUCCEEDED shim-side by resolving the raw index against the live
        focus list (dynamic value_map picked a newly-sensitive nav
        button).  Nothing was numbered in the rendered snapshot, so the
        number is not a reply to anything — refuse before the shim can
        click the wrong thing."""
        from vnflight.handlers import handle_act
        # The shim WOULD happily resolve the raw number:
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "label": "Back",
            "screen": "_focus_list",
        }
        # Rendered snapshot: pure narration, nothing numbered.
        ctx.client._state = {"status": "running"}

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert not result.get("success") and not result.get("ok")
        assert "nothing is numbered" in result["error"]
        assert result["_nothing_numbered_at_act"] is True
        # The raw number never reaches the shim.
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_numeric_act_on_button_only_screen_resolves_via_snapshot(self, ctx):
        """Map screens / sidebar states without a pending choice must stay
        numerically actable — the number resolves through the rendered
        snapshot to the concrete button label, never as a raw index."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        ctx.client._state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Cooper's Mill", "screen": "map",
                     "actions": ["Jump"]},
                    {"label": "East Pier", "screen": "map",
                     "actions": ["Jump"]},
                ],
            },
        }

        result = handle_act(ctx, {"target": "2", "wait": False})

        assert result.get("ok") is True
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == ["East Pier"]  # label, not the raw index

    def test_label_act_mid_narration_stays_valid(self, ctx):
        """The responsive-UI escape hatch: acting by label while narration
        runs (Save/History/etc.) must keep working."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "label": "Save",
            "screen": "quick_menu",
            "interaction_type": "other",
        }
        ctx.client._state = _scraped_button_state({'status': 'running',
            'screen': {'buttons': [{'label': 'Save', 'screen': 'quick_menu'}]}})

        result = handle_act(ctx, {"target": "Save", "wait": False})

        assert result.get("ok") is True
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == ["Save"]

    def test_numeric_choice_act_with_matching_read_id_unaffected(self, ctx):
        """Normal flow: the caller read menu Y (last_request_id == Y) and
        replies numerically — forwarded to the shim as an index reply."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 2}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-y",
                "choices": ["Go left", "Go right"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Go left", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Go right", "disabled": False},
                ],
            },
        }
        ctx.client.last_request_id = "menu-y"

        result = handle_act(ctx, {"target": "2", "wait": False})

        assert result.get("ok") is True
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == [2]

    def test_numeric_choice_act_refused_when_menu_replaced_since_read(self, ctx):
        """Staleness binding: the caller last rendered menu X, but the
        pending request is now menu Y — index N of Y may be a completely
        different choice, so the reply must be refused, not delivered."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 1}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-y",
                "choices": ["Attack the guard", "Run away"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Attack the guard", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Run away", "disabled": False},
                ],
            },
        }
        # The caller's last rendered output was a DIFFERENT menu.
        ctx.client.last_request_id = "menu-x"

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert not result.get("success") and not result.get("ok")
        assert "state changed since you last looked" in result["error"]
        assert result["_stale_numeric_act"] is True
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_numeric_choice_act_allowed_without_read_binding(self, ctx):
        """No prior read (last_request_id None) means no binding to
        enforce — blind numeric acts on a live menu keep working."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 1}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-y",
                "choices": ["Go left", "Go right"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Go left", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Go right", "disabled": False},
                ],
            },
        }
        ctx.client.last_request_id = None

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == [1]

    def test_numeric_act_allowed_when_only_the_request_id_rotated(
        self, ctx,
    ):
        """A changed id is not a changed decision.

        A recorded act was refused with "the numbered choices were
        replaced" while the refusal's own stale_details showed
        rendered_choices == current_choices, five labels in the same order.
        With no snapshot to compare, the numbered list IS the visible
        surface, and an identical list is a re-registration.  The act binds
        against the current snapshot, so index N resolves through the live
        menu's own value map."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 1}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-rotated",
                "choices": ["Investigate the signal", "Ignore it"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Investigate the signal", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Ignore it", "disabled": False},
                ],
            },
        }
        # Caller last rendered the SAME options under a different request id.
        ctx.client.last_request_id = "menu-original"
        ctx.client.last_choices = ["Investigate the signal", "Ignore it"]

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True, result
        assert not result.get("_stale_numeric_act")
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == [1]

    def test_numeric_act_allows_identical_natural_reregistration(self, ctx):
        """A stable menu may get a fresh request id while narration lands."""
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import handle_act

        old_state = {
            "pending_request": {
                "type": "choice_request", "id": "menu-original",
                "choices": ["Wait", "Leave"],
            },
            "game_state": {
                "interactions": [
                    {"id": "choice:wait", "source": "choice", "index": 1,
                     "display_label": "Wait", "action_strs": ["Return('wait')"]},
                    {"id": "choice:leave", "source": "choice", "index": 2,
                     "display_label": "Leave", "action_strs": ["Return('leave')"]},
                    {"id": "screen:kit", "source": "button", "index": 3,
                     "display_label": "KIT", "action_strs": ["Show('kit')"]},
                ],
                "screen_buttons": [
                    {"label": "KIT", "screen": "kit",
                     "action_strs": ["Show('kit')"]},
                ],
            },
        }
        ctx.client._state = dict(old_state)
        ctx.client._state["pending_request"] = dict(old_state["pending_request"])
        ctx.client._state["pending_request"]["id"] = "menu-reregistered"
        ctx.client.last_request_id = "menu-original"
        ctx.client.last_choices = ["Wait", "Leave"]
        ctx.client.last_actionable_snapshot = actionable_state_snapshot(old_state)
        ctx.client._act_result = {"ok": True, "chosen": 1}

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True
        assert [t for name, t in ctx.client.action_calls if name == "act"] == [1]

    def test_numeric_act_rejects_reregistration_missing_live_button(self, ctx):
        """Equal labels are insufficient when a stale render lost controls."""
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import handle_act

        old_state = {
            "pending_request": {
                "type": "choice_request", "id": "menu-original",
                "choices": ["Wait", "Leave"],
            },
            "game_state": {
                "interactions": [
                    {"id": "choice:wait", "source": "choice", "index": 1,
                     "display_label": "Wait", "action_strs": ["Return('wait')"]},
                    {"id": "choice:leave", "source": "choice", "index": 2,
                     "display_label": "Leave", "action_strs": ["Return('leave')"]},
                    {"id": "screen:kit", "source": "button", "index": 3,
                     "display_label": "KIT", "action_strs": ["Show('kit')"]},
                ],
                "screen_buttons": [
                    {"label": "KIT", "screen": "kit",
                     "action_strs": ["Show('kit')"]},
                ],
            },
        }
        ctx.client._state = {
            "pending_request": {
                "type": "choice_request", "id": "menu-reregistered",
                "choices": ["Wait", "Leave"],
            },
            "game_state": {
                "interactions": old_state["game_state"]["interactions"][:2],
            },
        }
        ctx.client.last_request_id = "menu-original"
        ctx.client.last_choices = ["Wait", "Leave"]
        ctx.client.last_actionable_snapshot = actionable_state_snapshot(old_state)

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("_stale_numeric_act") is True
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_numeric_act_allows_an_identical_snapshot_without_action_ids(
        self, ctx,
    ):
        """An identical actionable surface is enough, ids or no ids.

        This used to fail closed on missing ``action_strs``.  Nothing on the
        rendered surface moved here -- same request choices, same interaction
        rows, same other buttons -- so refusing told the agent its numbering
        had been replaced when it had not.  The stricter
        arm is kept where it can actually discriminate: a snapshot that
        DIFFERS still refuses, even under equal labels."""
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import handle_act

        old_state = {
            "pending_request": {
                "type": "choice_request", "id": "menu-original",
                "choices": ["Continue", "Leave"],
            },
            "game_state": {"interactions": [
                {"source": "choice", "type": "choice", "index": 1,
                 "display_label": "Continue", "disabled": False},
                {"source": "choice", "type": "choice", "index": 2,
                 "display_label": "Leave", "disabled": False},
                {"source": "button", "type": "other", "index": 3,
                 "display_label": "KIT", "disabled": False,
                 "action_strs": ["Show('kit')"]},
            ]},
        }
        ctx.client._state = {
            "pending_request": {
                "type": "choice_request", "id": "menu-reregistered",
                "choices": ["Continue", "Leave"],
            },
            "game_state": old_state["game_state"],
        }
        ctx.client.last_request_id = "menu-original"
        ctx.client.last_choices = ["Continue", "Leave"]
        ctx.client.last_actionable_snapshot = actionable_state_snapshot(old_state)

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True, result
        assert not result.get("_stale_numeric_act")

    def test_numeric_act_allowed_for_explicit_same_content_resync(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 1}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-rotated",
                "reissued_from_request_id": "menu-original",
                "choices": ["Investigate the signal", "Ignore it"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Investigate the signal", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Ignore it", "disabled": False},
                ],
            },
        }
        ctx.client.last_request_id = "menu-original"
        ctx.client.last_choices = ["Investigate the signal", "Ignore it"]

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True
        assert not result.get("_stale_numeric_act")
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == [1]

    def test_numeric_act_allowed_after_two_same_content_resyncs(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 1}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-resync-2",
                "reissued_from_request_id": "menu-resync-1",
                "reissue_root_request_id": "menu-original",
                "choices": ["Investigate the signal", "Ignore it"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Investigate the signal", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Ignore it", "disabled": False},
                ],
            },
        }
        ctx.client.last_request_id = "menu-original"
        ctx.client.last_choices = ["Investigate the signal", "Ignore it"]

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True
        assert not result.get("_stale_numeric_act")
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == [1]

    def test_numeric_act_refused_when_the_menu_shrank_under_the_same_labels(
        self, ctx,
    ):
        """Fail-closed on count as well as content: a shorter successor menu
        renumbers everything below the row that vanished."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 2}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-new",
                "choices": ["Open the door"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Open the door", "disabled": False},
                ],
            },
        }
        ctx.client.last_request_id = "menu-old"
        ctx.client.last_choices = ["Open the door", "Wait quietly"]

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert not result.get("success") and not result.get("ok")
        assert result["_stale_numeric_act"] is True
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_numeric_act_refused_when_rotated_choices_actually_changed(self, ctx):
        """Content drift is still refused: the id rotated AND the numbered
        options changed, so index N of the new menu is a different choice."""
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "chosen": 1}
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "menu-new",
                "choices": ["Attack the guard", "Run away"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Attack the guard", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Run away", "disabled": False},
                ],
            },
        }
        # Caller last saw a genuinely different menu.
        ctx.client.last_request_id = "menu-old"
        ctx.client.last_choices = ["Open the door", "Wait quietly"]

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert not result.get("success") and not result.get("ok")
        assert "state changed since you last looked" in result["error"]
        assert result["_stale_numeric_act"] is True
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_act_does_not_retry_transport_timeout_when_pending_cleared(self, ctx):
        """If the pending changed/cleared after a transport timeout, the act
        may actually have landed — do NOT resubmit (avoid a double-act)."""
        from vnflight.handlers import handle_act, HandlerContext

        class TransportTimeoutClient(MockClient):
            def act(self, target, _nonce=None):
                self.calls.append(("act", target))
                self._state = {'status': 'running', 'pending_request': None,
                               'game_state': {'interactions': []}}
                return {"ok": False, "error": "Connection failed: timed out"}

        client = TransportTimeoutClient()
        # Preflight sees the menu. Only the lost send clears it.
        client._state = _menu_state('Investigate the signal', 'Ignore it')
        client._state['pending_request']['id'] = 'menu-live'
        client.last_request_id = "menu-live"
        client.last_choices = ["Investigate the signal", "Ignore it"]
        c = HandlerContext(client=client)

        # target by label so the numeric staleness path is not involved.
        result = handle_act(
            c, {"target": "Investigate the signal", "wait": False})

        assert not result.get("ok")
        acted = [t for name, t in client.action_calls if name == "act"]
        assert len(acted) == 1  # no automatic resubmit

    def test_transport_retry_reuses_the_original_nonce(self):
        """The transport-timeout retry must carry the SAME idempotency nonce
        as the original attempt so the bridge dedups the replay instead of
        double-acting.  Drives a real BridgeClient through handle_act with the
        transport mocked to fail once then succeed; captures both POST
        /command bodies and asserts their nonces are identical."""
        from vnflight.client import BridgeClient
        from vnflight.handlers import handle_act, HandlerContext

        menu_state = {
            "status": "waiting_for_input",
            "event_counter": 5,
            "pending_request": {
                "type": "choice_request",
                "id": "menu-live",
                "choices": ["A", "B"],
            },
            "game_state": {
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "A", "disabled": False},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "B", "disabled": False},
                ],
            },
        }

        class CaptureClient(BridgeClient):
            def __init__(self):
                super().__init__(bridge_url="http://127.0.0.1:18385")
                self.slot_prefix = "/1"
                self.last_request_id = "menu-live"
                self.last_choices = ["A", "B"]
                self.command_bodies = []
                self._command_posts = 0

            def _post(self, path, data, timeout=5.0):
                if path == "/command":
                    self.command_bodies.append(data)
                    self._command_posts += 1
                    if self._command_posts == 1:
                        # First POST: transport failure, no response reached
                        # the bridge (the click did NOT land).
                        return 0, {"error": "Connection failed: timed out"}
                    return 200, {"status": "accepted",
                                 "message": "Command 'act' submitted."}
                return 200, {}

            def _get(self, path, params=None, timeout=5.0):
                if path.endswith("/screen"):
                    return 200, {"screen": None}
                if path.endswith("/game_state"):
                    return 200, _state_with_decision(menu_state)
                if path.endswith("/pending"):
                    return 200, {"pending": menu_state["pending_request"]}
                if path.endswith("/transcript"):
                    return 200, {"transcript": []}
                return 200, _state_with_decision(menu_state)

            def _wait_command_result(self, command, timeout=3.0, **kwargs):
                if command == "act":
                    return {"ok": True, "resolved_as": "choice", "chosen": 1}
                return None

        client = CaptureClient()
        ctx = HandlerContext(client=client)
        from vnflight.handlers import handle_state
        assert "A" in str(handle_state(ctx, {}))

        result = handle_act(ctx, {
            "target": "1",
            "wait": False,
            "_mcp_server_instance_id": "server-transport",
            "_mcp_call_id": "call-transport",
            "_mcp_original_target": "1",
        })

        assert result.get("_retried_after_transport_timeout") is True
        # Two POST /command bodies: the failed original and the resubmit.
        assert len(client.command_bodies) == 2
        first_nonce = client.command_bodies[0].get("nonce")
        retry_nonce = client.command_bodies[1].get("nonce")
        assert first_nonce  # a nonce was minted for the original act
        assert retry_nonce == first_nonce  # retry REUSES it (dedup key)
        assert client.command_bodies[0]["_invocation"] == {
            "server_instance_id": "server-transport",
            "call_id": "call-transport",
            "original_target": "1",
            "attempt_kind": "initial",
        }
        assert client.command_bodies[1]["_invocation"] == {
            "server_instance_id": "server-transport",
            "call_id": "call-transport",
            "original_target": "1",
            "attempt_kind": "initial",
        }

    def test_short_string_target_requires_exact_visible_match(self):
        from vnflight.handlers import _target_was_visible_before_act

        rendered = {
            "_data": {
                "pending": {
                    "choices": ["Inventory", "I"],
                },
            },
        }

        assert _target_was_visible_before_act("n", rendered) is False
        assert _target_was_visible_before_act("I", rendered) is True
        assert _target_was_visible_before_act("Inv", rendered) is False
        assert _target_was_visible_before_act("Inve", rendered) is True

    def test_button_story_with_stale_buttons_prefers_current_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        stale_map_buttons = [
            {
                "label": "Cooper's Mill",
                "screen": "map",
                "actions": ["Jump"],
            },
            {
                "label": "East Pier",
                "screen": "map",
                "actions": ["Jump"],
            },
        ]
        map_state = {
            "status": "running",
            "screen": {
                "buttons": stale_map_buttons,
            },
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "coopers-mill",
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
            },
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "You arrive at the village."}],
            pending=None,
            screen={"buttons": stale_map_buttons},
        )
        states = [map_state, map_state, map_state, new_state, new_state]

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            return states.pop(0) if states else new_state

        ctx.client._state = map_state  # The menu already shown to this fixture caller.
        ctx.client.state = delayed_state

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert "I go to the main square" in result["pending"]
        assert "Cooper's Mill" not in result.get("buttons", "")
        # The stale BUTTON SHELL is what must be replaced by the current
        # pending — the arrival narration the action produced is script
        # output and is kept.  (This assertion used to require the narration
        # to disappear, which is the same drop that ate Echoes' map-travel
        # scenes; only the screen scrape may be discarded here.)
        assert result.get("text", "").count("You arrive at the village") == 1

    def test_map_button_story_with_stale_state_drains_followup_wait(self, ctx, monkeypatch):
        from vnflight import handlers
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
            "screen": "map_display",
            "label": "↓ [map: Cooper's Mill — 30m]",
        }
        stale_map_buttons = [
            {
                "label": "Cooper's Mill",
                "screen": "map",
                "actions": ["Jump"],
            },
            {
                "label": "East Pier",
                "screen": "map",
                "actions": ["Jump"],
            },
        ]
        map_state = {
            "status": "running",
            "screen": {
                "buttons": stale_map_buttons,
            },
        }
        stale_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "western-crossroads",
                "choices": [
                    "I approach the western signpost.",
                    "I search the area.",
                ],
            },
        }
        new_pending = {
            "type": "choice_request",
            "id": "coopers-mill",
            "choices": [
                "I go to the main square.",
                "I go to Elpis, the druidess.",
            ],
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": new_pending,
        }
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "You ride south."}],
                pending=None,
                screen={"buttons": stale_map_buttons},
            ),
            MockWaitResult(
                events=[{"type": "narration", "text": "You arrive at the village."}],
                pending=new_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            return wait_results.pop(0)

        states = [map_state, map_state, stale_state, new_state]

        def stale_rendered_state_change(*args, **kwargs):
            return handlers.handle_state(ctx, {"brief": False})

        ctx.client.wait = delayed_wait
        _script_button_states(ctx.client, *states)
        monkeypatch.setattr(
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            stale_rendered_state_change,
        )

        result = handlers.handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 2
        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_button_story_with_same_pending_prefers_current_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        old_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "western-crossroads",
                "choices": [
                    "I approach the western signpost.",
                    "I search the area.",
                ],
            },
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "coopers-mill",
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
            },
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "You arrive at the village."}],
            pending=old_state["pending_request"],
        )
        states = [old_state, old_state, old_state, new_state, new_state]

        _script_button_states(ctx.client, dict(old_state, screen={'buttons': [
            {'label': 'Travel', 'screen': 'quick_menu'}]}), *states[1:])

        result = handle_act(ctx, {"target": "Travel", "wait": True})

        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_button_story_from_overlay_pending_prefers_current_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "interaction_type": "other",
        }
        map_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Cooper's Mill", "screen": "map", "actions": ["Jump"]},
                    {"label": "East Pier", "screen": "map", "actions": ["Jump"]},
                ],
            },
        }
        stale_pending = {
            "type": "choice_request",
            "id": "western-crossroads",
            "choices": [
                "I approach the western signpost.",
                "I search the area.",
            ],
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "coopers-mill",
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
            },
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "You arrive at the village."}],
            pending=stale_pending,
        )
        states = [map_state, map_state, map_state, new_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_button_overlay_pending_without_story_prefers_current_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "interaction_type": "other",
        }
        map_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Cooper's Mill", "screen": "map", "actions": ["Jump"]},
                    {"label": "East Pier", "screen": "map", "actions": ["Jump"]},
                ],
            },
        }
        stale_pending = {
            "type": "choice_request",
            "id": "western-crossroads",
            "choices": [
                "I approach the western signpost.",
                "I search the area.",
            ],
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "coopers-mill",
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
            },
        }
        ctx.client._wait_result = MockWaitResult(
            events=[],
            pending=stale_pending,
        )
        states = [map_state, map_state, map_state, new_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_button_overlay_pending_drains_followup_wait_when_state_stays_stale(
        self, ctx, simulated_story_time
    ):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        map_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Cooper's Mill", "screen": "map", "actions": ["Jump"]},
                    {"label": "East Pier", "screen": "map", "actions": ["Jump"]},
                ],
            },
        }
        stale_pending = {
            "type": "choice_request",
            "id": "western-crossroads",
            "choices": [
                "I approach the western signpost.",
                "I search the area.",
            ],
        }
        new_pending = {
            "type": "choice_request",
            "id": "coopers-mill",
            "choices": [
                "I go to the main square.",
                "I go to Elpis, the druidess.",
            ],
        }
        stale_state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": new_pending,
        }
        wait_results = [
            MockWaitResult(events=[], pending=stale_pending),
            MockWaitResult(
                events=[{"type": "narration", "text": "You arrive at the village."}],
                pending=new_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            reply = wait_results.pop(0)
            if reply.pending is new_pending:
                _script_button_states(ctx.client, new_state)
            return reply

        # The second wait delivers the destination. Polling state, however
        # often, can only see the stale menu until then.
        ctx.client.wait = delayed_wait
        _script_button_states(ctx.client, map_state, map_state, stale_state)

        result = handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 2
        assert wait_calls[1][1]["min_wait"] == 1
        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_map_button_drains_followup_wait_when_pre_state_is_stale_pending(self, ctx, monkeypatch):
        from vnflight import handlers
        stale_pending = {
            "type": "choice_request",
            "id": "western-crossroads",
            "choices": [
                "I approach the western signpost.",
                "I search the area.",
            ],
        }
        new_pending = {
            "type": "choice_request",
            "id": "coopers-mill",
            "choices": [
                "I go to the main square.",
                "I go to Elpis, the druidess.",
            ],
        }
        stale_state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": new_pending,
        }
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
            "screen": "map_display",
            "label": "↓ [map: Cooper's Mill — 30m]",
        }
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "You ride south."}],
                pending=stale_pending,
            ),
            MockWaitResult(
                events=[{"type": "narration", "text": "You arrive at the village."}],
                pending=new_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            return wait_results.pop(0)

        states = [stale_state, stale_state, stale_state, stale_state, new_state]

        def stale_rendered_state_change(*args, **kwargs):
            return handlers.handle_state(ctx, {"brief": False})

        ctx.client.wait = delayed_wait
        _script_button_states(ctx.client, dict(stale_state, screen={'buttons': [
            {'label': "Cooper's Mill", 'screen': 'map_display'}]}), *states[1:])
        monkeypatch.setattr(
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            stale_rendered_state_change,
        )

        result = handlers.handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 2
        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_map_button_uses_shared_stale_pending_drain(self, ctx, monkeypatch):
        from vnflight import handlers

        stale_pending = {
            "type": "choice_request",
            "id": "western-crossroads",
            "choices": [
                "I approach the western signpost.",
                "I search the area.",
            ],
        }
        new_pending = {
            "type": "choice_request",
            "id": "coopers-mill",
            "choices": [
                "I go to the main square.",
                "I go to Elpis, the druidess.",
            ],
        }
        stale_state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": new_pending,
        }
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
            "screen": "map_display",
            "label": "[map: Cooper's Mill]",
        }
        drained = {"value": False}
        wait_calls = {"count": 0}

        def wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            wait_calls["count"] += 1
            if wait_calls["count"] == 1:
                return MockWaitResult(
                    events=[],
                    pending=stale_pending,
                )
            events = ctx.client._prefetched_events
            ctx.client._prefetched_events = []
            return MockWaitResult(
                events=events,
                pending=getattr(ctx.client, "_last_poll_pending", None),
            )

        def poll(timeout=0):
            ctx.client.calls.append(("poll", timeout))
            drained["value"] = True
            return [
                {"type": "narration", "text": "You ride south."},
                {
                    "type": "choice_request",
                    "id": "coopers-mill",
                    "choices": new_pending["choices"],
                },
            ]

        def pending():
            ctx.client.calls.append(("pending", {}))
            return new_pending if drained["value"] else stale_pending

        def state():
            ctx.client.calls.append(("state", {}))
            if not any(name == 'act' for name, _ in ctx.client.calls):
                return _scraped_button_state(dict(stale_state, screen={'buttons': [
                    {'label': "Cooper's Mill", 'screen': 'map_display'}]}))
            if drained["value"]:
                return _state_with_decision({
                    "status": "waiting_for_input",
                    "pending_request": dict(new_pending),
                })
            return _state_with_decision(stale_state)

        ctx.client.wait = wait
        ctx.client.poll = poll
        ctx.client.pending = pending
        ctx.client.state = state
        monkeypatch.setattr(
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            lambda *args, **kwargs: handlers.handle_state(ctx, {"brief": False}),
        )

        result = handlers.handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        assert [call[0] for call in ctx.client.calls].count("poll") == 1
        wait_call_args = [call[1] for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_call_args) == 2
        assert wait_call_args[1]["min_wait"] == 0
        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]

    def test_missing_screen_text_fallback_ignores_quick_menu_label_mismatch(self, ctx):
        from vnflight import handlers

        pending = {
            "type": "choice_request",
            "id": "arrival",
            "choices": ["Who knows, maybe it won’t be back."],
        }
        result = {
            "pending": "CHOICE REQUIRED\n1. Who knows, maybe it won’t be back.",
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "Who knows, maybe it won’t be back."}],
                },
                "_pending_raw": pending,
            },
        }

        def get_screen(path, timeout=2.0):
            assert path == "/screen"
            return (200, {
                "screen": {
                    "texts": ["The path is clear, in a way."],
                    "buttons": [
                        {"label": "Inventory", "actions": ["ShowMenu"]},
                        {"label": "Travel", "actions": ["ShowMenu"]},
                    ],
                },
            })

        ctx.client._get = get_screen
        ctx.client._state = {"status": "waiting_for_input", "pending_request": pending}

        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert result["screen_text"] == "The path is clear, in a way."

    def test_missing_screen_text_fallback_claims_matching_prefetch(self, ctx):
        from vnflight import handlers

        pending = {
            "type": "choice_request",
            "id": "routing",
            "choices": ["Apply routing"],
        }
        result = {
            "pending": "CHOICE REQUIRED\n1. Apply routing",
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "Apply routing"}],
                },
                "_pending_raw": pending,
            },
        }
        duplicate = {
            "type": "screen_text",
            "texts": [
                "PENDING CHANGE",
                "+3/h",
                "Rerouting requires a 5-minute bus cycle.",
            ],
            "_source_id": "game-a",
            "_source_seq": 52,
            "_seq": 102,
            "action_id": 7,
        }
        unrelated = {
            "type": "narration", "text": "Keep this.", "_seq": 103,
        }
        malformed = {
            "type": "screen_text", "texts": 7,
            "_source_id": "game-a", "_source_seq": 52, "_seq": 102,
        }
        ctx.client._prefetched_events = [
            "opaque-prefetch", malformed, duplicate, unrelated,
        ]

        def get_screen(path, timeout=2.0):
            assert path == "/screen"
            return (200, {
                "screen": {
                    "texts": [
                        "POWER ROUTING",
                        "PENDING CHANGE",
                        "+3/h",
                        "Rerouting requires a 5-minute bus cycle.",
                    ],
                    "buttons": [
                        {"label": "Apply routing", "actions": ["Return"]},
                    ],
                    "_source_id": "game-a",
                    "_source_seq": 51,
                    "_seq": 101,
                },
            })

        ctx.client._get = get_screen
        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert "PENDING CHANGE" in result["screen_text"]
        assert ctx.client._prefetched_events == [
            "opaque-prefetch", malformed, unrelated,
        ]

    def test_passive_overlay_bare_choice_uses_occurrence_ledger(self, ctx, simulated_host_time):
        from vnflight import overlay_presentation
        time = simulated_host_time

        from vnflight import handlers

        result = {
            "pending": "CHOICE REQUIRED\n1. Ask something else.",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Ask something else."},
            ]}},
        }
        old_screen = {
            "texts": ["OLD ANSWER A", "OLD ANSWER B"],
            "overlay_texts": ["OLD ANSWER A", "OLD ANSWER B"],
            "overlay_texts_by_screen": {
                "echo_terminal_live": ["OLD ANSWER A", "OLD ANSWER B"],
            },
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generation": "terminal-1",
            "buttons": [{
                "label": "Ask something else.", "actions": ["Return"],
            }],
        }
        overlay_presentation._book_passive_overlay_snapshot(ctx, old_screen)
        current_screen = {
            **old_screen,
            "texts": ["OLD ANSWER A", "OLD ANSWER B", "NEW ANSWER C"],
            "overlay_texts": [
                "OLD ANSWER A", "OLD ANSWER B", "NEW ANSWER C",
            ],
            "overlay_texts_by_screen": {
                "echo_terminal_live": [
                    "OLD ANSWER A", "OLD ANSWER B", "NEW ANSWER C",
                ],
            },
        }
        reads = []

        def get_screen(path, timeout=2.0):
            reads.append(path)
            return 200, {"screen": current_screen}

        def unexpected_state(*args, **kwargs):
            pytest.fail("passive snapshot must skip the state fallback")

        ctx.client._get = get_screen
        ctx.client.state = unexpected_state
        params = {"_result_deadline": time.monotonic() + 0.05}

        passive_screen = handlers._refresh_missing_screen_text_from_state(
            ctx, result, params)
        assert "screen_text" not in result
        assert passive_screen is current_screen

        handlers._merge_passive_overlay_text(
            ctx,
            result,
            screen=passive_screen,
            deadline=params["_result_deadline"],
            sample_live=False,
        )

        assert result["screen_text"] == "NEW ANSWER C"
        assert "OLD ANSWER" not in result["screen_text"]
        assert len(result[handlers._OVERLAY_DELIVERIES_KEY]) == 1
        assert reads == ["/screen"]

    def test_legacy_passive_overlay_bare_choice_skips_cumulative_fallback(
        self, ctx,
    ):
        from vnflight import handlers

        result = {
            "pending": "CHOICE REQUIRED\n1. Continue",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Continue"},
            ]}},
        }
        ctx.client._get = lambda path, timeout=2.0: (200, {"screen": {
            "texts": ["OLD ROW", "NEW ROW"],
            "overlay_texts": ["OLD ROW", "NEW ROW"],
            "buttons": [{"label": "Continue", "actions": ["Return"]}],
        }})

        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert "screen_text" not in result

    def test_blocking_overlay_remains_eligible_for_bare_choice_fallback(
        self, ctx,
    ):
        from vnflight import handlers

        result = {
            "pending": "CHOICE REQUIRED\n1. Continue",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Continue"},
            ]}},
        }
        ctx.client._get = lambda path, timeout=2.0: (200, {"screen": {
            "texts": ["MODAL DETAILS"],
            "overlay_texts": ["MODAL DETAILS"],
            "overlay_active": True,
            "buttons": [{"label": "Continue", "actions": ["Return"]}],
        }})

        handlers._refresh_missing_screen_text_from_state(
            ctx,
            result,
            {},
            pre_screen_presentation=((), (), "MODAL DETAILS"),
        )

        assert result["screen_text"] == "MODAL DETAILS"

    def test_unchanged_ordinary_screen_is_not_replayed_for_successor_menu(
        self, ctx,
    ):
        from vnflight import handlers

        screen = {
            "texts": ["STATION STATUS", "ARIA SOURCE AUDIT 82%"],
            "screens": ["nvl", "quick_menu"],
            "modal_screens": ["nvl"],
            "buttons": [{"label": "Back.", "actions": ["ChoiceReturn"]}],
        }
        # The parent act exposed its choices alongside narration, not the
        # persistent rail. A raw actionable hint is not a presentation receipt.
        handlers._remember_delivered_actionable_screen(
            ctx,
            {"text": "[ARIA] Priority changed.", "pending": "1. Wait"},
            screen,
        )
        assert ctx.overlay.ordinary_screen_presentation_receipt is None

        submenu = {
            "pending": "CHOICE REQUIRED\n1. Back.",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Back."},
            ]}},
        }
        ctx.client._get = lambda path, timeout=2.0: (200, {"screen": screen})

        handlers._refresh_missing_screen_text_from_state(
            ctx,
            submenu,
            {},
            pre_screen_presentation=ctx.overlay.ordinary_screen_presentation_receipt,
        )
        assert submenu["screen_text"] == (
            "STATION STATUS\nARIA SOURCE AUDIT 82%")
        receipt = ctx.overlay.ordinary_screen_presentation_receipt
        assert receipt == (
            ("nvl", "quick_menu"),
            ("nvl",),
            "STATION STATUS\nARIA SOURCE AUDIT 82%",
        )

        parent = {
            "pending": "CHOICE REQUIRED\n1. Wait",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Wait"},
            ]}},
        }
        screen["buttons"] = [
            {"label": "Wait", "actions": ["ChoiceReturn"]},
        ]
        handlers._refresh_missing_screen_text_from_state(
            ctx, parent, {}, pre_screen_presentation=receipt)

        assert "screen_text" not in parent

    def test_changed_ordinary_screen_remains_eligible_for_bare_choice_fallback(
        self, ctx,
    ):
        from vnflight import handlers

        result = {
            "pending": "CHOICE REQUIRED\n1. Back.",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Back."},
            ]}},
        }
        ctx.client._get = lambda path, timeout=2.0: (200, {"screen": {
            "texts": ["STATION STATUS", "ARIA SOURCE AUDIT 83%"],
            "screens": ["nvl", "quick_menu"],
            "modal_screens": ["nvl"],
            "buttons": [{"label": "Back.", "actions": ["ChoiceReturn"]}],
        }})

        handlers._refresh_missing_screen_text_from_state(
            ctx,
            result,
            {},
            pre_screen_presentation=(
                ("nvl", "quick_menu"),
                ("nvl",),
                "STATION STATUS\nARIA SOURCE AUDIT 82%",
            ),
        )

        assert result["screen_text"] == (
            "STATION STATUS\nARIA SOURCE AUDIT 83%")

    def test_identical_text_on_a_different_ordinary_screen_still_renders(
        self, ctx,
    ):
        from vnflight import handlers

        result = {
            "pending": "CHOICE REQUIRED\n1. Continue",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Continue"},
            ]}},
        }
        ctx.client._get = lambda path, timeout=2.0: (200, {"screen": {
            "texts": ["The same words."],
            "screens": ["chapter_two"],
            "buttons": [{"label": "Continue", "actions": ["Return"]}],
        }})

        handlers._refresh_missing_screen_text_from_state(
            ctx,
            result,
            {},
            pre_screen_presentation=(
                ("chapter_one",), (), "The same words."),
        )

        assert result["screen_text"] == "The same words."

    def test_missing_screen_clears_receipt_but_preserves_actionable_hint(
        self, ctx,
    ):
        from vnflight import handlers

        actionable = {
            "texts": ["Stale panel"],
        }
        ctx.client._last_delivered_actionable_screen = actionable
        ctx.client._last_delivered_actionable_screen_signature = ("stale",)
        ctx.overlay.ordinary_screen_presentation_receipt = (
            ("station_status",), (), "Stale panel",
        )

        handlers._remember_delivered_actionable_screen(
            ctx, {"pending": "1. Continue"}, None)

        assert ctx.client._last_delivered_actionable_screen is actionable
        assert ctx.client._last_delivered_actionable_screen_signature == (
            "stale",
        )
        assert ctx.overlay.ordinary_screen_presentation_receipt is None

    def test_screen_owner_transition_retires_receipt_before_reopen(self, ctx):
        from vnflight import handlers

        screen_a = {
            "texts": ["STATION STATUS"],
            "screens": ["station_status"],
            "buttons": [{"label": "Back", "actions": ["Return"]}],
        }
        handlers._remember_delivered_actionable_screen(
            ctx,
            {"screen_text": "STATION STATUS", "pending": "1. Back"},
            screen_a,
        )
        assert ctx.overlay.ordinary_screen_presentation_receipt == (
            ("station_status",), (), "STATION STATUS",
        )

        # Screen B exposes choices alongside narration, without rendering its
        # full body. The owner transition must still retire A's receipt.
        screen_b = {
            "texts": ["GENERATOR CONTROL"],
            "screens": ["generator_control"],
            "buttons": [{"label": "Back", "actions": ["Return"]}],
        }
        handlers._remember_delivered_actionable_screen(
            ctx,
            {"text": "The relays settle.", "pending": "1. Back"},
            screen_b,
        )
        assert ctx.overlay.ordinary_screen_presentation_receipt is None

        reopened = {
            "pending": "CHOICE REQUIRED\n1. Back",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Back"},
            ]}},
        }
        ctx.client._get = lambda path, timeout=2.0: (200, {
            "screen": screen_a,
        })
        handlers._refresh_missing_screen_text_from_state(
            ctx,
            reopened,
            {},
            pre_screen_presentation=ctx.overlay.ordinary_screen_presentation_receipt,
        )

        assert reopened["screen_text"] == "STATION STATUS"

    def test_internal_state_probe_does_not_forge_or_clear_presentation_receipt(
        self, ctx,
    ):
        from vnflight import handlers

        receipt = (("nvl",), ("nvl",), "STATION STATUS")
        ctx.overlay.ordinary_screen_presentation_receipt = receipt
        handlers._remember_delivered_actionable_screen(
            ctx,
            {"screen_text": "A DIFFERENT UNSHOWN BODY", "pending": "1. Go"},
            {
                "texts": ["A DIFFERENT UNSHOWN BODY"],
                "screens": ["other"],
                "buttons": [{"label": "Go", "actions": ["Return"]}],
            },
            record_presentation=False,
        )
        assert ctx.overlay.ordinary_screen_presentation_receipt == receipt

        handlers._remember_delivered_actionable_screen(
            ctx,
            {"pending": "1. Go"},
            None,
            record_presentation=False,
        )
        assert ctx.overlay.ordinary_screen_presentation_receipt == receipt

    def test_rendered_screen_fallback_suppresses_later_durable_replay(self, ctx):
        from vnflight import handlers

        screen = {
            "texts": ["POWER ROUTING", "PENDING CHANGE"],
            "_source_id": "game-a",
            "_source_seq": 51,
            "_seq": 101,
        }
        handlers._claim_prefetched_screen_text_snapshot(
            ctx, screen, "POWER ROUTING\nPENDING CHANGE")
        replay = {
            "type": "screen_text",
            "texts": ["POWER ROUTING", "PENDING CHANGE"],
            "_source_id": "game-a",
            "_source_seq": 52,
            "_seq": 102,
        }
        later = {
            "type": "screen_text",
            "texts": ["POWER ROUTING", "PENDING CHANGE"],
            "_source_id": "game-a",
            "_source_seq": 60,
            "_seq": 110,
        }
        interleaved = {
            "type": "screen_text",
            "texts": ["A DIFFERENT SCREEN"],
            "_source_id": "game-b",
            "_source_seq": 2,
            # Same bridge receipt candidate, but not the rendered occurrence.
            "_seq": 102,
        }
        result = MockWaitResult(events=[interleaved, replay, later])

        handlers._drop_rendered_screen_occurrence_events(ctx, result)

        assert result.events == [interleaved, later]

    def test_missing_screen_text_fallback_does_not_claim_by_text_alone(self, ctx):
        from vnflight import handlers

        result = {
            "pending": "CHOICE REQUIRED\n1. Continue",
            "_data": {"pending": {"type": "choice", "choices": [
                {"label": "Continue"},
            ]}},
        }
        earlier_occurrence = {
            "type": "screen_text",
            "texts": ["SAME ROW"],
            "_source_id": "game-a",
            "_source_seq": 40,
            "_seq": 90,
        }
        ctx.client._prefetched_events = [earlier_occurrence]
        ctx.client._get = lambda path, timeout=2.0: (200, {"screen": {
            "texts": ["SAME ROW"],
            "buttons": [{"label": "Continue", "actions": ["Return"]}],
            "_source_id": "game-a",
            "_source_seq": 51,
            "_seq": 101,
        }})

        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert result["screen_text"] == "SAME ROW"
        assert ctx.client._prefetched_events == [earlier_occurrence]

    def test_missing_screen_text_fallback_drops_input_prompt_echo(self, ctx):
        from vnflight import handlers

        prompt = "Which place are you asking about?"
        pending = {
            "type": "input_request",
            "id": "lookup",
            "prompt": prompt,
        }
        result = {
            "pending": f"--- INPUT REQUIRED ---\n{prompt}",
            "_data": {
                "pending": {"type": "input", "prompt": prompt},
                "_pending_raw": pending,
            },
        }

        def get_screen(path, timeout=2.0):
            assert path == "/screen"
            return (200, {
                "screen": {
                    "texts": [prompt],
                    "buttons": [
                        {"label": "Confirm", "actions": ["Return"]},
                    ],
                },
            })

        ctx.client._get = get_screen

        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert "screen_text" not in result

    def test_missing_screen_text_fallback_rejects_mismatched_choice_screen(self, ctx):
        from vnflight import handlers

        pending = {
            "type": "choice_request",
            "id": "arrival",
            "choices": ["Current choice."],
        }
        result = {
            "pending": "CHOICE REQUIRED\n1. Current choice.",
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "Current choice."}],
                },
                "_pending_raw": pending,
            },
        }

        def get_screen(path, timeout=2.0):
            assert path == "/screen"
            return (200, {
                "screen": {
                    "texts": ["Stale previous scene."],
                    "buttons": [
                        {"label": "Stale choice.", "actions": ["ChoiceReturn"]},
                    ],
                },
            })

        ctx.client._get = get_screen

        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert "screen_text" not in result

    def test_missing_screen_text_fallback_matches_normalized_choice_labels(self, ctx):
        from vnflight import handlers

        pending = {
            "type": "choice_request",
            "id": "arrival",
            "choices": ["“I’m always ready to do the right thing.”"],
        }
        result = {
            "pending": "CHOICE REQUIRED\n1. “I’m always ready to do the right thing.”",
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "“I’m always ready to do the right thing.”"}],
                },
                "_pending_raw": pending,
            },
        }

        def get_screen(path, timeout=2.0):
            assert path == "/screen"
            return (200, {
                "screen": {
                    "texts": ["The old druid welcomes you."],
                    "buttons": [
                        {
                            "label": "I’m always ready to do the right thing.",
                            "actions": ["ChoiceReturn"],
                        },
                    ],
                },
            })

        ctx.client._get = get_screen

        handlers._refresh_missing_screen_text_from_state(ctx, result, {})

        assert result["screen_text"] == "The old druid welcomes you."

    def test_button_only_nav_waits_past_stale_underlay_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
        }
        map_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Cooper's Mill", "screen": "map", "actions": ["Jump"]},
                    {"label": "East Pier", "screen": "map", "actions": ["Jump"]},
                ],
            },
        }
        stale_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "western-crossroads",
                "choices": [
                    "I approach the western signpost.",
                    "I search the area.",
                ],
            },
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "coopers-mill",
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
            },
        }
        states = [
            map_state,
            map_state,
            stale_state,
            stale_state,
            stale_state,
            new_state,
            new_state,
            new_state,
        ]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Cooper's Mill", "wait": True})

        assert ("wait", {"timeout": 60, "_min_wait": 8}) not in ctx.client.calls
        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]


# ---------------------------------------------------------------------------
# act(target="KIT") once silently fuzzy-matched the
# unrelated story choice "The signal analysis toolkit..." because the old
# substring tier accepted any lone match with no regard for what else was on
# the surface.  The fix is category-aware precedence: an exact normalized
# match wins outright when it names exactly one category (button/control vs.
# story choice); a tie across categories, or a fuzzy match that reaches more
# than one interaction, refuses with the candidate list instead of guessing.
# Fail closed throughout: a refusal never POSTs an act.
# ---------------------------------------------------------------------------

def _kit_surface_state(request_id="signal-choice"):
    """A reconstructed recorded surface: a plain 3-option story choice
    (choice 1 mentions "toolkit") with a KIT button also on screen."""
    return {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": request_id,
            "choices": [
                "The signal analysis toolkit — pull the waveform apart "
                "layer by layer.",
                "The spacetime equations — if this is temporal, there "
                "must be a mechanism.",
                "ARIA's source logs — whatever this is, it came through "
                "our hardware.",
            ],
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": 1,
                 "display_label": (
                     "The signal analysis toolkit — pull the waveform "
                     "apart layer by layer."),
                 "disabled": False},
                {"source": "choice", "type": "choice", "index": 2,
                 "display_label": (
                     "The spacetime equations — if this is temporal, "
                     "there must be a mechanism."),
                 "disabled": False},
                {"source": "choice", "type": "choice", "index": 3,
                 "display_label": "ARIA's source logs — whatever this "
                                   "is, it came through our hardware.",
                 "disabled": False},
                {"id": "hud:KIT", "source": "button", "type": "other",
                 "index": 4, "display_label": "KIT", "disabled": False,
                 "screen": "hud"},
            ],
            "screen_buttons": [
                {"label": "KIT", "screen": "hud", "index": 4},
            ],
        },
        "screen": {
            "type": "screen_content",
            "screens": ["hud"],
            "buttons": [{"label": "KIT", "screen": "hud"}],
        },
    }


class TestActLabelPrecedence:

    def test_empty_modal_receipt_does_not_trap_close(self):
        from vnflight.handlers import HandlerContext, handle_tool

        game_state = _modal_panel_game_state()
        # The current shim publishes canonical controls as well as the
        # screen's raw buttons; only the canonical surface authorizes acts.
        game_state["interactions"] = [dict(
            id="panel-close", source="button", type="button", index=1,
            display_label="CLOSE", screen="evidence_screen")]
        client = ScriptedBridgeClient(state={
            "status": "waiting_for_input", "pending_request": _modal_hub_pending(),
            "game_state": game_state,
        }, screen=_modal_panel_screen())
        client._track_action_nonce("panel", 20)
        client.set_transaction({
            "action_nonce": "panel", "action_id": 20,
            "transaction_state": "applied", "events": [], "admission_open": True,
        }, nonce="panel")
        ctx = HandlerContext(client=client)
        handle_tool(ctx, "state", {"brief": False})
        out = handle_tool(ctx, "act", {"target": "CLOSE", "timeout": 5, "wait": False})
        assert not out.get("_act_not_submitted"), out
        assert any(path == "/command" for path, _ in client.http_posts)

    def test_pre_action_drain_preserves_unowned_prefetch_order(self, simulated_host_time):
        from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text

        state = _menu_state("Proceed")
        client = ScriptedBridgeClient(state=state, transcript=[
            {"type": "narration", "text": "FIRST", "_seq": 10},
            {"type": "command_result", "command": "advance", "success": False, "_seq": 11},
        ])
        client._wait_command_result("advance", timeout=0.1)
        client._track_action_nonce("previous", 20)
        client.set_transaction({
            "action_nonce": "previous", "action_id": 20,
            "transaction_state": "settled", "delivery_end": 12,
            "events": [{"type": "narration", "text": "SECOND", "_seq": 12, "action_id": 20}],
            "settled_pending": state["pending_request"],
        }, nonce="previous")
        ctx = HandlerContext(client=client)
        out = handle_tool(ctx, "act", {"target": "Proceed", "timeout": 5})
        rendered = render_tool_result_text(out)
        assert out["_act_not_submitted"] is True
        assert rendered.index("FIRST") < rendered.index("SECOND")
        assert not client.http_posts
        again = render_tool_result_text(handle_tool(ctx, "wait", {"timeout": 0.1}))
        assert "FIRST" not in again and "SECOND" not in again

    @pytest.mark.parametrize("internal_act_wait", [False, True])
    def test_plain_wait_fetches_unowned_prefix_before_scoped_story(self, internal_act_wait, simulated_host_time):
        from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text

        state = _menu_state("Proceed")
        opening = {"type": "narration", "text": "Opening waveform analysis.", "_seq": 10}
        current = {"type": "narration", "text": "Current Comms response.",
                   "_seq": 20, "action_id": 2}
        client = ScriptedBridgeClient(state=state, transcript=[opening, current])
        client._track_action_nonce("comms", 2)
        client.set_transaction({
            "action_nonce": "comms", "action_id": 2,
            "transaction_state": "settled", "delivery_end": 20,
            "events": [current], "settled_pending": state["pending_request"],
        }, nonce="comms")
        ctx = HandlerContext(client=client)
        params = {"timeout": 1}
        if internal_act_wait:
            params.update(action_nonce="comms", _act_story_handback=True)
        first = render_tool_result_text(handle_tool(ctx, "wait", params))
        assert "Opening waveform analysis." in first
        assert first.index(opening["text"]) < first.index(current["text"])
        later = render_tool_result_text(handle_tool(ctx, "wait", {"timeout": 0.1}))
        assert opening["text"] not in later
        assert current["text"] not in later

    @pytest.mark.parametrize("fmt", ["text", "json"])
    @pytest.mark.parametrize("earlier_state", ["settled", "applied"])
    def test_act_hands_back_unread_previous_transaction_before_submission(
        self, fmt, earlier_state, simulated_host_time
    ):
        import json
        from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text

        state = _menu_state("Run protocol review.")
        client = ScriptedBridgeClient(state=state)
        line = {"type": "narration", "text": "10 minutes to ask the question properly.",
                "_seq": 1905, "action_id": 21}
        client._track_action_nonce("empty-earlier", 20)
        client.set_transaction({
            "action_nonce": "empty-earlier", "action_id": 20,
            "transaction_state": earlier_state, "events": [], "admission_open": True,
            "settled_pending": state["pending_request"],
        }, nonce="empty-earlier")
        client._track_action_nonce("audit", 21)
        client.set_transaction({
            "action_nonce": "audit", "action_id": 21,
            "transaction_state": "settled", "events": [line],
            "delivery_end": 1905, "settled_pending": state["pending_request"],
        }, nonce="audit")
        ctx = HandlerContext(client=client)
        out = handle_tool(ctx, "act", {"target": "1", "timeout": 5, "format": fmt})
        assert out["_act_not_submitted"] is True
        rendered = json.dumps(out.get("story")) if fmt == "json" else render_tool_result_text(out)
        assert line["text"] in rendered
        assert not client.http_posts
        assert client.last_request_id == state["pending_request"]["id"]
        again = handle_tool(ctx, "wait", {"action_nonce": "audit", "timeout": 0.1})
        assert line["text"] not in render_tool_result_text(again)

    def test_empty_previous_receipt_does_not_block_panel_controls(self, ctx):
        from unittest.mock import patch
        from vnflight.handlers import handle_act

        ctx.client._next_auto_action_nonce = lambda: "panel"
        ctx.client._state = _kit_surface_state()
        ctx.client._act_result = {"ok": True, "success": True, "resolved_as": "button"}
        with patch("vnflight.act_handlers.handle_wait", return_value={
                'transaction': {'transaction_state': 'settled', 'pending': False}}):
            out = handle_act(ctx, {"target": "KIT", "wait": False})
        assert not out.get("_act_not_submitted")
        assert ("act", "hud:KIT") in ctx.client.action_calls

    def test_previous_status_update_is_returned_before_submission(self, ctx):
        from unittest.mock import patch
        from vnflight.handlers import handle_act

        ctx.client._next_auto_action_nonce = lambda: "panel"
        with patch("vnflight.act_handlers.handle_wait", return_value={
                "status": "Inventory: +Coupling", "text": "(no new events)"}):
            out = handle_act(ctx, {"target": "KIT", "wait": False})
        assert out["_act_not_submitted"] is True
        assert out["status"] == "Inventory: +Coupling"
        assert not ctx.client.action_calls

    def test_absent_kit_does_not_submit_toolkit_story_choice(self, ctx):
        from vnflight.handlers import handle_act

        state = _kit_surface_state()
        state["game_state"]["interactions"] = state["game_state"]["interactions"][:3]
        state["game_state"]["screen_buttons"] = []
        state["screen"]["buttons"] = []
        ctx.client._state = state
        ctx.client._act_result = {
            "ok": False, "error": "No interaction matching KIT",
        }

        result = handle_act(ctx, {"target": "KIT", "wait": False})

        assert result.get("error"), result
        # The absent control is refused before dispatch, never rewritten to
        # the unrelated story choice that contains its name as a substring.
        acted = [target for name, target in ctx.client.action_calls if name == "act"]
        assert acted == [] and result['reason'] == 'target_not_visible'

    def test_exact_kit_button_wins_over_fuzzy_toolkit_choice(self, ctx):
        """The button is clicked, never the unrelated story choice."""
        from vnflight.handlers import handle_act

        ctx.client._state = _kit_surface_state()
        ctx.client._act_result = {
            "ok": True, "success": True, "resolved_as": "button",
        }

        result = handle_act(ctx, {"target": "KIT", "wait": False})

        assert result.get("ok") is True, result
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert acted == ["hud:KIT"]

    def test_ambiguous_fuzzy_target_refuses_without_posting_an_act(self, ctx):
        """A short label that fuzzily reaches more than one candidate must
        refuse with the candidate list instead of guessing -- and must
        never POST anything."""
        from vnflight.handlers import handle_act

        state = _kit_surface_state()
        # Two nav buttons that only fuzzy-match "hab" -- no exact hit
        # anywhere, and the fuzzy pool spans more than one interaction.
        state["game_state"]["interactions"].extend([
            {"id": "map:HABITAT", "source": "button", "type": "other",
             "index": 5, "display_label": "HABITAT", "disabled": False,
             "screen": "map"},
            {"id": "map:HABITAT_LOG", "source": "button", "type": "other",
             "index": 6, "display_label": "HABITAT LOG", "disabled": False,
             "screen": "map"},
        ])
        ctx.client._state = state

        result = handle_act(ctx, {"target": "habi", "wait": False})

        assert result.get("error"), result
        assert "matches more than one thing" in result["error"]
        assert "HABITAT" in result["error"]
        assert all(name != "act" for name, _ in ctx.client.action_calls)

    def test_exact_story_choice_label_still_acts_normally(self, ctx):
        """A genuine, unambiguous exact choice label is unaffected."""
        from vnflight.handlers import handle_act

        ctx.client._state = _kit_surface_state()
        ctx.client._act_result = {
            "ok": True, "success": True, "resolved_as": "choice",
        }

        result = handle_act(ctx, {
            "target": "ARIA's source logs — whatever this is, it came "
                      "through our hardware.",
            "wait": False,
        })

        assert result.get("ok") is True, result
        acted = [t for name, t in ctx.client.action_calls if name == "act"]
        assert len(acted) == 1
        assert acted[0].startswith("ARIA's source logs")

    def test_exact_match_ties_across_categories_refuse(self, ctx):
        """A target that exactly matches BOTH a button and a story choice
        must refuse rather than silently preferring one category."""
        from vnflight.handlers import handle_act

        state = _kit_surface_state()
        state["pending_request"]["choices"].append("Close the hatch.")
        state["game_state"]["interactions"].extend([
            {"source": "choice", "type": "choice", "index": 4,
             "display_label": "Close the hatch.", "disabled": False},
            {"id": "hud:close", "source": "button", "type": "other",
             "index": 5, "display_label": "Close the hatch.",
             "disabled": False, "screen": "hud"},
        ])
        ctx.client._state = state

        result = handle_act(ctx, {"target": "Close the hatch", "wait": False})

        assert result.get("error"), result
        assert "matches more than one thing" in result["error"]
        assert all(name != "act" for name, _ in ctx.client.action_calls)
