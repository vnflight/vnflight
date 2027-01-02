"""Zero-callback BridgeSlot admission, command-replay, queue-lease & settle-observation kernel.

Every helper here is a deterministic in-memory operation over ``GameState`` fields
and explicit clocks with zero callbacks, zero locks, and zero disk/network I/O.
``GameState`` acquires its state lock / reads clocks, delegates in-memory state
transitions here, and performs durability writes off-lock.
"""

from __future__ import annotations
from typing import Any, Sequence

from collections.abc import Mapping
import copy
import hashlib
import json
import re
import secrets

from .action_outcome import DELIVERY_NOT_SENT, load_superseded_result
from .action_surface import (
    selectable_row,
    actionable_request_signature, actionable_request_surface, actionable_screen_signature,
    decision_surface_rows, drag_request_endpoints, enabled_button_content,
    enabled_button_content_signature, has_new_actionable_button, has_new_actionable_choice_button,
    is_interaction_successor, leads_on, line_awaits_click, project_presented_actionable_items,
    request_decision_id,
)
from .admission_outcome import AdmissionOutcome, ApplicationEvidence, SlotLifecycle
from .decision import BINDING_FIELDS, DecisionRef, decision_still_valid
from .reservations import Busy, ReservationError
from .save_names import load_retry_args
from .slot_transactions import (
    ACTION_EVENT_TYPES, ACTION_OUTCOME_EVENT_TYPES, ACTION_TRAILING_EVENT_TYPES, SUPERSEDING_COMMANDS,
    act_receipt_mode, adjustment_awaits_frame, admission_hold_expiry, bridge_expiry_deadline, build_transaction_view,
    check_post_settle_attribution, command_replay_args, command_replay_signature, retire_act_record,
    revoke_released_admission_record, sanitize_act_invocation, touch_transaction,
    transaction_holds_admission,
)


_FINGERPRINT_HEX64_RE = re.compile(r"[0-9a-f]{64}")
ADMISSION_DEADLINE_UNSET = object()


def blocked_mutation_error(slot_lifecycle: Any) -> Exception | None:
    """Return the admission exception for a mutation when the slot is not ``OPEN``."""
    if slot_lifecycle in (SlotLifecycle.CLOSED, SlotLifecycle.FAULTED):
        reason = AdmissionOutcome.blocked(
            "mutation", evidence=ApplicationEvidence.REFUSED, lifecycle=slot_lifecycle,
        ).reason
        return ReservationError(409, reason)
    if slot_lifecycle != SlotLifecycle.OPEN:
        return Busy(not_applied=True)
    return None


# ---------------------------------------------------------------------------
# 1. Transaction event attribution, command supersession & settle observation
# ---------------------------------------------------------------------------


def record_transaction_event(slot: Any, event: Mapping[str, Any], *, now_mono: float, receipt_mode: Any=False) -> tuple[Any, Any]:
    """Attribute *event* to an act transaction on *slot* and return ``(nonce, gate_revoked)``."""
    event_type = event.get("type")
    if event_type not in ACTION_EVENT_TYPES or event.get("late_delivery"):
        return None, False
    if event_type == "screen_content" and not event.get("passive_overlay_snapshot"):
        return None, False

    effective_last_settled = slot._last_settled_action_nonce
    if event_type == "command_result":
        if event.get("command") != "act":
            return None, False
        nonce = event.get("nonce")
    else:
        nonce = slot._active_action_nonce
        if nonce is None and event_type in ACTION_TRAILING_EVENT_TYPES:
            (
                nonce,
                slot._last_settled_action_nonce,
                slot._last_settled_at,
                slot._post_settle_events,
            ) = check_post_settle_attribution(
                slot._last_settled_action_nonce, slot._last_settled_at, slot._post_settle_events,
                now_mono=now_mono, max_events=slot._ACTION_POST_SETTLE_MAX_EVENTS,
                grace=slot._ACTION_POST_SETTLE_GRACE,
            )
            effective_last_settled = slot._last_settled_action_nonce

    record = slot._act_transactions.get(nonce or "")
    if not record or record.get("transaction_state") in {"failed", "rejected"}:
        return None, False

    receipt = event_type == "command_result" and event.get("command") == "act"
    if receipt and not record.get("dispatched"):
        event["ignored_reason"] = "act_not_dispatched"
        return None, False
    resolved_mode = (
        (
            act_receipt_mode(
                record, event, retired_instance=False, current_generation=slot.reset_generation,
            )
            if receipt
            else None
        )
        if receipt_mode is False
        else receipt_mode
    )
    if receipt and resolved_mode != "live":
        event["ignored_reason"] = "act_result_already_recorded"
        return None, False
    if record.get("compacted"):
        return None, False
    if (
        not receipt
        and record.get("transaction_state") == "settled"
        and nonce != effective_last_settled
    ):
        return None, False

    action_id = record["action_id"]
    event["action_id"] = action_id
    events_list = record.get("events")
    if not isinstance(events_list, list):
        events_list = list(events_list or ())
        record["events"] = events_list
    events_list.append(dict(event))
    if event_type == "input_request":
        # A receipt can expose a prompt before there is a settled decision.
        record["input_event_timeline"] = dict(decision_timeline(slot), seq=event.get("_seq"))
    gate_revoked = revoke_released_admission_record(record, now_mono=now_mono)
    record["last_event_at"] = now_mono
    if event_type in ACTION_OUTCOME_EVENT_TYPES:
        if (
            not record.get("settle_observed")
            and record.get("transaction_state") == "applied"
            and record.get("operation") != "drag"
            and not adjustment_awaits_frame(record)
        ):
            record["settle_observed"] = True
            record["settle_observed_by"] = "attributed_state_change"
            record.setdefault("settle_observed_first_at", now_mono)
        if record.get("settle_observed"):
            record["settle_observed_at"] = now_mono
    return str(nonce), gate_revoked


def supersede_for_command(slot: Any, event: Mapping[str, Any]) -> dict[str, Any] | None:
    """Terminate prior-act attribution on *slot* when a generic command receipt supersedes it."""
    if (
        event.get("type") != "command_result"
        or event.get("command") in (None, "act")
        or event.get("success") is not True
        or (
            event.get("command") not in SUPERSEDING_COMMANDS
            and event.get("causal_boundary") is not True
        )
    ):
        return None
    # A deferred adapter releases its lease before entering a nested
    # interaction. Its completion must not settle that interaction's act.
    nonce = event.get("nonce")
    admission = slot._recent_command_nonces.get(nonce) if isinstance(nonce, str) else None
    if admission is not None:
        if admission.get("boundary_observed"):
            return None
        admission["boundary_observed"] = True
    elif isinstance(nonce, str) and nonce:
        # A long nested interaction can evict both admission and receipt
        # caches while the transcript still contains the starting receipt.
        started = slot._retained_command_result_locked(nonce)
        if (started and started.get("command") == event["command"]
                and started.get("success") is True and started.get("execution_pending")
                and (event["command"] in SUPERSEDING_COMMANDS or started.get("causal_boundary") is True)):
            return None
    active_nonce = slot._active_action_nonce
    record = slot._act_transactions.get(active_nonce) if active_nonce else None
    if record is None or record.get("transaction_state") != "applied":
        slot._mark_settled_locked(None)
        return None
    record["settled_by"] = "superseded_by_command"
    record["superseding_command"] = str(event.get("command"))
    slot._settle_transaction_locked(record)
    slot._mark_settled_locked(None)
    return dict(record)


