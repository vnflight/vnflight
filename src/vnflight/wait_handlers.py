"""Wait, story-handback, transcript-rescue, and render-continuity handlers."""

from __future__ import annotations

from dataclasses import field
import inspect
import json
import re
import time
from typing import Any

from .act_resolution import (
    _all_options_disabled_hint,
    _disabled_options_state,
    _game_menu_page_note,
    _numbered_choice_labels,
)
from .act_settle import (
    GAME_WORKING, MORE_STORY, NEXT_STEP_NOTES, NOT_READY, _next_step_note,
    STORY_READ_SECONDS,
    _ACT_PRE_GAMEPLAY_WAIT_SECONDS,
    _mark_act_story_continues,
    _post_action_sample_is_after,
    act_story_handback_hint,
    note_wait_again,
    story_handback_seconds,
)
from .action_outcome import refusal
from .action_surface import auto_reading_line, request_decision_id, video_playing
from .call_scope import cancellation_requested
from .client import actionable_state_snapshot
from .format import (
    automatic_scene_hint,
    build_wait_data,
    discovery_wait_suffix,
    format_wait_text,
    names_tool,
    tool_ref,
)
from .format_primitives import shown_control_descriptions
from .lifecycle import has_actionable_screen_buttons
from .overlay_presentation import (
    _OVERLAY_DELIVERIES_KEY,
    _book_drained_overlay_events,
    _drop_rendered_screen_occurrence_events,
    _game_state_proves_overlay_closed,
    _get_screen,
    _merge_passive_overlay_text,
    _render_overlay_deliveries,
)
from .presentation import (
    clear_presentation,
    copy_presentation,
    presentation_value,
    set_presentation,
)
from .presentation_lane import _preemptible_on_events, presentation_wait
from .presented_table import publish, read_table
from .read_handlers import (
    HandlerContext,
    _auto_taken_labels,
    _closing_lines_unread,
    _closure_note,
    _decision_prefix_delivered,
    _name_input_hook_rows,
    _observe_timeline_boundaries,
    _release_rewind_hold,
    _remember_delivered_actionable_screen,
    _timeline_boundary_action_owners,
    _unclaimed_reservation_result,
)
from .render_text import render_game_label
from .settle import (
    STORY_READ,
    StoryWindow,
    WaitStoryHandback,
    _ActSettleObserver,
    _SKIP_SAMPLE,
    _call_with_timeout,
    _clamp_chunk_to_handback,
    _delivered_rollback_hold,
    _has_actionable_rendered_state,
    _line_awaits_click,
    _nothing_shown_yet,
    _playback_status,
    _meaningful_rendered_output,
    _only_menu_shortcut,
    _owned_passage_continues,
    _pending_auto_advancing,
    _rendered_game_controls,
    _rendered_has_script_story,
    _rendered_has_story_text,
    _story_tail_has_boundary,
    _story_transition_drain_deadline,
    _story_transition_idle_deadline,
    _story_transition_wait_params,
    _visible_output_signature,
    button_labels,
    is_single_enter_screen,
)
from .wait_reconcile import (
    _WITHHELD_DECISION_FIELDS,
    _add_title_guidance,
    _adopt_render,
    _adopt_render_keeping_story,
    _apply_transaction_to_output,
    _build_current_decision_data,
    _build_decision_state_data,
    _clear_stale_screen_text_for_current_decision,
    _declared_modal_panels,
    _drop_auto_taken_scene_row,
    _has_open_menu_page,
    _keep_rejected_render_occurrences,
    _merge_decision_data,
    _modal_panel_screen_is_stale,
    _pending_id_from_data,
    _reconcile_status_stats_with_current,
    _strip_live_surface,
    _suppress_resolved_synthetic_choice,
    _suppress_title_return_store_resets,
    _surface_external_link_uncertainty,
    _surface_transport_suspension,
    _title_wait_hint,
    _transaction_from_result,
    _transaction_view,
    apply_drop_auto_taken_from_act_result,
    compute_late_transcript_anchor_seq,
    decide_unnamed_pending_merge,
    filter_already_rescued_events,
    resolve_closed_stream_process,
    select_late_transcript_candidates,
    should_forget_auto_taken_at_decision,
    trim_rescued_transcript_seqs,
)


def _refresh_single_enter_screen(
    ctx: HandlerContext, screen: dict | None, gs: dict | None, *, deadline: float | None = None,
) -> tuple[dict | None, dict | None]:
    """Replace transient one-button Enter screens with fresher menu state."""
    if not is_single_enter_screen(screen):
        return screen, gs

    stop_at = time.monotonic() + 2.0
    if isinstance(deadline, (int, float)):
        stop_at = min(stop_at, float(deadline))
    while True:
        remaining = max(0.0, stop_at - time.monotonic())
        if remaining <= 0:
            return screen, gs
        fresh_gs = gs
        fresh_screen = screen
        try:
            fresh_gs = _call_with_timeout(ctx.client.game_state, min(2.0, remaining))
        except Exception:
            pass
        try:
            remaining = max(0.0, stop_at - time.monotonic())
            fetched = _get_screen(ctx, timeout=min(2.0, remaining)) \
                if remaining > 0 else None
            if fetched:
                fresh_screen = fetched
        except Exception:
            pass

        gs_buttons = (fresh_gs or {}).get("screen_buttons") or []
        gs_labels = [str(b.get("label", "")).strip() for b in gs_buttons if str(b.get("label", "")).strip()]
        screen_labels = button_labels(fresh_screen)
        if len(gs_labels) > 1 or (screen_labels and screen_labels != ["Enter"]):
            return fresh_screen, fresh_gs

        if time.monotonic() >= stop_at:
            return fresh_screen, fresh_gs
        time.sleep(min(0.2, max(0.0, stop_at - time.monotonic())))


def _latest_pending_request_event(events: list[dict] | None) -> dict | None:
    """Return the newest actionable request carried by a scoped drain.

    A transaction may settle before its successor request is captured in
    ``settled_pending``. The request still arrives in the transaction's
    ordered event stream, including its durable id. Retaining the older
    ``WaitResult.pending`` while enriching it with the successor's live labels
    creates a split-brain menu: visually new, but actionable as the old id.
    """
    finished = set()
    for event in reversed(events or []):
        if not isinstance(event, dict):
            continue
        if event.get("type") in {"input_resolved", "choice_resolved", "choice_withdrawn", "pending_request_retired"}:
            finished.add(event.get("request_id"))
            continue
        if event.get("type") not in {
            "choice_request", "choices", "input_request",
        }:
            continue
        if event.get("id") and event["id"] not in finished:
            return event
    return None


_NOTHING_NEW = "Nothing new since your last action. Use wait for what comes next."


def _drop_outdated_empty_note(result: dict) -> None:
    """A later read filled the reply that this sentence called empty."""
    if result.get("brief") == _NOTHING_NEW and not _nothing_shown_yet(result):
        result.pop("brief")


def _ensure_empty_scoped_wait_receipt(rendered: dict, params: dict) -> None:
    """Make every empty explicit-nonce receipt honest and actionable."""
    transaction = rendered.get("transaction")
    if not isinstance(transaction, dict):
        transaction = _transaction_from_result(rendered)
    if (
        params.get("action_nonce") is None
        or rendered.get("error")
    ):
        return
    state = transaction.get("transaction_state")
    if state in {"failed", "rejected"}:
        reason = transaction.get("error") or transaction.get("reason")
        suffix = ": {}".format(reason) if reason else "."
        rendered["error"] = "Transaction {}{}".format(state, suffix)
        from .action_outcome import action_recovery
        if action_recovery(rendered) != "state":
            rendered.pop("warning", None)
        return
    if rendered.get("warning"):
        return
    visible = bool(
        _rendered_has_story_text(rendered)
        or _has_actionable_rendered_state(rendered)
        or (rendered.get("_title_boundary") and rendered.get("buttons")
            and transaction.get("settled_by") == "title_successor")
        or rendered.get("status")
        or rendered.get("brief")
    )
    if visible or rendered.get("stream_closed"):
        return
    if str(rendered.get("text") or "").strip() == "(no new events)":
        rendered.pop("text", None)
    if state == "settled":
        if (rendered.get("_title_boundary") and rendered.get("buttons")
                and transaction.get("settled_by") == "native_choice_screen_successor"):
            controls = (rendered.get("_data") or {}).get("_title_controls")
            rendered["brief"] = _game_menu_page_note() if _has_open_menu_page(controls) else _title_wait_hint()
            return
        disabled_only = _disabled_options_state(rendered)
        if disabled_only:
            # The game is waiting on a menu it shows greyed out (as at
            # Roadwarden's rockslide and ford, where the way on was Travel).
            # Waiting brings nothing more there.
            rendered["brief"] = ("Nothing more is coming from this action. "
                                 + _all_options_disabled_hint(disabled_only))
            return
        rendered["brief"] = _NOTHING_NEW
        return
    if transaction.get("admission_open"):
        rendered["brief"] = (
            "The prior transaction no longer blocks new actions and has no "
            "additional output. Use wait for the current scene or decision."
        )
        return
    nonce = transaction.get("action_nonce") or params.get("action_nonce")
    rendered["warning"] = _settling_warning(nonce)


# Shown when a chronology/ownership fence withheld a decision this wait would
# otherwise have presented.  Without it the agent sees story, no menu, and no
# reason -- indistinguishable from the game simply not being at a choice.
def _withheld_decision_hint() -> str:
    return ("Earlier story is still arriving; the current menu is withheld until it "
            "is shown. Call {} again.".format(tool_ref("wait")))


