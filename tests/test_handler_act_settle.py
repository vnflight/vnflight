"""Handler act settle, stale-pending drainage, screen/topic/map transition, and burst tests."""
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
    _last_wait_call,
    _menu_state,
    _wait_kwargs,
    client,
    ctx,
    mock_credential_session,
)


class TestHandleAct:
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
            _act_settle_handlers,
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
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            fake_wait_for_rendered_state_change,
        )

        handlers.handle_act(ctx, {"target": "1", "wait": True, "timeout": 1})

        assert len(timeouts) == 1
        assert 0.0 <= timeouts[0] <= 1.0 + 1e-6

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
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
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
        assert "call wait()" in rendered["warning"]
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
            _act_handlers, "_settle_after_successful_act", fake_settle)
        monkeypatch.setattr(
            _act_handlers, "_await_act_admission", fake_admission)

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
        assert 0.0 <= wait_calls[1][1]["timeout"] <= 1.0 + 1e-6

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

        monkeypatch.setattr(_act_settle_handlers, "handle_wait", fake_handle_wait)
        monkeypatch.setattr(_act_settle_handlers, "drain_stale_pending_request", fake_drain)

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
        patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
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

        monkeypatch.setattr(_act_settle_handlers, "handle_wait", fake_handle_wait)
        monkeypatch.setattr(_act_settle_handlers, "drain_stale_pending_request", fake_drain)

        submissions = []
        original_submit = ctx.client.act_transaction
        def record_submission(target, **options):
            submissions.append((target, options))
            return original_submit(target, **options)
        monkeypatch.setattr(ctx.client, "act_transaction", record_submission)
        # This fake never renders a successor. Keep the no-replay path while
        # avoiding a real-time wait for a change the fixture cannot produce.
        monkeypatch.setattr(_act_settle_handlers, "_wait_for_rendered_state_change", lambda *a, **k: None)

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
        assert "call wait()" in result.get("warning", "")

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

        monkeypatch.setattr(_act_settle_handlers, "handle_wait", fake_handle_wait)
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

        monkeypatch.setattr(_act_settle_handlers, "handle_wait", fake_handle_wait)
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

        def lost_receipt(action_nonce, *, action_id=None, timeout=1.5, live_screens=None):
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
        assert 59.0 < wait_calls[0][1]["timeout"] <= 60.0 + 1e-6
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
            _act_settle_handlers,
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
            _act_settle_handlers,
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
            _act_settle_handlers,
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
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            bare_state_change,
        )

        result = handlers.handle_act(
            ctx, {"target": "COMMS Array", "wait": True})

        text = result.get("text") or ""
        assert "corridor outside the comms room" in text
        assert "sounds like a verdict" in text
        assert "Then we go together" in result["pending"]


from scripted_game import call as _has_scripted_call, game, running_bridge  # noqa: E402, F401


def test_identical_answers_and_unchanged_hud_cannot_rebind_question(game, monkeypatch):
    import threading

    g = game("turn")
    g.ev("narration", text="Start now?")
    g.menu("base", ["Begin", "End"])
    assert "Begin" in _has_scripted_call(g.ctx, "wait", {"timeout": 3})[1]

    def menu(rid):
        g.seq += 1
        rows = [
            {"id": str(i), "source": "choice", "type": "choice", "index": i, "display_label": label, "choice_index": i}
            for i, label in enumerate(["Yes", "No"], 1)
        ]
        g.state.set_pending_request(
            {
                "id": rid,
                "type": "choice_request",
                "choices": ["Yes", "No"],
                "timeline_serial": 0,
                "interactions": rows,
                "_source_id": g.sid,
                "_shim_instance": g.sid,
                "_source_lane": "story",
                "_source_seq": g.seq,
            }
        )

    def first(game_obj, cmd):
        game_obj.ack_choice(cmd, "Begin")
        game_obj.ev("narration", text="Save your friend?")
        game_obj.frame(
            [{"id": "hud:Inventory", "screen": "hud", "index": 1, "display_label": "Inventory", "type": "other", "source": "button", "action_strs": ["Show screen=bag"]}],
            new=True,
        )
        menu("first")

    g.script["act"] = first
    check = _act_settle_handlers._withhold_act_decision_behind_unread_story

    def switch(ctx, result, params):
        check(ctx, result, params)
        if g.state.pending_request and g.state.pending_request["id"] == "first":
            g.ev("choice_resolved", request_id="first", id="first", label="No", resolved_by="player")
            g.ev("narration", text="Abandon your friend?")
            menu("second")

    with monkeypatch.context() as mp:
        mp.setattr(_act_settle_handlers, "_withhold_act_decision_behind_unread_story", switch)
        _, text, _ = _has_scripted_call(g.ctx, "act", {"target": "1", "timeout": 8})
    assert "Save your friend?" in text and "Abandon your friend?" not in text
    assert g.state.pending_request["id"] == "second"
    sent = threading.Event()
    g.script["act"] = lambda _g, _cmd: sent.set()
    again, response, _ = _has_scripted_call(g.ctx, "act", {"target": "1", "wait": False})
    assert again.get("ok") is False or again.get("error"), (response, again)
    assert g.state.pending_commands == [], (response, again, g.state.pending_commands)
    assert not sent.is_set()
    assert sum(c.get("name") == "act" for c in g.log) == 1, g.log
