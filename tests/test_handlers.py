"""Tests for vnflight/handlers.py — shared tool handler implementations."""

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


_MODAL_HUB_CHOICES = ["Check the generator", "Call Marcus", "Head outside"]

_MODAL_PANEL_ROWS = [
    "EVIDENCE LOG",
    "1. Cracked antenna mount",
    "2. Marcus's last transmission",
]


def _modal_hub_pending():
    return {
        "type": "choice_request",
        "id": "hub-7",
        "choices": list(_MODAL_HUB_CHOICES),
    }

def _modal_panel_game_state():
    return {
        "screen_buttons": [
            {"label": "CLOSE", "screen": "evidence_screen",
             "actions": ["Hide"], "index": 1},
        ],
        "modal_overlay_screens": ["evidence_screen"],
    }

def _modal_panel_screen():
    return {
        "type": "screen_content",
        "overlay_active": True,
        "modal_screens": ["evidence_screen"],
        "modal_overlay_screens": ["evidence_screen"],
        "overlay_screens": ["echo_terminal_live", "evidence_screen"],
        "overlay_texts_by_screen": {
            "echo_terminal_live": ["> QUERY ARIA"],
            "evidence_screen": list(_MODAL_PANEL_ROWS),
        },
        "screen_names": {"evidence_screen": "LOG"},
        "texts": [
            "Select station section",
            "STATION STATUS",
            "> QUERY ARIA",
        ] + _MODAL_PANEL_ROWS,
        "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
    }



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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
        import vnflight.handlers as handlers_module
        from vnflight.handlers import HandlerContext, handle_act

        monkeypatch.setattr(
            handlers_module, "_ADMISSION_WAIT_CAP_SECONDS", 0.3)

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

    def test_the_admission_wait_never_outlives_the_callers_deadline(self):
        """result_timeout is the whole budget; this only ever spends the rest."""
        import time as _time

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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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
        monkeypatch.setattr(handlers, "_act_result_timeout", lambda _params: 0.5)
        monkeypatch.setattr(
            handlers, "_settle_after_successful_act", settle_at_deadline)
        ctx = HandlerContext(client=BoundaryClient())

        with monkeypatch.context() as act_clock:
            act_clock.setattr(handlers, "time", clock)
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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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
        monkeypatch.setattr(handlers, "time", SimpleNamespace(
            time=lambda: now[0], monotonic=lambda: now[0], sleep=advance))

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

    def test_presentation_reserves_only_effective_acceptance_window(self, ctx):
        """A short result budget must not discard unused transport headroom."""
        import time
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
        assert 0 < accept_timeout <= 0.2
        assert 0 <= settle_timeout < 0.16
        assert result["transaction_state"] == "settled"

    def test_admission_probe_receives_only_the_remaining_budget(self):
        import time as _time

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

        assert 0 < client.timeout <= 0.5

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
            handlers,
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
            handlers,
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
        monkeypatch.setattr(handlers, "_drain_previous_action_before_act", unexpected)
        monkeypatch.setattr(handlers, "_read_pre_act_surface", unexpected)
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
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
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

    def test_choice_wait_uses_caller_timeout_for_stale_same_pending_settle(
        self, ctx, monkeypatch
    ):
        from vnflight import handlers

        stale_pending = {
            "type": "choice_request",
            "id": "opening",
            "choices": ["Go to the depot"],
        }
        fresh_rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Take the chalk",
            "_data": {
                "pending": {
                    "type": "choice",
                    "id": "cabin",
                    "choices": [{"label": "Take the chalk", "index": 1}],
                },
                "_pending_raw": {"id": "cabin"},
            },
        }
        timeouts = []

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        ctx.client._wait_result = MockWaitResult(events=[], pending=stale_pending)

        def fake_wait_for_rendered_state_change(*args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return fresh_rendered

        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            fake_wait_for_rendered_state_change,
        )

        result = handlers.handle_act(
            ctx,
            {"target": "1", "wait": True, "timeout": 120},
        )

        assert timeouts == [30.0]
        assert "Take the chalk" in result["pending"]
        assert "Go to the depot" not in result["pending"]

    def test_choice_wait_keeps_small_timeout_for_stale_same_pending_settle(
        self, ctx, monkeypatch
    ):
        from vnflight import handlers

        stale_pending = {
            "type": "choice_request",
            "id": "opening",
            "choices": ["Go to the depot"],
        }
        fresh_rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Take the chalk",
            "_data": {
                "pending": {
                    "type": "choice",
                    "id": "cabin",
                    "choices": [{"label": "Take the chalk", "index": 1}],
                },
                "_pending_raw": {"id": "cabin"},
            },
        }
        timeouts = []

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        ctx.client._wait_result = MockWaitResult(events=[], pending=stale_pending)

        def fake_wait_for_rendered_state_change(*args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return fresh_rendered

        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            fake_wait_for_rendered_state_change,
        )

        handlers.handle_act(ctx, {"target": "1", "wait": True, "timeout": 1})

        assert len(timeouts) == 1
        assert 0.0 <= timeouts[0] <= 1.0

    def test_choice_wait_uses_caller_timeout_for_stale_same_pending_followup(
        self, ctx
    ):
        from vnflight.handlers import handle_act

        stale_pending = {
            "type": "choice_request",
            "id": "opening",
            "choices": ["Go to the depot"],
        }
        fresh_pending = {
            "type": "choice_request",
            "id": "cabin",
            "choices": ["Take the chalk", "Enter the workshop"],
        }
        wait_results = [
            MockWaitResult(events=[], pending=stale_pending),
            MockWaitResult(
                events=[{"type": "narration", "text": "The depot is bare."}],
                pending=fresh_pending,
            ),
        ]

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 120})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert wait_calls[1][1]["timeout"] == 30.0
        assert "The depot is bare" in result["text"]
        assert "Take the chalk" in result["pending"]
        assert "Go to the depot" not in result["pending"]

    def test_deferred_act_marks_consumed_menu_not_rendered_successor(self, ctx):
        """A successor returned by act(wait=True) is immediately actionable.

        Echoes live receipt, 2026-08-22: menu A resolved and the act result
        rendered menu B. Deferred-resolution bookkeeping then marked B as the
        acted request, so the next numeric act rejected the unchanged menu as
        stale. Only A was consumed.
        """
        from vnflight.handlers import handle_act

        old_pending = {
            "type": "choice_request",
            "id": "menu-a",
            "choices": ["Tell him."],
        }
        fresh_pending = {
            "type": "choice_request",
            "id": "menu-b",
            "choices": ["Tell him everything.", "Keep one detail back."],
        }
        ctx.client.last_request_id = "menu-a"
        ctx.client.last_choices = ["Tell him."]
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": old_pending,
        }
        ctx.client._act_result = {"ok": True}

        def successor_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            ctx.client.last_request_id = "menu-b"
            ctx.client.last_choices = list(fresh_pending["choices"])
            ctx.client._state = {
                "status": "waiting_for_input",
                "pending_request": fresh_pending,
            }
            return MockWaitResult(
                events=[{"type": "narration", "text": "What next?"}],
                pending=fresh_pending,
            )

        ctx.client.wait = successor_wait

        first = handle_act(ctx, {"target": "1", "wait": True})

        assert "Tell him everything" in first["pending"]
        assert ctx.client.last_request_id == "menu-b"
        assert ctx.client._acted_request_id == "menu-a"

        second = handle_act(ctx, {"target": "1", "wait": False})
        assert "state changed since you last looked" not in second.get(
            "error", ""
        )
        assert second.get("success", second.get("ok")) is True

    def test_act_binds_successor_menu_even_when_wait_does_not_update_client(
        self, ctx
    ):
        """The returned menu, not a stale client marker, owns the next number."""
        from vnflight.handlers import handle_act

        old_pending = {
            "type": "choice_request",
            "id": "menu-a",
            "choices": ["Tell him."],
        }
        fresh_pending = {
            "type": "choice_request",
            "id": "menu-b",
            "choices": ["Tell him everything.", "Keep one detail back."],
        }
        ctx.client.last_request_id = "menu-a"
        ctx.client.last_choices = list(old_pending["choices"])
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": old_pending,
        }
        ctx.client._act_result = {"ok": True}

        def successor_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            ctx.client._state = {
                "status": "waiting_for_input",
                "pending_request": fresh_pending,
            }
            return MockWaitResult(
                events=[{"type": "narration", "text": "What next?"}],
                pending=fresh_pending,
            )

        ctx.client.wait = successor_wait

        first = handle_act(ctx, {"target": "1", "wait": True})

        assert "Tell him everything" in first["pending"]
        assert ctx.client.last_request_id == "menu-b"
        assert ctx.client.last_choices == fresh_pending["choices"]

        second = handle_act(ctx, {"target": "1", "wait": False})
        assert "state changed since you last looked" not in second.get(
            "error", ""
        )
        assert second.get("success", second.get("ok")) is True

    def test_returned_successor_binding_follows_nested_wait_metadata(
        self, ctx
    ):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending, handle_act

        ctx.client.last_request_id = "menu-a"
        returned_state = {
            "pending_request": {
                "type": "choice_request",
                "id": "menu-b",
                "choices": ["Continue"],
            },
            "game_state": {
                "interactions": [{
                    "source": "choice",
                    "type": "choice",
                    "display_label": "Continue",
                    "action_strs": ["Return('continue')"],
                }],
            },
        }
        rendered = {
            "pending": "--- CHOICE REQUIRED ---\n1: Continue",
            "wait": {
                "_data": {
                    "_pending_raw": returned_state["pending_request"],
                    "_actionable_snapshot": actionable_state_snapshot(
                        returned_state
                    ),
                },
            },
        }

        _bind_returned_pending(ctx, rendered)

        assert ctx.client.last_request_id == "menu-b"
        assert ctx.client.last_choices == ["Continue"]
        assert ctx.client.last_actionable_snapshot == actionable_state_snapshot(
            returned_state
        )

        # Under load Ren'Py can immediately register the same menu again with
        # a new request id. The numeric reply still targets the exact menu the
        # previous act returned, so it must pass the actionable-equivalence
        # gate rather than compare against the consumed predecessor menu.
        ctx.client._state = {
            **returned_state,
            "pending_request": {
                **returned_state["pending_request"],
                "id": "menu-b-reregistered",
            },
        }
        ctx.client._act_result = {"ok": True, "chosen": 1}

        result = handle_act(ctx, {"target": "1", "wait": False})

        assert result.get("ok") is True
        assert not result.get("_stale_numeric_act")

    def test_nested_same_request_keeps_outer_actionable_snapshot(self, ctx):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        state = {
            "pending_request": {"id": "menu-a", "choices": ["Continue"]},
            "game_state": {"interactions": [{
                "type": "choice", "display_label": "Continue",
                "action_strs": ["Return('continue')"],
            }]},
        }
        snapshot = actionable_state_snapshot(state)
        repeated = state["pending_request"]

        _bind_returned_pending(ctx, {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue",
            "_pending_raw": repeated,
            "_actionable_snapshot": snapshot,
            "wait": {"_pending_raw": repeated},
        })

        assert ctx.client.last_request_id == "menu-a"
        assert ctx.client.last_actionable_snapshot == snapshot

    def test_successful_choice_never_returns_its_consumed_menu_actionable(
        self, ctx, monkeypatch
    ):
        """Recorded receipt: delayed dialogue arrived after a stale menu echo."""
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        consumed = {
            "type": "choice_request",
            "id": "marcus-menu",
            "choices": [
                "ARIA started searching your partition.",
                "Leave him to it.",
            ],
        }
        state = {
            "pending_request": consumed,
            "game_state": {"interactions": [
                {
                    "type": "choice",
                    "display_label": label,
                    "action_strs": [f"Return({index!r})"],
                }
                for index, label in enumerate(consumed["choices"], 1)
            ]},
        }
        rendered = {
            "text": "Telling him has a price.",
            "pending": (
                "--- CHOICE REQUIRED ---\n"
                "1: ARIA started searching your partition.\n"
                "2: Leave him to it."
            ),
            "_pending_raw": consumed,
            "_actionable_snapshot": actionable_state_snapshot(state),
        }

        _bind_returned_pending(
            ctx, rendered, acted_request_id="marcus-menu")

        assert rendered["text"] == "Telling him has a price."
        assert "pending" not in rendered
        assert "_pending_raw" not in rendered
        assert rendered["_stale_pending_suppressed"] is True
        assert "Call wait()" in rendered["warning"]
        assert ctx.client.last_choices is None

    def test_nested_different_request_without_snapshot_clears_provenance(self, ctx):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        outer_state = {
            "pending_request": {"id": "menu-a", "choices": ["Continue"]},
            "game_state": {"interactions": [{
                "type": "choice", "display_label": "Continue",
                "action_strs": ["Return('first')"],
            }]},
        }

        _bind_returned_pending(ctx, {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue",
            "_pending_raw": outer_state["pending_request"],
            "_actionable_snapshot": actionable_state_snapshot(outer_state),
            "wait": {
                "_pending_raw": {
                    "id": "menu-b", "choices": ["Continue"],
                },
            },
        })

        assert ctx.client.last_request_id == "menu-b"
        assert ctx.client.last_actionable_snapshot is None

    def test_returned_successor_binding_ignores_stale_outer_pending(
        self, ctx
    ):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        old_state = {
            "pending_request": {
                "id": "old-menu",
                "choices": ["Tell him.", "Say nothing."],
            },
            "game_state": {},
        }
        successor_state = {
            "pending_request": {
                "id": "successor-menu",
                "choices": [
                    "With a message addressed to me. By name.",
                    "Yes, exactly. Who would send us an encoded message?",
                ],
            },
            "game_state": {},
        }
        rendered = {
            "_data": {
                "pending": old_state["pending_request"],
                "_pending_raw": old_state["pending_request"],
                "_actionable_snapshot": actionable_state_snapshot(old_state),
            },
            "wait": {
                "_data": {
                    "pending": successor_state["pending_request"],
                    "_pending_raw": successor_state["pending_request"],
                    "_actionable_snapshot": actionable_state_snapshot(
                        successor_state),
                },
            },
        }

        _bind_returned_pending(ctx, rendered)

        assert ctx.client.last_request_id == "successor-menu"
        assert ctx.client.last_choices == successor_state["pending_request"][
            "choices"
        ]
        assert ctx.client.last_actionable_snapshot == actionable_state_snapshot(
            successor_state
        )

    def test_returned_successor_binding_reads_formatted_wait_metadata(
        self, ctx
    ):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        successor_state = {
            "pending_request": {
                "id": "successor-menu",
                "choices": ["Continue", "Wait"],
            },
            "game_state": {},
        }
        snapshot = actionable_state_snapshot(successor_state)
        rendered = {
            "pending": "--- CHOICE REQUIRED ---\n1: Continue\n2: Wait",
            "_pending_raw": successor_state["pending_request"],
            "_actionable_snapshot": snapshot,
        }

        _bind_returned_pending(ctx, rendered)

        assert ctx.client.last_request_id == "successor-menu"
        assert ctx.client.last_choices == ["Continue", "Wait"]
        assert ctx.client.last_actionable_snapshot == snapshot

    def test_wait_promotion_keeps_successor_numeric_binding_metadata(
        self, ctx
    ):
        from vnflight.handlers import (
            _bind_returned_pending, _merge_newer_render)

        successor = {
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
        }
        snapshot = {"request_id": "successor-menu", "choices": [
            "Continue", "Wait",
        ]}
        result = {
            "text": "Earlier story.",
            "_pending_raw": {
                "id": "consumed-menu", "choices": ["Tell him."],
            },
        }
        wait_result = {
            "text": "Successor story.",
            "pending": "--- CHOICE REQUIRED ---\n1: Continue\n2: Wait",
            "_pending_raw": successor,
            "_presentation": {"snapshot": snapshot, "decision": {"request_id": "successor-menu"}},
        }

        _merge_newer_render(result, wait_result, keep_story=True)
        _bind_returned_pending(ctx, result)

        assert result["_pending_raw"] == successor
        assert presentation_snapshot(result) == snapshot
        assert result["_presentation"]["decision"] == {"request_id": "successor-menu"}
        assert ctx.client.last_request_id == "successor-menu"
        assert ctx.client.last_choices == ["Continue", "Wait"]
        assert ctx.client.last_actionable_snapshot == snapshot

    def test_visible_successor_beats_older_nested_wait_at_expired_deadline(
        self, ctx
    ):
        """Recorded receipt: promoted roots can be newer than nested waits."""
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        consumed_state = {
            "pending_request": {
                "id": "consumed-menu",
                "choices": ["Tell him.", "Say nothing."],
            },
            "game_state": {},
        }
        successor_state = {
            "pending_request": {
                "id": "successor-menu",
                "choices": ["Continue", "Wait"],
            },
            "game_state": {},
        }
        rendered = {
            "pending": "--- CHOICE REQUIRED ---\n1: Continue\n2: Wait",
            "_pending_raw": successor_state["pending_request"],
            "_actionable_snapshot": actionable_state_snapshot(
                successor_state),
            "wait": {
                "_pending_raw": consumed_state["pending_request"],
                "_actionable_snapshot": actionable_state_snapshot(
                    consumed_state),
            },
        }

        # No repair read is available after the act-level budget expires. The
        # returned response must therefore be self-consistent on its own.
        _bind_returned_pending(ctx, rendered, deadline=0.0)

        assert ctx.client.last_request_id == "successor-menu"
        assert ctx.client.last_choices == ["Continue", "Wait"]
        assert ctx.client.last_actionable_snapshot == (
            actionable_state_snapshot(successor_state)
        )

    def test_returned_visible_successor_repairs_stale_private_metadata(
        self, ctx
    ):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        successor_state = {
            # Match the public BridgeClient.state() envelope used in live
            # play rather than the bridge's internal pending_request name.
            "pending": {
                "id": "successor-menu",
                "choices": ["Continue", "Wait"],
            },
            "game_state": {},
        }
        ctx.client._state = successor_state
        ctx.client._pending = successor_state["pending"]
        rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue\n  2: Wait",
            "_pending_raw": {
                "id": "consumed-menu",
                "choices": ["Tell him.", "Say nothing."],
            },
            "_actionable_snapshot": {
                "request_id": "consumed-menu",
            },
        }

        _bind_returned_pending(ctx, rendered)

        expected_snapshot = actionable_state_snapshot({
            "pending_request": successor_state["pending"],
            "game_state": {},
        })
        assert ctx.client.last_request_id == "successor-menu"
        assert ctx.client.last_choices == ["Continue", "Wait"]
        assert ctx.client.last_actionable_snapshot == expected_snapshot
        assert rendered["_pending_raw"] == successor_state["pending"]
        assert presentation_snapshot(rendered) == expected_snapshot

    def test_handle_act_binds_successor_before_admission_wait(
        self, ctx, monkeypatch
    ):
        """Admission polling must not consume the response-repair budget."""
        import vnflight.handlers as handlers
        from vnflight.client import actionable_state_snapshot

        consumed = {
            "id": "consumed-menu",
            "choices": ["Tell him.", "Say nothing."],
        }
        successor = {
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
        }
        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": consumed,
        }
        ctx.client._act_result = {
            "ok": True,
            "success": True,
            "resolved_as": "choice",
        }
        consumed_snapshot = actionable_state_snapshot({
            "pending_request": consumed,
            "game_state": {},
        })

        def fake_settle(_ctx, result, _params, _settle_context):
            ctx.client._state = {
                "status": "waiting_for_input",
                "pending_request": successor,
            }
            result.update({
                "pending": (
                    "--- CHOICE REQUIRED ---\n"
                    "  1: Continue\n"
                    "  2: Wait"
                ),
                "_pending_raw": consumed,
                "_actionable_snapshot": consumed_snapshot,
            })

        admission_observed = []

        def fake_admission(_ctx, _result, *, deadline):
            admission_observed.append((
                ctx.client.last_request_id,
                list(ctx.client.last_choices),
                deadline,
            ))

        monkeypatch.setattr(
            handlers, "_settle_after_successful_act", fake_settle)
        monkeypatch.setattr(
            handlers, "_await_act_admission", fake_admission)

        result = handlers.handle_act(
            ctx, {"target": "Tell him.", "wait": True})

        assert admission_observed[0][0] == "successor-menu"
        assert admission_observed[0][1] == ["Continue", "Wait"]
        assert result["_pending_raw"] == successor

    def test_returned_visible_successor_without_snapshot_keeps_suppression_binding(
        self, ctx
    ):
        from vnflight.handlers import _bind_returned_pending

        successor = {
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
        }
        ctx.client._state = {"pending_request": successor}
        ctx.client._pending = successor
        rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue\n  2: Wait",
            "_pending_raw": {
                "id": "consumed-menu",
                "choices": ["Tell him.", "Say nothing."],
            },
            "_stale_pending_suppressed": True,
        }

        _bind_returned_pending(ctx, rendered)

        assert ctx.client.last_request_id == "consumed-menu"
        assert ctx.client.last_choices == ["Tell him.", "Say nothing."]

    def test_cached_labels_alone_do_not_repair_a_stale_id(
        self, ctx
    ):
        from vnflight.handlers import _bind_returned_pending

        successor = {
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
        }
        ctx.client._pending = successor
        rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue\n  2: Wait",
            # Polling can refresh the labels while the acted-request guard
            # deliberately retains the consumed request id.
            "_pending_raw": {
                "id": "consumed-menu",
                "choices": ["Continue", "Wait"],
            },
        }

        _bind_returned_pending(ctx, rendered)

        assert ctx.client.last_request_id == "consumed-menu"
        assert ctx.client.last_choices == ["Continue", "Wait"]

    def test_returned_visible_successor_without_private_metadata_fails_closed(
        self, ctx
    ):
        from vnflight.handlers import _bind_returned_pending

        successor = {
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
        }
        ctx.client.last_request_id = "consumed-menu"
        ctx.client.last_choices = ["Tell him.", "Say nothing."]
        ctx.client._pending = successor

        _bind_returned_pending(ctx, {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue\n  2: Wait",
        })

        assert ctx.client.last_request_id == "consumed-menu"
        assert ctx.client.last_choices == ["Tell him.", "Say nothing."]

    def test_same_label_live_menu_with_different_action_is_not_bound(self, ctx):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        shown_state = {
            "pending_request": {"id": "menu-a", "choices": ["Continue"]},
            "game_state": {"interactions": [{
                "type": "choice", "display_label": "Continue",
                "action_strs": ["Return('first')"],
            }]},
        }
        unseen_state = {
            "pending_request": {"id": "menu-b", "choices": ["Continue"]},
            "game_state": {"interactions": [{
                "type": "choice", "display_label": "Continue",
                "action_strs": ["Return('second')"],
            }]},
        }
        ctx.client._state = unseen_state

        _bind_returned_pending(ctx, {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue",
            "_pending_raw": shown_state["pending_request"],
            "_actionable_snapshot": actionable_state_snapshot(shown_state),
        })

        assert ctx.client.last_request_id == "menu-a"
        assert ctx.client.last_actionable_snapshot == actionable_state_snapshot(
            shown_state
        )

    def test_missing_returned_provenance_does_not_reuse_stale_cache(self, ctx):
        from vnflight.client import actionable_state_snapshot
        from vnflight.handlers import _bind_returned_pending

        unseen_state = {
            "pending_request": {"id": "menu-b", "choices": ["Continue"]},
            "game_state": {"interactions": [{
                "type": "choice", "display_label": "Continue",
                "action_strs": ["Return('unseen')"],
            }]},
        }
        ctx.client.last_actionable_snapshot = actionable_state_snapshot(
            unseen_state
        )
        ctx.client._state = unseen_state

        _bind_returned_pending(ctx, {
            "pending": "--- CHOICE REQUIRED ---\n  1: Continue",
            "_pending_raw": {"id": "menu-a", "choices": ["Continue"]},
        })

        assert ctx.client.last_request_id == "menu-a"
        assert ctx.client.last_actionable_snapshot is None

    def test_choice_wait_keeps_small_timeout_for_stale_same_pending_followup(
        self, ctx
    ):
        from vnflight.handlers import handle_act

        stale_pending = {
            "type": "choice_request",
            "id": "opening",
            "choices": ["Go to the depot"],
        }
        fresh_pending = {
            "type": "choice_request",
            "id": "cabin",
            "choices": ["Take the chalk"],
        }
        wait_results = [
            MockWaitResult(events=[], pending=stale_pending),
            MockWaitResult(
                events=[{"type": "narration", "text": "The depot is bare."}],
                pending=fresh_pending,
            ),
        ]

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            return wait_results.pop(0)

        ctx.client.wait = delayed_wait

        handle_act(ctx, {"target": "1", "wait": True, "timeout": 1})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert 0.0 <= wait_calls[1][1]["timeout"] <= 1.0

    def test_choice_wait_drains_repeated_no_story_same_pending(
        self, ctx, monkeypatch
    ):
        from vnflight import handlers

        stale_pending = {
            "type": "choice_request",
            "id": "opening",
            "choices": ["Go to the depot"],
        }
        fresh_pending = {
            "type": "choice_request",
            "id": "cabin",
            "choices": ["Take the chalk"],
        }
        stale_rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Go to the depot",
            "_data": {
                "pending": {
                    "type": "choice",
                    "id": "opening",
                    "choices": [{"label": "Go to the depot", "index": 1}],
                },
                "_pending_raw": stale_pending,
            },
        }
        fresh_rendered = {
            "text": "[Narrator] The depot appears.",
            "story": [{"type": "dialogue", "character": "Narrator", "text": "The depot appears."}],
            "pending": "--- CHOICE REQUIRED ---\n  1: Take the chalk",
            "_data": {
                "pending": {
                    "type": "choice",
                    "id": "cabin",
                    "choices": [{"label": "Take the chalk", "index": 1}],
                },
                "_pending_raw": fresh_pending,
            },
        }
        wait_results = [stale_rendered, stale_rendered, fresh_rendered]
        drain_calls = []

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}

        def fake_handle_wait(wait_ctx, params):
            ctx.client.calls.append(("wait", params))
            return wait_results.pop(0)

        def fake_drain(client, pending, **kwargs):
            drain_calls.append((pending, kwargs))
            return fresh_pending

        monkeypatch.setattr(handlers, "handle_wait", fake_handle_wait)
        monkeypatch.setattr(handlers, "drain_stale_pending_request", fake_drain)

        result = handlers.handle_act(
            ctx,
            {"target": "1", "wait": True, "timeout": 120},
        )

        assert drain_calls
        assert drain_calls[0][1]["timeout"] == 12.0
        assert "The depot appears" in result["text"]
        assert "Take the chalk" in result["pending"]
        assert "Go to the depot" not in result["pending"]

    def test_choice_wait_never_replays_settled_act_on_stale_same_pending(
        self, ctx, monkeypatch
    ):
        monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
        from vnflight import handlers

        stale_pending = {
            "type": "choice_request",
            "id": "opening",
            "choices": [{"id": "depot-row", "label": "Go to the depot"}],
            "interactions": [{"id": "depot-row", "display_label": "Go to the depot",
                              "source": "choice", "type": "choice", "index": 1}],
        }
        stale_rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Go to the depot",
            "_data": {
                "pending": {
                    "type": "choice",
                    "id": "opening",
                    "choices": [{"label": "Go to the depot", "index": 1}],
                },
                "_pending_raw": stale_pending,
            },
        }
        wait_results = [stale_rendered, stale_rendered]

        ctx.client._state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
        }
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}

        def fake_handle_wait(wait_ctx, params):
            ctx.client.calls.append(("wait", params))
            return wait_results.pop(0)

        def fake_drain(client, pending, **kwargs):
            return pending

        monkeypatch.setattr(handlers, "handle_wait", fake_handle_wait)
        monkeypatch.setattr(handlers, "drain_stale_pending_request", fake_drain)

        submissions = []
        original_submit = ctx.client.act_transaction
        def record_submission(target, **options):
            submissions.append((target, options))
            return original_submit(target, **options)
        monkeypatch.setattr(ctx.client, "act_transaction", record_submission)
        # This fake never renders a successor. Keep the no-replay path while
        # avoiding a real-time wait for a change the fixture cannot produce.
        monkeypatch.setattr(handlers, "_wait_for_rendered_state_change", lambda *a, **k: None)

        result = handlers.handle_act(
            ctx,
            {"target": "1", "wait": True, "timeout": 120},
        )

        acted = [target for name, target in ctx.client.action_calls if name == "act"]
        assert acted == [1]
        assert len(submissions) == 1
        selected = submissions[0][1]['expected_interaction']
        assert selected['id'] == 'depot-row' and selected['display_label'] == 'Go to the depot'
        assert submissions[0][1]['expected_decision']['request_id'] == 'opening'
        assert result.get("_stale_pending_suppressed") is True
        assert "pending" not in result
        assert "Call wait()" in result.get("warning", "")

    def test_choice_wait_ignores_repeated_pre_action_screen(self, ctx, monkeypatch):
        from vnflight import handlers

        pre_rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Old choice",
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "Old choice", "index": 1}],
                },
            },
        }
        stale_rendered = {
            "text": "",
            "buttons": "--- NAVIGATION ---\n  Old choice\nUse: act \"<label>\"",
            "_data": {
                "buttons": [{"label": "Old choice", "screen": "say"}],
            },
        }
        fresh_rendered = {
            "text": "[Narrator] The path opens.",
            "story": [{"type": "dialogue", "character": "Narrator", "text": "The path opens."}],
        }
        wait_results = [stale_rendered, fresh_rendered]
        calls = []

        def fake_handle_wait(wait_ctx, params):
            calls.append(params)
            return wait_results.pop(0)

        monkeypatch.setattr(handlers, "handle_wait", fake_handle_wait)
        result = {"ok": True, "resolved_as": "choice"}

        handlers._settle_wait_after_action(
            ctx,
            result,
            {"timeout": 10},
            button_context=False,
            pre_state_sig=("pre",),
            pre_rendered=pre_rendered,
            pre_visible_sig=handlers._visible_output_signature(pre_rendered),
            pre_pending_id="old",
            pre_was_button_only=False,
        )

        assert len(calls) == 2
        assert calls[1]["_min_wait"] == 1
        assert "The path opens" in result["text"]
        assert "Old choice" not in result.get("buttons", "")

    def test_choice_wait_retries_empty_pending_result(self, ctx, monkeypatch):
        from vnflight import handlers

        stale_rendered = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Old choice",
            "_data": {
                "pending": {
                    "type": "choice",
                    "id": "old",
                    "choices": [{"label": "Old choice", "index": 1}],
                },
            },
        }
        fresh_rendered = {
            "text": "[Narrator] The depot appears.",
            "story": [{"type": "dialogue", "character": "Narrator", "text": "The depot appears."}],
        }
        wait_results = [stale_rendered, fresh_rendered]
        calls = []

        def fake_handle_wait(wait_ctx, params):
            calls.append(params)
            return wait_results.pop(0)

        monkeypatch.setattr(handlers, "handle_wait", fake_handle_wait)
        result = {"ok": True, "resolved_as": "choice"}

        handlers._settle_wait_after_action(
            ctx,
            result,
            {"timeout": 10},
            button_context=False,
            pre_state_sig=None,
            pre_rendered=None,
            pre_visible_sig=None,
            pre_pending_id=None,
            pre_was_button_only=False,
        )

        assert len(calls) == 2
        assert calls[1]["_min_wait"] == 1
        assert "The depot appears" in result["text"]
        assert "Old choice" not in result.get("pending", "")

    def test_act_wait_keeps_consumed_menu_hidden_at_deadline(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {"ok": True, "resolved_as": "choice"}
        ctx.client.last_request_id = "next-1"  # The menu shown before this act.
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
        }

        # Deliver the line once, like a bridge cursor, rather than inventing
        # an endless stream of fresh copies which legitimately ends in handback.
        original_wait = ctx.client.wait
        def once(*args, **kwargs):
            result = original_wait(*args, **kwargs)
            ctx.client._wait_result = MockWaitResult(events=[], pending=None)
            return result
        ctx.client.wait = once
        result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 1})

        assert "pending" not in result
        assert result["_stale_pending_suppressed"] is True
        assert "A scene finishes" in result["text"]

    def test_screen_button_waits_for_rendered_state_change(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
        }
        old_state = {
            "status": "ended",
            "screen": {
                "buttons": [
                    {"label": "Standard", "screen": "difficulty", "actions": ["Return"]},
                ],
            },
        }
        new_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Wait", "screen": "quick_menu", "actions": ["none"]},
                ],
            },
        }
        states = [old_state, old_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Standard", "wait": True})

        assert "status" not in result
        assert "Wait" in result["buttons"]
        assert "Standard" not in result["buttons"]

    def test_screen_button_does_not_settle_on_detail_only_format_change(
        self, ctx,
    ):
        """Internal pre/post renders must use the same footer policy."""
        from vnflight.handlers import handle_act

        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
        }
        progress = {
            "stats": {"gold": 3, "_summary": "Gold: 3"},
            "inventory": [{"name": "Food Rations"}],
        }
        old_state = {
            "status": "running",
            "game_state": progress,
            "screen": {"buttons": [
                {"label": "Standard", "screen": "difficulty",
                 "actions": ["Return"]},
            ]},
        }
        new_state = {
            "status": "running",
            "game_state": progress,
            "screen": {"buttons": [
                {"label": "Wait", "screen": "quick_menu",
                 "actions": ["none"]},
            ]},
        }
        # The preflight consumes the first snapshot. Keep the unchanged
        # screen available beyond the 0.6-second settle window: a detailed
        # preflight versus compact postflight would otherwise return it as a
        # false change before the real successor arrives.
        states = [old_state] * 5 + [new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {
            "target": "Standard", "wait": True, "result_timeout": 4,
        })

        assert "Wait" in result["buttons"]
        assert "Standard" not in result["buttons"]
        assert "Stats:" not in result.get("_footer", "")
        assert "Inventory" not in result.get("_footer", "")
        retire = [
            payload for name, payload in ctx.client.calls
            if name == "discard_rendered_action_transaction"
        ]
        assert len(retire) == 1
        assert retire[0]["action_nonce"].startswith("mock-nonce-")
        assert retire[0]["action_id"] == 1

    def test_screen_button_success_survives_a_lost_cleanup_receipt(
        self, ctx,
    ):
        from vnflight.handlers import handle_act

        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
        }
        old_state = {
            "status": "ended",
            "screen": {"buttons": [{"label": "Standard"}]},
        }
        new_state = {
            "status": "running",
            "screen": {"buttons": [{"label": "Wait"}]},
        }
        states = [old_state, old_state, new_state]

        cleanup_seen = []

        def lost_receipt(action_nonce, *, action_id=None, timeout=1.5):
            # BridgeClient's answer when the bridge 404s the nonce.
            cleanup_seen.append(action_nonce)
            return MockWaitResult(transaction={
                "action_nonce": action_nonce,
                "transaction_state": "acceptance_unknown",
                "pending": False,
                "reason": "result_unavailable",
                "retry_safe": False,
                "error": "No retained result exists for this nonce.",
            })

        admission_probes = []

        def transaction_until_cleanup(action_nonce, *, timeout=3.0):
            if cleanup_seen:
                admission_probes.append(action_nonce)
                return None
            record = ctx.client._act_transactions.get(action_nonce)
            if record is None:
                return None
            return dict(record, transaction_state="applied", pending=True)

        _script_button_states(ctx.client, *states)
        ctx.client.discard_rendered_action_transaction = lost_receipt
        ctx.client.action_transaction = transaction_until_cleanup

        result = handle_act(ctx, {"target": "Standard", "wait": True})

        assert result["ok"] is True
        assert "receipt was no longer available" in (
            result["_screen_action_retirement_warning"])
        assert result["transaction_state"] == "settled", result
        assert result["transaction_pending"] is False
        assert result["transaction"]["settled_by"] == (
            "rendered_state_local_retirement")
        assert "admission_pending" not in result["transaction"]
        assert admission_probes == []

    def test_hide_button_uses_screen_state_path(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
            "action_names": ["Hide"],
            "action_strs": ["Hide screen=map_display"],
        }
        map_state = {
            "screen": {
                "buttons": [
                    {"label": "[close map]", "screen": "map_display", "actions": ["Hide"]},
                ],
            },
        }
        game_state = {
            "pending_request": {
                "type": "choice_request",
                "id": "road-1",
                "choices": ["I look around."],
            },
            "screen": {
                "buttons": [
                    {"label": "Travel", "screen": "quick_menu", "actions": ["Show"]},
                ],
            },
        }
        states = [map_state, game_state, game_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "close map", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert wait_calls == []
        assert "I look around" in result["pending"]
        assert "close map" not in result.get("buttons", "")

    def test_close_map_button_uses_screen_state_path_without_action_metadata(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
            "screen": "map_display",
            "label": "[close map]",
        }
        map_state = {
            "screen": {
                "buttons": [
                    {"label": "[close map]", "screen": "map_display", "actions": ["Hide"]},
                ],
            },
        }
        game_state = {
            "pending_request": {
                "type": "choice_request",
                "id": "road-1",
                "choices": ["I look around."],
            },
            "screen": {
                "buttons": [
                    {"label": "Travel", "screen": "quick_menu", "actions": ["Show"]},
                ],
            },
        }
        states = [map_state, game_state, game_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "close map", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert wait_calls == []
        assert "I look around" in result["pending"]

    def test_shop_button_uses_screen_state_path(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "shop",
            "screen": "shopscreen",
            "label": "Buy Food Rations: 1",
        }
        shop_before = {
            "screen": {
                "texts": ["Your resources: 4 dragon bones"],
                "buttons": [
                    {"label": "Buy Food Rations: 1", "screen": "shopscreen"},
                    {"label": "[close shop]", "screen": "shopscreen"},
                ],
            },
        }
        shop_after = {
            "game_state": {
                "stats": {
                    "gold": 3,
                    "_summary": "Gold: 3",
                },
                "inventory": [
                    {"name": "Food Rations"},
                    {"name": "Waterskin"},
                ],
            },
            "screen": {
                "texts": ["Your resources: 3 dragon bones"],
                "buttons": [
                    {"label": "[close shop]", "screen": "shopscreen"},
                ],
            },
        }
        states = [shop_before, shop_after, shop_after]

        _script_button_states(ctx.client, *states)
        original_discard = ctx.client.discard_rendered_action_transaction

        def discard_with_inventory(*args, **kwargs):
            receipt = original_discard(*args, **kwargs)
            receipt.events = [{
                "type": "inventory_update",
                "inventory": [{"name": "Food Rations"}],
                "action_id": 1,
                "_seq": 10,
            }]
            return receipt

        ctx.client.discard_rendered_action_transaction = discard_with_inventory

        result = handle_act(ctx, {"target": "Food Rations", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert wait_calls == []
        assert "Buy Food Rations" not in result.get("buttons", "")
        assert "close shop" in result.get("buttons", "")
        assert "Gold: 3" in result.get("_footer", "")
        assert "Stats:" not in result.get("_footer", "")
        assert "Inventory" not in result.get("_footer", "")
        assert "Food Rations" in str(result.get("status", ""))

    def test_main_menu_start_button_uses_story_wait_path(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
            "label": "Start",
        }
        wait_results = [
            MockWaitResult(events=[{"type": "game_started"}], pending=None),
            MockWaitResult(
                events=[{"type": "narration", "text": "The story begins."}],
                pending=None,
            ),
            MockWaitResult(
                events=[{"type": "narration", "text": "A question appears."}],
                pending={
                    "type": "choice_request",
                    "id": "first-choice",
                    "choices": ["Listen", "Leave"],
                },
            ),
        ]

        def delayed_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            return wait_results.pop(0) if wait_results else MockWaitResult()

        ctx.client.wait = delayed_wait
        # A live title: bridge status "ended" means the stream closed (no
        # submission can run), which the act-settle evidence E6 rightly reads
        # as terminal.
        menu_state = {
            "status": "idle",
            "context": {"context": "main_menu"},
            "screen": {
                "buttons": [
                    {"label": "Start", "screen": "menu", "actions": ["Start"]},
                ],
            },
        }

        def live_state():
            # Once the final wait served its pending, /state carries the
            # same live request (the registry backs both) — the stale-
            # pending drop keys on exactly this.
            ctx.client.calls.append(("state", {}))
            if not wait_results:
                return _scraped_button_state({
                    "status": "waiting_for_input",
                    "pending_request": {
                        "type": "choice_request",
                        "id": "first-choice",
                        "choices": ["Listen", "Leave"],
                    },
                })
            return _scraped_button_state(dict(menu_state))

        ctx.client.state = live_state
        ctx.client._state = _scraped_button_state(menu_state)

        result = handle_act(ctx, {"target": "Start", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) >= 3
        assert 59.0 < wait_calls[0][1]["timeout"] <= 60.0
        # The 3/5/8-second post-action timers are gone: "the post-action
        # scrape has landed" is E2 in the settle policy, and only a
        # one-second insurance floor remains.
        assert wait_calls[0][1]["min_wait"] == 1
        assert wait_calls[1][1]["min_wait"] == 1
        assert "The story begins." in result["text"]
        assert "A question appears." in result["text"]
        assert "Listen" in result["pending"]

    def test_main_menu_start_does_not_leapfrog_prefetched_story_with_overlay(
        self, ctx,
    ):
        """A late terminal row belongs after parked narration."""
        from vnflight.handlers import (
            handle_act,
            handle_wait,
            render_tool_result_text,
        )

        client = ctx.client
        menu_state = {
            "status": "ended",
            "context": {"context": "main_menu"},
            "screen": {"buttons": [
                {"label": "Start", "screen": "menu", "actions": ["Start"]},
            ]},
        }
        next_pending = {
            "type": "choice_request",
            "id": "specialization",
            "choices": ["Systems", "Signals"],
        }
        next_state = {
            "status": "waiting_for_input",
            "pending_request": next_pending,
        }
        late_screen = {
            "type": "screen_content",
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
            "overlay_texts_by_screen": {"terminal": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "2"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
        }
        client._state = _scraped_button_state(menu_state)
        client._screen = {"buttons": menu_state["screen"]["buttons"]}
        client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
            "label": "Start",
        }
        original_act = client.act

        def start_act(target, _nonce=None):
            result = original_act(target, _nonce=_nonce)
            client.cursor = 120
            client._state_poll_serial = 4
            client._prefetched_events = [{
                "type": "narration",
                "text": "Another night at the end of the world.",
                "_seq": 130,
                "_source_id": "game-a",
                "_source_seq": 130,
            }]
            client._screen = late_screen
            client._state = next_state
            return result

        client.act = start_act

        def settling_wait(timeout=60, **kwargs):
            client.calls.append(("wait", {"timeout": timeout, **kwargs}))
            nonce = kwargs.get("action_nonce")
            transaction = (
                dict(client._act_transactions.get(nonce) or {})
                if nonce else None
            )
            if nonce:
                return MockWaitResult(events=[
                    {
                        "type": "narration",
                        "text": "The cursor blinks.",
                        "_seq": 120,
                        "_source_id": "game-a",
                        "_source_seq": 120,
                    },
                ], transaction=transaction)
            return MockWaitResult(pending=next_pending)

        client.wait = settling_wait
        act_result = handle_act(
            ctx, {"target": "Start", "wait": True, "timeout": 1})
        act_text = render_tool_result_text(act_result)

        assert "The cursor blinks." in act_text
        assert "SIGNAL DOES NOT MATCH" not in act_text

        client._prefetched_events = []
        client.cursor = 140
        client._state_poll_serial += 1
        client.wait = lambda timeout=60, **kwargs: MockWaitResult(
            events=[
                {
                    "type": "narration",
                    "text": "Another night at the end of the world.",
                    "_seq": 130,
                    "_source_id": "game-a",
                    "_source_seq": 130,
                },
                dict(late_screen),
            ],
            pending=next_pending,
        )
        followup = handle_wait(ctx, {"timeout": 1})
        followup_text = render_tool_result_text(followup)

        assert followup_text.index("Another night") < followup_text.index(
            "SIGNAL DOES NOT MATCH")
        assert followup_text.count("SIGNAL DOES NOT MATCH") == 1

    def test_wait_orders_prefetched_story_before_late_overlay_row(self):
        """The same no-leapfrog guarantee, driven end to end.

        The test above stubs ``act``/``wait`` on MockClient and hand-sets
        ``cursor`` / ``_state_poll_serial`` / ``_prefetched_events`` to stage
        each step, so it pins the handler composition but not the poll that
        produces those values.  Here the client is a real ``BridgeClient``
        over a scripted bridge: the narration is parked by the production
        ``ordinary_action_id`` fence, and ``handle_tool(ctx, "wait", ...)``
        runs the real ``wait()`` -> real ``poll()`` -> real overlay merge.
        The overlay row must never precede the parked narration, and must be
        delivered exactly once.
        """
        from vnflight import handlers

        pending = {
            "type": "choice_request",
            "id": "specialization",
            "choices": ["Systems", "Signals"],
        }
        overlay_screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
            "overlay_texts_by_screen": {"terminal": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "2"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
        }
        client = ScriptedBridgeClient(state={
            "status": "waiting_for_input",
            "pending_request": pending,
        })
        client.push_events({
            "type": "narration",
            "text": "Another night at the end of the world.",
            "action_id": 22,
            "_seq": 130,
            "_source_id": "game-a",
            "_source_seq": 130,
        })
        # Start's opening narration is owned by another action: the real
        # fence parks it in the prefetch stash instead of delivering it.
        assert client.poll(timeout=0, ordinary_action_id=11) == []
        assert [e["_seq"] for e in client._prefetched_events] == [130]

        client.set_screen(overlay_screen)
        ctx = handlers.HandlerContext(client=client)
        early: dict = {}
        handlers._merge_passive_overlay_text(ctx, early, overlay_screen)
        assert handlers.render_tool_result_text(early) == "(no new events)"
        assert [
            record["text"] for record in ctx.overlay.pending_deliveries
        ] == [">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<"]

        # The panel's durable row is now on the bridge too, but the parked
        # narration is chronologically first and must be served first.
        client.push_events({**overlay_screen, "type": "screen_content"})
        first = handlers.render_tool_result_text(
            handlers.handle_tool(ctx, "wait", {"timeout": 1}))
        assert "Another night at the end of the world." in first
        assert "SIGNAL DOES NOT MATCH" not in first

        second = handlers.render_tool_result_text(
            handlers.handle_tool(ctx, "wait", {"timeout": 1}))
        assert second.count("SIGNAL DOES NOT MATCH") == 1
        assert "Another night" not in second
        assert client.cursor == 140
        assert ctx.overlay.pending_deliveries == []

        third = handlers.render_tool_result_text(
            handlers.handle_tool(ctx, "wait", {"timeout": 1}))
        assert "SIGNAL DOES NOT MATCH" not in third

    def test_screen_button_keeps_story_wait_output(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "topics",
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The topic explains the clue."}],
            pending=None,
        )
        old_state = {
            "screen": {
                "buttons": [
                    {"label": "Topic A", "screen": "terminal_topics", "actions": ["Return"]},
                ],
            },
        }
        new_state = {
            "screen": {
                "buttons": [
                    {"label": "Topic A ✓", "screen": "terminal_topics", "actions": ["Return"]},
                ],
            },
        }
        states = [old_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Topic A", "wait": True})

        assert "The topic explains the clue." in result["text"]
        assert "Topic A ✓" in result.get("buttons", "")

    def test_topic_button_uses_shorter_observation_window(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "topic",
            "screen": "nvl",
            "label": "I’d like to eat.",
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        old_state = {
            "screen": {
                "buttons": [
                    {"label": "I’d like to eat.", "screen": "nvl"},
                ],
            },
        }
        new_state = {
            "screen": {
                "buttons": [
                    {"label": "I need to buy something.", "screen": "nvl"},
                ],
            },
        }
        states = [old_state, new_state, new_state]

        _script_button_states(ctx.client, *states)

        handle_act(ctx, {"target": "like to eat", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        # Was 3 s of blind observation; the settle policy proves the frame
        # instead, so only the one-second floor is left.
        assert wait_calls[0][1]["min_wait"] == 1

    def test_slow_async_topic_button_uses_rendered_state_fallback(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_act

        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "topic",
            "screen": "nvl",
            "label": "Open panel",
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        old_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Open panel", "screen": "nvl"},
                ],
            },
        }
        new_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Panel ready", "screen": "slow_panel"},
                ],
            },
        }
        settling = {"active": False, "fetches": 0}
        stable_calls = []

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            if not settling["active"]:
                return _scraped_button_state(old_state)
            settling["fetches"] += 1
            return _scraped_button_state(new_state if settling["fetches"] >= 2 else old_state)

        def fake_wait_for_stable_change(**kwargs):
            stable_calls.append(kwargs)
            settling["active"] = True
            first = kwargs["fetch"]()
            second = kwargs["fetch"]()
            return second or first

        ctx.client.state = delayed_state
        monkeypatch.setattr(
            handlers,
            "wait_for_stable_change",
            fake_wait_for_stable_change,
        )

        result = handle_act(ctx, {"target": "Open panel", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert wait_calls[0][1]["min_wait"] == 1
        assert any(call["timeout"] == 6.0 for call in stable_calls)
        assert "Panel ready" in result["buttons"]
        assert "Open panel" not in result["buttons"]

    def test_topic_story_with_changed_buttons_skips_followup_wait(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "topic",
            "screen": "nvl",
            "label": "I’d like to eat.",
        }
        ctx.client._wait_result = MockWaitResult(
            events=[
                {
                    "type": "narration",
                    "text": "You eat a warm meal.",
                },
            ],
            pending=None,
            screen={
                "buttons": [
                    {"label": "I need to buy something.", "screen": "nvl"},
                ],
            },
        )
        old_state = {
            "screen": {
                "buttons": [
                    {"label": "I’d like to eat.", "screen": "nvl"},
                ],
            },
        }
        new_state = {
            "screen": {
                "buttons": [
                    {"label": "I need to buy something.", "screen": "nvl"},
                ],
            },
        }
        states = [old_state, new_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "like to eat", "wait": True})

        wait_calls = [call for call in ctx.client.calls if call[0] == "wait"]
        assert len(wait_calls) == 1
        assert "You eat a warm meal." in result["text"]
        assert "I need to buy something." in result["buttons"]

    def test_screen_button_waits_for_rendered_state_to_settle(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "nav",
        }
        old_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "robin-room",
                "choices": ["I approach Robin.", "I go outside."],
            },
            "screen": {
                "buttons": [
                    {"label": "Inventory", "screen": "quick_menu", "actions": ["ShowMenu"]},
                ],
            },
        }
        transient_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "inventory-detail",
                "choices": ["Return"],
            },
            "screen": {
                "buttons": [
                    {"label": "Return", "screen": "inventory", "actions": ["Return"]},
                ],
            },
        }
        settled_state = {
            "status": "running",
            "screen": {
                "button_categories": {
                    "Small Healing Potion": {"category": "supplies", "label": "SUPPLIES"},
                },
                "buttons": [
                    {
                        "label": "Small Healing Potion",
                        "screen": "inventory",
                        "actions": ["SetField", "SetField"],
                    },
                    {"label": "Return", "screen": "inventory", "actions": ["Return"]},
                ],
            },
        }
        states = [old_state, transient_state, settled_state, settled_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Inventory", "wait": True})

        assert "Small Healing Potion" in result["buttons"]
        assert "I approach Robin" not in result.get("pending", "")

    def test_button_wait_path_falls_back_to_rendered_state_change(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        old_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "I leave", "screen": "intro", "actions": ["Jump"]},
                ],
            },
        }
        new_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Standard", "screen": "difficulty", "actions": ["Jump"]},
                ],
            },
        }
        states = [old_state, old_state, new_state]

        def delayed_state():
            ctx.client.calls.append(("state", {}))
            return states.pop(0) if states else new_state

        ctx.client._state = old_state  # The menu already shown to this fixture caller.
        ctx.client.state = delayed_state

        result = handle_act(ctx, {"target": "1", "wait": True})

        assert "Standard" in result["buttons"]
        assert "I leave" not in result["buttons"]
        assert "scene unchanged" not in result.get("text", "")

    def test_button_wait_path_can_replace_stale_buttons_with_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        old_state = {
            "status": "ended",
            "screen": {
                "buttons": [
                    {"label": "Standard", "screen": "difficulty", "actions": ["Jump"]},
                ],
            },
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "camp-1",
                "choices": ["Look around", "Enter briskly"],
            },
            "screen": {
                "buttons": [
                    {"label": "Settings", "screen": "quick_menu", "actions": ["ShowMenu"]},
                ],
            },
        }
        nav_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Wait", "screen": "quick_menu", "actions": ["none"]},
                    {"label": "Settings", "screen": "quick_menu", "actions": ["ShowMenu"]},
                ],
            },
        }
        states = [old_state, nav_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Standard", "wait": True})

        assert "Look around" in result["pending"]
        assert "Standard" not in result.get("buttons", "")

    def test_button_wait_replacement_from_the_title_stays_open(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=None)
        old_state = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Standard", "screen": "difficulty", "actions": ["Jump"]},
                ],
            },
        }
        new_state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "camp-1",
                "choices": ["Look around", "Enter briskly"],
            },
        }
        states = [old_state, new_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Standard", "wait": True})

        assert "Look around" in result["pending"]
        assert "stream_closed" not in result and "ended" not in result

    def test_button_wait_replaces_same_empty_pending_with_rendered_overlay(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        stale_pending = {
            "type": "choice_request",
            "id": "night-rest",
            "full_items": [
                {
                    "label": "All I can do now is rest. (disabled)",
                    "is_disabled": True,
                },
            ],
        }
        ctx.client._wait_result = MockWaitResult(events=[], pending=stale_pending)
        old_state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
            "screen": {
                "buttons": [
                    {"label": "Sleep", "screen": "quick_menu", "actions": ["ShowMenu"]},
                ],
            },
        }
        overlay_state = {
            "status": "waiting_for_input",
            "pending_request": stale_pending,
            "screen": {
                "overlay_active": True,
                "overlay_texts": ["Sleeping in a tent"],
                "button_categories": {
                    "Sleep": {"category": "rest_free", "label": "SLEEP (FREE)"},
                    "Close": {"category": "options", "label": "OPTIONS"},
                },
                "buttons": [
                    {"label": "Close", "screen": "sleep", "actions": ["Hide"]},
                    {"label": "Sleep", "screen": "sleep", "actions": ["Return"]},
                ],
            },
        }
        states = [old_state, old_state, overlay_state]

        _script_button_states(ctx.client, *states)

        result = handle_act(ctx, {"target": "Sleep", "wait": True})

        from vnflight.handlers import render_tool_result_text
        assert "Sleeping in a tent" in render_tool_result_text(result)
        assert "Sleep" in result["buttons"]
        assert "All I can do now is rest" not in result.get("pending", "")

    def test_button_wait_adds_current_screen_text_to_bare_pending(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        next_pending = {
            "type": "choice_request",
            "id": "topic-detail",
            "choices": ["Ask a follow-up."],
        }
        ctx.client._wait_result = MockWaitResult(
            events=[],
            pending=next_pending,
            screen=None,
        )
        old_state = {
            "status": "waiting_for_input",
            "screen": {
                "buttons": [
                    {"label": "Topic", "screen": "nvl", "actions": ["Jump"]},
                ],
            },
        }
        topic_state = {
            "status": "waiting_for_input",
            "pending_request": next_pending,
            "screen": {
                "screens": ["nvl"],
                "texts": ["The lieutenant explains the situation."],
                "buttons": [
                    {
                        "label": "Ask a follow-up.",
                        "screen": "nvl",
                        "actions": ["ChoiceReturn"],
                    },
                ],
            },
        }
        states = [old_state, old_state, topic_state, topic_state]
        screen_calls = {"count": 0}

        def delayed_screen(_client):
            screen_calls["count"] += 1
            if screen_calls["count"] < 3:
                return None
            return topic_state["screen"]

        _script_button_states(ctx.client, *states)
        ctx.client._screen_provider = lambda: delayed_screen(None)

        result = handle_act(ctx, {"target": "Topic", "wait": True})

        assert "The lieutenant explains" in result["screen_text"]
        assert "Ask a follow-up" in result["pending"]

    def test_topic_button_preserves_story_when_state_settle_is_bare_pending(
        self,
        ctx,
        monkeypatch,
    ):
        from vnflight import handlers
        ctx.client._act_result = {
            "ok": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
        next_pending = {
            "type": "choice_request",
            "id": "topic-detail",
            "choices": ["Ask a follow-up."],
        }
        topic_state = {
            "status": "waiting_for_input",
            "pending_request": next_pending,
        }
        ctx.client._wait_result = MockWaitResult(
            events=[{
                "type": "narration",
                "text": "The lieutenant explains the situation.",
            }],
            pending=next_pending,
        )
        _script_button_states(ctx.client,
            {'screen': {'buttons': [{'label': 'Topic', 'screen': 'nvl'}]}}, topic_state)

        def bare_state_change(*args, **kwargs):
            return handlers.handle_state(ctx, {"brief": False})

        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            bare_state_change,
        )

        result = handlers.handle_act(ctx, {"target": "Topic", "wait": True})

        assert "The lieutenant explains" in result["text"]
        assert "Ask a follow-up" in result["pending"]

    def test_map_button_keeps_dialogue_burst_that_arrives_with_the_menu(
        self,
        ctx,
        monkeypatch,
    ):
        """A map-travel button that plays a scene must not eat the scene.

        Echoes of Tomorrow moves between locations with map buttons whose
        screen name contains "map".  Travelling can run a one-shot scene
        (``scene bg_observatory with fade`` + sprites + several say lines)
        that ends in a menu.  The post-act state settle used to promote the
        bare rendered state over the wait output and then refuse to restore
        the story text for map transitions, so the agent received ONLY the
        choice block while the transcript kept every line.
        """
        from vnflight import handlers

        ctx.client._act_result = {
            "ok": True,
            "success": True,
            "resolved_as": "button",
            "interaction_type": "choice",
            "label": "COMMS Array",
            "screen": "observatory_map",
        }
        next_pending = {
            "type": "choice_request",
            "id": "657ee740",
            "choices": [
                "Then we go together. Rope line, both of us.",
                "Nobody goes out in this.",
            ],
        }
        map_state = {
            "status": "running",
            "game_state": {
                "screen_buttons": [
                    {"label": "COMMS Array", "screen": "observatory_map"},
                    {"label": "HABITAT Canteen & quarters",
                     "screen": "observatory_map"},
                ],
            },
        }
        corridor_state = {
            "status": "waiting_for_input",
            "pending_request": next_pending,
        }
        # Pre-act reads see the map screen; everything after the act sees the
        # corridor menu (no story text — /state never carries transcript lines).
        acted = {"done": False}
        real_act = ctx.client.act

        def tracking_act(target, _nonce=None):
            acted["done"] = True
            return real_act(target, _nonce)

        def staged_state():
            ctx.client.calls.append(("state", {}))
            return _scraped_button_state(dict(corridor_state) if acted["done"] else dict(map_state))

        ctx.client.act = tracking_act
        ctx.client.state = staged_state
        ctx.client._wait_result = MockWaitResult(
            events=[
                {"type": "narration",
                 "text": "Marcus is in the corridor outside the comms room, "
                         "halfway into a cold-weather suit."},
                {"type": "dialogue", "character": "Dr. Voss",
                 "text": "Marcus. Tell me you are not about to go outside."},
                {"type": "dialogue", "character": "Dr. Chen",
                 "text": "So yes, I'm going outside. It's my station too."},
                {"type": "dialogue", "character": "Dr. Chen",
                 "text": "The wind beyond the airlock does not sound like "
                         "weather. It sounds like a verdict."},
            ],
            pending=next_pending,
        )

        def bare_state_change(*args, **kwargs):
            return handlers.handle_state(ctx, {"brief": False})

        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            bare_state_change,
        )

        result = handlers.handle_act(
            ctx, {"target": "COMMS Array", "wait": True})

        text = result.get("text") or ""
        assert "corridor outside the comms room" in text
        assert "Tell me you are not about to go outside" in text
        assert "It sounds like a verdict" in text
        assert "Rope line" in result["pending"]

    def test_map_button_keeps_burst_split_across_two_settle_waits(
        self,
        ctx,
        monkeypatch,
    ):
        """The burst survives a state settle FOLLOWED BY another wait.

        Live runs split the scene across two waits: the first sees the opening
        narration, a bare state re-fetch replaces it, and the follow-up wait
        brings the remaining say lines.  The follow-up promotion must not drop
        what the state pass already preserved (result["_data"] no longer holds
        the story at that point, so the check cannot rely on it alone).
        """
        from vnflight import handlers

        ctx.client._act_result = {
            "ok": True,
            "success": True,
            "resolved_as": "button",
            "interaction_type": "choice",
            "label": "COMMS Array",
            "screen": "observatory_map",
        }
        next_pending = {
            "type": "choice_request",
            "id": "657ee740",
            "choices": ["Then we go together.", "Nobody goes out in this."],
        }
        map_state = {
            "status": "running",
            "game_state": {
                "screen_buttons": [
                    {"label": "COMMS Array", "screen": "observatory_map"},
                ],
            },
        }
        corridor_state = {
            "status": "waiting_for_input",
            "pending_request": next_pending,
        }
        acted = {"done": False}
        real_act = ctx.client.act

        def tracking_act(target, _nonce=None):
            acted["done"] = True
            return real_act(target, _nonce)

        def staged_state():
            ctx.client.calls.append(("state", {}))
            return _scraped_button_state(dict(corridor_state) if acted["done"] else dict(map_state))

        wait_results = [
            MockWaitResult(
                events=[{
                    "type": "narration",
                    "text": "Marcus is in the corridor outside the comms room.",
                }],
                pending=next_pending,
            ),
            MockWaitResult(
                events=[{
                    "type": "dialogue",
                    "character": "Dr. Chen",
                    "text": "The wind beyond the airlock sounds like a verdict.",
                }],
                pending=next_pending,
            ),
        ]

        def staged_wait(timeout=60, **kw):
            ctx.client.calls.append(("wait", {"timeout": timeout, **kw}))
            if wait_results:
                return wait_results.pop(0)
            return MockWaitResult(events=[], pending=next_pending)

        ctx.client.act = tracking_act
        ctx.client.state = staged_state
        ctx.client.wait = staged_wait

        def bare_state_change(*args, **kwargs):
            return handlers.handle_state(ctx, {"brief": False})

        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            bare_state_change,
        )

        result = handlers.handle_act(
            ctx, {"target": "COMMS Array", "wait": True})

        text = result.get("text") or ""
        assert "corridor outside the comms room" in text
        assert "sounds like a verdict" in text
        assert "Then we go together" in result["pending"]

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
            handlers,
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
            handlers,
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
            handlers,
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
            handlers,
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

    def test_passive_overlay_bare_choice_uses_occurrence_ledger(self, ctx):
        from vnflight import overlay_presentation
        import time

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
        with patch("vnflight.handlers.handle_wait", return_value={
                'transaction': {'transaction_state': 'settled', 'pending': False}}):
            out = handle_act(ctx, {"target": "KIT", "wait": False})
        assert not out.get("_act_not_submitted")
        assert ("act", "hud:KIT") in ctx.client.action_calls

    def test_previous_status_update_is_returned_before_submission(self, ctx):
        from unittest.mock import patch
        from vnflight.handlers import handle_act

        ctx.client._next_auto_action_nonce = lambda: "panel"
        with patch("vnflight.handlers.handle_wait", return_value={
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
