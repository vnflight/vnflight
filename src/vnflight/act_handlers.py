"""Act, drag, and adjust submission, settlement, retry, and presentation handlers."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import os
import time
from typing import Any, Callable
import uuid

from .act_resolution import (
    _act_sameness,
    _act_target_mode,
    _act_target_mode_error,
    _button_label_for_rendered_index,
    _choice_label_for_rendered_index,
    _coerce_bool,
    _modal_overlay_hidden_label_refusal,
    _nothing_actionable_before_act,
    _seen_numbered_follow,
    _target_looks_like_auto_continue,
    _target_was_visible_before_act,
    _target_was_visible_in_snapshot,
    decide_numeric_act_binding,
    detect_timeline_start_action,
    parse_initial_act_selector,
    resolve_drag_endpoints,
    resolve_label_act_target,
    resolve_numeric_act_target,
    validate_pre_act_state_read,
)
from .act_settle import (
    WAIT_IDLE_SECONDS,
    _ACT_SETTLE_CONTINUE,
    _ACT_SETTLE_HANDBACK_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_QUIET_SECONDS,
    _act_settle_deadline,
    _mark_act_story_continues,
    act_story_handback_hint,
    drag_receipt_completed,
    navigation_receipt_completed,
    note_wait_again,
    story_handback_seconds,
)
from .action_outcome import DELIVERY_NOT_SENT, _session_ended_text, refusal
from .call_scope import cancellation_requested
from .client import (
    actionable_snapshots_equivalent,
    actionable_state_snapshot,
    drain_stale_pending_request,
)
from .decision import decision_interactions
from .delivery_ownership import ActionDeliveryOwnership, _DECISION_EVENT_TYPES, row_shown_in_story_order
from .format import (
    _normalize_interaction_disabled,
    _normalize_label,
    _pending_from_choice_interactions,
    build_wait_data,
    format_state_text,
    format_wait_text,
    names_tool,
    tool_ref,
)
from .lib import _load_config
from .overlay_presentation import (
    _OVERLAY_DELIVERIES_KEY,
    _STORY_RENDER_SECTIONS_KEY,
    _claim_prefetched_screen_text_snapshot,
    _get_screen,
    _merge_passive_overlay_text,
    _passive_overlay_rows,
    _passive_overlay_rows_by_screen,
    _reset_timeline_context,
    _screen_has_choice_buttons,
    _story_render_sections,
)
from .presentation import (
    clear_presentation,
    copy_presentation,
    is_story_progress,
    merge_story_rows,
    presentation_decision,
    presentation_snapshot,
    public_story_rows,
)
from .presentation_lane import _PresentationSuperseded, presentation_wait
from .presented_table import (
    AWAITING_SUCCESSOR,
    KEEP_BINDING,
    PresentedTable,
    _COMPOSING_ACT_RESPONSE,
    _displayed_pending_labels,
    _formatted_pending_labels,
    _pending_request_id,
    clear_binding,
    mark_epoch,
    private_read,
    publish,
    read_table,
    rendered_binding,
    retry_number,
    set_binding,
    shown_fence,
    shown_target_current,
    table_record,
    unbound_menu_labels,
)
from .read_handlers import (
    HandlerContext,
    _bridge_unavailable_reply,
    _decision_prefix_delivered,
    _ordinary_screen_presentation_signature,
    _record_ordinary_screen_presentation,
    _release_rewind_hold,
    _run_transport_bounded_command,
    handle_state,
)
from .settle import (
    _ActSettleObserver,
    _action_surface_changed,
    _before_first_line,
    _button_action_is_story_entry,
    _button_runs_start_action,
    _call_with_timeout,
    _clamp_chunk_to_handback,
    _click_render_receipt_completed,
    _completed_image_click,
    _delivered_rollback_hold,
    _has_actionable_rendered_state,
    _line_awaits_click,
    _meaningful_rendered_output,
    _only_menu_shortcut,
    _pending_auto_advancing,
    _playback_status,
    _rendered_choice_labels,
    _rendered_game_controls,
    _rendered_has_script_story,
    _rendered_has_story_text,
    _rendered_text_follows,
    _story_transition_drain_deadline,
    _story_transition_idle_deadline,
    _story_transition_wait_params,
    _visible_output_signature,
    build_initial_action_wait_plan,
    clamp_followup_timeout,
    classify_final_button_state_probe,
    classify_post_verdict_followups,
    classify_scoped_wait_outcome,
    rendered_action_surface_signature,
    rendered_ended,
    rendered_state_signature,
    should_adopt_button_probe_render,
    wait_for_stable_change,
)
from .shim_schema import (
    ADJUSTMENT_RESULT_FIELDS,
    DRAG_RESULT_FIELDS,
    EXTERNAL_LINK_RESULT_FIELDS,
    TIMER_RESULT_FIELDS,
)
from .wait_handlers import (
    _STORY_READ,
    _act_receipt_did_not_run,
    _advance_hint,
    _applied_settling_warning,
    _drain_story_gap_after_choice_action,
    _drop_auto_taken_from_act_result,
    _ensure_transaction_recovery_guidance,
    _judge_act_settle,
    _mark_story_only_act_result_continues,
    _merge_newer_render,
    _result_succeeded,
    _successor_shown,
    _wait_ref,
    _with_act_receipt_number,
    handle_wait,
)
from .wait_reconcile import (
    _SCRIPT_STORY_MARKER,
    _TRANSACTION_PROMOTED_KEYS,
    _TRANSACTION_RESULT_RECOVERY_KEYS,
    _WITHHELD_DECISION_FIELDS,
    _apply_transaction_to_output,
    _build_decision_state_data,
    _carry_delivery_gaps,
    _complete_story_sections,
    _merge_decision_data,
    _merge_followup_story_sections,
    _merge_status_output,
    _merged_command_results,
    _merged_occurrences,
    _normalize_terminal_act_result,
    _pending_id_from_data,
    _reconcile_readback_fields,
    _result_carries_script_story,
    _set_command_results,
    _strip_live_surface,
    _surface_external_link_uncertainty,
    _transaction_from_result,
    _transaction_view,
    decide_settle_render_story_retention,
)


_TRANSIENT_ACT_RECOVERY_WAIT_CAP = 10


# How long act(wait=True) peeks for the shim's resolution of an accepted
# transaction before falling back to a client-side prediction.  Short on
# purpose: the shim answers on its next command poll in the normal case, and
# the whole point of the transaction is that a slow apply must not block.
_ACT_APPLY_PROBE_SECONDS = 2.0


_ACT_APPLY_PROBE_POLL_SECONDS = 0.1


# Fields the bridge owns on a transaction record.  Everything else on a
# settled/applied record is the shim's resolution metadata, which the act
# result carries at the top level exactly as the legacy command_result did.
_TRANSACTION_BOOKKEEPING_KEYS = frozenset({
    "action_nonce", "action_id", "slot_id", "reset_generation",
    "current_reset_generation", "submitted_target", "request_fingerprint", "transaction_state",
    "initial_request_id", "accepted_at", "applied_at", "accepted_event_seq", "settled_by",
    "pending", "ok", "success", "deduplicated", "ended", "reason",
    "blocking_action_id", "events", "settled_pending", "settled_screen",
    "delivery_cursor", "delivery_end", "drain_index", "revision",
    "compacted", "event_count", "events_truncated", "events_offloaded",
    "events_journalled", "events_reloaded", "offloaded", "last_event_at",
    "dispatched", "dispatched_at", "reserved_at",
    "_source_id", "_source_seq",
    # Admission signalling: "admission_open"/"released_by" are the documented
    # contract fields and belong on the transaction, not promoted into the act
    # result as if the shim had reported them.  The raw gate_* names are
    # bridge internals that the view already strips; they are listed too so a
    # mixed-version bridge can never leak them into an act result either.
    "admission_open", "released_by",
    "gate_released", "gate_released_by", "gate_released_at",
})


def _act_advances_rewind(result: dict) -> bool:
    """An intercepted link or an unrelated HUD edit leaves the landing held."""
    receipt = result.get("transaction") or result
    if any(row.get("click_executed") is False or row.get("execution_applied") is False
           for row in (receipt, result)):
        return False
    if (receipt.get("resolved_as", result.get("resolved_as")) != "button"
            or receipt.get("interaction_type", result.get("interaction_type")) in ("choice", "topic")
            or receipt.get("story_entry") or result.get("story_entry")):
        return True
    # The final state read can replace _data while keeping the ordered
    # story sections. Compare only positions in the same shim stream.
    source = receipt.get("_applied_source_id") or result.get("_applied_source_id")
    boundary = receipt.get("_applied_source_seq") or result.get("_applied_source_seq")
    if not source or type(boundary) is not int:
        return False
    prefix = f"source:{source}:"
    def later(keys):
        for key in keys:
            if isinstance(key, str) and key.startswith(prefix):
                seq = key[len(prefix):].split(":", 1)[0]
                if seq.isdecimal() and int(seq) > boundary:
                    return True
        return False

    for shown in (result, result.get("wait") or {}):
        # Structured replies carry the delivered rows without a text render plan.
        for row in shown.get("_story_rows") or ():
            if is_story_progress(row) and later(row.get("_occurrence_ids") or (row.get("_occurrence_id"),)):
                return True
        for section in _story_render_sections(shown):
            if section.get("_story_progress") and later(section.get("occurrence_ids") or ()):
                return True
    return False


def _drop_unreachable_controls(result):
    from .presented_table import without_screen
    clean = without_screen(result)
    if "controls" in result:
        clean["controls"] = []
    _strip_live_surface(clean.get("_data") or {})
    clean.pop("pacing_guidance", None)
    result.clear()
    result.update(clean)


def _finish_stream_reply(ctx, result):
    """Distinguish a drain still owed from an already observed terminal stream."""
    if not isinstance(result, dict):
        return
    process = result.get("process") or getattr(ctx.client, "_stream_process", None)
    outage = (result.get("reason") == "bridge_unavailable" or result.get("_outage_reported")
              or result.get("observation_error") == "bridge_unreachable")
    drained = getattr(ctx.client, "_stream_closed_seen", False) is True
    if outage and drained and process in ("gone", "exiting"):
        # A transport failure cannot reopen the already closed stream.
        result.update(stream_closed=True, process=process)
        if result.get("reason") == "bridge_unavailable":
            result.update(reason="reservation_ended", error=_session_ended_text(process))
        result.pop("closure_note", None)
        result.pop("warning", None)
    if not (result.get("stream_closed") or result.get("closure_note")):
        return
    from .act_settle import strip_wait_again_notes
    strip_wait_again_notes(result)
    result.pop("story_continues", None)
    if result.get("stream_closed"):
        result["_ended_by"] = "game_ended"
        _drop_unreachable_controls(result)


def _reservation_ended_refusal(ctx: HandlerContext) -> dict:
    """An ended reservation has no live controls; say what is known about
    the process the same way wait did."""
    from .action_outcome import reservation_ended_refusal
    return reservation_ended_refusal(getattr(ctx.client, "_stream_process", None))


def _adopt_settle_render(result: dict, newer: dict, *, stale_scrape_risk: bool) -> None:
    """Adopt a settle pass's newer screen (one rule for every post-act pass)."""
    keep_story, previous_is_script_story = decide_settle_render_story_retention(
        result, newer, stale_scrape_risk=stale_scrape_risk
    )
    result["wait"] = newer
    _merge_newer_render(result, newer, keep_story=keep_story)
    result[_SCRIPT_STORY_MARKER] = bool(
        _rendered_has_script_story(newer)
        or (keep_story and previous_is_script_story)
    )


def _act_interrupt_requested(ctx: HandlerContext) -> bool:
    return bool(cancellation_requested() or ctx._presentation_lane_preempt.is_set()
                or (ctx.hooks.on_event and ctx.hooks.on_event([])))


def _stop_bridge_unreachable_act(ctx: HandlerContext, result: dict) -> bool:
    if getattr(ctx.client, "_bridge_up", True) is not False:
        return False
    transaction = result.get("transaction") or {}
    state = transaction.get("transaction_state", result.get("transaction_state"))
    from .action_outcome import action_delivery
    if action_delivery(result) == DELIVERY_NOT_SENT:
        # Never sent: the refusal's own "Did not act" is the
        # whole answer; there is no receipt to read back after a reconnect.
        return True
    # A pre-outage menu cannot authorize a fresh act. Keep story and
    # the receipt, never publish numbers from the disconnected screen.
    _drop_unreachable_controls(result)
    if state in {"applied", "settled", "failed", "rejected"}:
        result["observation_error"] = "bridge_unreachable"
        result["warning"] = (
            "The action receipt is known, but the bridge is unreachable. "
            "Call {} after it reconnects to read the game's next state; do not repeat the action."
        ).format(tool_ref("wait"))
        return True
    result["outcome_confirmed"] = False
    result["_bridge_unreachable"] = True
    result["warning"] = (
        "The bridge is unreachable; the action outcome is unconfirmed. "
        "Call {} after the bridge reconnects before acting again."
    ).format(tool_ref("wait"))
    return True


def _stop_failed_or_preempted_act(ctx: HandlerContext, result: dict) -> bool:
    if result.get("transaction_state") in {"failed", "rejected"}:
        return True
    if result.get("_interrupted") or _act_interrupt_requested(ctx):
        result["_interrupted"] = True
        return True
    if _stop_bridge_unreachable_act(ctx, result):
        return True
    nonce = result.get("action_nonce")
    probe = getattr(ctx.client, "action_transaction", None)
    if nonce and callable(probe):
        receipt = probe(nonce, timeout=1.0)
        if isinstance(receipt, dict) and receipt.get("transaction_state") in {"failed", "rejected"}:
            _merge_probed_transaction(result, receipt)
            result["ok"] = False
            result["error"] = receipt.get("error") or receipt.get("reason") or "Action failed"
            return True
    return _stop_bridge_unreachable_act(ctx, result)


def _settle_act_until_verdict(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    wait_result: dict,
    settle: _ActSettleObserver,
) -> dict:
    """Poll until the one settle policy says the act is done.

    This replaces the post-action min-wait timer and the story-entry drain's
    ad-hoc exits: nothing here decides on its own that an act has landed, it
    only feeds fresh renders to the verdict until one of the DONE rules holds,
    the story is handed back, or the caller's deadline expires.
    """
    current = wait_result
    if current.get("_interrupted"):
        result["_interrupted"] = True
        return current
    if _judge_act_settle(ctx, settle, current, params) != _ACT_SETTLE_CONTINUE:
        return current
    deadline = _act_settle_deadline(params)
    # The same quiet exit a caller's wait() has: the deadline is now the full
    # call budget, so silence must end the loop, not the budget.
    last_output = time.monotonic()
    while time.monotonic() < deadline:
        if _stop_failed_or_preempted_act(ctx, result):
            return current
        window = _STORY_READ.get()
        handback = window.deadline if window else last_output + WAIT_IDLE_SECONDS
        if time.monotonic() >= handback:
            break
        chunk = min(
            (
                _ACT_SETTLE_HANDBACK_POLL_CHUNK_SECONDS
                if settle.handback_clock_running
                else _ACT_SETTLE_POLL_CHUNK_SECONDS
            ),
            max(0.1, min(deadline, handback) - time.monotonic()),
        )
        if getattr(settle, "quiet_poll", False):
            # As in the drains: one quiet window decides, not a 5 s poll.
            chunk = min(chunk, _ACT_SETTLE_QUIET_SECONDS)
        handback_at = settle.story_handback_at
        if handback_at is not None:
            # Do not let a five-second poll overshoot the handback: the point
            # of the handback is a predictable return, not a rounded one.
            chunk = min(chunk, max(0.1, handback_at - time.monotonic()))
        followup_params = {
            "timeout": chunk,
            "_min_wait": 1,
        }
        if isinstance(params.get("_result_deadline"), (int, float)):
            followup_params["_result_deadline"] = deadline
        if "format" in params:
            followup_params["format"] = params["format"]
        if params.get("_ordinary_only"):
            followup_params["_ordinary_only"] = True
            if params.get("_ordinary_action_id") is not None:
                followup_params["_ordinary_action_id"] = params[
                    "_ordinary_action_id"]
        followup_result = handle_wait(ctx, followup_params)
        if followup_result.get("_interrupted"):
            _merge_newer_render(result, followup_result, keep_story=True)
            result["_interrupted"] = True
            return followup_result
        settle.note_transaction(
            _transaction_view(
                ((followup_result.get("_data") or {}).get("transaction"))
                or followup_result.get("transaction")
            )
        )
        meaningful = _meaningful_rendered_output(followup_result)
        settle.note_empty_probe(meaningful)
        adopted = meaningful and (
            _visible_output_signature(followup_result)
            != _visible_output_signature(current)
        )
        _merge_newer_render(result, followup_result, keep_story=True, adopt_state=adopted)
        if adopted:
            current = followup_result
        # Like wait(), only story is activity: a countdown or status row that
        # keeps changing must not hold the act to its budget, while a wait that
        # delivered narration counts even when it repeats the last line (a
        # same-signature result is absorbed, not promoted).
        story = followup_result.get("story")
        text = str(followup_result.get("text") or "").strip()
        if story or (text and text != "(no new events)"):
            last_output = time.monotonic()
        if _judge_act_settle(ctx, settle, current, params) != _ACT_SETTLE_CONTINUE:
            break
        # handle_wait can answer instantly on a quiet bridge; keep the loop
        # off a hot spin without extending the caller's budget.
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    return current


def _drain_story_entry_wait_after_action(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    wait_result: dict,
    settle: "_ActSettleObserver | None" = None,
) -> dict:
    """Keep story-entry button acts waiting across transition-only batches.

    Subordinate to the settle policy: when *settle* is supplied this loop stops
    the moment the verdict leaves CONTINUE, so its own idle/hard caps are a
    floor on how long it may run, never a reason to keep running.
    """
    if (
        not _button_action_is_story_entry(result)
        or wait_result.get("_interrupted")
        or not _rendered_has_story_text(wait_result)
        or wait_result.get("pending")
        or rendered_ended(wait_result)
    ):
        return wait_result

    deadline = _story_transition_drain_deadline(params, now=time.monotonic())
    idle_deadline = _story_transition_idle_deadline(params, deadline, now=time.monotonic())
    current = wait_result
    current_sig = _visible_output_signature(current)
    while time.monotonic() < deadline and time.monotonic() < idle_deadline:
        followup_params = _story_transition_wait_params(
            params,
            deadline,
            idle_deadline,
            now=time.monotonic(),
        )
        _clamp_chunk_to_handback(followup_params, settle, now=time.monotonic())
        followup_result = handle_wait(ctx, followup_params)
        if followup_result.get("_interrupted"):
            _merge_newer_render(result, followup_result, keep_story=True)
            result["_interrupted"] = True
            return followup_result
        followup_meaningful = _meaningful_rendered_output(followup_result)
        followup_actionable = bool(
            followup_result.get("pending")
            or followup_result.get("buttons")
            or rendered_ended(followup_result)
        )
        if followup_meaningful:
            followup_sig = _visible_output_signature(followup_result)
            adopted = followup_sig != current_sig
            _merge_newer_render(result, followup_result, keep_story=True, adopt_state=adopted)
            if adopted:
                current = followup_result
                current_sig = followup_sig
            if adopted or _STORY_READ.get() is not None:
                idle_deadline = _story_transition_idle_deadline(params, deadline, now=time.monotonic())
            if followup_actionable and not _rendered_has_story_text(followup_result):
                break
        if followup_actionable and not _rendered_has_story_text(followup_result):
            break
        if settle is not None:
            _judge_act_settle(ctx, settle, current, params)
            if settle.preempts:
                break
    return current


def _renpy_exception_anomaly(data: Any) -> dict | None:
    """Return a bridge anomaly when it looks like a Ren'Py exception."""
    if not isinstance(data, dict):
        return None
    anomaly = data.get("anomaly")
    if not isinstance(anomaly, dict) or anomaly.get("_resolved_at") is not None:
        return None
    kind = str(anomaly.get("kind") or anomaly.get("type") or "").lower()
    details = anomaly.get("details")
    details = details if isinstance(details, dict) else {}
    message = str(details.get("message") or anomaly.get("message") or anomaly.get("summary") or "").lower()
    if (
        kind == "renpy_exception"
        or "ren'py exception" in message
        or "renpy exception" in message
    ):
        return anomaly
    return None


def _append_renpy_exception_hint_on_failed_act(
    ctx: HandlerContext,
    result: dict,
    *,
    deadline: float | None = None,
) -> dict:
    """Annotate a failed act when the bridge reports a Ren'Py exception."""
    if _result_succeeded(result):
        return result

    anomaly = None
    for method_name in ("state", "status"):
        remaining = deadline - time.monotonic() if deadline is not None else 3.0
        if remaining <= 0:
            break
        method = getattr(ctx.client, method_name, None)
        if not callable(method):
            continue
        try:
            anomaly = _renpy_exception_anomaly(
                _call_with_timeout(method, min(3.0, remaining)) or {})
        except Exception:
            anomaly = None
        if anomaly:
            break
    if not anomaly:
        return result

    current_error = str(result.get("error") or "act failed")
    lowered = current_error.lower()
    if "ren'py exception" not in lowered and "renpy exception" not in lowered:
        message = str(
            anomaly.get("message")
            or anomaly.get("summary")
            or "Ren'Py exception reported by the bridge"
        ).strip()
        result["error"] = (
            f"{current_error} (Ren'Py exception detected: {message}. "
            "The game may be on the exception screen; inspect state/anomaly "
            "or reload/restart before retrying.)"
        )
    result["_renpy_exception_anomaly"] = anomaly
    return result


def _button_action_uses_wait_path(result: dict) -> bool:
    """Return True when a button is expected to enter story/script flow."""
    resolved_as = result.get("resolved_as", "choice")
    if resolved_as != "button":
        return True
    if result.get("wait_after_action"):
        return True
    if _button_action_is_screen_only(result):
        return False
    interaction_type = result.get("interaction_type", "")
    if interaction_type == "shop":
        return False
    if interaction_type not in ("nav", "info"):
        return True
    label = str(result.get("label") or result.get("matched") or "").strip().lower()
    # Main-menu entry points look like navigation, but they execute script and
    # should return the first story/choice instead of a transient screen state.
    return _button_action_is_story_entry(result)


def _button_action_is_screen_only(result: dict) -> bool:
    """Return True for buttons that only hide a screen/modal."""
    label = str(result.get("label") or result.get("matched") or "").strip().lower()
    screen = str(result.get("screen") or "").strip().lower()
    if screen == "map_display" and "close map" in label:
        return True
    action_names = result.get("action_names") or []
    action_strs = result.get("action_strs") or []
    if "Hide" in action_names:
        return True
    return any(str(action).startswith("Hide screen=") for action in action_strs)


