"""Tests for vnflight/handlers.py — shared tool handler implementations."""
from vnflight import act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface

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
    # -- The two surface-change terminal reasons ----------------------------

    def test_a_stale_surface_rejection_is_not_retried_into_the_new_surface(
        self, ctx,
    ):
        """The bridge refused the act because the interaction moved.

        Pinning the behaviour that already holds: neither the resync retry
        (gated on "No active choice request") nor the scene-advance recovery
        (gated on ``_transient_act_error``) matches these diagnostics, so the
        handler surfaces the failure instead of firing a second act at a
        surface it has not re-read.
        """
        from vnflight.handlers import handle_act

        ctx.client._state = {"pending_request": {
            "type": "choice_request", "id": "request-1",
            "choices": ["Go north", "Go south"],
        }}
        ctx.client._act_result = {
            "ok": False, "success": False,
            "transaction_state": "failed", "reason": "stale_surface",
            "pending": False,
            "action_nonce": "raced", "action_id": 3,
            "error": (
                "The interaction changed while the action was being "
                "accepted; inspect the current state and act again."
            ),
        }

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert result.get("success") is False
        assert result.get("reason") == "stale_surface"
        acts = [name for name, _ in ctx.client.calls if name == "act"]
        assert len(acts) == 1, ctx.client.calls

    def test_a_cancelled_successor_is_not_retried_into_the_new_surface(
        self, ctx,
    ):
        """Same discipline for ``admission_revoked_before_dispatch``."""
        from vnflight.handlers import handle_act

        ctx.client._state = {"pending_request": {
            "type": "choice_request", "id": "request-1",
            "choices": ["Go north", "Go south"],
        }}
        ctx.client._act_result = {
            "ok": False, "success": False,
            "transaction_state": "failed",
            "reason": "admission_revoked_before_dispatch",
            "pending": False,
            "action_nonce": "cancelled", "action_id": 4,
            "error": (
                "This action was cancelled before dispatch because the "
                "interaction surface it targeted changed. Retrying with the "
                "same action_nonce returns this cancelled transaction; a NEW "
                "act is admitted once the prior action settles at an observed "
                "story boundary, or once admission reopens after its idle "
                "budget."
            ),
        }

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert result.get("success") is False
        assert result.get("reason") == "admission_revoked_before_dispatch"
        acts = [name for name, _ in ctx.client.calls if name == "act"]
        assert len(acts) == 1, ctx.client.calls

    def test_only_the_act_path_asks_to_return_on_admission(self, ctx):
        """Plain-wait drain semantics are unchanged; the act path opts in."""
        from vnflight.handlers import handle_act, handle_wait

        ctx.client._state = {"pending_request": {
            "type": "choice_request", "choices": ["Go north"],
        }}
        ctx.client._act_result = {
            "ok": True, "success": True, "resolved_as": "choice",
        }

        handle_act(ctx, {"target": "1", "wait": True})
        scoped = [
            kwargs for name, kwargs in ctx.client.calls
            if name == "wait" and kwargs.get("action_nonce")
        ]
        assert scoped, ctx.client.calls
        assert all(
            kwargs.get("return_on_admission") is True for kwargs in scoped
        )

        handle_wait(ctx, {"timeout": 1, "action_nonce": scoped[0]["action_nonce"]})
        plain = [
            kwargs for name, kwargs in ctx.client.calls
            if name == "wait" and "return_on_admission" not in kwargs
        ]
        assert plain, "an explicit wait(action_nonce=...) must not opt in"

    # -- act(wait=True) returns only once a follow-up is admissible ---------

    def test_act_wait_returns_only_once_a_follow_up_would_be_admitted(self):
        """The live gap between "settled enough to render" and "admissible".

        Adapter game, 2026-08-17: _settle_wait_after_action returned on min_wait
        expiry with buttons on screen while the transaction was still applied
        and unreleased, and the agent's next act came straight back as
        409 action_in_flight.
        """
        from vnflight.handlers import HandlerContext, handle_act

        class SlowSettleClient(MockClient):
            def __init__(self):
                super().__init__()
                self.probes = 0

            def act_transaction(self, target, *, action_nonce=None,
                                accept_timeout=15.0, deadline=None,
                                invocation=None, expected_snapshot=None, expected_interaction=None, expected_decision=None, expected_epoch=None):
                self.calls.append(("act_transaction", target))
                return {
                    "ok": True, "success": True,
                    "action_nonce": "slow", "action_id": 3,
                    "transaction_state": "accepted", "pending": True,
                    "submitted_target": target, "resolved_as": "choice",
                }

            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.probes += 1
                state = "applied" if self.probes < 3 else "settled"
                return {
                    "action_nonce": "slow", "action_id": 3,
                    "transaction_state": state,
                    "pending": state != "settled",
                    "resolved_as": "choice", "label": "Go north",
                }

        client = SlowSettleClient()
        client._state = {"pending_request": {
            "type": "choice_request", "choices": ["Go north"],
        }}
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert client.probes >= 2, "it stopped looking too early"
        assert result["transaction_state"] == "settled"
        assert "admission_pending" not in (result.get("transaction") or {})

    def test_act_wait_reports_when_admission_is_still_pending(self, monkeypatch):
        """At the cap it returns as before — but never silently.

        An act with no observable outcome keeps the slot busy for the bridge's
        full idle budget; blocking the caller for that long would be worse
        than the 409 it replaces, so the wait is capped and the pending
        admission is stated on the transaction view.
        """
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        import vnflight.handlers as handlers_module
        from vnflight.handlers import HandlerContext, handle_act

        monkeypatch.setattr(
            _act_settle_handlers, "_ADMISSION_WAIT_CAP_SECONDS", 0.3)

        class BlockedClient(MockClient):
            def act_transaction(self, target, *, action_nonce=None,
                                accept_timeout=15.0, deadline=None,
                                invocation=None, expected_snapshot=None, expected_interaction=None, expected_decision=None, expected_epoch=None):
                self.calls.append(("act_transaction", target))
                return {
                    "ok": True, "success": True,
                    "action_nonce": "blocked", "action_id": 4,
                    "transaction_state": "accepted", "pending": True,
                    "submitted_target": target, "resolved_as": "choice",
                }

            def action_transaction(self, action_nonce, *, timeout=3.0):
                return {
                    "action_nonce": "blocked", "action_id": 4,
                    "transaction_state": "applied", "pending": True,
                    "resolved_as": "choice",
                }

        client = BlockedClient()
        client._state = {"pending_request": {
            "type": "choice_request", "choices": ["Go north"],
        }}
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert result["transaction"]["admission_pending"] is True
        assert 'wait(action_nonce="blocked")' in result["warning"]
        # The admission flags themselves still never reach the act result.
        assert "admission_open" not in result

    def test_the_admission_wait_never_outlives_the_callers_deadline(self, simulated_host_time):
        """result_timeout is the whole budget; this only ever spends the rest."""
        _time = simulated_host_time

        from vnflight.handlers import HandlerContext, _await_act_admission

        class BlockedClient(MockClient):
            def __init__(self):
                super().__init__()
                self.probes = 0

            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.probes += 1
                return {
                    "action_nonce": action_nonce,
                    "transaction_state": "applied", "pending": True,
                }

        client = BlockedClient()
        ctx = HandlerContext(client=client)
        result = {
            "ok": True, "action_nonce": "blocked",
            "transaction_state": "applied",
            "text": "The story remains top-level.",
            "story": [{"text": "A formatted story row."}],
            "pending": "--- CHOICE REQUIRED ---",
            "buttons": [{"label": "Continue"}],
        }

        started = _time.monotonic()
        _await_act_admission(ctx, result, deadline=_time.monotonic() - 1)

        assert _time.monotonic() - started < 0.5
        assert client.probes == 0, "an exhausted budget must not perform I/O"
        assert result["transaction"]["admission_pending"] is True
        assert result["transaction"] == {
            "action_nonce": "blocked",
            "transaction_state": "applied",
            "admission_pending": True,
        }
        assert result["pending"] == "--- CHOICE REQUIRED ---"

    def test_timeout_with_verified_successor_does_not_demand_another_wait(self, monkeypatch):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import (
            HandlerContext,
            _mark_act_result_timeout,
            _returned_decision_is_actionable,
        )

        client = MockClient()
        snapshot = {
            "request_type": "choice_request",
            "request": {"choices": ["Continue"]},
            "screen": {"interactions": [{
                "display_label": "Continue",
                "index": 1,
                "action_strs": ["Return value=continue"],
            }]},
        }
        client.last_request_id = "req-next"
        client.last_actionable_snapshot = snapshot
        ctx = HandlerContext(client=client)
        result = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue",
            "transaction": {
                "action_nonce": "slow",
                "transaction_state": "applied",
            },
            "_data": {
                "_pending_raw": {"id": "req-next", "choices": ["Continue"]},
                "_actionable_snapshot": snapshot,
            },
        }

        actionable = _returned_decision_is_actionable(
            ctx, result, acted_request_id="req-old")
        _mark_act_result_timeout(result, actionable_decision=actionable)

        assert result["result_timeout_reached"] is True
        assert result["transaction"]["admission_pending"] is True
        assert result["transaction"]["successor_actionable"] is True
        assert result["warning"].endswith(
            "Call wait() before acting again.")

    def test_timeout_marker_does_not_contradict_failed_transaction(self):
        from vnflight.handlers import _mark_act_result_timeout

        for state in ("failed", "rejected"):
            result = {
                "result_timeout_reached": True,
                "transaction": {
                    "action_nonce": "finished",
                    "transaction_state": state,
                    "pending": False,
                },
            }

            _mark_act_result_timeout(result)

            assert "result_timeout_reached" not in result
            assert "admission_pending" not in result["transaction"]

    def test_settled_transaction_keeps_presentation_timeout_honest(self):
        from vnflight.handlers import _mark_act_result_timeout

        result = {
            "text": "The opening story is available.",
            "transaction": {
                "action_nonce": "finished",
                "transaction_state": "settled",
                "pending": False,
            },
        }

        _mark_act_result_timeout(result)

        assert result["result_timeout_reached"] is True
        assert "admission_pending" not in result["transaction"]
        assert "observation reached the result timeout" in result["warning"]
        assert result["text"] == "The opening story is available."

    def test_handle_act_warns_when_settled_story_reaches_deadline_before_menu(
        self, monkeypatch,
    ):
        from unittest.mock import Mock
        import vnflight.handlers as handlers
        from vnflight.handlers import HandlerContext, handle_act, handle_wait

        class BoundaryClient(MockClient):
            def __init__(self):
                super().__init__()
                self._state = {
                    "game_state": {
                        "interactions": [{
                            "type": "button",
                            "index": 1,
                            "display_label": "Start",
                            "disabled": False,
                        }],
                    },
                }
                self._screen = {
                    "type": "screen_content",
                    "main_menu": True,
                    "screens": ["main_menu"],
                    "buttons": [{"label": "Start", "screen": "main_menu"}],
                }
                self._act_result = {
                    "ok": True,
                    "success": True,
                    "resolved_as": "button",
                    "label": "Start",
                    "screen": "main_menu",
                }
                self.successor_results = [
                    MockWaitResult(pending={
                        "type": "choice_request",
                        "id": "specialization-menu",
                        "choices": ["Signals", "Physics", "Computing"],
                    }),
                    MockWaitResult(),
                ]

            def wait(self, timeout=60, **kw):
                self.calls.append(("wait", {"timeout": timeout, **kw}))
                if self.successor_results:
                    return self.successor_results.pop(0)
                return MockWaitResult()

        def settle_at_deadline(_ctx, result, params, _settle_context):
            # Starting the game consumes the main-menu button before the
            # opening narration settles.  Keep the fake on that same boundary
            # so the consumed Start surface cannot masquerade as a successor.
            _ctx.client._state = {}
            _ctx.client._screen = None
            result.pop("pending", None)
            result.pop("buttons", None)
            data = result.get("_data")
            if isinstance(data, dict):
                data.pop("pending", None)
                data.pop("buttons", None)
            clock.monotonic.return_value += 0.6
            transaction = {
                "action_nonce": result["action_nonce"],
                "action_id": result["action_id"],
                "transaction_state": "settled",
                "resolved_as": "button",
                "pending": False,
            }
            result["wait"] = {
                "text": "The complete opening story.",
                "transaction": transaction,
                "_data": {"transaction": transaction},
            }
            result["text"] = "The complete opening story."
            result["transaction"] = transaction
            result["transaction_state"] = "settled"
            result["resolved_as"] = "button"

        # Only settlement consumes the budget. A slow preflight must not
        # turn this into a refusal before the simulated click.
        clock = Mock(wraps=time)
        clock.monotonic.return_value = time.monotonic()
        monkeypatch.setattr(_act_handlers, "_act_result_timeout", lambda _params: 0.5)
        monkeypatch.setattr(
            _act_handlers, "_settle_after_successful_act", settle_at_deadline)
        ctx = HandlerContext(client=BoundaryClient())

        from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

        with monkeypatch.context() as act_clock:
            install_clock(act_clock, clock, HANDLER_CLOCK_MODULES)
            acted = handle_act(ctx, {"target": "Start", "wait": True})

        assert acted["transaction_state"] == "settled"
        assert acted.get("result_timeout_reached") is True, acted
        assert "admission_pending" not in acted["transaction"]
        assert "observation reached the result timeout" in acted["warning"]
        assert acted["text"] == "The complete opening story."
        assert "pending" not in acted

        successor = handle_wait(ctx, {"timeout": 1})
        assert "Signals" in successor["pending"]
        assert "complete opening story" not in (successor.get("text") or "")
        assert "pending" not in handle_wait(ctx, {"timeout": 1})

    def test_timeout_keeps_warning_for_unverified_or_consumed_decision(self, monkeypatch):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import (
            HandlerContext,
            _mark_act_result_timeout,
            _returned_decision_is_actionable,
        )

        client = MockClient()
        client.last_request_id = "req-acted"
        client.last_actionable_snapshot = {"request_id": "req-acted"}
        ctx = HandlerContext(client=client)
        result = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Again",
            "buttons": "--- OTHER ---\n  - Journal",
            "transaction": {"transaction_state": "applied"},
            "_data": {
                "buttons": [{"label": "Journal"}],
                "_pending_raw": {"id": "req-acted", "choices": ["Again"]},
                "_actionable_snapshot": {"request_id": "req-acted"},
            },
        }

        actionable = _returned_decision_is_actionable(
            ctx, result, acted_request_id="req-acted")
        _mark_act_result_timeout(result, actionable_decision=actionable)

        assert actionable is False
        assert "still settling" in result["warning"]
        assert result["warning"].endswith("Call wait() to continue this transaction.")
        assert "pending" not in result
        assert "buttons" not in result
        assert "_pending_raw" not in result["_data"]
        assert "buttons" not in result["_data"]
        assert result["_stale_pending_suppressed"] is True

    def test_timeout_warning_uses_plain_wait_across_receipt_retirement(self, monkeypatch):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import _mark_act_result_timeout

        result = {
            "action_nonce": "action-47",
            "transaction": {
                "action_nonce": "action-47",
                "transaction_state": "applied",
            },
        }

        _mark_act_result_timeout(result)

        assert "Call wait() to continue this transaction." in result["warning"]
        assert "action_nonce" not in result["warning"]

    def test_story_timeout_warning_describes_confirmation_and_clears(self, monkeypatch):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import (
            _clear_settling_warning_for_actionable_decision,
            _mark_act_result_timeout,
        )

        result = {
            "text": "All currently available story is visible.",
            "transaction": {
                "action_nonce": "action-story",
                "transaction_state": "applied",
            },
        }

        _mark_act_result_timeout(result)

        assert result["warning"].startswith("Available output is shown. The action ran.")
        assert "Do not repeat the action" in result["warning"]
        assert "Call wait() to check its result" in result["warning"]
        assert "action_nonce" not in result["warning"]

        result["transaction"]["admission_open"] = True
        _clear_settling_warning_for_actionable_decision(result)
        assert "warning" not in result

    def test_verified_successor_clears_an_earlier_settling_warning(self):
        from vnflight.handlers import (
            _clear_settling_warning_for_actionable_decision,
        )

        result = {
            "warning": (
                "The action was accepted, but its result is still settling. "
                'Call wait(action_nonce="action-48") to continue this '
                "transaction."
            ),
            "_stale_pending_suppressed": True,
            "transaction": {"transaction_state": "applied"},
        }

        _clear_settling_warning_for_actionable_decision(result)

        assert 'wait(action_nonce="action-48")' in result["warning"]
        assert "_stale_pending_suppressed" not in result
        assert result["transaction"]["successor_actionable"] is True

    def test_actionable_successor_clears_warning_when_admission_is_open(self):
        from vnflight.handlers import (
            _clear_settling_warning_for_actionable_decision,
        )

        result = {
            "warning": (
                "The action was accepted, but its result is still settling. "
                'Call wait(action_nonce="action-49") to continue this '
                "transaction."
            ),
            "transaction": {
                "action_nonce": "action-49",
                "transaction_state": "applied",
                "admission_open": True,
            },
        }

        _clear_settling_warning_for_actionable_decision(result)

        assert "warning" not in result
        assert result["transaction"]["successor_actionable"] is True

    def test_slow_preflight_read_spends_only_the_shared_act_budget(self, ctx, simulated_story_time):
        # Keep the exact 30 ms budget independent of host uptime and clock resolution.
        time = simulated_story_time
        time.now = 0.0
        from vnflight.handlers import handle_act

        state_calls = []

        def slow_state(*, timeout=3.0):
            state_calls.append(timeout)
            time.sleep(timeout)
            return {}

        ctx.client.state = slow_state
        started = time.monotonic()
        result = handle_act(ctx, {
            "target": "Continue", "wait": False, "result_timeout": 0.03,
        })
        elapsed = time.monotonic() - started

        assert result["reason"] == "result_timeout_before_submission"
        assert len(state_calls) == 1
        assert state_calls[0] <= 0.03
        assert not any(call[0] == "act" for call in ctx.client.calls)
        assert elapsed < 0.15

    def test_broadcast_presentation_does_not_spend_result_budget(self, ctx, monkeypatch):
        """Broadcast pacing before mutation is not transaction observation time."""
        from types import SimpleNamespace
        from vnflight import handlers
        from vnflight.handlers import handle_act

        # This checks accounting, not scheduler latency. A real 30 ms budget
        # can expire before the hook even starts on a busy Windows host.
        now = [1000.0]
        def advance(seconds):
            now[0] += seconds
        from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

        install_clock(
            monkeypatch,
            SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0], sleep=advance),
            HANDLER_CLOCK_MODULES,
        )

        ctx.client._state = _menu_state("Continue")
        ctx.hooks.before_action = lambda _name, _payload: advance(0.04)

        result = handle_act(ctx, {
            "target": "1", "wait": False, "result_timeout": 0.03,
        })

        assert result.get("success") is True
        assert result.get("reason") != "result_timeout_before_submission"
        assert ctx.client.action_calls[-1] == ("act", 1)

    def test_transport_deadline_still_bounds_broadcast_presentation(self, ctx):
        """A slow bubble drain must return before the outer tools/call dies."""
        import time
        from vnflight.handlers import handle_act

        ctx.client._state = _menu_state("Continue")
        ctx.hooks.before_action = lambda _name, _payload: time.sleep(0.04)

        result = handle_act(ctx, {
            "target": "1",
            "wait": False,
            "result_timeout": 1,
            "_transport_deadline": time.monotonic() + 0.02,
        })

        assert result["reason"] == "transport_timeout_before_submission"
        assert not [
            call for call in ctx.client.action_calls if call[0] == "act"
        ]

    def test_broadcast_presentation_reserves_action_acceptance_window(self, ctx):
        """A saturated bubble drain must leave time to submit the action."""
        import time
        from vnflight.handlers import handle_act

        ctx.client._state = _menu_state("Continue")
        observed = {}

        def consume_presentation_budget(_name, payload):
            observed.update(payload)
            time.sleep(max(
                0.0,
                payload["_transport_deadline"] - time.monotonic() + 0.01,
            ))

        ctx.hooks.before_action = consume_presentation_budget
        outer_deadline = time.monotonic() + 0.35
        result = handle_act(ctx, {
            "target": "1",
            "wait": False,
            "result_timeout": 1,
            "accept_timeout": 0.18,
            "_transport_deadline": outer_deadline,
        })

        assert observed["_transport_deadline"] <= outer_deadline - 0.17
        assert result.get("success") is True
        assert ctx.client.action_calls[-1] == ("act", 1)

    def test_presentation_reserves_only_effective_acceptance_window(self, ctx, simulated_host_time):
        """A short result budget must not discard unused transport headroom."""
        time = simulated_host_time
        from vnflight.handlers import handle_act

        ctx.client._state = _menu_state("Continue")
        observed = {}
        ctx.hooks.before_action = (
            lambda _name, payload: observed.update(payload)
        )
        outer_deadline = time.monotonic() + 1.0

        result = handle_act(ctx, {
            "target": "1",
            "wait": False,
            "result_timeout": 0.08,
            "accept_timeout": 15,
            "_transport_deadline": outer_deadline,
        })

        assert outer_deadline - 0.09 <= observed["_transport_deadline"]
        assert observed["_transport_deadline"] < outer_deadline
        assert result.get("success") is True

    def test_expired_settle_enrichment_does_no_io_and_flushes_booked_rows(
        self, ctx,
    ):
        import time
        from vnflight.handlers import (
            _append_renpy_exception_hint_on_failed_act,
            _mark_scene_unchanged_after_settle,
            _merge_passive_overlay_text,
            _refresh_missing_screen_text_from_state,
        )

        deadline = time.monotonic() - 1
        ctx.overlay.pending_deliveries = [{"id": "row-1", "text": "late"}]
        ctx.client.calls.clear()
        result = {"pending": "1. Continue"}

        _refresh_missing_screen_text_from_state(
            ctx, result, {"format": "text", "_result_deadline": deadline})
        _merge_passive_overlay_text(
            ctx, result, fmt="text", deadline=deadline)
        _mark_scene_unchanged_after_settle(
            ctx, result, pre_act_seq=1, deadline=deadline)
        _append_renpy_exception_hint_on_failed_act(
            ctx, {"success": False, "error": "failed"}, deadline=deadline)

        assert ctx.client.calls == []
        assert ctx.overlay.pending_deliveries == []
        assert result["screen_text"] == "late"

    def test_act_settle_receives_only_budget_left_after_acceptance(self):
        """Acceptance and settlement share one result_timeout deadline."""
        import time as _time

        from vnflight.handlers import HandlerContext, handle_act

        class SlowAcceptanceClient(MockClient):
            def act_transaction(self, target, *, action_nonce=None,
                                accept_timeout=15.0, deadline=None,
                                invocation=None, expected_snapshot=None, expected_interaction=None, expected_decision=None, expected_epoch=None):
                self.calls.append(("accept_timeout", accept_timeout))
                _time.sleep(0.08)
                return super().act_transaction(
                    target,
                    action_nonce=action_nonce,
                    accept_timeout=accept_timeout,
                )

        client = SlowAcceptanceClient()
        client._state = _menu_state("Continue")
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {
            "target": "1", "wait": True, "result_timeout": 0.2,
        })

        accept_timeout = next(
            payload for name, payload in client.calls
            if name == "accept_timeout"
        )
        settle_timeout = next(
            payload["timeout"] for name, payload in client.calls
            if name == "wait"
        )
        assert 0 < accept_timeout <= 0.2 + 1e-6
        assert 0 <= settle_timeout < 0.16
        assert result["transaction_state"] == "settled"

    def test_admission_probe_receives_only_the_remaining_budget(self, simulated_host_time):
        _time = simulated_host_time

        from vnflight.handlers import HandlerContext, _await_act_admission

        class ReleasingClient(MockClient):
            def __init__(self):
                super().__init__()
                self.timeout = None

            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.timeout = timeout
                return {
                    "action_nonce": action_nonce,
                    "transaction_state": "applied",
                    "pending": True,
                    "admission_open": True,
                }

        client = ReleasingClient()
        result = {
            "ok": True, "action_nonce": "releasing",
            "transaction_state": "applied",
        }
        deadline = _time.monotonic() + 0.5

        _await_act_admission(
            HandlerContext(client=client), result, deadline=deadline,
        )

        assert 0 < client.timeout <= 0.5 + 1e-6

    def test_an_open_admission_gate_ends_the_wait_without_a_settle(self):
        """admission_open is the contract; ``settled`` is not required."""
        import time as _time

        from vnflight.handlers import HandlerContext, _await_act_admission

        class ReleasingClient(MockClient):
            def __init__(self):
                super().__init__()
                self.probes = 0

            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.probes += 1
                view = {
                    "action_nonce": action_nonce, "action_id": 8,
                    "transaction_state": "applied", "pending": True,
                }
                if self.probes > 1:
                    view["admission_open"] = True
                    view["released_by"] = "idle_ttl_live_shim"
                return view

        client = ReleasingClient()
        ctx = HandlerContext(client=client)
        result = {
            "ok": True, "action_nonce": "released",
            "transaction_state": "applied",
        }

        _await_act_admission(ctx, result, deadline=_time.monotonic() + 30)

        assert client.probes == 2
        assert "admission_pending" not in result["transaction"]
        # Bookkeeping still stays off the act result itself.
        assert "admission_open" not in result

    def test_act_result_never_carries_the_admission_flags(self):
        """admission_open/released_by are transaction fields, not shim metadata.

        The apply probe copies every NON-bookkeeping key of the transaction
        into the act result as the shim's resolution metadata, so an admission
        signal that is not declared bookkeeping is promoted as if the game had
        reported it.
        """
        from vnflight.handlers import HandlerContext, _probe_act_resolution

        class ReleasedProbeClient(MockClient):
            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.calls.append(("action_transaction", action_nonce))
                return {
                    "action_nonce": action_nonce, "action_id": 7,
                    "transaction_state": "applied", "pending": True,
                    "admission_open": True, "released_by": "abandoned_shim",
                    "gate_released": True, "gate_released_by": "abandoned_shim",
                    "gate_released_at": 123.0,
                    "resolved_as": "choice", "label": "Go north",
                }

        ctx = HandlerContext(client=ReleasedProbeClient())
        result = _probe_act_resolution(ctx, {
            "ok": True, "success": True,
            "action_nonce": "released", "transaction_state": "accepted",
        })

        # The shim's resolution IS promoted...
        assert result["resolved_as"] == "choice"
        assert result["label"] == "Go north"
        # ...and the admission bookkeeping is not.
        for leaked in (
            "admission_open", "released_by",
            "gate_released", "gate_released_by", "gate_released_at",
        ):
            assert leaked not in result, leaked

    def test_transaction_resolution_is_promoted_before_hook_and_bookkeeping(self):
        from vnflight.handlers import HandlerContext, Hooks, handle_act

        class TransactionClient(MockClient):
            def act_transaction(self, target, **kwargs):
                self.calls.append(("act_transaction", target))
                return {
                    "ok": True, "success": True,
                    "action_nonce": "tx-button", "action_id": 4,
                    "transaction_state": "accepted", "pending": True,
                }

        client = TransactionClient()
        client._state = {
            "game_state": {
                "interactions": [{
                    "type": "button", "display_label": "Options",
                    "index": 1, "disabled": False,
                }],
            },
        }
        client._wait_result = MockWaitResult(transaction={
            "action_nonce": "tx-button", "action_id": 4,
            "transaction_state": "settled", "pending": False,
            "resolved_as": "button", "resolved_label": "Options",
            "input_event_timeline": {"seq": 12}, "settled_input_timeline": {"timeline_serial": 2},
        })
        hook_sources = []

        def after_act(source, target, result):
            hook_sources.append(source)
            return result

        ctx = HandlerContext(client=client, hooks=Hooks(after_act=after_act))
        result = handle_act(ctx, {"target": "Options", "wait": True})

        assert hook_sources == ["button"]
        assert result["transaction_state"] == "settled"
        assert result["resolved_as"] == "button"
        assert result["transaction_pending"] is False
        assert result["transaction"]["action_nonce"] == "tx-button"
        for key in ("input_event_timeline", "settled_input_timeline"):
            assert key not in result and key not in result["transaction"]
        assert getattr(client, "_acted_request_id", None) is None

    def test_numeric_target(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = _menu_state("Go left", "Go right")
        ctx.client._act_result = {"ok": True, "chosen": 1}
        result = handle_act(ctx, {"target": "2"})
        assert ("act", 2) in ctx.client.action_calls

    def test_integer_target(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = _menu_state("Continue")
        result = handle_act(ctx, {"target": 1})
        assert ("act", 1) in ctx.client.action_calls

    def test_failed_act_reports_renpy_exception_anomaly(self, ctx):
        from vnflight.handlers import handle_act

        anomaly = {
            "type": "renpy_exception",
            "message": "Ren'Py exception: bad screen action",
        }
        ctx.client._state = dict(_menu_state('Start'), anomaly=anomaly)
        ctx.client._act_result = {
            "ok": False,
            "error": "Timed out waiting for act result",
        }

        result = handle_act(ctx, {"target": "Start", "wait": False})

        assert "Timed out waiting for act result" in result["error"]
        assert "Ren'Py exception detected" in result["error"]
        assert result["_renpy_exception_anomaly"] == anomaly

    def test_label_target_goes_to_act(self, ctx):
        # The label is resolved once on the host; act() receives the
        # resolved row's identity (a request-only row's display index).
        from vnflight.handlers import handle_act
        ctx.client._pending = {
            "type": "choice_request",
            "choices": ["Go north", "Go south", "Stay here"],
        }
        result = handle_act(ctx, {"target": "Go south"})
        assert ("act", "2") in ctx.client.action_calls

    def test_label_target_strips_rendered_choice_annotation(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "pending_request": {
                "type": "choice_request",
                "choices": ["Ask politely"],
                "full_items": [
                    {
                        "label": "Ask politely",
                        "annotation": "friendly",
                        "is_disabled": False,
                    },
                ],
            },
            "game_state": {
                "interactions": [
                    {
                        "index": 1,
                        "type": "choice",
                        "display_label": "Ask politely",
                        "disabled": False,
                    },
                ],
            },
        }

        handle_act(ctx, {"target": "Ask politely  (friendly)", "wait": False})

        assert ("act", "Ask politely") in ctx.client.action_calls
        assert ("act", "Ask politely  (friendly)") not in ctx.client.action_calls

    def test_label_target_coalesces_pending_and_interaction_annotation(self, ctx):
        """An adapter game reports one attitude row through two enriched sources."""
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "pending_request": {
                "type": "choice_request",
                "choices": [{"id": "friendly", "label": "Ask politely"}],
                "full_items": [{
                    "label": "Ask politely",
                    "annotation": "friendly",
                    "is_disabled": False,
                }],
            },
            "game_state": {
                "interactions": [{
                    "index": 1,
                    "type": "choice",
                    "display_label": "Ask politely",
                    "annotation": "friendly",
                    "id": "friendly",
                    "disabled": False,
                }],
            },
        }

        handle_act(ctx, {"target": "Ask politely  (friendly)", "wait": False})

        assert ("act", "friendly") in ctx.client.action_calls
        assert ("act", "Ask politely") not in ctx.client.action_calls
        assert ("act", "Ask politely  (friendly)") not in ctx.client.action_calls

    @pytest.mark.parametrize("target", [
        "friendly: Ask politely",
        "friendly",
        "Ask poli",
        "friendly: Ask poli",
    ])
    def test_label_target_accepts_choice_annotation_aliases(self, ctx, target):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "pending_request": {
                "type": "choice_request",
                "choices": ["Ask politely", "Keep distance"],
                "full_items": [
                    {
                        "label": "Ask politely",
                        "annotation": "friendly",
                        "is_disabled": False,
                    },
                    {
                        "label": "Keep distance",
                        "annotation": "distanced",
                        "is_disabled": False,
                    },
                ],
            },
            "game_state": {
                "interactions": [
                    {
                        "index": 1,
                        "type": "choice",
                        "display_label": "Ask politely",
                        "disabled": False,
                    },
                    {
                        "index": 2,
                        "type": "choice",
                        "display_label": "Keep distance",
                        "disabled": False,
                    },
                ],
            },
        }

        handle_act(ctx, {"target": target, "wait": False})

        assert ("act", "Ask politely") in ctx.client.action_calls

    def test_label_target_accepts_live_interaction_annotation_aliases(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "pending_request": {
                "type": "choice_request",
                "choices": ["Ask politely", "Keep distance"],
            },
            "game_state": {
                "interactions": [
                    {
                        "index": 1,
                        "type": "choice",
                        "display_label": "Ask politely",
                        "annotation": "friendly",
                        "disabled": False,
                    },
                    {
                        "index": 2,
                        "type": "choice",
                        "display_label": "Keep distance",
                        "annotation": "distanced",
                        "disabled": False,
                    },
                ],
            },
        }

        handle_act(ctx, {"target": "friendly", "wait": False})

        assert ("act", "Ask politely") in ctx.client.action_calls
        assert ("act", "friendly") not in ctx.client.action_calls

    def test_numeric_target_prefers_rendered_overlay_button(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "stale-story",
                "full_items": [
                    {"label": "I approach Robin.", "is_disabled": False},
                    {"label": "I go outside.", "is_disabled": False},
                ],
            },
            "screen": {
                "overlay_active": True,
                "buttons": [
                    {"label": "Food Rations", "screen": "inventory", "actions": ["Return"]},
                    {"label": "Wild Plants", "screen": "inventory", "actions": ["Return"]},
                    {"label": "Small Healing Potion", "screen": "inventory", "actions": ["Return"]},
                ],
            },
        }

        handle_act(ctx, {"target": "3", "wait": False})

        assert ("act", "Small Healing Potion") in ctx.client.action_calls
        assert ("act", 3) not in ctx.client.action_calls

    def test_numeric_target_out_of_range_choices_only_errors(self, ctx):
        # act(N) past the last choice with no buttons must tell the agent,
        # not fall through to a shim no-op the client reports as ok.
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "oor-choices",
                "full_items": [
                    {"label": "Go north", "is_disabled": False},
                    {"label": "Go south", "is_disabled": False},
                ],
            },
        }

        result = handle_act(ctx, {"target": "9", "wait": False})

        assert "out of range" in result.get("error", "")
        assert "2 option" in result["error"]
        assert ("act", 9) not in ctx.client.action_calls

    def test_numeric_target_out_of_range_with_buttons_errors(self, ctx):
        # Two choices + one numbered button → max visible 3. act(9) errors,
        # but the in-range button act(3) still resolves (no over-eager guard).
        from vnflight.handlers import handle_act
        base_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "oor-buttons",
                "full_items": [
                    {"label": "Take it.", "is_disabled": False},
                    {"label": "Forget it.", "is_disabled": False},
                ],
            },
            "screen": {
                "buttons": [
                    {"label": "Take it.", "screen": "", "actions": ["ChoiceReturn"]},
                    {"label": "Forget it.", "screen": "", "actions": ["ChoiceReturn"]},
                    {"label": "[Sell: Bronze Rod]", "screen": "selling",
                     "actions": ["Return"], "index": 3},
                ],
            },
        }
        ctx.client._state = dict(base_state)
        oor = handle_act(ctx, {"target": "9", "wait": False})
        assert "out of range" in oor.get("error", "")
        assert "3 option" in oor["error"]

        # In-range button still works.
        ctx.client.calls.clear()
        ctx.client._state = dict(base_state)
        handle_act(ctx, {"target": "3", "wait": False})
        assert ("act", "[Sell: Bronze Rod]") in ctx.client.action_calls

    def test_numeric_target_above_choice_count_prefers_rendered_button(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "sell-story",
                "full_items": [
                    {"label": "Take it.", "is_disabled": False},
                    {"label": "Forget it.", "is_disabled": False},
                ],
            },
            "screen": {
                "buttons": [
                    {"label": "Take it.", "screen": "", "actions": ["ChoiceReturn"]},
                    {"label": "Forget it.", "screen": "", "actions": ["ChoiceReturn"]},
                    {"label": "[Sell: Bronze Rod]", "screen": "selling", "actions": ["Return"], "index": 3},
                ],
            },
        }

        handle_act(ctx, {"target": "3", "wait": False})

        assert ("act", "[Sell: Bronze Rod]") in ctx.client.action_calls
        assert ("act", 3) not in ctx.client.action_calls

    def test_numeric_target_prefers_rendered_choice_over_nav_button(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "stale-count",
                "full_items": [
                    {"label": "[Finish your shift.] Ready?", "is_disabled": False},
                    {"label": "(lie) I found the key.", "is_disabled": False},
                    {"label": "I check the timetables again.", "is_disabled": False},
                    {"label": "I go outside.", "is_disabled": False},
                ],
            },
            "game_state": {
                "interactions": [
                    {
                        "source": "button",
                        "type": "quick_menu",
                        "index": 5,
                        "display_label": "Character",
                        "action_names": ["ShowMenu"],
                    },
                ],
            },
        }

        def add_rendered_choice(data):
            pending = {
                "type": "choice",
                "id": "stale-count",
                "choices": [
                    {"label": "[Finish your shift.] Ready?", "index": 1},
                    {"label": "(lie) I found the key.", "index": 2},
                    {"label": "I've been to the office.", "index": 3},
                    {"label": "I check the timetables again.", "index": 4},
                    {"label": "I go outside.", "index": 5},
                ],
            }
            data["pending"] = pending
            data["buttons"] = [
                {"label": "Character", "screen": "quick_menu", "index": 5},
            ]
            return data

        ctx.hooks.after_state = add_rendered_choice
        from vnflight.handlers import handle_state
        handle_state(ctx, {"brief": False})

        handle_act(ctx, {"target": "5", "wait": False})

        assert ("act", "I go outside.") in ctx.client.action_calls
        assert ("act", "Character") not in ctx.client.action_calls
        assert ("act", 5) not in ctx.client.action_calls

    def test_numeric_target_uses_rendered_choice_id_when_index_is_compacted(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "compacted",
                "choices": ["Ask about herbs."],
                "full_items": [
                    {"label": "A contextual hint.", "is_caption": True, "is_disabled": False},
                    {"label": "Ask about herbs.", "is_disabled": False},
                ],
            },
            "game_state": {
                "interactions": [
                    {
                        "source": "info",
                        "type": "info",
                        "index": 1,
                        "display_label": "A contextual hint.",
                    },
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 2,
                        "id": "choice:ask-herbs",
                        "display_label": "Ask about herbs.",
                        "disabled": False,
                    },
                ],
            },
        }

        def add_rendered_choice(data):
            data["pending"] = {
                "type": "choice",
                "id": "compacted",
                "choices": [
                    {"label": "Ask about herbs.", "index": 1},
                ],
            }
            return data

        ctx.hooks.after_state = add_rendered_choice
        from vnflight.handlers import handle_state
        handle_state(ctx, {"brief": False})

        handle_act(ctx, {"target": "1", "wait": False})

        assert ("act", "choice:ask-herbs") in ctx.client.action_calls
        assert ("act", 1) not in ctx.client.action_calls
        assert ("act", "Ask about herbs.") not in ctx.client.action_calls

    def test_numeric_target_keeps_numeric_when_rendered_index_matches_shim(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "slay-style",
                "full_items": [
                    {"label": "Option one.", "is_disabled": False},
                    {"label": "Option two.", "is_disabled": False},
                ],
            },
            "game_state": {
                "interactions": [
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 1,
                        "id": "choice:one",
                        "display_label": "Option one.",
                        "disabled": False,
                    },
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 2,
                        "id": "choice:two",
                        "display_label": "Option two.",
                        "disabled": False,
                    },
                ],
            },
        }

        def add_rendered_choice(data):
            data["pending"] = {
                "type": "choice",
                "id": "slay-style",
                "choices": [
                    {"label": "Option one.", "index": 1},
                    {"label": "Option two.", "index": 2},
                ],
            }
            return data

        ctx.hooks.after_state = add_rendered_choice
        from vnflight.handlers import handle_state
        handle_state(ctx, {"brief": False})

        handle_act(ctx, {"target": "2", "wait": False})

        assert ("act", 2) in ctx.client.action_calls
        assert ("act", "choice:two") not in ctx.client.action_calls
        assert ("act", "Option two.") not in ctx.client.action_calls

    def test_numeric_target_resyncs_lost_active_choice_request(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "opening",
                "choices": [f"Option {i}" for i in range(1, 12)],
            },
            "game_state": {
                "interactions": [
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": i,
                        "display_label": f"Option {i}",
                        "disabled": False,
                    }
                    for i in range(1, 12)
                ],
            },
        }
        responses = [
            {
                "ok": False,
                "error": "No active choice request for choice resolution",
                "action_nonce": "failed-opening",
            },
            {"ok": True, "chosen": 10},
        ]
        ctx.client._active_action_nonces = ["failed-opening"]
        ctx.client._act_transactions["failed-opening"] = {
            "action_nonce": "failed-opening",
            "transaction_state": "failed",
        }
        ctx.client._state["event_counter"] = 41
        ctx.client._command_results["resync"] = {
            "type": "command_result",
            "command": "resync",
            "success": True,
        }
        seen_nonce = {}

        def send_command(name, args=None, nonce=None, **kwargs):
            ctx.client.calls.append(("_send_command", (name, args)))
            assert "nonce" not in (args or {})
            seen_nonce["value"] = nonce
            ctx.client._command_results["resync"]["nonce"] = seen_nonce["value"]
            return True, f"Command '{name}' sent."

        ctx.client._send_command = send_command

        def act(target):
            ctx.client.calls.append(("act", target))
            return responses.pop(0)

        ctx.client.act = act

        result = handle_act(ctx, {
            "target": "10",
            "wait": False,
            "_mcp_server_instance_id": "server-a",
            "_mcp_call_id": "call-a",
            "_mcp_original_target": "10",
        })

        assert result["ok"] is True
        assert result["_resynced_before_act"] is True
        assert result["_recovered_from_action_nonce"] == "failed-opening"
        assert result["_original_error"].startswith("No active choice request")
        assert "failed-opening" not in ctx.client._active_action_nonces
        assert ctx.client.action_transaction("failed-opening") == {
            "action_nonce": "failed-opening",
            "transaction_state": "failed",
        }
        assert ("_retire_auto_action_nonce", {
            "action_nonce": "failed-opening",
            "reason": "resync_retry_replaced",
        }) in ctx.client.calls
        invocations = [
            call[1]["invocation"]
            for call in ctx.client.calls
            if call[0] == "act_transaction"
        ]
        assert invocations == [
            {
                "server_instance_id": "server-a",
                "call_id": "call-a",
                "original_target": "10",
                "attempt_kind": "initial",
            },
            {
                "server_instance_id": "server-a",
                "call_id": "call-a",
                "original_target": "10",
                "attempt_kind": "resync_retry",
            },
        ]
        assert ctx.client.action_calls.count(("act", 10)) == 2
        assert seen_nonce["value"]
        assert ("_wait_command_result", {
            "command": "resync",
            "timeout": 3.0,
            "after_seq": 41,
            "match": True,
        }) in ctx.client.calls

    def test_failed_resync_retry_keeps_original_nonce_auto_selectable(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        ctx.client._active_action_nonces = ["failed-opening"]
        monkeypatch.setattr(
            _act_settle_handlers,
            "_run_resync_for_act_retry",
            lambda *args, **kwargs: {"ok": True},
        )
        ctx.client.act_transaction = lambda *args, **kwargs: {
            "ok": False,
            "action_nonce": "retry-opening",
            "error": "retry failed",
        }

        result = handlers._retry_failed_act_after_resync(
            ctx,
            {
                "ok": False,
                "action_nonce": "failed-opening",
                "error": "No active choice request for choice resolution",
            },
            target="Option one",
            act_target="Option one",
            pre_rendered={"_data": {"pending": {"choices": ["Option one"]}}},
        )

        assert result["_resync_retry_failed"] is True
        assert ctx.client._active_action_nonces == ["failed-opening"]
        assert not any(
            call[0] == "_retire_auto_action_nonce"
            for call in ctx.client.calls
        )

    def test_same_nonce_resync_success_does_not_retire_live_retry(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        ctx.client._active_action_nonces = ["same-opening"]
        monkeypatch.setattr(
            _act_settle_handlers,
            "_run_resync_for_act_retry",
            lambda *args, **kwargs: {"ok": True},
        )
        ctx.client.act_transaction = lambda *args, **kwargs: {
            "ok": True,
            "action_nonce": "same-opening",
        }

        result = handlers._retry_failed_act_after_resync(
            ctx,
            {
                "ok": False,
                "action_nonce": "same-opening",
                "error": "No active choice request for choice resolution",
            },
            target="Option one",
            act_target="Option one",
            pre_rendered={"_data": {"pending": {"choices": ["Option one"]}}},
        )

        assert result["_resynced_before_act"] is True
        assert "_recovered_from_action_nonce" not in result
        assert ctx.client._active_action_nonces == ["same-opening"]
        assert not any(
            call[0] == "_retire_auto_action_nonce"
            for call in ctx.client.calls
        )

    def test_numeric_target_does_not_retry_when_resync_times_out(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "event_counter": 7,
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "opening",
                "choices": ["First", "Second"],
            },
            "game_state": {
                "interactions": [
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 1,
                        "display_label": "First",
                        "disabled": False,
                    },
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 2,
                        "display_label": "Second",
                        "disabled": False,
                    },
                ],
            },
        }

        def act(target):
            ctx.client.calls.append(("act", target))
            return {
                "ok": False,
                "error": "No active choice request for choice resolution",
            }

        ctx.client.act = act

        result = handle_act(ctx, {"target": "2", "wait": False})

        assert result["ok"] is False
        assert result["_resync_failed"] == "Timed out waiting for resync result"
        assert ctx.client.action_calls.count(("act", 2)) == 1
        assert ("_wait_command_result", {
            "command": "resync",
            "timeout": 3.0,
            "after_seq": 7,
            "match": True,
        }) in ctx.client.calls

    def test_numeric_target_does_not_retry_on_stale_resync_result(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "event_counter": 9,
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "opening",
                "choices": ["First", "Second"],
            },
            "game_state": {
                "interactions": [
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 1,
                        "display_label": "First",
                        "disabled": False,
                    },
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 2,
                        "display_label": "Second",
                        "disabled": False,
                    },
                ],
            },
        }
        ctx.client._command_results["resync"] = {
            "type": "command_result",
            "command": "resync",
            "success": True,
            "nonce": "old-resync",
        }

        def act(target):
            ctx.client.calls.append(("act", target))
            return {
                "ok": False,
                "error": "No active choice request for choice resolution",
            }

        ctx.client.act = act

        result = handle_act(ctx, {"target": "2", "wait": False})

        assert result["ok"] is False
        assert result["_resync_failed"] == "Timed out waiting for resync result"
        assert ctx.client.action_calls.count(("act", 2)) == 1


    def test_numeric_target_uses_visible_display_index_not_info_index(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "status": "idle",
            "game_state": {
                "screen_buttons": [
                    {
                        "label": "A contextual hint.",
                        "screen": "nvl",
                        "actions": ["NullAction"],
                        "_category": "info",
                    },
                    {
                        "label": "Ask about herbs.",
                        "screen": "nvl",
                        "actions": ["SetField", "Jump"],
                        "_category": "topics",
                    },
                ],
            },
        }

        handle_act(ctx, {"target": "1", "wait": False})

        assert ("act", "Ask about herbs.") in ctx.client.action_calls
        assert ("act", "A contextual hint.") not in ctx.client.action_calls

    def test_numeric_target_uses_topic_index_after_story_choices(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._pending = {
            "type": "choice_request",
            "id": "hybrid",
            "choices": ["Go north", "Go south"],
            "full_items": [
                {"label": "Go north", "is_disabled": False},
                {"label": "Go south", "is_disabled": False},
            ],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": ctx.client._pending,
            "game_state": {
                "interactions": [
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 1,
                        "display_label": "Go north",
                    },
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 2,
                        "display_label": "Go south",
                    },
                    {
                        "source": "button",
                        "type": "topic",
                        "category": "topics",
                        "index": 3,
                        "display_label": "Ask about herbs.",
                        "action_names": ["SetField", "Jump"],
                    },
                ],
            },
        }

        handle_act(ctx, {"target": "3", "wait": False})

        assert ("act", "Ask about herbs.") in ctx.client.action_calls
        assert ("act", 3) not in ctx.client.action_calls

    def test_failed_state_read_does_not_fall_back_to_unbound_act(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._pending = None
        result = handle_act(ctx, {"target": "Travel"})
        assert result["reason"] == "act_state_unavailable"
        assert ("act", "Travel") not in ctx.client.action_calls

    def test_no_match_refuses_without_dispatch(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._pending = {
            "type": "choice_request",
            "choices": ["Go north", "Go south"],
        }
        result = handle_act(ctx, {"target": "Travel"})
        assert result['reason'] == 'target_not_visible'
        assert not any(name == 'act' for name, _ in ctx.client.action_calls)

    def test_string_target_blocks_nullaction_interaction(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "game_state": {
                "interactions": [
                    {
                        "index": 3,
                        "display_label": "Buy Marshbules: ? (too expensive)",
                        "type": "shop",
                        "action_names": ["NullAction"],
                        "disabled": False,
                    },
                ],
            },
        }

        result = handle_act(ctx, {"target": "Buy Marshbules: ?", "wait": False})

        assert "disabled" in result["error"]
        assert ("act", "Buy Marshbules: ?") not in ctx.client.action_calls

    def test_numeric_target_blocks_nullaction_interaction(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = {
            "game_state": {
                "interactions": [
                    {
                        "index": 3,
                        "display_label": "Buy Marshbules: ? (too expensive)",
                        "type": "shop",
                        "action_names": ["NullAction"],
                        "disabled": False,
                    },
                ],
            },
        }

        result = handle_act(ctx, {"target": "3", "wait": False})

        assert "disabled" in result["error"]
        assert ("act", 3) not in ctx.client.action_calls

    def test_missing_target(self, ctx):
        from vnflight.handlers import handle_act
        result = handle_act(ctx, {})
        assert "error" in result

    @pytest.mark.parametrize("target", [True, False])
    def test_boolean_target_refuses_before_reading_or_draining(self, ctx, monkeypatch, target):
        import vnflight.handlers as handlers
        def unexpected(*args, **kwargs):
            pytest.fail("invalid target must not drain an action or read the surface")
        monkeypatch.setattr(_act_handlers, "_drain_previous_action_before_act", unexpected)
        monkeypatch.setattr(_act_handlers, "_read_pre_act_surface", unexpected)
        result = handlers.handle_act(ctx, {"target": target})
        assert result["reason"] == "invalid_target"
        assert result["execution_applied"] is False
        assert "boolean" in result["error"]
        assert not ctx.client.action_calls

    def test_after_act_hook_invoked(self, ctx):
        ctx.client._state = _menu_state('Travel')
        from vnflight.handlers import handle_act
        # after_act receives source, target, result and may modify result.
        seen = {}
        def hook(source, target, result):
            seen["source"] = source
            seen["target"] = target
            return {**result, "hook_ran": True}
        ctx.hooks.after_act = hook
        result = handle_act(ctx, {"target": "Travel"})
        assert seen.get("target") == "Travel"
        assert result.get("hook_ran") is True

    def test_after_act_hook(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = _menu_state("Continue")
        ctx.hooks.after_act = lambda action_type, target, result: {**result, "hooked": True}
        result = handle_act(ctx, {"target": "1"})
        assert result.get("hooked") is True

    def test_before_action_hook_runs_before_act(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = _menu_state("Continue")
        calls = []

        def before_action(tool_name, payload):
            calls.append((tool_name, payload))
            calls.append(("client_calls_before", list(ctx.client.action_calls)))

        ctx.hooks.before_action = before_action

        handle_act(ctx, {"target": "1", "wait": False})

        assert calls[0][0] == "act"
        assert calls[0][1]["target"] == 1
        assert not any(call[0] == "act" for call in calls[1][1])
        assert ctx.client.action_calls[-1] == ("act", 1)

    def test_string_target_passes_through_to_act(self, ctx):
        ctx.client._state = _menu_state('"Hello," she said')
        # A visible literal label preserves its quoting through dispatch.
        from vnflight.handlers import handle_act
        result = handle_act(ctx, {"target": '"Hello," she said'})
        assert ("act", '"Hello," she said') in ctx.client.action_calls

    def test_act_wait_promotes_pending_from_wait_result(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = _menu_state("Onward")
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "A scene finishes."}],
            pending={
                "type": "choice_request",
                "id": "next-1",
                "choices": ["Open the door", "Wait"],
            },
        )

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert "A scene finishes." in result["text"]
        assert "CHOICE REQUIRED" in result["pending"]
        assert "Open the door" in result["pending"]
        assert result["wait"]["pending"] == result["pending"]

    def test_choice_act_marks_pre_state_pending_as_acted(self, ctx):
        from vnflight.handlers import handle_act

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "pre-choice",
                "choices": ["Continue"],
            },
        }
        ctx.client.last_request_id = None
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "A scene finishes."}],
            pending=None,
        )

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result["ok"] is True
        assert ctx.client._acted_request_id == "pre-choice"

    def test_choice_wait_drains_same_stale_pending_after_story(self, ctx):
        from vnflight.handlers import handle_act
        stale_pending = {
            "type": "choice_request",
            "id": "analysis-hub",
            "choices": ["Analyze signal", "Check logs"],
        }
        next_pending = {
            "type": "choice_request",
            "id": "marcus",
            "choices": ["Show him everything", "Hide the message"],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "The waveform unfolds."}],
                pending=stale_pending,
            ),
            MockWaitResult(
                events=[{"type": "narration", "text": "Marcus enters the lab."}],
                pending=next_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            if len(wait_results) == 2:
                ctx.client._state = {"status": "running"}
            else:
                ctx.client._state = {
                    "status": "waiting_for_input",
                    "pending_request": next_pending,
                }
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 5})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) >= 2
        assert "The waveform unfolds" in result["text"]
        assert "Marcus enters the lab" in result["text"]
        assert "Show him everything" in result["pending"]
        assert "Analyze signal" not in result["pending"]

    def test_choice_wait_drains_story_gap_until_followup_prompt(self, ctx):
        from vnflight.handlers import handle_act

        pre_pending = {
            "type": "choice_request",
            "id": "diplomats",
            "choices": ["Accept his terms", "Offer power", "Refuse outright"],
        }
        followup_pending = {
            "type": "choice_request",
            "id": "duel-choice",
            "choices": ["Accept his terms", "Refuse outright"],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": pre_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "He points at your father."}],
                pending=None,
            ),
            MockWaitResult(
                events=[
                    {
                        "type": "dialogue",
                        "who": "Togami",
                        "text": "And that is why we must duel.",
                    }
                ],
                pending=followup_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            if len(wait_results) == 2:
                ctx.client._state = {"status": "running"}
            else:
                ctx.client._state = {
                    "status": "waiting_for_input",
                    "pending_request": followup_pending,
                }
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(
            ctx, {"target": "Offer power", "wait": True, "timeout": 90}
        )

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 2
        assert "He points at your father" in result["text"]
        assert "And that is why we must duel" in result["text"]
        assert "Accept his terms" in result["pending"]
        assert "Refuse outright" in result["pending"]
        assert "Offer power" not in result["pending"]

    def test_button_routed_choice_wait_drains_story_gap_until_prompt(self, ctx):
        from vnflight.handlers import handle_act

        pre_pending = {
            "type": "choice_request",
            "id": "diplomats",
            "choices": ["Accept his terms", "Offer power", "Refuse outright"],
        }
        followup_pending = {
            "type": "choice_request",
            "id": "duel-choice",
            "choices": ["Accept his terms", "Refuse outright"],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": pre_pending,
        }
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "choice",
        }
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "He points at your father."}],
                pending=None,
            ),
            MockWaitResult(
                events=[
                    {
                        "type": "dialogue",
                        "who": "Togami",
                        "text": "And that is why we must duel.",
                    }
                ],
                pending=followup_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            if len(wait_results) == 2:
                ctx.client._state = {"status": "running"}
            else:
                ctx.client._state = {
                    "status": "waiting_for_input",
                    "pending_request": followup_pending,
                }
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(
            ctx, {"target": "Offer power", "wait": True, "timeout": 90}
        )

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 2
        assert "And that is why we must duel" in result["text"]
        assert "Accept his terms" in result["pending"]
        assert "Refuse outright" in result["pending"]
        assert "Offer power" not in result["pending"]

    def test_story_gap_ignores_non_actionable_screen_actions(self, ctx):
        from vnflight.handlers import handle_act

        pre_pending = {
            "type": "choice_request",
            "id": "diplomats",
            "choices": ["Accept his terms", "Offer power", "Refuse outright"],
        }
        followup_pending = {
            "type": "choice_request",
            "id": "duel-choice",
            "choices": ["Accept his terms", "Refuse outright"],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": pre_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "He points at your father."}],
                pending=None,
            ),
            MockWaitResult(events=[], pending=None),
            MockWaitResult(
                events=[
                    {
                        "type": "dialogue",
                        "who": "Togami",
                        "text": "And that is why we must duel.",
                    }
                ],
                pending=followup_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            if len(wait_results) == 3:
                ctx.client._state = {"status": "running"}
            elif len(wait_results) == 2:
                ctx.client._state = {
                    "status": "running",
                    "game_state": {
                        "screen_buttons": [
                            {"label": "", "screen": "quick_menu"},
                            {"label": "", "screen": "menu"},
                        ]
                    },
                }
            else:
                ctx.client._state = {
                    "status": "waiting_for_input",
                    "pending_request": followup_pending,
                }
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(
            ctx, {"target": "Offer power", "wait": True, "timeout": 90}
        )

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 3
        assert "And that is why we must duel" in result["text"]
        assert "Accept his terms" in result["pending"]
        assert "Refuse outright" in result["pending"]
        assert "Offer power" not in result["pending"]

    def test_choice_wait_keeps_story_but_suppresses_consumed_same_id_menu(self, ctx):
        from vnflight.handlers import handle_act
        hub_pending = {
            "type": "choice_request",
            "id": "analysis-hub",
            "choices": ["Analyze signal", "Check logs"],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": hub_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        # A real live menu refuses the explicit advance probe.
        ctx.client._command_results["advance"] = {
            "ok": False,
            "success": False,
            "reason": "choice_active",
            "error": "A choice request is active; use act().",
        }
        wait_results = [
            MockWaitResult(
                events=[{"type": "narration", "text": "The waveform unfolds."}],
                pending=hub_pending,
            ),
            MockWaitResult(
                events=[],
                pending=hub_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            ctx.client._state = {
                "status": "waiting_for_input",
                "pending_request": hub_pending,
            }
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 5})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) >= 2
        assert "The waveform unfolds" in result["text"]
        assert "pending" not in result
        assert result["_stale_pending_suppressed"] is True

    def test_choice_story_under_stale_menu_advances_before_returning(
        self, ctx, monkeypatch, simulated_host_time
    ):
        """Do not hand a caller the dead menu covering a post-choice say."""
        from vnflight.handlers import handle_act
        monkeypatch.setitem(globals(), "time", simulated_host_time)

        stale_pending = {
            "type": "choice_request",
            "id": "marcus-room-visit",
            "choices": [
                "ARIA started searching your partition.",
                "How are you holding up?",
                "Leave him to it.",
            ],
        }
        room_pending = {
            "type": "choice_request",
            "id": "lab-room",
            "choices": ["Go to the audit console.", "Leave the lab."],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        wait_results = [
            MockWaitResult(
                events=[{
                    "type": "narration",
                    "text": "Telling him has a price.",
                }],
                pending=stale_pending,
            ),
            MockWaitResult(events=[], pending=stale_pending),
            MockWaitResult(
                events=[{
                    "type": "dialogue",
                    "character": "Dr. Voss",
                    "text": "ARIA started an unsanctioned scan.",
                }],
                pending=room_pending,
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            result = wait_results.pop(0)
            # The real client clears this transient marker after repeated
            # same-request /pending polls. Recovery must still use the stable
            # request id captured before the act.
            ctx.client._acted_request_id = None
            ctx.client._state = {
                "status": "waiting_for_input",
                "pending_request": result.pending,
            }
            return result

        ctx.client.wait = delayed_wait

        started = time.monotonic()
        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 5})

        advances = [payload[1] for kind, payload in ctx.client.calls if kind == "command" and payload[0] == "advance"]
        assert advances and all(started <= args["_deadline"] <= started + 5.1 for args in advances)
        assert "Telling him has a price" in result["text"]
        assert "ARIA started an unsanctioned scan" in result["text"]
        assert "Go to the audit console" in result["pending"]
        assert "How are you holding up" not in result["pending"]

    def test_unsettled_post_choice_menu_is_suppressed_after_advance_cap(
        self, ctx, monkeypatch,
    ):
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
        from vnflight.handlers import handle_act

        stale_pending = {
            "type": "choice_request",
            "id": "old-menu",
            "choices": ["Tell him."],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        waits = [
            MockWaitResult(
                events=[{"type": "narration", "text": "She begins."}],
                pending=stale_pending,
            ),
            MockWaitResult(events=[], pending=stale_pending),
        ] + [
            MockWaitResult(
                events=[{
                    "type": "dialogue",
                    "character": "Dr. Voss",
                    "text": "Still speaking {}.".format(index),
                }],
                pending=stale_pending,
            )
            for index in range(6)
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            return waits.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 5})

        assert "pending" not in result
        assert result["_stale_pending_suppressed"] is True
        assert "Call wait()" in result["warning"]
        assert "She begins" in result["text"]
        assert "Still speaking 5" in result["text"]
        assert ctx.client.last_request_id == (
            "__resolved_choice_waiting_for_successor__"
        )

    def test_background_terminal_output_cannot_resurrect_consumed_menu(
        self, ctx,
    ):
        """A passive update may accompany the cached shell, but not revive it."""
        from vnflight.handlers import handle_act

        stale_pending = {
            "type": "choice_request",
            "id": "terminal-question",
            "choices": ["Ask how the signal works."],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        ctx.client._command_results["advance"] = {
            "ok": False, "error": "nothing to advance",
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{
                "type": "screen_content",
                "overlay_texts": ["ECHO-7> The carrier is phase-shifted."],
                "overlay_screens": ["echo_terminal_live"],
                "passive_overlay_snapshot": True,
                "passive_overlay_delta": [
                    "ECHO-7> The carrier is phase-shifted."
                ],
                "_source_id": "shim-a",
                "_source_seq": 41,
                "_seq": 90,
            }],
            pending=stale_pending,
        )

        result = handle_act(ctx, {
            "target": "1", "wait": True, "timeout": 0.2,
        })

        assert "phase-shifted" in result.get("screen_text", "")
        assert "pending" not in result
        assert result["_stale_pending_suppressed"] is True
        assert ctx.client.last_request_id == (
            "__resolved_choice_waiting_for_successor__"
        )
