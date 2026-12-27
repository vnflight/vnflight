"""Navigation, input-text, save/load, screenshot, tool-text, and lifecycle handler tests."""

from credential_helpers import bound_act_command, scripted_credential

import threading
import time

import pytest
from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import ANY
from vnflight.delivery_ownership import ActionDeliveryOwnership
from vnflight.presentation import presentation_snapshot
from vnflight import format as vnflight_format


# ---------------------------------------------------------------------------
# Mock client
# ---------------------------------------------------------------------------

from host_spec_helpers import (
    MockClient,
    MockWaitResult,
    ScriptedBridgeClient,
    _scraped_button_state,
    _script_button_states,
    _state_with_decision,
)


def _menu_state(*labels, request_id="menu-1"):
    """Minimal rendered-menu state: numeric acts are a reply to a rendered
    numbered list, so tests that act by number need one on screen."""
    return {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": request_id,
            "choices": list(labels),
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": i,
                 "display_label": label, "disabled": False}
                for i, label in enumerate(labels, 1)
            ],
        },
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return MockClient()


@pytest.fixture
def ctx(client):
    from vnflight.handlers import HandlerContext
    return HandlerContext(client=client)


@pytest.fixture
def mock_credential_session(ctx, tmp_path):
    # Handler tests script the child receipt; real persistence/authority is
    # exercised by test_session_runtime and the CLI subprocess tests.
    from types import SimpleNamespace
    runtime = SimpleNamespace(path=tmp_path / "session.json", data_dir=tmp_path,
        refresh=lambda: None,
        client=lambda selector=None: SimpleNamespace(credential=scripted_credential(
            ctx.client.bridge_url, selector or 1)))
    ctx.client.session_runtime = runtime
    def bind(credential):
        ctx.client.credential = credential
        ctx.client.token = credential.token
        ctx.client.slot_prefix = "/" + str(credential.binding.slot_id)
    ctx.client.bind_credential = bind
    return runtime


# ---------------------------------------------------------------------------
# handle_act
# ---------------------------------------------------------------------------

def _last_wait_call(client) -> dict:
    """The kwargs of the last client.wait() call."""
    for name, payload in reversed(client.calls):
        if name == "wait":
            return payload
    raise AssertionError("client.wait() was never called")


def _wait_kwargs(client) -> dict:
    """Last wait() kwargs minus the callback for forwarding assertions."""
    return {
        key: value
        for key, value in _last_wait_call(client).items()
        if key != "on_events"
    }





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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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
        monkeypatch.setattr(handlers, "_BACK_ALL_SETTLE_S", 0)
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
        assert seen["timeout"] <= 2.0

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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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

