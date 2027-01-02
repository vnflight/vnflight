"""Zero-callback handler wait-reconciliation, render-composition, input & rewind-landing kernel.

Follows the strict "decide, then apply once" / pure-projection architecture:
every helper in this module operates over plain dictionaries/sequences with
zero callbacks, zero locks, zero network/disk I/O, and zero clock reads.
Render-composition and output-normalization helpers update target render/output
dictionaries in place as documented. ``vnflight.handlers`` delegates post-wait
reconciliation, multi-render story and status composition, input guidance and
confirmation-hook reconciliation, transcript entry rendering, and rewind-landing
assembly here while re-exporting symbols for backwards-compatible imports.
"""
from __future__ import annotations

from typing import Any

from collections.abc import Iterable, Mapping, Sequence, Set as AbstractSet
import hashlib
import json

from .act_resolution import _numbered_choice_labels
from .act_settle import _mark_act_story_continues, NEXT_STEP_NOTES
from .action_outcome import action_outcome, transaction_lookup_evidence
from .action_surface import leads_on
from .delivery_ownership import (_PREFETCH_BOOKKEEPING_EVENT_TYPES, row_shown_in_story_order)
from .format import (
    DECISION_FIELDS, ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES, SCREEN_FIELDS, _attach_playback_status,
    _declared_modal_overlay_tags, _inventory_unchanged_snapshot, _is_restored_inventory,
    _late_command_result_shown, _late_command_result_text, _normalize_label, build_state_data,
    build_wait_data, format_event, format_wait_text, tool_ref,
)
from .lifecycle import item_is_disabled
from .overlay_presentation import (
    _OVERLAY_DELIVERIES_KEY, _SCREEN_TEXT_BEFORE_STORY_KEY, _STORY_RENDER_SECTIONS_KEY,
    _carry_overlay_deliveries_into, _merge_overlay_delivery_records,
    _merge_story_render_sections_by_bridge_sequence, _order_overlay_deliveries_by_sections,
    _overlay_delivery_records, _passive_overlay_delta, _passive_overlay_rows,
    _passive_overlay_rows_by_screen, _render_value_text, _story_render_sections,
)
from .presentation import (
    _join_story_text, clear_presentation, copy_presentation, merge_story_rows, presentation_value,
    public_story_rows, section_identities,
)
from .render_text import render_game_label, render_game_text
from .settle import (
    _SUCCESSOR_DECISION_CATEGORIES, _has_actionable_rendered_state, _is_story_decision_button,
    _playback_status, _rendered_has_script_story, _rendered_has_story_text,
)
from .shim_schema import (
    ADJUSTMENT_RESULT_FIELDS, DRAG_RESULT_FIELDS, EXTERNAL_LINK_RESULT_FIELDS, TIMER_RESULT_FIELDS,
    transport_health,
)
from .target_matching import match_control_label
from .wait_format import WITHHELD_ROWS_KEY


# ---------------------------------------------------------------------------
# 1. Transaction view & terminal act normalization
# ---------------------------------------------------------------------------

# Transaction metadata is ADDITIVE (spec criterion 4): the wait formatter owns
# the agent-facing envelope.  Only these scalar identity fields are promoted to
# the top level; everything else stays namespaced under result["transaction"].
# `pending` is deliberately NOT here — the formatter's `pending` is the rendered
# "--- CHOICE REQUIRED ---" block and ~10 internal branches read it as the
# decision-point signal; the transaction's `pending` is a derived boolean and
# reaches callers as `transaction_pending` / `transaction["pending"]`.
_TRANSACTION_PROMOTED_KEYS = (
    "action_nonce",
    "action_id",
    "transaction_state",
    "outcome_unconfirmed",
    "binding_validation",
    "binding_counts",
    "target_hovered",
    "click_executed",
    "execution_applied",
    "delivery",
    "observation_unconfirmed",
    "retry_safe",
    "mutation_may_have_applied",
    *sorted(
        ADJUSTMENT_RESULT_FIELDS
        | DRAG_RESULT_FIELDS
        | EXTERNAL_LINK_RESULT_FIELDS
        | TIMER_RESULT_FIELDS
    ),
)

# The client uses raw snapshots to drain events and bind successor prompts.
# Keep these fields out of both the transaction view and the act envelope.
_TRANSACTION_VIEW_DROPPED_KEYS = (
    "settled_pending", "settled_screen", "events",
    "input_event_timeline", "settled_input_timeline",
)

# A formatted act result is not itself a transaction view. When an older or
# partial path omitted result["transaction"], recover only the lifecycle and
# resolution fields that are legitimately promoted to the result envelope.
# In particular, top-level ``pending`` is rendered choice text, not the
# transaction's boolean pending flag.
_TRANSACTION_RESULT_RECOVERY_KEYS = (
    "action_nonce",
    "action_id",
    "transaction_state",
    "reset_generation",
    "submitted_target",
    "resolved_as",
    "resolved_label",
    "label",
    "request_id",
    "error",
    "reason",
    "binding_validation",
    "binding_counts",
    "target_hovered",
    "click_executed",
    "execution_applied",
    "delivery",
    "observation_unconfirmed",
    "retry_safe",
    "observation_reason",
    *sorted(
        ADJUSTMENT_RESULT_FIELDS
        | DRAG_RESULT_FIELDS
        | EXTERNAL_LINK_RESULT_FIELDS
        | TIMER_RESULT_FIELDS
    ),
)


def _transaction_view(transaction: Any) -> dict[str, Any] | None:
    """Strip the noisy raw snapshots off a bridge transaction view."""
    if not isinstance(transaction, dict) or not transaction:
        return None
    return {
        key: value
        for key, value in transaction.items()
        if key not in _TRANSACTION_VIEW_DROPPED_KEYS
    }


def _reconcile_readback_fields(record: dict[str, Any]) -> None:
    """A drag readback is observed (with final_position) or unavailable (with a
    reason); fields copied from an earlier view must not contradict it."""
    if not isinstance(record, dict):
        return
    if record.get("readback_status") == "observed":
        record.pop("readback_reason", None)
    elif record.get("readback_status") in ("unavailable", "pending"):
        # Drag final_position and adjust observed_value belong to "observed".
        record.pop("final_position", None)
        record.pop("observed_value", None)


def _surface_external_link_uncertainty(result: dict[str, Any]) -> None:
    transaction = result.get("transaction") or {}
    if not (
        result.get("external_link_returned")
        and result.get("opened") is False
        and (result.get("outcome_unconfirmed") or transaction.get("outcome_unconfirmed"))
    ):
        return
    # The successful URL-return envelope does not carry a native error.
    # Its retained uncertainty flag still proves that the callback may
    # have run effects before reaching the blocked opener.
    notice = (
        "The external URL was not opened. Earlier action effects may have run; "
        "do not repeat the action just to open the URL."
    )
    previous = result.get("warning")
    previous = previous if isinstance(previous, str) else ""
    if notice not in previous:
        result["warning"] = notice + (" " + previous if previous else "")


def _normalize_terminal_act_result(result: dict[str, Any]) -> None:
    """Replace admission optimism once the transaction is terminal-failed."""
    state = result.get("transaction_state")
    if state not in {"failed", "rejected"}:
        return
    result["ok"] = False
    result["success"] = False
    warning = result.get("warning")
    if isinstance(warning, str) and warning.startswith((
        *NEXT_STEP_NOTES, "Available output is shown.",
        "The action was submitted, but execution is not confirmed.",
    )):
        result.pop("warning", None)
    # ``status`` can also contain formatted stats/inventory occurrences. Only
    # replace the admission-layer word, never a real delivered status line.
    admission_status = result.get("status")
    if isinstance(admission_status, str) and admission_status in {"accepted", "submitted"}:
        result["status"] = state
    if result.get("message") == "Command 'act' submitted.":
        result["message"] = "Command 'act' {}.".format(state)
    if isinstance(result.get("pending"), bool):
        result["pending"] = False
    result["transaction_pending"] = False
    if "execution_pending" in result:
        result["execution_pending"] = False
    transaction = result.get("transaction")
    if isinstance(transaction, dict):
        transaction["pending"] = False
        if "execution_pending" in transaction:
            transaction["execution_pending"] = False
        if (
            result.get("action_nonce")
            and transaction.get("action_nonce") == result["action_nonce"]
            and transaction.get("reason") is not None
        ):
            result["reason"] = transaction["reason"]
        if transaction.get("observation_unconfirmed") is True:
            if transaction.get("operation", result.get("operation")) == "drag":
                result.update(observation_unconfirmed=True, outcome_confirmed=False, retry_safe=False)
                for key in DRAG_RESULT_FIELDS:
                    if key in transaction:
                        result[key] = transaction[key]
                result.pop("click_executed", None)
                result["error"] = transaction.get("error")
                result["message"] = (
                    "The drag outcome is unconfirmed. Read state and look up the original nonce; "
                    "do not repeat this drag."
                )
                return
            result.update(
                execution_applied=True, click_executed=True, observation_unconfirmed=True,
                outcome_confirmed=False, retry_safe=False,
            )
            result["error"] = transaction.get("error")
            # The click ran; only its result went unobserved. Retrying would
            # run it twice, and the story that follows shows what it did.
            result["message"] = (
                "The click ran; its result was not observed directly. Do not repeat it; "
                "read the story with {}.".format(tool_ref("wait"))
            )


def _apply_transaction_to_output(out: dict[str, Any], transaction: dict[str, Any] | None) -> None:
    """Attach transaction metadata without overwriting formatted output.

    Mutates ``out`` and normalizes the passed ``transaction`` view dict in place
    so shared ``data["transaction"]`` references observe identical terminal/readback fields.
    """
    if not transaction:
        return
    # A definitive receipt can resolve a prior lookup failure in this same
    # response. Remove only fields still owned by that earlier projection.
    for key, value in transaction_lookup_evidence(out.get("transaction")).items():
        if out.get(key) == value:
            out.pop(key, None)
    out["transaction"] = transaction
    out.update(transaction_lookup_evidence(transaction))
    for key in _TRANSACTION_PROMOTED_KEYS:
        if key in transaction:
            out[key] = transaction[key]
    _reconcile_readback_fields(transaction)
    _reconcile_readback_fields(out)
    if "pending" in transaction:
        out["transaction_pending"] = transaction["pending"]
    state = transaction.get("transaction_state")
    if (
        transaction.get("recovery_required") or out.get("recovery_required")
    ) and state in {"applied", "settled", "failed", "rejected"}:
        # The native receipt arrived, success or failure: the act is over,
        # so "recover and wait on this nonce" no longer applies.
        for key in ("recovery_required", "outcome_unconfirmed", "retry_safe"):
            if key == "retry_safe" and transaction.get("operation") == "drag":
                continue
            transaction.pop(key, None)
            out.pop(key, None)
        if transaction.get("reason") == "shim_result_unconfirmed":
            transaction.pop("reason", None)
            transaction.pop("error", None)
        if out.get("reason") == "shim_result_unconfirmed":
            out.pop("reason", None)
            out.pop("error", None)
            if state in {"applied", "settled"}:
                out["ok"] = out["success"] = True
            elif transaction.get("error"):
                out["error"] = transaction["error"]
    if transaction.get("recovery_required"):
        out.update(
            ok=False, success=False, recovery_required=True, outcome_unconfirmed=True, retry_safe=False,
        )
        out["error"] = transaction.get("error") or (
            "Native execution is unconfirmed. Recover delivery and wait on the original nonce; "
            "ask the game owner to stop and relaunch it if it cannot respond."
        )
        out["reason"] = transaction.get("reason")
    if transaction.get("transaction_state") in {"failed", "rejected"}:
        # The initial submission acknowledgement is optimistic.  A later
        # authoritative transaction view must not leave those booleans true.
        _normalize_terminal_act_result(out)
    _surface_external_link_uncertainty(out)