def _ensure_withheld_decision_hint(rendered: dict) -> None:
    """Explain a decision this wait deliberately did not present.

    Reuses the single agent-facing ``warning`` field (rendered ahead of story
    by render_tool_result_text). A real error or a more specific warning
    already set by the scoped-receipt/recovery passes always wins.
    """
    if rendered.get("error") or rendered.get("warning"):
        return
    rendered["warning"] = _withheld_decision_hint()


_STORY_READ = STORY_READ


class _StoryWindow(StoryWindow):
    def __init__(self, since, seconds, idle_seconds, *, now=None):
        super().__init__(
            since, seconds, idle_seconds,
            now=now, clock=lambda: time.monotonic(),
        )


class _WaitStoryHandback(WaitStoryHandback):
    def __init__(self, inner, **kwargs):
        kwargs.setdefault("clock", lambda: time.monotonic())
        super().__init__(inner, **kwargs)


def _timeout_argument_error(params):
    import math
    for key in ("timeout", "result_timeout"):
        value = params.get(key)
        if value is None:
            continue
        try:
            valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
        except OverflowError:
            valid = False
        if not valid:
            return refusal("invalid_timeout", "{} must be a finite nonnegative number.".format(key))
    return None


def _act_receipt_did_not_run(transaction) -> bool:
    """A terminal act receipt that leaves its request unanswered.

    A failed receipt counts only with explicit non-execution evidence; one
    without it keeps the request consumed (fail closed).
    """
    from .action_outcome import action_not_executed
    return (isinstance(transaction, dict)
            and transaction.get("transaction_state") in {"failed", "rejected"}
            and action_not_executed(transaction))


def _release_unrun_act_mark(ctx: HandlerContext, transaction) -> None:
    """Undo a deferred act's "request answered" mark once it proves it did not run.

    A deferred act marks its request answered when the bridge accepts it, so
    the settle reads skip that request as consumed. If the receipt then says
    the act did not run (the shim's stale-surface refusal), the
    request is still the live decision. Keeping the mark made this read
    render the menu from unnamed live rows without a numeric binding, and
    the next act("1") was refused as "no numbered controls have been
    presented" right after numbers were shown.
    """
    mark = getattr(ctx.client, "_unconfirmed_act_mark", None)
    if (not isinstance(mark, tuple) or not isinstance(transaction, dict)
            or transaction.get("action_nonce") != mark[0]
            or transaction.get("transaction_state") not in {"applied", "settled", "failed", "rejected"}):
        return
    ctx.client._unconfirmed_act_mark = None
    _nonce, marked, previous = mark
    if _act_receipt_did_not_run(transaction) and getattr(ctx.client, "_acted_request_id", None) == marked:
        ctx.client._acted_request_id = previous


