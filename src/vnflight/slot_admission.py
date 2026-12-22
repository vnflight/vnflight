"""Zero-callback BridgeSlot admission, command-replay, queue-lease & settle-observation kernel.

Follows the strict "decide, then apply once" architecture: every helper here is
a pure, deterministic function over immutable/copied values and explicit clocks
with zero callbacks, zero locks, and zero disk/network I/O. ``GameState`` calls
a decision function under its lock, applies the returned frozen decision value
once, and performs any required durability writes off-lock.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence, Set as AbstractSet
import copy
from dataclasses import dataclass, field
import hashlib
import json
import re
import secrets
from typing import Any

from .action_outcome import (
    DELIVERY_NOT_SENT,
    load_superseded_result,
)
from .action_surface import (
    actionable_request_signature,
    actionable_request_surface,
    actionable_screen_signature,
    decision_surface_rows,
    drag_request_endpoints,
    enabled_button_content,
    enabled_button_content_signature,
    has_new_actionable_button,
    has_new_actionable_choice_button,
    is_interaction_successor,
    line_awaits_click,
    project_presented_actionable_items,
    request_decision_id,
)
from .admission_outcome import (
    AdmissionOutcome,
    ApplicationEvidence,
    SlotLifecycle,
)
from .decision import (
    BINDING_FIELDS,
    DecisionRef,
    decision_still_valid,
)
from .reservations import Busy, ReservationError
from .save_names import load_retry_args
from .slot_transactions import (
    ACTION_EVENT_TYPES,
    ACTION_OUTCOME_EVENT_TYPES,
    ACTION_TRAILING_EVENT_TYPES,
    SUPERSEDING_COMMANDS,
    act_receipt_mode,
    admission_hold_expiry,
    bridge_expiry_deadline,
    build_transaction_view,
    check_post_settle_attribution,
    command_replay_args,
    command_replay_signature,
    retire_act_record,
    revoke_released_admission_record,
    sanitize_act_invocation,
    touch_transaction,
    transaction_holds_admission,
)


_FINGERPRINT_HEX64_RE = re.compile(r"[0-9a-f]{64}")
ADMISSION_DEADLINE_UNSET = object()


def blocked_mutation_error(slot_lifecycle: Any) -> Exception | None:
    """Return the admission exception for a mutation when the slot is not ``OPEN``."""
    if slot_lifecycle in (SlotLifecycle.CLOSED, SlotLifecycle.FAULTED):
        reason = AdmissionOutcome.blocked(
            "mutation",
            evidence=ApplicationEvidence.REFUSED,
            lifecycle=slot_lifecycle,
        ).reason
        return ReservationError(409, reason)
    if slot_lifecycle != SlotLifecycle.OPEN:
        return Busy(not_applied=True)
    return None


# ---------------------------------------------------------------------------
# 1. Transaction event attribution, command supersession & settle observation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TransactionEventDecision:
    attributed_nonce: str | None = None
    gate_revoked: bool = False
    ignored_reason: str | None = None
    stamped_action_id: Any = None
    updated_record: dict[str, Any] | None = None
    appended_event: dict[str, Any] | None = None
    post_settle_window: tuple[str | None, float | None, int] | None = None


def decide_transaction_event(
    event: Mapping[str, Any],
    *,
    act_transactions: Mapping[str, Mapping[str, Any]],
    active_action_nonce: str | None,
    last_settled_nonce: str | None,
    last_settled_at: float | None,
    post_settle_events: int,
    post_settle_max_events: int,
    post_settle_grace: float,
    current_generation: int,
    now_mono: float,
    receipt_mode: Any = False,
    action_event_types: AbstractSet[str] = ACTION_EVENT_TYPES,
    trailing_event_types: AbstractSet[str] = ACTION_TRAILING_EVENT_TYPES,
    outcome_event_types: AbstractSet[str] = ACTION_OUTCOME_EVENT_TYPES,
    copy_events: bool = True,
) -> TransactionEventDecision:
    """Decide whether *event* belongs to an act transaction and compute its updated record."""
    event_type = event.get("type")
    if event_type not in action_event_types or event.get("late_delivery"):
        return TransactionEventDecision()
    if event_type == "screen_content" and not event.get("passive_overlay_snapshot"):
        return TransactionEventDecision()

    new_window: tuple[str | None, float | None, int] | None = None
    effective_last_settled = last_settled_nonce
    if event_type == "command_result":
        if event.get("command") != "act":
            return TransactionEventDecision()
        nonce = event.get("nonce")
    else:
        nonce = active_action_nonce
        if nonce is None and event_type in trailing_event_types:
            attr_nonce, next_nonce, next_at, next_count = check_post_settle_attribution(
                last_settled_nonce,
                last_settled_at,
                post_settle_events,
                now_mono=now_mono,
                max_events=post_settle_max_events,
                grace=post_settle_grace,
            )
            new_window = (next_nonce, next_at, next_count)
            effective_last_settled = next_nonce
            nonce = attr_nonce

    raw_record = act_transactions.get(nonce or "")
    if not raw_record or raw_record.get("transaction_state") in {"failed", "rejected"}:
        return TransactionEventDecision(post_settle_window=new_window)

    receipt = event_type == "command_result" and event.get("command") == "act"
    if receipt and not raw_record.get("dispatched"):
        return TransactionEventDecision(
            ignored_reason="act_not_dispatched",
            post_settle_window=new_window,
        )
    resolved_mode = (
        (
            act_receipt_mode(
                dict(raw_record),
                dict(event),
                retired_instance=False,
                current_generation=current_generation,
            )
            if receipt
            else None
        )
        if receipt_mode is False
        else receipt_mode
    )
    if receipt and resolved_mode != "live":
        return TransactionEventDecision(
            ignored_reason="act_result_already_recorded",
            post_settle_window=new_window,
        )
    if raw_record.get("compacted"):
        return TransactionEventDecision(post_settle_window=new_window)
    if (
        not receipt
        and raw_record.get("transaction_state") == "settled"
        and nonce != effective_last_settled
    ):
        return TransactionEventDecision(post_settle_window=new_window)

    updated = dict(raw_record)
    action_id = updated["action_id"]
    stamped_event = dict(event)
    stamped_event["action_id"] = action_id
    if copy_events:
        updated["events"] = [*updated.get("events", ()), stamped_event]
    else:
        updated.pop("events", None)
    gate_revoked = revoke_released_admission_record(updated, now_mono=now_mono)
    updated["last_event_at"] = now_mono
    if event_type in outcome_event_types:
        if (
            not updated.get("settle_observed")
            and updated.get("transaction_state") == "applied"
            and updated.get("operation") != "drag"
        ):
            updated["settle_observed"] = True
            updated["settle_observed_by"] = "attributed_state_change"
            updated.setdefault("settle_observed_first_at", now_mono)
        if updated.get("settle_observed"):
            updated["settle_observed_at"] = now_mono
    return TransactionEventDecision(
        attributed_nonce=str(nonce),
        gate_revoked=gate_revoked,
        stamped_action_id=action_id,
        updated_record=updated,
        appended_event=stamped_event,
        post_settle_window=new_window,
    )


@dataclass(frozen=True)
class SupersedeCommandDecision:
    clear_settled_window: bool = False
    settle_record: dict[str, Any] | None = None


def decide_supersede_for_command(
    event: Mapping[str, Any],
    active_record: Mapping[str, Any] | None,
    *,
    superseding_commands: AbstractSet[str] = SUPERSEDING_COMMANDS,
) -> SupersedeCommandDecision:
    """Decide whether a generic command receipt terminates prior-act attribution."""
    if (
        event.get("type") != "command_result"
        or event.get("command") in (None, "act")
        or event.get("success") is not True
        or (
            event.get("command") not in superseding_commands
            and event.get("causal_boundary") is not True
        )
    ):
        return SupersedeCommandDecision()
    if active_record is None or active_record.get("transaction_state") != "applied":
        return SupersedeCommandDecision(clear_settled_window=True)
    updated = dict(active_record)
    updated["settled_by"] = "superseded_by_command"
    updated["superseding_command"] = str(event.get("command"))
    return SupersedeCommandDecision(clear_settled_window=True, settle_record=updated)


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


def withdraw_held_line_record(
    record: Mapping[str, Any] | None,
    screen: Mapping[str, Any] | None,
    *,
    now_mono: float,
) -> dict[str, Any] | None:
    """Return an updated copy of *record* if *screen* proves the game left a held line."""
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
        return None
    updated = dict(record)
    for key in ("settled_by", "settled_screen", "held_line_frame"):
        updated.pop(key, None)
    updated["settle_observed_by"] = "attributed_state_change"
    updated["settle_observed_at"] = now_mono
    return updated


@dataclass(frozen=True)
class SettleObservationDecision:
    matched: bool = False
    record: dict[str, Any] | None = None
    record_updated: bool = False


def decide_settle_observation(
    record: Mapping[str, Any] | None,
    *,
    pending: Mapping[str, Any] | None = None,
    slot_pending_request: Mapping[str, Any] | None = None,
    ended: bool = False,
    screen: Mapping[str, Any] | None = None,
    screen_signature: str | None = None,
    pending_content_signature: str | None = None,
    choice_content_signature: str | None = None,
    now_mono: float,
) -> SettleObservationDecision:
    """Pure settle-boundary evaluation for an active act transaction."""
    if not record or record.get("operation") == "drag":
        return SettleObservationDecision()
    if not ended and record.get("transaction_state") != "applied":
        return SettleObservationDecision()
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
            return SettleObservationDecision()

    withdrawn = withdraw_held_line_record(record, screen, now_mono=now_mono)
    updated = withdrawn if withdrawn is not None else dict(record)
    was_withdrawn = withdrawn is not None

    if not ended and not pending and (screen or {}).get("_auto_advancing"):
        return SettleObservationDecision(
            matched=False,
            record=updated if was_withdrawn else None,
            record_updated=was_withdrawn,
        )

    effective_pending = pending
    pending_id = (effective_pending or {}).get("id")
    pending_boundary = bool(pending_id and pending_id != updated.get("initial_request_id"))
    screen_boundary = bool(
        screen is not None and screen_signature != updated.get("initial_screen_signature")
    )

    interaction_type = updated.get("interaction_type")
    choice_resolution = (
        interaction_type == "choice"
        if interaction_type
        else updated.get("resolved_as") == "choice"
    )
    custom_screen_choice = bool(choice_resolution and updated.get("resolved_as") == "button")
    rendered_successor = bool(
        choice_resolution
        and screen is not None
        and render_floor is not None
        and slot_pending_request
        and slot_pending_request.get("type") == "choice_request"
        and slot_pending_request.get("id")
        and slot_pending_request["id"] != updated.get("initial_request_id")
        and screen.get("choice_request_id") == slot_pending_request["id"]
    )
    if rendered_successor:
        effective_pending = slot_pending_request
        pending_boundary = True
        updated["settled_by"] = "choice_request_successor"
    if choice_resolution and pending_boundary and not rendered_successor:
        if (
            pending_content_signature
            and pending_content_signature == updated.get("initial_request_content_signature")
        ):
            pending_boundary = False

    screen_dict = dict(screen) if isinstance(screen, Mapping) else None
    if choice_resolution and not (pending_boundary or ended):
        initial_choice_content = updated.get("initial_screen_choice_content_signature")
        ui_return = bool(
            custom_screen_choice
            and updated.get("wait_after_action") is not True
            and updated.get("story_entry") is not True
            and updated.get("click_executed") is True
        )
        completed_ui_return = bool(
            ui_return
            and screen_boundary
            and updated.get("click_render_floor") is not None
            and has_new_actionable_button(
                screen_dict,
                updated.get("initial_button_content_signature"),
            )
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
            updated.get("resolved_as") == "choice"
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
                    screen_dict,
                    updated.get("initial_screen_signature"),
                    updated.get("initial_request_signature"),
                )
            )
        )
        if completed_native_choice:
            updated["settled_by"] = "native_choice_screen_successor"
        if not (completed_ui_return or completed_story_choice or completed_native_choice):
            screen_boundary = False

    if (
        not (pending_boundary or ended)
        and (not screen_boundary or not updated.get("settled_by"))
        and updated.get("click_render_floor") is not None
        and is_interaction_successor(updated.get("initial_interaction_serial"), screen_dict)
    ):
        screen_boundary = True
        updated["settled_by"] = "interaction_successor"

    if not (pending_boundary or screen_boundary or ended) and held_line_successor(updated, screen_dict):
        screen_boundary = True
        updated["settled_by"] = "held_line_successor"

    if not (pending_boundary or screen_boundary or ended):
        return SettleObservationDecision(
            matched=False,
            record=updated if was_withdrawn else None,
            record_updated=was_withdrawn,
        )

    updated.pop("held_line_frame", None)
    if updated.get("settled_by") == "held_line_successor" and screen_dict is not None:
        updated["held_line_frame"] = (
            screen_dict.get("interaction_serial"),
            screen_dict.get("_source_seq"),
        )
    if (
        not updated.get("settle_observed")
        or updated.get("settle_observed_by") == "attributed_state_change"
    ):
        updated["settle_observed"] = True
        updated["settle_observed_at"] = now_mono
        updated.setdefault("settle_observed_first_at", updated["settle_observed_at"])
        updated.pop("settle_observed_by", None)
    if effective_pending is not None:
        updated["settled_pending"] = dict(effective_pending)
    if screen_dict is not None:
        updated["settled_screen"] = screen_dict
    if ended:
        updated["ended"] = True
    touch_transaction(updated)
    return SettleObservationDecision(matched=True, record=updated, record_updated=True)


# ---------------------------------------------------------------------------
# 2. Generic command submission, replay window, trimming & observation
# ---------------------------------------------------------------------------


def command_replay_window_matches(
    command: Mapping[str, Any],
    *,
    instance_id: str | None,
    reset_generation: int,
    replay_floor: int,
    replay_epoch: int,
) -> bool:
    """Whether *command*'s replay epoch falls within the unbroken admission window."""
    return (
        command.get("instance_id") == instance_id
        and type(command.get("reset_generation")) is int
        and command["reset_generation"] == reset_generation
        and type(command.get("command_replay_epoch")) is int
        and replay_floor <= command["command_replay_epoch"] <= replay_epoch
    )


