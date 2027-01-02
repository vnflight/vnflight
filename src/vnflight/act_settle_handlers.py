"""Post-action settling, verdict/admission waiting, probe resolution, and failed-act recovery handlers."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any
import uuid

from .act_resolution import (
    _button_label_for_rendered_index,
    _choice_label_for_rendered_index,
    _target_was_visible_before_act,
)
from .act_settle import (
    CHOICES_NOT_READY, _next_step_note,
    WAIT_IDLE_SECONDS,
    _ACT_SETTLE_CONTINUE,
    _ACT_SETTLE_HANDBACK_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_QUIET_SECONDS,
    _act_settle_deadline,
    _mark_act_story_continues,
    act_story_handback_hint,
    navigation_receipt_completed,
    note_wait_again,
    strip_wait_again_notes,
    story_handback_seconds,
)
from .action_outcome import DELIVERY_NOT_SENT
from .client import drain_stale_pending_request
from .format import (
    build_wait_data,
    format_wait_text,
    tool_ref,
)
from .overlay_presentation import (
    _STORY_RENDER_SECTIONS_KEY,
    _merge_passive_overlay_text,
)
from .presentation import (
    clear_presentation,
    merge_story_rows,
    public_story_rows,
)
from .presentation_lane import presentation_wait
from .presented_table import (
    AWAITING_SUCCESSOR,
    _pending_request_id,
    clear_binding,
    private_read,
)
from .read_handlers import (
    HandlerContext,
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
    _has_actionable_rendered_state,
    _meaningful_rendered_output,
    _nothing_shown_yet,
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
    should_adopt_button_probe_render,
    wait_for_stable_change,
)
from .wait_handlers import (
    _STORY_READ,
    _drain_story_gap_after_choice_action,
    _drop_outdated_empty_note,
    _drop_auto_taken_from_act_result,
    _judge_act_settle,
    _merge_newer_render,
    _result_succeeded,
    handle_wait,
)
from .wait_reconcile import (
    _SCRIPT_STORY_MARKER,
    _carries_once_sent_story,
    _TRANSACTION_RESULT_RECOVERY_KEYS,
    _TRANSACTION_VIEW_DROPPED_KEYS,
    _apply_transaction_to_output,
    _carry_delivery_gaps,
    _complete_story_sections,
    _merge_followup_story_sections,
    _merge_status_output,
    _merged_command_results,
    _merged_occurrences,
    _pending_id_from_data,
    _set_command_results,
    _transaction_from_result,
    _transaction_view,
    decide_settle_render_story_retention,
)
from .act_binding_handlers import (
    _ACT_APPLY_PROBE_SECONDS,
    _act_failure_reason_is,
    _act_interrupt_requested,
    _call_transactional_act,
    _consumed_delivery,
    _drain_trailing_story_before_decision,
    _drop_unreachable_controls,
    _merge_probed_transaction,
    _note_story_left_open,
    _read_caption_at_story_window,
    _refresh_missing_screen_text_from_state,
    _remaining_act_result_timeout,
    _remaining_story_pause,
    _state_signature,
    _story_window,
    _withhold_act_decision_behind_unread_story,
)


_TRANSIENT_ACT_RECOVERY_WAIT_CAP = 10


_ACT_APPLY_PROBE_POLL_SECONDS = 0.1


# Fields the bridge owns on a transaction record.  Everything else on a
# settled/applied record is the shim's resolution metadata, which the act
# result carries at the top level exactly as the legacy command_result did.
_TRANSACTION_BOOKKEEPING_KEYS = frozenset({
    "action_nonce", "action_id", "slot_id", "reset_generation",
    "current_reset_generation", "submitted_target", "request_fingerprint", "transaction_state",
    "initial_request_id", "accepted_at", "applied_at", "accepted_event_seq", "settled_by",
    "pending", "ok", "success", "deduplicated", "ended", "reason",
    "blocking_action_id", *_TRANSACTION_VIEW_DROPPED_KEYS,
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


def _adopt_settle_render(result: dict, newer: dict, *, stale_scrape_risk: bool) -> None:
    """Adopt a settle pass's newer screen (one rule for every post-act pass)."""
    keep_story, previous_is_script_story = decide_settle_render_story_retention(
        result, newer, stale_scrape_risk=stale_scrape_risk
    )
    result["wait"] = newer
    _merge_newer_render(result, newer, keep_story=keep_story)
    result[_SCRIPT_STORY_MARKER] = bool(
        _carries_once_sent_story(newer)
        or (keep_story and previous_is_script_story)
    )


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