@presentation_wait
def handle_wait(ctx: HandlerContext, params: dict) -> dict:
    """Wait for story events and/or a decision point."""
    invalid = _timeout_argument_error(params)
    if invalid is not None:
        return invalid
    if "action_nonce" in params and not str(params["action_nonce"] or "").strip():
        return refusal("invalid_arguments", "action_nonce must be non-empty when supplied.")
    wait_started_at = time.monotonic()
    timeout = params.get("timeout", 60)
    if timeout is None:
        timeout = 60
    result_deadline = params.get("_result_deadline")
    if isinstance(result_deadline, (int, float)):
        timeout = min(
            max(0.0, float(timeout)),
            max(0.0, float(result_deadline) - time.monotonic()),
        )
    caller_deadline = wait_started_at + max(0.0, float(timeout))
    wait_deadline = None
    if params.get("_public_wait") and not params.get("action_nonce"):
        # The caller's wait resumes a rewind's held pacing, inside its own
        # budget: an expired or zero-timeout wait changes nothing.
        wait_deadline = caller_deadline
        _release_rewind_hold(ctx, min(wait_deadline, wait_started_at + 2.0))
    on_events = _preemptible_on_events(
        ctx, params.get("_on_events") or ctx.hooks.on_event)
    window = _STORY_READ.get()
    _act_handback = bool(params.get("_act_story_handback"))
    _handback_since = params.get("_handback_since", wait_started_at)
    _handback_seconds = params.get("_handback_seconds")
    if window is not None:
        _handback_since = window.started
        _handback_seconds = window.seconds
    elif not isinstance(_handback_seconds, (float, int)):
        _handback_seconds = story_handback_seconds(None)
    _idle_seconds = window.idle_seconds if window else None
    story_handback = _WaitStoryHandback(
        on_events,
        seconds=_handback_seconds,
        armed=(window is not None or (
            (params.get("action_nonce") is None or _act_handback)
            and not params.get("_ordinary_only")
            and _handback_since + _handback_seconds < wait_started_at + float(timeout))),
        since=_handback_since,
        idle_seconds=_idle_seconds,
        answered_requests=params.get("_answered_requests", ()),
    )
    story_handback.caption_probe = params.get("_caption_probe")
    min_wait = params.get("_min_wait", 0)
    if wait_deadline is not None:
        timeout = max(0.0, wait_deadline - time.monotonic())
    if window is not None:
        # Even a disarmed clock (a decision was seen) needs time to bind it.
        timeout = min(timeout, max(0.0, window.started + STORY_READ_SECONDS - time.monotonic()))
    wait_kwargs = {
        "timeout": timeout,
        "on_events": story_handback,
        "min_wait": min_wait,
    }
    if isinstance(params.get("_input_boundary"), tuple):
        wait_kwargs["input_boundary"] = params["_input_boundary"]
    if params.get("action_nonce") is not None:
        wait_kwargs["action_nonce"] = params["action_nonce"]
        if params.get("_pre_action_drain") or params.get("_act_story_handback"):
            wait_kwargs["include_unowned_prefetch"] = True
        if params.get("_return_on_admission"):
            # Act path only (see _settle_wait_after_action): stop waiting on a
            # transaction the bridge has already agreed to admit past.  Never
            # set for a plain wait — late story must stay drainable there.
            wait_kwargs["return_on_admission"] = True
    if params.get("_ordinary_only"):
        wait_kwargs["ordinary_only"] = True
        if params.get("_ordinary_action_id") is not None:
            wait_kwargs["ordinary_action_id"] = params["_ordinary_action_id"]
    # A rewind's reply reads on through its landing's frame (stream position).
    deliver_through = params.get("_deliver_through")
    if type(deliver_through) is int:
        wait_kwargs["deliver_through"] = deliver_through
        poll_serial_at_start = getattr(ctx.client, "_state_poll_serial", 0)
    # The client can auto-select a persisted --no-wait operation and retire
    # it during this call. Remember ownership before that terminal drain.
    active_at_wait_start = set(getattr(ctx.client, "_active_action_nonces", ()) or ())
    # Only the caller's own wait() may return early at the decision it was
    # already shown; an act's settle waits read on.
    public = bool(params.get("_public_wait"))
    # wait() retires completed nonces before returning their transactions.
    receipt_numbers = dict(getattr(ctx.client, "_action_numbers_by_nonce", {})) if public else {}
    caller_wait = public and not params.get("action_nonce")
    if caller_wait:
        ctx.client._caller_wait = True
    try:
        result = ctx.client.wait(**wait_kwargs)
    finally:
        if caller_wait:
            ctx.client._caller_wait = False
    transaction = getattr(result, "transaction", None)
    _release_unrun_act_mark(ctx, transaction)
    if (isinstance(transaction, dict)
            and transaction.get("reason") in ("reservation_pending", "unsupported_engine")
            and not result.events):
        return _unclaimed_reservation_result(ctx.client)
    raw_stream_closed = bool(getattr(result, "stream_closed", False))
    # Rows were read, then a read failed (the bridge stopped answering, or the
    # story could not be read): the rows are delivered, no decision follows them.
    read_stopped_by = getattr(result, "stop_reason", None)
    outage_after_story = read_stopped_by in ("bridge_unavailable", "story_read_failed")
    observation_unavailable = bool(outage_after_story or (isinstance(transaction, dict)
        and transaction.get("transaction_state") == "read_unavailable"))
    foreign_action_boundary = bool(
        getattr(result, "foreign_action_boundary", False) or observation_unavailable)

    # The wait timeout governs bridge observation. Keep all subsequent state
    # composition reads under one additional, bounded budget instead of
    # allowing several independent two-second reads to stack under load.
    composition_deadline = result_deadline
    if not isinstance(composition_deadline, (int, float)):
        composition_deadline = time.monotonic() + 2.0
    if observation_unavailable:
        composition_deadline = time.monotonic()

    boundary_transaction = getattr(result, "transaction", None)
    boundary_action_nonce = (
        boundary_transaction.get("action_nonce")
        if isinstance(boundary_transaction, dict) else None
    )
    boundary_action_id = (
        boundary_transaction.get("action_id")
        if isinstance(boundary_transaction, dict) else None
    )
    prefix_action_id = params.get("_ordinary_action_id")
    if (
        prefix_action_id is None
        and params.get("action_nonce") is not None
    ):
        prefix_action_id = boundary_action_id
    (
        preserve_action_nonce,
        preserve_action_nonces,
        preserve_action_id,
    ) = _timeline_boundary_action_owners(
        ctx,
        getattr(result, "events", None),
        fallback_action_nonce=boundary_action_nonce,
        fallback_action_id=boundary_action_id,
    )
    _observe_timeline_boundaries(
        ctx,
        getattr(result, "events", None),
        preserve_action_nonce=preserve_action_nonce,
        preserve_action_nonces=preserve_action_nonces,
        preserve_action_id=preserve_action_id,
    )
    _drop_rendered_screen_occurrence_events(ctx, result)
    _drop_already_rescued_transcript_events(ctx, result)
    if not foreign_action_boundary:
        foreign_action_boundary = bool(
            _merge_late_transcript_events(
                ctx,
                result,
                deadline=composition_deadline,
                ordinary_action_id=prefix_action_id,
                action_scoped=bool(
                    params.get("action_nonce") is not None
                    or params.get("_ordinary_only")
                ),
            )
        )
    delivered_overlays = _book_drained_overlay_events(ctx, result)
    event_pending = _latest_pending_request_event(result.events)
    effective_pending = (
        None if foreign_action_boundary else event_pending or result.pending
    )
    input_live = None
    if not foreign_action_boundary and any(
        isinstance(request, dict) and request.get("type") == "input_request"
        for request in (event_pending, result.pending)
    ):
        # Request events are history. Their resolution may have been delivered
        # by the preceding act and removed from this event window. Input is
        # owned by the bridge's live state, never reconstructed from that window.
        effective_pending = result.pending
        pending_timeout = max(0.0, min(2.0, composition_deadline - time.monotonic()))
        if pending_timeout > 0:
            try:
                live = _call_with_timeout(ctx.client.state, pending_timeout)
                if isinstance(live, dict) and "pending_request" in live:
                    effective_pending = live["pending_request"]
                    input_live = live
            except Exception:
                pass  # Retain the pending snapshot from the completed poll.
    # Only a fence that actually removed a decision owes the agent an
    # explanation; a boundary with nothing pending changed nothing visible.
    withheld_decision = bool(
        foreign_action_boundary and (event_pending or result.pending))
    # Lifecycle facts and endings are rows in result.events (rendered in
    # story order); only stream closure is a flag, and it is a fact.
    data = build_wait_data(result.events, effective_pending, raw_stream_closed)
    if input_live is not None:
        # The input owner's live read is a composition read too (FR-32).
        _mark_closing_from_state(ctx, data, input_live)
    if (foreign_action_boundary and not raw_stream_closed
            and getattr(ctx.client, "_stream_closed_seen", False)
            and getattr(ctx.client, "_prefetched_events", None)):
        # A scoped receipt stopped before the final rows. The next wait
        # drains them, even if the process exited before archival.
        data["_closure_pending"] = True
    if getattr(ctx.client, "reservation_ended", False):
        _strip_live_surface(data)
        if raw_stream_closed:
            data.update(stream_closed=True, reservation_ended=True)
        else:
            # A composition read saw the archive; its final rows are not
            # delivered yet, so this result does not claim the closure.
            data["_closure_pending"] = True
    _remember_stream_process(ctx, data)
    # Record occurrence output before current controls add a persistent panel
    # snapshot. Re-reading that snapshot must not prevent its Close action.
    delivered_output = bool(data.get("story") or data.get("status")
                            or data.get("_screen_texts"))
    # A plain wait may receive the bridge's most recently settled transaction
    # as diagnostic context.  That receipt belongs to an earlier act and must
    # not leak into an unrelated Back/state cycle. Explicitly scoped waits
    # and completions owned at entry retain their receipts.
    raw_transaction = getattr(result, "transaction", None)
    transaction = _transaction_view(raw_transaction)
    owned_action = (caller_wait and transaction
                    and transaction.get("action_nonce") in active_at_wait_start)
    owned_click = (owned_action and transaction.get("resolved_as") == "button"
                   and transaction.get("click_executed") is True)
    owned_choice = (owned_action and transaction.get("resolved_as") == "choice"
                    and _receipt_renderable(transaction))
    if (
        params.get("action_nonce") is None
        and transaction
        and transaction.get("transaction_state") == "settled"
        and transaction.get("settled_by") != "external_link_returned"
        and not (owned_click or owned_choice)
        and not (transaction.get("operation") in {"adjust", "drag"}
                 and transaction.get("action_nonce") in active_at_wait_start)
    ):
        transaction = None
    if transaction:
        data["transaction"] = transaction

    # Fetch the current rendered state.  build_state_data() is the canonical
    # wait/state decision pipeline: game_state > pending snapshot > screen.
    def remaining(cap: float) -> float:
        if cancellation_requested():
            return 0.0
        if not isinstance(composition_deadline, (int, float)):
            return cap
        return max(
            0.0,
            min(cap, float(composition_deadline) - time.monotonic()),
        )

    gs = None
    gs_timeout = remaining(2.0) if not foreign_action_boundary else 0.0
    if gs_timeout > 0:
        try:
            gs = _call_with_timeout(ctx.client.game_state, gs_timeout)
        except Exception:
            pass
    # A settle follow-up can exhaust its budget after polling. Render the
    # complete observation already obtained by that poll, not a request-only
    # reconstruction which loses both the controls and their authority.
    cached_state = getattr(ctx.client, "last_decision_state", None) or {}
    cached_pending = cached_state.get("pending_request")
    # Event-window and live pending records can carry different delivery stamps.
    # Match the request identity and actionable content, not those stamps.
    use_polled_state = (
        not foreign_action_boundary and gs_timeout <= 0
        and bool(cached_state)
        and request_decision_id(cached_pending) == request_decision_id(effective_pending)
        and actionable_state_snapshot(dict(pending_request=cached_pending))
            == actionable_state_snapshot(dict(pending_request=effective_pending))
    )
    if use_polled_state:
        gs = cached_state.get("game_state")
    screen = (
        getattr(result, "screen", None)
        if not foreign_action_boundary else None
    )
    if isinstance(screen, dict) and screen.get("type") == "game_state":
        # A transaction can settle on a game-state observation. That proves
        # the control surface changed, but carries no rendered panel body.
        # Keep game_state authoritative for controls and fetch real screen
        # content instead of treating this witness as an empty screenshot.
        if not isinstance(gs, dict):
            gs = screen
        screen = None
    if screen is None and not foreign_action_boundary:
        screen_timeout = remaining(2.0)
        screen = _get_screen(ctx, timeout=screen_timeout) \
            if screen_timeout > 0 else None
        if use_polled_state and screen_timeout <= 0:
            screen = cached_state.get("screen")
    if not result.pending:
        screen, gs = _refresh_single_enter_screen(
            ctx, screen, gs, deadline=composition_deadline,
        )

    # Settle delay: a choice request is published before Ren'Py finishes the
    # frame that adds persistent HUD controls. Likewise, closing an overlay may
    # leave one pre-close game_state sample behind. Briefly re-fetch either
    # boundary so the returned decision contains the stable screen controls.
    _had_overlay = (
        (screen and screen.get("overlay_active"))
        or (gs and not gs.get("interactions") and effective_pending))
    _overlay_screen_sample = screen
    _overlay_game_state_sample = gs
    _decision_settle_delay = 0.5 if _had_overlay else 0.15
    if ((_had_overlay or effective_pending)
            and remaining(_decision_settle_delay) > 0):
        time.sleep(remaining(_decision_settle_delay))
        gs_timeout = remaining(2.0)
        refreshed_gs = None
        if gs_timeout > 0:
            try:
                refreshed_gs = _call_with_timeout(
                    ctx.client.game_state, gs_timeout)
                if refreshed_gs is not None:
                    gs = refreshed_gs
            except Exception:
                pass
        screen_timeout = remaining(2.0)
        if screen_timeout > 0:
            refreshed_screen = _get_screen(ctx, timeout=screen_timeout)
            if refreshed_screen is not None:
                screen = refreshed_screen
            if (
                _had_overlay
                and screen
                and (
                    screen.get("overlay_active")
                    or screen.get("modal_screens")
                )
                and _game_state_proves_overlay_closed(
                    effective_pending,
                    refreshed_gs,
                    overlay_screen=screen,
                    previous_game_state=_overlay_game_state_sample,
                )
            ):
                # /screen is a latest-state cache and can remain on an old
                # overlay if its noncritical update was lost. A newer ordered
                # game_state with the exact pending action surface proves the
                # cached overlay no longer owns the interaction.
                # A fresh game-state frame must not let the pre-close cached
                # overlay suppress that live menu.
                screen = None

    # The mirror image of the close case just above: a stamped screen snapshot
    # that predates a panel the live game_state already declares.  Presenting
    # from it drops the panel's whole body, so replace it with a provably
    # later read before anything is composed.
    if not foreign_action_boundary:
        screen = _refresh_modal_panel_screen(
            ctx, screen, gs, deadline=composition_deadline,
        )
    modal_panel_open = bool(_declared_modal_panels(gs))

    lifecycle_context = None
    lifecycle_state = None
    # The shim's explicit main-menu-context sample (rule D2). A mounted
    # "main_menu" screen tag is not provenance: games leave it during play.
    title_boundary = bool(screen and screen.get("main_menu") is True)
    if data.get("stream_closed") or title_boundary or (
        gs and gs.get("progress_frozen")
    ):
        # /game_state serves the previous run's held final snapshot at the
        # title. Pair it with the bridge lifecycle before formatting: the
        # snapshot remains useful to history consumers, but is no longer
        # live state and must not become wait()'s footer.
        state_timeout = remaining(2.0)
        if state_timeout > 0:
            try:
                lifecycle_state = ctx.client.state(timeout=state_timeout)
                lifecycle_context = lifecycle_state.get("context")
            except Exception:
                pass
    if (isinstance(lifecycle_state, dict)
            and str(lifecycle_state.get("status") or "").lower() == "ended"
            and not data.get("stream_closed")):
        # A status read is not a transcript barrier: the game is closing, but
        # its final rows arrive with the next wait, which reports closure.
        _mark_closing_from_state(ctx, data, lifecycle_state)
        if lifecycle_state.get("process"):
            ctx.client._stream_process = lifecycle_state["process"]
    _remember_stream_process(ctx, data)
    if title_boundary and gs and gs.get("progress_frozen"):
        _suppress_title_return_store_resets(
            data, gs, events=getattr(result, "events", None))
    current = {} if foreign_action_boundary else _build_current_decision_data(
        gs=gs,
        screen=screen,
        pending=effective_pending,
        status="waiting_for_input" if effective_pending else "running",
        context=lifecycle_context,
    )
    _bind_current_decision(ctx, current, gs=gs, pending=effective_pending, screen=screen,
                           context=lifecycle_context)
    _reconcile_status_stats_with_current(
        data, current, events=getattr(result, "events", None), game_state=gs)
    _clear_stale_screen_text_for_current_decision(
        data, current, modal_panel_open=modal_panel_open)
    _merge_decision_data(
        data, current, replace_pending=bool(effective_pending))
    if not foreign_action_boundary:
        _replace_stale_pending_from_state(
            ctx, data, deadline=composition_deadline)

    if ctx.hooks.after_wait:
        data = ctx.hooks.after_wait(data, result)

    taken = _auto_taken_labels(ctx, data)
    auto_taken_row_dropped = _drop_auto_taken_scene_row(data, taken)
    if not foreign_action_boundary:
        _merge_current_decision(ctx, data, deadline=composition_deadline)
    _suppress_resolved_synthetic_choice(data, raw_transaction)
    # The merge can restore the very sample just dropped.
    auto_taken_row_dropped = _drop_auto_taken_scene_row(data, taken) or auto_taken_row_dropped
    _forget_auto_taken_at_decision(ctx, data)

    fmt = params.get("format", ctx.output_format)
    if data.get("stream_closed") or data.get("_closure_pending"):
        _strip_live_surface(data)
    _name_input_hook_rows(ctx, data)
    out = format_wait_text(
        data, fmt=fmt, anomalies=ctx.anomaly_visibility)
    if data.get("_closure_pending"):
        out["closure_note"] = _closure_note(ctx, unread=data.get("_closing_unread"))
    out["_delivered_output"] = delivered_output
    if "deliver_through" in wait_kwargs:
        out["_delivered_through"] = ctx.client.delivered_through(deliver_through, poll_serial_at_start)
    out["_title_boundary"] = title_boundary
    out["_foreign_action_boundary"] = foreign_action_boundary
    if delivered_overlays:
        out[_OVERLAY_DELIVERIES_KEY] = _render_overlay_deliveries(delivered_overlays, fmt)
    _merge_passive_overlay_text(
        ctx,
        out,
        screen,
        fmt,
        deadline=composition_deadline,
        sample_live=not foreign_action_boundary,
    )
    _apply_transaction_to_output(out, transaction)
    # Boundary detection uses the structured controls, including modal
    # navigation. Make them available before deciding to drain more story.
    out["_data"] = data
    if (
        (params.get("action_nonce") is not None or (
            owned_click and len(active_at_wait_start) == 1 and _owned_passage_continues(out)
            and not out.get("error") and not out.get("unread_story")
            and not out.get("pending") and not _rendered_game_controls(out)))
        and not params.get("_return_on_admission")
        and transaction
        and transaction.get("transaction_state") == "settled"
        and not _story_tail_has_boundary(out, allow_derived_terminal=True)
        and not getattr(result, "interrupted", False)
        and time.monotonic() < caller_deadline
    ):
        # Transaction settlement says the action took effect; it does not say
        # its presentation has reached the next decision. Start and other
        # kinetic transitions can settle while their remaining story and
        # successor choice are still crossing onto the ordinary event lane.
        tail_params = dict(params)
        tail_params["_result_deadline"] = caller_deadline
        tail_params["_ordinary_only"] = True
        tail_params["_ordinary_action_id"] = transaction.get("action_id")
        tail_params["_allow_empty_story_tail"] = True
        tail_params["_allow_derived_terminal_tail"] = True
        _drain_story_gap_after_choice_action(ctx, out, tail_params, out)
        _apply_transaction_to_output(out, transaction)
        _drop_auto_taken_from_act_result(ctx, out)
    # Tail draining can promote a successor decision with its own binding.
    # Do not overwrite it with the pre-drain snapshot.
    if transaction:
        number = receipt_numbers.get(transaction.get("action_nonce"))
        if number and _receipt_renderable(transaction):
            _with_act_receipt_number(out, number, "act")
        _ensure_transaction_recovery_guidance(out)
    _ensure_empty_scoped_wait_receipt(out, params)
    if withheld_decision and not data.get("_closure_pending"):
        _ensure_withheld_decision_hint(out)
    _present_read(ctx, out, screen, record_presentation=not params.get("_suppress_details", False))
    story_continues = False
    if (
        (story_handback.fired
         or (auto_taken_row_dropped and not _has_actionable_rendered_state(out)))
        and not out.get("pending")
        # A game's own selectable controls (a category of buttons, no menu
        # request, compact ones answered by label) are a decision too.
        and not _rendered_game_controls(out)
        and not out.get("stream_closed")
        and not out.get("_title_boundary")
    ):
        # Same handoff act() gives: the story so far, plus the hint that the
        # next wait continues it.  Suppressed if the composition found a
        # decision after all -- the caller has something to act on and needs
        # no invitation to wait again.
        _mark_act_story_continues(out)
        _plain_settling_continuation(ctx, params, out)
        out.pop("_interrupted", None)
        story_continues = True
    elif story_handback.fired or story_handback.idle_fired:
        # The story window or the inactivity window ended the wait, not an
        # operator. A decision found after a story hand-back is no interrupt
        # either: marking it one made an act's receipt drain skip its settle
        # and receipt merge.
        out.pop("_interrupted", None)
    # Surface the on_events early-exit signal so an integration can tell
    # whether the wait ended naturally (decision point / timeout) or
    # was interrupted by an operator message landing mid-poll.
    elif getattr(result, "interrupted", False):
        out["_interrupted"] = True
    # An idle return is a wait that found nothing too: it gets the same note
    # (a default wait on a held line used to say only "(no new events)").
    if (
        not story_continues
        and not out.get("_interrupted")
        and params.get("action_nonce") is None
        and not params.get("_ordinary_only")
        and gs is not None
        and (lifecycle_state or {}).get("status", "running") == "running"
        and not _story_tail_has_boundary(out)
        # A printed automatic choice already explains the next step.
        # An idle note here could survive after the take arrives.
        and not (out.get("pending") and _pending_auto_advancing(out))
        and not _rendered_game_controls(out)
        and not _rendered_has_story_text(out)
        and not out.get("warning")
        and not out.get("error")
        and not out.get("pacing_guidance")
        and not out.get("closure_note")
    ):
        # A receipt can return before the long-story handback timer fires.
        # Stats alone are not a decision, nor proof that new story arrived.
        # A menu shown entirely greyed out waits for another control; waiting
        # again brings nothing (four calls at a Roadwarden nest).
        disabled_only = _disabled_options_state(out)
        if disabled_only or _line_awaits_click(out):
            out["warning"] = (_all_options_disabled_hint(disabled_only)
                              if disabled_only else _advance_hint())
        elif params.get("_after_input"):
            # Let the input reply supply its receipt and one instruction.
            # Navigation alone may still stop a looping CLI wait below.
            out["_input_idle"] = True
        else:
            seen = "A video is playing" if video_playing(_playback_status(out)) else "No new dialogue or decision yet"
            note_wait_again(out, "{}; call {} to continue.".format(seen, tool_ref("wait")), replace=True)
    if (out.get("_title_boundary") and not out.get("pending") and not out.get("stream_closed")
            and not (isinstance(lifecycle_context, dict) and lifecycle_context.get("save_permission"))
            and not out.get("warning")
            and not out.get("error") and params.get("action_nonce") is None):
        if "wait" in out:
            # The tail drain read a newer screen; describe that one.
            shown = out.get("_data") if isinstance(out.get("_data"), dict) else {}
            controls = shown.get("_title_controls")
            _add_title_guidance(out, shown, controls, drawn=bool(controls))
        elif isinstance(screen, dict):
            _add_title_guidance(out, data, screen.get("buttons"), drawn=screen.get("title_showing"))
    if read_stopped_by:
        out["_wait_stop_reason"] = getattr(result, "stop_detail", None) or read_stopped_by
    if "_ended_by" not in out:
        # Why this wait stopped, as the loop recorded it (a story hand-back
        # by _mark_act_story_continues, the rest by client.wait's
        # stop_reason). Unrecorded stays unsaid.
        # A continuing action can carry the focus toolbar through the
        # whole read. Its playback shortcuts did not end the passage.
        toolbar_at_deadline = (read_stopped_by == "deadline" and _rendered_has_script_story(out)
                               and _only_menu_shortcut(out, toolbar=True))
        ended_by = (
            "game_ended" if out.get("stream_closed")
            else "interrupted" if out.get("_interrupted")
            else "decision" if out.get("pending") or (
                not toolbar_at_deadline and _has_actionable_rendered_state(out))
            else "held_line" if read_stopped_by == "held_line"
            else "idle" if story_handback.idle_fired
            else "deadline" if read_stopped_by == "deadline"
            else None)
        if ended_by is not None:
            out["_ended_by"] = ended_by
    # The poll can hit its deadline between event callbacks. A plain read
    # has no act receipt or success flag. Look for an unfinished passage
    # even if a navigation bar made the frame look actionable.
    if (public and read_stopped_by == "deadline" and not out.get("_title_boundary")
            and not out.get("warning") and not out.get("pacing_guidance")
            and not out.get("closure_note") and not out.get("_interrupted")
            and not observation_unavailable and not out.get("_foreign_action_boundary")):
        if caller_wait and not transaction:
            _mark_story_continuation(out, wait_deadline=True)
        else:
            _mark_story_only_act_result_continues(out)
    if outage_after_story:
        from .client import story_read_failure_text
        from .presentation_lane import bridge_outage_message
        failure = getattr(result, "read_failure", None) or {}
        outage = (story_read_failure_text(failure, bool(failure.get("decision_withheld")), after_story=True)
                  + ". Call {} again.".format(tool_ref("wait"))
                  if read_stopped_by == "story_read_failed" else
                  bridge_outage_message(ctx, lead="The story above was read; then the bridge"))
        out["warning"] = (out["warning"] + " " + outage) if out.get("warning") else outage
        out["_outage_reported"] = True
        out["_outage_note"] = outage
    if (public and "_ended_by" not in out and not out.get("_title_boundary")
            and not any(out.get(key) for key in ("warning", "pacing_guidance", "closure_note", "_interrupted"))
            and not observation_unavailable):
        # A settling action's own read ran out of time or met another action.
        _mark_story_continuation(out, wait_deadline=True)
    _surface_transport_suspension(out, getattr(ctx.client, "_transport_status", None))
    if params.get("_include_events"):
        out["_diagnostic_events"] = list(result.events)
    return out


