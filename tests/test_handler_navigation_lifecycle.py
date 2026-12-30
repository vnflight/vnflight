"""Navigation, input-text, save/load, screenshot, tool-text, and lifecycle handler tests."""
from format_helpers import patch_text_interface
from vnflight import navigation_handlers


import time

import pytest
from unittest.mock import ANY
from vnflight.presentation import presentation_snapshot


# ---------------------------------------------------------------------------
# Mock client
# ---------------------------------------------------------------------------

from host_spec_helpers import MockClient, MockWaitResult, _state_with_decision


from handler_suite_helpers import (
    _menu_state,
    client,
    ctx,
    mock_credential_session,
)


# ---------------------------------------------------------------------------
# handle_screenshot
# ---------------------------------------------------------------------------

class TestHandleScreenshot:

    def test_expired_deadline_does_not_capture(self, ctx):
        from vnflight.handlers import handle_screenshot
        ctx.client.screenshot = lambda: pytest.fail("Capture after deadline")
        assert "error" in handle_screenshot(ctx, {"_result_deadline": 0})

    def test_returns_base64(self, ctx):
        from vnflight.handlers import handle_screenshot
        ctx.client._screenshot = "iVBORw0KGgo="
        result = handle_screenshot(ctx, {})
        assert result["screenshot_base64"] == "iVBORw0KGgo="

    def test_no_screenshot(self, ctx):
        from vnflight.handlers import handle_screenshot
        ctx.client._screenshot = None
        result = handle_screenshot(ctx, {})
        assert "error" in result

    def test_format_hook(self, ctx):
        from vnflight.handlers import handle_screenshot
        ctx.client._screenshot = "original"
        ctx.hooks.format_screenshot = lambda img: "resized"
        result = handle_screenshot(ctx, {})
        assert result["screenshot_base64"] == "resized"

    def test_public_screenshot_does_not_consume_deferred_story(self, ctx):
        from vnflight.handlers import handle_tool

        ctx.client._screenshot = "iVBORw0KGgo="
        ctx.overlay.pending_deliveries = [{
            "id": "row-1",
            "text": "SYSTEM BOOT... OK",
        }]

        result = handle_tool(ctx, "screenshot", {})

        assert result["screenshot_base64"] == "iVBORw0KGgo="
        assert "screen_text" not in result
        assert ctx.overlay.pending_deliveries == [{
            "id": "row-1",
            "text": "SYSTEM BOOT... OK",
        }]


# ---------------------------------------------------------------------------
# handle_input_text
# ---------------------------------------------------------------------------