def _transaction_from_result(result: dict[str, Any]) -> dict[str, Any]:
    """Recover transaction metadata from a formatted act result."""
    transaction = {key: result[key] for key in _TRANSACTION_RESULT_RECOVERY_KEYS if key in result}
    pending = result.get("transaction_pending")
    if isinstance(pending, bool):
        transaction["pending"] = pending
    return transaction


# ---------------------------------------------------------------------------
# 2. Wait reconciliation, title guidance, store resets & decision merging
# ---------------------------------------------------------------------------

_TITLE_WAIT_PREFIX = ("The game is at its title screen and waits for one of its controls; ")

# Screens the stock game menu draws its pages and navigation on.
_GAME_MENU_PAGE_OWNERS = frozenset({
    "game_menu", "history", "save", "load", "preferences", "about", "help", "file_slots",
})
_GAME_MENU_PAGE_SCREENS = _GAME_MENU_PAGE_OWNERS | {"navigation", "menu"}

# The decision surface and the screen text that leads to it.
_WITHHELD_DECISION_FIELDS = DECISION_FIELDS + ("_screen_texts",)
_LIVE_SURFACE_KEYS = DECISION_FIELDS + ("unread_story", "playback_status")


def _title_wait_hint(start: str | None=None) -> str:
    action = (
        "use {} to begin.".format(start)
        if start
        else "use {} on one of them.".format(tool_ref("act"))
    )
    return _TITLE_WAIT_PREFIX + action


def _has_open_menu_page(buttons: Any) -> bool:
    # A ShowMenu page may keep both the shared menu tag and the entire
    # Start/Quit toolbar. The shim disables its selected menu destination.
    # A selected toggle (language, display mode, etc.) is not a page.
    rows = [b for b in buttons or () if isinstance(b, dict)]
    if any(
        b.get("is_selected")
        and item_is_disabled(b)
        and b.get("actions") == ["ShowMenu"]
        for b in rows
    ):
        return True
    # Some pages have no shortcut of their own. Use the current frame,
    # since a context poll may still describe the page we just left.
    if any(b.get("screen") in _GAME_MENU_PAGE_OWNERS for b in rows):
        return True
    # Shared tags alone also occur on custom titles. Look for a Return
    # alongside menu navigation, not a Return-based story choice.
    return any(
        b.get("screen") in ("menu", "navigation") and b.get("actions") == ["Return"]
        for b in rows
    ) and any("ShowMenu" in (b.get("actions") or ()) for b in rows)


def _add_title_guidance(out: dict[str, Any], data: dict[str, Any], buttons: Any, *, drawn: bool | None=None) -> None:
    # The title waits for one of its controls; advance() refuses there
    # and waiting brings nothing.
    buttons_list = [b for b in buttons or () if isinstance(b, dict)]
    # The menu tag can stay drawn through an opening story or difficulty
    # picker. Ending text, however, can accompany a real return to title.
    if drawn is False or _has_open_menu_page(buttons_list):
        return
    # A timed splash can look like the title, with only Mute and Options.
    # Nothing there waits for a click.
    enabled = [b for b in buttons_list if not item_is_disabled(b)]
    if enabled and all(b.get("actions") and not leads_on(b["actions"]) for b in enabled):
        return
    if buttons_list and (_rendered_has_story_text(out) or data.get("_screen_texts")):
        returned = any(
            payload.get("endings")
            or any(
                row.get("type") == "left_to_title"
                for row in payload.get("lifecycle") or ()
                if isinstance(row, dict)
            )
            for payload in (out, data)
        )
        # A heading owned by main_menu is not opening narration. Some
        # snapshots identify the title only by the controls' screen.
        title_heading = (
            not data.get("story")
            and not out.get("text")
            and not out.get("story")
            and all(b.get("screen") == "main_menu" for b in buttons_list)
            and sum("Start" in (b.get("actions") or ()) for b in buttons_list) <= 1
        )
        # Splash narration can share a reply with the first title. A
        # lingering toolbar alone or several Start choices are insufficient.
        # Preferences can reuse the title's entire navigation screen.
        # A picker can also have its own ShowMenu shortcut back.
        title_actions = [
            a
            for b in buttons_list
            if b.get("screen") not in ("quick_menu", "hud", "navigation")
            for a in b.get("actions") or ()
            if not (a == "ShowMenu" and str(b.get("label")).strip().casefold() == "back")
        ]
        start_menu = title_actions.count("Start") == 1 and any(
            a in ("Quit", "ShowMenu", "Continue", "Load", "FileLoad")
            for a in title_actions
        )
        if not (title_heading or start_menu or (drawn and returned)):
            return
    starts = [
        b
        for b in buttons_list
        if b.get("label")
        and not item_is_disabled(b)
        and "Start" in (b.get("actions") or ())
    ]
    # Several ways to start (a difficulty picker) are the player's to pick.
    start = starts[0] if len(starts) == 1 else None
    if start:
        label = str(start["label"])
        name = label.partition(" [image button, ")[0]
        if match_control_label(name, buttons_list)[0] is start:
            label = name  # "Start" for a picture listed with its position.
        interactions = (data.get("_decision_interactions") or data.get("_interactions") or [])
        matched = (match_control_label(label, interactions)[0] if interactions else start)
        if (
            not label.strip().isdigit()
            and match_control_label(label, buttons_list)[0] is start
            and matched
            and matched.get("id") == start.get("id")
        ):
            out["warning"] = _title_wait_hint(tool_ref("act", target=label))
        elif start.get("id"):
            # Only the final reply knows which numbers survived folding.
            out["_title_start_id"] = start["id"]
    if not out.get("warning"):
        out["warning"] = _title_wait_hint()


def _guide_from_title(result: dict[str, Any], data: dict[str, Any]) -> None:
    """Name the title's own controls, in place of a plain note to wait."""
    from .act_settle import WAIT_AGAIN_NOTES_KEY, act_story_handback_hint
    if (not data.get("_title_controls")
            or any(result.get(key) for key in ("pending", "error", "brief", "stream_closed"))
            or result.get("warning") not in (None, "", act_story_handback_hint())):
        return
    if result.get("transaction_state") == "applied" and result.get("label") in [
            row.get("label") for row in data["_title_controls"] if isinstance(row, dict)]:
        return  # This title's own Start was just clicked and has yet to leave.
    waiting = {key: result.pop(key) for key in ("warning", WAIT_AGAIN_NOTES_KEY) if key in result}
    _add_title_guidance(result, data, data["_title_controls"], drawn=True)
    if not result.get("warning"):
        result.update(waiting)


def _surface_transport_suspension(out: dict[str, Any], transport: Any) -> None:
    health = transport_health(transport)
    if isinstance(transport, dict) and health["visible"]:
        out["transport"] = dict(transport)
        out["transport"]["message"] = health["message"]


def _suppress_title_return_store_resets(data: dict[str, Any], game_state: dict[str, Any] | None, *, events: list[dict[str, Any]] | None=None) -> None:
    """Drop title-menu reset deltas that disagree with frozen final state."""
    status = data.get("status")
    if not isinstance(status, dict) or not isinstance(game_state, dict):
        return

    final_stats = game_state.get("stats")
    if isinstance(final_stats, dict) and isinstance(status.get("stats"), list):
        stats_events = [
            event
            for event in events or []
            if isinstance(event, dict)
            and event.get("type") == "stats_update"
            and not event.get("late_delivery")
            and not event.get("post_terminal")
        ]
        changes = [
            {
                name: value
                for name, value in (event.get("changed") or {}).items()
                if not str(name).startswith("_")
            }
            for event in stats_events
        ]
        # The ordered chain that ends in the frozen final value is real play
        # (3 -> 4 -> 5 keeps its +2); only a disagreeing sample after a stat's
        # last final value is a store reset.
        last_final = {}
        for index, changed in enumerate(changes):
            for name, value in changed.items():
                if name in final_stats and final_stats.get(name) == value:
                    last_final[name] = index
        reset_indices = {
            # Store reset observers publish one aggregate event. Once one
            # member proves that snapshot disagrees with frozen final state,
            # every member belongs to the same reset occurrence.
            index
            for index, changed in enumerate(changes)
            if any(
                (name not in final_stats or final_stats.get(name) != value)
                and index > last_final.get(name, -1)
                for name, value in changed.items()
            )
        }
        if reset_indices:
            kept = [event for index, event in enumerate(stats_events) if index not in reset_indices]
            status["stats"] = ((build_wait_data(kept).get("status") or {}).get("stats") or [])

    if "inventory" in status and isinstance(game_state.get("inventory"), list):

        def _inventory_signature(items):
            signature = []
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict):
                    name = item.get("name", str(item))
                    quantity = item.get("quantity")
                else:
                    name = str(item)
                    quantity = None
                signature.append((str(name), repr(quantity)))
            return sorted(signature)

        final_signature = _inventory_signature(game_state["inventory"])
        safe_inventory = []
        inventory_events = [
            event
            for event in events or []
            if isinstance(event, dict)
            and event.get("type") == "inventory_update"
            and not event.get("late_delivery")
        ]
        matching_indices = [
            index
            for index, event in enumerate(inventory_events)
            if isinstance(event.get("inventory"), list)
            and _inventory_signature(event["inventory"]) == final_signature
        ]
        last_final_index = max(matching_indices) if matching_indices else None
        kept_events = []
        restored_inventory = False
        for index, event in enumerate(inventory_events):
            if event.get("post_terminal"):
                continue
            snapshot = event.get("inventory")
            if isinstance(snapshot, list):
                # Independent POST ordering can let a reset arrive before the
                # bridge sees the title boundary. Preserve the ordered chain
                # that culminates in frozen final state, but reject divergent
                # snapshots after it (and unmatched reset-only batches).
                if (
                    last_final_index is None or index > last_final_index
                ) and _inventory_signature(snapshot) != final_signature:
                    continue
            event_status = build_wait_data([event]).get("status") or {}
            event_inventory = event_status.get("inventory") or []
            kept_events.append(event)
            if event.get("changed") is not None:
                if restored_inventory:
                    # Changes after a restored list are the update alone.
                    safe_inventory, restored_inventory = [], False
                safe_inventory.extend(event_inventory)
            else:
                safe_inventory = list(event_inventory)
                restored_inventory = _is_restored_inventory(event)
        if inventory_events:
            status.pop("inventory_current", None)
            if safe_inventory:
                status["inventory"] = safe_inventory
                if _inventory_unchanged_snapshot(kept_events):
                    status["inventory_current"] = True
            else:
                status.pop("inventory", None)

    if not any(value for value in status.values()):
        data.pop("status", None)