def _number_title_hint(ctx, result, epoch):
    """Suggest only a number that this reply actually published for Start."""
    key = result.pop("_title_start_id", None)
    if not key or result.get("warning") != _title_wait_hint():
        return
    from .target_matching import digit_label_conflicts
    with ctx._presentation_owner_lock:
        if ctx._presentation_lane_epoch != epoch:
            return
        table = read_table(ctx.client)
    matches = [row for row in table.controls or () if row.get("id") == key]
    if len(matches) != 1 or matches[0].get("number") is None:
        return
    target = str(matches[0]["number"])
    options = {"by": "number"} if digit_label_conflicts(target, table.digit_candidates()) else {}
    result["warning"] = _title_wait_hint(tool_ref("act", target=target, **options))


def _merge_late_transcript_events(
    ctx: HandlerContext, result: object, *, deadline: float | None = None,
    ordinary_action_id: object = None, action_scoped: bool = False,
) -> bool:
    """Append story events recorded after wait returned a pending request."""
    pending = getattr(result, "pending", None)
    screen_decision = bool(not pending and getattr(result, "stop_reason", None) == "decision"
                           and has_actionable_screen_buttons(getattr(result, "screen", None)))
    if not pending and not screen_decision:
        return
    events = getattr(result, "events", None)
    if not isinstance(events, list):
        return
    last_seq = compute_late_transcript_anchor_seq(
        events, cursor=getattr(ctx.client, "cursor", None),
        has_decision_surface=bool(screen_decision or pending),
    )
    if last_seq <= 0:
        return
    remaining = deadline - time.monotonic() if deadline is not None else 3.0
    if remaining <= 0:
        return
    try:
        transcript_method = ctx.client.transcript
        try:
            supports_timeout = "timeout" in inspect.signature(transcript_method).parameters
        except (TypeError, ValueError):
            supports_timeout = True
        if supports_timeout:
            transcript = transcript_method(last=2000, timeout=min(3.0, remaining)) or []
        else:
            transcript = transcript_method(last=2000) or []
    except Exception:
        return
    if deadline is not None and time.monotonic() >= deadline:
        return
    seen = {int(event.get("_seq", 0) or 0) for event in events if int(event.get("_seq", 0) or 0) > 0}
    pending_id = pending.get("id") if isinstance(pending, dict) else None
    late = select_late_transcript_candidates(
        transcript, last_seq=last_seq, seen_seqs=seen, rescued_seqs=ctx.overlay.transcript_rescued_seqs,
        pending_id=pending_id,
    )
    if action_scoped:
        # Another action's story precedes this decision: leave it, and the
        # decision, to an ordinary wait or the wait for that action.
        # Rows that an earlier reply already told hold nothing back.
        own_action = int(ordinary_action_id or 0)
        told = getattr(ctx.client, "_action_event_was_delivered", None)
        if any(action_id not in (0, own_action)
               and not (callable(told) and told((action_id, int(event.get("_seq", 0) or 0))) is True)
               for event in late for action_id in (int(event.get("action_id", 0) or 0),)):
            return True
    prefix = []
    if late:
        claim_prefix = getattr(ctx.client, "claim_prefetched_visible_prefix", None)
        if callable(claim_prefix):
            rescue_through_seq = max(int(event.get("_seq", 0) or 0) for event in late)
            prefix, blocked = claim_prefix(
                rescue_through_seq + 1, ordinary_action_id=ordinary_action_id,
                action_scoped=action_scoped,
            )
            if blocked:
                # Leave both lanes untouched. The durable stream will deliver
                # the transcript candidate after the prefetched fence clears.
                return True
            events.extend(prefix)
            prefix_seqs = {
                int(event.get("_seq", 0) or 0)
                for event in prefix
                if isinstance(event, dict)
                and int(event.get("_seq", 0) or 0) > 0
            }
            if prefix_seqs:
                # Transcript rescue was computed before the prefix claim. A
                # durable row may therefore be present in both lanes; its
                # bridge sequence is the occurrence identity in either copy.
                late = [event for event in late if int(event.get("_seq", 0) or 0) not in prefix_seqs]
    claim_action_events = getattr(ctx.client, "claim_undelivered_action_events", None)
    if late and callable(claim_action_events):
        transaction = getattr(result, "transaction", None)
        transaction_generation = (
            transaction.get("reset_generation")
            if isinstance(transaction, dict) else None
        )
        late = claim_action_events(late, reset_generation=transaction_generation)
    if late:
        events.extend(late)
    if prefix or late:
        events.sort(key=lambda event: int(event.get("_seq", 0) or 0))
    if late:
        ctx.overlay.transcript_rescued_seqs = trim_rescued_transcript_seqs(
            ctx.overlay.transcript_rescued_seqs, (int(event.get("_seq", 0) or 0) for event in late),
        )
    return False