class TestHandleInputText:

    @pytest.mark.parametrize("applied", [False, True])
    def test_confirm_terminal_refusal_is_public_without_repeating_input(self, ctx, applied):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": False, "execution_pending": False,
            "execution_applied": applied, "click_executed": applied,
            "reason": "binding_changed" if not applied else "native_click_not_completed",
            "error": "Owned Confirm refused", "nonce": "hook-one", "retry_safe": False,
        }
        result = handle_input_text(ctx, {"text": "Ada", "wait": False})
        assert result["auto_confirm_execution_applied"] is applied
        assert result["auto_confirm_retry_safe"] is False
        assert result["auto_confirm_reason"]
        assert "Do not repeat the input" in result["auto_confirm_error"]
        assert not result.get("auto_confirmed")
        assert sum(name == "command" for name, _ in ctx.client.calls) == 1

    def test_confirm_pending_ack_is_unconfirmed_not_confirmed(self, ctx):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": True, "execution_pending": True, "command_nonce": "hook-one",
        }
        result = handle_input_text(ctx, {"text": "Ada", "wait": False})
        assert result["auto_confirm_unconfirmed"] is True
        assert result["auto_confirm_nonce"] == "hook-one"
        assert not result.get("auto_confirmed")
        assert sum(name == "command" for name, _ in ctx.client.calls) == 1

    def test_sends_text(self, ctx):
        from vnflight.handlers import handle_input_text
        result = handle_input_text(ctx, {"text": "Alex"})
        assert ("input_text", "Alex") in ctx.client.calls

    def test_before_action_hook_runs_before_input_text(self, ctx):
        from vnflight.handlers import handle_input_text
        calls = []

        def before_action(tool_name, payload):
            calls.append((tool_name, payload))
            # Reading the prompt (the unread-story fence) is not an input.
            calls.append(("client_calls_before", [c for c in ctx.client.action_calls if c[0] != "state"]))

        ctx.hooks.before_action = before_action

        handle_input_text(ctx, {"text": "Alex"})

        assert calls[0] == ("input_text", {"text": "Alex", "wait": True})
        assert calls[1] == ("client_calls_before", [])
        assert [c for c in ctx.client.action_calls if c[0] != "state"][0] == ("input_text", "Alex")

    def test_input_text_waits_by_default(self, ctx):
        from vnflight.handlers import handle_input_text
        result = handle_input_text(ctx, {"text": "Alex"})
        called = [name for name, _ in ctx.client.action_calls]
        assert called.count("input_text") == 1
        assert "wait" in called
        assert "wait" in result

    @pytest.mark.parametrize("falsy", [False, "false", "0", "no", "off"])
    def test_input_text_wait_false_skips_followup(self, ctx, falsy):
        from vnflight.handlers import handle_input_text
        result = handle_input_text(ctx, {"text": "Alex", "wait": falsy})
        called = [name for name, _ in ctx.client.action_calls]
        assert called.count("input_text") == 1
        assert "wait" not in called
        assert "wait" not in result

    def test_input_text_runs_advertised_after_input_hook(self, ctx):
        from vnflight.handlers import handle_input_text
        ctx.client._input_result['input_nonce'] = 'input-attempt'
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": True,
            "handled": True,
            "click_executed": True,
            "resolved_as": "button",
            "label": "Confirm",
        }

        result = handle_input_text(ctx, {"text": "Nadia"})

        assert result["auto_confirmed"] is True
        assert ("input_text", "Nadia") in ctx.client.calls
        assert ("command", ("after_input_text", {
            "text": "Nadia", "_deadline": ANY, "_fresh_nonce": "input-hook-input-attempt-0",
        })) in ctx.client.calls
        assert result["_after_input_text"]["label"] == "Confirm"

    def test_input_text_reads_nested_game_state_custom_commands(self, ctx):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {
            "game_state": {"custom_commands": ["progress"]},
        }

        result = handle_input_text(ctx, {"text": "Alex"})

        assert "_auto_confirmed" not in result
        assert ("input_text", "Alex") in ctx.client.calls
        assert ("command", ("after_input_text", {"text": "Alex"})) not in ctx.client.calls

    def test_input_text_skips_hook_when_not_advertised(self, ctx):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {
            "custom_commands": ["progress"],
            "screen": {
                "screens": ["confirm"],
                "buttons": [
                    {"label": "Confirm", "screen": "confirm"},
                ],
            },
        }

        result = handle_input_text(ctx, {"text": "Alex"})

        assert "_auto_confirmed" not in result
        assert ("input_text", "Alex") in ctx.client.calls
        assert ("command", ("after_input_text", {"text": "Alex"})) not in ctx.client.calls

    def test_input_text_ignores_unknown_after_input_hook(self, ctx):
        from vnflight.handlers import handle_input_text
        ctx.client._input_result['input_nonce'] = 'input-attempt'
        ctx.client._state = {}
        ctx.client._command_results["after_input_text"] = {
            "success": False,
            "error": "Unknown command",
        }

        result = handle_input_text(ctx, {"text": "Alex"})

        assert "_after_input_text" not in result
        assert "_after_input_text_error" not in result
        assert ("command", ("after_input_text", {
            "text": "Alex", "_deadline": ANY, "_fresh_nonce": "input-hook-input-attempt-0",
        })) in ctx.client.calls

    def test_input_text_records_after_input_hook_error(self, ctx):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": False,
            "error": "boom",
        }

        result = handle_input_text(ctx, {"text": "Nadia"})

        assert result["_after_input_text_error"] == "boom"

    def test_failed_confirm_hook_after_the_story_moved_on_is_not_an_error(self, ctx):
        # Roadwarden: "confirmation hook failed ... do not repeat" while the
        # next scene was already showing; the hook found no confirm control
        # because the game had taken the input.
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"], "status": "running"}
        ctx.client._command_results["after_input_text"] = {
            "success": False, "reason": "confirmation_unavailable",
            "error": "Confirm was not queued: no unique reachable native button."}
        result = handle_input_text(ctx, {"text": "Sodal"})
        assert "auto_confirm_error" not in result
        assert result["auto_confirm_skipped"] == "input_progressed"

    @pytest.mark.parametrize("hook", [
        {"success": False, "error": "boom"},
        {"success": False, "reason": "confirmation_unavailable", "execution_applied": True, "error": "x"},
        {"success": False, "reason": "action_in_flight", "error": "pending"},
    ])
    def test_genuine_confirm_hook_failures_stay_visible_after_progress(self, ctx, hook):
        # Only a proven no-op (no confirm control, nothing queued)
        # may be absorbed; other failures and applied effects stay visible.
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"], "status": "running"}
        ctx.client._command_results["after_input_text"] = dict(hook)
        result = handle_input_text(ctx, {"text": "Sodal"})
        assert "auto_confirm_error" in result

    def test_input_text_retries_after_input_hook_until_confirm_screen(self, ctx, monkeypatch):
        from vnflight.handlers import handle_input_text
        ctx.client._input_result['input_nonce'] = 'input-attempt'
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        command_results = [
            {
                "success": True,
                "handled": False,
                "auto_confirm_skipped": "no_confirm_screen",
            },
            {
                "success": True,
                "handled": True,
                "click_executed": True,
                "label": "Confirm",
            },
        ]

        def command(cmd_name, **args):
            ctx.client.calls.append(("command", (cmd_name, args)))
            response = command_results.pop(0)
            if response.get("click_executed"):
                # The successor appears after Confirm is queued, not while
                # its screen is still waiting to appear.
                ctx.client._state = {"pending_request": {
                    "type": "choice_request", "choices": ["Continue"],
                }}
            return response

        def poll(timeout=0, include_prefetched=True):
            ctx.client.calls.append(("poll", {
                "timeout": timeout,
                "include_prefetched": include_prefetched,
            }))
            ctx.client._state = {"screen": {"screens": ["confirm"]}}
            return [{"type": "narration", "text": "The answer appears."}]

        monkeypatch.setattr(ctx.client, "command", command)
        monkeypatch.setattr(ctx.client, "poll", poll)

        result = handle_input_text(ctx, {"text": "Nadia"})

        assert result["auto_confirmed"] is True
        assert [args for name, args in ctx.client.calls if name == 'command'] == [
            ("after_input_text", {"text": "Nadia", "_deadline": ANY,
                                  "_fresh_nonce": "input-hook-input-attempt-0"}),
            ("after_input_text", {"text": "Nadia", "_deadline": ANY,
                                  "_fresh_nonce": "input-hook-input-attempt-1"}),
        ]
        assert ctx.client._prefetched_events == [
            {"type": "narration", "text": "The answer appears."}
        ]

    def test_input_hook_settle_does_not_poll_after_state_spends_deadline(
        self, ctx, monkeypatch,
    ):
        import vnflight.handlers as handlers

        clock = {"now": 10.0}
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"],
        )

        def state(*, timeout=3.0):
            clock["now"] += timeout
            return {}

        monkeypatch.setattr(ctx.client, "state", state)
        monkeypatch.setattr(
            ctx.client,
            "poll",
            lambda **_kwargs: pytest.fail("poll started after deadline"),
        )

        handlers._settle_after_input_text_hook_action(
            ctx, deadline=clock["now"] + 0.05,
        )

    def test_input_text_settles_after_auto_confirm_hook(self, ctx, monkeypatch):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": True,
            "handled": True,
            "click_executed": True,
            "label": "Confirm",
        }
        final_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "choices": ["“How about...”", "“Thanks.”"],
            },
        }
        states = [
            {"custom_commands": ["after_input_text"]},
            {
                "status": "running",
                "screen": {
                    "screens": ["input"],
                    "buttons": [{"label": "Confirm", "screen": "confirm"}],
                },
            },
            final_state,
        ]

        def state():
            ctx.client.calls.append(("state", {}))
            return states.pop(0) if states else final_state

        def poll(timeout=0, include_prefetched=True):
            ctx.client.calls.append(("poll", {
                "timeout": timeout,
                "include_prefetched": include_prefetched,
            }))
            return [{"type": "narration", "text": "The innkeeper answers."}]

        monkeypatch.setattr(ctx.client, "state", state)
        monkeypatch.setattr(ctx.client, "poll", poll)

        result = handle_input_text(ctx, {"text": "Foggy Lake"})

        assert result["auto_confirmed"] is True
        assert ctx.client._prefetched_events == [
            {"type": "narration", "text": "The innkeeper answers."},
        ]

    def test_input_text_preserves_story_after_fresh_pending(self, ctx, monkeypatch):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": True,
            "handled": True,
            "click_executed": True,
            "label": "Confirm",
        }
        final_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "choices": ["“How about...”", "“Thanks.”"],
            },
        }
        states = [
            {"custom_commands": ["after_input_text"]},
            final_state,
        ]
        poll_batches = [
            [{"type": "narration", "text": "I live in Bracken."}],
        ]

        def state():
            ctx.client.calls.append(("state", {}))
            return states.pop(0) if states else final_state

        def poll(timeout=0, include_prefetched=True):
            ctx.client.calls.append(("poll", {
                "timeout": timeout,
                "include_prefetched": include_prefetched,
            }))
            return poll_batches.pop(0) if poll_batches else []

        monkeypatch.setattr(ctx.client, "state", state)
        monkeypatch.setattr(ctx.client, "poll", poll)

        result = handle_input_text(ctx, {"text": "Bracken"})

        assert result["auto_confirmed"] is True
        assert ctx.client._prefetched_events == [
            {"type": "narration", "text": "I live in Bracken."},
        ]

    @staticmethod
    def _topics_state(modal=()):
        # Roadwarden: the answer ran into narration and a TOPICS screen
        # (no menu), while the hook kept probing for a confirm screen.
        topic = {"label": "“Which train stops at Cedar Junction?”", "category": "topics",
                 "_category": "topics", "is_disabled": False, "screen": "nvl"}
        return {"custom_commands": ["after_input_text"], "game_state": {
            "modal_screens": list(modal), "screen_buttons": [
                {"label": "Journal", "category": "navigation", "is_disabled": False},
                topic]}}

    def _probe_input_hook(self, ctx, monkeypatch, state):
        from vnflight.handlers import handle_input_text
        ctx.client._input_result['input_nonce'] = 'input-attempt'
        ctx.client._state = state
        nonces = []

        def command(cmd_name, **args):
            nonces.append(args.get("_fresh_nonce"))
            if len(nonces) > 3:
                raise RuntimeError("stop retry")
            return {"success": True, "handled": False, "auto_confirm_skipped": "no_confirm_screen"}

        monkeypatch.setattr(ctx.client, "command", command)
        monkeypatch.setattr(ctx.client, "poll", lambda timeout=0, include_prefetched=True: [])
        return handle_input_text(ctx, {"text": "Cedar Junction", "wait": False}), nonces

    def test_a_topics_screen_ends_the_confirm_probe(self, ctx, monkeypatch):
        result, nonces = self._probe_input_hook(ctx, monkeypatch, self._topics_state())
        assert nonces == ["input-hook-input-attempt-0"]
        assert result["auto_confirm_skipped"] == "input_progressed"

    def test_topics_under_a_modal_screen_keep_the_probe_going(self, ctx, monkeypatch):
        # A confirm screen covering the topics means the answer is not taken yet.
        _, nonces = self._probe_input_hook(ctx, monkeypatch, self._topics_state(modal=["confirm"]))
        assert len(nonces) > 1

    def test_input_text_preserves_after_input_skip_reason(self, ctx, monkeypatch):
        from vnflight.handlers import handle_input_text
        ctx.client._state = {"custom_commands": ["after_input_text"]}
        ctx.client._command_results["after_input_text"] = {
            "success": True,
            "handled": False,
            "auto_confirm_skipped": "no_confirm_screen",
        }

        def poll(timeout=0, include_prefetched=True):
            raise RuntimeError("stop retry")

        monkeypatch.setattr(ctx.client, "poll", poll)

        result = handle_input_text(ctx, {"text": "Nadia"})

        assert result["_auto_confirm_skipped"] == "no_confirm_screen"

    def test_missing_text(self, ctx):
        from vnflight.handlers import handle_input_text
        result = handle_input_text(ctx, {})
        assert "error" in result


# ---------------------------------------------------------------------------
# handle_save / handle_load
# ---------------------------------------------------------------------------