@dataclass(frozen=True)
class CommandAdmissionDecision:
    ok: bool
    message: str
    ack_updates: dict[str, Any] = field(default_factory=dict)
    raise_error: Exception | None = None
    touch_prior_nonce: str | None = None
    enqueue_command: dict[str, Any] | None = None
    new_nonce_record: tuple[str, dict[str, Any]] | None = None
    next_replay_epoch: int | None = None


def _reject_load_decision(
    reason: str,
    message: str,
    nonce: Any,
    *,
    touch_prior_nonce: str | None = None,
    extra_ack: Mapping[str, Any] | None = None,
) -> CommandAdmissionDecision:
    ack: dict[str, Any] = {
        "reason": reason,
        "command_nonce": nonce,
        "retry_safe": False,
        "delivery": DELIVERY_NOT_SENT,
        "accepted": False,
    }
    if reason != "load_already_applied":
        ack["execution_applied"] = False
    if extra_ack:
        ack.update(extra_ack)
    return CommandAdmissionDecision(
        ok=False,
        message=message,
        ack_updates=ack,
        touch_prior_nonce=touch_prior_nonce,
    )


def _reject_superseded_load_decision(
    nonce: str,
    restoration_invalidations: Sequence[Mapping[str, Any]],
    *,
    touch_prior_nonce: str | None = None,
) -> CommandAdmissionDecision:
    result = load_superseded_result(nonce, restoration_invalidations)
    ack = {
        key: result[key]
        for key in (
            "reason",
            "command_nonce",
            "retry_safe",
            "mutation_may_have_applied",
            "outcome_unconfirmed",
            "delivery",
            "execution_applied",
        )
        if key in result
    }
    return CommandAdmissionDecision(
        ok=False,
        message=result["error"],
        ack_updates=ack,
        touch_prior_nonce=touch_prior_nonce,
    )


