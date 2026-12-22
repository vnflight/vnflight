"""Clock-injected BridgeSlot transaction, receipt, settle, fence & rewind-landing kernel.

Owns the deterministic state transitions for per-slot act transactions and
generation boundaries without socket I/O, threads, or implicit wall/monotonic
clocks:

- Process-clock isolation, deadline translation (``bridge_expiry_deadline``),
  and command replay payload signatures (``command_replay_signature``).
- Act transaction views, terminal retirement (``retire_act_record``), and
  tombstone compaction (``compact_transaction_record``).
- Unified live vs retired-instance act receipt classification and pure decision
  planning (``act_receipt_mode``, ``ActReceiptDecision``,
  ``decide_act_receipt``, ``drag_receipt_matches``,
  ``apply_drag_receipt_record``, ``click_render_unconfirmed``).
- Settlement grace, first-outcome admission holds, two-tier idle gate release,
  and bounded post-settle trailing attribution windows.
- Generation transition fencing (``GenerationFence``) and per-nonce rewind
  landing capture (``capture_rewind_landing``).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
import copy
from dataclasses import dataclass
import json
import math
import time
from typing import Any

from .action_outcome import (
    DELIVERY_NOT_SENT,
    DELIVERY_QUEUED,
    DELIVERY_SENT,
    DELIVERY_UNKNOWN,
)
from .admission_outcome import operation_error_class
from .diagnostics import diagnostic
from .reservations import Busy
from .save_names import load_retry_args
from .shim_schema import (
    ADJUSTMENT_RESULT_FIELDS,
    DRAG_PHASES,
    DRAG_RESULT_FIELDS,
    EXTERNAL_LINK_RESULT_FIELDS,
    TIMER_RESULT_FIELDS,
    drag_result_error,
)


ACT_PROCESS_CLOCK_FIELDS = frozenset({
    "last_event_at", "settle_observed_at", "settle_observed_first_at",
    "applied_elapsed_at", "dispatched_at", "reserved_at",
    "decision_deadline",
})

ACT_RESULT_ENVELOPE_KEYS = frozenset({
    "type", "command", "success", "nonce", "_seq", "timestamp",
    "action_id", "error", "request_fingerprint",
    "_source_id", "_source_seq", "_source_ts", "_shim_instance", "_source_lane",
    "_applied_source_id", "_applied_source_seq",
    "click_render_floor", "choice_render_floor", "drag_render_floor", "settled_by",
    "receipt_position", "late_outcome_confirmed", "retired_reason",
}) | ACT_PROCESS_CLOCK_FIELDS

FAILED_RECEIPT_FIELDS = (
    "binding_validation", "binding_counts", "target_hovered", "click_executed",
    "execution_applied", "observation_unconfirmed", "retry_safe",
    "outcome_unconfirmed", "mutation_may_have_applied",
    "click_render_pending", "observation_reason",
    *ADJUSTMENT_RESULT_FIELDS, *TIMER_RESULT_FIELDS,
)

TOMBSTONE_KEYS = frozenset({
    "action_nonce", "action_id", "slot_id", "reset_generation",
    "submitted_target", "request_fingerprint", "transaction_state", "resolved_as",
    "resolved_label", "label", "screen", "interaction_type",
    "request_id", "interaction_id", "accepted_at", "applied_at", "accepted_event_seq",
    "settled_by", "error", "error_cli", "ended", "revision", "compacted",
    "event_count", "events_truncated", "events_offloaded",
    "events_journalled", "offloaded", "invocation",
    "navigation_entered", "dispatched", "payload_signature", "outcome_unconfirmed",
    "reason", "retired_reason", "late_outcome_confirmed", "success",
    "click_executed", "execution_applied", "observation_unconfirmed",
    "retry_safe", "observation_reason", "delivery",
    "mutation_may_have_applied", "target_hovered", "receipt_position",
    "click_render_pending", "story_entry",
}) | ADJUSTMENT_RESULT_FIELDS | DRAG_RESULT_FIELDS | EXTERNAL_LINK_RESULT_FIELDS | TIMER_RESULT_FIELDS

ACTION_EVENT_TYPES = frozenset({
    "narration", "dialogue", "say", "scene", "show", "hide",
    "screen_text", "screen_content", "notification", "timed_choice_elapsed",
    "choice_resolved", "choice_withdrawn", "input_resolved",
    "command_result", "observation_started", "observation_progress",
    "choice_request",
    "input_request", "auto_skipped", "progress_change",
    "stats_update", "inventory_update", "left_to_title", "ending",
    "process_exiting", "process_gone", "gameplay_confirmed",
    "game_started", "game_resumed",
})

ACTION_TRAILING_EVENT_TYPES = frozenset({
    "narration", "dialogue", "say", "scene", "show", "hide",
    "screen_text", "screen_content", "notification", "auto_skipped",
    "progress_change", "stats_update",
    "inventory_update", "gameplay_confirmed",
})

ACTION_OUTCOME_EVENT_TYPES = ACTION_EVENT_TYPES - {
    "command_result", "observation_started", "observation_progress",
}

SUPERSEDING_COMMANDS = frozenset({
    "advance", "back", "backward", "forward", "load", "next", "quit",
    "replay", "rewind", "rollback", "start", "step", "story_back",
    "story_forward",
})

MAX_REWIND_LANDINGS = 32
REWIND_LANDING_ROWS = 64

_INTERNAL_VIEW_KEYS = frozenset({
    "events", "drain_index", "settle_observed", "command",
    "invocation", "payload_signature",
    "initial_request_signature",
    "initial_request_content_signature", "initial_screen_signature",
    "initial_screen_choice_content_signature", "initial_button_content_signature",
    "initial_interaction_serial", "click_render_floor", "choice_render_floor", "drag_render_floor",
    "settle_observed_at", "settle_observed_by",
    "settle_observed_first_at", "revision",
    "dispatched", "dispatched_at", "reserved_at",
    "last_event_at", "events_journalled",
    "gate_released", "gate_released_by", "gate_released_at",
})


# ---------------------------------------------------------------------------
# Process-clock, deadline & command replay signature helpers
# ---------------------------------------------------------------------------


def bridge_expiry_deadline(expires: Any, *, now_mono: float, now_wall: float) -> float | None:
    """Translate an optional wire epoch once on process admission."""
    if expires is None:
        return None
    try:
        if type(expires) in (int, float) and math.isfinite(expires):
            return now_mono + max(0.0, expires - now_wall)
    except OverflowError:
        pass  # JSON integers need not fit a clock value.
    return now_mono  # Invalid expiry cannot grant a live decision.


def act_record_delivery(record: dict[str, Any]) -> str:
    """Did this act reach the game? A stored answer wins; older records derive it."""
    if record.get("delivery"):
        return record["delivery"]
    state = record.get("transaction_state")
    if state == "rejected":
        return DELIVERY_NOT_SENT
    if state in ("applied", "settled"):
        return DELIVERY_SENT
    if record.get("dispatched"):
        return DELIVERY_UNKNOWN
    return DELIVERY_NOT_SENT if state == "failed" else DELIVERY_QUEUED


def copy_receipt_error(record: dict[str, Any], event: dict[str, Any]) -> None:
    """A shim receipt's error and its CLI wording travel together."""
    record["error"] = event.get("error") or event.get("message")
    if isinstance(event.get("error_cli"), str) and event.get("error"):
        record["error_cli"] = event["error_cli"]
    else:
        record.pop("error_cli", None)