_STORY_ENTRY_ACTIONS = frozenset({"Start", "FileLoad"})


# Shim refusals for a target that is not on the screen when the act runs.
# Prose fallback: receipts from older shims carry no reason.
_ACT_TARGET_MISSING_PROSE = {
    "no_matching_interaction": "No interaction matching",
    "no_active_choice_request": "No active choice request",
}


def _act_failure_reason_is(result: dict, *reasons: str) -> bool:
    """Did this failed act fail for one of the target-missing *reasons*?"""
    if not isinstance(result, dict) or result.get("_no_pending_at_act"):
        return False  # Already rewritten into the explicit did-not-act error.
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else {}
    reason = transaction.get("reason") or result.get("reason")
    if reason is not None:
        return reason in reasons
    error = str(result.get("error") or "")
    return any(_ACT_TARGET_MISSING_PROSE[name] in error for name in reasons)


def _transient_act_error(result: dict) -> bool:
    return _act_failure_reason_is(result, *_ACT_TARGET_MISSING_PROSE)


def _call_transactional_act(
    method: Callable,
    target: object,
    *,
    action_nonce: str | None = None,
    accept_timeout: float,
    deadline: float | None,
    invocation: dict | None = None,
    expected_snapshot: dict | None = None,
    expected_interaction: dict | None = None,
    expected_decision: dict | None = None,
    expected_epoch: tuple | None = None,
) -> dict:
    """Call ``BridgeClient.act_transaction`` with an absolute deadline."""
    kwargs: dict[str, Any] = {"accept_timeout": accept_timeout}
    if action_nonce is not None:
        kwargs["action_nonce"] = action_nonce
    if deadline is not None:
        kwargs["deadline"] = deadline
    if invocation:
        kwargs["invocation"] = invocation
    if expected_snapshot is not None:
        kwargs["expected_snapshot"] = expected_snapshot
    if expected_interaction is not None:
        kwargs["expected_interaction"] = expected_interaction
    if expected_decision is not None:
        kwargs["expected_decision"] = expected_decision
    if expected_epoch is not None:
        kwargs["expected_epoch"] = expected_epoch
    return method(target, **kwargs)


def _act_invocation_from_params(
    params: dict, attempt_kind: str = "initial",
) -> dict | None:
    """Return bounded diagnostic provenance supplied by an MCP server."""
    server_id = params.get("_mcp_server_instance_id")
    call_id = params.get("_mcp_call_id")
    if not isinstance(server_id, str) or not isinstance(call_id, str):
        return None
    server_id = server_id[:128]
    call_id = call_id[:128]
    if not server_id or not call_id:
        return None
    original_target = params.get(
        "_mcp_original_target", params.get("target"))
    if not isinstance(original_target, (str, int, float, bool, type(None))):
        original_target = repr(original_target)
    if isinstance(original_target, str):
        original_target = original_target[:512]
    return {
        "server_instance_id": server_id,
        "call_id": call_id,
        "original_target": original_target,
        "attempt_kind": attempt_kind,
    }


def _fail_act_with_no_pending(result: dict, target: object) -> dict:
    """Rewrite a failed act into an explicit did-not-act error."""
    failed = dict(result)
    failed["success"] = False
    failed["ok"] = False
    failed["_no_pending_at_act"] = True
    failed["_original_error"] = str(result.get("error", ""))
    # Dispatched: the shim ran the command and found nothing, so this stays
    # a failure rather than a pre-submission refusal (delivery stays "sent").
    failed["error"] = (
        "Did not act (target {!r}): no actionable choice or button was current "
        "when the command ran. Read state or call {} before choosing "
        "a current interaction.".format(target, tool_ref("wait"))
    )
    return failed


def _recover_failed_act_after_advance(
    ctx: HandlerContext,
    result: dict,
    pre_rendered: dict | None,
    pre_state_sig: tuple | None,
    params: dict,
) -> dict:
    """Return current output when a numbered act raced a scene advance.

    Only the numeric auto-advance race reaches here, with a refusal that was
    never sent (_recover_numeric_act_during_autoadvance). A shim failure is
    a failed transaction and stays the act's outcome.
    """
    if pre_state_sig is None or not result.get("_numeric_autoadvance_race"):
        return result
    error = str(result.get("error", ""))

    pre_visible_sig = _visible_output_signature(pre_rendered)
    state_result = None
    try:
        state_result = _wait_for_rendered_state_change(
            ctx,
            pre_state_sig,
            params,
            timeout=_remaining_act_result_timeout(params, 1.5),
            prefer_actionable=True,
            settle_delay=0.3,
        )
    except Exception:
        state_result = None

    # The state render can re-offer the ACTED request while it sits in the
    # bridge's auto-clear grace: one live run got its resolved 3-option
    # menu back with a pre-spend footer, retried "1", and the retry landed
    # on a different screen by index (2026-08-19). A recovered output whose
    # pending is the request this very act resolved is a stale echo, not a
    # decision — fall through to the wait branch, which verifies against
    # the bridge's active request and drains the real aftermath.
    acted_id = _pending_request_id(pre_rendered)
    if (
        state_result is not None
        and acted_id
        and _pending_id_from_data(state_result.get("_data")) == acted_id
    ):
        state_result = None

    state_changed = (
        state_result is not None
        and _visible_output_signature(state_result) != pre_visible_sig
    )
    state_recovery_available = (
        state_result is not None
        and state_changed
        and _meaningful_rendered_output(state_result)
    )

    try:
        timeout = int(params.get("timeout", 60))
    except Exception:
        timeout = 60
    wait_params = {
        # A changed state already proves the scene advanced. Spend only a
        # short pass draining its queued output; the state snapshot remains a
        # valid fallback. Returning it without this pass strands those events
        # in the ordinary stream, where the next act can inherit and replay
        # them (Echoes' terminal document duplication, 2026-08-22).
        "timeout": (
            1 if state_recovery_available
            else max(1, min(timeout, _TRANSIENT_ACT_RECOVERY_WAIT_CAP))
        ),
        "_min_wait": 0,
    }
    wait_params["timeout"] = _remaining_act_result_timeout(
        params, wait_params["timeout"])
    if wait_params["timeout"] <= 0:
        return result
    if "format" in params:
        wait_params["format"] = params["format"]
    # A failed act owns no story. Its scoped transaction can only replay the
    # failure envelope, while the scene output that raced it lives in the
    # ordinary stream (or under the preceding successful action).
    try:
        wait_result = handle_wait(ctx, wait_params)
    except Exception:
        wait_result = None

    wait_changed = (
        wait_result is not None
        and _visible_output_signature(wait_result) != pre_visible_sig
    )
    if (
        wait_result is not None
        and _meaningful_rendered_output(wait_result)
        and (wait_changed or _rendered_has_story_text(wait_result))
    ):
        recovered = dict(result)
        recovered["success"] = False
        recovered["ok"] = False
        recovered["error"] = str(error) + " The scene moved on; the current story or controls are attached. Read them before choosing again."
        recovered["_original_error"] = error
        recovered["_recovered_after_advance"] = True
        recovered["_recovery_source"] = "next_wait"
        recovered["wait"] = wait_result
        _merge_newer_render(recovered, wait_result, keep_story=False)
        return recovered

    # The wait consumed its events even when its render is not kept: a late
    # correction, gap, notice or ending row must still reach the agent.
    consumed_wait = wait_result if _consumed_delivery(wait_result, snapshots=False) else None
    if state_recovery_available:
        recovered = dict(result)
        recovered["success"] = False
        recovered["ok"] = False
        recovered["error"] = str(error) + " The scene moved on; the current story or controls are attached. Read them before choosing again."
        recovered["_original_error"] = error
        recovered["_recovered_after_advance"] = True
        recovered["_recovery_source"] = "current_state"
        recovered["wait"] = state_result
        _merge_newer_render(recovered, state_result, keep_story=False)
        if consumed_wait is not None:
            _merge_newer_render(recovered, consumed_wait, keep_story=True, adopt_state=False)
        return recovered

    if consumed_wait is not None:
        result = dict(result)
        _merge_newer_render(result, consumed_wait, keep_story=True, adopt_state=False)
    return result


def _retry_failed_act_after_resync(
    ctx: HandlerContext,
    result: dict,
    *,
    target: object,
    act_target: object,
    pre_rendered: dict | None,
    invocation: dict | None = None,
    deadline: float | None = None,
    expected_snapshot: dict | None = None,
    expected_interaction: dict | None = None,
    expected_decision: dict | None = None,
    expected_epoch: tuple | None = None,
) -> dict:
    """Retry a visible target once after resyncing a lost active choice menu."""
    if _result_succeeded(result):
        return result
    error = str(result.get("error", ""))
    original_nonce = result.get("action_nonce")
    if not _act_failure_reason_is(result, "no_active_choice_request"):
        return result
    if not _target_was_visible_before_act(target, pre_rendered):
        return result
    if deadline is not None and time.monotonic() >= deadline:
        return result

    resync_result = _run_resync_for_act_retry(ctx, deadline=deadline)
    if not _result_succeeded(resync_result):
        recovered = dict(result)
        recovered["_resync_failed"] = (
            resync_result.get("error")
            or resync_result.get("message")
            or "resync failed"
        )
        return recovered

    pending = getattr(ctx.client, "pending", None)
    if callable(pending):
        remaining = deadline - time.monotonic() if deadline is not None else 3.0
        if remaining <= 0:
            return result
        try:
            _call_with_timeout(pending, min(3.0, remaining))
        except Exception:
            pass

    if str(target).strip().isdigit():
        # A number can be retried only when the rendered controls still have
        # the same order and labels after resync.
        if deadline is not None and time.monotonic() >= deadline:
            return {**result, "_resync_failed": "result timeout expired"}
        with private_read(ctx.client):
            fresh = handle_state(ctx, {"_result_deadline": deadline, "_private_read": True,
                                       "brief": False, "_suppress_details": True})

        def controls(rendered):
            # Compare the same allocator's rows in every output format.
            # A resync may rotate the request id but never the visible numbers.
            from .format import PresentedSurface
            data = (rendered or {}).get("_data") or {}
            return PresentedSurface(data).rows

        before = controls(pre_rendered)
        if not before or before != controls(fresh):
            return {**result, "_resync_failed": "Action surface changed; inspect state before retrying"}

    try:
        remaining = (
            deadline - time.monotonic() if deadline is not None else 15.0
        )
        if remaining <= 0:
            recovered = dict(result)
            recovered["_resync_failed"] = "result timeout expired"
            return recovered
        retry = _call_transactional_act(
            ctx.client.act_transaction,
            act_target,
            expected_snapshot=expected_snapshot,
            expected_interaction=expected_interaction,
            expected_decision=expected_decision,
            expected_epoch=expected_epoch,
            accept_timeout=remaining,
            deadline=deadline,
            invocation={
                **(invocation or {}),
                "attempt_kind": "resync_retry",
            } if invocation else None,
        )
    except Exception as exc:
        recovered = dict(result)
        recovered["_resync_failed"] = str(exc)
        return recovered
    if _result_succeeded(retry):
        retry["_resynced_before_act"] = True
        retry.setdefault("_original_error", error)
        retry_nonce = retry.get("action_nonce")
        if original_nonce and retry_nonce and original_nonce != retry_nonce:
            retire_nonce = getattr(
                ctx.client, "_retire_auto_action_nonce", None)
            if callable(retire_nonce):
                retire_nonce(original_nonce, "resync_retry_replaced")
            retry["_recovered_from_action_nonce"] = original_nonce
    else:
        retry["_resync_retry_failed"] = True
    return retry