def _drop_already_rescued_transcript_events(ctx: HandlerContext, result: object) -> None:
    """Discard queue copies of story already surfaced by transcript rescue."""
    events = getattr(result, "events", None)
    if not isinstance(events, list):
        return
    filtered = filter_already_rescued_events(events, ctx.overlay.transcript_rescued_seqs)
    if filtered is not None:
        events[:] = filtered


def _mark_closing_from_state(ctx: HandlerContext, data: dict, raw: dict) -> bool:
    """A composition read that finds the stream ended means the game is
    closing, not that the composed decision was resolved."""
    if not (str(raw.get("status") or "").lower() == "ended" or raw.get("reservation_ended")):
        return False
    if not data.get("stream_closed"):
        data["_closure_pending"] = True
        # A status-only sample cannot say whether the stream has a tail.
        # A full snapshot can answer that without advancing the reader.
        if _closing_lines_unread(ctx, raw):
            data["_closing_unread"] = True
        elif (type(getattr(ctx.client, "cursor", None)) is int
              and isinstance(raw.get("transcript"), list) and not raw.get("transcript_truncated")):
            data["_closing_unread"] = False
    if raw.get("process") in ("exiting", "gone"):
        ctx.client._stream_process = raw["process"]
    return True


def _shown_control_changed(data: dict, state_data: dict) -> bool:
    """Whether a control in *data* reads differently, or is gone, in the newer sample."""
    def shown(source, key):
        return {row["id"]: (row.get("index"), row.get("display_label") or row.get("label"), row.get("annotation"),
                            row.get("is_selected") is True, shown_control_descriptions(row))
                for row in source.get(key) or () if isinstance(row, dict) and row.get("id")}

    for key in ("buttons", "_decision_interactions"):
        newer = shown(state_data, key)
        # No rows at all says nothing: the sample may lack this surface.
        if newer and any(newer.get(row_id) != text for row_id, text in shown(data, key).items()):
            return True
    return False


def _drop_departed_buttons(data: dict, state_data: dict) -> None:
    """A newer sample that has the menu but no buttons says that they left.

    Without any rows it says nothing: it may lack the surface altogether.
    """
    if state_data.get("_decision_interactions") and "buttons" not in state_data:
        for key in ("buttons", "_button_categories"):
            data.pop(key, None)


def _adopt_current_controls(data: dict, state_data: dict) -> None:
    """Bind the same request's controls to the newest sample of them.

    A row may keep its id and number while what it does changes ("Open the
    door" to "Open the chest"). The new binding then goes with the new text:
    an act must never run something the reply did not say.
    """
    if not presentation_value(state_data):
        return
    if _shown_control_changed(data, state_data):
        _merge_decision_data(data, state_data)
        _drop_departed_buttons(data, state_data)
    else:
        copy_presentation(data, state_data)