def held_line_successor(record: Mapping[str, Any], screen: Mapping[str, Any] | None) -> bool:
    """Whether *screen* is a new interaction holding a line emitted by *record*."""
    if not isinstance(screen, Mapping):
        return False
    if not line_awaits_click(screen.get("playback_status")) or screen.get("_auto_advancing"):
        return False
    serial, initial = screen.get("interaction_serial"), record.get("initial_interaction_serial")
    if type(serial) is not int or type(initial) is not int or serial == initial:
        return False
    if screen.get("awaited_screens") or screen.get("choice_request_id"):
        return False
    lines = [
        ev.get("_source_seq")
        for ev in (record.get("events") or ())
        if ev.get("type") in ("narration", "dialogue", "say", "nvl")
        and type(ev.get("_source_seq")) is int
    ]
    return bool(lines) and type(screen.get("_source_seq")) is int and screen["_source_seq"] > max(lines)


def withdraw_held_line_record(record: Mapping[str, Any] | None, screen: Mapping[str, Any] | None, *, now_mono: float) -> dict[str, Any] | None:
    """Update *record* in place and return True if *screen* proves the game left a held line."""
    frame = (record or {}).get("held_line_frame")
    if (
        record is None
        or frame is None
        or not isinstance(screen, Mapping)
        or record.get("settled_by") != "held_line_successor"
        or record.get("transaction_state") != "applied"
        or screen.get("interaction_serial") == frame[0]
        or type(screen.get("_source_seq")) is not int
        or type(frame[1]) is not int
        or screen["_source_seq"] <= frame[1]
        or screen.get("_source_id") != (record.get("settled_screen") or {}).get("_source_id")
        or held_line_successor(record, screen)
    ):
        return False
    for key in ("settled_by", "settled_screen", "held_line_frame"):
        record.pop(key, None)
    record["settle_observed_by"] = "attributed_state_change"
    record["settle_observed_at"] = now_mono
    return True


def shows_title_control(screen: Mapping[str, Any]) -> bool:
    """Does a title frame offer a control of the title itself?

    A timed splash before the title can carry the title's flag and its screen
    tag, with buttons of its own (Mute, Options). Only starting the game, or
    a button that leads on from the screen the game waits for, proves that
    the title is up.
    """
    awaited = screen.get("awaited_screens") or ()
    return any(
        isinstance(row, Mapping) and row.get("source") == "button" and selectable_row(row)
        and ("Start" in (row.get("action_names") or ())
             or (row.get("screen") in awaited and leads_on(row.get("action_names"))))
        for row in screen.get("interactions") or ())


def observe_transaction_settle(slot: Any, *, now_mono: float, pending: Mapping[str, Any] | None=None, ended: bool=False, screen: Mapping[str, Any] | None=None) -> Any:
    """Evaluate settle boundaries in place for ``slot``'s active act transaction."""
    nonce = slot._active_action_nonce
    record = slot._act_transactions.get(nonce) if nonce else None
    if not record or record.get("operation") == "drag":
        return None
    if not ended and (record.get("transaction_state") != "applied" or adjustment_awaits_frame(record)):
        # Unrelated screens and pending requests do not identify the rebuilt
        # slider. apply_frame_readback clears the flag on the matching frame.
        return None
    render_floor = record.get("click_render_floor") or record.get("choice_render_floor")
    if screen is not None and render_floor is not None:
        source, sequence, timeline = render_floor
        if (
            screen.get("_source_id") != source
            or screen.get("_source_lane") != "story"
            or screen.get("timeline_serial") != timeline
            or type(screen.get("_source_seq")) is not int
            or screen["_source_seq"] <= sequence
        ):
            return None

    withdraw_held_line_record(record, screen, now_mono=now_mono)
    if not ended and not pending and (screen or {}).get("_auto_advancing"):
        return None

    slot_pending_request = slot.pending_request
    effective_pending = pending
    pending_id = (effective_pending or {}).get("id")
    pending_boundary = bool(pending_id and pending_id != record.get("initial_request_id"))
    screen_signature = slot._action_screen_signature(screen) if screen is not None else None
    screen_boundary = bool(
        screen is not None and screen_signature != record.get("initial_screen_signature")
    )

    interaction_type = record.get("interaction_type")
    choice_resolution = (
        interaction_type == "choice"
        if interaction_type
        else record.get("resolved_as") == "choice"
    )
    custom_screen_choice = bool(choice_resolution and record.get("resolved_as") == "button")
    rendered_successor = bool(
        choice_resolution
        and screen is not None
        and render_floor is not None
        and slot_pending_request
        and slot_pending_request.get("type") == "choice_request"
        and slot_pending_request.get("id")
        and slot_pending_request["id"] != record.get("initial_request_id")
        and screen.get("choice_request_id") == slot_pending_request["id"]
    )
    if rendered_successor:
        effective_pending = slot_pending_request
        pending_boundary = True
        record["settled_by"] = "choice_request_successor"
    if choice_resolution and pending_boundary and not rendered_successor:
        pending_content_signature = slot._actionable_request_content_signature(pending)
        if (
            pending_content_signature
            and pending_content_signature == record.get("initial_request_content_signature")
        ):
            pending_boundary = False

    screen_dict = dict(screen) if isinstance(screen, Mapping) else None
    if choice_resolution and not (pending_boundary or ended):
        initial_choice_content = record.get("initial_screen_choice_content_signature")
        ui_return = bool(
            custom_screen_choice
            and record.get("wait_after_action") is not True
            and record.get("story_entry") is not True
            and record.get("click_executed") is True
        )
        completed_ui_return = bool(
            ui_return
            and screen_boundary
            and record.get("click_render_floor") is not None
            and has_new_actionable_button(screen_dict, record.get("initial_button_content_signature"))
        )
        choice_content_signature = (
            slot._choice_screen_content_signature(screen)
            if (not ui_return and custom_screen_choice and screen_boundary and initial_choice_content)
            else ""
        )
        completed_story_choice = bool(
            not ui_return
            and custom_screen_choice
            and screen_boundary
            and initial_choice_content
            and choice_content_signature
            and choice_content_signature != initial_choice_content
        )
        completed_native_choice = bool(
            record.get("resolved_as") == "choice"
            and screen_boundary
            and render_floor is not None
            and screen_dict is not None
            and (
                (
                    screen_dict.get("title_showing") is True
                    and not slot_pending_request
                    and any(
                        row["screen"] != "quick_menu" and row["type"] != "info"
                        for row in enabled_button_content(screen_dict)
                    )
                )
                or has_new_actionable_choice_button(
                    screen_dict, record.get("initial_screen_signature"),
                    record.get("initial_request_signature"),
                )
            )
        )
        if completed_native_choice:
            record["settled_by"] = "native_choice_screen_successor"
        # A choice drawn as a screen can lead to the title too (a notice
        # before it, a last page). Nothing of the action follows a title
        # that was not there when it was clicked.
        reached_title = bool(
            custom_screen_choice and screen_boundary and record.get("click_executed") is True
            and screen_dict is not None and screen_dict.get("title_showing") is True
            and record.get("initial_title_showing") is False
            and type(record.get("initial_interaction_serial")) is int
            and type(screen_dict.get("interaction_serial")) is int
            and screen_dict["interaction_serial"] > record["initial_interaction_serial"]
            and not slot_pending_request
            and shows_title_control(screen_dict))
        if reached_title:
            record["settled_by"] = "title_successor"
        if not (completed_ui_return or completed_story_choice or completed_native_choice or reached_title):
            screen_boundary = False

    if (
        not (pending_boundary or ended)
        and (not screen_boundary or not record.get("settled_by"))
        and record.get("click_render_floor") is not None
        and is_interaction_successor(record.get("initial_interaction_serial"), screen_dict)
    ):
        screen_boundary = True
        record["settled_by"] = "interaction_successor"

    if not (pending_boundary or screen_boundary or ended) and held_line_successor(record, screen_dict):
        screen_boundary = True
        record["settled_by"] = "held_line_successor"

    if not (pending_boundary or screen_boundary or ended):
        return None

    record.pop("held_line_frame", None)
    if record.get("settled_by") == "held_line_successor" and screen_dict is not None:
        record["held_line_frame"] = (
            screen_dict.get("interaction_serial"), screen_dict.get("_source_seq"),
        )
    if (
        not record.get("settle_observed")
        or record.get("settle_observed_by") == "attributed_state_change"
    ):
        record["settle_observed"] = True
        record["settle_observed_at"] = now_mono
        record.setdefault("settle_observed_first_at", record["settle_observed_at"])
        record.pop("settle_observed_by", None)
    if effective_pending is not None:
        record["settled_pending"] = dict(effective_pending)
        if effective_pending.get("type") == "input_request":
            # A scoped wait may never read /state on this new timeline.
            record["settled_input_timeline"] = decision_timeline(slot)
        else:
            record.pop("settled_input_timeline", None)
    if screen_dict is not None:
        record["settled_screen"] = screen_dict
    if ended:
        record["ended"] = True
    touch_transaction(record)
    return record


