"""Zero-callback BridgeClient state-transition, continuation, snapshot & recovery kernel.

Every helper here is a deterministic in-memory operation over explicit clocks
and ``BridgeClient`` state with zero callbacks, zero sockets, zero locks, and
zero sleeps. ``BridgeClient`` performs HTTP reads/writes and clock reads, and
delegates classification and in-memory state transitions here.
"""

from __future__ import annotations
from typing import Any, Iterable, List, Mapping, Sequence, Set

import hashlib
import json
import math
import urllib.parse

from .action_outcome import (
    ACTION_SUBMISSION, DELIVERY_NOT_SENT, DELIVERY_UNKNOWN, action_request_fingerprint,
    action_verdict, applied_superseded_load, bridge_outage_refusal, load_superseded_result, refusal,
)
from .action_surface import (
    auto_reading_line, playback_in_progress, playback_shortcut, project_bridge_actionable_items,
    selectable_row, surface_overlay_state,
)
from .credentials import CredentialError, credential_bridge_url
from .decision import (
    BINDING_FIELDS, DecisionRef, decision_change, decision_interactions, decision_still_valid,
    interaction_fingerprint,
)
from .delivery_ownership import (_VISIBLE_STORY_EVENT_TYPES, _event_seq)
from .format_primitives import shown_control_descriptions
from .game_ids import game_selector_key
from .lifecycle import classify_lifecycle, item_is_disabled
from .input_contract import input_prompt_changed_refusal, input_prompt_identity
from .presented_table import clear_table
from .save_names import load_retry_args
from .shim_schema import (
    ACTIONABLE_ITEM_FIELDS, ACTIONABLE_REQUEST_TARGET_FIELDS, SHIM_READ_COMMANDS, transport_health,
)
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# 1. Protocol constants, continuations, snapshots & stream ordering
# ---------------------------------------------------------------------------


_RECEIPT_SHOWN = "#unconfirmed-shown"
_SINGLE_CONTINUE_PENDING_GRACE = 2.4
_SINGLE_CONTINUE_DEADLINE_MARGIN = 0.25
# Quiet a plain wait() needs on a line the game holds for a click before it
# returns (lifecycle.line_held_for_click). Nothing more comes until a click;
# the second covers a stale frame read just after a click, before the next
# line's rows arrive. Agent cost: about 1 s per wait on a held line, instead
# of the 60 s inactivity window.
HELD_LINE_QUIET_SECONDS = 1.0
# A /state read that needs status, counters and pending only: the bridge
# serves no transcript rows, which can be megabytes.
STATUS_ONLY = {"transcript": "none"}
_LIVE_SLOT_STATUSES = {"running", "idle", "waiting_for_input"}
_DYNAMIC_SLOT_PREFIX = "latest:"
RESERVATION_PENDING_MESSAGE = (
    "Reservation still pending: the game has not registered yet. Wait briefly for startup; "
    "if this persists, ask the launcher to check or restart the game."
)
ENGINE_FLOOR_MESSAGE = (
    "Its installed engine predates Ren'Py 6.99. The shim requires Ren'Py 6.99 or later "
    "with Python 2.7 or later. A longer wait cannot fix this."
)

# Drop a stuck nonce from automatic selection after this much time without
# new story from the applied action. Explicit receipt lookups still work.
_AUTO_ACTION_NONCE_MAX_AGE_SECONDS = 600.0
# After a timeline change the old receipt may still be read, but a missing
# receipt must never authorize submitting that nonce against a new decision.
UNCONFIRMED_ACTION_RETIREMENTS = frozenset({
    "outcome_unconfirmed", "age_cap", "unknown_streak", "timeline_reset",
})
PERSISTED_ACTION_RETIREMENTS = UNCONFIRMED_ACTION_RETIREMENTS
# ... and this many CONSECUTIVE unknown-nonce answers on the auto path drop it
# too: a bridge that does not know the transaction will never resolve it.
_AUTO_ACTION_NONCE_UNKNOWN_STREAK = 3
# New displayable events extend a scoped drain's min_wait window by this much,
# mirroring the ordinary wait loop's observation-window behaviour.
_SCOPED_DRAIN_EXTEND_SECONDS = 0.5
# Facts after which the game produces nothing more for this reservation.
_STREAM_CLOSING_EVENTS = frozenset({"process_exiting", "process_gone", "reservation_ended"})
# The same menu can re-register with numeric row ids from the menu
# pipeline or '_focus_list:<label>' ids from the focus scrape. Comparing
# those ids would reject an unchanged menu. The equivalence check requires
# action_strs on every enabled row to verify the underlying Return values.
_PROVENANCE_VOLATILE_ITEM_FIELDS = frozenset({"id"})

RENDERED_ACTION_SEMANTIC_TYPES = frozenset({
    "inventory_update",
    "stats_update",
    "error",
    "anomaly",
    "command_error",
    "delivery_gap",
    # The script's own output. screen_text is deliberately absent:
    # that IS the panel the rendered state already shows.
    "narration",
    "dialogue",
    "auto_skipped",
    "notification",
    # What a person or the game's own timer did, told once.
    "user_choice",
    "timed_choice_elapsed",
    "external_timeout",
    "choices_filtered",
    # Endings and lifecycle facts are history, never panel content.
    "ending",
    "left_to_title",
    "gameplay_confirmed",
    "game_resumed",
    "process_exiting",
    "process_gone",
    "reservation_ended",
})


def _decode_bridge_json(raw: str) -> Any:
    """Parse a bridge reply; shim guidance keeps the reader's wording."""
    if '"error_cli"' not in raw:
        return json.loads(raw)
    from .format import keep_reader_wording
    return json.loads(raw, object_hook=keep_reader_wording)


def input_continuation_metadata(continuation: Any) -> Any:
    """Retain only retry identity; never persist text or a password verifier."""
    if not isinstance(continuation, dict) or not isinstance(continuation.get("body"), dict):
        return continuation
    body = continuation["body"]
    return dict(
        {key: continuation[key] for key in ("submitted", "submission_unknown") if key in continuation},
        body={
            key: body[key]
            for key in ("type", "request_id", "instance_id", "reset_generation", "attempt_id",
                        "input_prompt_fingerprint")
            if key in body
        },
    )


def command_replay_pins(command: Any) -> dict[str, Any]:
    """An unknown nonce is replayable only within its original retention window."""
    if (
        isinstance(command, dict)
        and isinstance(command.get("instance_id"), str)
        and command["instance_id"]
        and type(command.get("reset_generation")) is int
        and command["reset_generation"] >= 0
        and type(command.get("command_replay_epoch")) is int
        and command["command_replay_epoch"] >= 0
    ):
        return {key: command[key] for key in ("instance_id", "reset_generation", "command_replay_epoch")}
    return {}


def command_continuation_metadata(records: Any) -> dict[str, dict[str, Any]]:
    """Validate the bounded replay cache; text input uses its private continuation."""
    if not isinstance(records, dict) or len(records) > 64:
        raise ValueError("Invalid command continuation ledger")
    for nonce, command in records.items():
        if (
            not isinstance(nonce, str)
            or not nonce.strip()
            or not isinstance(command, dict)
            or command.get("nonce") != nonce
            or not command_replay_pins(command)
            or not isinstance(command.get("name"), str)
            or command["name"] in {"act", "input", "input_text"}
            or ("args" in command and not isinstance(command["args"], dict))
        ):
            raise ValueError("Invalid command continuation")
    return json.loads(json.dumps(records))


def _receipt_final_unconfirmed(event: dict[str, Any]) -> bool:
    return event.get("command_retired") is True and event.get("pending") is False


def _transcript_starts_after(state: dict[str, Any], start_seq: Any) -> bool:
    """True when a full /state read no longer holds every row after *start_seq*."""
    if state.get("transcript_truncated"):
        return True
    try:
        floor = int(state.get("transcript_floor", 1) or 1)
    except (TypeError, ValueError):
        return True
    return floor > (start_seq if type(start_seq) is int else 0) + 1


def _final_load_failure(event: Any) -> bool:
    """A load receipt that ends the load: it failed, and is not an engine handoff."""
    return (
        isinstance(event, dict)
        and event.get("type", "command_result") == "command_result"
        and event.get("command") == "load"
        and event.get("success") is False
        and not event.get("execution_pending")
    )


def command_receipt_watches(records: Any) -> dict[str, str]:
    """Only identities, never arguments or input text, survive for late receipts."""
    if (
        not isinstance(records, dict)
        or len(records) > 128
        or any(
            not isinstance(nonce, str)
            or not nonce
            or len(nonce) > 256
            or not isinstance(name, str)
            or not name
            or len(name) > 128
            or name in {"act", "input", "input_text"}
            for nonce, name in records.items()
        )
    ):
        raise ValueError("Invalid command receipt watches")
    return dict(records)


class UnreadableState(dict):
    """A state read that got no game state: empty like ``{}``, but says why."""

    def __init__(self, error: Any=None) -> None:
        super().__init__()
        self.error = error if isinstance(error, dict) else None

    @property
    def outage(self) -> bool:
        return self.error is not None and self.error.get("http_status") == 0


def _save_preflight_refusal(result: dict[str, Any], nonce: str | None=None) -> dict[str, Any]:
    """A refused attempt proves nothing about an earlier use of its nonce."""
    result = dict(result, submission_attempted=False)
    if nonce is None:
        return dict(result, accepted=False, acceptance_unknown=False, mutation_may_have_applied=False)
    # This attempt sent nothing, but that says nothing about the earlier
    # submission this nonce names: its delivery and execution are unknown.
    for key in ("accepted", "delivery", "execution_applied"):
        result.pop(key, None)
    compatibility = result.get("reason") == "save_protocol_unverified"
    cause = (
        "bridge/game overwrite protection could not be verified"
        if compatibility
        else "its submission budget was unavailable"
    )
    recovery = "Restore bridge/game compatibility. " if compatibility else ""
    result.update(
        ok=False,
        success=False,
        confirmed=False,
        command_nonce=nonce,
        acceptance_unknown=True,
        mutation_may_have_applied=True,
        retry_safe=False,
        transaction_state="acceptance_unknown",
        error=(
            "This attempt did not submit a save because {}. "
            "The earlier outcome for this nonce is unknown. {}"
            "List saves or check the outcome using the same command_nonce. "
            "Do not use a fresh nonce.".format(cause, recovery)
        ),
    )
    return result


def _unconfirmed_check(cmd_name: str, transport: Any=None) -> str:
    """Where an unconfirmed command's effect shows: state does not list saves."""
    if cmd_name != "save":
        return "inspect state"
    if transport_health(transport)["blocks_commands"]:
        journal = transport.get("journal") if isinstance(transport.get("journal"), dict) else {}
        cause = journal.get("error")
        return (
            "once delivery recovers (the bridge cannot write its event journal: {}), "
            "list saves".format(cause)
            if isinstance(cause, str) and cause
            else "once delivery recovers, list saves"
        )
    return "list saves"


def _load_in_progress(nonce: Any, slot: Any, error: str) -> dict[str, Any]:
    """A new load refused while another one is still being observed."""
    named = ' of slot "{}"'.format(slot) if isinstance(slot, str) and slot else ""
    return refusal(
        "load_in_progress", error.format(named),
        **({"resume_with": {"command_nonce": nonce}} if nonce else {}),
    )


def _bridge_rejection(response: dict[str, Any], error: str, nonce: str) -> dict[str, Any]:
    """A command the bridge did not admit, as its ack states the evidence."""
    if response.get("delivery") == DELIVERY_NOT_SENT:
        return refusal(
            response.get("reason") or "command_rejected", error, command_nonce=nonce,
            **{key: response[key] for key in ("accepted", "retry_safe") if key in response},
        )
    return dict(response, ok=False, success=False, command_nonce=nonce, error=error)


def _command_observation_unavailable(result: dict[str, Any], nonce: str) -> dict[str, Any]:
    """A failed read cannot disprove an earlier command's execution."""
    result = dict(result)
    # Not-sent evidence describes this attempt, not the earlier submission.
    for key in ("accepted", "not_applied", "delivery", "execution_applied"):
        result.pop(key, None)
    missing_identity = result.get("reason") in (
        "command_retry_identity_unavailable", "save_retry_identity_unavailable",
    )
    prefix = (
        "No retained command matches this nonce. "
        if missing_identity
        else "The earlier command outcome could not be read. "
    )
    result.update(
        ok=False, success=False, confirmed=False, command_nonce=nonce, submission_attempted=False,
        outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False, pending=False,
        error=prefix + "Inspect state; do not assume it failed or submit a fresh retry.",
    )
    return result