class TestLifecycleHandlers:

    @pytest.fixture(autouse=True)
    def provisioned_handler(self, mock_credential_session):
        pass

    def test_run_cli_keeps_json_stdout_when_stderr_has_diagnostics(
        self, ctx, monkeypatch,
    ):
        from types import SimpleNamespace
        import subprocess
        from vnflight import handlers

        monkeypatch.setattr(
            handlers, "_cli_invocation", lambda: (["python", "vnflight.py"], None),
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_args, **_kwargs: SimpleNamespace(
                returncode=1,
                stdout='{"success": false, "slot_id": 4}',
                stderr="waiting for launcher",
            ),
        )

        result = handlers._run_cli(ctx, "--json", "launch", "game")

        assert result["output"] == '{"success": false, "slot_id": 4}'
        assert result["stderr"] == "waiting for launcher"
        assert result["error"] == "waiting for launcher"

    def test_launch_missing_game(self, ctx):
        from vnflight.handlers import handle_launch
        result = handle_launch(ctx, {})
        assert "error" in result

    def test_launch_success_without_slot_receipt_cannot_change_the_binding(self, ctx):
        from vnflight import handlers
        ctx.client.slot_prefix = '/old'
        ctx.client.cursor = 88
        ctx.client.last_request_id = 'old-request'
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append(args) or {'ok': True, 'output': '{"success": true}'})
        result = handlers.handle_launch(ctx, {'game_id': 'owned'})
        assert result.get('reason') == 'launch_slot_receipt_missing', result
        assert len(calls) == 1 and 'launch' in calls[0]
        assert ctx.client.slot_prefix == '/old'
        assert ctx.client.cursor == 88 and ctx.client.last_request_id == 'old-request'

    @pytest.mark.parametrize('game', ['test_game', '--bridge-only', '-h'])
    def test_stop_via_cli_hook(self, ctx, game):
        from vnflight.handlers import handle_stop
        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (cli_calls.append(args), {"ok": True})[1]
        result = handle_stop(ctx, {"game": game})
        assert result["ok"] is True
        assert "--yes" in cli_calls[0]
        assert "stop" in cli_calls[0]
        assert cli_calls[0][-2:] == ('--', game)

    @pytest.mark.parametrize('selector,identity,ok', [
        ('game', 'bound-launch', True), ('latest:game', 'bound-launch', True),
        ('bound-launch', 'bound-launch', True), ('test', 'bound-launch', True),
        ('other-game', 'other-launch', True), ('old-game', 'old-ended-launch', True),
        ('game', 'bound-launch', False)])
    @pytest.mark.parametrize('prefix', ['', 'Stop diagnostic\n'])
    def test_stop_detaches_only_the_exact_stopped_reservation(self, ctx, monkeypatch, selector, identity, ok, prefix):
        import json
        from types import SimpleNamespace as NS
        from vnflight import handlers
        ctx.client.credential = NS(binding=NS(game_launch_id='bound-launch'))
        detached = []
        monkeypatch.setattr(handlers, '_reconcile_applied_timeline_jump',
                            lambda *a, **kw: detached.append(kw))
        # Even an old reservation can report the currently bound slot number.
        ctx.hooks.run_cli = lambda *a, **kw: dict(ok=ok, output=prefix + json.dumps(
            dict(success=ok, slot_id='test', game_launch_id=identity)))
        result = handlers.handle_stop(ctx, {'game': selector})
        assert result['ok'] == ok
        assert bool(detached) == (ok and identity == 'bound-launch')

    def test_expired_transport_deadline_blocks_command_and_cli_mutations(
        self, ctx, monkeypatch,
    ):
        import time
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.hooks.run_cli = lambda *_args, **_kwargs: pytest.fail(
            "expired CLI mutation started")
        ctx.client.calls.clear()
        deadline = time.monotonic() - 1.0
        cases = [
            ("save", {}),
            ("load", {}),
            ("auto_skip", {"enabled": True}),
            ("command", {"name": "set", "args": {"key": "x"}}),
            ("launch", {"game_id": "echoes_of_tomorrow"}),
            ("stop", {}),
            ("set_profile", {"profile": "turbo"}),
        ]

        for name, arguments in cases:
            result = handlers.handle_tool(ctx, name, {
                **arguments, "_transport_deadline": deadline,
            })
            assert result.get("reason") == (
                "transport_timeout_before_submission"), name

        assert not [call for call in ctx.client.calls if call[0] == "command"]

    def test_launch_rejects_timeout_larger_than_transport_window(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        clock = {"now": 100.0}
        calls = []
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(
            handlers.time, "sleep",
            lambda seconds: clock.__setitem__("now", clock["now"] + seconds),
        )

        def run_cli(*args, timeout=90):
            calls.append((args, timeout))
            clock["now"] += timeout
            return {"ok": True, "output": "launched"}

        ctx.hooks.run_cli = run_cli
        ctx.client.calls.clear()
        ctx.client.cursor = 88
        ctx.client.last_request_id = "old-request"
        ctx.client.slot_prefix = "/old"
        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "timeout": 600,
            "_transport_deadline": 210.0,
        })

        assert result["reason"] == "launch_timeout_exceeds_transport_window"
        assert calls == []
        # The refusal names a window that leaves the child its startup
        # reserve: bridge readiness plus the setup phase.
        from vnflight.lib import BRIDGE_READINESS_TIMEOUT_S
        assert handlers._LAUNCH_STARTUP_RESERVE_S == BRIDGE_READINESS_TIMEOUT_S + 15.0
        assert ctx.client.cursor == 88
        assert ctx.client.last_request_id == "old-request"
        assert ctx.client.slot_prefix == "/old"

    def test_launch_pre_stop_failure_preserves_existing_binding(self, ctx, monkeypatch, tmp_path):
        from vnflight import handlers, session_runtime
        ctx.client.is_up = lambda timeout=2.0: True
        (tmp_path / 'fixture-game.exe').touch()
        (tmp_path / 'game').mkdir()
        monkeypatch.setattr(session_runtime, "prepare_session_launch",
                            lambda *a, **kw: {"canonical": "fixture", "game": {}, "command": "fixture-game.exe", "root": tmp_path})

        calls = []
        ctx.client.slot_prefix = "/old"
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs))
            or {"ok": False, "error": "stop refused"}
        )

        result = handlers.handle_tool(ctx, "launch", {
            "game_id": "echoes_of_tomorrow",
            "_stop_existing": True,
        })

        assert result["reason"] == "launch_pre_stop_failed"
        assert "stop refused" in result["error"]
        assert len(calls) == 1
        assert "stop" in calls[0][0]
        assert ctx.client.slot_prefix == "/old"

    def test_launch_rejects_nonpositive_timeout_before_cli(self, ctx):
        from vnflight import handlers

        ctx.hooks.run_cli = lambda *args, **kwargs: pytest.fail(
            "nonpositive launch reached the CLI")

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "timeout": 0,
        })

        assert result["error"] == "Launch timeout must be greater than zero."
        assert result["reason"] == "invalid_arguments" and result["execution_applied"] is False

    def test_launch_preserves_omitted_timeout_for_launcher_default(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )

        result = handlers.handle_launch(ctx, {"game_id": "launcher_game"})

        assert result == {"error": "not launched"}
        assert "--quiet" in calls[0][0]
        assert "--timeout" not in calls[0][0]
        # No transport deadline: the child gets the launcher's default
        # connect window plus the whole startup reserve.
        assert calls[0][1]["timeout"] == pytest.approx(
            handlers._LAUNCHER_DEFAULT_CONNECT_S
            + handlers._LAUNCH_STARTUP_RESERVE_S + 5.0)

    def test_launch_explicit_timeout_without_deadline_is_accepted(
        self, ctx, monkeypatch,
    ):
        """With no MCP deadline every explicit timeout was once
        refused ('exceeds the 10s window') because the budget formula
        predated the startup reserve."""
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        result = handlers.handle_launch(ctx, {"game_id": "g", "timeout": 30})
        assert result == {"error": "not launched"}
        assert ("--timeout", "30.0") == tuple(
            calls[0][0][calls[0][0].index("--timeout"):][:2])
        assert calls[0][1]["timeout"] == pytest.approx(
            30.0 + handlers._LAUNCH_STARTUP_RESERVE_S + 5.0)

    def test_launch_omitted_timeout_under_a_deadline_is_bounded(
        self, ctx, monkeypatch,
    ):
        """An omitted timeout under an MCP deadline used to
        leave the child on the launcher's 90 s default inside a ~100 s
        subprocess budget; it now receives the bounded window."""
        import time as _time
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 110.0,
        })
        args = calls[0][0]
        assert "--timeout" in args
        forwarded = float(args[args.index("--timeout") + 1])
        assert forwarded < handlers._LAUNCHER_DEFAULT_CONNECT_S
        assert forwarded + handlers._LAUNCH_STARTUP_RESERVE_S <= calls[0][1]["timeout"] + 1e-6

    def test_launch_short_budget_bounds_the_child_connect_window(
        self, ctx, monkeypatch,
    ):
        """With 40 s remaining the child once ran 30 s without
        --timeout, i.e. on the launcher's 90 s default, and was killed
        before its receipt. The window is now explicit (floored at 1 s)."""
        import time as _time
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        ctx.client.is_up = lambda timeout=2.0: True
        handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 40.0,
        })
        args = calls[0][0]
        assert "--timeout" in args
        forwarded = float(args[args.index("--timeout") + 1])
        # Bridge up: 30 s of child time minus the 15 s setup reserve.
        assert forwarded == pytest.approx(15.0, abs=0.5)
        assert calls[0][1]["timeout"] < 40.0

    @pytest.mark.parametrize('elapsed,bridge_up,reason', [
        (15.0, False, 'launch_startup_reserve_exceeds_budget_after_pre_stop'),
        (30.0, True, 'transport_timeout_after_pre_stop'),
    ])
    def test_launch_rechecks_the_startup_reserve_after_a_pre_stop(
        self, ctx, monkeypatch, tmp_path, elapsed, bridge_up, reason,
    ):
        """55 s initially with the bridge up passed the
        first check; stopping the old game took 15 s and the bridge with
        it, and a 30 s child then started against a 40 s startup need."""
        from vnflight import handlers, session_runtime
        (tmp_path / 'fixture-game.exe').touch()
        (tmp_path / 'game').mkdir()
        monkeypatch.setattr(session_runtime, "prepare_session_launch",
                            lambda *a, **kw: {"canonical": "fixture", "game": {}, "command": "fixture-game.exe", "root": tmp_path})
        clock = {"now": 100.0}
        monkeypatch.setattr(handlers.time, "monotonic", lambda: clock["now"])
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        up = {"value": True}
        ctx.client.is_up = lambda timeout=2.0: up["value"]
        ctx.client.slot_prefix = "/7"

        def fake_stop(ctx_, params_):
            clock["now"] += elapsed
            up["value"] = bridge_up
            return {"ok": True, "success": True}

        monkeypatch.setattr(handlers, "handle_stop", fake_stop)
        result = handlers.handle_launch(ctx, {
            "game_id": "g", "_stop_existing": True,
            "_transport_deadline": 155.0,
        })
        assert result["reason"] == reason
        assert calls == []

    def test_launch_refuses_when_startup_cannot_fit_the_budget(
        self, ctx, monkeypatch,
    ):
        """30 s remaining once gave the child 20 s while bridge
        readiness alone may take 25 s; the connect bound cannot protect
        startup, so the launch is refused before anything is started."""
        import time as _time
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        ctx.client.is_up = lambda timeout=2.0: False
        result = handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 30.0,
        })
        assert result["reason"] == "launch_startup_reserve_exceeds_budget"
        assert calls == []
        # The same budget with the bridge already up proceeds.
        ctx.client.is_up = lambda timeout=2.0: True
        handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 30.0,
        })
        assert len(calls) == 1

    def test_launch_forwards_debug_override(self, ctx, monkeypatch):
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        handlers.handle_launch(ctx, {"game_id": "g", "debug": True})
        assert "--debug" in calls[0][0]
        handlers.handle_launch(ctx, {"game_id": "g", "debug": False})
        assert "--no-debug" in calls[1][0]
        handlers.handle_launch(ctx, {"game_id": "g"})
        assert "--debug" not in calls[2][0] and "--no-debug" not in calls[2][0]

    def test_launch_timeout_preserves_client_token_and_returns_safe_id(
        self, ctx, monkeypatch,
    ):
        import hashlib
        import secrets
        from vnflight import handlers

        monkeypatch.setattr(
            secrets, "token_urlsafe", lambda _n: "reserved-secret",
        )
        ctx.client.token = "existing-admin"
        ctx.hooks.run_cli = lambda *_args, **_kwargs: {
            "error": "timed out", "reason": "cli_timeout",
        }

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
        })

        assert result["reason"] == "launch_acceptance_unknown"
        assert result["retry_safe"] is False
        assert result["session_file"] == str(ctx.client.session_runtime.path)
        assert "reservation_id" not in result
        assert "reservation_token" not in result
        assert ctx.client.token == "existing-admin"

    def test_launch_parses_structured_stdout_on_nonzero_cli_exit(
        self, ctx, monkeypatch,
    ):
        import json
        import secrets
        from vnflight import handlers

        monkeypatch.setattr(
            secrets, "token_urlsafe", lambda _n: "partial-slot-token",
        )
        ctx.hooks.run_cli = lambda *_args, **_kwargs: {
            "error": "launcher warning on stderr",
            "stderr": "launcher warning on stderr",
            "output": json.dumps({
                "success": False,
                "partial_launch": True,
                "slot_id": 7,
                "error": "registered but not ready",
            }),
        }
        ctx.client._dynamic_slot_selector = "echoes"
        ctx.client._dynamic_slot_resolved_at = 123.0

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
        })

        assert result["partial_launch"] is True
        assert result["slot_id"] == 7
        assert result["error"] == "registered but not ready"
        assert result["recovery_attached"] is True
        assert ctx.client.slot_prefix == "/7"
        assert ctx.client.token == "scripted-secret"
        assert ctx.client._dynamic_slot_selector is None
        assert ctx.client._dynamic_slot_resolved_at is None

    def test_launch_deadline_after_child_reports_explicit_partial_slot(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        clock = {"now": 100.0}
        monkeypatch.setattr(handlers.time, "monotonic", lambda: clock["now"])

        def run_cli(*_args, **_kwargs):
            clock["now"] = 130.0
            return {
                "ok": True,
                "output": json.dumps({
                    "success": True,
                    "slot_id": 9,
                    "message": "launched",
                }),
            }

        ctx.hooks.run_cli = run_cli
        # Bridge already up: only the setup reserve applies, so a 30 s
        # budget still starts the child (and gets its late receipt).
        ctx.client.is_up = lambda timeout=2.0: True
        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "_transport_deadline": 130.0,
        })

        assert result["partial_launch"] is True
        assert result["slot_id"] == 9
        assert result["reason"] == "launch_attachment_timeout"
        assert ctx.client.slot_prefix == "/9"

    def test_successful_load_reconciles_locally_after_deadline(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        clock = {"now": 100.0}
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"])

        def command(name, **kwargs):
            assert name == "load"
            clock["now"] = 101.0
            return {"ok": True, "success": True}

        ctx.client.command = command
        ctx.client.cursor = 88
        ctx.client.last_request_id = "old-request"
        ctx.client._prefetched_events = [{"type": "narration"}]
        ctx.overlay.timeline_source_sequences = {"old": 5}
        confirmed = []
        ctx.hooks.after_command = lambda name, result: confirmed.append(name) or result

        result = handlers.handle_load(ctx, {
            "slot": "quick", "_transport_deadline": 101.0,
        })

        assert result["success"] is True
        assert ctx.client.cursor == 88
        assert ctx.client.last_request_id is None
        assert ctx.client._prefetched_events == [{"type": "narration"}]
        assert ctx.overlay.timeline_source_sequences == {}
        assert confirmed == ["load"]

    def test_games_via_cli_hook(self, ctx):
        from vnflight.handlers import handle_games
        import json
        ctx.hooks.run_cli = lambda *args, **kw: {"ok": True, "output": json.dumps(["game1", "game2"])}
        result = handle_games(ctx, {})
        assert result["games"] == ["game1", "game2"]

    def test_set_profile_missing(self, ctx):
        from vnflight.handlers import handle_set_profile
        result = handle_set_profile(ctx, {})
        assert "error" in result

    def test_set_profile_uses_live_client_token_path(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {
                "turbo": {
                    "auto_advance": True,
                    "auto_advance_delay": 0.05,
                    "fast_forward": True,
                }
            }
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "auto_advance", "old_value": False, "value": True},
                {"key": "auto_advance_delay", "old_value": 0.5, "value": 0.05},
                {"key": "fast_forward", "old_value": False, "value": True},
            ],
        }
        result = handle_set_profile(ctx, {"profile": "turbo"})
        assert result["ok"] is True
        assert ("command", ("set", {"changes": {
            "auto_advance": True,
            "auto_advance_delay": 0.05,
            "fast_forward": True,
        }})) in ctx.client.calls
        assert not any(call[0] == "set_auto_advance" for call in ctx.client.calls)

    def test_set_profile_reports_live_client_set_failure(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}}
        })
        ctx.client._command_results["set"] = {
            "ok": False,
            "error": "Invalid or missing token for this slot",
        }

        result = handle_set_profile(ctx, {"profile": "turbo"})

        assert "error" in result
        assert "Invalid or missing token" in result["error"]

    def test_set_profile_preserves_acceptance_unknown_nonce(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.client._command_results["set"] = {
            "ok": False,
            "success": False,
            "acceptance_unknown": True,
            "mutation_may_have_applied": True,
            "command_nonce": "profile-attempt-1",
            "reason": "command_result_timeout_after_submission",
            "error": "Command 'set' was submitted but not confirmed",
        }

        result = handlers.handle_set_profile(ctx, {"profile": "turbo"})

        assert result["acceptance_unknown"] is True
        assert result["mutation_may_have_applied"] is True
        assert result["command_nonce"] == "profile-attempt-1"
        assert result["profile"] == "turbo"

    def test_set_profile_reuses_supplied_command_nonce(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "fast_forward", "old_value": False, "value": True},
            ],
        }

        result = handlers.handle_set_profile(ctx, {
            "profile": "turbo", "command_nonce": "profile-attempt-1",
        })

        assert result["ok"] is True
        assert (
            "command",
            ("set", {
                "changes": {"fast_forward": True},
                "_nonce": "profile-attempt-1",
            }),
        ) in ctx.client.calls

    def test_set_profile_confirmed_at_deadline_needs_no_followup(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        clock = {"now": 100.0}
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {
                "auto_advance": True,
                "auto_advance_delay": 0.05,
            }},
        })

        def command(name, **kwargs):
            assert name == "set"
            clock["now"] = 101.0
            return {
                "success": True,
                "applied": [
                    {"key": "auto_advance", "old_value": False,
                     "value": True},
                    {"key": "auto_advance_delay", "old_value": 0.5,
                     "value": 0.05},
                ],
            }

        ctx.client.command = command
        result = handlers.handle_set_profile(ctx, {
            "profile": "turbo", "_transport_deadline": 101.0,
        })

        assert result["ok"] is True
        assert "warning" not in result
        assert not [
            call for call in ctx.client.calls
            if call[0] == "set_auto_advance"
        ]

    def test_set_profile_reports_shim_errors_list(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}}
        })
        ctx.client._command_results["set"] = {
            "success": False,
            "errors": ["Unknown key: 'fast_forward'", "boom"],
        }

        result = handle_set_profile(ctx, {"profile": "turbo"})

        assert "error" in result
        assert "Unknown key" in result["error"]
        assert "boom" in result["error"]

    def test_set_profile_default_restores_profile_relevant_defaults(
            self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {
                "turbo": {
                    "fast_forward": True,
                    "auto_advance_delay": 0.05,
                }
            }
        })
        ctx.client._command_results["get_defaults"] = {
            "success": True,
            "defaults": {
                "fast_forward": False,
                "auto_advance_delay": 0.5,
                "unrelated_mod_key": "keep",
            },
        }
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "fast_forward", "old_value": True, "value": False},
                {"key": "auto_advance_delay", "old_value": 0.05, "value": 0.5},
            ],
        }

        result = handle_set_profile(ctx, {"profile": "default"})

        assert result["ok"] is True
        assert result["profile"] == "default"
        assert ("command", ("get_defaults", {})) in ctx.client.calls
        assert ("command", ("set", {"changes": {
            "fast_forward": False,
            "auto_advance_delay": 0.5,
        }})) in ctx.client.calls
        assert all(
            call[0] != "set_auto_advance"
            for call in ctx.client.calls
        )

    def test_set_profile_default_reserves_retry_nonce_for_mutation(
            self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.client._command_results["get_defaults"] = {
            "success": True,
            "defaults": {"fast_forward": False},
        }
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "fast_forward", "old_value": True, "value": False},
            ],
        }

        result = handlers.handle_set_profile(ctx, {
            "profile": "default",
            "command_nonce": "default-profile-attempt-1",
        })

        assert result["ok"] is True
        assert ("command", ("get_defaults", {})) in ctx.client.calls
        assert (
            "command",
            ("set", {
                "changes": {"fast_forward": False},
                "_nonce": "default-profile-attempt-1",
            }),
        ) in ctx.client.calls

    # --- turbo profile <-> shim turbo key -----------------------------------
    #
    # set_profile("turbo") is the single UX for turbo mode, so the shipped
    # bundle has to carry the shim key. These drive the shipped default
    # profiles (not a fixture) — the wiring only pays off if the file itself
    # is right.

    @staticmethod
    def _real_profiles():
        import json
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        template = root / "release_assets" / "vnflight.release.json"
        if not template.exists():
            template = root / "vnflight.default.json"
        data = json.loads(template.read_text(encoding="utf-8"))
        return data

    @staticmethod
    def _set_changes(ctx):
        for name, args in ctx.client.calls:
            if name == "command" and args[0] == "set":
                return args[1]["changes"]
        raise AssertionError("no set command issued")

    def test_turbo_profile_bundle_turns_the_shim_turbo_key_on(
            self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        real = self._real_profiles()
        assert real["profiles"]["turbo"]["turbo"] is True
        monkeypatch.setattr(handlers, "_load_config", lambda: real)
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": key, "old_value": value, "value": value}
                for key, value in real["profiles"]["turbo"].items()
            ],
        }

        result = handle_set_profile(ctx, {"profile": "turbo"})

        assert result["ok"] is True
        assert self._set_changes(ctx)["turbo"] is True

    def test_viewer_profiles_turn_the_shim_turbo_key_back_off(
            self, ctx, monkeypatch):
        """Switching turbo -> a hybrid profile must restore normal
        rendering, the same way those profiles clear fast_forward."""
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        real = self._real_profiles()
        monkeypatch.setattr(handlers, "_load_config", lambda: real)
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": key, "old_value": value, "value": value}
                for key, value in real["profiles"]["hybrid_text"].items()
            ],
        }

        handle_set_profile(ctx, {"profile": "hybrid_text"})

        assert self._set_changes(ctx)["turbo"] is False
        for name in ("hybrid", "hybrid_text", "hybrid_audio"):
            assert real["profiles"][name]["turbo"] is False

    def test_set_profile_default_restores_turbo_via_the_key_union(
            self, ctx, monkeypatch):
        """The "default" branch filters get_defaults through the union of
        keys appearing in ANY bundle — so putting `turbo` in the turbo
        bundle is what makes set_profile("default") restore it."""
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        real = self._real_profiles()
        monkeypatch.setattr(handlers, "_load_config", lambda: real)
        ctx.client._command_results["get_defaults"] = {
            "success": True,
            "defaults": {
                "turbo": False,
                "auto_advance_delay": 0.3,
                "unrelated_mod_key": "keep",
            },
        }
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "turbo", "old_value": True, "value": False},
                {"key": "auto_advance_delay", "old_value": 0.05,
                 "value": 0.3},
            ],
        }

        result = handle_set_profile(ctx, {"profile": "default"})

        assert result["ok"] is True
        changes = self._set_changes(ctx)
        assert changes["turbo"] is False
        assert "unrelated_mod_key" not in changes

    def test_launch_with_profile(self, ctx, monkeypatch):
        import json
        from vnflight import handlers
        from vnflight.handlers import handle_launch
        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args),
            {"ok": True, "output": json.dumps({
                "success": True, "slot_id": 3, "message": "launched",
            })},
        )[1]
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {
                "turbo": {
                    "auto_advance": True,
                    "auto_advance_delay": 0.05,
                }
            }
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "auto_advance", "old_value": False, "value": True},
                {"key": "auto_advance_delay", "old_value": 0.5, "value": 0.05},
            ],
        }

        def auto_select_slot(game_hint=None):
            ctx.client._dynamic_slot_selector = game_hint
            ctx.client._dynamic_slot_resolved_at = 99.0
            ctx.client.slot_prefix = "/3"
            return True

        ctx.client.auto_select_slot = auto_select_slot

        result = handle_launch(ctx, {"game_id": "test", "profile": "turbo"})
        # Launch still uses the CLI; profile apply uses the live client so it
        # keeps the MCP server's slot token.
        assert len(cli_calls) == 1
        assert "launch" in cli_calls[0]
        assert ("command", ("set", {"changes": {
            "auto_advance": True,
            "auto_advance_delay": 0.05,
        }})) in ctx.client.calls
        assert not any(call[0] == "set_auto_advance" for call in ctx.client.calls)
        assert result["profile"] == "turbo"
        assert ctx.client.slot_prefix == "/3"
        assert ctx.client._dynamic_slot_selector is None
        assert ctx.client._dynamic_slot_resolved_at is None

    def test_set_profile_reports_only_actual_changes(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"hybrid_text": {
                "auto_advance": True,
                "text_cps": 45,
            }}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "auto_advance", "old_value": True, "value": True},
                {"key": "text_cps", "old_value": 30, "value": 45},
            ],
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "hybrid_text"})

        assert result["message"] == (
            "Applied profile 'hybrid_text' (1 setting changed)"
        )

    def test_set_profile_reports_already_applied(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"hybrid_text": {"text_cps": 45}}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "text_cps", "old_value": 45, "value": 45},
            ],
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "hybrid_text"})

        assert result["message"] == "Profile 'hybrid_text' already applied"

    def test_set_profile_accepts_values_coerced_to_live_setting_types(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"string_config": {
                "text_cps": "45",
                "auto_advance": "false",
                "post_action_delay": "0.5",
            }}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "text_cps", "old_value": 30, "value": 45},
                {"key": "auto_advance", "old_value": True, "value": False},
                {"key": "post_action_delay", "old_value": 0.2, "value": 0.5},
            ],
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "string_config"})

        assert result["ok"] is True
        assert len(result["applied"]) == 3

    @pytest.mark.parametrize("applied", [
        None,
        [],
        [{"key": "text_cps", "value": 45}],
        [{"key": "text_cps", "old_value": 30, "value": 40}],
    ])
    def test_set_profile_rejects_invalid_success_receipt(
            self, ctx, monkeypatch, applied):
        from vnflight import handlers

        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "profiles": {"hybrid_text": {"text_cps": 45}}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": applied,
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "hybrid_text"})

        assert result["ok"] is False
        assert result["reason"] == "invalid_application_receipt"
        assert result["mutation_may_have_applied"] is True

    def test_launch_applies_game_default_profile(self, ctx, monkeypatch):
        import json
        from vnflight import handlers

        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args)
            or {"ok": True, "output": json.dumps({
                "success": True, "slot_id": 4, "message": "launched",
            })}
        )
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
            "profiles": {"turbo": {"turbo": True}},
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "turbo", "old_value": False, "value": True},
            ],
        }

        result = handlers.handle_launch(
            ctx, {"game_id": "echoes_of_tomorrow"})

        assert "--defer-default-profile" in cli_calls[0]
        assert result["profile"] == "turbo"
        assert ("command", ("set", {"changes": {"turbo": True}})) \
            in ctx.client.calls

    def test_launch_does_not_reapply_default_profile_from_child_receipt(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True,
            "output": json.dumps({
                "success": True,
                "slot_id": 4,
                "message": "launched",
                "profile_applied": "turbo",
                "profile_skipped_keys": [
                    {"key": "auto_advance", "reason": "the launch's auto-advance"},
                ],
            }),
        }
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
            "profiles": {"turbo": {"turbo": True}},
        })

        result = handlers.handle_launch(
            ctx, {"game_id": "echoes_of_tomorrow"},
        )

        assert result["profile"] == "turbo"
        assert result["profile_applied"] == "turbo"
        assert not [
            call for call in ctx.client.calls
            if call[0] == "command" and call[1][0] == "set"
        ]

    def test_launch_explicit_profile_defers_child_default(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args)
            or {"ok": True, "output": json.dumps({
                "success": True, "slot_id": 4, "message": "launched",
            })}
        )
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
        })
        applied = []
        monkeypatch.setattr(
            handlers, "handle_set_profile",
            lambda seen_ctx, params: applied.append(params["profile"])
            or {"ok": True},
        )

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "profile": "cinematic",
        })

        assert "--defer-default-profile" in cli_calls[0]
        assert applied == ["cinematic"]
        assert result["profile"] == "cinematic"

    def test_launch_does_not_retry_failed_child_default_profile(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True,
            "output": json.dumps({
                "success": True,
                "slot_id": 4,
                "message": "launched",
                "profile_error": "acceptance unknown",
                "profile_name": "turbo",
            }),
        }
        monkeypatch.setattr(handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
        })
        monkeypatch.setattr(
            handlers, "handle_set_profile",
            lambda *args: (_ for _ in ()).throw(
                AssertionError("ambiguous child profile must not be retried")
            ),
        )

        result = handlers.handle_launch(
            ctx, {"game_id": "echoes_of_tomorrow"},
        )

        assert result["partial_launch"] is True
        assert result["slot_id"] == 4
        assert result["reason"] == "launch_profile_failed"
        assert "acceptance unknown" in result["error"]

    def test_launch_clears_dynamic_slot_selector_before_rebinding(
            self, ctx, monkeypatch):
        import json
        from vnflight import handlers
        from vnflight.handlers import handle_launch

        selected = []

        def auto_select_slot(game_hint=None):
            selected.append(game_hint)
            ctx.client._dynamic_slot_selector = game_hint
            ctx.client._dynamic_slot_resolved_at = 456.0
            ctx.client.slot_prefix = "/3"
            return True

        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True,
            "output": json.dumps({
                "success": True, "slot_id": 7, "message": "launched",
            }),
        }
        monkeypatch.setattr(handlers, "_load_config", lambda: {"games": {}})
        ctx.client.slot_prefix = "/2"
        ctx.client._dynamic_slot_selector = "latest:owned_game"
        ctx.client._dynamic_slot_resolved_at = 123.0
        ctx.client.auto_select_slot = auto_select_slot

        result = handle_launch(ctx, {"game_id": "echoes_of_tomorrow"})

        assert result["ok"] is True
        assert selected == []
        assert ctx.client.slot_prefix == "/7"
        assert ctx.client._dynamic_slot_selector is None
        assert ctx.client._dynamic_slot_resolved_at is None


