"""Action state/surface binding, story-window presentation, timeout, and consumed-delivery handlers."""

from __future__ import annotations

import os
import time
from typing import Any, Callable

from .act_settle import (
    WAIT_IDLE_SECONDS,
    _mark_act_story_continues,
    act_story_handback_hint,
    navigation_receipt_completed,
    note_wait_again,
)
from .action_outcome import (
    _session_ended_text,
    refusal,
)
from .call_scope import cancellation_requested
from .client import (
    actionable_snapshots_equivalent,
    actionable_state_snapshot,
)
from .delivery_ownership import (
    ActionDeliveryOwnership,
    _DECISION_EVENT_TYPES,
    row_shown_in_story_order,
    stream_drained,
)
from .format import (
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
    _claim_prefetched_screen_text_snapshot,
    _get_screen,
    _passive_overlay_rows,
    _passive_overlay_rows_by_screen,
    _screen_has_choice_buttons,
)
from .presentation import (
    clear_presentation,
    copy_presentation,
    presentation_snapshot,
)
from .presented_table import (
    AWAITING_SUCCESSOR,
    KEEP_BINDING,
    _displayed_pending_labels,
    _formatted_pending_labels,
    _pending_request_id,
    clear_binding,
    mark_epoch,
    private_read,
    rendered_binding,
    set_binding,
    unbound_menu_labels,
)
from .read_handlers import (
    HandlerContext,
    _decision_prefix_delivered,
    _ordinary_screen_presentation_signature,
    _record_ordinary_screen_presentation,
    handle_state,
)
from .settle import (
    _before_first_line,
    _button_action_is_story_entry,
    _call_with_timeout,
    _completed_image_click,
    _delivered_rollback_hold,
    _has_actionable_rendered_state,
    _line_awaits_click,
    _only_menu_shortcut,
    _pending_auto_advancing,
    _rendered_choice_labels,
    _rendered_game_controls,
    _rendered_has_script_story,
    _rendered_has_story_text,
    rendered_ended,
    rendered_state_signature,
)
from .wait_handlers import (
    _STORY_READ,
    _advance_hint,
    _applied_settling_warning,
    _ensure_transaction_recovery_guidance,
    _mark_story_only_act_result_continues,
    _merge_newer_render,
    _successor_shown,
    _wait_ref,
    handle_wait,
)
from .wait_reconcile import (
    _WITHHELD_DECISION_FIELDS,
    _apply_transaction_to_output,
    _build_decision_state_data,
    _merge_decision_data,
    _normalize_terminal_act_result,
    _pending_id_from_data,
    _result_carries_script_story,
    _strip_live_surface,
    _surface_external_link_uncertainty,
    _transaction_from_result,
    _transaction_view,
)


# How long act(wait=True) peeks for the shim's resolution of an accepted
# transaction before falling back to a client-side prediction.  Short on
# purpose: the shim answers on its next command poll in the normal case, and
# the whole point of the transaction is that a slow apply must not block.
_ACT_APPLY_PROBE_SECONDS = 2.0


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
    if outage and stream_drained(ctx.client) and process in ("gone", "exiting"):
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


def _act_interrupt_requested(ctx: HandlerContext) -> bool:
    return bool(cancellation_requested() or ctx._presentation_lane_preempt.is_set()
                or (ctx.hooks.on_event and ctx.hooks.on_event([])))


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
    # Start can likewise show the quick menu before the opening line.
    if ((_completed_image_click(transaction or result, result) or _button_action_is_story_entry(result))
            and _before_first_line(result)):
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