def _replace_stale_pending_from_state(
    ctx: HandlerContext, data: dict, *, deadline: float | None = None,
) -> None:
    """Key wait's pending snapshot on the bridge's ACTIVE request.

    Replace it when /state already has a newer one, and DROP it when
    /state has none at all — a snapshot the bridge no longer carries
    was resolved while we were composing (auto-advance, native click,
    another client), and rendering it re-offers a decided choice (run
    driftwood re-rendered one 52s after resolution, 2026-08-18). The
    no-pending read is re-checked once after a short delay so a
    menu→menu transition (old cleared, new not yet registered) isn't
    mistaken for a resolution; a genuinely new pending that registers
    just after the drop is picked up by _merge_current_decision.

    A decision built from live ``game_state`` choice rows carries no request
    id at all (``format._pending_from_choice_interactions`` stamps ``id: ""``).
    It is a real menu — the freshest surface there is — but an unnamed one, so
    ``act N`` against it cannot be told apart from a reply to whatever the
    caller saw before.  Name it here from the bridge's own request whenever
    that request is the same numbered menu, so the response the caller
    receives can be recorded as the numeric binding.
    """
    current_id = _pending_id_from_data(data)
    unnamed_labels = (
        _numbered_choice_labels((data.get("_pending_raw") or {}).get("choices"))
        if not current_id else []
    )
    if not current_id and not unnamed_labels and not data.get("buttons"):
        return
    remaining = (
        max(0.0, float(deadline) - time.monotonic())
        if isinstance(deadline, (int, float)) else 3.0
    )
    raw = {}
    if remaining > 0:
        try:
            raw = _call_with_timeout(ctx.client.state, min(3.0, remaining)) or {}
        except Exception:
            raw = {}
    if raw and _mark_closing_from_state(ctx, data, raw):
        return
    # An empty response is state unavailable, not "no pending": an unreachable
    # bridge must not eat a real decision point. Without it, the decision is
    # still checked against the story this client holds. (A cursor below the
    # decision proves nothing here: the rows between may all be invisible, and
    # no read follows to settle it. wait() itself reads up to a decision.)
    def withhold_if_unread(snapshot):
        if _decision_prefix_delivered(ctx, snapshot):
            return False
        # Withhold every decision surface, as _withhold_unread_decision does.
        for key in _WITHHELD_DECISION_FIELDS:
            data.pop(key, None)
        clear_presentation(data)
        # The decision's own story is still unread: say so, rather than the
        # "no new dialogue or decision" a bare empty result would earn.
        data["unread_story"] = True
        return True

    if withhold_if_unread(raw or {"pending_request": data.get("_pending_raw") or {}}):
        return
    if not raw:
        return
    state_data = _build_decision_state_data(raw)
    state_id = _pending_id_from_data(state_data)
    if not current_id:
        # The rendered menu has no request id of its own.  Adopt the bridge's
        # request only when it is the SAME numbered menu; anything else leaves
        # the live surface exactly as composed (it is newer than /state, and
        # dropping it would hide a decision the game is really showing).
        acted_id = getattr(ctx.client, "_acted_request_id", None)
        if decide_unnamed_pending_merge(
            data, state_data, unnamed_labels=unnamed_labels, acted_id=acted_id
        ):
            _merge_decision_data(data, state_data, replace_pending=True)
        return
    if state_id == current_id:
        _adopt_current_controls(data, state_data)
        return
    if not state_id:
        remaining = (
            max(0.0, float(deadline) - time.monotonic())
            if isinstance(deadline, (int, float)) else 0.4
        )
        if remaining <= 0:
            return
        time.sleep(min(0.4, remaining))
        remaining = (
            max(0.0, float(deadline) - time.monotonic())
            if isinstance(deadline, (int, float)) else 3.0
        )
        if remaining <= 0:
            return
        try:
            raw = _call_with_timeout(ctx.client.state, min(3.0, remaining)) or {}
        except Exception:
            return
        if _mark_closing_from_state(ctx, data, raw):
            return
        # A successor and its question may both have arrived during the gap.
        if raw and withhold_if_unread(raw):
            return
        state_data = _build_decision_state_data(raw)
        state_id = _pending_id_from_data(state_data)
        if state_id == current_id:
            _adopt_current_controls(data, state_data)
            return
        if not raw:
            return
        if not state_id:
            sampled = raw.get("game_state") or {}
            if sampled.get("screen_buttons") == [] and not sampled.get("interactions"):
                # The screen was read after the menu went, and it has no
                # controls: the menu's own buttons went with it.
                for key in ("buttons", "_interactions", "_decision_interactions", "_button_categories"):
                    data.pop(key, None)
            _merge_decision_data(data, state_data, replace_pending=True)
            return
    acted_id = getattr(ctx.client, "_acted_request_id", None)
    if acted_id and state_id == acted_id:
        return
    _merge_decision_data(data, state_data, replace_pending=True)
    _drop_departed_buttons(data, state_data)


def _bind_current_decision(ctx: HandlerContext, current: dict, *, gs, pending, screen, context) -> None:
    """Give a composed decision the binding of the read that observed it.

    The client keeps the presentation of its last (non-private) state read;
    it binds this decision only when that read observed this same surface.
    """
    cached = getattr(ctx.client, "last_presentation", {})
    observed = actionable_state_snapshot(dict(game_state=gs or {}, pending_request=pending,
                                              screen=screen or {}, context=context))
    if isinstance(cached, dict) and cached.get("snapshot") == observed:
        set_presentation(current, snapshot=observed, decision=cached.get("decision"))


def _present_read(ctx: HandlerContext, out: dict, screen, *, record_presentation: bool = True) -> None:
    """Publish what a read reply shows: its numbers then name its controls."""
    # An adopted tail wait already recorded its screen. The outer read's
    # screen sample can still be the old HUD.
    if "wait" not in out:
        _remember_delivered_actionable_screen(ctx, out, screen, record_presentation=record_presentation)
    publish(ctx, out, kind="read")


def _merge_current_decision(
    ctx: HandlerContext,
    data: dict,
    *,
    deadline: float | None = None,
) -> None:
    """Patch in a just-arrived decision that wait() missed at timeout."""
    if data.get("pending") or data.get("buttons") or data.get("stream_closed"):
        return
    if not data.get("story") and not data.get("status"):
        if data.get("timed_choice") or data.get("input_controls"):
            # A quiet timer/input surface merges nothing, but one read still
            # tells whether the game exited under it (FR-32).
            remaining = (max(0.0, float(deadline) - time.monotonic())
                         if isinstance(deadline, (int, float)) else 1.0)
            if remaining > 0:
                try:
                    candidate = _call_with_timeout(ctx.client.state, min(1.0, remaining)) or {}
                except Exception:
                    candidate = {}
                _mark_closing_from_state(ctx, data, candidate)
        return
    raw = None
    stop_at = time.monotonic() + 1.0
    if isinstance(deadline, (int, float)):
        stop_at = min(stop_at, float(deadline))
    while True:
        remaining = max(0.0, stop_at - time.monotonic())
        if remaining <= 0:
            return
        try:
            candidate = _call_with_timeout(
                ctx.client.state, min(3.0, remaining)) or {}
        except Exception:
            candidate = {}
        if _mark_closing_from_state(ctx, data, candidate):
            return
        state_data = _build_decision_state_data(candidate)
        if state_data.get("pending") or state_data.get("buttons"):
            raw = candidate
            break
        if time.monotonic() >= stop_at:
            raw = candidate
            break
        time.sleep(min(0.2, max(0.0, stop_at - time.monotonic())))

    pending = raw.get("pending_request") or {}
    pending_id = pending.get("id")
    if not _decision_prefix_delivered(ctx, raw):
        return
    acted_id = getattr(ctx.client, "_acted_request_id", None)
    if pending_id and acted_id and pending_id == acted_id:
        return

    state_data = _build_decision_state_data(raw)
    _clear_stale_screen_text_for_current_decision(data, state_data)
    _merge_decision_data(data, state_data)


def _drop_auto_taken_from_act_result(ctx: HandlerContext, result: dict) -> None:
    """Drop an auto-taken scene row from a composed act result when repeated."""
    apply_drop_auto_taken_from_act_result(result, getattr(ctx, "_auto_taken_labels", None))


def _forget_auto_taken_at_decision(ctx: HandlerContext, data: dict) -> None:
    """A real decision shown to the agent ends the record of earlier takes."""
    kept = getattr(ctx, "_auto_taken_labels", None)
    if isinstance(kept, set) and should_forget_auto_taken_at_decision(data):
        kept.clear()


# How long a composition may poll /screen for a modal panel the live
# game_state already declares.  One extra read normally settles it -- the
# panel's screen_content and its game_state come from the same shim frame --
# so this is a bound on a race, not a budget anyone is expected to spend.
_MODAL_PANEL_SCREEN_POLL_SECONDS = 1.5


_MODAL_PANEL_SCREEN_POLL_INTERVAL = 0.15