def _ended_command_result(command: str, nonce: str | None=None) -> dict[str, Any]:
    """A closed reservation cannot acquire an absent execution receipt."""
    return dict(
        type="command_result",
        command=command,
        **({"nonce": nonce, "command_nonce": nonce} if nonce else {}),
        ok=False,
        success=False,
        confirmed=False,
        command_retired=True,
        pending=False,
        execution_pending=False,
        outcome_unconfirmed=True,
        mutation_may_have_applied=True,
        retry_safe=False,
        reason="command_interrupted",
        error=(
            "The reservation ended before this command was confirmed. "
            "Inspect state; its payload will not be resent."
        ),
    )


def _project_actionable_items(items: object) -> list[Any]:
    """Project shim rows to fields that can change target resolution."""
    return project_bridge_actionable_items(
        items, item_fields=ACTIONABLE_ITEM_FIELDS - _PROVENANCE_VOLATILE_ITEM_FIELDS - BINDING_FIELDS,
    )


def actionable_state_snapshot(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Canonical actionable state, excluding request identity and cosmetics."""
    if not isinstance(state, dict):
        return None
    request = state.get("pending_request") or {}
    game_state = state.get("game_state") or {}
    screen = state.get("screen") or {}
    covered, _ = surface_overlay_state(game_state, screen, request)
    covered = covered or classify_lifecycle(state).get("suspended_game_menu_pending")
    if covered and request.get("type") in ("choice_request", "choices"):
        # A suspended parent is not part of the visible control capability.
        # Scoped act output may omit it while /state retains its ownership.
        # Keep every live interaction/action field in the comparison below.
        request = {}
    if not request and not game_state:
        return None
    return {
        "request_type": request.get("type"),
        "request": {
            key: _project_actionable_items(request.get(key))
            for key in ACTIONABLE_REQUEST_TARGET_FIELDS
        },
        "screen": {
            key: _project_actionable_items(game_state.get(key))
            for key in ("interactions", "screen_buttons", "choices")
        },
    }


def actionable_snapshots_equivalent(previous: dict[str, Any] | None, current: dict[str, Any] | None) -> bool:
    """Return whether equal snapshots carry concrete resolution identity."""
    if previous is None or previous != current:
        return False
    interactions = previous.get("screen", {}).get("interactions") or []
    actionable = [
        item
        for item in interactions
        if isinstance(item, dict)
        and item.get("type") != "info"
        and not item.get("disabled")
        and not item.get("is_disabled")
        and not item.get("caption")
        and not item.get("is_caption")
    ]
    # Default interaction ids are often derived from screen/label or numeric
    # position, so they cannot prove equal Return() values. Every enabled row
    # must carry the shim's serialized action target (including Return values);
    # an unrelated button must not bless a choice whose own target is unknown.
    return bool(actionable) and all(item.get("action_strs") for item in actionable)


def _sole_option_auto_advancing(state: dict[str, Any] | None) -> bool:
    """True when the shim is waiting out its reading delay before taking a sole option."""
    if not isinstance(state, dict) or state.get("pending_request"):
        return False
    game = state.get("game_state")
    return (
        isinstance(game, dict)
        and game.get("_auto_advancing") is True
        and not game.get("_auto_advancing_request_id")
    )


def _is_single_continue_pending(pending: dict[str, Any] | None) -> bool:
    if not pending:
        return False
    choices = pending.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        return False
    choice = choices[0]
    label = choice.get("label") if isinstance(choice, dict) else choice
    normalized = str(label or "").strip().lower()
    return normalized in {"(continue)", "continue"}


def _bridge_url_is_local(bridge_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(bridge_url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _is_dynamic_slot_selector(selector: Any) -> bool:
    if selector is None or isinstance(selector, int):
        return False
    return str(selector).strip().lower().startswith(_DYNAMIC_SLOT_PREFIX)


def _restored_load_args(record: dict[str, Any]) -> dict[str, Any]:
    # The receipt's slot is a physical filename, not proof of the selector.
    if record.get("load_latest") is True and record.get("other") is True:
        return {"other": True}
    if "requested_slot" not in record:
        return {}
    return dict(
        slot=record["requested_slot"],
        **{key: record[key] for key in ("name_derived", "other") if key in record},
    )


def _load_retry_payload_matches(requested: dict[str, Any], retained: Any) -> bool:
    """Prove the requested selector against retained load identity."""
    # Only the engine's save inventory can prove a page-one alias. Both "5"
    # and "1-5" may exist, so recovery must not guess they name the same save.
    # A caller without that exact slot can always observe by nonce alone.
    identity = load_retry_args(requested)
    return bool(identity and identity == load_retry_args(retained))


def _load_retry_mismatch(nonce: str) -> dict[str, Any]:
    """A load retry whose arguments do not name the retained load's slot."""
    return refusal(
        "load_retry_payload_mismatch",
        "The requested load arguments do not match retained evidence. Resume with command_nonce only.",
        command_nonce=nonce, retry_safe=False, resume_with={"command_nonce": nonce},
    )


def _load_redelivery(continuation: dict[str, Any]) -> dict[str, Any] | None:
    """The pinned command that an unresolved load observation may send."""
    original = continuation.get("submission")
    if isinstance(original, dict) and (
        continuation.get("submission_unknown") or continuation.get("start_seq") is None
    ):
        return original
    return None


def _game_ids_match(left: Any, right: Any) -> bool:
    key = game_selector_key(left)
    return bool(key) and key == game_selector_key(right)


def _normalized_game_id_collision(slots: list[dict[str, Any]], game_id: Any) -> set[str]:
    """Distinct raw slot game_ids that all normalize to ``game_id``'s form."""
    target = game_selector_key(game_id)
    raw_ids = {
        str(slot.get("game_id") or "")
        for slot in slots
        if game_selector_key(slot.get("game_id")) == target
    }
    return raw_ids if len(raw_ids) > 1 else set()


def _nvl_continue_button(screen: dict[str, Any] | None) -> dict[str, Any] | None:
    buttons = [
        button
        for button in (screen or {}).get("buttons") or []
        if (
            str(button.get("screen") or "") == "nvl"
            or "Jump" in {str(action) for action in (button.get("actions") or [])}
        )
    ]
    if len(buttons) != 1:
        return None
    button = buttons[0]
    if str(button.get("screen") or "") != "nvl":
        return None
    label = str(button.get("label") or "").strip().lower()
    if label not in {"(continue)", "continue", "(end the game)", "end the game"}:
        return None
    action_names = {str(action) for action in (button.get("actions") or [])}
    if not action_names & {"ChoiceReturn", "Jump", "SetField"}:
        return None
    return button


def _screen_read_caught_up(snapshot: dict[str, Any], cursor: int) -> bool:
    return snapshot.get("transcript") == [] and (snapshot.get("transcript_floor") or 0) <= cursor


SHOWN_CONTROLS_KEPT = 64


def shown_control_key(button: dict[str, Any]) -> tuple[str, ...]:
    """What a reader was shown: the same button, drawn again beside the next line."""
    actions = button.get("action_strs") or button.get("actions") or ()
    texts = shown_control_descriptions(button)
    return tuple(str(part or "") for part in (
        button.get("screen"), button.get("id"), button.get("label"), button.get("annotation"),
        texts.get("group_description"), texts.get("description"), texts.get("tooltip"),
        "selected" if button.get("is_selected") is True else "", *actions))


def still_shown_controls(shown: list[tuple], frame: Any, events: Iterable[Any]) -> list[tuple]:
    """Drop the listed buttons that have left the screen since.

    One that comes back is news again, and so is every button after a load,
    a rewind or a new game. Between lines a redraw can publish no rows at
    all; that alone proves nothing.
    """
    if any(isinstance(event, dict) and event.get("type") in ("game_started", "game_resumed") for event in events):
        return []
    rows = frame.get("interactions") if isinstance(frame, dict) else None
    if not isinstance(rows, list) or not (rows or auto_reading_line(frame.get("playback_status"))):
        return shown
    live = {(str(row.get("screen") or ""), str(row.get("id") or "")) for row in rows if isinstance(row, dict)}
    return [key for key in shown if key[:2] in live]


def _only_playback_shortcuts(screen: dict[str, Any], frame: dict[str, Any], shown: Iterable[tuple]=()) -> bool:
    """Are all the buttons beside an automatic line no reason to stop reading?

    Focus republishes a menu shortcut beside every line. So does a game that
    draws its own picture buttons there, and nothing tells what those do. A
    reader who was *shown* them and reads on has answered: stopping again
    at each long line would only list them once more.
    """
    status = frame.get("playback_status") or {}
    # Between automatic lines the click flag drops during the redraw.
    redraw = (
        isinstance(status, dict)
        and status.get("line_awaits_click") is False
        and status.get("native_afm_enabled")
        and playback_in_progress(status)
    )
    # The frame is newer than the cached screen: a mark it no longer carries
    # is stale, and the button may now be the game's own.
    current = frame.get("screen_buttons")
    marked = ({row.get("id") for row in current if isinstance(row, dict) and row.get("playback_control") is True}
              if isinstance(current, list) else None)

    def shortcut(button):
        if button.get("playback_control") is True and marked is not None and button.get("id") not in marked:
            button = {key: value for key, value in button.items() if key != "playback_control"}
        return playback_shortcut(button) or shown_control_key(button) in shown

    return (
        (auto_reading_line(status) or redraw)
        and not any(
            data.get(key)
            for data in (screen, frame)
            for key in (
                "overlay_active", "modal_screens", "awaited_screens", "timed_choice", "main_menu",
                "title_showing",
            )
        )
        and all(item_is_disabled(b) or shortcut(b) for b in screen.get("buttons") or ())
    )


def _read_through_screen_decision(snapshot: dict[str, Any], latest_line: int, cursor: int) -> bool:
    """A fresh topic frame either follows its line or declares the opposite order."""
    from .act_settle import text_follows_marker
    from .format import interaction_is_control, prompt_screens

    frame = snapshot.get("game_state") or {}
    screen = snapshot.get("screen") or {}
    # Only a marked frame explicitly expects text without another redraw.
    # The caller checked the hold and the interaction changed since entry.
    if (
        not latest_line
        or not _event_seq(frame)
        or (_event_seq(frame) <= latest_line and not text_follows_marker(frame))
        or not _screen_read_caught_up(snapshot, cursor)
        or frame.get("choices_covered")
        or frame.get("overlay_active")
        or frame.get("modal_screens")
        or frame.get("timed_choice")
        or frame.get("timeline_serial") != screen.get("timeline_serial")
        or frame.get("_shim_instance") != screen.get("_shim_instance")
    ):
        return False

    # Match the selectable row, including its owner, in both publications.
    def button_keys(buttons):
        return {
            (b["screen"], b["id"], b["label"])
            for b in buttons or ()
            if isinstance(b, dict)
            and isinstance(b.get("id"), str)
            and b["id"]
            and isinstance(b.get("screen"), str)
            and isinstance(b.get("label"), str)
            and not b.get("promoted")
            and selectable_row(b)
        }

    shown = button_keys(screen.get("buttons"))
    if "screen_buttons" in frame:
        shown.intersection_update(button_keys(frame.get("screen_buttons")))
    # A Return(value) HUD control can stay up through auto-forwarded
    # dialogue. Only a screen awaiting that Return owns the interaction.
    prompts = prompt_screens(frame)
    return any(
        interaction_is_control(row)
        and row.get("source") == "button"
        and (row.get("type") == "topic" or (row.get("type") == "choice" and row.get("screen") in prompts))
        and all(isinstance(row.get(key), str) for key in ("screen", "id", "display_label"))
        and (row["screen"], row["id"], row["display_label"]) in shown
        for row in frame.get("interactions") or ()
    )


def _nvl_continue_signature(screen: dict[str, Any] | None) -> tuple[Any, ...] | None:
    button = _nvl_continue_button(screen)
    if not button:
        return None
    return (
        str(button.get("label") or "").strip(), str(button.get("screen") or "").strip(),
        tuple(str(action) for action in (button.get("actions") or [])),
    )


def transcript_gap(old_cursor: int | None, floor: int, floor_reason: Any, held_min_seq: int | None=None) -> tuple[int, int] | None:
    """Discarded unread positions, including fetched but undelivered rows."""
    if held_min_seq is not None and held_min_seq < floor:
        old_cursor = min(old_cursor, held_min_seq - 1) if old_cursor is not None else held_min_seq - 1
    if old_cursor is None and floor_reason == "reset":
        return None
    old_cursor = old_cursor or 0
    return (old_cursor + 1, floor - 1) if old_cursor < floor - 1 else None


def story_ordered(rows: Iterable[Any]) -> list[Any]:
    """Put each late-delivered row back at the story position it was queued at."""
    ordered = []
    for row in rows:
        index = len(ordered)
        late = isinstance(row, dict) and row.get("late_delivery")
        source_id, source_seq = (row.get("_source_id"), row.get("_source_seq")) if late else (None, None)
        if isinstance(source_id, str) and type(source_seq) is int:
            index = next(
                (
                    position
                    for position, earlier in enumerate(ordered)
                    if isinstance(earlier, dict)
                    and earlier.get("_source_id") == source_id
                    and type(earlier.get("_source_seq")) is int
                    and earlier["_source_seq"] > source_seq
                ),
                index,
            )
        ordered.insert(index, row)
    return ordered


def reset_read_position(gap_cursor: int | None, held_min_seq: int | None=None) -> int | None:
    """The last row a client showed before a same-stream reset, or None."""
    if gap_cursor is None:
        return None
    if held_min_seq is not None:
        gap_cursor = min(gap_cursor, held_min_seq - 1)
    return gap_cursor if gap_cursor > 0 else None


def _watched_outcome(event: dict[str, Any], watches: dict[str, str]) -> str | None:
    """Classify without consuming a watch. A load success needs its own ready frame."""
    if event.get("type") != "command_result":
        return None
    nonce = event.get("nonce")
    watch = watches.get(nonce) if isinstance(nonce, str) else None
    if (not isinstance(watch, str) or watch.partition(_RECEIPT_SHOWN)[0] != event.get("command")
            or (event.get("command") == "load" and event.get("success") is True)):
        return None
    if action_verdict(event).kind not in {"pending", "unconfirmed"}:
        return "final"
    if _receipt_final_unconfirmed(event) and not watch.endswith(_RECEIPT_SHOWN):
        return "provisional"
    return None


def _timeline_history_row(event: dict[str, Any], watches: dict[str, str] | None = None) -> bool:
    """Preserve history and outstanding command outcomes across same-stream loads."""
    if watches and _watched_outcome(event, watches):
        return True  # A foreign action may park it. Tag only at delivery.
    from .format import ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES
    return event.get("type") == ENDING_ROW_TYPE or event.get("type") in LIFECYCLE_ROW_TYPES


def client_notice(kind: str, text: str, seq: int, **fields: Any) -> dict[str, Any]:
    """A notice row the client makes itself (a transcript gap, skipped lines)."""
    return dict(
        fields, type="narration", _seq=seq, event_gap=True, text=text,
        _occurrence_id="client:{}:{}".format(kind, seq),
    )


def story_read_failure_text(failure: dict[str, Any] | None, decision_withheld: bool, *, after_story: bool=False) -> str:
    """Why a wait stopped at a failed story read, without the retry advice."""
    failure = failure or {}
    status, reason = failure.get("http_status"), failure.get("reason")
    detail = "HTTP {}".format(status) + (
        ", " + reason
        if isinstance(reason, str) and reason and reason != "state_read_failed"
        else ""
    )
    return "{} could not be read ({}){}".format(
        "The story above was read; then the next part"
        if after_story
        else "The next part of the story",
        detail,
        ", so the decision after it is not shown yet" if decision_withheld else "",
    )


@dataclass
class WaitResult:
    """Result of blocking until a decision point."""

    events: list = field(default_factory=list)
    pending: dict = None
    # The stream closed (process exiting/gone or reservation ended): a fact,
    # not an ending verdict. Endings are delivered as rows in ``events``.
    stream_closed: bool = False
    screen: dict = None
    # Set when the ``on_events`` callback returned a truthy value,
    # asking wait() to exit early (used to interrupt a long wait when
    # an operator message arrives, etc). The events / pending / screen
    # fields still reflect what was observed up to that point.
    interrupted: bool = False
    transaction: dict = None
    # An ordinary presentation-tail drain encountered rows owned by another
    # action. The caller must not attach the globally live successor menu,
    # which belongs after those retained rows.
    foreign_action_boundary: bool = False
    # Why wait() returned, set where it returns: decision, deadline,
    # interrupted or ended. None when no return recorded one.
    stop_reason: str = None
    # With stop_reason "story_read_failed": the failed read and whether a
    # decision was held back behind it.
    read_failure: dict = None
    # Debug detail for decision branches without a pending request.
    stop_detail: str = None

    def __post_init__(self) -> None:
        # Every return path projects closure facts already read the same way.
        if any(
            isinstance(event, dict) and event.get("type") in _STREAM_CLOSING_EVENTS
            for event in self.events or ()
        ):
            self.stream_closed = True
        if self.stop_reason is None:
            self.stop_reason = (
                "interrupted"
                if self.interrupted
                else "ended"
                if self.stream_closed
                else None
            )


@dataclass(frozen=True)
class _CommandSubmission:
    """Two-value compatible command ack with per-call transport provenance."""

    ok: bool
    message: str
    acceptance_unknown: bool = False
    response: dict = None

    def __iter__(self) -> None:
        yield self.ok
        yield self.message


# A reply that arrived after a lifecycle takeover: applied to nothing.
def _superseded_reply() -> tuple[int, dict[str, Any]]:
    return 0, {"error": "call_cancelled", "retryable": False, "reason": "observation_superseded"}


def normalize_bridge_url(value: str) -> str:
    """Normalize a bridge URL to the key format used by session credentials."""
    try:
        return credential_bridge_url(value.rstrip("/"))
    except CredentialError:
        pass
    parts = urllib.parse.urlsplit(value.rstrip("/"))
    host = (parts.hostname or "").lower()
    if host == "localhost":
        host = "127.0.0.1"
    if ":" in host:
        host = "[" + host + "]"
    netloc = host + ((":" + str(parts.port)) if parts.port else "")
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), netloc, parts.path.rstrip("/"), parts.query, "")
    )