class TestHandleSaveLoad:

    def test_default_save(self, ctx):
        from vnflight.handlers import handle_save
        result = handle_save(ctx, {})
        assert ctx.client.calls[-1] == ("command", ("save", {}))

    def test_named_save(self, ctx):
        from vnflight.handlers import handle_save
        result = handle_save(ctx, {"slot": "checkpoint_1", "name": "Before boss"})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[0] == "command"
        assert cmd_call[1][0] == "save"
        assert cmd_call[1][1]["slot"] == "checkpoint_1"
        assert cmd_call[1][1]["name"] == "Before boss"

    def test_name_only_save_derives_distinct_slot(self, ctx):
        from vnflight.handlers import handle_save
        result = handle_save(ctx, {"name": "Loop checkpoint - multiple deaths explored"})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[0] == "command"
        assert cmd_call[1][0] == "save"
        assert cmd_call[1][1]["slot"].startswith("namedh-loop-checkpoint-")
        assert cmd_call[1][1]["name"] == (
            "Loop checkpoint - multiple deaths explored"
        )

    def test_name_only_save_slot_derivation_is_stable_and_bounded(self):
        from vnflight.handlers import _save_slot_from_display_name
        assert _save_slot_from_display_name("  Ari - Day 5, Morgan's shed  ").startswith(
            "namedh-ari-day-5-morgan-s-shed-")
        assert _save_slot_from_display_name("!!!") != _save_slot_from_display_name("checkpoint")
        assert len(_save_slot_from_display_name("x" * 200)) <= 78

    def test_default_load(self, ctx):
        from vnflight.handlers import handle_load
        result = handle_load(ctx, {})
        assert ctx.client.calls[-1] == ("command", ("load", {}))

    def test_named_load(self, ctx):
        from vnflight.handlers import handle_load
        result = handle_load(ctx, {"slot": "checkpoint_1"})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[0] == "command"
        assert cmd_call[1][0] == "load"
        assert cmd_call[1][1]["slot"] == "checkpoint_1"

    def test_after_command_hook_on_load(self, ctx):
        from vnflight.handlers import handle_load
        hook_calls = []
        ctx.hooks.after_command = lambda cmd, result: (hook_calls.append(cmd), result)[1]
        handle_load(ctx, {"slot": "test"})
        assert "load" in hook_calls

    def test_successful_load_resets_passive_overlay_snapshot(self, ctx):
        from vnflight.handlers import handle_load

        ctx.overlay.text_snapshot = ["A previously delivered terminal row."]
        ctx.overlay.screen_key = ("echo_terminal_live",)
        ctx.overlay.delivery_serial = 7
        ctx.overlay.pending_deliveries = [{"id": 7, "text": "pending"}]

        result = handle_load(ctx, {"slot": "checkpoint_1"})

        assert result["ok"] is True
        assert ctx.overlay.text_snapshot == []
        assert ctx.overlay.screen_key == ()
        assert ctx.overlay.delivery_serial == 0
        assert ctx.overlay.pending_deliveries == []

    def test_failed_load_preserves_passive_overlay_snapshot(self, ctx):
        from vnflight.handlers import handle_load

        ctx.overlay.text_snapshot = ["A previously delivered terminal row."]
        ctx.overlay.screen_key = ("echo_terminal_live",)
        ctx.overlay.delivery_serial = 7
        ctx.overlay.pending_deliveries = [{"id": 7, "text": "pending"}]
        ctx.client._command_results["load"] = {
            "ok": False,
            "error": "save is unavailable",
        }

        handle_load(ctx, {"slot": "missing"})

        assert ctx.overlay.text_snapshot == [
            "A previously delivered terminal row.",
        ]
        assert ctx.overlay.screen_key == ("echo_terminal_live",)
        assert ctx.overlay.delivery_serial == 7
        assert ctx.overlay.pending_deliveries == [
            {"id": 7, "text": "pending"},
        ]

    def test_unconfirmed_save_failure_propagates_to_caller(self, ctx):
        """A save the shim never confirmed must reach the agent as non-ok
        (previously the client reported ok:True on timeout and the agent
        believed the save succeeded)."""
        from vnflight.handlers import handle_save
        ctx.client._command_results["save"] = {
            "ok": False,
            "confirmed": False,
            "error": "Command 'save' was submitted but not confirmed "
                     "by the game (no result within timeout).",
        }
        result = handle_save(ctx, {})
        assert result["ok"] is False
        assert "not confirmed" in result["error"]

    def test_unconfirmed_load_failure_propagates_to_caller(self, ctx):
        from vnflight.handlers import handle_load
        ctx.client._command_results["load"] = {
            "ok": False,
            "confirmed": False,
            "error": "Command 'load' was submitted but not confirmed "
                     "by the game (no result within timeout).",
        }
        result = handle_load(ctx, {"slot": "s1"})
        assert result["ok"] is False
        assert "not confirmed" in result["error"]

    def test_acceptance_unknown_load_retires_controls_but_keeps_unread_story(self, ctx):
        from vnflight.handlers import handle_load

        ctx.client.cursor = 88
        ctx.client.last_request_id = "before-load"
        ctx.client._prefetched_events = [{"type": "narration"}]
        ctx.overlay.text_snapshot = ["old terminal row"]
        ctx.client._command_results["load"] = {
            "ok": False,
            "success": False,
            "acceptance_unknown": True,
            "mutation_may_have_applied": True,
            "retry_safe": False,
            "command_nonce": "load-nonce",
        }

        result = handle_load(ctx, {"slot": "s1"})

        assert result["acceptance_unknown"] is True
        assert ctx.client.cursor == 88
        assert ctx.client.last_request_id is None
        assert ctx.client._prefetched_events == [{"type": "narration"}]
        assert ctx.client._delivered_action_events == set()
        assert ctx.overlay.text_snapshot == []

    def test_navigation_reuses_supplied_unknown_command_nonce(self, ctx):
        from vnflight.handlers import handle_advance

        handle_advance(ctx, {"command_nonce": "same-attempt"})

        assert ctx.client.calls[-1] == (
            "command", ("advance", {"_nonce": "same-attempt"}),
        )

    def test_navigation_labels_returned_nonce_as_command_only(self, ctx, monkeypatch):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import handle_advance

        ctx.client._command_results["advance"] = {
            "ok": True,
            "success": True,
            "nonce": "advance-command",
        }

        result = handle_advance(ctx, {})

        assert result["command_nonce"] == "advance-command"
        assert result["nonce_kind"] == "command"
        assert "wait(action_nonce=...)" in result["nonce_guidance"]
        assert "action_nonce" not in result


# ---------------------------------------------------------------------------
# handle_auto_skip
# ---------------------------------------------------------------------------

class TestHandleAutoSkip:

    def test_enable(self, ctx):
        from vnflight.handlers import handle_auto_skip
        result = handle_auto_skip(ctx, {"enabled": True})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[1][0] == "set"
        assert cmd_call[1][1]["key"] == "auto_skip_single_choice"
        assert cmd_call[1][1]["value"] is True
        assert result["command"] == "auto_skip"
        assert result["transport_command"] == "set"
        assert result["mode"] == "update"

    def test_disable(self, ctx):
        from vnflight.handlers import handle_auto_skip
        result = handle_auto_skip(ctx, {"enabled": False})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[1][1]["value"] is False

    def test_query(self, ctx):
        from vnflight.handlers import handle_auto_skip
        result = handle_auto_skip(ctx, {})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[1][0] == "set"
        assert cmd_call[1][1]["key"] == "auto_skip_single_choice"
        assert "value" not in cmd_call[1][1]
        assert result["command"] == "auto_skip"
        assert result["transport_command"] == "set"
        assert result["mode"] == "query"

    def test_reuses_supplied_unknown_command_nonce(self, ctx):
        from vnflight.handlers import handle_auto_skip

        handle_auto_skip(ctx, {
            "enabled": True,
            "command_nonce": "auto-skip-attempt-1",
        })

        assert ctx.client.calls[-1] == (
            "command",
            ("set", {
                "key": "auto_skip_single_choice",
                "value": True,
                "_nonce": "auto-skip-attempt-1",
            }),
        )

    def test_preserves_acceptance_unknown_lifecycle(self, ctx):
        from vnflight.handlers import handle_auto_skip

        ctx.client._command_results["set"] = {
            "ok": False,
            "success": False,
            "acceptance_unknown": True,
            "mutation_may_have_applied": True,
            "retry_safe": False,
            "command_nonce": "auto-skip-attempt-2",
        }

        result = handle_auto_skip(ctx, {"enabled": False})

        assert result["acceptance_unknown"] is True
        assert result["mutation_may_have_applied"] is True
        assert result["retry_safe"] is False
        assert result["command_nonce"] == "auto-skip-attempt-2"
        assert result["command"] == "auto_skip"
        assert result["transport_command"] == "set"
        assert result["mode"] == "update"


# ---------------------------------------------------------------------------
# handle_back
# ---------------------------------------------------------------------------

class TestHandleBack:

    def test_sends_back_command(self, ctx):
        from vnflight.handlers import handle_back
        result = handle_back(ctx, {})
        assert ctx.client.calls[-1] == ("command", ("back", {}))

    def test_labels_returned_nonce_as_command_only(self, ctx, monkeypatch):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import handle_back

        ctx.client._command_results["back"] = {
            "ok": True,
            "success": True,
            "nonce": "back-command",
        }

        result = handle_back(ctx, {})

        assert result["command_nonce"] == "back-command"
        assert result["nonce_kind"] == "command"
        assert "wait(action_nonce=...)" in result["nonce_guidance"]

    def test_called_screen_refusal_points_the_caller_at_rewind(self, ctx):
        """back() refused 4/4 recorded times on this game's `call screen`
        consoles.  That refusal is by design (a generic Return() cannot
        safely guess a called screen's return value -- see the shim's
        ``_vnf_cmd_back``), so the fix is an ACTIONABLE message rather than
        a routing change: it names the screen and points at rewind() as
        the tool that DOES roll back through it.  The handler is a pure
        passthrough here; this pins that the shim's improved wording
        survives unmodified to the caller."""
        from vnflight.handlers import handle_back

        ctx.client._command_results["back"] = {
            "ok": False,
            "success": False,
            "error": (
                "Screen 'observatory_hud' is a custom called screen; "
                "generic 'back' cannot safely choose its return value. "
                "Use act() on its visible Close or Release control, or "
                "call rewind() to roll back through it (rewind moves the "
                "story backward through the console; back never does)."
            ),
        }

        result = handle_back(ctx, {})

        assert result["success"] is False
        assert "observatory_hud" in result["error"]
        assert "rewind()" in result["error"]
        assert "act() on its visible Close or Release control" in result["error"]