# ---------------------------------------------------------------------------
# 2. Generic command submission, replay window, trimming & observation
# ---------------------------------------------------------------------------


def _command_history_covers(slot: Any, command: Mapping[str, Any]) -> bool:
    """Can absence from this slot's nonce history prove non-admission?"""
    return (
        command.get("instance_id") == slot.instance_id
        and type(command.get("reset_generation")) is int
        and command["reset_generation"] == slot.reset_generation
        and type(command.get("command_replay_epoch")) is int
        and slot._command_replay_floor <= command["command_replay_epoch"] <= slot._command_replay_epoch
    )


# Playback settings belong to the running game, not to one of its timelines.
SETTING_COMMANDS = frozenset({"set", "auto_advance_on", "auto_advance_off", "fast_forward_on", "fast_forward_off"})


def command_replay_window_matches(slot: Any, command: Mapping[str, Any]) -> bool:
    """Whether a command never received here may still be admitted.

    A load may cross any timeline within the retained admission history. A
    setting may cross only a game start, and only while no other setting
    was accepted since: a launch sends its profile while the game is still
    starting, but an old retry must not undo a newer choice.
    """
    if not _command_history_covers(slot, command):
        return False
    name = command.get("name")
    if name == "load":
        return True
    epoch = command["command_replay_epoch"]
    return epoch >= slot._command_timeline_floor or (name in SETTING_COMMANDS and epoch >= slot._command_settings_floor)