class TestInputRetryIdentity:

    def test_handler_forwards_original_input_request_id(self, ctx):
        from vnflight.handlers import handle_input_text

        result = handle_input_text(ctx, {
            "text": "Elara",
            "request_id": "input-original",
            "wait": False,
        })

        assert result["ok"] is True
        assert ("input_text_options", {
            "deadline": None,
            "request_id": "input-original",
        }) in ctx.client.calls



# ---------------------------------------------------------------------------
# render_tool_result_text — error/warning must reach the agent (not be
# swallowed into "(no new events)" in default text mode).
# ---------------------------------------------------------------------------



def test_render_tool_result_text_surfaces_error():
    from vnflight.handlers import render_tool_result_text

    out = render_tool_result_text({"error": "No active choice request"})
    assert "No active choice request" in out
    assert out != "(no new events)"


def test_render_tool_result_text_surfaces_warning_with_content():
    from vnflight.handlers import render_tool_result_text

    out = render_tool_result_text({
        "warning": "Action reported failure after the scene advanced",
        "text": "The door creaks open.",
    })
    assert "Action reported failure after the scene advanced" in out
    assert "The door creaks open." in out


def test_render_tool_result_text_empty_still_quiet():
    from vnflight.handlers import render_tool_result_text

    assert render_tool_result_text({}) == "(no new events)"