def decide_command_submission(
    raw_command: Mapping[str, Any],
    *,
    nonce_conflict: bool,
    prior_record: Mapping[str, Any] | None,
    has_retained_result: bool,
    instance_id: str | None,
    reset_generation: int,
    back_epoch: int,
    replay_floor: int,
    replay_epoch: int,
    slot_lifecycle: Any,
    slot_phase: Any,
    has_generation_fence: bool,
    stream_closed: bool,
    stream_closed_message: str,
    restoration_pending: bool,
    active_restoration_nonce: str | None,
    restoration_invalidations: Sequence[Mapping[str, Any]],
    load_applied_nonces: AbstractSet[str],
    pending_command_names: Sequence[str],
    max_pending_commands: int,
    event_counter: int,
    now_mono: float,
    generated_nonce: str | None = None,
) -> CommandAdmissionDecision:
    """Decide admission, deduplication, or refusal for a generic ``/command`` request."""
    if "nonce" in raw_command and (
        not isinstance(raw_command["nonce"], str) or not raw_command["nonce"].strip()
    ):
        return CommandAdmissionDecision(
            ok=False,
            message="Command nonce must be a nonempty string when supplied.",
            ack_updates={
                "reason": "invalid_command_nonce",
                "accepted": False,
                "delivery": DELIVERY_NOT_SENT,
                "execution_applied": False,
            },
        )
    cmd_name = raw_command.get("name", "")
    if not isinstance(cmd_name, str) or not cmd_name:
        return CommandAdmissionDecision(
            ok=False,
            message="Missing 'name' field in command.",
        )
    if cmd_name == "act":
        return CommandAdmissionDecision(
            ok=False,
            message="Act requires transactional submission with a nonce and reset_generation.",
        )
    if cmd_name == "back" and (
        not isinstance(raw_command.get("nonce"), str) or not raw_command["nonce"]
    ):
        return CommandAdmissionDecision(
            ok=False,
            message="Back requires a command nonce.",
        )

    command = dict(raw_command)
    if cmd_name not in {"load", "back"} and not command.get("nonce"):
        command["nonce"] = generated_nonce or secrets.token_hex(16)

    if cmd_name == "load":
        if not isinstance(command.get("nonce"), str) or not command["nonce"]:
            return _reject_load_decision(
                "missing_nonce", "Load requires a command nonce.", command.get("nonce")
            )
        if not isinstance(command.get("instance_id"), str) or not command["instance_id"]:
            return _reject_load_decision(
                "missing_instance",
                "Load requires a game instance identity.",
                command.get("nonce"),
            )
        if type(command.get("reset_generation")) is not int:
            return _reject_load_decision(
                "missing_generation",
                "Load requires an integer reset generation.",
                command.get("nonce"),
            )

    nonce = command.get("nonce")
    if nonce:
        if nonce_conflict:
            return CommandAdmissionDecision(
                ok=False,
                message="Command nonce was already used for an action transaction.",
                ack_updates={
                    "reason": "nonce_family_mismatch",
                    "command_nonce": nonce,
                    "retry_safe": False,
                    "delivery": DELIVERY_NOT_SENT,
                    "execution_applied": False,
                    "accepted": False,
                },
            )
        if prior_record is not None:
            if cmd_name == "back" and prior_record.get("back_identity") != (
                instance_id,
                reset_generation,
                back_epoch,
            ):
                return CommandAdmissionDecision(
                    ok=False,
                    message="Back command belongs to a superseded game timeline.",
                    ack_updates={
                        "reason": "back_timeline_superseded",
                        "command_nonce": nonce,
                        "accepted": False,
                        "retry_safe": False,
                        "outcome_unconfirmed": True,
                        "mutation_may_have_applied": True,
                    },
                    touch_prior_nonce=nonce,
                )
            signature = command_replay_signature(command)
            if signature != prior_record.get("signature"):
                if cmd_name == "load":
                    return _reject_load_decision(
                        "load_retry_payload_mismatch",
                        "Load nonce was already used for another command or argument set.",
                        nonce,
                        touch_prior_nonce=nonce,
                    )
                return CommandAdmissionDecision(
                    ok=False,
                    message="Command nonce was already used for a different command or argument set.",
                    ack_updates={
                        "reason": "command_retry_payload_mismatch",
                        "command_nonce": nonce,
                        "accepted": False,
                        "retry_safe": False,
                        "outcome_unconfirmed": True,
                        "mutation_may_have_applied": True,
                    },
                    touch_prior_nonce=nonce,
                )
            if prior_record.get("cancelled_result"):
                if cmd_name == "load":
                    cancelled = prior_record["cancelled_result"]
                    extra = {
                        key: cancelled[key]
                        for key in (
                            "retry_safe",
                            "mutation_may_have_applied",
                            "outcome_unconfirmed",
                            "delivery",
                            "execution_applied",
                        )
                        if key in cancelled
                    }
                    return _reject_load_decision(
                        "load_superseded_before_dispatch"
                        if cancelled.get("delivery") == DELIVERY_NOT_SENT
                        else "load_superseded",
                        cancelled["error"],
                        nonce,
                        touch_prior_nonce=nonce,
                        extra_ack=extra,
                    )
                prior_ok, prior_msg = prior_record["result"]
                return CommandAdmissionDecision(
                    ok=bool(prior_ok),
                    message=str(prior_msg),
                    touch_prior_nonce=nonce,
                )

            prior_ok, prior_msg = prior_record["result"]
            ack_prior: dict[str, Any] = {}
            if cmd_name == "load":
                ack_prior["start_seq"] = prior_record.get("start_seq")
                if (
                    not has_generation_fence
                    and slot_phase == SlotLifecycle.OPEN
                    and any(rec.get("command_nonce") == nonce for rec in restoration_invalidations)
                ):
                    dec = _reject_superseded_load_decision(
                        nonce,
                        restoration_invalidations,
                        touch_prior_nonce=nonce,
                    )
                    return CommandAdmissionDecision(
                        ok=dec.ok,
                        message=dec.message,
                        ack_updates={**ack_prior, **dec.ack_updates},
                        touch_prior_nonce=nonce,
                    )
            return CommandAdmissionDecision(
                ok=bool(prior_ok),
                message=str(prior_msg),
                ack_updates=ack_prior,
                touch_prior_nonce=nonce,
            )

    if "command_replay_epoch" in command and not command_replay_window_matches(
        command,
        instance_id=instance_id,
        reset_generation=reset_generation,
        replay_floor=replay_floor,
        replay_epoch=replay_epoch,
    ):
        return CommandAdmissionDecision(
            ok=False,
            message="Original command replay window expired; inspect state before deciding what to do next.",
            ack_updates={
                "reason": "command_replay_window_expired",
                "command_nonce": nonce,
                "outcome_unconfirmed": True,
                "mutation_may_have_applied": True,
                "confirmed": False,
                "pending": False,
                "retry_safe": False,
            },
        )
    if slot_lifecycle == SlotLifecycle.CLOSED:
        return CommandAdmissionDecision(
            ok=False,
            message="Slot is closed.",
            ack_updates={
                "reason": "slot_closed",
                "accepted": False,
                "retry_safe": False,
                "delivery": DELIVERY_NOT_SENT,
                "execution_applied": False,
            },
        )
    blocked_err = blocked_mutation_error(slot_lifecycle)
    if blocked_err is not None:
        return CommandAdmissionDecision(ok=False, message="", raise_error=blocked_err)
    if stream_closed:
        return CommandAdmissionDecision(
            ok=False,
            message=stream_closed_message,
            ack_updates={
                "reason": "stream_closed",
                "accepted": False,
                "retry_safe": False,
                "delivery": DELIVERY_NOT_SENT,
                "execution_applied": False,
                "mutation_may_have_applied": False,
            },
        )
    if cmd_name in {"input", "advance", "choose"} and restoration_pending:
        return CommandAdmissionDecision(
            ok=False,
            message="Loaded presentation is not ready.",
            ack_updates={
                "reason": "load_presentation_pending",
                "accepted": False,
                "retry_safe": True,
                "delivery": DELIVERY_NOT_SENT,
                "execution_applied": False,
            },
        )
    if cmd_name == "load":
        if command["instance_id"] != instance_id:
            return _reject_load_decision(
                "stale_game_instance",
                "Game instance changed before load submission.",
                nonce,
            )
        if command["reset_generation"] != reset_generation:
            return _reject_load_decision(
                "stale_generation",
                "Game timeline changed before load submission.",
                nonce,
            )
        if any(rec.get("command_nonce") == nonce for rec in restoration_invalidations):
            return _reject_superseded_load_decision(nonce, restoration_invalidations)
        if nonce in load_applied_nonces or active_restoration_nonce == nonce:
            return _reject_load_decision(
                "load_already_applied",
                "Load has retained execution evidence; observe the existing restoration.",
                nonce,
            )
    if has_retained_result:
        return CommandAdmissionDecision(
            ok=False,
            message=(
                "Command retry payload cannot be verified because its command "
                "identity is no longer retained. Inspect state before a new command."
            ),
            ack_updates={
                "reason": "command_retry_identity_unavailable",
                "command_nonce": nonce,
                "retry_safe": False,
                "outcome_unconfirmed": True,
                "mutation_may_have_applied": True,
            },
        )
    if len(pending_command_names) >= max_pending_commands:
        return CommandAdmissionDecision(
            ok=False,
            message=(
                "Command queue is full ({} pending: {}). The game is not "
                "consuming commands; retry once it catches up.".format(
                    len(pending_command_names), ", ".join(pending_command_names)
                )
            ),
            ack_updates={
                "reason": "queue_full",
                "accepted": False,
                "retry_safe": True,
                "delivery": DELIVERY_NOT_SENT,
                "execution_applied": False,
            },
        )

    result_msg = f"Command '{cmd_name}' submitted."
    result_pair = (True, result_msg)
    if not nonce:
        return CommandAdmissionDecision(
            ok=True,
            message=result_msg,
            enqueue_command=command,
        )

    next_epoch = replay_epoch + 1
    nonce_record: dict[str, Any] = {
        "signature": command_replay_signature(command),
        "result": result_pair,
        "dispatched": False,
        "admission": next_epoch,
        "queued_at": now_mono,
        "queued_behind": len(pending_command_names) >= 1,
    }
    ack_new: dict[str, Any] = {}
    if cmd_name == "load":
        identity = load_retry_args(command.get("args"))
        if "slot" in identity:
            identity["requested_slot"] = identity["slot"]
        elif identity:
            identity["load_latest"] = True
        nonce_record.update(start_seq=event_counter, load_identity=identity)
        ack_new["start_seq"] = event_counter
    if cmd_name == "back":
        nonce_record["back_identity"] = (instance_id, reset_generation, back_epoch)
    return CommandAdmissionDecision(
        ok=True,
        message=result_msg,
        ack_updates=ack_new,
        enqueue_command=command,
        new_nonce_record=(nonce, nonce_record),
        next_replay_epoch=next_epoch,
    )


