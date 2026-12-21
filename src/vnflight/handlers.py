"""Shared tool handlers for vnflight MCP servers.

This module contains the core logic for each game tool (wait, act,
screenshot, state, etc.).  The vnflight MCP server and CLI use these
handlers; a custom integration can reuse them, extending behaviour
through hooks.

Internal call deadlines and issue times use time.monotonic() throughout the
frontends, hooks, lane and client. They never cross a process or wire boundary;
wire expiries and persisted timestamps use epoch time instead.

Usage::

    ctx = HandlerContext(client)
    ctx.hooks.format_screenshot = my_downscaler
    result = handle_tool(ctx, "wait", {"timeout": 60})
"""

from __future__ import annotations

from .call_scope import cancellation_requested
from .action_outcome import DELIVERY_NOT_SENT, refusal
from .render_text import display_number, render_game_label, render_game_text
from .delivery_ownership import (_VISIBLE_STORY_EVENT_TYPES, _DECISION_EVENT_TYPES,
                                 _PREFETCH_BOOKKEEPING_EVENT_TYPES, ActionDeliveryOwnership,
                                 row_shown_in_story_order)
from .decision import DecisionRef, decision_still_valid
from .save_names import _save_slot_from_display_name
from .action_outcome import _session_ended_text
from .action_surface import auto_reading_line, playback_in_progress, line_awaits_click, line_held_by_playback, playback_shortcut, request_decision_id, selectable_row
from .shim_schema import ADJUSTMENT_RESULT_FIELDS, DRAG_RESULT_FIELDS, EXTERNAL_LINK_RESULT_FIELDS, TIMER_RESULT_FIELDS, transport_health
from .presentation import (presentation_value, presentation_snapshot, presentation_decision,
                           set_presentation, copy_presentation, clear_presentation)
from .presented_table import (_pending_request_id, _formatted_pending_labels, _displayed_pending_labels,
    _COMPOSING_ACT_RESPONSE, _COMPOSING_PUBLIC_RESPONSE, AWAITING_SUCCESSOR,
                              HeldRead, KEEP_BINDING, UNBOUND_NUMBERS_GUIDANCE, clear_binding, mark_epoch,
                              private_read, publish, PresentedTable, read_table, rendered_binding,
                              reply_kind, retry_number, same_row, sections_table, set_binding, shown_fence,
                              shown_target_current, table_record, unbound_menu_labels)

import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .act_settle import (
    navigation_receipt_completed,
    drag_receipt_completed,
    _ACT_POST_ACTION_MIN_WAIT_FLOOR,
    _ACT_SETTLE_CONTINUE,
    _ACT_PRE_GAMEPLAY_WAIT_SECONDS,
    _ACT_SETTLE_HANDBACK_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_QUIET_SECONDS,
    ACT_STORY_PAUSE_SECONDS,
    _ACT_SETTLE_STORY_HANDBACK,
    act_story_handback_hint,
    note_wait_again,
    _ACT_STORY_HANDBACK_SECONDS,
    CALL_BUDGET_SECONDS,
    WAIT_IDLE_SECONDS, STORY_CAP_SECONDS, STORY_READ_SECONDS, STORY_COMPOSITION_SECONDS,
    story_handback_seconds,
    _STORY_ENTRY_LABELS,
    _ActSettleEvidence,
    _act_settle_deadline,
    _act_settle_positive_verdict,
    _act_settle_verdict,
    _mark_act_story_continues,
    _post_action_sample_is_after,
)
from .client import (
    _save_preflight_refusal,
    _command_observation_unavailable,
    unclaimed_reservation_error,
    actionable_state_snapshot,
    actionable_snapshots_equivalent,
    drain_stale_pending_request,
)
from .lib import (
    OPERATOR_SETTING_REASONS,
    LAUNCH_AUTO_ADVANCE_REASON,
    playback_profile_settings,
    BRIDGE_READINESS_TIMEOUT_S,
    _load_config,
    _single_file_artifact,
    _validated_setting_application_receipt,
)
from .lifecycle import has_actionable_screen_buttons, item_is_disabled
from .presentation import (
    _join_story_text,
    render_sections,
    section_identities,
    merge_story_rows,
    is_story_progress,
    public_story_rows,
)
from .format import (
    DECISION_FIELDS,
    SCREEN_FIELDS,
    build_wait_data,
    _inventory_unchanged_snapshot,
    _is_restored_inventory,
    automatic_scene_hint,
    discovery_wait_suffix,
    names_tool,
    tool_ref,
    format_wait_text,
    format_event,
    build_state_data,
    prompt_screens,
    format_state_text,
    format_pending_text,
    categorize_buttons,
    button_label_for_display_index,
    _button_is_disabled,
    _resolve_label_interaction,
    _normalize_interaction_disabled,
    resolve_with_shown_choices,
    choice_label_for_display,
    pending_interaction_label,
    pending_numbered_choice_count,
    numbered_button_count,
    _declared_modal_overlay_tags,
    modal_overlay_panel_name,
    _is_suppressed_pending_choice,
    _normalize_label,
    _pending_from_choice_interactions,
)
from .overlay_presentation import (
    OverlayPresentationState,
    _ACTIVE_PRESENTATION_INVOCATION,
    _OVERLAY_DELIVERIES_KEY,
    _SCREEN_TEXT_BEFORE_STORY_KEY,
    _STORY_RENDER_SECTIONS_KEY,
    _book_drained_overlay_events,
    _carry_overlay_deliveries_into,
    _claim_prefetched_screen_text_snapshot,
    _drop_rendered_screen_occurrence_events,
    _game_state_proves_overlay_closed,
    _get_screen,
    _merge_overlay_delivery_records,
    _merge_passive_overlay_text,
    _merge_story_render_sections_by_bridge_sequence,
    _order_overlay_deliveries_by_sections,
    _overlay_delivery_records,
    _render_overlay_deliveries,
    _passive_overlay_delta,
    _passive_overlay_rows,
    _passive_overlay_rows_by_screen,
    _render_story_section_plan,
    _render_value_text,
    _reset_timeline_context,
    _screen_has_choice_buttons,
    _story_render_sections,
)
from .presentation_lane import (
    _PresentationSuperseded,
    _preemptible_on_events,
    presentation_wait,
    run_presentation_transition,
    run_public_tool,
)
from .settle import (
    button_labels,
    is_single_enter_screen,
    poll_preserving_events,
    rendered_action_surface_signature,
    rendered_ended,
    rendered_state_signature,
    screen_signature,
    wait_for_stable_change,
)


_TRANSIENT_ACT_RECOVERY_WAIT_CAP = 10
_STORY_TRANSITION_DRAIN_CHUNK_SECONDS = 8.0

# Transaction metadata is ADDITIVE (spec criterion 4): the wait formatter owns
# the agent-facing envelope.  Only these scalar identity fields are promoted to
# the top level; everything else stays namespaced under result["transaction"].
# `pending` is deliberately NOT here — the formatter's `pending` is the rendered
# "--- CHOICE REQUIRED ---" block and ~10 internal branches read it as the
# decision-point signal; the transaction's `pending` is a derived boolean and
# reaches callers as `transaction_pending` / `transaction["pending"]`.
_TRANSACTION_PROMOTED_KEYS = ("action_nonce", "action_id", "transaction_state", "outcome_unconfirmed",
                              "binding_validation", "binding_counts", "target_hovered", "click_executed",
                              "execution_applied", "delivery", "observation_unconfirmed", "retry_safe",
                              "mutation_may_have_applied",
                              *sorted(ADJUSTMENT_RESULT_FIELDS | DRAG_RESULT_FIELDS | EXTERNAL_LINK_RESULT_FIELDS | TIMER_RESULT_FIELDS))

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

# Raw settle snapshots are diagnostics, not agent-facing text: they duplicate
# the whole pending request and the whole screen scrape into every act result.
_TRANSACTION_VIEW_DROPPED_KEYS = ("settled_pending", "settled_screen", "events")

# A formatted act result is not itself a transaction view. When an older or
# partial path omitted result["transaction"], recover only the lifecycle and
# resolution fields that are legitimately promoted to the result envelope.
# In particular, top-level ``pending`` is rendered choice text, not the
# transaction's boolean pending flag.
_TRANSACTION_RESULT_RECOVERY_KEYS = (
    "action_nonce", "action_id", "transaction_state", "reset_generation",
    "submitted_target", "resolved_as", "resolved_label", "label",
    "request_id", "error", "reason",
    "binding_validation", "binding_counts", "target_hovered", "click_executed",
    "execution_applied", "delivery", "observation_unconfirmed", "retry_safe", "observation_reason",
    *sorted(ADJUSTMENT_RESULT_FIELDS | DRAG_RESULT_FIELDS | EXTERNAL_LINK_RESULT_FIELDS | TIMER_RESULT_FIELDS),
)


def _transaction_view(transaction: Any) -> dict | None:
    """Strip the noisy raw snapshots off a bridge transaction view."""
    if not isinstance(transaction, dict) or not transaction:
        return None
    return {
        key: value for key, value in transaction.items()
        if key not in _TRANSACTION_VIEW_DROPPED_KEYS
    }


def _reconcile_readback_fields(record: dict) -> None:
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


def _apply_transaction_to_output(out: dict, transaction: dict | None) -> None:
    """Attach transaction metadata without overwriting formatted output."""
    if not transaction:
        return
    from .action_outcome import transaction_lookup_evidence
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
    if ((transaction.get("recovery_required") or out.get("recovery_required"))
            and state in {"applied", "settled", "failed", "rejected"}):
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
        out.update(ok=False, success=False, recovery_required=True,
                   outcome_unconfirmed=True, retry_safe=False)
        out["error"] = transaction.get("error") or (
            "Native execution is unconfirmed. Recover delivery and wait on the original nonce; "
            "ask the game owner to stop and relaunch it if it cannot respond.")
        out["reason"] = transaction.get("reason")
    if transaction.get("transaction_state") in {"failed", "rejected"}:
        # The initial submission acknowledgement is optimistic.  A later
        # authoritative transaction view must not leave those booleans true.
        _normalize_terminal_act_result(out)
    _surface_external_link_uncertainty(out)


def _surface_external_link_uncertainty(result: dict) -> None:
    transaction = result.get("transaction") or {}
    if not (result.get("external_link_returned") and result.get("opened") is False
            and (result.get("outcome_unconfirmed") or transaction.get("outcome_unconfirmed"))):
        return
    # The successful URL-return envelope does not carry a native error.
    # Its retained uncertainty flag still proves that the callback may
    # have run effects before reaching the blocked opener.
    notice = ("The external URL was not opened. Earlier action effects may have run; "
              "do not repeat the action just to open the URL.")
    previous = result.get("warning")
    previous = previous if isinstance(previous, str) else ""
    if notice not in previous:
        result["warning"] = notice + (" " + previous if previous else "")


def _normalize_terminal_act_result(result: dict) -> None:
    """Replace admission optimism once the transaction is terminal-failed."""
    state = result.get("transaction_state")
    if state not in {"failed", "rejected"}:
        return
    result["ok"] = False
    result["success"] = False
    warning = result.get("warning")
    if isinstance(warning, str) and warning.startswith((
        "The choice resolved,",
        "The action was accepted, but its result is still settling.",
        "Available output is shown.",
        "The successor menu is visible, but the prior action is still settling.",
        "The transaction is still settling.",
        "The action was submitted, but execution is not confirmed.",
    )):
        result.pop("warning", None)
    # ``status`` can also contain formatted stats/inventory occurrences. Only
    # replace the admission-layer word, never a real delivered status line.
    admission_status = result.get("status")
    if (isinstance(admission_status, str)
            and admission_status in {"accepted", "submitted"}):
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
        if (result.get("action_nonce")
                and transaction.get("action_nonce") == result["action_nonce"]
                and transaction.get("reason") is not None):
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
                    "do not repeat this drag.")
                return
            result.update(execution_applied=True, click_executed=True,
                          observation_unconfirmed=True, outcome_confirmed=False, retry_safe=False)
            result["error"] = transaction.get("error")
            # The click ran; only its result went unobserved. Retrying would
            # run it twice, and the story that follows shows what it did.
            result["message"] = (
                "The click ran; its result was not observed directly. Do not repeat it; "
                "read the story with {}.".format(tool_ref("wait")))


def _transaction_from_result(result: dict) -> dict:
    """Recover transaction metadata from a formatted act result."""
    transaction = {
        key: result[key]
        for key in _TRANSACTION_RESULT_RECOVERY_KEYS
        if key in result
    }
    pending = result.get("transaction_pending")
    if isinstance(pending, bool):
        transaction["pending"] = pending
    return transaction


# ---------------------------------------------------------------------------
# Client protocol — anything with BridgeClient-like methods
# ---------------------------------------------------------------------------

class GameClient(Protocol):
    """Minimal interface that both BridgeClient and Session satisfy."""

    def wait(self, timeout: int = 60, **kw) -> Any: ...
    def pending(self) -> dict | None: ...
    def act(self, target: int | str) -> dict: ...
    def input_text(
        self,
        text: str,
        *,
        deadline: float | None = None,
        request_id: str | None = None,
    ) -> dict: ...
    def screenshot(self, *, timeout: float = 10.0, marks: bool = True) -> str | None: ...
    def state(self) -> dict: ...
    def transcript(self, last: int = 20) -> list[dict] | None: ...
    def command(self, name: str, **kwargs: Any) -> dict: ...
    def _get(self, path: str, timeout: float = 5.0) -> tuple[int, dict | None]: ...


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

@dataclass
class Hooks:
    """Extension points for tool handlers.

    Each hook is optional (None = no-op / use default).
    Hooks can be replaced or chained by an integration.
    """

    # screenshot: transform image bytes (e.g. downscale).
    # fn(base64_png) -> base64_png
    format_screenshot: Callable[[str], str] | None = None

    # wait: called for each *batch* of events during wait (streaming)
    # AND once per idle main-loop iteration with an empty list (so
    # peek-only callbacks can interrupt even in quiet bridge states).
    # fn(batch: list[dict]) -> Any
    # Return a truthy value to ask wait() to return early with
    # ``WaitResult.interrupted=True``; return None / falsy to continue.
    # An integration can use the truthy-return to interrupt a long wait when
    # an operator message lands; pure forwarding callbacks just
    # forward non-empty batches and return None on the empty tick.
    on_event: Callable[[list[dict]], Any] | None = None

    # wait: post-process the structured wait data before formatting.
    # fn(data, result) -> data
    after_wait: Callable[[dict, Any], dict] | None = None

    # act: post-process after action is taken.
    # fn(action_type, target, result) -> result
    after_act: Callable[[str, str, dict], dict] | None = None

    # mutating gameplay action: called immediately before the handler
    # forwards an action to the bridge/shim. Integrations can use this as a
    # gateway to pace a visible UI before the game state changes.
    # fn(tool_name, payload) -> None
    before_action: Callable[[str, dict], None] | None = None

    # state: post-process structured state data.
    # fn(data) -> data
    after_state: Callable[[dict], dict] | None = None

    # save/load: post-process after save or load command.
    # fn(command_name, result) -> result
    after_command: Callable[[str, dict], dict] | None = None

    # lifecycle: run a vnflight CLI command.
    # fn(*args, timeout) -> {"ok": True, "output": str} or {"error": str}
    run_cli: Callable[..., dict] | None = None

    # MCP: lazily attach the shared client before a live-game call. This runs
    # inside the presentation-call lane so it cannot rebind an active call.
    ensure_attached: Callable[[], None] | None = None


# ---------------------------------------------------------------------------
# Handler context
# ---------------------------------------------------------------------------

@dataclass
class HandlerContext:
    """Holds the client and hooks for a tool handler session."""

    client: Any  # GameClient
    hooks: Hooks = field(default_factory=Hooks)
    # Default for act(wait=...): when True, act() automatically
    # follows up with wait() and merges the results.
    act_wait: bool = True
    # Auto-retry of provably transient pre-dispatch refusals. None falls back
    # to VNFLIGHT_ACT_AUTO_RETRY / _LIMIT / VNFLIGHT_ACT_RETRY_NOTES, then to
    # the defaults (on, one retry, notes off).
    act_auto_retry: bool | None = None
    act_auto_retry_limit: int | None = None
    act_retry_notes: bool | None = None
    output_format: str = "text"
    available_tools: frozenset[str] | None = None
    # Anomaly visibility for agent-facing renders: "off", "errors"
    # (game failures only, the default) or "all". Set by set_format.
    anomaly_visibility: str = "errors"
    # Story window in seconds for act()/wait() set by set_format for this
    # session; None uses the configured default (_story_window).
    story_window: float | None = None
    # MCP's optional image delivery. CLI text rendering leaves this unset.
    visual_delivery: Any = field(default=None, repr=False)
    visual_reply_prepare: Any = field(default=None, repr=False)
    reader_continuation: Any = field(default=None, repr=False)
    reader_attach_pending: Any = field(default=None, repr=False)
    # Every occurrence ledger this session owns: booked overlay panel,
    # pending/durable/provisional delivery records, callback mirrors and the
    # presentation receipts that suppress a replay. They are cleared together
    # through the state object's reset()/baseline(), never field by field.
    overlay: OverlayPresentationState = field(
        default_factory=OverlayPresentationState, repr=False)
    # Public calls that can consume or expose story state are serialized per
    # game before their handlers run. A later call therefore cannot consume
    # bridge rows while an earlier response is still being composed.
    _presentation_call_lock: Any = field(
        default_factory=threading.Lock, repr=False)
    _lifecycle_call_lock: Any = field(default_factory=threading.Lock, repr=False)
    _lifecycle_call_name: str | None = field(default=None, repr=False)
    _presentation_call_thread: int | None = field(default=None, repr=False)
    _presentation_wait_owner: Any = field(default=None, repr=False)
    _presentation_owner_lock: Any = field(default_factory=threading.Lock, repr=False)
    # Diagnostic lease for the serialized presentation lane. The lock remains
    # fail-closed; if a handler wedges, overlapping callers receive the owner
    # and age instead of an opaque refusal that looks identical forever.
    _presentation_call_name: str | None = field(default=None, repr=False)
    _presentation_call_started_at: float = field(default=0.0, repr=False)
    _presentation_call_watchdog_seconds: float = field(
        default=305.0, repr=False)
    _presentation_call_watchdog_at: float = field(default=0.0, repr=False)
    # Lifecycle tools (stop/launch/bridge_connect) must stay reachable while
    # the lane is wedged, otherwise an agent whose `wait timeout=300` is stuck
    # on a dead game has no escape short of killing the MCP process. Setting
    # this asks the live observation to abandon itself at its next poll; the
    # incoming lifecycle call clears it once it owns the lane.
    _presentation_lane_preempt: Any = field(
        default_factory=threading.Event, repr=False)
    # How long a lifecycle tool waits for the interrupted owner to hand the
    # lane back before it proceeds anyway. A wait poll is capped at 5s, so the
    # default leaves one full poll plus scheduling margin.
    _presentation_preempt_wait_seconds: float = field(
        default=8.0, repr=False)
    # Bumped whenever a lifecycle call proceeds without the lane. A handler
    # that was composing across that bump is describing a game that is gone:
    # its rows must never be released and its ledger writes are discarded.
    _presentation_lane_epoch: int = field(default=0, repr=False)
    # A process-local CLI context cannot carry provisional latest-screen rows
    # into the next command. It disables look-ahead and relies on durable
    # events; persistent MCP contexts keep the default.
    allow_live_overlay_lookahead: bool = field(default=True, repr=False)
    # Typed text per input-confirmation hook nonce, so a late hook row can
    # name its input. Bounded; see _remember_input_hook_text.
    _input_hook_texts: dict = field(default_factory=dict, repr=False)
    # Labels of sole options the shim took automatically since the agent last
    # saw a real decision. A state sample from the auto-skip delay can outlive
    # the take in any later composition step.
    _auto_taken_labels: set = field(default_factory=set, repr=False)
    config: dict | None = field(default=None, repr=False)
    games_dir: str | None = None
    # Non-zero while handle_act composes. Its internal settle waits render
    # candidate output that may never reach the caller, so they must not
    # rewrite the numeric binding; the composed act response is bound once,
    # by _bind_returned_pending. See presented_table.publish (kind "read").

    def __post_init__(self) -> None:
        register = getattr(self.client, "on_binding_reset", None)
        if callable(register):
            register(self._reset_binding_presentation)

    def _reset_binding_presentation(self) -> None:
        self.overlay.reset()
        self.overlay.timeline_source_sequences = {}
# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _coerce_bool(value: Any, default: bool = False) -> bool:
    """Coerce a tool param to bool, tolerating string forms.

    Boolean MCP/JSON params sometimes arrive as strings ("false", "0").
    A bare truthiness test treats any non-empty string as True, which
    silently flips ``wait:false`` back into waiting — so normalize the
    common falsy spellings explicitly.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def _reconcile_applied_timeline_jump(
    ctx: HandlerContext, *, detach_slot: bool = False,
) -> None:
    """Perform no-I/O bookkeeping after an applied load or launch."""
    _reset_timeline_context(
        ctx,
        clear_client_prefetch=detach_slot,
        # Same-slot loads may complete before /state exposes the increment.
        # Retain generation-qualified ownership until that authoritative read
        # prunes it; detached/rebound slots share no occurrence identity.
        clear_client_action_delivery=detach_slot,
    )
    ctx.overlay.timeline_source_sequences = {}
    client = ctx.client
    if detach_slot:
        # A detached reservation no longer owns any command recovery.
        # Same-slot loads, including their outstanding receipt, stay intact.
        reset = getattr(client, "reset_binding", None)
        if callable(reset):
            reset()
        client.cursor = 0
    client._last_poll_pending = None
    if detach_slot:
        client.slot_prefix = ""


def _latest_fresh_timeline_boundary(
    ctx: HandlerContext, events: list[dict] | None,
) -> dict | None:
    """Return the newest lifecycle marker not yet seen by the handler."""
    latest = None
    for event in events or []:
        if not isinstance(event, dict) or event.get("type") not in {
            "game_started", "game_resumed",
        }:
            continue
        source_id = str(event.get("_source_id") or "legacy")
        source_seq = event.get("_source_seq")
        if type(source_seq) is not int:
            source_seq = event.get("_seq")
        if (
            type(source_seq) is int
            and source_seq > ctx.overlay.timeline_source_sequences.get(source_id, 0)
        ):
            latest = event
    return latest


def _timeline_boundary_action_owners(
    ctx: HandlerContext,
    events: list[dict] | None,
    *,
    fallback_action_nonce: str | None = None,
    fallback_action_id: object = None,
) -> tuple[str | None, set[str], object]:
    """Return every active action not proven older than a fresh boundary."""
    latest_boundary = _latest_fresh_timeline_boundary(ctx, events)
    if latest_boundary is None:
        return None, set(), None
    boundary_action_id = latest_boundary.get("action_id")
    try:
        normalized_boundary_id = int(boundary_action_id or 0)
    except (TypeError, ValueError):
        normalized_boundary_id = 0

    client = ctx.client
    action_nonces_for_boundary = getattr(
        client, "action_nonces_for_boundary", None)
    if callable(action_nonces_for_boundary) and normalized_boundary_id > 0:
        preserve_action_nonces = set(
            action_nonces_for_boundary(normalized_boundary_id))
    elif normalized_boundary_id <= 0:
        # Without a monotonic action id there is no proof that any unresolved
        # action belongs to the abandoned timeline. Keep all of them and let a
        # later authoritative receipt establish ownership.
        preserve_action_nonces = set(
            getattr(client, "_active_action_nonces", ()) or ())
    else:
        preserve_action_nonces = set()
        try:
            normalized_fallback_id = int(fallback_action_id or 0)
        except (TypeError, ValueError):
            normalized_fallback_id = 0
        if (
            fallback_action_nonce is not None
            and normalized_fallback_id == normalized_boundary_id
        ):
            preserve_action_nonces.add(fallback_action_nonce)

    mark_boundary_floor = getattr(client, "mark_action_boundary_floor", None)
    if callable(mark_boundary_floor) and normalized_boundary_id > 0:
        mark_boundary_floor(preserve_action_nonces, normalized_boundary_id)
    preserve_action_nonce = (
        next(iter(preserve_action_nonces))
        if len(preserve_action_nonces) == 1 else None
    )
    return (
        preserve_action_nonce,
        preserve_action_nonces,
        normalized_boundary_id if normalized_boundary_id > 0 else None,
    )


def _observe_timeline_boundaries(
    ctx: HandlerContext,
    events: list[dict] | None,
    *,
    preserve_action_nonce: str | None = None,
    preserve_action_nonces: set[str] | None = None,
    preserve_action_id: object = None,
    observed_state: dict | None = None,
) -> None:
    """Reset timeline-local ledgers once for each fresh lifecycle marker."""
    latest_boundary = _latest_fresh_timeline_boundary(ctx, events)
    for event in events or []:
        if not isinstance(event, dict):
            continue
        source_id = str(event.get("_source_id") or "legacy")
        source_seq = event.get("_source_seq")
        if type(source_seq) is not int:
            source_seq = event.get("_seq")
        if type(source_seq) is not int:
            continue
        previous = ctx.overlay.timeline_source_sequences.get(source_id, 0)
        is_fresh = source_seq > previous
        if is_fresh:
            ctx.overlay.timeline_source_sequences[source_id] = source_seq
    if latest_boundary is None:
        return
    try:
        event_action_id = int(latest_boundary.get("action_id", 0) or 0)
        owner_action_id = int(preserve_action_id or 0)
    except (TypeError, ValueError):
        event_action_id = 0
        owner_action_id = 0
    owner_matches = (
        event_action_id == owner_action_id
        if event_action_id > 0 else preserve_action_id is None
    )
    boundary_owner_nonce = preserve_action_nonce if owner_matches else None
    boundary_owner_nonces = (
        set(preserve_action_nonces or ()) if owner_matches else set()
    )
    # Production client paths have already observed this lifecycle boundary
    # before filtering and recording the returned rows. Preserve that fresh
    # occurrence ownership while resetting abandoned presentation state.
    rescued = set(ctx.overlay.transcript_rescued_seqs)
    # A command wait can already have fetched the new timeline, advancing the
    # stream cursor past it. Discarding that buffer would lose the story for
    # good. Bridge positions distinguish it from the abandoned timeline.
    # Unread story fetched before a rollback or restart marker is kept as
    # well: the game showed it first, and a wait reading the same rows in one
    # batch prints them ahead of the marker. A load abandons that story; its
    # lines are counted for the usual skip notice, never dropped silently.
    boundary_seq = latest_boundary.get("_seq")
    is_load = (latest_boundary.get("type") == "game_resumed"
               and latest_boundary.get("reason") == "load")
    from .format import ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES
    held = [event for event in getattr(ctx.client, "_prefetched_events", ())
            if isinstance(event, dict)]
    kept = [
        event for event in held
        if (
            # Endings and lifecycle facts are history, never stale presentation.
            event.get("type") in (ENDING_ROW_TYPE, "game_started")
            or event.get("type") in LIFECYCLE_ROW_TYPES
            or (not is_load and event.get("type") in _VISIBLE_STORY_EVENT_TYPES)
            or (type(boundary_seq) is int
                and type(event.get("_seq")) is int and event["_seq"] >= boundary_seq))
    ]
    note_abandoned = getattr(ctx.client, "_note_abandoned_unread", None)
    if callable(note_abandoned):
        kept_ids = {id(event) for event in kept}
        note_abandoned([event for event in held if id(event) not in kept_ids])
    ActionDeliveryOwnership._retain_held_events(ctx.client, kept)
    # A fresh CLI context may encounter the start marker again after the
    # caller has already seen that very game's controls.
    prior = table_record(ctx.client)
    same_start = bool(latest_boundary.get("type") == "game_started"
                      and observed_state and prior and prior.get("decision") and prior.get("snapshot")
                      and prior["decision"] == observed_state.get("decision")
                      and prior.get("snapshot") == actionable_state_snapshot(observed_state))
    _reset_timeline_context(
        ctx,
        preserve_number_table=same_start,
        clear_client_prefetch=False,
        clear_client_action_delivery=False,
        preserve_client_action_nonce=boundary_owner_nonce,
        preserve_client_action_nonces=boundary_owner_nonces,
    )
    ctx.overlay.transcript_rescued_seqs.update(rescued)


def _call_with_timeout(method: Callable, timeout: float):
    """Pass a bounded timeout when the client method supports that contract."""
    try:
        parameters = inspect.signature(method).parameters.values()
        supports_timeout = any(
            parameter.name == "timeout"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )
    except (TypeError, ValueError):
        supports_timeout = True
    if supports_timeout:
        return method(timeout=max(0.0, timeout))
    return method()




def _choice_candidate_key(item: Any) -> tuple[str, str, str]:
    if isinstance(item, dict):
        label = str(item.get("label") or item.get("caption") or "")
        annotation = str(item.get("annotation") or "")
        choice_id = str(item.get("id") or "")
        return label, annotation, choice_id
    return str(item), "", ""


def _add_choice_candidate(items: list, seen: dict, item: Any) -> None:
    key = _choice_candidate_key(item)
    if not key[0]:
        return
    if key in seen:
        return
    has_alias_data = bool(key[1] or key[2])
    plain_key = (key[0], "", "")
    if has_alias_data and plain_key in seen:
        idx = seen.pop(plain_key)
        items[idx] = item
        seen[key] = idx
        return
    if not has_alias_data:
        for existing in seen:
            if existing[0] == key[0] and (existing[1] or existing[2]):
                return
    items.append(item)
    seen[key] = len(items) - 1


def _pending_choice_items(state: dict) -> list:
    pending = (state or {}).get("pending_request") or {}
    items = []
    seen = {}
    for item in pending.get("full_items") or []:
        if not isinstance(item, dict):
            continue
        if _is_suppressed_pending_choice(item):
            continue
        if item.get("is_caption") or item.get("caption") or item.get("is_disabled") or item.get("disabled"):
            continue
        label = item.get("label")
        if label:
            _add_choice_candidate(items, seen, item)
    for choice in pending.get("choices") or []:
        if _is_suppressed_pending_choice(choice) or (isinstance(choice, dict) and any(choice.get(k) for k in ("caption", "is_caption", "disabled", "is_disabled"))):
            continue
        _add_choice_candidate(items, seen, choice)
    try:
        rendered_pending = build_state_data(state).get("pending") or {}
        for choice in rendered_pending.get("choices") or []:
            if isinstance(choice, dict) and (
                    choice.get("is_caption") or choice.get("caption")
                    or choice.get("is_disabled") or choice.get("disabled")
                    or _is_suppressed_pending_choice(choice)):
                continue
            _add_choice_candidate(items, seen, choice)
    except Exception:
        pass
    for itr in ((state or {}).get("game_state") or {}).get("interactions", []):
        if not isinstance(itr, dict) or itr.get("type") != "choice" or itr.get("disabled") or itr.get("caption"):
            continue
        label = itr.get("display_label") or itr.get("label")
        if not label:
            continue
        candidate = {"label": label}
        for key in ("annotation", "id", "index"):
            if itr.get(key) is not None:
                candidate[key] = itr[key]
        _add_choice_candidate(items, seen, candidate)
    return items


def _button_labels(screen: dict | None) -> list[str]:
    return button_labels(screen)


def _is_single_enter_screen(screen: dict | None) -> bool:
    return is_single_enter_screen(screen)


def _refresh_single_enter_screen(
    ctx: HandlerContext,
    screen: dict | None,
    gs: dict | None,
    *,
    deadline: float | None = None,
) -> tuple[dict | None, dict | None]:
    """Replace transient one-button Enter screens with fresher menu state."""
    if not _is_single_enter_screen(screen):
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
            fresh_gs = _call_with_timeout(
                ctx.client.game_state, min(2.0, remaining))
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
        screen_labels = _button_labels(fresh_screen)
        if len(gs_labels) > 1 or (screen_labels and screen_labels != ["Enter"]):
            return fresh_screen, fresh_gs

        if time.monotonic() >= stop_at:
            return fresh_screen, fresh_gs
        time.sleep(min(0.2, max(0.0, stop_at - time.monotonic())))


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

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


def _remember_delivered_actionable_screen(
    ctx: HandlerContext,
    rendered: dict,
    screen: dict | None,
    *,
    record_presentation: bool = True,
) -> None:
    """Cache only a raw screen decision that this response actually exposed."""
    if not isinstance(screen, dict):
        if record_presentation:
            ctx.overlay.ordinary_screen_presentation_receipt = None
        return
    if record_presentation:
        _record_ordinary_screen_presentation(ctx, rendered, screen)
    if (
        not has_actionable_screen_buttons(screen)
        or not _has_actionable_rendered_state(rendered)
    ):
        invalidate = getattr(
            ctx.client, "_invalidate_delivered_screen_hint", None,
        )
        if callable(invalidate):
            invalidate()
        else:
            ctx.client._last_delivered_actionable_screen = None
            ctx.client._last_delivered_actionable_screen_signature = ()
        return
    ctx.client._last_delivered_actionable_screen = dict(screen)
    ctx.client._last_delivered_actionable_screen_signature = screen_signature(
        screen,
    )


def _ordinary_screen_presentation_signature(screen: dict | None) -> tuple | None:
    """Stable contributor identity plus the full visible ordinary-screen body."""
    if not isinstance(screen, dict):
        return None
    rows = tuple(
        str(text).strip()
        for text in (screen.get("texts") or [])
        if str(text).strip()
    )
    return (
        tuple(sorted(str(tag) for tag in (screen.get("screens") or []))),
        tuple(sorted(
            str(tag)
            for tag in (
                list(screen.get("modal_screens") or [])
                # A declared-modal overlay owns the surface even when the
                # game never marked its screen Ren'Py-modal, so opening or
                # closing one must retire the previous presentation receipt.
                + list(screen.get("modal_overlay_screens") or [])
            )
        )),
        "\n".join(rows),
    )


def _rendered_screen_text_blob(rendered: dict) -> str:
    """Normalize a rendered screen_text channel for full-body comparison."""
    value = rendered.get("screen_text")
    if isinstance(value, list):
        return "\n".join(str(row).strip() for row in value if str(row).strip())
    if isinstance(value, str):
        return value.strip()
    return ""


def _record_ordinary_screen_presentation(
    ctx: HandlerContext,
    rendered: dict,
    screen: dict,
) -> None:
    """Receipt a screen body only when this response actually rendered it."""
    signature = _ordinary_screen_presentation_signature(screen)
    previous = ctx.overlay.ordinary_screen_presentation_receipt
    if (
        signature is not None
        and previous is not None
        and signature[:2] != previous[:2]
    ):
        # Crossing to a different screen owner retires the old presentation,
        # even when this response exposed only the new screen's choices.
        ctx.overlay.ordinary_screen_presentation_receipt = None
    if (
        signature is not None
        and signature[2]
        and _rendered_screen_text_blob(rendered) == signature[2]
    ):
        ctx.overlay.ordinary_screen_presentation_receipt = signature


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
        rendered["brief"] = (
            "Nothing new since your last action. Use wait for what comes next."
        )
        return
    if transaction.get("admission_open"):
        rendered["brief"] = (
            "The prior transaction no longer blocks new actions and has no "
            "additional output. Use wait for the current scene or decision."
        )
        return
    nonce = transaction.get("action_nonce") or params.get("action_nonce")
    rendered["warning"] = (
        "The transaction is still settling; no additional output is "
        "available yet. Call {} again to continue "
        "it."
    ).format(_wait_ref(nonce))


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


class _StoryWindow:
    """Track story arrivals separately from screen and status refreshes."""

    def __init__(self, since, seconds, idle_seconds):
        self.started = since
        self.seconds = seconds
        self.idle_seconds = idle_seconds
        self.last_activity = time.monotonic()
        self.last_story = None
        self._screen_lines = {}
        self._panels = {}

    def new_story(self, event):
        """Clock evidence only. Always deliver the original, unfiltered batch."""
        if event.get("late_delivery"):
            return False
        if event.get("type") not in ("screen_text", "screen_content"):
            # Repeated dialogue is still story.
            return True
        # Both event kinds can echo the same panel. Only new lines on it
        # extend the read. A clock or count changing in place is
        # not another line. Keep this history across nested reads.
        # A terminal panel carries the bridge's exact added rows. Its
        # cumulative snapshot can contain entirely old story.
        texts = event.get("passive_overlay_delta", event.get("texts"))
        if not isinstance(texts, (list, tuple)):
            texts = (event.get("text"),)
        panel = event.get("overlay_texts")
        fresh = False
        if isinstance(panel, (list, tuple)) and "passive_overlay_delta" in event:
            # Even identical lines can be distinct occurrences. Count
            # actual additions, but not a counter replacing its own row.
            owner = tuple(str(tag) for tag in event.get("overlay_screens") or event.get("screens") or ())
            previous = self._panels.get(owner, ())
            retained = len(panel) - len(texts)
            # Rolling logs drop the oldest rows as they append new ones.
            # Require actual movement, not an unchanged heading over a ticker.
            scrolled = (0 < retained < len(previous)
                        and previous[-retained:] == tuple(panel[:retained])
                        and previous[:retained] != previous[-retained:])
            fresh = (len(panel) > len(previous) or scrolled) and any(
                str(line or "").strip() for line in texts)
            if owner not in self._panels and len(self._panels) >= 32:
                self._panels.pop(next(iter(self._panels)))
            self._panels[owner] = tuple(panel)
        for line in texts:
            text = str(line or "").strip()
            if text:
                key = re.sub(r"\d+", "#", text)
                if key not in self._screen_lines:
                    if len(self._screen_lines) >= 1024:
                        self._screen_lines.pop(next(iter(self._screen_lines)))
                    self._screen_lines[key] = None
                    fresh = True
        return fresh

    def observe(self, now):
        if self.started is None:
            self.started = now
        self.last_story = self.last_activity = now

    def idle_remaining(self, now):
        return max(0.0, self.last_activity + self.idle_seconds - now)

    def idle(self, now):
        return self.idle_seconds is not None and not self.idle_remaining(now)

    def capped(self, now):
        return self.started is not None and now - self.started >= self.seconds

    @property
    def deadline(self):
        return min(self.started + self.seconds, self.last_activity + self.idle_seconds)


# One clock per public call, including ordinary reads nested inside a scoped
# read. A concurrent call on the same client must never extend this clock.
_STORY_READ = ContextVar("story_read", default=None)


class _WaitStoryHandback:
    """Deliver batches to the caller first, then test story and decision boundaries."""

    _STORY_EVENT_TYPES = (
        "narration", "dialogue", "notification", "auto_skipped", "screen_text",
        "screen_content",
    )
    caption_probe: str | None = None

    def caption_received(self, pending):
        if not self.caption_probe:
            return False
        # A long passage can publish its old question and a stat update
        # while the lone button still has its provisional binding. Keep
        # reading through those rows within the original caption budget.
        if not self._armed or (self.caption_probe == "first" and self._saw_story):
            return True
        return bool(isinstance(pending, dict) and pending.get("id")
                    and pending["id"] not in self._answered_requests and not pending.get("_auto_advancing"))

    _DECISION_EVENT_TYPES = (
        "choice_request", "input_request", "left_to_title",
        "process_exiting", "process_gone", "reservation_ended",
    )
    def __init__(
        self,
        inner,
        *,
        seconds: float,
        armed: bool,
        since: float | None = None,
        idle_seconds: float | None = None,
        answered_requests: tuple = (),
    ) -> None:
        self._answered_requests = answered_requests
        self._inner = inner
        self._armed = armed
        self.window = _STORY_READ.get() or _StoryWindow(since, seconds, idle_seconds)
        self._saw_story = False
        self.idle_fired = False
        self.fired = False

    def poll_budget(self, remaining):
        if self.caption_probe:
            return remaining
        if self._armed and self.window.idle_seconds is not None:
            until = self.window.deadline if self._saw_story else (
                self.window.last_activity + self.window.idle_seconds)
            return min(remaining, max(.1, until - time.monotonic()))
        return remaining

    def __call__(self, batch):
        if self._inner is not None:
            inner_verdict = self._inner(batch)
            if inner_verdict:
                return inner_verdict
        if not self._armed:
            return None
        now = time.monotonic()
        spent = {row.get("request_id") or row.get("id") for row in batch or ()
                 if isinstance(row, dict) and row.get("type") in (
                     "choice_resolved", "choice_withdrawn", "request_resolved", "input_resolved")}
        for event in batch or ():
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            if event_type in ("choice_request", "input_request") and any(
                key and (key in self._answered_requests or key in spent)
                for key in (event.get("id"), event.get("logical_request_id"))
            ):
                # A snapshot can present a prompt before its stream row.
                # The answer already consumed that decision.
                continue
            if event_type in self._DECISION_EVENT_TYPES and not event.get("_auto_advancing"):
                # A decision or an ending ends the wait on its own terms.
                self._armed = False
                return None
            if event_type in self._STORY_EVENT_TYPES:
                if not self.window.new_story(event):
                    continue
                self._saw_story = True
                self.window.observe(now)
        if self.caption_probe:
            # The client checks caption_received after delivering the batch.
            # The probe has its own short bound, even at the idle edge.
            return None
        if self.window.idle(now):
            self.idle_fired = self.window.last_story is None
            self.fired = not self.idle_fired
            return True
        if not self.window.capped(now) or not self._saw_story:
            return None
        self.fired = True
        return True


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
    if withheld_decision:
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
            note_wait_again(out, "No new dialogue or decision yet; call {} to continue.".format(
                tool_ref("wait")), replace=True)
    if (out.get("_title_boundary") and not out.get("pending") and not out.get("stream_closed")
            and not (isinstance(lifecycle_context, dict) and lifecycle_context.get("save_permission"))
            and not out.get("warning")
            and not out.get("error") and params.get("action_nonce") is None):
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
    _surface_transport_suspension(out, getattr(ctx.client, "_transport_status", None))
    if params.get("_include_events"):
        out["_diagnostic_events"] = list(result.events)
    return out


_TITLE_WAIT_PREFIX = "The game is at its title screen and waits for one of its controls; "


def _title_wait_hint(start=None):
    action = "use {} to begin.".format(start) if start else "use {} on one of them.".format(tool_ref("act"))
    return _TITLE_WAIT_PREFIX + action


def _has_open_menu_page(buttons):
    # A ShowMenu page may keep both the shared menu tag and the entire
    # Start/Quit toolbar. The shim disables its selected menu destination.
    # A selected toggle (language, display mode, etc.) is not a page.
    rows = [b for b in buttons or () if isinstance(b, dict)]
    if any(b.get("is_selected") and item_is_disabled(b)
           and b.get("actions") == ["ShowMenu"] for b in rows):
        return True
    # Some pages have no shortcut of their own. Use the current frame,
    # since a context poll may still describe the page we just left.
    if any(b.get("screen") in _GAME_MENU_PAGE_OWNERS for b in rows):
        return True
    # Shared tags alone also occur on custom titles. Look for a Return
    # alongside menu navigation, not a Return-based story choice.
    return (any(b.get("screen") in ("menu", "navigation") and b.get("actions") == ["Return"]
                for b in rows) and any("ShowMenu" in (b.get("actions") or ()) for b in rows))


def _add_title_guidance(out, data, buttons, *, drawn=None):
    # The title waits for one of its controls; advance() refuses there
    # and waiting brings nothing.
    buttons = [b for b in buttons or () if isinstance(b, dict)]
    # The menu tag can stay drawn through an opening story or difficulty
    # picker. Ending text, however, can accompany a real return to title.
    if drawn is False or _has_open_menu_page(buttons):
        return
    if buttons and (_rendered_has_story_text(out) or data.get("_screen_texts")):
        returned = any(payload.get("endings") or any(
            row.get("type") == "left_to_title" for row in payload.get("lifecycle") or ()
            if isinstance(row, dict)) for payload in (out, data))
        # A heading owned by main_menu is not opening narration. Some
        # snapshots identify the title only by the controls' screen.
        title_heading = (not data.get("story") and not out.get("text") and not out.get("story")
                         and all(b.get("screen") == "main_menu" for b in buttons)
                         and sum("Start" in (b.get("actions") or ()) for b in buttons) <= 1)
        # Splash narration can share a reply with the first title. A
        # lingering toolbar alone or several Start choices are insufficient.
        # Preferences can reuse the title's entire navigation screen.
        # A picker can also have its own ShowMenu shortcut back.
        title_actions = [a for b in buttons
                         if b.get("screen") not in ("quick_menu", "hud", "navigation")
                         for a in b.get("actions") or ()
                         if not (a == "ShowMenu" and str(b.get("label")).strip().casefold() == "back")]
        start_menu = (title_actions.count("Start") == 1
                      and any(a in ("Quit", "ShowMenu", "Continue", "Load", "FileLoad")
                              for a in title_actions))
        if not (title_heading or start_menu or (drawn and returned)):
            return
    start = next((b for b in buttons if b.get("label") and not item_is_disabled(b)
                  and "Start" in (b.get("actions") or ())), None)
    if start:
        from .target_matching import match_control_label
        label = str(start["label"])
        interactions = data.get("_decision_interactions") or data.get("_interactions") or []
        matched = match_control_label(label, interactions)[0] if interactions else start
        if (not label.strip().isdigit() and match_control_label(label, buttons)[0] is start
                and matched and matched.get("id") == start.get("id")):
            out["warning"] = _title_wait_hint(tool_ref("act", target=label))
        elif start.get("id"):
            # Only the final reply knows which numbers survived folding.
            out["_title_start_id"] = start["id"]
    if not out.get("warning"):
        out["warning"] = _title_wait_hint()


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


def _surface_transport_suspension(out: dict, transport: Any) -> None:
    health = transport_health(transport)
    if isinstance(transport, dict) and health["visible"]:
        out["transport"] = dict(transport)
        out["transport"]["message"] = health["message"]


def _suppress_title_return_store_resets(
    data: dict,
    game_state: dict | None,
    *,
    events: list[dict] | None = None,
) -> None:
    """Drop title-menu reset deltas that disagree with frozen final state."""
    status = data.get("status")
    if not isinstance(status, dict) or not isinstance(game_state, dict):
        return

    final_stats = game_state.get("stats")
    if isinstance(final_stats, dict) and isinstance(status.get("stats"), list):
        stats_events = [
            event for event in events or []
            if isinstance(event, dict) and event.get("type") == "stats_update" and not event.get("late_delivery")
            and not event.get("post_terminal")
        ]
        changes = [
            {name: value for name, value in (event.get("changed") or {}).items()
             if not str(name).startswith("_")}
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
            index for index, changed in enumerate(changes)
            if any((name not in final_stats or final_stats.get(name) != value)
                   and index > last_final.get(name, -1)
                   for name, value in changed.items())
        }
        if reset_indices:
            kept = [event for index, event in enumerate(stats_events)
                    if index not in reset_indices]
            status["stats"] = (build_wait_data(kept).get("status") or {}).get("stats") or []

    if "inventory" in status and isinstance(game_state.get("inventory"), list):
        def _inventory_signature(items: Any) -> list[tuple[str, str]]:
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
        safe_inventory: list[str] = []
        inventory_events = [
            event for event in events or []
            if isinstance(event, dict) and event.get("type") == "inventory_update" and not event.get("late_delivery")
        ]
        matching_indices = [
            index for index, event in enumerate(inventory_events)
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
                    last_final_index is None
                    or index > last_final_index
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


def _reconcile_status_stats_with_current(
    data: dict,
    current: dict,
    *,
    events: list[dict] | None = None,
    game_state: dict | None = None,
) -> None:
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
        live_ts = float((game_state or {}).get("_stats_ts"))
    except (TypeError, ValueError):
        return
    latest_update_ts: dict[str, float] = {}
    for event in events or []:
        if not isinstance(event, dict) or event.get("type") != "stats_update":
            continue
        try:
            event_ts = float(event.get("_ts"))
        except (TypeError, ValueError):
            continue
        for name in (event.get("changed") or {}):
            if not str(name).startswith("_"):
                latest_update_ts[name] = max(
                    event_ts, latest_update_ts.get(name, event_ts))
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


def _merge_late_transcript_events(
    ctx: HandlerContext,
    result: object,
    *,
    deadline: float | None = None,
    ordinary_action_id: object = None,
    action_scoped: bool = False,
) -> bool:
    """Append story events recorded after wait returned a pending request.

    Some Roadwarden input screens emit the fresh choice_request before the
    answer narration. BridgeClient.wait() correctly returns at the decision
    point, but formatting should still include immediately-following story
    events that are already in the transcript. Return true when an earlier
    prefetched ownership boundary also requires withholding that decision.

    A screen of buttons the wait returned as its decision gets the same
    pickup: a line the game says with it (a menu screen's question) can be
    recorded just after the screen's controls, and belongs above them.
    """
    pending = getattr(result, "pending", None)
    screen_decision = bool(not pending and getattr(result, "stop_reason", None) == "decision"
                           and has_actionable_screen_buttons(getattr(result, "screen", None)))
    if not pending and not screen_decision:
        return
    events = getattr(result, "events", None)
    if not isinstance(events, list):
        return
    base_types = {
        "narration",
        "dialogue",
        "auto_skipped",
        "screen_text",
        "notification",
        "choice_request",
        "input_request",
    }
    last_seq = max(
        (
            int(event.get("_seq", 0) or 0)
            for event in events
            if event.get("type") in base_types
        ),
        default=0,
    )
    cursor = getattr(ctx.client, "cursor", None)
    if last_seq <= 0 and (screen_decision or pending) and type(cursor) is int:
        # The screen's lead-up was read by earlier calls: rows past the read
        # position are the ones still to come.
        last_seq = cursor
    if last_seq <= 0:
        return
    remaining = deadline - time.monotonic() if deadline is not None else 3.0
    if remaining <= 0:
        return
    try:
        transcript_method = ctx.client.transcript
        try:
            supports_timeout = "timeout" in inspect.signature(
                transcript_method).parameters
        except (TypeError, ValueError):
            supports_timeout = True
        if supports_timeout:
            transcript = transcript_method(
                last=2000, timeout=min(3.0, remaining)) or []
        else:
            transcript = transcript_method(last=2000) or []
    except Exception:
        return
    if deadline is not None and time.monotonic() >= deadline:
        return
    seen = {
        int(event.get("_seq", 0) or 0)
        for event in events
        if int(event.get("_seq", 0) or 0) > 0
    }
    story_types = {"narration", "dialogue", "auto_skipped"}
    # The returned request is the only one open, so any resolution row after
    # it is its own (a resync may change the wire id).
    resolution_types = {
        "choice_resolved", "choice_withdrawn", "input_resolved",
        "request_resolved", "user_choice",
    }
    pending_id = pending.get("id") if isinstance(pending, dict) else None
    from .format import ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES
    late = []
    for event in transcript:
        seq = int(event.get("_seq", 0) or 0)
        if (seq <= last_seq or seq in seen
                or seq in ctx.overlay.transcript_rescued_seqs):
            continue
        if (event.get("type") == ENDING_ROW_TYPE or event.get("type") in LIFECYCLE_ROW_TYPES
                or event.get("type") in resolution_types
                or (event.get("type") in ("choice_request", "input_request")
                    and event.get("id") != pending_id)):
            # Ordered history: the next wait delivers it in place. Story
            # after the returned request ended, or after a newer one, belongs
            # below that boundary, not above the returned request.
            break
        if event.get("type") in story_types:
            late.append(event)
        elif (event.get("type") not in _PREFETCH_BOOKKEEPING_EVENT_TYPES
              and row_shown_in_story_order(event)):
            # A row the reader sees that this pickup leaves for the next wait
            # (a notification, screen text): the lines after it must not jump
            # ahead of it. Stat and inventory deltas set no order (they are
            # reconciled against live state), as for the prefetch fence.
            break
    prefix = []
    if late:
        claim_prefix = getattr(
            ctx.client, "claim_prefetched_visible_prefix", None)
        if callable(claim_prefix):
            rescue_through_seq = max(
                int(event.get("_seq", 0) or 0) for event in late)
            prefix, blocked = claim_prefix(
                rescue_through_seq + 1,
                ordinary_action_id=ordinary_action_id,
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
                late = [
                    event for event in late
                    if int(event.get("_seq", 0) or 0) not in prefix_seqs
                ]
    claim_action_events = getattr(
        ctx.client, "claim_undelivered_action_events", None)
    if late and callable(claim_action_events):
        transaction = getattr(result, "transaction", None)
        transaction_generation = (
            transaction.get("reset_generation")
            if isinstance(transaction, dict) else None
        )
        late = claim_action_events(
            late, reset_generation=transaction_generation,
        )
    if late:
        events.extend(late)
    if prefix or late:
        events.sort(key=lambda event: int(event.get("_seq", 0) or 0))
    if late:
        ctx.overlay.transcript_rescued_seqs.update(
            int(event.get("_seq", 0) or 0) for event in late
        )
        if len(ctx.overlay.transcript_rescued_seqs) > 512:
            ctx.overlay.transcript_rescued_seqs = set(
                sorted(ctx.overlay.transcript_rescued_seqs)[-256:]
            )
    return False


def _drop_already_rescued_transcript_events(
    ctx: HandlerContext,
    result: object,
) -> None:
    """Discard queue copies of story already surfaced by transcript rescue."""
    events = getattr(result, "events", None)
    if not isinstance(events, list) or not ctx.overlay.transcript_rescued_seqs:
        return
    caught_up = {
        int(event.get("_seq", 0) or 0)
        for event in events
        if isinstance(event, dict)
        and int(event.get("_seq", 0) or 0) in ctx.overlay.transcript_rescued_seqs
    }
    if not caught_up:
        return
    events[:] = [
        event for event in events
        if not (
            isinstance(event, dict)
            and int(event.get("_seq", 0) or 0) in caught_up
        )
    ]
    # Keep occurrence ownership after its queue copy catches up: a later
    # transcript read can still include that same row. Bridge sequences remain
    # monotonic across New Game; instance changes reset the whole context.


def _pending_id_from_data(data: dict | None) -> str | None:
    data = data or {}
    raw = data.get("_pending_raw") or {}
    pending = data.get("pending") or {}
    return raw.get("id") or pending.get("id")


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


def _replace_stale_pending_from_state(
    ctx: HandlerContext,
    data: dict,
    *,
    deadline: float | None = None,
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
    if not _decision_prefix_delivered(ctx, raw or {"pending_request": data.get("_pending_raw") or {}}):
        # Withhold every decision surface, as _withhold_unread_decision does.
        for key in _WITHHELD_DECISION_FIELDS:
            data.pop(key, None)
        clear_presentation(data)
        # The decision's own story is still unread: say so, rather than the
        # "no new dialogue or decision" a bare empty result would earn.
        data["unread_story"] = True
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
        if not state_id and data.get("buttons"):
            _merge_decision_data(data, state_data, replace_pending=True)
        elif (
            state_id
            and state_id != acted_id
            and _numbered_choice_labels(
                (state_data.get("_pending_raw") or {}).get("choices")
            ) == unnamed_labels
        ):
            _merge_decision_data(data, state_data, replace_pending=True)
        return
    if state_id == current_id:
        if presentation_value(state_data):
            copy_presentation(data, state_data)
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
            raw = _call_with_timeout(
                ctx.client.state, min(3.0, remaining)) or {}
        except Exception:
            return
        if _mark_closing_from_state(ctx, data, raw):
            return
        state_data = _build_decision_state_data(raw)
        state_id = _pending_id_from_data(state_data)
        if state_id == current_id:
            if presentation_value(state_data):
                copy_presentation(data, state_data)
            return
        if not raw:
            return
        if not state_id:
            _merge_decision_data(data, state_data, replace_pending=True)
            return
    acted_id = getattr(ctx.client, "_acted_request_id", None)
    if acted_id and state_id == acted_id:
        return
    _merge_decision_data(data, state_data, replace_pending=True)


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


def _story_row_delivered(ctx: HandlerContext, row: dict, generation=None) -> bool:
    """One rule for "already delivered", shared by every guidance path.

    A row is delivered when the stream cursor passed it, or when the
    delivered-action or transcript-rescue ledger records it (a scoped act
    response delivers story without moving the cursor). Held rows were
    fetched but not shown, so they are never delivered. Read only.
    """
    seq = int(row.get("_seq", 0) or 0)
    if seq in (getattr(getattr(ctx, "overlay", None), "transcript_rescued_seqs", ()) or ()):
        # Shown outside the stream (a transcript rescue, a rewind's landing):
        # a held copy of it is dropped when read, never shown again.
        return True
    held = getattr(ctx.client, "_prefetched_events", None) or ()
    if any(isinstance(event, dict) and int(event.get("_seq", 0) or 0) == seq for event in held):
        return False
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is int and 0 < seq <= cursor:
        return True
    was_delivered = getattr(ctx.client, "_action_event_was_delivered", None)
    try:
        return bool(callable(was_delivered) and was_delivered(
            (int(row.get("action_id", 0) or 0), seq), generation))
    except Exception:
        return False


def _decision_prefix_delivered(ctx: HandlerContext, raw: dict, *, story_only: bool = False) -> bool:
    """A live state read cannot jump over story held by the event stream.

    Unread rows the reader sees in story order (row_shown_in_story_order:
    story, notices, stat and inventory changes, screen text, late receipts)
    must come first. story_only leaves out earlier decisions and lifecycle
    rows: the label-act fence (an exact label still resolves on a newer
    menu that nothing visible led to).
    """
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is not int:
        return True  # Legacy clients without stream coordinates.
    pending = raw.get("pending_request") or {}
    # The stream tail includes toasts and ambient text emitted after a hub
    # screen was presented. Only the publication owning these controls bounds their
    # unread lead-up; unrelated later events cannot withdraw the controls.
    game_state = raw.get("game_state") or {}
    screen = raw.get("screen") or {}
    owner = pending or (game_state if any(game_state.get(key) for key in
        ("interactions", "screen_buttons", "choices")) else screen)
    receipt_seq = raw.get('_presentation_seq')
    upper = receipt_seq or owner.get("_seq") or 0
    if not isinstance(upper, int) or upper <= 0:
        return True
    if type(receipt_seq) is int and cursor < receipt_seq - 1 and raw.get("_prefix_rows_read") is not True:
        # A recovered receipt carries no transcript. Until the stream has
        # accounted for its prefix, it cannot prove that the question was read.
        return False
    unread_gap = getattr(ctx.client, "unread_transcript_gap", None)
    lost = unread_gap(raw)[0] if callable(unread_gap) else None
    if lost and lost[0] < upper:
        # Unread rows before the decision are no longer retained (the
        # transcript window moved, or a capped read left them out). The
        # controls wait until the stream reports the gap; once it has, the
        # cursor is past it and the decision is answerable again.
        return False
    # game_started resets ownership but has no visible row of its own.
    title_page = not pending and screen.get("main_menu") is True

    def counts(e):
        if title_page:
            # The title page's own text and toasts are that page, not story
            # before it (F-6: the first state read "unread_story" at the title).
            return e.get("type") in ("narration", "dialogue", "auto_skipped")
        return row_shown_in_story_order(e) or (not story_only and e.get("type") in (
            "game_resumed", "choice_request", "input_request"))
    held = list(getattr(ctx.client, "_prefetched_events", ()) or ())
    unread = [e for e in raw.get("transcript", ())
              if isinstance(e, dict) and int(e.get("_seq", 0) or 0) > cursor
              and not e.get("restored_snapshot")  # poll() drops these; never delivered
              and not _story_row_delivered(ctx, e, raw.get("reset_generation"))]
    # Position first: rendering a row to judge it costs more than its seq.
    return not any((0 < int(e.get("_seq", 0) or 0) < upper
                    or (int(e.get("_seq", 0) or 0) == upper
                        and e.get("type") == "screen_content"
                        and e.get("passive_overlay_delta")))
                   and counts(e)
                   for e in held + unread if isinstance(e, dict))


# The decision surface and the screen text that leads to it.
_WITHHELD_DECISION_FIELDS = DECISION_FIELDS + ("_screen_texts",)


def _withhold_unread_decision(ctx: HandlerContext, raw: dict, data: dict) -> None:
    """Observations must not expose controls ahead of their undelivered story."""
    if _decision_prefix_delivered(ctx, raw):
        return
    for key in _WITHHELD_DECISION_FIELDS:
        data.pop(key, None)
    clear_presentation(data)
    data.update(unread_story=True, status="unread_story", _effective_status="unread_story")


def _suppress_resolved_synthetic_choice(
    data: dict,
    transaction: dict | None,
) -> None:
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

    signature = (
        transaction.get("initial_request_content_signature")
        or transaction.get("initial_request_signature")
    )
    if not isinstance(signature, str):
        return
    try:
        import json
        initial = json.loads(signature)
    except (TypeError, ValueError):
        return
    if not isinstance(initial, dict):
        return

    def labels(items: object) -> list[str]:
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


def _is_story_decision_button(btn: object, categories: tuple = ("choices", "topics")) -> bool:
    """An enabled screen button that offers a story decision (choices, topics).

    The one rule for "the game presented a new decision as buttons", shared by
    the input alarm, the auto-taken record and the act's successor
    (which also counts a shop panel). Navigation, items and info stay
    on screen across decisions, so they prove nothing.
    """
    from .format import _button_category_value, _categorize_button
    return (isinstance(btn, dict) and not btn.get("disabled") and btn.get("enabled", True) is not False
            and (_button_category_value(btn) or _categorize_button(btn)) in categories)


# An act's successor may be drawn as these buttons (6394a73 added the shop).
_SUCCESSOR_DECISION_CATEGORIES = ("choices", "topics", "shop")


def _decision_button_labels(rendered: dict | None) -> frozenset:
    """The labels of the decision buttons *rendered* draws."""
    data = rendered.get("_data") if isinstance(rendered, dict) else None
    buttons = data.get("buttons") if isinstance(data, dict) else None
    return frozenset(
        _normalize_label(str(btn.get("label") or ""))
        for btn in (buttons if isinstance(buttons, list) else ())
        if _is_story_decision_button(btn, _SUCCESSOR_DECISION_CATEGORIES))


def _button_decision_successor(rendered: dict | None, pre_rendered: dict | None,
                               pre_left: bool = False) -> bool:
    """Does *rendered* draw a new decision as buttons, not the pre-click one?

    An act's successor need not be a choice request: Roadwarden draws topics
    and shops as screen buttons a few seconds after the click (10 of 10
    "No choice yet" act results rejected them and left the agent a wait()).
    A panel equal to the pre-click one is a stale shell only while it never
    left: once the settle saw it go (*pre_left*, e.g. an auto-taken
    interlude), the same repeatable topics or unchanged shop are the
    successor.
    """
    shown = _decision_button_labels(rendered)
    return bool(shown) and (pre_left or shown != _decision_button_labels(pre_rendered))


def _auto_taken_labels(ctx: HandlerContext, data: dict) -> set:
    """This response's auto-taken labels, added to the session's record."""
    kept = getattr(ctx, "_auto_taken_labels", None)
    kept = kept if isinstance(kept, set) else set()
    status = data.get("status")
    for label in (status.get("auto_skipped") if isinstance(status, dict) else None) or ():
        if label:
            kept.add(_normalize_label(str(label)))
    return kept


def _drop_auto_taken_scene_row(data: dict, taken: set) -> bool:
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
    live = [c for c in pending.get("choices") or ()
            if isinstance(c, dict) and not c.get("disabled") and not c.get("caption")]
    if len(live) != 1 or _normalize_label(str(live[0].get("label") or "")) not in taken:
        return False
    data.pop("pending", None)
    data.pop("_pending_raw", None)
    clear_presentation(data)
    return True


def _result_auto_taken_labels(result: dict) -> set:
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
            for row in (*(source.get("_story_rows") or ()), *(source.get("story") or ())):
                if isinstance(row, dict) and row.get("source") == "auto_skipped" and row.get("label"):
                    taken.add(_normalize_label(str(row["label"])))
            for section in source.get("_story_render_sections") or ():
                if isinstance(section, dict) and isinstance(section.get("auto_taken_label"), str):
                    taken.add(_normalize_label(section["auto_taken_label"]))
        layer = layer.get("wait")
    return taken


def _drop_auto_taken_from_act_result(ctx: HandlerContext, result: dict) -> None:
    """The same rule for the act's composed result.

    The settle chain can keep an earlier wait's pending while carrying a later
    wait's story onto the result (_merge_newer_render, adopt_state=False), so the take
    and the stale row meet only here: Roadwarden once printed "(only option,
    taken automatically: X)" above "(only option, will be taken
    automatically: X)" in 10 act results, and no wait() ever dropped one.
    """
    data = result.get("_data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return
    taken = set(getattr(ctx, "_auto_taken_labels", None) or ()) | _result_auto_taken_labels(result)
    if not _drop_auto_taken_scene_row(data, taken):
        return
    result.pop("pending", None)
    result.pop("_pending_raw", None)
    clear_presentation(result)
    if not _has_actionable_rendered_state(result) and not result.get("stream_closed"):
        _mark_act_story_continues(result)


def _forget_auto_taken_at_decision(ctx: HandlerContext, data: dict) -> None:
    """A real decision shown to the agent ends the record of earlier takes."""
    pending = data.get("pending")
    raw = data.get("_pending_raw")
    real = (isinstance(pending, dict) and pending.get("type") in ("choice", "input")
            and not (isinstance(raw, dict) and raw.get("_auto_advancing") is True)
            and (pending.get("type") == "input" or any(
                isinstance(c, dict) and not c.get("disabled") and not c.get("caption")
                for c in pending.get("choices") or ())))
    # Persistent navigation (a HUD's Travel) is not a new decision; it would
    # clear the record while the stale sample is still served.
    buttons = data.get("buttons")
    real = real or any(
        _is_story_decision_button(b, _SUCCESSOR_DECISION_CATEGORIES)
        for b in (buttons if isinstance(buttons, list) else ()))
    kept = getattr(ctx, "_auto_taken_labels", None)
    if real and isinstance(kept, set):
        kept.clear()


# How long a composition may poll /screen for a modal panel the live
# game_state already declares.  One extra read normally settles it -- the
# panel's screen_content and its game_state come from the same shim frame --
# so this is a bound on a race, not a budget anyone is expected to spend.
_MODAL_PANEL_SCREEN_POLL_SECONDS = 1.5
_MODAL_PANEL_SCREEN_POLL_INTERVAL = 0.15


def _declared_modal_panels(source: dict | None) -> list:
    """Modal-overlay panel tags a raw shim payload declares."""
    return _declared_modal_overlay_tags(
        source if isinstance(source, dict) else None)


def _modal_panel_screen_is_stale(
    screen: dict | None,
    game_state: dict | None,
) -> bool:
    """Does this screen snapshot predate a panel the game_state already shows?

    ``handle_wait`` prefers the screen a transaction stamped on itself over a
    live ``/screen`` read.  The bridge stamps ``settled_screen`` when it first
    observes the action's boundary, and for a panel toggle that boundary is
    the mid-click frame -- one frame BEFORE the panel renders.  Composing from
    that snapshot means ``build_state_data`` never enters its overlay branch,
    so the panel contributes no ``_screen_texts`` and no ``_hidden_menu``,
    while the buttons still come from the live game_state.  In one test run 9/9
    ``act('LOG')`` returned ``1: CLOSE`` and nothing else, and 6/6
    ``act('KIT')`` dropped the ``x0`` quantity rows, while a ``state()`` on the
    very same open panel rendered the whole thing.

    The live game_state is the newer sample, so its declaration wins.
    """
    live = _declared_modal_panels(game_state)
    if not live:
        return False
    shown = set(_declared_modal_panels(screen))
    return not set(live).issubset(shown)


def _refresh_modal_panel_screen(
    ctx: HandlerContext,
    screen: dict | None,
    game_state: dict | None,
    *,
    deadline: float | None,
) -> dict | None:
    """Re-read /screen until it shows the panel the game_state declares.

    Bounded and evidence-gated: it runs only once the live game_state has
    already declared the panel, and it accepts a replacement only when that
    replacement is provably a LATER sample than the snapshot being replaced
    (the same ``_source_seq``-beyond-the-anchor proof E2 uses).  If the panel
    never reaches ``/screen`` inside the bound, the stamped snapshot is kept
    and the caller's next wait renders the panel from its own read.
    """
    if not _modal_panel_screen_is_stale(screen, game_state):
        return screen
    anchor = screen if isinstance(screen, dict) else {}
    anchor_source_id = str(anchor.get("_source_id") or "") or None
    anchor_source_seq = anchor.get("_source_seq")
    anchor_seq = anchor.get("_seq")
    has_anchor = (
        (anchor_source_id and type(anchor_source_seq) is int)
        or type(anchor_seq) is int
    )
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
                    candidate,
                    source_id=anchor_source_id,
                    source_seq=(
                        anchor_source_seq
                        if type(anchor_source_seq) is int else None
                    ),
                    admission_seq=(
                        anchor_seq if type(anchor_seq) is int else None
                    ),
                )
            )
        ):
            return candidate
        remaining = poll_end - time.monotonic()
        if remaining <= 0:
            return screen
        time.sleep(min(_MODAL_PANEL_SCREEN_POLL_INTERVAL, remaining))


def _clear_stale_screen_text_for_current_decision(
    data: dict,
    state_data: dict,
    *,
    modal_panel_open: bool = False,
) -> None:
    """Drop stale overlay scrape text when a fresh underlay decision appears.

    ``modal_panel_open`` is the live game_state's own answer to "is a declared
    modal panel on screen right now".  While one is, the drained screen_text
    rows ARE the current surface, not a leftover scrape: clearing them there
    consumes the panel's body from the bridge cursor and no later call can
    re-deliver it.  A test run lost every LOG panel that way when the screen
    snapshot the composition used predated the panel.
    """
    if modal_panel_open:
        return
    # Native popup text has an owner independently of adapter overlay
    # registration. Drop a closed popup's rows, never its still-live question.
    live_prompts = state_data.get("_live_prompt_screens")
    story = data.get("story")
    if (live_prompts is not None and isinstance(story, list)
            and (state_data.get("pending") or state_data.get("buttons"))):
        story = [item for item in story if not (
            isinstance(item, dict) and item.get("source") == "screen_text"
            and item.get("_screen_tags") and not item.get("passive_overlay_snapshot")
            and not set(item["_screen_tags"]).intersection(live_prompts))]
        if story:
            data["story"] = story
        else:
            data.pop("story", None)
    if state_data.get("_overlay_active") or state_data.get("_screen_texts"):
        return
    if not (state_data.get("pending") or state_data.get("buttons")):
        return
    story = data.get("story")
    if not isinstance(story, list):
        return
    filtered = [
        item for item in story
        if not (
            isinstance(item, dict)
            and item.get("source") == "screen_text"
            and not item.get("passive_overlay_snapshot")
            and not set(item.get("_screen_tags") or []).intersection(live_prompts or [])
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


def _build_current_decision_data(
    *,
    gs: dict | None,
    screen: dict | None,
    pending: dict | None,
    status: str = "running",
    context: dict | None = None,
) -> dict:
    """Build the canonical current decision payload used by state/wait."""
    raw = {
        "status": status,
        "game_state": gs or {},
        "pending_request": pending,
        "screen": screen or {},
        "context": context,
    }
    data = _build_decision_state_data(raw)
    return data


def _merge_decision_data(
    data: dict,
    state_data: dict,
    *,
    replace_pending: bool = False,
    replace_footer: bool = False,
) -> None:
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
    if any(isinstance(update, dict)
           and update.get("stat") in sampled_stats
           and update.get("value") != sampled_stats[update["stat"]]
           for update in updates):
        data.pop("_footer", None)
        return
    if summary and (replace_footer or "_footer" not in data):
        data["_footer"] = "  " + render_game_label(summary)  # mod text, as state() renders it


def _merged_delivery_gaps(result: dict, wait_result: dict) -> list[dict]:
    # Delivery diagnostics are consumed occurrences, not a replaceable state
    # sample. Keep them across later empty/state-only settlement renders.
    delivery_gaps = list(result.get("delivery_gaps") or [])
    for gap in wait_result.get("delivery_gaps") or []:
        identity = gap.get("_occurrence_id") or gap.get("_bridge_seq")
        if not any((identity is not None and identity == (
                old.get("_occurrence_id") or old.get("_bridge_seq")))
                or (identity is None and gap == old) for old in delivery_gaps):
            delivery_gaps.append(gap)
    return delivery_gaps


_LIVE_SURFACE_KEYS = DECISION_FIELDS + ("unread_story", "playback_status")


def _strip_live_surface(data: dict) -> None:
    """The game is no longer running for this session: no cached control,
    timer, input or pacing hint is live, whatever composition found."""
    for key in _LIVE_SURFACE_KEYS:
        data.pop(key, None)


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


def _closure_note(ctx: HandlerContext, *, unread: bool | None = None) -> str:
    if unread is False:
        return _session_ended_text(getattr(ctx.client, "_stream_process", None))
    if getattr(ctx.client, "_stream_process", None) in ("exiting", "gone"):
        subject = "The game is closing"
    else:
        # A reservation can end while the game is still running.
        subject = "This session's stream is closing"
    if unread is None:
        return subject + ". Call {} to check for any remaining output.".format(tool_ref("wait"))
    return subject + "; its final lines are not read yet. Call {} again to receive them.".format(tool_ref("wait"))


def _same_observation(first: object, second: object) -> bool:
    """Two reads of a published screen/game_state are the same publication."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    if type(first.get("_seq")) is int and type(second.get("_seq")) is int:
        return first["_seq"] == second["_seq"]
    return first == second


def _main_menu_page_texts(ctx: HandlerContext, screen: object, deadline: object,
                          game_state: object = None) -> list[str] | None:
    """The full observed text of a main-menu-context page (rule D2).

    The text is read again from the bridge, so it is used only when it
    belongs to the same screen and game_state as the controls already read;
    a page that changed in between keeps the ordinary texts of the first read.
    """
    if not isinstance(screen, dict) or screen.get("main_menu") is not True:
        return None
    timeout = 1.0
    if isinstance(deadline, (int, float)):
        timeout = max(0.0, min(1.0, deadline - time.monotonic()))
    if timeout <= 0:
        return None
    try:
        code, payload = ctx.client._get("/screen", timeout=timeout)
    except Exception:
        return None
    if code != 200 or not isinstance(payload, dict):
        return None
    texts = payload.get("snapshot_texts")
    current = payload.get("screen")
    if (not isinstance(texts, list) or not all(isinstance(text, str) for text in texts)
            or not isinstance(current, dict) or current.get("main_menu") is not True):
        return None
    if not _same_observation(screen, current):
        return None
    texts_seq = payload.get("snapshot_texts_seq")
    state_seq = game_state.get("_seq") if isinstance(game_state, dict) else None
    if type(texts_seq) is int and type(state_seq) is int and texts_seq != state_seq:
        return None
    return [text for text in texts if text.strip()] or None


_CLOSING_LINE_TYPES = frozenset({
    "narration", "dialogue", "notification", "auto_skipped", "screen_text", "ending",
})


def _closing_lines_unread(ctx: HandlerContext, raw: object) -> bool:
    """Story or an ending the event stream has not delivered to this client."""
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is not int or not isinstance(raw, dict):
        return False
    # Story before a same-stream load's boundary is abandoned, not unread.
    floor = getattr(ctx.client, "_abandoned_story_floor", None)
    floor = floor if type(floor) is int else 0
    held = list(getattr(ctx.client, "_prefetched_events", ()) or ())
    return any(
        isinstance(e, dict) and e.get("type") in _CLOSING_LINE_TYPES
        and not e.get("restored_snapshot")
        and (int(e.get("_seq", 0) or 0) >= floor or e.get("type") == "ending")
        and not _story_row_delivered(ctx, e, raw.get("reset_generation"))
        for e in held + list(raw.get("transcript") or ())
    )


def _reservation_ended_refusal(ctx: HandlerContext) -> dict:
    """An ended reservation has no live controls; say what is known about
    the process the same way wait did."""
    from .action_outcome import reservation_ended_refusal
    return reservation_ended_refusal(getattr(ctx.client, "_stream_process", None))


def _remember_stream_process(ctx: HandlerContext, data: dict) -> None:
    """What is known about the game process on a closed stream: delivered
    closing rows first, then what this client last read, else unconfirmed."""
    if not data.get("stream_closed"):
        return
    known = {"process_exiting": "exiting", "process_gone": "gone"}
    for row in data.get("lifecycle") or ():
        kind = row.get("type")
        if kind in known:
            data["process"] = known[kind]
        elif kind == "reservation_ended" and row.get("process"):
            data["process"] = row["process"]
    if data.get("process") and data["process"] != "unconfirmed":
        ctx.client._stream_process = data["process"]
    elif not data.get("process"):
        data["process"] = getattr(ctx.client, "_stream_process", None) or "unconfirmed"


def _merged_occurrences(result: dict, wait_result: dict) -> dict:
    """Endings and lifecycle rows delivered by any read composing one result,
    deduplicated by bridge sequence; a later read never erases them."""
    merged = {}
    for key in ("endings", "lifecycle"):
        rows = list(result.get(key) or [])
        for row in wait_result.get(key) or []:
            if not any((row.get("seq") is not None and row.get("seq") == old.get("seq"))
                       or row == old for old in rows):
                rows.append(row)
        if rows:
            merged[key] = rows
    return merged


def _carry_delivery_gaps(result: dict, wait_result: dict) -> None:
    _carry_control_notices(result, wait_result)
    result.update(_merged_occurrences(result, wait_result))
    gaps = _merged_delivery_gaps(result, wait_result)
    if gaps:
        result["delivery_gaps"] = gaps
        result["delivery_note"] = "\n".join(gap["text"] for gap in gaps)


def _carry_control_notices(result: dict, wait_result: dict) -> None:
    notices = list(result.get("control_notices") or [])
    for row in wait_result.get("control_notices") or []:
        if row not in notices:
            notices.append(row)
    if notices:
        result["control_notices"] = notices
        result["control_notice"] = "\n".join(row["text"] for row in notices)


def _merged_command_results(result: dict, wait_result: dict) -> list:
    """Late command results from both renders, each once.

    They are consumed deliveries: a "Save was NOT written" correction drained
    into the older render would otherwise vanish when the newer one is
    promoted over it.
    """
    rows = []
    for source in (result, wait_result):
        for row in (source.get("command_results") or []) if isinstance(source, dict) else []:
            if row not in rows:
                rows.append(row)
    return rows


def _set_command_results(result: dict, rows: list) -> None:
    from .format import _late_command_result_shown, _late_command_result_text
    if not rows:
        return
    result["command_results"] = list(rows)
    note = "\n".join(_late_command_result_text(row) for row in rows if _late_command_result_shown(row))
    if note:
        result["command_result_note"] = note


_DELIVERED_STATUS_KEY = "_delivered_status"


def _consumed_status(result: dict) -> Any:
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


def _record_consumed_status(result: dict, previous: Any, newer: dict) -> None:
    """One rule for every composition path (plain and story-preserving
    promotion, wait absorption): the consumed status delivered so far plus
    the newer render's own consumed status."""
    combined = _merge_status_output(previous, _consumed_status(newer))
    if combined:
        result[_DELIVERED_STATUS_KEY] = combined


def _merge_newer_render(
    result: dict,
    newer: Any,
    *,
    keep_story: bool,
    adopt_state: bool = True,
) -> None:
    """Merge a newer render into a composed act/wait result.

    The one composition rule for every act, wait, recovery and settle path.
    The caller states two facts; nothing here guesses them:

    ``adopt_state``: the newer render is the current screen, so its pending,
    controls, footer, ``_data`` and story channels become the result's.
    False when the caller rejected it as a screen (same signature, nothing
    actionable, an error tail): its read still CONSUMED the bridge's event
    stream, so only its occurrences are kept (script story, status, gaps,
    command results, endings and lifecycle rows); its screen scrapes are
    dropped as state the successor render carries.

    ``keep_story``: the story already on the result was delivered to the
    agent and the newer story is merged after it by occurrence and bridge
    sequence. False only when the result's story may be a stale scrape of a
    screen the action left (_adopt_settle_render's map guard) or the result
    holds no story at all (a refusal, a back/advance state render).

    In every mode, overlay rows, delivery gaps, command results and consumed
    status are carried, never dropped with the render that collected them.
    """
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


def _adopt_settle_render(result: dict, newer: dict, *, stale_scrape_risk: bool) -> None:
    """Adopt a settle pass's newer screen (one rule for every post-act pass).

    The delivered story is kept unless it may be a stale scrape: script
    say/narration lines are always kept; other text (a screen scrape) is kept
    only when ``stale_scrape_risk`` is False and the newer render brings no
    story of its own. ``stale_scrape_risk`` is load-bearing: a map/location
    button leaves the old location's scrape on the result, and gluing it onto
    the destination showed the agent a place it had left. Echoes' map travel
    plays a one-shot scene before its menu, which is why script lines bypass
    the guard.
    """
    has_previous_story = bool(
        str(result.get("text") or "").strip() or result.get("story"))
    previous_is_script_story = _result_carries_script_story(result)
    keep_story = has_previous_story and (
        previous_is_script_story
        or (not stale_scrape_risk and not _rendered_has_story_text(newer))
    )
    result["wait"] = newer
    _merge_newer_render(result, newer, keep_story=keep_story)
    result[_SCRIPT_STORY_MARKER] = bool(
        _rendered_has_script_story(newer)
        or (keep_story and previous_is_script_story)
    )


def _adopt_render(result: dict, wait_result: dict, *, merge_status: bool = True) -> None:
    """Make a newer render the result's screen (_merge_newer_render, keep_story=False).

    Overlay rows are the one exception to "the newer render wins".  The
    passive-overlay ledger hands each row out exactly once, so rows already
    spent into ``result`` are carried across the promotion (deduplicated
    against whatever the newer render shows) instead of being dropped with
    the output that happened to collect them.  One test run lost both of
    ECHO-7's answers that way: the settle wait rendered them, and the
    state-change re-render promoted over the top.
    """
    keys = (
        "text",
        "story",
        "_story_rows",
        "screen_text",
        "status",
        "pending",
        "anomaly_note",
        "playback_status",
        "timed_choice",
        "timer_guidance",
        "pacing_guidance",
        "unread_story",
        "input_controls",
        "delivery_gaps",
        "input_guidance",
        "delivery_note",
        "closure_note",
        "command_results",
        "command_result_note",
        "overlay_note",
        "buttons",
        "_buttons_categorized",
        "controls",
        "brief",
        "stream_closed",
        "process",
        "endings",
        "lifecycle",
        "_footer",
        "_data",
        "_pending_raw",
        "_title_boundary",
        "_foreign_action_boundary",
        _OVERLAY_DELIVERIES_KEY,
        _SCREEN_TEXT_BEFORE_STORY_KEY,
        _STORY_RENDER_SECTIONS_KEY,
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
                if type(record.get("_bridge_seq")) is int else {}
            ),
        }
        for record in carried
    ]
    wait_sections = _complete_story_sections(wait_result)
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
        _carry_overlay_deliveries_into(
            result, carried, as_list=carried_as_list)
    sections = _merge_story_render_sections_by_bridge_sequence(
        carried_sections, wait_sections)
    if sections:
        result[_STORY_RENDER_SECTIONS_KEY] = sections
        if all(section.get("occurrence_ids") or type(section.get("_bridge_seq")) is int
               for section in sections):
            result["text"] = "\n".join(section["text"] for section in sections
                                       if section.get("channel") == "text")
        _order_overlay_deliveries_by_sections(result, sections)


def _merge_status_output(previous: Any, current: Any) -> Any:
    """Merge delivered status occurrences without changing wire format.

    Not the same rule as ``format.build_wait_data``'s stat coalescing, which
    runs over the raw events of ONE wait and therefore sums composable numeric
    deltas.  This merges two already-coalesced windows, whose deltas can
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
            fresh_entries = [
                entry for entry in list(value or [])
                if entry not in prior_entries
            ]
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
            combined = list(merged.get(key) or [])
            for item in value:
                if item not in combined:
                    combined.append(item)
            merged[key] = combined
            continue
        merged[key] = value
    return merged


def _complete_story_sections(output: dict) -> list[dict]:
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
        return (normalized[start:start + len(block)] == block
                and not any(i in consumed for i in range(start, start + len(block))))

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
            before = positions[next_start] if next_start is not None else len(sections)
            additions.setdefault(before, []).append({"channel": "text", "text": missing})
        start = end
    complete = []
    for index in range(len(sections) + 1):
        complete.extend(additions.get(index, []))
        if index < len(sections):
            complete.append(sections[index])
    return complete


def _story_section_identified(section: dict) -> bool:
    return bool(section.get("occurrence_ids")) or type(section.get("_bridge_seq")) is int


def _merge_followup_story_sections(previous: list[dict], followup: list[dict]) -> list[dict]:
    """Merge a follow-up wait's story plan into what the agent already has.

    * Previous sections, identified or not, were already assembled for the
      agent and are never dropped.
    * Identified follow-up rows are bridge occurrences: merged by sequence,
      so a genuinely repeated line with its own sequence is kept.
    * Anonymous follow-up prose is a state snapshot (the bridge stamps every
      real story row with a sequence). Only lines not already shown are kept,
      counted per occurrence so a legitimately doubled line survives.
    """
    identified = [s for s in followup
                  if s.get("channel") != "text" or _story_section_identified(s)]
    merged = _merge_story_render_sections_by_bridge_sequence(previous, identified)
    # Where each already-shown line sits in the merged plan, per occurrence.
    shown: dict[str, list[int]] = {}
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
                    and candidate.get("occurrence_ids") == section.get("occurrence_ids")):
                return index
        return None

    # New anonymous lines go just before the next line they precede in the
    # follow-up (an already-shown line or an identified row), else at the end.
    # Anchors only move forward: a repeated line anchors to its next
    # occurrence after the previous anchor, so a snapshot's new line is not
    # placed before story it follows. A repeat with no later occurrence is
    # consumed as already shown without anchoring.
    insertions: dict[int, list[str]] = {}
    pending: list[str] = []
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


def _adopt_render_keeping_story(result: dict, wait_result: dict) -> None:
    """Adopt a newer render's screen after the story already delivered
    (_merge_newer_render, keep_story=True). Also records it as the result's
    ``wait``."""
    previous_sections = _complete_story_sections(result)
    if _active_overlay_snapshot_replaces_previous(result, wait_result):
        # Blocking overlays are current-state snapshots, not occurrences. A
        # settle chain can observe the same LOG/KIT panel several times; only
        # explicitly identified historical rows are additive across those
        # reads. Keeping every unowned snapshot produced sixfold
        # and sevenfold panel replays even though the bridge journal contained
        # one clean screen_text event.
        previous_sections = [
            section for section in previous_sections
            if section.get("channel") != "screen_text"
            or section_identities(section)
        ]
    previous_text = _render_value_text(result.get("text"))
    previous_status = result.get("status")
    if not previous_text:
        previous_text = "\n".join(s["text"] for s in previous_sections if s.get("channel") == "text")
    if _is_co_terminal_older_story_snapshot(
        previous_text,
        previous_sections,
        _render_value_text(wait_result.get("text")),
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
            section for section in _story_render_sections(wait_result)
            if section.get("channel") != "text"
        ]
        data = wait_result.get("_data")
        if isinstance(data, dict) and data.get("story"):
            wait_result["_data"] = {**data, "story": []}
    previous_story = list(result.get("_story_rows", result.get("story")) or [])
    previous_deliveries = _overlay_delivery_records(result)
    story_deliveries = [
        record for record in previous_deliveries
        if record.get("channel") == "story"
    ]
    result[_OVERLAY_DELIVERIES_KEY] = [
        record for record in previous_deliveries
        if record.get("channel") != "story"
    ]
    result["wait"] = wait_result
    _adopt_render(result, wait_result, merge_status=False)
    # Status events are occurrences just like story text. A follow-up state
    # render often carries the successor menu/footer but no event batch; it
    # must not erase a stats/inventory update already delivered by the
    # transaction wait.
    current_status = result.get("status")
    if previous_status:
        result["status"] = _merge_status_output(
            previous_status, current_status)
    promoted_sections = _story_render_sections(result)
    new_text = _render_value_text(result.get("text"))
    if previous_text and previous_text not in new_text:
        result["text"] = _join_story_text(
            previous_text, new_text)
    if previous_story:
        current_story = list(result.get("_story_rows", result.get("story")) or [])
        result["_story_rows"] = merge_story_rows(previous_story, current_story)
        result["story"] = public_story_rows(result["_story_rows"])
    # These occurrences never left the preserved text channel. Reattach only
    # their ownership records; carrying their strings would print them twice.
    _merge_overlay_delivery_records(result, story_deliveries)
    sections = _merge_followup_story_sections(
        previous_sections, promoted_sections)
    if sections:
        result[_STORY_RENDER_SECTIONS_KEY] = sections
        result["text"] = "\n".join(section["text"] for section in sections
                                   if section.get("channel") == "text")
        _order_overlay_deliveries_by_sections(result, sections)


def _keep_rejected_render_occurrences(result: dict, wait_result: dict) -> None:
    """Keep script story from a follow-up wait the settle chain rejected
    (_merge_newer_render, adopt_state=False).

    Every follow-up ``handle_wait`` inside the act settle CONSUMES the bridge
    event stream: ``poll()`` advances the cursor and action-attributed rows are
    booked in the cross-lane delivery ledger.  A branch that then rejects the
    render for its pending/signature shape therefore does not defer those
    lines, it destroys them -- there is no lane left that can serve them
    again.  A multi-agent test run lost 31 NVL lines exactly this way (the
    Echoes antenna storm-damage beat, including ARIA's repair instruction, on five agents),
    silently: no gap marker, and no agent noticed.

    Screen scrapes stay droppable -- a panel snapshot is current state and the
    successor render carries it.  The game's own say/narration lines are
    occurrences and are never droppable, so they are carried onto the act
    result even when the render that delivered them is not.  Worst case this
    shows an unidentified line twice. Only explicit occurrence identities
    authorize removing overlap; identical words can be genuine repetition.
    """
    previous_consumed = _consumed_status(result)
    if wait_result.get("status"):
        result["status"] = _merge_status_output(result.get("status"), wait_result["status"])
    _record_consumed_status(result, previous_consumed, wait_result)
    # Gaps, notices, ending and lifecycle rows (deduplicated by bridge
    # sequence) and consumed corrections travel like story.
    _carry_delivery_gaps(result, wait_result)
    _set_command_results(result, _merged_command_results(result, wait_result))
    if not _rendered_has_script_story(wait_result):
        return
    # JSON has structured story rows and no text section. They have already
    # been consumed/claimed just like rendered prose, so retain them too.
    if isinstance(wait_result.get("story"), list):
        new_story = [row for row in wait_result.get("_story_rows", wait_result["story"])
                     if isinstance(row, dict)
                     and row.get("type") in ("dialogue", "narration", "say")
                     and row.get("source") != "screen_text"]
        if new_story:
            result["_story_rows"] = merge_story_rows(
                result.get("_story_rows", result.get("story")) or [], new_story)
            result["story"] = public_story_rows(result["_story_rows"])
            result[_SCRIPT_STORY_MARKER] = True
    new_text = _render_value_text(wait_result.get("text"))
    if not new_text:
        return
    previous_text = _render_value_text(result.get("text"))
    previous_sections = _complete_story_sections(result)
    # Screen scrapes stay droppable here; only the text channel is absorbed.
    followup = [section for section in _complete_story_sections(wait_result)
                if section.get("channel") == "text"]
    sections = _merge_followup_story_sections(previous_sections, followup)
    merged_text = "\n".join(section["text"] for section in sections
                            if section.get("channel") == "text")
    if merged_text.strip() == previous_text.strip():
        return
    result[_STORY_RENDER_SECTIONS_KEY] = sections
    result["text"] = merged_text
    result[_SCRIPT_STORY_MARKER] = True


def _active_overlay_snapshot_replaces_previous(
    previous: dict,
    current: dict,
) -> bool:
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
    return bool(
        current_text
        and previous_identity
        and previous_identity == current_identity
    )


def _float_param(
    params: dict,
    *keys: str,
    default: float,
) -> float:
    for key in keys:
        if key not in params:
            continue
        try:
            return float(params[key])
        except (TypeError, ValueError):
            return default
    return default


def _story_transition_drain_deadline(
        params: dict, default: float = STORY_CAP_SECONDS) -> float:
    followup_timeout = params.get("timeout", default)
    try:
        followup_timeout = float(followup_timeout)
    except (TypeError, ValueError):
        followup_timeout = default
    hard_cap = _float_param(
        params,
        "_story_transition_hard_timeout",
        "story_transition_hard_timeout",
        default=STORY_CAP_SECONDS,
    )
    deadline = time.monotonic() + min(
        max(0.1, followup_timeout),
        max(0.1, hard_cap),
    )
    result_deadline = params.get("_result_deadline")
    if isinstance(result_deadline, (int, float)):
        deadline = min(deadline, float(result_deadline))
    return deadline


def _story_transition_idle_deadline(params: dict, hard_deadline: float) -> float:
    idle_seconds = _float_param(
        params,
        "_story_transition_idle_timeout",
        "story_transition_idle_timeout",
        default=WAIT_IDLE_SECONDS,
    )
    if idle_seconds <= 0:
        return hard_deadline
    window = _STORY_READ.get()
    return min(hard_deadline, window.deadline if window else time.monotonic() + idle_seconds)


def _story_transition_wait_params(
    params: dict,
    hard_deadline: float,
    idle_deadline: float,
) -> dict:
    remaining = min(hard_deadline, idle_deadline) - time.monotonic()
    followup_params = {
        "timeout": min(
            _STORY_TRANSITION_DRAIN_CHUNK_SECONDS,
            max(0.1, remaining),
        ),
        "_min_wait": 1,
    }
    if isinstance(params.get("_result_deadline"), (int, float)):
        followup_params["_result_deadline"] = params["_result_deadline"]
    if "format" in params:
        followup_params["format"] = params["format"]
    if params.get("_ordinary_only"):
        followup_params["_ordinary_only"] = True
        if params.get("_ordinary_action_id") is not None:
            followup_params["_ordinary_action_id"] = params[
                "_ordinary_action_id"]
    return followup_params


def _clamp_chunk_to_handback(followup_params: dict, settle: Any) -> None:
    """Never let a drain's poll chunk overshoot the story hand-back.

    The drains consult the verdict once per chunk, and their chunk is eight
    seconds.  Without this the hand-back could only be NOTICED up to a chunk
    late, which is the second half of a test run's "20 s constant, ~32 s
    observed": the loop that owns the bound polls in short chunks, but the
    drains that run before it do not.
    """
    if getattr(settle, "quiet_poll", False):
        # A wait does not return early on a title or a called screen, so an
        # eight-second chunk was eight seconds of silence after the game was
        # already waiting.
        followup_params["timeout"] = min(
            followup_params.get("timeout", _STORY_TRANSITION_DRAIN_CHUNK_SECONDS),
            _ACT_SETTLE_QUIET_SECONDS,
        )
    handback_at = getattr(settle, "story_handback_at", None) if settle else None
    if handback_at is None:
        return
    followup_params["timeout"] = min(
        followup_params.get("timeout", _STORY_TRANSITION_DRAIN_CHUNK_SECONDS),
        max(0.1, handback_at - time.monotonic()),
    )

# ---------------------------------------------------------------------------
# One act-settle policy
# ---------------------------------------------------------------------------
# handle_act accreted five independent notions of "the act is done": the
# bridge's structural settle on the scoped receipt, a 3/5/8-second post-action
# timer, the story-entry drain, the decision/story-gap drains, and the overlay
# closure fence.  Each was added for a real defect seen in testing and none of them could
# see the others, so an overlay toggle could satisfy four of them and still
# wait out the caller's entire budget (130/854 acts at exactly
# 60.0 s).  Everything below answers that one question from NAMED EVIDENCE:
#
#   E1 bridge_settled      the act's scoped receipt is settled -- the bridge
#                          observed a structural outcome boundary (new request
#                          id, changed screen signature, or game end) plus its
#                          settle grace of quiet.
#   E2 post_action_sample  a game_state sample provably taken AFTER the act
#                          (shim source coordinates, or the bridge's event
#                          counter).  This is what the 3/5/8-second timers were
#                          standing in for before events carried provenance.
#   E3 decision            a new pending request (id != the acted request id).
#   E4 surface_changed     the rendered decision/controls/screen identity
#                          (rendered_action_surface_signature) != the pre-act snapshot.
#   E5 story_flowing       displayable output within the last QUIET seconds.
#   E6 terminal            game ended / title screen.
#
#   DONE            E1 and (E3 or E4 or E6)
#   DONE            E1 and E2 and not E5      (quiet after a post-action
#                                              sample: nothing more is coming)
#   STORY_HANDBACK  E1 and E5 continuously for 20 s with no E3
#   CONTINUE        otherwise, while the act still expects an outcome
#
# The verdict is a pure function of an evidence record; _ActSettleObserver is
# the only thing that talks to the bridge, and the drains consult the verdict
# rather than running their own independent exits.

# Bridge settle kinds that prove a new interaction is awaiting input.
_SUCCESSOR_SETTLED_BY = frozenset({
    "interaction_successor", "native_choice_screen_successor", "choice_request_successor"})


class _ActSettleObserver:
    """Collects the evidence the act-settle policy runs on.

    One instance per act.  It owns the only bridge read the policy needs (the
    post-action game_state sample) and the only cross-round state (when story
    was last seen, how long E1 and E5 have held together).
    """

    # Never sample the bridge faster than this while waiting for E2.
    _SAMPLE_INTERVAL_SECONDS = 0.5

    def __init__(
        self,
        ctx: "HandlerContext",
        *,
        pre_surface_sig: tuple | None,
        story_entry: bool,
        rescrape_expected: bool,
        acted_request_id: str | None = None,
        pre_pending_id: str | None = None,
        pre_act_seq: int | None = None,
        allow_empty_probe: bool = False,
        allow_derived_terminal: bool = False,
        issued_at: float | None = None,
        handback_seconds: float | None = None,
        pre_rendered: dict | None = None,
    ) -> None:
        self._ctx = ctx
        self._handback_seconds = handback_seconds
        # The pre-click render, for decisions drawn as buttons; and whether a
        # judged render showed its decision buttons gone (an actionable frame
        # without that panel), which makes the same panel's return a successor.
        self._pre_rendered = pre_rendered
        self.pre_surface_left = False
        # The story hand-back's anchor: WHEN THE ACT WAS ISSUED, so the bound
        # is wall time the caller can size against.  Defaults to now for
        # callers with no act behind them (tests, direct use).
        self._issued_at = (
            float(issued_at) if isinstance(issued_at, (int, float))
            else time.monotonic()
        )
        self._pre_surface_sig = pre_surface_sig
        # An act inside the game menu: its pages' own controls are the
        # surface there (a Confirm answered No returns to the page).
        self.pre_game_menu = (
            (((pre_rendered or {}).get("_data") or {}).get("_lifecycle") or {}).get("context")
            == "game_menu")
        self._story_entry = bool(story_entry)
        self._rescrape_expected = bool(rescrape_expected)
        self._stale_request_ids = {
            request_id
            for request_id in (acted_request_id, pre_pending_id)
            if request_id
        }
        # The last game_state seq observed BEFORE submission.  Anything beyond
        # it is a sample the bridge published after we read, which combined
        # with E1 is the weaker of the two proofs and the fallback when the
        # shim stamped no source coordinates.
        self._admission_seq = (
            pre_act_seq if type(pre_act_seq) is int and pre_act_seq > 0
            else None
        )
        self._source_id: str | None = None
        self._source_seq: int | None = None
        self._allow_derived_terminal = bool(allow_derived_terminal)
        self._empty_probe_rounds = 2 if allow_empty_probe else 0
        self._settled = False
        self._navigation_completed = False
        self._applied = False
        self._pre_gameplay_since: float | None = None
        self._post_action_sample = False
        self._last_sample_at = 0.0
        self._story_seen_at: float | None = None
        self._story_signature: tuple | None = None
        # When this act's own script story (dialogue/narration) last changed;
        # a later frame without story is still the same pause.
        self._script_story_at: float | None = None
        self._script_story_signature: str | None = None
        self._settled_story_since: float | None = None
        self.verdict = _ACT_SETTLE_CONTINUE
        self.positive = False
        self.story_handback = False
        self._output_seen = False
        self._successor_settled = False

    # -- inputs ---------------------------------------------------------

    def note_transaction(self, transaction: Any) -> None:
        """Record the scoped receipt's settle state and acceptance stamp."""
        if not isinstance(transaction, dict):
            return
        state = transaction.get("transaction_state")
        if state == "settled":
            self._settled = True
            self._navigation_completed = navigation_receipt_completed(transaction)
            # The bridge proved the click's ordered frame is a NEW interaction
            # awaiting input with a control: that is the act's successor
            # decision, even when it repeats the answered screen's labels,
            # once a reply renders that control (evidence()).
            self._successor_settled = transaction.get("settled_by") in _SUCCESSOR_SETTLED_BY
        if state in {"applied", "settled"} or transaction.get("admission_open"):
            # E1': the shim ran the click. The bridge only calls it settled
            # after its own post-action
            # quiet, so this is strictly earlier than E1 -- and it is the only
            # receipt evidence available while a story burst is running.
            self._applied = True
        source_id = transaction.get("_applied_source_id", transaction.get("_source_id"))
        source_seq = transaction.get("_applied_source_seq", transaction.get("_source_seq"))
        if (
            isinstance(source_id, str)
            and source_id
            and type(source_seq) is int
        ):
            # Acceptance and execution have separate positions. A sample
            # during a highlight delay is not evidence after execution.
            if (self._source_id, self._source_seq) != (source_id, source_seq):
                self._post_action_sample = False
                self._last_sample_at = 0.0
            self._source_id = source_id
            self._source_seq = source_seq

    def note_empty_probe(self, produced_output: bool) -> None:
        """Bound the 'the action has not published anything yet' window."""
        if produced_output:
            self._empty_probe_rounds = 0
        elif self._empty_probe_rounds:
            self._empty_probe_rounds -= 1

    @property
    def anchored(self) -> bool:
        """True when E2 can be decided at all."""
        return bool(
            (self._source_id is not None and type(self._source_seq) is int)
            or type(self._admission_seq) is int
        )

    # -- evidence -------------------------------------------------------

    def _sample_is_post_action(self, now: float) -> bool:
        if self._post_action_sample or not self.anchored:
            return self._post_action_sample
        if now - self._last_sample_at < self._SAMPLE_INTERVAL_SECONDS:
            return False
        self._last_sample_at = now
        try:
            sample = _call_with_timeout(self._ctx.client.game_state, 1.0)
        except Exception:
            sample = None
        if _post_action_sample_is_after(
            sample,
            source_id=self._source_id,
            source_seq=self._source_seq,
            admission_seq=self._admission_seq,
        ):
            self._post_action_sample = True
        return self._post_action_sample

    def _pre_gameplay(self, now: float) -> bool:
        """Is the run still in the bridge's own pre-gameplay lull?

        Read from the ``gameplay_seen`` flag every ``/state`` read already
        carries, so this costs no extra bridge traffic.  Bounded: a run that
        never publishes gameplay must not hold an act open past
        ``_ACT_PRE_GAMEPLAY_WAIT_SECONDS``.
        """
        if getattr(self._ctx.client, "_last_gameplay_seen", None) is not False:
            self._pre_gameplay_since = None
            return False
        if self._pre_gameplay_since is None:
            self._pre_gameplay_since = now
        return now - self._pre_gameplay_since < _ACT_PRE_GAMEPLAY_WAIT_SECONDS

    def evidence(
        self, rendered: Any, *, now: float | None = None,
    ) -> _ActSettleEvidence:
        now = time.monotonic() if now is None else now
        rendered = rendered if isinstance(rendered, dict) else {}
        # E5 is "displayable output ARRIVED recently", never "the render I am
        # holding contains story".  Judging the same render twice must not
        # refresh the clock, or a single narration line would keep the act
        # open forever.
        if _rendered_has_story_text(rendered):
            story_signature = (
                rendered.get("text") or "",
                tuple(repr(item) for item in (rendered.get("story") or [])),
                rendered.get("screen_text") or "",
            )
            if story_signature != self._story_signature:
                self._story_signature = story_signature
                self._story_seen_at = now
        story_flowing = bool(
            self._story_seen_at is not None
            and now - self._story_seen_at <= _ACT_SETTLE_QUIET_SECONDS
        )
        pending_id = _pending_request_id(rendered)
        # A sole option the game takes by itself is not the act's decision:
        # the act reads on to what follows the take.
        auto_advancing = _pending_auto_advancing(rendered)
        if (not self.pre_surface_left and _has_actionable_rendered_state(rendered)
                and _decision_button_labels(rendered) != _decision_button_labels(self._pre_rendered)):
            self.pre_surface_left = True
        evidence = _ActSettleEvidence(
            bridge_settled=self._settled,
            navigation_completed=self._navigation_completed,
            post_action_sample=self._sample_is_post_action(now),
            # One rule for an automatic option: while the game takes a sole
            # option by itself, nothing on screen (a changed button panel
            # included) is the act's decision.
            decision=not auto_advancing and (
                (bool(rendered.get("pending")) and (
                    not pending_id or pending_id not in self._stale_request_ids))
                or _button_decision_successor(rendered, self._pre_rendered, self.pre_surface_left)
                # The bridge's successor counts once its controls reach this
                # reply: a scoped read can return the passage before the menu
                # Same labels as the answered menu still count.
                or (self._successor_settled
                    and pending_id not in self._stale_request_ids
                    and _rendered_successor_controls(rendered))),
            auto_advancing=auto_advancing,
            surface_changed=_rendered_surface_left_pre_act_screen(
                rendered, self._pre_surface_sig, game_menu=self.pre_game_menu),
            story_flowing=story_flowing,
            terminal=bool(
                rendered_ended(rendered)
                or rendered.get("_title_boundary")
            ),
            story_boundary=_story_tail_has_boundary(
                rendered,
                allow_derived_terminal=self._allow_derived_terminal,
            ),
            action_applied=self._applied or self._settled,
            pending_surface=bool(rendered.get("pending")),
            pre_gameplay=self._pre_gameplay(now),
            story_entry=self._story_entry,
            rescrape_expected=self._rescrape_expected,
            empty_probe_pending=self._empty_probe_rounds > 0,
        )
        evidence.text_follows = _rendered_text_follows(self._ctx.client, rendered, now)
        # The act's own story went quiet with nothing to answer: a pause
        # inside the act, not its end (ACT_STORY_PAUSE_SECONDS).
        # Timed from the last NEW script line only: screen text that keeps
        # changing (a terminal's ticking readout) must not extend the pause.
        if _rendered_has_script_story(rendered):
            # Screen text is folded into the story list as narration too.
            script = repr([item for item in (rendered.get("_data") or {}).get("story") or ()
                           if isinstance(item, dict) and item.get("type") in ("dialogue", "narration")
                           and item.get("source") != "screen_text"])
            if script != self._script_story_signature:
                self._script_story_signature = script
                self._script_story_at = now
        evidence.story_pausing = bool(
            evidence.action_applied
            and (not story_flowing or _automatic_passage_frame(rendered))
            and self._script_story_at is not None
            and now - self._script_story_at <= ACT_STORY_PAUSE_SECONDS
            and not (evidence.decision or evidence.terminal or evidence.story_boundary
                     or evidence.pending_surface or _rendered_game_controls(rendered)
                     or _rendered_new_controls(rendered, self._pre_rendered)
                     # A line held for a click ends it even on a frame
                     # that does not repeat the line itself.
                     or _line_awaits_click(rendered))
        )
        if evidence.action_applied and evidence.story_flowing:
            if self._settled_story_since is None:
                # Only "is the clock running" -- E1' (the applied receipt, not
                # E1: the bridge cannot settle while the burst this rule
                # exists for is still emitting) together with E5.  How much
                # time has passed is measured from the ACT's issue below, so
                # the receipt's own scoped drain cannot be added on top of the
                # constant (hand-backs at ~32 s against 20).
                self._settled_story_since = self._story_seen_at or now
        else:
            self._settled_story_since = None
        if self._settled_story_since is not None:
            evidence.settled_story_seconds = now - self._issued_at
        evidence.handback_seconds = self._handback_seconds
        return evidence

    def judge(self, rendered: Any, *, now: float | None = None) -> str:
        """Evaluate the policy against the currently rendered output."""
        evidence = self.evidence(rendered, now=now)
        if isinstance(rendered, dict) and _meaningful_rendered_output(rendered):
            self._output_seen = True
        positive = _act_settle_positive_verdict(evidence)
        self.positive = positive is not None
        self.verdict = _act_settle_verdict(evidence)
        if self.verdict == _ACT_SETTLE_STORY_HANDBACK:
            self.story_handback = True
        return self.verdict

    @property
    def story_handback_at(self) -> float | None:
        """When the story handback becomes due, if E1' and E5 hold now."""
        if self._settled_story_since is None:
            return None
        return self._issued_at + (_ACT_STORY_HANDBACK_SECONDS if self._handback_seconds is None
                                  else self._handback_seconds)

    @property
    def quiet_poll(self) -> bool:
        """May the next poll be one quiet window instead of a whole chunk?

        Once the bridge has settled the act (E1) and the act has shown
        output, the next verdict needs only one more quiet window. An act
        that has shown nothing yet keeps its long chunks: its first
        presentation may take seconds.
        """
        return self._settled and self._output_seen

    @property
    def handback_clock_running(self) -> bool:
        """Is the act accumulating handback time right now?

        The settle loop polls in short chunks while this holds, so the
        handback lands near its own constant instead of a chunk boundary.
        """
        return self._settled_story_since is not None

    @property
    def preempts(self) -> bool:
        """May the last verdict cut a story drain short?

        Only positive evidence may: a drain already knows when it expects
        nothing more, so letting "not awaiting" stop it would just move its
        own stop condition somewhere less tested.
        """
        return self.positive and self.verdict != _ACT_SETTLE_CONTINUE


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
    if settle.judge(current) != _ACT_SETTLE_CONTINUE:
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
        if settle.judge(current) != _ACT_SETTLE_CONTINUE:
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

    deadline = _story_transition_drain_deadline(params)
    idle_deadline = _story_transition_idle_deadline(params, deadline)
    current = wait_result
    current_sig = _visible_output_signature(current)
    while time.monotonic() < deadline and time.monotonic() < idle_deadline:
        followup_params = _story_transition_wait_params(
            params,
            deadline,
            idle_deadline,
        )
        _clamp_chunk_to_handback(followup_params, settle)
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
                idle_deadline = _story_transition_idle_deadline(params, deadline)
            if followup_actionable and not _rendered_has_story_text(followup_result):
                break
        # Non-meaningful transition batches can sit between story lines and
        # the final actionable end screen; keep draining until the bounded
        # idle window expires or the hard story-entry cap is reached.
        if followup_actionable and not _rendered_has_story_text(followup_result):
            break
        if settle is not None:
            settle.judge(current)
            if settle.preempts:
                break
    return current




def _delivered_rollback_hold(rendered: dict) -> bool:
    data = rendered.get("_data") or {}
    status = _playback_status(rendered)
    return (isinstance(status, dict) and status.get("pause_reason") == "held_for_advance"
            and any(row.get("type") == "game_resumed" and row.get("reason") == "rollback"
                    for row in rendered.get("lifecycle") or data.get("lifecycle") or ()))


def _story_tail_has_boundary(
    rendered: dict,
    *,
    allow_derived_terminal: bool = False,
) -> bool:
    """True when a story-tail drain reached a real presentation boundary."""
    if (
        rendered_ended(rendered)
        or rendered.get("_title_boundary")
        or rendered.get("_foreign_action_boundary")
        or _delivered_rollback_hold(rendered)
    ):
        return True
    # A modal panel's navigation is its decision; elsewhere an unnumbered
    # HUD row (info, compact navigation) persists across lines and is none.
    data = rendered.get("_data") or {}
    modal = bool(data.get("_overlay_active") or data.get("_modal_overlay_screens"))
    if _line_held_for_click(rendered):
        return True
    if modal:
        return _has_actionable_rendered_state(rendered)
    if _pending_auto_advancing(rendered):
        return False
    return _rendered_numbered_controls(rendered) or _rendered_game_controls(rendered, compact_only=True)


def wait_reached_stop(result: dict) -> bool:
    """Did this wait() reply reach a point a looping caller stops at?

    A decision (pending request or buttons), a closed stream, an error, a
    return to the title, or a stop the wait loop recorded that more waiting
    cannot pass: a line held for a click or for advance (held_line, also a
    restored line after rewind or load), a decision, the game's end, an
    interrupt. Only idle, deadline and story_window returns go on. The CLI
    wait loop uses it; an MCP wait returns once anyway.
    """
    return bool(result.get("_ended_by") in ("held_line", "decision", "game_ended", "interrupted")
                or any(result.get(key) for key in
                       ("pending", "buttons", "stream_closed", "error", "_title_boundary")))


def _automatic_passage_frame(rendered: dict) -> bool:
    """An advancing line, including a redraw beside a lone menu shortcut."""
    status = _playback_status(rendered)
    if auto_reading_line(status):
        return True
    # During a page redraw Ren'Py briefly clears line_awaits_click before
    # auto-forward starts timing the next line. A new menu, pause or called
    # screen still ends the passage. Check the actual action, not the label.
    return (isinstance(status, dict) and status.get("line_awaits_click") is False
            and bool(status.get("native_afm_enabled")) and playback_in_progress(status)
            and _only_menu_shortcut(rendered))


def _owned_passage_continues(rendered: dict) -> bool:
    if _automatic_passage_frame(rendered):
        return True
    # Between say statements the shim can be advancing with no line on
    # screen. Require script evidence from the owned read in that gap.
    status = _playback_status(rendered)
    return (isinstance(status, dict) and status.get("auto_advance_requested")
            and status.get("line_awaits_click") is False and playback_in_progress(status)
            and _rendered_has_script_story(rendered))


def _only_menu_shortcut(rendered: dict, *, include_navigation=False, toolbar=False) -> bool:
    data = rendered.get("_data") or {}
    if any(data.get(k) for k in ("_live_prompt_screens", "_overlay_active",
                                 "_modal_overlay_screens", "timed_choice", "pending")):
        return False
    rows = [r for r in data.get("_interactions") or () if isinstance(r, dict) and selectable_row(r)]
    if toolbar:
        return bool(rows) and all(row.get("source") == "button" and playback_shortcut(row) for row in rows)
    return (len(rows) == 1 and rows[0].get("source") == "button"
            and not rows[0].get("modal") and rows[0].get("action_names") == ["ShowMenu"]
            and (rows[0].get("screen") == "_focus_list"
                 or (include_navigation and rows[0].get("type") == "nav")))


def _completed_image_click(transaction: dict, result: dict) -> bool:
    label = (transaction.get("resolved_label") or transaction.get("label")
             or result.get("resolved_label") or result.get("label"))
    return (transaction.get("resolved_as") == "button"
            and transaction.get("transaction_state") == "settled"
            and transaction.get("click_executed") is True
            and str(label).startswith("[image button, "))


def _before_first_line(rendered: dict) -> bool:
    # Between a map closing and the first say, native AFM may not have
    # started. The lone ShowMenu shortcut is still only navigation.
    return (_only_menu_shortcut(rendered, include_navigation=True)
            and not _story_tail_has_boundary(rendered)
            and not _rendered_has_story_text(rendered)
            and not any(rendered.get(key) for key in ("error", "pending", "_outage_reported", "unread_story")))


def _rendered_game_controls(rendered: dict, *, compact_only: bool = False) -> bool:
    """Does the reply list buttons beyond persistent navigation and HUD info?

    A compact game category (a map's destinations, a week menu) is answered
    by label: it is the game's decision, though unnumbered. One rule for an
    act's story hand-back and a wait's "nothing new" note.
    """
    data = rendered.get("_data") or {}
    from .format import categorize_buttons_indexed, get_category_meta, has_selectable_prompt_button
    if "buttons" not in data:
        return not compact_only and bool(rendered.get("buttons"))
    enabled = [row for row in data.get("buttons") or ()
               if isinstance(row, dict) and selectable_row(row)]
    if not enabled:
        return False
    if not compact_only and has_selectable_prompt_button(dict(data, buttons=enabled)):
        return True
    try:
        categories = set(categorize_buttons_indexed(enabled))
        if compact_only or auto_reading_line(_playback_status(rendered)):
            # An unowned compact sidebar beside an actively advancing say
            # line is not the next map. An awaited panel is still a decision.
            meta, _ = get_category_meta(data.get("_button_categories"))
            game = categories - {"navigation", "info"}
            compact = {cat for cat in game if cat in meta and meta[cat][2]}
            if (compact and compact == game and auto_reading_line(_playback_status(rendered))
                    and not has_selectable_prompt_button(dict(data, buttons=enabled))):
                return False
            if compact_only:
                return bool(compact)
    except Exception:
        return not compact_only
    if not categories or categories - {"navigation", "info"}:
        return True
    if len(enabled) == 1:
        if enabled[0].get("screen") == "_focus_list" and _automatic_passage_frame(rendered):
            return False
        # A game's own toolbar can carry the same ShowMenu shortcut.
        # Keep a lone Return or an awaited control as a real answer.
        if (_rendered_has_script_story(rendered)
                and _only_menu_shortcut(rendered, include_navigation=True)):
            return False
    # A splash or notice can offer a single navigation action, without
    # a modal flag. Exclude persistent quick controls and passive labels.
    return (len(enabled) == 1 and enabled[0].get("screen") not in (None, "", "quick_menu", "hud")
            and bool(enabled[0].get("label")) and "navigation" in categories)


def _rendered_new_controls(rendered: dict, pre_rendered: dict | None) -> bool:
    """Does *rendered* offer something to operate that the pre-act screen did not?

    An operable input control (bar, slider, drag, text field) or an enabled
    button whose label the pre-act screen did not show. Navigation and HUD
    buttons (a quick menu that appears once story plays) do not count,
    unless one is the screen's only button: a called screen's lone
    "Continue". Buttons present before the act do not count either.
    """
    def parts(render):
        if not isinstance(render, dict):
            return [], []
        data = render.get("_data") if isinstance(render.get("_data"), dict) else {}
        buttons = list(render.get("buttons") or []) + list(data.get("buttons") or [])
        controls = list(render.get("input_controls") or []) + list(data.get("input_controls") or [])
        return [b for b in buttons if isinstance(b, dict)], controls

    buttons, controls = parts(rendered)
    if any(isinstance(row, dict) and row.get("operations") for row in controls):
        return True
    enabled = [b for b in buttons if b.get("label") and selectable_row(b)]
    labels = {_normalize_label(str(b["label"])) for b in enabled}
    categories = {}
    try:
        from .format import categorize_buttons_indexed
        for category, rows in categorize_buttons_indexed(enabled).items():
            for row in rows:
                categories[_normalize_label(str(row.get("label") or ""))] = category
    except Exception:
        pass
    before = {_normalize_label(str(b.get("label") or "")) for b in parts(pre_rendered)[0] if selectable_row(b)}
    for b in enabled:
        label = _normalize_label(str(b["label"]))
        if label in before:
            continue
        category = b.get("_category") or categories.get(label)
        # Ren'Py's quick menu is chrome even with one button enabled; a lone
        # navigation button elsewhere is a called screen's own answer.
        if category in ("navigation", "info") and (
                len(labels) > 1 or b.get("screen") == "quick_menu"
                or (b.get("screen") == "_focus_list" and _automatic_passage_frame(rendered))):
            continue
        return True
    return False


def _rendered_text_follows(client: Any, rendered: dict, now: float | None = None) -> bool:
    """Is this reply's surface one whose declared text is still on its way?

    The marker comes from the game_state the reply was composed from; the
    client keeps the hold's clock, shared with its wait loop, so the bound
    is counted once per surface (act_settle.TEXT_FOLLOWS_MAX_SECONDS).
    """
    data = rendered.get("_data") or {}
    marker = rendered.get("_text_follows") or data.get("_text_follows")
    if not isinstance(marker, dict) or rendered_ended(rendered):
        return False
    state = getattr(client, "__dict__", None)
    if not isinstance(state, dict):
        return False
    from .act_settle import text_follows_remaining
    seen = state.setdefault("_text_follows_seen", {})
    return text_follows_remaining(marker, seen, time.monotonic() if now is None else now) > 0


def _pending_auto_advancing(rendered: dict) -> bool:
    """Is a sole option the game takes by itself what this reply shows?

    Either the rendered pending carries the flag, or (with no request
    published at all) the game state does, beside the game's own controls.
    """
    data = rendered.get("_data") or {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw")
    if isinstance(raw, dict) and raw.get("type") == "choice_request":
        # A current published request supersedes a request-less preview.
        # Only the request's own resolver can still be taking its choice.
        return raw.get("_auto_advancing") is True and bool(rendered.get("pending") or data.get("pending"))
    if rendered.get("_sole_option_auto_advancing") is True or data.get("_sole_option_auto_advancing") is True:
        return True
    return bool(rendered.get("pending") or data.get("pending")) and (
        isinstance(raw, dict) and raw.get("_auto_advancing") is True)


def _playback_status(rendered: dict) -> object:
    return rendered.get("playback_status") or (rendered.get("_data") or {}).get("playback_status")


def _auto_advance_off(rendered: dict) -> bool:
    """Is dialogue paused by the player's own setting (no other pause reason)?

    Native AFM on plays the line too (line_held_by_playback, the bridge's rule).
    """
    return line_held_by_playback(_playback_status(rendered))


def _line_awaits_click(rendered: dict) -> bool:
    """The game waits for a click on what it drew (the bridge's rule)."""
    return line_awaits_click(_playback_status(rendered))


def _line_held_for_click(rendered: dict) -> bool:
    """Delivered story the game now waits on: auto-advance is off.

    Owner decision: a human sees the line and clicks, so the
    line is a boundary, and the way on is advance, not wait. A {nw} line,
    a timed pause, a drawn game timer or a menu's frame is not held; an
    untimed pause is (line_awaits_click).
    """
    return (_line_awaits_click(rendered) and _rendered_has_story_text(rendered)
            and not rendered.get("pending") and not (rendered.get("_data") or {}).get("pending"))


def _advance_hint() -> str:
    return "Auto-advance is off; call {} to continue.".format(tool_ref("advance"))


def _drain_story_gap_after_choice_action(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    wait_result: dict,
    settle: "_ActSettleObserver | None" = None,
) -> dict:
    """Continue after story-only action transitions until a decision appears.

    Subordinate to the settle policy in the same way as the story-entry drain:
    with *settle* supplied, the verdict may end this loop before its own idle
    or hard cap does.
    """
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

    deadline = _story_transition_drain_deadline(params)
    idle_deadline = _story_transition_idle_deadline(params, deadline)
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
        )
        _clamp_chunk_to_handback(followup_params, settle)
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
            idle_deadline = _story_transition_idle_deadline(params, deadline)
        if empty_probe_rounds:
            if _meaningful_rendered_output(followup_result) or followup_boundary:
                empty_probe_rounds = 0
            else:
                empty_probe_rounds -= 1
                if empty_probe_rounds == 0:
                    # Two ordinary wait chunks give an action up to sixteen
                    # seconds to publish its first presentation. Repeated
                    # immediate empty responses must not spin through the
                    # entire story-transition idle window.
                    break
        if settle is not None:
            settle.note_empty_probe(
                _meaningful_rendered_output(followup_result)
                or followup_boundary
            )
        if followup_boundary:
            break
        if settle is not None:
            settle.judge(current)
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
    shown = getattr(ctx.client, "rendered_receipts", None)
    if not isinstance(shown, list):
        shown = []
        ctx.client.rendered_receipts = shown
    if nonce in shown:
        result["_receipt_rendered_before"] = True
        return
    shown.append(nonce)
    del shown[:-64]


def _late_input_confirmation(result: dict) -> dict | None:
    """The late confirmed completion of this input's own confirmation hook.

    Only a row proving the same action (its hook nonce) with an executed
    confirm click, no skip and no residual uncertainty may replace the
    unconfirmed headline: a hook that found no confirm screen
    succeeded without proving submission. Anything else keeps the warning.
    """
    if not result.get("auto_confirm_unconfirmed"):
        return None
    for row in result.get("command_results") or ():
        if (not isinstance(row, dict) or row.get("success") is not True
                or row.get("click_executed") is not True or row.get("outcome_unconfirmed")
                or row.get("auto_confirm_skipped")):
            continue
        if _is_own_hook_row(result, row):
            return row
    return None


def _is_own_hook_row(result: dict, row: dict) -> bool:
    """Is *row* a receipt of this input's own confirmation hook?

    The exact hook nonce decides when it is known: an earlier readiness probe
    of the same input shares the prefix but is not the hook whose outcome is
    open. The prefix only identifies a hook whose
    receipt never named its nonce.
    """
    nonce = row.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return False
    hook_nonce = result.get("auto_confirm_nonce")
    if isinstance(hook_nonce, str) and hook_nonce:
        return nonce == hook_nonce
    input_nonce = result.get("input_nonce")
    return bool(isinstance(input_nonce, str) and input_nonce
                and row.get("command") == "after_input_text"
                and nonce.startswith("input-hook-{}-".format(input_nonce)))


def render_tool_result_text(result: dict) -> str:
    """Join rendered handler sections into the text agents expect.

    error and warning lead the output: a swallowed error renders as
    "(no new events)" and a dropped recovery warning tells the agent
    its act succeeded cleanly when it may not have executed at all —
    both are silent-failure modes.
    """
    sections = []
    if result.get("surface_current") is False:
        # Keep captured story and execution evidence, but do not present an
        # interrupted observation's old controls as another live decision.
        # JSON retains those historical rows with surface_current=False.
        # A status rendered from consumed stat/inventory deltas (a dict in
        # _data) is delivered once and kept; a live status line is not,
        # also after a promotion replaced that _data.
        consumed = _consumed_status(result)
        result = {key: value for key, value in result.items() if key not in {
            "pending", "buttons", "brief", "_footer", "stream_closed",
            "input_guidance", "screen_open", "pacing_guidance",
            "timer_guidance", "binding_guidance", "status",
        }}
        if consumed:
            result["status"] = consumed
        # What to do next depends on the server's tools and on what the
        # recovery still owes: the recovery notice above this says it.
        sections.append("Recovered observation; this is not the current screen.")
    transport = result.get("transport")
    if isinstance(transport, dict) and transport_health(transport)["visible"]:
        sections.append("Transport: " + transport_health(transport)["message"])
    err = result.get("error")
    # A refusal provably did not run: its reason reads as one plain line,
    # without the error glyph, the "Command failed" message, or the bare
    # transaction status (driver view, Nov 2 2026). JSON keeps all of them.
    refused = False
    if err:
        # Coerce non-string errors (dict/exception) rather than dropping
        # them into "(no new events)" — never swallow a failure.
        from .action_outcome import action_verdict
        kind = action_verdict(result).kind
        refused = kind == 'refused'
        prefix = ("Outcome unconfirmed: " if kind == 'unconfirmed'
                  else "" if refused else "✗ ERROR: ")
        sections.append(prefix + render_game_text(err))
    if err and not refused and result.get("message") and result["message"] != err:
        sections.append(render_game_text(result["message"]))
    command_nonce = result.get("command_nonce")
    if not (isinstance(command_nonce, str) and command_nonce) or result.get("action_nonce"):
        command_nonce = None
    if err and command_nonce and command_nonce not in render_game_text(err):
        from .action_outcome import action_recovery, action_verdict
        # A retired command's nonce has nothing more to say (recovery: state).
        if action_verdict(result).kind == 'unconfirmed' and action_recovery(result) == 'wait':
            # The recovery advice names the nonce; text must carry its value.
            sections.append("Recover using the same command_nonce={} on the same tool call.".format(
                json.dumps(command_nonce, ensure_ascii=False)))
            if isinstance(result.get("nonce_guidance"), str):
                sections.append(result["nonce_guidance"])
    warning = result.get("warning")
    # The story hand-back hint follows the story it hands back: above it,
    # agents read "No choice yet" below the story as "nothing happened".
    handback_note = (warning if isinstance(warning, str) and warning.startswith((
        "No choice yet", "Every listed option is disabled", "The action ran. Do not repeat it.",
        "The action ran; more story may still follow.", "The transaction is still settling.",
        "The action ran and the next choices are shown", *_TIMEOUT_WARNINGS,
        "The choice resolved, but its successor menu is still settling.",
        "The successor menu is visible, but the prior action is still settling.")) else None)
    title_hint = isinstance(warning, str) and warning.startswith(_TITLE_WAIT_PREFIX)
    if warning and handback_note is None and not title_hint:
        # A warning is guidance for a normal condition ("story is still
        # arriving"); the alarm glyph stays reserved for game errors.
        sections.append("Note: " + render_game_text(warning))
    after_progress = result.get("auto_confirm_after_progress") is True
    if result.get("auto_confirm_error") and after_progress:
        # The story moved past the input; what failed is the adapter's own
        # confirm step, which may still have had effects.
        receipt = result.get("auto_confirm_receipt") if isinstance(result.get("auto_confirm_receipt"), dict) else {}
        detail = receipt.get("error") or result.get("auto_confirm_reason")
        sections.append("Your input was taken and the story moved on, but the game adapter's "
                        "confirm step failed" + (": " + render_game_text(str(detail)) if detail else "")
                        + ". Do not repeat the input.")
    elif result.get("auto_confirm_error"):
        sections.append("Input was entered, but automatic confirmation failed: "
                        + render_game_text(result["auto_confirm_error"]) + " Read state before continuing.")
    late_confirmation = _late_input_confirmation(result)
    late_receipt = result.get("auto_confirm_late_receipt")
    if result.get("auto_confirm_unconfirmed") and after_progress and late_confirmation is None:
        if isinstance(late_receipt, dict) and late_receipt.get("success") is False:
            detail = late_receipt.get("error") or late_receipt.get("reason")
            sections.append("Your input was taken and the story moved on, but the game adapter's "
                            "confirm step failed" + (": " + render_game_text(str(detail)) if detail else "")
                            + ". Do not repeat the input.")
        else:
            sections.append("Your input was taken and the story moved on; the game adapter's confirm "
                            "step has not reported its result. Do not repeat the input.")
    elif late_confirmation is not None:
        # The confirmation hook of this same input succeeded late: the
        # input was submitted, and that is the whole headline.
        sections.append("Submitted.")
    elif result.get("auto_confirm_unconfirmed"):
        sections.append("Input was entered, but automatic confirmation is unconfirmed. "
                        "Read state before continuing; do not submit the input again.")
    if isinstance(result.get("binding_guidance"), str):
        sections.append(result["binding_guidance"])
    if isinstance(result.get("retry_note"), str):
        sections.append(result["retry_note"])
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else result
    from .presentation import split_sections_at_sequence
    before_receipt, after_receipt = split_sections_at_sequence(
        _story_render_sections(result), transaction.get("accepted_event_seq"))
    if before_receipt:
        sections.append(_render_story_section_plan(before_receipt))
    receipt_label = None
    if _receipt_renderable(result) and not result.get("_receipt_rendered_before"):
        label = transaction.get("resolved_label") or transaction.get("label")
        # A native index is a game value, not the number shown by the frontend.
        # Only this invocation's verified selector supplies a presented number.
        number = result.get("presented_number")
        if isinstance(label, str) and label:
            receipt_label = label
            sections.append("{} {}{}".format(
                "Selected" if transaction.get("resolved_as") == "choice" else "Clicked",
                str(number) + ": " if type(number) is int and number > 0 else "", render_game_label(label)))
    if isinstance(result.get("input_guidance"), str):
        sections.append(result["input_guidance"])
    ended_while_typing = result.get("ended_while_typing") and result.get("confirmed")
    if ended_while_typing:
        sections.append("The game ended the input during typing. Acceptance is unknown.")
    elif result.get("text_altered") is True and result.get("masked") and result.get("confirmed"):
        sections.append("The game accepted a different value from the hidden text you submitted.")
    accepted_value, typed = result.get("value"), result.get("submitted_text")
    if (not ended_while_typing and _input_resolved_by_agent(result)
            and isinstance(accepted_value, str) and isinstance(typed, str)
            and accepted_value != typed and result.get("masked") is not True):
        # The game's allow/exclude/length filters kept something else.
        sections.append("The game accepted: " + json.dumps(render_game_label(accepted_value), ensure_ascii=False))
    if result.get("screen_open"):
        sections.append(str(result.get("next_step") or
            "The text is entered, but the input screen is still open. "
            "Act on its confirm control to continue; do not type the text again."))
    if result.get("input_pending") and result.get("accepted"):
        sections.append(render_game_text(result.get("message") or
            "Input accepted; native completion is still pending. Use wait to observe it; do not submit different text."))
    if isinstance(result.get("delivery_note"), str):
        sections.append(result["delivery_note"])
    if late_confirmation is not None:
        from .format import _late_command_result_shown, _late_command_result_text
        others = [row for row in result.get("command_results") or ()
                  if isinstance(row, dict) and row is not late_confirmation
                  and _late_command_result_shown(row)]
        if others:
            sections.append("\n".join(_late_command_result_text(row) for row in others))
    elif isinstance(result.get("command_result_note"), str):
        sections.append(result["command_result_note"])
    if isinstance(result.get("control_notice"), str):
        sections.append(result["control_notice"])
    if result.get("external_link_returned"):
        sections.extend("External URL (not opened): " + render_game_label(url) for url in result.get("urls", ())
                        if isinstance(url, str))
    if result.get("timer_released"):
        sections.append("The countdown was released. Its timeout is a separate game event; wait to observe the outcome.")
    if result.get("binding_validation") == "unverified" and (
            err or result.get("success", result.get("ok")) is False):
        # Under the default policy most clicks are unverified; on a success
        # the line only taught agents to ignore it. A failure keeps it
        # as a clue. JSON always carries binding_validation.
        sections.append("Binding validation: unverified (compatibility policy).")
    if result.get("operation") == "drag":
        if result.get("gesture_completed") is True and result.get("release_delivered") is True:
            computed = result.get("computed_target_control_id")
            requested = result.get("target_control_id")
            if result.get("target_matched") is False:
                sections.append("Drag input completed, but the requested target was not reached: landed on {} instead of {}. Read state before another action.".format(
                    render_game_label(result.get("computed_target_label") or computed or "no drop target"),
                    render_game_label(result.get("target_label") or requested)))
            else:
                sections.append("Drag gesture completed; native target: {}. This does not assert game acceptance.".format(
                    render_game_label(computed or result.get("computed_target_status", "unavailable"))))
        elif result.get("execution_applied") is True or result.get("input_started") is True:
            sections.append("Drag input started; release delivered: {}. Read state before a new action; do not repeat this drag.".format(
                result.get("release_delivered") is True))
        elif (result.get("execution_applied") is False
              and (result.get("transaction_state") in {"failed", "rejected"}
                   or (result.get("transaction_state") is None and not result.get("action_nonce")
                       and result.get("success") is False))
              and result.get("input_started") is not True):
            sections.append("Drag refused before any effect; nothing was moved.")
        elif result.get("execution_applied") is False:
            sections.append("No drag input effect has been observed yet; the operation is still pending. Continue with wait.")
        else:
            sections.append("Drag requested; input delivery and completion are not yet confirmed. Continue with wait.")
        if result.get("readback_status") == "observed":
            sections.append("Observed final drag position: {} ({}).".format(
                result.get("final_position"), result.get("coordinate_space")))
        elif result.get("readback_reason") == "drag_snap_in_progress":
            sections.append("The game is moving the dragged item (for example back to its start); its "
                            "final position is not known yet. Read state before relying on where it ended.")
        if result.get("callback_observation_status") in {"truncated", "unavailable"}:
            sections.append("Drag callback observations: {}.".format(result["callback_observation_status"]))
    if result.get("operation") == "adjust":
        requested = result.get("requested_value")
        if result.get("readback_status") == "observed":
            sections.append("Adjustment: requested {}; applied {}; observed position {}.".format(
                requested, result.get("applied_value"), result.get("observed_value")))
        elif result.get("execution_applied"):
            sections.append("Adjustment applied at position {}; rebuilt readback is {}.".format(
                result.get("applied_value"), result.get("readback_status") or "unconfirmed"))
        elif not err and result.get("transaction_state") in {"accepted", "applied", "acceptance_unknown"}:
            sections.append("Adjustment requested at position {}; execution is not yet confirmed. Continue with wait.".format(requested))
    elif result.get('operation') != 'drag' and not err:
        from .action_outcome import action_verdict
        verdict = action_verdict(result)
        if verdict.kind == 'pending' and verdict.recovery == 'wait' and not result.get('input_pending'):
            if command_nonce:
                sections.append(
                    "Command accepted; execution is not yet confirmed. Check its "
                    "outcome using the same command_nonce={} on the same tool call.".format(
                        json.dumps(command_nonce, ensure_ascii=False)))
                if isinstance(result.get("nonce_guidance"), str):
                    sections.append(result["nonce_guidance"])
            else:
                nonce = result.get("action_nonce") or transaction.get("action_nonce")
                continuation = (tool_ref("wait", action_nonce=nonce, phrase=False)
                                if isinstance(nonce, str) and nonce else tool_ref("wait", phrase=False))
                if warning != _unconfirmed_submission_warning(nonce):
                    sections.append('Action accepted; execution is not yet confirmed. Continue with ' + continuation + '.')
    # The default operator policy is silent in text (driver view, Nov 2
    # 2026); JSON always carries it. Only a non-default choice the agent
    # must know about is named: strict bindings explain refusals, and
    # opening links has effects outside the game.
    policy = result.get("operator_policy")
    if isinstance(policy, dict) and policy.get("strict_action_bindings") is True:
        sections.append("Action binding policy: strict (unverified bindings refuse).")
    if isinstance(policy, dict) and policy.get("external_links") == "open":
        sections.append("External links: opening enabled by the operator.")
    # A crashed game is not story: it leads, like error/warning, because
    # every later section (buttons, stats) looks normal on the exception
    # screen and an agent cannot tell the difference from them alone.
    anomaly_note = result.get("anomaly_note")
    if anomaly_note:
        sections.append(
            "⚠ " + render_game_text(anomaly_note))
    render_sections = after_receipt
    pending_text = result.get("pending")
    pending_text = pending_text if isinstance(pending_text, str) else ""
    # Lines that only repeat the picked option or the menu's caption are shown
    # once (display only; VNFLIGHT_DEDUPE_ECHOES=0 turns this off).
    from .presentation import dedupe_echoed_lines
    from .format import pending_requires_choice
    at_choice = bool(pending_text) and pending_requires_choice(result.get("_pending_raw"))
    told = [section for section in (_story_render_sections(result) or ())
            if isinstance(section, dict) and str(section.get("text") or "").strip()]
    if told and (told[-1].get("panel_row") or told[-1].get("channel") == "screen_text"):
        # The last rows are a panel or list, not a caption told again: the
        # caption echo rule leaves them alone.
        at_choice = False
    if before_receipt or (result.get(_STORY_RENDER_SECTIONS_KEY) and render_sections):
        story_text = dedupe_echoed_lines(
            _render_story_section_plan(render_sections),
            selected_label=receipt_label, at_choice=at_choice) if render_sections else ""
        if story_text:
            sections.append(story_text)
        story_keys = ()
    else:
        story_keys = ("screen_text", "text") if result.get(
            _SCREEN_TEXT_BEFORE_STORY_KEY
        ) else ("text", "screen_text")
    for key in (
        *story_keys, "status", "_guidance", "rewind_history", "pending", "overlay_note", "buttons", "brief",
    ):
        if key == "_guidance":
            if title_hint:
                sections.append("Note: " + render_game_text(warning))
            # Pause and timer hints follow the action's result and the story,
            # beside the decision they describe.
            for name in ("pacing_guidance", "timer_guidance"):
                guidance = result.get(name)
                if isinstance(guidance, str):
                    sections.append("Note: " + guidance if guidance == act_story_handback_hint() else guidance)
            continue
        val = result.get(key)
        if key == "text" and isinstance(val, str):
            if result.get("reason") in ("reservation_pending", "unsupported_engine") and val == err:
                continue  # This is the same diagnostic as the error above.
            val = dedupe_echoed_lines(val, selected_label=receipt_label, at_choice=at_choice)
        if val and isinstance(val, str):
            # An admission acknowledgement is obsolete once the operation has
            # finished. Keep the final receipt and any uncertainty warning.
            if (key == "status" and val in {"accepted", "submitted"}
                    and transaction.get("transaction_state") in {"accepted", "settled", "failed", "rejected"}):
                continue
            if key == "status" and val == "ended" and result.get("stream_closed"):
                continue
            if key == "status" and refused and val in {"failed", "rejected", "refused"}:
                continue
            if (key == "status" and val == "resolved" and result.get("input_nonce")
                    and _input_resolved_by_agent(result)):
                # An input outcome's receipt reads as the input's own line.
                if ended_while_typing or "Submitted." in sections:
                    continue
                val = "Submitted."
            # ``(no new events)`` is a fallback sentinel, not an event. If
            # another surface contributes output, including a story render
            # plan or footer, never present the sentinel beside it. When it
            # is the only value, the empty section list below still returns
            # the same sentinel.
            if val.strip() == "(no new events)":
                continue
            if key == "status" and re.fullmatch(r"[a-z][a-z_]*", val):
                # A lifecycle or receipt word ("playing", "accepted") is a
                # fact about the game, never a bare line among the story.
                val = "status: " + val
            # Choice rendering includes categorized trailing actions inside
            # the pending block. A late state merge can also retain the same
            # formatted button block as a top-level section; render it once,
            # based on the complete presentation block rather than raw labels.
            if (
                key == "buttons"
                and val.strip()
                and val.strip() in pending_text
            ):
                continue
            sections.append(val)
    if handback_note is not None:
        sections.append("Note: " + render_game_text(handback_note))
    if isinstance(result.get("closure_note"), str):
        sections.append(result["closure_note"])
    if (result.get("stream_closed") and not result.get("closure_note") and result.get("status") != "ended"
            and result.get("reason") != "reservation_ended") and not any(
            row.get("type") in ("process_exiting", "process_gone", "reservation_ended")
            for row in result.get("lifecycle") or ()):
        # The closing row was delivered earlier; say why nothing follows.
        process = result.get("process") or (result.get("_data") or {}).get("process") or "unconfirmed"
        sections.append(_session_ended_text(process))
    if not sections and not err and result.get("success") is True:
        # A successful navigation command (rewind, replay, advance) carries no
        # story of its own; say what it did instead of "(no new events)".
        if isinstance(result.get("message"), str) and result["message"].strip():
            sections.append(render_game_text(result["message"]))
        if result.get("command") == "rewind":
            sections.append(rewind_landing_unread_note())
        elif result.get("command") in {"replay", "advance"}:
            sections.append(story_landed_note())
    footer = result.get("_footer")
    if footer and isinstance(footer, str):
        sections.append(footer)
    if sections:
        return "\n\n".join(sections)
    return "(no new events)"


def strip_internal_result_fields(result: dict) -> dict:
    """Remove diagnostic/private keys from agent-facing tool output."""
    def scrub(value: Any, *, response_envelope: bool = False,
              story_row: bool = False) -> Any:
        if isinstance(value, dict):
            if "controls" in value and "_data" in value:
                from .format import presented_controls
                value = dict(value, controls=presented_controls(value.get("_data") or {}, value))
            return {
                k: ([scrub(item, story_row=True) for item in v]
                    if response_envelope and k == "story" and isinstance(v, list)
                    else scrub(v, response_envelope=response_envelope and k == "wait"))
                for k, v in value.items()
                if (not k.startswith("_") or k == "_footer")
                # JSON story identities remain available during composition
                # and follow-up deduplication; only the public copy hides them.
                and not (story_row and k in (
                    "overlay_delivery_id", "passive_overlay_snapshot"))
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    # Act/input/settle producers embed rendered follow-ups under "wait".
    # Other descendants are game data, even when their keys happen to be
    # "story" or "wait"; their non-private fields must remain intact.
    return scrub(result, response_envelope=True)


def _input_resolved_by_agent(result: dict) -> bool:
    """This call's input completed the prompt: natively confirmed and
    successful, not typed over by the player, and the input screen closed."""
    return (result.get("confirmed") is True and _result_succeeded(result)
            and result.get("resolved_by") != "user" and not result.get("screen_open"))


def _result_succeeded(result: dict) -> bool:
    transaction_state = result.get("transaction_state")
    if transaction_state:
        return transaction_state not in {"failed", "rejected"}
    return bool(result.get("success", result.get("ok")))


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


def _button_runs_start_action(result: dict, pre_rendered: dict | None, *,
                              button_context: bool = False, target: object = None,
                              actions: frozenset = frozenset({"Start"})) -> bool:
    """Does the clicked button run Ren'Py's Start(), whatever its label says?

    The label list below only knows the common English wordings; a game's
    "Start game" or "Begin" ran as navigation and handed back the opening's
    first line. The title-screen hint reads the same action name. *actions*
    names the actions asked about (_STORY_ENTRY_ACTIONS adds a load).
    """
    # A receipt still in flight carries neither resolution nor label yet; the
    # act's own button context and requested target stand in for them.
    resolved = result.get("resolved_as")
    if resolved != "button" and not (resolved is None and button_context):
        return False
    if any(str(a) in actions for a in (result.get("actions") or result.get("action_names") or ())):
        return True
    label = str(result.get("label") or result.get("matched")
                or (target if isinstance(target, str) else "") or "").strip()
    if not label or not isinstance(pre_rendered, dict):
        return False
    # The rendered buttons keep only labels; the interaction rows beside them
    # keep each control's action names.
    data = pre_rendered.get("_data") if isinstance(pre_rendered.get("_data"), dict) else {}
    rows = [row for key in ("buttons", "_interactions")
            for row in list(pre_rendered.get(key) or []) + list(data.get(key) or [])
            if isinstance(row, dict)]
    # Compared as act's target matching does ("start game" names "Start Game").
    wanted = _normalize_label(label)
    return any(_normalize_label(str(row.get("display_label") or row.get("label") or "")) == wanted
               and any(str(a) in actions for a in (row.get("action_names") or row.get("actions") or ()))
               for row in rows)


# Buttons whose click runs script into the story: Start(), and a load (the
# Yes of the game's own load prompt, a slot on its load page) whose reply
# reads the loaded story as Start's reads the opening.
_STORY_ENTRY_ACTIONS = frozenset({"Start", "FileLoad"})


def _button_action_is_story_entry(result: dict) -> bool:
    """True for Start-like buttons whose click runs script.

    ``wait_after_action`` is deliberately NOT read here.  That flag means "the
    UI rebuilds after this click, re-scrape the frame" (the Echoes mod sets it
    on the KIT/LOG/MAP panel toggles); reading it as "this is a Start-like
    story entry" is what made a panel toggle sit in the story-entry drain for
    the caller's whole budget -- in one test run, 130/854 acts at exactly 60.0 s.  It
    now feeds E2's expectation in the settle policy instead, and a mod that
    really means "this enters story flow" says so with ``_story_entry``.
    """
    if result.get("story_entry") or result.get("_story_entry"):
        return True
    label = str(result.get("label") or result.get("matched") or "").strip().lower()
    return label in _STORY_ENTRY_LABELS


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


def _numbered_choice_labels(choices: Any) -> list[str]:
    """Normalized labels of the numbered (non-caption/disabled) choices."""
    labels: list[str] = []
    for choice in choices or []:
        if isinstance(choice, dict):
            if (
                choice.get("is_caption")
                or choice.get("caption")
                or choice.get("is_disabled")
                or choice.get("disabled")
            ):
                continue
            label = choice.get("label") or choice.get("caption")
        else:
            label = choice
        label = str(label or "").strip()
        if label:
            labels.append(_normalize_label(label))
    return labels


def _numbered_choices_unchanged(
    read_choices: Any,
    pre_rendered: dict | None,
) -> bool:
    """True when the current numbered choices match what the caller last saw.

    Used only after explicit reissue provenance confirms that a resync rotated
    the request id. It then verifies the numbered options still match what the
    caller rendered (client.last_choices, captured before this act refreshed
    state).
    """
    prev = _numbered_choice_labels(read_choices)
    if not prev:
        # No record of what the caller saw (e.g. the CLI does not persist
        # last_choices across invocations) — fail closed, keep strict drift
        # refusal.
        return False
    curr = _rendered_choice_labels(pre_rendered)
    return bool(curr) and prev == curr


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


def _meaningful_rendered_output(rendered: dict) -> bool:
    if rendered.get("status"):
        return True
    if rendered.get("story"):
        return True
    text = str(rendered.get("text") or "").strip()
    if text and text != "(no new events)":
        return True
    if rendered.get("screen_text"):
        return True
    if _has_actionable_rendered_state(rendered):
        return True
    return False


def _rendered_has_story_text(rendered: dict) -> bool:
    text = str(rendered.get("text") or "").strip()
    if rendered.get("story"):
        return True
    return bool(text and text != "(no new events)") or bool(
        rendered.get("screen_text"))


# Private marker on an act result: its rendered text still carries the game's
# own say/narration lines even though a settle pass has already replaced
# result["_data"] with a bare state snapshot.  _adopt_render() only
# rewrites its fixed key list, so this survives the promotion chain and lets a
# LATER settle pass know the text it is about to discard is script output.
_SCRIPT_STORY_MARKER = "_carries_script_story"


def _result_carries_script_story(result: dict) -> bool:
    return bool(result.get(_SCRIPT_STORY_MARKER)) or _rendered_has_script_story(
        result)


def _is_co_terminal_older_story_snapshot(
    previous_text: str,
    previous_sections: list[dict],
    new_text: str,
    new_sections: list[dict],
) -> bool:
    """Recognize an older state-history snapshot converging on current story.

    Under a slow settle, reconstructed dialogue history can arrive after the
    transaction output and contain an older opening followed by the same
    current scene tail.  Some bridge paths stamp that snapshot with transport
    sequence metadata, so provenance cannot distinguish it reliably.  The
    chronology can: fresh story cannot precede a substantial tail that was
    already delivered.  Withhold the later story channel while still merging
    its pending and state fields.
    """
    if not previous_text or not new_text:
        return False
    # Identity evidence beats the text heuristic when the new story is made
    # of individual story events: a looping scene replaying its closing
    # lines arrives as new per-line occurrences, and withholding it lost the
    # lines for good (the cursor had already moved past them). A
    # reconstructed history snapshot arrives as one multi-line block, and
    # its transport stamp can be newer than the delivered story, so it is
    # still judged by the text heuristic below.
    new_ids = set()
    per_line_events = True
    for section in new_sections or []:
        if section.get("channel", "text") == "text":
            new_ids |= section_identities(section)
            if len([line for line in str(section.get("text") or "").splitlines() if line.strip()]) > 1:
                per_line_events = False
    if new_ids and per_line_events:
        previous_ids = set()
        for section in previous_sections or []:
            previous_ids |= section_identities(section)
        if not (new_ids & previous_ids):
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


def _rendered_has_script_story(rendered: dict | None) -> bool:
    """True when rendered output carries the game's own say/narration lines.

    ``_rendered_has_story_text`` also answers True for screen scrapes: modal
    and overlay text arrives as ``screen_text`` events that build_wait_data()
    folds into the story list, and that scrape CAN be a stale echo of the
    pre-action screen.  Dialogue/narration events come from the script itself
    (the same lines the transcript keeps), so they are always new output the
    action produced and must never be dropped by a settle/re-fetch pass.
    """
    story = ((rendered or {}).get("_data") or {}).get("story")
    if not isinstance(story, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("type") in ("dialogue", "narration")
        and item.get("source") != "screen_text"
        and str(item.get("text") or "").strip()
        for item in story
    )


def _visible_output_signature(rendered: dict | None) -> tuple:
    rendered = rendered or {}
    return (
        rendered.get("text") or "",
        tuple(repr(item) for item in (rendered.get("story") or [])),
        rendered.get("screen_text") or "",
        rendered.get("pending") or "",
        rendered.get("buttons") or "",
        rendered.get("brief") or "",
        rendered.get("status") or "",
        rendered.get("_footer") or "",
        bool(rendered.get("stream_closed")),
    )


def _action_surface_changed(
    rendered: dict | None,
    pre_surface_sig: tuple | None,
    *,
    game_menu: bool = False,
) -> bool:
    """The one rule for "the rendered state shows an action landed".

    Only the decision, the controls and the screen identity count
    (rendered_action_surface_signature).  Text, brief, status and footer do not: a
    ticking screen, or the same state re-published after a bridge respawn,
    changes those while nothing was clicked.  Inside the game menu
    (`game_menu`) its page controls are output too: the page a Confirm
    returns to brings no new text of its own.
    """
    if not isinstance(rendered, dict) or pre_surface_sig is None:
        return False
    if not (_meaningful_rendered_output(rendered)
            or (game_menu and _has_game_menu_controls(rendered))):
        return False
    return rendered_action_surface_signature(rendered) != pre_surface_sig


def _rendered_surface_left_pre_act_screen(
    rendered: dict | None,
    pre_surface_sig: tuple | None,
    *,
    game_menu: bool = False,
) -> bool:
    """True when *rendered* is a NEW actionable surface, not the pre-act one.

    Screen/overlay transitions (a panel toggle, a modal close, a map switch)
    produce no story text and no new choice request: their whole observable
    outcome is that a different set of controls is now on screen.  The
    story-entry drain below has no other stopping condition, so without this
    an overlay act waits out the caller's entire budget even though the
    successor surface arrived in the first hundred milliseconds (in one test
    run, 130/854 acts at exactly 60.0 s).

    The test is deliberately a DELTA against the pre-act rendered snapshot,
    never "something is on screen": returning the surface the act was aimed at
    would re-present a consumed menu as though it were the successor, which is
    the numeric-act staleness this drain exists to prevent.

    For an act taken inside the game menu (`game_menu`), the menu screen's
    own controls are an actionable surface too: a Confirm answered No goes
    back to the page it covered.
    """
    if not isinstance(rendered, dict):
        return False
    if not (_has_actionable_rendered_state(rendered)
            or (game_menu and _has_game_menu_controls(rendered))):
        return False
    return _action_surface_changed(rendered, pre_surface_sig, game_menu=game_menu)


def _has_game_menu_controls(rendered: dict | None) -> bool:
    """The game menu's own page controls (the `menu` screen) are rendered."""
    return any(isinstance(button, dict) and button.get("screen") == "menu" and not button.get("disabled")
               for button in (((rendered or {}).get("_data") or {}).get("buttons") or ()))


def _rendered_choice_labels(rendered: dict | None) -> list[str]:
    data = (rendered or {}).get("_data") or {}
    pending = data.get("pending") or {}
    labels: list[str] = []
    if isinstance(pending, dict):
        for choice in pending.get("choices") or []:
            if isinstance(choice, dict):
                label = choice.get("label")
            else:
                label = choice
            label = str(label or "").strip()
            if label:
                labels.append(_normalize_label(label))
    if labels:
        return labels
    raw = data.get("_pending_raw") or {}
    for choice in raw.get("choices") or []:
        if isinstance(choice, dict):
            label = choice.get("label") or choice.get("caption")
        else:
            label = choice
        label = str(label or "").strip()
        if label:
            labels.append(_normalize_label(label))
    return labels


def _rendered_button_labels(rendered: dict | None) -> list[str]:
    data = (rendered or {}).get("_data") or {}
    labels: list[str] = []
    for button in data.get("buttons") or []:
        if isinstance(button, dict):
            label = button.get("label")
        else:
            label = button
        label = str(label or "").strip()
        if label:
            labels.append(_normalize_label(label))
    return labels


def _hidden_behind_panel_refusal_text(target: str | None, panel: str, *, game_menu: bool = False) -> str:
    """Shared wording for both arms of the modal-panel refusal.

    The two arms used to disagree with each other AND with the
    ``overlay_note``/system-prompt phrase agents were told to expect
    ("Underlying menu hidden behind <panel>"): the known-choice arm said
    "belongs to the menu hidden behind X. Close the panel first, then act
    on the menu."; the unresolved-button arm said "is not a control on the
    open X panel, and the surface behind it is hidden..." — neither
    contained the literal substring the prompt promised. One vocabulary,
    one helper, used by both arms so they can never drift apart again.
    """
    recovery = ("Use Return or {} to close the panel, or act on another visible menu control.".format(
                    tool_ref("back"))
                if game_menu else "Close the panel (act on CLOSE) or use the panel's own buttons.")
    subject = repr(str(target)) if target is not None else "the underlying menu"
    return "Did not act — {} is hidden behind {}. {}".format(subject, panel, recovery)


def _modal_overlay_hidden_label_refusal(
    target: str,
    rendered: dict | None,
    *,
    unresolved: bool = False,
) -> dict | None:
    """Refuse a label act aimed at a surface an open modal panel is covering.

    A modal panel is presented as the whole surface: the covered choices were
    reported as hidden, not numbered, so acting on one by name would reach
    through a panel the player cannot see past. Fail closed and name the
    panel instead of silently clicking through it.

    Two shapes of covered target, and only the first can be recognised before
    the ordinary resolution runs:

    * a covered numbered CHOICE, which ``_hidden_menu`` names outright;
    * a covered BUTTON on the underlying surface — KIT, LOG, a location — of
      which the panel frame keeps no record at all, because the shim reports
      only the panel's own controls while it is up.  Nothing here can prove
      such a target exists, so this arm runs under ``unresolved=True`` ONLY,
      at the point where the act is already being refused; it renames that
      refusal, it never creates one.  A test run saw two of these: an agent
      firing ``act('KIT')`` and ``act('LOG')`` in one batch was told LOG "is
      not in the rendered choices or controls" when LOG was one CLOSE away.

    Only a proven covered choice is described as hidden. An unresolved
    target may instead be a panel control that changed after a selection,
    so that refusal names the current panel without inventing visibility.

    Absent a declared modal overlay — every game that never registers one —
    this is inert.
    """
    data = (rendered or {}).get("_data")
    if not isinstance(data, dict):
        return None
    normalized = _normalize_label(str(target or ""))
    if not normalized:
        return None
    # A panel control that happens to share the covered choice's name is
    # still visible and still actionable; the panel wins.
    if normalized in _rendered_button_labels(rendered):
        return None
    hidden = data.get("_hidden_menu")
    if isinstance(hidden, dict):
        covered = {
            _normalize_label(str(label))
            for label in (hidden.get("labels") or [])
            if str(label).strip()
        }
        from .target_matching import match_control_label
        covered_match, covered_ties, _ = match_control_label(
            target, [dict(display_label=label) for label in hidden.get("labels") or []])
        if normalized in covered or (unresolved and (covered_match or covered_ties)):
            panel = str(hidden.get("panel") or "the panel")
            if (data.get("_lifecycle") or {}).get("suspended_game_menu_pending"):
                return refusal("target_hidden_by_panel",
                               _hidden_behind_panel_refusal_text(target, panel, game_menu=True),
                               _modal_overlay_hides_target=True)
            return refusal("target_hidden_by_panel",
                           _hidden_behind_panel_refusal_text(target, panel),
                           _modal_overlay_hides_target=True)
    if not unresolved or not data.get("_modal_overlay_screens"):
        return None
    panel = str(
        data.get("_modal_overlay_panel")
        or modal_overlay_panel_name(
            list(data.get("_modal_overlay_screens") or []), None)
        or "the panel"
    )
    return refusal("target_not_visible",
                   (
                       "Did not act - {!r} is not among the visible controls in {}. "
                       "Use a currently shown panel control; close the panel only if "
                       "you intended to act on the underlying scene."
                   ).format(target, panel),
                   _target_not_visible_at_act=True)


def _hidden_choice_labels(rendered: dict | None) -> set:
    """Normalized labels of story choices a modal panel currently covers.

    They remain in the shim's raw interaction list — mods keep choices
    "always visible" there for the panel's own hidden-menu bookkeeping —
    even though the player cannot see or act on them while the panel owns
    the surface.  Excluding them from ``_resolve_label_interaction``'s
    candidate pool lets a real, visible panel control win instead of a
    spurious cross-category tie; a target that reaches ONLY one of them
    still resolves to nothing, and ``_modal_overlay_hidden_label_refusal``
    names the panel instead of this function inventing a second refusal.
    """
    data = (rendered or {}).get("_data")
    if not isinstance(data, dict):
        return set()
    hidden = data.get("_hidden_menu")
    if not isinstance(hidden, dict):
        return set()
    return {
        _normalize_label(str(label))
        for label in (hidden.get("labels") or [])
        if str(label).strip()
    }


def _ambiguous_act_candidate_desc(itr: dict, controls: list | None = None) -> str:
    """One candidate for an ambiguous-match refusal, as the agent can send it.

    A numbered candidate shows its displayed number; an unnumbered one
    (compact category, promoted row) its interaction id, which act accepts
    as a target. Only a candidate with neither shows its label alone.
    """
    label = render_game_label(itr.get("display_label") or "")
    if len(label) > 60:
        label = label[:57].rstrip() + "..."
    is_choice = itr.get("source") == "choice" or (not itr.get("source") and itr.get("type") == "choice")
    # Quoted: a label's own punctuation ("later.") must not run into the
    # list's separators ("later.. Send ...").
    label = '"{}"'.format(label)
    for row in controls or ():
        if (not isinstance(row, dict) or type(row.get("number")) is not int
                or (row.get("source") == "choice") != is_choice):
            continue
        if (row.get("id") == itr["id"] if itr.get("id") else
                is_choice and row.get("label") == choice_label_for_display(itr.get("display_label"))):
            return "{}: {}".format(row["number"], label)
    if itr.get("id"):
        return "{} (id {})".format(label, render_game_label(str(itr["id"])))
    return label


def _ambiguous_act_target_refusal(target: object, candidates: list, controls: list | None = None) -> dict:
    """Refuse a label act that reached more than one interaction.

    Fired when an exact normalized match ties across categories (a story
    choice AND a button/control share the same rendered text) or a fuzzy
    match lands on more than one candidate at all.  Fail closed: this
    never clicks anything, and names every candidate by the number or id
    the caller can send instead (``controls``: the rows it was shown).
    """
    described = "; ".join(
        _ambiguous_act_candidate_desc(itr, controls)
        for itr in candidates
        if isinstance(itr, dict)
    )
    return refusal("ambiguous_target",
                   "Did not act — {!r} matches more than one thing: {}. "
                   "Send its number or id instead.".format(str(target), described),
                   _ambiguous_act_target=True)


def _nothing_actionable_before_act(pre_rendered: dict | None) -> bool:
    """True when the pre-act state showed no pending request and no buttons.

    An act that fails in this situation is not a race with a scene advance
    (there was nothing to act on in the first place), so the transient-error
    rescue paths must not rewrite it into a quiet success — that is the
    silent-act-failure family: the CLI printed the just-arrived prompt with
    exit 0 and runner retry logic never re-submitted the action.

    ``None``/malformed pre-state means "unknown"; callers keep the existing
    rescue behavior then rather than failing acts on missing telemetry.
    """
    if not isinstance(pre_rendered, dict):
        return False
    data = pre_rendered.get("_data")
    if not isinstance(data, dict):
        return False
    if data.get("pending"):
        return False
    if _rendered_button_labels(pre_rendered):
        return False
    return True


def _target_looks_like_auto_continue(target: object) -> bool:
    """Return True for bracketed single-continue labels auto-skip can resolve."""
    label = str(target or "").strip()
    return len(label) >= 3 and label.startswith("[") and label.endswith("]")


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


def _target_was_visible_before_act(target: object, rendered: dict | None) -> bool:
    """Return whether a string target matched pre-action visible options."""
    target_str = str(target or "").strip()
    if not target_str:
        return False
    if target_str.isdigit():
        return True  # Numbered resolution independently checks the stored table.
    labels = _rendered_choice_labels(rendered) + _rendered_button_labels(rendered)
    # One label shown twice (two "close shop" rows) was visible: the act's
    # resolver refuses the tie itself. Without this the act re-read state
    # for 1.5 s waiting for a label already there.
    match = _resolve_label_interaction(target_str, [
        {"display_label": label} for label in dict.fromkeys(labels)])
    return match.matched is not None


def _target_was_visible_in_snapshot(
    target: object,
    snapshot: dict | None,
) -> bool:
    """Return whether the caller-bound actionable snapshot exposed a target."""
    target_str = str(target or "").strip()
    if not target_str or target_str.isdigit() or not isinstance(snapshot, dict):
        return False
    labels: list[str] = []
    for surface in (snapshot.get("request"), snapshot.get("screen")):
        if not isinstance(surface, dict):
            continue
        for items in surface.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                label = (
                    item.get("display_label")
                    or item.get("label")
                    or item.get("text")
                )
                label = str(label or "").strip()
                if label:
                    labels.append(label)
    # The act matcher itself, as _target_was_visible_before_act uses it. One
    # control is listed under several surfaces; the live read settles ties.
    match = _resolve_label_interaction(target_str, [
        {"display_label": label} for label in dict.fromkeys(labels)])
    return match.matched is not None


def _rendered_has_map_buttons(rendered: dict | None) -> bool:
    data = (rendered or {}).get("_data") or {}
    for button in data.get("buttons") or []:
        if not isinstance(button, dict):
            continue
        marker = " ".join(
            str(button.get(key) or "")
            for key in ("screen", "label", "_category")
        ).lower()
        if "map" in marker:
            return True
    return False


def _rendered_buttons_repeat_pre_choices(
    rendered: dict | None,
    pre_rendered: dict | None,
) -> bool:
    pre_labels = set(_rendered_choice_labels(pre_rendered))
    button_labels = set(_rendered_button_labels(rendered))
    return bool(pre_labels and button_labels and pre_labels <= button_labels)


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


def _build_decision_state_data(raw: dict) -> dict:
    """Build rendered decision data with its exact actionable fingerprint."""
    restoration = raw.get("restoration") or {}
    if restoration.get("restore_id") and not restoration.get("ready"):
        raw = dict(raw, pending_request=None, game_state={}, screen={})
    data = build_state_data(raw)
    if restoration:
        data["_restoration"] = restoration
    return data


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
        # A mismatch: the visible response and the live decision cannot
        # safely be joined, so the binding stays on what the reply showed.
        # (The read itself never moves it.)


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


def _wait_ref(nonce=None) -> str:
    """The wait that continues ``nonce``'s transaction, or a plain wait."""
    return tool_ref("wait", action_nonce=nonce) if nonce else tool_ref("wait")


def _unconfirmed_submission_warning(nonce) -> str:
    return ("The action was submitted, but execution is not confirmed. "
            "Call {} before acting again.".format(_wait_ref(nonce)))


def _settling_warning(nonce) -> str:
    return "The transaction is still settling. Call {} again to continue it.".format(_wait_ref(nonce))


def _applied_settling_warning(nonce, shown: bool) -> str:
    """An action that ran but has not settled: say what more to expect (F-3).

    "applied" beside "still settling, call again" left agents unsure whether
    more output was coming before they could act.
    """
    if shown:
        return ("The action ran and the next choices are shown, but the game has not finished "
                "the action yet; call {} before acting on them.".format(_wait_ref(nonce)))
    return ("The action ran; more story may still follow. Call {} to read it.".format(_wait_ref(nonce)))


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


_TIMEOUT_WARNINGS = (
    "Available output is shown", "The action settled, but observation reached",
    "The action was accepted, but its result is still settling.",
)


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
                                 if _successor_shown(result)
                                 else act_story_handback_hint()), replace=True)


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


def _all_options_disabled_hint(state: str = "other") -> str:
    """One wording for act, wait and advance on a menu shown entirely disabled.

    *state* is _disabled_options_state's: "other" when another usable
    control is shown, "none" when nothing on screen can be used.
    """
    if state == "none":
        return "Every listed option is disabled and no other control on screen is usable."
    return "Every listed option is disabled; use {} on one of the other controls shown.".format(
        tool_ref("act"))


def _disabled_options_state(rendered: dict) -> str | None:
    """"other"/"none" when the game waits on a menu whose every option is disabled.

    "other" needs a usable control on screen: one the response itself lists,
    numbered or by label (PresentedSurface, the formatter's own projection:
    pending actions and the button rows of the sections it rendered).
    Default-focus chrome (quick save/load, skip) and information rows (a
    "+1" notice whose only action hides it) do not count. None when an
    option is enabled or no menu waits.
    """
    from .format import PresentedSurface, _button_category_value, _categorize_button
    from .lifecycle import item_is_default_focus_chrome, item_is_disabled
    data = rendered.get("_data") or {}
    pending = data.get("pending") or {}
    if pending.get("type") != "choice":
        return None
    options = [
        c for c in pending.get("choices") or []
        if isinstance(c, dict) and not _is_suppressed_pending_choice(c)
        and not c.get("caption") and not c.get("is_caption")
    ]
    if not options or not all(item_is_disabled(c) for c in options):
        return None
    # The sections controls_for reads: what this response listed. Projected
    # rows drop screen/actions; judge chrome and category on the source row.
    surface = PresentedSurface(data)
    sources = {row.get("id"): row for row in list(data.get("buttons") or []) + list(pending.get("actions") or [])
               if isinstance(row, dict) and row.get("id")}
    shown = []
    if rendered.get("pending"):
        for row in (surface.pending or {}).get("actions") or []:
            source = sources.get(row.get("id"), row)
            shown.append((_button_category_value(source) or _categorize_button(source), row))
    if rendered.get("buttons"):
        cats = rendered.get("_buttons_categorized")
        shown += [(category, row) for category, rows in surface.buttons.items()
                  if cats is None or category in cats for row in rows]
    usable = any(
        str(b.get("label") or "").strip()
        and not item_is_disabled(b)
        and not item_is_default_focus_chrome(sources.get(b.get("id"), b))
        and category not in (None, "info")
        for category, b in shown
    )
    return "other" if usable else "none"


def _has_actionable_rendered_state(rendered: dict) -> bool:
    """True when rendered state has a real decision, not just quick nav."""
    data = rendered.get("_data") or {}
    pending = data.get("pending")
    if pending:
        if pending.get("type") != "choice":
            return True
        return any(
            not _is_suppressed_pending_choice(c)
            and selectable_row(c)
            for c in pending.get("choices", []))
    for button in data.get("buttons") or []:
        if not selectable_row(button):
            continue
        screen = button.get("screen", "")
        if screen not in ("quick_menu", "menu"):
            return True
    return False


def _rendered_successor_controls(rendered: dict) -> bool:
    """Does this reply hold a selectable control the reader can act on?

    One rule, the formatter's numbering: a numbered control in the reply,
    or a decision row it would number (an unchanged panel, same labels as
    the answered one, is not drawn again, but its rows are returned). A
    hidden, caption, info, disabled or compact (HUD counter, navigation,
    map link) row is not one. A pending input or other non-menu request is.
    """
    from .format import PresentedSurface, _button_display_label, interaction_is_numbered_control
    if _rendered_numbered_controls(rendered):
        return True
    data = rendered.get("_data") or {}
    # A row of the reply's own buttons is numbered as the renderer numbers
    # that button (its category: a HUD counter is info, a map link
    # navigation), whether or not this reply drew it again. The row is
    # paired with its button as the renderer pairs them (by id, else by
    # screen and label), and the button with the surface rows by same_row.
    buttons = [b for b in data.get("buttons") or () if isinstance(b, dict)]
    numbered = [row for section, _cat, row in PresentedSurface(data).rows
                if section == "buttons"] if buttons else []

    def paired_button(row):
        if not isinstance(row, dict) or row.get("source") != "button":
            return None
        if row.get("id") is not None:
            matches = [b for b in buttons if b.get("id") == row.get("id")]
        else:
            key = (row.get("screen", ""), _button_display_label(row))
            matches = [b for b in buttons if b.get("id") is None
                       and (b.get("screen", ""), _button_display_label(b)) == key]
        return matches[0] if len(matches) == 1 else None

    def numbered_control(row):
        button = paired_button(row)
        if button is not None:
            return any(same_row(button, shown) for shown in numbered)
        return interaction_is_numbered_control(row, data.get("_button_categories"))
    return any(numbered_control(row) for row in data.get("_decision_interactions") or ())


def _rendered_numbered_controls(rendered: dict) -> bool:
    """Does the reply number a control (or hold a non-menu request)?

    The formatter's numbering: a HUD counter (info) or a compact category
    (navigation, map links) is shown without a number and decides nothing.
    """
    from .format import presented_controls
    data = rendered.get("_data") or {}
    pending = data.get("pending")
    if pending and pending.get("type") != "choice":
        return True
    try:
        return any(row.get("number") is not None for row in presented_controls(data, rendered))
    except ValueError:
        return False  # An ambiguous projection proves nothing; read on.


def _button_label_for_rendered_index(rendered: dict | None, idx: int | None) -> str | None:
    """Map an agent-visible button index back to its current label.

    Rendered modal/shop/item screens often sit on top of a stale pending
    choice request.  In that state, numeric act(N) must follow the visible
    rendered button list, not pending.full_items from the story behind it.
    """
    if idx is None:
        return None
    data = (rendered or {}).get("_data") or {}
    buttons = data.get("buttons") or []
    label = button_label_for_display_index(
        buttons,
        idx,
        data.get("_button_categories"),
        display_index_offset=(
            pending_numbered_choice_count(data.get("pending"))
            if not data.get("_overlay_active") else 0
        ),
    )
    return label


def _choice_label_for_rendered_index(rendered: dict | None, idx: int | None) -> str | None:
    """Map an agent-visible choice index back to its current label."""
    if idx is None:
        return None
    data = (rendered or {}).get("_data") or {}
    pending = data.get("pending") or {}
    if pending.get("type") != "choice":
        return None
    choices = pending.get("choices") or []
    # Match by the agent-visible number (entry.index), not list position:
    # captions/disabled rows sit in this list with index=None and would
    # otherwise shift positional lookups off by one.
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        if _is_suppressed_pending_choice(choice):
            continue
        if choice.get("disabled") or choice.get("caption"):
            continue
        if choice.get("index") == idx:
            label = str(choice.get("label", "")).strip()
            return label or None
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






def _click_render_receipt_completed(transaction: Any) -> bool:
    return bool(isinstance(transaction, dict)
        and transaction.get("transaction_state") == "settled"
        and transaction.get("settled_by") == "click_render_completed"
        and transaction.get("resolved_as") == "button"
        and transaction.get("click_executed") is True)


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
    # The observation window is no longer a timer.  "The post-action scrape has
    # landed" is E2 in the settle policy below -- a game_state sample provably
    # stamped after this act -- so the old 3/5/8-second min_waits are gone and
    # only a one-second floor remains, as insurance against mistaking a single
    # mid-transition frame for the outcome.
    min_wait = _ACT_POST_ACTION_MIN_WAIT_FLOOR
    issued_at = params.get("_act_issued_at")
    if not isinstance(issued_at, (int, float)):
        issued_at = time.monotonic()
    issued_at = float(issued_at)
    remaining = _remaining_act_result_timeout(params)
    act_deadline = params.get("_result_deadline")
    if not isinstance(act_deadline, (int, float)):
        act_deadline = time.monotonic() + remaining
    handback_seconds = story_handback_seconds(act_deadline - issued_at, _story_window(ctx))
    wait_params = {
        "timeout": remaining,
        "_min_wait": min_wait,
        "_handback_seconds": handback_seconds,
        # This drain owns the act's whole observation budget whenever the
        # receipt cannot settle (a choice into an unbroken burst), so the
        # story hand-back has to live HERE as well as in the settle loop
        # below -- otherwise it can only fire on acts whose receipt settled
        # early, which is exactly the button-only population a test run saw
        # hand back while every numeric story choice ran to 60 s.
        "_act_story_handback": True,
        "_answered_requests": (acted_request_id, pre_pending_id),
        "_handback_since": issued_at,
    }
    if isinstance(params.get("_result_deadline"), (int, float)):
        wait_params["_result_deadline"] = params["_result_deadline"]
    if "format" in params:
        wait_params["format"] = params["format"]
    if params.get("action_nonce"):
        wait_params["action_nonce"] = params["action_nonce"]
        # This wait feeds the stuck-choice recovery below, which needs to know
        # whether a retry is allowed.  An open admission gate is that answer,
        # so return on it rather than burning the whole result timeout on a
        # transaction the bridge is already willing to step over.
        wait_params["_return_on_admission"] = True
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
        # Later story-entry waits are ordinary and intentionally omit settled
        # transaction context. Preserve the scoped receipt now so a later
        # presentation-only result cannot downgrade the act to "settling".
        _merge_probed_transaction(result, scoped_transaction)
        if scoped_transaction.get("transaction_state") in {"accepted", "acceptance_unknown"}:
            # Scheduling is not native execution proof. Recovery advances
            # must not run while the original choice may still be queued.
            return
        completed_button = (_click_render_receipt_completed(scoped_transaction)
                            and not _button_action_is_story_entry(result))
        # A map can disappear before the first say. Give a navigation-only
        # redraw one ordinary read, however this image click settled.
        if (_completed_image_click(scoped_transaction, result)
                and _before_first_line(wait_result)
                and not _rendered_text_follows(ctx.client, wait_result)):
            if _act_interrupt_requested(ctx):
                result["_interrupted"] = True
                return
            grace = _remaining_story_pause(params)
            if grace > 0.1:
                probe = handle_wait(ctx, {
                    "timeout": grace, "_result_deadline": act_deadline,
                    "_ordinary_only": True, "_ordinary_action_id": scoped_transaction.get("action_id"),
                    "format": params.get("format", ctx.output_format),
                })
                _merge_newer_render(result, probe, keep_story=True, adopt_state=not probe.get("error"))
                if probe.get("_interrupted") or probe.get("error"):
                    if probe.get("_interrupted"):
                        result["_interrupted"] = True
                    return
                wait_result = probe
            if _before_first_line(wait_result):
                note_wait_again(result, act_story_handback_hint())
                return
        if (completed_button
                # The click's frame can already contain the first script
                # line. Let the ordinary story drain own the rest, just
                # as it does after selecting a menu row.
                and not (_automatic_passage_frame(wait_result)
                         and _rendered_has_script_story(wait_result)
                         and not _story_tail_has_boundary(wait_result))
                # A declared surface's text follows its frame: the settle
                # below reads on for it, within the hold.
                and not _rendered_text_follows(ctx.client, wait_result)):
            # The owned post-click frame already passed bridge quiet
            # settlement and this scoped drain's observation floor. Its labels
            # need not differ; do not spend another budget waiting for that.
            # A story entry (Start, a load) owns what its click starts: the
            # click's own frame settles before that story arrives.
            return
    if (acted_request_id and (wait_result.get("_data") or {}).get("_ended_choice_request_id") == acted_request_id
            and scoped_transaction and scoped_transaction.get("transaction_state") in ("applied", "settled")
            and not _rendered_has_story_text(wait_result)):
        # Our native menu ended, but the game still publishes the pre-click
        # frame. Further idle reads cannot show a successor until it redraws.
        note_wait_again(result, "The choice was taken. Call {} for the game's next screen.".format(tool_ref("wait")))
        return
    if wait_result.get("story_continues"):
        # The scoped drain hit the hand-back bound with the story still
        # arriving.  Everything below this point exists to FIND a successor
        # surface, which is precisely what is being deferred to the caller's
        # next wait(); running it would spend the rest of the act budget
        # undoing the hand-back.
        #
        # Safe under the numeric-act contract: handle_wait marks
        # story_continues only when the composed output carries NO pending
        # and no ending, so nothing numbered is returned here -- the pre-act
        # menu is provably consumed (the receipt applied) and no successor is
        # claimed.  The following wait() binds the next numeric act against a
        # fresh render.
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
    drain_params = params
    if (
        scoped_transaction
        and scoped_transaction.get("transaction_state") == "settled"
    ):
        # Once the scoped receipt settles, presentation may continue on the
        # ordinary lane. Keep that tail bound to this action and stop at any
        # newer action's ownership boundary rather than auto-selecting it.
        drain_params = dict(params)
        drain_params["_ordinary_only"] = True
        drain_params["_ordinary_action_id"] = scoped_transaction.get(
            "action_id")
        drain_params["_allow_empty_story_tail"] = True
        drain_params["_allow_derived_terminal_tail"] = True
    # One settle policy, one observer.  The two story drains below keep their
    # own entry conditions and caps, but they are now SUBORDINATE: they run
    # only while the verdict is CONTINUE and stop as soon as it is not.
    settle = _ActSettleObserver(
        ctx,
        pre_surface_sig=(
            rendered_action_surface_signature(pre_rendered)
            if pre_rendered is not None else None),
        story_entry=_button_action_is_story_entry(result),
        rescrape_expected=bool(result.get("wait_after_action")),
        acted_request_id=acted_request_id,
        pre_pending_id=pre_pending_id,
        pre_act_seq=pre_act_seq,
        allow_empty_probe=bool(drain_params.get("_allow_empty_story_tail")),
        allow_derived_terminal=bool(
            drain_params.get("_allow_derived_terminal_tail")),
        # Anchored to the ACT, not to the moment this observer was built: the
        # scoped receipt drain above has already spent part of the bound.
        issued_at=issued_at,
        handback_seconds=handback_seconds,
        pre_rendered=pre_rendered,
    )
    settle.note_transaction(scoped_transaction)
    settle.judge(wait_result)
    if not settle.preempts:
        wait_result = _drain_story_entry_wait_after_action(
            ctx,
            result,
            drain_params,
            wait_result,
            settle,
        )
        settle.judge(wait_result)
    if not settle.preempts:
        wait_result = _drain_story_gap_after_choice_action(
            ctx,
            result,
            drain_params,
            wait_result,
            settle,
        )
    wait_result = _settle_act_until_verdict(
        ctx, result, drain_params, wait_result, settle)
    if result.get("transaction_state") in {"failed", "rejected"} or result.get("_bridge_unreachable"):
        _merge_newer_render(result, wait_result, keep_story=True)
        return
    if wait_result.get("_interrupted") or _act_interrupt_requested(ctx):
        _merge_newer_render(result, wait_result, keep_story=True)
        result["_interrupted"] = True
        return
    if settle.story_handback:
        if _rendered_game_controls(result):
            # A shortcut beside advancing dialogue is neither a successor
            # menu nor grounds for "No choice yet". The same clock expired.
            result["_ended_by"] = "story_window"
        else:
            _mark_act_story_continues(result)
    wait_repeats_pre_action_screen = (
        not button_context
        and pre_visible_sig is not None
        and bool(wait_result.get("buttons"))
        and not wait_result.get("pending")
        and not _rendered_has_story_text(wait_result)
        and (
            _visible_output_signature(wait_result) == pre_visible_sig
            or _rendered_buttons_repeat_pre_choices(wait_result, pre_rendered)
        )
    )
    if wait_repeats_pre_action_screen:
        followup_timeout = params.get("timeout", 8)
        try:
            followup_timeout = min(float(followup_timeout), 8.0)
        except (TypeError, ValueError):
            followup_timeout = 8
        followup_timeout = _remaining_act_result_timeout(
            params, followup_timeout)
        followup_params = {
            "timeout": followup_timeout,
            "_min_wait": 1,
        }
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

    # (The story-entry drain that used to live here -- a second, independent
    # "is it done yet" loop whose only exits were story or a new choice
    # request -- is now _settle_act_until_verdict above, run for every act
    # against the one settle policy.)

    wait_pending_id = _pending_request_id(wait_result)
    wait_has_same_empty_pending = (
        wait_pending_id
        and wait_pending_id == pre_pending_id
        and not (wait_result.get("text") or wait_result.get("screen_text"))
    )
    wait_has_empty_pending_after_choice = (
        not button_context
        and bool(wait_result.get("pending"))
        and not _rendered_has_story_text(wait_result)
        # An input prompt already asks for an answer. Probing for more
        # story here costs another idle poll on every menu-to-input act.
        and ((wait_result.get("_data") or {}).get("_pending_raw") or {}).get("type") != "input_request"
        # The bridge already proved this no-request-id map is a new ordered
        # choice surface. No narration is required before presenting it.
        # Keep the legacy probe for unresolved/reissued native menus.
        and not (
            scoped_transaction
            and scoped_transaction.get("transaction_state") == "settled"
            and scoped_transaction.get("settled_by") in {
                "native_choice_screen_successor", "choice_request_successor"}
            and scoped_transaction.get("action_nonce") == result.get("action_nonce")
            and (not wait_pending_id or wait_pending_id != pre_pending_id)
            and settle.positive
        )
    )
    # A map without a request ID still needs the final unread-prefix
    # check. Spending the entire act budget probing for more story
    # leaves no way to confirm that its controls can be shown.
    reserve = STORY_COMPOSITION_SECONDS if not wait_pending_id and isinstance(act_deadline, (int, float)) else 0.0
    if wait_has_empty_pending_after_choice and (not reserve or act_deadline - time.monotonic() > reserve):
        followup_timeout = params.get("timeout", 8)
        try:
            followup_timeout = min(float(followup_timeout), 30.0)
        except (TypeError, ValueError):
            followup_timeout = 8
        followup_timeout = _remaining_act_result_timeout(
            params, followup_timeout)
        followup_params = {
            "timeout": followup_timeout,
            "_min_wait": 1,
        }
        if isinstance(params.get("_result_deadline"), (int, float)):
            followup_params["_result_deadline"] = params["_result_deadline"] - reserve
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
                or followup_pending_id != wait_pending_id
                or _visible_output_signature(followup_result)
                != _visible_output_signature(wait_result)
            )
        )
        _merge_newer_render(result, followup_result, keep_story=True, adopt_state=adopted)
        if adopted:
            wait_result = followup_result
            wait_pending_id = followup_pending_id
    if (
        not button_context
        and pre_pending_id
        and wait_pending_id == pre_pending_id
        and not _rendered_has_story_text(wait_result)
    ):
        drain_timeout = params.get("timeout", 8)
        try:
            drain_timeout = min(float(drain_timeout), 12.0)
        except (TypeError, ValueError):
            drain_timeout = 8.0
        drain_timeout = _remaining_act_result_timeout(params, drain_timeout)
        drained_result = _drain_same_pending_after_choice(
            ctx,
            wait_result,
            params,
            timeout=drain_timeout,
        )
        drained_pending_id = _pending_request_id(drained_result)
        adopted = bool(
            drained_result is not None
            and _meaningful_rendered_output(drained_result)
            and (
                _rendered_has_story_text(drained_result)
                or (
                    drained_pending_id
                    and drained_pending_id != wait_pending_id
                )
                or _visible_output_signature(drained_result)
                != _visible_output_signature(wait_result)
            )
        )
        _merge_newer_render(result, drained_result, keep_story=True, adopt_state=adopted)
        if adopted:
            wait_result = drained_result
            wait_pending_id = drained_pending_id
    wait_has_same_pending_after_button = (
        button_context
        and wait_pending_id
        and wait_pending_id == pre_pending_id
    )
    button_map_transition = (
        "map" in str(result.get("screen") or "").lower()
        or "[map:" in str(result.get("label") or "").lower()
    )
    wait_has_changed_buttons_after_button = (
        button_context
        and bool(wait_result.get("buttons"))
        and _visible_output_signature(wait_result) != pre_visible_sig
    )
    wait_has_story_output = (
        # Story rows count in every format (a JSON render has no text).
        _rendered_has_story_text(wait_result)
        or bool(wait_result.get("pending"))
        or wait_has_changed_buttons_after_button
    )
    # A declared modal panel IS the settled surface: its rows are the panel's
    # body and its buttons are the panel's own controls, both read from the
    # same post-act frame.  "Story text beside buttons and no pending" is the
    # stale-shell signature everywhere else, but here it is simply what an
    # open panel looks like, and re-polling for a successor spends up to six
    # seconds of the act's budget confirming a surface already proven.
    # So is a game-menu page an act inside the game menu returns to (a
    # Confirm answered No): its text and controls are the page.
    wait_shows_modal_panel = bool(
        (wait_result.get("_data") or {}).get("_modal_overlay_screens")
        or (settle.pre_game_menu and _has_game_menu_controls(wait_result)))
    wait_has_stale_button_shell = (
        button_context
        and pre_state_sig is not None
        and bool(wait_result.get("buttons"))
        and not wait_result.get("pending")
        and _rendered_has_story_text(wait_result)
        and not wait_shows_modal_panel
    )
    wait_has_unverified_story_pending = (
        button_context
        and pre_state_sig is not None
        and bool(wait_result.get("pending"))
        and _rendered_has_story_text(wait_result)
        and (not pre_pending_id or wait_pending_id != pre_pending_id)
    )
    wait_has_pending_after_button_overlay = (
        button_context
        and pre_state_sig is not None
        and bool(wait_result.get("pending"))
        and not pre_pending_id
    )
    wait_has_same_pending_after_choice_story = (
        not button_context
        and wait_pending_id
        and wait_pending_id == pre_pending_id
        and _rendered_has_story_text(wait_result)
    )
    # The probes below look for a successor the settle policy could not
    # prove. A positive verdict already proved it: the bridge settled and a
    # fresh decision, an ending or a changed surface is on screen. Probing
    # again only waited out their own timers (6-15 s per act).
    # A rendered pending the act answered, or a sole option the game takes
    # by itself, is not proof, whatever else moved.
    raw_pending = (wait_result.get("_pending_raw")
                   or (wait_result.get("_data") or {}).get("_pending_raw") or {})
    settle_proven = settle.positive and not (
        (wait_pending_id and wait_pending_id in {pre_pending_id, acted_request_id})
        or (isinstance(raw_pending, dict) and raw_pending.get("_auto_advancing") is True)
        or _pending_auto_advancing(wait_result))
    if not settle_proven and (
        wait_has_stale_button_shell
        or wait_has_unverified_story_pending
        or wait_has_pending_after_button_overlay
        or (
            button_map_transition
            and wait_has_same_pending_after_button
        )
    ):
        state_result = _wait_for_rendered_state_change(
            ctx, pre_state_sig, params,
            timeout=_remaining_act_result_timeout(params, 6.0),
            prefer_actionable=True)
        state_data = state_result.get("_data") or {}
        if (
            (state_data.get("pending")
             or _button_decision_successor(state_result, pre_rendered, settle.pre_surface_left))
            and _visible_output_signature(state_result)
            != _visible_output_signature(wait_result)
        ):
            # The map guard stops a STALE SCREEN SCRAPE of the old location
            # being glued onto the destination; script lines bypass it.
            _adopt_settle_render(
                result, state_result,
                stale_scrape_risk=bool(
                    button_map_transition or _rendered_has_map_buttons(pre_rendered)))
        followup_candidate = result.get("wait") or wait_result
        followup_pending_id = _pending_request_id(followup_candidate)
        stale_shell_resolved_by_wait = (
            wait_has_stale_button_shell
            and wait_has_changed_buttons_after_button
            and not wait_pending_id
            and not button_map_transition
        )
        stale_pending_ids = {
            pending_id for pending_id in (
                pre_pending_id,
                wait_pending_id,
            ) if pending_id
        }
        if (
            (pre_was_button_only or button_map_transition)
            and (
                wait_has_stale_button_shell
                or wait_has_pending_after_button_overlay
                or wait_has_same_pending_after_button
            )
            and not stale_shell_resolved_by_wait
            and (
                not stale_pending_ids
                or followup_pending_id in stale_pending_ids
            )
        ):
            followup_timeout = params.get("timeout", 8)
            try:
                followup_timeout = min(float(followup_timeout), 8.0)
            except (TypeError, ValueError):
                followup_timeout = 8
            followup_timeout = _remaining_act_result_timeout(
                params, followup_timeout)
            followup_result = None
            if button_map_transition and wait_has_same_pending_after_button:
                followup_result = _drain_stale_pending_followup(
                    ctx,
                    followup_candidate,
                    params,
                    timeout=followup_timeout,
                )
            if followup_result is None:
                followup_params = {
                    "timeout": followup_timeout,
                    "_min_wait": 1,
                }
                if isinstance(params.get("_result_deadline"), (int, float)):
                    followup_params["_result_deadline"] = params[
                        "_result_deadline"]
                if "format" in params:
                    followup_params["format"] = params["format"]
                followup_result = handle_wait(ctx, followup_params)
                if followup_result.get("_interrupted") or _stop_failed_or_preempted_act(ctx, result):
                    _merge_newer_render(result, followup_result, keep_story=True)
                    return
            followup_data = followup_result.get("_data") or {}
            if (
                (followup_data.get("pending")
                 or _button_decision_successor(followup_result, pre_rendered, settle.pre_surface_left))
                and _visible_output_signature(followup_result)
                != _visible_output_signature(wait_result)
            ):
                _adopt_settle_render(
                    result, followup_result,
                    stale_scrape_risk=bool(
                        button_map_transition or _rendered_has_map_buttons(pre_rendered)))
            else:
                # This follow-up wait already CONSUMED the bridge's event
                # stream.  Rejecting its render because no successor menu has
                # appeared yet must not take the script lines it drained with
                # it: an NVL interlude between a console screen and its next
                # menu is exactly that shape, and it is where a test run lost
                # the Echoes antenna storm-damage beat.
                _merge_newer_render(result, followup_result, keep_story=True, adopt_state=False)
    if wait_has_same_pending_after_choice_story:
        followup_timeout = params.get("timeout", 8)
        try:
            followup_timeout = min(float(followup_timeout), 8.0)
        except (TypeError, ValueError):
            followup_timeout = 8
        followup_timeout = _remaining_act_result_timeout(
            params, followup_timeout)
        followup_params = {
            "timeout": followup_timeout,
            "_min_wait": 0,
        }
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
            followup_pending_id
            and wait_pending_id
            and followup_pending_id != wait_pending_id
        )
        followup_promoted = bool(
            _meaningful_rendered_output(followup_result)
            and _visible_output_signature(followup_result)
            != _visible_output_signature(wait_result)
            and (followup_has_story or followup_replaces_pending)
        )
        _merge_newer_render(result, followup_result, keep_story=True,
                            adopt_state=followup_promoted)
        if not followup_promoted and (
            followup_pending_id == wait_pending_id
            and acted_request_id == wait_pending_id
        ):
            # A resolved menu can leave one say pause visible while the
            # bridge still carries that menu's final snapshot. Waiting alone
            # cannot move the script, and retrying the choice can target the
            # successor menu once it appears. Ask Ren'Py to advance the say
            # interaction instead. A genuinely live same-menu hub refuses
            # advance, so its intentional request remains untouched. Use the
            # stable pre-action id: BridgeClient may clear its transient
            # _acted_request_id after exhausting same-request polling before
            # this recovery branch runs.
            _advanced_post_choice_story = False
            # Recovery advances keep their own 60 s bound: the act deadline is
            # now the whole call budget.
            _advance_deadline = min(_act_settle_deadline(params), time.monotonic() + 60.0)
            _transport_deadline = params.get("_transport_deadline")
            if isinstance(_transport_deadline, (int, float)):
                _advance_deadline = min(_advance_deadline, float(_transport_deadline))
            for _advance_attempt in range(6):
                if _stop_failed_or_preempted_act(ctx, result) or time.monotonic() >= _advance_deadline:
                    break
                try:
                    advance_params = dict(params, _transport_deadline=_advance_deadline)
                    advance_result = _run_transport_bounded_command(ctx, "advance", advance_params)
                except Exception:
                    advance_result = None
                if not (
                    isinstance(advance_result, dict)
                    and _result_succeeded(advance_result)
                ):
                    break
                _advanced_post_choice_story = True
                remaining = max(0.0, _advance_deadline - time.monotonic())
                advance_wait_params = dict(followup_params,
                    timeout=min(followup_timeout, remaining),
                    _result_deadline=_advance_deadline)
                advanced_result = handle_wait(ctx, advance_wait_params)
                if advanced_result.get("_interrupted") or _stop_failed_or_preempted_act(ctx, result):
                    _merge_newer_render(result, advanced_result, keep_story=True)
                    return
                _merge_newer_render(
                    result, advanced_result, keep_story=True)
                advanced_pending_id = _pending_request_id(advanced_result)
                if advanced_pending_id != wait_pending_id:
                    break
            if (
                _advanced_post_choice_story
                and _pending_request_id(result) == wait_pending_id
            ):
                # Never advertise a request that this successful choice has
                # already answered. Keep its story, but make the caller take
                # a fresh wait before another number can target a new menu.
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
    result_pending_id = _pending_request_id(result)
    result_still_pre_action_choice = (
        not button_context
        and pre_state_sig is not None
        and bool(pre_pending_id)
        and result_pending_id == pre_pending_id
    )
    if result_still_pre_action_choice:
        try:
            followup_timeout = params.get("timeout", 8)
            try:
                followup_timeout = min(float(followup_timeout), 30.0)
            except (TypeError, ValueError):
                followup_timeout = 8.0
            followup_timeout = _remaining_act_result_timeout(
                params, followup_timeout)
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
            if (
                _meaningful_rendered_output(state_result)
                and (state_is_fresh_pending or state_visible_changed)
            ):
                _adopt_settle_render(result, state_result, stale_scrape_risk=False)
        if _pending_request_id(result) == pre_pending_id:
            # The acknowledged choice already consumed this request. If every
            # drain still sees its stale shell, do not hand the answered menu
            # back to the caller. Story that arrived beside the stale shell is
            # preserved, but exact request identity is authoritative: a real
            # loop re-registers a fresh request id.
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
    stale_wait_ids = {
        pending_id for pending_id in (
            pre_pending_id,
            wait_pending_id,
        ) if pending_id
    }
    result_pending_id = _pending_request_id(result)
    result_has_fresh_pending = (
        bool(result.get("pending"))
        and bool(result_pending_id)
        and bool(stale_wait_ids)
        and result_pending_id not in stale_wait_ids
    )
    if (
        button_context
        and not settle_proven
        and pre_state_sig is not None
        and not result_has_fresh_pending
        and (
            not wait_has_story_output
            or wait_has_same_empty_pending
            or wait_has_same_pending_after_button
        )
    ):
        state_result = _wait_for_rendered_state_change(
            ctx, pre_state_sig, params,
            timeout=_remaining_act_result_timeout(params, 6.0),
            prefer_actionable=True)
        if _state_signature(state_result) != pre_state_sig:
            # A button whose first wait showed no story: whatever text the
            # result holds may be the pre-click scrape, so only script lines
            # are kept.
            _adopt_settle_render(result, state_result, stale_scrape_risk=True)
# _post_action_min_wait (3 s plain button / 5 s choice / 8 s wait-after-action
# or story entry) lived here.  It was a May-2026 stand-in for "the post-action
# scrape has landed", from before events carried provenance, and it is now E2
# in the settle policy: a game_state sample the shim stamped after this act.
# All that survives is _ACT_POST_ACTION_MIN_WAIT_FLOOR.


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
    """Read the surface the act is about to be resolved against.

    Captures both bindings that matter: what the caller last saw, and what the
    game shows now. Returns a refusal when a declared-modal panel owns the
    surface, or None to continue.
    """
    params = call.params
    call.target_str = str(call.target).strip()
    # by="number" / by="label" pin the interpretation (a menu "5 / 3 / 1"
    # labels its rows with numbers); "auto" accepts either and refuses a
    # digit that is also another row's label.
    call.by = _act_target_mode(params)
    looks_numeric = isinstance(call.target, int) or (call.target_str.isascii() and call.target_str.isdigit())
    call.is_numeric = looks_numeric and call.by != "label"
    call.idx = int(call.target_str) if call.is_numeric else None
    call.target_is_interaction_id = False
    # Coerce once up front: wait may arrive as a string ("false"), which a
    # bare truthiness test would wrongly read as True. See _coerce_bool.
    call.do_wait = _coerce_bool(params.get("wait"), ctx.act_wait)

    # The table this client last PRESENTED to its caller (persisted across
    # CLI invocations, in-memory for MCP), read BEFORE our own state fetch
    # below: "act N" replies to the numbered list the caller last saw. Its
    # request id and choices let the staleness guard tell a bare request-id
    # rotation (same menu re-emitted) from a genuine decision-point change.
    # An auto-retry carries its own frozen target table (verified equivalent
    # to the one the agent was shown); it never reads or replaces the
    # published binding.
    presented = call.table = read_table(ctx.client, frozen=call.params.get("_retry_presented"))
    if getattr(ctx.client, "reservation_ended", False):
        return _reservation_ended_refusal(ctx)
    call.read_request_id = presented.request_id
    call.read_choices = presented.choices
    call.read_actionable_snapshot = presented.snapshot
    if call.is_numeric or call.operation == "drag":
        call.expected_decision = presented.decision

    if (call.is_numeric or call.operation == "drag") and getattr(ctx.client, "instance_id", None) is not None:
        call.expected_epoch = getattr(ctx.client, "last_rendered_epoch", None) or (
            ctx.client.instance_id, getattr(ctx.client, "_instance_reset_generation", None))
    call.pre_state_result = None
    call.pre_state_sig = None
    try:
        call.pre_state_result = handle_state(ctx, {
            "brief": False,
            "_suppress_details": True,
            "_result_deadline": call.act_deadline,
            "_bound_act_preflight": bool(presented and (
                call.is_numeric or call.operation == "drag")),
        })
        call.pre_state_sig = _state_signature(call.pre_state_result)
    except Exception:
        return refusal("act_state_unavailable",
                       "Did not act: the current surface could not be verified. Read state and try again.")
    if (call.pre_state_result or {}).get("reason") == "bridge_unavailable":
        # Nobody answered: the same refusal state gives, for every operation.
        return _bridge_unavailable_reply(operation=call.operation)
    if (call.pre_state_result or {}).get("reservation_ended"):
        known = ((call.pre_state_result or {}).get("_data") or {}).get("process") \
            or (call.pre_state_result or {}).get("process")
        if known in ("exiting", "gone"):
            ctx.client._stream_process = known
        return _reservation_ended_refusal(ctx)
    read_now = (call.pre_state_result or {}).get("_data") or {}
    pending_now = read_now.get("pending") or {}
    if call.is_numeric and call.operation == "act" and pending_now.get("type") == "input" \
            and not pending_now.get("covered") and not _numbered_buttons_beside(read_now):
        # A number cannot answer a text prompt; say so now instead of a
        # numbering refusal (or an 8 s narration wait) that never names
        # the input command.
        return refusal("input_requested",
                       "Did not act: the game is asking for text ({}), and a number cannot "
                       "answer it. Answer with {}.".format(
                           str(pending_now.get("prompt") or "a text prompt"),
                           tool_ref("input_text", "your text", invocation=True)))
    restoration = read_now.get("_restoration") or {}
    if restoration.get("restore_id") and not restoration.get("ready"):
        return refusal("load_presentation_pending",
                       "Did not act: the restored frame is not ready. Observe the pending load or read state again.")
    if (call.is_numeric or call.operation == "drag") and not presented:
        if ((call.pre_state_result or {}).get("_data") or {}).get("unread_story"):
            return refusal("unread_story",
                           "Did not act: unread story comes first. Call {} before choosing.".format(tool_ref("wait")))
        rendered_epoch = getattr(ctx.client, "last_rendered_epoch", None)
        current_epoch = (getattr(ctx.client, "instance_id", None),
                         getattr(ctx.client, "_instance_reset_generation", None))
        if rendered_epoch is not None and tuple(rendered_epoch) != current_epoch:
            if restoration.get("restore_id") and rendered_epoch and rendered_epoch[0] == current_epoch[0]:
                return refusal("stale_numbered_surface",
                               "Did not act: the displayed numbers belong to an earlier game timeline. Read state and choose again.")
            return refusal("stale_game_instance",
                           "Did not act: the displayed controls belong to an earlier game timeline. Read state and choose again.")
        return refusal("numbered_surface_not_presented",
                       "Did not act: no numbered controls have been presented. Read state and choose again.")
    _timed_out = _act_preflight_timeout_result(params)
    if _timed_out is not None:
        return _timed_out
    # What this act's own state read just observed (a read cache; the
    # decision the caller was shown is the table read above).
    call.pre_actionable_snapshot = getattr(
        ctx.client, "observed_actionable_snapshot", None,
    )
    if call.operation == "drag":
        # A fresh CLI context can observe an already-delivered Start boundary
        # during this internal read. That clears the mutable client cache, and
        # composed reads deliberately do not republish the caller's capability.
        # Compare the earlier displayed pair with this response's own atomic
        # presentation instead; never replace the earlier read snapshot.
        call.pre_actionable_snapshot = presentation_snapshot(
            (call.pre_state_result or {}).get("_data") or {})
    if call.is_numeric or call.operation == "drag":
        call.expected_snapshot = call.pre_actionable_snapshot
    call.pre_pending_id = _pending_request_id(call.pre_state_result)
    call.pre_data = (call.pre_state_result or {}).get("_data") or {}
    # The surface this act was checked against, for refusal evidence.
    capture = _ACT_REFUSAL_CAPTURE.get()
    if capture is not None:
        capture["preread"] = (call.pre_data, call.pre_state_result or {})
    call.pre_was_button_only = bool(call.pre_data.get("buttons")) and not call.pre_data.get("pending")
    if call.operation == "drag":
        # Both endpoints are resolved below against this one read; never refresh
        # one label independently of the other endpoint.
        return None

    # Fail closed before any recovery path: a declared-modal panel owns the
    # whole surface, so a label belonging to the menu it covers is not
    # actionable no matter what an older snapshot still remembers seeing.
    if not call.is_numeric:
        _modal_refusal = _modal_overlay_hidden_label_refusal(
            call.target_str, call.pre_state_result)
        if _modal_refusal is not None:
            return _modal_refusal

    # A screen scrape can briefly omit persistent HUD controls while the
    # previous state response has already shown one to the caller. Keep the
    # fail-closed visibility rule, but give the live surface a short bounded
    # chance to confirm that same named control again. We never act from the
    # old snapshot alone: if the current scraper does not restore the label,
    # the ordinary rejection below still wins.
    if (
        not call.is_numeric
        and not _target_was_visible_before_act(call.target_str, call.pre_state_result)
        and _target_was_visible_in_snapshot(
            call.target_str, call.read_actionable_snapshot,
        )
    ):
        _visibility_deadline = min(call.act_deadline, time.monotonic() + 1.5)
        while time.monotonic() < _visibility_deadline:
            time.sleep(min(0.05, max(0.0, _visibility_deadline - time.monotonic())))
            try:
                _candidate = handle_state(ctx, {
                    "brief": False,
                    "_suppress_details": True,
                    "_result_deadline": _visibility_deadline,
                })
            except Exception:
                break
            if _target_was_visible_before_act(call.target_str, _candidate):
                call.pre_state_result = _candidate
                call.pre_state_sig = _state_signature(_candidate)
                call.pre_pending_id = _pending_request_id(_candidate)
                call.pre_data = (_candidate.get("_data") or {})
                call.pre_was_button_only = (
                    bool(call.pre_data.get("buttons"))
                    and not call.pre_data.get("pending")
                )
                break

    # Record the possible boundary without retiring anything: visibility,
    # admission, or native execution can still refuse Start.
    _timeline_action_label = call.target_str
    if call.is_numeric:
        _timeline_action_label = (
            _button_label_for_rendered_index(call.pre_state_result, call.idx)
            or _choice_label_for_rendered_index(call.pre_state_result, call.idx)
            or call.target_str
        )
    _pre_lifecycle = call.pre_data.get("_lifecycle") or {}
    call.starts_timeline = (
        call.operation == "act"
        and _pre_lifecycle.get("context") in {"main_menu", "menu"}
        and (_normalize_label(_timeline_action_label) in {"start", "new game", "newgame"}
             # Any title button running Start(), whatever its label.
             or _button_runs_start_action({}, call.pre_state_result, button_context=True,
                                          target=_timeline_action_label))
    )
    if call.starts_timeline:
        call.old_timeline_held = tuple(getattr(ctx.client, "_prefetched_events", ()) or ())


def _open_panel_note(rendered: dict | None) -> str:
    """' The Wait panel is open.' while an overlay is up, else ''.

    A refusal names the open panel, which the player sees too; the
    note costs one short sentence and only while a panel is open.
    """
    data = (rendered or {}).get("_data")
    if not isinstance(data, dict) or not data.get("_overlay_active"):
        return ""
    panel = data.get("_overlay_panel")
    return " The {} panel is open.".format(panel) if panel else " A panel is open."


def _control_operation_refusal(control: dict | None, operation: str,
                               rendered: dict | None = None) -> dict | None:
    """Operation permission is independent of a control's shared number."""
    if control is None:
        # The caller reports visibility first; an absent row has no operations.
        return None
    if control.get("caption") or control.get("is_caption"):
        return refusal("menu_caption", "{!r} is the menu's prompt, not a choice.".format(
            str(control.get("display_label") or control.get("label") or "")[:80]))
    if control.get("disabled") or _button_is_disabled(control):
        note = _open_panel_note(rendered)
        return refusal("interaction_disabled",
                       "Interaction is disabled: {!r}{}".format(
                       str(control.get("display_label") or control.get("label") or control.get("id"))[:80],
                       ("." + note) if note else ""))
    operations = (control or {}).get("operations")
    if operations is None:
        operations = [] if (control or {}).get("type") in {"bar", "drag"} else ["act"]
    if operation not in operations:
        return refusal("unsupported_operation",
                       "This control does not support {}. Read state and use its listed operations.".format(operation))
    return None


def _resolve_drag_pair(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Freeze two presented endpoints against the same current surface."""
    from .client import interaction_fingerprint
    from .format import presented_controls
    def refuse(reason, message):
        return refusal(reason,
                       message,
                       operation="drag",
                       input_started=False,
                       release_delivered=False)
    if (call.expected_epoch is not None and call.expected_epoch != (
            getattr(ctx.client, "instance_id", None), getattr(ctx.client, "_instance_reset_generation", None))):
        return refuse("stale_game_instance", "Did not drag: the game timeline changed. Read state again.")
    if (call.read_actionable_snapshot is None or call.pre_actionable_snapshot is None
            or call.read_actionable_snapshot != call.pre_actionable_snapshot):
        return refuse("stale_numbered_surface", "Did not drag: the displayed surface changed. Read state again.")
    if not decision_still_valid(DecisionRef.from_binding(call.expected_decision, numbered=True),
            presentation_decision(call.pre_data), presentation_only=True):
        return refuse("stale_numbered_surface", "Did not drag: the displayed choices changed. Read state again.")
    shown = call.table.controls or []
    current = presented_controls(call.pre_data, call.pre_state_result or {})
    live = call.pre_data.get("_interactions") or []
    endpoints = []
    for selector, role in ((call.params["source"], "drag_source"), (call.params["drop_target"], "drop_target")):
        mode = _act_target_mode(call.params)
        if mode == "auto":
            conflict = _digit_target_refusal(selector, call.table.digit_candidates(), "drag")
            if conflict is not None:
                return conflict
        numeric = selector.isascii() and selector.isdigit() and mode != "label"
        rows = [row for row in shown if
                (row.get("number") == int(selector) if numeric else
                 (selector in ((row.get("label"), render_game_label(row.get("label") or ""))
                               if mode == "label" else
                               (row.get("id"), row.get("label"), render_game_label(row.get("label") or "")))))]
        if len(rows) != 1:
            return refuse("drag_target_ambiguous" if rows else "drag_target_unavailable",
                          "Did not drag: each endpoint must uniquely name a displayed control.")
        row = rows[0]
        now = [item for item in current if item.get("id") == row.get("id")]
        before = [item for item in (call.table.interactions or []) if item.get("id") == row.get("id")]
        matched = [item for item in live if item.get("id") == row.get("id")]
        if (len(now) != 1 or len(before) != 1 or len(matched) != 1
                or any(now[0].get(k) != row.get(k) for k in ("number", "id", "label", "source"))
                or interaction_fingerprint(before[0]) != interaction_fingerprint(matched[0])):
            return refuse("stale_numbered_surface", "Did not drag: an endpoint changed since it was displayed.")
        endpoint = matched[0]
        operation_refusal = _control_operation_refusal(endpoint, role)
        if operation_refusal is not None:
            return refuse(operation_refusal["reason"], operation_refusal["error"])
        endpoints.append(endpoint)
    if endpoints[0]["id"] == endpoints[1]["id"]:
        return refuse("drag_same_endpoint", "The source and target must be different controls.")
    call.target_str = endpoints[0]["id"]
    call.drag_target = endpoints[1]["id"]
    call.target_is_interaction_id = True
    call.expected_interaction = interaction_fingerprint(endpoints[0])
    call.expected_target_interaction = interaction_fingerprint(endpoints[1])
    call.is_numeric = False
    call.idx = None
    return None


def _act_target_mode(params):
    """by: "auto" (number or label), "number" or "label"; anything else is "auto"
    only when absent, otherwise refused by the caller's validation."""
    mode = params.get("by")
    return mode if mode in ("number", "label") else "auto"


def _act_target_mode_error(params, target_keys=("target",)):
    if "action_nonce" in params and (not isinstance(params["action_nonce"], str)
                                     or not params["action_nonce"].strip()):
        return refusal("invalid_arguments", "action_nonce must be a non-empty string when supplied.",
                       accepted=False, submission_attempted=False)
    mode = params.get("by")
    if mode not in (None, "", "auto", "number", "label"):
        return refusal("invalid_argument", 'by must be "auto", "number" or "label".')
    if mode == "number":
        for key in target_keys:
            value = params.get(key)
            text = str(value).strip() if value is not None else ""
            if not (isinstance(value, int) and not isinstance(value, bool)) and not (
                    text.isascii() and text.isdigit()):
                return refusal("invalid_target",
                               'by="number" needs a displayed number; {!r} is not one.'.format(value))
    return None


def _label_only_match(target, interactions, hidden_choice_labels=None):
    """Match labels without ids: choice ids are digit strings ("1"), so
    by="label" with "1" must mean the row labelled "1", not the id."""
    from .format import InteractionMatch
    originals, pool = {}, []
    for row in interactions or []:
        copy = dict(row)
        copy.pop("id", None)
        originals[id(copy)] = row
        pool.append(copy)
    match = _resolve_label_interaction(target, pool, hidden_choice_labels)
    back = lambda row: originals.get(id(row), row)
    return InteractionMatch(matched=back(match.matched) if match.matched else None,
                            ambiguous=[back(row) for row in match.ambiguous] if match.ambiguous else match.ambiguous,
                            exact=match.exact)


def _digit_target_refusal(target, controls, tool="act"):
    """Refuse a number (by="auto") that is also another row's label."""
    from .format import _TEXT_INTERFACE
    from .target_matching import digit_label_conflicts
    def by(mode):
        """The by argument in the reader's syntax."""
        return 'by="{}"'.format(mode) if _TEXT_INTERFACE[0] == "mcp" else "--by " + mode
    conflicts = digit_label_conflicts(target, controls or [])
    if not conflicts:
        return None
    numbered = [row for row in controls or [] if row.get("number") == int(target)]
    if not numbered and all(row.get("number") is None for row in conflicts):
        message = ("Repeat the {} with {}.".format(tool, by("label")) if len(conflicts) == 1
                   else "Several controls share that label. Use a unique displayed control ID.")
        return refusal("ambiguous_digit_target",
                       "Target {!r} is a label without a displayed number. {}".format(str(target), message),
                       ambiguous_controls=[{key: row.get(key) for key in ("number", "id", "label")}
                                           for row in conflicts])
    alternatives_rows = numbered + conflicts
    def alternative(row):
        ways = []
        if row.get("number") is not None:
            ways.append("number {} with {}".format(row["number"], by("number")))
        elif len(conflicts) == 1 and row is conflicts[0]:
            ways.append("label {!r} with {}".format(row["label"], by("label")))
        # A digit-only id goes down the same numeric path, so only a real id helps.
        if row.get("id") is not None and not str(row["id"]).isdigit():
            ways.append("id {!r}".format(row["id"]))
        return "{} for {!r}".format(" or ".join(ways) or "no direct form", row.get("label"))
    alternatives = "; ".join(alternative(row) for row in alternatives_rows)
    if numbered:
        why = "is both a number and another control's label, so it does not select either"
    else:
        # No row shows that number: say what the digit is.
        why = "is a control's label, not a displayed number"
    return refusal("ambiguous_digit_target",
                   "Target {!r} {}. Repeat the {} with {} or {}: {}.".format(
                       str(target), why, tool, by("number"), by("label"), alternatives),
                   ambiguous_controls=[{key: row.get(key) for key in ("number", "id", "label")}
                                      for row in alternatives_rows])


def _describe_decision_change(before: dict | None, after: dict | None) -> str | None:
    """Name what retired a numbered decision, for the refusal text and logs.

    Slay the Princess refused numbered acts on menus that re-read identical; the
    digest alone could not say why. Rows and fields come from the bridge's
    surface_rows fingerprints; identity fields are compared directly.
    """
    from .action_surface import describe_surface_change
    before, after = before or {}, after or {}
    names = {"request_id": "menu re-registered", "timeline_serial": "timeline",
             "interaction_owner": "interaction owner", "epoch": "rollback epoch",
             "instance_id": "game instance", "reset_generation": "slot reset"}
    parts = [label for key, label in names.items() if before.get(key) != after.get(key)]
    rows = describe_surface_change(before.get("surface_rows"), after.get("surface_rows"))
    if rows:
        parts.append(rows)
    elif before.get("surface") != after.get("surface") and not parts:
        parts.append("controls")
    return "; ".join(parts) or None


def _act_sameness() -> str:
    """How a numbered act proves the screen is the one the agent chose from.

    'seen' (default): what the agent was shown is the same, the chosen row
    keeps its binding, and the game identity (timeline, owner, request) is
    unchanged; unprinted rows such as a fading coin pop-up do not gate.
    'raw': the complete published surface must be unchanged (strict).
    Owner policy, Nov 2 2026.
    """
    value = (os.environ.get("VNFLIGHT_ACT_SAMENESS") or "seen").strip().lower()
    return "raw" if value == "raw" else "seen"


def _numbered_screen_choice(data: dict, control: dict) -> bool:
    # Screen choices are displayed in the pending list but still target a
    # native button. They have no menu request to pin an ordinal to.
    return control.get("source") == "choice" and bool(
        (data.get("_pending_raw") or {}).get("_screen_choices"))


def _seen_numbered_follow(call: _ActCall) -> dict | bool | None:
    """Prove a number against the shown table; follow its control if it moved.

    Returns None when the raw checks must decide (no presentation recorded,
    or the game identity itself changed), a refusal when the shown control
    is gone or now ambiguous, or True with call.seen_number set: the same
    number when the printed table is unchanged, otherwise the shown
    control's current number (follow the control, never reinterpret
    the old number).
    """
    from .format import presented_controls
    current_decision = presentation_decision(call.pre_data)
    shown = call.table.controls
    if not isinstance(call.expected_decision, dict) or not isinstance(current_decision, dict) or not shown:
        return None
    # Everything but the raw surface digest must still match.
    same_identity = dict(call.expected_decision, surface=current_decision.get("surface"))
    if not decision_still_valid(DecisionRef.from_binding(same_identity, numbered=True),
                                current_decision, presentation_only=True):
        return None
    current = presented_controls(call.pre_data, call.pre_state_result or {})
    if not current:
        return None
    def key(row):
        return (row.get("number"), row.get("label"), row.get("source"), row.get("section"))
    picked = [row for row in shown if row.get("number") == call.idx]
    if len(picked) != 1:
        return None
    row = picked[0]
    if [key(item) for item in shown] == [key(item) for item in current]:
        number = call.idx
    else:
        if call.pre_data.get("_prefix_unread"):
            return None  # the scene moved with story the agent has not read
        if not row.get("id") and row.get("label") == "[unlabelled choice]":
            return None
        found = [now for now in current
                 if now.get("source") == row.get("source") and now.get("label") == row.get("label")
                 and (not row.get("id") or now.get("id") == row.get("id"))]
        if not found:
            return refusal("stale_numbered_surface",
                           "Did not act: that choice is no longer on screen.",
                           _stale_numeric_act=True)
        if len(found) > 1:
            return refusal("stale_numbered_surface",
                           "Did not act: that choice now appears more than once. Choose from the current list.",
                           _stale_numeric_act=True)
        number = found[0].get("number")
    now_row = next((item for item in current if item.get("number") == number), row)
    # Same binding needs evidence: the row's recorded interaction must match
    # the current one exactly. Without it, the raw checks decide. Presented
    # choice rows carry no id and their index is the public number (captions
    # skipped), so a choice is matched by its label within the pinned request
    # (as with a coin pop-up).
    from .client import interaction_fingerprint
    def recorded(rows, control):
        is_choice = control.get("source") == "choice"
        if not control.get("id") and not is_choice:
            return []
        def same(it):
            if control.get("id"):
                return it.get("id") == control.get("id")
            # The resolver's own choice-label projection (below).
            return pending_interaction_label(it) == control.get("label")
        from .format import _interaction_is_story_choice_candidate
        screen_choice = _numbered_screen_choice(call.pre_data, control)
        return [it for it in rows or () if isinstance(it, dict)
                and same(it) and not it.get("_request_only")
                and (_interaction_is_story_choice_candidate(it) if screen_choice
                     else (it.get("source") == "choice") == is_choice)]
    before = recorded(call.table.interactions, row)
    after = recorded(call.pre_data.get("_decision_interactions", call.pre_data.get("_interactions")), now_row)
    if (len(before) != 1 or len(after) != 1
            or interaction_fingerprint(before[0]) != interaction_fingerprint(after[0])):
        return None
    if before[0].get("source") != "choice":
        # The chosen control's own occurrence, as a label/id act checks it: a
        # control that disappeared and came back is a new occurrence.
        # Choices are pinned by their request id.
        from .decision import decision_target_key
        key = decision_target_key(before[0])
        shown_occurrences = call.expected_decision.get("target_occurrences") or {}
        live_occurrences = current_decision.get("target_occurrences") or {}
        if key not in shown_occurrences or shown_occurrences[key] != live_occurrences.get(key):
            return None
    call.seen_number = number
    return True


def _shown_partial_target(table, matched: dict) -> bool:
    """Check the printed row as well as the resolver's native fingerprint."""
    from .format import _interaction_is_story_choice_candidate, _pending_choice_id
    if (matched.get("source") == "button" and matched.get("id")
            and _pending_choice_id(matched) is None and _interaction_is_story_choice_candidate(matched)):
        # Promoted focus-list buttons lose their private id and marker in
        # the pending list. Modal panels can keep the id. Require positive
        # delivery evidence and a single visible row in either case.
        label = pending_interaction_label(matched)
        return table.delivers(matched) is True and sum(
            1 for row in table.controls or () if row.get("label") == label
            and (row.get("id") == matched.get("id")
                 or (row.get("source") == "choice" and not row.get("id")))) == 1
    is_choice = matched.get("source") == "choice" or (
        not matched.get("source") and matched.get("type") == "choice")
    return any(row.get("id") == matched.get("id")
               and row.get("label") == choice_label_for_display(matched.get("display_label"))
               and (row.get("source") == "choice") == is_choice
               for row in table.controls or ())


def _available_navigation_hint(call, interactions):
    """Suggest enabled navigation labels the agent saw and can still use."""
    shown = {(row.get("id"), row.get("display_label")) for row in call.table.interactions or ()}
    labels = [render_game_label(row["display_label"]) for row in interactions
              if row.get("display_label") and selectable_row(row)
              and (row.get("id"), row["display_label"]) in shown
              and (row.get("type") == "nav" or row.get("category") == "navigation")]
    return " Available navigation includes {}.".format(", ".join(labels[:5])) if labels else ""


def _information_stem_refusal(call, matched, interactions):
    """A word stem in a status sentence does not name a disabled control."""
    from .action_surface import presentation_information
    from .target_matching import control_label_key, control_label_match_kind
    if not presentation_information(matched):
        return None
    label = control_label_key(matched.get("display_label") or matched.get("label"), exact=True)
    target = control_label_key(call.target_str, exact=True)
    # Preserve the disabled reason for complete words and annotated shop rows.
    if not target or control_label_match_kind(label, target, True) not in (2, 3):
        return None
    hint = _available_navigation_hint(call, interactions)
    return refusal("target_not_visible",
                   "Did not act: {!r} is not a visible control.{} Call {} for the current options.".format(
                       call.target_str, hint, tool_ref("state")), _target_not_visible_at_act=True)


def _resolve_act_target(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Map the target onto a concrete control, or refuse.

    A rendered number may name a choice, a numbered button, or a gated
    class-ability row the shim only resolves by label/id; a label may name a
    disabled interaction or nothing visible at all. Returns a refusal, or
    None with the target rewritten in place.
    """
    params = call.params
    if call.is_numeric and call.by == "auto":
        conflict = _digit_target_refusal(call.target_str, call.table.digit_candidates(), call.operation)
        if conflict is not None:
            return conflict
    if call.is_numeric and _act_sameness() == "seen":
        followed = _seen_numbered_follow(call)
        if isinstance(followed, dict):
            return followed
        call.seen_mode = followed is True
    if call.is_numeric and not call.seen_mode and presentation_decision(call.pre_data) is not None:
        current_decision = presentation_decision(call.pre_data)
        if not decision_still_valid(
                DecisionRef.from_binding(call.expected_decision, numbered=True),
                current_decision, presentation_only=True):
            change = _describe_decision_change(call.expected_decision, current_decision)
            return refusal('stale_numbered_surface',
                           'Did not act: the displayed choices changed. Read state again.',
                           _stale_numeric_act=True,
                           # The diff is diagnostics (stale_details.change), not
                           # agent text (driver view, Nov 2 2026).
                           stale_details={
                               'rendered_request_id': call.read_request_id,
                               'current_request_id': call.pre_pending_id,
                               'rendered_choices': list(call.read_choices or []),
                               'current_choices': list((call.pre_data.get('_pending_raw') or {}).get('choices') or []),
                               'change': change})
    elif not call.is_numeric:
        call.expected_decision = presentation_decision(call.pre_data)
    if (call.is_numeric and not call.seen_mode and call.read_request_id and call.pre_pending_id
            and call.read_request_id != call.pre_pending_id
            and call.read_actionable_snapshot is None
            and (call.read_choices is None or call.read_choices !=
                 (call.pre_data.get("_pending_raw") or {}).get("choices"))):
        return refusal("stale_numbered_surface",
                       "Did not act: the state changed since you last looked. Read state and choose again.",
                       _stale_numeric_act=True,
                       stale_details={"rendered_request_id": call.read_request_id,
                                      "current_request_id": call.pre_pending_id,
                                      "rendered_choices": list(call.read_choices or []),
                                      "current_choices": list((call.pre_data.get("_pending_raw") or {}).get("choices") or [])})
    if (call.is_numeric and not call.seen_mode and call.read_actionable_snapshot is not None
            and call.pre_actionable_snapshot is not None
            and call.read_actionable_snapshot != call.pre_actionable_snapshot):
        return refusal("stale_numbered_surface",
                       "Did not act: the state changed since you last looked. Read state and choose again.",
                       _stale_numeric_act=True,
                       stale_details={"rendered_request_id": call.read_request_id,
                                      "current_request_id": call.pre_pending_id,
                                      "rendered_choices": list(call.read_choices or []),
                                      "current_choices": list((call.pre_data.get("_pending_raw") or {}).get("choices") or [])})
    if (call.expected_epoch is not None and call.expected_epoch != (
            getattr(ctx.client, "instance_id", None),
            getattr(ctx.client, "_instance_reset_generation", None))):
        return refusal("stale_game_instance",
                       "Did not act: the game timeline changed since you last looked. Read state and choose again.",
                       _stale_numeric_act=True)
    if call.is_numeric:
        from .format import presented_controls
        current = presented_controls(call.pre_data, call.pre_state_result or {})
        if not current:
            # Story that raced a numeric act may still be returned, but this
            # path cannot dispatch any control or credit the requested act.
            return _bind_numeric_act_target(ctx, call) or {
                "ok": False, "execution_applied": False, "delivery": DELIVERY_NOT_SENT, "error": "Did not act: nothing is numbered. Read state again."}
        # Older persisted checkpoints have no projection. Real clients must
        # refresh instead of reconstructing what a previous caller saw.
        shown = call.table.controls
        if shown is None:
            return {"ok": False, "reason": "numbered_surface_not_presented",
                    "error": "Read state again before choosing a number."}
        matches = [row for row in shown if row.get("number") == call.idx]
        if not matches:
            from .presented_table import closed_section_refusal
            closed = call.table.closed_entry(number=call.idx)
            if closed is not None:
                return closed_section_refusal(closed, str(call.idx))
        if len(matches) != 1:
            return {"ok": False, "error": "Index {} is out of range: {} option(s) displayed; disabled controls have no number. Read state again.".format(call.idx, len(shown))}
        row = matches[0]
        number_now = call.seen_number if call.seen_mode else call.idx
        now = [r for r in current if r.get("number") == number_now]
        # A choice is pinned by its request (checked above) and matched by
        # label; its per-request id is not presented identity. The request
        # lists {id, label} rows, the later screen scrape plain labels, so the
        # same menu read across the scrape differs only there.
        fields = ("label", "source") if row.get("source") == "choice" else ("id", "label", "source")
        if len(now) != 1 or any(row.get(k) != now[0].get(k) for k in fields):
            return refusal("stale_numbered_surface",
                           "Did not act: displayed controls changed. Read state again.",
                           _stale_numeric_act=True)
        if call.seen_mode:
            # The shown control, at its current number (follow the
            # control; the old number is never reinterpreted).
            row, call.idx = now[0], number_now
        # Resolve the existing PresentedSurface row against the same current
        # identities used for labels, including request-published buttons.
        interactions = call.pre_data.get("_decision_interactions",
                                         call.pre_data.get("_interactions")) or []
        screen_choice = _numbered_screen_choice(call.pre_data, row)
        if screen_choice:
            from .format import _interaction_is_story_choice_candidate
            candidates = [it for it in interactions if _interaction_is_story_choice_candidate(it)]
        else:
            candidates = [it for it in interactions if
                (it.get("source") == "choice" or (it.get("source") != "button" and it.get("type") == "choice")) == (row["source"] == "choice")]
        matching = [it for it in candidates if
            (it.get("id") == row["id"] if row.get("id") else
             (pending_interaction_label(it) if row["source"] == "choice"
              else it.get("display_label")) == row.get("label"))]
        if row["source"] == "choice" and not row.get("id") and not screen_choice:
            # Synthetic screen buttons have independent interaction indices.
            # Only a native menu pins duplicate labels to an ordinal.
            # The presented choice ordinal is the shim's enabled-choice
            # ordinal. It distinguishes equal labels inside this already
            # verified menu; it is never a fallback for unpresented numbers.
            indexed = [it for it in matching if it.get("index") == row.get("index")]
            if len(indexed) == 1:
                matching = indexed
        matched = matching[0] if len(matching) == 1 else None
        if row["source"] == "choice" and candidates and matched is None:
            return refusal("numbered_identity_mismatch",
                           "Did not act: the displayed choice has no unique interaction. Read state again.",
                           _stale_numeric_act=True)
        if matched is not None and row["source"] == "choice":
            # An ID proves which resolver row we found, not that it was the row
            # the agent saw. Preserve the display boundary (including the empty
            # choice placeholder) and refuse mismatched request/interaction data.
            shown_label = pending_interaction_label(matched)
            if shown_label != row.get("label"):
                return refusal("numbered_identity_mismatch",
                               "Did not act: the displayed choice does not match its interaction. Read state again.",
                               _stale_numeric_act=True)
        operation_refusal = _control_operation_refusal(matched or row, call.operation, call.pre_state_result)
        if operation_refusal is not None:
            return operation_refusal
        if row["source"] == "button" and candidates and matched is None:
            return {"ok": False, "_unmapped_numbered_button": True,
                    "error": "Numbered button has no unambiguous interaction identity. Read state again."}
        identity = (matched or {}).get("id") or row.get("id")
        direct_choice = (row["source"] == "choice" and matched and not screen_choice
                         and matched.get("index") == call.idx
                         and not matched.get("disabled"))
        if not direct_choice and (identity or row["source"] == "button"
                                  or row.get("label") != "[unlabelled choice]"):
            if not identity and sum(r.get("label") == row.get("label") for r in shown) != 1:
                return {"ok": False, "error": "Numbered control has no unambiguous identity."}
            call.target_str = str(identity or row["label"])
            call.target_is_interaction_id = bool(identity)
            call.is_numeric = False
            call.idx = None
        if matched:
            from .client import interaction_fingerprint
            # The shown row by recorded identity: its id, else its label
            # within its section (two id-less rows are not one row).
            previous = [it for it in (call.table.interactions or [])
                        if isinstance(it, dict) and same_row(it, matched)
                        and it.get("source") == matched.get("source")]
            if len(previous) == 1:
                expected = interaction_fingerprint(previous[0])
                if interaction_fingerprint(matched) != expected:
                    return refusal("stale_numbered_surface",
                                   "Did not act: the selected binding changed since it was displayed. Read state again.",
                                   _stale_numeric_act=True)
                call.expected_interaction = expected
            elif matched.get("binding_revision") is not None:
                return refusal("numbered_binding_not_presented",
                               "Did not act: the displayed control has no saved binding evidence. Read state again.")
            else:
                # Older story-only presentations carry their request/value
                # mapping rather than a native screen-button revision.
                call.expected_interaction = interaction_fingerprint(matched)
        if call.seen_mode:
            # Proven against what the agent saw: the client and bridge check
            # the decision just verified, not the one the agent read, so a
            # change only in unprinted rows no longer refuses at submission.
            # A row rewritten to its identity is checked as a target (request,
            # occurrence, binding); a number stays bound to this same read.
            # The decision digest covers exactly the numbered rows; the raw
            # snapshot also holds rows never printed (a pop-up that closes on
            # its own timer), so it binds only without a decision.
            call.expected_decision = presentation_decision(call.pre_data)
            call.expected_snapshot = (None if not call.is_numeric or call.expected_decision is not None
                                      else presentation_snapshot(call.pre_data))
        return None

    if not call.is_numeric:
        try:
            _timed_out = _act_preflight_timeout_result(params)
            if _timed_out is not None:
                return _timed_out
            state = _call_with_timeout(
                ctx.client.state,
                _remaining_act_result_timeout(params, 3.0),
            ) or {}
            if not isinstance(state, dict) or not state.get("decision"):
                return refusal("act_state_unavailable",
                               "Did not act: the current decision could not be read. Read state and try again.")
            from .decision import decision_interactions
            interactions = _normalize_interaction_disabled(decision_interactions(state))
            # A panel can open between initial presentation and this binding read.
            # Resolve only against the surface that will authorize the click.
            live = {"_data": build_state_data(state)}
            covered = _modal_overlay_hidden_label_refusal(call.target_str, live)
            if covered is not None:
                return covered
            hidden_choice_labels = _hidden_choice_labels(live)
            resolve = _label_only_match if call.by == "label" else _resolve_label_interaction
            # One resolution: rows answer to their ids and printed numbered
            # lines whole, and to the labels and annotated forms the agent
            # read, partially. by="label" names labels only, never a number.
            printed = (None if call.by == "label"
                       else (live["_data"].get("pending") or {}).get("choices"))
            match = resolve_with_shown_choices(resolve, call.target_str, interactions,
                                               _pending_choice_items(state), hidden_choice_labels,
                                               printed=printed)
            exact_match = match.exact
            if match.ambiguous:
                # Fail closed before ever reaching the shim: an ambiguous
                # target must never be forwarded for the shim to guess at
                # independently (Echoes' KIT/toolkit shape once resolved
                # differently on each side of that seam).
                return _ambiguous_act_target_refusal(
                    call.target_str, match.ambiguous, call.table.controls)
            matched = match.matched
            if matched and not exact_match and not selectable_row(matched):
                unavailable = _information_stem_refusal(call, matched, interactions)
                if unavailable:
                    return unavailable
            if matched and isinstance(params.get("_retry_match"), dict):
                params["_retry_match"].update(matched)
            # An exact label acts on the live decision by design (it names
            # its target; tests: test_decision_false_refusals,
            # test_exact_labels_and_ids_keep_live_resolution). It must not
            # carry a choice made on the decision the agent was shown onto a
            # newer row that unread story has since led to (act("Yes") once
            # landed on a newer menu's Yes). The fence
            # asks whether the matched row is the occurrence the agent was
            # shown (the numbered acts' row rule), so an unrelated HUD row or
            # toast never refuses it;
            # unread means the live decision's lead-up. The last decision
            # shown survives the presentation being cleared (instance change,
            # lane takeover, CLI withholding); a label act made without
            # any read still resolves live.
            shown = shown_fence(ctx.client)
            if (isinstance(shown, dict) and isinstance(matched, dict)
                    and not shown_target_current(shown, state.get("decision"), matched)
                    and not _decision_prefix_delivered(ctx, state, story_only=True)):
                return refusal("unread_story",
                               "Did not act: unread story came before this option appeared. "
                               "Call {} before choosing.".format(tool_ref("wait")))
            operation_refusal = _control_operation_refusal(matched, call.operation, call.pre_state_result)
            if operation_refusal is not None:
                return operation_refusal
            call.expected_decision = state.get('decision')
            if matched and not exact_match and call.table.closed_sections:
                # An abbreviation presumes the reader saw the row; an exact
                # label or id names its target and keeps live resolution.
                from .presented_table import closed_section_refusal
                closed = call.table.closed_entry(row=matched)
                if closed is not None:
                    return closed_section_refusal(closed, repr(str(call.target).strip()))
            if matched and not exact_match:
                from .client import interaction_fingerprint
                expected = interaction_fingerprint(matched)
                previous = resolve_with_shown_choices(
                    resolve, str(call.target).strip(), call.table.interactions or [], [])
                same_decision = decision_still_valid(
                    DecisionRef.from_binding(call.table.decision), call.expected_decision)
                if same_decision and call.table.delivers(matched) is not None:
                    # The table's decision may hold rows the reader was not
                    # shown (a folded section, a sections reply's private
                    # read): an abbreviation needs its own row delivered.
                    same_decision = call.table.delivers(matched)
                # A stable selected row may survive unrelated surface changes,
                # but the earlier target must have meant that same visible row.
                same_shown_row = (previous.matched is not None
                    and interaction_fingerprint(previous.matched) == expected
                    and _shown_partial_target(call.table, matched)
                    and decision_still_valid(
                        DecisionRef.from_binding(call.table.decision, target=expected),
                        call.expected_decision, interactions=interactions))
                if not same_decision and not same_shown_row:
                    if (not call.table.decision and not call.table.controls
                            and not getattr(ctx.client, "last_shown_decision", None)):
                        # Nothing was shown to this caller yet, so nothing
                        # "changed": say what a partial label needs.
                        return refusal("unread_partial_label",
                                       "Did not act: {!r} is part of a label, and no state has "
                                       "been read yet to show which control it means. {} first, "
                                       "or send the full label.".format(
                                           str(call.target).strip(), tool_ref("state", verb="Read")))
                    change = _describe_decision_change(call.table.decision, call.expected_decision)
                    return refusal("stale_presented_surface",
                                   "Did not act: the displayed choices changed. Read state again.",
                                   stale_details={"change": change})
                call.expected_decision = call.table.decision
            if matched and not matched.get("_request_only"):
                from .client import interaction_fingerprint
                call.expected_interaction = interaction_fingerprint(matched)
            if matched and call.target_str == matched.get("id") and call.by != "label":
                # A supplied canonical id must not become its ambiguous label.
                call.target_is_interaction_id = True
            if matched and not call.target_is_interaction_id:
                # Interpret agent text once: the client and shim receive the
                # resolved row's identity. They match a string target as an
                # id (and request-only ids are display indexes) before any
                # label, so a label such as "1" must never be sent to be
                # matched a second time.
                identity = matched.get("id")
                label = str(matched.get("display_label") or "")
                if identity:
                    call.target_str = str(identity)
                    call.target_is_interaction_id = True
                elif (matched.get("_request_only") or not label or label.strip().isdigit()
                      or any(str(row.get("id")) == label.strip() for row in interactions)):
                    return refusal("label_identity_unavailable",
                                   "Did not act: that label's row has no stable identity yet. "
                                   "Read state again, then repeat the act.")
                else:
                    call.target_str = label
            if not matched:
                # The act is refused either way; a declared modal panel just
                # explains WHY the target is not on the surface, and that it
                # is one CLOSE away rather than gone.
                panel_refusal = _modal_overlay_hidden_label_refusal(
                    call.target_str, live, unresolved=True,
                )
                if panel_refusal is not None:
                    return panel_refusal
                picker = "menu" in (call.pre_data.get("_live_prompt_screens") or ())
                note = _open_panel_note(call.pre_state_result) if interactions and not picker else ""
                if note:
                    note += (" Use its controls, or close it ({}) first if the target is "
                             "outside it.".format(tool_ref("back")))
                guidance = " Call {} and act on a visible option.".format(tool_ref("state"))
                if not interactions:
                    guidance = " No controls are visible yet. {} to check again.".format(
                        tool_ref("wait", verb="call"))
                elif not note:
                    guidance = _available_navigation_hint(call, interactions) or guidance
                return refusal("target_not_visible",
                               "Did not act - target {!r} is not in the rendered "
                               "choices or controls.{}{}".format(call.target_str, note, guidance),
                               _target_not_visible_at_act=True)
            # Request-published rows are already included by decision_interactions.
            # Never forward unmatched text for a second independent resolution.
        except Exception:
            return refusal("act_state_unavailable",
                           "Did not act: the current control could not be verified. Read state and try again.")


    if call.expected_snapshot is not None:
        from .client import interaction_fingerprint
        interactions = call.pre_data.get("_interactions") or []
        selected = [it for it in interactions if
                    (it.get("index") == call.idx if call.is_numeric
                     else it.get("id") == call.target_str)]
        if len(selected) == 1:
            call.expected_interaction = interaction_fingerprint(selected[0])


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


def _numbered_buttons_beside(read: dict) -> bool:
    """True when numbered buttons are shown beside a text prompt, so a
    number may still name one of them."""
    try:
        return numbered_button_count(read.get("buttons"), read.get("_button_categories")) > 0
    except Exception:
        return True  # Unknown: leave the number to the normal binding.


def _bind_numeric_act_target(ctx: HandlerContext, call: _ActCall) -> dict | None:
    """Hold a still-numeric target to the list the caller actually saw.

    Past this point a raw number would be resolved against the shim's LIVE
    value map, so anything the rendered snapshot cannot account for refuses
    loudly instead. Returns a refusal, or None.
    """
    params = call.params
    # All targets go through the shim's unified interaction list
    # (choices + buttons merged, post-transform).  The shim act command
    # resolves by index, label, or ID.
    # Numeric contract: `act N` is a reply to the last rendered numbered
    # list — an index into what the format layer numbered in the pre-act
    # snapshot, nothing else.  By this point every rendered number that
    # maps to a BUTTON has been resolved to a concrete label/id above;
    # a still-numeric target is only ever forwarded to the shim as a
    # reply within the rendered CHOICE range.  Everything else refuses
    # loudly here instead of letting the shim resolve the raw number
    # against its live value_map / focus list (the dynamic value_map
    # scan is how a numeric act during pure narration clicked a
    # newly-sensitive nav button).  A missing snapshot (state fetch
    # failed) keeps the legacy fallthrough — never refuse on missing
    # telemetry.
    if call.is_numeric and call.idx is not None and isinstance(
            (call.pre_state_result or {}).get("_data"), dict):
        try:
            _rd = call.pre_state_result["_data"]
            _rd_pending = _rd.get("pending") or {}
            _choice_n = (
                pending_numbered_choice_count(_rd_pending)
                if _rd_pending.get("type") == "choice" else 0
            )
            _btn_n = numbered_button_count(
                _rd.get("buttons"), _rd.get("_button_categories"))
            _max_visible = _choice_n + _btn_n
        except Exception:
            _choice_n = _btn_n = _max_visible = None
        if _max_visible == 0:
            _read = call.pre_state_result
            if (_read.get("_state_unavailable") and type(_read.get("http_status")) is int
                    and _read["http_status"] > 0 and isinstance(_read.get("error"), str)):
                # The bridge answered the state read with a refusal or a
                # failure (403, 409, 5xx): that is why nothing is numbered,
                # not narration or an absent game.
                return refusal(_read.get("reason") or "state_read_failed",
                               "Did not act: " + _read["error"],
                               http_status=_read["http_status"])
            if _rd.get("unread_story"):
                return refusal("unread_story",
                               "Did not act: unread story comes first. Call {} before choosing.".format(tool_ref("wait")))
            if _rd.get("_state_unavailable"):
                # An outage was refused before this; what is left is a read
                # that returned no state (a rebound observation), which is not
                # "narration in progress" and not a reason to launch.
                return refusal("state_unavailable",
                               "Did not act: the game state could not be read. Read state and try again.")
            hidden = _rd.get("_hidden_menu")
            if isinstance(hidden, dict):
                return refusal("target_hidden_by_panel",
                               _hidden_behind_panel_refusal_text(
                               None, str(hidden.get("panel") or "the panel"),
                               game_menu=bool((_rd.get("_lifecycle") or {}).get("suspended_game_menu_pending"))),
                               _modal_overlay_hides_target=True)
            disabled_only = _disabled_options_state(call.pre_state_result)
            if disabled_only:
                # A menu shown entirely greyed out: no number can
                # answer it and waiting brings nothing; say so at once, in
                # the words wait and advance use there.
                return refusal("all_options_disabled",
                               "Did not act (target {}). {}".format(
                                   call.idx, _all_options_disabled_hint(disabled_only)))
            if call.operation == "act" and call.do_wait and call.read_request_id:
                recovered = _recover_numeric_act_during_autoadvance(
                    ctx,
                    call.pre_state_result,
                    call.pre_state_sig,
                    params,
                )
                if recovered is not None:
                    return recovered
            # Pure narration (or an unnumbered UI): there is no list the
            # number could be replying to.
            return _nothing_numbered_refusal(call.idx, _rd)
        if _max_visible is not None and call.idx > _max_visible:
            # Refuse numbers outside the controls presented to this client.
            return refusal("index_out_of_range",
                           "Index {} is out of range — {} option(s) available "
                           "(1-{}). Call {} to see the current options.".format(
                               call.idx, _max_visible, _max_visible, tool_ref("state")))
        if _choice_n is not None and call.idx > _choice_n:
            return refusal("numbered_control_unavailable",
                           "Numbered control is unavailable; read state again.",
                           _unmapped_numbered_button=True)
        if (
            call.is_numeric
            and call.read_request_id
            and call.pre_pending_id
            and call.read_request_id != call.pre_pending_id
        ):
            # Staleness binding: a numeric reply targets the numbered
            # choice list the caller last saw.  The pending request id
            # has changed since that render — the world moved on, and
            # index N of the NEW menu may be a completely different
            # choice.  The codebase treats a new request id as a new
            # decision point (drain_stale_pending_request), so this is
            # genuine drift, not a re-render.
            #
            # A changed id is NOT on its own a changed decision, and the
            # message below claims one.  An Echoes act in a test run was
            # refused on a menu whose rendered_choices and current_choices its
            # own stale_details showed to be character-for-character identical,
            # five labels in the same order; only the id had rotated.  The
            # refusal now needs a real surface difference as well, and stays
            # fail-closed: it refuses when the id changed AND the surface
            # changed, or when the surface cannot be read at all.
            #
            # The strongest available comparison wins.  When the caller's read
            # carried a full actionable snapshot, an identical one now means
            # nothing the numbering depends on moved -- interactions, the
            # other-button row, disabled state and action values included --
            # and a differing one means something did, even if the numbered
            # labels alone still match (a vanished KIT button renumbers
            # everything below it).  Explicit shim reissue provenance is a
            # strict subset of this and no longer needs its own arm.
            _same_actionable_surface = (
                call.read_actionable_snapshot is not None
                and call.read_actionable_snapshot
                == call.pre_actionable_snapshot
            )
            # With no snapshot to compare -- an older shim, or the CLI, which
            # persists neither snapshot nor choices across invocations -- the
            # numbered list is the whole readable surface.  An identical list
            # (same labels, same count, same order) is a re-registration: the
            # act binds against the CURRENT snapshot, so index N resolves
            # through the live menu's own value map and still reads as the
            # option the caller chose.  An empty list is unreadable, not
            # equal, and keeps the strict refusal.
            _same_visible_menu = (
                call.read_actionable_snapshot is None
                and _numbered_choices_unchanged(
                    call.read_choices, call.pre_state_result,
                )
            )
            if not (_same_actionable_surface or _same_visible_menu):
                return refusal("stale_numbered_surface",
                               "Did not act — the state changed since you last "
                               "looked (the numbered choices were replaced). Call "
                               "{} to see the current decision, then act again.".format(tool_ref("wait")),
                               stale_details={
                                   "rendered_request_id": call.read_request_id,
                                   "current_request_id": call.pre_pending_id,
                                   "rendered_choices": list(call.read_choices or []),
                                   "current_choices": list(
                                       ((call.pre_data.get("_pending_raw") or {}).get(
                                           "choices") or [])
                                   ),
                                   "rendered_snapshot_present": isinstance(
                                       call.read_actionable_snapshot, dict),
                                   "current_snapshot_present": isinstance(
                                       call.pre_actionable_snapshot, dict),
                               },
                               _stale_numeric_act=True)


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


def _private_state_read(ctx: HandlerContext, fmt: str):
    """A state read that delivers nothing to the reader.

    Like act's preflight it publishes no numbered table, and it records no
    screen body or screen as delivered (``_private_read``). Timeline
    boundaries it observes (a load, a rollback, a new instance) still take
    effect: they describe the game, not what the reader was shown.
    """
    # The client's own read caches (last request, choices, actionable
    # snapshot and presentation) are what was rendered to the reader; a
    # private read leaves them, while it still observes the game instance.
    try:
        with private_read(ctx.client):
            return handle_state(ctx, {"brief": False, "_suppress_details": True, "format": fmt,
                                      "_private_read": True})
    except Exception:
        return None


def handle_sections(ctx: HandlerContext, params: dict) -> dict:
    """sections(show=, open=, close=): a read of the current screen's sections.

    show lists a section's current rows with their screen numbers, which the
    next numeric act may use; open also makes later replies show it in
    full, close makes them fold it. Nothing is clicked. Names resolve against
    the screen a private state read shows now (sections.show_sections); only
    the rows the reply shows count as delivered.
    """
    from .format import presented_controls
    from .sections import section_arguments, show_sections
    requested, invalid = section_arguments(params)
    if invalid is not None:
        return refusal("invalid_arguments", invalid)
    if not requested:
        return refusal("invalid_arguments", "Name a section to show, open or close.")
    fmt = params.get("format", ctx.output_format)
    # Quiet replies omit NAVIGATION and INFO; a section asked for by name is
    # still on the screen, so the private read sees every section.
    fresh = _private_state_read(ctx, "text" if fmt == "quiet" else fmt)
    data = fresh.get("_data") if isinstance(fresh, dict) else None
    if not isinstance(data, dict) or fresh.get("error") or data.get("_state_unavailable"):
        return refusal("state_unavailable", "The screen could not be read; nothing was shown or changed.")
    if data.get("unread_story"):
        return refusal("unread_story",
                       "Unread story comes before this screen; nothing was shown or changed. "
                       "Call {} to read it first.".format(tool_ref("wait")))
    result = show_sections(ctx.client, fresh, requested, fmt)
    shown = result.pop("_sections_shown", None)
    unshown = result.pop("_sections_unshown", None) or []
    if shown:
        table = sections_table(ctx, fresh, shown, unshown)
        result["_sections_table"] = table
        numbers = {number for values in shown.values() for number in values}
        if table is None:
            # The rows keep their numbers as text shows them, but no table
            # grants them: say what does. The next screen reply lists these
            # sections in full once, so that read grants them.
            from .sections import _section_game, section_view
            section_view(ctx.client)["reveal"].setdefault(_section_game(ctx.client), {}).update(
                {cat: True for cat in shown})
            if numbers:
                result["binding_guidance"] = UNBOUND_NUMBERS_GUIDANCE.format(tool_ref("state", verb="Read"))
        else:
            result["controls"] = [row for row in presented_controls(data, fresh)
                                  if row.get("section") == "buttons" and row.get("number") in numbers]
    return result


def _unread_story_ahead(ctx: HandlerContext, raw: dict) -> bool:
    """Story the reader has not been delivered is waiting: any unread row
    shown in story order, or a decision whose lead-up was not delivered,
    or unread rows this read no longer holds (a capped read or a trimmed
    transcript): the stream reports them first, menu or not."""
    if not _decision_prefix_delivered(ctx, raw):
        return True
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is not int:
        return False
    unread_gap = getattr(ctx.client, "unread_transcript_gap", None)
    if callable(unread_gap) and unread_gap(raw)[0]:
        return True
    held = list(getattr(ctx.client, "_prefetched_events", ()) or ())
    unread = [e for e in raw.get("transcript", ())
              if isinstance(e, dict) and int(e.get("_seq", 0) or 0) > cursor
              and not e.get("restored_snapshot")
              and not _story_row_delivered(ctx, e, raw.get("reset_generation"))]
    return any(isinstance(e, dict) and row_shown_in_story_order(e) for e in held + unread)


def handle_info(ctx: HandlerContext, params: dict) -> dict:
    """info(node=None): the game's read-only information, as blocks.

    One state read that delivers and records nothing: the client's read
    caches stay as they were (as for the sections tool's private read), no
    numbered table is published, no fold preference changes. While story
    the reader has not been delivered waits, it refuses: the stats would
    run ahead of the story that changes them.
    """
    from .format import run_info
    from .info import build_info_tree, info_arguments, render_info
    node, invalid = info_arguments(params)
    if invalid is not None:
        return refusal("invalid_arguments", invalid)
    fmt = params.get("format", ctx.output_format)
    with private_read(ctx.client):
        raw, refused = _read_raw_state(ctx, 3.0)
    if refused is not None:
        return refused
    if not isinstance(raw, dict) or not raw:
        return refusal("state_unavailable", "The game could not be read; nothing was shown.")
    if raw.get("reservation_ended") or raw.get("status") == "ended":
        return refusal("info_unavailable", "The game has ended; there is no game information to show.")
    run = run_info(raw)
    if run is None:
        if raw.get("status") == "starting":
            return refusal("info_unavailable", "Game information becomes available once play begins.")
        return refusal("info_unavailable",
                       "There is no game information at the title screen; start or load a game first.")
    if _unread_story_ahead(ctx, raw):
        return refusal("unread_story", "Unread story comes first; {} to read it.".format(
            tool_ref("wait", verb="call")))
    return render_info(build_info_tree(run), node, "json" if fmt in ("json", "debug") else "text")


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
    "text", "screen_text", "story", "unread_story", "overlay_note",
    "command_results", "command_result_note", "delivery_gaps", "delivery_note",
    "control_notice", "closure_note",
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
        nonce = result.get("action_nonce")
        numbers = getattr(ctx.client, "_action_numbers_by_nonce", None)
        if (numbers is not None and result.get("presented_number") and not result.get("deduplicated")
                and nonce in ctx.client._active_action_nonces):
            numbers[nonce] = result["presented_number"]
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


_INPUT_OUTCOME_GUIDANCE = {
    "input_outcome_unknown": ("The input's outcome could not be confirmed. Repeat the same text "
                              "to resume it; do not type different text until state shows the prompt again."),
    "input_outcome_unverified": ("The prompt ended, but the game's accepted value could not be verified "
                                 "as this text. Read state before typing again."),
    "input_outcome_mismatch": ("The bridge reported a different input request than the one typed into. "
                               "Read state before typing again."),
    "input_confirmation_pending": ("Input is not yet natively confirmed. Repeat the same text to resume it; "
                                   "do not type different text."),
}


def _with_input_guidance(result: dict) -> dict:
    """Text-mode agents see the error and warning lines: give every unsettled
    input a next step, with the request_id that the guidance refers to."""
    if not isinstance(result, dict) or result.get("success") is True or result.get("error"):
        return result
    request_id = result.get("request_id")
    suffix = " (request_id {})".format(request_id) if request_id else ""
    guidance = _INPUT_OUTCOME_GUIDANCE.get(result.get("reason"))
    # The renderer prints `message` only for an accepted pending input; any
    # other unsettled result needs the guidance on its warning line.
    message_shown = bool(result.get("message")) and bool(
        result.get("input_pending") and result.get("accepted"))
    if guidance and not message_shown and not result.get("warning"):
        result["warning"] = guidance + suffix
    elif (result.get("reason") == "input_resolved_by_user" and result.get("message")
          and not result.get("warning")):
        # Otherwise the agent reads only "resolved": say a person typed the value.
        result["warning"] = result["message"]
    message = result.get("message")
    if (suffix and isinstance(message, str) and str(request_id) not in message
            and not result.get("warning")  # a warning already carries the guidance shown
            and (result.get("input_pending") or result.get("reason") in _INPUT_OUTCOME_GUIDANCE)):
        result["message"] = message + suffix
    return result


def _input_prompt_preflight(ctx: HandlerContext, deadline: Any) -> tuple[bool, str | None]:
    """(withheld, seen_id) for the live prompt.

    ``withheld``: a prompt is live, but the story leading to it is not
    delivered yet. ``seen_id``: the text prompt this check passed, so the
    text goes to that prompt and never to one that replaced it meanwhile.
    """
    timeout = 3.0
    if isinstance(deadline, (int, float)):
        timeout = max(0.0, min(timeout, deadline - time.monotonic()))
    try:
        with private_read(ctx.client):
            raw = _call_with_timeout(ctx.client.state, timeout)
    except Exception:
        return False, None  # The input call reads the prompt itself and reports.
    if not isinstance(raw, dict) or not isinstance(raw.get("pending_request"), dict):
        return False, None
    pending = raw["pending_request"]
    seen_id = pending.get("id") if pending.get("type") == "input_request" else None
    return (not _decision_prefix_delivered(ctx, raw),
            seen_id if isinstance(seen_id, str) and seen_id else None)


def handle_input_text(ctx: HandlerContext, params: dict) -> dict:
    """Type text for an input prompt."""
    invalid = _timeout_argument_error(params)
    if invalid is not None:
        return invalid
    text = params.get("text")
    if text is None:
        return refusal("invalid_arguments", "Missing 'text' parameter")
    # Omitting request_id is how a caller answers the current prompt; a
    # supplied but blank one is a retry that names no input, so it must
    # not fall through to whichever prompt is live now.
    request_id = params.get("request_id")
    request_id = str(request_id).strip() if request_id is not None else None
    if request_id == "":
        return refusal(
            "invalid_arguments",
            "request_id is blank. Omit request_id to answer the current prompt; "
            "pass it only to retry a pending input with the request_id that input returned.")
    do_wait = _coerce_bool(params.get("wait"), True)
    transport_deadline = params.get("_transport_deadline")
    end = _reply_deadline(params)
    if end is not None:
        transport_deadline = min(end, transport_deadline) if transport_deadline is not None else end
    withheld, seen_request_id = (_input_prompt_preflight(ctx, transport_deadline)
                                 if request_id is None else (False, None))
    if withheld:
        # The current prompt is the one state() shows; while its lead-up is
        # unread, state withholds it, so typing must not answer it either.
        return refusal("unread_story",
                       "Did not type: unread story comes first. Call {} before answering.".format(
                           tool_ref("wait")))
    hook_payload = {"text": text, "wait": do_wait}
    if isinstance(transport_deadline, (int, float)):
        hook_payload["_transport_deadline"] = transport_deadline
    if ctx.hooks.before_action:
        ctx.hooks.before_action("input_text", hook_payload)
    if (
        isinstance(transport_deadline, (int, float))
        and time.monotonic() >= transport_deadline
    ):
        return _transport_timeout_before_submission()
    input_method = ctx.client.input_text
    try:
        input_parameters = inspect.signature(input_method).parameters
        supports_deadline = "deadline" in input_parameters
    except (TypeError, ValueError):
        input_parameters = {}
        supports_deadline = True
    input_kwargs: dict[str, Any] = {}
    if supports_deadline and isinstance(transport_deadline, (int, float)):
        input_kwargs["deadline"] = transport_deadline
    if request_id:
        input_kwargs["request_id"] = request_id
    if request_id is None and "expected_request_id" in input_parameters:
        # An empty expectation allows an existing pinned continuation to be
        # observed, but cannot authorize a fresh submission after a failed read.
        input_kwargs["expected_request_id"] = seen_request_id or ""
    if "wait" in input_parameters:
        # Native confirmation is distinct from reading subsequent story.
        input_kwargs["wait"] = do_wait or params.get("_confirm_input") is True
    if "timeout" in input_parameters:
        input_kwargs["timeout"] = 5.0
    if "timeout" in input_parameters and params.get("timeout") is not None:
        input_kwargs["timeout"] = max(0.0, float(params["timeout"]))
    # Both submission and the adapter hook can prefetch the successor's
    # story and advance the cursor before the internal wait begins.
    capture = getattr(ctx.client, "screen_decision_boundary", None)
    boundary = capture() if do_wait and callable(capture) else None
    result = _with_input_guidance(input_method(text, **input_kwargs))
    native_confirmed = result.get("confirmed") is True and _result_succeeded(result)
    fresh_outcome = native_confirmed and not result.get("_input_outcome_replayed")
    if (fresh_outcome and _input_resolved_by_agent(result)
            and not result.get("masked") and not result.get("ended_while_typing")):
        with private_read(ctx.client):
            _run_after_input_text_hook(
                ctx, result, result.get("value", text), deadline=transport_deadline)
    if do_wait and fresh_outcome and "wait" not in result:
        wait_params: dict[str, Any] = {
            "format": params.get("format", ctx.output_format),
            "_min_wait": 5.0,
            "_after_input": True,
            "_answered_requests": (result.get("request_id"),),
            "timeout": STORY_CAP_SECONDS,
        }
        if params.get("timeout") is not None:
            wait_params["timeout"] = params["timeout"]
        if isinstance(transport_deadline, (int, float)):
            wait_params["_result_deadline"] = transport_deadline
        if boundary is not None:
            wait_params["_input_boundary"] = boundary
        wait_result = handle_wait(ctx, wait_params)
        idle_after_input = wait_result.pop("_input_idle", False)
        result["wait"] = wait_result
        _clear_input_confirm_alarm_after_progress(result, wait_result)
        _merge_newer_render(result, wait_result, keep_story=False)
        if (wait_result.get("_outage_reported")
                or wait_result.get("transaction_state") == "read_unavailable"
                or wait_result.get("reason") == "bridge_unavailable"):
            # The input already succeeded. Only the subsequent read failed.
            detail = ("The bridge denied access. Restore access first. "
                      if wait_result.get("reason") == "access_denied" else
                      "The bridge could not finish reading the story. ")
            note = "Input confirmed. Do not resend it. {}{} to continue reading.".format(
                detail, tool_ref("wait", verb="Call"))
            result["warning"] = " ".join(filter(None, (result.get("warning"), note)))
            result["_outage_reported"] = True
        elif not wait_result.get("_interrupted"):
            if (_input_resolved_by_agent(result)
                    and not result.get("auto_confirm_unconfirmed") and not result.get("auto_confirm_error")
                    and (idle_after_input or not wait_reached_stop(wait_result))
                    and not _consumed_delivery(wait_result)):
                # The empty follow-up replaced the prompt's status. Keep its
                # confirmed receipt even when the caller's read budget expired.
                if result.get("input_nonce"):
                    result["status"] = "resolved"
                if not result.get("warning") and not result.get("pacing_guidance"):
                    note_wait_again(result, act_story_handback_hint())
            _mark_story_only_act_result_continues(result)
            if wait_result.get("_ended_by"):
                result["_ended_by"] = wait_result["_ended_by"]
    return result


_HOOK_RECEIPT_KEYS = ("command", "nonce", "success", "error", "reason", "transaction_state",
                      "execution_applied", "click_executed", "handled", "auto_confirm_skipped",
                      "pending", "execution_pending", "acceptance_unknown", "outcome_unconfirmed")


def _public_hook_receipt(row: object) -> dict | None:
    if not isinstance(row, dict):
        return None
    return {key: row[key] for key in _HOOK_RECEIPT_KEYS if key in row}


def _late_hook_receipt(result: dict, rows: object) -> dict | None:
    """The last settled later receipt of this same hook (its nonce), if any.

    Settled means a clean success, or a failure with nothing left open.
    """
    settled = None
    for row in rows or ():
        if not isinstance(row, dict) or row.get("outcome_unconfirmed"):
            continue
        if not _is_own_hook_row(result, row):
            continue
        open_ = any(row.get(key) is True for key in ("pending", "execution_pending", "acceptance_unknown"))
        if row.get("success") is True or (row.get("success") is False and not open_):
            settled = row
    return settled


def _clear_input_confirm_alarm_after_progress(result: dict, wait_result: object) -> None:
    """Separate the input's outcome from its confirmation hook's once the story moved on.

    The game already returned the typed value (native confirmation); the hook
    only drives an adapter's own confirm step. A story menu with a selectable
    option, its screen-button form (topics), or a different input request
    cannot be up while that input or its confirm screen still waits, so the
    input took. That says nothing about the hook: a failed or
    still-open hook may have had effects, so it stays reported, worded as the
    hook's own outcome instead of the input's (both alarms sat above the
    next menu). Only the same hook's later clean success clears it.
    """
    if not (result.get("auto_confirm_unconfirmed") or result.get("auto_confirm_error")):
        return
    if not isinstance(wait_result, dict) or wait_result.get("error"):
        return
    # A text-format wait renders "pending" as text; the structured decision
    # stays in "_data" (the rule never fired for MCP agents).
    data = wait_result.get("_data")
    data = data if isinstance(data, dict) else wait_result
    pending = data.get("pending")
    progressed = (isinstance(pending, dict) and pending.get("type") == "choice"
            and any(isinstance(row, dict) and not row.get("caption") and not row.get("disabled")
                    and row.get("enabled", True) is not False
                    for row in pending.get("choices") or ()))
    # A dialogue decision drawn as screen buttons (Roadwarden TOPICS) is the
    # same evidence as a menu (the rule missed it).
    buttons = data.get("buttons")
    progressed = progressed or any(
        _is_story_decision_button(btn) for btn in (buttons if isinstance(buttons, list) else ()))
    # A new input request (Roadwarden's spider fight: "fire", an auto-taken reply,
    # then "What do you try to do?" again) means the game read the earlier
    # answer. Story rows cannot prove that: the wait may drain the typed
    # prompt's own lead-up late. The request identity can.
    typed_request = result.get("request_id")
    progressed = progressed or (
        isinstance(pending, dict) and pending.get("type") == "input"
        and bool(typed_request) and bool(pending.get("id")) and pending.get("id") != typed_request)
    if not progressed:
        return
    receipt = _public_hook_receipt(result.get("_after_input_text"))
    if receipt is not None:
        result["auto_confirm_receipt"] = receipt
    late = (_late_hook_receipt(result, wait_result.get("command_results"))
            if result.get("auto_confirm_unconfirmed") else None)
    if late is not None:
        result["auto_confirm_late_receipt"] = _public_hook_receipt(late)
    if late is None or late.get("success") is not True:
        # Still open, or the same hook reported a failure later.
        result["auto_confirm_after_progress"] = True
        return
    result["auto_confirm_superseded"] = "unconfirmed"
    for key in ("auto_confirm_unconfirmed", "auto_confirm_message"):
        result.pop(key, None)
    result["_auto_confirm_skipped"] = result["auto_confirm_skipped"] = "input_progressed"


_INPUT_HOOK_TEXTS_KEPT = 16


def _remember_input_hook_text(ctx: HandlerContext, nonce: str, text: object) -> None:
    """Keep the typed text a confirmation hook ran for, so its late row can name it.

    Masked inputs never run the hook, so nothing secret is kept. A
    process-local CLI context forgets it, and the row stays generic.
    """
    kept = getattr(ctx, "_input_hook_texts", None)
    if not isinstance(kept, dict):
        return
    kept[nonce] = str(text)
    while len(kept) > _INPUT_HOOK_TEXTS_KEPT:
        kept.pop(next(iter(kept)))


def _name_input_hook_rows(ctx: HandlerContext, data: dict) -> None:
    kept = getattr(ctx, "_input_hook_texts", None) or {}
    for row in data.get("command_results") or ():
        if (isinstance(row, dict) and row.get("command") == "after_input_text"
                and row.get("nonce") in kept):
            row["_input_text"] = kept[row["nonce"]]


def _run_after_input_text_hook(
    ctx: HandlerContext,
    result: dict,
    text: object,
    *,
    deadline: float | None = None,
) -> None:
    """Run a game-mod post-input hook when the shim advertises one."""
    if result.get("masked"):
        return  # Adapter command arguments are observable and may be logged.
    command_name = "after_input_text"
    remaining = deadline - time.monotonic() if deadline is not None else 3.0
    if remaining <= 0:
        return
    try:
        raw = _call_with_timeout(ctx.client.state, min(3.0, remaining)) or {}
    except Exception:
        raw = {}
    custom_commands = raw.get("custom_commands")
    if custom_commands is None:
        game_state = raw.get("game_state")
        if isinstance(game_state, dict):
            custom_commands = game_state.get("custom_commands")
    if (
        isinstance(custom_commands, list)
        and command_name not in custom_commands
    ):
        return
    stop_at = time.monotonic() + 5.0
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    hook_result: dict | None = None
    hook_attempt = 0

    def unconfirmed(receipt):
        return any(receipt.get(key) is True for key in (
            "pending", "execution_pending", "acceptance_unknown", "mutation_may_have_applied",
        )) or receipt.get("transaction_state") in {"accepted", "acceptance_unknown", "executing"}

    def input_progressed(state):
        pending = state.get("pending_request") or {}
        if (isinstance(pending, dict)
                and pending.get("type") == "choice_request") or state.get("status") == "ended":
            return True
        # A dialogue decision drawn as screen buttons (Roadwarden TOPICS) that
        # nothing modal covers: no confirm screen can still be coming (an
        # answer followed by narration kept the hook probing for 5 s).
        game_state = state.get("game_state")
        game_state = game_state if isinstance(game_state, dict) else state
        if game_state.get("modal_screens"):
            return False
        return any(isinstance(btn, dict) and not btn.get("is_disabled") and _is_story_decision_button(btn)
                   for btn in game_state.get("screen_buttons") or ())

    while time.monotonic() < stop_at:
        hook_nonce = ("input-hook-{}-{}".format(result["input_nonce"], hook_attempt)
                      if result.get("input_nonce") else None)
        if hook_nonce:
            _remember_input_hook_text(ctx, hook_nonce, text)
        try:
            candidate = _run_transport_bounded_command(
                ctx,
                command_name,
                {"_transport_deadline": stop_at},
                _fresh_nonce=hook_nonce,
                text=str(text),
            )
        except Exception as exc:
            candidate = {"success": False, "acceptance_unknown": True, "error": str(exc)}
        # A proved no-op remains the last result if a later readiness probe
        # was never submitted. An accepted/unknown probe must stay visible.
        if (isinstance(candidate, dict)
                and candidate.get("reason") == "transport_timeout_before_submission"
                and not unconfirmed(candidate)
                and hook_result and hook_result.get("success") is True
                and hook_result.get("auto_confirm_skipped") == "no_confirm_screen"):
            break
        hook_result = candidate
        if not isinstance(hook_result, dict):
            hook_result = {}
        if (unconfirmed(hook_result) or hook_result.get("success") is not True
                or hook_result.get("auto_confirm_skipped") != "no_confirm_screen"):
            break
        if input_progressed(raw):
            hook_result = dict(hook_result, auto_confirm_skipped="input_progressed")
            break
        # A native no-op receipt permits the next bounded readiness probe.
        hook_attempt += 1
        if not hasattr(ctx.client, "poll"):
            break
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            break
        try:
            poll_preserving_events(
                ctx.client,
                timeout=min(0.2, remaining),
            )
            remaining = stop_at - time.monotonic()
            if remaining > 0:
                raw = _call_with_timeout(ctx.client.state, min(0.2, remaining)) or {}
                if input_progressed(raw):
                    hook_result = dict(hook_result, auto_confirm_skipped="input_progressed")
                    break
        except Exception:
            break
    result["_after_input_text"] = hook_result
    if hook_result is None:
        return
    if unconfirmed(hook_result):
        result["auto_confirm_unconfirmed"] = True
        result["auto_confirm_message"] = (
            "Input confirmation has not been observed. Inspect the current state; "
            "do not repeat the input.")
        if hook_result.get("command_nonce"):
            result["auto_confirm_nonce"] = hook_result["command_nonce"]
        return
    if hook_result.get("click_executed") is True and hook_result.get("success") is True:
        # Paired API6 adapters defer this command until its own located click
        # completes. A scheduling acknowledgement is handled as unconfirmed.
        result["auto_confirmed"] = True
        result["auto_confirm_nonce"] = hook_result.get("nonce")
        _settle_after_input_text_hook_action(ctx, deadline=deadline)
        return
    skipped = hook_result.get("auto_confirm_skipped")
    if skipped and hook_result.get("success") is True:
        result["_auto_confirm_skipped"] = skipped
        result["auto_confirm_skipped"] = skipped
        return
    if not hook_result.get("success", hook_result.get("ok")):
        error = str(hook_result.get("error") or "")
        # A shim without this adapter command. Exact prose for older shims
        # that send no reason: "unknown command failure" is a failed handler.
        if (hook_result.get("reason") == "unknown_command"
                or (hook_result.get("reason") is None
                    and error.strip().lower() == "unknown command")):
            result.pop("_after_input_text", None)
            return
        # The hook finds no confirm control once the game has already taken
        # the input. If that input is no longer pending, nothing failed: the
        # story moved on (Roadwarden reported "failed ... do not repeat"
        # beside the next scene).
        try:
            remaining = (deadline - time.monotonic()) if deadline is not None else 1.0
            latest = (_call_with_timeout(ctx.client.state, min(1.0, remaining)) or {}) if remaining > 0 else {}
        except Exception:
            latest = {}
        pending = latest.get("pending_request") if isinstance(latest, dict) else None
        status = latest.get("status") if isinstance(latest, dict) else None
        input_gone = (isinstance(status, str) and status not in ("", "blocked_on_input", "unknown")
                      and not (isinstance(pending, dict)
                               and pending.get("type") in ("input", "input_request")))
        # Only a proven no-op qualifies: the hook found no confirm control and
        # queued nothing. Any other failure, or one with effects applied,
        # stays visible.
        noop = (hook_result.get("reason") == "confirmation_unavailable"
                and hook_result.get("execution_applied") is not True
                and not hook_result.get("click_executed"))
        if noop and (input_gone or (isinstance(latest, dict) and latest and input_progressed(latest))):
            result["_auto_confirm_skipped"] = "input_progressed"
            result["auto_confirm_skipped"] = "input_progressed"
            return
        result["_after_input_text_error"] = (
            error or "after_input_text hook failed"
        )
        result["auto_confirm_error"] = (
            "The input confirmation hook failed. Inspect the current state and "
            "use its visible confirm control if needed. Do not repeat the input.")
        if hook_result.get("reason"):
            result["auto_confirm_reason"] = hook_result["reason"]
        if "execution_applied" in hook_result:
            result["auto_confirm_execution_applied"] = hook_result["execution_applied"]
            result["auto_confirm_retry_safe"] = False


def _settle_after_input_text_hook_action(
    ctx: HandlerContext, *, deadline: float | None = None,
) -> None:
    """Give queued mod actions one interaction cycle before follow-up wait."""
    if not hasattr(ctx.client, "poll"):
        return
    stop_at = time.monotonic() + 1.2
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    while time.monotonic() < stop_at:
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return
        try:
            raw = _call_with_timeout(
                ctx.client.state, min(3.0, remaining)) or {}
        except Exception:
            raw = {}
        pending = raw.get("pending_request") or {}
        if pending.get("type") in ("choice_request", "choices", "input_request"):
            _preserve_late_post_input_events(ctx, deadline=deadline)
            return
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return
        try:
            poll_preserving_events(
                ctx.client,
                timeout=min(0.2, remaining),
            )
        except Exception:
            return


def _preserve_late_post_input_events(
    ctx: HandlerContext, *, deadline: float | None = None,
) -> None:
    """Roadwarden can push input-answer narration after the next prompt.

    Native input confirmation can precede answer narration, so the next
    wait() must still see any answer narration that arrives just after the
    confirm action exposes a fresh choice_request.
    """
    story_types = {"narration", "dialogue", "auto_skipped"}
    prefetched = getattr(ctx.client, "_prefetched_events", []) or []
    if any(event.get("type") in story_types for event in prefetched):
        return
    stop_at = time.monotonic() + 1.0
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    while time.monotonic() < stop_at:
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return
        try:
            events = poll_preserving_events(
                ctx.client,
                timeout=min(0.2, remaining),
            )
        except Exception:
            return
        if any(event.get("type") in story_types for event in events or []):
            return


def handle_screenshot(ctx: HandlerContext, params: dict) -> dict:
    """Take a screenshot of the current game screen."""
    timeout = 10.0
    for key in ("_result_deadline", "_transport_deadline"):
        deadline = params.get(key)
        if isinstance(deadline, (int, float)):
            timeout = min(timeout, max(0.0, deadline - time.monotonic()))
    if timeout <= 0:
        return refusal("screenshot_deadline_expired", "No screenshot: the call's time budget expired.")
    img = (_call_with_timeout(ctx.client.screenshot, timeout) if params.get("marks", True)
           else ctx.client.screenshot(timeout=timeout, marks=False))
    if not img:
        # Name the cause, as the CLI does: bridge down, paused
        # delivery, a busy reservation or a failed capture in the game.
        failure = getattr(ctx.client, "last_screenshot_failure", None)
        failure = failure if isinstance(failure, dict) else {}
        if failure.get("reason") == "bridge_unavailable":
            return _bridge_unavailable_reply()
        error = failure.get("error")
        reason = failure.get("reason") or "screenshot_unavailable"
        message = ("No screenshot: {}".format(error) if isinstance(error, str) and error
                   else "No screenshot available")
        if failure.get("sent"):
            # The capture was requested; only its frame is missing.
            return {"ok": False, "success": False, "reason": reason, "error": message}
        return refusal(reason, message)
    if ctx.hooks.format_screenshot:
        img = ctx.hooks.format_screenshot(img)
    return {"screenshot_base64": img}


def _bridge_unavailable_reply(**fields):
    """The one refusal for a bridge that did not answer (R1-1).

    Every tool returns it, whatever it was about to read or send; the public
    boundary (``handle_tool``) words its recovery for the session's tools.
    """
    from .action_outcome import bridge_outage_refusal
    return bridge_outage_refusal(**fields)


def _unclaimed_reservation_result(client):
    error = unclaimed_reservation_error(client)
    return dict(error, ok=False, text=error["error"],
                _data={"status": "starting", "error": error["error"]})


def _read_raw_state(ctx: HandlerContext, timeout: float):
    """One /state read: ``(raw, None)``, or ``(None, reply)`` with the reply
    every reader of the state gives when the read was refused (reservation
    pending, ended or not authorized, bridge unreachable, a read error).
    A falsy ``raw`` with no reply means nobody answered."""
    raw = _call_with_timeout(ctx.client.state, timeout)
    refused = getattr(ctx.client, "last_http_status", None)
    if (not raw and refused == 409
            and getattr(ctx.client, "last_http_error", None) == "reservation_not_claimed"):
        return None, dict(_unclaimed_reservation_result(ctx.client), _state_unavailable=True)
    if not raw and refused in (401, 403, 410):
        ended = refused == 410
        message = ("This reservation has ended; use its owner session for cleanup." if ended else
                   "This session is not authorized for the reservation. Provision the correct session.")
        return None, {"ok": False, "error": message, "text": message,
                      "reason": "reservation_ended" if ended else "access_denied", "http_status": refused,
                      "_state_unavailable": True, "_data": {"status": "unavailable", "error": message}}
    read_error = getattr(ctx.client, "state_error", None)
    if not raw and isinstance(read_error, dict):
        if read_error.get("http_status") == 0:
            return None, _bridge_unavailable_reply(
                _state_unavailable=True, _data={"status": "unavailable", "_state_unavailable": True},
                detail=read_error.get("error"))
        return None, dict(read_error, text=read_error.get("message") or read_error["error"],
                          _state_unavailable=True, _data={"status": "unavailable",
                              "error": read_error["error"], "_state_unavailable": True})
    return raw, None


def handle_state(ctx: HandlerContext, params: dict) -> dict:
    """Check the current game state."""
    brief = params.get("brief", True)
    deadline = params.get("_result_deadline")
    state_timeout = 3.0
    if isinstance(deadline, (int, float)):
        state_timeout = max(0.0, min(3.0, deadline - time.monotonic()))
    raw, refused_reply = _read_raw_state(ctx, state_timeout)
    if refused_reply is not None:
        return refused_reply
    # A falsy read means nobody answered (bridge down, or no game bound).
    # Remember that: an empty state and "no state" render the same, but
    # an act must not blame "narration in progress" for a dead bridge.
    state_unavailable = not raw
    transcript = raw.get("transcript") if isinstance(raw, dict) else None
    (
        preserve_action_nonce,
        preserve_action_nonces,
        preserve_action_id,
    ) = _timeline_boundary_action_owners(ctx, transcript)
    _observe_timeline_boundaries(
        ctx,
        transcript,
        observed_state=raw,
        preserve_action_nonce=preserve_action_nonce,
        preserve_action_nonces=preserve_action_nonces,
        preserve_action_id=preserve_action_id,
    )

    # The state read carries its screen together with the decision binding;
    # controls are rendered and bound from that one snapshot. A later screen
    # read only adds title-page text, and only when the page still matches.
    screen = raw.get("screen") if isinstance(raw, dict) else None

    # Use the same canonical decision builder as wait(). A state render can be
    # promoted into an act result; if it exposes a numbered successor menu it
    # must carry that menu's exact actionable fingerprint, not merely labels.
    data = _build_decision_state_data(raw)
    if data.get("_text_follows") and transcript:
        # A question can arrive after the marked frame without a redraw.
        # Observe the same snapshot as wait, without consuming its story.
        hold = getattr(ctx.client, "text_follows_hold", None)
        if callable(hold):
            hold(raw.get("game_state"), transcript)
    page_texts = _main_menu_page_texts(
        ctx, screen, deadline, raw.get("game_state") if isinstance(raw, dict) else None)
    if page_texts:
        # Main-menu pages have no story stream: show the whole page, not
        # only the lines that changed since the last scrape.
        data["_screen_texts"] = page_texts
        data.pop("_screen_text_owners", None)
    if state_unavailable:
        data["_state_unavailable"] = True

    if ctx.hooks.after_state:
        data = ctx.hooks.after_state(data)

    if not params.get("_bound_act_preflight"):
        # State is an observation, not an event drain. Preserve unread story
        # for wait() and withhold the later decision until its question has
        # actually reached the caller, just as the wait composition does.
        _withhold_unread_decision(ctx, raw, data)
    elif not _decision_prefix_delivered(ctx, raw):
        # A bound act keeps the controls, but a control that moved while
        # unread story arrived is never followed (sameness 'seen').
        data["_prefix_unread"] = True

    fmt = params.get("format", ctx.output_format)
    out = format_state_text(
        data,
        verbose=not brief,
        fmt=fmt,
        include_details=not params.get("_suppress_details", False),
        anomalies=ctx.anomaly_visibility,
    )
    out["_data"] = data
    if _rendered_text_follows(ctx.client, out) and not data.get("unread_story"):
        note_wait_again(out, "This screen's text is still arriving. Call {} to read it.".format(tool_ref("wait")))
    elif data.get("_ended_choice_request_id") and not data.get("unread_story"):
        note_wait_again(out, "The previous menu has ended. Call {} for the game's next screen.".format(tool_ref("wait")))
    if out.get("stream_closed"):
        # State is a snapshot. Only suggest a drain if it still owes lines.
        if _closing_lines_unread(ctx, raw):
            out["closure_note"] = _closure_note(ctx, unread=True)
        else:
            out["text"] = _session_ended_text(data.get("process"))
    if not params.get("_private_read"):
        _remember_delivered_actionable_screen(ctx, out, screen)
        publish(ctx, out, kind="read")
    if (data.get("_restoration") or {}).get("restore_id") and not data["_restoration"].get("ready"):
        # Only while the restored frame is pending; a ready one is the screen.
        out["restoration"] = data["_restoration"]
        out["warning"] = "Load applied; waiting for the restored frame before exposing controls."
    _surface_transport_suspension(out, raw.get("transport") if isinstance(raw, dict) else None)
    return out


_TRANSCRIPT_RETENTION_LIMIT = 2000


def _transcript_event_cursor(event: dict) -> str:
    """Stable opaque cursor for one retained transcript event."""
    if event.get("_post_render_items"):
        # The bridge records the rendered menu on the stored row later; hash
        # the row as it was first served so earlier cursors stay valid.
        original = {key: value for key, value in event.items()
                    if key not in ("_post_render_items", "_pre_render_full_items", "_pre_render_had_items",
                                   "full_items")}
        if event.get("_pre_render_had_items"):
            original["full_items"] = event.get("_pre_render_full_items")
        event = original
    payload = json.dumps(
        event, sort_keys=True, ensure_ascii=False, default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _rendered_transcript_entries(
    events: list[dict],
    *, colour: bool = False, quiet: bool = False, verbose: bool = False,
) -> list[tuple[int, str, str]]:
    entries = []
    contributor_snapshots: dict[str, list[str]] = {}
    contributor_keys: dict[str, str] = {}
    retained_contributors: set[str] = set()
    aggregate_key: tuple[str, ...] = ()
    aggregate_snapshot: list[str] = []
    overlay_schema_mode = ""
    overlay_baseline: list[str] = []
    for index, event in enumerate(events):
        rendered_event = event
        if event.get("type") == "choice_request":
            request_choices = [
                str(choice.get("label", choice.get("text", "")))
                if isinstance(choice, dict) else str(choice)
                for choice in (event.get("choices") or [])
            ]
            # Augmentation runs before Ren'Py renders the choice screen. A
            # following game_state with the same enabled choices is the
            # authoritative visibility pass for disabled/caption rows.
            for later in events[index + 1:]:
                later_type = later.get("type")
                if later_type in {
                    "choice_request", "input_request", "choice_resolved", "choice_withdrawn",
                    "input_resolved",
                    "request_resolved", "game_started", "game_resumed",
                }:
                    break
                if later_type != "game_state":
                    continue
                state_choices = [
                    str(choice) for choice in later.get("choices") or []
                ]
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
        if (
            event.get("type") == "screen_content"
            and event.get("passive_overlay_snapshot")
        ):
            generations = event.get("overlay_generations") or {}
            if not isinstance(generations, dict):
                generations = {}
            raw_by_screen = event.get("overlay_texts_by_screen")
            contributors = event.get("overlay_screens") or []
            rows = _passive_overlay_rows(event)
            if not rows and not contributors and not isinstance(raw_by_screen, dict):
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
                    contributor_snapshots = {
                        tag: list(panel) for tag, panel in groups}
                    contributor_keys = {
                        tag: (
                            "{}@{}".format(tag, generations[tag])
                            if tag in generations else tag
                        )
                        for tag, _panel in groups
                    }
                    aggregate_key = ()
                    aggregate_snapshot = []
                else:
                    fresh = []
                    for tag, panel in groups:
                        key = (
                            "{}@{}".format(tag, generations[tag])
                            if tag in generations else tag
                        )
                        prior_key = contributor_keys.get(tag)
                        previous = (
                            contributor_snapshots.get(tag, [])
                            if prior_key == key else []
                        )
                        if (
                            not panel
                            and prior_key == key
                            and tag in (
                                event.get("overlay_retained_screens") or [])
                        ):
                            continue
                        if (
                            panel
                            and len(panel) < len(previous)
                            and previous[:len(panel)] == panel
                        ):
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
                key = tuple(
                    "{}@{}".format(tag, generations[tag])
                    if tag in generations else str(tag)
                    for tag in contributors
                )
                if overlay_schema_mode == "contributors":
                    fresh = _passive_overlay_delta(overlay_baseline, rows)
                    contributor_snapshots.clear()
                    contributor_keys.clear()
                    retained_contributors.clear()
                else:
                    previous = aggregate_snapshot if aggregate_key == key else []
                    if (
                        rows
                        and len(rows) < len(previous)
                        and previous[:len(rows)] == rows
                    ):
                        fresh = []
                    else:
                        fresh = _passive_overlay_delta(previous, rows)
                aggregate_key = key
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
        formatted = format_event(
            rendered_event, colour=colour, quiet=quiet, verbose=verbose,
        )
        if formatted:
            entries.append((index, _transcript_event_cursor(event), formatted))
    return entries


def _recent_transcript_entries(
    ctx: HandlerContext,
    last: int,
) -> tuple[list[dict] | None, list[tuple[int, str, str]], bool]:
    """Widen until ``last`` rendered events or retained-history start."""
    return recent_transcript_window(ctx.client, last)


def recent_transcript_window(
    client: Any,
    last: int,
    **render: bool,
) -> tuple[list[dict] | None, list[tuple[int, str, str]], bool]:
    """The recent-history read shared by MCP transcript and CLI history.

    Widens until ``last`` rendered events or retained-history start. A
    window holding a late-delivered row reads all retained rows, since that
    row's story position can lie before the window.
    """
    fetch = min(max(last * 10, 200), _TRANSCRIPT_RETENTION_LIMIT)
    while True:
        events = client.transcript(last=fetch)
        if events is None:
            return None, [], False
        entries = _rendered_transcript_entries(events, **render)
        reached_start = (
            len(events) < fetch
            or fetch >= _TRANSCRIPT_RETENTION_LIMIT
        )
        if not reached_start and any(isinstance(event, dict) and event.get("late_delivery")
                                     for event in events):
            # A late row's story position can lie before this window. Order
            # all retained rows, as cursor pages do, so no page repeats it.
            events = client.transcript(last=0)
            if events is None:
                return None, [], False
            return events, _rendered_transcript_entries(events, **render), True
        if (
            len(entries) >= last
            or reached_start
            or fetch >= _TRANSCRIPT_RETENTION_LIMIT
        ):
            return events, entries, reached_start
        fetch = min(fetch * 2, _TRANSCRIPT_RETENTION_LIMIT)


def _transcript_read_error(ctx):
    return dict(getattr(ctx.client, "transcript_error", None) or {
        "error": "transcript_unavailable", "message": "Transcript read failed; retry with the same cursor."})


def handle_transcript(ctx: HandlerContext, params: dict) -> dict:
    """Review rendered history, optionally paging around an opaque cursor."""
    raw_last = params.get("last")
    try:
        last = 20 if raw_last is None else int(raw_last)
    except (TypeError, ValueError):
        last = 0
    if last <= 0 or isinstance(raw_last, bool):
        # As the CLI refuses --last 0: never a silent 20 rows.
        return refusal("invalid_arguments", "last must be a positive integer.")
    before = str(params.get("before") or "").strip() or None
    after = str(params.get("after") or "").strip() or None
    if before and after:
        return refusal("invalid_arguments", "Use either before or after, not both.")

    if before or after:
        # The bridge retains at most 2,000 events, so a cursor lookup is
        # bounded even though last=0 requests the whole retained transcript.
        events = ctx.client.transcript(last=0)
        if events is None:
            return _transcript_read_error(ctx)
        raw_cursors = [_transcript_event_cursor(event) for event in events]
        cursor = before or after
        try:
            pivot = raw_cursors.index(cursor)
        except ValueError:
            return refusal("transcript_cursor_expired",
                           "Transcript cursor is no longer in retained history. "
                           "Request the recent transcript again to obtain a fresh cursor.")
        entries = _rendered_transcript_entries(events)
        if before:
            candidates = [entry for entry in entries if entry[0] < pivot]
            selected = candidates[-last:]
        else:
            candidates = [entry for entry in entries if entry[0] > pivot]
            selected = candidates[:last]
        reached_start = True
    else:
        events, entries, reached_start = _recent_transcript_entries(ctx, last)
        if events is None:
            return _transcript_read_error(ctx)
        selected = entries[-last:]

    if not selected:
        cursor = before or after
        return dict(text=('(no earlier transcript entries)' if before else
                          '(no later transcript entries)' if after else '(empty transcript)'),
                    first_cursor=cursor, last_cursor=cursor,
                    has_more_before=bool(cursor and any(entry[0] < pivot for entry in entries)),
                    has_more_after=bool(cursor and any(entry[0] > pivot for entry in entries)))

    first_index, first_cursor, _first_text = selected[0]
    last_index, last_cursor, _last_text = selected[-1]
    has_more_before = bool(any(entry[0] < first_index for entry in entries) or not reached_start)
    lines = [entry[2] for entry in selected]
    result = {"first_cursor": first_cursor, "last_cursor": last_cursor,
              "has_more_before": has_more_before,
              "has_more_after": any(entry[0] > last_index for entry in entries)}
    floor, floor_reason = getattr(ctx.client, "transcript_floor", (None, None)) or (None, None)
    if not has_more_before and floor_reason == "trim" and type(floor) is int and floor > 1:
        # Retained history starts mid-run; the first page is not the start.
        lines.insert(0, "[vnflight: earlier events were trimmed from retained history; "
                        "this is the oldest retained part of the run.]")
        result["history_trimmed"] = True
    result["text"] = "\n".join(lines)
    return result


# A receipt's prefix read stops past this many bytes; its controls then stay
# withheld as for a failed read (the rows are left to wait()).
_RECEIPT_PREFIX_READ_BYTES = 1024 * 1024


def _read_receipt_prefix_rows(ctx: HandlerContext, raw: dict) -> None:
    """Read the retained rows a back receipt overtook.

    The receipt can arrive ahead of the event stream. Rows the stream has not
    delivered yet may all be invisible (screen, state and receipt events),
    which is not unread story. Only a read that covers every retained row
    after the cursor can show that; a failed, trimmed or oversized read leaves
    the gap unproven, and the controls stay withheld until wait() delivers it.
    """
    cursor = getattr(ctx.client, "cursor", None)
    upper = raw.get("_presentation_seq")
    read = getattr(ctx.client, "transcript", None)
    if type(cursor) is not int or type(upper) is not int or cursor >= upper - 1 or not callable(read):
        return
    fetch = min(max(64, 2 * (upper - cursor)), _TRANSCRIPT_RETENTION_LIMIT)
    while True:
        try:
            events = read(last=fetch)
        except Exception:
            return
        if not isinstance(events, list):
            return
        if len(json.dumps(events, default=str)) > _RECEIPT_PREFIX_READ_BYTES:
            return  # Too large to prove here: wait() delivers the prefix.
        seqs = [int(e.get("_seq", 0) or 0) for e in events if isinstance(e, dict)]
        if seqs and min(seqs) <= cursor + 1:
            break  # A contiguous tail reaching the cursor holds every later row.
        if len(events) < fetch or fetch >= _TRANSCRIPT_RETENTION_LIMIT:
            floor = (getattr(ctx.client, "transcript_floor", None) or (None,))[0]
            if type(floor) is not int or floor > cursor + 1:
                return  # Rows after the cursor were trimmed: unproven.
            break
        fetch = min(fetch * 2, _TRANSCRIPT_RETENTION_LIMIT)
    raw["transcript"] = [e for e in events if isinstance(e, dict) and int(e.get("_seq", 0) or 0) > cursor]
    raw["_prefix_rows_read"] = True


def handle_back(ctx: HandlerContext, params: dict) -> dict:
    """Close the current overlay/modal screen; does not move dialogue history."""
    result = _handle_story_navigation_command(
        ctx,
        params,
        tool_name="back",
        command_name="back",
    )
    if (_result_succeeded(result) and result.get("presentation_ready") is True
            and isinstance(result.get("screen_content"), dict)
            and isinstance(result.get("game_state"), dict)
            and "pending_request" in result):
        # The receipt carries the exact post-native frame the bridge applied.
        # Render and bind it without a later read racing a different screen.
        raw = {"screen": result["screen_content"], "game_state": result["game_state"],
               "pending_request": result["pending_request"],
               "context": result.get("context") or {},
               "instance_id": result.get("instance_id"),
               "reset_generation": result.get("reset_generation"),
               "timeline_boundary": result.get("timeline_boundary"),
               "restoration": result.get("restoration"),
               "_presentation_seq": result.get("_seq"),
               "decision": result.get("decision")}
        observe = getattr(ctx.client, "_observe_instance", None)
        # A receipt without a boundary is a presentation, not an authoritative
        # stream reset. A later full state read can establish the new cursor.
        generation = getattr(ctx.client, "_instance_reset_generation", None)
        if callable(observe) and (generation == raw["reset_generation"]
                                  or raw["timeline_boundary"] or raw["restoration"]):
            observe(raw)
        data = _build_decision_state_data(raw)
        if ctx.hooks.after_state:
            data = ctx.hooks.after_state(data)
        _read_receipt_prefix_rows(ctx, raw)
        _withhold_unread_decision(ctx, raw, data)
        if data.get('unread_story'):
            # MCP serializes the receipt as well as its formatted view. Keep
            # outcome evidence, but do not leak the withheld controls there.
            result = dict(result)
            for key in ('pending_request', 'game_state', 'screen_content', 'decision'):
                result.pop(key, None)
            result['presentation_withheld'] = True
        # The screen after closing a panel, with the same one-line footer act
        # and wait show: the full stats dict (hidden variables included) and
        # inventory list belong to state, not to back.
        current = format_state_text(data, verbose=True, fmt=params.get("format", ctx.output_format),
                                    anomalies=ctx.anomaly_visibility, footer_only=True)
        current["_data"] = data
        _merge_newer_render(result, current, keep_story=False)
        _remember_delivered_actionable_screen(ctx, result, raw["screen"])
        publish(ctx, result, kind="read")
    return result


# Child-process time reserved for the game/slot setup phase after the
# bridge answers, and for bridge readiness plus that phase when the bridge
# still has to be started (see handle_launch and _launch_startup_reserve).
_LAUNCH_SETUP_RESERVE_S = 15.0
_LAUNCH_STARTUP_RESERVE_S = BRIDGE_READINESS_TIMEOUT_S + _LAUNCH_SETUP_RESERVE_S


def _launch_startup_reserve(ctx: HandlerContext) -> float:
    """Child startup time to reserve ahead of the connect window.

    A bridge that already answers skips readiness entirely, so only the
    setup phase is reserved; otherwise the full readiness wait is. The
    probe is bounded and any failure counts as "not up".
    """
    is_up = getattr(ctx.client, "is_up", None)
    if not callable(is_up):
        return _LAUNCH_STARTUP_RESERVE_S
    try:
        up = bool(is_up(timeout=1.0))
    except Exception:
        up = False
    return _LAUNCH_SETUP_RESERVE_S if up else _LAUNCH_STARTUP_RESERVE_S
# One bounded profile POST the parent sends after the child's receipt.
_LAUNCH_PARENT_HEADROOM_S = 10.0


def launch_timeout_limit(budget: float) -> float:
    """The longest explicit launch timeout a call budget fits, before any pre-stop.

    handle_launch's arithmetic when the bridge must still be started: the
    child needs the timeout plus the startup reserve, the parent its profile
    headroom.
    """
    return budget - _LAUNCH_PARENT_HEADROOM_S - _LAUNCH_STARTUP_RESERVE_S


# The CLI launcher's own connect window when no --timeout is passed.
_LAUNCHER_DEFAULT_CONNECT_S = 90.0

_BACK_ALL_MAX_STEPS = 8
# Let a queued Hide/Return run (screen timer, ~10 ms) before the next
# back re-checks what is showing; without it the second step sees the
# same overlay and queues a duplicate.
_BACK_ALL_SETTLE_S = 0.25


# back_all's verdict when a step refused or failed, over (closed anything,
# that step's verdict). An unconfirmed or pending step keeps its uncertainty.
_BACK_ALL_VERDICT = {
    (True, "refused"): "partial", (True, "failed"): "partial",
    (False, "refused"): "refused", (False, "failed"): "failed",
}
_BACK_ALL_STOP_LINE = {"refused": "Stopped by a refusal", "failed": "Stopped by a failure"}


def _classify_back_all_step(result: dict) -> str:
    """Separate execution uncertainty from a safe navigation boundary."""
    from .action_outcome import action_verdict
    verdict = action_verdict(result)
    if verdict.kind in {"pending", "unconfirmed"}:
        return "outcome_unconfirmed"
    if verdict.kind == "applied":
        return "closed"
    if result.get("nothing_to_close"):
        return "nothing_to_close"
    reason = result.get("reason")
    if reason in ("nothing_to_close", "choice_active", "custom_called_screen", "custom_modal"):
        return reason
    return "refusal" if verdict.kind == "refused" else "failure"


def handle_back_all(ctx: HandlerContext, params: dict) -> dict:
    """Close overlay/menu screens until the world screen is back.

    A bounded loop over the shim's ``back`` with ``overlays_only`` set, so
    the shim refuses (``nothing_to_close``) instead of sending a bare
    Return() into a say interaction once nothing dismissable is showing.
    A called screen, a modal the shim cannot safely close, or a live choice
    is a clean batch boundary; its individual back refusal is retained as
    guidance. Unexpected refusals and uncertain execution fail the batch.
    Reverses navigation only: it never runs a forward action.
    """
    if ctx.hooks.before_action:
        ctx.hooks.before_action("back_all", dict(params or {}))
    step_params = dict(params or {})
    step_params.pop("command_nonce", None)
    closed = 0
    stopped_by = "max_steps"
    refusal: dict | None = None
    boundary: dict | None = None
    deadlines = [params[key] for key in ("_result_deadline", "_transport_deadline")
                 if isinstance(params.get(key), (int, float))]
    deadline = min(deadlines) if deadlines else None
    if deadline is not None:
        # _run_transport_bounded_command reads _transport_deadline only.
        step_params["_transport_deadline"] = deadline

    def _remaining() -> float | None:
        return None if deadline is None else deadline - time.monotonic()

    for _ in range(_BACK_ALL_MAX_STEPS):
        remaining = _remaining()
        if remaining is not None and remaining <= 0:
            stopped_by = "deadline"
            break
        result = _run_transport_bounded_command(
            ctx, "back", step_params, overlays_only=True)
        outcome = _classify_back_all_step(result)
        if outcome != "closed":
            stopped_by = outcome
            if outcome in ("outcome_unconfirmed", "refusal", "failure"):
                refusal = result
            else:
                boundary = result
            break
        closed += 1
        if _BACK_ALL_SETTLE_S:
            remaining = _remaining()
            time.sleep(_BACK_ALL_SETTLE_S if remaining is None
                       else max(0.0, min(_BACK_ALL_SETTLE_S, remaining)))
    remaining = _remaining()
    if remaining is not None and remaining <= 0:
        # No fresh state read past the deadline: report what was done.
        out = {"ok": True, "success": True}
        deadline_note = (
            "back_all ran out of its time budget; the current screen was "
            "not re-read. Call {} to see where you are.".format(tool_ref("state")))
    else:
        state_params = {"brief": True}
        if deadline is not None:
            state_params["_result_deadline"] = deadline
        out = handle_state(ctx, state_params)
        deadline_note = None
        if out.get("error"):
            # The closes happened; only the follow-up read failed.
            followup = dict(out)
            deadline_note = ("back_all closed what it could, but the follow-up state "
                             "read failed: {}. Call {} to see where you are.".format(
                                 str(out["error"]).rstrip(". "), tool_ref("state")))
            out = {"state_read_failure": followup}
    # Without a refusal the loop ended where it should (nothing left to
    # close, or a bound); the state read alone carries no success flag.
    out["ok"] = True
    out["success"] = True
    out["closed"] = closed
    out["stopped_by"] = stopped_by
    summary = "back_all: closed {} screen{}.".format(
        closed, "" if closed == 1 else "s")
    from .action_outcome import action_verdict
    step_kind = action_verdict(refusal).kind if refusal is not None else None
    batch = (None if refusal is None or stopped_by == "outcome_unconfirmed"
             else _BACK_ALL_VERDICT[(closed > 0, step_kind)])
    if refusal is not None:
        # A fresh state read cannot prove what the last command did: keep
        # its complete receipt.
        out["stopped_command"] = dict(refusal)
        stop_line = _BACK_ALL_STOP_LINE.get(step_kind, "Stopped")
    if batch == "partial":
        # Screens closed before the step stopped: partial progress, not
        # "nothing ran". The step's evidence stays in its receipt.
        out["partial"] = True
        summary += " {}: {}".format(stop_line, render_game_label(
            str(refusal.get("error") or refusal.get("reason") or "back did not close")))
    elif batch is not None:
        # Nothing closed: the batch reads as its step's verdict.
        out["success"] = False
        out["ok"] = False
        out["reason"] = refusal.get("reason")
        if batch == "refused":
            out["execution_applied"] = False
        out["error"] = str(refusal.get("error") or "back refused")
        summary += " {}.".format(stop_line)
    elif refusal is not None:
        out["success"] = False
        out["ok"] = False
        # The recovery fields public clients use for an unconfirmed step.
        for key in ("reason", "confirmed", "accepted", "applied",
                    "acceptance_unknown", "outcome_unknown", "outcome_unconfirmed",
                    "mutation_may_have_applied", "retry_safe", "transaction_state",
                    "command_nonce", "nonce", "execution_pending", "execution_started",
                    "execution_applied"):
            if key in refusal:
                out[key] = refusal[key]
        # The step's generic retry advice does not apply to this batch:
        # back_all does not accept a nonce for resuming the whole climb.
        # Keep the original advice only in its exact stopped receipt.
        out["error"] = (
            "The last close command executed; its completion is unconfirmed."
            if refusal.get("execution_applied") else
            "The last close may have executed; its outcome is unconfirmed.")
        summary += " The last close is unconfirmed and is not included in this count."
        nonce = refusal.get("command_nonce") or refusal.get("nonce")
        if nonce:
            out["command_nonce"] = nonce
            out["nonce_kind"] = "command"
            out["error"] += " Last back step command nonce: {}.".format(nonce)
        out["error"] += " Inspect state; rerunning back_all would submit new close commands."
    elif boundary is not None:
        # The individual back correctly refused to choose a story branch.
        # Retain that receipt and guidance without failing the safe climb.
        out["stopped_command"] = dict(boundary)
        if stopped_by != "nothing_to_close":
            # The refusal can quote game-authored names; the hint shares the
            # summary's one row in both MCP and CLI output.
            out["hint"] = render_game_label(
                boundary.get("error") or "Use the visible control to continue.")
            summary += " " + out["hint"]
    elif stopped_by == "max_steps":
        out["warning"] = (
            "back_all reached its {}-step limit. Inspect the current state "
            "before deciding whether another screen needs closing.".format(_BACK_ALL_MAX_STEPS))
    if deadline_note and batch not in ("refused", "failed"):
        # Nothing closed and the step refused or failed: the batch is that
        # step's verdict, not partial progress whose screen went unread.
        out["warning"] = (out["warning"] + "\n" if out.get("warning") else "") + deadline_note
        out["partial"] = True
    previous_text = out.get("text")
    out["text"] = summary if not previous_text else (
        summary + "\n\n" + str(previous_text))
    if ctx.hooks.after_command:
        out = ctx.hooks.after_command("back_all", out)
    return out


def _handle_story_navigation_command(
    ctx: HandlerContext,
    params: dict,
    *,
    tool_name: str,
    command_name: str,
) -> dict:
    """Run one normal story navigation command through the shim."""
    unread = 0
    held_line = False
    deadline = _reply_deadline(params or {})
    budget_left = not isinstance(deadline, (int, float)) or deadline - time.monotonic() > 1.0
    if (command_name in ("rewind", "replay", "advance") and not (params or {}).get("command_nonce")
            and budget_left):
        # One rollback steps back one checkpoint from the game's real
        # position, not from the last line the agent read. Advance likewise
        # dismisses the line showing now, which may be one the agent has not
        # received yet.
        if command_name == "advance":
            from .lifecycle import held_for_advance, line_held_for_click
            raw = _navigation_state(ctx)
            held_line = bool(raw and (held_for_advance(raw) or line_held_for_click(raw)))
            unread = _undelivered_story_count(ctx, raw)
        else:
            unread = _undelivered_story_count(ctx)
    if ctx.hooks.before_action:
        ctx.hooks.before_action(tool_name, dict(params or {}))
    extra = {}
    if command_name == "rewind" and (params or {}).get("to"):
        extra["to"] = params["to"]
        if "count" in params:
            extra["count"] = params["count"]
    result = _run_transport_bounded_command(ctx, command_name, params, **extra)
    if (held_line and not (params or {}).get("_screen_deferred") and isinstance(result, dict)
            and result.get("success") is True
            and not result.get("pending") and not result.get("execution_pending")
            and not result.get("outcome_unconfirmed")):
        budget = STORY_READ_SECONDS if deadline is None else deadline - time.monotonic()
        if budget > 0 and not cancellation_requested():
            waited = handle_wait(ctx, dict(timeout=budget, _result_deadline=deadline, _min_wait=.3,
                                           format=(params or {}).get("format", ctx.output_format)))
            waited = _split_earlier_action(result, waited)
            result["wait"] = waited
            _merge_newer_render(result, waited, keep_story=False)
    if unread and isinstance(result, dict) and result.get("success") is True:
        if command_name == "rewind" or "wait" not in result:
            result["unread_story"] = True
        if command_name == "rewind" or "wait" in result:
            # The follow-up read owns any remaining unread flag. Preserve
            # its guidance as well as the earlier position of the reader.
            note = ("{} story line(s) were waiting to be delivered when you "
                    "called {}; it moved from the game's current position, which was past what you "
                    "had received.".format(unread, tool_name))
            result["warning"] = " ".join(filter(None, (note, result.get("warning"))))
        else:
            result.setdefault("warning", "{} story line(s) were waiting to be delivered when you called {}; "
                "it moved from the game's current position, which is past what you have received. Call "
                "{} to read them and see where it landed.".format(unread, tool_name, tool_ref("wait")))
    result = _recover_advance_menu_race(
        ctx, result, params, command_name=command_name)
    if command_name == "rewind":
        result = _read_rewind_landing(ctx, result, params)
        if unread and isinstance(result, dict) and result.get("success") is True:
            # The landing read's render clears the flag; the game was still
            # ahead of the reader when the rewind was asked.
            result["unread_story"] = True
    if (
        isinstance(result, dict)
        and result.get("nonce")
        and not result.get("action_nonce")
    ):
        result.setdefault("command_nonce", result["nonce"])
        result.setdefault("nonce_kind", "command")
        result.setdefault(
            "nonce_guidance",
            "This command nonce can only recover the same {} call; it is not an "
            "act transaction nonce and must not be passed to "
            "{}.".format(tool_name, tool_ref("wait", action_nonce=...)),
        )
    if ctx.hooks.after_command:
        result = ctx.hooks.after_command(command_name, result)
    return result


REWIND_LANDING_TIMEOUT = 5.0


def _release_rewind_hold(ctx: HandlerContext, deadline: float | None = None, *,
                         hold: int | None = None) -> bool:
    """A caller's wait, or an act that ran, after a rewind resumes the game's pacing.

    The landing holds auto-advance, auto-forward and single-choice auto-skip
    so a rewind reads, and repeats, from where it landed. The rewind's own
    landing read keeps the hold; the agent's next wait or applied act lets
    them run again if they were on. Only the hold this call saw is released
    (a newer rewind's stays), and only before ``deadline``. ``hold`` names
    the one serial the caller may release (an act's: the hold it was
    admitted on); another hold is left alone. True once it was released.
    """
    def held_serial(until: float):
        # The bridge's cached state, not a game round trip: a CLI call is a
        # new process without the last poll's view. A private read: it
        # delivers nothing to the caller.
        remaining = until - time.monotonic()
        if remaining <= 0 or cancellation_requested():
            return None
        with private_read(ctx.client):
            raw = _call_with_timeout(ctx.client.state, remaining)
        status = ((raw.get("game_state") or {}).get("playback_status")
                  if isinstance(raw, dict) else None)
        if not isinstance(status, dict) or status.get("pause_reason") != "held_for_advance":
            return None
        return status.get("rewind_hold")

    if deadline is None:
        deadline = time.monotonic() + 2.0
    try:
        serial = held_serial(deadline)
        if serial is None or (hold is not None and serial != hold):
            return False  # Not held, a hold without a name, or another rewind's hold.
        released = _run_transport_bounded_command(
            ctx, "release_rewind_hold", {"_transport_deadline": deadline}, hold=serial)
        if not (isinstance(released, dict) and released.get("released")):
            return False  # Still held: advance() continues, and the reply says so.
        # The wait must not return on the held sample published before the
        # release: give the next published state a moment to show it.
        until = min(deadline, time.monotonic() + 1.5)
        while held_serial(until) == serial:
            time.sleep(min(0.05, max(0.0, until - time.monotonic())))
        return True
    except Exception:
        return False


def _reply_deadline(params: dict) -> float | None:
    """The earliest of the caller's result and response deadlines, or None."""
    deadlines = [(params or {}).get(key) for key in ("_result_deadline", "_response_deadline")]
    deadlines = [value for value in deadlines if isinstance(value, (int, float))]
    return min(deadlines) if deadlines else None


def _read_rewind_landing(ctx: HandlerContext, result: dict, params: dict) -> dict:
    """An applied rewind's reply shows where it landed.

    The bridge keeps each rewind's landing on its command, as the game showed
    it: the rolled-back notice, the page up to the frame held for that rewind,
    and that frame's hold. Every reply about this rewind is rendered from that
    record, never from what the game shows now, so the same nonce always
    describes the same landing. The original reply waits for it within its
    budget and delivers its rows; a read back by command_nonce delivers
    nothing. Without a record (not kept in time, evicted, or abandoned: the
    hold was released or another rollback came first) the receipt stands and
    its reply points to state().
    """
    from .action_outcome import action_outcome
    if not isinstance(result, dict) or action_outcome(result) != "applied":
        return result
    nonce = result.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return result
    deadline = _reply_deadline(params)
    if (params or {}).get("command_nonce"):
        until = time.monotonic() + 2.0
        if deadline is not None:
            until = min(until, deadline - 0.5)
        landing = _kept_rewind_landing(ctx, nonce, until)
        if landing is None or landing.get("abandoned"):
            return result
        return _render_rewind_landing(ctx, result, nonce, landing, params, original=False)
    timeout = REWIND_LANDING_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic() - 0.5)
    if timeout <= 0:
        return result
    until = time.monotonic() + timeout
    while True:
        landing = _kept_rewind_landing(ctx, nonce, until)
        if landing is not None:
            if landing.get("abandoned"):
                return result
            return _deliver_rewind_landing(ctx, result, nonce, landing, params)
        if time.monotonic() >= until or cancellation_requested():
            return result
        time.sleep(min(0.05, max(0.0, until - time.monotonic())))


def _deliver_rewind_landing(ctx: HandlerContext, result: dict, nonce: str, landing: dict,
                            params: dict) -> dict:
    """The original reply: one wait delivers, from the reader's position.

    The wait delivers in stream order whatever the reader has not read
    (story from before the rewind, the rolled-back notice, the landing, its
    status rows, a later screen under the same hold) and binds the controls
    it may offer. It reads on until it has delivered the stream through the
    landing's frame (a rolled-back notice read early is not the landing),
    within the caller's deadline. It does not release the hold. What the
    rewind did (its hold, whether it came back, its cursor) is the kept
    landing's.
    """
    from .action_outcome import action_outcome
    # What the rewind did is known now; the read below adds what it can.
    _state_landing_outcome(result, landing)
    outcome_guidance = result.get("pacing_guidance")
    # The read gets its own budget: waiting for the kept landing (a slow or
    # loaded game) must not leave it too little time to deliver the landing.
    read_until = time.monotonic() + REWIND_LANDING_TIMEOUT
    deadline = _reply_deadline(params)
    if deadline is not None:
        read_until = min(read_until, deadline - 0.5)
    if read_until <= time.monotonic():
        return result  # What the rewind did stands; state() shows the screen.
    wait_params = {"timeout": read_until - time.monotonic(), "_result_deadline": read_until}
    if type(landing.get("frame_seq")) is int:
        wait_params["_deliver_through"] = landing["frame_seq"]
    if "format" in params:
        wait_params["format"] = params["format"]
    # Every row the read hands over, so none is lost if the reply cannot
    # use the read: they go back to the next wait().
    consumed = []
    hook = ctx.hooks.on_event

    def on_events(batch):
        consumed.extend(event for event in batch if isinstance(event, dict))
        return hook(batch) if hook else None

    wait_params["_on_events"] = on_events
    try:
        waited = handle_wait(ctx, wait_params)
    except Exception:
        from .client import preserve_prefetched_events
        preserve_prefetched_events(ctx.client, consumed)
        return result
    if not isinstance(waited, dict):
        from .client import preserve_prefetched_events
        preserve_prefetched_events(ctx.client, consumed)
        return result
    # An earlier act's verdict the read drained is that act's, told on its
    # own line; it does not decide what the rewind's read delivered.
    waited = _split_earlier_action(result, waited)
    ended = False
    if action_outcome(waited) in ("refused", "unconfirmed", "failed"):
        ended = "reservation_ended" in (waited.get("reason"), (waited.get("transaction") or {}).get("reason"))
        if ended:
            # The game is gone: what the rewind did is history, not a hold.
            _drop_landing_hold(result, landing)
            if isinstance(waited.get("error"), str):
                result.setdefault("warning", waited["error"])
            if not (consumed or waited.get("_delivered_output")):
                return result
        elif not (consumed or waited.get("_delivered_output")):
            return result  # Nothing read: what the rewind did stands; state() shows the screen.
        # The read failed after it consumed story (an outage): what it read
        # is delivered, and the landing is not claimed as shown.
        waited = {key: value for key, value in waited.items() if key not in _ACTION_VERDICT_KEYS}
        waited["_delivered_through"] = False
    result["wait"] = waited
    _merge_newer_render(result, waited, keep_story=False)
    if ended or _landing_screen_gone(waited, landing):
        # The read reached a closure or the title: its rows say so, and no
        # hold is left to describe.
        for rendered in (result, waited):
            _drop_landing_hold(rendered, landing)
    elif waited.get("_delivered_through") is False:
        # The read stopped (deadline, outage) before the landing: what it
        # delivered stands (it may end before the rolled-back notice, so it
        # is not where the game is), with what the rewind did and state()
        # for the screen. wait() would release the hold.
        kept = landing.get("status") if isinstance(landing.get("status"), dict) else {}
        stopped = ("The game rolled back; this reply stopped before showing where it landed. "
                   "Call {} for the current screen.".format(tool_ref("state")))
        if kept.get("rewind_returned") is True:
            stopped = "This rewind came back to where it started. " + stopped
        for rendered in (result, waited):
            rendered.pop("unread_story", None)
            rendered["playback_status"] = dict(kept)
            rendered["pacing_guidance"] = stopped
    else:
        _apply_landing_status(result, landing, nonce, outcome_guidance)
    _attach_landing_cursor(result, landing)
    return result


# What a drained act's verdict puts on a wait's reply.
_ACTION_VERDICT_KEYS = frozenset(_TRANSACTION_PROMOTED_KEYS) | {
    "transaction", "error", "ok", "success", "reason", "recovery_required", "outcome_unconfirmed",
    "retry_safe", "transaction_pending", "warning", "http_status"}


def _split_earlier_action(result: dict, waited: dict) -> dict:
    """Move an earlier act's verdict off the rewind's read, onto its own line.

    The read may first drain an act sent before the rewind (wait=False).
    Its refusal or failure is that act's outcome: the reply says it once,
    and the read's story and screen are delivered as for any other read.
    """
    from .action_outcome import action_outcome
    transaction = waited.get("transaction")
    if not (isinstance(transaction, dict) and transaction.get("action_nonce")):
        return waited
    kind = action_outcome(dict(transaction, transaction=transaction))
    if kind not in ("refused", "failed", "unconfirmed"):
        return waited
    error = transaction.get("error") or waited.get("error")
    said = {"refused": "was refused", "failed": "failed",
            "unconfirmed": "has an unconfirmed outcome"}[kind]
    note = "Your earlier action (action_nonce {}) {}{}".format(
        transaction["action_nonce"], said,
        ": " + render_game_text(error) if isinstance(error, str) and error else ".")
    if not note.endswith("."):
        note += "."
    result["earlier_action"] = dict(transaction)
    warning = result.get("warning")
    result["warning"] = note + (" " + warning if isinstance(warning, str) and warning else "")
    return {key: value for key, value in waited.items() if key not in _ACTION_VERDICT_KEYS}


# Rows after a landing that end its screen: the title, the game closing, or
# another rollback or load (game_resumed).
_LANDING_ENDING_ROWS = ("left_to_title", "process_exiting", "process_gone", "reservation_ended",
                        "game_resumed")
# What a hold puts on a playback status.
_LANDING_HOLD_KEYS = ("rewind_hold", "rewind_nonce", "rewind_returned", "called_screen")


def _landing_screen_gone(waited: dict, landing: dict) -> bool:
    """The read shows the landing's screen is gone: the stream closed, the
    game left to its title, or a later lifecycle row (another rollback, a
    load) came after the landing's own rolled-back notice."""
    data = waited.get("_data") if isinstance(waited.get("_data"), dict) else {}
    if any(waited.get(key) or data.get(key)
           for key in ("stream_closed", "_closure_pending", "reservation_ended", "_title_boundary")):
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


def _drop_landing_hold(rendered: dict, landing: dict) -> None:
    """Keep what the rewind did as history; the hold is no longer the game's.

    The status keeps the screen's own fields without the hold, and the
    guidance is what that status says, after the fact that this rewind came
    back to where it started, when it did (that screen's hints are gone
    with it).
    """
    from .format import _attach_playback_status
    if not isinstance(rendered, dict):
        return
    kept = landing.get("status") if isinstance(landing.get("status"), dict) else {}
    data = rendered.get("_data") if isinstance(rendered.get("_data"), dict) else {}
    current = data.get("playback_status")
    if not isinstance(current, dict):
        current = rendered.get("playback_status") if isinstance(rendered.get("playback_status"), dict) else {}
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


def _landing_on_request(landing: dict) -> str | None:
    """Where a request-bound landing is, for guidance that names a usable step."""
    kind = landing.get("pending_type")
    if kind in ("choice", "choice_request"):
        return "The rewind landed on a menu. Call {} for its controls.".format(tool_ref("state"))
    if kind in ("input", "input_request"):
        return "The rewind landed on an input prompt. Call {} to see it.".format(tool_ref("state"))
    return None


def _state_landing_outcome(result: dict, landing: dict) -> None:
    """Put what the kept landing says the rewind did on the reply.

    Its hold or return and its cursor, before any read of the screen: if
    that read fails, the reply still says what the rewind did and points to
    state() for the screen. A landing on a menu or an input prompt names it:
    advance() does not answer either.
    """
    from .format import _attach_playback_status
    kept = landing.get("status") if isinstance(landing.get("status"), dict) else {}
    if kept.get("rewind_returned") is True:
        result["_rewind_returned"] = True
    result["playback_status"] = dict(kept)
    guidance = _attach_playback_status({}, dict(playback_status=dict(kept))).get("pacing_guidance")
    on_request = _landing_on_request(landing)
    if on_request is not None:
        returned = guidance if kept.get("rewind_returned") is True else None
        result["pacing_guidance"] = (returned + " " + on_request) if returned else on_request
    else:
        screen = "Call {} for the current screen.".format(tool_ref("state"))
        result["pacing_guidance"] = (guidance + " " + screen) if guidance else screen
    _attach_landing_cursor(result, landing)


def _apply_landing_status(result: dict, landing: dict, nonce: str, outcome_guidance: str | None) -> None:
    """What the rewind did is the kept landing's; the screen's own pacing stays.

    While the game still holds this rewind's landing, the kept hold names
    it. When the screen has moved on (the hold was released, another rewind
    landed), the current screen's guidance stands, without another rewind's
    return, and this rewind's own return is still said first. A read that
    could not see the screen's status keeps what the rewind did and points
    to state() (outcome_guidance).
    """
    from .format import _attach_playback_status
    kept = landing.get("status") if isinstance(landing.get("status"), dict) else {}
    if kept.get("rewind_returned") is True:
        result["_rewind_returned"] = True
    for rendered in (result, result.get("wait")):
        if not isinstance(rendered, dict):
            continue
        data = dict(rendered.get("_data") or {})
        current = data.get("playback_status") if isinstance(data.get("playback_status"), dict) else {}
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
                observed["pacing_guidance"] = held + " " + observed["pacing_guidance"]
        if kept.get("rewind_returned") is True and current.get("rewind_nonce") != nonce:
            returned = _attach_playback_status({}, dict(playback_status=dict(kept))).get("pacing_guidance")
            if returned:
                observed["pacing_guidance"] = " ".join(
                    part for part in (returned, observed.get("pacing_guidance")) if part)
        for key in ("playback_status", "pacing_guidance"):
            if key in observed:
                rendered[key] = observed[key]
            else:
                rendered.pop(key, None)
        if isinstance(rendered.get("_data"), dict):
            rendered["_data"] = dict(rendered["_data"], playback_status=status)


def _attach_landing_cursor(result: dict, landing: dict) -> None:
    from .format import _TEXT_INTERFACE
    rows = [row for row in landing.get("rows") or () if isinstance(row, dict)]
    # Only MCP transcript pages around a cursor; the CLI history command does not.
    if rows and _TEXT_INTERFACE[0] == "mcp":
        result["rewind_history"] = "Story before this point: {}.".format(
            tool_ref("transcript", before=_transcript_event_cursor(rows[0])))


def _kept_rewind_landing(ctx: HandlerContext, nonce: str, until: float) -> dict | None:
    """The bridge's record of this rewind's landing, or its abandoned mark
    (a private receipt read)."""
    remaining = until - time.monotonic()
    read = getattr(ctx.client, "rewind_landing", None)
    if remaining <= 0 or read is None:
        return None
    try:
        with private_read(ctx.client):
            landing = _call_with_timeout(functools.partial(read, nonce), remaining)
    except Exception:
        return None
    if isinstance(landing, dict) and landing.get("abandoned") is True:
        return landing  # No landing will be kept for this rewind.
    if not (isinstance(landing, dict) and isinstance(landing.get("rows"), list) and landing["rows"]
            and isinstance(landing["rows"][0], dict)):
        return None
    return landing


def _render_rewind_landing(ctx: HandlerContext, result: dict, nonce: str, landing: dict, params: dict,
                           *, original: bool = False) -> dict:
    """A rewind read back by its nonce: the kept landing, delivering nothing.

    No controls and no binding: the game may have moved on since.
    """
    from .format import _TEXT_INTERFACE
    from .result_json import handler_format
    rows = [dict(row) for row in landing["rows"] if isinstance(row, dict)]
    data = build_wait_data(rows, None, False)
    status = landing.get("status") if isinstance(landing.get("status"), dict) else {}
    data["playback_status"] = dict(status)
    rendered = format_wait_text(data, fmt=handler_format(params.get("format", ctx.output_format)))
    rendered["_data"] = data
    if landing.get("pending_type") in ("choice", "choice_request"):
        # The menu is not part of the kept page: say where it landed.
        menu = "This rewind landed on a restored menu, held for inspection."
        returned = rendered.get("pacing_guidance") if status.get("rewind_returned") is True else None
        rendered["pacing_guidance"] = (returned + " " + menu) if returned else menu
    result["wait"] = rendered
    _merge_newer_render(result, rendered, keep_story=False)
    _attach_landing_cursor(result, landing)
    result.setdefault("warning", "This is where this rewind landed when it ran; the game may have "
                      "moved on since. Call {} for the current screen.".format(tool_ref("state")))
    if landing.get("truncated"):
        # The bridge keeps a bounded start of each landing; the original
        # reply read the whole page from the stream. Never silently fewer.
        omitted = ("This landing was longer than the record kept for it: the lines after the last "
                   "one shown here, up to the screen it landed on, are omitted.")
        if _TEXT_INTERFACE[0] == "mcp":
            omitted += " Read them with {}.".format(
                tool_ref("transcript", after=_transcript_event_cursor(rows[-1])))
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


def _navigation_state(ctx):
    if type(getattr(ctx.client, "cursor", None)) is int:
        try:
            with private_read(ctx.client):
                return ctx.client.state() or {}
        except Exception:
            pass
    return {}


def _undelivered_story_count(ctx: HandlerContext, state=None) -> int:
    """Story rows waiting for delivery (held, or retained past delivery).

    Navigation tools move the game and wait() delivers story, so this is
    simply the shared delivery rule applied to story rows. Rows poll()
    drops (restored snapshots) are never delivered and never count.
    """
    if type(getattr(ctx.client, "cursor", None)) is not int:
        return 0  # Legacy clients without stream coordinates.
    if state is None:
        state = _navigation_state(ctx)
    rows = {}
    for row in ((state or {}).get("transcript") if isinstance(state, dict) else None) or ():
        if isinstance(row, dict) and type(row.get("_seq")) is int:
            rows[row["_seq"]] = row
    for event in getattr(ctx.client, "_prefetched_events", None) or ():
        if isinstance(event, dict) and type(event.get("_seq")) is int:
            rows.setdefault(event["_seq"], event)
    generation = state.get("reset_generation") if isinstance(state, dict) else None
    return sum(1 for row in rows.values()
               if row.get("type") in _VISIBLE_STORY_EVENT_TYPES and not row.get("restored_snapshot")
               and not _story_row_delivered(ctx, row, generation))


def _recover_advance_menu_race(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    *,
    command_name: str,
) -> dict:
    """Attach the choice that became active while advance was queued."""
    if command_name != "advance" or not isinstance(result, dict):
        return result
    error = str(result.get("error") or "")
    if (result.get("success") is not False
            or result.get("reason") != "choice_active"):
        # Only a choice that became active is that refusal's cause. A game
        # menu or a modal panel covers any request beneath it: attaching that
        # request rendered numbers that are not on screen.
        return result

    # The command-result poll and its final authoritative /state lookup both
    # cache the pending request they observed.  Prefer that exact snapshot:
    # the command may have consumed the entire caller deadline, but rendering
    # already-observed state costs no I/O and closes the race that caused the
    # refusal in the first place.
    cached_pending = None
    fresh_pending = getattr(ctx.client, "_fresh_cached_pending", None)
    if callable(fresh_pending):
        try:
            cached_pending = fresh_pending()
        except Exception:
            cached_pending = None
    current = None
    # A cached request proves what exists, not that its preceding story reached
    # the caller. Only reuse it after the stream passed its position, with no
    # earlier story still held in prefetch. Otherwise use the normal state path.
    cursor = getattr(ctx.client, "cursor", None)
    if isinstance(cached_pending, dict) and type(cursor) is int:
        sequence = cached_pending.get("_seq")
        if (type(sequence) is not int or not 0 < sequence <= cursor
                or not _decision_prefix_delivered(ctx, {"pending_request": cached_pending})):
            cached_pending = None
    if isinstance(cached_pending, dict):
        raw = {
            "status": "waiting_for_input",
            "pending_request": cached_pending,
        }
        data = _build_decision_state_data(raw)
        cached = getattr(ctx.client, "last_presentation", {})
        if (isinstance(cached, dict) and isinstance(cached.get("decision"), dict)
                and cached["decision"].get("request_id") == request_decision_id(cached_pending)):
            set_presentation(data, snapshot=cached.get("snapshot"), decision=cached["decision"])
        if ctx.hooks.after_state:
            data = ctx.hooks.after_state(data)
        current = format_state_text(
            data,
            verbose=True,
            fmt=params.get("format", ctx.output_format),
            anomalies=ctx.anomaly_visibility,
            footer_only=True,
        )
        current["_data"] = data
        if not _has_actionable_rendered_state(current):
            # A request alone cannot show the other controls a menu of only
            # disabled options leaves; read the whole state.
            current = None

    deadline = params.get("_transport_deadline")
    if not isinstance(deadline, (int, float)):
        deadline = params.get("_result_deadline")
    if not isinstance(deadline, (int, float)):
        deadline = time.monotonic() + 2.0
    if current is None and time.monotonic() >= float(deadline):
        result["pacing_guidance"] = "Call {} to read the story and receive the current menu in order.".format(
            tool_ref("wait"))
        return result

    if current is None:
        state_params = {
            "brief": False,
            "_result_deadline": float(deadline),
        }
        if "format" in params:
            state_params["format"] = params["format"]
        try:
            current = handle_state(ctx, state_params)
        except Exception:
            return result
    if current.get("unread_story"):
        result["unread_story"] = True
        result["pacing_guidance"] = current["pacing_guidance"]
        return result
    if not current.get("pending"):
        return result

    # The refusal remains a refusal: advance did not mutate the game. Expose
    # only the live decision that caused it so the next numeric act is bound to
    # the authoritative request rather than forcing a separate state() call.
    _merge_newer_render(result, current, keep_story=False)
    publish(ctx, result, kind="read")
    disabled_only = _disabled_options_state(current) if result.get("reason") == "choice_active" else None
    if disabled_only:
        # "Use act()" alone sent the agent back to the greyed-out options.
        error = "Nothing advances here. " + _all_options_disabled_hint(disabled_only)
    result["error"] = error
    result["ok"] = False
    result["success"] = False
    result["_advance_menu_race_exposed"] = True
    return result


def _transport_timeout_before_submission() -> dict:
    from .action_outcome import transport_timeout_before_submission
    return transport_timeout_before_submission()


def _command_nonce_argument_error(params: dict) -> dict | None:
    if 'command_nonce' in params and (not isinstance(params['command_nonce'], str)
                                      or not params['command_nonce'].strip()):
        return refusal('invalid_command_nonce',
                       'command_nonce must be a nonempty string when supplied; omit it for a new command.',
                       accepted=False, submission_attempted=False)
    return None


def _run_transport_bounded_command(
    ctx: HandlerContext, command_name: str, params: dict, **args: Any,
) -> dict:
    invalid = _command_nonce_argument_error(params)
    if invalid is not None:
        return invalid
    deadline = params.get("_transport_deadline")
    command_nonce = params.get("command_nonce")
    if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
        result = _transport_timeout_before_submission()
        if command_nonce and command_name != 'save':
            return _command_observation_unavailable(result, command_nonce)
        return _save_preflight_refusal(result, command_nonce) if command_name == "save" else result
    command = ctx.client.command
    try:
        supports_deadline = any(
            parameter.name == "_deadline"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in inspect.signature(command).parameters.values()
        )
    except (TypeError, ValueError):
        supports_deadline = True
    command_args = dict(args)
    if command_nonce:
        command_args["_nonce"] = command_nonce
    if supports_deadline and isinstance(deadline, (int, float)):
        return command(
            command_name,
            _deadline=deadline,
            **command_args,
        )
    if isinstance(deadline, (int, float)):
        result = {
            **_transport_timeout_before_submission(),
            "error": "Did not mutate the game - bounded command unsupported.",
        }
        if command_nonce and command_name != 'save':
            return _command_observation_unavailable(result, command_nonce)
        return _save_preflight_refusal(result, command_nonce) if command_name == "save" else result
    return command(command_name, **command_args)


def handle_advance(ctx: HandlerContext, params: dict) -> dict:
    """Advance one dialogue interaction without enabling auto-forward."""
    return _handle_story_navigation_command(
        ctx,
        params,
        tool_name="advance",
        command_name="advance",
    )


def handle_rewind(ctx: HandlerContext, params: dict) -> dict:
    """Move one normal Ren'Py rollback/checkpoint backward, or to the last choice."""
    to = (params or {}).get("to")
    if to not in (None, "choice"):
        return refusal("invalid_arguments", 'The to argument of rewind accepts only "choice".')
    counted = "count" in (params or {})
    count = params["count"] if counted else 1
    if type(count) is not int or count < 1 or (counted and to != "choice"):
        return refusal("invalid_arguments",
                       'count is a whole number of choices, 1 or more, used with to="choice".')
    result = _handle_story_navigation_command(
        ctx,
        params,
        tool_name="rewind",
        command_name="rewind",
    )
    from .action_outcome import action_outcome
    from .format import _TEXT_INTERFACE
    reachable = result.get("reachable") if isinstance(result, dict) else None
    if (isinstance(result, dict) and result.get("reason") == "fewer_earlier_choices"
            and type(reachable) is int and reachable > 0):
        # In the caller's own syntax: the CLI takes the count after --to-choice.
        retry = (tool_ref("rewind", to="choice", count=reachable) if _TEXT_INTERFACE[0] == "mcp"
                 else "the CLI `rewind --to-choice {}` command".format(reachable))
        result["error"] = "{} Use {} to go back to the earliest of them.".format(
            str(result.get("error") or "").rstrip(), retry)
    if isinstance(result, dict) and action_outcome(result) == "applied":
        message = _rewind_outcome_message(result, params, to, count)
        if message:
            result.setdefault("message", message)
    return result


def _rewind_outcome_message(result: dict, params: dict, to, count: int) -> str | None:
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
        status = _playback_status(rendered) if isinstance(rendered, dict) else None
        if isinstance(status, dict) and status.get("rewind_returned") is True:
            return None
    if (params or {}).get("command_nonce"):
        return "Rewound."
    if to != "choice":
        return "Rewound one step."
    return "Rewound to the last choice you made." if count == 1 else "Rewound {} choices back.".format(count)


def handle_replay(ctx: HandlerContext, params: dict) -> dict:
    """Roll forward after a prior story rollback."""
    return _handle_story_navigation_command(
        ctx,
        params,
        tool_name="replay",
        command_name="replay",
    )


def handle_save(ctx: HandlerContext, params: dict) -> dict:
    """Save the game."""
    refused = _validate_slot_command_arguments(params, 'save')
    if refused is not None:
        return refused
    if 'name' in params and not isinstance(params['name'], str):
        return _slot_argument_refusal("save", "Save name must be text. Nothing was saved.")
    if isinstance(params.get('name'), str) and not params['name'].strip():
        # A blank name is not a bare (quick) save, which rotates quick saves.
        return _slot_argument_refusal(
            "save", "Save name must not be blank; omit name for a quick save. Nothing was saved.")
    overwrite = params.get("overwrite")
    if "overwrite" in params and not isinstance(overwrite, bool):
        return _slot_argument_refusal("save", "overwrite must be a boolean. Nothing was saved.")
    kwargs = {"overwrite": overwrite} if overwrite is not None else {}
    if "other" in params and not isinstance(params["other"], bool):
        return _slot_argument_refusal("save", "other must be a boolean. Nothing was saved.")
    if params.get("other") is True:
        # Shared saves: replacing the player's or another vnflight slot's, by choice.
        kwargs["other"] = True
    slot = params.get("slot")
    display_name = params.get("name")
    if (params.get("other") is False and params.get("command_nonce")
            and not slot and not display_name and overwrite is None):
        # A nonce alone can resend a lost save, including its overwrite permission.
        kwargs["other"] = False
    if isinstance(slot, str) and slot.startswith("_") and not slot.startswith("_vnf_dbg_"):
        # Engine-internal slots ("_reload-N") start with "_" and saves never
        # lists them: an agent save there would be hidden or clobber one.
        return _slot_argument_refusal(
            "save", "Save slots starting with '_' are reserved for the engine. "
                    "Choose another slot or use name. Nothing was saved.")
    if slot or display_name:
        # A name without a slot is a named save — honor it instead of
        # silently dropping the name and falling through to the default slot.
        if not slot and display_name:
            slot = _save_slot_from_display_name(str(display_name))
            kwargs["name_derived"] = True
        if slot:
            kwargs["slot"] = str(slot)
        if display_name:
            kwargs["name"] = display_name
        result = _run_transport_bounded_command(
            ctx, "save", params, **kwargs)
        if kwargs.get("name_derived") and isinstance(result, dict):
            # The slot came from the name, so load(name=...) finds it (F-2).
            result["_load_name"] = display_name
    else:
        result = _run_transport_bounded_command(ctx, "save", params, **kwargs)
    if result.get("reason") == "transport_timeout_before_submission":
        return result
    if ctx.hooks.after_command:
        result = ctx.hooks.after_command("save", result)
    return result


def _slot_argument_refusal(command: str, error: str) -> dict:
    """A save/load argument the host refuses before anything is sent."""
    return refusal("invalid_save_arguments" if command == "save" else "invalid_load_arguments",
                   error, command=command, mutation_may_have_applied=False, retry_safe=True)


def _validate_slot_argument(params: dict, command: str) -> dict | None:
    if "slot" not in params or (isinstance(params["slot"], str) and params["slot"].strip()):
        return None
    return _slot_argument_refusal(
        command, "slot must be non-empty text; omit it to use the default. Nothing was "
                 + ("loaded" if command == "load" else "saved") + ".")


def _validate_load_arguments(params: Any, *, internal: bool = True) -> dict | None:
    refused = _validate_slot_command_arguments(params, 'load', internal=internal)
    if refused is not None:
        return refused
    if "name" in params:
        if "slot" in params:
            return _slot_argument_refusal("load", "Use either slot or name, not both. Nothing was loaded.")
        if not isinstance(params["name"], str) or not params["name"].strip():
            return _slot_argument_refusal("load", "Load name must be non-empty text. Nothing was loaded.")
    if "other" in params and not isinstance(params["other"], bool):
        return _slot_argument_refusal("load", "other must be a boolean. Nothing was loaded.")
    return None


def _validate_slot_command_arguments(params: Any, command: str, *, internal: bool = True) -> dict | None:
    # An unsupported selector must not silently become "load latest". The
    # frontend owns its underscore bookkeeping keys (deadlines, the reply
    # format); MCP drops any a caller sends, so none is a game-side argument.
    # A raw command's own args (internal=False) may carry none of them.
    allowed = {"slot", "name", "other", "command_nonce", "format"}
    if command == 'save':
        allowed.add('overwrite')
    unknown = (sorted(str(key) for key in params if key not in allowed
                      and not (internal and str(key).startswith("_")))
               if isinstance(params, dict) else None)
    if unknown == []:
        return _validate_slot_argument(params, command)
    detail = ("Unknown {} argument(s): {}.".format(command, ", ".join(unknown))
              if unknown is not None else command.title() + " arguments must be an object.")
    guidance = (" Nothing was loaded. Use slot returned by save or the name used to save it; "
                "omit both only to load the newest quick save." if command == 'load' else
                " Nothing was saved. Use slot for the physical save slot or name for a named save.")
    return _slot_argument_refusal(command, detail + guidance)


def handle_load(ctx: HandlerContext, params: dict) -> dict:
    """Load a saved game."""
    refused = _validate_load_arguments(params)
    if refused is not None:
        return refused
    slot = params.get("slot")
    named = {}
    if "name" in params:
        slot = _save_slot_from_display_name(params["name"])
        named = {"name_derived": True, "display_name": params["name"]}
    if params.get("other") is True:
        # Shared saves: the player's or another vnflight slot's, loaded by choice.
        named["other"] = True
    elif params.get("other") is False and params.get("command_nonce") and not slot:
        # A nonce can redeliver a lost submission. Keep an explicit refusal
        # of shared-save permission until the client rules out such a send.
        named["other"] = False
    if "slot" in params or "name" in params:
        result = _run_transport_bounded_command(
            ctx, "load", params, slot=slot, **named)
    else:
        result = _run_transport_bounded_command(ctx, "load", params, **named)
    # _result_succeeded counts an unknown acceptance as success; an
    # unconfirmed load must not reconcile as a completed timeline jump
    # A resumed nonce whose budget or
    # read failed is unknown too: the shared verdict decides.
    from .action_outcome import action_outcome
    unknown = action_outcome(result) in {"pending", "unconfirmed"}
    if not unknown and result.get("reason") == "transport_timeout_before_submission":
        return result
    if result.pop("_load_observed", False):
        return result
    if not unknown and _result_succeeded(result):
        restored_state = result.pop("_load_state", None)
        reconcile = getattr(ctx.client, "reconcile_after_load", None)
        if callable(reconcile):
            reconcile(result)
        _reconcile_applied_timeline_jump(ctx)
        if (isinstance(restored_state, dict) or result.get("left_before_ready")
                or result.get("left_after_ready")):
            # Rows collected between the authoritative begin and ready frame
            # belong before its decision. Deliver these occurrences once;
            # static screen context must not stand in for consuming them.
            # A load the game left before its first frame (a return to the
            # title) has no frame: its rows tell what the game did next.
            take_held = getattr(ctx.client, "_take_held_events", None)
            # Unread story the load dropped is reported here, as for a load
            # the game made itself: one notice, counted before the
            # held rows are taken (its read holds what follows the boundary).
            take_notice = getattr(ctx.client, "take_load_skip_notice", None)
            notice = take_notice() if callable(take_notice) else None
            fresh_events = take_held() if callable(take_held) else []
            if isinstance(notice, dict):
                fresh_events = [notice] + list(fresh_events)
            if fresh_events:
                fresh = format_wait_text(build_wait_data(fresh_events, None, False),
                                         fmt=params.get("format", ctx.output_format))
                _merge_newer_render(result, fresh, keep_story=True)
        if isinstance(restored_state, dict):
            # This is the exact atomic frame that proved readiness. Rendering
            # another state read could silently bind a later, unseen menu.
            data = _build_decision_state_data(restored_state)
            if ctx.hooks.after_state:
                data = ctx.hooks.after_state(data)
            # Historical screen text is not fresh story, but the current
            # modal's question is necessary to interpret its restored controls.
            gs = restored_state.get("game_state") or {}
            modal_texts = gs.get("modal_texts_by_screen") or {}
            owned = [(tag, text) for tag in prompt_screens(gs)
                     for text in modal_texts.get(tag, ())]
            prompts = [text for _, text in owned]
            if prompts:
                data["_screen_texts"] = prompts
                data["_screen_text_owners"] = [tag for tag, _ in owned]
            else:
                data.pop("_screen_texts", None)
            restored = format_state_text(data, verbose=True,
                                         fmt=params.get("format", ctx.output_format),
                                         anomalies=ctx.anomaly_visibility, footer_only=True)
            restored["_data"] = data
            _merge_newer_render(result, restored, keep_story=True)
            publish(ctx, result, kind="read")
            # As state and back do: a custom-screen decision this reply
            # shows lets the next wait confirm that same screen promptly.
            _remember_delivered_actionable_screen(ctx, result, restored_state.get("screen"))
    elif unknown:
        # The old menu/automatic transaction is no longer safe to act on, but
        # uncertainty is not permission to discard unread story. A later
        # authoritative generation change will retire that held output.
        _reset_timeline_context(ctx, clear_client_prefetch=False,
                                clear_client_action_delivery=False)
    if ctx.hooks.after_command:
        result = ctx.hooks.after_command("load", result)
    return result


def handle_auto_skip(ctx: HandlerContext, params: dict) -> dict:
    """Toggle auto-skip for single-choice menus."""
    enabled = params.get("enabled")
    if enabled is None and params.get("command_nonce"):
        # A recovery repeats the original call. Run as a read-only query, it
        # would report an unconfirmed change as nothing applied.
        return refusal("invalid_arguments", "Did not run: recover an unconfirmed auto_skip by repeating "
                       "the same call, with its enabled value and the same command_nonce.")
    if enabled is None:
        # Query mode is implemented by the shim's "set" command when value
        # is omitted; there is no generic "get" command.
        result = _run_readonly_command(
            ctx, "set", params, key="auto_skip_single_choice")
        mode = "query"
    else:
        result = _run_transport_bounded_command(
            ctx, "set", params, key="auto_skip_single_choice", value=enabled)
        mode = "update"

    # ``set`` is the shim transport primitive, not the public operation. Keep
    # it for diagnostics without making a read-only auto_skip() call look like
    # a mutation to agents and API consumers.
    if isinstance(result, dict):
        result = dict(result)
        result["transport_command"] = result.get("command", "set")
        result["command"] = "auto_skip"
        result["mode"] = mode
    return result


# ---------------------------------------------------------------------------
# Lifecycle handlers (launch, stop, games, set_profile)
# ---------------------------------------------------------------------------

def _cli_invocation() -> "tuple[list[str], str | None]":
    """Base command + cwd for re-invoking the vnflight CLI as a subprocess.

    A single-file deployment invokes itself. Package mode invokes its own
    CLI module, never a neighboring build that may contain older code.
    """
    import os
    import sys
    artifact = _single_file_artifact()
    if artifact is not None:
        return [sys.executable, str(artifact)], str(artifact.parent)
    package_dir = os.path.dirname(os.path.abspath(__file__))   # src/vnflight
    source_root = os.path.dirname(package_dir)
    cwd = os.path.dirname(source_root) if os.path.basename(source_root) == "src" else None
    # Python 3.10 has no -P. Pin ahead of cwd as well as PYTHONPATH so a
    # legacy root-level vnflight.py cannot shadow this package.
    bootstrap = ("import sys; sys.path.insert(0, {!r}); "
                 "from vnflight.cli import main; raise SystemExit(main())").format(source_root)
    return [sys.executable, "-c", bootstrap], cwd


def _credential_child_environment(ctx):
    from .credentials import build_child_env, CredentialError
    import os
    runtime = getattr(ctx.client, "session_runtime", None)
    if runtime is None:
        raise CredentialError("MCP CLI calls require their provisioned session")
    environment = build_child_env(os.environ, kind="agent", data_dir=runtime.data_dir, session_file=runtime.path)
    environment["PYTHONIOENCODING"] = "utf-8"
    if _single_file_artifact() is None:
        source_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        inherited = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = source_root + (os.pathsep + inherited if inherited else "")
    return environment


def _run_cli(ctx: HandlerContext, *args: str, timeout: float = 90,
             bridge_authority: bool = False) -> dict:
    """Run a vnflight CLI command via hook or default subprocess.

    The child receives the agent's explicit session path and data root, never
    operator credentials or a secret in argv. Launch uses the session's launcher
    capability; stop uses the selected reservation and its owned process record.
    """
    if ctx.games_dir is not None:
        args = ("--games-dir", ctx.games_dir) + args
    if ctx.hooks.run_cli:
        return ctx.hooks.run_cli(*args, timeout=timeout)
    # Default: run vnflight as a subprocess.
    import os
    import subprocess
    base_cmd, cwd = _cli_invocation()
    from .format import _TEXT_INTERFACE
    # The child's errors reach this server's reader: word them for it.
    cmd = base_cmd + ["--text-interface", _TEXT_INTERFACE[0]] + list(args)
    try:
        result = subprocess.run(
            # The child prints UTF-8 (PYTHONIOENCODING below); decoding
            # with the console codec turned "✓" into mojibake on Windows.
            cmd, capture_output=True, timeout=timeout,
            encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=_credential_child_environment(ctx),
        )
        output = result.stdout.strip()
        if result.returncode == 0:
            return {"ok": True, "output": output}
        error = result.stderr.strip() if result.stderr else ""
        return {
            "error": error or output or "Command failed",
            "output": output,
            "stderr": error,
        }
    except subprocess.TimeoutExpired:
        return {
            "error": f"Command timed out after {timeout}s",
            "reason": "cli_timeout",
        }
    except Exception as e:
        return {"error": str(e)}


def handle_launch(ctx: HandlerContext, params: dict) -> dict:
    """Launch a visual novel game."""
    game_id = params.get("game_id")
    if not game_id:
        return refusal("invalid_arguments", "Missing 'game_id' parameter")
    raw_timeout = params.get("timeout")
    try:
        timeout = (
            max(0.0, float(raw_timeout))
            if raw_timeout is not None else None
        )
    except (TypeError, ValueError):
        timeout = None
    if timeout is not None and timeout <= 0:
        return refusal("invalid_arguments", "Launch timeout must be greater than zero.")
    deadline = params.get("_transport_deadline")
    # Keep the receipt-producing child and the parent-owned profile command
    # inside one transport budget. The child needs the startup reserve
    # (bridge readiness + setup) beyond its connect window; the parent needs
    # one bounded profile POST. Without a transport deadline (CLI, tests)
    # the budget is simply what the requested connect window needs.
    parent_profile_headroom = _LAUNCH_PARENT_HEADROOM_S
    startup_reserve = _launch_startup_reserve(ctx)
    remaining = (
        float(deadline) - time.monotonic()
        if isinstance(deadline, (int, float))
        else (
            (timeout if timeout is not None else _LAUNCHER_DEFAULT_CONNECT_S)
            + startup_reserve + 5.0 + parent_profile_headroom
        )
    )
    if remaining <= _LAUNCH_SETUP_RESERVE_S + parent_profile_headroom:
        return _transport_timeout_before_submission()
    # A child killed during bridge readiness never prints its receipt, and
    # a connect bound cannot protect that phase: refuse up front when the
    # startup reserve the launch actually needs cannot fit the budget.
    if remaining - parent_profile_headroom < startup_reserve + 1.0:
        return refusal(
            "launch_startup_reserve_exceeds_budget",
            f"Only {display_number(remaining)}s of response budget remain and this "
            f"launch needs about {display_number(startup_reserve)}s of startup before "
            "it can even connect. Retry with a fresh call, or ask the operator to "
            "launch the game from the CLI and delegate its session to you, "
            "then restart this MCP server with that session file.")
    stop_result = None
    if params.get("_stop_existing") and ctx.client.slot_prefix:
        if timeout is not None and timeout > remaining - parent_profile_headroom - startup_reserve:
            return refusal("launch_timeout_exceeds_transport_window",
                           "Requested launch timeout exceeds the remaining synchronous transport window.")
        # The private MCP replaces its selected game. Validate with the same
        # local preflight as CLI launch before surrendering that live process.
        from .session_runtime import check_install_handoff, prepare_session_launch, prepare_launch_options
        from .credentials import CredentialError
        try:
            runtime = getattr(ctx.client, "session_runtime", None)
            if runtime is None:
                raise CredentialError("Private replacement requires its provisioned session")
            prepared = prepare_session_launch(game_id, ctx.games_dir, timeout, isolated=bool(params.get("save_slot")))
            prepare_launch_options(prepared, ctx.client.bridge_url,
                save_slot=params.get("save_slot"), debug=params.get("debug"),
                isolation_root=runtime.data_dir)
            # Launch checks again after stop. An existing refusal must not
            # cost the user the game currently bound to this session.
            check_install_handoff(runtime, prepared.get("install_root"))
        except (CredentialError, OSError, ValueError, TypeError) as exc:
            return refusal("launch_preflight_failed", str(exc))
        if startup_reserve > _LAUNCH_SETUP_RESERVE_S:
            # The readiness probe already failed. Preserve the current game
            # and binding; replacing it cannot repair a dead private bridge.
            return _bridge_unavailable_reply()
        # Stop the bound game: only the call's internal deadlines pass on,
        # not the launch's own arguments.
        stop_result = handle_stop(ctx, {key: value for key, value in params.items()
                                        if str(key).startswith("_")})
        from .action_outcome import action_verdict
        stop_kind = action_verdict(stop_result).kind
        cleanup_unconfirmed = isinstance(stop_result, dict) and stop_result.get("cleanup_unconfirmed") is True
        if stop_kind != "applied" or not _result_succeeded(stop_result) or cleanup_unconfirmed:
            stop_summary = (
                "The prior game's exit is unconfirmed; it may still be running. Stop it again "
                "once it has exited before launching."
                if cleanup_unconfirmed else
                "The prior game's stop is not confirmed; it may already have stopped."
                if stop_kind in {"pending", "unconfirmed"} else
                "The prior game's stop failed or was refused."
            )
            return {
                **stop_result,
                "ok": False,
                "success": False,
                "prior_stop": dict(stop_result),
                "reason": stop_result.get("reason") or "launch_pre_stop_failed",
                "error": (
                    "Did not launch the new game. {} {}"
                ).format(
                    stop_summary,
                    stop_result.get("error")
                    or stop_result.get("output")
                    or "unknown stop failure"
                ),
            }
        _reconcile_applied_timeline_jump(ctx, detach_slot=True)
        # Stopping the old game can take its bridge down too, and it spent
        # budget: measure the startup reserve again and re-check it.
        startup_reserve = _launch_startup_reserve(ctx)
        if isinstance(deadline, (int, float)):
            remaining = float(deadline) - time.monotonic()
            if remaining <= _LAUNCH_SETUP_RESERVE_S + parent_profile_headroom:
                return {
                    "ok": False,
                    "success": False,
                    "prior_stop": dict(stop_result),
                    "reason": "transport_timeout_after_pre_stop",
                    "error": (
                        "The prior game was stopped, but the response budget "
                        "expired before the new game could be launched."
                    ),
                }
    # The child must finish slot registration before its subprocess timeout,
    # and the subprocess must return before the MCP transport deadline. This
    # keeps a timeout unambiguous: it cannot kill the CLI after the game was
    # launched but before the successful launch receipt was printed.
    if remaining - parent_profile_headroom < startup_reserve + 1.0:
        # Reached only after a pre-stop (the first check refused earlier
        # otherwise): the stop consumed budget or took the bridge down.
        return {
            "ok": False,
            "success": False,
            "prior_stop": dict(stop_result),
            "reason": "launch_startup_reserve_exceeds_budget_after_pre_stop",
            "error": (
                f"The prior game was stopped, but only {display_number(remaining)}s of "
                f"response budget remain and the new launch needs about "
                f"{display_number(startup_reserve)}s of startup before it can connect. "
                "Retry with a fresh call."
            ),
        }
    launch_timeout = min(
        (timeout if timeout is not None else _LAUNCHER_DEFAULT_CONNECT_S)
        + startup_reserve + 5.0,
        remaining - parent_profile_headroom,
    )
    # launch_game's connect timer starts after bridge/game startup (up to
    # BRIDGE_READINESS_TIMEOUT_S for the bridge alone when it must be
    # started) and is followed by a bounded setup phase. Reserve enough
    # child process time for all of it instead of making the connect and
    # subprocess deadlines coincide under a slow bridge bootstrap.
    max_connect_timeout = max(0.0, launch_timeout - startup_reserve)
    if timeout is not None and timeout > max_connect_timeout:
        error = (
            f"Requested launch timeout {display_number(timeout)}s exceeds the "
            f"{display_number(int(max_connect_timeout * 1000) / 1000)}s remaining synchronous transport window. "
            "Request a shorter timeout, or ask the operator to launch the game "
            "from the CLI and delegate its session to you, "
            "then restart this MCP server with that session file.")
        if stop_result is None:
            return refusal("launch_timeout_exceeds_transport_window", error)
        # The prior game's stop ran: this call did part of its work.
        return {"ok": False, "success": False, "prior_stop": dict(stop_result),
                "reason": "launch_timeout_exceeds_transport_window",
                "error": "The prior game was stopped. The new game was not launched. " + error}
    # An omitted timeout keeps the launcher's own default connect window
    # unless a transport deadline makes that window longer than the child
    # may live; then the child gets the bounded window explicitly (floored
    # at one second, so a short budget still starts the game and returns
    # its slot receipt instead of being killed mid-connect).
    game_timeout = timeout
    if (
        timeout is None
        and isinstance(deadline, (int, float))
        and max_connect_timeout < _LAUNCHER_DEFAULT_CONNECT_S
    ):
        game_timeout = max(1.0, max_connect_timeout)
    # Pass the client's bridge URL so the game connects to the right bridge.
    ba = _bridge_args(ctx)
    cli_args = [
        "--yes", "--quiet", "--json", *ba,
        "launch",
        # The parent owns all MCP profile work. The child must publish its
        # slot receipt before a potentially slow profile command.
        "--defer-default-profile",
    ]
    if game_timeout is not None:
        cli_args.extend(("--timeout", str(game_timeout)))
    if params.get("save_slot") is not None:
        cli_args.append("--save-slot=" + str(params["save_slot"]))
    debug_flag = params.get("debug")
    if debug_flag is True:
        cli_args.append("--debug")
    elif debug_flag is False:
        cli_args.append("--no-debug")
    cli_args.extend(("--", game_id))
    result = _run_cli(ctx, *cli_args, timeout=launch_timeout, bridge_authority=True)

    def with_prior_stop(failure: dict) -> dict:
        # A replacement's completed stop stays reported when the new launch fails.
        if stop_result is None:
            return failure
        prefix = "The prior game was stopped. "
        if not (failure.get("partial_launch") or failure.get("mutation_may_have_applied")):
            prefix += "The new game was not launched. "
        return {**failure, "prior_stop": dict(stop_result),
                "error": (prefix + str(failure.get("error") or "")).strip()}

    def attach_slot(slot) -> tuple[str, str] | None:
        """Point this client at the child's slot and adopt that launch's
        exact credential; the failure's reason and text when it cannot."""
        _reconcile_applied_timeline_jump(ctx, detach_slot=True)
        # Bind locally to the exact slot named by the child receipt. This
        # performs no bridge read and cannot race another game's registration.
        ctx.client.slot_prefix = f"/{slot}"
        try:
            ctx.client._dynamic_slot_selector = None
            ctx.client._dynamic_slot_resolved_at = None
        except Exception:
            pass
        if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
            return ("launch_attachment_timeout",
                    "the client attachment budget expired")
        # Token resolution is local persistent-state I/O; a failure is
        # reported rather than falling through to a possibly wrong token.
        try:
            # The child persists the exact reservation before publishing its receipt.
            runtime = ctx.client.session_runtime
            runtime.refresh()
            ctx.client.bind_credential(runtime.client(selector=str(slot)).credential)
        except Exception as exc:
            return "launch_token_adoption_failed", f"its token could not be adopted: {exc}"
        return None

    import json
    raw_receipt = result.get("output") or result.get("error")
    try:
        receipt = json.loads(raw_receipt) if raw_receipt else None
    except (TypeError, ValueError):
        receipt = None
    if isinstance(receipt, dict):
        if receipt.get("success"):
            result = {"ok": True, **receipt}
        else:
            partial_slot = receipt.get("slot_id")
            attach_error = None
            if receipt.get("partial_launch") and partial_slot is not None:
                attached = attach_slot(partial_slot)
                receipt = {**receipt, "recovery_attached": attached is None}
                if attached is not None:
                    attach_error = f"This session could not attach to slot {partial_slot}: {attached[1]}."
                    receipt["attachment_error"] = attach_error
            if isinstance(receipt.get("slow_start"), dict) and isinstance(receipt.get("error"), str):
                # The launch child words this for the CLI; say it in this
                # interface's syntax, keeping any later lines.
                from .session_runtime import slow_start_message
                rest = receipt["error"].split("\n")[1:]
                first = slow_start_message(receipt["slow_start"], attached=attach_error is None)
                receipt = {**receipt, "error": "\n".join([first] + rest)}
            if attach_error:
                receipt["error"] = (str(receipt.get("error") or "") + " " + attach_error).strip()
            return with_prior_stop(receipt)
    if not result.get("ok"):
        if result.get("reason") == "cli_timeout":
            return with_prior_stop({
                "ok": False,
                "success": False,
                "partial_launch": True,
                "slot_id": None,
                "game_id": game_id,
                "mutation_may_have_applied": True,
                "retry_safe": False,
                "reason": "launch_acceptance_unknown",
                "session_file": str(ctx.client.session_runtime.path),
                "error": (
                    "The launch process exceeded its response budget after "
                    "it may have started the game. Do not retry launch yet: "
                    "{} ends that launch and its reservation; then launch again."
                ).format(tool_ref("stop", game=game_id)),
            })
        return with_prior_stop(result)

    slot_id = result.get("slot_id")
    if slot_id is None:
        return {
            "error": "Launch succeeded without a slot receipt.",
            "reason": "launch_slot_receipt_missing",
        }

    def partial_launch(error: str, reason: str) -> dict:
        return with_prior_stop({
            "ok": False,
            "success": False,
            "partial_launch": True,
            "slot_id": slot_id,
            "error": error,
            "reason": reason,
        })

    # Adopt the exact launch credential before any profile command.
    attached = attach_slot(slot_id)
    if attached is not None:
        reason, text = attached
        return partial_launch(
            f"Game launched in slot {slot_id}, but {text}.", reason)

    if result.get("profile_error"):
        profile_name = result.get("profile_name") or "default"
        return partial_launch(
            f"Game launched in slot {slot_id}, but profile {profile_name!r} "
            f"failed: {result['profile_error']}",
            "launch_profile_failed",
        )

    profile = params.get("profile")
    if not profile:
        config = ctx.config if ctx.config is not None else (
            _load_config(ctx.games_dir) if ctx.games_dir is not None else _load_config()) or {}
        game_config = (config.get("games") or {}).get(game_id) or {}
        profile = game_config.get("default_profile")
    if profile and result.get("profile_applied") == profile:
        # The quiet JSON child applied the default before emitting its single
        # launch receipt. Do not send the same profile a second time.
        result["profile"] = profile
    elif profile:
        profile_params = {"profile": profile}
        if not params.get("profile"):
            # Like CLI launch: the game's default profile must not switch off
            # the auto-advance this launch turns on. An explicitly
            # requested profile still wins.
            profile_params["_profile_skip_keys"] = {
                "auto_advance": LAUNCH_AUTO_ADVANCE_REASON,
                "auto_advance_on_start": LAUNCH_AUTO_ADVANCE_REASON}
        if isinstance(deadline, (int, float)):
            if time.monotonic() >= deadline:
                return partial_launch(
                    f"Game launched in slot {slot_id}, but profile "
                    f"{profile!r} was not applied before timeout.",
                    "launch_profile_timeout",
                )
            profile_params["_transport_deadline"] = deadline
        pr = handle_set_profile(ctx, profile_params)
        if pr.get("ok"):
            result["profile"] = profile
        else:
            return partial_launch(
                f"Game launched in slot {slot_id}, but profile {profile!r} "
                f"failed: {pr.get('error', 'unknown error')}",
                "launch_profile_failed",
            )
    return result


def _bridge_args(ctx: HandlerContext) -> list[str]:
    """Return --bridge URL args so CLI subprocess uses the same bridge."""
    bridge_url = getattr(ctx.client, "bridge_url", None)
    if bridge_url:
        return ["--bridge", bridge_url]
    return []


def _unconfirmed_launch_identity(ctx: HandlerContext) -> str | None:
    """The session's selected launch whose reservation was never confirmed.

    It has no slot to bind, so a bare stop() names it by its launch identity.
    """
    runtime = getattr(ctx.client, "session_runtime", None)
    try:
        document = runtime.refresh() if runtime is not None else None
    except Exception:
        return None
    if not isinstance(document, dict):
        return None
    identity = document.get("active_reservation")
    record = (document.get("reservations") or {}).get(identity) if isinstance(identity, str) else None
    if isinstance(record, dict) and record.get("slot_id") is None and record.get("status") == "pending":
        return identity
    return None


def handle_stop(ctx: HandlerContext, params: dict) -> dict:
    """Stop a running game."""
    # A misspelled selector (game_id=, slot=) must not fall through to
    # stopping the bound game.
    unknown = sorted(key for key in params
                     if not str(key).startswith("_") and key not in ("game", "format"))
    if unknown:
        return refusal("invalid_arguments", "Did not stop anything: unknown argument {}; name the game "
                       "or slot with game.".format(", ".join(repr(key) for key in unknown)))
    game = params.get("game")
    if "game" in params and not (isinstance(game, str) and game.strip()):
        # Only an omitted selector means the bound game; an empty one is a
        # mistake, not a choice.
        return refusal("invalid_arguments", "Did not stop anything: game is empty; name a game or slot, "
                       "or omit game to stop the bound one.")
    if not game:
        game = getattr(ctx.client, "slot_prefix", "").strip("/") or _unconfirmed_launch_identity(ctx)
        if not game and params.get("_attach_error"):
            # The session's selection could not be bound (several games, an
            # unreadable session): its reason names what is there to stop.
            return refusal("stop_target_unresolved", "Did not stop anything: " + str(params["_attach_error"]))
        if not game:
            return refusal("no_game_bound", "No game bound; specify a game or slot to stop.")
    cmd_args = ["--yes", "--json", *_bridge_args(ctx), "stop"]
    if game:
        cmd_args.extend(("--", game))
    deadline = params.get("_transport_deadline")
    remaining = (
        float(deadline) - time.monotonic()
        if isinstance(deadline, (int, float)) else 90.0
    )
    if remaining <= 0:
        return _transport_timeout_before_submission()
    result = _run_cli(ctx, *cmd_args, timeout=min(90.0, remaining))
    if result.get('reason') == 'cli_timeout':
        # The receipt-producing child may have stopped the game before it was
        # interrupted. Keep the binding and cleanup identity for inspection.
        return dict(result, ok=False, success=False, outcome_unconfirmed=True,
            mutation_may_have_applied=True, retry_safe=False,
            warning='Stop confirmation timed out; the game may already have stopped. '
                    'Inspect the current session before launching another game.')
    output = result.get("output", "")
    receipts = []
    if isinstance(output, str):
        # A CLI diagnostic may precede the JSON receipt. Only a unique
        # successful stop result can authorize detaching this binding.
        for start in re.finditer(r'(?m)^\s*\{', output):
            try:
                body, _end = json.JSONDecoder().raw_decode(output[start.end() - 1:])
            except ValueError:
                continue
            if isinstance(body, dict) and (
                    isinstance(body.get('game_launch_id'), str)
                    or isinstance(body.get('error'), str)):
                receipts.append(body)
    receipt = receipts[0] if len(receipts) == 1 else {}
    if result.get("ok"):
        binding = getattr(getattr(ctx.client, 'credential', None), 'binding', None)
        stopped = receipt.get('game_launch_id') if isinstance(receipt, dict) else None
        if stopped and stopped == getattr(binding, 'game_launch_id', None):
            # An unconfirmed cleanup keeps the binding: its receipt says to
            # stop again, and a plain second stop() must still find the slot.
            _reconcile_applied_timeline_jump(
                ctx, detach_slot=receipt.get('cleanup_unconfirmed') is not True)
        if receipt:
            result = dict(receipt, ok=True)
    elif isinstance(receipt.get('error'), str):
        # A nonzero CLI exit remains a failure, even if a malformed body claims
        # success. Never detach a binding on this path.
        result = dict(receipt, ok=False, success=False)
    return result


def handle_games(ctx: HandlerContext, params: dict) -> dict:
    """List available games."""
    result = _run_cli(ctx, "--json", "games", timeout=10)
    if result.get("ok"):
        import json
        try:
            parsed = json.loads(result["output"])
            return parsed if isinstance(parsed, dict) and isinstance(parsed.get('games'), list) else {"games": parsed}
        except Exception:
            return {"games": result["output"]}
    # Listing games ran nothing in a game: its failure is a refusal (R1-7).
    return refusal(result.get("reason") or "games_unavailable", str(result.get("error") or "Command failed"),
                   **{key: result[key] for key in ("output", "stderr") if result.get(key)})


def handle_set_act_wait(ctx: HandlerContext, params: dict) -> dict:
    """Toggle whether act() automatically follows up with wait()."""
    if "enabled" in params:
        ctx.act_wait = _coerce_bool(params["enabled"])
    return {"act_wait": ctx.act_wait}


def handle_set_profile(ctx: HandlerContext, params: dict) -> dict:
    """Apply a timing profile to the current game."""
    profile = params.get("profile")
    if not profile:
        return refusal("invalid_arguments", "Missing 'profile' parameter")
    config = ctx.config if ctx.config is not None else (
        _load_config(ctx.games_dir) if ctx.games_dir is not None else _load_config()) or {}
    profiles = config.get("profiles") or {}
    if profile == "default":
        # A caller-supplied nonce identifies the mutating profile attempt.
        # Do not let the prerequisite query claim it: bridge idempotency binds
        # each nonce to one exact command signature, so reusing it here would
        # make the subsequent set look like a conflicting command.
        defaults_params = {
            key: value for key, value in params.items()
            if key != "command_nonce"
        }
        defaults_result = _run_transport_bounded_command(
            ctx, "get_defaults", defaults_params)
        if defaults_result.get("reason") == (
            "transport_timeout_before_submission"
        ):
            return defaults_result
        if not defaults_result.get("success") and not defaults_result.get("ok"):
            error = (
                defaults_result.get("error")
                or defaults_result.get("message")
                or "get_defaults_unsupported"
            )
            # The read-only query failed: no profile setting was sent.
            return refusal("profile_defaults_unavailable", f"Cannot query defaults: {error}",
                           profile=profile)
        defaults = defaults_result.get("defaults") or {}
        if not isinstance(defaults, dict):
            return refusal("profile_defaults_unavailable", "Invalid defaults receipt", profile=profile)
        defaults = dict(defaults)
        profile_keys = set()
        for values in profiles.values():
            if isinstance(values, dict):
                profile_keys.update(values.keys())
        if profile_keys:
            defaults = {k: v for k, v in defaults.items() if k in profile_keys}
        if not defaults:
            return {
                "ok": True,
                "profile": profile,
                "applied": [],
                "message": "No profile-relevant defaults to restore.",
            }
        changes = defaults
    elif profile not in profiles:
        available = ", ".join(sorted(profiles)) or "(none)"
        return refusal("invalid_arguments", f"Unknown profile: {profile!r}. Available: {available}")
    else:
        changes = dict(profiles.get(profile) or {})
        if not changes:
            return {
                "ok": True,
                "profile": profile,
                "applied": [],
                "message": f"Profile {profile!r} has nothing to apply.",
            }

    skip_keys = dict(params.get("_profile_skip_keys") or {})
    # The launch's auto-advance is kept only against a profile that would
    # turn it off; one that also turns it on agrees, so it is applied and
    # no "kept" note is shown (CLI and MCP launches alike).
    skip_keys = {key: reason for key, reason in skip_keys.items()
                 if not (reason == LAUNCH_AUTO_ADVANCE_REASON and changes.get(key) is True)}
    skip_keys.update(OPERATOR_SETTING_REASONS)
    if profile == "default":
        # Images (and their capture size, budget and timing) are the
        # operator's choice from a game's profile, not timing: restoring the
        # engine defaults must not switch them off or resize them.
        skip_keys.update({key: "the operator's visual settings" for key in changes
                          if key == "see_visuals" or key.startswith(("visual_", "screenshot_"))})
    # A default-profile row's value is the engine default it did not apply,
    # not the setting that was kept; leave it out there.
    skipped = [{"key": k, "reason": skip_keys[k], **({} if profile == "default" else {"value": v})}
               for k, v in changes.items() if k in skip_keys]
    changes = playback_profile_settings({k: v for k, v in changes.items() if k not in skip_keys})
    # What was kept, and why, is the result's `skipped` rows (the text
    # renders them as one "Kept:" line); the message does not repeat them.
    if not changes:
        message = ("No defaults to restore" if profile == "default"
                   else f"Profile {profile!r} has nothing to apply")
        return {"ok": True, "profile": profile, "applied": [], "skipped": skipped,
                "message": message + "."}

    # Use the live client instead of shelling out to the CLI. Provisioned
    # MCP servers already hold the per-slot token used by act()/wait(); a CLI
    # subprocess may not, which made manual set_profile fail on locked slots.
    result = _run_transport_bounded_command(
        ctx, "set", params, changes=changes)
    if result.get("reason") == "transport_timeout_before_submission":
        return result
    success = bool(result.get("success") or result.get("ok"))
    if not success:
        errors = result.get("errors")
        if isinstance(errors, list) and errors:
            error = "; ".join(str(e) for e in errors)
        else:
            error = result.get("error") or result.get("message") or "Set failed"
        from .action_outcome import action_outcome
        if result.get("reason") == "settings_partly_applied":
            # The game answered: its error names what applied and what
            # failed, and the applied rows stay. Nothing is unconfirmed.
            return {**result, "profile": profile}
        if action_outcome(result) == "unconfirmed":
            # Sent but not confirmed is not a failure: say so, and name the
            # nonce the error refers to.
            nonce = result.get("command_nonce")
            return {
                **result,
                "error": "Profile {!r} was sent, but the game did not confirm it{}: {}".format(
                    profile, " (command_nonce {})".format(nonce) if nonce else "", error),
                "profile": profile,
            }
        return {
            **result,
            "error": f"Set failed: {error}",
            "profile": profile,
        }

    # The bulk set already runs each setting's native side effects. A
    # receipt recovery must only observe it, never submit another activation.
    applied, receipt_error = _validated_setting_application_receipt(
        result.get("applied"), changes)
    if receipt_error:
        return {
            **result,
            "ok": False,
            "success": False,
            "profile": profile,
            "applied": result.get("applied"),
            "reason": "invalid_application_receipt",
            "mutation_may_have_applied": True,
            "error": (
                "Set was confirmed successful but returned an invalid "
                "application receipt: {}. Inspect current settings before "
                "retrying.".format(receipt_error)
            ),
        }
    changed = [
        entry for entry in applied
        if entry.get("old_value") != entry.get("value")
    ]
    change_label = "setting" if len(changed) == 1 else "settings"
    if profile == "default":
        message = (
            f"Restored {len(changed)} {change_label} to defaults"
            if changed else "All settings already at defaults"
        )
    else:
        message = (
            f"Applied profile {profile!r} ({len(changed)} {change_label} changed)"
            if changed
            else f"Profile {profile!r} already applied"
        )
    out = {**result, "ok": True, "profile": profile, "applied": applied,
           "skipped": skipped, "message": message}
    return out


# ---------------------------------------------------------------------------
# Debug handlers (inspect, command)
# ---------------------------------------------------------------------------

def handle_inspect(ctx: HandlerContext, params: dict) -> dict:
    """Return raw game state for debugging."""
    deadline = params.get("_transport_deadline")
    if isinstance(deadline, (int, float)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _transport_timeout_before_submission()
        st = ctx.client.state(timeout=min(5.0, remaining))
    else:
        st = ctx.client.state()
    read_error = getattr(ctx.client, "state_error", None)
    if not st and isinstance(read_error, dict):
        return dict(read_error)
    out: dict[str, Any] = {}
    out["status"] = st.get("status", "unknown")
    out["config"] = st.get("config", {})
    pending = st.get("pending_request")
    if pending:
        out["pending_request"] = pending
    inv = st.get("inventory")
    if inv:
        out["inventory"] = inv
    screen = st.get("screen") or {}
    game_state = st.get("game_state") or {}
    # /state carries stats only inside game_state.
    stats = game_state.get("stats")
    if stats:
        out["stats"] = stats
    screens = st.get("screens") or screen.get("screens")
    if screens:
        out["screens"] = screens
    interactions = st.get("interactions") or game_state.get("interactions") or screen.get("interactions")
    if interactions:
        out["interactions"] = interactions
    # The shim's bounded failure records live only in its inspect receipt.
    # Best effort: a read-only query, skipped when time or transport is short.
    from .format import INSPECT_FAILURE_KEYS
    command = getattr(ctx.client, "command", None)
    budget = (deadline - time.monotonic()) if isinstance(deadline, (int, float)) else 5.0
    if callable(command) and budget > 0.5:
        try:
            receipt = command("inspect", _deadline=time.monotonic() + min(5.0, budget - 0.25))
        except Exception:
            receipt = None
        if isinstance(receipt, dict) and receipt.get("success"):
            for key in INSPECT_FAILURE_KEYS:
                if receipt.get(key):
                    out[key] = receipt[key]
    # Client diagnostics.
    out["slot_prefix"] = getattr(ctx.client, "slot_prefix", None)
    out["bridge_url"] = getattr(ctx.client, "bridge_url", None)
    out["last_request_id"] = getattr(ctx.client, "last_request_id", None)
    return out


def handle_command(ctx: HandlerContext, params: dict) -> dict:
    """Send a generic game command."""
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        return refusal("invalid_arguments", "Missing 'name' parameter")
    args = params.get("args", {})
    if name in {'save', 'load'}:
        refused = _validate_slot_command_arguments(args, name, internal=False)
        if refused is not None:
            return refused
    if not isinstance(args, dict):
        return refusal("invalid_arguments", "Command args must be an object.")
    args = dict(args) if isinstance(args, dict) else {}
    args.pop("_deadline", None)
    reserved = sorted(key for key in args
                      if key in {"self", "ctx", "params", "command_name", "cmd_name"} or str(key).startswith("_"))
    if reserved:
        return refusal("invalid_arguments",
                       "Command argument name(s) reserved by vnflight: {}".format(", ".join(reserved)),
                       command=name)
    if name in {"save", "load", "rewind"}:
        # Raw commands share the named handler's timeline and delivery rules.
        # Only the outer call selects the format that the frontend will render.
        forwarded = dict(args)
        forwarded.pop("format", None)
        for key, value in params.items():
            if key in ("command_nonce", "format") or str(key).startswith("_"):
                forwarded[key] = value
        handler = {"save": handle_save, "load": handle_load, "rewind": handle_rewind}[name]
        return handler(ctx, forwarded)
    return _run_transport_bounded_command(ctx, name, params, **args)


def handle_recover_transport(ctx: HandlerContext, params: dict) -> dict:
    """Inspect or resume receipt delivery without submitting a game action."""
    code, state = ctx.client._get("/transport", timeout=2.0)
    if code != 200 or not isinstance(state, dict):
        if code == 0:
            return _bridge_unavailable_reply(
                detail=state.get("error") if isinstance(state, dict) else None)
        return refusal("transport_status_unavailable",
                       "Transport status could not be read; nothing was changed. Retry the read.")
    if not _coerce_bool(params.get("retry")):
        return {"transport": state}
    health = transport_health(state)
    if health["recovery"] != "manual":
        # Nothing was retried: say so, never report an applied retry.
        # A visible state's own line comes from the transport report.
        restart = health["recovery"] == "restart"
        # The restart wording (bridge restart, or fix and relaunch) is the
        # health message's own; the note only says nothing was retried.
        note = {"none": "Delivery is healthy; nothing needed a retry.",
                "automatic": "Nothing was retried here; delivery retries on its own.",
                }.get(health["recovery"], "Nothing was retried.")
        return refusal("transport_requires_restart" if restart else "transport_retry_not_needed",
                       note, transport=state, message=health["message"], recovery=health["recovery"])
    code, result = ctx.client._post("/transport/retry", {
        "suspension_id": state.get("suspension_id"),
    }, timeout=2.0)
    if code == 0:
        return _bridge_unavailable_reply(
            detail=result.get("error") if isinstance(result, dict) else None)
    if code == 409 and isinstance(result, dict):
        # The bridge refused before setting the retry flag.
        reason = str(result.get("error") or "transport_recovery_refused")
        report = result.get("transport")
        if reason == "transport_suspension_changed":
            return refusal(reason, "Transport status changed before the retry; nothing was retried. "
                                   "Call {} to read it again.".format(tool_ref("recover_transport")))
        report = report if isinstance(report, dict) else state
        return refusal(reason, transport_health(report)["message"], transport=report)
    if not isinstance(result, dict):
        result = {"error": "transport_recovery_unconfirmed"}
    return {**result, "transport": state}


def _run_readonly_command(ctx: HandlerContext, command: str, params: dict, **args) -> dict:
    """A lost query reply is a failed read, never an uncertain mutation."""
    from .action_outcome import action_verdict
    result = _run_transport_bounded_command(ctx, command, params, **args)
    if not isinstance(result, dict):
        return result
    if action_verdict(result).kind in {"pending", "unconfirmed"}:
        return dict(ok=False, success=False, command=command, read_only=True,
                    transaction_state="read_unavailable", _tool_error=True,
                    reason="query_unavailable", query_reason=result.get("reason"),
                    mutation_may_have_applied=False, retry_safe=True,
                    error="The query result was not received. Retry the same read-only query.",
                    retry_guidance="Retry this query; no command_nonce is needed.")
    return dict(result, read_only=True)


def handle_progress(ctx: HandlerContext, params: dict) -> dict:
    """Query game progress — story beats, key choices, current phase."""
    return _run_readonly_command(ctx, "progress", params)


def _save_time_text(value) -> str:
    """When the slot was saved, in local time like the game's own slots."""
    if type(value) not in (int, float):
        return ""
    try:
        return time.strftime(", saved %Y-%m-%d %H:%M:%S", time.localtime(value))
    except (OverflowError, OSError, ValueError):
        return ""


def _other_copies_note(owner) -> str:
    """A slot whose shown save is yours, but an older copy in another save folder is not."""
    whose = {"player": "the player's", "slot": "another vnflight slot's"}.get(owner)
    if whose is None:
        return ""
    return " (an older copy in another save folder is {}; {} replaces it too)".format(
        whose, tool_ref("save", slot=..., overwrite=True, other=True, phrase=False))


def handle_saves(ctx: HandlerContext, params: dict) -> dict:
    """List bounded metadata from the game's current save namespace."""
    offset, limit = params.get("offset", 0), params.get("limit", 50)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        return refusal("invalid_arguments", "Use integer offset >= 0 and limit between 1 and 100.",
                       read_only=True)
    result = _run_readonly_command(ctx, "saves", params, offset=offset, limit=limit)
    if not isinstance(result, dict):
        return dict(success=False, read_only=True, reason="invalid_save_list",
                    error="The save-list reply could not be read.", _tool_error=True)
    if result.get("success") is True:
        rows = result.get("saves", [])
        if (not isinstance(rows, list) or len(rows) > limit
                or any(not isinstance(row, dict) or not isinstance(row.get("slot"), str)
                       or not isinstance(row.get("name", ""), str) for row in rows)):
            return dict(success=False, read_only=True, reason="invalid_save_list",
                        error="The save-list reply could not be read.", _tool_error=True)
        quick_load = result.get("quick_load_slot")
        # A shared save store lists this slot's saves, then other vnflight
        # slots', then the player's; an isolated one has no such split.
        shared = type(result.get("own_total")) is int
        load_other = tool_ref("load", slot=..., other=True, phrase=False)
        headings = {"own": "Your saves (pass slot to load):",
                    "slot": "Other vnflight slots' saves (load one with {}):".format(load_other),
                    "player": "The player's saves (load one with {}):".format(load_other)}
        quick_other = shared and result.get("quick_load_owner") not in (None, "own")
        # A load without slot loads the newest quick save; another's needs other.
        bare_load = tool_ref("load", other=True) if quick_other else tool_ref("load")
        marker = " (newest quick save: {} without slot loads it)".format(bare_load)
        lines = [] if shared else ["Save slots (pass slot to load):"]
        if shared and offset == 0:
            lines.append(headings["own"])
            if result["own_total"] == 0:
                lines.append("(none yet)")
        group = "own" if shared and offset == 0 else None
        for row in rows:
            if shared and row.get("owner") in headings and row["owner"] != group:
                group = row["owner"]
                lines.append(headings[group])
            lines.append("{} — {}{}{}{}".format(json.dumps(row["slot"], ensure_ascii=False),
                                                render_game_label(row.get("name") or "(unnamed)"),
                                                _save_time_text(row.get("time")),
                                                marker if row.get("quick_load") is True else "",
                                                _other_copies_note(row.get("other_copies"))))
        if not rows:
            lines.append("(no saves on this page)")
        if isinstance(quick_load, str) and quick_load and not any(
                row.get("quick_load") is True for row in rows):
            # The slot a bare load picks, also when another page lists it.
            lines.append("Without a slot, {} loads the newest quick save, {}.".format(
                bare_load, json.dumps(quick_load, ensure_ascii=False)))
        if result.get("next_offset") is not None:
            lines.append("More saves: next page at offset {}.".format(result["next_offset"]))
        result = dict(result, text="\n".join(lines))
    return result


def handle_save_scan(ctx: HandlerContext, params: dict) -> dict:
    """Read-only scan for saves that may contain vnflight shim references."""
    path = params.get("path")
    if not path:
        return refusal("invalid_arguments", "Missing 'path' parameter")
    try:
        from .save_scan import bounded_save_scan
        from pathlib import Path
    except Exception as exc:
        return refusal("save_scan_unavailable", f"save scan unavailable: {exc}")
    if not isinstance(path, str) or path.replace("\\", "/").startswith(("//", "/??/")):
        return refusal("invalid_arguments", "Provide a local save folder without a network or device prefix.")
    root = Path(path).expanduser()
    recursive = bool(params.get("recursive", False))
    return bounded_save_scan(root, recursive)


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Callable[[HandlerContext, dict], dict]] = {
    # Gameplay.
    "wait": handle_wait,
    "act": handle_act,
    "adjust": handle_adjust,
    "drag": handle_drag,
    "input_text": handle_input_text,
    "screenshot": handle_screenshot,
    "state": handle_state,
    "transcript": handle_transcript,
    "back": handle_back,
    "back_all": handle_back_all,
    "advance": handle_advance,
    "rewind": handle_rewind,
    "replay": handle_replay,
    "save": handle_save,
    "saves": handle_saves,
    "load": handle_load,
    "auto_skip": handle_auto_skip,
    "set_act_wait": handle_set_act_wait,
    "sections": handle_sections,
    "info": handle_info,
    # Lifecycle.
    "launch": handle_launch,
    "stop": handle_stop,
    "games": handle_games,
    "set_profile": handle_set_profile,
    # Debug.
    "inspect": handle_inspect,
    "command": handle_command,
    "progress": handle_progress,
    "recover_transport": handle_recover_transport,
    "save_scan": handle_save_scan,
}


def handle_tool(ctx: HandlerContext, name: str, params: dict, *, admission_check=None) -> dict:
    """Dispatch one public tool call under a presentation ownership scope."""
    from .action_outcome import finalize_action_result
    if isinstance(params, dict):
        fmt = params.get("format")
        if fmt is None:
            fmt = getattr(ctx, "output_format", "text")
        # Handlers compose text, quiet or json (debug is json's full
        # envelope). Any other value would deliver rows no reply renders.
        from .result_json import handler_format
        normalized = handler_format(fmt)
        if normalized not in ("text", "quiet", "json"):
            return finalize_action_result(refusal(
                "invalid_argument", "Invalid format; use text, quiet, json or debug.", _tool_error=True))
        if "format" in params or normalized != fmt:
            params = dict(params, format=normalized)
    result = _dispatch_tool(ctx, name, params, admission_check=admission_check)
    if name in ("act", "wait", "advance", "back", "back_all", "load"):
        _name_menu_page_controls(ctx, result)
    return finalize_action_result(result)


def _game_menu_page_note() -> str:
    return ("A game menu page is open and waits for one of its controls; use {} on one of them, "
            "or {} to return.".format(tool_ref("act"), tool_ref("back")))


def _nothing_numbered_refusal(idx: object, data: dict) -> dict:
    """A number with nothing numbered: on a game-menu page (the state read's
    own lifecycle context) point at its controls, never at wait or advance,
    which that page refuses."""
    if ((data or {}).get("_lifecycle") or {}).get("context") == "game_menu":
        return refusal("nothing_numbered",
                       "Nothing is numbered on this game menu page; nothing was submitted. "
                       + _game_menu_page_note() + " (target {})".format(idx),
                       _nothing_numbered_at_act=True)
    return refusal("nothing_numbered",
                   "Did not act — nothing is numbered right now "
                   "(narration in progress or controls disabled). Use {} or {}, or "
                   "{} by label for UI buttons. (target {})".format(
                       tool_ref("wait"), tool_ref("advance"), tool_ref("act"), idx),
                   _nothing_numbered_at_act=True)


# Screens the stock game menu draws its pages and navigation on.
_GAME_MENU_PAGE_OWNERS = frozenset({
    "game_menu", "history", "save", "load", "preferences", "about", "help", "file_slots"})
_GAME_MENU_PAGE_SCREENS = _GAME_MENU_PAGE_OWNERS | {"navigation", "menu"}


def _name_menu_page_controls(ctx: HandlerContext, result: object) -> None:
    """On a game-menu page, point at its controls, not at wait or advance.

    Previously, after `act history` in game or `act Load` at the title the
    reply said "No choice yet; call wait()", and a numeric act there said to
    use wait or advance; the page waits for one of its controls or back(),
    and advance is refused there. Only when one of those notes is about to
    be shown and a listed button sits on a game-menu screen (a cheap signal
    already in the reply: an in-game HUD never pays), one read of the live
    context confirms the page; it changes no client state.
    """
    from .act_settle import act_story_handback_hint
    if not isinstance(result, dict):
        return
    hint = act_story_handback_hint()
    warning = result.get("warning") if isinstance(result.get("warning"), str) else ""
    if hint not in warning:
        return
    rows = (result.get("_data") or {}).get("buttons") or ()
    if not any(isinstance(row, dict) and str(row.get("screen") or "") in _GAME_MENU_PAGE_SCREENS
               for row in rows):
        return
    try:
        code, raw = ctx.client._get("/context", timeout=1.0)
    except Exception:
        return
    if code != 200 or not isinstance(raw, dict) or (raw.get("context") or {}).get("context") != "game_menu":
        return
    note = _game_menu_page_note()
    # The page's own note may already be there: say it once.
    result["warning"] = " ".join(warning.replace(hint, "" if note in warning else note).split())


_REFUSAL_LOG_TOOLS = frozenset({"act", "drag", "adjust", "input_text"})
# Per-call refusal evidence: {"shown": table chosen from, "preread": surface
# the act checked}. Set by public_handler inside the presentation lane.
_ACT_REFUSAL_CAPTURE = ContextVar("vnflight_act_refusal_capture", default=None)


def _record_refusal_evidence(ctx: HandlerContext, name: str, arguments, capture: dict, result) -> None:
    """Build the immutable record now; a background writer stores it."""
    try:
        from .action_outcome import finalize_action_result
        from .format import presented_controls
        from .refusal_log import record_refusal
        preread = capture.get("preread")
        current = None
        if preread is not None:
            current = dict(controls=presented_controls(*preread),
                           decision=presentation_decision(preread[0]))
        record_refusal(ctx.client, name, arguments if isinstance(arguments, dict) else {},
                       capture.get("shown"), finalize_action_result(result), current=current)
    except Exception:
        pass  # diagnostics never alter an action result


# Arguments the MCP schema takes as a string or an integer.
_INTEGER_SELECTOR_ARGUMENTS = {
    "act": ("target",), "adjust": ("target",), "drag": ("source", "target"),
    "save": ("slot",), "load": ("slot",),
}


def _dispatch_tool(ctx: HandlerContext, name: str, params: dict, *, admission_check=None) -> dict:
    if not isinstance(params, dict):
        return refusal('invalid_arguments', 'Tool arguments must be an object.')
    invalid = _command_nonce_argument_error(params)
    if invalid is not None:
        return invalid
    # Checked before anything is sent: an act with timeout=inf once ran in
    # the game and then reported itself as not sent.
    if name in {'wait', 'input_text', 'act', 'adjust', 'drag'}:
        invalid = _timeout_argument_error(params)
        if invalid is not None:
            return invalid
    if name == 'command' and (not isinstance(params.get('name'), str) or not params['name'].strip()
                              or not isinstance(params.get('args', {}), dict)):
        return refusal('invalid_arguments', 'Command requires a nonempty name and object args.')
    if name == 'command' and params['name'] in {'save', 'load'}:
        # The named tool's integer-to-text selector rule (save(slot=3) is "3").
        raw_args = params.get('args', {})
        selectors = [key for key in _INTEGER_SELECTOR_ARGUMENTS.get(params['name'], ())
                     if type(raw_args.get(key)) is int]
        if selectors:
            params = dict(params, args=dict(raw_args, **{key: str(raw_args[key]) for key in selectors}))
        invalid = _validate_slot_command_arguments(params.get('args', {}), params['name'], internal=False)
        if invalid is not None:
            return invalid
    handler = _HANDLERS.get(name)
    if not handler:
        return refusal("unknown_tool", f"Unknown tool: {name}")
    if name == 'state':
        # One reply shape: the screen and the status line. ``brief`` is a
        # composition option of internal state reads, not the tool's.
        params = {key: value for key, value in params.items() if key != 'brief'}
    # A composite command (load --wait, cmd ... --wait, back_all --wait, ...)
    # shows the screen once, in the wait that follows its action: an applied
    # action's reply then carries no screen and binds or delivers nothing.
    screen_deferred = bool(params.get('_screen_deferred'))
    if name != "advance" and '_screen_deferred' in params:
        params = {key: value for key, value in params.items() if key != '_screen_deferred'}
    if name == "wait":
        params = dict(params, _public_wait=True)
        if params.get("timeout") is None:
            params["timeout"] = CALL_BUDGET_SECONDS - 10.0
    selectors = _INTEGER_SELECTOR_ARGUMENTS.get(name, ())
    if any(type(params.get(key)) is int for key in selectors):
        # An integer is its digit string (save(slot=3) is slot "3"): one text
        # form from here on, so act(target=3) resolves exactly as "3" does on
        # every frontend, including the by="auto" ambiguity refusal.
        params = dict(params, **{key: str(params[key]) for key in selectors
                                 if type(params.get(key)) is int})
    if (name in ('act', 'adjust') and params.get('result_timeout') is None
        and params.get('timeout') is None):
        # Same hard maximum as wait(); the deadline the frontend stamps (MCP
        # call budget) still bounds it. The CLI sends timeout=None when the
        # flag is omitted; an explicit 0 is kept.
        # adjust settles like act (story, idle return). drag keeps 60 s: it
        # polls only for its own receipt, with no idle return, so a lost
        # receipt must not hold the call for the whole budget.
        params = dict(params, result_timeout=CALL_BUDGET_SECONDS - 10.0)
    def public_handler(context, arguments):
        # Frontend recovery can change while this call waits for its worker.
        # Check inside the existing lane, before consuming or mutating state.
        if admission_check is not None:
            refused = admission_check()
            if refused is not None:
                return refused
        # The tools that return story release images. A raw save/load command
        # runs the named tool's handler, so it releases what that tool does.
        routed = arguments['name'] if name == 'command' and (arguments or {}).get('name') in {'save', 'load'} else name
        visual = getattr(context, 'visual_delivery', None) if routed in {
            'act', 'wait', 'state', 'input_text', 'advance', 'back', 'back_all',
            'load', 'rewind', 'replay', 'drag', 'adjust'} else None
        visual_scope = visual.scope(context.client) if visual is not None else None
        visual_boundary = visual.begin(context.client, arguments) if visual is not None else None
        # Nested state/wait renders are candidates, not delivery. Publish only
        # the final response while still holding the presentation lane.
        epoch = context._presentation_lane_epoch
        # Refusal evidence is captured per call, inside the lane:
        # the table this call chose from, then the surface its act checked.
        capture = None
        if name in _REFUSAL_LOG_TOOLS:
            capture = dict(shown=table_record(context.client))
        # A composite command's action shows no screen when it applies: its
        # reads record nothing, unless the reply turns out to show it.
        held = HeldRead() if screen_deferred else None
        window = None
        if name in ("wait", "act", "input_text", "adjust", "advance"):
            start = time.monotonic()
            cap = story_handback_seconds(CALL_BUDGET_SECONDS, _story_window(context))
            window = _StoryWindow(start, min(cap, STORY_READ_SECONDS), WAIT_IDLE_SECONDS)
            # Hard transport bound independent of any shorter configured hand-back.
            end = start + min(CALL_BUDGET_SECONDS - 10.0, STORY_CAP_SECONDS)
            for key in ("_result_deadline", "_transport_deadline", "_response_deadline"):
                if isinstance(arguments.get(key), (int, float)):
                    end = min(end, arguments[key])
            explicit = arguments.get("timeout")
            if name == "input_text" and type(explicit) in (float, int) and 0 < explicit < STORY_CAP_SECONDS:
                end = min(end, start + explicit)
            arguments = dict(arguments, _result_deadline=end)
        capture_token = _ACT_REFUSAL_CAPTURE.set(capture)
        token = _COMPOSING_PUBLIC_RESPONSE.set(_COMPOSING_PUBLIC_RESPONSE.get() + 1)
        clock_token = _STORY_READ.set(window)
        try:
            with private_read(context.client, hold=held) if held is not None else contextlib.nullcontext():
                result = handler(context, arguments)
        finally:
            _STORY_READ.reset(clock_token)
            _COMPOSING_PUBLIC_RESPONSE.reset(token)
            _ACT_REFUSAL_CAPTURE.reset(capture_token)
        if capture is not None:
            _record_refusal_evidence(context, name, arguments, capture, result)
        # One publication for every reply: a sections read publishes the
        # numbers it showed, game information and a composite command's
        # applied action publish nothing, every other reply folds and
        # publishes its screen (presented_table.publish).
        kind = reply_kind(name, result, screen_deferred=screen_deferred)
        if held is not None and kind != "deferred":
            held.apply(context.client)
        result = publish(context, result, kind=kind, tool=name, fold_as=routed,
                         arguments=arguments, epoch=epoch)
        if kind not in ("screen", "deferred"):
            return result
        # A deferred reply is still this action's reply: its receipt line and
        # the images of the story it delivered are shown here, once.
        _plain_settling_continuation(context, arguments, result)
        _choose_wait_guidance(result)
        # Back carries the restored frame in its receipt. Use only the
        # controls published with this reply, without another screen read.
        if result.get("buttons") and (
                (name == "act" and result.get("transaction_state") == "settled")
                or (name == "back" and result.get("presentation_ready") and _result_succeeded(result))):
            data = result.get("_data") or {}
            if (data.get("_title_controls")
                    and not any(result.get(key) for key in ("pending", "error", "brief", "warning", "stream_closed"))):
                _add_title_guidance(result, data, data["_title_controls"], drawn=True)
        if name in ("wait", "act", "back"):
            _number_title_hint(context, result, epoch)
        if name == "wait":
            _note_superseded_action(context, arguments, result)
        # Only a text render shows the receipt line; a JSON response must not
        # hide it from the recovery wait that follows.
        if (arguments or {}).get("format", context.output_format) in ("text", "quiet"):
            _mark_rendered_receipt(context, result)
        if visual is not None:
            def attach_images(final, *, save=True):
                if isinstance(final, dict) and (
                        final.get('recovery_required') or final.get('reason') == 'bridge_unavailable'
                        or _pending_outcome_lost_to_outage(context, final)):
                    # Outage/recovery wording is finalized below, after the lane exits.
                    # Leave optional images unread rather than cache an earlier verdict.
                    return final
                return visual.attach(context, final, visual_scope, arguments, boundary=visual_boundary,
                                     tool_name=name, save=save)
            from .presentation_lane import after_public_flush
            # Rows released at the lane's flush anchor images too, and the
            # visual cursor is checkpointed with the reader after it.
            if not after_public_flush(lambda final: attach_images(final, save=False)):
                result = attach_images(result)
        return result
    result = run_public_tool(ctx, name, params, public_handler)
    if isinstance(result, dict) and result.get("recovery_required"):
        from .presentation_lane import recovery_guidance
        # Bridge diagnostics describe the operation; frontend guidance reflects
        # the tools this session can actually call.
        result["message"] = recovery_guidance(ctx)
    if isinstance(result, dict) and result.get("reason") == "bridge_unavailable":
        from .action_outcome import action_outcome
        from .presentation_lane import bridge_outage_message
        # One outage result for every tool, worded for this session's tools.
        # A resumed nonce did nothing now, but its earlier outcome is unknown.
        result["error"] = bridge_outage_message(ctx, refused=action_outcome(result) == "refused")
    elif isinstance(result, dict) and _pending_outcome_lost_to_outage(ctx, result):
        from .presentation_lane import bridge_outage_message
        # A pending or unconfirmed action keeps its outcome, but "still
        # settling, call wait again" is not true of a bridge that is down.
        nonce = result.get("action_nonce") or (result.get("transaction") or {}).get("action_nonce")
        result["warning"] = bridge_outage_message(ctx, refused=False) + (
            " Then continue with {}.".format(_wait_ref(nonce)) if nonce else "")
    if name in ("wait", "act", "state", "advance", "input_text", "recover_transport"):
        _finish_stream_reply(ctx, result)
    return result


# Receipt-read failures of an earlier action, not of this call's own work.
_OUTAGE_OBSERVATION_REASONS = frozenset({
    "transaction_read_timeout", "bridge_unreachable", "action_observation_failed"})


def _pending_outcome_lost_to_outage(ctx, result) -> bool:
    from .action_outcome import action_outcome
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    reason = result.get("reason") or transaction.get("reason")
    unreachable = getattr(ctx.client, "bridge_unreachable", None)
    return (reason in _OUTAGE_OBSERVATION_REASONS and action_outcome(result) in {"unconfirmed", "pending"}
            and callable(unreachable) and unreachable())