def _run_resync_for_act_retry(
    ctx: HandlerContext,
    *,
    deadline: float | None = None,
) -> dict:
    """Queue resync and require its post-boundary command_result before retrying."""
    after_seq = _client_event_counter(ctx.client, deadline=deadline)
    if deadline is not None and time.monotonic() >= deadline:
        return {"ok": False, "error": "result timeout expired"}
    nonce = "act-resync-" + uuid.uuid4().hex
    remaining = deadline - time.monotonic() if deadline is not None else 15.0
    if remaining <= 0:
        return {"ok": False, "error": "result timeout expired"}
    try:
        success, msg = ctx.client._send_command(
            "resync", None, nonce=nonce, timeout=min(15.0, remaining),
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not success:
        return {"ok": False, "error": msg}
    try:
        timeout = (
            max(0.0, min(3.0, deadline - time.monotonic()))
            if deadline is not None else 3.0
        )
        if timeout <= 0:
            return {"ok": False, "error": "result timeout expired"}
        resync_result = ctx.client._wait_command_result(
            "resync",
            timeout=timeout,
            after_seq=after_seq,
            match=lambda ev: ev.get("nonce") == nonce,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not isinstance(resync_result, dict):
        return {"ok": False, "error": "Timed out waiting for resync result"}
    return resync_result


def _client_event_counter(
    client: Any, *, deadline: float | None = None,
) -> int | None:
    """Return the bridge event counter used to reject stale command results."""
    get = getattr(client, "_get", None)
    if callable(get):
        remaining = deadline - time.monotonic() if deadline is not None else 2.0
        if remaining <= 0:
            return None
        try:
            code, state = get("/state", params={"transcript": "none"}, timeout=min(2.0, remaining))
            if code == 200 and isinstance(state, dict):
                return int(state.get("event_counter", 0) or 0)
        except Exception:
            pass
    state_fn = getattr(client, "state", None)
    if callable(state_fn):
        remaining = deadline - time.monotonic() if deadline is not None else 3.0
        if remaining <= 0:
            return None
        try:
            state = _call_with_timeout(state_fn, min(3.0, remaining)) or {}
            return int(state.get("event_counter", 0) or 0)
        except Exception:
            pass
    return None


def _state_signature(rendered: dict) -> tuple:
    """Compact signature for visible/actionable state changes."""
    return rendered_state_signature(rendered)


def _drop_nested_screen(result: dict) -> None:
    # Friendly JSON can otherwise promote the discarded menu from wait.
    if isinstance(result.get("wait"), dict):
        from .presented_table import without_screen
        result["wait"] = without_screen(result["wait"])


def _bind_returned_pending(
    ctx: HandlerContext,
    rendered: dict | None,
    *,
    deadline: float | None = None,
    acted_request_id: str | None = None,
) -> None:
    """Bind numeric acts to the pending request actually returned to caller."""
    screen_binding = rendered_binding(rendered)
    if (screen_binding is not None and screen_binding[0] is None
            and isinstance(screen_binding[2], dict)):
        # call-screen Return controls have no choice_request id. Their
        # concrete screen snapshot is the capability, and must replace the
        # preceding menu just as a named successor request would.
        set_binding(ctx.client, *screen_binding)
        mark_epoch(ctx.client)
        return
    if rendered_binding(rendered) is not None:
        mark_epoch(ctx.client)
    original_binding = (
        getattr(ctx.client, "last_request_id", None),
        getattr(ctx.client, "last_choices", None),
        getattr(ctx.client, "last_actionable_snapshot", None),
    )
    if (
        isinstance(rendered, dict)
        and rendered.get("_stale_pending_suppressed")
        and not _formatted_pending_labels(rendered)
    ):
        return
    visible_labels = _formatted_pending_labels(rendered)
    candidate = rendered
    seen: set[int] = set()
    bindings: list[tuple[str, dict, dict | None]] = []
    while isinstance(candidate, dict) and id(candidate) not in seen:
        seen.add(id(candidate))
        request_id = _pending_request_id(candidate)
        if request_id:
            data = candidate.get("_data") or {}
            raw = (
                data.get("_pending_raw")
                or candidate.get("_pending_raw")
                or data.get("pending")
                or {}
            )
            snapshot = (
                presentation_snapshot(data)
                or presentation_snapshot(candidate)
            )
            # Composed act results retain their earlier output at the outer
            # level and place a later settle/read in ``wait``. A slower path
            # can therefore expose the consumed request outside while the
            # successor menu the caller actually sees lives inside. Keep
            # walking and let the deepest rendered decision win.
            if (
                not isinstance(snapshot, dict)
                and bindings
                and bindings[-1][0] == request_id
            ):
                # Promotion layers may repeat the same request while omitting
                # private metadata. Preserve provenance only for that exact
                # request; a different deeper request must still fail closed.
                snapshot = bindings[-1][2]
            bindings.append((
                request_id,
                raw if isinstance(raw, dict) else {},
                snapshot if isinstance(snapshot, dict) else None,
            ))
        candidate = candidate.get("wait")
    # Long settle chains are not guaranteed to be chronologically nested:
    # promotion can put the newest decision at the response root while an
    # older diagnostic wait remains below it. Prefer provenance whose raw
    # labels exactly match the numbered menu the caller saw. Falling back to
    # the deepest binding preserves the conservative behavior for responses
    # that do not expose a comparable menu.
    matching_bindings = [
        item for item in bindings
        if visible_labels and _displayed_pending_labels(item[1]) == visible_labels
    ]
    binding = (
        matching_bindings[-1]
        if matching_bindings
        else (bindings[-1] if bindings else None)
    )
    consumed_request_id = (
        acted_request_id
        or getattr(ctx.client, "_acted_request_id", None)
    )
    if (
        binding is not None
        and consumed_request_id
        and binding[0] == consumed_request_id
        and (
            not visible_labels
            or _displayed_pending_labels(binding[1]) == visible_labels
        )
    ):
        # A successful choice consumes its request. Under load the composed
        # settle response can contain new story beside the bridge's cached
        # copy of that old menu. Never let the stale menu become the numeric
        # binding for the caller's next act: keep the story and require one
        # fresh observation to discover the real successor.
        _drop_nested_screen(rendered)
        rendered.pop("pending", None)
        rendered.pop("buttons", None)
        rendered.pop("_pending_raw", None)
        clear_presentation(rendered)
        data = rendered.get("_data")
        if isinstance(data, dict):
            data.pop("pending", None)
            data.pop("buttons", None)
            data.pop("_pending_raw", None)
            clear_presentation(data)
        transaction = rendered.get("transaction") or {}
        nonce = (
            transaction.get("action_nonce")
            if isinstance(transaction, dict) else None
        ) or rendered.get("action_nonce")
        continuation = _wait_ref(nonce)
        note_wait_again(rendered,
            "The choice resolved, but its successor menu is still settling. "
            f"Call {continuation} before acting again.", replace=True)
        rendered["_stale_pending_suppressed"] = True
        clear_binding(ctx.client, AWAITING_SUCCESSOR)
        return
    returned_snapshot = None
    if binding is None and not visible_labels:
        return
    if binding is not None:
        request_id, raw, snapshot = binding
        returned_snapshot = snapshot if isinstance(snapshot, dict) else None
        # Provenance belongs to this returned request. A prior request's
        # cached action identity must never fill a missing snapshot here.
        # Choices without a list keep the earlier ones.
        set_binding(ctx.client, request_id, [
            item.get("label", "") if isinstance(item, dict) else item
            for item in raw["choices"]
        ] if isinstance(raw.get("choices"), list) else KEEP_BINDING, returned_snapshot)

    # Some composed act responses promote only the formatted pending block:
    # their private raw metadata can still describe the consumed menu even
    # though the caller visibly received its successor. Repair only from
    # one atomic state read with the same visible answers and no unread
    # lead-up. Never publish the read itself as another observation.
    if visible_labels and (deadline is None or time.monotonic() < deadline):
        try:
            remaining = (
                3.0 if deadline is None else max(0.0, deadline - time.monotonic())
            )
            with private_read(ctx.client):
                live_state = _call_with_timeout(
                    ctx.client.state, min(3.0, remaining)
                ) or {}
        except Exception:
            live_state = {}
        if deadline is not None and time.monotonic() >= deadline:
            set_binding(ctx.client, *original_binding)
            return
        live_pending = (
            live_state.get("pending_request")
            or live_state.get("pending")
            or {}
        )
        if not isinstance(live_pending, dict):
            live_pending = {}
        live_choices = []
        for choice in live_pending.get("choices") or []:
            label = (
                choice.get("label") or choice.get("caption")
                if isinstance(choice, dict) else choice
            )
            if str(label or "").strip():
                live_choices.append(str(label).strip())
        live_snapshot = actionable_state_snapshot({
            "pending_request": live_pending,
            "game_state": live_state.get("game_state") or {},
        })
        live_labels = _displayed_pending_labels(live_pending)
        returned_labels = _displayed_pending_labels(raw) if binding is not None else []
        response_proves_stale_metadata = bool(
            returned_snapshot is not None
            and returned_labels
            and returned_labels != visible_labels
        )
        # Identical answers and unchanged HUD controls cannot identify
        # the question. Keep the returned request unless this is its own
        # resync or different visible answers prove the metadata stale.
        same_request = (binding is not None and
                        (raw.get("logical_request_id") or request_id) ==
                        (live_pending.get("logical_request_id") or live_pending.get("id")))
        # A native single-row menu can publish before the screen that
        # adds its other controls. Use the existing final read, never
        # granting numbers for a new occurrence or an unread lead-up.
        frame = live_state.get("game_state") or {}
        if (same_request and request_id == live_pending.get("id") == frame.get("choice_request_id")
                and len(visible_labels) == 1 and visible_labels == live_labels == returned_labels
                and raw.get("full_items") == live_pending.get("full_items")
                and not (rendered.get("error") or rendered.get("unread_story")
                         or rendered.get("timed_choice") or _rendered_game_controls(rendered))
                and _decision_prefix_delivered(ctx, live_state)):
            fresh = _build_decision_state_data(live_state)
            if _pending_id_from_data(fresh) == request_id and _rendered_game_controls({"_data": fresh}):
                newer = format_state_text(fresh, fmt=ctx.output_format, footer_only=True,
                                          anomalies=ctx.anomaly_visibility)
                if _formatted_pending_labels(newer) == visible_labels:
                    newer["_data"] = fresh
                    _merge_newer_render(rendered, newer, keep_story=True)
                    _adopt_live_decision(ctx, rendered, live_state, live_pending, live_choices, live_snapshot)
                    return
        if (visible_labels == live_labels
                and (response_proves_stale_metadata or
                     (same_request and actionable_snapshots_equivalent(returned_snapshot, live_snapshot)))
                and _decision_prefix_delivered(ctx, live_state)):
            if live_pending.get("id"):
                _adopt_live_decision(ctx, rendered, live_state, live_pending,
                                     live_choices, live_snapshot)
                return


def _adopt_live_decision(ctx, rendered, live_state, live_pending, live_choices, live_snapshot) -> None:
    """Bind a response to the live request one atomic /state read returned.

    The caller has proven that this read's request renders exactly the
    numbered labels the response shows.
    """
    set_binding(ctx.client, live_pending.get("id"), live_choices,
                live_snapshot if live_snapshot is not None else KEEP_BINDING)
    # Repair the response boundary too, not just the client's
    # cache. Downstream composition and diagnostics should see the
    # same request that supplied the visible numbered menu.
    live_data = _build_decision_state_data({
        "status": "waiting_for_input",
        "pending_request": live_pending,
        "game_state": live_state.get("game_state") or {},
        "screen": live_state.get("screen") or {},
        "decision": live_state.get("decision"),
    })
    rendered["_pending_raw"] = live_pending
    if live_snapshot is not None:
        copy_presentation(rendered, live_data)
    data = rendered.get("_data")
    if isinstance(data, dict):
        # This atomic state read supplied the exact request whose
        # labels were rendered. Its stats are authoritative too;
        # retaining an earlier transaction footer can otherwise
        # pair a fresh menu with pre-action values.
        _merge_decision_data(
            data,
            live_data,
            replace_pending=True,
            replace_footer=True,
        )


_UNNAMED_MENU_READ_MIN_SECONDS = 0.25


def _bind_unnamed_rendered_menu(ctx, rendered, params, *, expected_epoch=None) -> bool:
    """Name a numbered menu that a response rebuilt from live screen rows.

    A menu can change in place under the same request: a screen button
    re-renders it with different rows and the game publishes no new
    request. A read whose event window then holds only screen state rebuilds
    the menu from those rows (``id: ""``) with no request and no
    presentation, so its numbers grant nothing although the reply shows them.

    One atomic /state read settles it, but only for the publication the
    response rendered: the live game_state must be the same one (its
    sequence and request) the response's rows came from, under a request
    this client has not already answered, and its rows must project to the
    same numbered labels. Equal labels alone prove nothing: a looping menu
    can show the same labels under a newer request after story the reader
    has not seen. Then that read's request and presentation bind the
    response, as a state() call would bind them. Otherwise nothing changes
    and the publish step says the numbers need a fresh read.
    """
    visible = unbound_menu_labels(rendered)
    if not visible:
        return False
    data = rendered.get("_data") if isinstance(rendered.get("_data"), dict) else {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw") or {}
    rows_seq, rows_request = raw.get("_rows_seq"), raw.get("_rows_request_id")
    if type(rows_seq) is not int or not rows_request \
            or rows_request == getattr(ctx.client, "_acted_request_id", None):
        return False
    deadlines = [value for value in ((params or {}).get("_result_deadline"),
                                     (params or {}).get("_response_deadline"))
                 if isinstance(value, (int, float))]
    remaining = min(deadlines) - time.monotonic() if deadlines else 3.0
    if remaining < _UNNAMED_MENU_READ_MIN_SECONDS:
        return False
    try:
        live_state = _call_with_timeout(ctx.client.state, min(3.0, remaining)) or {}
        live_pending = live_state.get("pending_request") or live_state.get("pending") or {}
        game_state = live_state.get("game_state") or {}
        if (not isinstance(live_pending, dict) or not isinstance(game_state, dict)
                or live_pending.get("id") != rows_request
                or game_state.get("choice_request_id") != rows_request
                or game_state.get("_seq") != rows_seq):
            return False  # Not the publication the response rendered.
        projected = _pending_from_choice_interactions(game_state.get("interactions") or [])
        if _displayed_pending_labels(projected) != visible:
            return False
        live_snapshot = actionable_state_snapshot({"pending_request": live_pending,
                                                   "game_state": game_state})
        if live_snapshot is None:
            return False
        live_choices = [row["label"] for row in projected.get("choices") or ()
                        if not row.get("is_caption") and not row.get("is_disabled")]
        with ctx._presentation_owner_lock:
            # A takeover during the read owns the client's binding now.
            if expected_epoch is not None and expected_epoch != ctx._presentation_lane_epoch:
                return False
            _adopt_live_decision(ctx, rendered, live_state, live_pending, live_choices, live_snapshot)
            return True
    except Exception:
        # The read never moves the binding: an unbound response leaves it.
        return False


def decision_seq(result) -> int | None:
    """The bridge sequence of the decision a reply presents, when known."""
    if not isinstance(result, dict):
        return None
    raw = result.get("_pending_raw") or (result.get("_data") or {}).get("_pending_raw") or {}
    return raw.get("_seq") if isinstance(raw, dict) and type(raw.get("_seq")) is int else None


def _queued_row_invisible(event) -> bool:
    """A queued row the reader never sees (row_shown_in_story_order).

    An earlier decision is never invisible: it fences a later one.
    """
    return (isinstance(event, dict) and event.get("type") not in _DECISION_EVENT_TYPES
            and not row_shown_in_story_order(event))


def queued_rows_precede_decision(client, upper: int | None = None) -> bool:
    """Rows still queued for the next wait that a decision must not overtake.

    Only rows before the decision (bridge sequence below ``upper``) count; a
    row the game produced after it, such as narration pushed right after its
    menu, is later story. Without a known sequence every queued row counts.
    Invisible bookkeeping rows establish no order the reader can perceive.
    Shared by the act reply and the CLI, which then hand back to wait
    instead of offering the decision.
    """
    for event in getattr(client, "_prefetched_events", None) or ():
        if _queued_row_invisible(event):
            continue
        if (upper is not None and isinstance(event, dict)
                and int(event.get("_seq", 0) or 0) >= upper):
            continue
        return True
    return False


def _show_queued_story_before_decision(ctx, params, result):
    """Show the story queued before a live decision, or defer its timer.

    An action's settle can leave rows parked (fetched, not yet shown) while
    its reply presents the successor decision. The chronological prefix of
    those rows that are the game's own lines joins this reply by bridge
    sequence, before it is bound. The first visible row that cannot be shown
    here (an earlier undelivered decision, a notification, a stat or
    inventory change, screen text) ends the prefix: it and every later row
    stay queued, so nothing is shown ahead of a row it follows. Invisible
    bookkeeping rows stay queued without ending the prefix.
    Returns ``(result, earlier_rows_queued)``; the caller then withholds the
    decision (and never acknowledges its timer) until wait delivers them.
    """
    if not isinstance(result, dict) or not (
            isinstance(result.get("pending"), (dict, str)) and result.get("pending")
            or result.get("buttons") or isinstance(result.get("timed_choice"), dict)):
        return result, False
    held = list(getattr(ctx.client, "_prefetched_events", None) or ())
    if not held:
        return result, False
    upper = decision_seq(result)

    def seq_of(event):
        return int(event.get("_seq", 0) or 0) if isinstance(event, dict) else 0
    shown = []
    for event in sorted(held, key=seq_of):
        if _queued_row_invisible(event):
            continue
        if (not isinstance(event, dict) or event.get("type") not in ("narration", "dialogue")
                or (upper is not None and seq_of(event) >= upper)):
            break  # The prefix ends here; this row and all later ones stay queued.
        shown.append(event)
    if shown:
        kept = [event for event in held if not any(event is line for line in shown)]
        ActionDeliveryOwnership._retain_held_events(ctx.client, kept)
        record = getattr(ctx.client, "_record_delivered_action_events", None)
        if callable(record):
            record([(int(e.get("action_id", 0) or 0), int(e.get("_seq", 0) or 0)) for e in shown
                    if int(e.get("action_id", 0) or 0) > 0 and int(e.get("_seq", 0) or 0) > 0])
        shown.sort(key=lambda event: int(event.get("_seq", 0) or 0))
        data = build_wait_data(shown, None, False)
        queued = format_wait_text(data, fmt=(params or {}).get("format", ctx.output_format))
        queued["_data"] = data
        # The reply keeps its screen and decision; the parked lines join its
        # story by bridge sequence (the rule every settle pass uses).
        result = dict(result)
        _merge_newer_render(result, queued, keep_story=True, adopt_state=False)
    return result, queued_rows_precede_decision(ctx.client, upper)


def _story_window(ctx: HandlerContext) -> float | None:
    """The story window for this session's act()/wait() calls.

    The session's set_format value, then the operator's
    VNFLIGHT_STORY_WINDOW_SECONDS, then vnflight.json
    games.<id>.story_window_seconds, then a top-level story_window_seconds;
    None keeps the built-in default.
    """
    from .act_settle import clamp_story_window
    if getattr(ctx, "story_window", None) is not None:
        return ctx.story_window
    if os.environ.get("VNFLIGHT_STORY_WINDOW_SECONDS"):
        return None  # The module default already reflects it.
    for value in _configured_values(ctx, "story_window_seconds"):
        window = clamp_story_window(value)
        if window is not None:
            return window
    return None


def _configured_values(ctx: HandlerContext, key: str) -> list:
    """The game's own vnflight.json value for ``key``, then the top-level one."""
    try:
        config = getattr(ctx, "config", None)
        games_dir = getattr(ctx, "games_dir", None)
        if config is None:
            config = (_load_config(games_dir) if games_dir is not None else _load_config()) or {}
    except Exception:
        return []
    game = None
    try:
        client = ctx.client
        binding = client.credential.binding
        game = client.session_runtime.document["reservations"].get(binding.game_launch_id, {}).get("game_id")
    except Exception:
        pass
    # The reservation holds the lowercased canonical id; config keys keep
    # their own case.
    from .game_ids import game_identity_key
    games = config.get("games") or {}
    game_config = next((row for name, row in games.items() if isinstance(row, dict)
                        and game_identity_key(name) == game_identity_key(game)), {}) if game else {}
    return [game_config.get(key), config.get(key)]


def _clear_settling_warning_for_actionable_decision(result: dict) -> None:
    """Reconcile recovery guidance with a proven successor decision.

    A visible, provenance-checked menu proves what the next decision will be;
    it does not by itself prove that the bridge has reopened act admission.
    Keep explicit nonce guidance while the prior transaction still blocks, and
    clear it only once the receipt is terminal or admission is open.
    """
    warning = result.get("warning")
    recognized_warning = isinstance(warning, str) and warning.startswith((
        "The action was accepted, but its result is still settling.",
        "Available output is shown.",
        "The choice resolved, but its successor menu is still settling.",
        "The successor menu is visible, but the prior action is still settling.",
    ))
    transaction = result.get("transaction")
    if isinstance(transaction, dict):
        transaction["successor_actionable"] = True
        if (
            transaction.get("transaction_state")
            not in {"settled", "failed", "rejected"}
            and not transaction.get("admission_open")
        ):
            nonce = transaction.get("action_nonce") or result.get("action_nonce")
            if nonce or not recognized_warning:
                result["warning"] = (
                    "The successor menu is visible, but the prior action is "
                    "still settling. "
                    f'Call {_wait_ref(nonce)} before acting again.'
                )
            result.pop("_stale_pending_suppressed", None)
            return
    if recognized_warning:
        result.pop("warning", None)
    result.pop("_stale_pending_suppressed", None)


def finalize_act_presentation(
    result: dict, *, actionable_decision: bool,
) -> dict:
    """Apply every receipt-wording rule an act result is subject to, once.

    The three passes are order-dependent and were previously spelled inline at
    the end of ``handle_act``:

    1. A proven successor decision reconciles (or re-words) the settling
       warning, and stamps ``successor_actionable`` on the transaction.
    2. Whatever warning survives, a still-blocking transaction must name the
       repeatable wait — but only if step 1 did not already name one, which is
       why recovery guidance runs second and checks for ``wait(`` in the text.
    3. Terminal failure overrides the optimistic admission wording last, so a
       failed receipt cannot keep claiming ``ok``/``submitted``/``pending``
       under a settling warning written by the earlier passes.

    The wait path's own receipt pass (``_ensure_empty_scoped_wait_receipt``)
    is deliberately NOT folded in: it is gated on an explicit
    ``action_nonce`` wait parameter that an act result does not carry, so
    running it here would add wording act results have never had.  ``_mark_act_result_timeout`` stays where it is for the
    same reason: it runs before the deferred-resolution hook, which may
    replace the result dict this pass would then be shaping.
    """
    if actionable_decision and result.get("_ended_by") != "story_window" and _successor_shown(result):
        _clear_settling_warning_for_actionable_decision(result)
    # Before the recovery guidance, exactly like the settle layer's own
    # hand-back: naming wait() here is what suppresses the redundant second
    # "call wait(...)" sentence, and both paths must read identically.
    _mark_story_only_act_result_continues(result)
    _ensure_transaction_recovery_guidance(result)
    _normalize_terminal_act_result(result)
    transaction = result.get("transaction") or {}
    state = transaction.get("transaction_state", result.get("transaction_state"))
    from .action_outcome import action_outcome, action_recovery
    recoverable = action_recovery(result) != "state"
    # A refused act carries its predecessor's transaction for recovery; its
    # own error already names that wait. It submitted nothing of its own.
    not_submitted = bool(result.get("_act_not_submitted") or result.get("action_submitted") is False)
    if recoverable and state in {"accepted", "acceptance_unknown"} and not not_submitted:
        result["outcome_confirmed"] = False
        nonce = transaction.get("action_nonce") or result.get("action_nonce")
        result["warning"] = _unconfirmed_submission_warning(nonce)
    if recoverable and result.get("_bridge_unreachable") and state not in {"applied", "settled", "failed", "rejected"}:
        # Observation failed, not necessarily execution. Keep the transaction
        # and its nonce intact so recovery observes it instead of resubmitting.
        result["ok"] = False
        result["success"] = False
        result["outcome_confirmed"] = False
        nonce = transaction.get("action_nonce") or result.get("action_nonce")
        continuation = _wait_ref(nonce)
        result["warning"] = (
            "The bridge is unreachable; the action outcome is unconfirmed. "
            f"Call {continuation} after the bridge reconnects before acting again."
        )
    _surface_external_link_uncertainty(result)
    result["action_outcome"] = action_outcome(result)
    return result


def _unconfirmed_submission_warning(nonce) -> str:
    return ("The action was submitted, but execution is not confirmed. "
            "Call {} before acting again.".format(_wait_ref(nonce)))


def _drain_stale_pending_followup(
    ctx: HandlerContext,
    rendered: dict | None,
    params: dict,
    *,
    timeout: float,
) -> dict | None:
    """Use the shared client drain for post-button stale pending recovery."""
    data = (rendered or {}).get("_data") or {}
    raw = data.get("_pending_raw") or {}
    if not raw:
        return None
    if not hasattr(ctx.client, "poll") or not hasattr(ctx.client, "pending"):
        return None

    old_id = raw.get("id")
    try:
        fresh = drain_stale_pending_request(
            ctx.client,
            raw,
            timeout=max(0.0, timeout),
        )
    except Exception:
        return None
    fresh_id = fresh.get("id") if isinstance(fresh, dict) else None
    if not fresh_id or fresh_id == old_id:
        return None
    try:
        ctx.client._remember_pending(fresh)
    except Exception:
        pass

    wait_params = {
        "timeout": max(0.1, min(timeout, 2.0)),
        "_min_wait": 0,
    }
    if "format" in params:
        wait_params["format"] = params["format"]
    try:
        return handle_wait(ctx, wait_params)
    except Exception:
        return None


def _drain_same_pending_after_choice(
    ctx: HandlerContext,
    rendered: dict | None,
    params: dict,
    *,
    timeout: float,
) -> dict | None:
    """Wait for a successful choice act to consume its pre-action pending.

    Some games queue ChoiceReturn handling one interaction tick later than the
    command_result.  The normal wait path can then observe the same pending id
    twice and treat it as an intentional same-id menu.  This stricter drain is
    only used for a no-story, same-pending choice shell after the normal
    follow-up already had a chance to replace it.
    """
    data = (rendered or {}).get("_data") or {}
    raw = data.get("_pending_raw") or {}
    if not raw:
        return None
    if not hasattr(ctx.client, "poll") or not hasattr(ctx.client, "pending"):
        return None

    old_id = raw.get("id")
    try:
        fresh = drain_stale_pending_request(
            ctx.client,
            raw,
            timeout=max(0.0, timeout),
            poll_interval=0.5,
        )
    except Exception:
        return None
    fresh_id = fresh.get("id") if isinstance(fresh, dict) else None
    if not fresh_id or fresh_id == old_id:
        return None
    try:
        ctx.client._remember_pending(fresh)
    except Exception:
        pass

    wait_params = {
        "timeout": max(0.1, min(timeout, 2.0)),
        "_min_wait": 0,
    }
    if "format" in params:
        wait_params["format"] = params["format"]
    try:
        return handle_wait(ctx, wait_params)
    except Exception:
        return None


@presentation_wait
def _probe_act_resolution(
    ctx: HandlerContext,
    result: dict,
    *,
    timeout: float = _ACT_APPLY_PROBE_SECONDS,
) -> dict:
    """Briefly wait for the shim's resolution of an accepted transaction.

    The acknowledgment intentionally carries no ``resolved_as`` (spec criterion
    8) because the bridge has only queued the command.  Post-act routing needs
    it, and the shim normally consumes the command on its very next poll, so a
    short bounded peek keeps fast interactions behaviorally identical to the
    pre-transactional flow (criterion 4).  A genuinely slow apply falls through
    to _predicted_act_resolution() instead of blocking — that slow case is the
    whole point of the transaction.  Peeking never acknowledges, so no story
    output is consumed here.
    """
    nonce = result.get("action_nonce")
    probe = getattr(ctx.client, "action_transaction", None)
    if not nonce or not callable(probe):
        return result
    timeout = max(0.0, timeout)
    if timeout <= 0:
        return result
    deadline = time.monotonic() + timeout
    while True:
        if _act_interrupt_requested(ctx):
            result["_interrupted"] = True
            return result
        transaction = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        try:
            # The GET's read timeout is the REMAINING BUDGET, not the poll
            # interval.  Capping it at _ACT_APPLY_PROBE_POLL_SECONDS made the
            # deadline term dead code and every probe request a 100 ms one:
            # under any real bridge latency the peek always timed out, so
            # settle routing silently fell through to the prediction path on
            # every act.  The poll constant governs the SLEEP between
            # attempts (below), nothing else.
            transaction = probe(
                nonce,
                timeout=remaining,
            )
        except Exception:
            return result
        if _act_interrupt_requested(ctx):
            result["_interrupted"] = True
            return result
        if isinstance(transaction, dict):
            state = transaction.get("transaction_state")
            if state in {"applied", "settled", "failed", "rejected"}:
                if transaction.get("operation") == "drag":
                    result["transaction"] = _transaction_view(transaction)
                    for key in set(_TRANSACTION_RESULT_RECOVERY_KEYS) | {"settled_by", "ok", "success"}:
                        if key in transaction:
                            result[key] = transaction[key]
                    return result
                result["transaction_state"] = state
                # Everything that is not transaction bookkeeping is the shim's
                # resolution metadata (resolved_as, interaction_type, screen,
                # action_names, ...) that post-act routing reads.
                for key, value in transaction.items():
                    if key in _TRANSACTION_BOOKKEEPING_KEYS:
                        continue
                    result[key] = value
                return result
        if time.monotonic() >= deadline:
            return result
        time.sleep(_ACT_APPLY_PROBE_POLL_SECONDS)


def _predicted_act_resolution(
    rendered: dict | None,
    act_target: int | str | None,
) -> str:
    """Predict ``resolved_as`` for an accepted-but-unresolved transaction.

    A transactional acknowledgment carries ``submitted_target`` but never
    ``resolved_as`` (spec criterion 8) — the shim has not consumed the command
    yet.  Post-act routing (choice settle vs. screen-state settle) used to read
    the shim's answer, so fall back to what the caller had rendered when it
    picked the target.  Ambiguity resolves to "choice", matching the legacy
    ``result.get("resolved_as", "choice")`` default.
    """
    data = (rendered or {}).get("_data") or {}
    if isinstance(act_target, int):
        if _choice_label_for_rendered_index(rendered, act_target):
            return "choice"
        if _button_label_for_rendered_index(rendered, act_target):
            return "button"
        return "choice"
    label = str(act_target or "").strip().lower()
    if not label:
        return "choice"
    pending = data.get("pending") or {}
    for choice in pending.get("choices") or []:
        if (
            isinstance(choice, dict)
            and str(choice.get("label", "")).strip().lower() == label
        ):
            return "choice"
    for button in data.get("buttons") or []:
        if (
            isinstance(button, dict)
            and str(button.get("label", "")).strip().lower() == label
        ):
            return "button"
    return "choice"


@presentation_wait
def _wait_for_rendered_state_change(
    ctx: HandlerContext,
    pre_state_sig: tuple | None,
    params: dict,
    timeout: float = 3.0,
    prefer_actionable: bool = False,
    settle_delay: float = 0.6,
    navigation_nonce: str | None = None,
) -> dict:
    """Poll state until rendered output changes and briefly stops changing."""
    # Settlement needs the full rendered decision surface and complete
    # structured ``_data``, but not the diagnostic stats/inventory expansion.
    # Promoting that expansion into act() made screen-only controls (map
    # selections, routing previews, shops) dump it again on every click.
    state_params = {"brief": False, "_suppress_details": True}
    result_deadline = params.get("_result_deadline")
    if isinstance(result_deadline, (int, float)):
        state_params["_result_deadline"] = result_deadline
    if "format" in params:
        state_params["format"] = params["format"]

    last_error = None
    navigation_completed = False
    was_interrupted = False

    def interrupted():
        nonlocal was_interrupted
        was_interrupted = was_interrupted or _act_interrupt_requested(ctx)
        return was_interrupted

    def fetch_state() -> dict | None:
        nonlocal last_error, navigation_completed
        if (
            isinstance(result_deadline, (int, float))
            and time.monotonic() >= float(result_deadline)
        ):
            return None
        try:
            if navigation_nonce and not navigation_completed:
                probe = getattr(ctx.client, "action_transaction", None)
                if callable(probe):
                    try:
                        receipt = probe(navigation_nonce, timeout=min(1.0,
                            max(0.01, float(result_deadline) - time.monotonic()))
                            if isinstance(result_deadline, (int, float)) else 1.0)
                        navigation_completed = (navigation_receipt_completed(receipt)
                            or _click_render_receipt_completed(receipt))
                    except Exception:
                        pass
            fresh = handle_state(ctx, state_params)
            if (
                isinstance(result_deadline, (int, float))
                and time.monotonic() >= float(result_deadline)
                and (fresh.get("_data") or {}).get("status") == "unknown"
            ):
                return None
            return fresh
        except Exception as exc:
            last_error = exc
            return None

    state_result = wait_for_stable_change(
        fetch=fetch_state,
        signature=lambda value: (_state_signature(value), navigation_completed),
        initial_signature=(pre_state_sig, False),
        timeout=timeout,
        settle_delay=settle_delay,
        poll_interval=0.3,
        accept=lambda value: not _rendered_text_follows(ctx.client, value)
        and (not prefer_actionable or _has_actionable_rendered_state(value)),
        interrupted=interrupted,
    )
    if was_interrupted or _act_interrupt_requested(ctx):
        return dict(state_result or {}, _interrupted=True)
    if state_result is not None:
        return state_result
    if last_error is not None:
        raise last_error
    if (
        isinstance(result_deadline, (int, float))
        and time.monotonic() >= float(result_deadline)
    ):
        return {}
    return handle_state(ctx, state_params)


def _settle_state_after_screen_action(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    *,
    pre_state_sig: tuple | None,
    pre_was_button_only: bool,
    pre_surface_sig: tuple | None = None,
) -> None:
    """Poll rendered state after a screen-only button action."""
    state_result = _wait_for_rendered_state_change(
        ctx,
        pre_state_sig,
        params,
        timeout=_remaining_act_result_timeout(params),
        # The same-label successor may carry a new binding after intentional
        # hover. Only a settled bridge observation can end this poll unchanged.
        navigation_nonce=result.get("action_nonce"),
    )
    if state_result.get("_interrupted"):
        result["_interrupted"] = True
        return
    if pre_was_button_only and (state_result.get("_data") or {}).get("pending"):
        # Modal/screen transitions can briefly expose stale underlay choices
        # after the overlay closes; one extra settle pass catches replacement.
        settled_result = _wait_for_rendered_state_change(
            ctx,
            _state_signature(state_result),
            params,
            timeout=_remaining_act_result_timeout(params, 2.5),
            prefer_actionable=True,
        )
        if _state_signature(settled_result) != _state_signature(state_result):
            state_result = settled_result
    result["wait"] = state_result
    _merge_newer_render(result, state_result, keep_story=False)
    nonce = result.get("action_nonce")
    discard = getattr(ctx.client, "discard_rendered_action_transaction", None)
    if nonce and callable(discard):
        timeout = _remaining_act_result_timeout(params, 1.5)
        try:
            receipt = discard(
                nonce,
                action_id=result.get("action_id"),
                timeout=timeout,
            )
        except Exception:
            receipt = None
        transaction = getattr(receipt, "transaction", None)
        semantic_events = list(getattr(receipt, "events", None) or [])
        if semantic_events:
            semantic_output = format_wait_text(
                build_wait_data(semantic_events, None, False),
                fmt=params.get("format", ctx.output_format),
            )
            if semantic_output.get("status"):
                result["status"] = _merge_status_output(
                    result.get("status"), semantic_output["status"])
            # Preserve occurrence positions when retiring a screen action;
            # flattening to prose loses whether a toast preceded the click.
            sections = _merge_followup_story_sections(
                _complete_story_sections(result), _complete_story_sections(semantic_output))
            if sections:
                result[_STORY_RENDER_SECTIONS_KEY] = sections
                result["text"] = "\n".join(row["text"] for row in sections if row["channel"] == "text")
            if semantic_output.get("story"):
                result["_story_rows"] = merge_story_rows(
                    result.get("_story_rows", result.get("story")) or [],
                    semantic_output.get("_story_rows", semantic_output["story"]))
                result["story"] = public_story_rows(result["_story_rows"])
            result.update(_merged_occurrences(result, semantic_output))
            # Gap markers and late results are consumed deliveries too.
            _carry_delivery_gaps(result, semantic_output)
            _set_command_results(result, _merged_command_results(result, semantic_output))
        if isinstance(transaction, dict):
            # The bridge no longer knows the nonce (404): the client reports
            # that as an unavailable result, not as a refusal.
            cleanup_lost = (
                transaction.get("transaction_state") == "acceptance_unknown"
                and transaction.get("reason") == "result_unavailable"
            )
            if cleanup_lost and _screen_action_landed(result, pre_surface_sig, state_result):
                # A restart/prune can lose only the cleanup receipt of an
                # action proven to have landed; it must not reverse that.
                # Without the proof the lost receipt stays unconfirmed.
                local_transaction = result.get("transaction")
                if isinstance(local_transaction, dict):
                    local_transaction = dict(local_transaction)
                else:
                    local_transaction = _transaction_from_result(result)
                local_transaction.update({
                    "action_nonce": nonce,
                    "transaction_state": "settled",
                    "pending": False,
                    "settled_by": "rendered_state_local_retirement",
                })
                for key in ("reason", "error", "admission_pending"):
                    local_transaction.pop(key, None)
                _apply_transaction_to_output(result, local_transaction)
                if isinstance(result.get("pending"), bool):
                    result["pending"] = False
                result["_screen_action_retirement_warning"] = (
                    "The rendered action succeeded, but its transaction "
                    "receipt was no longer available during cleanup."
                )
            elif cleanup_lost or transaction.get("transaction_state") in {
                "settled", "failed", "rejected",
            }:
                _merge_probed_transaction(result, transaction)


def _screen_action_landed(result: dict, pre_surface_sig: tuple | None, state_result: dict) -> bool:
    """Evidence that a screen action ran when its receipt is gone: its own
    transaction was already applied or settled, or the action surface moved
    (_action_surface_changed, the same rule as act-settle's E4)."""
    from .action_outcome import outcome_evidence
    if outcome_evidence(result).state in {"applied", "settled"}:
        return True
    return _action_surface_changed(state_result, pre_surface_sig)


def _settle_wait_after_action(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    *,
    button_context: bool,
    pre_state_sig: tuple | None,
    pre_rendered: dict | None,
    pre_visible_sig: tuple | None,
    pre_pending_id: str | None,
    pre_was_button_only: bool,
    acted_request_id: str | None = None,
    pre_act_seq: int | None = None,
) -> None:
    """Wait after an action and replace stale rendered output when needed."""
    issued_at, act_deadline, handback_seconds, wait_params = build_initial_action_wait_plan(
        params,
        remaining_timeout=_remaining_act_result_timeout(params),
        story_window_setting=_story_window(ctx),
        acted_request_id=acted_request_id,
        pre_pending_id=pre_pending_id,
        now=time.monotonic(),
        handback_seconds_fn=story_handback_seconds,
    )

    wait_result = handle_wait(ctx, wait_params)
    if wait_result.get("_interrupted") or _stop_failed_or_preempted_act(ctx, result):
        _merge_newer_render(result, wait_result, keep_story=True)
        return
    result["wait"] = wait_result
    _merge_newer_render(result, wait_result, keep_story=False)
    scoped_transaction = _transaction_view(
        ((wait_result.get("_data") or {}).get("transaction"))
        or wait_result.get("transaction")
    )
    if scoped_transaction:
        _merge_probed_transaction(result, scoped_transaction)

    outcome, drain_params = classify_scoped_wait_outcome(
        result=result,
        wait_result=wait_result,
        scoped_transaction=scoped_transaction,
        params=params,
        acted_request_id=acted_request_id,
        text_follows=_rendered_text_follows(ctx.client, wait_result, time.monotonic()),
    )
    if outcome == "queued_only":
        return
    if outcome == "image_click_check":
        if _act_interrupt_requested(ctx):
            result["_interrupted"] = True
            return
        grace = _remaining_story_pause(params)
        if grace > 0.1:
            probe = handle_wait(
                ctx,
                {
                    "timeout": grace,
                    "_result_deadline": act_deadline,
                    "_ordinary_only": True,
                    "_ordinary_action_id": (scoped_transaction or {}).get("action_id"),
                    "format": params.get("format", ctx.output_format),
                },
            )
            _merge_newer_render(
                result, probe, keep_story=True, adopt_state=not probe.get("error")
            )
            if probe.get("_interrupted") or probe.get("error"):
                if probe.get("_interrupted"):
                    result["_interrupted"] = True
                return
            wait_result = probe
        if _before_first_line(wait_result):
            note_wait_again(result, act_story_handback_hint())
            return
        outcome, drain_params = classify_scoped_wait_outcome(
            result=result,
            wait_result=wait_result,
            scoped_transaction=scoped_transaction,
            params=params,
            acted_request_id=acted_request_id,
            text_follows=_rendered_text_follows(ctx.client, wait_result, time.monotonic()),
        )
    if outcome == "completed_button":
        return
    if outcome == "ended_choice_needs_wait":
        note_wait_again(
            result,
            "The choice was taken. Call {} for the game's next screen.".format(
                tool_ref("wait")
            ),
        )
        return
    if outcome == "story_continues_handback":
        _mark_act_story_continues(result)
        result.pop("pending", None)
        result.pop("_pending_raw", None)
        clear_presentation(result)
        data = result.get("_data")
        if isinstance(data, dict):
            data.pop("pending", None)
            data.pop("_pending_raw", None)
            clear_presentation(data)
        return

    if drain_params is None:
        drain_params = params
    settle = _ActSettleObserver(
        ctx,
        pre_surface_sig=(
            rendered_action_surface_signature(pre_rendered)
            if pre_rendered is not None
            else None
        ),
        story_entry=_button_action_is_story_entry(result),
        rescrape_expected=bool(result.get("wait_after_action")),
        acted_request_id=acted_request_id,
        pre_pending_id=pre_pending_id,
        pre_act_seq=pre_act_seq,
        allow_empty_probe=bool(drain_params.get("_allow_empty_story_tail")),
        allow_derived_terminal=bool(drain_params.get("_allow_derived_terminal_tail")),
        issued_at=issued_at,
        handback_seconds=handback_seconds,
        pre_rendered=pre_rendered,
    )
    settle.note_transaction(scoped_transaction)
    _judge_act_settle(ctx, settle, wait_result, drain_params)
    if not settle.preempts:
        wait_result = _drain_story_entry_wait_after_action(
            ctx, result, drain_params, wait_result, settle
        )
        _judge_act_settle(ctx, settle, wait_result, drain_params)
    if not settle.preempts:
        wait_result = _drain_story_gap_after_choice_action(
            ctx, result, drain_params, wait_result, settle
        )
    wait_result = _settle_act_until_verdict(ctx, result, drain_params, wait_result, settle)
    if (
        result.get("transaction_state") in {"failed", "rejected"}
        or result.get("_bridge_unreachable")
    ):
        _merge_newer_render(result, wait_result, keep_story=True)
        return
    if wait_result.get("_interrupted") or _act_interrupt_requested(ctx):
        _merge_newer_render(result, wait_result, keep_story=True)
        result["_interrupted"] = True
        return

    def _classify_followups(current_wait: dict) -> Any:
        return classify_post_verdict_followups(
            result=result,
            wait_result=current_wait,
            scoped_transaction=scoped_transaction,
            button_context=button_context,
            pre_state_sig=pre_state_sig,
            pre_rendered=pre_rendered,
            pre_visible_sig=pre_visible_sig,
            pre_pending_id=pre_pending_id,
            acted_request_id=acted_request_id,
            act_deadline=act_deadline,
            story_handback=settle.story_handback,
            settle_positive=settle.positive,
            pre_game_menu=settle.pre_game_menu,
        )

    plan = _classify_followups(wait_result)
    if plan.story_handback_mode == "story_window":
        result["_ended_by"] = "story_window"
    elif plan.story_handback_mode == "story_continues":
        _mark_act_story_continues(result)

    if plan.repeats_pre_action_screen:
        followup_timeout = _remaining_act_result_timeout(
            params, clamp_followup_timeout(params, 8.0)
        )
        followup_params: dict[str, Any] = {"timeout": followup_timeout, "_min_wait": 1}
        if isinstance(params.get("_result_deadline"), (int, float)):
            followup_params["_result_deadline"] = params["_result_deadline"]
        if "format" in params:
            followup_params["format"] = params["format"]
        followup_result = handle_wait(ctx, followup_params)
        if followup_result.get("_interrupted") or _stop_failed_or_preempted_act(ctx, result):
            _merge_newer_render(result, followup_result, keep_story=True)
            return
        adopted = bool(
            _meaningful_rendered_output(followup_result)
            and _visible_output_signature(followup_result) != pre_visible_sig
        )
        _merge_newer_render(result, followup_result, keep_story=True, adopt_state=adopted)
        if adopted:
            wait_result = followup_result
            plan = _classify_followups(wait_result)

    if plan.empty_pending_after_choice and (
        not plan.empty_pending_reserve
        or act_deadline - time.monotonic() > plan.empty_pending_reserve
    ):
        followup_timeout = _remaining_act_result_timeout(
            params, clamp_followup_timeout(params, 30.0)
        )
        followup_params = {"timeout": followup_timeout, "_min_wait": 1}
        if isinstance(params.get("_result_deadline"), (int, float)):
            followup_params["_result_deadline"] = (
                params["_result_deadline"] - plan.empty_pending_reserve
            )
        if "format" in params:
            followup_params["format"] = params["format"]
        followup_result = handle_wait(ctx, followup_params)
        if followup_result.get("_interrupted") or _stop_failed_or_preempted_act(ctx, result):
            _merge_newer_render(result, followup_result, keep_story=True)
            return
        followup_pending_id = _pending_request_id(followup_result)
        adopted = bool(
            _meaningful_rendered_output(followup_result)
            and (
                _rendered_has_story_text(followup_result)
                or followup_pending_id != plan.wait_pending_id
                or _visible_output_signature(followup_result)
                != _visible_output_signature(wait_result)
            )
        )
        _merge_newer_render(result, followup_result, keep_story=True, adopt_state=adopted)
        if adopted:
            wait_result = followup_result
            plan = _classify_followups(wait_result)

    if plan.same_pending_after_choice_no_story:
        drain_timeout = _remaining_act_result_timeout(
            params, clamp_followup_timeout(params, 12.0)
        )
        drained_result = _drain_same_pending_after_choice(
            ctx, wait_result, params, timeout=drain_timeout
        )
        drained_pending_id = _pending_request_id(drained_result)
        adopted = bool(
            drained_result is not None
            and _meaningful_rendered_output(drained_result)
            and (
                _rendered_has_story_text(drained_result)
                or (drained_pending_id and drained_pending_id != plan.wait_pending_id)
                or _visible_output_signature(drained_result)
                != _visible_output_signature(wait_result)
            )
        )
        _merge_newer_render(result, drained_result, keep_story=True, adopt_state=adopted)
        if adopted:
            assert drained_result is not None
            wait_result = drained_result
            plan = _classify_followups(wait_result)

    wait_pending_id = plan.wait_pending_id
    if plan.needs_button_state_probe:
        state_result = _wait_for_rendered_state_change(
            ctx,
            pre_state_sig,
            params,
            timeout=_remaining_act_result_timeout(params, 6.0),
            prefer_actionable=True,
        )
        if should_adopt_button_probe_render(
            state_result,
            wait_result=wait_result,
            pre_rendered=pre_rendered,
            pre_surface_left=settle.pre_surface_left,
        ):
            _adopt_settle_render(
                result, state_result, stale_scrape_risk=plan.stale_scrape_risk
            )
        followup_candidate = result.get("wait") or wait_result
        followup_pending_id = _pending_request_id(followup_candidate)
        stale_shell_resolved_by_wait = (
            plan.wait_has_stale_button_shell
            and plan.wait_has_changed_buttons_after_button
            and not wait_pending_id
            and not plan.button_map_transition
        )
        stale_pending_ids = {
            pid for pid in (pre_pending_id, wait_pending_id) if pid
        }
        if (
            (pre_was_button_only or plan.button_map_transition)
            and (
                plan.wait_has_stale_button_shell
                or plan.wait_has_pending_after_button_overlay
                or plan.wait_has_same_pending_after_button
            )
            and not stale_shell_resolved_by_wait
            and (not stale_pending_ids or followup_pending_id in stale_pending_ids)
        ):
            followup_timeout = _remaining_act_result_timeout(
                params, clamp_followup_timeout(params, 8.0)
            )
            followup_result = None
            if plan.button_map_transition and plan.wait_has_same_pending_after_button:
                followup_result = _drain_stale_pending_followup(
                    ctx, followup_candidate, params, timeout=followup_timeout
                )
            if followup_result is None:
                followup_params = {"timeout": followup_timeout, "_min_wait": 1}
                if isinstance(params.get("_result_deadline"), (int, float)):
                    followup_params["_result_deadline"] = params["_result_deadline"]
                if "format" in params:
                    followup_params["format"] = params["format"]
                followup_result = handle_wait(ctx, followup_params)
                if followup_result.get("_interrupted") or _stop_failed_or_preempted_act(
                    ctx, result
                ):
                    _merge_newer_render(result, followup_result, keep_story=True)
                    return
            if should_adopt_button_probe_render(
                followup_result,
                wait_result=wait_result,
                pre_rendered=pre_rendered,
                pre_surface_left=settle.pre_surface_left,
            ):
                _adopt_settle_render(
                    result, followup_result, stale_scrape_risk=plan.stale_scrape_risk
                )
            else:
                _merge_newer_render(
                    result, followup_result, keep_story=True, adopt_state=False
                )

    if plan.wait_has_same_pending_after_choice_story:
        followup_timeout = _remaining_act_result_timeout(
            params, clamp_followup_timeout(params, 8.0)
        )
        followup_params = {"timeout": followup_timeout, "_min_wait": 0}
        if isinstance(params.get("_result_deadline"), (int, float)):
            followup_params["_result_deadline"] = params["_result_deadline"]
        if "format" in params:
            followup_params["format"] = params["format"]
        followup_result = handle_wait(ctx, followup_params)
        if followup_result.get("_interrupted") or _stop_failed_or_preempted_act(ctx, result):
            _merge_newer_render(result, followup_result, keep_story=True)
            return
        followup_pending_id = _pending_request_id(followup_result)
        followup_has_story = _rendered_has_story_text(followup_result)
        followup_replaces_pending = bool(
            followup_pending_id and wait_pending_id and followup_pending_id != wait_pending_id
        )
        followup_promoted = bool(
            _meaningful_rendered_output(followup_result)
            and _visible_output_signature(followup_result)
            != _visible_output_signature(wait_result)
            and (followup_has_story or followup_replaces_pending)
        )
        _merge_newer_render(
            result, followup_result, keep_story=True, adopt_state=followup_promoted
        )
        if not followup_promoted and (
            followup_pending_id == wait_pending_id and acted_request_id == wait_pending_id
        ):
            _advanced_post_choice_story = False
            _advance_deadline = min(_act_settle_deadline(params), time.monotonic() + 60.0)
            _transport_deadline = params.get("_transport_deadline")
            if isinstance(_transport_deadline, (int, float)):
                _advance_deadline = min(_advance_deadline, float(_transport_deadline))
            for _advance_attempt in range(6):
                if (
                    _stop_failed_or_preempted_act(ctx, result)
                    or time.monotonic() >= _advance_deadline
                ):
                    break
                try:
                    advance_params = dict(params, _transport_deadline=_advance_deadline)
                    advance_result = _run_transport_bounded_command(
                        ctx, "advance", advance_params
                    )
                except Exception:
                    advance_result = None
                if not (isinstance(advance_result, dict) and _result_succeeded(advance_result)):
                    break
                _advanced_post_choice_story = True
                remaining_adv = max(0.0, _advance_deadline - time.monotonic())
                advance_wait_params = dict(
                    followup_params,
                    timeout=min(followup_timeout, remaining_adv),
                    _result_deadline=_advance_deadline,
                )
                advanced_result = handle_wait(ctx, advance_wait_params)
                if advanced_result.get("_interrupted") or _stop_failed_or_preempted_act(
                    ctx, result
                ):
                    _merge_newer_render(result, advanced_result, keep_story=True)
                    return
                _merge_newer_render(result, advanced_result, keep_story=True)
                if _pending_request_id(advanced_result) != wait_pending_id:
                    break
            if _advanced_post_choice_story and _pending_request_id(result) == wait_pending_id:
                result.pop("pending", None)
                result.pop("_pending_raw", None)
                clear_presentation(result)
                data = result.get("_data")
                if isinstance(data, dict):
                    data.pop("pending", None)
                    data.pop("_pending_raw", None)
                result["warning"] = (
                    "The choice resolved, but its successor menu is still "
                    "settling. Call {} before acting again.".format(tool_ref("wait"))
                )
                result["_stale_pending_suppressed"] = True
                clear_binding(ctx.client, AWAITING_SUCCESSOR)

    if (
        not button_context
        and pre_state_sig is not None
        and bool(pre_pending_id)
        and _pending_request_id(result) == pre_pending_id
    ):
        try:
            followup_timeout = _remaining_act_result_timeout(
                params, clamp_followup_timeout(params, 30.0)
            )
            state_result = _wait_for_rendered_state_change(
                ctx,
                pre_state_sig,
                params,
                timeout=followup_timeout,
                prefer_actionable=True,
                settle_delay=0.3,
            )
        except Exception:
            state_result = None
        if state_result is not None:
            state_pending_id = _pending_request_id(state_result)
            state_is_fresh_pending = bool(
                state_pending_id and state_pending_id != pre_pending_id
            )
            state_visible_changed = (
                _visible_output_signature(state_result) != pre_visible_sig
            )
            if _meaningful_rendered_output(state_result) and (
                state_is_fresh_pending or state_visible_changed
            ):
                _adopt_settle_render(result, state_result, stale_scrape_risk=False)
        if _pending_request_id(result) == pre_pending_id:
            result.pop("pending", None)
            result.pop("_pending_raw", None)
            clear_presentation(result)
            data = result.get("_data")
            if isinstance(data, dict):
                data.pop("pending", None)
                data.pop("_pending_raw", None)
            result["warning"] = (
                "The choice resolved, but its successor menu is still "
                "settling. Call {} before acting again.".format(tool_ref("wait"))
            )
            result["_stale_pending_suppressed"] = True
            clear_binding(ctx.client, AWAITING_SUCCESSOR)

    if classify_final_button_state_probe(
        result,
        plan,
        button_context=button_context,
        pre_state_sig=pre_state_sig,
        pre_pending_id=pre_pending_id,
    ):
        state_result = _wait_for_rendered_state_change(
            ctx,
            pre_state_sig,
            params,
            timeout=_remaining_act_result_timeout(params, 6.0),
            prefer_actionable=True,
        )
        if _state_signature(state_result) != pre_state_sig:
            _adopt_settle_render(result, state_result, stale_scrape_risk=True)


@dataclass
class _PostActSettleContext:
    button_context: bool
    pre_state_sig: tuple | None
    pre_rendered: dict | None
    pre_pending_id: str | None
    acted_request_id: str | None
    pre_was_button_only: bool
    pre_act_seq: int | None
    pre_screen_presentation: tuple | None


def _mark_scene_unchanged_after_settle(
    ctx: HandlerContext,
    result: dict,
    *,
    pre_act_seq: int | None,
    deadline: float | None = None,
) -> None:
    """Annotate successful actions that settle back to the same game seq."""
    if pre_act_seq is None:
        return
    remaining = deadline - time.monotonic() if deadline is not None else 3.0
    if remaining <= 0:
        return
    try:
        post_gs = _call_with_timeout(
            ctx.client.game_state, min(3.0, remaining))
        post_seq = (post_gs or {}).get("_seq", 0)
        if result.get("pending") or result.get("buttons") or result.get("screen_text"):
            return
        text = (result.get("text") or "").strip()
        looks_empty = text in ("(no new events)", "")
        if not looks_empty or post_seq != pre_act_seq:
            return
        overlays = (post_gs or {}).get("_active_overlays") or []
        if overlays:
            msg = (
                "(action succeeded but scene unchanged \u2014 overlay {!r} is "
                "active and may be absorbing actions; dismiss it first)"
            ).format(", ".join(overlays))
        else:
            msg = (
                "(action succeeded but scene unchanged \u2014 the target may "
                "have been a no-op, or the resulting state matched the "
                "prior one)"
            )
        result["text"] = msg
        result["_scene_unchanged"] = True
    except Exception:
        pass


# act(wait=True) is supposed to mean "applied AND settled".  The only
# operational meaning of "settled" a caller can plan on is: my next act will
# be ADMITTED.  _settle_wait_after_action legitimately returns before that —
# min_wait expiry and a screen full of buttons are both sufficient for it —
# and the gap between those two definitions is what surfaced live as
# `action_in_flight` 409s on the agent's very next call.  So the act path
# spends a small, bounded slice of the caller's OWN budget confirming
# admission, and says so plainly when it could not.
_ADMISSION_WAIT_CAP_SECONDS = 3.0


_ADMISSION_POLL_INTERVAL_SECONDS = 0.25


def _act_result_timeout(params: dict) -> float:
    """The caller's own act budget, matching _settle_wait_after_action."""
    try:
        return max(
            0.0, float(params.get("result_timeout", params.get("timeout", 60)))
        )
    except (TypeError, ValueError):
        return 60.0


def _remaining_act_result_timeout(
    params: dict,
    requested: float | int | None = None,
) -> float:
    """Return time still available inside the act's single wall-clock budget."""
    if requested is None:
        requested = params.get(
            "result_timeout", params.get("timeout", 60))
    try:
        limit = max(0.0, float(requested))
    except (TypeError, ValueError):
        limit = 60.0
    deadline = params.get("_result_deadline")
    if not isinstance(deadline, (int, float)):
        return limit
    return max(0.0, min(limit, float(deadline) - time.monotonic()))


def _returned_decision_is_actionable(
    ctx: HandlerContext,
    result: dict,
    acted_request_id: str | None,
) -> bool:
    """Whether the decision rendered at timeout is safely bound for act()."""
    labels = _formatted_pending_labels(result)
    data = result.get("_data") or {}
    has_buttons = bool(data.get("buttons") or result.get("buttons"))
    if not labels and not has_buttons:
        return False
    snapshot = (
        presentation_snapshot(data)
        or presentation_snapshot(result)
    )
    cached = getattr(ctx.client, "last_actionable_snapshot", None)
    if not isinstance(snapshot, dict) or not isinstance(cached, dict):
        return False
    if not actionable_snapshots_equivalent(snapshot, cached):
        return False
    request_id = _pending_request_id(result)
    if request_id and acted_request_id and request_id == acted_request_id:
        return False
    if request_id and getattr(ctx.client, "last_request_id", None) != request_id:
        return False
    return True


def _mark_act_result_timeout(
    result: dict,
    *,
    actionable_decision: bool = False,
) -> None:
    """Describe an accepted action whose observation budget expired.

    Expiry is not an action failure. Keep the acknowledgement successful and
    expose the unfinished lifecycle consistently instead of synthesizing an
    error or mixing ``transaction_state=failed`` with optimistic success
    booleans. Recovery guidance deliberately uses a plain wait: it follows the
    transaction while it remains live and still works if the bridge retires
    the receipt before the caller's next round trip.
    """
    transaction = result.get("transaction")
    if not isinstance(transaction, dict):
        transaction = _transaction_from_result(result)
        if transaction:
            result["transaction"] = transaction
    state = (transaction or result).get("transaction_state")
    data = result.get("_data") or {}
    has_rendered_decision = bool(
        result.get("pending")
        or result.get("buttons")
        or data.get("pending")
        or data.get("buttons")
    )
    if state in {"failed", "rejected"} or (
        state == "settled"
        and (actionable_decision or has_rendered_decision)
    ):
        result.pop("result_timeout_reached", None)
        return
    presentation_only_timeout = state == "settled"
    result["result_timeout_reached"] = True
    if transaction and not presentation_only_timeout:
        transaction["admission_pending"] = True
    if actionable_decision:
        # Keep the verified shortcuts in the reply without claiming that
        # a menu has arrived. Unverified controls still fall through below.
        if not _successor_shown(result):
            nonce = (transaction or {}).get("action_nonce") or result.get("action_nonce")
            if state == "applied" and _rendered_has_story_text(result):
                result.setdefault("warning", _applied_settling_warning(nonce, False))
            return
        if transaction:
            transaction["successor_actionable"] = True
        result.setdefault(
            "warning",
            "The successor menu is visible, but the prior action is still "
            "settling. "
            "Call {} before acting again.".format(tool_ref("wait")),
        )
    else:
        # A settling warning and a numbered menu make contradictory promises:
        # the warning says observe again, while the menu invites an immediate
        # numeric act. If provenance could not prove the decision actionable,
        # preserve story but remove the unverified surface. A fresh wait will
        # return the real successor.
        result.pop("pending", None)
        result.pop("buttons", None)
        result.pop("_pending_raw", None)
        clear_presentation(result)
        data = result.get("_data")
        if isinstance(data, dict):
            data.pop("pending", None)
            data.pop("buttons", None)
            data.pop("_pending_raw", None)
            clear_presentation(data)
        result["_stale_pending_suppressed"] = True
        window = _STORY_READ.get()
        if _rendered_has_story_text(result) and not presentation_only_timeout:
            known = ("The action ran." if state == "applied" else "Execution is not confirmed.")
            result.setdefault("warning", (
                "Available output is shown. {} Do not repeat the action. "
                "Call {} to check its result and continue the story.".format(known, tool_ref("wait"))))
        elif window and window.capped(time.monotonic()) and _rendered_has_story_text(result):
            result.setdefault("warning", "Available output is shown. Call {} to continue the story.".format(
                tool_ref("wait")))
        elif presentation_only_timeout and _rendered_has_story_text(result):
            result.setdefault(
                "warning",
                "Available output is shown, but observation reached the "
                "result timeout before any successor decision was confirmed. "
                "Call {} to continue; that wait may contain no additional "
                "story.".format(tool_ref("wait")),
            )
        elif presentation_only_timeout:
            result.setdefault(
                "warning",
                "The action settled, but observation reached the result "
                "timeout before any successor decision was confirmed. Call "
                "{} to continue.".format(tool_ref("wait")),
            )
        else:
            result.setdefault(
                "warning",
                "The action was accepted, but its result is still settling. "
                "Call {} to continue this transaction.".format(tool_ref("wait")),
            )


def _act_preflight_timeout_result(params: dict) -> dict | None:
    """Fail before submission once the act's shared observation budget ends."""
    if _remaining_act_result_timeout(params) > 0:
        return None
    transport_deadline = params.get("_transport_deadline")
    if (
        isinstance(transport_deadline, (int, float))
        and time.monotonic() >= float(transport_deadline)
    ):
        return refusal("transport_timeout_before_submission",
                       "Did not act - the response time budget expired before "
                       "submission.",
                       transaction_state="rejected")
    return refusal("result_timeout_before_submission",
                   "Did not act - the result timeout expired during preflight.",
                   transaction_state="rejected")


def _merge_probed_transaction(result: dict, probed: dict) -> None:
    """Fold a fresher /transaction peek into the act result.

    Merged, not replaced: the settle drain's view carries the shim's
    resolution fields, and a later peek must refresh the lifecycle without
    dropping them.
    """
    view = _transaction_view(probed) or {}
    existing = result.get("transaction")
    if isinstance(existing, dict):
        existing.update(view)
        view = existing
    _apply_transaction_to_output(result, view)


@presentation_wait
def _await_act_admission(
    ctx: HandlerContext, result: dict, *, deadline: float,
) -> None:
    """Wait, briefly, until a follow-up act would be accepted.

    Bounded three ways and never any other way: the ``_ADMISSION_WAIT_CAP``,
    whatever is left of the caller's ``result_timeout``, and the first
    observation that the transaction is no longer admission-blocking.  It
    peeks (``GET /transaction``), so it acknowledges nothing and no story
    output is consumed here.

    This does NOT try to outlast the bridge's idle tiers — an act that
    produced no observable outcome at all still blocks for its full idle
    budget, by design, and burning the caller's timeout on that would trade
    one visible failure for a much slower invisible one.
    """
    nonce = result.get("action_nonce")
    if not nonce:
        return
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else None
    state = (transaction or result).get("transaction_state")
    if state in {"settled", "failed", "rejected"}:
        return
    if transaction is not None and transaction.get("admission_open"):
        return
    if result.get("story_continues") or result.get("_ended_by") == "story_window":
        # The act deliberately handed a still-running story back.  Its
        # transaction is applied and, by construction, still emitting, so the
        # admission gate provably will not open inside the cap -- spending it
        # would put the hand-back back over its own bound for a question this
        # branch can already answer: it would NOT be admitted.
        if transaction is None:
            transaction = _transaction_from_result(result)
            if transaction:
                result["transaction"] = transaction
        if transaction:
            transaction["admission_pending"] = True
        return
    probe = getattr(ctx.client, "action_transaction", None)
    if not callable(probe):
        return
    end = time.monotonic() + min(
        _ADMISSION_WAIT_CAP_SECONDS, max(0.0, deadline - time.monotonic())
    )
    latest = None
    while True:
        if result.get("_interrupted") or _act_interrupt_requested(ctx):
            result["_interrupted"] = True
            return
        if _stop_bridge_unreachable_act(ctx, result):
            return
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        try:
            probed = probe(nonce, timeout=min(1.0, remaining))
        except Exception:
            probed = None
        if isinstance(probed, dict) and probed.get("action_nonce") in (
            None, nonce,
        ):
            latest = probed
            if (
                probed.get("transaction_state")
                in {"settled", "failed", "rejected"}
                or probed.get("admission_open")
            ):
                _merge_probed_transaction(result, probed)
                return
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_ADMISSION_POLL_INTERVAL_SECONDS, remaining))
    if latest is not None:
        _merge_probed_transaction(result, latest)
    # Returning anyway is the right call (the old behaviour), but the caller
    # deserves to know that its next act may be rejected rather than
    # discovering it from a 409.
    transaction = result.get("transaction")
    if not isinstance(transaction, dict):
        transaction = _transaction_from_result(result)
        if transaction:
            result["transaction"] = transaction
    if transaction:
        transaction["admission_pending"] = True


def _settle_after_successful_act(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    settle_ctx: _PostActSettleContext,
) -> None:
    """Route successful act() follow-up through the rendered-state settle layer."""
    if result.get("external_link_returned") and result.get("opened") is False:
        # Returning a URL deliberately leaves the screen unchanged. Consume
        # its final receipt, without waiting for a render that cannot prove
        # anything further about this operation.
        receipt = handle_wait(ctx, {
            "action_nonce": result["action_nonce"], "timeout": 0,
            "_result_deadline": params.get("_result_deadline"),
            "_return_on_admission": True,
            "format": params.get("format", ctx.output_format),
        })
        result["wait"] = receipt
        _merge_newer_render(result, receipt, keep_story=True)
        return
    if _button_runs_start_action(result, settle_ctx.pre_rendered,
                                 button_context=settle_ctx.button_context, target=params.get("target"),
                                 actions=_STORY_ENTRY_ACTIONS):
        result["_story_entry"] = True
    # Default to wait path (captures narration after Jump/Call buttons like
    # topics, shop items, dialogue exits).  Only use state path for buttons
    # that are purely screen-level (ShowMenu, Hide, FileSave; no script
    # narration follows).
    if _button_action_uses_wait_path(result):
        _settle_wait_after_action(
            ctx,
            result,
            params,
            button_context=settle_ctx.button_context,
            pre_state_sig=settle_ctx.pre_state_sig,
            pre_rendered=settle_ctx.pre_rendered,
            pre_visible_sig=(
                _visible_output_signature(settle_ctx.pre_rendered)
                if settle_ctx.pre_rendered is not None
                else None
            ),
            pre_pending_id=settle_ctx.pre_pending_id,
            acted_request_id=settle_ctx.acted_request_id,
            pre_was_button_only=settle_ctx.pre_was_button_only,
            pre_act_seq=settle_ctx.pre_act_seq,
        )
    else:
        _settle_state_after_screen_action(
            ctx,
            result,
            params,
            pre_state_sig=settle_ctx.pre_state_sig,
            pre_was_button_only=settle_ctx.pre_was_button_only,
            pre_surface_sig=(
                rendered_action_surface_signature(settle_ctx.pre_rendered)
                if settle_ctx.pre_rendered is not None else None),
        )
    _read_caption_at_story_window(ctx, result, params)
    passive_screen = _refresh_missing_screen_text_from_state(
        ctx,
        result,
        params,
        pre_screen_presentation=settle_ctx.pre_screen_presentation,
    )
    _merge_passive_overlay_text(
        ctx,
        result,
        screen=passive_screen,
        fmt=params.get("format", ctx.output_format),
        deadline=params.get("_result_deadline"),
        sample_live=passive_screen is None,
    )
    _mark_scene_unchanged_after_settle(
        ctx,
        result,
        pre_act_seq=settle_ctx.pre_act_seq,
        deadline=params.get("_result_deadline"),
    )
    _withhold_act_decision_behind_unread_story(ctx, result, params)
    _drain_trailing_story_before_decision(ctx, result, params)
    _drop_auto_taken_from_act_result(ctx, result)
    _note_story_left_open(result)


def _remaining_story_pause(params):
    """First-line reads share the passage's remaining idle allowance."""
    window = _STORY_READ.get()
    idle = window.idle_remaining(time.monotonic()) if window else WAIT_IDLE_SECONDS
    return _remaining_act_result_timeout(params, idle)


def _read_caption_at_story_window(ctx: HandlerContext, result: dict, params: dict) -> None:
    """A lone new button can beat its question to the act hand-back.

    Give this action one last scoped read before the next click. This saves an
    extra round trip without ever admitting a click past unread output.
    """
    window = _STORY_READ.get()
    # Settling can replace the last story frame with a screen-only sample.
    # The call's clock still knows whether the passage actually began.
    # When the initial peek timed out, settlement already has the receipt
    # but its resolution is promoted to the act reply only after this read.
    resolved_as = result.get("resolved_as")
    receipt = result.get("transaction")
    if (resolved_as is None and isinstance(receipt, dict)
            and receipt.get("action_nonce") == result.get("action_nonce")
            and receipt.get("transaction_state") in ("applied", "settled")):
        resolved_as = receipt.get("resolved_as")
    after_choice = (result.get("initial_request_id") and resolved_as == "choice"
                    and (_result_carries_script_story(result)
                         or (window is not None and window.last_story is not None)))
    if ((result.get("_ended_by") != "story_window" and not after_choice) or result.get("story_continues")
            or result.get("pending") or result.get("error") or result.get("_interrupted")
            or result.get("_title_boundary") or rendered_ended(result)
            or not result.get("action_nonce") or result.get("transaction_state") not in ("applied", "settled")):
        return
    buttons = [row for row in result.get("controls") or ()
               if isinstance(row, dict) and row.get("number") is not None]
    if len(buttons) != 1 or buttons[0].get("source") != "button":
        return
    from .act_settle import TEXT_FOLLOWS_MAX_SECONDS
    # It is the arrival of the button that starts this short hold, even
    # at the story idle edge. It never extends the call or the read cap.
    # A late line restarts the silence timer, but does not make a long
    # passage a quick transition. Keep the caption allowance in that case.
    long_passage = (window is not None and window.started is not None
                    and window.idle_seconds is not None
                    and time.monotonic() - window.started >= window.idle_seconds - TEXT_FOLLOWS_MAX_SECONDS)
    full_grace = long_passage or result.get("_ended_by") == "story_window"
    grace = _remaining_act_result_timeout(params, TEXT_FOLLOWS_MAX_SECONDS if full_grace else 1.0)
    if grace < 0.2:
        return
    if _act_interrupt_requested(ctx):
        result["_interrupted"] = True
        return
    # Once settled the caption may be ordinary story, outside the
    # receipt. Read only this action and its ordinary continuation.
    lane = ({"_ordinary_only": True, "_ordinary_action_id": result["action_id"]}
            if result.get("transaction_state") == "settled" and result.get("action_id")
            else {"action_nonce": result["action_nonce"]})
    tail = handle_wait(ctx, {
        "_min_wait": grace,
        "_caption_probe": "follow" if long_passage else "first",
        "_answered_requests": (result.get("initial_request_id"),),
        **lane, "timeout": grace,
        "_result_deadline": params.get("_result_deadline"),
        "_return_on_admission": True, "_pre_action_drain": True,
        "format": params.get("format", ctx.output_format),
    })
    _merge_newer_render(result, tail, keep_story=True, adopt_state=not tail.get("error"))
    if tail.get("_interrupted"):
        result["_interrupted"] = True


def _withhold_act_decision_behind_unread_story(ctx: HandlerContext, result: dict, params: dict) -> None:
    """An act reply shows a decision only after its lead-up, as wait's does.

    The act's settle can end on a screen of controls while a line the game
    says with it is still unread (Long Live the Queen's weekend question,
    recorded after the screen's options). A decision whose position the
    stream has read up to needs no check. Otherwise one private read checks
    it as state() would. When unread story precedes it, or the check cannot
    be made (no budget left, the read times out or fails), the reply keeps
    the click's outcome and withholds the decision, pointing to wait(); the
    trailing-story read below then reads on to deliver the story and the
    decision in order when the budget allows. Fail closed, never open.
    """
    if result.get("unread_story") or result.get("error"):
        return
    if not (result.get("pending") or _reply_offers_controls(result)):
        return
    pending_raw = result.get("_pending_raw") or (result.get("_data") or {}).get("_pending_raw")
    read_through = getattr(ctx.client, "_decision_read_through", None)
    if (isinstance(pending_raw, dict) and type(pending_raw.get("_seq")) is int and callable(read_through)
            and read_through(pending_raw)
            and _decision_prefix_delivered(ctx, {"pending_request": pending_raw})):
        return  # The stream read everything before this decision.
    deadline = params.get("_result_deadline")
    remaining = (deadline - time.monotonic()) if isinstance(deadline, (int, float)) else 2.0
    raw = None
    if remaining > 0.05:
        try:
            with private_read(ctx.client):
                raw = _call_with_timeout(ctx.client.state, min(2.0, max(0.05, remaining / 2.0)))
        except Exception:
            raw = None
    checked = isinstance(raw, dict) and bool(raw)
    if checked and _decision_prefix_delivered(ctx, raw):
        return
    from .format import BUTTON_BLOCK_FIELDS, _attach_playback_status
    shortcut_only = _only_menu_shortcut(result) or (
        not result.get("pending") and _rendered_has_script_story(result)
        and _only_menu_shortcut(result, toolbar=True))
    _drop_nested_screen(result)
    for view in (result, result.get("_data") if isinstance(result.get("_data"), dict) else {}):
        for key in _WITHHELD_DECISION_FIELDS + BUTTON_BLOCK_FIELDS:
            view.pop(key, None)
        clear_presentation(view)
    result["_data"] = dict(result.get("_data") or {}, unread_story=True)
    result["controls"] = []
    result.update(_attach_playback_status({}, {"unread_story": True}))
    if shortcut_only:
        # Withhold the toolbar just as conservatively, without promising
        # a menu on the next read.
        result["pacing_guidance"] = act_story_handback_hint()
    elif not checked:
        result["pacing_guidance"] = (
            "There may be unread story. It could not be checked, so no decision is shown yet. "
            "Call {} to read it and receive the controls in order.".format(tool_ref("wait")))


def _reply_offers_controls(result: dict) -> bool:
    """Does the reply show something the agent can act on: a decision, a
    button row, or an enabled control?"""
    if result.get("pending") or (isinstance(result.get("buttons"), str) and result["buttons"].strip()):
        return True
    return any(isinstance(control, dict) and not control.get("disabled")
               for control in result.get("controls") or ())


def _note_story_left_open(result: dict) -> None:
    """A settled act whose reply shows nothing to act on says what comes
    next: wait() (as a story hand-back does), or advance() for a line held
    for a click. The game's own load prompt ("Yes") answered only "Clicked
    Yes".

    A reply that shows controls (a title, a week menu, a HUD) is a screen
    the agent acts on: no note. An act still running or unconfirmed gets
    its own guidance later; an end, an error or a note that already names
    wait or advance is left alone.
    """
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    if transaction.get("transaction_state", result.get("transaction_state")) != "settled":
        return
    if (result.get("story_continues") or result.get("error") or result.get("pending")
            or result.get("stream_closed") or result.get("_title_boundary")
            or rendered_ended(result) or result.get("_interrupted") or _delivered_rollback_hold(result)):
        return
    warning = result.get("warning") if isinstance(result.get("warning"), str) else ""
    if names_tool(warning, "wait") or names_tool(warning, "advance"):
        return
    # A state-only refresh can also pick up the shortcut after the
    # scoped read. Do not let it invite an advance past unread lines.
    if _completed_image_click(transaction or result, result) and _before_first_line(result):
        _mark_act_story_continues(result)
        return
    if _reply_offers_controls(result) or _has_actionable_rendered_state(result):
        return
    if _line_awaits_click(result):
        result["warning"] = "{} {}".format(warning, _advance_hint()).strip()
        return
    _mark_act_story_continues(result)


def _drain_trailing_story_before_decision(ctx: HandlerContext, result: dict, params: dict) -> None:
    """Deliver a short story tail in the act response instead of a bare unread_story.

    After a shop purchase or topic, a notification or panel line can land just
    after the settle read; the response then withheld the next decision as
    "unread story" and cost the agent a wait() that showed almost nothing
    (Roadwarden testing: 13 of 468 results). One short ordinary read delivers that
    tail and the decision together, in story order.
    """
    nested = result.get("wait") if isinstance(result.get("wait"), dict) else {}
    # At the story window the next wait owns the unread tail. Spending
    # another grace period here could print a menu below "No choice yet".
    if result.get("story_continues") or result.get("_ended_by") == "story_window":
        return
    if not (result.get("unread_story") or nested.get("unread_story")):
        return
    deadline = params.get("_result_deadline")
    remaining = (deadline - time.monotonic()) if isinstance(deadline, (int, float)) else 3.0
    if remaining <= 1.0:
        return
    prior = nested or {}
    prior_transaction = ((prior.get("_data") or {}).get("transaction")
                         or prior.get("transaction"))
    # Ordinary lane only, bound to this action: the tail must never select or
    # absorb another active action. Half the remaining budget at most, so the
    # act's own deadline keeps room for rendering.
    # A completed navigation has already returned from its non-story
    # action. Give the panel one second to redraw. A late tail still has
    # to pass the same unread-story check or the agent needs one wait.
    grace = 1.0 if navigation_receipt_completed(prior_transaction or result.get("transaction")) else 3.0
    tail_params = {"timeout": min(grace, remaining / 2.0),
                   "_result_deadline": deadline,
                   "_ordinary_only": True,
                   "format": params.get("format", ctx.output_format)}
    if isinstance(prior_transaction, dict) and prior_transaction.get("action_id") is not None:
        tail_params["_ordinary_action_id"] = prior_transaction["action_id"]
    tail = handle_wait(ctx, tail_params)
    if not isinstance(tail, dict):
        return
    # An error or unread-story tail is not the screen, but the read consumed
    # the stream: its script story stays on the act result (the lost-NVL-lines case above).
    adopted = not (tail.get("error") or tail.get("unread_story"))
    _merge_newer_render(result, tail, keep_story=True, adopt_state=adopted)
    if not adopted:
        return
    if isinstance(prior_transaction, dict) and not (
            (tail.get("_data") or {}).get("transaction") or tail.get("transaction")):
        # handle_act reads the act's final transaction from result["wait"];
        # the drain's plain read must not replace it with none.
        result["wait"] = dict(result["wait"], transaction=prior_transaction)
    result.pop("unread_story", None)
    if isinstance(result.get("pacing_guidance"), str) and "unread story" in result["pacing_guidance"]:
        result.pop("pacing_guidance", None)
    status = result.get("status")
    if isinstance(status, str) and "unread_story" in status:
        # Status may combine lines ("unread_story\nHP 5/6"); drop only ours.
        kept = [line for line in status.split("\n") if line.strip() != "unread_story"]
        tail_status = tail.get("status")
        if not kept and isinstance(tail_status, str) and "unread_story" not in tail_status:
            kept = [tail_status]
        if kept:
            result["status"] = "\n".join(kept)
        else:
            result.pop("status", None)


def _refresh_missing_screen_text_from_state(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    *,
    pre_screen_presentation: tuple | None = None,
) -> dict | None:
    """Patch a bare choice shell, or return its passive overlay snapshot."""
    if params.get("format", ctx.output_format) not in ("text", "quiet"):
        return
    if not result.get("pending"):
        return
    if result.get("text") or result.get("screen_text"):
        return
    deadline = params.get("_result_deadline")
    remaining = deadline - time.monotonic() if isinstance(
        deadline, (int, float)) else 2.0
    if remaining <= 0:
        return
    result_labels = _rendered_choice_labels(result)
    try:
        screen = _get_screen(ctx, timeout=min(2.0, remaining))
    except Exception:
        screen = None
    if screen:
        screen_labels = [
            _normalize_label(str(button.get("label") or "").strip())
            for button in screen.get("buttons") or []
            if str(button.get("label") or "").strip()
        ]
        if (
            result_labels
            and screen_labels
            and not (set(result_labels) & set(screen_labels))
            and _screen_has_choice_buttons(screen)
        ):
            return
        # Registered passive overlays have their own occurrence ledger. Their
        # cumulative rows are also flattened into screen["texts"], so neither
        # field is a safe bare-choice fallback: copying either here replays the
        # whole panel before _merge_passive_overlay_text can deliver only the
        # new occurrences. Blocking overlays remain owned by this fallback.
        passive_overlay = bool(
            not screen.get("overlay_active")
            and (
                _passive_overlay_rows(screen)
                or _passive_overlay_rows_by_screen(screen)
            )
        )
        if passive_overlay:
            return screen
        # A timed NVL preview is not a bare decision. The shim publishes
        # the menu caption as narration when the automatic option finishes.
        # Leave it to that stream rather than copying the provisional screen
        # and trying to deduplicate legitimate identical lines afterwards.
        if (_pending_auto_advancing(result) and not screen.get("overlay_active")
                and not screen.get("modal_screens") and any(
                    isinstance(row, dict) and row.get("screen") in ("nvl", "nvl_choice", "choice")
                    and row.get("type") == "choice"
                    for row in screen.get("interactions") or ())):
            return
        current_screen_presentation = _ordinary_screen_presentation_signature(
            screen)
        if (
            pre_screen_presentation is not None
            and current_screen_presentation == pre_screen_presentation
            and not screen.get("overlay_active")
        ):
            # An ordinary say/menu screen may keep persistent HUD chrome while
            # replacing only its actionable choices.  The bare-choice rescue
            # exists to recover newly visible presentation, not to replay an
            # unchanged screen snapshot after every submenu and Back action.
            # Registered blocking overlays remain snapshot-owned and are
            # deliberately exempt above.
            return
        pending_data = (result.get("_data") or {}).get("pending")
        # Pending is only needed here to filter exact input-prompt echoes.
        # Passing choice shells into format_wait_text() can render incomplete
        # fallback pending data that was never meant for agent output.
        if not (
            isinstance(pending_data, dict)
            and pending_data.get("type") == "input"
        ):
            pending_data = None
        screen_text = format_wait_text({
            "pending": pending_data,
            "_screen_texts": (
                screen.get("overlay_texts") or screen.get("texts") or []
            )
        }).get("screen_text")
        if screen_text:
            result["screen_text"] = screen_text
            _record_ordinary_screen_presentation(ctx, result, screen)
            _claim_prefetched_screen_text_snapshot(ctx, screen, screen_text)
            return
    if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
        return
    state_params = {"brief": False}
    if isinstance(deadline, (int, float)):
        state_params["_result_deadline"] = deadline
    try:
        state_result = handle_state(ctx, state_params)
    except Exception:
        return
    screen_text = state_result.get("screen_text") or state_result.get("text")
    if not screen_text or not state_result.get("pending"):
        return
    result_id = _pending_request_id(result)
    state_id = _pending_request_id(state_result)
    if result_id and state_id and result_id != state_id:
        return
    state_labels = _rendered_choice_labels(state_result)
    if result_labels and state_labels and result_labels != state_labels:
        return
    result["screen_text"] = screen_text


@dataclass
class _ActCall:
    """Everything one act() call carries from its pre-act read to its receipt.

    handle_act is a pipeline: read the surface, resolve the target, refuse or
    submit, settle, finalize. Each stage needs most of what the previous one
    learned, so the shared bindings live here instead of as three dozen
    locals threaded through an 800-line body.
    """

    params: dict
    target: Any
    act_deadline: float
    operation: str = "act"
    act_invocation: Any = None
    transport_deadline: Any = None
    # Resolved target, rewritten in place by the resolution phases.
    target_str: str = ""
    is_numeric: bool = False
    by: str = "auto"
    idx: int | None = None
    target_is_interaction_id: bool = False
    expected_snapshot: dict | None = None
    expected_interaction: dict | None = None
    drag_target: str | None = None
    expected_target_interaction: dict | None = None
    drag_cached: bool = False
    expected_decision: dict | None = None
    expected_epoch: tuple | None = None
    do_wait: bool = True
    act_target: Any = None
    # What the CALLER last saw, captured before our own reads refresh it.
    read_request_id: Any = None
    read_choices: Any = None
    read_actionable_snapshot: Any = None
    # The table the caller was shown (presented_table.read_table).
    table: PresentedTable = field(default_factory=PresentedTable)
    # What the game shows now, read once before acting.
    pre_state_result: dict | None = None
    pre_state_sig: tuple | None = None
    pre_actionable_snapshot: Any = None
    pre_pending_id: Any = None
    pre_data: dict = field(default_factory=dict)
    pre_was_button_only: bool = False
    # Sameness 'seen': the shown control's current number, once proven.
    seen_mode: bool = False
    seen_number: int | None = None
    starts_timeline: bool = False
    old_timeline_held: tuple = ()
    pre_act_seq: Any = None
    pre_act_req_id: Any = None
    pre_screen_presentation: Any = None
    requested_accept_timeout: float = 15.0
    acceptance_reserve: float = 0.0
    # Filled in from the submission onward.
    resolution_deferred: bool = False
    deferred_resolution: Any = None
    optimistic_acted_id: Any = None
    consumed_request_id: Any = None
    result: dict | None = None
    finished: bool = False


def _read_pre_act_surface(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Read the surface the act is about to be resolved against."""
    params = call.params
    presented = call.table = read_table(ctx.client, frozen=params.get("_retry_presented"))
    parse_initial_act_selector(
        call,
        default_wait=ctx.act_wait,
        instance_id=getattr(ctx.client, "instance_id", None),
        reset_generation=getattr(ctx.client, "_instance_reset_generation", None),
        last_rendered_epoch=getattr(ctx.client, "last_rendered_epoch", None),
    )
    if getattr(ctx.client, "reservation_ended", False):
        return _reservation_ended_refusal(ctx)
    call.read_request_id = presented.request_id
    call.read_choices = presented.choices
    call.read_actionable_snapshot = presented.snapshot
    call.pre_state_result = None
    call.pre_state_sig = None
    try:
        call.pre_state_result = handle_state(
            ctx,
            {
                "brief": False,
                "_suppress_details": True,
                "_result_deadline": call.act_deadline,
                "_bound_act_preflight": bool(
                    presented and (call.is_numeric or call.operation == "drag")
                ),
            },
        )
        call.pre_state_sig = _state_signature(call.pre_state_result)
    except Exception:
        return refusal(
            "act_state_unavailable",
            "Did not act: the current surface could not be verified. Read state and try again.",
        )
    if (call.pre_state_result or {}).get("reason") == "bridge_unavailable":
        return _bridge_unavailable_reply(operation=call.operation)
    if (call.pre_state_result or {}).get("reservation_ended"):
        known = ((call.pre_state_result or {}).get("_data") or {}).get("process") or (
            call.pre_state_result or {}
        ).get("process")
        if known in ("exiting", "gone"):
            ctx.client._stream_process = known
        return _reservation_ended_refusal(ctx)
    preflight_refusal = validate_pre_act_state_read(
        call,
        last_rendered_epoch=getattr(ctx.client, "last_rendered_epoch", None),
        current_epoch=(
            getattr(ctx.client, "instance_id", None),
            getattr(ctx.client, "_instance_reset_generation", None),
        ),
    )
    if preflight_refusal is not None:
        return preflight_refusal
    _timed_out = _act_preflight_timeout_result(params)
    if _timed_out is not None:
        return _timed_out
    call.pre_actionable_snapshot = getattr(
        ctx.client, "observed_actionable_snapshot", None
    )
    if call.operation == "drag":
        call.pre_actionable_snapshot = presentation_snapshot(
            (call.pre_state_result or {}).get("_data") or {}
        )
    if call.is_numeric or call.operation == "drag":
        call.expected_snapshot = call.pre_actionable_snapshot
    call.pre_pending_id = _pending_request_id(call.pre_state_result)
    call.pre_data = (call.pre_state_result or {}).get("_data") or {}
    capture = _ACT_REFUSAL_CAPTURE.get()
    if capture is not None:
        capture["preread"] = (call.pre_data, call.pre_state_result or {})
    call.pre_was_button_only = bool(call.pre_data.get("buttons")) and not call.pre_data.get(
        "pending"
    )
    if call.operation == "drag":
        return None
    if not call.is_numeric:
        _modal_refusal = _modal_overlay_hidden_label_refusal(
            call.target_str, call.pre_state_result
        )
        if _modal_refusal is not None:
            return _modal_refusal
    if (
        not call.is_numeric
        and not _target_was_visible_before_act(call.target_str, call.pre_state_result)
        and _target_was_visible_in_snapshot(call.target_str, call.read_actionable_snapshot)
    ):
        _visibility_deadline = min(call.act_deadline, time.monotonic() + 1.5)
        while time.monotonic() < _visibility_deadline:
            time.sleep(min(0.05, max(0.0, _visibility_deadline - time.monotonic())))
            try:
                _candidate = handle_state(
                    ctx,
                    {
                        "brief": False,
                        "_suppress_details": True,
                        "_result_deadline": _visibility_deadline,
                    },
                )
            except Exception:
                break
            if _target_was_visible_before_act(call.target_str, _candidate):
                call.pre_state_result = _candidate
                call.pre_state_sig = _state_signature(_candidate)
                call.pre_pending_id = _pending_request_id(_candidate)
                call.pre_data = _candidate.get("_data") or {}
                call.pre_was_button_only = bool(
                    call.pre_data.get("buttons")
                ) and not call.pre_data.get("pending")
                break
    call.starts_timeline = detect_timeline_start_action(call)
    if call.starts_timeline:
        call.old_timeline_held = tuple(getattr(ctx.client, "_prefetched_events", ()) or ())
    return None


def _resolve_drag_pair(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Freeze two presented endpoints against the same current surface."""
    client = getattr(ctx, "client", None)
    return resolve_drag_endpoints(
        call,
        current_epoch=(
            getattr(client, "instance_id", None),
            getattr(client, "_instance_reset_generation", None),
        ),
    )


def _resolve_act_target(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Map the target onto a concrete control via pure zero-callback resolution."""
    params = call.params
    client = getattr(ctx, "client", None)
    current_epoch = (
        getattr(client, "instance_id", None),
        getattr(client, "_instance_reset_generation", None),
    )
    if call.is_numeric:
        seen_follow: dict | bool | None = None
        if _act_sameness() == "seen":
            try:
                seen_follow = _seen_numbered_follow(call)
            except ValueError:
                seen_follow = None
        num_refusal, needs_empty_fallback = resolve_numeric_act_target(
            call,
            current_epoch=current_epoch,
            seen_follow_result=seen_follow,
        )
        if num_refusal is not None:
            return num_refusal
        if needs_empty_fallback:
            call.seen_mode = seen_follow is True
            return _bind_numeric_act_target(ctx, call) or refusal(
                "nothing_numbered",
                "Did not act: nothing is numbered. Read state again.",
            )
        return None

    call.expected_decision = presentation_decision(call.pre_data)
    if call.expected_epoch is not None and call.expected_epoch != current_epoch:
        return refusal(
            "stale_game_instance",
            "Did not act: the game timeline changed since you last looked. Read state and choose again.",
            _stale_numeric_act=True,
        )
    try:
        _timed_out = _act_preflight_timeout_result(params)
        if _timed_out is not None:
            return _timed_out
        live_state = (
            _call_with_timeout(
                ctx.client.state,
                _remaining_act_result_timeout(params, 3.0),
            )
            or {}
        )
        shown_rec = shown_fence(ctx.client)
        prefix_delivered = True
        if (
            isinstance(shown_rec, dict)
            and isinstance(live_state, dict)
            and live_state.get("decision")
            and any(
                isinstance(it, dict)
                and not shown_target_current(shown_rec, live_state.get("decision"), it)
                for it in _normalize_interaction_disabled(decision_interactions(live_state))
            )
        ):
            prefix_delivered = _decision_prefix_delivered(ctx, live_state, story_only=True)
        return resolve_label_act_target(
            call,
            current_epoch=current_epoch,
            live_state=live_state,
            shown_fence_record=shown_rec,
            last_shown_decision=getattr(ctx.client, "last_shown_decision", None),
            decision_prefix_delivered=prefix_delivered,
        )
    except Exception:
        return refusal(
            "act_state_unavailable",
            "Did not act: the current control could not be verified. Read state and try again.",
        )


def _snapshot_pre_act_sequence(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Record the pre-act game_state sequence for post-failure diagnosis."""
    params = call.params
    # Snapshot game_state._seq and the pending_request id BEFORE
    # acting so we can diagnose post-failure whether the target became
    # stale (scene advanced between the agent reading state and
    # calling act).
    call.pre_act_seq = None
    call.pre_act_req_id = getattr(ctx.client, "last_request_id", None)
    try:
        _timed_out = _act_preflight_timeout_result(params)
        if _timed_out is not None:
            return _timed_out
        _pre_gs = _call_with_timeout(
            ctx.client.game_state,
            _remaining_act_result_timeout(params, 2.0),
        )
        if _pre_gs:
            call.pre_act_seq = _pre_gs.get("_seq", 0)
    except Exception:
        pass


def _bind_numeric_act_target(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Hold a still-numeric target to the list the caller actually saw."""
    bind_refusal, try_recovery = decide_numeric_act_binding(call)
    if try_recovery:
        recovered = _recover_numeric_act_during_autoadvance(
            ctx,
            call.pre_state_result,
            call.pre_state_sig,
            call.params,
        )
        if recovered is not None:
            return recovered
    return bind_refusal


def _submit_act(ctx: HandlerContext, call: _ActCall) -> None:
    """Present, submit and rescue the action; leave the result on *call*.

    Sets ``call.result``, and ``call.finished`` when the budget ran out before
    submission could be attempted.
    """
    params = call.params
    call.act_target = call.idx if call.is_numeric else call.target_str
    call.pre_screen_presentation = ctx.overlay.ordinary_screen_presentation_receipt
    try:
        call.requested_accept_timeout = max(
            0.0, float(params.get("accept_timeout", 15)))
    except (TypeError, ValueError):
        call.requested_accept_timeout = 15.0
    call.acceptance_reserve = min(
        call.requested_accept_timeout,
        _remaining_act_result_timeout(params),
    )
    if ctx.hooks.before_action:
        # Broadcast presentation is deliberately outside the caller's
        # transaction-result budget: it waits for the agent's action bubble to
        # drain before mutating the game and can take tens of seconds under a
        # many parallel games. It still counts against the MCP transport deadline, so a slow
        # presentation can never make the tool outlive its outer tools/call.
        _presentation_started = time.monotonic()
        try:
            _hook_payload = {
                "target": int(call.target) if str(call.target).isascii() and str(call.target).isdigit() else call.target,
                "original_target": call.target,
                "wait": call.do_wait,
            }
            if isinstance(call.transport_deadline, (int, float)):
                # Presentation and submission share the MCP transport budget.
                # Keep the requested acceptance window out of the bubble
                # drain's allowance so a saturated presentation hook cannot consume the
                # whole call before POST /command is attempted.
                _hook_payload["_transport_deadline"] = max(
                    time.monotonic(),
                    float(call.transport_deadline) - call.acceptance_reserve,
                )
            if call.operation == "adjust":
                _hook_payload["value"] = params["value"]
            elif call.operation == "drag":
                _hook_payload.update(source=params["source"], target=params["drop_target"])
            ctx.hooks.before_action(call.operation, _hook_payload)
        finally:
            call.act_deadline += max(0.0, time.monotonic() - _presentation_started)
            if isinstance(call.transport_deadline, (int, float)):
                call.act_deadline = min(call.act_deadline, float(call.transport_deadline))
            params["_result_deadline"] = call.act_deadline
        _timed_out = _act_preflight_timeout_result(params)
        if _timed_out is not None:
            call.result = _timed_out
            call.finished = True
            return
    remaining = _remaining_act_result_timeout(params)
    if remaining <= 0:
        call.result = _act_preflight_timeout_result(params)
        call.finished = True
        return
    accept_timeout = min(call.requested_accept_timeout, remaining)
    transaction_method = ctx.client.act_transaction
    if call.operation == "adjust":
        from functools import partial
        transaction_method = partial(transaction_method, operation="adjust", value=params["value"])
    elif call.operation == "drag":
        from functools import partial
        transaction_method = partial(transaction_method, operation="drag", drag_target=call.drag_target,
            expected_target_interaction=call.expected_target_interaction,
            drag_selectors=(params["source"], params["drop_target"]), drag_mode=_act_target_mode(params))
    result = _call_transactional_act(
        transaction_method,
        call.act_target,
        action_nonce=params.get("action_nonce"),
        accept_timeout=accept_timeout,
        deadline=call.act_deadline,
        invocation=call.act_invocation,
        expected_snapshot=call.expected_snapshot,
        expected_interaction=call.expected_interaction,
        expected_decision=call.expected_decision,
        expected_epoch=call.expected_epoch,
    )
    call.result = result
    if call.operation in {"adjust", "drag"}:
        # The client already retries the same nonce/payload on transport loss.
        # Choice resync and advance recovery below must never turn an adjust
        # into a click, nor report unrelated arriving story as its success.
        if call.do_wait:
            result = _probe_act_resolution(ctx, result,
                timeout=_remaining_act_result_timeout(params, _ACT_APPLY_PROBE_SECONDS))
        call.resolution_deferred = result.get("transaction_state") in {
            "acceptance_unknown", "accepted", "applied"} and not result.get("resolved_as")
        call.result = result
        return
    # Transport loss is the client's: act_transaction resends the same nonce
    # and reports a lost acceptance as acceptance_unknown, never as a no-op.
    if call.do_wait:
        # Fast interactions get the shim's real resolution here, so the
        # recovery machinery below (and the settle routing) sees exactly what
        # the pre-transactional flow saw.  Slow ones stay deferred.
        result = _probe_act_resolution(
            ctx,
            result,
            timeout=_remaining_act_result_timeout(
                params, _ACT_APPLY_PROBE_SECONDS),
        )
    # No-pending gate: when nothing was actionable before the act, a
    # transient shim error ("No active choice request" / "No interaction
    # matching") means the caller acted on nothing — not that a visible
    # target raced a scene advance.  Both rescue paths below would
    # otherwise resync-retry onto a menu the caller never saw, or rewrite
    # the failure into a success that shows the just-arrived prompt.
    _acted_on_nothing = (
        not _result_succeeded(result)
        and _transient_act_error(result)
        and _nothing_actionable_before_act(call.pre_state_result)
        and not _target_looks_like_auto_continue(call.target)
    )
    if _acted_on_nothing:
        # Not an early return: the failure tail below still appends the
        # Ren'Py-exception hint when the game is actually wedged.  The
        # rewritten error no longer matches _transient_act_error, so the
        # resync/recovery paths leave it alone.
        result = _fail_act_with_no_pending(result, call.target)
    result = _retry_failed_act_after_resync(
        ctx,
        result,
        target=call.target,
        act_target=call.act_target,
        pre_rendered=call.pre_state_result,
        invocation=call.act_invocation,
        expected_snapshot=call.expected_snapshot,
        expected_interaction=call.expected_interaction,
        expected_decision=call.expected_decision,
        expected_epoch=call.expected_epoch,
        deadline=call.act_deadline,
    )
    call.resolution_deferred = result.get("transaction_state") in {
        "acceptance_unknown", "accepted", "applied",
    } and not result.get("resolved_as")
    if ctx.hooks.after_act and not call.resolution_deferred:
        source = result.get("resolved_as", "choice")
        result = ctx.hooks.after_act(source, call.target_str, result)

    # A shim failure arrives as a failed transaction: it is the act's outcome,
    # never rewritten into the scene that raced it.

    # "Scene changed" hint on match-failure: if the act failed with a
    # "No interaction matching" error AND the pending request id has
    # advanced since we started, the agent's target was correct for
    # the previous screen but the game moved on (auto-advance, async
    # narration, etc.).  Append a hint so the agent knows to wait()
    # instead of retrying with a different label.
    if not _result_succeeded(result):
        err = str(result.get("error", ""))
        if _act_failure_reason_is(result, "no_matching_interaction") and call.pre_act_req_id is not None:
            remaining = _remaining_act_result_timeout(params, 3.0)
            try:
                _post_state = (
                    _call_with_timeout(ctx.client.state, remaining) or {}
                    if remaining > 0 else {}
                )
                _post_req_id = ((_post_state.get("pending_request") or {}).get("id"))
                if _post_req_id and _post_req_id != call.pre_act_req_id:
                    result["error"] = (err
                        + " (scene changed mid-act — the visible "
                          "choices have moved on; call {} before "
                          "retrying)".format(tool_ref("wait")))
                    result["_scene_advanced"] = True
            except Exception:
                pass
        result = _append_renpy_exception_hint_on_failed_act(
            ctx, result, deadline=call.act_deadline)
    call.result = result


def _settle_drag_after_submission(ctx: HandlerContext, call: _ActCall, result: dict) -> dict:
    """Only terminal native drag evidence completes this two-endpoint operation."""
    nonce = result.get("action_nonce")
    drain_terminal = result.get("transaction_state") in {"failed", "rejected", "settled"} and nonce in getattr(ctx.client, "_active_action_nonces", ())
    while call.do_wait and nonce and (drain_terminal or result.get("transaction_state") in {"accepted", "applied", "acceptance_unknown"}):
        drain_terminal = False
        remaining = _remaining_act_result_timeout(call.params)
        if remaining <= 0:
            break
        waited = handle_wait(ctx, dict(action_nonce=nonce, timeout=remaining,
            _result_deadline=call.act_deadline, format=call.params.get("format", ctx.output_format)))
        result["wait"] = waited
        _merge_newer_render(result, waited, keep_story=True)
        transaction = _transaction_view(((waited.get("_data") or {}).get("transaction"))
            or waited.get("transaction"))
        if transaction and transaction.get("action_nonce") == nonce:
            result["transaction"] = transaction
            for key in set(_TRANSACTION_RESULT_RECOVERY_KEYS) | {"success", "ok", "resolved_as", "settled_by"}:
                if key in transaction:
                    result[key] = transaction[key]
            _reconcile_readback_fields(result)
        if result.get("transaction_state") not in {"accepted", "applied", "acceptance_unknown"}:
            break
        # A presentation boundary may return before the gesture's terminal
        # receipt. It must not create a busy loop or count as completion.
        time.sleep(min(0.05, max(0.0, _remaining_act_result_timeout(call.params))))
    result.setdefault("operation", "drag")
    if result.get("transaction_state") == "settled":
        if drag_receipt_completed(result):
            result.update(success=True, ok=True)
        else:
            result.update(success=False, ok=False, observation_unconfirmed=True, retry_safe=False,
                reason="drag_completion_unconfirmed",
                error="The drag's release was not confirmed. Read state; do not repeat this operation.")
    elif result.get("transaction_state") in {"failed", "rejected"}:
        result.update(success=False, ok=False)
    elif nonce:
        if call.do_wait:
            result.update(observation_unconfirmed=True, retry_safe=False)
        # Without waiting too: the reply names the wait that observes it.
        result.update(warning="Drag outcome is still pending. Continue with {}; do not submit another drag.".format(
            _wait_ref(nonce)))
    return result


def _settle_act_after_submission(ctx: HandlerContext, call: _ActCall, result: dict) -> dict:
    """Mark the consumed request, settle the action, and promote its
    transaction onto the act result.
    """
    if call.operation == "drag":
        return _settle_drag_after_submission(ctx, call, result)
    params = call.params
    if (getattr(call, "starts_timeline", False)
            and result.get("transaction_state") in {"applied", "settled"}
            and result.get("success") is not False):
        _reset_timeline_context(ctx, clear_client_prefetch=False,
                                clear_client_action_delivery=False,
                                preserve_client_action_nonce=result.get("action_nonce"))
        # Polling during submission can already have fetched the new opening.
        # Discard only the held rows captured before the successful Start.
        old_rows = {id(row) for row in call.old_timeline_held}
        ActionDeliveryOwnership.retain_held_events(
            ctx.client, lambda row: id(row) not in old_rows)
    nonce = result.get("action_nonce")
    if (call.do_wait and result.get("transaction_state") in {"failed", "rejected"}
            and nonce in getattr(ctx.client, "_active_action_nonces", ())):
        # The application probe only peeks. A failed action still owns a
        # receipt (and possibly story emitted before its failure), so drain
        # it in the response that reports that failure. Leaving it unread
        # makes the next act refuse merely to repeat an already shown error.
        remaining = min(3.0, max(0.0, call.act_deadline - time.monotonic()))
        if remaining > 0:
            receipt = handle_wait(ctx, {
                "action_nonce": nonce, "timeout": remaining,
                "_result_deadline": min(call.act_deadline, time.monotonic() + remaining),
                "_return_on_admission": True, "_pre_action_drain": True,
                "format": params.get("format", ctx.output_format),
            })
            result["wait"] = receipt
            _merge_newer_render(result, receipt, keep_story=True)
    # Mark the acted request so wait() skips the stale pending.
    # Only for choices — button actions are side actions that don't
    # resolve the pending (e.g. topic Jump returns to the same menu).
    #
    # A deferred transaction has no resolved_as yet, but its ACCEPTANCE is
    # durable: from the caller's side the pre-act pending is already answered.
    # Waiting for the settle drain to set this let the stale pending leak back
    # into the act's own wait output, so mark it optimistically from the
    # pre-act context and undo it if the shim later reports a button.
    call.deferred_resolution = (
        ("button" if call.operation == "adjust" else
         _predicted_act_resolution(call.pre_state_result, call.act_target))
        if call.resolution_deferred else None
    )
    call.optimistic_acted_id = None
    call.consumed_request_id = None
    if _result_succeeded(result):
        if call.resolution_deferred:
            resolved = (
                "button"
                if (call.deferred_resolution == "button" or call.pre_was_button_only)
                else "choice"
            )
        else:
            resolved = result.get("resolved_as", "choice")
        if resolved != "button":
            # The wait below may already have observed the successor menu.
            # Only the request visible before this act was consumed; marking
            # a freshly observed successor as acted makes the next numeric
            # choice look stale despite being exactly what we rendered.
            acted_id = call.read_request_id or call.pre_pending_id
            if acted_id:
                call.consumed_request_id = acted_id
                previous_acted_id = getattr(ctx.client, "_acted_request_id", None)
                ctx.client._acted_request_id = acted_id
                if call.resolution_deferred:
                    call.optimistic_acted_id = (acted_id, previous_acted_id)
                    # The settle reads below release it if the receipt
                    # proves the act did not run (_release_unrun_act_mark).
                    ctx.client._unconfirmed_act_mark = (
                        result.get("action_nonce"), acted_id, previous_acted_id)

    # The agent's next story-moving action ends a rewind's hold, as its next
    # wait does. A control the act leaves behind (a restored screen) may not
    # release it in the game. The act owns exactly the hold it was admitted
    # on, released once its execution is confirmed: never before, and never
    # a newer rewind's hold.
    pre_status = _playback_status(call.pre_state_result or {})
    admitted_hold = (pre_status.get("rewind_hold") if call.operation == "act" and isinstance(pre_status, dict)
                     and type(pre_status.get("rewind_hold")) is int else None)

    def release_admitted_hold():
        nonlocal admitted_hold
        if (admitted_hold is None or not _result_succeeded(result)
                or result.get("transaction_state") not in {"applied", "settled"}):
            return False
        if not _act_advances_rewind(result):
            return False
        hold, admitted_hold = admitted_hold, None
        # A short command, bounded by the call's transport budget: the
        # settle that confirmed the act may have used the result budget.
        limit = (float(call.transport_deadline) if isinstance(call.transport_deadline, (int, float))
                 else call.act_deadline)
        return _release_rewind_hold(ctx, min(limit, time.monotonic() + 2.0), hold=hold)

    # Confirmed already: the reply then reads on at the agent's pacing.
    release_admitted_hold()

    # Follow up with wait() or state() if requested.
    if call.do_wait and _result_succeeded(result) and "wait" not in result:
        resolved_as = (
            call.deferred_resolution
            if call.resolution_deferred and call.deferred_resolution
            else result.get("resolved_as", "choice")
        )
        button_context = resolved_as == "button" or call.pre_was_button_only
        settle_params = params
        if result.get("action_nonce") and not params.get("action_nonce"):
            settle_params = dict(params)
            settle_params["action_nonce"] = result["action_nonce"]
        _settle_after_successful_act(
            ctx,
            result,
            settle_params,
            _PostActSettleContext(
                button_context=button_context,
                pre_state_sig=call.pre_state_sig,
                pre_rendered=call.pre_state_result,
                pre_pending_id=call.pre_pending_id,
                acted_request_id=call.read_request_id or call.pre_pending_id,
                pre_was_button_only=call.pre_was_button_only,
                pre_act_seq=call.pre_act_seq,
                pre_screen_presentation=call.pre_screen_presentation,
            ),
        )
        # The settle drain carries the transaction's FINAL state.  Promote it
        # unconditionally: an apply-probe that caught "applied" otherwise left
        # the act result claiming a pending transaction that had since settled.
        wait_result = result.get("wait") or {}
        transaction = _transaction_view(
            ((wait_result.get("_data") or {}).get("transaction"))
            or (wait_result.get("transaction") if isinstance(wait_result, dict) else None)
        )
        if not isinstance(transaction, dict):
            transaction = {
                key: wait_result[key]
                for key in (
                    "action_nonce", "action_id", "transaction_state",
                    "resolved_as", "resolved_label", "label", "request_id",
                )
                if isinstance(wait_result, dict) and key in wait_result
            }
        if transaction and transaction.get("action_nonce") in (
            None, result.get("action_nonce"),
        ):
            result["transaction"] = transaction
            for key in (
                "action_nonce", "action_id", "transaction_state",
                "resolved_as", "resolved_label", "label", "request_id",
                "error", "reason",
                *sorted(ADJUSTMENT_RESULT_FIELDS | DRAG_RESULT_FIELDS | EXTERNAL_LINK_RESULT_FIELDS | TIMER_RESULT_FIELDS),
            ):
                if key in transaction:
                    result[key] = transaction[key]
            if "pending" in transaction:
                result["transaction_pending"] = transaction["pending"]
        # Confirmed only by the settle: release the admitted hold now, and
        # the reply no longer claims it.
        if release_admitted_hold():
            for shown in (result, result.get("wait")):
                if isinstance(shown, dict):
                    shown.pop("pacing_guidance", None)
        # act(wait=True) returns only once a follow-up act would be admitted —
        # or says that it would not.  See _await_act_admission.
        # Settle composition can already expose the successor menu while its
        # private metadata still names the consumed request. Repair that
        # response boundary while the act budget can still fund the one
        # authoritative /state read. Admission polling may consume the
        # remainder of the budget afterwards.
        if result.get("resolved_as") == "button" or _act_receipt_did_not_run(result.get("transaction") or result):
            # A button, or an act that did not run, leaves the request live.
            call.consumed_request_id = None
        _bind_returned_pending(
            ctx,
            result,
            deadline=call.act_deadline,
            acted_request_id=call.consumed_request_id,
        )
        _await_act_admission(ctx, result, deadline=call.act_deadline)
        # A long opening transition can exhaust the quiet window while
        # Start is still applied. Admission can then settle it without
        # delivering the first line. Leave that line for the next wait.
        if result.get("_story_entry") and not _rendered_has_story_text(result):
            _note_story_left_open(result)
        if time.monotonic() >= call.act_deadline:
            _mark_act_result_timeout(
                result,
                actionable_decision=_returned_decision_is_actionable(
                    ctx,
                    result,
                    call.read_request_id or call.pre_pending_id,
                ),
            )
        if call.resolution_deferred:
            if result.get("resolved_as"):
                if ctx.hooks.after_act:
                    result = ctx.hooks.after_act(
                        result["resolved_as"], call.target_str, result,
                    )
                if result.get("resolved_as") != "button":
                    acted_id = call.read_request_id or call.pre_pending_id
                    if acted_id:
                        ctx.client._acted_request_id = acted_id
                elif call.optimistic_acted_id is not None:
                    # The optimistic "this answered a choice" mark was wrong:
                    # the shim resolved a screen button, which leaves the
                    # pending request live.  Restore what we overwrote.
                    marked, previous = call.optimistic_acted_id
                    if getattr(ctx.client, "_acted_request_id", None) == marked:
                        ctx.client._acted_request_id = previous
    return result


def _drain_previous_action_before_act(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Hand back unread predecessor output before accepting another choice."""
    next_nonce = getattr(ctx.client, "_next_auto_action_nonce", None)
    nonce = next_nonce() if callable(next_nonce) else None
    if not nonce or nonce == call.params.get("action_nonce"):
        return None
    # Each read is short so streaming predecessor story is handed back
    # promptly. A predecessor that is silent but still settling usually
    # finishes within seconds; refusing after one 3 s read sent agents a
    # "has not finished" for a menu that was ready a moment later, so a
    # silent one gets further reads from the act budget (time kept to submit).
    now = time.monotonic()
    drain_deadline = min(call.act_deadline, now + 3.0)
    silent_deadline = min(now + _ACT_DRAIN_PREVIOUS_S,
                          max(drain_deadline, call.act_deadline - _ACT_RETRY_MIN_REMAINING_S),
                          call.act_deadline)
    checked = set()
    while nonce and nonce != call.params.get("action_nonce"):
        checked.add(nonce)
        remaining = drain_deadline - time.monotonic()
        if remaining <= 0:
            return {"ok": False, "_act_not_submitted": True, "error":
                    "Did not submit the requested action: earlier receipts "
                    "are still being checked. Call {} before choosing again.".format(tool_ref("wait"))}
        previous = handle_wait(ctx, {
            "action_nonce": nonce,
            "timeout": remaining,
            "_result_deadline": drain_deadline,
            "_return_on_admission": True,
            "_pre_action_drain": True,
            "format": call.params.get("format", ctx.output_format),
        })
        # A drained correction or lifecycle row is delivered output too; the
        # act must not go ahead and discard it.
        if _consumed_delivery(previous, snapshots=False) or previous.get("status") or previous.get("error"):
            break
        transaction = previous.get("transaction")
        if not isinstance(transaction, dict):
            transaction = _transaction_from_result(previous)
        if (transaction.get("transaction_state") not in {"settled", "failed", "rejected"}
                and not transaction.get("admission_open")):
            if time.monotonic() < silent_deadline:
                drain_deadline = min(silent_deadline, time.monotonic() + 3.0)
                continue
            # A bounded drain is not proof that the first input finished.
            # Only the bridge's receipt can release this predecessor; an
            # unchanged screen may still have a click waiting to execute.
            previous.update(ok=False, _act_not_submitted=True,
                reason="previous_action_pending",
                error="Did not submit the requested action: the previous action "
                      "has not finished. Call {} before "
                      "choosing again.".format(_wait_ref(nonce)))
            return previous
        # A still-open but empty screen receipt must not prevent Close,
        # nor hide unread output owned by a later outstanding action.
        nonce = next((item for item in getattr(ctx.client, "_active_action_nonces", ())
                      if item not in checked), None)
    else:
        return None
    previous["ok"] = False
    previous["_act_not_submitted"] = True
    if _pending_auto_advancing(previous) and not previous.get("error"):
        previous["error"] = "Did not submit the requested action: the previous action has output to read first."
        return previous
    previous["error"] = (
        "Did not submit the requested action: the previous action has output "
        "to read first. Read this response, then choose from the current controls."
    ) if not previous.get("error") else (
        "Did not submit the requested action: " + str(previous["error"]))
    return previous


def _annotate_binding_support_refusal(result: dict, call: _ActCall) -> dict:
    """Describe the selected control's support, never change its admission."""
    if result.get("success") is True or not (
            result.get("ok") is False or result.get("success") is False or result.get("error")):
        return result
    wait = result.get("wait")
    transaction = wait.get("transaction") if isinstance(wait, dict) else None
    if (isinstance(transaction, dict) and result.get("action_nonce")
            and transaction.get("action_nonce") == result["action_nonce"]
            and transaction.get("transaction_state") in ("failed", "rejected")
            and transaction.get("reason") is not None):
        result["reason"] = transaction["reason"]
    selected = call.expected_interaction
    # Resolution may already have rewritten idx/is_numeric to a canonical ID
    # before refusing its changed binding. Attribution uses the caller's number.
    original_target = str(call.target).strip()
    original_number = (int(original_target)
                       if original_target.isascii() and original_target.isdigit() else None)
    if selected is None and original_number is not None:
        shown = [row for row in (call.table.controls or [])
                 if row.get("number") == original_number and row.get("source") == "button"]
        if len(shown) == 1:
            # Presentation snapshots omit binding fields; use the caller's
            # original canonical rows, captured before our refresh.
            rows = call.table.interactions or []
            matches = [row for row in rows if row.get("source") == "button"
                       and row.get("index") == shown[0].get("index")
                       and ("id" not in row or row.get("id") == shown[0].get("id"))
                       and row.get("display_label") == shown[0].get("label")]
            if len(matches) == 1:
                selected = matches[0]
    if (selected or {}).get("source") == "button" and selected.get("binding_support") == "identity_only":
        result["binding_support"] = "identity_only"
        result["binding_guidance"] = (
            "This control includes actions without a binding snapshot. "
            "Default policy may execute them with binding_validation=unverified; operator strict mode refuses them. "
            "Re-read state before another action; repeated refusal may need binding support. "
            "This does not identify the cause of this refusal.")
    return result


def handle_act(ctx: HandlerContext, params: dict) -> dict:
    invalid = _act_target_mode_error(params)
    if invalid is not None:
        return invalid
    result = _act_with_auto_retry(ctx, params)
    publish(ctx, result, kind="act")
    return result


# Pre-dispatch refusals that prove nothing ran. Client-side decision checks
# refuse before any submission; stale_surface counts only with a
# delivery="not_sent" receipt for the same attempt.
_ACT_PRE_SUBMISSION_REFUSALS = frozenset({"stale_numbered_surface", "stale_presented_surface"})


_ACT_RETRY_BACKOFF_S = 0.3


_ACT_DRAIN_PREVIOUS_S = 15.0


_ACT_RETRY_MIN_REMAINING_S = 2.0


def _act_retry_setting(ctx: HandlerContext, name: str, default):
    """Context field, then VNFLIGHT_<NAME> environment variable, then default."""
    value = getattr(ctx, name, None)
    if value is not None:
        return value
    raw = os.environ.get("VNFLIGHT_" + name.upper())
    if raw is None:
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        return type(default)(raw)
    except (TypeError, ValueError):
        return default


# Result fields that carry consumed events; an automatic retry would discard them.
_ACT_CONSUMED_DELIVERY_KEYS = (
    "text", "screen_text", "story", "unread_story", "overlay_note", "command_results",
    "command_result_note", "delivery_gaps", "delivery_note", "control_notice", "closure_note",
)


def _agent_facing_lifecycle(rows: object) -> bool:
    """Any delivered lifecycle row other than a known one the renderer gives
    no line (fails closed: an unknown shape counts as unread)."""
    from .format import LIFECYCLE_ROW_TYPES, _timeline_boundary_text
    return any(not (isinstance(row, dict) and row.get("type") in LIFECYCLE_ROW_TYPES
                    and _timeline_boundary_text(row) is None)
               for row in rows or ())


def _consumed_delivery(result: object, *, snapshots: bool = True) -> bool:
    """Whether a result already carries events the stream will not serve again.

    One rule for every place that could replace or discard a result: the
    act retry, the pre-action drain and result promotion. Story, screen text,
    stat/inventory deltas, ending and lifecycle rows, once-only overlay
    rows, late command corrections, delivery gaps and control notices. A
    lifecycle row with no line for the agent (gameplay_confirmed, a
    consumer signal; format._timeline_boundary_text) is not unread output:
    gate y on ca873de refused act("No, keep playing") over one. A
    top-level "status" may be a transaction state string; only a dict of
    deltas counts. snapshots=False leaves out the rendered text keys (a
    panel's screen text is the current surface, not an occurrence); story
    there still counts through _delivered_output.
    """
    if not isinstance(result, dict):
        return False
    keys = _ACT_CONSUMED_DELIVERY_KEYS if snapshots else tuple(
        key for key in _ACT_CONSUMED_DELIVERY_KEYS
        if key not in ("text", "screen_text", "story", "unread_story", "overlay_note"))
    data = result.get("_data") if isinstance(result.get("_data"), dict) else {}
    nested = result.get("wait") if isinstance(result.get("wait"), dict) else {}
    def delivered(source, key):
        value = source.get(key)
        # "(no new events)" is the empty-result placeholder, not story
        # (counting it blocked every frame-deadline retry).
        return bool(value) and not (isinstance(value, str) and value.strip() == "(no new events)")
    for source in (result, data, nested):
        if (source.get("_delivered_output") or source.get(_OVERLAY_DELIVERIES_KEY)
                or source.get("endings") or _agent_facing_lifecycle(source.get("lifecycle"))
                or source.get("control_notices")
                or (isinstance(source.get("status"), dict) and source.get("status"))):
            return True
        if any(delivered(source, key) for key in keys):
            return True
    return False


def _act_retryable_refusal(result: object) -> str | None:
    """The typed reason when a refused attempt provably did not run."""
    if not isinstance(result, dict):
        return None
    if _consumed_delivery(result):
        # Something was already drained into this result (story, or a late
        # command correction such as "Save was NOT written"): a retry would
        # replace the result and lose it for good, since its events are
        # consumed. The refusal goes to the agent
        # with what it carries through normal delivery.
        return None
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else None
    reason = (transaction or {}).get("reason") or result.get("reason")
    if (reason in _ACT_PRE_SUBMISSION_REFUSALS and transaction is None
            and not result.get("action_nonce")):
        return reason
    if reason != "stale_surface":
        return None
    record = transaction or result
    nonce = result.get("action_nonce")
    if (not nonce or record.get("action_nonce", nonce) != nonce
            or record.get("transaction_state", result.get("transaction_state")) != "failed"):
        return None
    from .action_outcome import outcome_evidence, evidence_not_executed
    evidence = outcome_evidence(result)
    # Not sent, or refused by the shim before anything ran. A
    # receipt that is neither needs explicit execution_applied=False: a
    # reason alone does not make a retry safe.
    if (evidence_not_executed(evidence)
            and (evidence.delivery == DELIVERY_NOT_SENT or evidence.applied is False)):
        return reason
    return None


def _act_attempt_record(result: dict, reason: str | None, outcome: str) -> dict:
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    detail = (transaction.get("defer_reason") or result.get("defer_reason")
              or (result.get("stale_details") or {}).get("change"))
    record = {"nonce": result.get("action_nonce"), "reason": reason, "outcome": outcome,
              "at": round(time.time(), 3)}
    if detail:
        record["detail"] = detail
    return record


def _act_with_auto_retry(ctx: HandlerContext, params: dict) -> dict:
    """Absorb a provably transient pre-dispatch refusal with one fresh attempt.

    The retry is a
    complete new attempt through the same pipeline, so the agent's presented
    decision (request, surface, occurrences, timeline, owner, instance, reset,
    epoch) is re-validated exactly as before; a real change refuses again with
    nothing executed. Only the original act call retries.
    """
    limit = _act_retry_setting(ctx, "act_auto_retry_limit", 1)
    enabled = _act_retry_setting(ctx, "act_auto_retry", True) and params.get("auto_retry", True) is not False
    if (not enabled or not isinstance(limit, int) or limit <= 0
            or params.get("action_nonce") is not None or _COMPOSING_ACT_RESPONSE.get()):
        return _handle_act_composed(ctx, params)
    started = time.monotonic()
    deadline = started + _act_result_timeout(params)
    for key in ("_result_deadline", "_transport_deadline"):
        if isinstance(params.get(key), (int, float)):
            deadline = min(deadline, float(params[key]))
    # The table the agent was shown, before attempt 1 can change anything.
    shown_table = table_record(ctx.client)
    shown_table = shown_table if isinstance(shown_table, dict) else {}
    attempt_params = dict(params, _result_deadline=deadline)
    attempt_params.pop("auto_retry", None)
    resolved = {}
    result = _handle_act_composed(ctx, dict(attempt_params, _retry_match=resolved))
    attempts = []
    for _ in range(min(limit, 2)):
        reason = _act_retryable_refusal(result)
        if reason is None:
            break
        attempts.append(_act_attempt_record(result, reason, "refused"))
        time.sleep(max(0.0, min(_ACT_RETRY_BACKOFF_S, deadline - time.monotonic() - _ACT_RETRY_MIN_REMAINING_S)))
        # Cancellation, session ownership and the original deadline are
        # re-checked immediately before the fresh submission.
        if (_act_interrupt_requested(ctx)
                or deadline - time.monotonic() < _ACT_RETRY_MIN_REMAINING_S):
            attempts[-1]["retry"] = "skipped"
            break
        from .presented_table import retry_rebind
        number = retry_number(params.get("target"), _act_target_mode(params), shown_table, resolved)
        frozen = retry_rebind(ctx, deadline, shown_table, number) if number is not None else None
        if frozen is None:
            attempts[-1]["retry"] = "skipped"
            attempts[-1]["skip"] = ("target not unique in the shown table" if number is None
                                    else "decision changed or story arrived")
            break
        if _act_interrupt_requested(ctx):
            attempts[-1]["retry"] = "skipped"
            break
        previous = attempts[-1]["nonce"]
        # Pinned: the shown row's number on the frozen, equivalent table. The
        # nonce still names the caller's request: repeating it is recovery.
        result = _handle_act_composed(ctx, dict(attempt_params, target=str(number), by="number",
                                                _retry_presented=frozen,
                                                _request_selector=(params.get("target"), _act_target_mode(params))))
        if previous and isinstance(result, dict) and result.get("action_nonce"):
            superseded = getattr(ctx.client, "_act_superseded", None)
            if not isinstance(superseded, dict):
                superseded = {}
                ctx.client._act_superseded = superseded
            superseded[previous] = result["action_nonce"]
            while len(superseded) > 64:
                superseded.pop(next(iter(superseded)))
    if not attempts:
        return result
    if not isinstance(result, dict):
        return result
    final_reason = _act_retryable_refusal(result)
    skipped = attempts[-1].get("retry") == "skipped"
    if not skipped:
        from .action_outcome import action_verdict
        kind = action_verdict(result).kind
        outcome = ("refused" if final_reason or kind == "refused"
                   else kind if kind in ("failed", "unconfirmed", "pending") else "submitted")
        attempts.append(_act_attempt_record(result, final_reason, outcome))
    result = dict(result)
    result["attempts"] = attempts
    last = attempts[-1]["outcome"]
    result["retry"] = ("skipped" if skipped
                       else "succeeded" if last == "submitted" else last)
    if _act_retry_setting(ctx, "act_retry_notes", False) and result["retry"] != "skipped":
        first = attempts[0]
        result["retry_note"] = "(auto-retry {}: first attempt refused as {}{})".format(
            result["retry"], first["reason"], "; " + str(first["detail"]) if first.get("detail") else "")
    return result


def handle_drag(ctx: HandlerContext, params: dict) -> dict:
    """Resolve both drag endpoints from one presented surface."""
    selectors = []
    for name in ("source", "target"):
        value = params.get(name)
        if type(value) not in (int, str) or not str(value).strip():
            return refusal("invalid_drag_target", "{} must be a control number, label or ID.".format(name),
                           operation="drag")
        selectors.append(str(value).strip())
    invalid = _act_target_mode_error(params, ("source", "target"))
    if invalid is not None:
        return dict(invalid, operation="drag")
    normalized = dict(params, source=selectors[0], target=selectors[0], drop_target=selectors[1])
    result = _handle_act_composed(ctx, normalized, operation="drag")
    result.setdefault("operation", "drag")
    publish(ctx, result, kind="act")
    return result


def handle_adjust(ctx: HandlerContext, params: dict) -> dict:
    """Apply a finite adjustment position through the ordinary action lifecycle."""
    import math
    value = params.get("value")
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except (OverflowError, ValueError, TypeError):
        valid = False
    if not valid:
        return refusal("invalid_adjustment_value", "value must be a finite number, not a boolean or string.")
    invalid = _act_target_mode_error(params)
    if invalid is not None:
        return invalid
    result = _handle_act_composed(ctx, params, operation="adjust")
    result.setdefault("operation", "adjust")
    result.setdefault("requested_value", value)
    publish(ctx, result, kind="act")
    return result


def _handle_act_composed(ctx: HandlerContext, params: dict, *, operation: str = "act") -> dict:
    """Project the latest submission, even when a recovery helper caught its error."""
    from .action_outcome import ACTION_SUBMISSION, ActionSubmission
    from .client import action_requires_observation, UNCONFIRMED_ACTION_RETIREMENTS
    submission = ActionSubmission()
    prior_nonce = params.get('action_nonce')
    prior_uncertain = action_requires_observation(ctx.client, prior_nonce)
    token = ACTION_SUBMISSION.set(submission)
    try:
        try:
            result = _handle_act_pipeline(ctx, params, operation=operation)
        except Exception as exc:
            if submission.command is None and not prior_uncertain:
                raise
            submission.failure = exc
            result = submission.result
        # A failed preflight concerns this retry, not the earlier send. Only a
        # definitive receipt (which clears the client's uncertain record) can
        # settle that nonce. Do not invent "did not act" from an unreadable
        # screen, an expired local deadline, or a refused replacement payload.
        # The bridge's deduplicated receipt for this nonce is that evidence,
        # an applied one too (the click ran; its next screen may still be
        # settling, and the reply says to wait for it).
        from .action_outcome import action_verdict
        definitive = (isinstance(result, dict)
            and result.get('action_nonce') == prior_nonce
            and (result.get('transaction_state') in {'settled', 'failed', 'rejected'}
                 or action_verdict(result).kind in ('pending', 'applied'))
            and result.get('deduplicated') is True)
        if (submission.command is None and prior_uncertain and not definitive
                and action_requires_observation(ctx.client, prior_nonce)):
            retired = getattr(ctx.client, '_auto_action_nonce_retired', {}).get(prior_nonce) in UNCONFIRMED_ACTION_RETIREMENTS
            from .action_outcome import unresolvable_action_guidance
            return dict(ok=False, success=False, action_nonce=prior_nonce,
                transaction_state='acceptance_unknown', outcome_unconfirmed=True,
                pending=not retired, auto_selection_retired=retired,
                reason=((result or {}).get("reason") if (result or {}).get("reason") in {
                    "nonce_payload_mismatch", "nonce_payload_unavailable"} else
                    'outcome_unconfirmed' if retired else 'action_observation_failed'),
                mutation_may_have_applied=True,
                retry_refusal=result,
                error='The earlier action may have applied. This retry could not determine its outcome.',
                warning=unresolvable_action_guidance() if retired else 'Observe the same action with {}; do not submit a new nonce.'.format(_wait_ref(prior_nonce)))
        if submission.failure is None or submission.command is None:
            return result
        nonce = submission.command['nonce']
        for receipt in (result, submission.response):
            if not isinstance(receipt, dict):
                continue
            transaction = receipt.get('transaction')
            transaction = transaction if isinstance(transaction, dict) else receipt
            receipt_nonce = receipt.get('action_nonce') or transaction.get('nonce')
            if (receipt_nonce == nonce and transaction.get('transaction_state') in {'settled', 'failed', 'rejected'}):
                return dict(receipt, warning='The action receipt is retained, but its presentation failed: ' + str(submission.failure))
        ctx.client._uncertain_act_commands[nonce] = submission.command
        ctx.client._track_action_nonce(nonce)
        return dict(ok=False, success=False, action_nonce=nonce,
            transaction_state='acceptance_unknown', outcome_unconfirmed=True,
            reason='action_observation_failed', mutation_may_have_applied=True,
            error='The action was submitted, but its result could not be observed: ' + str(submission.failure),
            warning='Observe the same action with {}; do not submit a new nonce.'.format(_wait_ref(nonce)))
    finally:
        ACTION_SUBMISSION.reset(token)


def _handle_act_pipeline(ctx: HandlerContext, params: dict, *, operation: str = "act") -> dict:
    """Pick a visible choice or screen button.

    When ``wait`` is True (the default, controlled by ``ctx.act_wait``),
    the handler automatically follows up with a wait() call and merges
    the story events and next decision point into the result.
    """
    target = params.get("target")
    if isinstance(target, bool):
        return refusal("invalid_target", "Invalid 'target': use a control number or label, not a boolean")
    if type(target) not in (str, int) or not str(target).strip():
        return refusal("invalid_target", "target must be a non-empty control number, label or ID.")
    if "accept_timeout" in params:
        import math
        value = params["accept_timeout"]
        try:
            valid = type(value) in (int, float) and math.isfinite(value) and value > 0
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            return refusal("invalid_accept_timeout", "accept_timeout must be a finite number greater than zero.")

    # One deadline covers preflight reads, acceptance, settlement, recovery,
    # and the final admission probe. Previously each stage minted a fresh
    # timeout, so a 60-second act routinely returned after ~75 seconds under
    # load from parallel games and recovery branches could extend it further.
    params = dict(params)
    _act_invocation = _act_invocation_from_params(params)
    # The story hand-back's anchor.  Stamped once, here, so every stage that
    # can hold the act open (the scoped receipt drain, the two story drains,
    # the settle loop) measures the same bound from the same instant.
    params.setdefault("_act_issued_at", time.monotonic())
    _act_deadline = time.monotonic() + _act_result_timeout(params)
    _transport_deadline = params.get("_transport_deadline")
    if isinstance(_transport_deadline, (int, float)):
        _act_deadline = min(_act_deadline, float(_transport_deadline))
    # act now receives a _result_deadline from the MCP servers the same way
    # wait does.  It BOUNDS the act budget and never extends it, so a caller
    # that asks for a long timeout still cannot outlive its own tools/call.
    _caller_result_deadline = params.get("_result_deadline")
    if isinstance(_caller_result_deadline, (int, float)):
        _act_deadline = min(_act_deadline, float(_caller_result_deadline))
    params["_result_deadline"] = _act_deadline
    _timed_out = _act_preflight_timeout_result(params)
    if _timed_out is not None:
        return _timed_out
    from .action_outcome import ACTION_SUBMISSION, action_request_fingerprint
    # Identity is what the caller sent; an automatic retry executes a rebound
    # numeric selector under that same identity.
    request_target, request_mode = params.get("_request_selector") or (target, _act_target_mode(params))
    request_fingerprint = action_request_fingerprint(
        request_target, operation, value=params.get("value"), drop_target=params.get("drop_target"),
        by=request_mode)
    ACTION_SUBMISSION.get().request_fingerprint = request_fingerprint

    call = _ActCall(
        params=params,
        target=target,
        operation=operation,
        act_deadline=_act_deadline,
        act_invocation=_act_invocation,
        transport_deadline=_transport_deadline,
    )
    # Every read and internal wait from here on is act composition: only the
    # composed response below binds the caller's next numeric act.
    composition_token = _COMPOSING_ACT_RESPONSE.set(_COMPOSING_ACT_RESPONSE.get() + 1)
    try:
        nonce = params.get("action_nonce")
        if operation != "drag" and nonce and callable(getattr(ctx.client, "action_transaction", None)):
            observed = ctx.client.action_transaction(
                nonce, timeout=min(3.0, _remaining_act_result_timeout(params)))
            if isinstance(observed, dict):
                if observed.get("request_fingerprint") != request_fingerprint:
                    return refusal("nonce_payload_mismatch" if observed.get("request_fingerprint")
                                   else "nonce_payload_unavailable",
                                   "This nonce already names an action whose original selector does not "
                                   "match this request. Use {} to read that action's "
                                   "outcome; no replacement was submitted.".format(_wait_ref(nonce)),
                                   action_nonce=nonce)
                # The receipt owns the original action even after its menu is
                # gone. Do not re-resolve a number or label on the new surface.
                result = dict(observed)
                if _coerce_bool(params.get("wait"), ctx.act_wait):
                    waited = handle_wait(ctx, dict(params, action_nonce=nonce,
                        timeout=_remaining_act_result_timeout(params), _min_wait=0))
                    from .action_outcome import action_outcome
                    if (action_outcome(dict(observed)) in ("applied", "failed")
                            and action_outcome(waited) in ("unconfirmed", "refused", "pending")):
                        # A failed or timed-out read (outage, transaction read
                        # timeout) cannot disprove the definitive receipt just
                        # read: keep its outcome, with the story the wait did
                        # read, and say the follow-up read failed.
                        from .presentation_lane import bridge_outage_message
                        from .result_json import _LIFTED_WAIT_KEYS
                        for key in _LIFTED_WAIT_KEYS:
                            if key in waited and key not in result:
                                result[key] = waited[key]
                        outage = bridge_outage_message(
                            ctx, lead="This action's recorded outcome is shown; then the bridge")
                        result["warning"] = ((waited["warning"] + " " + outage)
                                             if waited.get("warning") else outage)
                    else:
                        result = waited
                result.update(action_nonce=nonce, deduplicated=True)
                return _with_act_receipt_number(result, target, operation, _act_target_mode(params))
        from .drag_history import DragHistoryError, drag_history_refusal
        try:
            cached = ((getattr(ctx.client, "_uncertain_act_commands", {}) or {}).get(params.get("action_nonce"))
                      or (getattr(ctx.client, "_drag_commands", {}) or {}).get(params.get("action_nonce"))) if operation == "drag" else None
        except DragHistoryError:
            return drag_history_refusal(params.get("action_nonce"))
        if cached:
            args = cached.get("args") or {}
            if (args.get("operation") != "drag"
                    or (args.get("source_selector"), args.get("target_selector")) != (params["source"], params["drop_target"])
                    or args.get("target_mode", "auto") != _act_target_mode(params)):
                return refusal("nonce_payload_mismatch",
                               "This nonce belongs to another drag pair; nothing was submitted.",
                               operation="drag")
            call.target_str, call.drag_target = args["id"], args["target_id"]
            call.do_wait = _coerce_bool(params.get("wait"), ctx.act_wait)
            call.expected_interaction = args.get("expected_interaction")
            call.expected_target_interaction = args.get("expected_target_interaction")
            call.expected_decision = args.get("decision")
            call.drag_cached = True
            phases = ()
        elif operation == "drag":
            phases = (_drain_previous_action_before_act, _read_pre_act_surface, _resolve_drag_pair)
        else:
            phases = (_drain_previous_action_before_act, _read_pre_act_surface, _resolve_act_target,
                      _snapshot_pre_act_sequence, _bind_numeric_act_target)
        for phase in phases:
            phase_refusal = phase(ctx, call)
            if (isinstance(phase_refusal, dict)
                    and phase_refusal.get("reason") in ("stale_numbered_surface", "target_not_visible")
                    and _live_decision_lead_up_unread(ctx, call)):
                # The live decision's lead-up has rows the reader has not
                # seen (the same fence state and label acts use): read them
                # with wait; a state read would withhold the controls too.
                phase_refusal = refusal(
                    "unread_story",
                    "Did not act: unread story comes first. Call {} before choosing.".format(tool_ref("wait")),
                    **{key: phase_refusal[key] for key in
                       ("_stale_numeric_act", "stale_details", "_target_not_visible_at_act")
                       if key in phase_refusal})
            if phase_refusal is not None:
                if phase_refusal.get("_act_not_submitted"):
                    # A refusal built from an earlier act's wait keeps that
                    # act's transaction and nonce for recovery; the fields
                    # promoted from it describe the predecessor, not this act.
                    for key in _TRANSACTION_PROMOTED_KEYS:
                        if key not in ("action_nonce", "action_id"):
                            phase_refusal.pop(key, None)
                    phase_refusal.update(action_submitted=False, execution_applied=False,
                                   delivery=DELIVERY_NOT_SENT)
                elif phase_refusal.get("error") or phase_refusal.get("ok") is False:
                    phase_refusal.setdefault("execution_applied", False)
                    phase_refusal.setdefault("delivery", DELIVERY_NOT_SENT)
                if phase_refusal.get("_act_not_submitted") and (
                        _rendered_has_story_text(phase_refusal) or phase_refusal.get("status")):
                    _bind_returned_pending(ctx, phase_refusal, deadline=call.act_deadline)
                # Not every pre-submission return is a refusal: the numeric
                # auto-advance recovery returns a SUCCESSFUL result carrying
                # the story that raced the click, and it used to skip the
                # finalize pass entirely.  A test run's seven marker-less acts
                # are that return (~13.2 s: a 1.5 s state-change probe plus
                # the recovery drain's 10 s cap).  Refusals are unaffected --
                # every pass in finalize is a no-op on a result with no
                # transaction.
                return _annotate_binding_support_refusal(finalize_act_presentation(
                    phase_refusal, actionable_decision=False), call)

        try:
            _submit_act(ctx, call)
            if call.finished:
                return _annotate_binding_support_refusal(call.result, call)
            result = _settle_act_after_submission(ctx, call, call.result)
        except _PresentationSuperseded as stopped:
            # A nested settle read lost the lane: the act's own receipt, not
            # that read, is what the takeover reply reports.
            raise _PresentationSuperseded(_act_result_after_takeover(call.result, stopped.result))

        # Polling and settle helpers may finish by restoring the consumed
        # request's bookkeeping even though the composed response visibly
        # carries a successor menu.  Numeric input belongs to what the caller
        # received, so make that response boundary authoritative.
        _bind_returned_pending(
            ctx,
            result,
            deadline=call.act_deadline,
            acted_request_id=call.consumed_request_id,
        )
        _stop_bridge_unreachable_act(ctx, result)
        result = _with_act_receipt_number(_annotate_binding_support_refusal(finalize_act_presentation(
            result,
            actionable_decision=_returned_decision_is_actionable(
                ctx,
                result,
                call.read_request_id or call.pre_pending_id,
            ),
        ), call), target, operation, call.by)
        # Keep the caller's number for a split act/wait. The engine's index
        # and the next menu's number can both differ from the displayed one.
        # An act resent after a lost reply comes back deduplicated: same act,
        # same number, so only a number already kept stays.
        nonce = result.get("action_nonce")
        numbers = getattr(ctx.client, "_action_numbers_by_nonce", None)
        if (numbers is not None and result.get("presented_number")
                and nonce in ctx.client._active_action_nonces):
            numbers.setdefault(nonce, result["presented_number"])
        return result
    except Exception as exc:
        from .action_outcome import ACTION_SUBMISSION
        ACTION_SUBMISSION.get().result = call.result
        raise
    finally:
        _COMPOSING_ACT_RESPONSE.reset(composition_token)


def _live_decision_lead_up_unread(ctx: HandlerContext, call) -> bool:
    """The act's pre-read found the live decision behind rows the reader has
    not seen: state withheld it, its bound read flagged the lead-up, or this
    client holds such rows. Number and label refusals then say to call wait.
    """
    data = getattr(call, "pre_data", None)
    if not isinstance(data, dict):
        return False
    return bool(data.get("unread_story") or data.get("_prefix_unread")
                or queued_rows_precede_decision(ctx.client, decision_seq(data)))


def _act_result_after_takeover(act: Any, read: Any) -> dict:
    """The act's result with whatever its interrupted settle read had seen.

    The act's nonce and transaction win; a newer receipt for the same nonce
    in the read (a settle wait's transaction) replaces the older one. The
    read's own error is not the act's.
    """
    act = act if isinstance(act, dict) else {}
    if not isinstance(read, dict) or read is act:
        return dict(act)
    merged = {key: value for key, value in read.items()
              if key not in ("ok", "success", "error", "reason", "error_reason", "_tool_error")}
    merged.update(act)
    newer = _transaction_view(((read.get("_data") or {}).get("transaction"))
                              or read.get("transaction"))
    if (isinstance(newer, dict) and newer.get("action_nonce")
            and newer.get("action_nonce") == act.get("action_nonce")):
        merged["transaction"] = newer
        # The receipt's own evidence replaces the admission's: a settled drag
        # is no longer execution_pending, and only what it reports is claimed.
        for key in ("resolved_as", "error", "reason", "execution_pending",
                    *_TRANSACTION_PROMOTED_KEYS):
            if key in newer:
                merged[key] = newer[key]
        if "pending" in newer:
            merged["transaction_pending"] = newer["pending"]
        _normalize_terminal_act_result(merged)
    return merged


def _recover_numeric_act_during_autoadvance(
    ctx: HandlerContext,
    pre_rendered: dict | None,
    pre_state_sig: tuple | None,
    params: dict,
) -> dict | None:
    """Recover act(N) when the numbered single-choice already auto-advanced.

    We intentionally do not forward the raw number to the shim here: during
    narration the live focus list may contain unrelated nav buttons. Instead,
    use the same post-advance recovery path a transient shim error would use.
    """
    result = {
        "success": False,
        "ok": False,
        "error": "No active choice request for choice resolution",
        "_numeric_autoadvance_race": True,
    }
    recovered = _recover_failed_act_after_advance(
        ctx,
        result,
        pre_rendered,
        pre_state_sig,
        params,
    )
    return recovered if recovered.get("_recovered_after_advance") else None


# Per-call refusal evidence: {"shown": table chosen from, "preread": surface
# the act checked}. Set by public_handler inside the presentation lane.
_ACT_REFUSAL_CAPTURE = ContextVar("vnflight_act_refusal_capture", default=None)