def trim_command_admissions(
    recent_nonces: OrderedDict[str, dict[str, Any]],
    *,
    max_nonces: int,
    max_result_nonces: int,
    pending_nonces: AbstractSet[str | None],
    delivered_nonces: AbstractSet[str],
    replay_floor: int,
    replay_epoch: int,
) -> tuple[list[str], int]:
    """Compute nonces to evict from ``recent_nonces`` and the updated ``replay_floor``."""
    if len(recent_nonces) <= max_nonces:
        return [], replay_floor
    pinned = set(pending_nonces)
    pinned.update(delivered_nonces)
    pending_loads = [
        key
        for key, record in recent_nonces.items()
        if record.get("execution_pending") and "load_identity" in record
    ]
    pinned.update(pending_loads[-max_result_nonces:])
    evicted: list[str] = []
    new_floor = replay_floor
    remaining = len(recent_nonces)
    for key, record in recent_nonces.items():
        if remaining <= max_nonces:
            break
        if key not in pinned:
            evicted.append(key)
            remaining -= 1
            new_floor = max(new_floor, record.get("admission", replay_epoch))
    return evicted, new_floor


@dataclass(frozen=True)
class CommandObservationDecision:
    ok: bool
    message: str
    ack: dict[str, Any]
    attach_receipt_view: bool = False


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
            - {
                "name",
                "nonce",
                "args",
                "instance_id",
                "reset_generation",
                "command_replay_epoch",
            }
        )
        or ("args" in command and not isinstance(command["args"], dict))
    )