# ---------------------------------------------------------------------------
# handle_back_all
# ---------------------------------------------------------------------------
class TestHandleBackAll:
    """Climb out of nested overlays in one call (in Roadwarden, eating a
    chicken was five calls, four of them Return). Reverses navigation
    only; the shim's overlays_only refusal is the stop, never a bare
    Return() into the story."""

    def _script(self, ctx, monkeypatch, results):
        from vnflight import handlers
        monkeypatch.setattr(navigation_handlers, "_BACK_ALL_SETTLE_S", 0)
        queue = list(results)

        def command(cmd_name, **args):
            ctx.client.calls.append(("command", (cmd_name, args)))
            return queue.pop(0)

        ctx.client.command = command

    def test_closes_until_the_shim_says_nothing_to_close(self, ctx, monkeypatch):
        from vnflight.handlers import handle_back_all
        self._script(ctx, monkeypatch, [
            {"ok": True, "success": True, "note": "Hide 'item_detail' queued."},
            {"ok": True, "success": True, "note": "Hide 'inventory' queued."},
            {"ok": False, "success": False, "nothing_to_close": True,
             "error": "Nothing to close: no overlay or menu screen is showing."},
        ])

        result = handle_back_all(ctx, {})

        backs = [c for c in ctx.client.calls if c[0] == "command" and c[1][0] == "back"]
        assert len(backs) == 3
        assert all(c[1][1].get("overlays_only") is True for c in backs)
        assert result["closed"] == 2
        assert result["stopped_by"] == "nothing_to_close"
        assert "error" not in result
        assert result["text"].startswith("back_all: closed 2 screens.")
        # It ends by rendering the current state, like state() would.
        assert ("state", {"timeout": 3.0}) in ctx.client.calls

    def test_a_refusal_stops_the_loop_and_is_reported_as_is(self, ctx, monkeypatch):
        from vnflight.handlers import handle_back_all
        self._script(ctx, monkeypatch, [
            {"ok": True, "success": True, "note": "Hide 'shop' queued."},
            {"ok": False, "success": False, "error":
             "Screen 'observatory_hud' is a custom called screen; generic "
             "'back' cannot safely choose its return value."},
        ])

        result = handle_back_all(ctx, {})

        assert result["closed"] == 1
        # A step without non-execution evidence is a failure; after a
        # close the batch is partial progress and its summary names the stop.
        assert result["stopped_by"] == "failure" and result["partial"] is True
        assert result["success"] is True
        assert "observatory_hud" in result["text"]

    def test_nothing_open_is_a_clean_no_op(self, ctx, monkeypatch):
        from vnflight.handlers import handle_back_all
        self._script(ctx, monkeypatch, [
            {"ok": False, "success": False, "nothing_to_close": True,
             "error": "Nothing to close: no overlay or menu screen is showing."},
        ])

        result = handle_back_all(ctx, {})

        assert result["closed"] == 0
        assert "error" not in result
        assert result["text"].startswith("back_all: closed 0 screens.")

    def test_bounded_when_something_keeps_reopening(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_back_all
        self._script(ctx, monkeypatch, [
            {"ok": True, "success": True, "note": "Hide 'x' queued."}
        ] * (handlers._BACK_ALL_MAX_STEPS + 3))

        result = handle_back_all(ctx, {})

        assert result["closed"] == handlers._BACK_ALL_MAX_STEPS
        assert result["stopped_by"] == "max_steps"
        assert "8-step limit" in result["warning"]
        assert "Inspect the current state" in result["warning"]
        assert "reopens" not in result["warning"]

    def test_runs_inside_the_presentation_lane(self):
        """back_all was missing from the lane registry, so it
        sent commands while wait() owned the lane."""
        import time
        from vnflight import handlers, presentation_lane

        assert "back_all" in presentation_lane._PRESENTATION_RESULT_TOOLS
        ctx = handlers.HandlerContext(client=MockClient())
        ctx._presentation_call_name = "wait"
        ctx._presentation_call_started_at = time.monotonic() - 1.0
        ctx._presentation_call_lock.acquire()
        try:
            result = handlers.handle_tool(ctx, "back_all", {})
        finally:
            ctx._presentation_call_lock.release()

        assert result["reason"] == "presentation_call_in_flight"
        assert not [c for c in ctx.client.calls if c[0] == "command"]

    def test_deadline_bounds_the_climb_and_the_final_state_read(self, ctx, monkeypatch):
        """The final state read once ignored the call deadline."""
        import time
        from vnflight.handlers import handle_back_all
        self._script(ctx, monkeypatch, [
            {"ok": True, "success": True},
            {"ok": True, "success": True},
            {"ok": False, "success": False, "nothing_to_close": True},
        ])

        # Expired before the first step: no back sent, no state read.
        result = handle_back_all(ctx, {"_result_deadline": time.monotonic() - 1})
        assert result["closed"] == 0
        assert result["stopped_by"] == "deadline"
        assert "time budget" in result["warning"]
        assert not [c for c in ctx.client.calls if c[0] in ("command", "state")]

        # A result-only deadline also bounds every back command:
        # the transport helper reads _transport_deadline.
        backs = [c for c in ctx.client.calls if c[0] == "command" and c[1][0] == "back"]
        assert backs == []
        ctx.client.calls.clear()
        self._script(ctx, monkeypatch, [
            {"ok": False, "success": False, "nothing_to_close": True},
        ])
        handle_back_all(ctx, {"_result_deadline": time.monotonic() + 5.0})
        backs = [c for c in ctx.client.calls if c[0] == "command" and c[1][0] == "back"]
        assert backs and isinstance(backs[0][1][1].get("_deadline"), float)

        # A live deadline is forwarded to the state read.
        self._script(ctx, monkeypatch, [
            {"ok": True, "success": True},
            {"ok": True, "success": True},
            {"ok": False, "success": False, "nothing_to_close": True},
        ])
        seen = {}
        real_state = ctx.client.state

        def state(*, timeout=3.0):
            seen["timeout"] = timeout
            return real_state(timeout=timeout)

        ctx.client.state = state
        result = handle_back_all(ctx, {"_result_deadline": time.monotonic() + 2.0})
        assert result["closed"] == 2
        assert seen["timeout"] <= 2.0 + 1e-6

    def test_hooks_fire_once_for_the_whole_climb(self, ctx, monkeypatch):
        from vnflight.handlers import HandlerContext, Hooks, handle_back_all
        seen = []
        ctx = HandlerContext(
            client=ctx.client,
            hooks=Hooks(before_action=lambda name, args: seen.append(name)))
        self._script(ctx, monkeypatch, [
            {"ok": True, "success": True},
            {"ok": True, "success": True},
            {"ok": False, "success": False, "nothing_to_close": True},
        ])

        handle_back_all(ctx, {})

        assert seen == ["back_all"]


# ---------------------------------------------------------------------------
# story navigation controls
# ---------------------------------------------------------------------------

class TestHandleStoryNavigation:

    @pytest.mark.parametrize(
        ("handler_name", "command_name"),
        [
            ("handle_advance", "advance"),
            ("handle_rewind", "rewind"),
            ("handle_replay", "replay"),
        ],
    )
    def test_sends_story_navigation_command(self, ctx, handler_name, command_name):
        import vnflight.handlers as handlers

        handler = getattr(handlers, handler_name)
        result = handler(ctx, {})

        commands = [call for call in ctx.client.calls if call[0] == "command"]
        # A rewind then reads where it landed (state reads, no other command).
        assert commands == [("command", (command_name, {}))]
        assert result["ok"] is True

    def test_story_navigation_calls_before_action_hook(self, ctx):
        from vnflight.handlers import Hooks, handle_advance

        calls = []
        ctx.hooks = Hooks(before_action=lambda name, payload: calls.append((name, payload)))

        handle_advance(ctx, {"reason": "test"})

        assert calls == [("advance", {"reason": "test"})]

    def test_advance_menu_race_exposes_current_choice_without_mutating(self, ctx):
        from vnflight.handlers import handle_advance

        ctx.client._command_results["advance"] = {
            "ok": False,
            "success": False,
            "reason": "choice_active",
            "error": "Cannot advance while a game menu is active.",
            "nonce": "advance-race",
        }
        ctx.client._state = _menu_state(
            "Signal processing", "Systems engineering",
            request_id="specialization",
        )

        result = handle_advance(ctx, {})

        assert result["ok"] is False
        assert result["success"] is False
        assert result["error"] == "Cannot advance while a game menu is active."
        assert "Signal processing" in result["pending"]
        assert result["_data"]["_pending_raw"]["id"] == "specialization"
        assert result["command_nonce"] == "advance-race"
        assert result["_advance_menu_race_exposed"] is True

    def test_advance_menu_race_uses_fresh_cache_after_deadline(self, ctx):
        import time

        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import handle_advance

        ctx.client._command_results["advance"] = {
            "ok": False,
            "success": False,
            "reason": "choice_active",
            "error": "Cannot advance while a game menu is active.",
            "nonce": "advance-race",
        }
        state = _menu_state(
            "Signal processing", "Systems engineering",
            request_id="specialization",
        )
        pending = state["pending_request"]
        pending["_seq"] = ctx.client.cursor = 5  # This menu's story has been delivered.
        ctx.client.last_actionable_snapshot = actionable_state_snapshot(state)
        from vnflight.presentation import presentation_from_state
        ctx.client.last_presentation = presentation_from_state(_state_with_decision(state))
        ctx.client._fresh_cached_pending = lambda: pending

        result = handle_advance(ctx, {
            "_result_deadline": time.monotonic() - 1.0,
        })

        assert result["ok"] is False
        assert result["success"] is False
        assert result["error"] == "Cannot advance while a game menu is active."
        assert "Signal processing" in result["pending"]
        assert result["_data"]["_pending_raw"]["id"] == "specialization"
        assert presentation_snapshot(result["_data"]) == (
            actionable_state_snapshot(state)
        )
        assert result["_advance_menu_race_exposed"] is True
        assert not any(name == "state" for name, _ in ctx.client.calls)

    def test_advance_menu_race_state_failure_keeps_original_refusal(
        self, ctx, monkeypatch,
    ):
        from vnflight.handlers import handle_advance

        refusal = {
            "ok": False,
            "success": False,
            "reason": "choice_active",
            "error": "Cannot advance while a game menu is active.",
        }
        ctx.client._command_results["advance"] = dict(refusal)
        monkeypatch.setattr(
            ctx.client, "state", lambda **_kwargs: (_ for _ in ()).throw(
                OSError("bridge unavailable")))

        result = handle_advance(ctx, {})

        assert result == refusal


# ---------------------------------------------------------------------------
# handle_state
# ---------------------------------------------------------------------------

class TestHandleState:

    def test_brief_mode(self, ctx):
        from vnflight.handlers import handle_state
        ctx.client._state = {
            "status": "playing",
            "stats": {"hp": 10, "mp": 5},
        }
        result = handle_state(ctx, {"brief": True})
        # Should return formatted text with stats.
        assert isinstance(result, dict)

    def test_verbose_mode(self, ctx):
        from vnflight.handlers import handle_state
        ctx.client._state = {
            "status": "playing",
            "stats": {"hp": 10},
            "inventory": [{"name": "Sword"}],
        }
        result = handle_state(ctx, {"brief": False})
        assert isinstance(result, dict)

    def test_main_menu_screen_in_state_snapshot_overrides_stale_context(self, ctx):
        from vnflight.handlers import handle_state
        ctx.client._state = {
            "status": "running",
            "context": {"context": "in_game"},
            "gameplay_seen": False,
            "config": {
                "auto_advance": True,
                "auto_advance_delay": 0.3,
                "infer_endings": None,
            },
            "game_state": {
                "stats": {"_summary": "Evidence: 0", "evidence_count": 0},
                "screen_buttons": [],
            },
        }
        ctx.client._state["screen"] = ctx.client._screen = {
            "main_menu": True,
            "screens": ["menu"],
            "buttons": [
                {"label": "Start", "screen": "menu", "actions": ["Start"]},
                {"label": "Load", "screen": "menu", "actions": ["ShowMenu"]},
                {"label": "Quit", "screen": "menu", "actions": ["Quit"]},
            ],
        }

        result = handle_state(ctx, {"brief": False})

        assert result["_data"]["_effective_status"] == "screen_actions"
        assert "stats" not in result["_data"]
        assert "Start" in result["buttons"]
        assert "Load" in result["buttons"]
        assert result.get("status") != "playing"
        assert "Config:" not in result.get("_footer", "")

    def test_state_footer_reports_no_config(self, ctx):
        from vnflight.handlers import handle_state
        ctx.client._state = {
            "status": "running",
            "context": {"context": "in_game"},
            "gameplay_seen": True,
            "config": {
                "auto_advance": False,
                "auto_advance_delay": 0.3,
                "infer_endings": None,
            },
            "game_state": {
                "stats": {"_summary": "Evidence: 0"},
                "screen_buttons": [],
            },
        }
        ctx.client._screen = None

        footer = handle_state(ctx, {"brief": False}).get("_footer", "")

        assert footer == "  Evidence: 0"

    def test_pre_game_state_does_not_claim_playing_before_screen_arrives(self, ctx):
        from vnflight.handlers import handle_state
        ctx.client._state = {
            "status": "running",
            "context": {"context": "in_game"},
            "gameplay_seen": False,
            "config": {
                "auto_advance": True,
                "auto_advance_delay": 0.3,
                "infer_endings": None,
            },
            "game_state": {"screen_buttons": []},
            "transcript": [
                {"type": "context", "context": "in_game", "_seq": 1},
            ],
        }
        ctx.client._screen = None

        result = handle_state(ctx, {"brief": False})

        assert result["status"] == "starting"
        assert result["_data"]["_effective_status"] == "starting"
        assert result["_data"]["_lifecycle"]["awaiting_first_interaction"] is True
        assert "Config:" not in result.get("_footer", "")

        ctx.client._state["screen"] = ctx.client._screen = {
            "main_menu": True,
            "screens": ["menu"],
            "buttons": [
                {"label": "Start", "screen": "menu", "actions": ["Start"]},
                {"label": "Load", "screen": "menu", "actions": ["ShowMenu"]},
            ],
        }

        ready = handle_state(ctx, {"brief": False})

        assert ready["_data"]["_effective_status"] == "screen_actions"
        assert "Start" in ready["buttons"]
        assert "Load" in ready["buttons"]


# ---------------------------------------------------------------------------
# handle_inspect
# ---------------------------------------------------------------------------

class TestHandleInspect:

    def test_returns_raw_state(self, ctx):
        from vnflight.handlers import handle_inspect
        ctx.client._state = {
            "status": "playing",
            "config": {"game": "test"},
            "pending_request": {"type": "choice_request", "id": "abc"},
            "inventory": [{"name": "Key"}],
            "stats": {"hp": 5},
            "screens": ["main_menu"],
            "interactions": [{"label": "Button"}],
        }
        result = handle_inspect(ctx, {})
        assert result["status"] == "playing"
        assert result["pending_request"]["id"] == "abc"
        assert result["slot_prefix"] == "/test"


# ---------------------------------------------------------------------------
# handle_command
# ---------------------------------------------------------------------------

class TestHandleCommand:

    def test_sends_command(self, ctx):
        from vnflight.handlers import handle_command
        result = handle_command(ctx, {"name": "eval", "args": {"expr": "1+1"}})
        cmd_call = ctx.client.calls[-1]
        assert cmd_call[1][0] == "eval"
        assert cmd_call[1][1]["expr"] == "1+1"

    def test_missing_name(self, ctx):
        from vnflight.handlers import handle_command
        result = handle_command(ctx, {})
        assert "error" in result


# ---------------------------------------------------------------------------
# handle_progress
# ---------------------------------------------------------------------------

class TestHandleProgress:

    def test_sends_progress_command(self, ctx):
        from vnflight.handlers import handle_progress
        result = handle_progress(ctx, {})
        assert ctx.client.calls[-1] == ("command", ("progress", {}))

    def test_error_passthrough(self, ctx):
        from vnflight.handlers import handle_progress
        ctx.client._command_results["progress"] = {"ok": False, "error": "No mod"}
        result = handle_progress(ctx, {})
        assert "error" in result


# ---------------------------------------------------------------------------
# handle_tool dispatcher
# ---------------------------------------------------------------------------

class TestHandleTool:

    def test_dispatches_known_tool(self, ctx):
        from vnflight.handlers import handle_tool
        ctx.client._screenshot = "abc123"
        result = handle_tool(ctx, "screenshot", {})
        assert "screenshot_base64" in result

    @pytest.mark.parametrize("tool_name", ["advance", "rewind", "replay"])
    def test_dispatches_story_navigation_tools(self, ctx, tool_name):
        from vnflight.handlers import handle_tool

        result = handle_tool(ctx, tool_name, {})

        commands = [call for call in ctx.client.calls if call[0] == "command"]
        # A rewind then reads where it landed (state reads, no other command).
        assert commands == [("command", (tool_name, {}))]
        assert result["ok"] is True

    def test_unknown_tool(self, ctx):
        from vnflight.handlers import handle_tool
        result = handle_tool(ctx, "nonexistent", {})
        assert "error" in result
        assert "nonexistent" in result["error"]

    def test_lazy_attach_runs_inside_lane_and_resets_old_source_ledgers(
        self, ctx, monkeypatch,
    ):
        from vnflight import presentation_lane
        from vnflight import handlers

        observed = []
        ctx.client.slot_prefix = ""
        ctx.overlay.pending_deliveries = [{"id": 1, "text": "old row"}]
        ctx.overlay.timeline_source_sequences = {"old-source": 9}

        def attach():
            assert ctx._presentation_call_lock.locked()
            ctx.client.slot_prefix = "/7"

        def inspect(call_ctx, _params):
            observed.append(list(call_ctx.overlay.pending_deliveries))
            return {"ok": True}

        ctx.hooks.ensure_attached = attach
        monkeypatch.setitem(handlers._HANDLERS, "_test_attach", inspect)
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {"_test_attach"},
        )

        result = handlers.handle_tool(ctx, "_test_attach", {})

        assert result == {"ok": True, "action_outcome": "applied"}
        assert observed == [[]]
        assert ctx.overlay.timeline_source_sequences == {}

    def test_binding_transition_refuses_while_live_call_owns_lane(self, ctx):
        from vnflight.handlers import run_presentation_transition

        ctx._presentation_call_lock.acquire()
        try:
            called = []
            result = run_presentation_transition(
                ctx, lambda: called.append(True) or {"ok": True})
        finally:
            ctx._presentation_call_lock.release()

        assert result["reason"] == "presentation_call_in_flight"
        assert called == []

    def test_explicit_rebind_resets_ledgers_even_when_binding_text_is_same(
        self, ctx,
    ):
        from vnflight.handlers import run_presentation_transition

        ctx.client.bridge_url = "http://127.0.0.1:9000"
        ctx.client.slot_prefix = "/7"
        ctx.overlay.pending_deliveries = [{"id": 1, "text": "old row"}]
        ctx.overlay.timeline_source_sequences = {"old-source": 9}

        result = run_presentation_transition(
            ctx, lambda: {"ok": True}, reset_context=True)

        assert result == {"ok": True}
        assert ctx.overlay.pending_deliveries == []
        assert ctx.overlay.timeline_source_sequences == {}

    def test_failed_forced_transition_preserves_same_binding_ledgers(self, ctx):
        from vnflight.handlers import run_presentation_transition

        ctx.client.slot_prefix = "/7"
        pending = [{"id": 1, "text": "still owed"}]
        ctx.overlay.pending_deliveries = list(pending)

        result = run_presentation_transition(
            ctx,
            lambda: {"error": "bridge did not start"},
            reset_context=True,
        )

        assert result == {"error": "bridge did not start"}
        assert ctx.overlay.pending_deliveries == pending

    def test_transition_exception_resets_ledgers_after_binding_changed(self, ctx):
        from vnflight.handlers import run_presentation_transition

        ctx.client.slot_prefix = "/old"
        ctx.overlay.pending_deliveries = [{"id": 1, "text": "old row"}]

        def switch_then_fail():
            ctx.client.slot_prefix = "/new"
            raise RuntimeError("status read failed")

        with pytest.raises(RuntimeError, match="status read failed"):
            run_presentation_transition(ctx, switch_then_fail)

        assert ctx.overlay.pending_deliveries == []