def _expired_command_replay(slot: Any, command: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    # Called only for a missing nonce outside its replay window. Timeline
    # retirement alone prevents a resend but does not erase admission evidence.
    absent = _command_history_covers(slot, command)
    fields = dict(reason="command_replay_window_expired", command_nonce=command.get("nonce"),
                  confirmed=absent, outcome_unconfirmed=not absent, mutation_may_have_applied=not absent,
                  pending=False, retry_safe=False, submission_attempted=False)
    if absent:
        fields.update(accepted=False, execution_applied=False, not_applied=True)
        return "The command was never admitted. The timeline changed. Read state before acting again.", fields
    return "Original command replay window expired; inspect state before deciding what to do next.", fields


def _reject_load(ack: dict[str, Any], reason: str, message: str, nonce: Any, extra_ack: Mapping[str, Any] | None=None) -> tuple[Any, Any]:
    if ack is not None:
        ack.update(
            reason=reason, command_nonce=nonce, retry_safe=False, delivery=DELIVERY_NOT_SENT,
            accepted=False,
        )
        if reason != "load_already_applied":
            ack["execution_applied"] = False
        if extra_ack:
            ack.update(extra_ack)
    return False, message


def _reject_superseded_load(ack: dict[str, Any], nonce: str, restoration_invalidations: Sequence[Mapping[str, Any]]) -> tuple[Any, Any]:
    result = load_superseded_result(nonce, restoration_invalidations)
    if ack is not None:
        ack.update({
            key: result[key]
            for key in (
                "reason", "command_nonce", "retry_safe", "mutation_may_have_applied",
                "outcome_unconfirmed", "delivery", "execution_applied",
            )
            if key in result
        })
    return False, result["error"]


def trim_command_admissions(slot: Any) -> tuple[list[str], int]:
    """Bound ``slot._recent_command_nonces`` in place and advance ``_command_replay_floor``."""
    recent_nonces = slot._recent_command_nonces
    max_nonces = slot._MAX_COMMAND_NONCES
    if len(recent_nonces) <= max_nonces:
        return
    pinned = {item.get("nonce") for item in slot.pending_commands}
    pinned.update(slot._delivered_command_result_nonces)
    pending_loads = [
        key
        for key, record in recent_nonces.items()
        if record.get("execution_pending") and "load_identity" in record
    ]
    pinned.update(pending_loads[-slot._MAX_COMMAND_RESULT_NONCES :])
    new_floor = slot._command_replay_floor
    remaining = len(recent_nonces)
    for key, record in list(recent_nonces.items()):
        if remaining <= max_nonces:
            break
        if key not in pinned:
            recent_nonces.pop(key, None)
            remaining -= 1
            new_floor = max(new_floor, record.get("admission", slot._command_replay_epoch))
    slot._command_replay_floor = new_floor


def submit_generic_command(slot: Any, raw_command: Mapping[str, Any], *, now_mono: float, ack: dict[str, Any] | None=None, generated_nonce: str | None=None) -> tuple[Any, Any, Any]:
    """Admit, deduplicate, or refuse a generic ``/command`` request on ``slot``.

    Returns ``(ok, message, effective_nonce)``.
    """
    if "nonce" in raw_command and (
        not isinstance(raw_command["nonce"], str) or not raw_command["nonce"].strip()
    ):
        if ack is not None:
            ack.update(
                reason="invalid_command_nonce", accepted=False, delivery=DELIVERY_NOT_SENT,
                execution_applied=False,
            )
        return False, "Command nonce must be a nonempty string when supplied.", None
    cmd_name = raw_command.get("name", "")
    if not isinstance(cmd_name, str) or not cmd_name:
        return False, "Missing 'name' field in command.", None
    if cmd_name == "act":
        return (
            False,
            "Act requires transactional submission with a nonce and reset_generation.",
            None,
        )
    if cmd_name == "back" and (
        not isinstance(raw_command.get("nonce"), str) or not raw_command["nonce"]
    ):
        return False, "Back requires a command nonce.", None

    command = dict(raw_command)
    if cmd_name not in {"load", "back"} and not command.get("nonce"):
        command["nonce"] = generated_nonce if generated_nonce is not None else secrets.token_hex(16)

    if cmd_name == "load":
        if not isinstance(command.get("nonce"), str) or not command["nonce"]:
            ok, msg = _reject_load(
                ack, "missing_nonce", "Load requires a command nonce.", command.get("nonce"),
            )
            return ok, msg, None
        if not isinstance(command.get("instance_id"), str) or not command["instance_id"]:
            ok, msg = _reject_load(
                ack, "missing_instance", "Load requires a game instance identity.",
                command.get("nonce"),
            )
            return ok, msg, command.get("nonce")
        if type(command.get("reset_generation")) is not int:
            ok, msg = _reject_load(
                ack, "missing_generation", "Load requires an integer reset generation.",
                command.get("nonce"),
            )
            return ok, msg, command.get("nonce")

    nonce = command.get("nonce")
    restoration_invalidations = tuple(slot._restoration_invalidations.values())
    if nonce:
        if slot._command_nonce_conflict_locked(cmd_name, nonce):
            if ack is not None:
                ack.update(
                    reason="nonce_family_mismatch", command_nonce=nonce, retry_safe=False,
                    delivery=DELIVERY_NOT_SENT, execution_applied=False, accepted=False,
                )
            return False, "Command nonce was already used for an action transaction.", nonce
        prior_record = slot._recent_command_nonces.get(nonce)
        if prior_record is not None:
            slot._recent_command_nonces.move_to_end(nonce)
            if cmd_name == "back" and prior_record.get("back_identity") != (
                slot.instance_id, slot.reset_generation, slot._back_epoch,
            ):
                if ack is not None:
                    ack.update(
                        reason="back_timeline_superseded", command_nonce=nonce, accepted=False,
                        retry_safe=False, outcome_unconfirmed=True, mutation_may_have_applied=True,
                    )
                return False, "Back command belongs to a superseded game timeline.", nonce
            signature = command_replay_signature(command)
            if signature != prior_record.get("signature"):
                if cmd_name == "load":
                    ok, msg = _reject_load(
                        ack, "load_retry_payload_mismatch",
                        "Load nonce was already used for another command or argument set.", nonce,
                    )
                    return ok, msg, nonce
                if ack is not None:
                    ack.update(
                        reason="command_retry_payload_mismatch", command_nonce=nonce,
                        accepted=False, retry_safe=False, outcome_unconfirmed=True,
                        mutation_may_have_applied=True,
                    )
                return (
                    False,
                    "Command nonce was already used for a different command or argument set.",
                    nonce,
                )
            if prior_record.get("cancelled_result"):
                if cmd_name == "load":
                    cancelled = prior_record["cancelled_result"]
                    extra = {
                        key: cancelled[key]
                        for key in (
                            "retry_safe", "mutation_may_have_applied", "outcome_unconfirmed",
                            "delivery", "execution_applied",
                        )
                        if key in cancelled
                    }
                    ok, msg = _reject_load(
                        ack,
                        "load_superseded_before_dispatch"
                        if cancelled.get("delivery") == DELIVERY_NOT_SENT
                        else "load_superseded",
                        cancelled["error"],
                        nonce,
                        extra_ack=extra,
                    )
                    return ok, msg, nonce
                prior_ok, prior_msg = prior_record["result"]
                return bool(prior_ok), str(prior_msg), nonce

            prior_ok, prior_msg = prior_record["result"]
            if cmd_name == "load":
                if ack is not None:
                    ack["start_seq"] = prior_record.get("start_seq")
                if (
                    slot._generation_fence is None
                    and slot._slot_phase == SlotLifecycle.OPEN
                    and any(rec.get("command_nonce") == nonce for rec in restoration_invalidations)
                ):
                    ok, msg = _reject_superseded_load(ack, nonce, restoration_invalidations)
                    return ok, msg, nonce
            return bool(prior_ok), str(prior_msg), nonce

    if "command_replay_epoch" in command and not command_replay_window_matches(slot, command):
        message, fields = _expired_command_replay(slot, command)
        if ack is not None:
            ack.update(fields)
        return False, message, nonce
    slot_lifecycle = slot.lifecycle
    if slot_lifecycle == SlotLifecycle.CLOSED:
        if ack is not None:
            ack.update(
                reason="slot_closed", accepted=False, retry_safe=False, delivery=DELIVERY_NOT_SENT,
                execution_applied=False,
            )
        return False, "Slot is closed.", nonce
    blocked_err = blocked_mutation_error(slot_lifecycle)
    if blocked_err is not None:
        raise blocked_err
    if slot._stream_closed_locked():
        if ack is not None:
            ack.update(
                reason="stream_closed", accepted=False, retry_safe=False,
                delivery=DELIVERY_NOT_SENT, execution_applied=False,
                mutation_may_have_applied=False,
            )
        return False, slot._STREAM_CLOSED_MESSAGE, nonce
    restoration_pending = bool(slot.restoration and not slot.restoration["ready"])
    if cmd_name in {"input", "advance", "choose"} and restoration_pending:
        if ack is not None:
            ack.update(
                reason="load_presentation_pending", accepted=False, retry_safe=True,
                delivery=DELIVERY_NOT_SENT, execution_applied=False,
            )
        return False, "Loaded presentation is not ready.", nonce
    if cmd_name == "load":
        if command["instance_id"] != slot.instance_id:
            ok, msg = _reject_load(
                ack, "stale_game_instance", "Game instance changed before load submission.", nonce,
            )
            return ok, msg, nonce
        if command["reset_generation"] != slot.reset_generation:
            ok, msg = _reject_load(
                ack, "stale_generation", "Game timeline changed before load submission.", nonce,
            )
            return ok, msg, nonce
        if any(rec.get("command_nonce") == nonce for rec in restoration_invalidations):
            ok, msg = _reject_superseded_load(ack, nonce, restoration_invalidations)
            return ok, msg, nonce
        active_restoration_nonce = slot.restoration.get("command_nonce") if slot.restoration else None
        load_applied_nonces = {
            str(rec.get("command_nonce"))
            for rec in slot._load_applied_receipts.values()
            if rec.get("command_nonce")
        }
        if nonce in load_applied_nonces or active_restoration_nonce == nonce:
            ok, msg = _reject_load(
                ack, "load_already_applied",
                "Load has retained execution evidence; observe the existing restoration.", nonce,
            )
            return ok, msg, nonce
    if nonce and slot._retained_command_result_locked(nonce) is not None:
        if ack is not None:
            ack.update(
                reason="command_retry_identity_unavailable", command_nonce=nonce, retry_safe=False,
                outcome_unconfirmed=True, mutation_may_have_applied=True,
            )
        return (
            False,
            (
                "Command retry payload cannot be verified because its command "
                "identity is no longer retained. Inspect state before a new command."
            ),
            nonce,
        )
    if len(slot.pending_commands) >= slot._MAX_PENDING_COMMANDS:
        names = [c.get("name", "?") for c in slot.pending_commands]
        if ack is not None:
            ack.update(
                reason="queue_full", accepted=False, retry_safe=True, delivery=DELIVERY_NOT_SENT,
                execution_applied=False,
            )
        return (
            False,
            (
                "Command queue is full ({} pending: {}). The game is not "
                "consuming commands; retry once it catches up.".format(
                    len(names), ", ".join(names)
                )
            ),
            nonce,
        )

    result_msg = f"Command '{cmd_name}' submitted."
    had_queued = len(slot.pending_commands) >= 1
    slot.pending_commands.append(command)
    if not nonce:
        return True, result_msg, None

    slot._command_replay_epoch += 1
    if cmd_name in SETTING_COMMANDS:
        slot._command_settings_floor = slot._command_replay_epoch
    nonce_record = {
        "signature": command_replay_signature(command), "result": (True, result_msg),
        "dispatched": False, "admission": slot._command_replay_epoch, "queued_at": now_mono,
        "queued_behind": had_queued,
    }
    if cmd_name == "load":
        identity = load_retry_args(command.get("args"))
        if "slot" in identity:
            identity["requested_slot"] = identity["slot"]
        elif identity:
            identity["load_latest"] = True
        nonce_record.update(start_seq=slot.event_counter, load_identity=identity)
        if ack is not None:
            ack["start_seq"] = slot.event_counter
    if cmd_name == "back":
        nonce_record["back_identity"] = (slot.instance_id, slot.reset_generation, slot._back_epoch)
    slot._recent_command_nonces[nonce] = nonce_record
    trim_command_admissions(slot)
    return True, result_msg, nonce


def validate_command_observation_envelope(command: Mapping[str, Any]) -> bool:
    """Validate that *command* is a well-formed read-only command observation envelope."""
    name, nonce = command.get("name"), command.get("nonce")
    return not (
        not isinstance(name, str)
        or not name
        or name == "act"
        or not isinstance(nonce, str)
        or not nonce.strip()
        or (
            set(command)
            - {"name", "nonce", "args", "instance_id", "reset_generation", "command_replay_epoch"}
        )
        or ("args" in command and not isinstance(command["args"], dict))
    )


def observe_generic_command(slot: Any, command: Mapping[str, Any]) -> Any:
    """Read-only outcome observation for a generic command nonce on ``slot``."""
    if not validate_command_observation_envelope(command):
        return False, "Receipt observation requires a command name and nonce.", {}
    name = str(command["name"])
    nonce = str(command["nonce"])

    def unknown(reason):
        return (
            False,
            (
                "The original command outcome cannot be verified. "
                "It will not execute again; inspect state before deciding what to do next."
            ),
            {
                "reason": reason, "command_nonce": nonce, "outcome_unconfirmed": True,
                "mutation_may_have_applied": True, "confirmed": False, "pending": False,
                "retry_safe": False, "submission_attempted": False,
            },
        )

    if slot._command_nonce_conflict_locked(name, nonce):
        return (
            False,
            "Command nonce was already used for an action transaction.",
            {"reason": "nonce_family_mismatch", "command_nonce": nonce, "retry_safe": False},
        )

    prior = slot._recent_command_nonces.get(nonce)
    receipt = slot._retained_command_result_locked(nonce)
    load_identity = {}
    if prior is not None:
        accepted = json.loads(prior["signature"])
        if accepted.get("name") != name or (
            "args" in command
            and json.dumps(accepted.get("args") or {}, sort_keys=True, ensure_ascii=False, default=str)
            != json.dumps(
                command_replay_args(name, command["args"]), sort_keys=True, ensure_ascii=False,
                default=str,
            )
        ):
            return (
                False,
                "Command nonce was already used for a different command or argument set.",
                {
                    "reason": "command_retry_payload_mismatch", "command_nonce": nonce,
                    "retry_safe": False,
                },
            )
        if name == "load":
            load_identity = {
                "command_args": accepted.get("args") or {}, "instance_id": accepted.get("instance_id"),
                "start_generation": accepted.get("reset_generation"),
                "start_seq": prior.get("start_seq"),
            }
    elif receipt is None and "command_replay_epoch" in command:
        if command_replay_window_matches(slot, command):
            return (
                False,
                "Command was not received; resend the original envelope with the same nonce.",
                {
                    "reason": "command_not_received", "command_nonce": nonce, "accepted": False,
                    "mutation_may_have_applied": False, "outcome_unconfirmed": False, "confirmed": True,
                    "pending": False, "retry_safe": True, "submission_attempted": False,
                },
            )
        message, fields = _expired_command_replay(slot, command)
        return False, message, fields
    elif "args" in command:
        return unknown(
            "save_retry_identity_unavailable"
            if name == "save"
            else "command_retry_identity_unavailable"
        )

    if isinstance(receipt, Mapping):
        if receipt.get("command") != name:
            return (
                False,
                "Command nonce was already used for a different command or argument set.",
                {
                    "reason": "command_retry_payload_mismatch", "command_nonce": nonce,
                    "retry_safe": False,
                },
            )
        ack_ret = {**load_identity}
        landing = slot._rewind_landings.get(nonce) if name == "rewind" else None
        if landing is not None:
            ack_ret["rewind_landing"] = copy.deepcopy(dict(landing))
        ack_ret["command_result"] = slot._command_result_view_locked(dict(receipt))
        return True, "Retained command result.", ack_ret

    restoration = slot.restoration
    load_applied_nonces = {
        str(row.get("command_nonce"))
        for row in slot._load_applied_receipts.values()
        if row.get("command_nonce")
    }
    load_in_flight = name == "load" and (
        bool(prior and prior.get("execution_pending"))
        or bool(
            restoration
            and restoration.get("command_nonce") == nonce
            and not (restoration.get("ready") and restoration.get("applied"))
        )
        or nonce in load_applied_nonces
    )
    pending_command_nonces = {
        str(item.get("nonce")) for item in slot.pending_commands if item.get("nonce")
    }
    if load_in_flight or (prior is not None and nonce in pending_command_nonces):
        return (
            True,
            "Original command is still pending.",
            {"command_nonce": nonce, "pending": True, **load_identity},
        )
    return unknown(
        "command_result_unavailable"
        if prior is not None
        else "command_retry_identity_unavailable"
    )


# ---------------------------------------------------------------------------
# 3. Act decision currency, 3-phase transactional admission & queue leases
# ---------------------------------------------------------------------------


def act_payload_signature(command: Mapping[str, Any]) -> str:
    """Stable SHA-256 digest of an act envelope excluding transport-only fields."""
    payload = {
        key: value
        for key, value in command.items()
        if key not in ("nonce", "_invocation", "decision_expires_at")
    }
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8", "backslashreplace")
    ).hexdigest()