def drag_fingerprint_hash(fingerprint: dict[str, Any]) -> str:
    """Hash already-public JSON evidence; never retain mutable role lists."""
    return hashlib.sha256(
        json.dumps(
            fingerprint, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
    ).hexdigest()


def reservation_busy_reply(code: Any, response: Any) -> bool:
    return (
        code == 503
        and isinstance(response, dict)
        and response.get("error") == "reservation_busy"
        and response.get("retryable") is True
    )


def state_read_error_payload(code: Any, response: Any) -> dict[str, Any] | None:
    if code == 200:
        return None
    failure = dict(response) if isinstance(response, dict) else {}
    failure.update(ok=False, success=False, http_status=code)
    failure["error"] = failure.get("error") or "Game state could not be read."
    failure.setdefault("reason", failure.get("error_reason") or "state_read_failed")
    return failure


# ---------------------------------------------------------------------------
# 2. Instance, timeline, reset-gap & seen-cursor decisions
# ---------------------------------------------------------------------------


def compute_reset_gap_bounds(same_stream: bool, cursor: int, held: Sequence[dict[str, Any]], prev_gap_cursor: int | None, prev_read_held_min: int | None, prev_gap_held_min: int | None) -> tuple[int | None, int | None, int | None]:
    """Keep unread positions through resets until a poll reports the gap."""
    if not same_stream:
        return None, None, None
    cursors = [prev_gap_cursor, cursor or None]
    gap_cursor = min((n for n in cursors if n is not None), default=None)

    def lowest(rows, previous):
        positions = [e.get("gap_from", e.get("_seq")) for e in rows]
        valid = [seq for seq in positions if type(seq) is int and seq > 0]
        if previous is not None:
            valid.append(previous)
        return min(valid, default=None)

    # Every parked row is unread: a carried one must be shown again.
    read_held_min = lowest(held, prev_read_held_min)
    # Only parked story (and ending/lifecycle history) is lost reading: the
    # title, presentation and bookkeeping rows a command wait parked are not.
    story_or_history = [
        e for e in held if e.get("type") in _VISIBLE_STORY_EVENT_TYPES or _timeline_history_row(e)
    ]
    gap_held_min = lowest(story_or_history, prev_gap_held_min)
    return gap_cursor, read_held_min, gap_held_min


def compute_unread_transcript_gap(cursor: int, reset_gap_cursor: int | None, reset_gap_held_min: int | None, abandoned_story_floor: int | None, data: dict[str, Any]) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Compute ``(lost, trimmed)`` unread ranges no longer retained by ``/state``."""
    floor = int(data.get("transcript_floor", 1) or 1)
    old_cursor = cursor or reset_gap_cursor
    gap = transcript_gap(old_cursor, floor, data.get("transcript_floor_reason"), reset_gap_held_min)
    trimmed = None
    if gap and abandoned_story_floor:
        # Rows before a same-stream load's restoration boundary
        # belong to the abandoned timeline (or an earlier,
        # superseded restoration): not lost story of this one.
        # Its unread endings and lifecycle rows still pass poll,
        # so say when trimming took some of them.
        candidate = (max(gap[0], (cursor or 0) + 1), min(gap[1], abandoned_story_floor - 1))
        trimmed = candidate if candidate[0] <= candidate[1] else None
        gap = (
            (max(gap[0], abandoned_story_floor), gap[1])
            if gap[1] >= abandoned_story_floor
            else None
        )
    return gap, trimmed


def build_transcript_gap_notices(floor: int, gap: tuple[int, int] | None, trimmed: tuple[int, int] | None) -> list[dict[str, Any]]:
    """Build ordered client notice rows for trimmed and lost transcript spans."""
    notices = []
    if trimmed:
        notices.append(
            client_notice(
                "trimmed",
                "[vnflight: earlier rows from before the load (events {} through {}) "
                "were trimmed before they were read.]".format(*trimmed),
                floor - 1,
                gap_from=trimmed[0],
                gap_to=trimmed[1],
            )
        )
    if gap:
        notices.append(
            client_notice(
                "gap",
                "[vnflight: transcript gap; events {} through {} are no longer available.]".format(*gap),
                floor - 1,
                gap_from=gap[0],
                gap_to=gap[1],
            )
        )
    return notices


def compute_seen_events_cursor(current_cursor: int, data: dict[str, Any], pending: dict[str, Any] | None, *, allow_rewind: bool, require_decision: bool, preserve_story_after_pending: bool) -> int | None:
    """Compute the fast-forwarded cursor for ``mark_current_events_seen``, or None."""
    if require_decision and not pending:
        return None

    def to_int(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    counter = to_int(data.get("event_counter", 0))
    pending_seq = to_int((pending or {}).get("_seq"))
    transcript = data.get("transcript") or []
    transcript_max = 0
    if isinstance(transcript, list):
        for event in transcript:
            if isinstance(event, dict):
                transcript_max = max(transcript_max, to_int(event.get("_seq", 0)))
    # When a decision is active, keep any story emitted after that
    # request. Roadwarden often pushes a fresh choice_request first and
    # the explanatory narration immediately after it. For no active
    # pending request, mark the full history seen.
    boundary = (
        pending_seq
        if preserve_story_after_pending and pending_seq > 0
        else max(counter, transcript_max)
    )
    return boundary if allow_rewind else max(current_cursor, boundary)


def decide_instance_rebind(client: Any, data: dict[str, Any]) -> Any:
    """Observe ``instance_id`` and ``reset_generation`` and apply any rebind transition."""
    identity = data.get("instance_id")
    if not identity:
        return False
    if client._pending_load is not None and client._pending_load.get("instance_id") != identity:
        client._pending_load = None
    current_instance_id = client.instance_id
    changed = current_instance_id is not None and current_instance_id != identity
    generation = data.get("reset_generation")
    if (
        client._instance_reset_generation is not None
        and generation is not None
        and client._instance_reset_generation != generation
    ):
        changed = True
    if changed:
        clear_table(client)
        # A read since a restart zeroes the cursor; the position it replaced
        # waits for the next poll and is still what this client has read.
        gap_cursor = getattr(client, "_reset_gap_cursor", None)
        old_cursor = client.cursor or reset_read_position(
            gap_cursor, getattr(client, "_reset_read_held_min", None)) or 0
        # Zero can be a position too: rows were held, none of them shown.
        position_known = old_cursor > 0 or bool(gap_cursor)
        prefetched_events = list(client._prefetched_events)
        delivered_action_events = set(client._delivered_action_events)
        actions = (
            list(client._active_action_nonces), dict(client._action_ids_by_nonce),
            dict(client._action_boundary_floor_by_nonce),
        )
        continuations = {
            name: dict(getattr(client, name))
            for name in (
                "_accepted_act_commands", "_action_nonce_started", "_action_nonce_age_deadlines",
                "_act_decision_deadlines", "_action_numbers_by_nonce", "_action_nonce_unknown_streak",
            )
        }
        pending_load = client._pending_load
        command_submissions = dict(client._uncertain_command_submissions)
        saved_watches = dict(client._command_receipt_watches)
        load_parked_unread = getattr(client, "_load_parked_unread", None)
        abandoned_story_floor = getattr(client, "_abandoned_story_floor", None)
        see_visuals = client.see_visuals
        see_visuals_obs = client._see_visuals_observed
        pos_lost = client._reading_position_lost

        # A recovered archive is the same reservation under a new instance
        # id; its sequence numbers continue, so the old cursor still says
        # which rows this client already read, and the reader's image
        # setting still holds (an archive never reports it again).
        same_stream = (
            identity == current_instance_id
            or data.get("transcript_floor_reason") == "archive_recovery"
        )
        gap_bounds = compute_reset_gap_bounds(
            same_stream, old_cursor, prefetched_events,
            getattr(client, "_reset_gap_cursor", None),
            getattr(client, "_reset_read_held_min", None),
            getattr(client, "_reset_gap_held_min", None),
        )
        restoration = data.get("timeline_boundary") or data.get("restoration") or {}
        boundary = restoration.get("boundary_seq")
        same_stream_load = (
            identity == current_instance_id
            and restoration.get("instance_id") == identity
            and restoration.get("reset_generation") == generation
            and type(boundary) is int
            and boundary > 0
        )
        # The agent's own load moves the bridge through two generations;
        # at the first one the restoration record still describes the
        # previous load. That is not a new stream: keep the read position,
        # the held rows and the skipped count for the read that sees this
        # load's boundary; the notice used to be lost there.
        intermediate_load = (
            not same_stream_load
            and identity == current_instance_id
            and pending_load is not None
        )
        unread_abandoned = (
            {
                int(e.get("_seq", 0) or 0)
                for e in prefetched_events
                if 0 < int(e.get("_seq", 0) or 0) < boundary
                and not _timeline_history_row(e, saved_watches)
                and not e.get("late_command_result")
                and not client._abandoned_row_was_delivered(e)
            }
            if same_stream_load
            else ()
        )

        client.reset_binding()
        if same_stream:
            (
                client._reset_gap_cursor, client._reset_read_held_min, client._reset_gap_held_min,
            ) = gap_bounds
            client.see_visuals = see_visuals
            client._see_visuals_observed = see_visuals_obs
            client._reading_position_lost = pos_lost
        elif type(data.get("see_visuals")) is bool:
            # The observation belongs to the new instance, unlike the
            # settings discarded by reset_binding.
            client.see_visuals = data["see_visuals"]
            client._see_visuals_observed = True

        client._pending_load = pending_load
        client._uncertain_command_submissions = command_submissions
        client._command_receipt_watches = saved_watches if identity == current_instance_id else {}

        if same_stream_load:
            # Unread story before the load belongs to the abandoned timeline,
            # but its ending and lifecycle facts are history: keep those,
            # observed late corrections, undelivered notices, and the ledger
            # that suppresses scoped-drain copies among them.
            restored_held = [
                e for e in prefetched_events
                if 0 < int(e.get("_seq", 0) or 0) < boundary
                and (_timeline_history_row(e, saved_watches) or e.get("late_command_result") or e.get("event_gap"))
            ]
            delivered_keys = [key for key in delivered_action_events if key[1] < boundary]
            # Story fetched but parked for the next wait is unread too;
            # accumulate across back-to-back loads before any read.
            if unread_abandoned:
                client._load_parked_unread = sorted(set(load_parked_unread or ()) | unread_abandoned)
            elif load_parked_unread is not None:
                client._load_parked_unread = list(load_parked_unread)
            # A native/operator load keeps the event sequence, but changes
            # its timeline. Re-read from the bridge's atomic restoration
            # boundary; poll() passes only history rows before it.
            client.cursor = min(old_cursor, boundary - 1) if position_known else boundary - 1
            client._abandoned_story_floor = boundary
            preserve_actions = True
        else:
            # A restart can carry story at its original positions even
            # beyond the ordinary cursor (already read by a scoped wait).
            if same_stream and data.get("transcript_floor_reason") == "reset":
                floor = int(data.get("transcript_floor") or 1)
                delivered_keys = [key for key in delivered_action_events if key[1] >= floor]
            else:
                delivered_keys = []
            if intermediate_load:
                client.cursor = old_cursor
                client._abandoned_story_floor = abandoned_story_floor
                client._load_parked_unread = (
                    list(load_parked_unread) if load_parked_unread is not None else None
                )
                restored_held = prefetched_events
                preserve_actions = True
            else:
                restored_held = []
                preserve_actions = False

        if restored_held:
            client._restore_held_events(restored_held)
        if delivered_keys:
            client._record_delivered_action_events(delivered_keys)
        if preserve_actions:
            client._active_action_nonces.extend(actions[0])
            client._action_ids_by_nonce.update(actions[1])
            client._action_boundary_floor_by_nonce.update(actions[2])
            for name, records in continuations.items():
                getattr(client, name).update(records)
        else:
            # reset_binding discarded the old payloads. Keep their nonces
            # lookup-only even if the new bridge has no record of them.
            for nonce in actions[0]:
                client._retire_auto_action_nonce(nonce, "timeline_reset")

    client.instance_id = identity
    client._instance_reset_generation = generation
    client._pending_load = reconcile_pending_load_on_state(
        client._pending_load, data, identity=identity, generation=generation,
    )
    return changed


def reconcile_pending_load_on_state(pending: dict[str, Any] | None, data: dict[str, Any], *, identity: str, generation: Any) -> dict[str, Any] | None:
    """Retire ``_pending_load`` when invalidated, superseded, or natively ready."""
    if not isinstance(pending, dict):
        return None
    restoration = data.get("restoration") or {}
    invalidations = data.get("restoration_invalidations", [])
    invalidated = any(
        isinstance(record, dict) and record.get("command_nonce") == pending.get("nonce")
        for record in invalidations
    )
    superseded = (
        isinstance(restoration, dict)
        and restoration.get("instance_id") == identity
        and restoration.get("reset_generation") == generation
        and bool(restoration.get("restore_id"))
        and restoration.get("command_nonce") != pending.get("nonce")
        and restoration.get("restore_id") != pending.get("prior_restore_id")
        and (
            bool(pending.get("observed_restoration"))
            or (
                type(pending.get("start_seq")) is int
                and type(restoration.get("boundary_seq")) is int
                and restoration["boundary_seq"] > pending["start_seq"]
            )
        )
    )
    if invalidated or superseded:
        return None
    if (
        isinstance(restoration, dict)
        and restoration.get("command_nonce") == pending.get("nonce")
        and restoration.get("restore_id")
        and restoration.get("ready")
        and restoration.get("applied")
        and type(restoration.get("boundary_seq")) is int
        and restoration["boundary_seq"] > 0
        and (not pending.get("restore_id") or pending["restore_id"] == restoration["restore_id"])
        and restoration.get("instance_id") == identity
        and restoration.get("reset_generation") == generation
    ):
        # Readiness observed by state/wait is just as terminal as readiness
        # observed by the load waiter. A later fresh load is a new command.
        return None
    return pending


# ---------------------------------------------------------------------------
# 3. Poll partitioning, anomaly keys & rendered-action prefetch filtering
# ---------------------------------------------------------------------------


def partition_ordinary_action_events(events: Sequence[dict[str, Any]], ordinary_action_id: int | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split polled events at the first row belonging to a foreign ``action_id``."""
    if ordinary_action_id is None:
        return list(events), []
    try:
        allowed_action_id = int(ordinary_action_id or 0)
    except (TypeError, ValueError):
        allowed_action_id = 0
    delivered = []
    retained = []
    crossed_foreign_boundary = False
    for event in events:
        try:
            event_action_id = int(event.get("action_id", 0) or 0)
        except (AttributeError, TypeError, ValueError):
            event_action_id = 0
        if crossed_foreign_boundary or (event_action_id and event_action_id != allowed_action_id):
            crossed_foreign_boundary = True
            retained.append(event)
        else:
            delivered.append(event)
    return delivered, retained


def compute_poll_backoff_delay(elapsed: float) -> float:
    """Progressive poll sleep interval for long-polling ``BridgeClient.poll``."""
    if elapsed < 2:
        return 0.1
    if elapsed < 10:
        return 0.25
    return 0.5


def compute_anomaly_key(anomaly: Any) -> tuple[Any, Any, str, str] | None:
    """Return the deduplication identity of an unresolved sticky anomaly, or None."""
    # The bridge saw story progress after the latch: not current,
    # and a client connecting later must not replay it either.
    if not isinstance(anomaly, dict) or "_resolved_at" in anomaly:
        return None
    details = anomaly.get("details")
    details_map = details if isinstance(details, dict) else {}
    return (
        anomaly.get("_latched_at"), anomaly.get("_seq"),
        str(anomaly.get("kind") or details_map.get("type") or ""),
        str(anomaly.get("summary") or details_map.get("message") or ""),
    )


def closed_screen_text(event: Any, live_screens: Any) -> bool:
    """Text a screen that is no longer shown told: sent once, and in no newer state."""
    if live_screens is None or not isinstance(event, dict) or event.get("type") != "screen_text":
        return False
    screens = event.get("screens")
    return bool(screens) and not set(map(str, screens)) <= set(map(str, live_screens))


def partition_rendered_action_prefetch(prefetched_events: Sequence[dict[str, Any]], rendered_action_id: int, live_screens: Any=None) -> tuple[list[dict[str, Any]], list[tuple[int, int]]]:
    """Separate semantic/other-action prefetch rows from discarded panel scrapes."""
    remaining_prefetch = []
    delivered_keys = []
    for event in prefetched_events:
        try:
            event_action_id = int(event.get("action_id", 0) or 0)
        except (AttributeError, TypeError, ValueError):
            event_action_id = 0
        if (event_action_id != rendered_action_id or event.get("type") in RENDERED_ACTION_SEMANTIC_TYPES
                or closed_screen_text(event, live_screens)):
            remaining_prefetch.append(event)
            continue
        try:
            seq = int(event.get("_seq", 0) or 0)
        except (AttributeError, TypeError, ValueError):
            seq = 0
        if seq > 0:
            delivered_keys.append((event_action_id, seq))
    return remaining_prefetch, delivered_keys


def filter_rendered_action_receipt_events(events: Sequence[Any] | None, live_screens: Any=None) -> list[dict[str, Any]]:
    """Keep the rows the rendered state does not repeat, and late command corrections."""
    # A held late command correction ("Save was NOT written") was claimed
    # with the unowned prefetch; the act result shows it like any other read.
    return [
        event
        for event in (events or ())
        if isinstance(event, dict)
        and (event.get("type") in RENDERED_ACTION_SEMANTIC_TYPES or event.get("late_command_result")
             or closed_screen_text(event, live_screens))
    ]


# ---------------------------------------------------------------------------
# 4. Scoped action transaction observation decisions
# ---------------------------------------------------------------------------


def build_unresolved_action_view(nonce: str, latest: dict[str, Any] | None=None, lookup_error: dict[str, Any] | None=None, retired_reason: str | None=None) -> dict[str, Any]:
    """Build the unconfirmed/retained occurrence view when a transaction wait exits."""
    view = dict(
        latest
        or lookup_error
        or {
            "action_nonce": nonce, "transaction_state": "acceptance_unknown", "pending": True,
            "delivery": DELIVERY_UNKNOWN,
        }
    )
    if latest and lookup_error:
        # A later failed read cannot revoke an already-observed receipt.
        view["receipt_read_error"] = dict(lookup_error)
    if (
        retired_reason in UNCONFIRMED_ACTION_RETIREMENTS
        and view.get("transaction_state") not in {"settled", "failed", "rejected"}
    ):
        for optimistic_key in ("ok", "success"):
            if view.get(optimistic_key) is True:
                view.pop(optimistic_key, None)
        view.update(
            action_nonce=nonce,
            transaction_state="acceptance_unknown",
            pending=False,
            reason="outcome_unconfirmed",
            auto_selection_retired=True,
            error=(
                "The action outcome is unconfirmed; automatic recovery stopped. "
                "Read the current state before deciding what to do next."
            ),
        )
    return view


def hold_back_unprefetched_receipt(latest: dict[str, Any]) -> dict[str, Any]:
    """Hold a settled receipt back to ``applied`` while its ordinary prefix is unavailable."""
    # Keep the receipt unacknowledged and retryable. The hold-back never raises
    # a state: only a settled receipt is held back to applied (ran, not final);
    # every other state keeps its state and reason and only its story waits.
    if latest.get("transaction_state") == "settled":
        return dict(
            latest, transaction_state="applied", pending=True, story_prefix_unavailable=True,
            reason="story_prefix_unavailable",
        )
    return dict(latest, pending=True, story_prefix_unavailable=True)


def compute_receipt_source_window(latest: dict[str, Any], raw_events: Sequence[Any]) -> tuple[Any, Any, Any]:
    """Compute ``(source_id, source_after, source_through)`` for cross-lane prefetch claiming."""
    source_id = latest.get("_source_id")
    source_after = latest.get("_source_seq")
    source_through = source_after
    for source_event in raw_events:
        if not isinstance(source_event, dict) or source_event.get("_source_id") != source_id:
            continue
        event_source_seq = source_event.get("_source_seq")
        if type(event_source_seq) is int and (
            type(source_through) is not int or event_source_seq > source_through
        ):
            source_through = event_source_seq
    return source_id, source_after, source_through


def should_renew_applied_action_age(*, is_active: bool, stale_transaction: bool, transaction_state: Any, revealed_action_id: int, delivered_events: Sequence[dict[str, Any]]) -> bool:
    """True only when newly delivered, attributed non-late dialogue/narration arrived."""
    # Several capped reads can span ten minutes. Renew only on newly delivered,
    # attributed dialogue, never on a poll, a repeated receipt, a HUD tick or
    # an uncertain submission.
    return (
        is_active
        and not stale_transaction
        and transaction_state == "applied"
        and revealed_action_id > 0
        and any(
            e.get("type") in ("dialogue", "narration")
            and bool(e.get("text"))
            and not e.get("late_delivery")
            and e.get("action_id") == revealed_action_id
            and _event_seq(e) > 0
            for e in delivered_events
        )
    )


def validate_uncertain_act_resubmission(command: dict[str, Any], current_state: dict[str, Any], *, now_mono: float, decision_deadline: float) -> bool:
    """Verify whether an uncertain 404 act payload is still safe to resubmit once."""
    # A lookup miss is not proof of rejection. Re-send only the
    # original payload, while its original decision is still live.
    retry_args = command.get("args") or {}
    interactions = decision_interactions(current_state)
    if retry_args.get("operation") == "drag":
        target_matches = [row for row in interactions if row.get("id") == retry_args.get("target_id")]
        if len(target_matches) != 1 or (
            interaction_fingerprint(target_matches[0]) != retry_args.get("expected_target_interaction")
        ):
            return False
    if now_mono >= decision_deadline:
        return False
    binding = retry_args.get("decision")
    if not binding:
        return False
    return decision_still_valid(
        DecisionRef.from_binding(
            binding, target=retry_args.get("expected_interaction"),
            numbered=retry_args.get("decision_kind") == "numbered",
        ),
        current_state.get("decision"),
        interactions=interactions,
    )


def classify_transaction_poll_error(client: Any, code: int, data: Any, *, action_nonce: str, latest: dict[str, Any] | None, lookup_error: Any=None, unknown_is_pending: bool=True, unknown_streak_limit: int=_AUTO_ACTION_NONCE_UNKNOWN_STREAK) -> tuple[Any, Any, Any]:
    """Classify a non-200 ``GET /transaction`` response and update streak/retirement state."""
    if code in (401, 403, 410) or code >= 500:
        err_msg = (
            (data.get("error") if isinstance(data, dict) else None)
            or "Transaction unavailable (HTTP {})".format(code)
        )
        new_error = {
            "action_nonce": action_nonce, "transaction_state": "acceptance_unknown", "pending": True,
            "error": err_msg, "http_status": code,
        }
        if code == 410:
            new_error.update(
                recovery_required=True,
                retry_safe=False,
                reason="result_unavailable",
                error=(
                    "The retained action result is unavailable; its outcome is unconfirmed. "
                    "Do not repeat the action."
                ),
            )
        return ("finish" if code in (401, 403, 410) else "continue"), latest, new_error

    if code == 0:
        # A failed lookup says nothing about whether the action ran.
        # Keep its nonce so the next wait can recover the same result.
        timed_out = isinstance(data, dict) and data.get("reason") == "request_timeout"
        directive = "break" if not client._bridge_up else "continue"
        if timed_out and latest:
            # Exhausting this observation budget cannot revoke a receipt
            # already read for the same nonce. Keep the read diagnostic
            # separate from the native action's outcome.
            return directive, dict(latest, receipt_read_error=dict(data)), None
        return directive, latest, {
            "action_nonce": action_nonce,
            "transaction_state": "acceptance_unknown",
            "pending": True,
            "error": (
                "The receipt read timed out; the action outcome is unconfirmed."
                if timed_out
                else "The bridge is unreachable; the action outcome is unconfirmed."
            ),
            "reason": "transaction_read_timeout" if timed_out else "bridge_unreachable",
        }

    if code == 409 and isinstance(data, dict) and data.get("reason") == "nonce_family_mismatch":
        return "finish", dict(
            data, action_nonce=action_nonce, transaction_state="rejected", pending=False,
            _tool_error=True,
        ), lookup_error

    if code == 404:
        if client._auto_action_nonce_retired.get(action_nonce) in UNCONFIRMED_ACTION_RETIREMENTS:
            return "finish", None, lookup_error
        # An acceptance-timeout client may arrive before the original POST
        # finishes. Keep polling when unknown_is_pending; a retry with the
        # same nonce is the explicit way to resolve prolonged uncertainty.
        if not unknown_is_pending:
            return "finish", {
                "action_nonce": action_nonce,
                "transaction_state": "acceptance_unknown",
                "pending": False,
                "reason": "result_unavailable",
                "retry_safe": False,
                "error": (
                    "No retained result exists for this nonce. Its outcome is "
                    "unconfirmed; read state before deciding what to do next."
                ),
            }, lookup_error
        # Auto-selected nonce: a 404 STREAK means the bridge does not know this
        # transaction (fresh bridge, pruned run). Count it so auto-selection
        # stops letting it hijack every plain wait(); a single 404 is just a race.
        streak = client._action_nonce_unknown_streak.get(action_nonce, 0) + 1
        client._action_nonce_unknown_streak[action_nonce] = streak
        if streak >= unknown_streak_limit:
            client._retire_auto_action_nonce(action_nonce, "unknown_streak")
            return "finish", None, lookup_error
        return "continue", latest, lookup_error

    return "continue", latest, lookup_error


# ---------------------------------------------------------------------------
# 5. Act transaction argument/cache validation, preflight & post-submission
# ---------------------------------------------------------------------------


def validate_act_arguments(operation: str, target: Any, drag_target: Any, value: Any, action_nonce: Any) -> dict[str, Any] | None:
    """Validate public ``act_transaction`` arguments prior to nonce allocation."""
    if operation not in {"act", "adjust", "drag"}:
        return refusal("unsupported_operation")
    if operation == "drag" and (
        type(target) not in (int, str)
        or type(drag_target) not in (int, str)
        or not str(target).strip()
        or not str(drag_target).strip()
    ):
        return refusal("invalid_drag_target")
    if operation == "adjust":
        try:
            valid_value = type(value) in (int, float) and math.isfinite(value)
        except (OverflowError, ValueError, TypeError):
            valid_value = False
        if not valid_value:
            return refusal("invalid_adjustment_value")
    if action_nonce is not None and (not isinstance(action_nonce, str) or not action_nonce.strip()):
        return refusal("invalid_arguments", "action_nonce must be a non-empty string when supplied.")
    return None


def validate_cached_act_command(cached_command: dict[str, Any], *, nonce: str, operation: str, target: Any, value: Any=None, drag_target: Any=None, drag_selectors: tuple[str, str] | None=None, drag_mode: str='auto', expected_interaction: dict[str, Any] | None=None, expected_target_interaction: dict[str, Any] | None=None) -> dict[str, Any] | None:
    """Verify that a retry with an existing ``action_nonce`` matches its frozen payload."""
    cached_args = cached_command.get("args") or {}
    if operation == "drag":
        for field_name, supplied in (
            ("expected_interaction", expected_interaction),
            ("expected_target_interaction", expected_target_interaction),
        ):
            if supplied is None:
                continue
            frozen_hash = cached_args.get(field_name + "_sha256")
            if frozen_hash is None and field_name in cached_args:
                frozen_hash = drag_fingerprint_hash(cached_args[field_name])
            if drag_fingerprint_hash(supplied) != frozen_hash:
                return refusal(
                    "nonce_payload_mismatch",
                    "This nonce belongs to different frozen endpoint evidence.", action_nonce=nonce,
                    transaction_state="rejected",
                )
        selectors = drag_selectors or (str(target), str(drag_target))
        cached_source = cached_args.get("index") if isinstance(target, int) else cached_args.get("id")
        cached_drop = (
            cached_args.get("target_index")
            if isinstance(drag_target, int)
            else cached_args.get("target_id")
        )
        if (
            (cached_args.get("source_selector"), cached_args.get("target_selector")) != tuple(selectors)
            or cached_args.get("target_mode", "auto") != drag_mode
            or cached_source != target
            or cached_drop != drag_target
        ):
            return refusal(
                "nonce_payload_mismatch", "This nonce belongs to a different drag pair.",
                action_nonce=nonce, transaction_state="rejected",
            )

    cached_target = cached_args.get("index") if isinstance(target, int) else cached_args.get("id")
    if (
        cached_args.get("operation", "act") != operation
        or (operation == "adjust" and (cached_args.get("value") != value or cached_target != target))
        or (
            operation == "act"
            and (
                cached_args.get("index") != target
                if isinstance(target, int)
                else str(target) != (cached_args.get("id") or cached_args.get("label"))
            )
        )
    ):
        return refusal(
            "nonce_payload_mismatch",
            "This action nonce belongs to a different target, operation or value.", action_nonce=nonce,
            transaction_state="rejected",
        )
    return None


def build_compact_drag_claim(frozen_args: dict[str, Any]) -> dict[str, Any]:
    """Build compact drag replay evidence committed to ``DragHistory`` before submission."""
    compact = {
        key: frozen_args[key]
        for key in (
            "operation", "id", "target_id", "index", "target_index", "source_selector",
            "target_selector", "target_mode",
        )
        if key in frozen_args
    }
    for endpoint_field in ("expected_interaction", "expected_target_interaction"):
        compact[endpoint_field + "_sha256"] = drag_fingerprint_hash(frozen_args[endpoint_field])
    return {"args": compact}


def decide_act_preflight(client: Any, state: dict[str, Any], *, nonce: str, target: int | str, operation: str='act', value: int | float | None=None, drag_target: int | str | None=None, drag_selectors: tuple[str, str] | None=None, drag_mode: str='auto', expected_snapshot: dict[str, Any] | None=None, expected_interaction: dict[str, Any] | None=None, expected_target_interaction: dict[str, Any] | None=None, expected_decision: dict[str, Any] | None=None, expected_epoch: tuple[Any, ...] | None=None, invocation: dict[str, Any] | None=None, now_wall: float=0.0, max_age_seconds: float=_AUTO_ACTION_NONCE_MAX_AGE_SECONDS) -> tuple[Any, Any]:
    """Validate preflight ``/state``, update client epoch state, and assemble the act command."""
    instance_changed = client._observe_instance(state)
    interactions = decision_interactions(state)
    if instance_changed or (
        expected_epoch is not None
        and expected_epoch != (state.get("instance_id"), state.get("reset_generation"))
    ):
        return refusal(
            "stale_game_instance",
            "Did not act: the game timeline changed. Read state and choose again.",
            action_nonce=nonce, transaction_state="rejected", pending=False,
        ), None
    decision_change_reason = (
        None
        if expected_decision is None
        else decision_change(
            DecisionRef.from_binding(
                expected_decision, target=expected_interaction,
                numbered=expected_snapshot is not None or isinstance(target, int),
            ),
            state.get("decision"),
            interactions=interactions,
        )
    )
    if decision_change_reason is not None:
        return refusal(
            "timeline_superseded",
            "Did not act: the decision changed. Read state and choose again.",
            action_nonce=nonce,
            transaction_state="rejected",
            pending=False,
            # Diagnostics only (core refusal log): which check failed.
            stale_details={"change": decision_change_reason},
        ), None
    if expected_snapshot is not None and actionable_state_snapshot(state) != expected_snapshot:
        return refusal(
            "stale_numbered_surface",
            "Did not act: numbered controls changed before submission. Read state and choose again.",
            action_nonce=nonce, transaction_state="rejected", pending=False,
        ), None

    client._observe_action_delivery_generation(state.get("reset_generation"))
    try:
        generation = int(state.get("reset_generation", 0) or 0)
    except (TypeError, ValueError):
        generation = 0

    args = {"index": target} if isinstance(target, int) else {"label": str(target)}
    if operation == "drag":
        target_matches = [
            it for it in interactions
            if (
                it.get("index") == drag_target
                if isinstance(drag_target, int)
                else it.get("id") == str(drag_target)
            )
        ]
        if len(target_matches) != 1 or not target_matches[0].get("id"):
            return refusal("drag_target_unavailable"), None
        drop = target_matches[0]
        if drop.get("disabled") or "drop_target" not in (drop.get("operations") or []):
            return refusal("unsupported_operation"), None
        drop_fingerprint = interaction_fingerprint(drop)
        if expected_target_interaction is not None and drop_fingerprint != expected_target_interaction:
            return refusal("stale_numbered_surface"), None
        args.update(target_id=str(drop["id"]), expected_target_interaction=drop_fingerprint)
        if isinstance(drag_target, int):
            args["target_index"] = drag_target

    matches = [
        it for it in interactions
        if (it.get("index") == target if isinstance(target, int) else it.get("id") == str(target))
    ]
    if expected_interaction is not None:
        if len(matches) != 1 or interaction_fingerprint(matches[0]) != expected_interaction:
            return refusal(
                "stale_numbered_surface",
                "Did not act: selected control changed before submission. Read state and choose again.",
                action_nonce=nonce, transaction_state="rejected", pending=False,
            ), None
        args["expected_interaction"] = expected_interaction
    elif len(matches) == 1 and not matches[0].get("_request_only"):
        args["expected_interaction"] = interaction_fingerprint(matches[0])

    if len(matches) == 1 and matches[0].get("id"):
        operations = matches[0].get("operations")
        if operations is None:
            operations = [] if matches[0].get("type") in {"bar", "drag"} else ["act"]
        required_operation = "drag_source" if operation == "drag" else operation
        if required_operation not in operations or (operation == "drag" and matches[0].get("disabled")):
            return refusal(
                "unsupported_operation", action_nonce=nonce, transaction_state="rejected",
            ), None
        # Preserve the original numeric selector for every uncertain
        # retry. The canonical id still owns dispatch;
        # never resolve the number again against a newer screen.
        args["label"] = matches[0].get("display_label", str(target))
        args["id"] = str(matches[0]["id"])

    if operation == "drag":
        if len(matches) != 1 or not args.get("id"):
            return refusal("drag_source_unavailable"), None
        if args["id"] == args["target_id"]:
            return refusal("drag_same_endpoint"), None
        selectors = drag_selectors or (str(target), str(drag_target))
        args.update(operation="drag", source_selector=selectors[0], target_selector=selectors[1])
        if drag_mode != "auto":
            args["target_mode"] = drag_mode

    if operation == "adjust":
        if len(matches) != 1 or not args.get("id"):
            return refusal(
                "adjust_target_unavailable", action_nonce=nonce, transaction_state="rejected",
            ), None
        args["value"] = value
        args["operation"] = "adjust"

    if isinstance(state.get("decision"), dict):
        args["decision"] = dict(expected_decision or state["decision"])
        args["decision_kind"] = (
            "numbered" if expected_snapshot is not None or isinstance(target, int) else "target"
        )

    submission = ACTION_SUBMISSION.get()
    request_fingerprint = (
        submission.request_fingerprint
        if submission and submission.request_fingerprint
        else action_request_fingerprint(target, operation, value=value, drop_target=drag_target)
    )
    command = {
        "name": "act", "args": args, "nonce": nonce, "reset_generation": generation,
        "decision_expires_at": now_wall + max_age_seconds, "request_fingerprint": request_fingerprint,
    }
    if state.get("instance_id"):
        command["instance_id"] = state["instance_id"]
    if isinstance(invocation, dict):
        command["_invocation"] = dict(invocation)
    return None, command


def decide_act_submission_outcome(client: Any, code: int, response: Any, *, command: dict[str, Any], nonce: str, operation: str, target: int | str, uncertain_before: bool, attempt_not_sent: bool, retried: bool, previously_refused: dict[str, Any] | None) -> Any:
    """Apply ``BridgeClient`` bookkeeping for the final ``POST /command`` response and return the reply."""
    reservation_busy = reservation_busy_reply(code, response)
    # Uncertainty belongs to the nonce, not to this transport attempt.
    acceptance_uncertain = uncertain_before or (
        (code == 0 or code >= 500) and not attempt_not_sent and not reservation_busy
    )
    definitive_replay = (
        code in {400, 409}
        and isinstance(response, dict)
        and response.get("action_nonce") == nonce
        and response.get("deduplicated") is True
        and response.get("transaction_state") in {"failed", "rejected"}
    )
    # Every bridge ack carries transaction_state (submit_command_with_ack).
    if response and (code == 200 or definitive_replay):
        accepted_reply = dict(response) if isinstance(response, dict) else response
        if retried and isinstance(accepted_reply, dict):
            accepted_reply["_retried_after_transport_timeout"] = True
        # Prefetched events predate this transaction and are already past
        # the ordinary cursor; keeping them cannot mix with the scoped drain.
        client._uncertain_act_commands.pop(nonce, None)
        client._accepted_act_commands[nonce] = json.loads(json.dumps(command))
        client._retained_drag_commands.pop(nonce, None)
        client._track_action_nonce(
            nonce, accepted_reply.get("action_id") if isinstance(accepted_reply, dict) else None,
        )
        return accepted_reply

    if (
        code == 0
        and isinstance(response, dict)
        and response.get("request_not_sent") is True
        and not acceptance_uncertain
    ):
        # This attempt never entered the transport, and no previous attempt
        # could have been admitted. Do not make a future wait resend it.
        # Only a definitive non-submission of the whole call cancels the
        # checkpoint; a lost first response can precede an unsent retry.
        expired = response.get("reason") == "request_timeout"
        msg = (
            (previously_refused.get("error") or "The first submission was refused.")
            + " The retry was not sent."
            if isinstance(previously_refused, dict) and previously_refused
            else "The request timed out before submission; no action was sent."
            if expired
            else "The call was cancelled before submission; no action was sent."
        )
        client._act_decision_deadlines.pop(nonce, None)
        if operation == "drag":
            client._retain_refused_drag(nonce, command)
        writer = getattr(client, "_continuation_writer", None)
        if writer is not None:
            writer()
        return refusal(
            "request_timeout" if expired else "call_cancelled_before_submission",
            msg,
            action_nonce=nonce,
            transaction_state="rejected",
            pending=False,
            accepted=False,
            submission_attempted=bool(previously_refused),
            not_applied=True,
            acceptance_unknown=False,
            mutation_may_have_applied=False,
        )

    if reservation_busy and not acceptance_uncertain:
        # Proven pre-admission refusal: retain exact drag pair for retry,
        # without claiming any input was delivered.
        client._act_decision_deadlines.pop(nonce, None)
        if operation == "drag":
            client._retain_refused_drag(nonce, command)
        return refusal(
            "reservation_busy",
            "Reservation busy; retry with the same action_nonce ({}).".format(nonce), pending=False,
            action_nonce=nonce, transaction_state="rejected", retry_safe=True,
            acceptance_unknown=False, mutation_may_have_applied=False,
        )

    if code in {400, 409} and response and not acceptance_uncertain:
        client._act_decision_deadlines.pop(nonce, None)
        if (
            operation == "drag"
            and isinstance(response, dict)
            and response.get("reason") == "action_in_flight"
        ):
            client._retain_refused_drag(nonce, command)
        return response

    if code and code < 500 and not acceptance_uncertain:
        # The bridge answered and did not admit it.
        client._act_decision_deadlines.pop(nonce, None)
        err = (
            (response.get("error") if isinstance(response, dict) else None)
            or "Act submission failed (HTTP {})".format(code)
        )
        return {
            "action_nonce": nonce, "transaction_state": "failed", "delivery": DELIVERY_NOT_SENT,
            "success": False, "error": err, "http_status": code,
        }

    client._uncertain_act_commands[nonce] = json.loads(json.dumps(command))
    client._retained_drag_commands.pop(nonce, None)
    client._track_action_nonce(nonce)
    return {
        "action_nonce": nonce, "reset_generation": command.get("reset_generation", 0),
        "submitted_target": target, "transaction_state": "acceptance_unknown",
        "delivery": DELIVERY_UNKNOWN, "pending": True, "mutation_may_have_applied": True,
        "retry_safe": False,
    }


# ---------------------------------------------------------------------------
# 6. Input text continuation, masked projection & poll classification
# ---------------------------------------------------------------------------


def select_input_request_id(*, request_id: str | None, continuation: Any, expected_request_id: str | None, last_request_id: str | None, wanted_text: str) -> tuple[str | None, bool]:
    """Select the target ``request_id`` and flag whether a successor prompt probe is needed."""
    previous = continuation["body"] if isinstance(continuation, dict) else {}
    selected_id = request_id or previous.get("request_id") or expected_request_id
    # A private preflight can see a successor before the caller does.
    # A presented prompt is eligible even with an identical answer.
    # Otherwise a checkpoint (which omits text) could still be a retry.
    if (
        request_id is None
        and expected_request_id
        and (
            last_request_id == expected_request_id
            or ("text" in previous and wanted_text != previous["text"])
        )
    ):
        selected_id = expected_request_id
    # An observed successor prompt can retire the previous attempt.
    # A stale choice id or a closed prompt cannot select old receipts.
    needs_successor_probe = bool(
        isinstance(continuation, dict)
        and request_id is None
        and expected_request_id is None
        and last_request_id
        and last_request_id != selected_id
    )
    return selected_id, needs_successor_probe


def build_input_unavailable_reply(request_id: Any, reason: str='input_confirmation_unavailable') -> dict[str, Any]:
    return dict(
        ok=False,
        success=False,
        confirmed=False,
        request_id=request_id,
        reason=reason,
        input_pending=False,
        retry_safe=False,
        outcome_unconfirmed=True,
        error=(
            "The bridge cannot provide this input's outcome. "
            "Its continuation is retired and cannot be resumed."
        ),
    )


def build_masked_input_observation(outcome: dict[str, Any], replayed: bool=False) -> dict[str, Any]:
    """Project a masked ``/input-result`` outcome without leaking secret text."""
    status = outcome.get("status")
    confirmed = status == "resolved" and outcome.get("success") is True
    uncertain = status == "cancelled" and outcome.get("outcome_unconfirmed") is True
    link = outcome.get("external_link_returned") is True
    summary = "The previous masked input is " + ("confirmed" if confirmed else str(status))
    if confirmed and outcome.get("ended_while_typing") is True:
        summary = "The game ended the previous masked input during typing. Acceptance is unknown"
    elif confirmed and outcome.get("text_altered") is True:
        summary += ". The game accepted a different value"
    if link:
        # A filter or changed callback can hit a link before Enter.
        summary = "An external link was blocked during the previous masked input"
    elif uncertain:
        summary = "Enter was pressed on the previous masked input"
    if uncertain:
        summary += ". Its result is unconfirmed, so do not resend it unless the game asks again"
    next_step = (
        "Observe this request again to check its outcome."
        if status == "pending"
        else "Read state before submitting another input."
    )
    message = "{}. Text supplied to this call was not submitted or compared. {}".format(
        summary, next_step
    )
    return dict(
        ok=False, success=False, confirmed=False, accepted=False, execution_applied=False,
        request_id=outcome["request_id"], masked=True, input_pending=status == "pending",
        retry_safe=False, previous_input_status=status, previous_input_confirmed=confirmed,
        previous_input_outcome_unconfirmed=uncertain, _input_outcome_replayed=replayed,
        reason="input_continuation_observed", message=message, warning=message,
        **(dict(external_link_returned=True, opened=False, urls=["[masked]"]) if link else {}),
    )


def live_input_prompt(raw_state: dict) -> dict | None:
    decision = dict(raw_state.get("decision") or {})
    for key in ("instance_id", "reset_generation"):
        if key in decision and decision[key] != raw_state.get(key):
            return None
        decision[key] = raw_state.get(key)
    return input_prompt_identity(raw_state.get("pending_request"), decision)


def decide_new_input_preflight(
    raw_state: dict[str, Any], *, is_outage: bool, request_id: str | None,
    expected_request_id: str | None, wanted_text: str, attempt_id: str, act_tool_name: str,
    wait_tool_name: str, expected_prompt: dict | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate preflight ``/state`` for a fresh ``input_text`` call."""
    if is_outage:
        return bridge_outage_refusal(confirmed=False, accepted=False, retry_safe=True), None
    pending = raw_state.get("pending_request") or {}
    submitted_id = request_id or (pending.get("id") if pending.get("type") == "input_request" else None)
    if not submitted_id or (
        pending.get("type") == "choice_request" and submitted_id == pending.get("id")
    ):
        msg = (
            "A choice menu is active, not a text prompt. Use {} to select a visible choice.".format(
                act_tool_name
            )
            if pending.get("type") == "choice_request"
            else "No text prompt is active. Read state before typing. To observe an earlier input, pass its original request_id."
        )
        return (
            refusal("input_not_requested", msg, confirmed=False, accepted=False, retry_safe=False),
            None,
        )
    if request_id is None and (
        (expected_request_id is not None and submitted_id != expected_request_id)
        or (expected_prompt is not None and live_input_prompt(raw_state) != expected_prompt)
    ):
        # The bridge binds the text to the request_id sent; this read
        # must not swap in a prompt the caller never presented.
        reason, detail = (
            ("input_prompt_changed", "the text prompt changed before the text was sent")
            if expected_request_id or expected_prompt is not None
            else ("input_identity_unavailable", "the text prompt could not be confirmed")
        )
        return (
            refusal(
                reason, "Did not type: {}. Call {} to read the prompt.".format(detail, wait_tool_name),
                confirmed=False, accepted=False, retry_safe=True, mutation_may_have_applied=False,
            ),
            None,
        )
    if not raw_state.get("instance_id") or raw_state.get("reset_generation") is None:
        return (
            refusal(
                "input_identity_unavailable", "Read the current input request before submitting text.",
                confirmed=False,
            ),
            None,
        )
    body = {
        "type": "input", "text": wanted_text, "request_id": submitted_id,
        "instance_id": raw_state["instance_id"], "reset_generation": raw_state["reset_generation"],
        "attempt_id": attempt_id,
    }
    if expected_prompt is None and (request_id or pending.get("_seq") is not None):
        # A direct initial submission may use its own preflight. If only
        # looking up an old id, the later result cannot authorize a POST.
        expected_prompt = live_input_prompt(raw_state) or {}
    if expected_prompt is not None:
        # A historical lookup can outlive that record. Even if it becomes
        # available again, an unbound lookup must never be admitted as new.
        body["input_prompt_fingerprint"] = (expected_prompt.get("fingerprint")
            if expected_prompt.get("id") == submitted_id and expected_prompt == live_input_prompt(raw_state)
            else None)
    return None, body


def decide_input_poll_outcome(client: Any, outcome: dict[str, Any], *, continuation: Any, body: dict[str, Any], wanted_text: str, payload_known: bool, created_here: bool=False) -> tuple[Any, Any]:
    """Classify one ``GET /input-result`` HTTP 200 payload and update client continuation state."""
    submitted_id = body["request_id"]
    continuation_submitted = bool(continuation.get("submitted"))
    delivered_input_results = getattr(client, "_delivered_input_results", [])
    last_status = outcome.get("status", "unknown")

    def retire_unsent():
        # A receipt refusal proves nothing about text this call never sent.
        # Keep a submitted or uncertain continuation; drop only the one
        # created here, so corrected text is not input_in_progress.
        if created_here and not continuation_submitted:
            client._pending_input = None

    if outcome.get("request_id") != submitted_id:
        retire_unsent()
        return "return", {
            "ok": False, "success": False, "confirmed": False, "request_id": submitted_id,
            "reason": "input_outcome_mismatch", "input_pending": True,
        }
    recorded_text = outcome.get("submitted_text")
    if recorded_text is not None and recorded_text != wanted_text:
        retire_unsent()
        return "return", refusal(
            "input_payload_mismatch", "This request already accepted different text.",
            request_id=submitted_id, resume_with={"request_id": submitted_id},
        )
    if (
        outcome.get("masked") is True
        and outcome.get("input_nonce")
        and last_status in {"pending", "resolved"}
        and outcome.get("resolved_by") != "user"
        and outcome.get("attempt_matches") is not True
        and outcome["input_nonce"] not in delivered_input_results
    ):
        retire_unsent()
        return "return", refusal(
            "input_attempt_mismatch",
            "This prompt already has a different input attempt. Resume its saved continuation; text was not compared or sent.",
            confirmed=False, request_id=submitted_id, input_pending=True,
            resume_with={"request_id": submitted_id},
        )

    if last_status in {"resolved", "cancelled", "superseded"}:
        client._pending_input = None
        if (
            outcome.get("instance_id") != body["instance_id"]
            or outcome.get("reset_generation") != body["reset_generation"]
        ):
            reply = {
                "ok": False, "success": False, "confirmed": False, "request_id": submitted_id,
                "reason": "input_superseded",
                "error": "The retained outcome belongs to another input timeline.",
            }
            return "return", reply
        nonce = outcome.get("input_nonce")
        confirmed = last_status == "resolved" and outcome.get("success") is True
        if confirmed and outcome.get("resolved_by") == "user":
            # Text shows the value the person typed, not only that they did.
            val_suffix = (
                " with " + json.dumps(outcome["value"], ensure_ascii=False)
                if isinstance(outcome.get("value"), str) and not outcome.get("masked")
                else ""
            )
            return "return", {
                **outcome,
                "ok": False,
                "success": False,
                "confirmed": True,
                "input_applied": False,
                "request_id": submitted_id,
                "reason": "input_resolved_by_user",
                "message": "The user completed this input{}; that value is authoritative.".format(
                    val_suffix
                ),
            }
        if confirmed and (not nonce or outcome.get("resolved_by") != "external"):
            reply = {
                "ok": False, "success": False, "confirmed": False, "request_id": submitted_id,
                "reason": "input_outcome_unverified",
            }
            return "return", reply
        replayed = bool(nonce and nonce in delivered_input_results)
        if confirmed:
            if not replayed and isinstance(nonce, str):
                client._delivered_input_results = (delivered_input_results + [nonce])[-256:]
            client._acted_request_id = submitted_id
        if outcome.get("masked") is True and not payload_known:
            return "return", build_masked_input_observation(outcome, replayed)
        result = {
            **outcome, "ok": confirmed, "success": confirmed, "confirmed": confirmed,
            "request_id": submitted_id, "reason": "input_" + last_status,
            "_input_outcome_replayed": replayed,
        }
        explanation = outcome.get("reason")
        if (
            not confirmed
            and last_status == "cancelled"
            and isinstance(explanation, str)
            and explanation.strip()
        ):
            # The stable code stays in reason; the game side's
            # explanation (e.g. Enter already ran: do not resend)
            # is what the agent reads.
            result["error"] = explanation
        return "return", result

    if outcome.get("reservation_ended") is True:
        # An archive cannot execute or acquire a missing receipt.
        # Absence is terminal uncertainty, never permission to resend.
        client._pending_input = None
        return "return", build_input_unavailable_reply(submitted_id, "input_outcome_unknown")

    current_instance = outcome.get("current_instance_id", outcome.get("instance_id"))
    current_generation = outcome.get("current_reset_generation", outcome.get("reset_generation"))
    if (current_instance is not None and current_instance != body["instance_id"]) or (
        current_generation is not None and current_generation != body["reset_generation"]
    ):
        client._pending_input = None
        reply = {
            "ok": False, "success": False, "confirmed": False, "request_id": submitted_id,
            "reason": "input_superseded", "error": "The input's game instance or timeline changed.",
        }
        return "return", reply

    if last_status == "pending":
        # A matching pending receipt proves admission, also of a send whose
        # reply was lost. Native completion stays pending; a later failed
        # lookup cannot undo this.
        continuation["submitted"] = True
        continuation["submission_unknown"] = False
        if outcome.get("masked") is True and not payload_known:
            return "return", build_masked_input_observation(outcome)
        if outcome.get("blocked"):
            return "return", {
                "ok": True, "success": False, "confirmed": False, "accepted": True,
                "input_pending": True, "request_id": submitted_id, "reason": "input_blocked",
                "message": outcome["blocked"], "retry_safe": True,
            }
        return "continue_pending", None

    if last_status == "unknown":
        # Absence is not proof of non-admission: an old record may
        # have expired. Never transfer the text to a newer prompt.
        if not continuation_submitted:
            client._pending_input = None
        return "return", {
            "ok": False, "success": False, "confirmed": False, "request_id": submitted_id,
            "reason": "input_outcome_unknown", "retry_safe": True,
            "input_pending": continuation_submitted,
        }

    if last_status == "available" and "input_prompt_fingerprint" in body and not body["input_prompt_fingerprint"]:
        retire_unsent()
        return "return", input_prompt_changed_refusal()
    return ("available" if last_status == "available" else "continue_pending"), None


# ---------------------------------------------------------------------------
# 7. Generic command, late receipt watches & load readiness decisions
# ---------------------------------------------------------------------------


def build_load_pending_result(nonce: str, continuation: dict[str, Any], read_failed: bool=False) -> dict[str, Any]:
    applied = bool(continuation.get("applied"))
    return {
        "ok": False,
        "success": False,
        "confirmed": False,
        **({"_tool_error": True} if read_failed else {}),
        "command": "load",
        "command_nonce": nonce,
        "nonce": nonce,
        "restore_id": continuation.get("restore_id"),
        "applied": applied,
        "presentation_ready": False,
        "pending": True,
        "retry_safe": False,
        "acceptance_unknown": not applied,
        "mutation_may_have_applied": True,
        "reason": "load_presentation_pending" if applied else "load_confirmation_pending",
        "error": 'Load {}. Resume observation with command_nonce="{}"; do not submit a new load.'.format(
            "applied, but its restored frame is not ready" if applied else "is not yet confirmed",
            nonce,
        ),
    }


def recover_command_exception(exc: Exception, *, cmd_name: str, original_command: dict[str, Any], prior_nonce: str | None, response: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a post-send exception into a retained/unconfirmed command outcome, or None to re-raise."""
    nonce = original_command.get("nonce") or prior_nonce
    if not nonce:
        return None
    receipt = response.get("command_result")
    if (
        isinstance(receipt, dict)
        and receipt.get("nonce") == nonce
        and receipt.get("command") == cmd_name
        and not receipt.get("execution_pending")
    ):
        return dict(
            receipt,
            warning="The command receipt is retained, but later observation failed: " + str(exc),
        )
    if response.get("accepted") is False and response.get("mutation_may_have_applied") is False:
        return dict(
            response, ok=False, success=False, command_nonce=nonce,
            warning="The command was refused; later handling failed: " + str(exc),
        )
    return dict(
        ok=False,
        success=False,
        command=cmd_name,
        command_nonce=nonce,
        outcome_unconfirmed=True,
        mutation_may_have_applied=True,
        retry_safe=False,
        reason="command_observation_failed",
        error=(
            "The command outcome could not be observed: "
            + str(exc)
            + ". Check the same command_nonce; do not submit a fresh retry."
        ),
    )


def update_command_receipt_watches(watches: dict[str, str], *, cmd_name: str, args: dict[str, Any], result: Any) -> dict[str, str]:
    """Compute updated ``_command_receipt_watches`` after ``BridgeClient.command``."""
    # Late receipts are watched only for commands that may change the game:
    # a read's late result is no correction, and its reply already said how
    # to read again.
    if (
        not isinstance(result, dict)
        or cmd_name in SHIM_READ_COMMANDS
        or cmd_name in {"act", "input", "input_text", "release_rewind_hold"}
        or (cmd_name == "set" and "value" not in args and "changes" not in args)
    ):
        return dict(watches)
    nonce = result.get("command_nonce") or result.get("nonce")
    updated = dict(watches)
    if isinstance(nonce, str) and nonce:
        if action_verdict(result).kind in {"pending", "unconfirmed"}:
            # A final unconfirmed result was just returned: keep watching
            # for a correction, but never report the same outcome again.
            updated[nonce] = cmd_name + (_RECEIPT_SHOWN if _receipt_final_unconfirmed(result) else "")
            while len(updated) > 128:
                updated.pop(next(iter(updated)))
        elif result.get("type") == "command_result":
            updated.pop(nonce, None)
    return updated


def compute_late_command_receipt_tags(events: Iterable[dict[str, Any]], *, pending_load: Any, watches: dict[str, str]) -> tuple[list[dict[str, Any]], bool, dict[str, str]]:
    """Tag definitive late command corrections and update watch/pending-load state."""
    tagged = []
    clear_pending_load = False
    updated_watches = dict(watches)
    for event in events:
        nonce = event.get("nonce")
        if (
            not clear_pending_load
            and isinstance(pending_load, dict)
            and isinstance(nonce, str)
            and pending_load.get("nonce") == nonce
            and _final_load_failure(event)
        ):
            # A final failure ends the load wherever it is read, as in the
            # load's own observer: no later load waits on it.
            clear_pending_load = True
        if event.get("type") == "load_ready":
            # A restore has its own ordered notice. Never announce a
            # detached success beside a later load's trust prompt.
            # Keep watching for failure until the matching ready frame.
            restored = event.get("command_nonce")
            if isinstance(restored, str) and updated_watches.get(restored) == "load":
                updated_watches.pop(restored, None)
        outcome = _watched_outcome(event, updated_watches)
        if outcome:
            event = dict(event, late_command_result=True)
            if outcome == "final":
                updated_watches.pop(nonce, None)
            else:
                # A retired partial save is reported once. The bridge
                # may still accept a definitive correction.
                updated_watches[nonce] += _RECEIPT_SHOWN
        tagged.append(event)
    return tagged, clear_pending_load, updated_watches


def should_prefetch_during_command_wait(event: dict[str, Any], *, command: str, after_seq: int | None, matched_result_seq: int | None=None) -> bool:
    """Decide whether an event polled during ``_wait_command_result`` stays in prefetch."""
    if event.get("type") == "command_result":
        return bool(event.get("late_command_result"))
    try:
        seq = int(event.get("_seq", 0) or 0)
    except (TypeError, ValueError):
        seq = 0
    if event.get("type") in {"choice_request", "input_request"}:
        # A request emitted before the command ack may be the active
        # menu being re-registered, even when its sequence is newer
        # than the preflight boundary. Only a request demonstrably
        # emitted after this result can be its successor. Pending
        # state remains the authority when that ordering is unknown.
        return bool(command != "act" and matched_result_seq and seq and seq > matched_result_seq)
    # Start/load replace the timeline outright. An act or an ordinary
    # command does not. In particular, a refused advance must not consume
    # older story rows that happened to arrive after the caller's preceding wait.
    if command in {"start", "load"} and after_seq is not None and seq and seq <= after_seq:
        return False
    return True


def decide_load_command_preflight(client: Any, *, nonce_arg: str | None, args: dict[str, Any], state: dict[str, Any]) -> tuple[Any, Any]:
    """Evaluate retained invalidations and active restorations prior to ``load`` submission."""
    current_instance_id = getattr(client, "instance_id", None)
    cursor = getattr(client, "cursor", 0)
    invalidations = state.get("restoration_invalidations", [])
    if nonce_arg is not None:
        retained_loads = [
            record
            for record in invalidations
            if isinstance(record, dict) and record.get("command_nonce") == nonce_arg
        ]
        if retained_loads and args and not any(
            _load_retry_payload_matches(args, _restored_load_args(record))
            for record in retained_loads
        ):
            # A superseded load's outcome belongs to the slot it named; a
            # retry naming another slot must not read it as its own.
            return "return", _load_retry_mismatch(nonce_arg)
        if applied_superseded_load(nonce_arg, invalidations):
            # It applied, then the game left it: the observer reports it as
            # its first read would, with the rows that followed.
            return "wait_load", None
        if retained_loads:
            return "return", load_superseded_result(
                nonce_arg,
                invalidations,
                error="This load was superseded; it may have applied. Inspect state before requesting a new load.",
            )
        restored = state.get("restoration") or {}
        if restored.get("command_nonce") == nonce_arg:
            retained_args = _restored_load_args(restored)
            if args and not _load_retry_payload_matches(args, retained_args):
                return "return", _load_retry_mismatch(nonce_arg)
            if (
                restored.get("ready")
                and restored.get("restore_id")
                and restored.get("instance_id") == current_instance_id
                and restored.get("reset_generation") == state.get("reset_generation")
                and type(restored.get("boundary_seq")) is int
                and restored["boundary_seq"] > 0
                and type(restored.get("ready_seq")) is int
                and cursor >= restored["ready_seq"]
            ):
                if not restored.get("applied"):
                    # Lookup only. Even when the receipt is still in flight, a
                    # later call must not drain subsequent story as a landing.
                    return "return", dict(
                        build_load_pending_result(nonce_arg, restored), _load_observed=True,
                    )
                # This reader already crossed the landing. The current frame
                # and unread rows belong to subsequent play.
                return "return", dict(
                    type="command_result", command="load", nonce=nonce_arg, command_nonce=nonce_arg,
                    success=True, ok=True, confirmed=True, applied=True, confirmation="load_ready",
                    restore_id=restored.get("restore_id"), slot=restored.get("slot"),
                    _load_observed=True,
                )
            client._pending_load = {
                "nonce": nonce_arg, "instance_id": current_instance_id, "args": retained_args,
            }
            return "wait_load", None

    restoration = state.get("restoration") or {}
    if restoration.get("restore_id") and not restoration.get("ready"):
        return "return", _load_in_progress(
            restoration.get("command_nonce"), restoration.get("slot"),
            "A restoration{} is still in progress. Observe it before starting another load.",
        )
    return "proceed", None


def load_superseded_after_seq(start_seq: Any, rows: Sequence[dict[str, Any]]) -> bool:
    """True when transcript rows after *start_seq* show a competing timeline boundary."""
    return type(start_seq) is int and any(
        (
            e.get("type") == "game_started"
            or (e.get("type") == "left_to_title" and e.get("replay") is not True)
            or (e.get("type") == "game_resumed" and e.get("reason") != "load")
        )
        and int(e.get("_seq", 0) or 0) > start_seq
        for e in rows
    )


def decide_load_readiness_step(client: Any, *, nonce: str, state: dict[str, Any], continuation: Mapping[str, Any], rows: Sequence[dict[str, Any]], receipts: Sequence[dict[str, Any]], left: dict[str, Any] | None) -> Any:
    """Evaluate one ``/state`` snapshot inside ``_wait_load_ready`` and update client/continuation state."""
    identity = state.get("instance_id")
    for event in receipts:
        if event.get("execution_pending"):
            continue
        if event.get("success") is False:
            client._pending_load = None
            return event
        continuation["receipt"] = dict(event)
        continuation["receipt_generation"] = state.get("reset_generation")
        if event.get("restore_id"):
            continuation["restore_id"] = event["restore_id"]
        continuation["applied"] = True

    if left is not None:
        result = dict(continuation.get("receipt") or {})
        if left.get("slot"):
            result.setdefault("slot", left["slot"])
        # A retained ready frame means the game showed the load,
        # then left it; without one it left before its first frame.
        shown = left.get("ready") is True or type(left.get("ready_seq")) is int
        marker = "left_after_ready" if shown else "left_before_ready"
        result.update(
            type="command_result", command="load", nonce=nonce, command_nonce=nonce, success=True,
            ok=True, confirmed=True, applied=True, presentation_ready=False,
            restore_id=left["restore_id"], _load_boundary=left["boundary_seq"],
            **{marker: left.get("superseded_by") or "superseded"},
        )
        client._pending_load = None
        return result

    restoration = state.get("restoration") or {}
    restore_id = restoration.get("restore_id")
    matched = bool(restore_id and restoration.get("command_nonce") == nonce)
    start_seq = continuation.get("start_seq")

    if not matched and (
        continuation.get("observed_restoration") or load_superseded_after_seq(start_seq, rows)
    ):
        client._pending_load = None
        return load_superseded_result(
            nonce,
            error="The load's timeline was replaced before readiness; it may have applied. Inspect state.",
        )

    if matched and continuation.get("restore_id") and continuation["restore_id"] != restore_id:
        client._pending_load = None
        return {
            "ok": False,
            "success": False,
            "command_nonce": nonce,
            "confirmed": False,
            "reason": "load_identity_changed",
            "retry_safe": False,
            "outcome_unconfirmed": True,
            "mutation_may_have_applied": True,
            "error": "The load's restoration identity changed; the load may have applied. Inspect state.",
        }

    if matched:
        continuation["observed_restoration"] = True
        continuation["restore_id"] = restore_id
        # The bridge joins an earlier receipt to its begin. An intervening
        # reset can discard the receipt, so cached client proof cannot
        # override an unapplied restoration.
        continuation["applied"] = bool(restoration.get("applied"))
        if not continuation["applied"]:
            continuation.pop("receipt", None)
            continuation.pop("receipt_generation", None)
        boundary = restoration.get("boundary_seq")
        if type(boundary) is int and boundary > 0:
            continuation["boundary_seq"] = boundary
            client._retain_after_load_boundary(boundary)
        if (
            restoration.get("ready")
            and continuation.get("applied")
            and continuation.get("boundary_seq")
            and restoration.get("instance_id") == identity
            and restoration.get("reset_generation") == state.get("reset_generation")
        ):
            result = dict(continuation.get("receipt") or {})
            if restoration.get("slot"):
                result.setdefault("slot", restoration["slot"])
            result.update(
                type="command_result", command="load", nonce=nonce, command_nonce=nonce, success=True,
                ok=True, confirmed=True, applied=True, presentation_ready=True, restore_id=restore_id,
                confirmation="load_ready", _load_boundary=continuation["boundary_seq"],
                _load_state={k: v for k, v in state.items() if k != "transcript"},
            )
            client._pending_load = None
            client._remember_actionable_state(state)
            client._remember_pending(
                client._enrich_pending_from_state(state.get("pending_request"), state),
            )
            return result
    elif (
        restore_id
        and restore_id != continuation.get("prior_restore_id")
        and (
            continuation.get("restore_id")
            or (type(start_seq) is int and int(restoration.get("boundary_seq", 0) or 0) > start_seq)
        )
    ):
        client._pending_load = None
        return load_superseded_result(
            nonce,
            error="Another restoration superseded this load; it may have applied. Inspect state.",
        )

    if state.get("reservation_ended"):
        client._pending_load = None
        return dict(
            _ended_command_result("load", nonce), applied=bool(continuation.get("applied")),
            presentation_ready=False,
        )

    load_context = state.get("context") or {}
    if load_context.get("save_permission") in {"unknown_token", "trust_token"}:
        return dict(
            ok=False,
            success=False,
            confirmed=False,
            pending=True,
            command="load",
            command_nonce=nonce,
            nonce=nonce,
            reason="load_permission_required",
            retry_safe=False,
            mutation_may_have_applied=True,
            presentation_ready=False,
            error=(
                "The game asks permission to load or trust a save from another device. "
                "Ask the operator to review and answer that prompt; do not auto-confirm it. "
                'Then resume this load with command_nonce="{}"; do not submit a new load.'.format(
                    nonce
                )
            ),
        )

    return None
