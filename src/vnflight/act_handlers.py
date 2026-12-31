"""Act, drag, and adjust pre-act resolution, submission, auto-retry, and pipeline handlers."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import os
import time
from typing import Any

from .act_resolution import (
    _act_sameness,
    _act_target_mode,
    _act_target_mode_error,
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
from .act_settle import drag_receipt_completed
from .action_outcome import (
    DELIVERY_NOT_SENT,
    refusal,
)
from .decision import decision_interactions
from .delivery_ownership import ActionDeliveryOwnership
from .format import (
    _normalize_interaction_disabled,
    tool_ref,
)
from .overlay_presentation import (
    _reset_timeline_context,
    _story_render_sections,
)
from .presentation import (
    is_story_progress,
    presentation_decision,
    presentation_snapshot,
)
from .presentation_lane import _PresentationSuperseded
from .presented_table import (
    PresentedTable,
    _COMPOSING_ACT_RESPONSE,
    _pending_request_id,
    publish,
    read_table,
    retry_number,
    shown_fence,
    shown_target_current,
    table_record,
)
from .read_handlers import (
    HandlerContext,
    _bridge_unavailable_reply,
    _decision_prefix_delivered,
    _release_rewind_hold,
    handle_state,
)
from .settle import (
    _call_with_timeout,
    _pending_auto_advancing,
    _playback_status,
    _rendered_has_story_text,
)
from .shim_schema import (
    ADJUSTMENT_RESULT_FIELDS,
    DRAG_RESULT_FIELDS,
    EXTERNAL_LINK_RESULT_FIELDS,
    TIMER_RESULT_FIELDS,
)
from .wait_handlers import (
    _act_receipt_did_not_run,
    _merge_newer_render,
    _result_succeeded,
    _wait_ref,
    _with_act_receipt_number,
    handle_wait,
)
from .wait_reconcile import (
    _TRANSACTION_PROMOTED_KEYS,
    _TRANSACTION_RESULT_RECOVERY_KEYS,
    _normalize_terminal_act_result,
    _reconcile_readback_fields,
    _transaction_from_result,
    _transaction_view,
)
from .act_binding_handlers import (
    _ACT_APPLY_PROBE_SECONDS,
    _act_failure_reason_is,
    _act_interrupt_requested,
    _act_preflight_timeout_result,
    _act_result_timeout,
    _bind_returned_pending,
    _call_transactional_act,
    _consumed_delivery,
    _mark_act_result_timeout,
    _note_story_left_open,
    _remaining_act_result_timeout,
    _returned_decision_is_actionable,
    _state_signature,
    _transient_act_error,
    decision_seq,
    finalize_act_presentation,
    queued_rows_precede_decision,
)
from .act_settle_handlers import (
    _PostActSettleContext,
    _await_act_admission,
    _predicted_act_resolution,
    _probe_act_resolution,
    _recover_failed_act_after_advance,
    _retry_failed_act_after_resync,
    record_superseded_act,
    _settle_after_successful_act,
    _stop_bridge_unreachable_act,
)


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


def _reservation_ended_refusal(ctx: HandlerContext) -> dict:
    """An ended reservation has no live controls; say what is known about
    the process the same way wait did."""
    from .action_outcome import reservation_ended_refusal
    return reservation_ended_refusal(getattr(ctx.client, "_stream_process", None))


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
            if recovered.get("_recovered_after_advance"):
                return recovered
            bind_refusal = dict(bind_refusal or refusal(
                "nothing_numbered",
                "Did not act: nothing is numbered. Read state again.",
            ))
            _merge_newer_render(bind_refusal, recovered, keep_story=True, adopt_state=False)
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
            record_superseded_act(ctx.client, previous, result["action_nonce"])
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
            # A missing receipt permits recovery of the original request only.
            # Compare before resolving a different selector to the same row.
            prior = observed if isinstance(observed, dict) else (
                getattr(ctx.client, "_uncertain_act_commands", {}).get(nonce)
                or getattr(ctx.client, "_accepted_act_commands", {}).get(nonce))
            if prior is not None and prior.get("request_fingerprint") != request_fingerprint:
                return refusal("nonce_payload_mismatch" if prior.get("request_fingerprint")
                               else "nonce_payload_unavailable",
                               "This nonce already names an action whose original selector does not "
                               "match this request. Use {} to read that action's "
                               "outcome; no replacement was submitted.".format(_wait_ref(nonce)),
                               action_nonce=nonce)
            if isinstance(observed, dict):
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
                    and phase_refusal.get("reason") in (
                        "stale_numbered_surface", "target_not_visible", "ambiguous_target")
                    and _live_decision_lead_up_unread(ctx, call)):
                # The live decision's lead-up has rows the reader has not
                # seen (the same fence state and label acts use): read them
                # with wait; a state read would withhold the controls too.
                phase_refusal = refusal(
                    "unread_story",
                    "Did not act: unread story comes first. Call {} before choosing.".format(tool_ref("wait")),
                    **{key: phase_refusal[key] for key in
                       ("_stale_numeric_act", "_target_not_visible_at_act")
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
    Without a recovery, returns what its wait consumed for the caller's
    refusal to carry, or None when it consumed nothing.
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
    if recovered.get("_recovered_after_advance") or _consumed_delivery(recovered, snapshots=False):
        return recovered
    return None


# Per-call refusal evidence: {"shown": table chosen from, "preread": surface
# the act checked}. Set by public_handler inside the presentation lane.
_ACT_REFUSAL_CAPTURE = ContextVar("vnflight_act_refusal_capture", default=None)