def _reconcile_status_stats_with_current(data: dict[str, Any], current: dict[str, Any], *, events: list[dict[str, Any]] | None=None, game_state: dict[str, Any] | None=None) -> None:
    """Replace sampled stat values only when live state is provably newer.

    Ren'Py can expose a returned menu before the store observer emits the
    mutation performed immediately before that return. A fast next action can
    therefore attribute the observer's old delta to the successor. Conversely,
    the observer emits ``stats_update`` before the scraper publishes its next
    game-state sample. Compare the source timestamps of the observations;
    their arrival sequence alone does not establish when the store was sampled.
    """
    live = current.get("stats") or {}
    try:
        live_ts = float((game_state or {}).get("_stats_ts"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return
    latest_update_ts = {}
    for event in events or []:
        if not isinstance(event, dict) or event.get("type") != "stats_update":
            continue
        try:
            event_ts = float(event.get("_ts"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        for name in event.get("changed") or {}:
            if not str(name).startswith("_"):
                latest_update_ts[name] = max(event_ts, latest_update_ts.get(name, event_ts))
    status = data.get("status") or {}
    updates = status.get("stats") or []
    for update in updates:
        if not isinstance(update, dict):
            continue
        name = update.get("stat")
        update_ts = latest_update_ts.get(name)
        if (
            update_ts is not None
            and live_ts > update_ts
            and name in live
            and update.get("value") != live[name]
        ):
            update["value"] = live[name]
            update.pop("delta", None)


_LATE_TRANSCRIPT_BASE_TYPES = frozenset({
    "narration", "dialogue", "auto_skipped", "screen_text", "notification", "choice_request",
    "input_request",
})

_LATE_TRANSCRIPT_STORY_TYPES = frozenset({"narration", "dialogue", "auto_skipped"})

# The returned request is the only one open, so any resolution row after
# it is its own (a resync may change the wire id).
_LATE_TRANSCRIPT_RESOLUTION_TYPES = frozenset({
    "choice_resolved", "choice_withdrawn", "input_resolved", "request_resolved", "user_choice",
})


def compute_late_transcript_anchor_seq(events: Sequence[dict[str, Any]], *, cursor: Any, has_decision_surface: bool) -> int:
    """Compute the bridge sequence floor above which trailing story may be rescued."""
    last_seq = max(
        (
            int(event.get("_seq", 0) or 0)
            for event in events
            if event.get("type") in _LATE_TRANSCRIPT_BASE_TYPES
        ),
        default=0,
    )
    if last_seq <= 0 and has_decision_surface and type(cursor) is int:
        # The screen's lead-up was read by earlier calls: rows past the read
        # position are the ones still to come.
        last_seq = cursor
    return last_seq


def select_late_transcript_candidates(transcript: Sequence[dict[str, Any]], *, last_seq: int, seen_seqs: AbstractSet[int], rescued_seqs: AbstractSet[int], pending_id: str | None) -> list[dict[str, Any]]:
    """Select trailing story rows recorded after a returned decision without crossing fences."""
    late = []
    for event in transcript:
        seq = int(event.get("_seq", 0) or 0)
        if seq <= last_seq or seq in seen_seqs or seq in rescued_seqs:
            continue
        etype = event.get("type")
        if (
            etype == ENDING_ROW_TYPE
            or etype in LIFECYCLE_ROW_TYPES
            or etype in _LATE_TRANSCRIPT_RESOLUTION_TYPES
            or (etype in ("choice_request", "input_request") and event.get("id") != pending_id)
        ):
            # Ordered history: the next wait delivers it in place. Story
            # after the returned request ended, or after a newer one, belongs
            # below that boundary, not above the returned request.
            break
        if etype in _LATE_TRANSCRIPT_STORY_TYPES:
            late.append(event)
        elif (etype not in _PREFETCH_BOOKKEEPING_EVENT_TYPES and row_shown_in_story_order(event)):
            # A row the reader sees that this pickup leaves for the next wait
            # (a notification, screen text): the lines after it must not jump
            # ahead of it. Stat and inventory deltas set no order (they are
            # reconciled against live state), as for the prefetch fence.
            break
    return late


def trim_rescued_transcript_seqs(rescued_seqs: AbstractSet[int], newly_rescued: Iterable[int]) -> set[int]:
    """Update and bound the set of transcript-rescued bridge sequence numbers."""
    updated = set(rescued_seqs)
    updated.update(newly_rescued)
    if len(updated) > 512:
        updated = set(sorted(updated)[-256:])
    return updated


def filter_already_rescued_events(events: Sequence[Any], rescued_seqs: AbstractSet[int]) -> list[Any] | None:
    """Return ``events`` without already-rescued sequences, or None if unchanged."""
    if not rescued_seqs:
        return None
    caught_up = {
        int(event.get("_seq", 0) or 0)
        for event in events
        if isinstance(event, dict)
        and int(event.get("_seq", 0) or 0) in rescued_seqs
    }
    if not caught_up:
        return None
    # Keep occurrence ownership after its queue copy catches up: a later
    # transcript read can still include that same row. Bridge sequences remain
    # monotonic across New Game; instance changes reset the whole context.
    return [
        event
        for event in events
        if not (isinstance(event, dict) and int(event.get("_seq", 0) or 0) in caught_up)
    ]


def _pending_id_from_data(data: dict[str, Any] | None) -> str | None:
    data = data or {}
    raw = data.get("_pending_raw") or {}
    pending = data.get("pending") or {}
    return raw.get("id") or pending.get("id")


def _suppress_resolved_synthetic_choice(data: dict[str, Any], transaction: dict[str, Any] | None) -> None:
    """Do not re-offer a just-resolved menu synthesized from stale state.

    Custom ``call screen`` choices sometimes exist only in game_state and are
    therefore represented with an empty request id. That fallback is valid,
    but one frame of stale interactions after a choice resolves can recreate
    the menu the player just answered. Suppress only an exact content match to
    the transaction's initial choice list. A different successor menu, or any
    authoritative request id, remains actionable.
    """
    if not isinstance(transaction, dict):
        return
    if transaction.get("transaction_state") != "settled":
        return
    if transaction.get("resolved_as") != "choice":
        return
    if not transaction.get("initial_request_id"):
        return
    if transaction.get("settled_pending"):
        return
    raw = data.get("_pending_raw")
    if not isinstance(raw, dict) or raw.get("type") != "choice_request":
        return
    if raw.get("id"):
        return

    signature = transaction.get(
        "initial_request_content_signature"
    ) or transaction.get("initial_request_signature")
    if not isinstance(signature, str):
        return
    try:
        initial = json.loads(signature)
    except (TypeError, ValueError):
        return
    if not isinstance(initial, dict):
        return

    def labels(items):
        result = []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                value = item.get("label") or item.get("caption") or ""
            else:
                value = item
            normalized = _normalize_label(str(value))
            if normalized:
                result.append(normalized)
        return result

    if labels(raw.get("choices")) != labels(initial.get("choices")):
        return
    data.pop("pending", None)
    data.pop("_pending_raw", None)
    clear_presentation(data)


def collect_data_auto_taken_labels(existing: AbstractSet[str] | None, data: Mapping[str, Any]) -> set[str]:
    """Return a set combining ``existing`` with this response's auto-taken labels."""
    kept = set(existing) if isinstance(existing, AbstractSet) else set()
    status = data.get("status")
    for label in (status.get("auto_skipped") if isinstance(status, dict) else None) or ():
        if label:
            kept.add(_normalize_label(str(label)))
    return kept


def _drop_auto_taken_scene_row(data: dict[str, Any], taken: AbstractSet[str]) -> bool:
    """Do not re-offer a scene row already reported as taken.

    A sample taken while a sole option waited out its auto-skip delay can
    outlive the take: Roadwarden once printed "(only option, taken
    automatically: I take a closer look.)" and then "THE SCENE CONTINUES
    1: I take a closer look." (7 of 9 blocks), which read as a second prompt.
    The row moves on by itself either way, so a repeat of a taken label is
    dropped and the story is handed back instead. *taken* spans the session
    since the last real decision, because a later merge or tail drain can
    restore the same stale sample. Returns True when it dropped one.
    """
    raw = data.get("_pending_raw")
    pending = data.get("pending")
    if not isinstance(raw, dict) or raw.get("_auto_advancing") is not True:
        return False
    if not isinstance(pending, dict) or pending.get("type") != "choice":
        return False
    live = [
        c
        for c in pending.get("choices") or ()
        if isinstance(c, dict) and not c.get("disabled") and not c.get("caption")
    ]
    if (len(live) != 1 or _normalize_label(str(live[0].get("label") or "")) not in taken):
        return False
    data.pop("pending", None)
    data.pop("_pending_raw", None)
    clear_presentation(data)
    return True


def _result_auto_taken_labels(result: dict[str, Any]) -> set[str]:
    """Labels a composed result reports as taken, wherever its story lives.

    Roadwarden button acts once carried no story rows at all: promotion had
    already flattened the story into text and its render sections, so the act
    rule found nothing taken and re-offered the row 7 times in an hour.
    """
    taken = set()
    seen = set()
    layer = result
    while isinstance(layer, dict) and id(layer) not in seen:
        seen.add(id(layer))
        for source in (layer, layer.get("_data")):
            if not isinstance(source, dict):
                continue
            for row in (* (source.get("_story_rows") or ()), * (source.get("story") or ())):
                if (isinstance(row, dict) and row.get("source") == "auto_skipped" and row.get("label")):
                    taken.add(_normalize_label(str(row["label"])))
            for section in source.get("_story_render_sections") or ():
                if isinstance(section, dict) and isinstance(section.get("auto_taken_label"), str):
                    taken.add(_normalize_label(section["auto_taken_label"]))
        layer = layer.get("wait")
    return taken


def apply_drop_auto_taken_from_act_result(result: dict[str, Any], session_taken: AbstractSet[str] | None) -> bool:
    """Drop an auto-taken scene row from a composed act result when repeated."""
    data = result.get("_data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return False
    taken = set(session_taken or ()) | _result_auto_taken_labels(result)
    if not _drop_auto_taken_scene_row(data, taken):
        return False
    result.pop("pending", None)
    result.pop("_pending_raw", None)
    clear_presentation(result)
    if not _has_actionable_rendered_state(result) and not result.get("stream_closed"):
        _mark_act_story_continues(result)
    return True


def should_forget_auto_taken_at_decision(data: Mapping[str, Any]) -> bool:
    """True when ``data`` presents a real decision that ends earlier auto-take memory."""
    pending = data.get("pending")
    raw = data.get("_pending_raw")
    real = (
        isinstance(pending, dict)
        and pending.get("type") in ("choice", "input")
        and not (isinstance(raw, dict) and raw.get("_auto_advancing") is True)
        and (
            pending.get("type") == "input"
            or any(
                isinstance(c, dict)
                and not c.get("disabled")
                and not c.get("caption")
                for c in pending.get("choices") or ()
            )
        )
    )
    # Persistent navigation (a HUD's Travel) is not a new decision; it would
    # clear the record while the stale sample is still served.
    buttons = data.get("buttons")
    return bool(
        real
        or any(
            _is_story_decision_button(b, _SUCCESSOR_DECISION_CATEGORIES)
            for b in (buttons if isinstance(buttons, list) else ())
        )
    )


def _declared_modal_panels(source: dict[str, Any] | None) -> list[str]:
    """Modal-overlay panel tags a raw shim payload declares."""
    return _declared_modal_overlay_tags(source if isinstance(source, dict) else None)


def _modal_panel_screen_is_stale(screen: dict[str, Any] | None, game_state: dict[str, Any] | None) -> bool:
    """Does this screen snapshot predate a panel the game_state already shows?

    ``handle_wait`` prefers the screen a transaction stamped on itself over a
    live ``/screen`` read. The bridge stamps ``settled_screen`` when it first
    observes the action's boundary, and for a panel toggle that boundary is
    the mid-click frame -- one frame BEFORE the panel renders. Composing from
    that snapshot means ``build_state_data`` never enters its overlay branch,
    so the panel contributes no ``_screen_texts`` and no ``_hidden_menu``,
    while the buttons still come from the live game_state. The live game_state
    is the newer sample, so its declaration wins.
    """
    live = _declared_modal_panels(game_state)
    if not live:
        return False
    shown = set(_declared_modal_panels(screen))
    return not set(live).issubset(shown)


def _clear_stale_screen_text_for_current_decision(data: dict[str, Any], state_data: dict[str, Any], *, modal_panel_open: bool=False) -> None:
    """Drop stale overlay scrape text when a fresh underlay decision appears.

    ``modal_panel_open`` is the live game_state's own answer to "is a declared
    modal panel on screen right now". While one is, the drained screen_text
    rows ARE the current surface, not a leftover scrape: clearing them there
    consumes the panel's body from the bridge cursor and no later call can
    re-deliver it.
    """
    if modal_panel_open:
        return
    # A row that names its screen is story the shim sent once. Its screen may
    # open and close before this decision, and no later read delivers the row
    # again, so only unowned scrape text is stale here.
    if state_data.get("_overlay_active") or state_data.get("_screen_texts"):
        return
    if not (state_data.get("pending") or state_data.get("buttons")):
        return
    story = data.get("story")
    if not isinstance(story, list):
        return
    filtered = [
        item
        for item in story
        if not (
            isinstance(item, dict)
            and item.get("source") == "screen_text"
            and not item.get("passive_overlay_snapshot")
            and not item.get("_screen_tags")
        )
    ]
    if filtered:
        data["story"] = filtered
    else:
        data.pop("story", None)
    data.pop("_screen_texts", None)
    data.pop("_overlay_active", None)
    data.pop("_overlay_snapshot_identity", None)
    data.pop("_overlay_panel", None)
    data.pop("_modal_overlay_screens", None)
    data.pop("_modal_overlay_panel", None)
    data.pop("_hidden_menu", None)


def _build_decision_state_data(raw: dict[str, Any]) -> dict[str, Any]:
    """Build rendered decision data with its exact actionable fingerprint."""
    restoration = raw.get("restoration") or {}
    if restoration.get("restore_id") and not restoration.get("ready"):
        raw = dict(raw, pending_request=None, game_state={}, screen={})
    data = build_state_data(raw)
    if restoration:
        data["_restoration"] = restoration
    return data


def _build_current_decision_data(*, gs: dict[str, Any] | None, screen: dict[str, Any] | None, pending: dict[str, Any] | None, status: str='running', context: dict[str, Any] | None=None) -> dict[str, Any]:
    """Build the canonical current decision payload used by state/wait."""
    raw = {
        "status": status, "game_state": gs or {}, "pending_request": pending, "screen": screen or {},
        "context": context,
    }
    return _build_decision_state_data(raw)


def _merge_decision_data(data: dict[str, Any], state_data: dict[str, Any], *, replace_pending: bool=False, replace_footer: bool=False) -> None:
    """Merge build_state_data() decision fields into wait data.

    Wait data may have a structured status block; screen-act data may instead
    carry a status string. Preserve either shape rather than copying
    state_data["status"]. Everything actionable comes from the shared builder.
    """
    # Observed pacing belongs to this current sample, never to a prior wait.
    data.pop("playback_status", None)
    data.pop("timed_choice", None)
    data.pop("_ended_choice_request_id", None)
    data.pop("_live_prompt_screens", None)
    data.pop("_title_controls", None)
    data.pop("_sole_option_auto_advancing", None)  # Like the timer: this sample only.
    data.pop("input_controls", None)
    # The decision surface (DECISION_FIELDS): its interaction rows supply
    # the selected binding proof when the final wait response publishes its
    # numbered controls (the surface snapshot deliberately omits revisions;
    # copying it alone loses that proof).
    for key in DECISION_FIELDS + (
        "playback_status",
        # The bridge's current (unresolved) anomaly latch, so a wait that
        # began after the crash was first streamed still renders it while
        # the exception screen is up. Streamed and latched copies of the
        # same anomaly render as one line.
        "anomalies",
        "_overlay_active",
        "_overlay_snapshot_identity",
        "_overlay_panel",
        "_modal_overlay_screens",
        "_modal_overlay_panel",
        "_screen_texts",
        "_screen_text_owners",
        "_title_boundary",
        "_foreign_action_boundary",
    ):
        if key in state_data:
            data[key] = state_data[key]
        elif replace_pending and key in ("pending", "_pending_raw"):
            data.pop(key, None)
    if "_screen_texts" in state_data and "_screen_text_owners" not in state_data:
        data.pop("_screen_text_owners", None)  # Owners describe only their own texts.
    if presentation_value(state_data):
        copy_presentation(data, state_data)
    summary = state_data.get("_stats_summary")
    # The observer and screen sampler publish independently. A formatted
    # summary cannot be patched safely when this response's deltas disagree.
    sampled_stats = state_data.get("stats") or {}
    status = data.get("status")
    updates = (status.get("stats") or []) if isinstance(status, dict) else []
    if any(
        isinstance(update, dict)
        and update.get("stat") in sampled_stats
        and update.get("value") != sampled_stats[update["stat"]]
        for update in updates
    ):
        data.pop("_footer", None)
        return
    if summary and (replace_footer or "_footer" not in data):
        data["_footer"] = "  " + render_game_label(summary)  # mod text, as state() renders it


def decide_unnamed_pending_merge(data: Mapping[str, Any], state_data: Mapping[str, Any], *, unnamed_labels: Sequence[str], acted_id: Any) -> bool:
    """Decide whether an unnamed live choice surface should adopt ``state_data``."""
    state_id = _pending_id_from_data(dict(state_data))
    if not state_id and data.get("buttons"):
        return True
    if (
        state_id
        and state_id != acted_id
        and _numbered_choice_labels((state_data.get("_pending_raw") or {}).get("choices"))
        == list(unnamed_labels)
    ):
        return True
    return False


def _strip_live_surface(data: dict[str, Any]) -> None:
    """The game is no longer running for this session: no cached control,
    timer, input or pacing hint is live, whatever composition found."""
    for key in _LIVE_SURFACE_KEYS:
        data.pop(key, None)


def _same_observation(first: object, second: object) -> bool:
    """Two reads of a published screen/game_state are the same publication."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    if type(first.get("_seq")) is int and type(second.get("_seq")) is int:
        return first["_seq"] == second["_seq"]
    return first == second


def resolve_closed_stream_process(data: dict[str, Any], prior_process: str | None) -> str | None:
    """Determine known game process state on a closed stream and return persisted update."""
    if not data.get("stream_closed"):
        return None
    known = {"process_exiting": "exiting", "process_gone": "gone"}
    for row in data.get("lifecycle") or ():
        kind = row.get("type")
        if kind in known:
            data["process"] = known[kind]
        elif kind == "reservation_ended" and row.get("process"):
            data["process"] = row["process"]
    if data.get("process") and data["process"] != "unconfirmed":
        return str(data["process"])
    if not data.get("process"):
        data["process"] = prior_process or "unconfirmed"
    return None


# ---------------------------------------------------------------------------
# 3. Multi-render composition, status coalescing & story-section ordering
# ---------------------------------------------------------------------------

_DELIVERED_STATUS_KEY = "_delivered_status"
# Private marker on an act result: its rendered text still carries the game's
# own say/narration lines even though a settle pass has already replaced
# result["_data"] with a bare state snapshot.  _adopt_render() only
# rewrites its fixed key list, so this survives the promotion chain and lets a
# LATER settle pass know the text it is about to discard is script output.
_SCRIPT_STORY_MARKER = "_carries_script_story"


def _result_carries_script_story(result: dict[str, Any]) -> bool:
    return bool(result.get(_SCRIPT_STORY_MARKER)) or _rendered_has_script_story(result)


def _carries_once_sent_story(result: dict[str, Any]) -> bool:
    """Script story, or a row that names its screen: that is sent once too, and
    the screen may have closed, so no newer render repeats it."""
    story = (result.get("_data") or {}).get("story")
    return _result_carries_script_story(result) or any(
        isinstance(row, dict) and row.get("_screen_tags") and str(row.get("text") or "").strip()
        for row in (story if isinstance(story, list) else ()))


def _merged_delivery_gaps(result: dict[str, Any], wait_result: dict[str, Any]) -> list[dict[str, Any]]:
    # Delivery diagnostics are consumed occurrences, not a replaceable state
    # sample. Keep them across later empty/state-only settlement renders.
    delivery_gaps = list(result.get("delivery_gaps") or [])
    for gap in wait_result.get("delivery_gaps") or []:
        identity = gap.get("_occurrence_id") or gap.get("_bridge_seq")
        if not any(
            (identity is not None and identity == (old.get("_occurrence_id") or old.get("_bridge_seq")))
            or (identity is None and gap == old)
            for old in delivery_gaps
        ):
            delivery_gaps.append(gap)
    return delivery_gaps


def _merged_occurrences(result: dict[str, Any], wait_result: dict[str, Any]) -> dict[str, list[Any]]:
    """Endings and lifecycle rows delivered by any read composing one result,
    deduplicated by bridge sequence; a later read never erases them."""
    merged = {}
    for key in ("endings", "lifecycle"):
        rows = list(result.get(key) or [])
        for row in wait_result.get(key) or []:
            if not any(
                (row.get("seq") is not None and row.get("seq") == old.get("seq"))
                or row == old
                for old in rows
            ):
                rows.append(row)
        if rows:
            merged[key] = rows
    return merged


def _carry_control_notices(result: dict[str, Any], wait_result: dict[str, Any]) -> None:
    notices = list(result.get("control_notices") or [])
    for row in wait_result.get("control_notices") or []:
        if row not in notices:
            notices.append(row)
    if notices:
        result["control_notices"] = notices
        result["control_notice"] = "\n".join(row["text"] for row in notices)


def _carry_delivery_gaps(result: dict[str, Any], wait_result: dict[str, Any]) -> None:
    _carry_control_notices(result, wait_result)
    result.update(_merged_occurrences(result, wait_result))
    gaps = _merged_delivery_gaps(result, wait_result)
    if gaps:
        result["delivery_gaps"] = gaps
        result["delivery_note"] = "\n".join(gap["text"] for gap in gaps)


def _merged_command_results(result: dict[str, Any], wait_result: dict[str, Any]) -> list[Any]:
    """Late command results from both renders, each once.

    They are consumed deliveries: a "Save was NOT written" correction drained
    into the older render would otherwise vanish when the newer one is
    promoted over it.
    """
    rows = []
    for source in (result, wait_result):
        for row in ((source.get("command_results") or []) if isinstance(source, dict) else []):
            if row not in rows:
                rows.append(row)
    return rows


def _set_command_results(result: dict[str, Any], rows: list[Any]) -> None:
    if not rows:
        return
    result["command_results"] = list(rows)
    note = "\n".join(_late_command_result_text(row) for row in rows if _late_command_result_shown(row))
    if note:
        result["command_result_note"] = note


def _consumed_status(result: dict[str, Any]) -> Any:
    """The status a result delivered from consumed stat/inventory deltas.

    A render marks it with a dict _data.status; once composed, the result
    records it under _DELIVERED_STATUS_KEY, since a promoted _data no longer
    shows it. Live status lines are not consumed and may be replaced.
    """
    if not isinstance(result, dict):
        return None
    if result.get(_DELIVERED_STATUS_KEY):
        return result[_DELIVERED_STATUS_KEY]
    data = result.get("_data") if isinstance(result.get("_data"), dict) else {}
    if isinstance(data.get("status"), dict) and data.get("status"):
        return result.get("status") or None
    return None


def _merge_status_output(previous: Any, current: Any) -> Any:
    """Merge delivered status occurrences without changing wire format.

    Not the same rule as ``format.build_wait_data``'s stat coalescing, which
    runs over the raw events of ONE wait and therefore sums composable numeric
    deltas. This merges two already-coalesced windows, whose deltas can
    overlap (A+B followed by B+C) with no occurrence ids left to tell the
    repeat from a new transition. Identical windows are delivered once; distinct
    windows remain separate instead of summing their potentially overlapping deltas.
    """
    if not previous:
        return current
    if not current:
        return previous
    if previous == current:
        return current
    if isinstance(previous, str) and isinstance(current, str):
        # Text has no occurrence identity. Repeated deltas can be distinct
        # transitions, so it cannot prove that either occurrence is a replay.
        return previous.rstrip() + "\n" + current.lstrip()
    if isinstance(previous, dict) != isinstance(current, dict):
        # A JSON render's lifecycle word ("waiting") is not a delivered
        # delta block: it never replaces one (an Echoes "Evidence 0->2" delta was lost that way).
        return previous if isinstance(previous, dict) else current
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return current

    merged = dict(previous)
    for key, value in current.items():
        if key == "inventory":
            # Inventory snapshots are complete, so the newest wins, and with
            # it whether it is only the current inventory or an update.
            merged[key] = list(value or [])
            merged.pop("inventory_current", None)
            if current.get("inventory_current"):
                merged["inventory_current"] = True
            continue
        if key == "stats":
            prior_entries = list(merged.get(key) or [])
            # Settle/state promotion can replay part of an already delivered
            # batch alongside a new stat. Remove exact overlap before delta
            # coalescing so the replay cannot double-count a transition.
            fresh_entries = [entry for entry in list(value or []) if entry not in prior_entries]
            combined = prior_entries + fresh_entries
            coalesced = {}
            order = []
            for entry in combined:
                if not isinstance(entry, dict) or not entry.get("stat"):
                    continue
                name = entry["stat"]
                if name not in coalesced:
                    coalesced[name] = dict(entry)
                    order.append(name)
                    continue
                prior = coalesced[name]
                prior["value"] = entry.get("value")
                # Each promoted wait has already coalesced its own event
                # window. Those windows can overlap (A+B followed by B+C),
                # and no occurrence IDs survive in JSON status. Summing here
                # would fabricate A+B+B+C, so the newer aggregate is the
                # conservative authoritative description for this stat.
                if "delta" in entry:
                    prior["delta"] = entry.get("delta")
                else:
                    prior.pop("delta", None)
            merged[key] = [coalesced[name] for name in order]
            continue
        if isinstance(value, list):
            combined_list = list(merged.get(key) or [])
            for item in value:
                if item not in combined_list:
                    combined_list.append(item)
            merged[key] = combined_list
            continue
        merged[key] = value
    return merged


def _record_consumed_status(result: dict[str, Any], previous: Any, newer: dict[str, Any]) -> None:
    """One rule for every composition path (plain and story-preserving
    promotion, wait absorption): the consumed status delivered so far plus
    the newer render's own consumed status."""
    combined = _merge_status_output(previous, _consumed_status(newer))
    if combined:
        result[_DELIVERED_STATUS_KEY] = combined


def _complete_story_sections(output: dict[str, Any]) -> list[dict[str, Any]]:
    """Complete occurrence plans using whole normalized lines, in any order.

    The plan owns occurrence order. Prose is only a source of missing rows;
    it may still be in append order after a late event was inserted into the
    plan. Consume each matching prose block once, without changing identities.
    """
    sections = _story_render_sections(output)
    text = _render_value_text(output.get("text"))
    if not text:
        return sections
    lines = text.splitlines()
    normalized = [line.strip() for line in lines]
    starts = {}
    for index, line in enumerate(normalized):
        starts.setdefault(line, []).append(index)
    consumed = set()
    positions = {}
    cursor = 0

    def _free_block(start, block):
        return normalized[start : start + len(block)] == block and not any(
            i in consumed for i in range(start, start + len(block))
        )

    for index, section in enumerate(sections):
        if section.get("channel") != "text":
            continue
        block = [line.strip() for line in section["text"].splitlines()]
        if not block:
            continue
        # Prefer the next unused block after the previous match, so identical
        # lines keep their order; fall back to an earlier block only for a
        # late row that was appended out of order.
        candidates = starts.get(block[0], ())
        chosen = next((s for s in candidates if s >= cursor and _free_block(s, block)), None)
        if chosen is None:
            chosen = next((s for s in candidates if _free_block(s, block)), None)
        if chosen is None:
            continue
        consumed.update(range(chosen, chosen + len(block)))
        positions[chosen] = index
        cursor = max(cursor, chosen + len(block))
    additions = {}
    start = 0
    while start < len(lines):
        if start in consumed:
            start += 1
            continue
        end = start + 1
        while end < len(lines) and end not in consumed:
            end += 1
        missing = "\n".join(lines[start:end]).strip()
        if missing:
            next_start = next((i for i in sorted(positions) if i >= end), None)
            before = (positions[next_start] if next_start is not None else len(sections))
            additions.setdefault(before, []).append({"channel": "text", "text": missing})
        start = end
    complete = []
    for index in range(len(sections) + 1):
        complete.extend(additions.get(index, []))
        if index < len(sections):
            complete.append(sections[index])
    return complete


def _story_section_identified(section: dict[str, Any]) -> bool:
    return (bool(section.get("occurrence_ids")) or type(section.get("_bridge_seq")) is int)


def _merge_followup_story_sections(previous: list[dict[str, Any]], followup: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge a follow-up wait's story plan into what the agent already has.

    * Previous sections, identified or not, were already assembled for the
      agent and are never dropped.
    * Identified follow-up rows are bridge occurrences: merged by sequence,
      so a genuinely repeated line with its own sequence is kept.
    * Anonymous follow-up prose is a state snapshot (the bridge stamps every
      real story row with a sequence). Only lines not already shown are kept,
      counted per occurrence so a legitimately doubled line survives.
    """
    identified = [s for s in followup if s.get("channel") != "text" or _story_section_identified(s)]
    merged = _merge_story_render_sections_by_bridge_sequence(previous, identified)
    # Where each already-shown line sits in the merged plan, per occurrence.
    shown = {}
    for index, section in enumerate(merged):
        if section.get("channel") == "text":
            for line in section["text"].splitlines():
                key = line.strip()
                if key:
                    shown.setdefault(key, []).append(index)

    def _merged_index(section):
        for index, candidate in enumerate(merged):
            if candidate is section or (
                candidate.get("text") == section.get("text")
                and candidate.get("_bridge_seq") == section.get("_bridge_seq")
                and candidate.get("occurrence_ids")
                == section.get("occurrence_ids")
            ):
                return index
        return None

    # New anonymous lines go just before the next line they precede in the
    # follow-up (an already-shown line or an identified row), else at the end.
    # Anchors only move forward: a repeated line anchors to its next
    # occurrence after the previous anchor, so a snapshot's new line is not
    # placed before story it follows. A repeat with no later occurrence is
    # consumed as already shown without anchoring.
    insertions = {}
    pending = []
    last_anchor = 0
    for section in followup:
        if section.get("channel") == "text" and not _story_section_identified(section):
            for line in section["text"].splitlines():
                key = line.strip()
                if not key:
                    continue
                if shown.get(key):
                    later = [i for i in shown[key] if i >= last_anchor]
                    if not later:
                        shown[key].pop(0)
                        continue
                    anchor = later[0]
                    shown[key].remove(anchor)
                    last_anchor = anchor
                    if pending:
                        insertions.setdefault(anchor, []).extend(pending)
                        pending = []
                    continue
                pending.append(line)
        elif pending:
            anchor = _merged_index(section)
            if anchor is not None and anchor >= last_anchor:
                insertions.setdefault(anchor, []).extend(pending)
                pending = []
                last_anchor = anchor
    result = []
    for index, section in enumerate(merged):
        if insertions.get(index):
            result.append({"channel": "text", "text": "\n".join(insertions[index]).strip()})
        result.append(section)
    if pending:
        result.append({"channel": "text", "text": "\n".join(pending).strip()})
    return result


def _active_overlay_snapshot_replaces_previous(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    """True when the current blocking-overlay snapshot supersedes the prior one."""
    previous_data = previous.get("_data") or {}
    current_data = current.get("_data") or {}
    if not (
        isinstance(previous_data, dict)
        and isinstance(current_data, dict)
        and previous_data.get("_overlay_active")
        and current_data.get("_overlay_active")
    ):
        return False
    previous_identity = previous_data.get("_overlay_snapshot_identity")
    current_identity = current_data.get("_overlay_snapshot_identity")
    current_text = _render_value_text(current.get("screen_text"))
    return bool(current_text and previous_identity and previous_identity == current_identity)


def _is_co_terminal_older_story_snapshot(previous_text: str, previous_sections: list[dict[str, Any]], new_text: str, new_sections: list[dict[str, Any]]) -> bool:
    """Recognize an older state-history snapshot converging on current story.

    Under a slow settle, reconstructed dialogue history can arrive after the
    transaction output and contain an older opening followed by the same
    current scene tail. Some bridge paths stamp that snapshot with transport
    sequence metadata, so provenance cannot distinguish it reliably. The
    chronology can: fresh story cannot precede a substantial tail that was
    already delivered. Withhold the later story channel while still merging
    its pending and state fields.
    """
    if not previous_text or not new_text:
        return False
    # Reconstructed history may carry a new transport stamp, but arrives
    # as a single multiline block. A multiline clue followed by separate
    # occurrences is still a batch of events. Let the normal occurrence
    # merger keep new rows and suppress only identities it already saw.
    text_sections = [s for s in new_sections or [] if s.get("channel", "text") == "text"]
    if len(text_sections) > 1 and any(section_identities(s) for s in text_sections):
        return False
    if len(text_sections) == 1 and section_identities(text_sections[0]):
        if sum(bool(line.strip()) for line in str(text_sections[0].get("text") or "").splitlines()) <= 1:
            return False

    previous_lines = previous_text.splitlines()
    new_lines = new_text.splitlines()
    overlap = 0
    for size in range(min(len(previous_lines), len(new_lines)), 0, -1):
        if previous_lines[-size:] == new_lines[-size:]:
            overlap = size
            break
    if overlap < 3 or overlap == len(new_lines):
        return False
    return sum(len(line.strip()) for line in new_lines[-overlap:]) >= 120


def _carry_outage_note(result: dict[str, Any], newer: dict[str, Any]) -> None:
    """Say that the newest read broke off; drop it once a later read worked."""
    old, note = result.get("_outage_note"), newer.get("_outage_note")
    if old and not note and (newer.get("ok") is False or newer.get("recovery_required")
                             or newer.get("_state_unavailable")
                             or (newer.get("_data") or {}).get("_state_unavailable")):
        return  # That read failed too.
    result.pop("_outage_note", None)
    if old:
        result.pop("_outage_reported", None)
    warning = str(result.get("warning") or "")
    if old and old in warning:
        warning = " ".join(warning.replace(old, "").split())
    if note:
        result.update(_outage_reported=True, _outage_note=note)
        warning = " ".join(filter(None, (warning, note)))
    if warning:
        result["warning"] = warning
    elif old:
        result.pop("warning", None)


def _adopt_render(result: dict[str, Any], wait_result: dict[str, Any], *, merge_status: bool=True) -> None:
    """Make a newer render the result's screen (_merge_newer_render, keep_story=False).

    Overlay rows are the one exception to "the newer render wins". The
    passive-overlay ledger hands each row out exactly once, so rows already
    spent into ``result`` are carried across the promotion (deduplicated
    against whatever the newer render shows) instead of being dropped with
    the output that happened to collect them.
    """
    keys = (
        "text", "story", "_story_rows", "screen_text", "status", "pending", "anomaly_note",
        "playback_status", "timed_choice", "timer_guidance", "pacing_guidance", "unread_story",
        "input_controls", "delivery_gaps", "input_guidance", "delivery_note", "closure_note",
        "command_results", "command_result_note", "overlay_note", "buttons", "_buttons_categorized",
        "controls", "brief", "stream_closed", "process", "endings", "lifecycle", "_footer", "_data",
        "_pending_raw", "_title_boundary", "_foreign_action_boundary", _OVERLAY_DELIVERIES_KEY,
        _SCREEN_TEXT_BEFORE_STORY_KEY, _STORY_RENDER_SECTIONS_KEY, WITHHELD_ROWS_KEY,
    )
    # The newer render's screen is adopted whole (format.SCREEN_FIELDS).
    keys += tuple(key for key in SCREEN_FIELDS if key not in keys)
    delivery_gaps = _merged_delivery_gaps(result, wait_result)
    command_results = _merged_command_results(result, wait_result)
    # A status rendered from consumed stat/inventory deltas is delivered
    # once; no newer render may erase it (_consumed_status). The
    # story-preserving caller merges the whole previous status itself.
    delivered_status = _consumed_status(result)
    occurrences = _merged_occurrences(result, wait_result)
    _carry_control_notices(result, wait_result)
    carried = _overlay_delivery_records(result)
    carried_sections = [
        {
            "channel": "screen_text",
            "text": record["text"],
            "delivery_ids": [record["id"]],
            **(
                {"_bridge_seq": record["_bridge_seq"]}
                if type(record.get("_bridge_seq")) is int
                else {}
            ),
        }
        for record in carried
    ]
    wait_sections = _complete_story_sections(wait_result)
    _carry_outage_note(result, wait_result)
    copy_presentation(result, wait_result)
    carried_as_list = isinstance(result.get("screen_text"), list)
    for key in keys:
        result.pop(key, None)
    for key in keys:
        if key in wait_result:
            result[key] = wait_result[key]
    if delivery_gaps:
        result["delivery_gaps"] = delivery_gaps
        result["delivery_note"] = "\n".join(gap["text"] for gap in delivery_gaps)
    _set_command_results(result, command_results)
    if delivered_status and merge_status:
        result["status"] = _merge_status_output(delivered_status, result.get("status"))
    _record_consumed_status(result, delivered_status, wait_result)
    result.update(occurrences)
    if carried:
        _carry_overlay_deliveries_into(result, carried, as_list=carried_as_list)
    sections = _merge_story_render_sections_by_bridge_sequence(carried_sections, wait_sections)
    if sections:
        result[_STORY_RENDER_SECTIONS_KEY] = sections
        if all(
            section.get("occurrence_ids")
            or type(section.get("_bridge_seq")) is int
            for section in sections
        ):
            result["text"] = "\n".join(
                section["text"]
                for section in sections
                if section.get("channel") == "text"
            )
        _order_overlay_deliveries_by_sections(result, sections)


def _adopt_render_keeping_story(result: dict[str, Any], wait_result: dict[str, Any]) -> None:
    """Adopt a newer render's screen after the story already delivered
    (_merge_newer_render, keep_story=True). Also records it as ``result["wait"]``."""
    previous_sections = _complete_story_sections(result)
    # JSON shows a called screen's text as the screen only. Once another
    # screen replaces it, that text is story: it was read once (a chapter card).
    # New text on the same screen (a clock) closes nothing, and a read that
    # does not name its screens decides nothing, unless the game has ended.
    newer_data = wait_result.get("_data") or {}
    live = newer_data.get("_live_prompt_screens")
    if live is None and any(source.get(key) for source in (wait_result, newer_data)
                            for key in ("stream_closed", "_closure_pending", "_title_boundary")):
        live = ()
    withheld = list(result.get(WITHHELD_ROWS_KEY) or ())
    closed = [row for row in withheld if live is not None
              and not set(map(str, row.get("_screen_tags") or ())) & set(map(str, live))]
    still_shown = [row for row in withheld if row not in closed]
    if _active_overlay_snapshot_replaces_previous(result, wait_result):
        closed = []
        # Blocking overlays are current-state snapshots, not occurrences. A
        # settle chain can observe the same LOG/KIT panel several times; only
        # explicitly identified historical rows are additive across those
        # reads. Keeping every unowned snapshot produced sixfold
        # and sevenfold panel replays even though the bridge journal contained
        # one clean screen_text event.
        previous_sections = [
            section
            for section in previous_sections
            if section.get("channel") != "screen_text"
            or section_identities(section)
        ]
    previous_text = _render_value_text(result.get("text"))
    previous_status = result.get("status")
    if not previous_text:
        previous_text = "\n".join(s["text"] for s in previous_sections if s.get("channel") == "text")
    if _is_co_terminal_older_story_snapshot(
        previous_text, previous_sections, _render_value_text(wait_result.get("text")),
        _story_render_sections(wait_result),
    ):
        # A state read can reconstruct the whole visible dialogue history
        # without source occurrence ids.  When it ends at the same substantial
        # story tail as the transaction output, it is an older snapshot of the
        # same scene, not fresh narration.  Keep its state/pending fields while
        # withholding only the unowned story channel.
        wait_result = dict(wait_result)
        wait_result.pop("text", None)
        wait_result.pop("story", None)
        wait_result[_STORY_RENDER_SECTIONS_KEY] = [
            section
            for section in _story_render_sections(wait_result)
            if section.get("channel") != "text"
        ]
        data = wait_result.get("_data")
        if isinstance(data, dict) and data.get("story"):
            wait_result["_data"] = {**data, "story": []}
    previous_story = list(result.get("_story_rows", result.get("story")) or []) + closed
    previous_deliveries = _overlay_delivery_records(result)
    story_deliveries = [record for record in previous_deliveries if record.get("channel") == "story"]
    result[_OVERLAY_DELIVERIES_KEY] = [
        record
        for record in previous_deliveries
        if record.get("channel") != "story"
    ]
    result["wait"] = wait_result
    _adopt_render(result, wait_result, merge_status=False)
    if still_shown:
        # Read again without its event: the row is still owed when it closes.
        newer_rows = list(result.get(WITHHELD_ROWS_KEY) or ())
        texts = {row.get("text") for row in newer_rows}
        result[WITHHELD_ROWS_KEY] = [row for row in still_shown if row.get("text") not in texts] + newer_rows
    # Status events are occurrences just like story text. A follow-up state
    # render often carries the successor menu/footer but no event batch; it
    # must not erase a stats/inventory update already delivered by the
    # transaction wait.
    current_status = result.get("status")
    if previous_status:
        result["status"] = _merge_status_output(previous_status, current_status)
    promoted_sections = _story_render_sections(result)
    new_text = _render_value_text(result.get("text"))
    if previous_text and previous_text not in new_text:
        result["text"] = _join_story_text(previous_text, new_text)
    if previous_story:
        current_story = list(result.get("_story_rows", result.get("story")) or [])
        result["_story_rows"] = merge_story_rows(previous_story, current_story)
        result["story"] = public_story_rows(result["_story_rows"])
    # These occurrences never left the preserved text channel. Reattach only
    # their ownership records; carrying their strings would print them twice.
    _merge_overlay_delivery_records(result, story_deliveries)
    sections = _merge_followup_story_sections(previous_sections, promoted_sections)
    if sections:
        result[_STORY_RENDER_SECTIONS_KEY] = sections
        result["text"] = "\n".join(
            section["text"]
            for section in sections
            if section.get("channel") == "text"
        )
        _order_overlay_deliveries_by_sections(result, sections)


def _keep_rejected_render_occurrences(result: dict[str, Any], wait_result: dict[str, Any]) -> None:
    """Keep script story from a follow-up wait the settle chain rejected
    (_merge_newer_render, adopt_state=False).

    Every follow-up ``handle_wait`` inside the act settle consumes the bridge
    event stream. Screen scrapes stay droppable because the successor render
    carries current state; the game's own say/narration lines are occurrences
    and are never droppable.
    """
    _carry_outage_note(result, wait_result)
    previous_consumed = _consumed_status(result)
    if wait_result.get("status"):
        result["status"] = _merge_status_output(result.get("status"), wait_result["status"])
    _record_consumed_status(result, previous_consumed, wait_result)
    # Gaps, notices, ending and lifecycle rows (deduplicated by bridge
    # sequence) and consumed corrections travel like story.
    _carry_delivery_gaps(result, wait_result)
    _set_command_results(result, _merged_command_results(result, wait_result))
    if not _carries_once_sent_story(wait_result):
        return
    # JSON has structured story rows and no text section. They have already
    # been consumed/claimed just like rendered prose, so retain them too.
    if isinstance(wait_result.get("story"), list):
        new_story = [
            row
            for row in wait_result.get("_story_rows", wait_result["story"])
            if isinstance(row, dict)
            and row.get("type") in ("dialogue", "narration", "say")
            and (row.get("source") != "screen_text" or row.get("_screen_tags"))
        ]
        if new_story:
            result["_story_rows"] = merge_story_rows(
                result.get("_story_rows", result.get("story")) or [], new_story
            )
            result["story"] = public_story_rows(result["_story_rows"])
            result[_SCRIPT_STORY_MARKER] = True
    new_text = _render_value_text(wait_result.get("text"))
    if not new_text:
        return
    previous_text = _render_value_text(result.get("text"))
    previous_sections = _complete_story_sections(result)
    # Screen scrapes stay droppable here; only the text channel is absorbed.
    followup = [
        section
        for section in _complete_story_sections(wait_result)
        if section.get("channel") == "text"
    ]
    sections = _merge_followup_story_sections(previous_sections, followup)
    merged_text = "\n".join(section["text"] for section in sections if section.get("channel") == "text")
    if merged_text.strip() == previous_text.strip():
        return
    result[_STORY_RENDER_SECTIONS_KEY] = sections
    result["text"] = merged_text
    result[_SCRIPT_STORY_MARKER] = True


def decide_settle_render_story_retention(result: dict[str, Any], newer: dict[str, Any], *, stale_scrape_risk: bool) -> tuple[bool, bool]:
    """Return ``(keep_story, previous_is_script_story)`` for ``_adopt_settle_render``."""
    has_previous_story = bool(str(result.get("text") or "").strip() or result.get("story"))
    previous_is_script_story = _carries_once_sent_story(result)
    keep_story = has_previous_story and (
        previous_is_script_story
        or (not stale_scrape_risk and not _rendered_has_story_text(newer))
    )
    return keep_story, previous_is_script_story


# ---------------------------------------------------------------------------
# 4. Pure input guidance, confirm-hook progress & transcript entry rendering
# ---------------------------------------------------------------------------

_INPUT_OUTCOME_GUIDANCE = {
    "input_outcome_unknown": (
        "The input's outcome could not be confirmed. Repeat the same text "
        "to resume it; do not type different text until state shows the prompt again."
    ),
    "input_outcome_unverified": (
        "The prompt ended, but the game's accepted value could not be verified "
        "as this text. Read state before typing again."
    ),
    "input_outcome_mismatch": (
        "The bridge reported a different input request than the one typed into. "
        "Read state before typing again."
    ),
    "input_confirmation_pending": (
        "Input is not yet natively confirmed. Repeat the same text to resume it; "
        "do not type different text."
    ),
}

_HOOK_RECEIPT_KEYS = (
    "command", "nonce", "success", "error", "reason", "transaction_state", "execution_applied",
    "click_executed", "handled", "auto_confirm_skipped", "pending", "execution_pending",
    "acceptance_unknown", "outcome_unconfirmed",
)


def _with_input_guidance(result: dict[str, Any]) -> dict[str, Any]:
    """Text-mode agents see the error and warning lines: give every unsettled
    input a next step, with the request_id that the guidance refers to."""
    if (not isinstance(result, dict) or result.get("success") is True or result.get("error")):
        return result
    request_id = result.get("request_id")
    suffix = " (request_id {})".format(request_id) if request_id else ""
    guidance = _INPUT_OUTCOME_GUIDANCE.get(str(result.get("reason") or ""))
    # The renderer prints `message` only for an accepted pending input; any
    # other unsettled result needs the guidance on its warning line.
    message_shown = bool(result.get("message")) and bool(
        result.get("input_pending") and result.get("accepted")
    )
    if guidance and not message_shown and not result.get("warning"):
        result["warning"] = guidance + suffix
    elif (
        result.get("reason") == "input_resolved_by_user"
        and result.get("message")
        and not result.get("warning")
    ):
        # Otherwise the agent reads only "resolved": say a person typed the value.
        result["warning"] = result["message"]
    message = result.get("message")
    if (
        suffix
        and isinstance(message, str)
        and str(request_id) not in message
        and not result.get("warning")
        and (result.get("input_pending") or result.get("reason") in _INPUT_OUTCOME_GUIDANCE)
    ):
        result["message"] = message + suffix
    return result


def _is_own_hook_row(result: dict[str, Any], row: dict[str, Any]) -> bool:
    """Is *row* a receipt of this input's own confirmation hook?

    The exact hook nonce decides when it is known: an earlier readiness probe
    of the same input shares the prefix but is not the hook whose outcome is
    open. The prefix only identifies a hook whose receipt never named its nonce.
    """
    nonce = row.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return False
    hook_nonce = result.get("auto_confirm_nonce")
    if isinstance(hook_nonce, str) and hook_nonce:
        return nonce == hook_nonce
    input_nonce = result.get("input_nonce")
    return bool(
        isinstance(input_nonce, str)
        and input_nonce
        and row.get("command") == "after_input_text"
        and nonce.startswith("input-hook-{}-".format(input_nonce))
    )


def _late_input_confirmation(result: dict[str, Any]) -> dict[str, Any] | None:
    """The late confirmed completion of this input's own confirmation hook.

    Only a row proving the same action (its hook nonce) with an executed
    confirm click, no skip and no residual uncertainty may replace the
    unconfirmed headline: a hook that found no confirm screen succeeded
    without proving submission. Anything else keeps the warning.
    """
    if not result.get("auto_confirm_unconfirmed"):
        return None
    for row in result.get("command_results") or ():
        if (
            not isinstance(row, dict)
            or row.get("success") is not True
            or row.get("click_executed") is not True
            or row.get("outcome_unconfirmed")
            or row.get("auto_confirm_skipped")
        ):
            continue
        if _is_own_hook_row(result, row):
            return row
    return None


def _public_hook_receipt(row: object) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    return {key: row[key] for key in _HOOK_RECEIPT_KEYS if key in row}


def _late_hook_receipt(result: dict[str, Any], rows: object) -> dict[str, Any] | None:
    """The last settled later receipt of this same hook (its nonce), if any."""
    settled = None
    for row in rows or ():  # type: ignore[union-attr]
        if not isinstance(row, dict) or row.get("outcome_unconfirmed"):
            continue
        if not _is_own_hook_row(result, row):
            continue
        open_ = any(
            row.get(key) is True
            for key in ("pending", "execution_pending", "acceptance_unknown")
        )
        if row.get("success") is True or (row.get("success") is False and not open_):
            settled = row
    return settled


def _clear_input_confirm_alarm_after_progress(result: dict[str, Any], wait_result: object) -> None:
    """Separate the input's outcome from its confirmation hook's once the story moved on."""
    if not (result.get("auto_confirm_unconfirmed") or result.get("auto_confirm_error")):
        return
    if not isinstance(wait_result, dict) or wait_result.get("error"):
        return
    # A text-format wait renders "pending" as text; the structured decision
    # stays in "_data" (the rule never fired for MCP agents).
    data = wait_result.get("_data")
    data = data if isinstance(data, dict) else wait_result
    pending = data.get("pending")
    progressed = (
        isinstance(pending, dict)
        and pending.get("type") == "choice"
        and any(
            isinstance(row, dict)
            and not row.get("caption")
            and not row.get("disabled")
            and row.get("enabled", True) is not False
            for row in pending.get("choices") or ()
        )
    )
    # A dialogue decision drawn as screen buttons (Roadwarden TOPICS) is the
    # same evidence as a menu (the rule missed it).
    buttons = data.get("buttons")
    progressed = progressed or any(
        _is_story_decision_button(btn)
        for btn in (buttons if isinstance(buttons, list) else ())
    )
    # A new input request (Roadwarden's spider fight: "fire", an auto-taken reply,
    # then "What do you try to do?" again) means the game read the earlier
    # answer. Story rows cannot prove that: the wait may drain the typed
    # prompt's own lead-up late. The request identity can.
    typed_request = result.get("request_id")
    progressed = progressed or (
        isinstance(pending, dict)
        and pending.get("type") == "input"
        and bool(typed_request)
        and bool(pending.get("id"))
        and pending.get("id") != typed_request
    )
    if not progressed:
        return
    receipt = _public_hook_receipt(result.get("_after_input_text"))
    if receipt is not None:
        result["auto_confirm_receipt"] = receipt
    late = (
        _late_hook_receipt(result, wait_result.get("command_results"))
        if result.get("auto_confirm_unconfirmed")
        else None
    )
    if late is not None:
        result["auto_confirm_late_receipt"] = _public_hook_receipt(late)
    if late is None or late.get("success") is not True:
        # Still open, or the same hook reported a failure later.
        result["auto_confirm_after_progress"] = True
        return
    result["auto_confirm_superseded"] = "unconfirmed"
    for key in ("auto_confirm_unconfirmed", "auto_confirm_message"):
        result.pop(key, None)
    result["_auto_confirm_skipped"] = result["auto_confirm_skipped"] = ("input_progressed")


def _transcript_event_cursor(event: dict[str, Any]) -> str:
    """Stable opaque cursor for one retained transcript event."""
    if event.get("_post_render_items"):
        # The bridge records the rendered menu on the stored row later; hash
        # the row as it was first served so earlier cursors stay valid.
        original = {
            key: value
            for key, value in event.items()
            if key
            not in (
                "_post_render_items", "_pre_render_full_items", "_pre_render_had_items", "full_items",
            )
        }
        if event.get("_pre_render_had_items"):
            original["full_items"] = event.get("_pre_render_full_items")
        event = original
    payload = json.dumps(event, sort_keys=True, ensure_ascii=False, default=str, separators= (",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _rendered_transcript_entries(events: list[dict[str, Any]], *, colour: bool=False, quiet: bool=False, verbose: bool=False) -> list[tuple[int, str, str]]:
    """Render retained transcript events with passive-overlay delta tracking."""
    entries = []
    contributor_snapshots = {}
    contributor_keys = {}
    retained_contributors = set()
    aggregate_key = ()
    aggregate_snapshot = []
    overlay_schema_mode = ""
    overlay_baseline = []
    for index, event in enumerate(events):
        rendered_event = event
        if event.get("type") == "choice_request":
            request_choices = [
                str(choice.get("label", choice.get("text", "")))
                if isinstance(choice, dict)
                else str(choice)
                for choice in (event.get("choices") or [])
            ]
            # Augmentation runs before Ren'Py renders the choice screen. A
            # following game_state with the same enabled choices is the
            # authoritative visibility pass for disabled/caption rows.
            for later in events[index + 1 :]:
                later_type = later.get("type")
                if later_type in {
                    "choice_request", "input_request", "choice_resolved", "choice_withdrawn",
                    "input_resolved", "request_resolved", "game_started", "game_resumed",
                }:
                    break
                if later_type != "game_state":
                    continue
                state_choices = [str(choice) for choice in later.get("choices") or []]
                if state_choices != request_choices:
                    continue
                if isinstance(later.get("full_items"), list):
                    rendered_event = dict(event)
                    rendered_event["full_items"] = later["full_items"]
                break
        if event.get("type") in {"game_started", "game_resumed"}:
            contributor_snapshots.clear()
            contributor_keys.clear()
            retained_contributors.clear()
            aggregate_key = ()
            aggregate_snapshot = []
            overlay_schema_mode = ""
            overlay_baseline = []
        if event.get("type") == "screen_content" and event.get("passive_overlay_snapshot"):
            generations = event.get("overlay_generations") or {}
            if not isinstance(generations, dict):
                generations = {}
            raw_by_screen = event.get("overlay_texts_by_screen")
            contributors = event.get("overlay_screens") or []
            rows = _passive_overlay_rows(event)
            if (not rows and not contributors and not isinstance(raw_by_screen, dict)):
                aggregate_key = ()
                aggregate_snapshot = []
                for tag in list(contributor_snapshots):
                    if tag not in retained_contributors:
                        contributor_snapshots.pop(tag, None)
                        contributor_keys.pop(tag, None)
                if contributor_snapshots:
                    overlay_schema_mode = "contributors"
                    overlay_baseline = [
                        row
                        for panel in contributor_snapshots.values()
                        for row in panel
                    ]
                else:
                    overlay_schema_mode = ""
                    overlay_baseline = []
                fresh = []
            elif isinstance(raw_by_screen, dict):
                groups = _passive_overlay_rows_by_screen(event)
                active_tags = {tag for tag, _rows in groups}
                if overlay_schema_mode == "aggregate":
                    fresh = _passive_overlay_delta(overlay_baseline, rows)
                    contributor_snapshots = {tag: list(panel) for tag, panel in groups}
                    contributor_keys = {
                        tag: ("{}@{}".format(tag, generations[tag]) if tag in generations else tag)
                        for tag, _panel in groups
                    }
                    aggregate_key = ()
                    aggregate_snapshot = []
                else:
                    fresh = []
                    for tag, panel in groups:
                        key = ("{}@{}".format(tag, generations[tag]) if tag in generations else tag)
                        prior_key = contributor_keys.get(tag)
                        previous = (contributor_snapshots.get(tag, []) if prior_key == key else [])
                        if (
                            not panel
                            and prior_key == key
                            and tag
                            in (event.get("overlay_retained_screens") or [])
                        ):
                            continue
                        if (panel and len(panel) < len(previous) and previous[: len(panel)] == panel):
                            continue
                        fresh.extend(_passive_overlay_delta(previous, panel))
                        contributor_snapshots[tag] = list(panel)
                        contributor_keys[tag] = key
                overlay_schema_mode = "contributors"
                overlay_baseline = list(rows)
                retained_contributors.difference_update(active_tags)
                retained_contributors.update(
                    str(tag)
                    for tag in (event.get("overlay_retained_screens") or [])
                    if str(tag) in active_tags
                )
            else:
                agg_key = tuple(
                    "{}@{}".format(tag, generations[tag])
                    if tag in generations
                    else str(tag)
                    for tag in contributors
                )
                if overlay_schema_mode == "contributors":
                    fresh = _passive_overlay_delta(overlay_baseline, rows)
                    contributor_snapshots.clear()
                    contributor_keys.clear()
                    retained_contributors.clear()
                else:
                    previous = (aggregate_snapshot if aggregate_key == agg_key else [])
                    if (rows and len(rows) < len(previous) and previous[: len(rows)] == rows):
                        fresh = []
                    else:
                        fresh = _passive_overlay_delta(previous, rows)
                aggregate_key = agg_key
                aggregate_snapshot = list(rows)
                overlay_baseline = list(rows)
                overlay_schema_mode = "aggregate"
            durable_delta = event.get("passive_overlay_delta")
            if isinstance(durable_delta, list):
                # The bridge owns cross-lifecycle occurrence provenance. Keep
                # the full snapshot above as the local baseline, but render
                # exactly its durable rows (including an empty resume delta)
                # instead of recomputing restored scrollback as fresh text.
                fresh = [str(row) for row in durable_delta]
            rendered_event = dict(event)
            rendered_event["texts"] = fresh
            # These are historical text snapshots, not decision points.
            # Re-rendering their copied interaction surface produced a growing
            # INFO/button block for every appended terminal line.
            rendered_event.pop("interactions", None)
            rendered_event.pop("buttons", None)
        formatted = format_event(rendered_event, colour=colour, quiet=quiet, verbose=verbose)
        if formatted:
            entries.append((index, _transcript_event_cursor(event), formatted))
    return entries


# ---------------------------------------------------------------------------
# 5. Rewind-landing status, hold, cursor & outcome assembly
# ---------------------------------------------------------------------------

# What a drained act's verdict puts on a wait's reply.
_ACTION_VERDICT_KEYS = frozenset(_TRANSACTION_PROMOTED_KEYS) | {
    "transaction", "error", "ok", "success", "reason", "recovery_required", "outcome_unconfirmed",
    "retry_safe", "transaction_pending", "warning", "http_status",
}

# Rows after a landing that end its screen: the title, the game closing, or
# another rollback or load (game_resumed).
_LANDING_ENDING_ROWS = (
    "left_to_title", "process_exiting", "process_gone", "reservation_ended", "game_resumed",
)
# What a hold puts on a playback status.
_LANDING_HOLD_KEYS = (
    "rewind_hold", "rewind_nonce", "rewind_returned", "called_screen",
)


def _split_earlier_action(result: dict[str, Any], waited: dict[str, Any]) -> dict[str, Any]:
    """Move an earlier act's verdict off the rewind's read, onto its own line.

    The read may first drain an act sent before the rewind (wait=False).
    Its refusal or failure is that act's outcome: the reply says it once,
    and the read's story and screen are delivered as for any other read.
    """
    transaction = waited.get("transaction")
    if not (isinstance(transaction, dict) and transaction.get("action_nonce")):
        return waited
    kind = action_outcome(dict(transaction, transaction=transaction))
    if kind not in ("refused", "failed", "unconfirmed"):
        return waited
    error = transaction.get("error") or waited.get("error")
    said = {
        "refused": "was refused", "failed": "failed", "unconfirmed": "has an unconfirmed outcome",
    }[kind]
    note = "Your earlier action (action_nonce {}) {}{}".format(
        transaction["action_nonce"],
        said,
        ": " + render_game_text(error)
        if isinstance(error, str) and error
        else ".",
    )
    if not note.endswith("."):
        note += "."
    result["earlier_action"] = dict(transaction)
    warning = result.get("warning")
    result["warning"] = note + (" " + warning if isinstance(warning, str) and warning else "")
    return {key: value for key, value in waited.items() if key not in _ACTION_VERDICT_KEYS}


def _landing_screen_gone(waited: dict[str, Any], landing: dict[str, Any]) -> bool:
    """The read shows the landing's screen is gone: the stream closed, the
    game left to its title, or a later lifecycle row came after the landing."""
    data = waited.get("_data") if isinstance(waited.get("_data"), dict) else {}
    if any(
        waited.get(key) or data.get(key)
        for key in ("stream_closed", "_closure_pending", "reservation_ended", "_title_boundary")
    ):
        return True
    rows = landing.get("rows") or ()
    notice = rows[0].get("_seq") if rows and isinstance(rows[0], dict) else None
    for row in waited.get("lifecycle") or data.get("lifecycle") or ():
        if not isinstance(row, dict) or row.get("type") not in _LANDING_ENDING_ROWS:
            continue
        seq = row.get("seq")
        if type(seq) is int and type(notice) is int:
            if seq > notice:
                return True
        elif row.get("type") != "game_resumed":
            return True
    return False


def _drop_landing_hold(rendered: dict[str, Any], landing: dict[str, Any]) -> None:
    """Keep what the rewind did as history; the hold is no longer the game's."""
    if not isinstance(rendered, dict):
        return
    kept = (landing.get("status") if isinstance(landing.get("status"), dict) else {})
    data = (rendered.get("_data") if isinstance(rendered.get("_data"), dict) else {})
    current = data.get("playback_status")
    if not isinstance(current, dict):
        current = (
            rendered.get("playback_status")
            if isinstance(rendered.get("playback_status"), dict)
            else {}
        )
    status = {key: value for key, value in current.items() if key not in _LANDING_HOLD_KEYS}
    if status.get("pause_reason") in ("held_for_advance", "fixed_rollback"):
        status.pop("pause_reason")
    observed = _attach_playback_status({}, dict(data, playback_status=status, unread_story=False))
    guidance = observed.get("pacing_guidance")
    if kept.get("rewind_returned") is True:
        returned = "This rewind came back to where it started."
        guidance = " ".join(part for part in (returned, guidance) if part)
    rendered.pop("unread_story", None)
    if status:
        rendered["playback_status"] = status
    else:
        rendered.pop("playback_status", None)
    if guidance:
        rendered["pacing_guidance"] = guidance
    else:
        rendered.pop("pacing_guidance", None)
    if data:
        rendered["_data"] = dict(data, playback_status=status)


def _attach_landing_cursor(result: dict[str, Any], landing: dict[str, Any]) -> None:
    from .format import _TEXT_INTERFACE
    rows = [row for row in landing.get("rows") or () if isinstance(row, dict)]
    # Only MCP transcript pages around a cursor; the CLI history command does not.
    if rows and _TEXT_INTERFACE[0] == "mcp":
        result["rewind_history"] = "Story before this point: {}.".format(
            tool_ref("transcript", before=_transcript_event_cursor(rows[0]))
        )


def _state_landing_outcome(result: dict[str, Any], landing: dict[str, Any]) -> None:
    """Put what the kept landing says the rewind did on the reply."""
    kept = (landing.get("status") if isinstance(landing.get("status"), dict) else {})
    if kept.get("rewind_returned") is True:
        result["_rewind_returned"] = True
    result["playback_status"] = dict(kept)
    guidance = _attach_playback_status({}, dict(playback_status=dict(kept))).get("pacing_guidance")
    kind = landing.get("pending_type")
    if kind in ("choice", "choice_request"):
        on_request = "The rewind landed on a menu. Call {} for its controls.".format(tool_ref("state"))
    elif kind in ("input", "input_request"):
        on_request = "The rewind landed on an input prompt. Call {} to see it.".format(tool_ref("state"))
    else:
        on_request = None
    if on_request is not None:
        returned = guidance if kept.get("rewind_returned") is True else None
        result["pacing_guidance"] = ((returned + " " + on_request) if returned else on_request)
    else:
        screen = "Call {} for the current screen.".format(tool_ref("state"))
        result["pacing_guidance"] = ((guidance + " " + screen) if guidance else screen)
    _attach_landing_cursor(result, landing)


def _apply_landing_status(result: dict[str, Any], landing: dict[str, Any], nonce: str, outcome_guidance: str | None) -> None:
    """What the rewind did is the kept landing's; the screen's own pacing stays."""
    kept = (landing.get("status") if isinstance(landing.get("status"), dict) else {})
    if kept.get("rewind_returned") is True:
        result["_rewind_returned"] = True
    for rendered in (result, result.get("wait")):
        if not isinstance(rendered, dict):
            continue
        data = dict(rendered.get("_data") or {})
        current = (data.get("playback_status") if isinstance(data.get("playback_status"), dict) else {})
        if not current:
            # An empty or degraded read: the screen's status is unknown.
            rendered["playback_status"] = dict(kept)
            rendered["pacing_guidance"] = outcome_guidance
            if isinstance(rendered.get("_data"), dict):
                rendered["_data"] = dict(rendered["_data"], playback_status=dict(kept))
            continue
        if current.get("rewind_nonce") == nonce:
            status = dict(kept)
        else:
            status = {key: value for key, value in current.items() if key != "rewind_returned"}
        data["playback_status"] = status
        observed = _attach_playback_status({}, data)
        if data.get("unread_story") and current.get("rewind_nonce") == nonce:
            # More story under this same hold: the hold is still said.
            held = _attach_playback_status({}, dict(data, unread_story=False)).get("pacing_guidance")
            if held:
                observed["pacing_guidance"] = (held + " " + observed["pacing_guidance"])
        if (kept.get("rewind_returned") is True and current.get("rewind_nonce") != nonce):
            returned = _attach_playback_status(
                {}, dict(playback_status=dict(kept))
            ).get("pacing_guidance")
            if returned:
                observed["pacing_guidance"] = " ".join(
                    part
                    for part in (returned, observed.get("pacing_guidance"))
                    if part
                )
        for key in ("playback_status", "pacing_guidance"):
            if key in observed:
                rendered[key] = observed[key]
            else:
                rendered.pop(key, None)
        if isinstance(rendered.get("_data"), dict):
            rendered["_data"] = dict(rendered["_data"], playback_status=status)


def build_rewind_landing_render(landing: Mapping[str, Any], *, fmt: str) -> dict[str, Any]:
    """Build the rendered ``wait`` payload from a bridge-retained rewind landing."""
    rows = [dict(row) for row in (landing.get("rows") or ()) if isinstance(row, dict)]
    data = build_wait_data(rows, None, False)
    status = (landing.get("status") if isinstance(landing.get("status"), dict) else {})
    data["playback_status"] = dict(status)
    rendered = format_wait_text(data, fmt=fmt)
    rendered["_data"] = data
    if landing.get("pending_type") in ("choice", "choice_request"):
        # The menu is not part of the kept page: say where it landed.
        menu = "This rewind landed on a restored menu, held for inspection."
        returned = (rendered.get("pacing_guidance") if status.get("rewind_returned") is True else None)
        rendered["pacing_guidance"] = ((returned + " " + menu) if returned else menu)
    return rendered


def finalize_rewind_landing_reply(result: dict[str, Any], landing: dict[str, Any]) -> dict[str, Any]:
    """Attach cursor, stale-screen warning, and truncation guidance to a nonce-recovered rewind."""
    rows = [dict(row) for row in (landing.get("rows") or ()) if isinstance(row, dict)]
    _attach_landing_cursor(result, landing)
    result.setdefault(
        "warning",
        "This is where this rewind landed when it ran; the game may have "
        "moved on since. Call {} for the current screen.".format(tool_ref("state")),
    )
    if landing.get("truncated") and rows:
        from .format import _TEXT_INTERFACE
        # The bridge keeps a bounded start of each landing; the original
        # reply read the whole page from the stream. Never silently fewer.
        omitted = (
            "This landing was longer than the record kept for it: the lines after the last "
            "one shown here, up to the screen it landed on, are omitted."
        )
        if _TEXT_INTERFACE[0] == "mcp":
            omitted += " Read them with {}.".format(
                tool_ref("transcript", after=_transcript_event_cursor(rows[-1]))
            )
        result["warning"] = omitted + " " + result["warning"]
    return result


def story_landed_note() -> str:
    """What an applied replay or advance says: it moved the story, wait reads it."""
    return "Call {} to read the story from where it landed.".format(tool_ref("wait"))


def rewind_landing_unread_note() -> str:
    """What to do when a rewind's reply could not read its landing.

    The landing is held, so wait() would resume the game's pacing.
    """
    return "Call {} to see where it landed.".format(tool_ref("state"))


def _rewind_outcome_message(result: dict[str, Any], params: dict[str, Any] | None, to: Any, count: int) -> str | None:
    """The headline naming how far an applied rewind went, or None.

    Every applied rewind names its outcome: with several rewinds sent
    together, the landing story is delivered by whichever reply reads it.
    A rewind that came back to where it started went nowhere, and its
    landing says so instead. A reply read back by command_nonce reports an
    earlier call, whose distance these arguments do not tell.
    """
    if result.get("_rewind_returned") is True:
        return None
    for rendered in (result.get("wait"), result):
        status = (_playback_status(rendered) if isinstance(rendered, dict) else None)
        if isinstance(status, dict) and status.get("rewind_returned") is True:
            return None
    if (params or {}).get("command_nonce"):
        return "Rewound."
    if to != "choice":
        return "Rewound one step."
    return (
        "Rewound to the last choice you made."
        if count == 1
        else "Rewound {} choices back.".format(count)
    )