def decide_command_observation(
    command: Mapping[str, Any],
    *,
    nonce_conflict: bool,
    prior: Mapping[str, Any] | None,
    receipt: Mapping[str, Any] | None,
    rewind_landing: Mapping[str, Any] | None,
    restoration: Mapping[str, Any] | None,
    load_applied_nonces: AbstractSet[str],
    pending_command_nonces: AbstractSet[str],
    instance_id: str | None,
    reset_generation: int,
    replay_floor: int,
    replay_epoch: int,
) -> CommandObservationDecision:
    """Pure read-only outcome observation for a generic command nonce."""
    name = str(command["name"])
    nonce = str(command["nonce"])

    def unknown(reason: str) -> CommandObservationDecision:
        return CommandObservationDecision(
            ok=False,
            message=(
                "The original command outcome cannot be verified. "
                "It will not execute again; inspect state before deciding what to do next."
            ),
            ack={
                "reason": reason,
                "command_nonce": nonce,
                "outcome_unconfirmed": True,
                "mutation_may_have_applied": True,
                "confirmed": False,
                "pending": False,
                "retry_safe": False,
                "submission_attempted": False,
            },
        )

    if nonce_conflict:
        return CommandObservationDecision(
            ok=False,
            message="Command nonce was already used for an action transaction.",
            ack={
                "reason": "nonce_family_mismatch",
                "command_nonce": nonce,
                "retry_safe": False,
            },
        )

    load_identity: dict[str, Any] = {}
    if prior is not None:
        accepted = json.loads(prior["signature"])
        if accepted.get("name") != name or (
            "args" in command
            and json.dumps(
                accepted.get("args") or {},
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
            != json.dumps(
                command_replay_args(name, command["args"]),
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
        ):
            return CommandObservationDecision(
                ok=False,
                message="Command nonce was already used for a different command or argument set.",
                ack={
                    "reason": "command_retry_payload_mismatch",
                    "command_nonce": nonce,
                    "retry_safe": False,
                },
            )
        if name == "load":
            load_identity = {
                "command_args": accepted.get("args") or {},
                "instance_id": accepted.get("instance_id"),
                "start_generation": accepted.get("reset_generation"),
                "start_seq": prior.get("start_seq"),
            }
    elif receipt is None and "command_replay_epoch" in command:
        if command_replay_window_matches(
            command,
            instance_id=instance_id,
            reset_generation=reset_generation,
            replay_floor=replay_floor,
            replay_epoch=replay_epoch,
        ):
            return CommandObservationDecision(
                ok=False,
                message="Command was not received; resend the original envelope with the same nonce.",
                ack={
                    "reason": "command_not_received",
                    "command_nonce": nonce,
                    "accepted": False,
                    "mutation_may_have_applied": False,
                    "outcome_unconfirmed": False,
                    "confirmed": True,
                    "pending": False,
                    "retry_safe": True,
                    "submission_attempted": False,
                },
            )
        return unknown("command_replay_window_expired")
    elif "args" in command:
        return unknown(
            "save_retry_identity_unavailable"
            if name == "save"
            else "command_retry_identity_unavailable"
        )

    if isinstance(receipt, Mapping):
        if receipt.get("command") != name:
            return CommandObservationDecision(
                ok=False,
                message="Command nonce was already used for a different command or argument set.",
                ack={
                    "reason": "command_retry_payload_mismatch",
                    "command_nonce": nonce,
                    "retry_safe": False,
                },
            )
        landing = rewind_landing if name == "rewind" else None
        ack_ret: dict[str, Any] = {**load_identity}
        if landing is not None:
            ack_ret["rewind_landing"] = copy.deepcopy(dict(landing))
        return CommandObservationDecision(
            ok=True,
            message="Retained command result.",
            ack=ack_ret,
            attach_receipt_view=True,
        )

    load_in_flight = name == "load" and (
        bool(prior and prior.get("execution_pending"))
        or bool(
            restoration
            and restoration.get("command_nonce") == nonce
            and not (restoration.get("ready") and restoration.get("applied"))
        )
        or nonce in load_applied_nonces
    )
    if load_in_flight or (prior is not None and nonce in pending_command_nonces):
        return CommandObservationDecision(
            ok=True,
            message="Original command is still pending.",
            ack={"command_nonce": nonce, "pending": True, **load_identity},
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
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8", "backslashreplace")
    ).hexdigest()


def build_decision_binding(
    *,
    current_game_state: Mapping[str, Any] | None,
    pending_request: Mapping[str, Any] | None,
    instance_id: str | None,
    reset_generation: int,
    back_epoch: int,
    shim_timeline_serial: int | None,
    shim_instance: str | None,
    shim_interaction_owner: Any,
    target_occurrences: Mapping[str, Any],
    actionable_item_fields: AbstractSet[str],
    request_target_fields: AbstractSet[str],
) -> dict[str, Any]:
    """Build the canonical decision binding dictionary for the current slot surface."""
    fields = actionable_item_fields - BINDING_FIELDS
    gs_dict = dict(current_game_state) if isinstance(current_game_state, Mapping) else None
    req_dict = dict(pending_request) if isinstance(pending_request, Mapping) else None

    def presented(value: Any) -> list[Any]:
        return project_presented_actionable_items(
            value,
            item_fields=fields,
            interactions=(gs_dict or {}).get("interactions"),
        )

    def request_surface(request: dict[str, Any] | None) -> dict[str, Any]:
        def presented_request(value: Any) -> list[Any]:
            return project_presented_actionable_items(
                value,
                item_fields=fields,
                interactions=(request or {}).get("interactions"),
            )

        return actionable_request_surface(
            request,
            item_fields=fields,
            target_fields=request_target_fields,
            project_items=presented_request,
        )

    presentation = "{}\x1f{}".format(
        actionable_screen_signature(
            gs_dict,
            item_fields=fields,
            project_items=presented,
        ),
        actionable_request_signature(
            req_dict,
            item_fields=fields,
            target_fields=request_target_fields,
            project_request=request_surface,
        ),
    )
    return {
        "instance_id": instance_id,
        "reset_generation": reset_generation,
        "epoch": back_epoch,
        "request_id": request_decision_id(req_dict),
        "timeline_serial": shim_timeline_serial,
        "shim_instance": shim_instance,
        "interaction_owner": shim_interaction_owner,
        "target_occurrences": dict(target_occurrences),
        "surface": hashlib.sha256(
            presentation.encode("utf-8", "backslashreplace")
        ).hexdigest(),
        "surface_rows": decision_surface_rows(
            gs_dict,
            request_surface(req_dict) if req_dict else {},
            presented,
        ),
    }


def is_act_decision_current(
    command: Mapping[str, Any],
    *,
    dispatched: bool = False,
    require_binding: bool = False,
    deadline: Any = ADMISSION_DEADLINE_UNSET,
    stored_record_deadline: float | None = None,
    now_mono: float,
    now_wall: float,
    current_game_state: Mapping[str, Any] | None,
    pending_request: Mapping[str, Any] | None,
    interactions: Sequence[Mapping[str, Any]],
    current_binding: Mapping[str, Any] | None,
) -> bool:
    """Check whether *command*'s target decision binding and deadline remain valid."""
    args = command.get("args") or {}
    binding = args.get("decision")
    if not dispatched:
        effective_deadline = (
            (
                stored_record_deadline
                if stored_record_deadline is not None
                else bridge_expiry_deadline(
                    command.get("decision_expires_at"),
                    now_mono=now_mono,
                    now_wall=now_wall,
                )
            )
            if deadline is ADMISSION_DEADLINE_UNSET
            else deadline
        )
        if effective_deadline is not None and not now_mono < effective_deadline:
            return False
    if (
        not dispatched
        and args.get("index") is not None
        and "id" not in args
        and (current_game_state or {}).get("ended_choice_request_id")
        and not pending_request
        and not interactions
    ):
        return False
    if binding is None:
        return not require_binding and args.get("operation") != "drag"
    if args.get("operation") == "drag" and not dispatched:
        if drag_request_endpoints(dict(args), list(interactions)) is None:
            return False
    targets = (
        ("expected_interaction", "expected_target_interaction")
        if args.get("operation") == "drag"
        else ("expected_interaction",)
    )
    current_dict = dict(current_binding) if current_binding is not None else {}
    interaction_list = list(interactions)
    return all(
        decision_still_valid(
            DecisionRef.from_binding(
                binding,
                target=args.get(target),
                numbered=args.get("decision_kind") == "numbered",
            ),
            current_dict,
            interactions=interaction_list,
            dispatched=dispatched,
        )
        for target in targets
    )


@dataclass(frozen=True)
class ActEnvelopePreparation:
    valid: bool
    error_message: str = ""
    rejection_ack: dict[str, Any] | None = None
    fingerprint: str | None = None
    invocation: dict[str, Any] | None = None
    shim_command: dict[str, Any] | None = None
    payload_signature: str = ""


def prepare_act_envelope(command: Mapping[str, Any], nonce: str) -> ActEnvelopePreparation:
    """Validate an incoming act command envelope before acquiring slot locks."""
    fingerprint = command.get("request_fingerprint")
    if fingerprint is not None and (
        not isinstance(fingerprint, str) or _FINGERPRINT_HEX64_RE.fullmatch(fingerprint) is None
    ):
        return ActEnvelopePreparation(
            valid=False,
            error_message="Invalid original action request fingerprint.",
            rejection_ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "invalid_payload",
            },
        )
    invocation = sanitize_act_invocation(command.get("_invocation"))
    shim_command = dict(command, args=dict(command.get("args") or {}))
    shim_command.pop("_invocation", None)
    return ActEnvelopePreparation(
        valid=True,
        fingerprint=fingerprint,
        invocation=invocation,
        shim_command=shim_command,
        payload_signature=act_payload_signature(shim_command),
    )


@dataclass(frozen=True)
class ActAdmissionDecision:
    outcome: str
    ok: bool = False
    message: str = ""
    ack: dict[str, Any] = field(default_factory=dict)
    raise_error: Exception | None = None
    decision_deadline: float | None = None
    admitted_over: tuple[str, ...] = ()
    record: dict[str, Any] | None = None
    shim_command: dict[str, Any] | None = None
    rejected_snapshot: dict[str, Any] | None = None


def _deduplicate_prior_act(
    prior: Mapping[str, Any],
    *,
    nonce: str,
    payload_signature: str,
) -> ActAdmissionDecision:
    prior_sig = prior.get("payload_signature")
    if prior_sig is None and isinstance(prior.get("command"), Mapping):
        prior_sig = act_payload_signature(prior["command"])
    if prior_sig != payload_signature:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Action nonce was already used for a different action.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "act_retry_payload_mismatch",
            },
        )
    prior_view = build_transaction_view(dict(prior), deduplicated=True)
    if prior.get("transaction_state") in {"failed", "rejected"}:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message=str(prior.get("error") or "Action was not accepted."),
            ack=prior_view,
        )
    return ActAdmissionDecision(
        outcome="return",
        ok=True,
        message="Action already accepted.",
        ack=prior_view,
    )