def _refresh_modal_panel_screen(
    ctx: HandlerContext, screen: dict | None, game_state: dict | None, *, deadline: float | None,
) -> dict | None:
    """Re-read /screen until it shows the panel the game_state declares."""
    if not _modal_panel_screen_is_stale(screen, game_state):
        return screen
    anchor = screen if isinstance(screen, dict) else {}
    anchor_source_id = str(anchor.get("_source_id") or "") or None
    anchor_source_seq = anchor.get("_source_seq")
    anchor_seq = anchor.get("_seq")
    has_anchor = ((anchor_source_id and type(anchor_source_seq) is int) or type(anchor_seq) is int)
    poll_end = time.monotonic() + _MODAL_PANEL_SCREEN_POLL_SECONDS
    if isinstance(deadline, (int, float)):
        poll_end = min(poll_end, float(deadline))
    while True:
        remaining = poll_end - time.monotonic()
        if remaining <= 0:
            return screen
        try:
            candidate = _get_screen(ctx, timeout=min(1.0, remaining))
        except Exception:
            candidate = None
        if (
            isinstance(candidate, dict)
            and not _modal_panel_screen_is_stale(candidate, game_state)
            and (
                not has_anchor
                or _post_action_sample_is_after(
                    candidate, source_id=anchor_source_id,
                    source_seq= (anchor_source_seq if type(anchor_source_seq) is int else None),
                    admission_seq= (anchor_seq if type(anchor_seq) is int else None),
                )
            )
        ):
            return candidate
        remaining = poll_end - time.monotonic()
        if remaining <= 0:
            return screen
        time.sleep(min(_MODAL_PANEL_SCREEN_POLL_INTERVAL, remaining))


def _remember_stream_process(ctx: HandlerContext, data: dict) -> None:
    """What is known about the game process on a closed stream."""
    persisted = resolve_closed_stream_process(data, getattr(ctx.client, "_stream_process", None))
    if persisted is not None:
        ctx.client._stream_process = persisted


def _merge_newer_render(
    result: dict, newer: Any, *, keep_story: bool, adopt_state: bool = True,
) -> None:
    """Merge a newer render into a composed act/wait result."""
    if not isinstance(result, dict) or not isinstance(newer, dict):
        return
    if not adopt_state:
        if not keep_story:
            raise ValueError("a rejected render cannot replace the delivered story")
        _keep_rejected_render_occurrences(result, newer)
    elif keep_story:
        _adopt_render_keeping_story(result, newer)
    else:
        _adopt_render(result, newer)


def _judge_act_settle(
    ctx: HandlerContext,
    settle: Any,
    rendered: Any,
    params: dict | None = None,
) -> Any:
    """Drive post-action game_state sampling at the handler I/O boundary before judging."""
    needs_sample = getattr(settle, "needs_post_action_sample", None)
    if not callable(needs_sample):
        return settle.judge(rendered)
    now = time.monotonic()
    client = getattr(ctx, "client", None)
    gameplay_seen = getattr(client, "_last_gameplay_seen", None)
    if needs_sample(now):
        budget = 1.0
        if isinstance(params, dict) and "_result_deadline" in params:
            budget = float(params["_result_deadline"]) - now
            if budget <= 0.0:
                return settle.judge(
                    rendered,
                    now=now,
                    sampled_game_state=_SKIP_SAMPLE,
                    gameplay_seen=gameplay_seen,
                    pre_gameplay_wait_seconds=_ACT_PRE_GAMEPLAY_WAIT_SECONDS,
                )
            budget = min(1.0, budget)
        game_state_fn = getattr(client, "game_state", None)
        sample = None
        if callable(game_state_fn):
            try:
                sample = _call_with_timeout(game_state_fn, budget)
            except Exception:
                sample = None
        return settle.judge(
            rendered,
            now=now,
            sampled_game_state=sample,
            gameplay_seen=gameplay_seen,
            pre_gameplay_wait_seconds=_ACT_PRE_GAMEPLAY_WAIT_SECONDS,
        )
    return settle.judge(
        rendered,
        now=now,
        gameplay_seen=gameplay_seen,
        pre_gameplay_wait_seconds=_ACT_PRE_GAMEPLAY_WAIT_SECONDS,
    )


def _advance_hint() -> str:
    return "Auto-advance is off; call {} to continue.".format(tool_ref("advance"))


def _drain_story_gap_after_choice_action(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    wait_result: dict,
    settle: "_ActSettleObserver | None" = None,
) -> dict:
    """Continue after story-only action transitions until a decision appears."""
    allow_empty_start = bool(params.get("_allow_empty_story_tail"))
    allow_derived_terminal = bool(
        params.get("_allow_derived_terminal_tail"))
    if (
        (not allow_empty_start and not _rendered_has_story_text(wait_result))
        or wait_result.get("_interrupted")
        or _story_tail_has_boundary(
            wait_result,
            allow_derived_terminal=allow_derived_terminal,
        )
    ):
        return wait_result

    deadline = _story_transition_drain_deadline(params, now=time.monotonic())
    idle_deadline = _story_transition_idle_deadline(params, deadline, now=time.monotonic())
    current = wait_result
    current_sig = _visible_output_signature(current)
    empty_probe_rounds = 2 if (
        allow_empty_start and not _rendered_has_story_text(wait_result)
    ) else 0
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
        followup_sig = _visible_output_signature(followup_result)
        followup_boundary = _story_tail_has_boundary(
            followup_result,
            allow_derived_terminal=allow_derived_terminal,
        )
        adopted = bool(
            (_meaningful_rendered_output(followup_result) or followup_boundary)
            and (followup_sig != current_sig or followup_boundary)
        )
        _merge_newer_render(result, followup_result, keep_story=True, adopt_state=adopted)
        if adopted:
            current = followup_result
            current_sig = followup_sig
        if adopted or _STORY_READ.get() is not None:
            idle_deadline = _story_transition_idle_deadline(params, deadline, now=time.monotonic())
        if empty_probe_rounds:
            if _meaningful_rendered_output(followup_result) or followup_boundary:
                empty_probe_rounds = 0
            else:
                empty_probe_rounds -= 1
                if empty_probe_rounds == 0:
                    break
        if settle is not None:
            settle.note_empty_probe(
                _meaningful_rendered_output(followup_result)
                or followup_boundary
            )
        if followup_boundary:
            break
        if settle is not None:
            _judge_act_settle(ctx, settle, current, params)
            if settle.preempts:
                break
    return current


def _receipt_renderable(result: dict) -> bool:
    """Whether a result carries an applied act receipt ("Selected 3: ...")."""
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else result
    return bool(transaction.get("resolved_as") in {"choice", "button"}
                and transaction.get("operation", result.get("operation")) in {None, "act"}
                and transaction.get("transaction_state") in {"applied", "settled"}
                and transaction.get("success") is not False
                and transaction.get("click_executed") is not False)


def _mark_rendered_receipt(ctx, result) -> None:
    """Show an act's receipt line once per action.

    Continuation waits of a still-settling action carry the same transaction;
    repeating "Selected ..." on each looked as if the choice was submitted again.
    """
    if not isinstance(result, dict) or not _receipt_renderable(result):
        return
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else result
    nonce = transaction.get("action_nonce") or result.get("action_nonce")
    if not isinstance(nonce, str) or not nonce:
        return
    label = transaction.get("resolved_label") or transaction.get("label")
    if not (isinstance(label, str) and label):
        return  # Nothing was printed: a later receipt may still name the choice.
    shown = getattr(ctx.client, "rendered_receipts", None)
    if not isinstance(shown, list):
        shown = []
        ctx.client.rendered_receipts = shown
    if nonce in shown:
        result["_receipt_rendered_before"] = True
        return
    shown.append(nonce)
    del shown[:-64]


def _result_succeeded(result: dict) -> bool:
    transaction_state = result.get("transaction_state")
    if transaction_state:
        return transaction_state not in {"failed", "rejected"}
    return bool(result.get("success", result.get("ok")))


def _mark_story_only_act_result_continues(result: dict) -> None:
    """An act that returns story and NOTHING to answer is a hand-back.

    ``story_continues`` used to be stamped only by the two settle-layer sites
    that KNOW the hand-back bound fired.  Every other way an act can return
    mid-scene — the numeric-target recovery drain that never dispatched a
    click, a quiet verdict taken during a lull in a burst — produced the same
    agent-visible surface (story text, no numbered menu, no ending) with no
    marker at all.  In one test run, 7 of 857 acts across 6 agents, indistinguishable from
    a settled scene; the marker is precisely what the guidance tells agents to
    key on.

    The test is what the AGENT can see, not how the act got here: if the
    response carries story and offers nothing to act on, the only next move is
    ``wait()``, so say so.  Deliberately silent for the shapes that already
    have their own wording:

    * an error or a terminal-failed receipt — the error leads the render;
    * ``result_timeout_reached`` — ``_mark_act_result_timeout`` writes the
      opposite promise there ("that wait may contain no additional story");
    * a scene-unchanged notice — "nothing happened" and "story is still
      arriving" cannot both be true;
    * an ending, or any rendered decision (pending or buttons), which IS
      something to answer.
    """
    if (not _result_succeeded(result) or result.get("result_timeout_reached")
            or result.get("_scene_unchanged")):
        return
    _mark_story_continuation(result)


def _mark_story_continuation(result: dict, *, wait_deadline: bool = False) -> None:
    """Give unfinished story a next step, respecting the delivered decision."""
    if result.get("story_continues") or result.get("error"):
        return
    if result.get("stream_closed") or _delivered_rollback_hold(result):
        return
    data = result.get("_data")
    data = data if isinstance(data, dict) else {}
    lifecycle = list(result.get("lifecycle") or data.get("lifecycle") or ())
    if (result.get("endings") or data.get("endings") or any(
            isinstance(row, dict) and row.get("type") in {"left_to_title", "process_exiting", "process_gone"}
            for row in lifecycle)):
        # An ending or a return to the title delivered here is the scene's
        # end, not story still arriving.
        return
    if result.get("pending") or data.get("pending"):
        return
    if _rendered_game_controls(result):
        # Persistent navigation or a HUD info row decides nothing: an
        # act that read past auto-taken options to such a screen is still
        # story. Compact game categories (a map's destinations, a week menu)
        # are answered by label and count, as do unprojected buttons.
        return
    if not _rendered_has_story_text(result):
        return
    if _line_awaits_click(result):
        # An act on manual pacing stays quiet. A wait that ran out of
        # time names the step that can actually move this line.
        if wait_deadline:
            result["pacing_guidance"] = _advance_hint()
        return
    _mark_act_story_continues(result, ended_by="deadline" if wait_deadline else "story_window")