def test_render_tool_result_text_treats_no_events_as_fallback_only():
    from vnflight.handlers import render_tool_result_text

    out = render_tool_result_text({
        "text": "(no new events)",
        "screen_text": "BUT IT CAN BE PREVENTED. TWO QUESTIONS.",
        "status": "(stats updated: evidence_count: 4)",
    })

    assert "BUT IT CAN BE PREVENTED" in out
    assert "evidence_count: 4" in out
    assert "(no new events)" not in out


def test_render_tool_result_text_keeps_no_events_as_empty_fallback():
    from vnflight.handlers import render_tool_result_text

    assert render_tool_result_text({"text": "(no new events)"}) == (
        "(no new events)"
    )


def test_render_tool_result_text_deduplicates_actions_embedded_in_pending():
    from vnflight.handlers import render_tool_result_text

    navigation = "--- NAVIGATION ---\n  Wait (disabled)  |  Settings  |  Archive"
    result = {
        "pending": (
            "--- CHOICE REQUIRED ---\n"
            "  1: Stay.\n\n"
            f"{navigation}\n"
            "Use act('number') or act('label') to respond."
        ),
        "buttons": navigation,
        "_footer": "  Day 0 | 30m before dusk",
    }

    rendered = render_tool_result_text(result)

    assert rendered.count("--- NAVIGATION ---") == 1
    assert rendered.endswith("Day 0 | 30m before dusk")