def decide_act_admission_preflight(
    command: Mapping[str, Any],
    *,
    nonce: str,
    payload_signature: str,
    supplied_generation: int,
    prior: Mapping[str, Any] | None,
    slot_lifecycle: Any,
    stream_closed: bool,
    stream_closed_message: str,
    instance_id: str | None,
    reset_generation: int,
    restoration_pending: bool,
    queued_max_age: float,
    now_mono: float,
    now_wall: float,
    current_game_state: Mapping[str, Any] | None,
    pending_request: Mapping[str, Any] | None,
    interactions: Sequence[Mapping[str, Any]],
    current_binding: Mapping[str, Any] | None,
) -> ActAdmissionDecision:
    """Initial act admission preflight (deduplication, lifecycle, generation & decision currency)."""
    if prior is not None:
        return _deduplicate_prior_act(prior, nonce=nonce, payload_signature=payload_signature)
    if slot_lifecycle == SlotLifecycle.CLOSED:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Slot is closed.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "slot_closed",
            },
        )
    blocked_err = blocked_mutation_error(slot_lifecycle)
    if blocked_err is not None:
        return ActAdmissionDecision(outcome="return", raise_error=blocked_err)
    if stream_closed:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message=stream_closed_message,
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "stream_closed",
            },
        )
    if supplied_generation != reset_generation:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Stale reset generation.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "stale_generation",
                "reset_generation": supplied_generation,
                "current_reset_generation": reset_generation,
            },
        )
    if command.get("instance_id") is not None and command["instance_id"] != instance_id:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Game instance changed before submission.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "stale_game_instance",
            },
        )
    decision = (command.get("args") or {}).get("decision")
    decision_deadline = bridge_expiry_deadline(
        command.get("decision_expires_at"),
        now_mono=now_mono,
        now_wall=now_wall,
    )
    if decision_deadline is None:
        decision_deadline = now_mono + queued_max_age
    if isinstance(decision, Mapping) and not isinstance(decision.get("target_occurrences"), Mapping):
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="The decision is missing its occurrence evidence. Read state again.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "invalid_decision",
            },
        )
    if not is_act_decision_current(
        command,
        deadline=decision_deadline,
        now_mono=now_mono,
        now_wall=now_wall,
        current_game_state=current_game_state,
        pending_request=pending_request,
        interactions=interactions,
        current_binding=current_binding,
    ):
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="The decision changed before submission.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "timeline_superseded",
            },
        )
    if restoration_pending:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Loaded presentation is not ready.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "load_not_ready",
            },
        )
    return ActAdmissionDecision(outcome="proceed", decision_deadline=decision_deadline)


def decide_act_admission_candidate(
    command: Mapping[str, Any],
    *,
    shim_command: Mapping[str, Any],
    nonce: str,
    slot_id: int | None,
    fingerprint: str | None,
    invocation: Mapping[str, Any] | None,
    payload_signature: str,
    supplied_generation: int,
    decision_deadline: float | None,
    act_transactions: Mapping[str, Mapping[str, Any]],
    slot_lifecycle: Any,
    reset_generation: int,
    pending_commands_count: int,
    max_pending_commands: int,
    pending_request: Mapping[str, Any] | None,
    current_game_state: Mapping[str, Any] | None,
    interactions: Sequence[Mapping[str, Any]],
    current_binding: Mapping[str, Any],
    initial_request_signature: str,
    initial_request_content_signature: str,
    initial_screen_signature: str,
    initial_screen_choice_content_signature: str,
    delivered_source_positions: Sequence[tuple[str, int]],
    shim_instance: str | None,
    story_lane_position: int,
    next_action_id: int,
    event_counter: int,
    now_wall: float,
    now_mono: float,
    structural_grace: float,
    choice_attributed_grace: float,
    attributed_grace: float,
) -> ActAdmissionDecision:
    """Pre-persistence act admission check and candidate transaction record construction."""
    if slot_lifecycle == SlotLifecycle.CLOSED:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Slot is closed.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "slot_closed",
            },
        )
    if supplied_generation != reset_generation:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Stale reset generation.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "stale_generation",
                "reset_generation": supplied_generation,
                "current_reset_generation": reset_generation,
            },
        )
    prior = act_transactions.get(nonce)
    if prior is not None:
        return _deduplicate_prior_act(prior, nonce=nonce, payload_signature=payload_signature)
    if not is_act_decision_current(
        command,
        deadline=decision_deadline,
        now_mono=now_mono,
        now_wall=now_wall,
        current_game_state=current_game_state,
        pending_request=pending_request,
        interactions=interactions,
        current_binding=current_binding,
    ):
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="The decision changed before submission.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "timeline_superseded",
            },
        )

    in_flight = next(
        (
            rec
            for rec in act_transactions.values()
            if int(rec.get("reset_generation", -1)) == reset_generation
            and transaction_holds_admission(
                dict(rec),
                now_mono=now_mono,
                structural_grace=structural_grace,
                choice_attributed_grace=choice_attributed_grace,
                attributed_grace=attributed_grace,
            )
        ),
        None,
    )
    if in_flight is not None:
        retry_after = None
        if in_flight.get("transaction_state") == "applied":
            hold_until = admission_hold_expiry(
                dict(in_flight),
                structural_grace=structural_grace,
                choice_attributed_grace=choice_attributed_grace,
                attributed_grace=attributed_grace,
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
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message=message,
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "action_recovery_required" if blocked_unconfirmed else "action_in_flight",
                **({"recovery_required": True, "retry_safe": False} if blocked_unconfirmed else {}),
                "blocking_action_id": in_flight.get("action_id"),
                "blocking_transaction_state": in_flight.get("transaction_state"),
                **(
                    {"admission_retry_after": round(retry_after, 3)}
                    if retry_after is not None
                    else {}
                ),
                "blocking_action_nonce": in_flight.get("action_nonce"),
            },
        )

    admitted_over = tuple(
        str(other.get("action_nonce") or "")
        for other in act_transactions.values()
        if other.get("transaction_state") == "applied"
        and int(other.get("reset_generation", -1)) == reset_generation
    )
    if pending_commands_count >= max_pending_commands:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Command queue is full; retry once the game catches up.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "queue_full",
            },
        )

    args = command.get("args") or {}
    final_shim_cmd = dict(shim_command, args=dict(shim_command.get("args") or {}))
    if final_shim_cmd["args"].get("decision") is None:
        final_shim_cmd["args"]["decision"] = dict(current_binding)

    source = shim_instance or (
        delivered_source_positions[-1][0] if delivered_source_positions else None
    )
    sequence = max(
        [seq for sid, seq in delivered_source_positions if sid == source]
        + [story_lane_position]
    )
    source_position = (source, sequence) if source and sequence else None

    gs_dict = dict(current_game_state) if isinstance(current_game_state, Mapping) else None
    record: dict[str, Any] = {
        "action_nonce": nonce,
        "action_id": next_action_id,
        "slot_id": slot_id,
        "reset_generation": reset_generation,
        "submitted_target": args.get("index", args.get("label")),
        **({"request_fingerprint": fingerprint} if fingerprint is not None else {}),
        "transaction_state": "accepted",
        "initial_request_id": (pending_request or {}).get("id"),
        "initial_request_signature": initial_request_signature,
        "initial_request_content_signature": initial_request_content_signature,
        "events": [],
        "drain_index": 0,
        "accepted_at": now_wall,
        "accepted_event_seq": event_counter,
        "decision_deadline": decision_deadline,
        "command": dict(final_shim_cmd),
        "payload_signature": payload_signature,
        **({"invocation": dict(invocation)} if invocation else {}),
        "initial_screen_signature": initial_screen_signature,
        "initial_screen_choice_content_signature": initial_screen_choice_content_signature,
        "initial_button_content_signature": enabled_button_content_signature(gs_dict),
        "initial_interaction_serial": (gs_dict or {}).get("interaction_serial"),
        "revision": 1,
    }
    if args.get("operation") == "drag":
        endpoints = drag_request_endpoints(dict(args), list(interactions))
        if endpoints is None:
            return ActAdmissionDecision(
                outcome="return",
                ok=False,
                message="Drag endpoints changed before submission.",
                ack={
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "timeline_superseded",
                },
            )
        record.update(
            operation="drag",
            resolved_as="input",
            interaction_type="drag",
            source_control_id=endpoints[0]["control_id"],
            target_control_id=endpoints[1]["control_id"],
            drag_phase="admitted",
            execution_pending=True,
            retry_safe=False,
        )
    if source_position is not None:
        record["_source_id"], record["_source_seq"] = source_position

    return ActAdmissionDecision(
        outcome="candidate",
        admitted_over=admitted_over,
        record=record,
        shim_command=final_shim_cmd,
    )