def decision_timeline(slot: Any) -> dict[str, Any]:
    """Timeline shared by presented decisions and fresh input admission."""
    return {
        "instance_id": slot.instance_id,
        "reset_generation": slot.reset_generation,
        "epoch": slot._back_epoch,
        "timeline_serial": slot._shim_timeline_serial,
        "shim_instance": slot._shim_transport.instance,
    }


def build_decision_binding(slot: Any) -> dict[str, Any]:
    """Build the canonical decision binding dictionary for ``slot``'s current surface."""
    fields = slot._ACTIONABLE_ITEM_FIELDS - BINDING_FIELDS
    gs_dict = dict(slot.current_game_state) if isinstance(slot.current_game_state, Mapping) else None
    req_dict = dict(slot.pending_request) if isinstance(slot.pending_request, Mapping) else None

    def presented(value):
        return project_presented_actionable_items(
            value, item_fields=fields, interactions=(gs_dict or {}).get("interactions"),
        )

    def request_surface(request):
        def presented_request(value):
            return project_presented_actionable_items(
                value, item_fields=fields, interactions=(request or {}).get("interactions"),
            )

        return actionable_request_surface(
            request, item_fields=fields, target_fields=slot._ACTIONABLE_REQUEST_TARGET_FIELDS,
            project_items=presented_request,
        )

    presentation = "{}\x1f{}".format(
        actionable_screen_signature(gs_dict, item_fields=fields, project_items=presented),
        actionable_request_signature(
            req_dict, item_fields=fields, target_fields=slot._ACTIONABLE_REQUEST_TARGET_FIELDS,
            project_request=request_surface,
        ),
    )
    return {
        **decision_timeline(slot),
        "request_id": request_decision_id(req_dict),
        "interaction_owner": slot._shim_interaction_owner,
        "target_occurrences": dict(slot._target_occurrences),
        "surface": hashlib.sha256(presentation.encode("utf-8", "backslashreplace")).hexdigest(),
        "surface_rows": decision_surface_rows(
            gs_dict, request_surface(req_dict) if req_dict else {}, presented,
        ),
    }