# ---------------------------------------------------------------------------
# handle_wait (basic — full wait tests are in test_tools.py)
# ---------------------------------------------------------------------------

class TestHandleWait:

    def test_empty_wait(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        result = handle_wait(ctx, {"timeout": 5})
        assert isinstance(result, dict)

    def test_dialogue_events(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[
                {"type": "dialogue", "character": "Alice", "text": "Hello!"},
                {"type": "narration", "text": "She waved."},
            ],
        )
        result = handle_wait(ctx, {"timeout": 5})
        assert "text" in result
        assert "Alice" in result["text"]
        assert "waved" in result["text"]

    def test_wait_keeps_spoken_question_before_choice_request(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[
                {
                    "type": "dialogue",
                    "character": "Alex",
                    "text": "What do you do?",
                },
                {
                    "type": "choice_request",
                    "id": "new-menu",
                    "choices": ["Go inside"],
                },
            ],
            pending={
                "type": "choice_request",
                "id": "new-menu",
                "choices": ["Go inside"],
            },
        )

        result = handle_wait(ctx, {"timeout": 5})

        assert "pending" in result
        assert "Go inside" in result["pending"]
        assert result["text"] == "[Alex] What do you do?"

    def test_pending_choices(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[],
            pending={
                "type": "choice_request",
                "choices": ["Yes", "No"],
                "id": "c1",
            },
        )
        result = handle_wait(ctx, {"timeout": 5})
        assert "pending" in result

    def test_wait_uses_live_game_state_choices_over_stale_pending(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[],
            pending={
                "type": "choice_request",
                "id": "rw-potion",
                "choices": ["I approach Robin.", "I go outside."],
                "full_items": [
                    {"label": "I approach Robin.", "is_disabled": False},
                    {
                        "label": "I’m too exhausted to brew potions. (Required vitality: 1) (disabled)",
                        "is_disabled": True,
                    },
                    {"label": "I go outside.", "is_disabled": False},
                ],
            },
        )
        ctx.client._game_state = {
            "choices": [
                "I approach Robin.",
                "I go outside.",
                "[cost] I go downstairs, to the alchemy set.",
            ],
            "full_items": [
                {"label": "I approach Robin.", "is_disabled": False},
                {"label": "I go outside.", "is_disabled": False},
                {
                    "label": "[cost] I go downstairs, to the alchemy set.",
                    "is_disabled": False,
                },
            ],
        }

        ctx.client._state = {"pending_request": ctx.client._wait_result.pending,
                             "game_state": ctx.client._game_state}
        result = handle_wait(ctx, {"timeout": 5})

        assert "[cost] I go downstairs" in result["pending"]
        assert "too exhausted" not in result["pending"]

    def test_scoped_successor_event_replaces_consumed_pending_identity(
        self, ctx
    ):
        """A trailing choice event owns both the rendered menu and its id."""
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import handle_wait

        consumed = {
            "type": "choice_request",
            "id": "consumed-menu",
            "choices": ["Tell him.", "Say nothing."],
        }
        successor = {
            "type": "choice_request",
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
            "_seq": 45,
        }
        ctx.client._wait_result = MockWaitResult(
            events=[
                {"type": "dialogue", "character": "Marcus", "text": "What?"},
                successor,
            ],
            # This is the settle-time snapshot from before the successor
            # request reached the scoped transaction journal.
            pending=consumed,
        )
        ctx.client._game_state = {
            "choices": ["Continue", "Wait"],
            "interactions": [
                {
                    "type": "choice", "source": "choice", "index": 1,
                    "display_label": "Continue",
                },
                {
                    "type": "choice", "source": "choice", "index": 2,
                    "display_label": "Wait",
                },
            ],
        }

        ctx.client._state = {"pending_request": successor,
                             "game_state": ctx.client._game_state}
        result = handle_wait(ctx, {"timeout": 5, "action_nonce": "act-1"})

        expected_snapshot = actionable_state_snapshot({
            "pending_request": successor,
            "game_state": ctx.client._game_state,
        })
        assert "1: Continue" in result["pending"]
        assert result["_pending_raw"]["id"] == "successor-menu"
        assert presentation_snapshot(result["_data"]) == expected_snapshot

    def test_wait_replaces_stale_pending_with_current_state_pending(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "You arrive."}],
            pending={
                "type": "choice_request",
                "id": "western-crossroads",
                "choices": [
                    "I approach the western signpost.",
                    "I approach the eastern signpost.",
                ],
            },
        )
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "coopers-mill",
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
            },
            "game_state": {
                "choices": [
                    "I go to the main square.",
                    "I go to Elpis, the druidess.",
                ],
                "full_items": [
                    {"label": "I go to the main square.", "is_disabled": False},
                    {"label": "I go to Elpis, the druidess.", "is_disabled": False},
                ],
            },
        }

        result = handle_wait(ctx, {"timeout": 5})

        assert "I go to the main square" in result["pending"]
        assert "western signpost" not in result["pending"]
        assert result["_data"]["pending"]["id"] == "coopers-mill"

    def test_stream_closed(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(events=[], stream_closed=True)
        result = handle_wait(ctx, {})
        assert result.get("stream_closed") is True
        assert "ended" not in result

    def test_wait_includes_game_state_summary_footer(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(events=[])
        ctx.client._game_state = {
            "stats": {
                "_summary": "Day 5/40 | 15h before dusk | HP 4/4",
            }
        }
        result = handle_wait(ctx, {})
        assert result.get("_footer") == "  Day 5/40 | 15h before dusk | HP 4/4"

    def test_wait_hides_frozen_run_footer_at_main_menu(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(events=[])
        ctx.client._game_state = {
            "progress_frozen": True,
            "stats": {
                "_summary": "Evidence: 14 | Signal: 100% | ARIA: 56%",
                "evidence_count": 14,
            },
        }
        ctx.client._state = {
            "status": "running",
            "context": {"context": "main_menu"},
            "game_state": ctx.client._game_state,
        }

        result = handle_wait(ctx, {})

        assert "_footer" not in result
        assert "stats" not in result["_data"]

    def test_scoped_wait_keeps_title_buttons_on_an_open_stream(self, ctx):
        """The final action can settle just before its title-return event."""
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[],
            screen={
                "main_menu": True,
                "buttons": [
                    {"label": "Start", "action_names": ["Start"],
                     "action_strs": ["Start label=start"]},
                    {"label": "Load", "action_names": ["ShowMenu"],
                     "action_strs": ["ShowMenu screen=load"]},
                ],
            },
            transaction={
                "action_nonce": "final-act",
                "action_id": 48,
                "transaction_state": "settled",
                "pending": False,
            },
        )
        ctx.client._game_state = {
            "progress_frozen": True,
            "interactions": [],
        }
        ctx.client._state = {
            "status": "running",
            "context": {"context": "main_menu"},
        }

        result = handle_wait(ctx, {
            "action_nonce": "final-act", "format": "json", "timeout": 5,
        })

        assert "stream_closed" not in result
        assert [
            label
            for labels in result["buttons"].values()
            for label in labels
        ] == ["Start", "Load"]
        assert result["transaction_state"] == "settled"

    def test_wait_title_snapshot_on_running_state_is_not_closed(self, ctx):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[],
            screen={
                "main_menu": True,
                "buttons": [
                    {"label": "Start", "action_names": ["Start"],
                     "action_strs": ["Start label=start"]},
                ],
            },
        )
        ctx.client._game_state = {
            "progress_frozen": True,
            "interactions": [],
        }
        ctx.client._state = {
            "status": "running",
            "context": {"context": "in_game"},
        }

        result = handle_wait(ctx, {"format": "json", "timeout": 5})

        assert "stream_closed" not in result
        assert any(name == "state" for name, _value in ctx.client.calls)

    def test_wait_newer_closed_state_overrides_open_snapshot(self, ctx):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[],
            screen={
                "main_menu": True,
                "buttons": [
                    {"label": "Start", "action_names": ["Start"],
                     "action_strs": ["Start label=start"]},
                ],
            },
        )
        ctx.client._game_state = {
            "interactions": [],
        }
        ctx.client._state = {
            "status": "ended",
            "context": {"context": "main_menu"},
        }

        result = handle_wait(ctx, {"format": "json", "timeout": 5})

        # A status read is not a transcript barrier (contract audit V-A): the
        # dead controls go, the closure itself arrives with the final rows.
        assert "stream_closed" not in result
        assert not result.get("buttons") and not result.get("controls")
        assert "closing" in result.get("closure_note", "")
        assert any(name == "state" for name, _value in ctx.client.calls)

    def test_wait_stream_closure_survives_failed_lifecycle_confirmation(
        self, ctx,
    ):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(events=[], stream_closed=True)
        ctx.client._game_state = {
            "interactions": [],
        }

        def fail_state(*, timeout=3.0):
            ctx.client.calls.append(("state", {"timeout": timeout}))
            raise TimeoutError("lifecycle read timed out")

        ctx.client.state = fail_state

        result = handle_wait(ctx, {"format": "json", "timeout": 5})

        assert result["stream_closed"] is True
        assert any(name == "state" for name, _value in ctx.client.calls)

    def test_wait_title_return_row_alone_does_not_close_the_stream(
        self, ctx,
    ):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "left_to_title", "_seq": 7}])
        ctx.client._game_state = {
            "interactions": [],
        }
        ctx.client._state = {
            "status": "running",
            "context": {"context": "in_game"},
        }

        result = handle_wait(ctx, {"format": "json", "timeout": 5})

        assert "stream_closed" not in result
        assert result["lifecycle"] == [{"type": "left_to_title", "seq": 7}]

    @pytest.mark.parametrize("etype, end_reason", [
        ("process_gone", "process_exit"), ("process_exiting", "quit")])
    def test_wait_preserves_the_process_closure_reason(
        self, ctx, etype, end_reason,
    ):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[{"type": etype, "reason": end_reason, "_seq": 9}],
            stream_closed=True)
        ctx.client._game_state = {
            "interactions": [],
        }
        ctx.client._state = {
            "status": "ended",
            "end_reason": end_reason,
            "context": {"context": "in_game"},
        }

        result = handle_wait(ctx, {"format": "json", "timeout": 5})

        assert result["stream_closed"] is True
        assert result["lifecycle"] == [{"type": etype, "reason": end_reason, "seq": 9}]
        assert any(name == "state" for name, _value in ctx.client.calls)

    def test_authoritative_pending_merge_replaces_stale_footer(self):
        from vnflight.handlers import _merge_decision_data

        data = {
            "_footer": "  Evidence: 10 | Storm: 0/3 | Time left: 4h 05m",
            "pending": {"id": "old"},
        }
        current = {
            "_stats_summary": "Evidence: 11 | Storm: 1/3 | Time left: 3h 50m",
            "pending": {"id": "next"},
        }

        _merge_decision_data(
            data,
            current,
            replace_pending=True,
            replace_footer=True,
        )

        assert data["_footer"] == (
            "  Evidence: 11 | Storm: 1/3 | Time left: 3h 50m")

    @pytest.mark.parametrize("status", ["screen_actions", "playing", None, {},
                                        {"stats": [{"stat": "evidence", "value": 2}]}])
    def test_decision_merge_preserves_screen_and_wait_status_shapes(self, status):
        from vnflight.handlers import _merge_decision_data

        data = {"status": status, "pending": {"id": "old"}}
        _merge_decision_data(data, {
            "buttons": [{"label": "Return"}],
            "stats": {"evidence": 2}, "_stats_summary": "Evidence: 2",
        }, replace_pending=True, replace_footer=True)
        assert data["status"] == status
        assert "pending" not in data
        assert data["buttons"] == [{"label": "Return"}]
        assert data["_footer"] == "  Evidence: 2"

    def test_decision_merge_still_rejects_footer_conflicting_with_wait_deltas(self):
        from vnflight.handlers import _merge_decision_data

        data = {"status": {"stats": [{"stat": "evidence", "value": 3}]},
                "_footer": "old"}
        _merge_decision_data(data, {"stats": {"evidence": 2},
                                   "_stats_summary": "Evidence: 2"}, replace_footer=True)
        assert "_footer" not in data

    def test_wait_refreshes_transient_single_enter_screen(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[],
            pending=None,
            screen={
                "buttons": [
                    {"label": "Enter", "screen": "main_menu", "actions": ["Jump"]},
                ],
            },
        )
        fresh_screen = {
            "buttons": [
                {"label": "Continue", "screen": "main_menu", "actions": ["Jump"]},
                {"label": "New Game", "screen": "main_menu", "actions": ["Jump"]},
                {"label": "Settings", "screen": "main_menu", "actions": ["ShowMenu"]},
            ],
        }
        ctx.client._screen = fresh_screen

        result = handle_wait(ctx, {"timeout": 5})

        buttons = result.get("buttons", "")
        assert "New Game" in buttons
        assert "Enter" not in buttons

    def test_wait_keeps_single_enter_screen_without_fresher_state(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[],
            pending=None,
            screen={
                "buttons": [
                    {"label": "Enter", "screen": "main_menu", "actions": ["Jump"]},
                ],
            },
        )

        result = handle_wait(ctx, {"timeout": 5})

        assert "Enter" in result.get("buttons", "")

    def test_wait_merges_decision_from_state_after_timeout(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "A scene finishes."}],
            pending=None,
        )
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "next-1",
                "choices": ["Open the door", "Wait"],
            },
            "inventory": {"current": [], "version": 0},
        }

        result = handle_wait(ctx, {"timeout": 5})

        assert "A scene finishes." in result["text"]
        assert "CHOICE REQUIRED" in result["pending"]
        assert "Open the door" in result["pending"]

    def test_wait_drops_resolved_choice_synthesized_from_stale_interactions(
        self, ctx,
    ):
        import json
        from vnflight.handlers import handle_wait

        choices = ["Talk about the storm.", "Leave him to it."]
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "dialogue", "text": "I am holding up."}],
            transaction={
                "transaction_state": "settled",
                "resolved_as": "choice",
                "initial_request_id": "old-menu",
                "initial_request_content_signature": json.dumps({
                    "choices": choices,
                }),
            },
        )
        ctx.client._game_state = {"interactions": [
            {
                "type": "choice", "source": "choice", "index": index,
                "display_label": label, "disabled": False,
            }
            for index, label in enumerate(choices, 1)
        ]}

        result = handle_wait(ctx, {
            "timeout": 1, "action_nonce": "resolved-choice",
        })

        assert "I am holding up." in result["text"]
        assert "pending" not in result

    def test_wait_keeps_different_synthetic_successor_choice(self, ctx):
        import json
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "dialogue", "text": "One answer leads on."}],
            transaction={
                "transaction_state": "settled",
                "resolved_as": "choice",
                "initial_request_id": "old-menu",
                "initial_request_content_signature": json.dumps({
                    "choices": ["Old answer.", "Old exit."],
                }),
            },
        )
        ctx.client._game_state = {"interactions": [{
            "type": "choice", "source": "choice", "index": 1,
            "display_label": "Fresh follow-up.", "disabled": False,
        }]}

        result = handle_wait(ctx, {
            "timeout": 1, "action_nonce": "resolved-choice",
        })

        assert "Fresh follow-up." in result["pending"]

    def test_wait_keeps_synthetic_choice_when_transaction_failed(self, ctx):
        import json
        from vnflight.handlers import handle_wait

        choices = ["Try again.", "Leave."]
        ctx.client._wait_result = MockWaitResult(
            transaction={
                "transaction_state": "failed",
                "resolved_as": "choice",
                "initial_request_content_signature": json.dumps({
                    "choices": choices,
                }),
            },
        )
        ctx.client._game_state = {"interactions": [
            {
                "type": "choice", "source": "choice", "index": index,
                "display_label": label, "disabled": False,
            }
            for index, label in enumerate(choices, 1)
        ]}

        result = handle_wait(ctx, {
            "timeout": 1, "action_nonce": "failed-choice",
        })

        assert "Try again." in result["pending"]

    def test_wait_appends_late_story_after_pending_from_transcript(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[
                {"_seq": 10, "type": "input_request", "prompt": "Place?"},
                {
                    "_seq": 11,
                    "type": "choice_request",
                    "choices": ["How about...", "Thanks."],
                },
            ],
            pending={
                "id": "next",
                "type": "choice_request",
                "choices": ["How about...", "Thanks."],
            },
        )
        ctx.client._state = {
            "pending_request": {
                "id": "next",
                "type": "choice_request",
                "choices": ["How about...", "Thanks."],
            },
        }
        ctx.client._transcript = [
            {"_seq": 10, "type": "input_request", "prompt": "Place?"},
            {
                "_seq": 11,
                "type": "choice_request",
                "choices": ["How about...", "Thanks."],
            },
            {"_seq": 12, "type": "narration", "text": "I live in Bracken."},
        ]

        result = handle_wait(ctx, {"timeout": 5})

        assert "I live in Bracken." in result["text"]
        assert "How about" in result["pending"]

    def test_wait_delivers_prefetched_story_before_later_transcript_rescue(
        self, ctx,
    ):
        """Start must not return seq 12 before prefetched seq 11."""
        from vnflight.handlers import handle_wait

        opening = {
            "_seq": 10,
            "type": "narration",
            "text": "Another night at the end of the world.",
            "action_id": 53,
        }
        earlier = {
            "_seq": 9,
            "type": "narration",
            "text": "Snow moves across the glass.",
        }
        mug = {
            "_seq": 11,
            "type": "narration",
            "text": "The mug has gone cold beside her hand.",
        }
        interleaved = {
            "_seq": 12,
            "type": "dialogue",
            "character": "Dr. Voss",
            "text": "The first log entry is hers.",
        }
        later = {
            "_seq": 13,
            "type": "narration",
            "text": "Three months ago, the array heard tomorrow.",
            "action_id": 53,
        }
        pending = {
            "id": "opening-menu",
            "type": "choice_request",
            "choices": ["Read the overnight log."],
        }
        ctx.client._wait_result = MockWaitResult(
            events=[opening],
            pending=pending,
        )
        # The copy of `later` models command observation parking an action
        # row before transcript rescue sees the same durable occurrence.
        ctx.client._prefetched_events = [earlier, mug, interleaved, later]
        ctx.client._state = {"pending_request": pending}
        ctx.client._transcript = [opening, mug, later]

        result = handle_wait(ctx, {
            "timeout": 5,
            "_ordinary_only": True,
            "_ordinary_action_id": 53,
        })

        text = result["text"]
        assert text.index(earlier["text"]) < text.index(opening["text"])
        assert text.index(opening["text"]) < text.index(mug["text"])
        assert text.index(mug["text"]) < text.index(interleaved["text"])
        assert text.index(interleaved["text"]) < text.index(later["text"])
        assert text.count(later["text"]) == 1
        assert ctx.client._prefetched_events == []

    def test_json_wait_deduplicates_unowned_prefetch_transcript_occurrence(
        self, ctx,
    ):
        """A durable unowned row present in both delivery lanes appears once."""
        from vnflight.handlers import handle_wait

        opening = {
            "_seq": 10,
            "type": "narration",
            "text": "Another night at the end of the world.",
            "action_id": 53,
        }
        mug = {
            "_seq": 11,
            "type": "narration",
            "text": "The mug has gone cold beside her hand.",
        }
        later = {
            "_seq": 12,
            "type": "narration",
            "text": "The same words can still recur later.",
        }
        pending = {
            "id": "opening-menu",
            "type": "choice_request",
            "choices": ["Read the overnight log."],
        }
        ctx.client._wait_result = MockWaitResult(
            events=[opening], pending=pending)
        ctx.client._prefetched_events = [dict(mug), dict(later)]
        ctx.client._state = {"pending_request": pending}
        ctx.client._transcript = [opening, dict(mug), dict(later)]

        result = handle_wait(ctx, {
            "timeout": 5,
            "format": "json",
            "_ordinary_only": True,
            "_ordinary_action_id": 53,
        })

        assert [item["text"] for item in result["story"]] == [
            opening["text"], mug["text"], later["text"],
        ]
        assert ctx.client._prefetched_events == []

    def test_scoped_wait_defers_transcript_rescue_at_foreign_prefetch(
        self, ctx,
    ):
        """A nonce-scoped response cannot absorb another action's prefix."""
        from vnflight.handlers import handle_wait

        opening = {
            "_seq": 10, "type": "narration", "text": "Current action.",
            "action_id": 53,
        }
        foreign = {
            "_seq": 11, "type": "dialogue", "text": "Later action.",
            "action_id": 54,
        }
        later = {
            "_seq": 12, "type": "narration", "text": "Transcript tail.",
            "action_id": 53,
        }
        pending = {
            "id": "next", "type": "choice_request", "choices": ["Wait."],
        }
        ctx.client._wait_result = MockWaitResult(
            events=[opening],
            pending=pending,
        )
        ctx.client._prefetched_events = [foreign]
        ctx.client._state = {
            "pending_request": pending,
            "screen": {
                "buttons": [{"label": "Foreign button", "screen": "menu"}],
            },
        }
        ctx.client._game_state = {
            "interactions": [{
                "type": "choice",
                "id": "foreign-menu",
                "choices": [{"label": "Foreign choice", "value": 0}],
            }],
        }
        ctx.client._transcript = [opening, foreign, later]

        result = handle_wait(ctx, {
            "timeout": 5,
            "_ordinary_only": True,
            "_ordinary_action_id": 53,
        })

        assert "Transcript tail." not in result.get("text", "")
        assert "pending" not in result
        assert "buttons" not in result
        assert result["_foreign_action_boundary"] is True
        assert ctx.client._prefetched_events == [foreign]
        assert (53, 12) not in ctx.client._delivered_action_events
        assert not any(
            name == "game_state" for name, _payload in ctx.client.calls
        )
        assert not any(name == "_get" for name, _payload in ctx.client.calls)

    def test_withheld_decision_wait_tells_the_agent_to_wait_again(self, ctx, monkeypatch):
        """A fenced menu must not read as "the game has no decision"."""
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import handle_wait, render_tool_result_text

        opening = {
            "_seq": 10, "type": "narration", "text": "Current action.",
            "action_id": 53,
        }
        foreign = {
            "_seq": 11, "type": "dialogue", "text": "Later action.",
            "action_id": 54,
        }
        later = {
            "_seq": 12, "type": "narration", "text": "Transcript tail.",
            "action_id": 53,
        }
        pending = {
            "id": "next", "type": "choice_request", "choices": ["Wait."],
        }
        ctx.client._wait_result = MockWaitResult(
            events=[opening], pending=pending)
        ctx.client._prefetched_events = [foreign]
        ctx.client._state = {"pending_request": pending}
        ctx.client._transcript = [opening, foreign, later]

        result = handle_wait(ctx, {
            "timeout": 5,
            "_ordinary_only": True,
            "_ordinary_action_id": 53,
        })

        assert result["_foreign_action_boundary"] is True
        assert "pending" not in result
        warning = result["warning"]
        assert "withheld" in warning
        assert "wait()" in warning
        rendered = render_tool_result_text(result)
        assert warning in rendered
        assert opening["text"] in rendered

    def test_parked_bookkeeping_prefetch_does_not_withhold_the_menu(self, ctx):
        """A stats_update parked by an earlier command is not a fence."""
        from vnflight.handlers import handle_wait

        opening = {
            "_seq": 10, "type": "narration", "text": "Current action.",
            "action_id": 53,
        }
        stats = {
            "_seq": 11, "type": "stats_update", "changed": {"trust": 2},
        }
        later = {
            "_seq": 12, "type": "narration", "text": "Transcript tail.",
            "action_id": 53,
        }
        pending = {
            "id": "next", "type": "choice_request", "choices": ["Wait."],
        }
        ctx.client._wait_result = MockWaitResult(
            events=[opening], pending=pending)
        ctx.client._prefetched_events = [stats]
        ctx.client._state = {"pending_request": pending}
        ctx.client._transcript = [opening, stats, later]

        result = handle_wait(ctx, {
            "timeout": 5,
            "_ordinary_only": True,
            "_ordinary_action_id": 53,
        })

        assert result["_foreign_action_boundary"] is False
        assert "Wait." in result.get("pending", "")
        assert result.get("warning") is None
        assert "Transcript tail." in result["text"]
        # Stepped over, not consumed: the ordinary lane still owes it.
        assert ctx.client._prefetched_events == [stats]

    def test_wait_does_not_append_late_story_from_diagnostic_only_event(self, ctx):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[
                {"_seq": 10, "type": "anomaly", "kind": "duplicate_buttons"},
            ],
            pending={
                "id": "next",
                "type": "choice_request",
                "choices": ["Continue"],
            },
        )
        ctx.client._state = {
            "pending_request": {
                "id": "next",
                "type": "choice_request",
                "choices": ["Continue"],
            },
        }
        ctx.client._transcript = [
            {"_seq": 11, "type": "narration", "text": "Old history."},
        ]

        result = handle_wait(ctx, {"timeout": 5})

        assert "Old history." not in result.get("text", "")
        assert "Continue" in result["pending"]

    def test_wait_drops_stale_screen_text_when_underlay_decision_appears(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[{
                "type": "screen_text",
                "texts": ["Visited locations:\n  - Cooper's Mill"],
            }],
            pending=None,
        )
        ctx.client._state = {
            "status": "idle",
            "game_state": {
                "interactions": [
                    {
                        "category": "topics",
                        "index": 1,
                        "screen": "nvl",
                        "display_label": "Ask about the hamlet.",
                        "type": "topic",
                        "disabled": False,
                    },
                ],
            },
            "screen": {
                "buttons": [
                    {
                        "label": "Ask about the hamlet.",
                        "screen": "nvl",
                        "actions": ["Jump"],
                    },
                ],
            },
        }

        result = handle_wait(ctx, {"timeout": 5})

        assert "Visited locations" not in result.get("text", "")
        assert "Visited locations" not in result.get("screen_text", "")
        assert "Ask about the hamlet" in result["buttons"]

    def test_wait_drops_stale_screen_text_when_current_screen_has_underlay_buttons(
        self,
        ctx,
    ):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[{
                "type": "screen_text",
                "texts": ["Visited locations:\n  - Cooper's Mill"],
            }],
            pending=None,
            screen={
                "buttons": [
                    {
                        "label": "Ask about the hamlet.",
                        "screen": "nvl",
                        "actions": ["Jump"],
                    },
                ],
            },
        )
        ctx.client._game_state = {
            "interactions": [
                {
                    "category": "topics",
                    "index": 1,
                    "screen": "nvl",
                    "display_label": "Ask about the hamlet.",
                    "type": "topic",
                    "disabled": False,
                },
            ],
        }

        result = handle_wait(ctx, {"timeout": 5})

        assert "Visited locations" not in result.get("text", "")
        assert "Ask about the hamlet" in result["buttons"]

    def test_wait_polls_briefly_for_late_decision(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "A scene finishes."}],
            pending=None,
        )
        states = [
            {},
            {
                "status": "waiting_for_input",
                "pending_request": {
                    "type": "choice_request",
                    "id": "next-1",
                    "choices": ["Open the door", "Wait"],
                },
            },
        ]

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            return states.pop(0) if states else states[-1]

        ctx.client.state = delayed_state

        result = handle_wait(ctx, {"timeout": 5})

        assert "CHOICE REQUIRED" in result["pending"]
        assert len([c for c in ctx.client.calls if c[0] == "state"]) == 2

    def test_wait_does_not_merge_acted_request_from_state(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._acted_request_id = "old-1"
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "old-1",
                "choices": ["Already chosen"],
            },
        }

        result = handle_wait(ctx, {})

        assert "pending" not in result

    def test_after_wait_hook(self, ctx):
        from vnflight.handlers import handle_wait
        ctx.client._wait_result = MockWaitResult(events=[])
        hook_called = []
        def my_hook(data, result):
            hook_called.append(True)
            data["custom"] = True
            return data
        ctx.hooks.after_wait = my_hook
        handle_wait(ctx, {})
        assert hook_called


# ---------------------------------------------------------------------------
# Lifecycle handlers (launch, stop, games, set_profile)
# ---------------------------------------------------------------------------