def test_cli_invocation_package_mode_targets_current_package():
    import os
    import sys as _sys

    from vnflight import handlers

    cmd, cwd = handlers._cli_invocation()

    assert cmd[:2] == [_sys.executable, "-c"]
    assert "from vnflight.cli import main" in cmd[2]
    package_dir = os.path.dirname(os.path.abspath(handlers.__file__))
    assert os.path.isfile(os.path.join(package_dir, "cli.py"))
    assert cwd == os.path.dirname(os.path.dirname(package_dir))


def test_cli_invocation_single_file_mode_reinvokes_artifact(monkeypatch, tmp_path):
    """Flat deployment: a downloaded vnflight.py must re-invoke ITSELF.

    The old path math walked two directories up from __file__ (correct
    only for src/vnflight/handlers.py) and then fell back to
    ``python -m vnflight`` — neither exists next to a standalone
    artifact, so MCP launch/stop/games/set_profile all broke.
    """
    import sys as _sys

    from vnflight import handlers

    artifact = tmp_path / "vnflight.py"
    artifact.write_text("# standalone build", encoding="utf-8")
    monkeypatch.setattr(handlers, "_single_file_artifact", lambda: artifact)

    cmd, cwd = handlers._cli_invocation()

    assert cmd == [_sys.executable, str(artifact)]
    assert cwd == str(artifact.parent)