def decide_act_admission_commit(
    record: Mapping[str, Any],
    *,
    shim_command: Mapping[str, Any],
    nonce: str,
    admitted_over: Sequence[str],
    decision_deadline: float | None,
    act_transactions: Mapping[str, Mapping[str, Any]],
    slot_lifecycle: Any,
    current_request_id: Any,
    current_request_signature: str,
    current_screen_signature: str,
    exit_error: str | None,
    now_mono: float,
    now_wall: float,
    current_game_state: Mapping[str, Any] | None,
    pending_request: Mapping[str, Any] | None,
    interactions: Sequence[Mapping[str, Any]],
    current_binding: Mapping[str, Any],
    structural_grace: float,
    choice_attributed_grace: float,
    attributed_grace: float,
) -> ActAdmissionDecision:
    """Post-persistence act admission commit or pre-dispatch retirement."""
    if slot_lifecycle == SlotLifecycle.CLOSED:
        return ActAdmissionDecision(
            outcome="return",
            ok=False,
            message="Slot is closed.",
            ack={
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "slot_closed",
            },
        )
    release_still_valid = not any(
        (prior_record := act_transactions.get(prior_nonce)) is not None
        and transaction_holds_admission(
            dict(prior_record),
            now_mono=now_mono,
            structural_grace=structural_grace,
            choice_attributed_grace=choice_attributed_grace,
            attributed_grace=attributed_grace,
        )
        for prior_nonce in admitted_over
    )
    surface_still_valid = (
        is_act_decision_current(
            shim_command,
            deadline=decision_deadline,
            now_mono=now_mono,
            now_wall=now_wall,
            current_game_state=current_game_state,
            pending_request=pending_request,
            interactions=interactions,
            current_binding=current_binding,
        )
        and current_request_id == record.get("initial_request_id")
        and current_request_signature == record.get("initial_request_signature")
        and current_screen_signature == record.get("initial_screen_signature")
    )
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
        return ActAdmissionDecision(
            outcome="retired_before_dispatch",
            ok=False,
            message=str(updated["error"]),
            ack=build_transaction_view(updated),
            record=updated,
            rejected_snapshot=dict(updated),
        )
    return ActAdmissionDecision(
        outcome="committed",
        ok=True,
        message="Command 'act' submitted.",
        ack=build_transaction_view(updated),
        record=updated,
        shim_command=dict(shim_command),
    )


# ---------------------------------------------------------------------------
# 4. Stale transaction/command sweeps & FIFO command queue consumption leases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StaleExpiryDecision:
    unconfirmed_act_updates: tuple[tuple[str, dict[str, Any]], ...] = ()
    overdue_act_retirements: tuple[tuple[str, dict[str, Any]], ...] = ()
    overdue_act_nonces: frozenset[str] = frozenset()
    retired_command_receipts: tuple[dict[str, Any], ...] = ()


def decide_stale_expiries(
    act_transactions: Mapping[str, Mapping[str, Any]],
    pending_commands: Sequence[Mapping[str, Any]],
    recent_command_nonces: Mapping[str, Mapping[str, Any]],
    *,
    now_mono: float,
    lease_ttl: float,
    queued_max_age: float,
) -> StaleExpiryDecision:
    """Compute lease-unconfirmed warnings, overdue queued acts, and expired follower commands."""
    unconfirmed: list[tuple[str, dict[str, Any]]] = []
    overdue: list[str] = []
    for nonce, record in act_transactions.items():
        if record.get("transaction_state") != "accepted":
            continue
        if not record.get("dispatched"):
            deadline = record.get("decision_deadline")
            if deadline is not None and not now_mono < deadline:
                overdue.append(nonce)
            continue
        dispatched_at = float(record.get("dispatched_at", 0) or 0)
        if now_mono - dispatched_at < lease_ttl:
            continue
        if record.get("reason") == "shim_result_unconfirmed":
            continue
        updated = dict(record)
        updated["reason"] = "shim_result_unconfirmed"
        touch_transaction(updated)
        unconfirmed.append((nonce, updated))

    overdue_retirements: list[tuple[str, dict[str, Any]]] = []
    for nonce in overdue:
        updated = dict(act_transactions[nonce])
        retire_act_record(
            updated,
            "failed",
            reason="decision_expired_before_dispatch",
            delivery=DELIVERY_NOT_SENT,
            outcome_unconfirmed=False,
            error=(
                "This action was not applied: the decision it targeted expired while an earlier "
                "command was still waiting for its result. Re-read the state before acting again."
            ),
        )
        overdue_retirements.append((nonce, updated))

    retired_receipts = decide_expired_queued_commands(
        pending_commands,
        recent_command_nonces,
        now_mono=now_mono,
        queued_max_age=queued_max_age,
    )
    return StaleExpiryDecision(
        unconfirmed_act_updates=tuple(unconfirmed),
        overdue_act_retirements=tuple(overdue_retirements),
        overdue_act_nonces=frozenset(overdue),
        retired_command_receipts=tuple(retired_receipts),
    )


def decide_expired_queued_commands(
    pending_commands: Sequence[Mapping[str, Any]],
    recent_command_nonces: Mapping[str, Mapping[str, Any]],
    *,
    now_mono: float,
    queued_max_age: float,
) -> list[dict[str, Any]]:
    """Build synthetic not-applied receipts for follower commands overdue behind an unanswered head."""
    retired: list[dict[str, Any]] = []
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