def _wait_ref(nonce=None) -> str:
    """The wait that continues ``nonce``'s transaction, or a plain wait."""
    return tool_ref("wait", action_nonce=nonce) if nonce else tool_ref("wait")


def _settling_warning(nonce) -> str:
    return _next_step_note(GAME_WORKING, _wait_ref(nonce))


def _applied_settling_warning(nonce, shown: bool) -> str:
    """An action that ran but has not settled: say what more to expect (F-3).

    Agents were left unsure whether more output was coming before they could act.
    """
    return _next_step_note(NOT_READY if shown else MORE_STORY, _wait_ref(nonce))


def _note_superseded_action(ctx, params, result) -> None:
    """Point a recovery of a refused attempt at the retry that replaced it.

    An auto-retried act reports its last attempt; an earlier attempt's own
    receipt says "refused". Recovering that earlier nonce must not suggest
    the act never ran when its retry did.
    """
    nonce = (params or {}).get("action_nonce")
    superseded = getattr(getattr(ctx, "client", None), "_act_superseded", None)
    if not (isinstance(result, dict) and isinstance(superseded, dict) and nonce in superseded):
        return
    replacement, seen = superseded[nonce], {nonce}
    while replacement in superseded and replacement not in seen:  # A -> B -> C
        seen.add(replacement)
        replacement = superseded[replacement]
    result["superseded_by"] = replacement
    note = ("This attempt was refused and automatically retried as {}; "
            "check that action instead.".format(json.dumps(replacement)))
    previous = result.get("warning")
    result["warning"] = note + (" " + previous if isinstance(previous, str) and previous else "")


_TIMEOUT_WARNINGS = ("Available output is shown", *NEXT_STEP_NOTES)


def _choose_wait_guidance(result: dict) -> None:
    """Prefer a scoped recovery step, then a firm wait, over a discovery hint."""
    def directs(field):
        text = result.get(field)
        return isinstance(text, str) and names_tool(text, "wait")

    pending = result.get("pending")
    scene = (isinstance(pending, str) and pending.endswith(automatic_scene_hint())
             and _pending_auto_advancing(result))
    retry = result.get("reason") == "previous_action_pending" and directs("error")
    if directs("warning") and (retry or scene or directs("pacing_guidance")):
        warning = result["warning"]
        if warning.startswith(_TIMEOUT_WARNINGS) and directs("pacing_guidance"):
            # Preserve the uncertainty. The more specific instruction to
            # read the decision's lead-up is enough for the next step.
            result["warning"] = warning.partition(" Call ")[0]
            if warning.startswith(NEXT_STEP_NOTES):
                result.pop("warning")  # Nothing uncertain: one hint is enough.
        elif retry or warning in (act_story_handback_hint(), _plain_wait_hint()):
            result.pop("warning")
            result.pop("_wait_again_notes", None)
        elif directs("pacing_guidance") and act_story_handback_hint() in warning:
            result["warning"] = warning.replace(act_story_handback_hint(), "").strip()
    if scene and (retry or directs("warning") or directs("pacing_guidance")):
        result["pending"] = pending[:-len(automatic_scene_hint())].rstrip()
    guidance = result.get("input_guidance")
    if (isinstance(guidance, str) and guidance.endswith(discovery_wait_suffix())
            and (retry or scene or directs("warning") or directs("pacing_guidance"))):
        result["input_guidance"] = guidance[:-len(discovery_wait_suffix())] + "."


def _plain_wait_hint() -> str:
    return ("The action ran. Do not repeat it. Call {} for the result "
            "before choosing again.").format(tool_ref("wait"))


def _plain_settling_continuation(ctx, params, result) -> None:
    """Say wait() when a plain wait continues exactly this settling action.

    Agents in testing called plain wait() on "Call wait(action_nonce=...) again"
    and worried whether skipping the nonce was safe. A plain wait selects the
    oldest active action, so when that is this one the nonce adds nothing. A
    nonce-scoped call, or an older action in flight, keeps the exact form.
    """
    if not isinstance(result, dict) or (params or {}).get("action_nonce"):
        return
    warning = result.get("warning")
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    nonce = transaction.get("action_nonce") or result.get("action_nonce")
    active = list(getattr(getattr(ctx, "client", None), "_active_action_nonces", None) or ())
    if not (nonce and isinstance(warning, str) and warning in (
            _settling_warning(nonce), _applied_settling_warning(nonce, True),
            _applied_settling_warning(nonce, False))):
        return
    # Only an applied action is just delivering story. Accepted or
    # acceptance-unknown acts keep the exact form: "more story" would imply
    # they ran, and the pending renderer names the nonce itself.
    if transaction.get("transaction_state", result.get("transaction_state")) != "applied":
        return
    if active[:1] == [nonce]:
        # "No choice yet" only when nothing is on screen to choose: with choices
        # shown, agents read the old "more story may follow" as a contradiction.
        note_wait_again(result, (_plain_wait_hint()
                                 if _successor_shown(result) and not _mid_passage(result)
                                 else act_story_handback_hint()), replace=True)


def _mid_passage(result: dict) -> bool:
    """Story was delivered and its next line is running by itself: buttons
    beside it belong to the screen, they are not the action's choices."""
    decision = result.get("pending")
    return bool((not decision or decision is True) and _rendered_has_story_text(result)
                and auto_reading_line(_playback_status(result)))


def _successor_shown(result: dict) -> bool:
    """A current binding for persistent navigation is not a new decision."""
    decision = result.get("pending")
    if decision and decision is not True:  # True is the transaction flag.
        return True
    buttons = result.get("buttons")
    if not buttons:
        return False
    if "buttons" in (result.get("_data") or {}):
        return _rendered_game_controls(result)
    # Some composed replies retain only formatted sections.
    categories = result.get("_buttons_categorized")
    if categories is None and isinstance(buttons, dict):
        categories = buttons
    if categories is not None:
        return any(cat not in ("navigation", "info") for cat in categories)
    headings = re.findall(r"(?im)^\s*--- (.+?) ---\s*$", str(buttons))
    if headings:
        return any(name.upper() not in ("NAVIGATION", "INFO") for name in headings)
    return not re.match(r"(?i)^\s*(navigation|info)\s*:", str(buttons))


def _ensure_transaction_recovery_guidance(result: dict) -> None:
    """Name the repeatable wait whenever a transaction remains blocking."""
    from .action_outcome import action_recovery, unresolvable_action_guidance
    if action_recovery(result) == "state":
        transaction = result.get("transaction") or {}
        state = transaction.get("transaction_state", result.get("transaction_state"))
        if state in {"applied", "settled", "failed", "rejected"}:
            result["warning"] = (
                "The action receipt is known. {} to continue from the current game; "
                "do not repeat the action to recover its output."
            ).format(tool_ref("state", verb="Read"))
        else:
            result["warning"] = unresolvable_action_guidance()
        _surface_external_link_uncertainty(result)
        return
    transaction = result.get("transaction")
    if not isinstance(transaction, dict):
        return
    if not (transaction.get("action_nonce") or result.get("action_nonce")):
        return
    if transaction.get("http_status") in (401, 403):
        result["warning"] = (
            "The action outcome is unconfirmed because its receipt cannot be read. "
            "Restore access to this session before checking the same action; "
            "do not repeat it with a new nonce.")
        return
    if transaction.get("transaction_state") in {"settled", "failed", "rejected"}:
        return
    if transaction.get("admission_open"):
        return
    state = transaction.get("transaction_state")
    if not (
        state in {"accepted", "applied", "acceptance_unknown"}
        or transaction.get("pending")
        or transaction.get("admission_pending")
        or result.get("result_timeout_reached")
    ):
        return
    if isinstance(result.get("warning"), str) and names_tool(result["warning"], "wait"):
        return
    nonce = transaction.get("action_nonce") or result.get("action_nonce")
    if state == "applied" and not result.get("result_timeout_reached"):
        shown = _successor_shown(result)
        note_wait_again(result, _applied_settling_warning(
            nonce, result.get("_ended_by") != "story_window" and shown and not _pending_auto_advancing(result)), replace=True)
        return
    note_wait_again(result, _settling_warning(nonce), replace=True)


def _with_act_receipt_number(result: dict, target, operation: str, by: str = "auto") -> dict:
    """Retain the caller's number only after admission or a matching replay.

    The next surface may already use that number for a different row. Never
    resolve it again, or substitute a native value-map index from the receipt.
    """
    number = str(target).strip()
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else result
    label = transaction.get("resolved_label") or transaction.get("label")
    # A digit can be a literal label outside the numbered range. Without a
    # retained positional proof, omit the number when the receipt is ambiguous.
    if (operation == "act" and by != "label" and number.isascii() and number.isdigit()
            and int(number) > 0 and render_game_label(label or "") != number):
        result["presented_number"] = int(number)
    return result