def is_act_decision_current(slot: Any, command: Mapping[str, Any], *, dispatched: bool=False, require_binding: bool=False, deadline: Any=ADMISSION_DEADLINE_UNSET, stored_record_deadline: float | None=None, now_mono: float, now_wall: float, current_binding: Mapping[str, Any] | None=None, interactions: Sequence[Mapping[str, Any]]=None) -> bool:
    """Check whether *command*'s target decision binding and deadline remain valid on ``slot``."""
    args = command.get("args") or {}
    binding = args.get("decision")
    if not dispatched:
        if stored_record_deadline is None:
            stored = slot._act_transactions.get(command.get("nonce"))
            if stored is not None:
                stored_record_deadline = stored.get("decision_deadline")
        effective_deadline = (
            (
                stored_record_deadline
                if stored_record_deadline is not None
                else bridge_expiry_deadline(
                    command.get("decision_expires_at"), now_mono=now_mono, now_wall=now_wall,
                )
            )
            if deadline is ADMISSION_DEADLINE_UNSET
            else deadline
        )
        if effective_deadline is not None and not now_mono < effective_deadline:
            return False
    interaction_list = (
        list(slot._decision_interactions_locked()) if interactions is None else list(interactions)
    )
    if (
        not dispatched
        and args.get("index") is not None
        and "id" not in args
        and (slot.current_game_state or {}).get("ended_choice_request_id")
        and not slot.pending_request
        and not interaction_list
    ):
        return False
    if binding is None:
        return not require_binding and args.get("operation") != "drag"
    if args.get("operation") == "drag" and not dispatched:
        if drag_request_endpoints(dict(args), interaction_list) is None:
            return False
    targets = (
        ("expected_interaction", "expected_target_interaction")
        if args.get("operation") == "drag"
        else ("expected_interaction",)
    )
    current_dict = dict(current_binding) if current_binding is not None else build_decision_binding(slot)
    return all(
        decision_still_valid(
            DecisionRef.from_binding(
                binding, target=args.get(target), numbered=args.get("decision_kind") == "numbered",
            ),
            current_dict,
            interactions=interaction_list,
            dispatched=dispatched,
        )
        for target in targets
    )


def prepare_act_envelope(command: Mapping[str, Any], nonce: str) -> tuple[Any, Any]:
    """Validate an incoming act envelope; return ``(error_reply, prepared_tuple)``."""
    fingerprint = command.get("request_fingerprint")
    if fingerprint is not None and (
        not isinstance(fingerprint, str) or _FINGERPRINT_HEX64_RE.fullmatch(fingerprint) is None
    ):
        return (
            (
                False,
                "Invalid original action request fingerprint.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "invalid_payload",
                },
            ),
            None,
        )
    invocation = sanitize_act_invocation(command.get("_invocation"))
    shim_command = dict(command, args=dict(command.get("args") or {}))
    shim_command.pop("_invocation", None)
    return None, (fingerprint, invocation, shim_command, act_payload_signature(shim_command))


def _deduplicate_prior_act(prior: Mapping[str, Any], *, nonce: str, payload_signature: str) -> tuple[Any, Any, Any]:
    prior_sig = prior.get("payload_signature")
    if prior_sig is None and isinstance(prior.get("command"), Mapping):
        prior_sig = act_payload_signature(prior["command"])
    if prior_sig != payload_signature:
        return (
            False,
            "Action nonce was already used for a different action.",
            {
                "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                "reason": "act_retry_payload_mismatch",
            },
        )
    prior_view = build_transaction_view(dict(prior), deduplicated=True)
    if prior.get("transaction_state") in {"failed", "rejected"}:
        return False, str(prior.get("error") or "Action was not accepted."), prior_view
    return True, "Action already accepted.", prior_view


def preflight_act_admission(slot: Any, command: Mapping[str, Any], *, nonce: str, payload_signature: str, supplied_generation: int, now_mono: float, now_wall: float) -> tuple[Any, Any]:
    """Initial act admission preflight; return ``(early_reply, decision_deadline)``."""
    prior = slot._act_transactions.get(nonce)
    if prior is not None:
        return _deduplicate_prior_act(prior, nonce=nonce, payload_signature=payload_signature), None
    slot_lifecycle = slot.lifecycle
    if slot_lifecycle == SlotLifecycle.CLOSED:
        return (
            (
                False,
                "Slot is closed.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "slot_closed",
                },
            ),
            None,
        )
    blocked_err = blocked_mutation_error(slot_lifecycle)
    if blocked_err is not None:
        raise blocked_err
    if slot._stream_closed_locked():
        return (
            (
                False,
                slot._STREAM_CLOSED_MESSAGE,
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "stream_closed",
                },
            ),
            None,
        )
    if supplied_generation != slot.reset_generation:
        return (
            (
                False,
                "Stale reset generation.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "stale_generation", "reset_generation": supplied_generation,
                    "current_reset_generation": slot.reset_generation,
                },
            ),
            None,
        )
    if command.get("instance_id") is not None and command["instance_id"] != slot.instance_id:
        return (
            (
                False,
                "Game instance changed before submission.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "stale_game_instance",
                },
            ),
            None,
        )
    decision = (command.get("args") or {}).get("decision")
    decision_deadline = bridge_expiry_deadline(
        command.get("decision_expires_at"), now_mono=now_mono, now_wall=now_wall,
    )
    if decision_deadline is None:
        decision_deadline = now_mono + slot._QUEUED_COMMAND_MAX_AGE
    if isinstance(decision, Mapping) and not isinstance(decision.get("target_occurrences"), Mapping):
        return (
            (
                False,
                "The decision is missing its occurrence evidence. Read state again.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "invalid_decision",
                },
            ),
            None,
        )
    if not is_act_decision_current(
        slot, command, deadline=decision_deadline, now_mono=now_mono, now_wall=now_wall,
    ):
        return (
            (
                False,
                "The decision changed before submission.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "timeline_superseded",
                },
            ),
            None,
        )
    if bool(slot.restoration and not slot.restoration["ready"]):
        return (
            (
                False,
                "Loaded presentation is not ready.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "load_not_ready",
                },
            ),
            None,
        )
    return None, decision_deadline