def decide_stale_head_acts(
    pending_commands: Sequence[Mapping[str, Any]],
    act_transactions: Mapping[str, Mapping[str, Any]],
    *,
    reset_generation: int,
    now_mono: float,
    now_wall: float,
    current_game_state: Mapping[str, Any] | None,
    pending_request: Mapping[str, Any] | None,
    interactions: Sequence[Mapping[str, Any]],
    current_binding: Mapping[str, Any] | None,
) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    """Count stale head ``act`` entries to pop and build their retired records."""
    pop_count = 0
    retired: list[tuple[str, dict[str, Any]]] = []
    for queued in pending_commands:
        if queued.get("name") != "act":
            break
        nonce = queued.get("nonce")
        record = act_transactions.get(str(nonce or ""))
        if (
            record is not None
            and record.get("transaction_state") == "accepted"
            and record.get("reset_generation") == reset_generation
            and is_act_decision_current(
                queued,
                dispatched=bool(record.get("dispatched")),
                require_binding=True,
                stored_record_deadline=record.get("decision_deadline"),
                now_mono=now_mono,
                now_wall=now_wall,
                current_game_state=current_game_state,
                pending_request=pending_request,
                interactions=interactions,
                current_binding=current_binding,
            )
        ):
            break
        pop_count += 1
        if record is not None and record.get("transaction_state") == "accepted":
            updated = dict(record)
            retire_act_record(
                updated,
                "failed",
                reason="timeline_superseded",
                outcome_unconfirmed=bool(record.get("dispatched")),
                error=(
                    "The timeline changed before this action's outcome was confirmed."
                    if record.get("dispatched")
                    else "The timeline changed before this action was dispatched."
                ),
            )
            retired.append((str(nonce), updated))
    return pop_count, retired


@dataclass(frozen=True)
class HeadLeaseDecision:
    pop_untracked: bool = False
    served_command: dict[str, Any] | None = None
    updated_act_record: dict[str, Any] | None = None
    persist_act_snapshot: bool = False
    dispatch_reserved_at: float | None = None
    updated_command_record: dict[str, Any] | None = None
    next_last_lease_stamp: float = 0.0
    next_back_dispatch_serial: int = 0


def decide_head_command_lease(
    head_command: Mapping[str, Any],
    *,
    act_record: Mapping[str, Any] | None,
    accepted_command_record: Mapping[str, Any] | None,
    now_mono: float,
    last_lease_stamp: float,
    reserve_delay: float,
    instance_id: str | None,
    reset_generation: int,
    back_epoch: int,
    back_dispatch_serial: int,
) -> HeadLeaseDecision:
    """Compute the FIFO lease decision for a durable head entry in ``pending_commands``."""
    command: dict[str, Any] | None = dict(head_command)
    next_stamp = last_lease_stamp
    next_back_serial = back_dispatch_serial
    updated_act: dict[str, Any] | None = None
    persist_act = False
    dispatch_reserved_at: float | None = None
    updated_cmd: dict[str, Any] | None = None

    if command.get("name") == "act":
        if act_record is None:
            return HeadLeaseDecision(
                pop_untracked=True,
                served_command=None,
                next_last_lease_stamp=next_stamp,
                next_back_dispatch_serial=next_back_serial,
            )
        next_stamp = max(now_mono, last_lease_stamp + 1e-6)
        updated_act = dict(act_record)
        if updated_act.get("dispatched"):
            reserved_at = updated_act.get("reserved_at")
            if reserved_at is not None and next_stamp - reserved_at < reserve_delay:
                command = None
                updated_act = None
            else:
                updated_act["_dispatch_previously_possible"] = True
                updated_act["reserved_at"] = next_stamp
        else:
            updated_act["_dispatch_previously_possible"] = False
            updated_act["dispatched"] = True
            updated_act["dispatched_at"] = next_stamp
            updated_act["reserved_at"] = next_stamp
            touch_transaction(updated_act)
            persist_act = True
        if command is not None and updated_act is not None:
            dispatch_reserved_at = updated_act["reserved_at"]
    else:
        if accepted_command_record is None:
            return HeadLeaseDecision(
                pop_untracked=True,
                served_command=None if command.get("name") == "back" else command,
                next_last_lease_stamp=next_stamp,
                next_back_dispatch_serial=next_back_serial,
            )
        if command.get("name") == "back" and accepted_command_record.get("back_identity") != (
            instance_id,
            reset_generation,
            back_epoch,
        ):
            command = None
        else:
            next_stamp = max(now_mono, last_lease_stamp + 1e-6)
            reserved = accepted_command_record.get("reserved_at")
            if reserved is not None and next_stamp - reserved < reserve_delay:
                command = None
            else:
                updated_cmd = dict(accepted_command_record)
                updated_cmd["_dispatch_previously_possible"] = bool(
                    updated_cmd.get("dispatched")
                )
                updated_cmd["reserved_at"] = next_stamp
                updated_cmd["dispatched"] = True
                if command.get("name") == "back":
                    identity = updated_cmd["back_identity"]
                    if updated_cmd.get("back_serial") is None:
                        next_back_serial += 1
                        updated_cmd["back_serial"] = next_back_serial
                    command = dict(command, instance_id=identity[0], reset_generation=identity[1])

    return HeadLeaseDecision(
        pop_untracked=False,
        served_command=command,
        updated_act_record=updated_act,
        persist_act_snapshot=persist_act,
        dispatch_reserved_at=dispatch_reserved_at,
        updated_command_record=updated_cmd,
        next_last_lease_stamp=next_stamp,
        next_back_dispatch_serial=next_back_serial,
    )


def decide_finalize_act_dispatch(
    nonce: str,
    reserved_at: Any,
    *,
    slot_phase: Any,
    has_generation_fence: bool,
    act_transactions: Mapping[str, Mapping[str, Any]],
    pending_commands: Sequence[Mapping[str, Any]],
    reset_generation: int,
    now_mono: float,
    now_wall: float,
    current_game_state: Mapping[str, Any] | None,
    pending_request: Mapping[str, Any] | None,
    interactions: Sequence[Mapping[str, Any]],
    current_binding: Mapping[str, Any] | None,
) -> tuple[bool, list[tuple[str, str]]]:
    """Decide whether a prepared act lease can take active ownership and which prior acts to settle."""
    record = act_transactions.get(nonce)
    if (
        slot_phase != SlotLifecycle.OPEN
        or has_generation_fence
        or record is None
        or record.get("transaction_state") != "accepted"
        or record.get("reset_generation") != reset_generation
        or record.get("reserved_at") != reserved_at
        or not record.get("dispatched")
        or not pending_commands
        or pending_commands[0].get("nonce") != nonce
        or not is_act_decision_current(
            pending_commands[0],
            dispatched=bool(record.get("_dispatch_previously_possible")),
            require_binding=True,
            stored_record_deadline=record.get("decision_deadline"),
            now_mono=now_mono,
            now_wall=now_wall,
            current_game_state=current_game_state,
            pending_request=pending_request,
            interactions=interactions,
            current_binding=current_binding,
        )
    ):
        return False, []

    priors_to_settle: list[tuple[str, str]] = []
    for prior_nonce, prior in act_transactions.items():
        if (
            prior.get("action_id", 0) < record.get("action_id", 0)
            and prior.get("transaction_state") in {"accepted", "applied"}
        ):
            settled_by = (
                "superseded_after_idle"
                if prior.get("gate_released") or prior.get("gate_released_at")
                else "superseded_by_next_act"
            )
            priors_to_settle.append((prior_nonce, settled_by))
    return True, priors_to_settle