def record_superseded_act(client: Any, original: str, replacement: str) -> None:
    """Remember that asking for *original* means asking for its retry."""
    superseded = getattr(client, "_act_superseded", None)
    if not isinstance(superseded, dict):
        superseded = client._act_superseded = {}
    superseded[original] = replacement
    while len(superseded) > 64:
        superseded.pop(next(iter(superseded)))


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
            record_superseded_act(ctx.client, original_nonce, retry_nonce)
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


def _state_screens(state_result: Any) -> list:
    """The screens a rendered state shows; a state without a screen repeats no text."""
    data = state_result.get("_data") if isinstance(state_result, dict) else None
    return (data.get("_visible_screens") if isinstance(data, dict) else None) or []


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
                live_screens=_state_screens(state_result),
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
        # A button beside the menu (Inventory) can close it as well: that is no
        # choice, and a panel it opens does not end a wait.
        note_wait_again(
            result,
            "The menu closed, but the next screen is not up yet. Call {} to see it.".format(tool_ref("state"))
            if button_context
            else "The choice was taken. Call {} for the game's next screen.".format(tool_ref("wait")),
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
                result["warning"] = _next_step_note(CHOICES_NOT_READY, tool_ref("wait"))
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
            result["warning"] = _next_step_note(CHOICES_NOT_READY, tool_ref("wait"))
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


# Each read ends at the idle limit or at a change; this only bounds the loop.
_FIRST_LINE_READS = 20


def _read_on_to_first_line(ctx: HandlerContext, result: dict, params: dict) -> None:
    """An action whose reply would be empty reads on, as the wait it would ask for.

    A finished click proves only that the game took it. A fade, a pause or a
    video can stand between it and its first line. The read ends like any
    wait: at a line that waits, a decision, or the idle limit.
    """
    for _ in range(_FIRST_LINE_READS):
        transaction = _transaction_view(result.get("transaction"))
        if (not transaction or transaction.get("transaction_state") != "settled"
                or not _nothing_shown_yet(result) or _act_interrupt_requested(ctx)):
            return
        if _remaining_story_pause(params) <= 0.1:
            return
        shared = _STORY_READ.get() is not None
        read = handle_wait(ctx, {
            # The shared clock ends the read; without one its idle limit does.
            "timeout": (_remaining_act_result_timeout(params) if shared
                        else _remaining_story_pause(params)),
            "_result_deadline": _act_settle_deadline(params), "_min_wait": 1,
            "_ordinary_only": True, "_ordinary_action_id": transaction.get("action_id"),
            "format": params.get("format", ctx.output_format),
        })
        if read.get("error") and not read.get("_interrupted"):
            return
        prior = result.get("wait") or {}
        strip_wait_again_notes(result)
        _merge_newer_render(result, read, keep_story=True)
        receipt = (prior.get("_data") or {}).get("transaction") or prior.get("transaction")
        if receipt and not ((read.get("_data") or {}).get("transaction") or read.get("transaction")):
            # handle_act reads the act's final transaction from result["wait"].
            read = dict(read, transaction=receipt)
        result["wait"] = read
        if read.get("_interrupted"):
            result["_interrupted"] = True
            return
        if not shared:
            return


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
        _read_on_to_first_line(ctx, result, params)
        _drop_outdated_empty_note(result)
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