def prepare_act_candidate(slot: Any, command: Mapping[str, Any], *, shim_command: Mapping[str, Any], nonce: str, fingerprint: str | None, invocation: Mapping[str, Any] | None, payload_signature: str, supplied_generation: int, decision_deadline: float | None, now_wall: float, now_mono: float) -> tuple[Any, Any]:
    """Pre-persistence act check and candidate record construction on ``slot``.

    Returns ``(early_reply, (record, final_shim_cmd, admitted_over))``.
    """
    if slot.lifecycle == SlotLifecycle.CLOSED:
        return (
            (
                False,
                "Slot is closed.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "slot_closed",
                },
            ),
            None,
        )
    if supplied_generation != slot.reset_generation:
        return (
            (
                False,
                "Stale reset generation.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "stale_generation", "reset_generation": supplied_generation,
                    "current_reset_generation": slot.reset_generation,
                },
            ),
            None,
        )
    prior = slot._act_transactions.get(nonce)
    if prior is not None:
        return _deduplicate_prior_act(prior, nonce=nonce, payload_signature=payload_signature), None
    interactions = slot._decision_interactions_locked()
    current_binding = build_decision_binding(slot)
    if not is_act_decision_current(
        slot, command, deadline=decision_deadline, now_mono=now_mono, now_wall=now_wall,
        current_binding=current_binding, interactions=interactions,
    ):
        return (
            (
                False,
                "The decision changed before submission.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "timeline_superseded",
                },
            ),
            None,
        )

    structural_grace = slot._ACTION_SETTLE_GRACE
    choice_attributed_grace = slot._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE
    attributed_grace = slot._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE
    in_flight = next(
        (
            rec
            for rec in slot._act_transactions.values()
            if int(rec.get("reset_generation", -1)) == slot.reset_generation
            and transaction_holds_admission(
                dict(rec), now_mono=now_mono, structural_grace=structural_grace,
                choice_attributed_grace=choice_attributed_grace, attributed_grace=attributed_grace,
            )
        ),
        None,
    )
    if in_flight is not None:
        retry_after = None
        if in_flight.get("transaction_state") == "applied":
            hold_until = admission_hold_expiry(
                dict(in_flight), structural_grace=structural_grace,
                choice_attributed_grace=choice_attributed_grace, attributed_grace=attributed_grace,
            )
            if hold_until is not None:
                retry_after = max(0.0, hold_until - now_mono)
        blocked_unconfirmed = in_flight.get("reason") == "shim_result_unconfirmed"
        message = (
            "Prior action outcome is unconfirmed. Recover delivery and wait on its nonce, "
            "or ask the game owner to stop and relaunch if unresponsive. Do not repeat the action."
            if blocked_unconfirmed
            else "Another action is still in flight."
        )
        return (
            (
                False,
                message,
                {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "action_recovery_required" if blocked_unconfirmed else "action_in_flight",
                    **({"recovery_required": True, "retry_safe": False} if blocked_unconfirmed else {}),
                    "blocking_action_id": in_flight.get("action_id"),
                    "blocking_transaction_state": in_flight.get("transaction_state"),
                    **({"admission_retry_after": round(retry_after, 3)} if retry_after is not None else {}),
                    "blocking_action_nonce": in_flight.get("action_nonce"),
                },
            ),
            None,
        )

    admitted_over = tuple(
        str(other.get("action_nonce") or "")
        for other in slot._act_transactions.values()
        if other.get("transaction_state") == "applied"
        and int(other.get("reset_generation", -1)) == slot.reset_generation
    )
    if len(slot.pending_commands) >= slot._MAX_PENDING_COMMANDS:
        return (
            (
                False,
                "Command queue is full; retry once the game catches up.",
                {
                    "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                    "reason": "queue_full",
                },
            ),
            None,
        )

    args = command.get("args") or {}
    final_shim_cmd = dict(shim_command, args=dict(shim_command.get("args") or {}))
    if final_shim_cmd["args"].get("decision") is None:
        final_shim_cmd["args"]["decision"] = dict(current_binding)

    delivered_positions = list(slot._delivered_source_events)
    source = slot._shim_transport.instance or (
        delivered_positions[-1][0] if delivered_positions else None
    )
    sequence = max(
        [seq for sid, seq in delivered_positions if sid == source]
        + [slot._shim_transport.positions.get("story", 0)]
    )
    source_position = (source, sequence) if source and sequence else None

    gs_dict = dict(slot.current_game_state) if isinstance(slot.current_game_state, Mapping) else None
    pending_req = slot.pending_request
    record = {
        "action_nonce": nonce, "action_id": slot._next_action_id, "slot_id": slot.slot_id,
        "reset_generation": slot.reset_generation,
        "submitted_target": args.get("index", args.get("label")),
        **({"request_fingerprint": fingerprint} if fingerprint is not None else {}),
        "transaction_state": "accepted", "initial_request_id": (pending_req or {}).get("id"),
        "initial_request_signature": slot._action_request_signature(pending_req),
        "initial_request_content_signature": slot._actionable_request_content_signature(pending_req),
        "events": [], "drain_index": 0, "accepted_at": now_wall,
        "accepted_event_seq": slot.event_counter, "decision_deadline": decision_deadline,
        "command": dict(final_shim_cmd), "payload_signature": payload_signature,
        **({"invocation": dict(invocation)} if invocation else {}),
        "initial_screen_signature": slot._action_screen_signature(slot.current_game_state),
        "initial_screen_choice_content_signature": slot._choice_screen_content_signature(
            slot.current_game_state
        ),
        "initial_button_content_signature": enabled_button_content_signature(gs_dict),
        "initial_interaction_serial": (gs_dict or {}).get("interaction_serial"), "revision": 1,
        "initial_title_showing": (gs_dict or {}).get("title_showing") is True,
    }
    if args.get("operation") == "drag":
        endpoints = drag_request_endpoints(dict(args), list(interactions))
        if endpoints is None:
            return (
                (
                    False,
                    "Drag endpoints changed before submission.",
                    {
                        "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                        "reason": "timeline_superseded",
                    },
                ),
                None,
            )
        record.update(
            operation="drag", resolved_as="input", interaction_type="drag",
            source_control_id=endpoints[0]["control_id"], target_control_id=endpoints[1]["control_id"],
            drag_phase="admitted", execution_pending=True, retry_safe=False,
        )
    if source_position is not None:
        record["_source_id"], record["_source_seq"] = source_position

    return None, (record, final_shim_cmd, admitted_over)


def commit_act_admission(slot: Any, record: Mapping[str, Any], *, shim_command: Mapping[str, Any], nonce: str, admitted_over: Sequence[str], decision_deadline: float | None, now_mono: float, now_wall: float) -> tuple[Any, Any, Any, Any]:
    """Post-persistence act admission commit or pre-dispatch retirement on ``slot``.

    Returns ``(ok, message, ack, rejected_snapshot)``.
    """
    if slot.lifecycle == SlotLifecycle.CLOSED:
        return (
            False,
            "Slot is closed.",
            {
                "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                "reason": "slot_closed",
            },
            None,
        )
    release_still_valid = not any(
        (prior_record := slot._act_transactions.get(prior_nonce)) is not None
        and transaction_holds_admission(
            dict(prior_record), now_mono=now_mono, structural_grace=slot._ACTION_SETTLE_GRACE,
            choice_attributed_grace=slot._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
            attributed_grace=slot._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
        )
        for prior_nonce in admitted_over
    )
    pending_req = slot.pending_request
    surface_still_valid = (
        is_act_decision_current(
            slot, shim_command, deadline=decision_deadline, now_mono=now_mono, now_wall=now_wall,
        )
        and (pending_req or {}).get("id") == record.get("initial_request_id")
        and slot._action_request_signature(pending_req) == record.get("initial_request_signature")
        and slot._action_screen_signature(slot.current_game_state)
        == record.get("initial_screen_signature")
    )
    exit_error = slot._dispatch_exit_error_locked()
    updated = dict(record)
    if exit_error or not release_still_valid or not surface_still_valid:
        retire_act_record(
            updated,
            "failed",
            reason="admission_revoked_before_dispatch" if exit_error else "stale_surface",
            delivery=DELIVERY_NOT_SENT,
            error=exit_error
            or (
                "The interaction changed while the action was being "
                "accepted; inspect the current state and act again."
            ),
        )
        slot._act_transactions[nonce] = updated
        slot._evict_transactions_locked()
        return False, str(updated["error"]), build_transaction_view(updated), dict(updated)
    slot._act_transactions[nonce] = updated
    slot._evict_transactions_locked()
    slot.pending_commands.append(dict(shim_command))
    return True, "Command 'act' submitted.", build_transaction_view(updated), None


# ---------------------------------------------------------------------------
# 4. Stale transaction/command sweeps & FIFO command queue consumption leases
# ---------------------------------------------------------------------------


def decide_expired_queued_commands(pending_commands: Sequence[Mapping[str, Any]], recent_command_nonces: Mapping[str, Mapping[str, Any]], *, now_mono: float, queued_max_age: float) -> list[dict[str, Any]]:
    """Build synthetic not-applied receipts for follower commands overdue behind an unanswered head."""
    retired = []
    for index, command in enumerate(pending_commands):
        if command.get("name") in ("act", "load"):
            continue
        accepted = recent_command_nonces.get(str(command.get("nonce") or ""))
        if index == 0 and not (accepted and accepted.get("queued_behind")):
            continue
        if (
            accepted is None
            or accepted.get("dispatched")
            or accepted.get("cancelled_result")
            or now_mono - float(accepted.get("queued_at", now_mono)) < queued_max_age
        ):
            continue
        retired.append(
            {
                "type": "command_result",
                "command": command.get("name"),
                "nonce": command.get("nonce"),
                "success": False,
                "confirmed": True,
                "pending": False,
                "execution_pending": False,
                "command_retired": True,
                "reason": "queue_expired_before_dispatch",
                "delivery": DELIVERY_NOT_SENT,
                "execution_applied": False,
                "outcome_unconfirmed": False,
                "mutation_may_have_applied": False,
                "retry_safe": True,
                "error": (
                    "Command not applied: it waited too long behind an earlier command whose "
                    "result never arrived. Read state; transport recovery can retry the earlier one."
                ),
            }
        )
    return retired