def copy_failed_receipt_fields(record: dict[str, Any], event: dict[str, Any]) -> None:
    for key in FAILED_RECEIPT_FIELDS:
        if key in event:
            record[key] = event[key]
    copy_receipt_error(record, event)


def transaction_without_process_clocks(record: dict[str, Any]) -> dict[str, Any]:
    """Elapsed clocks belong to this process, never to a journal or reply."""
    return {key: value for key, value in record.items() if key not in ACT_PROCESS_CLOCK_FIELDS}


def command_replay_args(name: Any, args: Any) -> Any:
    if name == "load":
        return load_retry_args(args) or args
    return args


def command_replay_signature(command: dict[str, Any]) -> str:
    """A nonce's payload identity: the command without its nonce."""
    cleaned = {key: value for key, value in command.items() if key != "nonce"}
    if "args" in cleaned:
        cleaned["args"] = command_replay_args(cleaned.get("name"), cleaned["args"])
    return json.dumps(cleaned, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


class GenerationFence:
    """One frozen generation write and its not-yet-published transition."""

    def matches_reset(self, request_id: Any, source: Any) -> bool:
        return (
            self.kind == "reset"
            and self.record.get("reset_request_id") == request_id
            and self.source == source
        )

    def __init__(
        self,
        generation: int,
        next_action_id: int,
        *,
        snapshots: Any = (),
        changes: dict[str, Any] | None = None,
        load_event: dict[str, Any] | None = None,
        source: Any = None,
        request_id: Any = None,
        issued_against: Any = None,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> None:
        wall = time.time() if now_wall is None else now_wall
        mono = time.monotonic() if now_mono is None else now_mono
        self.record = dict(
            reset_generation=generation,
            next_action_id=next_action_id,
            terminal_snapshots=copy.deepcopy(snapshots),
            timestamp=wall,
            reset_request_id=request_id,
            reset_issued_against=issued_against,
        )
        self.changes = changes
        self.kind = "reset" if changes is not None else "load"
        self.load_event = copy.deepcopy(load_event)
        self.source = copy.deepcopy(source)
        self.completion: list[Any] = []
        self.started = mono
        self.failed = False
        self.durable = False
        self.state = "pending_write"
        self.publication_error: str | None = None
        self.publication_failures = 0

    def note_result(self, error: BaseException | None = None) -> None:
        """Storage contention retries indefinitely; publication faults are bounded."""
        if error is None or isinstance(error, Busy) or operation_error_class(error) == "storage":
            self.publication_error = None
            self.publication_failures = 0
            return
        self.publication_failures += 1
        self.publication_error = type(error).__name__
        if operation_error_class(error) == "permanent" or self.publication_failures >= 3:
            self.state = "faulted"
            diagnostic(
                "[bridge] Generation publication failed; bridge restart required ("
                + self.publication_error
                + ")"
            )


# ---------------------------------------------------------------------------
# Transaction record primitives & view projection
# ---------------------------------------------------------------------------


def sanitize_act_invocation(value: Any) -> dict[str, Any] | None:
    """Bound diagnostic MCP provenance without affecting act admission."""
    if not isinstance(value, dict):
        return None
    server_id = value.get("server_instance_id")
    call_id = value.get("call_id")
    if not isinstance(server_id, str) or not isinstance(call_id, str):
        return None
    server_id = server_id[:128]
    call_id = call_id[:128]
    if not server_id or not call_id:
        return None
    attempt_kind = value.get("attempt_kind")
    if attempt_kind not in {"initial", "transport_retry", "resync_retry"}:
        attempt_kind = "unknown"
    original_target = value.get("original_target")
    if not isinstance(original_target, (str, int, float, bool, type(None))):
        original_target = None
    if isinstance(original_target, str):
        original_target = original_target[:512]
    return {
        "server_instance_id": server_id,
        "call_id": call_id,
        "original_target": original_target,
        "attempt_kind": attempt_kind,
    }


def transaction_pending(state: str) -> bool:
    return state in {"acceptance_unknown", "accepted", "applied"}


def touch_transaction(record: dict[str, Any]) -> None:
    record["revision"] = int(record.get("revision", 0) or 0) + 1


def retire_act_record(
    record: dict[str, Any],
    state: str,
    *,
    reason: str | None = None,
    error: str | None = None,
    delivery: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Move an act transaction to a terminal state and bump its revision."""
    delivery = delivery or (
        DELIVERY_SENT
        if state == "settled"
        else act_record_delivery(dict(record, transaction_state=state))
    )
    record["transaction_state"] = state
    record["delivery"] = delivery
    if delivery == DELIVERY_NOT_SENT:
        record["execution_applied"] = False
    if reason is not None:
        record["reason"] = reason
    if error is not None:
        record["error"] = error
        record.pop("error_cli", None)
    record.update(fields)
    touch_transaction(record)
    return dict(record)


def build_transaction_view(
    record: dict[str, Any], *, deduplicated: bool = False,
) -> dict[str, Any]:
    state = str(record.get("transaction_state", "accepted"))
    view = {
        key: value
        for key, value in record.items()
        if key not in ACT_PROCESS_CLOCK_FIELDS and key not in _INTERNAL_VIEW_KEYS
    }
    view["pending"] = transaction_pending(state)
    view["delivery"] = act_record_delivery(record)
    view["ok"] = state not in {"failed", "rejected"}
    view["success"] = view["ok"]
    if state == "accepted" and record.get("reason") == "shim_result_unconfirmed":
        view.update(
            ok=False,
            success=False,
            outcome_unconfirmed=True,
            recovery_required=True,
            retry_safe=False,
            error=(
                "The shim has not confirmed execution. Do not submit another act. "
                "Recover suspended delivery and wait on this nonce; if the game is unresponsive, "
                "ask the game owner to stop and relaunch it."
            ),
        )
    if record.get("gate_released"):
        view["admission_open"] = True
        view["released_by"] = record.get("gate_released_by")
    if deduplicated:
        view["deduplicated"] = True
    return view


def mark_settled_window(
    nonce: str | None, settled_at: float | None, *, now_mono: float,
) -> tuple[str | None, float | None, int]:
    """Compute ``(last_settled_nonce, last_settled_at, post_settle_events)``."""
    if nonce is None:
        return None, None, 0
    return nonce, (now_mono if settled_at is None else min(now_mono, settled_at)), 0


def check_post_settle_attribution(
    last_nonce: str | None,
    last_settled_at: float | None,
    post_events: int,
    *,
    now_mono: float,
    max_events: int = 25,
    grace: float = 5.0,
) -> tuple[str | None, str | None, float | None, int]:
    """Return ``(attributed_nonce, new_last_nonce, new_settled_at, new_post_events)``."""
    if last_nonce is None:
        return None, None, last_settled_at, post_events
    if (
        post_events >= max_events
        or last_settled_at is None
        or now_mono - last_settled_at > grace
    ):
        return None, None, None, 0
    return last_nonce, last_nonce, last_settled_at, post_events + 1


def dispatch_exit_error(process_knowledge: str | None) -> str | None:
    if process_knowledge == "gone":
        return "The game exited before this action could be sent."
    if process_knowledge == "exiting":
        return "The game is exiting. This action was cancelled before dispatch."
    return None


def revoke_released_admission_record(record: dict[str, Any], *, now_mono: float) -> bool:
    """Close a provisional idle gate when attributed output resumes."""
    if not record.get("gate_released"):
        return False
    record.pop("gate_released", None)
    record.pop("gate_released_by", None)
    record.pop("gate_released_at", None)
    record["last_event_at"] = now_mono
    touch_transaction(record)
    return True


# ---------------------------------------------------------------------------
# Unified live & retired-instance act receipt reconciliation
# ---------------------------------------------------------------------------


def is_final_act_receipt(event: dict[str, Any]) -> bool:
    """An act's command_result that reports its outcome (not pending)."""
    return (
        event.get("type") == "command_result"
        and event.get("command") == "act"
        and type(event.get("success")) is bool
        and not event.get("execution_pending")
    )


def receipt_position(event: dict[str, Any]) -> list[Any] | None:
    """A receipt's source position: its shim instance and outbox sequence."""
    source, position = event.get("_shim_instance"), event.get("_source_seq")
    return [source, position] if isinstance(source, str) and type(position) is int else None


def act_receipt_mode(
    record: dict[str, Any] | None,
    event: dict[str, Any],
    *,
    retired_instance: bool,
    current_generation: int,
) -> str | None:
    """How an act receipt applies to its transaction: 'live', 'late' or None."""
    if (
        record is None
        or not record.get("dispatched")
        or event.get("type") != "command_result"
        or event.get("command") != "act"
    ):
        return None
    position = receipt_position(event)
    prior = record.get("receipt_position")
    if (
        position is not None
        and isinstance(prior, list)
        and len(prior) == 2
        and type(prior[1]) is int
        and prior[0] == position[0]
        and position[1] <= prior[1]
    ):
        return None
    state = record.get("transaction_state")
    correction = (
        event.get("success") is False
        and state in ("applied", "settled")
        and event.get("nonce") == record.get("action_nonce")
        and not (
            state == "settled"
            and event.get("observation_unconfirmed") is True
            and record.get("click_render_pending") is not True
        )
    )
    current = not retired_instance and int(record.get("reset_generation", -1)) == current_generation
    if current and (state == "accepted" or correction):
        return "live"
    if not is_final_act_receipt(event):
        return None
    if state == "failed" and record.get("outcome_unconfirmed"):
        return "late"
    if (
        state == "failed"
        and record.get("observation_reason") == "timeline_retired"
        and event.get("success") is False
    ):
        return "late"
    if retired_instance and (state == "accepted" or correction):
        return "late"
    return None


def click_render_unconfirmed(record: dict[str, Any]) -> bool:
    """A button click ran and its rendered result is still unobserved."""
    return (
        record.get("click_render_pending") is True
        and record.get("click_executed") is True
        and record.get("resolved_as") == "button"
        and record.get("interaction_type") != "choice"
        and record.get("story_entry") is not True
        and not record.get("settle_observed")
    )


def click_render_failure(record: dict[str, Any], reason: str) -> dict[str, Any]:
    """The fields that end an unobserved click's observation."""
    if record.get("operation") == "adjust":
        record.update(readback_status="unavailable", readback_reason=reason)
        record.pop("observed_value", None)
    return dict(
        reason="click_render_unconfirmed",
        error=(
            "The click ran, but its result was not observed directly. Do not repeat "
            "it; read the story that follows."
        ),
        execution_pending=False,
        click_render_pending=False,
        click_executed=True,
        execution_applied=True,
        observation_unconfirmed=True,
        retry_safe=False,
        observation_reason=reason,
    )


def fail_click_observation_record(record: dict[str, Any], reason: str) -> None:
    fields = click_render_failure(record, reason)
    retire_act_record(record, "failed", delivery=DELIVERY_SENT, **fields)


def fail_drag_observation_record(record: dict[str, Any], reason: str) -> None:
    record.pop("final_position", None)
    record.pop("click_executed", None)
    retire_act_record(
        record,
        "failed",
        delivery=DELIVERY_SENT,
        reason="drag_render_unconfirmed",
        error=(
            "The drag result could not be confirmed. Read state before acting again; "
            "do not repeat this gesture."
        ),
        execution_pending=False,
        drag_render_pending=False,
        observation_unconfirmed=True,
        retry_safe=False,
        outcome="observation_unconfirmed",
        observation_reason=reason,
        readback_status="unavailable",
        readback_reason=reason,
    )


def drag_receipt_matches(record: dict[str, Any], event: dict[str, Any]) -> bool:
    if (
        event.get("operation") != "drag"
        or event.get("resolved_as") != "input"
        or event.get("interaction_type") != "drag"
        or drag_result_error(event)
    ):
        return False
    if any(event.get(key) != record.get(key) for key in ("source_control_id", "target_control_id")):
        return False
    phase, previous = event.get("drag_phase"), record.get("drag_phase", "admitted")
    if phase not in DRAG_PHASES or DRAG_PHASES.index(phase) < DRAG_PHASES.index(previous):
        return False
    if any(
        record.get(key) is True and event.get(key) is False
        for key in (
            "input_started",
            "press_delivered",
            "movement_observed",
            "release_delivered",
            "execution_applied",
            "gesture_completed",
        )
    ):
        return False
    if (
        "initial_position" in record
        and "initial_position" in event
        and record["initial_position"] != event["initial_position"]
    ):
        return False
    previous_callbacks = record.get("callback_observations") or []
    if (
        "callback_observations" in event
        and event["callback_observations"][: len(previous_callbacks)] != previous_callbacks
    ):
        return False
    return True


def apply_drag_receipt_record(
    record: dict[str, Any],
    event: dict[str, Any],
    *,
    now_wall: float,
    now_mono: float,
) -> bool:
    """Apply a drag receipt to *record*; return True if active_action_nonce should clear."""
    for key in (
        *DRAG_RESULT_FIELDS,
        *EXTERNAL_LINK_RESULT_FIELDS,
        "execution_pending",
        "outcome_unconfirmed",
        "observation_unconfirmed",
        "reason",
        "error",
    ):
        if key in event:
            record[key] = copy.deepcopy(event[key])
    record.pop("click_executed", None)
    record.update(resolved_as="input", interaction_type="drag", retry_safe=False)
    if event.get("success") is False:
        copy_receipt_error(record, event)
        retire_act_record(
            record,
            "failed",
            delivery=DELIVERY_SENT,
            execution_pending=False,
            drag_render_pending=False,
            retry_safe=event.get("retry_safe") is True,
        )
        return True
    if event.get("execution_pending"):
        record["transaction_state"] = "accepted"
    else:
        record.update(
            transaction_state="applied",
            execution_pending=False,
            drag_render_pending=True,
            applied_at=now_wall,
            applied_elapsed_at=now_mono,
        )
        record["drag_render_floor"] = (
            event["_source_id"],
            event["_source_seq"],
            event["timeline_serial"],
        )
        for key in (
            "settle_observed",
            "settle_observed_at",
            "settle_observed_by",
            "settle_observed_first_at",
        ):
            record.pop(key, None)
    touch_transaction(record)
    return False


@dataclass(frozen=True)
class ActReceiptDecision:
    """Pure decision produced for an admitted live or late act receipt."""

    record: dict[str, Any]
    dequeue_act_nonce: Any
    next_active_nonce: str | None
    stamped_action_id: Any = None
    settled_nonce: str | None = None
    retire_story_entry: bool = False
    capture_initial_screen: bool = False
    observe_pending_settle: bool = False


def _decide_late_act_receipt(
    updated: dict[str, Any],
    event: Mapping[str, Any],
    *,
    active_action_nonce: str | None,
    now_wall: float,
    now_mono: float,
) -> tuple[dict[str, Any], str | None, Any]:
    """Compute updated record, next active nonce, and stamped action_id for a late receipt."""
    next_active = active_action_nonce
    if updated.get("transaction_state") == "accepted" and next_active == event.get("nonce"):
        next_active = None
    action_id = updated["action_id"]
    late_row = dict(event)
    late_row["action_id"] = action_id
    if not updated.get("compacted"):
        updated["events"] = [*updated.get("events", ()), late_row]
    updated.setdefault("retired_reason", updated.get("reason"))
    updated["execution_pending"] = False
    for key, value in late_row.items():
        if key not in ACT_RESULT_ENVELOPE_KEYS:
            updated[key] = value
    updated["success"] = late_row["success"]
    if late_row["success"]:
        updated.pop("error", None)
        updated.pop("error_cli", None)
    else:
        copy_receipt_error(updated, late_row)
    uncertain = (
        late_row.get("outcome_unconfirmed") is True
        or (late_row["success"] is False and late_row.get("mutation_may_have_applied") is True)
    )
    updated["outcome_unconfirmed"] = uncertain
    retire_act_record(
        updated,
        "settled" if late_row["success"] else "failed",
        reason=late_row.get("reason") or "outcome_confirmed_after_supersession",
        delivery=DELIVERY_SENT,
        applied_at=now_wall,
        applied_elapsed_at=now_mono,
    )
    if updated.get("operation") == "drag" and late_row["success"]:
        if next_active == updated.get("action_nonce"):
            next_active = None
        fail_drag_observation_record(updated, "timeline_retired")
    elif late_row["success"] and click_render_unconfirmed(updated):
        if next_active == updated.get("action_nonce"):
            next_active = None
        fail_click_observation_record(updated, "timeline_retired")
    updated["late_outcome_confirmed"] = not (
        uncertain or updated.get("observation_unconfirmed") is True
    )
    return updated, next_active, action_id


def decide_act_receipt(
    record: Mapping[str, Any],
    event: Mapping[str, Any],
    *,
    late: bool,
    active_action_nonce: str | None,
    now_wall: float,
    now_mono: float,
    shim_instance: str | None = None,
    shim_timeline_serial: int | None = None,
    initial_screen: tuple[str, str, str, Any] | None = None,
) -> ActReceiptDecision:
    """Compute a pure ``ActReceiptDecision`` for an admitted act receipt without mutating inputs.

    When a deferred receipt completes (``had_pending_receipt`` -> ``applied``),
    ``capture_initial_screen`` signals the caller to snapshot the live screen
    *after* ``retire_story_entry`` removes any dead menu controls.  Note that
    ``observe_pending_settle`` runs after ``applied_at``, ``applied_elapsed_at``,
    and ``touch_transaction`` are recorded (equivalent to first-receipt readers,
    which default missing elapsed timestamps to ``now``).
    """
    updated = dict(record)
    if "events" in updated and isinstance(updated["events"], list):
        updated["events"] = list(updated["events"])
    receipt_event = dict(event)
    nonce = receipt_event.get("nonce")
    position = receipt_position(receipt_event)
    if position is not None:
        updated["receipt_position"] = position
    if updated.get("reason") == "shim_result_unconfirmed":
        updated.pop("reason", None)
    updated["delivery"] = DELIVERY_SENT
    if late:
        updated, next_active, stamped_id = _decide_late_act_receipt(
            updated,
            receipt_event,
            active_action_nonce=active_action_nonce,
            now_wall=now_wall,
            now_mono=now_mono,
        )
        return ActReceiptDecision(
            record=updated,
            dequeue_act_nonce=nonce,
            next_active_nonce=next_active,
            stamped_action_id=stamped_id,
        )

    next_active = active_action_nonce
    settled_nonce: str | None = None
    retire_story_entry = False
    capture_initial_screen = False
    observe_pending_settle = False
    source_id, source_seq = receipt_event.get("_source_id"), receipt_event.get("_source_seq")

    if updated.get("operation") == "drag":
        if apply_drag_receipt_record(updated, receipt_event, now_wall=now_wall, now_mono=now_mono):
            if next_active == updated.get("action_nonce"):
                next_active = None
    elif receipt_event.get("success") is False:
        updated["execution_pending"] = False
        copy_failed_receipt_fields(updated, receipt_event)
        if next_active == nonce:
            next_active = None
        retire_act_record(
            updated,
            "failed",
            delivery=DELIVERY_SENT,
            reason=receipt_event.get("reason") or None,
        )
    else:
        had_pending_receipt = bool(updated.get("execution_pending"))
        updated["transaction_state"] = (
            "accepted" if receipt_event.get("execution_pending") else "applied"
        )
        if not receipt_event.get("execution_pending") and had_pending_receipt:
            if any(e.get("type") in ACTION_OUTCOME_EVENT_TYPES for e in updated.get("events", [])):
                updated["settle_observed"] = True
                updated["settle_observed_by"] = "execution_completed_after_output"
                updated["settle_observed_at"] = updated["settle_observed_first_at"] = now_mono
        if (
            receipt_event.get("navigation_entered") is True
            and updated["transaction_state"] == "applied"
            and (
                not updated.get("settle_observed")
                or updated.get("settle_observed_by") == "attributed_state_change"
            )
        ):
            updated["settle_observed"] = True
            updated["settle_observed_by"] = "navigation_entered"
            updated["settle_observed_at"] = now_mono
            updated.setdefault("settle_observed_first_at", now_mono)
        for key, value in receipt_event.items():
            if key not in ACT_RESULT_ENVELOPE_KEYS:
                updated[key] = value
        if receipt_event.get("external_link_returned") and receipt_event.get("opened") is False:
            updated["settled_by"] = "external_link_returned"
            if settle_transaction_record(updated):
                settled_nonce = updated.get("action_nonce")
            if next_active == updated.get("action_nonce"):
                next_active = None
        retire_story_entry = (
            receipt_event.get("resolved_as") == "button"
            and bool(receipt_event.get("story_entry") or receipt_event.get("_story_entry"))
            and bool(updated.get("initial_request_id"))
        )
        if updated["transaction_state"] == "applied" and had_pending_receipt:
            capture_initial_screen = True
            if initial_screen is not None:
                scr_sig, ch_sig, btn_sig, inter_serial = initial_screen
                updated["initial_screen_signature"] = scr_sig
                updated["initial_screen_choice_content_signature"] = ch_sig
                updated["initial_button_content_signature"] = btn_sig
                updated["initial_interaction_serial"] = inter_serial
            if (
                source_id == receipt_event.get("_shim_instance") == shim_instance
                and receipt_event.get("_source_lane") == "story"
                and type(source_seq) is int
                and receipt_event.get("timeline_serial") == shim_timeline_serial
            ):
                if receipt_event.get("click_executed") is True:
                    updated["click_render_floor"] = (source_id, source_seq, shim_timeline_serial)
                elif updated.get("resolved_as") == "choice":
                    updated["choice_render_floor"] = (source_id, source_seq, shim_timeline_serial)
        elif updated["transaction_state"] == "applied" and next_active == nonce:
            observe_pending_settle = True

    if (
        updated.get("transaction_state") in {"applied", "settled"}
        and isinstance(source_id, str)
        and type(source_seq) is int
    ):
        updated["_applied_source_id"], updated["_applied_source_seq"] = source_id, source_seq
    updated["applied_at"] = now_wall
    updated["applied_elapsed_at"] = now_mono
    touch_transaction(updated)
    return ActReceiptDecision(
        record=updated,
        dequeue_act_nonce=nonce,
        next_active_nonce=next_active,
        settled_nonce=settled_nonce,
        retire_story_entry=retire_story_entry,
        capture_initial_screen=capture_initial_screen,
        observe_pending_settle=observe_pending_settle,
    )


# ---------------------------------------------------------------------------
# Settlement grace, admission hold, idle gate release & tombstone compaction
# ---------------------------------------------------------------------------


def transaction_settle_grace(
    record: dict[str, Any],
    *,
    structural_grace: float = 0.75,
    choice_attributed_grace: float = 15.0,
    attributed_grace: float = 5.0,
) -> float:
    """How much quiet this record's observed boundary needs to settle."""
    if record.get("settle_observed_by") != "attributed_state_change":
        if (
            record.get("settled_by") == "native_choice_screen_successor"
            and not record.get("settled_pending")
            and not record.get("ended")
            and any(
                row.get("source") == "button"
                and row.get("type") == "choice"
                and "ChoiceReturn" in (row.get("action_names") or ())
                for row in (record.get("settled_screen") or {}).get("interactions") or ()
                if isinstance(row, dict)
            )
        ):
            return 4.0
        return structural_grace
    interaction_type = record.get("interaction_type")
    choice_resolution = (
        interaction_type == "choice"
        if interaction_type
        else record.get("resolved_as") == "choice"
    )
    if choice_resolution:
        return choice_attributed_grace
    return attributed_grace


def admission_hold_expiry(
    record: dict[str, Any],
    *,
    structural_grace: float = 0.75,
    choice_attributed_grace: float = 15.0,
    attributed_grace: float = 5.0,
) -> float | None:
    if not record.get("settle_observed"):
        return None
    observed_first_at = record.get("settle_observed_first_at")
    if not isinstance(observed_first_at, (int, float)):
        observed_first_at = record.get("settle_observed_at")
    if not isinstance(observed_first_at, (int, float)):
        return None
    return float(observed_first_at) + transaction_settle_grace(
        record,
        structural_grace=structural_grace,
        choice_attributed_grace=choice_attributed_grace,
        attributed_grace=attributed_grace,
    )


def transaction_holds_admission(
    record: dict[str, Any],
    *,
    now_mono: float,
    structural_grace: float = 0.75,
    choice_attributed_grace: float = 15.0,
    attributed_grace: float = 5.0,
) -> bool:
    state = record.get("transaction_state")
    if state == "accepted":
        return True
    if state != "applied":
        return False
    if record.get("gate_released"):
        return False
    hold_until = admission_hold_expiry(
        record,
        structural_grace=structural_grace,
        choice_attributed_grace=choice_attributed_grace,
        attributed_grace=attributed_grace,
    )
    if hold_until is None:
        return True
    return now_mono < hold_until


def shim_heartbeat_alive(
    shim_seen_at: float | None, *, now_mono: float, idle_ttl: float = 30.0,
) -> bool:
    return shim_seen_at is not None and now_mono - shim_seen_at < idle_ttl


def release_idle_admission_record(
    record: dict[str, Any],
    *,
    now_mono: float,
    now_wall: float,
    shim_alive: bool,
    idle_ttl: float = 30.0,
    live_multiplier: float = 4.0,
) -> bool:
    idle_since = float(record.get("last_event_at", record.get("applied_elapsed_at", now_mono)))
    idle_for = now_mono - idle_since
    if idle_for < idle_ttl:
        return False
    if shim_alive:
        if idle_for < idle_ttl * live_multiplier:
            return False
        record["gate_released_by"] = "idle_ttl_live_shim"
    else:
        record["gate_released_by"] = "abandoned_shim"
    record["gate_released"] = True
    record["gate_released_at"] = now_wall
    touch_transaction(record)
    return True


def settle_transaction_record(record: dict[str, Any]) -> bool:
    """Move *record* to ``settled`` (or fail an incomplete drag observation).

    Returns True when *record* settled, False when drag observation failed.
    """
    if record.get("operation") == "drag":
        if (
            record.get("drag_render_pending") is not False
            or not record.get("settle_observed")
            or record.get("gesture_completed") is not True
        ):
            fail_drag_observation_record(record, "completion_observation_superseded")
            return False
        record["settled_by"] = "drag_render_completed"
    record.pop("gate_released", None)
    record.pop("gate_released_by", None)
    record.pop("gate_released_at", None)
    retire_act_record(record, "settled", delivery=DELIVERY_SENT)
    return True


def finalize_transaction_if_quiet(
    record: dict[str, Any],
    *,
    now_mono: float,
    now_wall: float,
    click_timeout: float = 10.0,
    structural_grace: float = 0.75,
    choice_attributed_grace: float = 15.0,
    attributed_grace: float = 5.0,
    shim_seen_at: float | None = None,
    idle_ttl: float = 30.0,
    live_multiplier: float = 4.0,
) -> tuple[bool, str | None, float | None]:
    """Advance an applied transaction at a settle boundary, timeout, or idle gate.

    Returns ``(changed, action, settled_at)`` where ``action`` is one of
    ``"failed_drag"``, ``"failed_click"``, ``"settled"``, ``"released_gate"``, or ``None``.
    """
    if record.get("transaction_state") != "applied":
        return False, None, None
    if record.get("operation") == "drag" and not record.get("settle_observed"):
        if now_mono - float(record.get("applied_elapsed_at", now_mono)) >= click_timeout:
            fail_drag_observation_record(record, "render_observation_timeout")
            return True, "failed_drag", None
        return False, None, None
    if (
        click_render_unconfirmed(record)
        and record.get("click_render_floor") is not None
        and now_mono - float(record.get("applied_elapsed_at", now_mono)) >= click_timeout
    ):
        fail_click_observation_record(record, "render_observation_timeout")
        return True, "failed_click", None
    if record.get("settle_observed"):
        observed_at = float(record.get("settle_observed_at", now_mono))
        grace = transaction_settle_grace(
            record,
            structural_grace=structural_grace,
            choice_attributed_grace=choice_attributed_grace,
            attributed_grace=attributed_grace,
        )
        if now_mono - observed_at < grace:
            return False, None, None
        settled_at = observed_at + grace
        if settle_transaction_record(record):
            return True, "settled", settled_at
        return True, "failed_drag", None
    if record.get("gate_released"):
        return False, None, None
    alive = shim_heartbeat_alive(shim_seen_at, now_mono=now_mono, idle_ttl=idle_ttl)
    if release_idle_admission_record(
        record,
        now_mono=now_mono,
        now_wall=now_wall,
        shim_alive=alive,
        idle_ttl=idle_ttl,
        live_multiplier=live_multiplier,
    ):
        return True, "released_gate", None
    return False, None, None


def compact_transaction_record(record: dict[str, Any], *, total_events: int) -> bool:
    """Collapse a terminal, fully drained transaction into a tombstone."""
    if record.get("compacted"):
        return False
    if record.get("transaction_state") not in {"settled", "failed", "rejected"}:
        return False
    if int(record.get("drain_index", 0) or 0) < total_events:
        return False
    record["event_count"] = int(record.get("events_truncated", 0) or 0) + total_events
    for key in list(record.keys()):
        if key not in TOMBSTONE_KEYS:
            del record[key]
    record["events"] = []
    record["drain_index"] = 0
    record["compacted"] = True
    touch_transaction(record)
    return True


# ---------------------------------------------------------------------------
# Rewind-nonce landing capture state machine
# ---------------------------------------------------------------------------


def keep_rewind_landing(
    landings: OrderedDict[str, dict[str, Any]],
    nonce: str,
    record: dict[str, Any],
    *,
    max_landings: int = MAX_REWIND_LANDINGS,
) -> None:
    landings[nonce] = record
    landings.move_to_end(nonce)
    while len(landings) > max_landings:
        landings.popitem(last=False)


def abandon_rewind_landing(
    landings: OrderedDict[str, dict[str, Any]],
    nonce: str | None,
    *,
    max_landings: int = MAX_REWIND_LANDINGS,
) -> None:
    """Record once that no landing will be kept for *nonce*."""
    if isinstance(nonce, str) and nonce and nonce not in landings:
        keep_rewind_landing(landings, nonce, dict(abandoned=True), max_landings=max_landings)


def capture_rewind_landing(
    landings: OrderedDict[str, dict[str, Any]],
    awaiting: str | None,
    capture: dict[str, Any] | None,
    event: dict[str, Any],
    *,
    pending_type: str | None = None,
    max_landings: int = MAX_REWIND_LANDINGS,
    max_rows: int = REWIND_LANDING_ROWS,
) -> tuple[str | None, dict[str, Any] | None]:
    """Advance ``(awaiting, capture)`` and update ``landings`` for *event*."""
    etype = event.get("type")
    nonce = event.get("rewind_nonce")
    if etype == "command_result":
        receipt_nonce = event.get("nonce")
        if (
            event.get("command") == "rewind"
            and event.get("success") is True
            and not event.get("execution_pending")
            and isinstance(receipt_nonce, str)
            and receipt_nonce
            and receipt_nonce not in landings
            and (capture or {}).get("nonce") != receipt_nonce
        ):
            abandon_rewind_landing(landings, awaiting, max_landings=max_landings)
            awaiting = receipt_nonce
    elif (
        etype == "game_resumed"
        and event.get("reason") == "rollback"
        and isinstance(nonce, str)
        and nonce
    ):
        if awaiting != nonce:
            abandon_rewind_landing(landings, awaiting, max_landings=max_landings)
        awaiting = None
        if capture is not None:
            abandon_rewind_landing(landings, capture["nonce"], max_landings=max_landings)
        capture = dict(nonce=nonce, rows=[dict(event)])
        return awaiting, capture
    elif etype in ("game_resumed", "game_started", "left_to_title", "game_ended", "load_ready"):
        abandon_rewind_landing(landings, awaiting, max_landings=max_landings)
        awaiting = None
        if capture is not None:
            abandon_rewind_landing(landings, capture["nonce"], max_landings=max_landings)
        return awaiting, None

    if capture is None:
        return awaiting, capture
    if etype == "game_state":
        notice_serial = capture["rows"][0].get("timeline_serial")
        if (
            type(notice_serial) is int
            and type(event.get("timeline_serial")) is int
            and event["timeline_serial"] < notice_serial
        ):
            return awaiting, capture
        status = event.get("playback_status")
        if (
            isinstance(status, dict)
            and status.get("rewind_nonce") == capture["nonce"]
            and status.get("pause_reason") in ("held_for_advance", "fixed_rollback")
        ):
            keep_rewind_landing(
                landings,
                capture["nonce"],
                dict(
                    rows=capture["rows"],
                    status=dict(status),
                    frame_seq=event.get("_seq"),
                    truncated=bool(capture.get("truncated")),
                    pending_type=pending_type,
                ),
                max_landings=max_landings,
            )
        else:
            abandon_rewind_landing(landings, capture["nonce"], max_landings=max_landings)
        return awaiting, None

    if len(capture["rows"]) < max_rows:
        capture["rows"].append(dict(event))
    else:
        capture["truncated"] = True
    return awaiting, capture