def expire_stale_transactions(slot: Any, *, now_mono: float) -> Any:
    """Apply lease-unconfirmed warnings, overdue queued-act retirements, and expired follower commands."""
    snapshots = []
    overdue = []
    for nonce, record in slot._act_transactions.items():
        if record.get("transaction_state") != "accepted":
            continue
        if not record.get("dispatched"):
            deadline = record.get("decision_deadline")
            if deadline is not None and not now_mono < deadline:
                overdue.append(nonce)
            continue
        dispatched_at = float(record.get("dispatched_at", 0) or 0)
        if now_mono - dispatched_at < slot._ACTION_LEASE_TTL:
            continue
        if record.get("reason") == "shim_result_unconfirmed":
            continue
        record["reason"] = "shim_result_unconfirmed"
        touch_transaction(record)
        snapshots.append(dict(record))

    if overdue:
        overdue_set = set(overdue)
        slot.pending_commands[:] = [
            cmd for cmd in slot.pending_commands
            if not (cmd.get("name") == "act" and str(cmd.get("nonce")) in overdue_set)
        ]
        for nonce in overdue:
            target = slot._act_transactions[nonce]
            retire_act_record(
                target,
                "failed",
                reason="decision_expired_before_dispatch",
                delivery=DELIVERY_NOT_SENT,
                outcome_unconfirmed=False,
                error=(
                    "This action was not applied: the decision it targeted expired while an earlier "
                    "command was still waiting for its result. Re-read the state before acting again."
                ),
            )
            snapshots.append(dict(target))

    retired_receipts = decide_expired_queued_commands(
        slot.pending_commands, slot._recent_command_nonces, now_mono=now_mono,
        queued_max_age=slot._QUEUED_COMMAND_MAX_AGE,
    )
    slot._apply_retired_queued_commands_locked(retired_receipts)
    return snapshots


def expire_stale_head_acts(slot: Any, *, now_mono: float, now_wall: float) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    """Pop stale head ``act`` entries on ``slot`` and return retired snapshots to persist."""
    pop_count = 0
    snapshots = []
    interactions = slot._decision_interactions_locked()
    current_binding = build_decision_binding(slot)
    for queued in slot.pending_commands:
        if queued.get("name") != "act":
            break
        nonce = queued.get("nonce")
        record = slot._act_transactions.get(str(nonce or ""))
        if (
            record is not None
            and record.get("transaction_state") == "accepted"
            and record.get("reset_generation") == slot.reset_generation
            and is_act_decision_current(
                slot, queued, dispatched=bool(record.get("dispatched")), require_binding=True,
                stored_record_deadline=record.get("decision_deadline"), now_mono=now_mono,
                now_wall=now_wall, current_binding=current_binding, interactions=interactions,
            )
        ):
            break
        pop_count += 1
        if record is not None and record.get("transaction_state") == "accepted":
            retire_act_record(
                record,
                "failed",
                reason="timeline_superseded",
                outcome_unconfirmed=bool(record.get("dispatched")),
                error=(
                    "The timeline changed before this action's outcome was confirmed."
                    if record.get("dispatched")
                    else "The timeline changed before this action was dispatched."
                ),
            )
            snapshots.append(dict(record))
    if pop_count:
        del slot.pending_commands[:pop_count]
    return snapshots


def lease_head_command(slot: Any, *, now_mono: float) -> tuple[Any, Any, Any]:
    """Lease the durable head command in ``slot.pending_commands``; return ``(cmd, reserved_at, snapshot)``."""
    head = slot.pending_commands[0]
    head_nonce = head.get("nonce")
    command = dict(head)
    reserve_delay = slot._ACTION_LEASE_RESERVE_DELAY

    if command.get("name") == "act":
        act_record = slot._act_transactions.get(head_nonce)
        if act_record is None:
            slot.pending_commands.pop(0)
            return None, None, None
        next_stamp = max(now_mono, slot._last_lease_stamp + 1e-6)
        slot._last_lease_stamp = next_stamp
        if act_record.get("dispatched"):
            reserved_at = act_record.get("reserved_at")
            if reserved_at is not None and next_stamp - reserved_at < reserve_delay:
                return None, None, None
            act_record["_dispatch_previously_possible"] = True
            act_record["reserved_at"] = next_stamp
            return command, next_stamp, None
        act_record["_dispatch_previously_possible"] = False
        act_record["dispatched"] = True
        act_record["dispatched_at"] = next_stamp
        act_record["reserved_at"] = next_stamp
        touch_transaction(act_record)
        return command, next_stamp, dict(act_record)

    accepted = slot._recent_command_nonces.get(head_nonce)
    if accepted is None:
        slot.pending_commands.pop(0)
        return (None if command.get("name") == "back" else command), None, None
    if command.get("name") == "back" and accepted.get("back_identity") != (
        slot.instance_id, slot.reset_generation, slot._back_epoch,
    ):
        return None, None, None
    next_stamp = max(now_mono, slot._last_lease_stamp + 1e-6)
    slot._last_lease_stamp = next_stamp
    reserved = accepted.get("reserved_at")
    if reserved is not None and next_stamp - reserved < reserve_delay:
        return None, None, None
    accepted["_dispatch_previously_possible"] = bool(accepted.get("dispatched"))
    accepted["reserved_at"] = next_stamp
    accepted["dispatched"] = True
    if command.get("name") == "back":
        identity = accepted["back_identity"]
        if accepted.get("back_serial") is None:
            slot._back_dispatch_serial += 1
            accepted["back_serial"] = slot._back_dispatch_serial
        command = dict(command, instance_id=identity[0], reset_generation=identity[1])
    return command, None, None


def finalize_act_dispatch_locked(slot: Any, nonce: str, reserved_at: Any, *, now_mono: float, now_wall: float) -> tuple[bool, list[tuple[str, str]]]:
    """Finalize active dispatch ownership for ``nonce`` on ``slot``; return ``(ok, snapshots)``."""
    record = slot._act_transactions.get(nonce)
    if (
        slot._slot_phase != SlotLifecycle.OPEN
        or slot._generation_fence is not None
        or record is None
        or record.get("transaction_state") != "accepted"
        or record.get("reset_generation") != slot.reset_generation
        or record.get("reserved_at") != reserved_at
        or not record.get("dispatched")
        or not slot.pending_commands
        or slot.pending_commands[0].get("nonce") != nonce
        or not is_act_decision_current(
            slot, slot.pending_commands[0],
            dispatched=bool(record.get("_dispatch_previously_possible")),
            require_binding=True, stored_record_deadline=record.get("decision_deadline"),
            now_mono=now_mono, now_wall=now_wall,
        )
    ):
        return False, []

    snapshots = []
    for prior in slot._act_transactions.values():
        if (
            prior.get("action_id", 0) < record.get("action_id", 0)
            and prior.get("transaction_state") in {"accepted", "applied"}
        ):
            prior["settled_by"] = (
                "superseded_after_idle"
                if prior.get("gate_released") or prior.get("gate_released_at")
                else "superseded_by_next_act"
            )
            slot._settle_transaction_locked(prior)
            snapshots.append(dict(prior))
    slot._mark_settled_locked(None)
    slot._active_action_nonce = nonce
    return True, snapshots
