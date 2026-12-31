#!/usr/bin/env python3
"""vnflight bridge server.

HTTP server that brokers game state between a Ren'Py game (running the
vnflight.rpy shim) and external clients (CLI, MCP, agents).

The bridge is intentionally "dumb" — it holds state, forwards events,
and accepts actions.  It has no opinion about who or what is playing.

All dependencies are stdlib-only.  Can be run standalone::

    python -m vnflight.bridge [--host HOST] [--port PORT]
"""

from __future__ import annotations

from typing import List, Optional, Set

from .game_ids import game_identity_key
from .process_ownership import (
    pid_state, read_owned_process, owned_process_state,
    capture_registered_process, process_lifetime_state, tcp_connection_owned_by, ConnectionNotListed,
)
from .shim_transport import ShimTransportWindow
from .input_contract import public_input_record

import argparse
import base64
import copy
import hashlib
import ipaddress
import io
import itertools
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext, ExitStack
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Any
from urllib.parse import parse_qs, urlparse

from .decision import BINDING_FIELDS, decision_interactions, decision_target_key
from .action_outcome import TERMINAL_UNKNOWN_COMMAND_REASONS
from .shim_schema import transport_health, bridge_error_payload
from . import __version__
from .reservations import ReservationAuthority, ReservationError, BoundedLock, Busy
from .credentials import reject_token_arguments, credential_bridge_url, is_loopback_address
from .log_retention import note_owned_log, prune_owned_logs
from .passive_storage import PassiveSnapshotStore
from .visual_history import VisualHistory
from .archive_retention import (
    ArchivedTranscript, note_journal_owner, prune_orphan_journals, retire_journal_marker,
    create_archive_retention_scope, publish_archive_retirement, retired_index_marker,
    _decode_archive_index_entry,
)
from .delivery_ownership import _DECISION_EVENT_TYPES, _VISIBLE_STORY_EVENT_TYPES
from .diagnostics import DiagnosticLog, diagnostic
from .durability import DurabilityWriter, storage_error_text, write_behind
from .shim_schema import (
    write_refusal, ACTIONABLE_ITEM_FIELDS, ACTIONABLE_REQUEST_FIELDS,
    ACTIONABLE_REQUEST_TARGET_FIELDS, SHIM_PROTOCOL_VERSION, SHIM_OPERATION_LOCK_TIMEOUT,
    SHIM_COMMAND_POLL_MARGIN,
)
from .jsonl_store import JsonlStore
from .admission_outcome import (
    AdmissionOutcome, ApplicationEvidence, SlotLifecycle,
    TransactionJournalError, GenerationTransitionError, operation_error_class,
)
from .reset_outcomes import summarize_reset
from .act_settle import navigation_receipt_is_nonstory
from .action_outcome import DELIVERY_NOT_SENT, DELIVERY_QUEUED, DELIVERY_SENT, DELIVERY_UNKNOWN
from .action_surface import (
    CHOICE_CONTENT_LABEL_FIELDS, CHOICE_CONTENT_VOLATILE_FIELDS, action_request_signature,
    action_screen_signature, actionable_request_content_signature, actionable_request_signature,
    actionable_request_surface, actionable_screen_signature, choice_screen_content_signature,
    enabled_button_content_signature, normalize_choice_content_label,
    project_bridge_actionable_items, project_choice_content_items, request_decision_id,
)
from .reset_policy import RESET_FIELDS, RESET_POLICY
from .slot_transactions import (
    ACTION_EVENT_TYPES, ACTION_OUTCOME_EVENT_TYPES, ACTION_TRAILING_EVENT_TYPES,
    ACT_PROCESS_CLOCK_FIELDS, GenerationFence, MAX_REWIND_LANDINGS, REWIND_LANDING_ROWS,
    SUPERSEDING_COMMANDS, abandon_rewind_landing, act_receipt_mode, apply_drag_receipt_record,
    bridge_expiry_deadline, build_transaction_view, capture_rewind_landing,
    check_post_settle_attribution, click_render_failure, click_render_unconfirmed,
    command_replay_signature, compact_transaction_record, decide_act_receipt, dispatch_exit_error,
    fail_click_observation_record, fail_drag_observation_record, finalize_transaction_if_quiet,
    is_final_act_receipt, mark_settled_window, retire_act_record, revoke_released_admission_record,
    settle_transaction_record, shim_heartbeat_alive, touch_transaction, transaction_holds_admission,
    transaction_pending, transaction_settle_grace, transaction_without_process_clocks,
)
from .slot_admission import (
    ADMISSION_DEADLINE_UNSET, build_decision_binding, commit_act_admission, decision_timeline,
    decide_expired_queued_commands, expire_stale_head_acts, expire_stale_transactions,
    finalize_act_dispatch_locked, held_line_successor, is_act_decision_current, lease_head_command,
    observe_generic_command, observe_transaction_settle, preflight_act_admission,
    prepare_act_candidate, prepare_act_envelope, record_transaction_event, submit_generic_command,
    supersede_for_command, trim_command_admissions, withdraw_held_line_record,
)
from .slot_ingest import (
    LATE_ROW_TYPES, MAX_CARRIED_STORY_ROWS, PROGRESS_KEYS, apply_frame_readback, at_menu_screen,
    back_decision_is_live, back_presentation_is_current, build_request_identity,
    cancel_queued_commands, capture_live_progress, choice_resolution_for_logical_id,
    classify_slot_request_kind, compute_excess_request_keys, compute_final_story_rows,
    compute_history_rows, decide_ending_request, decide_event_ingest_gate,
    decide_retained_command_result, decide_retry_transport, decide_story_entry_request_retirement,
    discard_queued_loads, find_post_render_choice_update, infer_endings_allowed,
    interrupted_command_result, is_terminal_input, prepare_screen_content, progress_sample_current,
    project_archived_state_response, project_command_result_view, project_effective_game_state,
    project_input_result_response, project_screen_response, project_transport_status,
    record_input_outcome, remember_load_receipt, request_is_gameplay_evidence,
    reset_passive_overlay_state, resolve_anomaly_latch, retain_passive_overlay_resume,
    retire_menu_controls, retire_nested_request, story_is_gameplay_evidence, submit_input,
    truncate_state_transcript_response, validate_and_merge_transport_report, validate_ingest_event,
)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


_ACT_PROCESS_CLOCK_FIELDS = ACT_PROCESS_CLOCK_FIELDS


_DECISION_DEADLINE_UNSET = object()


def _bridge_expiry_deadline(expires):
    """Translate an optional wire epoch exactly once on process admission."""
    return bridge_expiry_deadline(expires, now_mono=time.monotonic(), now_wall=time.time())


_transaction_without_process_clocks = transaction_without_process_clocks


_command_replay_signature = command_replay_signature


_UNSUPPORTED_LEGACY_ACTION = (
    "Legacy action delivery only accepts text input. "
    "Use the nonce-bound act command for choices and buttons."
)


# Event types that prove the script is running again after an anomaly: a
# say statement, a menu, an input prompt, or a lifecycle boundary. Scrapes
# (screen_content, screen_text) are deliberately excluded: the exception
# screen itself is scraped, and must not count as progress.
_ANOMALY_RESOLVING_EVENTS = frozenset({
    "dialogue", "narration", "choice_request", "input_request", "game_started", "game_resumed",
    "left_to_title", "gameplay_confirmed", "process_exiting", "process_gone",
})


# Rows a restart carries from its last decision on: every row the format layer
# renders as story or status. Passive snapshots and bookkeeping stay behind.
_CARRIED_STORY_EVENT_TYPES = _VISIBLE_STORY_EVENT_TYPES | frozenset({
    "notification", "text_overlay", "stats_update", "inventory_update",
    "user_choice", "request_resolved", "choice_resolved", "ending",
})


def default_logs_dir() -> str:
    """Journal directory of a GameState built without a storage directory.

    The test suite points this at a per-test temporary folder: the
    working-directory default gathered 143,000 journals in one clone.
    """
    return os.path.join(os.getcwd(), "bridge", "logs")


class GameState:
    """Thread-safe container for the entire game state."""

    @property
    def lifecycle(self):
        if self._slot_phase != SlotLifecycle.OPEN:
            return self._slot_phase
        if self._generation_fence is not None:
            return (SlotLifecycle.FAULTED if self._generation_fence.state == 'faulted'
                    else SlotLifecycle.FENCED)
        return SlotLifecycle.OPEN

    def _phase_open_locked(self):
        """Only permanent closure may be returned as a closed-slot refusal."""
        if self._slot_phase == SlotLifecycle.SEALING:
            raise Busy(not_applied=True)
        return self._slot_phase == SlotLifecycle.OPEN

    _STREAM_CLOSED_MESSAGE = ("The game process has exited; nothing new can run. "
                              "Read state or wait for its final lines.")

    def _stream_closed_locked(self):
        """After process_exiting/process_gone no new submission can execute.

        Retries of admitted nonces are answered before this check, so receipt
        and continuation reads stay open.
        """
        return self.status == "ended"

    def __init__(self, storage_dir: str | None = None) -> None:
        self._lock = threading.Lock()
        self._durability = DurabilityWriter()
        self._acceptance_tickets = {}
        self._snapshot_tickets = {}
        self._event_tickets = {}
        self._transaction_read_pins = {}
        self.instance_id = secrets.token_hex(16)
        self.transcript_floor = 1
        self.transcript_floor_reason = "reset"
        self._storage_dir = storage_dir

        # The actual PID of the game process as reported by the mod.
        self.game_pid: int | None = None
        self.game_process: dict | None = None
        self.game_process_lifetime: dict | None = None
        self.shim_protocol_version: int = SHIM_PROTOCOL_VERSION
        # Last successful /slots/assign provenance. Reservation ownership by
        # itself is not registration proof: a dead slot can retain its token.
        self.registration_launch_id: str | None = None
        # True only when the bridge saw the reported PID hold the registering
        # connection; the launcher adopts no other registration.
        self.process_verified = False
        self.registered_at: float | None = None
        # Full ordered list of game events (capped to prevent unbounded growth).
        self.transcript: list[dict[str, Any]] = []
        self._max_transcript: int = 2000  # Keep last N events.
        # Passive-overlay snapshot rows are stored as deltas; every read of
        # the transcript goes through _transcript_rows_locked.
        self._passive_store = PassiveSnapshotStore()

        # The currently pending request (choice_request / input_request).
        # None when no interaction is pending.
        self.pending_request: dict[str, Any] | None = None

        # Text input leased to the shim via GET /action until native confirmation.
        self.pending_action: dict[str, Any] | None = None

        # Commands submitted by external clients, waiting to be consumed
        # by the Ren'Py mod via GET /command.  A small bounded FIFO —
        # the old single-slot mailbox silently dropped the first command
        # when a second arrived before the shim's poll, even though the
        # first caller had already been told "submitted".
        self.pending_commands: list[dict[str, Any]] = []
        # Idempotency memory for command submissions carrying a "nonce".
        # A transport-timeout retry (client re-sends the SAME logical
        # command after a lost HTTP response) must NOT enqueue twice — a
        # duplicate act would apply the choice again once the shim polls.
        # Maps nonce -> canonical command signature plus its first ack.
        # Identical retries observe the existing lease or retained receipt;
        # they cannot recreate execution after a command leaves the queue.
        # Bounded LRU; nonce-less commands are unaffected.
        self._recent_command_nonces: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._command_replay_epoch = 0
        self._command_replay_floor = 0
        self._command_timeline_floor = 0
        self._command_settings_floor = 0
        self._back_epoch = 0
        self._shim_transport = ShimTransportWindow()
        self._shim_timeline_serial = None
        self._shim_interaction_owner = None
        self._target_occurrence_serial = 0
        self._target_occurrences = {}
        self._back_dispatch_serial = 0
        # Lease stamps identify one serve of a command; see _lease_stamp_locked.
        self._last_lease_stamp = float('-inf')
        # A nonce-bearing non-act result may be replayed after the shim loses
        # the original HTTP acknowledgement. Keep the first delivered receipt
        # authoritative so retrying delivery cannot duplicate transcript rows.
        # Act results retain their richer transaction-level late-event audit.
        # This is scoped to one retained transcript generation. A story reset
        # clears both the transcript and this ledger so a lost pre-reset
        # receipt can be replayed into the new authoritative window once.
        self._delivered_command_result_nonces: "OrderedDict[str, dict]" = OrderedDict()
        # Retries from the ordered shim outbox reuse their source occurrence.
        # Dedup that transport identity for every event type, including act
        # results whose later semantic replays retain transaction diagnostics.
        self._delivered_source_events: "OrderedDict[tuple[str, int], None]" = OrderedDict()
        # Highest accepted story position per shim source: a row below it was
        # overtaken by later rows, so it arrived late.
        self._source_high_water: "OrderedDict[str, int]" = OrderedDict()
        self.restoration: dict[str, Any] | None = None
        self.timeline_boundary: dict[str, Any] | None = None
        # (reset_generation, first sequence number) of the run a reset began.
        self._generation_first_seq: tuple[int, int] | None = None
        self._load_applied_receipts: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._seen_restorations: "OrderedDict[str, None]" = OrderedDict()
        self._restoration_invalidations: "OrderedDict[object, dict[str, Any]]" = OrderedDict()

        # Durable act transactions. Unlike _recent_command_nonces this is not
        # a transport cache: records survive reset and retain scoped output.
        self.slot_id: int | None = None
        self.game_id: str | None = None
        self._next_action_id: int = 1
        self._act_transactions: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        # Each agent rewind's landing as the game showed it, by command nonce:
        # its rolled-back notice, the page up to the frame held for it, and
        # that frame's hold; or, for a landing that will not be kept,
        # abandoned=True. _rewind_capture is the landing being collected and
        # _rewind_awaiting the applied rewind whose notice has not come.
        self._rewind_landings: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._rewind_capture: dict[str, Any] | None = None
        self._rewind_awaiting: str | None = None
        self._active_action_nonce: str | None = None
        # Post-settle attribution: trailing story output still belongs to the
        # action that caused it, but only for a bounded window (see
        # _post_settle_attribution_nonce_locked).
        self._last_settled_action_nonce: str | None = None
        self._last_settled_at: float | None = None
        self._post_settle_events: int = 0
        # Nonces whose events (or whole record) were spilled to the journal to
        # bound memory.  A registry miss for one of these is worth a journal
        # rehydration scan; any other unknown nonce is answered from memory
        # alone, so a bogus nonce cannot trigger a full-file read.
        self._offloaded_transaction_nonces: "OrderedDict[str, None]" = OrderedDict()
        self._transaction_log_path: str | None = None
        self._transaction_seal_id: str | None = None
        self._sealed_transactions = None
        self._terminal_stage = None
        self._transaction_log_lock = BoundedLock(reentrant=True)
        self._transaction_event_backlog: list[tuple[str, str]] = []
        self._journal_health_lock = threading.Lock()
        self._journal_failures: dict[object, tuple[float, float]] = {}
        self._journal_attempt = {"ok": True, "at": None, "failure_since": None, "_failure_started": None}
        self._journal_error = None
        self._transaction_journal_epoch: int = 0
        self._transaction_rewrite_floor: int = 0
        self._next_journal_maintenance_at: float = 0.0
        self._transaction_ack_lock = BoundedLock()
        self._transaction_snapshot_lock = BoundedLock(reentrant=True)
        self._transaction_snapshot_backlog: "OrderedDict[str, dict[str, Any]]" = (
            OrderedDict()
        )
        # Serializes act ACCEPTANCE so the durable write can happen with the
        # state lock released while still being a critical section (July's
        # act-stall saga removed flush-under-lock; do not reintroduce it).
        self._act_submit_lock = BoundedLock(admission=True)
        self._event_ingest_lock = BoundedLock(admission=True)
        self._shim_delivery_lock = threading.Lock()
        # Set atomically by SlotManager before removing this state. Requests
        # that resolved the slot just before free() must not mutate an orphan.
        self._slot_phase = SlotLifecycle.OPEN
        # A quiet story is not necessarily finished.  Command polling is the
        # shim heartbeat that separates a live-but-silent game from an
        # abandoned applied transaction — it MULTIPLIES the applied-idle
        # budget (see _ACTION_LIVE_SHIM_IDLE_MULTIPLIER), it does not veto
        # expiry: the shim stamps this from a background thread that keeps
        # polling through a hung main loop. None means "never polled", the
        # most abandoned state of all.
        self._last_shim_command_poll_at: float | None = None

        # The current game context (main_menu, in_game, game_menu, etc.)
        self.current_context: dict[str, Any] | None = None

        # The latest screenshot bytes (PNG), base64-encoded.
        self.latest_screenshot: str | None = None
        self.latest_screenshot_capture_id: str | None = None
        self._requested_frame = None
        self._visual_history = VisualHistory(read_settings=False)
        self._reported_see_visuals: bool | None = None

        # Current screen state (stateful, overwritten each scrape). Ordinary
        # screen content is state, not events. Changed snapshots from registered
        # passive overlays are also retained: their story text may disappear
        # before the next decision point, so latest-state-only storage is lossy.
        self.current_screen: dict[str, Any] | None = None
        self._snapshot_texts: list[str] | None = None
        self._passive_overlay_signature: tuple[Any, ...] | None = None
        # Full passive-overlay snapshots are cumulative UI state. Keep the
        # bridge-side baseline as well as the signature so retained events can
        # carry a durable delta for stateless clients (notably one-shot CLI
        # invocations). Handler-local ledgers remain useful for old bridges and
        # the latest, non-drained screen scrape.
        self._passive_overlay_rows: tuple[str, ...] = ()
        self._passive_overlay_rows_by_screen: dict[str, tuple[str, ...]] = {}
        self._passive_overlay_generations: dict[str, str] = {}
        self._passive_overlay_row_seqs: tuple[int, ...] = ()
        self._passive_overlay_row_seqs_by_screen: dict[str, tuple[int, ...]] = {}
        self._passive_overlay_resume_pending = False
        self._passive_overlay_resume_first_snapshot = False
        self._passive_overlay_resume_rows: tuple[str, ...] = ()
        self._passive_overlay_resume_rows_by_screen: dict[
            str, tuple[str, ...]
        ] = {}
        self._passive_overlay_resume_generations: dict[str, str] = {}
        self._passive_overlay_resume_row_seqs: tuple[int, ...] = ()
        self._passive_overlay_resume_row_seqs_by_screen: dict[
            str, tuple[int, ...]
        ] = {}

        # Current game state (stateful, overwritten each scrape).
        # Carries post-transform interactions, live stats, inventory,
        # and screen buttons.  Clients read this for enriched data
        # instead of the pending_request.
        self.current_game_state: dict[str, Any] | None = None
        # Sticky playthrough-terminal flag, latched from progress_change
        # events whose graph node is a game ending (game_terminal=True).
        # Surfaced in act/wait results so a client can detect "the game
        # reached an ending" even though progress events aren't relayed to it.
        # The previous run's final progress snapshot is held while Ren'Py
        # resets its store at the title (left_to_title until confirmed
        # gameplay, a load/rollback or a reset). Presentation only.
        self._title_hold: bool = False
        # Last game_state progress values (stats / inventory) scraped while a
        # playthrough was genuinely live.  Once the terminal latches, the game
        # has usually returned to the main menu and Ren'Py has reset its store,
        # so every later scrape reports GAME DEFAULTS (integrity back to 100,
        # evidence 0, ...).  Serving those as "final stats" misled playthrough
        # agents into filing story-continuity bugs, so post-terminal reads are
        # frozen at this snapshot until a genuinely live scrape replaces it.
        self._live_progress: dict[str, Any] | None = None
        # The terminal snapshot may outlive its timeline. Only a sample from
        # this timeline may fill an unavailable live observation.
        self._live_progress_current: bool = False
        self._progress_positions: dict[str, dict] = {}
        # Capture hold: Ren'Py fires config.start_callbacks (-> game_started)
        # as part of the return-to-menu RESTART itself, before any context /
        # screen scrape has been reclassified as the menu.  Scrapes arriving in
        # that window already read the reset store, so capture is suspended
        # from game_started until gameplay is re-confirmed (in_game context,
        # story content, or an actionable request).
        self._progress_capture_suspended: bool = False

        # Running / waiting_for_input / ended
        self.status: str = "idle"

        # Why the stream closed (status == "ended": process exiting/gone or
        # reservation ended). Return to the title is not a closure.
        self.end_reason: str | None = None
        # What is known about the game process once the stream closed.
        self._process_knowledge: str | None = None
        # The reservation_ended row prepared with the terminal journal seal,
        # and whether that one row has been published (exactly once).
        self._staged_closure: dict | None = None
        self._closure_published: bool = False

        # Gameplay observed since the last title transition (the bridge's
        # pre-gameplay signal for consumers).
        self._gameplay_seen: bool = False
        # An engine start callback or a title transition awaits gameplay
        # evidence; the first evidence publishes gameplay_confirmed once.
        self._start_pending: bool = False

        # Sticky anomaly flag — set when an anomaly event is pushed,
        # cleared when a client reads it via /state.
        self.anomaly_flag: dict | None = None

        # Monotonic counter for events so clients can ask "what's new".
        self.event_counter: int = 0
        self.reset_generation: int = 0
        self._generation_fence: GenerationFence | None = None
        self._client_reset_receipts = OrderedDict()
        self._generation_fence_lock = BoundedLock()

        # Runtime configuration (can be updated after game start)
        self.auto_advance: bool = True
        self.auto_advance_delay: float = 0.3
        # Operator policy for the generic inferred ending (rule in the shim):
        # None = default (on unless the adapter declared its own ending
        # events), True/False = forced.
        self.infer_endings: bool | None = None

        # Log file handle.
        self._log_file: Any | None = None
        self._log_path: str | None = None
        # Off-lock JSONL writer: events are serialized + queued under
        # ``_lock`` (cheap), then written+flushed by ``_flush_log`` after the
        # lock is released, so a slow disk / AV scan can't block command
        # traffic.  ``_log_write_lock`` serializes the drain so lines land in
        # _seq order even under concurrent POST handlers.
        self._log_buffer: list[str] = []
        self._log_write_lock = BoundedLock(reentrant=True)
        # One-shot latch so a permanently-broken log file (buffer capped and
        # dropping oldest lines) is only noted once, not every flush.
        self._log_buffer_overflow_noted: bool = False
        # Per surface type, when its last full row was logged (and for which
        # request). One map per log file: a digest needs its full row there.
        self._log_full_surface: dict = {}

        # Track all requests by ID (both pending and resolved).
        # Replay identities and terminal receipts; live payload is pending_request.
        self.requests_by_id: dict[str, dict[str, Any]] = {}
        self._input_results: OrderedDict[str, dict[str, Any]] = OrderedDict()

        # Inventory versioning for conflict detection (optimistic locking)
        self.inventory_version: int = 0
        self.current_inventory: list[dict[str, Any]] = []
        # The last inventory any inventory_update published. Unlike
        # current_inventory it survives a load: it is what the agent saw.
        self._published_inventory: list[dict[str, Any]] | None = None

    # -- helpers --

    # -- act transaction lifecycle tuning ------------------------------------
    # Quiet period after the last observed story event before an applied
    # transaction counts as settled.
    _ACTION_SETTLE_GRACE: float = 0.75
    # Post-settle attribution window: trailing story output is still tagged
    # with the settled action for this long / this many events, then becomes
    # ordinary-stream only. Unbounded fallback tagged unrelated narration
    # with a stale action_id and served it from that transaction's drain.
    _ACTION_POST_SETTLE_GRACE: float = 5.0
    _ACTION_POST_SETTLE_MAX_EVENTS: int = 25
    # A boundary inferred from attributed output is weaker than a structural
    # boundary (new request, changed screen, game end): the shim cannot attach
    # durable provenance to story/state events after the click handler returns.
    # Keep admission closed for the full trailing-attribution window so a
    # successor cannot steal delayed output from the action that caused it.
    _ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE: float = (_ACTION_POST_SETTLE_GRACE)
    # A choice can enter a dialogue branch whose individual lines are emitted
    # several seconds apart when many games share the machine. An inferred state-change
    # boundary is not strong enough to prove that branch finished. Keep the
    # gate closed longer for choices; an actual successor request, changed
    # screen, or game end still upgrades to the short structural grace.
    _ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE: float = 15.0
    # Idle bound for an applied transaction whose settle boundary was never
    # observed.  The clock runs from the LAST EVENT ATTRIBUTED TO THE
    # TRANSACTION (falling back to applied_at), never from apply time: a story
    # that keeps emitting narration keeps resetting it, so a long playback can
    # never be force-settled — only genuine silence expires here.  The shim's
    # command-poll heartbeat is a MULTIPLIER on this budget, not a veto:
    # silence plus a stale/absent heartbeat expires at the TTL, silence under
    # a live heartbeat expires at TTL * _ACTION_LIVE_SHIM_IDLE_MULTIPLIER.
    # Both failure directions were seen: a fixed-from-applied_at TTL cut
    # long stories off mid-playback, and no expiry at all (including a
    # heartbeat-gated one, since the shim's poll thread outlives a hung main
    # loop) wedged the slot forever.
    _ACTION_APPLIED_IDLE_TTL: float = 30.0
    # A live shim heartbeat only BUYS TIME for a quiet screen (a cutscene,
    # animation or user-paced surface can legitimately be silent).  It cannot
    # buy forever: the heartbeat is stamped by the shim's background poll
    # thread, which keeps ticking through a hung Ren'Py main loop, so treating
    # it as a hard conjunct reopens the permanent wedge.  4 -> 120 s.
    _ACTION_LIVE_SHIM_IDLE_MULTIPLIER: float = 4.0
    # The idle release above frees ADMISSION only: the record stays applied and
    # pending because elapsed silence cannot prove a story boundary. A dead
    # slot reaches a terminal state through PID reaping/free, while a live slot
    # remains recoverable until a real boundary or a superseding act.
    # A dispatched act command is leased, not popped, so a lost command_result
    # does not lose the action.  It is not re-served to the shim within this
    # delay (the shim is presumably still executing it) ...
    _ACTION_LEASE_RESERVE_DELAY: float = 5.0
    # ... and missing evidence is flagged after this threshold. Time alone
    # cannot cancel a command already held by the shim or release admission.
    _ACTION_LEASE_TTL: float = 60.0
    # Synchronous clicks explicitly promise their next rendered frame. A lost
    # scope, disabled shim or stalled renderer cannot keep that observation
    # promise forever. Expiry reports observation failure, never nonexecution
    # or successful settlement; story choices retain their existing lifetime.
    _CLICK_RENDER_OBSERVATION_TIMEOUT: float = 10.0
    # Live registry bound.  SPILL, never delete: settled + fully drained
    # transactions compact to tombstones and are evicted LRU; settled records
    # that still hold UNDRAINED output have their events offloaded to the
    # transaction journal first and become offloaded tombstones, which a
    # scoped drain rehydrates on demand.  A pending transaction is never
    # evicted and never offloaded.
    _MAX_ACT_TRANSACTIONS: int = 256
    # Hard cap on ONE transaction's retained events.  Above this the oldest
    # events are offloaded out of memory AFTER they are journalled; the
    # scoped drain reloads that range from the journal when the cursor reaches
    # into it.  Nothing is destroyed — this bounds RAM, not recoverability.
    _MAX_ACT_TRANSACTION_EVENTS: int = 2000
    _MAX_TRANSACTION_EVENT_BACKLOG: int = 2000
    # Rewrite the transaction journal from live state once it grows past this.
    _MAX_TRANSACTION_JOURNAL_BYTES: int = 8 * 1024 * 1024
    # A known-offloaded nonce whose journal record has gone missing is a
    # PERMANENT 503 for that nonce (never a re-apply), so nothing in the
    # protocol ever surfaces it.  Log it once per process instead of silently
    # failing forever.  Process-wide and FIFO-bounded: a nonce evicted after
    # this many distinct failures may log a second time, which is preferable
    # to an unbounded set on a diagnostic path.
    _MISSING_JOURNAL_RECORD_LOG_LIMIT: int = 256
    _missing_journal_record_logged: "OrderedDict[tuple[str, str, str], None]" = (OrderedDict())
    _missing_journal_record_log_lock = threading.Lock()

    _transaction_pending = staticmethod(transaction_pending)

    @staticmethod
    def _action_screen_signature(screen: dict | None) -> str:
        return action_screen_signature(screen)

    @classmethod
    def _choice_screen_content_signature(cls, screen: dict | None) -> str:
        """Choice-only content, excluding utility chrome and screen identity."""
        return choice_screen_content_signature(
            screen,
            item_fields=cls._ACTIONABLE_ITEM_FIELDS,
            volatile_fields=cls._CHOICE_CONTENT_VOLATILE_FIELDS,
            label_fields=cls._CHOICE_CONTENT_LABEL_FIELDS,
            project_items=cls._project_choice_content_items,
        )

    @staticmethod
    def _action_request_signature(request: dict | None) -> str:
        return action_request_signature(request)

    # -- the ACTIONABLE surface -------------------------------------------
    #
    # The two signatures above answer "is this the same moment?" and are what
    # the acceptance window revalidates.  The pair below answers the narrower
    # question a QUEUED act cares about: "can my target still be resolved?"
    # The shim resolves acts against its canonical ``interactions`` list, which
    # includes transformed labels, aliases, disabled state and indices. Choices
    # and screen_buttons remain in the signature because they can arrive before
    # the post-render canonical list. Context-only stats/inventory are omitted.

    _ACTIONABLE_ITEM_FIELDS = ACTIONABLE_ITEM_FIELDS
    _ACTIONABLE_REQUEST_FIELDS = ACTIONABLE_REQUEST_FIELDS
    _ACTIONABLE_REQUEST_TARGET_FIELDS = ACTIONABLE_REQUEST_TARGET_FIELDS
    _CHOICE_CONTENT_VOLATILE_FIELDS = CHOICE_CONTENT_VOLATILE_FIELDS
    _CHOICE_CONTENT_LABEL_FIELDS = CHOICE_CONTENT_LABEL_FIELDS

    @staticmethod
    def _normalize_choice_label(value: object) -> object:
        return normalize_choice_content_label(value)

    @classmethod
    def _project_choice_content_items(cls, items: object) -> list:
        """Project a rendered choice to stable decision semantics.

        Ren'Py can reconstruct the same custom-screen choice through a
        different screen/focus-list pass. Row ids, screen names, indices and
        wait hints then change even though the labels and Return actions do
        not. Those fields remain authoritative for act admission, but they
        cannot prove that the game reached a successor decision after an act.
        """
        return project_choice_content_items(
            items,
            item_fields=cls._ACTIONABLE_ITEM_FIELDS,
            volatile_fields=cls._CHOICE_CONTENT_VOLATILE_FIELDS,
            label_fields=cls._CHOICE_CONTENT_LABEL_FIELDS,
            normalize_label=cls._normalize_choice_label,
        )

    @classmethod
    def _project_actionable_items(cls, items: object) -> list:
        """Keep only fields that can affect act target lookup or execution."""
        return project_bridge_actionable_items(
            items, item_fields=cls._ACTIONABLE_ITEM_FIELDS)

    @classmethod
    def _actionable_screen_signature(cls, screen: dict | None) -> str:
        """The part of a game_state a queued act can still target."""
        return actionable_screen_signature(
            screen,
            item_fields=cls._ACTIONABLE_ITEM_FIELDS,
            project_items=cls._project_actionable_items,
        )

    @classmethod
    def _actionable_request_surface(cls, request: dict | None) -> dict:
        """Project a request to the controls that can resolve an act."""
        return actionable_request_surface(
            request,
            item_fields=cls._ACTIONABLE_ITEM_FIELDS,
            target_fields=cls._ACTIONABLE_REQUEST_TARGET_FIELDS,
            project_items=cls._project_actionable_items,
        )

    @classmethod
    def _actionable_request_content_signature(
        cls, request: dict | None,
    ) -> str:
        """A request's actionable content without its transient identity."""
        return actionable_request_content_signature(
            request,
            item_fields=cls._ACTIONABLE_ITEM_FIELDS,
            target_fields=cls._ACTIONABLE_REQUEST_TARGET_FIELDS,
            project_request=cls._actionable_request_surface,
        )

    @classmethod
    def _actionable_request_signature(cls, request: dict | None) -> str:
        """A request's identity and actionable content, without context data.

        A fresh request id is a new interaction even when its labels happen to
        match: it owns a different shim value_map. A resync can explicitly name
        the request it reissues to preserve the logical identity.
        """
        return actionable_request_signature(
            request,
            item_fields=cls._ACTIONABLE_ITEM_FIELDS,
            target_fields=cls._ACTIONABLE_REQUEST_TARGET_FIELDS,
            project_request=cls._actionable_request_surface,
        )

    def _actionable_surface_signature_locked(self) -> str:
        """Everything a queued act could be targeting, in one comparable value."""
        return "{}\x1f{}".format(
            self._actionable_screen_signature(self.current_game_state),
            self._actionable_request_signature(self.pending_request),
        )

    def _queued_act_surface_signature_locked(self) -> str | None:
        """The same signature, but only while an act is queued to target it.

        ``None`` means "nothing could be cancelled by a change here", and it
        short-circuits the exit comparison.  ``push_event`` is the hot path: a
        screenshot flood must not pay for two ``json.dumps`` of the menu per
        frame to answer a question with no consequence.
        """
        if not any(
            command.get("name") == "act" for command in self.pending_commands
        ):
            return None
        return self._actionable_surface_signature_locked()

    def configure_identity(
        self, slot_id: int, game_id: str, game_pid: int | None = None,
        *, registration_pending: bool = False, reservation_binding=None,
    ) -> None:
        """Bind storage to a reservation, or to the legacy process fixture identity."""
        self.slot_id = slot_id
        self.game_id = game_id
        self._slot_phase = SlotLifecycle.OPEN
        self._last_shim_command_poll_at = time.monotonic()
        if game_pid is not None:
            self.game_pid = game_pid
        safe_game = "".join(
            ch if ch.isalnum() or ch in "-_" else "_" for ch in game_id
        ) or "game"
        if len(safe_game) > 40:
            # Any id registration accepts must fit a journal filename (the
            # reservation digest below adds 76 characters). The readable part
            # is bounded; a digest of the full id keeps it distinct.
            safe_game = safe_game[:31] + "_" + hashlib.sha256(
                game_id.encode("utf-8")).hexdigest()[:8]
        identity = str(game_pid) if game_pid is not None else "legacy"
        if reservation_binding is not None:
            # PIDs (and game launch ids from different bridges) can recur. A new
            # reservation must never load another run's nonce completion cache.
            identity = "reservation_" + hashlib.sha256(json.dumps(
                list(reservation_binding), separators=(",", ":")).encode("utf-8")).hexdigest()
        elif registration_pending:
            identity = "launch_" + self.instance_id
        logs_dir = self._storage_dir or default_logs_dir()
        os.makedirs(logs_dir, exist_ok=True)
        self._transaction_log_path = os.path.join(
            logs_dir, f"transactions_{safe_game}_{identity}.jsonl")
        self._load_transaction_journal()

    def _append_journal_batch_locked(self, text):
        """Resume a frozen batch after its complete prefix, then sync it.

        The caller owns the journal lock. An interrupted partial suffix is
        repaired; complete bytes remain available to crash recovery throughout.
        """
        store = JsonlStore(self._transaction_log_path)
        remaining = store.prepare_batch(text)
        with store.append(repair=False) as stream:
            note_journal_owner(self._transaction_log_path)
            if remaining:
                stream.write(remaining)
            JsonlStore.sync(stream)

    def _load_transaction_journal(self) -> None:
        try:
            with self._transaction_log_lock:
                self._restore_transaction_journal()
        except (ValueError, TypeError, AttributeError, OverflowError) as exc:
            # Includes decoding/schema failures. Do not expose partial nonce
            # history as a successful recovery, even when JSON itself parses.
            raise TransactionJournalError(
                f"Invalid transaction journal: {self._transaction_log_path}") from exc

    def _restore_transaction_journal(self) -> None:
        path = self._transaction_log_path
        if not path or not os.path.exists(path):
            return
        try:
            JsonlStore(path).repair_tail()
            records, events, metadata = self._read_transaction_journal_locked()
        except TransactionJournalError:
            raise
        except OSError as exc:
            raise TransactionJournalError(f"Cannot read transaction journal: {path}") from exc
        with self._lock:
            self.reset_generation = max(self.reset_generation, metadata['reset_generation'])
            self._client_reset_receipts.update(metadata['reset_receipts'])
            while len(self._client_reset_receipts) > 256:
                self._client_reset_receipts.popitem(last=False)
            self._next_action_id = max(self._next_action_id, metadata['next_action_id'])
            if metadata.get('seal_id'):
                self._transaction_seal_id = metadata['seal_id']
            closure = metadata.get('closure')
            if closure:
                # The reservation's final row survives archive recovery.
                self.transcript.append(dict(closure))
                self.event_counter = max(self.event_counter, int(closure.get('_seq') or 0))
                self.transcript_floor = max(self.transcript_floor, int(closure.get('_seq') or 1))
                self.transcript_floor_reason = "archive_recovery"
                self.status = "ended"
                self.end_reason = self.end_reason or "reservation_ended"
                self._staged_closure = dict(closure)
                self._closure_published = True
                if closure.get('process') in ("exiting", "gone"):
                    self._process_knowledge = closure['process']
            for nonce, items in events.items():
                records.setdefault(nonce, {'action_nonce': nonce})['events'] = items
            max_seq = 0
            for record in records.values():
                for key in _ACT_PROCESS_CLOCK_FIELDS:
                    record.pop(key, None)
                if record.get('transaction_state') == 'applied':
                    # A recovered in-flight act gets a fresh bounded wait. Its
                    # original audit timestamps survive, but downtime or wall
                    # corrections cannot prove an observed/quiet outcome.
                    now = time.monotonic()
                    record.update(last_event_at=now, applied_elapsed_at=now)
                    if record.get('settle_observed'):
                        record.update(settle_observed_at=now, settle_observed_first_at=now)
                if record.get("compacted"):
                    # Tombstone: its events were retired on purpose.  The
                    # journal is append-only, so older act_transaction_event
                    # lines for this nonce are still on disk — skip them
                    # rather than resurrecting a compacted playthrough.
                    record["events"] = []
                    record["drain_index"] = 0
                    continue
                events = self._deduplicate_journal_events(
                    record.setdefault("events", []))
                # The sequence high-water mark must come from EVERY journalled
                # event, including the ones dropped from memory below.
                max_seq = max(
                    max_seq,
                    max((int(event.get("_seq", 0) or 0) for event in events),
                        default=0),
                )
                # A record may have offloaded its oldest events to bound RAM.
                # They are still on disk (that is the whole point), so the
                # loader sees them again — re-drop exactly that prefix so the
                # logical numbering the drain cursor uses is preserved.
                offloaded = min(
                    int(record.get("events_offloaded", 0) or 0), len(events))
                record["events"] = events[offloaded:]
                record["events_offloaded"] = offloaded
                record["events_journalled"] = len(events)
                if self._offload_transaction_events_locked(record) or offloaded:
                    self._remember_offloaded_nonce_locked(
                        str(record.get("action_nonce") or ""))
            self._act_transactions.update(records)
            self.event_counter = max(self.event_counter, max_seq)
            max_record_id = max(
                (int(record.get("action_id", 0) or 0)
                 for record in records.values()),
                default=0,
            )
            self._next_action_id = max(
                self._next_action_id, max_record_id + 1,
            )
            self.reset_generation = max(
                self.reset_generation,
                max((int(record.get("reset_generation", 0) or 0)
                     for record in records.values()), default=0),
            )
            live = sorted(
                (record for record in records.values()
                 if record.get("transaction_state") in {"accepted", "applied"}
                 and int(record.get("reset_generation", -1)) == self.reset_generation),
                key=lambda record: int(record.get("action_id", 0) or 0),
            )
            if live:
                # Admission release can leave one applied/pending transaction
                # plus a newer accepted-but-not-yet-dispatched act. Rebuild
                # every accepted command, not merely the oldest live record,
                # or a crash in that window silently loses the newer action.
                for current in live:
                    if current.get("transaction_state") == "applied" or current.get(
                        "dispatched"
                    ):
                        self._active_action_nonce = current.get("action_nonce")
                    if (
                        current.get("transaction_state") == "accepted"
                        and current.get("command")
                    ):
                        current['decision_deadline'] = _bridge_expiry_deadline(
                            current['command'].get('decision_expires_at'))
                        self.pending_commands.append(dict(current["command"]))
                        # A reconstructed lease belongs to THIS bridge: clear
                        # the re-serve suppression so the shim gets the command
                        # on its next poll, and restart the TTL clock from now
                        # rather than from the dead process's dispatch time.
                        current.pop("reserved_at", None)
                        if current.get("dispatched"):
                            current["dispatched_at"] = time.monotonic()
            self._evict_transactions_locked()
        # Recovery is read-only. Maintenance belongs to the owning live bridge,
        # not to every process discovering a historical archive at startup.

    @staticmethod
    def _deduplicate_journal_events(
        events: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Order and de-duplicate one transaction's journalled events.

        LOAD-BEARING, do not remove: the journal is append-only *and* is
        rewritten in place once it passes ``_MAX_TRANSACTION_JOURNAL_BYTES``.
        A rewrite re-emits every retained event, and any event written between
        the rewrite's in-memory snapshot and the atomic replace is appended
        again afterwards, so the same event can legitimately appear twice
        across a rewrite+append boundary.  The rewrite-epoch check
        (``_transaction_journal_epoch``) narrows that window but cannot close
        it — this ``(action_id, _seq, type)`` dedup is what keeps a reloaded
        transaction from replaying duplicated story text and from mis-numbering
        the drain cursor.
        """
        # A retired shim instance's receipt has no bridge sequence: it stays
        # after the row journalled before it and is identified by its source.
        placed, last = [], 0
        for index, event in enumerate(events):
            if event.get("_seq") is not None:
                last = int(event.get("_seq") or 0)
            placed.append(((last, index), event))
        ordered = [event for _, event in sorted(placed, key=lambda item: item[0])]
        deduplicated: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for event in ordered:
            key = ((
                int(event.get("action_id", 0) or 0),
                int(event.get("_seq", 0) or 0),
                event.get("type"),
            ) if event.get("_seq") is not None else (
                int(event.get("action_id", 0) or 0),
                "source", event.get("_shim_instance"), event.get("_source_seq"),
                event.get("type"),
            ))
            if key in seen:
                continue
            seen.add(key)
            deduplicated.append(event)
        return deduplicated

    # -- spill-to-journal: bound RAM without destroying recoverable output ---

    @staticmethod
    def _transaction_event_total(record: dict[str, Any]) -> int:
        """Logical event count: offloaded prefix + what is still in memory.

        ``drain_index`` indexes this LOGICAL sequence, not the in-memory list.
        """
        return (
            int(record.get("events_offloaded", 0) or 0)
            + len(record.get("events") or [])
        )

    def _remember_offloaded_nonce_locked(self, nonce: str) -> None:
        """Record that this nonce's recovery data lives (partly) on disk.

        Deliberately UNBOUNDED, and deliberately never pruned on success.
        Forgetting a nonce would make it look unknown: the next submission of
        it would mint a second action_id and apply the act twice, and the next
        journal rewrite would drop the only copy of its output.  A successful
        rehydration does not remove the nonce either — the journal record it
        came from persists, so the nonce must stay claimed.  The cost is
        monotonic but tiny (~100 B per nonce, one per spilled act for the life
        of the slot), which the retention policy accepts.
        """
        if not nonce:
            return
        self._offloaded_transaction_nonces.pop(nonce, None)
        self._offloaded_transaction_nonces[nonce] = None

    def _offload_transaction_events_locked(self, record: dict[str, Any]) -> bool:
        """Drop the oldest JOURNALLED events of an over-cap record from memory.

        Returns True when anything was offloaded.  Only events already handed
        to the journal are eligible (``events_journalled`` counts those), so a
        drop can never precede the write that makes the event recoverable.
        With no journal configured nothing is offloaded: bounding RAM must not
        cost story text that has nowhere else to live.
        """
        if not self._transaction_log_path:
            return False
        events = record.get("events") or []
        overflow = len(events) - self._MAX_ACT_TRANSACTION_EVENTS
        if overflow <= 0:
            return False
        offloaded = int(record.get("events_offloaded", 0) or 0)
        journalled = int(record.get("events_journalled", 0) or 0)
        # Never offload past the journalled watermark.
        overflow = min(overflow, max(0, journalled - offloaded))
        if overflow <= 0:
            return False
        del events[:overflow]
        record["events"] = events
        record["events_offloaded"] = offloaded + overflow
        return True

    def _scan_transaction_journal(
        self, nonce: str | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """One forward pass over the journal: latest records + ordered events.

        Optionally filtered to a single *nonce* so a recovery read costs only
        that transaction's memory.  Events come back de-duplicated and _seq
        ordered (see ``_deduplicate_journal_events``).
        """
        # Offloaded prefixes are already durable. Reading one nonce must not
        # flush unrelated pending events or wait for the whole writer queue.
        if nonce is None and not self._flush_transaction_events():
            raise TransactionJournalError(
                "Could not flush pending transaction events."
            )
        with self._transaction_log_lock:
            records, events, _ = self._read_transaction_journal_locked(nonce)
        return records, events

    def _read_transaction_journal_locked(self, nonce=None):
        """Decode one journal identically for recovery, reads and compaction.

        The caller holds the journal lock. A generation fence applies after
        revision selection, including to a later append from an old bridge
        generation whose reset fsync failed after the line reached the OS.
        """
        path = self._transaction_log_path
        if not path:
            raise TransactionJournalError('Transaction journal is not configured.')
        records, events = {}, {}
        metadata = dict(reset_generation=0, next_action_id=1, reset_receipts={})
        try:
            # A failed append can leave only its final row incomplete. Reads
            # share the writer's journal lock, so they can repair that tail
            # without waiting for a later append. Complete malformed rows are
            # never skipped or removed: they may contain a retained nonce.
            with open(path, 'rb') as stream:
                stream.seek(0, os.SEEK_END)
                needs_repair = bool(stream.tell())
                if needs_repair:
                    stream.seek(-1, os.SEEK_END)
                    needs_repair = stream.read(1) != b'\n'
            if needs_repair:
                self._repair_transaction_journal_tail_locked()
                self._transaction_journal_epoch += 1
            with open(path, 'rb') as stream:
                for line in stream:
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError('Journal row must be an object')
                    kind = item.get('journal_type')
                    if kind == 'act_transaction_seal':
                        seal_id = item.get('seal_id')
                        if not isinstance(seal_id, str) or not seal_id:
                            raise ValueError('Invalid journal seal ID')
                        metadata['seal_id'] = seal_id
                        closure = item.get('closure')
                        if isinstance(closure, dict) and closure.get('type') == 'reservation_ended':
                            metadata['closure'] = closure
                    elif kind in ('act_transaction', 'act_transaction_meta'):
                        if kind == 'act_transaction_meta':
                            receipts = item.get('reset_receipts', {})
                            request_id = item.get('reset_request_id')
                            if not isinstance(receipts, dict) or any(
                                    not isinstance(key, str) or not isinstance(value, dict)
                                    or type(value.get('generation')) is not int
                                    for key, value in receipts.items()):
                                raise ValueError('Invalid reset receipts')
                            metadata['reset_receipts'].update(receipts)
                            if request_id is not None:
                                if not isinstance(request_id, str) or not request_id:
                                    raise ValueError('Invalid reset request identity')
                                metadata['reset_receipts'][request_id] = dict(
                                    generation=int(item['reset_generation']),
                                    issued_against=item.get('reset_issued_against'))
                            metadata['reset_receipts'] = dict(list(metadata['reset_receipts'].items())[-256:])
                            metadata['reset_generation'] = max(metadata['reset_generation'],
                                int(item.get('reset_generation', 0) or 0))
                            metadata['next_action_id'] = max(metadata['next_action_id'],
                                int(item.get('next_action_id', 1) or 1))
                            snapshots = item.get('terminal_snapshots', [])
                            if not isinstance(snapshots, list):
                                raise ValueError('Invalid terminal snapshots')
                        else:
                            snapshots = [item.get('record')]
                        for record in snapshots:
                            self._collect_journal_record(records, record, nonce)
                            # Global fences still apply to nonce-filtered reads.
                            metadata['reset_generation'] = max(metadata['reset_generation'],
                                int(record.get('reset_generation', 0) or 0))
                            metadata['next_action_id'] = max(metadata['next_action_id'],
                                int(record.get('action_id', 0) or 0) + 1)
                    elif kind == 'act_transaction_event':
                        key, event = item.get('action_nonce'), item.get('event')
                        if not isinstance(key, str) or not key or not isinstance(event, dict):
                            raise ValueError('Invalid transaction event')
                        if nonce is None or key == nonce:
                            events.setdefault(key, []).append(event)
            for key, items in events.items():
                events[key] = self._deduplicate_journal_events(items)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            raise TransactionJournalError(f'Invalid transaction journal: {path}') from exc
        for record in records.values():
            self._apply_recovered_generation(record, metadata['reset_generation'])
        return records, events, metadata

    @staticmethod
    def _apply_recovered_generation(record, generation):
        if (record.get('transaction_state') in ('accepted', 'applied')
                and int(record.get('reset_generation', 0) or 0) < generation):
            dispatched = bool(record.get('dispatched'))
            record.update(transaction_state='failed', outcome_unconfirmed=dispatched, retry_safe=not dispatched,
                reason='generation_superseded',
                error=('Recovered a newer generation before the action outcome was confirmed.' if dispatched else
                       'A newer generation superseded this action before dispatch; retry from the current state.'))

    @staticmethod
    def _collect_journal_record(records, record, nonce):
        if not isinstance(record, dict):
            raise ValueError('Invalid transaction snapshot')
        key = record.get("action_nonce")
        if not isinstance(key, str) or not key:
            raise ValueError('Invalid transaction nonce')
        revision = int(record.get('revision', 0) or 0)
        if nonce is not None and key != nonce:
            return
        prior = records.get(key)
        if prior is None or revision >= int(prior.get("revision", 0) or 0):
            records[key] = record

    def _log_refused_journal_compaction(self, error):
        """Bound repeated diagnostics without suppressing later incidents."""
        cls = type(self)
        key = (str(self._transaction_log_path), '', 'compaction_refused')
        with cls._missing_journal_record_log_lock:
            logged = cls._missing_journal_record_logged
            now = time.monotonic()
            if key in logged and now - logged[key] < 60:
                return
            logged[key] = now
            while len(logged) > cls._MISSING_JOURNAL_RECORD_LOG_LIMIT:
                logged.popitem(last=False)
        diagnostic(
            '[transactions] Journal compaction refused: {}. Strict recovery '
            'preserves complete malformed records instead of skipping nonce '
            'history. Compaction and offloaded reads remain unavailable until '
            'the journal can be read safely.'.format(error), file=sys.stderr)

    def _read_journal_transaction_events(
        self, nonce: str,
    ) -> list[dict[str, Any]]:
        """Read one transaction's full journalled event list back from disk."""
        if not nonce:
            return []
        _, events = self._scan_transaction_journal(nonce)
        return events.get(nonce, [])

    def _log_missing_journal_record(self, nonce: str, missing: str) -> None:
        """Report recovery damage once per journal, nonce and failure kind.

        Behaviour is unchanged by this: the caller still raises, the nonce is
        still never re-applied, and the client still sees 503.  Without the
        line the failure is invisible — every later retry of that nonce 503s
        forever with nothing in any log to say why.
        """
        cls = type(self)
        # Journal path first (that is the real identity of a configured slot's
        # storage).  An UNCONFIGURED GameState has neither path nor slot_id, so
        # fall back to a per-instance token: keying two of them as "None" made
        # the first one's failure silence the second's.  id() is only unique
        # among live objects, which is exactly the scope of this diagnostic.
        key = (
            str(
                self._transaction_log_path
                or "slot:{}:{}".format(self.slot_id, id(self))
            ),
            nonce,
            missing,
        )
        with cls._missing_journal_record_log_lock:
            logged = cls._missing_journal_record_logged
            if key in logged:
                return
            logged[key] = None
            while len(logged) > cls._MISSING_JOURNAL_RECORD_LOG_LIMIT:
                logged.popitem(last=False)
        diagnostic(
            "[transactions] Offloaded action nonce {!r} is missing its {} in "
            "the transaction journal; recovery for it will keep failing with "
            "503 and the nonce will never be re-applied.".format(
                nonce, missing),
            file=sys.stderr,
        )

    def _rehydrate_transaction_from_journal(
        self, nonce: str,
    ) -> dict[str, Any] | None:
        """Reload a spilled transaction (record + events) from the journal.

        This is what makes the registry bound a SPILL rather than a deletion:
        an offloaded tombstone still answers ``wait(action_nonce=...)``.  Only
        nonces recorded in ``_offloaded_transaction_nonces`` reach this path,
        so an unknown nonce never costs a file scan.
        """
        with self._lock:
            if nonce in self._act_transactions:
                return self._act_transactions[nonce]
            if nonce not in self._offloaded_transaction_nonces:
                return None
            generation = self.reset_generation
        journal_records, journal_events = self._scan_transaction_journal(nonce)
        record = journal_records.get(nonce)
        if record is None:
            # Reaching this scan means the nonce was previously offloaded.
            # Treat a missing record as damaged/incomplete recovery storage,
            # never as permission to reuse the nonce and apply the act twice.
            self._log_missing_journal_record(nonce, "record")
            raise TransactionJournalError(
                "Transaction journal is missing a known offloaded record."
            )
        record = dict(record)
        events = [] if record.get("compacted") else list(
            journal_events.get(nonce, []))
        expected_offloaded = int(record.get("events_offloaded", 0) or 0)
        if not record.get("compacted") and len(events) < expected_offloaded:
            self._log_missing_journal_record(nonce, "event prefix")
            raise TransactionJournalError(
                "Transaction journal is missing an offloaded event prefix."
            )
        with self._lock:
            if self.reset_generation != generation:
                raise Busy()  # A reset overtook the off-lock history read.
            existing = self._act_transactions.get(nonce)
            if existing is not None:
                return existing
            offloaded = min(
                int(record.get("events_offloaded", 0) or 0), len(events))
            record["events"] = events[offloaded:]
            record["events_offloaded"] = offloaded
            record["events_journalled"] = len(events)
            # Deliberately NOT evicting here: this record was just reloaded on
            # a caller's behalf and is the oldest by action_id, so an eviction
            # pass would spill it straight back out before the caller could
            # acknowledge the drain.  The next acceptance/ack prunes instead.
            self._act_transactions[nonce] = record
            return record

    @contextmanager
    def reading_transaction(self, nonce):
        """Recover off-lock and pin until the short admission has used it."""
        if not nonce:
            yield
            return
        with self._lock:
            self._transaction_read_pins[nonce] = self._transaction_read_pins.get(nonce, 0) + 1
        try:
            self._rehydrate_transaction_from_journal(nonce)
            yield
        finally:
            with self._lock:
                count = self._transaction_read_pins[nonce] - 1
                if count:
                    self._transaction_read_pins[nonce] = count
                else:
                    del self._transaction_read_pins[nonce]

    def _repair_transaction_journal_tail_locked(self) -> None:
        """Repair only an interrupted final append, under the journal lock."""
        JsonlStore(self._transaction_log_path).repair_tail()

    @write_behind(snapshot=True)
    def _persist_transaction(self, record: dict[str, Any]) -> bool:
        """Synchronously persist a snapshot before acknowledging an act."""
        path = self._transaction_log_path
        if not path:
            return True
        nonce = str(record.get("action_nonce") or "")
        # Retained snapshots must clear their own failure. Failed admissions
        # have nothing to replay; a later fsynced storage probe can heal those.
        item = (("snapshot", nonce) if nonce in self._transaction_snapshot_backlog
                else "storage")
        stored_record = _transaction_without_process_clocks(record)
        stored_record.pop("events", None)
        line = json.dumps({
            "journal_type": "act_transaction",
            "record": stored_record,
            "timestamp": record.get("accepted_at"),
        }, ensure_ascii=True) + "\n"
        persisted_events: list[tuple[str, str]] = []
        with self._transaction_log_lock:
            try:
                persisted_events = list(self._transaction_event_backlog)
                self._append_journal_batch_locked(''.join(row for _, row in persisted_events) + line)
                self._transaction_event_backlog = []
                self._transaction_journal_epoch += 1
            except OSError as exc:
                self._note_journal_attempt(False, item=item, error=exc)
                return False
            self._note_journal_attempt(True, item=item, flushed_events=True)
        self._mark_transaction_events_journalled(persisted_events)
        return True

    _touch_transaction_locked = staticmethod(touch_transaction)

    def _retire_act_locked(
        self, record: dict[str, Any], state: str, *, reason: str | None = None,
        error: str | None = None, delivery: str | None = None, **fields: Any,
    ) -> dict[str, Any]:
        return retire_act_record(
            record, state, reason=reason, error=error, delivery=delivery, **fields,
        )

    def _mark_transaction_events_journalled(
        self, persisted: list[tuple[str, str]],
    ) -> None:
        """Advance spill watermarks only for writes whose flush succeeded."""
        if not persisted:
            return
        counts: dict[str, int] = {}
        for nonce, _ in persisted:
            counts[nonce] = counts.get(nonce, 0) + 1
        with self._lock:
            for nonce, count in counts.items():
                record = self._act_transactions.get(nonce)
                if record is None or record.get("compacted"):
                    continue
                record["events_journalled"] = int(
                    record.get("events_journalled", 0) or 0
                ) + count
                if self._offload_transaction_events_locked(record):
                    self._remember_offloaded_nonce_locked(nonce)

    @write_behind(snapshot=True)
    def _persist_transaction_snapshot(self, record: dict[str, Any]) -> bool:
        """Persist state in order, retaining the latest failed snapshot."""
        nonce = str(record.get("action_nonce") or "")
        if not nonce:
            return self._persist_transaction(record)
        with self._transaction_snapshot_lock:
            self._retain_snapshot(record)
            for pending_nonce, entry in list(
                self._transaction_snapshot_backlog.items()
            ):
                if not self._persist_transaction(entry['record']):
                    return False
                with self._journal_health_lock:
                    self._transaction_snapshot_backlog.pop(pending_nonce, None)
        return True

    def _retain_snapshot(self, record):
        """Called under the snapshot lock; failure lifetime belongs to this work."""
        nonce = str(record['action_nonce'])
        with self._journal_health_lock:
            entry = self._transaction_snapshot_backlog.setdefault(nonce,
                dict(record={}, failed_at=None, failed_elapsed_at=None, error=None))
            if int(record.get('revision', 0)) >= int(entry['record'].get('revision', 0)):
                entry['record'] = dict(record)

    @write_behind(empty=lambda state: not state._transaction_snapshot_backlog)
    def _flush_transaction_snapshots(self) -> bool:
        """Retry state snapshots that previously lost a journal write."""
        with self._transaction_snapshot_lock:
            for nonce, entry in list(self._transaction_snapshot_backlog.items()):
                if not self._persist_transaction(entry['record']):
                    return False
                with self._journal_health_lock:
                    self._transaction_snapshot_backlog.pop(nonce, None)
        return True

    @contextmanager
    def _closing(self):
        """Acquire every disk lane before closure; unwind failed preparation."""
        self._durability.barrier()
        with self._transaction_snapshot_lock, self._transaction_log_lock, self._log_write_lock:
            with self._lock:
                previous_phase = self._slot_phase
            seal = self._sealed_transactions
            try:
                yield
            except BaseException:
                # A published terminal seal cannot truthfully be rolled back.
                if self._sealed_transactions is seal:
                    with self._lock:
                        self._slot_phase = previous_phase
                raise

    def _seal_and_flush_transactions(self, *, terminalize: bool = False,
                                     prepare_archive=None, require_ended=False, archive_generation=None) -> bool:
        with self._closing():
            return self._seal_transactions_locked(terminalize=terminalize,
                prepare_archive=prepare_archive, require_ended=require_ended,
                archive_generation=archive_generation)

    def _seal_transactions_locked(self, *, terminalize: bool = False,
                                     prepare_archive=None, require_ended=False, archive_generation=None) -> bool:
        """Stop mutation and durably flush complete state before teardown."""
        self._durability.barrier()
        with self._lock:
            if self._generation_fence is not None:
                raise Busy(not_applied=True)
            if self._sealed_transactions is not None:
                if not terminalize:
                    return False  # A committed free cannot become a reset.
                self._finish_terminal_memory_locked(self._sealed_transactions)
                return True
            if require_ended and self.status != 'ended':
                return False
            if self._slot_phase != SlotLifecycle.OPEN:
                return False
            self._slot_phase = SlotLifecycle.SEALING
        # A push that mutated state before the seal may still be doing its
        # off-lock journal work. Waiting for the snapshot lock joins that
        # pipeline; persisting every current record then covers both a writer
        # between its event and snapshot writes and any prior backlog.
        with self._transaction_snapshot_lock:
            with self._lock:
                snapshots = [
                    dict(record) for record in self._act_transactions.values()
                ]
            snapshots.sort(key=lambda snapshot: self._transaction_pending(
                str(snapshot.get("transaction_state", "accepted"))
            ))
            with self._transaction_log_lock:
                staged = self._terminal_stage
                reuse = (terminalize and staged is not None
                         and staged['signature'] == self._terminal_signature(snapshots)
                         and not self._transaction_snapshot_backlog
                         and not self._transaction_event_backlog
                         and os.path.isfile(staged['path']))
                if not reuse:
                    self._discard_terminal_stage_locked()
            # Only LIVE state may reach the current journal before commit.
            # Failed fsync can leave complete rows readable after a restart;
            # later compensating rows cannot make a refused free atomic.
            for snapshot in ([] if reuse else snapshots):
                self._retain_snapshot(snapshot)
            for nonce, entry in list(self._transaction_snapshot_backlog.items()):
                if not self._persist_transaction(entry['record']):
                    with self._lock:
                        self._slot_phase = SlotLifecycle.OPEN
                    return False
                with self._journal_health_lock:
                    self._transaction_snapshot_backlog.pop(nonce, None)
            if not self._flush_transaction_events():
                with self._lock:
                    self._slot_phase = SlotLifecycle.OPEN
                return False
            if terminalize:
                signature = self._terminal_signature(snapshots)
                for snapshot in snapshots:
                    state = snapshot.get("transaction_state")
                    if state == "applied" and snapshot.get("operation") == "drag":
                        if snapshot.get("drag_render_pending") is not False or not snapshot.get("settle_observed"):
                            snapshot.update(transaction_state="failed", drag_render_pending=False,
                                outcome="observation_unconfirmed", observation_unconfirmed=True, retry_safe=False,
                                readback_status="unavailable", readback_reason="slot_free",
                                error="Slot was freed before the drag result was observed.")
                            snapshot.pop("final_position", None)
                        else:
                            snapshot.update(transaction_state="settled", settled_by="drag_render_completed")
                    elif state == "applied" and self._click_render_unconfirmed(snapshot):
                        snapshot.update(self._click_render_failure(snapshot, "slot_free"),
                                        transaction_state="failed", delivery=DELIVERY_SENT)
                        snapshot.pop("error_cli", None)
                    elif state == "applied":
                        snapshot["transaction_state"] = "settled"
                        snapshot["settled_by"] = "slot_free"
                    elif state == "accepted":
                        snapshot["transaction_state"] = "failed"
                        snapshot['outcome_unconfirmed'] = bool(snapshot.get('dispatched'))
                        snapshot['error'] = (
                            'Slot was freed before the action outcome was confirmed.'
                            if snapshot.get('dispatched') else
                            'Slot was freed before the action was dispatched.'
                        )
                        snapshot.pop('error_cli', None)
                    else:
                        continue
                    self._touch_transaction_locked(snapshot)
                if not self._commit_terminal_journal(snapshots, prepare_archive, signature, archive_generation):
                    with self._lock:
                        self._slot_phase = SlotLifecycle.OPEN
                    return False
        if terminalize:
            with self._lock:
                self._finish_terminal_memory_locked(snapshots)
        return True

    _STREAM_ROW_TYPES = frozenset({
        "ending", "left_to_title", "gameplay_confirmed", "game_started", "game_resumed",
        "process_exiting", "process_gone", "reservation_ended",
    })

    def _stamp_stream_identity_locked(self, row: dict) -> None:
        row["instance_id"] = self.instance_id
        row["reset_generation"] = self.reset_generation
        if type(row.get("timeline_serial")) is not int and type(self._shim_timeline_serial) is int:
            row["timeline_serial"] = self._shim_timeline_serial

    def _closure_row(self) -> dict:
        """The stream's closing row. Called while sealing (no events admitted)."""
        row = {"type": "reservation_ended", "process": self._process_knowledge or "unconfirmed",
               "timestamp": time.time(), "_seq": self.event_counter + 1}
        self._stamp_stream_identity_locked(row)
        return row

    def _finish_terminal_memory_locked(self, snapshots):
        """Idempotent completion after the journal's terminal commit point."""
        if not self._closure_published:
            # Same row the journal seal recorded (or, for a journal-less slot,
            # a memory-only one, like its transcript-only archive).
            closure = dict(self._staged_closure or self._closure_row())
            self.event_counter = max(self.event_counter, int(closure["_seq"]))
            self.transcript.append(closure)
            # The free flushes these rows before it closes the log.
            self._log_event(closure)
            self._closure_published = True
            if self.status != "ended":
                self.status = "ended"
                self.end_reason = "reservation_ended"
        for snapshot in snapshots:
            nonce = str(snapshot.get("action_nonce") or "")
            if nonce in self._act_transactions:
                self._act_transactions[nonce] = snapshot
        self._active_action_nonce = None
        self._mark_settled_locked(None)
        self.pending_commands[:] = [command for command in self.pending_commands
                                    if command.get("name") != "act"]
        # Generic receipts are retained in this bridge's bounded memory, like
        # input outcomes. Publish interruption only after the seal committed.
        for receipt in self._cancel_queued_commands_locked("slot_closed"):
            self.event_counter += 1
            receipt["_seq"] = self.event_counter
            self.transcript.append(receipt)
            self._log_event(receipt)
            self._delivered_command_result_nonces[receipt["nonce"]] = dict(receipt)
        while len(self._delivered_command_result_nonces) > self._MAX_COMMAND_RESULT_NONCES:
            self._delivered_command_result_nonces.popitem(last=False)

    def _terminal_signature(self, snapshots):
        return (self._transaction_log_path, self._transaction_journal_epoch,
                self.event_counter, self._process_knowledge,
                self.registration_launch_id, getattr(self, 'bridge_launch_id', None),
                self.game_pid, getattr(self, 'credential_hash', None),
                json.dumps(snapshots, sort_keys=True, ensure_ascii=True))

    def _discard_terminal_stage_locked(self):
        stage, self._terminal_stage = self._terminal_stage, None
        if stage is not None:
            try:
                os.unlink(stage['path'])
            except OSError:
                pass  # Dead-owner startup cleanup also covers a held staging file.

    def _commit_terminal_journal(self, snapshots, prepare_archive, signature, archive_generation=None):
        """Snapshot lock held. Atomic replacement is the free's commit point.

        The archive index is prepared first, but its seal ID grants recovery
        only after the matching journal has been published. A failed append,
        fsync or replacement therefore leaves the old live journal authoritative.
        """
        path = self._transaction_log_path
        if not path or not snapshots:
            self._sealed_transactions = snapshots
            self._slot_phase = SlotLifecycle.CLOSED
            return True
        temp_path = None
        publishing = False
        with self._transaction_log_lock:
            try:
                # An off-lock event writer may have advanced the journal after
                # the initial reuse check. Never publish a stale staged copy.
                signature = signature[:1] + (self._transaction_journal_epoch,) + signature[2:]
                stage = self._terminal_stage
                if stage is not None and stage['signature'] != signature:
                    self._discard_terminal_stage_locked()
                    stage = None
                if stage is None:
                    seal_id = secrets.token_hex(16)
                    self._repair_transaction_journal_tail_locked()
                    fd, temp_path = JsonlStore.stage(path)
                    with os.fdopen(fd, "wb") as target:
                        with open(path, "rb") as source:
                            shutil.copyfileobj(source, target)
                        for snapshot in snapshots:
                            record = _transaction_without_process_clocks(snapshot)
                            record.pop("events", None)
                            target.write((json.dumps(dict(journal_type="act_transaction",
                                record=record, timestamp=time.time()), ensure_ascii=True) + "\n").encode("utf-8"))
                        closure = self._closure_row()
                        target.write((json.dumps(dict(journal_type="act_transaction_seal",
                            seal_id=seal_id, closure=closure), ensure_ascii=True) + "\n").encode("utf-8"))
                        JsonlStore.sync(target)
                    stage = self._terminal_stage = dict(path=temp_path, seal_id=seal_id,
                        signature=signature, archive_prepared=False, closure=closure)
                    temp_path = None  # Retained until commit, invalidation, or dead-owner cleanup.
                seal_id = stage['seal_id']
                generation = archive_generation() if archive_generation is not None else 0
                if not stage['archive_prepared'] or stage.get('archive_generation') != generation:
                    if prepare_archive is not None and not prepare_archive(seal_id):
                        return False
                    stage['archive_prepared'] = True
                    stage['archive_generation'] = generation
                publishing = True
                JsonlStore.publish(stage['path'], path)
                self._staged_closure = stage.get('closure')
                self._terminal_stage = None
                self._transaction_seal_id = seal_id
                self._sealed_transactions = snapshots
                self._slot_phase = SlotLifecycle.CLOSED
                self._transaction_journal_epoch += 1
                # Replacement has committed. Even a directory-sync failure
                # cannot truthfully reopen the slot or report a refused free.
                try:
                    JsonlStore.sync_directory(path)
                except OSError as exc:
                    diagnostic(f"[bridge] Slot free committed; journal directory durability unconfirmed: {exc}",
                          file=sys.stderr)
                return True
            except OSError as exc:
                # A reader denying replacement did not fail a journal write.
                if not publishing:
                    self._note_journal_attempt(False, error=exc)
                return False
            finally:
                if temp_path is not None:
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass

    @write_behind(retry='_flush_transaction_events', event=True)
    def _persist_transaction_event(self, nonce: str, event: dict[str, Any]) -> bool:
        path = self._transaction_log_path
        if not path:
            return True
        line = json.dumps({
            "journal_type": "act_transaction_event",
            "action_nonce": nonce,
            "event": event,
            "timestamp": event.get("timestamp"),
        }, ensure_ascii=True) + "\n"
        # Take the batch out of the backlog BEFORE writing and put exactly it
        # back on failure.  Appending this line to a backlog the failed write
        # may or may not have cleared is what let one batch be written (and
        # later counted) twice; the loader's (action_id, _seq, type) dedup
        # bounds the damage on disk either way, but the in-memory watermark it
        # feeds must count each event once.
        with self._transaction_log_lock:
            if len(self._transaction_event_backlog) >= self._MAX_TRANSACTION_EVENT_BACKLOG:
                # This line has not joined the backlog yet. An exception keeps
                # its original writer operation pending; False would replace it
                # with a backlog flush and silently lose this particular line.
                if not self._flush_transaction_events():
                    raise OSError('Journal backlog full; event not yet retained')
            persisted_events = self._transaction_event_backlog + [(nonce, line)]
            self._transaction_event_backlog = []
            try:
                self._append_journal_batch_locked(''.join(row for _, row in persisted_events))
                self._transaction_journal_epoch += 1
            except OSError as exc:
                # The lock was held throughout, so nothing was appended to the
                # emptied backlog meanwhile: restoring the batch is exact.
                self._transaction_event_backlog = persisted_events
                self._note_journal_attempt(False, item="events", error=exc)
                return False
            self._note_journal_attempt(True, item="events", flushed_events=True)
        self._mark_transaction_events_journalled(persisted_events)
        return True

    def _persist_transaction_meta(
        self, *, reset_generation: int | None = None,
        next_action_id: int | None = None, terminal_snapshots=(), timestamp=None, reset_request_id=None,
        reset_issued_against=None,
    ) -> bool:
        # Freeze the generation at admission, not when the writer gets to it.
        return self._write_transaction_meta(
            reset_generation=self.reset_generation if reset_generation is None else reset_generation,
            next_action_id=self._next_action_id if next_action_id is None else next_action_id,
            terminal_snapshots=terminal_snapshots, timestamp=timestamp,
            reset_request_id=reset_request_id,
            reset_issued_against=reset_issued_against)

    @write_behind
    def _write_transaction_meta(self, *, reset_generation, next_action_id, terminal_snapshots=(), timestamp=None,
                                reset_request_id=None, reset_issued_against=None) -> bool:
        path = self._transaction_log_path
        if not path:
            return True
        line = json.dumps({
            "journal_type": "act_transaction_meta",
            "reset_request_id": reset_request_id,
            "reset_issued_against": reset_issued_against,
            # A reset fence and its terminal outcomes are one crash-atomic line.
            "terminal_snapshots": [dict((k, v) for k, v in _transaction_without_process_clocks(row).items()
                                        if k != "events")
                                   for row in terminal_snapshots],
            "reset_generation": (
                self.reset_generation if reset_generation is None
                else reset_generation
            ),
            "next_action_id": (
                self._next_action_id if next_action_id is None else next_action_id
            ),
            # Ordinary metadata has no wall-clock identity. Explicit reset
            # plans supply a frozen timestamp; otherwise retries stay identical.
            "timestamp": timestamp,
        }) + "\n"
        persisted_events: list[tuple[str, str]] = []
        with self._transaction_log_lock:
            try:
                persisted_events = list(self._transaction_event_backlog)
                suffix = ''.join(pending_line for _, pending_line in persisted_events) + line
                self._append_journal_batch_locked(suffix)
                self._transaction_event_backlog = []
                self._transaction_journal_epoch += 1
            except OSError as exc:
                self._note_journal_attempt(False, error=exc)
                return False
            self._note_journal_attempt(True, flushed_events=True)
        self._mark_transaction_events_journalled(persisted_events)
        return True

    @write_behind
    def _write_generation_fence(self) -> bool:
        # The automatic retry may arrive while a synchronous reset/load is
        # still writing. One bounded owner publishes the transition once.
        with self._generation_fence_lock:
            fence = self._generation_fence
            if fence is not None and fence.state == 'faulted':
                return False
            try:
                result = self._commit_generation_fence()
            except Exception as exc:
                if fence is not None:
                    fence.note_result(exc)
                raise
            if fence is not None:
                fence.note_result()
            return result

    def _commit_generation_fence(self) -> bool:
        """Retry one idempotent fence, then publish its transition exactly once.

        HTTP and direct loads retain the same transition here until fsync.
        New producers are fenced throughout, including while this callback runs.
        """
        with self._lock:
            fence = self._generation_fence
        if fence is None:
            return True
        if not fence.durable:
            if not self._persist_transaction_meta(**fence.record):
                fence.failed = True
                return False
            fence.durable = True
            fence.state = 'durable'
        if fence.changes is not None:
            with self._lock:
                old_log = self._log_file
                self.__dict__.update(fence.changes)
                fence.changes = None
            if old_log is not None:
                try:
                    old_log.close()
                except Exception as exc:
                    diagnostic('[bridge] Reset committed; log close failed: {}'.format(exc))
        elif fence.load_event is not None:
            with self._lock:
                applied = fence.load_event['restore_id'] in self._seen_restorations
            if not applied:
                self._push_event_serialized(fence.load_event, generation_barrier_committed=True,
                                            completion=fence.completion)
            # Preserve the entire completion before any disk work: a bounded
            # log/snapshot lock can expire after the memory transition. Retry
            # only its unfinished writes, never its synthetic receipts.
            while fence.completion:
                name, args = fence.completion[0]
                if getattr(self, name)(*args) is False:
                    if name == '_persist_transaction_event':
                        fence.completion[0] = ('_flush_transaction_events', ())
                    fence.failed = True
                    return False
                fence.completion.pop(0)
        with self._lock:
            if self.reset_generation != fence.record['reset_generation']:
                raise GenerationTransitionError('Generation fence transition did not reach its target')
            if fence.source and fence.source.get('_shim_instance') == self._shim_transport.instance:
                self._shim_transport.commit('/reset', fence.source)
            if fence.record.get('reset_request_id'):
                self._client_reset_receipts[fence.record['reset_request_id']] = dict(
                    generation=self.reset_generation, issued_against=fence.record['reset_issued_against'])
                while len(self._client_reset_receipts) > 256:
                    self._client_reset_receipts.popitem(last=False)
            fence.state = 'applied'
            self._generation_fence = None
        return True

    @write_behind(required=False)
    def _maybe_rewrite_transaction_journal(self) -> bool:
        """Rewrite the append-only journal from live state when it gets large.

        Retention policy: the journal is an INDEX over the playthrough JSONL,
        not a second archive.  Once it grows past
        the initial ``_MAX_TRANSACTION_JOURNAL_BYTES`` budget (then twice the
        previous compacted size), it is rewritten to the current
        registry — one record line per transaction, event lines only for
        transactions whose scoped output has not been drained yet.  Tombstones
        and already-drained history do not survive the rewrite as events.

        SPILL-AWARE: the registry is a bounded cache over this file, so the
        rewrite must also carry forward (a) the offloaded event PREFIX of a
        record whose oldest events live only here, and (b) whole records that
        were evicted as offloaded tombstones.  Dropping either would turn the
        memory bound into data loss the moment the journal happened to grow.
        """
        with self._lock:
            if self._generation_fence is not None:
                return False  # Never compact the uncertain generation transition.
        path = self._transaction_log_path
        if not path:
            return False
        try:
            if os.path.getsize(path) <= max(
                    self._MAX_TRANSACTION_JOURNAL_BYTES, self._transaction_rewrite_floor):
                return False
        except OSError:
            return False
        # Flush before sampling, then read records, fences and epoch in the
        # same journal section. A failed fsync may have left a newer fence on
        # disk than live memory; compaction must never erase it.
        if not self._flush_transaction_events():
            return False
        try:
            with self._transaction_log_lock:
                journal_records, journal_events, journal_meta = self._read_transaction_journal_locked()
                snapshot_epoch = self._transaction_journal_epoch
        except TransactionJournalError as exc:
            self._log_refused_journal_compaction(exc)
            return False
        with type(self)._missing_journal_record_log_lock:
            type(self)._missing_journal_record_logged.pop(
                (str(self._transaction_log_path), '', 'compaction_refused'), None)
        with self._lock:
            if self._slot_phase != SlotLifecycle.OPEN:
                return False
            # Under write-behind the registry can be ahead of this ticket.
            # Compact only the durable prefix; future queued snapshots must
            # not appear in recovery before their own preceding events. The
            # journal is read either way, so the durable prefix costs nothing
            # extra, and memory may also lag it.
            written_only = (self._durability.engaged
                            or journal_meta['reset_generation'] > self.reset_generation)
            snapshot = ([dict(record) for record in journal_records.values()] if written_only
                        else [dict(record) for record in self._act_transactions.values()])
            spilled = [
                nonce for nonce in self._offloaded_transaction_nonces
                if nonce not in self._act_transactions
                and nonce in journal_records
            ] if not written_only else []
            meta = {
                "journal_type": "act_transaction_meta",
                "reset_receipts": journal_meta['reset_receipts'],
                "reset_generation": max(self.reset_generation, journal_meta['reset_generation']),
                "next_action_id": max(self._next_action_id, journal_meta['next_action_id']),
                "timestamp": time.time(),
            }
        for nonce in spilled:
            retained = dict(journal_records[nonce])
            retained.pop("events", None)
            snapshot.append(retained)
        lines = [json.dumps(meta) + "\n"]
        if self._transaction_seal_id:
            lines.append(json.dumps(dict(journal_type="act_transaction_seal",
                seal_id=self._transaction_seal_id)) + "\n")
        for record in snapshot:
            nonce = str(record.get("action_nonce") or "")
            if record.get("compacted"):
                events: list[dict[str, Any]] = []
            else:
                # Logical event list = the prefix that lives only in the
                # journal + whatever is still resident.  A record that was
                # evicted entirely has no resident tail at all.
                tail = record.pop("events", None)
                offloaded = int(record.get("events_offloaded", 0) or 0)
                stored = journal_events.get(nonce, [])
                if tail is None:
                    events = stored
                else:
                    events = stored[:offloaded] + list(tail)
            record.pop("events", None)
            lines.append(json.dumps({
                "journal_type": "act_transaction",
                "record": _transaction_without_process_clocks(record),
                "timestamp": time.time(),
            }, ensure_ascii=True) + "\n")
            # Events are rewritten whole (not from drain_index): the record's
            # cursor indexes into this list, so trimming the prefix here would
            # make a reload skip that many real undrained events.  The size
            # win comes from dropping tombstoned history and the per-revision
            # record snapshots the append-only log accumulated.
            for event in events:
                lines.append(json.dumps({
                    "journal_type": "act_transaction_event",
                    "action_nonce": record.get("action_nonce"),
                    "event": event,
                    "timestamp": time.time(),
                }, ensure_ascii=True) + "\n")
        temp_path = None
        try:
            with self._transaction_log_lock:
                if (self._transaction_journal_epoch != snapshot_epoch
                        or self._generation_fence is not None):
                    return False
                publishing = False
                try:
                    fd, temp_path = JsonlStore.stage(path)
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        for line in lines:
                            stream.write(line)
                        persisted_events = list(self._transaction_event_backlog)
                        for _, pending_line in persisted_events:
                            stream.write(pending_line)
                        JsonlStore.sync(stream)
                    publishing = True
                    JsonlStore.publish(temp_path, path)
                    publishing = False
                    JsonlStore.sync_directory(path)
                    # Permanent nonce records eventually exceed the initial budget.
                    # Require growth before rewriting again, even at that floor.
                    self._transaction_rewrite_floor = 2 * os.path.getsize(path)
                    self._transaction_event_backlog = []
                    self._transaction_journal_epoch += 1
                except OSError as exc:
                    # A reader denying replacement (Windows) leaves the old
                    # journal whole: compaction is skipped, no write failed,
                    # so actions must not pause. Like the terminal commit.
                    if not publishing:
                        self._note_journal_attempt(False, error=exc)
                    raise
                self._note_journal_attempt(True, flushed_events=True)
            self._mark_transaction_events_journalled(persisted_events)
            return True
        except OSError:
            try:
                if temp_path is not None:
                    os.remove(temp_path)
            except OSError:
                pass
            return False

    @write_behind(empty=lambda state: not state._transaction_event_backlog)
    def _flush_transaction_events(self) -> bool:
        """Retry buffered transaction event writes without changing state."""
        path = self._transaction_log_path
        if not path:
            return True
        persisted_events: list[tuple[str, str]] = []
        with self._transaction_log_lock:
            try:
                if not self._transaction_event_backlog:
                    return True
                persisted_events = list(self._transaction_event_backlog)
                self._append_journal_batch_locked(''.join(row for _, row in persisted_events))
                self._transaction_event_backlog = []
                self._transaction_journal_epoch += 1
            except OSError as exc:
                self._note_journal_attempt(False, item="events", error=exc)
                return False
            self._note_journal_attempt(True, item="events", flushed_events=True)
        self._mark_transaction_events_journalled(persisted_events)
        return True

    def _note_journal_failure(self, error=None):
        self._note_journal_attempt(False, error=error)

    def _note_journal_attempt(self, ok, *, item="storage", flushed_events=False, error=None):
        """Publish health from unresolved failures, never queued/in-flight I/O.

        Successful writes only heal the items they durably wrote. In particular,
        a metadata/event write cannot reset a failed snapshot's outage age.
        The separate short lock never holds up state reads during disk I/O.
        """
        with self._journal_health_lock:
            previous = self._journal_attempt
            now = time.time()
            elapsed = time.monotonic()
            entry = (self._transaction_snapshot_backlog.get(item[1])
                     if isinstance(item, tuple) and item[0] == 'snapshot' else None)
            if entry is not None:
                if ok:
                    entry.update(failed_at=None, failed_elapsed_at=None, error=None)
                else:
                    if entry['failed_at'] is None:
                        entry['failed_at'] = now
                        entry['failed_elapsed_at'] = elapsed
                    entry['error'] = storage_error_text(error)
            if ok:
                if entry is None:
                    self._journal_failures.pop(item, None)
                self._journal_failures.pop("storage", None)
                if flushed_events:
                    self._journal_failures.pop("events", None)
            elif entry is None:
                self._journal_failures.setdefault(item, (elapsed, now))
            if not ok and error is not None:
                # The OS cause: "disk full" outranks a bare outage.
                self._journal_error = storage_error_text(error)
            failures = list(self._journal_failures.values()) + [(pending['failed_elapsed_at'], pending['failed_at'])
                for pending in self._transaction_snapshot_backlog.values() if pending['failed_at'] is not None]
            oldest = min(failures, key=lambda pair: pair[0], default=None)
            started, since = oldest if oldest is not None else (None, None)
            if since is None:
                self._journal_error = None
            self._journal_attempt = dict(ok=since is None, at=now,
                failure_since=since, failed_items=len(failures),
                last_attempt_ok=ok, _failure_started=started,
                **({'error': self._journal_error} if self._journal_error else {}))
            cause = self._journal_error
        if not ok and previous["ok"]:
            diagnostic("[bridge] Journal unavailable{}; buffered deliveries retained and new actions paused.".format(
                " ({})".format(cause) if cause else ""), flush=True)
        elif not ok and cause and cause != previous.get("error"):
            diagnostic("[bridge] Journal still unavailable ({}).".format(cause), flush=True)

    def retry_journal(self):
        """Retry storage independently of agent traffic; never replay an act."""
        self._durability.kick()
        with self._lock:
            fenced = self._generation_fence is not None
        if fenced:
            if self._durability.status()['pending']:
                return  # The original ticket already retries this same record.
            # A synchronous reset/direct load can fail outside a ticket. Give
            # it to the slot writer, so no stalled slot delays other retries.
            with self._durability.batch():
                self._write_generation_fence()
            return
        if self._slot_phase != SlotLifecycle.OPEN or not self._transaction_log_path:
            return
        if (self._journal_attempt["ok"] and not self._transaction_event_backlog
                and not self._transaction_snapshot_backlog):
            # Unacknowledged play still accumulates superseded snapshots.
            # Check size on the slot writer, never on this bridge-wide thread.
            # Compaction keeps all undrained output and nonce evidence.
            now = time.monotonic()
            if now >= self._next_journal_maintenance_at:
                with self._durability.batch(reserve=False):
                    self._maybe_rewrite_transaction_journal()
                self._next_journal_maintenance_at = now + 5.0
            return
        if self._durability.engaged and self._durability.current is None:
            # Pending work retries itself. A failed exclusive seal may instead
            # leave a storage probe owing after the queue emptied; enqueue it,
            # never run disk work on the bridge-wide retry thread.
            if self._durability.status()['pending']:
                return
            with self._durability.batch():
                self.retry_journal()
            return
        if not self._flush_transaction_snapshots() or not self._flush_transaction_events():
            return
        if not self._journal_attempt["ok"]:
            # A failed admission may leave no backlog. Probe through a real
            # fsynced metadata write, never by admitting that action again.
            self._persist_transaction_meta()

    def _transaction_view_locked(
        self, record: dict[str, Any], *, deduplicated: bool = False,
    ) -> dict[str, Any]:
        return build_transaction_view(record, deduplicated=deduplicated)

    _ACTION_EVENT_TYPES = ACTION_EVENT_TYPES
    _ACTION_TRAILING_EVENT_TYPES = ACTION_TRAILING_EVENT_TYPES
    _ACTION_OUTCOME_EVENT_TYPES = ACTION_OUTCOME_EVENT_TYPES
    _SUPERSEDING_COMMANDS = SUPERSEDING_COMMANDS

    def _mark_settled_locked(self, nonce: str | None, settled_at: float | None = None) -> None:
        (
            self._last_settled_action_nonce,
            self._last_settled_at,
            self._post_settle_events,
        ) = mark_settled_window(nonce, settled_at, now_mono=time.monotonic())

    def _post_settle_attribution_nonce_locked(self) -> str | None:
        (
            attributed,
            self._last_settled_action_nonce,
            self._last_settled_at,
            self._post_settle_events,
        ) = check_post_settle_attribution(
            self._last_settled_action_nonce,
            self._last_settled_at,
            self._post_settle_events,
            now_mono=time.monotonic(),
            max_events=self._ACTION_POST_SETTLE_MAX_EVENTS,
            grace=self._ACTION_POST_SETTLE_GRACE,
        )
        return attributed

    def _dispatch_exit_error_locked(self) -> str | None:
        return dispatch_exit_error(self._process_knowledge)

    def _fail_stale_queued_acts_locked(self) -> list[dict[str, Any]]:
        """Cancel every accepted act whose target changed before dispatch.

        The accepted-to-dispatched race exists for an ordinary act as well as
        one admitted over an idle predecessor. Once dispatched, the shim owns
        the act and its own target validation is authoritative.
        """
        stale_nonces = {
            str(command.get("nonce"))
            for command in self.pending_commands
            if command.get("name") == "act"
            and command.get("nonce")
            and (
                successor := self._act_transactions.get(
                    str(command.get("nonce"))
                )
            ) is not None
            and successor.get("transaction_state") == "accepted"
            and not successor.get("dispatched")
            and not self._act_decision_current_locked(command, require_binding=True)
        }
        if not stale_nonces:
            return []
        self.pending_commands[:] = [
            command for command in self.pending_commands
            if not (
                command.get("name") == "act"
                and str(command.get("nonce")) in stale_nonces
            )
        ]
        error = self._dispatch_exit_error_locked() or (
            "Did not act: the screen changed. Read the state again and wait for any unfinished action before retrying.")
        canceled_snapshots: list[dict[str, Any]] = []
        for action_nonce in stale_nonces:
            canceled_snapshots.append(self._retire_act_locked(
                self._act_transactions[action_nonce], "failed",
                reason="admission_revoked_before_dispatch", delivery=DELIVERY_NOT_SENT,
                error=error))
        return canceled_snapshots

    def _cancel_stale_queued_acts_locked(self) -> list[dict[str, Any]]:
        """The actionable surface changed: cancel what can no longer resolve.

        Called from ``push_event`` / ``set_pending_request`` once the whole
        state mutation is done and the actionable-surface signature is known
        to differ. Two disciplines it must keep:

        * **Content, not events.** The trigger is a canonical-interaction,
          choices, screen-buttons, or request-identity/content delta, never
          merely "an event happened". Context-only state is excluded.
        * **Queue plus registry, not ``_active_action_nonce``.** Every accepted
          undispatched act in the queue is protected, including an ordinary
          act with no idle predecessor. Released priors are swept separately
          so their provisional admission is revoked with the same mutation.

        Returns every snapshot the caller must persist — cancelled acts and
        the priors whose admission was revoked.
        """
        snapshots = self._fail_stale_queued_acts_locked()
        for record in list(self._act_transactions.values()):
            if (
                record.get("transaction_state") == "applied"
                and revoke_released_admission_record(record, now_mono=time.monotonic())
            ):
                snapshots.append(dict(record))
        return snapshots

    def confirm_retired_instance_act(self, event: dict) -> bool:
        """A replaced shim instance's late act receipt confirms only that act.

        The instance's outbox is otherwise retired: nothing else it sends
        reaches the stream, but the game did run (or refuse) the act.
        """
        from .shim_schema import shim_payload_error
        if shim_payload_error(event):
            return False
        if self._durability.current is not None:
            # Admitted as a replay (a read): reserve before changing state.
            self._durability.reserve()
        with self._lock:
            # A reset stages the next transaction table. Keep the receipt
            # in the outbox until that table has been published.
            if self._generation_fence is not None and self._generation_fence.changes is not None:
                raise Busy(not_applied=True)
            # The new instance may not have reset yet: the act can still be
            # open. Record its outcome now, so reset and slot archival read
            # the same result whichever comes next.
            record = self._act_transactions.get(str(event.get("nonce") or ""))
            snapshot = (self._apply_act_receipt_locked(record, dict(event), late=True)
                        if self._act_receipt_mode_locked(record, event, retired_instance=True) == "late"
                        else None)
            row = (None if snapshot is None or snapshot.get("compacted")
                   else dict(record["events"][-1]))
        if snapshot is None:
            return False
        if row is not None:
            # Like push_event: the receipt row, then the snapshot.
            self._persist_transaction_event(snapshot["action_nonce"], row)
        self._persist_transaction_snapshot(snapshot)
        return True

    _is_final_act_receipt = staticmethod(is_final_act_receipt)

    def _act_receipt_mode_locked(self, record, event: dict, *, retired_instance: bool) -> str | None:
        return act_receipt_mode(
            record,
            event,
            retired_instance=retired_instance,
            current_generation=self.reset_generation,
        )

    def _apply_act_receipt_locked(self, record: dict, event: dict, *, late: bool) -> dict:
        """Apply an admitted act receipt using ``decide_act_receipt``.

        ``_retire_request_ended_by_story_entry_locked`` runs before capturing
        the baseline screen signatures when a deferred receipt completes, and
        ``_observe_transaction_settle_locked`` runs after ``applied_at``,
        ``applied_elapsed_at``, and ``touch_transaction`` are recorded.
        """
        decision = decide_act_receipt(
            record,
            event,
            late=late,
            active_action_nonce=self._active_action_nonce,
            now_wall=time.time(),
            now_mono=time.monotonic(),
            shim_instance=self._shim_transport.instance,
            shim_timeline_serial=self._shim_timeline_serial,
        )
        if decision.stamped_action_id is not None:
            event["action_id"] = decision.stamped_action_id
        record.clear()
        record.update(decision.record)
        self.pending_commands[:] = [
            queued
            for queued in self.pending_commands
            if not (queued.get("nonce") == decision.dequeue_act_nonce and queued.get("name") == "act")
        ]
        self._active_action_nonce = decision.next_active_nonce
        if decision.settled_nonce is not None:
            self._mark_settled_locked(decision.settled_nonce, None)
        if decision.retire_story_entry:
            self._retire_request_ended_by_story_entry_locked(record, event)
        if decision.capture_initial_screen:
            record["initial_screen_signature"] = self._action_screen_signature(
                self.current_game_state
            )
            record["initial_screen_choice_content_signature"] = (
                self._choice_screen_content_signature(self.current_game_state)
            )
            record["initial_button_content_signature"] = enabled_button_content_signature(
                self.current_game_state
            )
            record["initial_interaction_serial"] = (self.current_game_state or {}).get(
                "interaction_serial"
            )
        if decision.observe_pending_settle:
            self._observe_transaction_settle_locked(pending=self.pending_request)
        return dict(record)

    def _record_transaction_event_locked(self, event: dict[str, Any], *, receipt_mode: Any=False) -> tuple[str | None, bool]:
        return record_transaction_event(
            self, event, now_mono=time.monotonic(), receipt_mode=receipt_mode,
        )

    def _supersede_active_transaction_for_command_locked(self, event: dict[str, Any]) -> dict[str, Any] | None:
        return supersede_for_command(self, event)

    def _observe_transaction_settle_locked(self, *, pending: dict | None=None, ended: bool=False, screen: dict | None=None) -> dict[str, Any] | None:
        return observe_transaction_settle(
            self, now_mono=time.monotonic(), pending=pending, ended=ended, screen=screen,
        )

    def _withdraw_held_line_settle_locked(self, record: dict[str, Any] | None, screen: dict | None) -> None:
        withdraw_held_line_record(record, screen, now_mono=time.monotonic())

    _held_line_successor = staticmethod(held_line_successor)

    def _transaction_settle_grace(self, record: dict[str, Any]) -> float:
        return transaction_settle_grace(
            record,
            structural_grace=self._ACTION_SETTLE_GRACE,
            choice_attributed_grace=self._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
            attributed_grace=self._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
        )

    def _transaction_holds_admission_locked(
        self, record: dict[str, Any],
    ) -> bool:
        return transaction_holds_admission(
            record,
            now_mono=time.monotonic(),
            structural_grace=self._ACTION_SETTLE_GRACE,
            choice_attributed_grace=self._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
            attributed_grace=self._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
        )

    _click_render_unconfirmed = staticmethod(click_render_unconfirmed)
    _click_render_failure = staticmethod(click_render_failure)

    def _fail_click_observation_locked(self, record: dict, reason: str) -> None:
        if self._active_action_nonce == record.get("action_nonce"):
            self._active_action_nonce = None
        fail_click_observation_record(record, reason)

    def _fail_drag_observation_locked(self, record: dict, reason: str) -> None:
        if self._active_action_nonce == record.get("action_nonce"):
            self._active_action_nonce = None
        fail_drag_observation_record(record, reason)

    def _apply_drag_result_locked(self, record: dict, event: dict) -> None:
        if apply_drag_receipt_record(record, event, now_wall=time.time(), now_mono=time.monotonic()):
            if self._active_action_nonce == record.get("action_nonce"):
                self._active_action_nonce = None

    def _finalize_transaction_if_quiet_locked(
        self, record: dict[str, Any],
    ) -> bool:
        changed, action, settled_at = finalize_transaction_if_quiet(
            record,
            now_mono=time.monotonic(),
            now_wall=time.time(),
            click_timeout=self._CLICK_RENDER_OBSERVATION_TIMEOUT,
            structural_grace=self._ACTION_SETTLE_GRACE,
            choice_attributed_grace=self._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
            attributed_grace=self._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE,
            shim_seen_at=self._last_shim_command_poll_at,
            idle_ttl=self._ACTION_APPLIED_IDLE_TTL,
            live_multiplier=self._ACTION_LIVE_SHIM_IDLE_MULTIPLIER,
        )
        if action in ("failed_drag", "failed_click"):
            if self._active_action_nonce == record.get("action_nonce"):
                self._active_action_nonce = None
        elif action == "settled":
            nonce = record.get("action_nonce")
            if self._active_action_nonce == nonce:
                self._active_action_nonce = None
            self._mark_settled_locked(nonce, settled_at)
        return changed

    def _shim_heartbeat_alive_locked(self, now: float) -> bool:
        return shim_heartbeat_alive(
            self._last_shim_command_poll_at,
            now_mono=now,
            idle_ttl=self._ACTION_APPLIED_IDLE_TTL,
        )

    def _settle_transaction_locked(
        self, record: dict[str, Any], settled_at: float | None = None,
    ) -> None:
        nonce = record.get("action_nonce")
        if settle_transaction_record(record):
            if self._active_action_nonce == nonce:
                self._active_action_nonce = None
            self._mark_settled_locked(nonce, settled_at)
        else:
            if self._active_action_nonce == nonce:
                self._active_action_nonce = None

    def _finalize_active_transaction_if_quiet_locked(self) -> dict[str, Any] | None:
        """Advance the active transaction at a boundary or idle gate.

        Called from event push, a new pending request, and the next act
        submission, so lifecycle progress never depends on a client polling
        ``/transaction``. An un-polled applied record used to block the next
        act forever (act(wait=False) wedged the slot).
        """
        record = self._act_transactions.get(self._active_action_nonce or "")
        if record is None:
            return None
        if self._finalize_transaction_if_quiet_locked(record):
            return dict(record)
        return None

    def _reap_idle_applied_transactions_locked(self) -> list[dict[str, Any]]:
        """Advance every applied record past its idle budget.

        This sweep opens admission after the appropriate idle budget. It does
        not settle a released transaction: silence is not a story boundary,
        and dead processes are handled by slot reaping/free.

        ``_finalize_active_transaction_if_quiet_locked`` only ever looks at
        ``_active_action_nonce``.  A record can be applied while that pointer
        is elsewhere (a bridge restart reconstructing more than one live
        record, or an active nonce cleared by a failed sibling), so the
        in-flight guard is swept the same way the lease TTL is: from every
        opportunistic site, over the whole registry.
        """
        reaped: list[dict[str, Any]] = []
        for record in list(self._act_transactions.values()):
            if record.get("transaction_state") != "applied":
                continue
            if record.get("settle_observed"):
                # The observed-boundary path belongs to the active pointer;
                # this sweep exists only for the never-observed wedge.
                continue
            if self._finalize_transaction_if_quiet_locked(record):
                reaped.append(dict(record))
        return reaped

    def _compact_transaction_locked(self, record: dict[str, Any]) -> bool:
        return compact_transaction_record(record, total_events=self._transaction_event_total(record))

    def _evict_transactions_locked(self) -> None:
        """Bound the registry by SPILLING to the journal, never by deleting.

        Two tiers, oldest first:

        1. **Drained tombstones** are already event-free; dropping the dict
           costs nothing recoverable.
        2. **Settled records that still hold UNDRAINED output** are not
           destroyed.  Their events were journalled as they arrived, so the
           record becomes an *offloaded tombstone* — identities, terminal
           state and the drain boundary survive in the journal, the nonce is
           remembered in ``_offloaded_transaction_nonces``, and a later
           ``wait(action_nonce=...)`` rehydrates the whole thing from disk
           (``_rehydrate_transaction_from_journal``).

        Pending transactions are never touched.  With no journal configured
        tier 2 is skipped entirely and the registry is allowed to exceed the
        target: bounding RAM must not cost story text that has nowhere to live.
        """
        if len(self._act_transactions) <= self._MAX_ACT_TRANSACTIONS:
            return
        # Oldest first; pending records always sort last and are never evicted.
        def rank(item: tuple[str, dict[str, Any]]) -> tuple[int, int]:
            _, record = item
            if self._transaction_pending(
                str(record.get("transaction_state", "accepted"))
            ):
                return (2, int(record.get("action_id", 0) or 0))
            if record.get("compacted"):
                return (0, int(record.get("action_id", 0) or 0))
            return (1, int(record.get("action_id", 0) or 0))

        ordered = sorted(self._act_transactions.items(), key=rank)
        excess = len(self._act_transactions) - self._MAX_ACT_TRANSACTIONS
        for nonce, record in ordered:
            if excess <= 0:
                break
            if self._transaction_pending(
                str(record.get("transaction_state", "accepted"))
            ):
                break  # pending sorts last: nothing evictable remains
            if nonce in (self._active_action_nonce, self._last_settled_action_nonce):
                continue
            if nonce in self._transaction_read_pins:
                continue
            if nonce in self._transaction_snapshot_backlog:
                continue  # unwritten snapshots/tombstones must outlive cache eviction
            ticket = self._snapshot_tickets.get(nonce)
            if ticket is not None and not ticket.done.is_set():
                continue
            if not record.get("compacted"):
                if not self._transaction_log_path:
                    continue
                # Tier 2: this record's events are already IN the journal —
                # every attributed event is written there as it arrives, and
                # its own snapshot (identities, terminal state, drain
                # boundary) was persisted at acceptance and on every ack.
                # Dropping the in-memory copy is therefore a spill, not a
                # deletion, as long as the journal is caught up.
                if int(record.get("events_journalled", 0) or 0) < (
                    self._transaction_event_total(record)
                ):
                    continue  # not fully journalled yet — keep it in memory
            self._remember_offloaded_nonce_locked(nonce)
            del self._act_transactions[nonce]
            excess -= 1

    def get_action_transaction(self, nonce: str, *, independent=False) -> dict[str, Any] | None:
        with self.reading_transaction(nonce):
            return self._read_action_transaction(nonce, independent=independent)

    def _transaction_reply_ticket_locked(self, nonce):
        """One durability boundary for every transaction reply, including events.

        The writer is FIFO, so its newest owed ticket covers the whole prefix.
        Keep the captured view until this ticket finishes; never read a newer
        in-memory tail after waiting for an older boundary.
        """
        owed = [ticket for ticket in (self._acceptance_tickets.get(nonce),
                self._snapshot_tickets.get(nonce), self._event_tickets.get(nonce))
                if ticket is not None and not ticket.done.is_set()]
        return max(owed, key=lambda ticket: ticket.order) if owed else None

    def _read_action_transaction(self, nonce, *, independent=False):
        # History recovery precedes memory admission. Only this record's ticket
        # can delay its response; unrelated writes do not hold readers hostage.
        with self._durability.batch(reserve=False) if independent else nullcontext():
            refresh = self._durability.current is None or self._durability.can_write()
            if self._durability.current is not None and refresh:
                self._durability.reserve()  # Before any settlement mutation.
            view, start, offloaded, tail = self._transaction_memory_view(nonce, refresh)
            with self._lock:
                ticket = self._transaction_reply_ticket_locked(nonce)
        if independent and ticket is not None:
            ticket.wait(SHIM_OPERATION_LOCK_TIMEOUT)
        if view is None:
            return None
        # The cursor is a LOGICAL index. When it points into events this
        # transaction spilled to bound RAM, reload exactly that range from the
        # journal (with the state lock released) instead of serving a hole.
        if start < offloaded:
            stored_events = self._read_journal_transaction_events(nonce)
            if len(stored_events) < offloaded:
                with self._lock:
                    record = self._act_transactions.get(nonce)
                    compacted = record is not None and record.get("compacted")
                if compacted:
                    # Another reader's full drain compacted this record and
                    # rewrote the journal while this read was off the lock
                    # That reader received the output; answer from
                    # the tombstone, as a retry would.
                    return self._read_action_transaction(nonce, independent=independent)
                raise TransactionJournalError(
                    "Transaction journal is missing an offloaded event prefix."
                )
            head = stored_events[start:offloaded]
            events = head + tail
        else:
            head = []
            events = tail[start - offloaded:]
        view["events"] = events
        view["delivery_cursor"] = start
        view["delivery_end"] = start + len(events)
        if head:
            view["events_reloaded"] = len(head)
        return view

    def _transaction_memory_view(self, nonce, refresh=True):
        snapshots: list[dict[str, Any]] = []
        with self._lock:
            refresh = refresh and self._generation_fence is None
            if refresh and self._slot_phase == SlotLifecycle.OPEN:
                snapshots.extend(self._expire_stale_transactions_locked())
            record = self._act_transactions.get(nonce)
            if record is not None and (
                refresh and self._slot_phase == SlotLifecycle.OPEN
                and self._finalize_transaction_if_quiet_locked(record)
            ):
                snapshots.append(dict(record))
        for snapshot in snapshots:
            # Durability first: the view below claims transaction_state
            # "settled", so that transition must be on disk before any caller
            # can act on it.  A failed write leaves the record settled in
            # memory and re-persists on the next revision — divergence is
            # bounded and one-directional (disk lags memory, never leads).
            self._persist_transaction_snapshot(snapshot)
        if record is None:
            return None, 0, 0, []
        with self._lock:
            record = self._act_transactions.get(nonce)
            if record is None:
                return None, 0, 0, []
            view = self._transaction_view_locked(record)
            if record.get("compacted"):
                # Historical spill counters describe acknowledged output, not
                # a live drain. This also covers tombstones from older builds.
                return dict(view, events=[], delivery_cursor=0, delivery_end=0), 0, 0, []
            start = int(record.get("drain_index", 0) or 0)
            offloaded = int(record.get("events_offloaded", 0) or 0)
            tail = list(record.get("events") or [])
        return view, start, offloaded, tail

    def acknowledge_action_events(self, nonce: str, delivery_end: int) -> str:
        """Advance a transaction's delivery cursor.

        Returns "ok", "unknown_nonce", or "persist_failed" — a storage problem
        is NOT the same answer as an unknown nonce, and reporting both as 404
        told clients to give up on a transaction that still exists.
        """
        with self._transaction_ack_lock:
            with self._lock:
                if self._generation_fence is not None:
                    raise Busy(not_applied=True)
            return self._acknowledge_action_events_serialized(nonce, delivery_end)

    def _acknowledge_action_events_serialized(
        self, nonce: str, delivery_end: int,
    ) -> str:
        # A spilled transaction can be acknowledged too — rehydrate first so a
        # bounded registry never turns a real drain into "unknown_nonce".
        try:
            self._rehydrate_transaction_from_journal(nonce)
        except TransactionJournalError:
            return "storage_error"
        with self._lock:
            record = self._act_transactions.get(nonce)
            if record is None:
                return "unknown_nonce"
            current = int(record.get("drain_index", 0) or 0)
            bounded = min(
                max(current, int(delivery_end)),
                self._transaction_event_total(record))
            unchanged = bounded == current
            if self._slot_phase == SlotLifecycle.CLOSED:
                # The seal row ends this journal. A freed slot's drain
                # advances for this bridge's readers only; after a restart the
                # archive serves its sealed cursor again.
                if not unchanged:
                    record["drain_index"] = bounded
                    self._touch_transaction_locked(record)
                    self._compact_transaction_locked(record)
                return "ok"
            if not unchanged:
                if self._durability.current is not None:
                    self._durability.reserve()
                # Reserve the revision on the live record. A concurrent settle
                # must see both this cursor and a strictly newer revision.
                record["drain_index"] = bounded
                self._touch_transaction_locked(record)
            snapshot = dict(record)
        if unchanged:
            if nonce not in self._transaction_snapshot_backlog:
                return "ok"
            return "ok" if self._persist_transaction_snapshot(snapshot) else "persist_failed"
        # Durability BEFORE the ack response, without the game-state lock.
        if not self._persist_transaction_snapshot(snapshot):
            return "persist_failed"
        with self._lock:
            record = self._act_transactions.get(nonce)
            if record is None:
                return "unknown_nonce"
            record["drain_index"] = max(
                int(record.get("drain_index", 0) or 0),
                int(snapshot["drain_index"]),
            )
            record["revision"] = max(
                int(record.get("revision", 0) or 0),
                int(snapshot["revision"]),
            )
            compacted = self._compact_transaction_locked(record)
            if compacted:
                tombstone = dict(record)
            self._evict_transactions_locked()
        if compacted:
            self._persist_transaction_snapshot(tombstone)
            self._maybe_rewrite_transaction_journal()
        return "ok"

    def _open_log(self) -> None:
        if self._log_file is not None:
            return
        logs_dir = self._storage_dir or default_logs_dir()
        os.makedirs(logs_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Slots can start (or rotate) in the same second. Claim a fresh file
        # atomically rather than appending to another slot's transcript.
        fd, path = tempfile.mkstemp(
            prefix=f"playthrough_{ts}_", suffix=".jsonl", dir=logs_dir)
        self._log_file = os.fdopen(fd, "w", encoding="utf-8")
        self._log_path = path
        note_owned_log(path, handle=self._log_file)
        prune_owned_logs(logs_dir)

    def _close_log(self) -> None:
        """Close the log file under the write lock (never the state lock).

        Uses the same ``_log_write_lock`` as ``_flush_log`` so a concurrent
        off-lock flush can't write into a just-closed handle.  MUST NOT be
        called while already holding ``_log_write_lock`` (the lock is not
        reentrant) — ``reset`` inlines the close for that reason.
        """
        with self._log_write_lock:
            if self._log_file:
                try:
                    self._log_file.close()
                except Exception:
                    pass
                self._log_file = None
                self._log_path = None

    # Max log file size before rotation (50 MB).
    _MAX_LOG_BYTES: int = 50 * 1024 * 1024

    # A full /state read serves at most this much transcript: a
    # scrollback overlay can make the 2,000 retained rows about 90 MB.
    _MAX_STATE_TRANSCRIPT_BYTES: int = 4 * 1024 * 1024

    # Hard cap on the in-memory log buffer.  A transient write failure
    # re-queues unwritten lines (see _flush_log); this bound keeps a
    # permanently-broken file from growing memory without limit.
    _MAX_LOG_BUFFER: int = 2000

    def _log_event(self, event: dict) -> None:
        """Serialize *event* and queue it for the off-lock writer.

        Called while holding ``self._lock`` — this MUST stay cheap (no file
        I/O).  The actual write+flush happens in ``_flush_log`` after the lock
        is released, so a stalled disk / AV scan can't block command traffic.
        Ordering is preserved: lines are appended in _seq order under the
        state lock, and ``_flush_log`` drains them FIFO under a dedicated
        write lock.
        """
        try:
            # Strip large binary blobs (e.g. screenshot image data) from log.
            if event.get("type") == "screenshot":
                event = {k: v for k, v in event.items() if k != "image"}
                event["image"] = "<stripped>"
            line = json.dumps(event, ensure_ascii=True)
            if event.get("type") in ("game_state", "screen_content"):
                line = self._logged_surface_line(event, line)
            self._log_buffer.append(line + "\n")
        except Exception:
            pass

    # A ticking screen republishes its whole surface every second (about
    # 0.5 GB/hour per agent). Between full rows, a surface row is logged as
    # its digest; an act's own row and a new request stay in full.
    _LOG_FULL_SURFACE_SECONDS: float = 5.0

    def _logged_surface_line(self, event: dict, line: str) -> str:
        last = self._log_full_surface
        etype = event["type"]
        now = time.monotonic()
        request = event.get("choice_request_id")
        previous = last.get(etype)
        if (previous is None or now - previous[0] >= self._LOG_FULL_SURFACE_SECONDS
                or previous[1] != request or event.get("action_id") is not None
                or event.get("interaction_owner") is not None):
            last[etype] = (now, request)
            return line
        return json.dumps({"type": etype, "_seq": event.get("_seq"), "logged": "digest",
                           "bytes": len(line), "sha256": hashlib.sha256(line.encode("ascii")).hexdigest()})

    @write_behind
    def _flush_log(self) -> None:
        """Write queued log lines to disk OUTSIDE the state lock.

        Safe to call redundantly.  Must be called with ``self._lock`` NOT
        held (lock order is always ``_log_write_lock`` -> ``_lock``, never the
        reverse, so no deadlock with the enqueue path).
        """
        with self._log_write_lock:
            # Brief, I/O-free hold to snapshot & clear the pending buffer;
            # the slow write below runs with the state lock released.
            try:
                size = self._log_file.tell() if self._log_file is not None else 0
            except Exception:
                size = 0  # A failing file keeps its lines queued below.
            with self._lock:
                if not self._log_buffer:
                    return
                pending = self._log_buffer
                self._log_buffer = []
                # Rotate after this batch if it fills the file. Decide it with
                # the batch taken: a digest row needs its full row in the same
                # file, so every row queued from now on is logged against the
                # next file's (empty) map and a new file starts in full.
                # Lines are ASCII; text mode writes each newline as os.linesep.
                rotate = size + sum(len(line) + line.count("\n") * (len(os.linesep) - 1)
                                    for line in pending) > self._MAX_LOG_BYTES
                if rotate:
                    self._log_full_surface = {}
            written = 0
            try:
                self._open_log()
                for line in pending:
                    self._log_file.write(line)  # type: ignore[union-attr]
                    written += 1
                self._log_file.flush()  # type: ignore[union-attr]

                if rotate:
                    self._log_file.close()  # type: ignore[union-attr]
                    self._log_file = None
                    # _open_log creates a new timestamped file on next call.
            except Exception:
                # A transient disk failure (open/write/flush) must not lose
                # diagnostic lines.  Re-queue the lines that were NOT written
                # at the FRONT of the buffer, preserving order, so the next
                # flush retries them ahead of newer lines.
                unwritten = pending[written:]
                if unwritten:
                    with self._lock:
                        self._log_buffer[:0] = unwritten
                        # Bounded: if the file stays broken the buffer grows
                        # each flush; drop the OLDEST over the cap so memory
                        # can't grow without limit, and note it once.
                        overflow = len(self._log_buffer) - self._MAX_LOG_BUFFER
                        if overflow > 0:
                            del self._log_buffer[:overflow]
                            if not self._log_buffer_overflow_noted:
                                self._log_buffer_overflow_noted = True
                                diagnostic(
                                    "[vnflight.bridge] log write failing; "
                                    "buffer capped at {} lines, dropping "
                                    "oldest diagnostics".format(
                                        self._MAX_LOG_BUFFER
                                    ),
                                    file=sys.stderr,
                                    flush=True,
                                )

    _PROGRESS_KEYS: tuple[str, ...] = PROGRESS_KEYS

    def _at_menu_screen_locked(self) -> bool:
        return at_menu_screen(self.current_context, self.current_screen)

    def _capture_live_progress_locked(self, event: dict) -> None:
        capture_live_progress(self, event)

    def _clear_title_hold_locked(self) -> None:
        self._title_hold = False

    def _resume_progress_capture_locked(self) -> None:
        if not self._live_progress_current:
            self._live_progress = None
        self._progress_capture_suspended = False

    def _choice_aliases_locked(self, logical_id):
        if not isinstance(logical_id, str) or not logical_id:
            return
        for entry in self.requests_by_id.values():
            request = entry.get("request") or {}
            if request.get("logical_request_id") == logical_id and request.get("type") == "choice_request":
                yield entry

    def _resolve_request_locked(self, request: dict, event: dict) -> None:
        req_id = request["id"]
        pending = self.pending_request
        if request is pending or (pending and request.get("type") == pending.get("type") == "choice_request"
                                  and request_decision_id(pending) == request_decision_id(request)):
            self.pending_request = None
            self.pending_action = None
            if self.status == "waiting_for_input":
                self.status = "running"
        entry = self.requests_by_id.setdefault(req_id, {"resolution": None})
        if entry.get("request") is not request:
            entry["request"] = self._request_identity(request)
        entry["resolution"] = event
        retired = [entry["request"]]
        if request.get("type") == "choice_request":
            # A resync gives one menu several wire ids. Its last frame
            # (or a delayed retry) can name any of them.
            for alias in self._choice_aliases_locked(request_decision_id(request)):
                if not alias.get("resolution"):
                    alias["resolution"] = event
                    retired.append(alias["request"])
        self._retire_menu_controls_locked(retired)

    def _retire_menu_controls_locked(self, retired=()) -> None:
        retire_menu_controls(self, retired)

    def _retire_nested_request_locked(self, event: dict) -> bool:
        return retire_nested_request(self, event)

    def _effective_game_state_locked(self) -> dict | None:
        return project_effective_game_state(self)

    _MAX_CARRIED_STORY_ROWS = MAX_CARRIED_STORY_ROWS

    def _history_rows_locked(self):
        from .format import LIFECYCLE_ROW_TYPES
        return compute_history_rows(
            self.transcript, transcript_floor=self.transcript_floor,
            kept_types=_CARRIED_STORY_EVENT_TYPES | LIFECYCLE_ROW_TYPES,
        )

    def _trim_memory_locked(self) -> None:
        if len(self.transcript) > self._max_transcript:
            self.transcript_floor = int(self.transcript[-self._max_transcript - 1].get("_seq", 0)) + 1
            self.transcript_floor_reason = "trim"
            self._passive_store.retire(self.transcript[:-self._max_transcript])
            del self.transcript[:-self._max_transcript]
        # requests_by_id accrues one entry per request forever; keep a
        # generous recent window. Late aliases can arrive while a different
        # request is still pending. Keep its identity even under such churn.
        for old_key in compute_excess_request_keys(
            list(self.requests_by_id), max_req=max(self._max_transcript, 1000),
            pending_id=(self.pending_request or {}).get("id"),
        ):
            del self.requests_by_id[old_key]

    def _retain_passive_overlay_resume_locked(
        self, retained: set[str], preserve_first_snapshot: bool = False,
    ) -> bool:
        return retain_passive_overlay_resume(
            self, retained, preserve_first_snapshot=preserve_first_snapshot,
        )

    def _reset_passive_overlay_state_locked(self) -> None:
        reset_passive_overlay_state(self)

    def _prepare_screen_content_locked(self, event: dict) -> None:
        prepare_screen_content(self, event)

    def _restoration_pending_locked(self) -> bool:
        return bool(self.restoration and not self.restoration["ready"])

    def _known_restoration_locked(self, restore_id: str) -> bool:
        # A receipt interrupted before its begin has only an invalidation.
        # Its delayed begin must not commit another generation barrier.
        return restore_id in self._seen_restorations or restore_id in self._restoration_invalidations

    def _retain_superseded_restoration_locked(self, restoration: dict, reason: str, generation: int) -> None:
        restore_id = restoration["restore_id"]
        self._restoration_invalidations[restore_id] = dict(
            restoration, superseded=True, superseded_by=reason,
            superseded_seq=self.event_counter, superseded_generation=generation)
        self._restoration_invalidations.move_to_end(restore_id)
        while len(self._restoration_invalidations) > self._MAX_COMMAND_RESULT_NONCES:
            self._restoration_invalidations.popitem(last=False)

    def _invalidate_restoration_locked(self, reason: str, *, generation: int | None = None) -> None:
        if self.restoration is not None:
            self._retain_superseded_restoration_locked(self.restoration, reason,
                self.reset_generation if generation is None else generation)
            self.restoration = None

    def _replace_uncertain_load_boundary_locked(self, nonce: str) -> dict | None:
        key = ("queued_load", nonce)
        prior = self._restoration_invalidations.get(key)
        if prior and prior.get("dispatch_started"):
            return self._restoration_invalidations.pop(key)
        return None

    def _remember_load_receipt_locked(self, event: dict) -> None:
        remember_load_receipt(self, event)

    def _discard_queued_loads_locked(self, reason: str, *, generation: int | None = None,
                                     restoring_nonce: str | None = None) -> None:
        discard_queued_loads(self, reason, generation=generation, restoring_nonce=restoring_nonce)

    def _begin_restoration_locked(self, event: dict) -> list[dict]:
        restore_id, nonce = event["restore_id"], event.get("command_nonce")
        self.reset_generation += 1  # barrier was persisted before event admission
        self._invalidate_restoration_locked("load")
        if nonce:
            self._replace_uncertain_load_boundary_locked(nonce)
            # Restoration now owns observation, including its invalidation.
            if nonce in self._recent_command_nonces:
                self._recent_command_nonces[nonce].pop("execution_pending", None)
        self._seen_restorations[restore_id] = None
        while len(self._seen_restorations) > self._MAX_COMMAND_RESULT_NONCES:
            self._seen_restorations.popitem(last=False)
        receipt = self._load_applied_receipts.pop(restore_id, None) or {}
        applied = bool(nonce and receipt.get("command_nonce") == nonce)
        self.restoration = {
            "restore_id": restore_id, "command_nonce": nonce, "boundary_seq": event["_seq"],
            "ready": False, "ready_seq": None, "instance_id": self.instance_id,
            "reset_generation": self.reset_generation, "applied": applied,
        }
        self.timeline_boundary = {key: self.restoration[key] for key in
                                  ("boundary_seq", "instance_id", "reset_generation")}
        if nonce:
            self.restoration.update((self._recent_command_nonces.get(nonce) or {}).get("load_identity", {}))
        if nonce and not applied:
            # A reset can be followed by the same native receipt before its
            # matching begin. Only that begin can make this replay current.
            replay = self._retained_command_result_locked(nonce)
            if (replay and replay.get("command") == "load" and replay.get("success") is True
                    and not replay.get("execution_pending") and replay.get("restore_id") == restore_id):
                self._remember_load_receipt_locked(replay)
        if applied:
            self.restoration.update({key: receipt[key] for key in
                                     ("slot", "requested_slot", "name_derived", "other", "load_latest")
                                     if key in receipt})
        # Request identities and inventory belong to the abandoned timeline.
        self.requests_by_id.clear()
        self.current_inventory = []
        self.inventory_version += 1
        self._live_progress = None
        snapshots = []
        for record in self._act_transactions.values():
            if record.get("transaction_state") == "applied":
                record["settled_by"] = "load_restoration"
                self._settle_transaction_locked(record)
                snapshots.append(dict(record))
            elif record.get("transaction_state") == "accepted":
                snapshots.append(self._retire_act_locked(record, "failed",
                    error="Load superseded this action before execution was confirmed.",
                    outcome_unconfirmed=bool(record.get("dispatched"))))
        self._active_action_nonce = None
        self._mark_settled_locked(None)
        return snapshots

    def _observe_surface_identity_locked(self, publication: dict) -> None:
        if publication.get("interaction_owner") is not None:
            self._shim_interaction_owner = publication["interaction_owner"]
        serial = publication.get("timeline_serial")
        if type(serial) is int:
            self._shim_timeline_serial = max(self._shim_timeline_serial or 0, serial)

    @staticmethod
    def _inherit_source(sample, source):
        # The envelope observes the whole restored/synthetic frame. Its
        # producer position fences delayed samples from before the restore.
        if source and source.get("_source_id") and type(source.get("_source_seq")) is int:
            sample.update(_source_id=source["_source_id"], _source_seq=source["_source_seq"])

    def _apply_restored_frame_locked(self, event: dict) -> None:
        """Load and back both replace the visible frame and its native owner."""
        screen = dict(copy.deepcopy(event["screen_content"]), type="screen_content", _seq=event["_seq"])
        state = dict(copy.deepcopy(event["game_state"]), type="game_state", _seq=event["_seq"])
        self._inherit_source(screen, event)
        self._inherit_source(state, event)
        self._prepare_screen_content_locked(screen)
        self.current_screen = screen
        # A request may be suspended behind another screen. Prefer the
        # rendered frame's owner whenever the frame supplies one.
        self._shim_interaction_owner = None
        if event["pending_request"] is not None:
            self._observe_surface_identity_locked(event["pending_request"])
        self._apply_game_state_locked(state)
        if "snapshot_texts" in event["game_state"]:
            event["game_state"] = dict(event["game_state"])
            event["game_state"].pop("snapshot_texts")

    def _apply_load_ready_locked(self, event: dict) -> None:
        """Commit all restored presentation fields under one state lock."""
        self._apply_restored_frame_locked(event)
        request = event["pending_request"]
        self.pending_action = None
        self.pending_request = None
        if request is not None:
            request = dict(copy.deepcopy(request), _seq=event["_seq"], _set_at=time.time())
            self.pending_request = request
            self.requests_by_id[request["id"]] = {
                "request": self._request_identity(request), "resolution": None,
            }
        self.status = "waiting_for_input" if request is not None else "running"
        self.restoration["ready"] = True
        self.restoration["ready_seq"] = event["_seq"]
        self._refresh_target_occurrences_locked()

    def _request_identity(self, request):
        return build_request_identity(request, self.requests_by_id)

    def _public_input_request_locked(self, request: dict) -> dict:
        """A reissued presentation cannot remove an existing input mask."""
        request_id = request.get("id")
        prior = (self.requests_by_id.get(request_id) or {}).get("request") or {}
        result = self._input_results.get(request_id) or {}
        if prior.get("masked") is True or result.get("masked") is True:
            request = dict(request, masked=True)
        return public_input_record(request)

    def _decision_interactions_locked(self) -> list:
        # Raw metadata can suspend a request, but executable controls must
        # come from the canonical game_state or the request itself.
        return decision_interactions({"game_state": self.current_game_state,
                                      "pending_request": self.pending_request,
                                      "screen": dict(self.current_screen or {}, interactions=[]),
                                      "context": self.current_context})

    def _refresh_target_occurrences_locked(self) -> None:
        # Retain only continuously present controls. Leaving and revisiting a
        # request or screen cannot resurrect an uncertain command. A request
        # publishes real button identities before its first matching scrape;
        # both publications use the same occurrence ledger and selection rule.
        occurrences = {}
        for row in self._decision_interactions_locked():
            if not isinstance(row, dict):
                continue
            key = decision_target_key(row)
            if key not in self._target_occurrences:
                self._target_occurrence_serial += 1
                occurrences[key] = self._target_occurrence_serial
            else:
                occurrences[key] = self._target_occurrences[key]
        self._target_occurrences = occurrences

    _MAX_REWIND_LANDINGS = MAX_REWIND_LANDINGS
    _REWIND_LANDING_ROWS = REWIND_LANDING_ROWS

    def _capture_rewind_landing_locked(self, event: dict) -> None:
        self._rewind_awaiting, self._rewind_capture = capture_rewind_landing(
            self._rewind_landings,
            self._rewind_awaiting,
            self._rewind_capture,
            event,
            pending_type=(self.pending_request or {}).get("type"),
            max_landings=self._MAX_REWIND_LANDINGS,
            max_rows=self._REWIND_LANDING_ROWS,
        )

    def _abandon_rewind_landing_locked(self, nonce: str | None) -> None:
        abandon_rewind_landing(
            self._rewind_landings, nonce, max_landings=self._MAX_REWIND_LANDINGS,
        )

    def rewind_landing(self, nonce: str) -> dict | None:
        """The landing kept for this rewind command, or None."""
        with self._lock:
            landing = self._rewind_landings.get(nonce) if isinstance(nonce, str) else None
            return copy.deepcopy(landing) if landing is not None else None

    def _apply_game_state_locked(self, event: dict) -> None:
        self._observe_surface_identity_locked(event)
        # Full observed texts are a separate read channel, never event story or
        # actionable metadata. Absence means unavailable/older producer.
        snapshot_texts = event.pop("snapshot_texts", None)
        self._snapshot_texts = (list(snapshot_texts)
                                if snapshot_texts is not None else None)
        if type(event.get("see_visuals")) is bool:
            # Mark where a switch to images on began in visual history; a
            # cleared game_state between scrapes is not a switch.
            if event["see_visuals"] and self._reported_see_visuals is not True:
                self._visual_history.note_visuals_enabled()
            self._reported_see_visuals = event["see_visuals"]
        self.current_game_state = event
        self._retire_menu_controls_locked()
        playback = event.get("playback_config")
        if isinstance(playback, dict):
            enabled, delay = playback.get("auto_advance"), playback.get("auto_advance_delay")
            if isinstance(enabled, bool):
                self.auto_advance = enabled
            if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay >= 0:
                self.auto_advance_delay = delay
        self._capture_live_progress_locked(event)

    def _command_result_view_locked(self, event: dict) -> dict:
        is_back_ok = (
            event.get("type") == "command_result"
            and event.get("command") == "back"
            and event.get("success") is True
        )
        return project_command_result_view(
            event,
            presentation_current=back_presentation_is_current(self, event) if is_back_ok else True,
            decision_live=(
                back_decision_is_live(event, self._decision_binding_locked())
                if is_back_ok
                else True
            ),
        )

    def _retained_command_result_locked(self, nonce, *, include_cancellation=True) -> dict | None:
        return decide_retained_command_result(self, nonce, include_cancellation=include_cancellation)

    def _record_post_render_items_locked(self, event: dict) -> None:
        choice_update = find_post_render_choice_update(event, self.transcript)
        if choice_update is not None:
            idx, updated_row = choice_update
            self.transcript[idx] = updated_row

    def _apply_back_presentation_locked(self, event: dict) -> None:
        """Expose native back completion and its rendered presentation together."""
        self.current_context = dict(copy.deepcopy(event["context"]), type="context", _seq=event["_seq"])
        self._inherit_source(self.current_context, event)
        self._apply_restored_frame_locked(event)
        request = event["pending_request"]
        request_id = request.get("id") if request is not None else None
        old_id = self.pending_request.get("id") if self.pending_request is not None else None
        if old_id != request_id:
            self._supersede_inputs_locked("back_presentation")
            self.pending_action = None
        self.pending_request = None
        if request is not None:
            request = dict(copy.deepcopy(request), _seq=event["_seq"], _set_at=time.time())
            self.pending_request = request
            entry = self.requests_by_id.setdefault(request_id, {"resolution": None})
            entry["request"] = self._request_identity(request)
        if self.status != "ended":
            self.status = "waiting_for_input" if self.pending_request is not None else "running"
        self._refresh_target_occurrences_locked()
        # A receipt can be the client's first observation of a native load.
        # Carry the stream boundary with the frame so it cannot reset to zero.
        event["timeline_boundary"] = copy.deepcopy(self.timeline_boundary)
        event["restoration"] = copy.deepcopy(self.restoration)

    def push_event(self, event: dict) -> int | None:
        """Append an event to the transcript. Returns the new event counter."""
        # Serialize admission through journal persistence, so concurrent
        # producers cannot all pass the backlog limit before their writes fail.
        is_load_begin = validate_ingest_event(event)
        if event.get("type") == "screenshot" and isinstance(event.get("visual"), dict):
            # Engines write uncompressed PNG. Recompress image-history frames
            # once, losslessly, before any ingest lock is taken.
            from .visual_history import deflate_png_base64
            event = dict(event, image=deflate_png_base64(event.get("image")))
        with self._event_ingest_lock:
            with self._lock:
                if self._generation_fence is not None:
                    raise Busy(not_applied=self._request_kind_locked('/event', event) == 'mutation')
            if is_load_begin:
                # Same order as reset: admission first, then brief state reads;
                # never hold the state lock across journal I/O. Event ingestion
                # never waits on itself and reset does not acquire its lock.
                with self._act_submit_lock:
                    with self._lock:
                        if not self._phase_open_locked():
                            return None
                        if self._known_restoration_locked(event["restore_id"]):
                            return self.event_counter
                        if (event.get("_source_id"), event.get("_source_seq")) in self._delivered_source_events:
                            return self.event_counter
                        generation = self.reset_generation + 1
                    if (len(self._transaction_event_backlog) >= self._MAX_TRANSACTION_EVENT_BACKLOG
                            and not self._flush_transaction_events()):
                        raise TransactionJournalError("Transaction journal backlog prevents load boundary")
                    with self._lock:
                        self._generation_fence = GenerationFence(generation, self._next_action_id,
                            load_event=event, now_wall=time.time(), now_mono=time.monotonic())
                    if not self._write_generation_fence():
                        raise TransactionJournalError("Could not persist load generation barrier")
                    # Both HTTP and direct calls retain the complete transition.
                    # An exception before memory publication cannot strand a
                    # durable generation with no operation left to perform.
                    return self.event_counter
            return self._push_event_serialized(event)

    def _push_event_serialized(self, event: dict, *, generation_barrier_committed: bool = False,
                               completion=None) -> int | None:
        if (not generation_barrier_committed
                and len(self._transaction_event_backlog) >= self._MAX_TRANSACTION_EVENT_BACKLOG
                and not self._flush_transaction_events()):
            raise TransactionJournalError("Transaction journal is unavailable; event backlog is full")
        transaction_snapshot = None
        canceled_transaction_snapshots: list[dict[str, Any]] = []
        canceled_command_results: list[dict[str, Any]] = []
        transaction_event: tuple[str, dict[str, Any]] | None = None
        confirmation_event: tuple[str, dict[str, Any]] | None = None
        finalized_snapshot = None
        with self._lock:
            if self._generation_fence is not None and not generation_barrier_committed:
                raise Busy(not_applied=True)
            if not self._phase_open_locked():
                return None
            etype = event.get("type", "")
            source_id = event.get("_source_id")
            source_seq = event.get("_source_seq")
            accepted, historical_frame, historical_command, source_key = decide_event_ingest_gate(
                self, event,
            )
            if not accepted:
                return self.event_counter
            if etype == "input_resolved" and not self._record_input_outcome_locked(event):
                return self.event_counter
            # Redact before state, receipt, transaction and log diverge.
            nested = event.get("pending_request")
            if isinstance(nested, dict) and nested.get("type") == "input_request":
                event["pending_request"] = self._public_input_request_locked(nested)
            superseded_frame = False
            if etype == "load_ready" or (etype == "command_result" and event.get("command") == "back"
                                          and event.get("success") is True and not historical_command):
                superseded_frame = self._retire_nested_request_locked(event)
                if superseded_frame:
                    # Even a sanitized snapshot would clear the newer request
                    # and restore the old interaction owner.
                    historical_command = etype == "command_result"
                    event = dict(event, presentation_ready=False, presentation_superseded=True)
                    for key in ("game_state", "screen_content", "pending_request", "context", "decision"):
                        event.pop(key, None)
            # What a queued act could still target, BEFORE this event mutates
            # anything.  Compared again at the end of the critical section: a
            # difference is the one thing that cancels a queued successor.
            surface_before = self._queued_act_surface_signature_locked()
            target_sources_before = (self.current_game_state, self.pending_request,
                                     self.current_screen, self.current_context)
            # Opportunistic lifecycle progress: an event may finalize an
            # observed boundary or release an otherwise wedged idle gate.
            finalized_snapshot = self._finalize_active_transaction_if_quiet_locked()
            if etype in self._STREAM_ROW_TYPES:
                self._stamp_stream_identity_locked(event)
            confirmation_event = None
            if ((self._start_pending or not self._gameplay_seen)
                    and self._story_is_gameplay_evidence_locked(event)):
                confirmation_event = self._confirm_gameplay_locked(etype, event)
            self.event_counter += 1
            event["_seq"] = self.event_counter
            log_start = len(self._log_buffer)
            if (etype == "command_result" and event.get("command") == "back"
                    and event.get("success") is True and not historical_command):
                self._apply_back_presentation_locked(event)
                event["decision"] = self._decision_binding_locked()

            # Track status from certain event types.
            superseded_snapshot = (
                None if historical_command else self._supersede_active_transaction_for_command_locked(event)
            )
            if superseded_snapshot is not None:
                transaction_snapshot = superseded_snapshot
            if etype == "screen_content":
                self._prepare_screen_content_locked(event)
                if (self.current_game_state or {}).get('see_visuals') is True:
                    self._visual_history.observe_screen(event)
            # Annotate once, before transcript/transaction/journal diverge.
            # A late row was produced before a later position already
            # accepted from its source, so before this boundary.
            if (etype in ("stats_update", "inventory_update") and not event.get("late_delivery")
                    and (self._title_hold or self._progress_capture_suspended)
                    and (self.status == "ended" or self._at_menu_screen_locked())):
                event["post_terminal"] = True
            if (etype == "inventory_update" and not event.get("post_terminal")
                    and progress_sample_current(self, event, "inventory")
                    and event.get("replay") is not True and isinstance(event.get("inventory"), list)):
                # A load resets the shim's delta baseline, so it publishes the
                # whole inventory again. The same items as last published are
                # the current inventory, not an update (agents read it as gains).
                if event.get("changed") is None and event["inventory"] == getattr(self, "_published_inventory", None):
                    event["baseline_unchanged"] = True
                self._published_inventory = list(event["inventory"])
            confirmed_retired = None
            receipt_record = receipt_mode = None
            if etype == "command_result" and event.get("command") == "act":
                receipt_record = self._act_transactions.get(str(event.get("nonce") or ""))
                receipt_mode = self._act_receipt_mode_locked(receipt_record, event, retired_instance=False)
                if receipt_mode == "late":
                    confirmed_retired = self._apply_act_receipt_locked(receipt_record, event, late=True)
            if confirmed_retired is not None:
                transaction_snapshot = confirmed_retired
                # The confirmation appended an event only while its history
                # remains undrained. Snapshots deliberately omit event rows.
                event_nonce = (None if confirmed_retired.get("compacted")
                               else confirmed_retired["action_nonce"])
                gate_revoked = False
            else:
                event_nonce, gate_revoked = self._record_transaction_event_locked(
                    event, receipt_mode=receipt_mode if receipt_record is not None else False)
            if event_nonce:
                transaction_event = (event_nonce, dict(event))
                if gate_revoked:
                    transaction_snapshot = dict(self._act_transactions[event_nonce])
            if confirmation_event is not None and confirmation_event[2] and transaction_snapshot is None:
                transaction_snapshot = dict(self._act_transactions[confirmation_event[0]])

            if receipt_mode == "live":
                transaction_snapshot = self._apply_act_receipt_locked(receipt_record, event, late=False)

            if etype == "navigation_completed":
                record = self._act_transactions.get(str(event.get("nonce") or ""))
                if (
                    record is not None
                    and record.get("action_nonce") == self._active_action_nonce
                    and record.get("transaction_state") == "applied"
                    and record.get("dispatched")
                    and record.get("reset_generation") == self.reset_generation
                    and navigation_receipt_is_nonstory(record)
                ):
                    # Identical save pages need not emit a changed screen.
                    # Unlike the pre-execution receipt, this signal is sent
                    # only after the native action returns normally.
                    record["settled_by"] = "navigation_completed"
                    self._settle_transaction_locked(record)
                    transaction_snapshot = dict(record)

            # Screenshots and game_state are stateful. screen_content remains
            # latest-state-first, with changed passive-overlay snapshots also
            # appended as the narrow story-bearing exception.
            if etype == "screenshot":
                self.latest_screenshot = event.get("image")
                self.latest_screenshot_capture_id = event.get("capture_id")
                if self.latest_screenshot_capture_id and (
                        not self._requested_frame or self._requested_frame[0] != self.latest_screenshot_capture_id):
                    self._requested_frame = self.latest_screenshot_capture_id, self.latest_screenshot
                try:
                    self._visual_history.append(event)
                except ValueError as exc:
                    # Optional capture configuration must not break event
                    # ingestion or the latest ordinary screenshot.
                    self._report_visual_configuration_error(exc)
            elif etype == "screen_content":
                self.current_screen = event
                if event.get("passive_overlay_snapshot"):
                    self.transcript.append(self._passive_store.compact(event))
            elif etype == "game_state":
                if historical_frame:
                    event.pop("snapshot_texts", None)
                else:
                    self._apply_game_state_locked(event)
                    self._record_post_render_items_locked(event)
                    self._capture_rewind_landing_locked(event)
            else:
                # An adapter's game_terminal node is a progress property; its
                # ending is the separate `ending` event, which changes nothing.
                if etype in ('stats_update', 'inventory_update'):
                    self._capture_live_progress_locked(event)
                self.transcript.append(event)
                if not historical_command:
                    self._capture_rewind_landing_locked(event)

            if etype in ("game_started", "game_resumed") and event.get("replay") is not True:
                position = {k: event.get(k) for k in ("_source_id", "_source_seq")}
                self._progress_positions = dict.fromkeys(self._PROGRESS_KEYS, position)
            if etype == "game_started" and event.get("replay") is not True:
                self._live_progress_current = False
                boundary_seq = event["_seq"]
                run_start = self._generation_first_seq
                if run_start and run_start[0] == self.reset_generation:
                    boundary_seq = min(boundary_seq, run_start[1])
                self.timeline_boundary = {"boundary_seq": boundary_seq,
                    "instance_id": self.instance_id, "reset_generation": self.reset_generation}
                retired_commands, retired_acts = self._retire_timeline_locked("game_started")
                canceled_command_results.extend(retired_commands)
                canceled_transaction_snapshots.extend(retired_acts)
                # start_callbacks also run on the automatic return to menu.
                # Keep an ending until actual gameplay confirms a new run.
                if self.status != "ended":
                    self.status = "running"
                # Clear stale screen/game_state from previous context
                # (e.g. main menu buttons lingering after game start).
                self.current_screen = None
                self._snapshot_texts = None
                self._reset_passive_overlay_state_locked()
                self.current_game_state = None
                # Ren'Py runs start_callbacks for the return-to-menu restart as
                # well as for a real new run, and the store is already reset by
                # then — hold progress capture until gameplay is re-confirmed.
                self._progress_capture_suspended = True
                if event.get("replay") is not True:
                    # start_callbacks also run on the automatic title restart:
                    # only gameplay evidence confirms a new playthrough.
                    self._start_pending = True
            elif etype == "game_resumed":
                if event.get("replay") is not True:
                    self._live_progress_current = False
                retired_commands, retired_acts = self._retire_timeline_locked(
                    str(event.get("reason") or "game_resumed"), restore_event=event)
                canceled_command_results.extend(retired_commands)
                canceled_transaction_snapshots.extend(retired_acts)
                # A native Ren'Py load or rollback can move back out of an
                # ending without passing through game_started or an ended
                # main-menu context. Keep the transcript, but discard every
                # stateful value tied to the abandoned timeline so the next
                # scrape becomes authoritative.
                if event.get("replay") is not True:
                    self.status = "running"
                    self.end_reason = None
                self.current_screen = None
                self._snapshot_texts = None
                resume_rows = self._passive_overlay_rows
                resume_rows_by_screen = dict(self._passive_overlay_rows_by_screen)
                resume_generations = dict(self._passive_overlay_generations)
                resume_row_seqs = self._passive_overlay_row_seqs
                resume_row_seqs_by_screen = dict(self._passive_overlay_row_seqs_by_screen)
                self._reset_passive_overlay_state_locked()
                self._passive_overlay_resume_pending = True
                self._passive_overlay_resume_first_snapshot = True
                self._passive_overlay_resume_rows = resume_rows
                self._passive_overlay_resume_rows_by_screen = (resume_rows_by_screen)
                self._passive_overlay_resume_generations = resume_generations
                self._passive_overlay_resume_row_seqs = resume_row_seqs
                self._passive_overlay_resume_row_seqs_by_screen = (resume_row_seqs_by_screen)
                self.current_game_state = None
                if event.get("replay") is not True:
                    self._clear_title_hold_locked()
                    self._resume_progress_capture_locked()
                    self._gameplay_seen = True
                    self._start_pending = False
                self.current_context = {
                    "type": "context",
                    "context": "in_game",
                    "available_commands": ["save", "load", "quit"],
                    "inferred": f"{event.get('reason', 'unknown')}_resume",
                }
                self._inherit_source(self.current_context, event)
                if event.get("replay") is True:
                    self.current_context["replay"] = True
                if event.get("reason") == "load" and event.get("restore_id"):
                    canceled_transaction_snapshots.extend(self._begin_restoration_locked(event))
                    # The load row is the first row of the generation it opens,
                    # in the transcript and in any action-scoped/journal copy.
                    event["reset_generation"] = self.reset_generation
                    if transaction_event is not None and transaction_event[1].get("_seq") == event.get("_seq"):
                        transaction_event = (transaction_event[0],
                                             dict(transaction_event[1], reset_generation=self.reset_generation))
                    record = self._act_transactions.get(str(event_nonce or ""))
                    for copied in (record or {}).get("events") or ():
                        if copied.get("_seq") == event.get("_seq") and copied.get("type") == "game_resumed":
                            copied["reset_generation"] = self.reset_generation
            elif etype == "load_ready":
                if superseded_frame:
                    self._invalidate_restoration_locked("presentation_superseded")
                else:
                    self._apply_load_ready_locked(event)
            elif etype == "left_to_title":
                if event.get("replay") is not True:
                    # Ren'Py resets the store at the title: hold the previous
                    # run's final snapshot until gameplay is confirmed again.
                    self._title_hold = True
                    self._gameplay_seen = False
                    self._start_pending = True
                    retired_commands, retired_acts = self._retire_timeline_locked("left_to_title")
                    canceled_command_results.extend(retired_commands)
                    canceled_transaction_snapshots.extend(retired_acts)
                    if self.status != "ended":
                        # The retired timeline's request is gone with it.
                        self.status = "running"
            elif etype in ("process_exiting", "process_gone"):
                # The stream closes; nothing further is expected from the game.
                self._process_knowledge = "gone" if etype == "process_gone" else "exiting"
                self.status = "ended"
                self.end_reason = str(event.get("reason") or etype)
                retired_commands, retired_acts = self._retire_timeline_locked(etype)
                canceled_command_results.extend(retired_commands)
                canceled_transaction_snapshots.extend(retired_acts)
            elif etype in ("choice_resolved", "choice_withdrawn", "input_resolved"):
                request = decide_ending_request(self, event)
                if request is not None:
                    self._resolve_request_locked(request, event)
            if etype == "command_result":
                self._remember_load_receipt_locked(event)
            if etype == "context":
                self.current_context = event
                context = event.get("context")
                # A bare in_game context is not evidence of a new playthrough
                # (a launch splashscreen or startup interaction reports it
                # too): live capture and the title hold wait for gameplay
                # evidence (_confirm_gameplay_locked / story admission).
            elif etype == "mod_loaded":
                if self.game_pid is None:
                    self.game_pid = event.get("pid")
            elif etype == "anomaly":
                # Sticky anomaly flag. It stays current until the story
                # moves on (see the resolving branch below), so an agent
                # renderer can tell "the game is on its exception screen
                # now" from "something odd happened earlier and play
                # continued" without guessing from age.
                stamped = dict(event)
                stamped["_latched_at"] = time.time()
                stamped["_latched_seq"] = event.get("_seq")
                self.anomaly_flag = stamped

            # Story progress after an anomaly latch: whatever it described
            # is no longer the current situation. Kept out of the type
            # chain above because the lifecycle arms (game_started,
            # game_resumed, left_to_title) live there too. The record stays
            # (state/status still expose it for diagnostics) but is marked
            # resolved so renderers and the client stop presenting it as
            # happening now.
            # A late row is earlier story, not progress after the latch.
            if not event.get("late_delivery"):
                self._resolve_anomaly_latch_locked(etype, event.get("_seq"))

            if etype in ("left_to_title", "process_exiting", "process_gone"):
                # A lifecycle boundary settles the active action.
                settled = self._observe_transaction_settle_locked(ended=True)
                if settled is not None:
                    transaction_snapshot = dict(settled)
            elif etype == "game_state" and self._active_action_nonce:
                record = self._act_transactions.get(self._active_action_nonce)
                updated_readback = apply_frame_readback(
                    self, record, event, now_mono=time.monotonic(),
                )
                if updated_readback is not None:
                    self._act_transactions[self._active_action_nonce] = updated_readback
                    transaction_snapshot = dict(updated_readback)
                interactions = event.get("interactions") or event.get("screen_buttons")
                if interactions and not historical_frame:
                    settled = self._observe_transaction_settle_locked(screen=event)
                    if settled is not None:
                        transaction_snapshot = dict(settled)
                elif not historical_frame:
                    # A frame without controls (a 6.99 template's bare pause)
                    # is a boundary only as a held line; otherwise it can
                    # still show the game left an earlier held line.
                    active = self._act_transactions.get(self._active_action_nonce or "")
                    if active is not None and self._held_line_successor(active, event):
                        settled = self._observe_transaction_settle_locked(screen=event)
                        if settled is not None:
                            transaction_snapshot = dict(settled)
                    else:
                        self._withdraw_held_line_settle_locked(active, event)

            if self._story_is_gameplay_evidence_locked(event):
                self._resume_progress_capture_locked()
            # Story can arrive while a menu is still active (Python say calls,
            # overlays, delayed outbox rows). Only an explicit resolution or
            # lifecycle boundary retires the shim-owned request.

            if (self.current_game_state is not target_sources_before[0]
                    or self.pending_request is not target_sources_before[1]
                    or self.current_screen is not target_sources_before[2]
                    or self.current_context is not target_sources_before[3]):
                self._refresh_target_occurrences_locked()
            if (
                surface_before is not None
                and self._actionable_surface_signature_locked() != surface_before
            ):
                canceled_transaction_snapshots.extend(self._cancel_stale_queued_acts_locked())

            if (etype == "command_result" and event.get("command") != "act"):
                result_nonce = event.get("nonce")
                if isinstance(result_nonce, str) and result_nonce:
                    self.pending_commands[:] = [
                        cmd for cmd in self.pending_commands
                        if not (cmd.get("nonce") == result_nonce
                                and cmd.get("name") == event.get("command"))
                    ]
                    self._delivered_command_result_nonces[result_nonce] = dict(event)
                    accepted = self._recent_command_nonces.get(result_nonce)
                    if accepted is not None:
                        # A deferred acknowledgement leaves the queue, but its
                        # unfinished operation still belongs to this timeline.
                        if event.get("execution_pending"):
                            accepted["execution_pending"] = True
                        else:
                            accepted.pop("execution_pending", None)
                            # Do not let reset or cache eviction revive the
                            # interruption this native completion corrected.
                            if not event.get("command_retired"):
                                accepted["completed"] = True
                                if (accepted.get("cancelled_result") or {}).get("outcome_unconfirmed"):
                                    accepted.pop("cancelled_result", None)
                    while (len(self._delivered_command_result_nonces)
                           > self._MAX_COMMAND_RESULT_NONCES):
                        self._delivered_command_result_nonces.popitem(last=False)

            if source_key is not None:
                self._delivered_source_events[source_key] = None
                while (len(self._delivered_source_events) > self._MAX_SOURCE_EVENTS):
                    self._delivered_source_events.popitem(last=False)
                if etype != "command_result":
                    # A drag's terminal receipt may overtake rows paused
                    # behind it by design; they are not late.
                    self._note_source_position_locked(source_id, source_seq)

            before_original_log = len(self._log_buffer)
            self._log_event(event)
            if len(self._log_buffer) > before_original_log:
                # Lifecycle handling can synthesize later-sequenced rows.
                # Put their triggering row first in the same locked batch.
                self._log_buffer.insert(log_start, self._log_buffer.pop())
            self._trim_memory_locked()
            result = self.event_counter
        # Retain completion jobs before doing I/O. Direct load fences own this
        # list until every write succeeds; HTTP admission captures the same
        # jobs into its ordinary durability ticket.
        jobs = [('_flush_log', ())]
        if finalized_snapshot is not None:
            jobs.append(('_persist_transaction_snapshot', (finalized_snapshot,)))
        if confirmation_event is not None:
            jobs.append(('_persist_transaction_event', confirmation_event[:2]))
        if transaction_event is not None:
            jobs.append(('_persist_transaction_event', transaction_event))
        if transaction_snapshot is not None:
            jobs.append(('_persist_transaction_snapshot', (transaction_snapshot,)))
        for canceled_snapshot in canceled_transaction_snapshots:
            jobs.append(('_persist_transaction_snapshot', (canceled_snapshot,)))
        if completion is not None:
            completion.extend(copy.deepcopy(jobs))
        else:
            for name, args in jobs:
                getattr(self, name)(*args)
        for receipt in canceled_command_results:
            result = self._push_event_serialized(receipt,
                generation_barrier_committed=generation_barrier_committed, completion=completion)
        return result

    def _resolve_anomaly_latch_locked(self, etype: str, seq: Any) -> None:
        resolved = resolve_anomaly_latch(
            self.anomaly_flag, etype=etype, seq=seq, now_wall=time.time(),
            resolving_events=_ANOMALY_RESOLVING_EVENTS,
        )
        if resolved is not None:
            self.anomaly_flag = resolved

    def set_pending_request(self, request: dict) -> bool:
        """Set a new pending request (choice / input).
        If a request with the same ID already exists, this is an enrichment
        update — replace in place without a new transcript entry."""
        transaction_snapshot = None
        canceled_transaction_snapshots: list[dict[str, Any]] = []
        transaction_event: tuple[str, dict[str, Any]] | None = None
        confirmation_event: tuple[str, dict[str, Any]] | None = None
        finalized_snapshot = None
        with self._lock:
            if self._generation_fence is not None:
                raise Busy(not_applied=True)
            if not self._phase_open_locked():
                return False
            # See push_event: the actionable surface before this request lands.
            source_id, source_seq = request.get("_source_id"), request.get("_source_seq")
            source_key = ((source_id, source_seq)
                          if isinstance(source_id, str) and isinstance(source_seq, int) else None)
            if source_key is not None and source_key in self._delivered_source_events:
                self._delivered_source_events.move_to_end(source_key)
                return True
            prior = self.requests_by_id.get(request.get("id"))
            if request.get("type") == "choice_request":
                resolution = choice_resolution_for_logical_id(
                    request_decision_id(request), self.requests_by_id
                )
                if resolution:
                    # Even a dropped resync can own a frame, already here or
                    # still in transit. Retain the wire id without reopening it.
                    if request.get("id"):
                        identity = self._request_identity(request)
                        if not prior:
                            self.requests_by_id[identity["id"]] = dict(request=identity, resolution=resolution)
                            self._trim_memory_locked()
                        elif "early_timer_key" in identity:
                            # An ending retained the wire id before this
                            # publication could identify its early timer.
                            prior["request"]["early_timer_key"] = identity["early_timer_key"]
                        frame = self.current_game_state
                        self._retire_menu_controls_locked([identity])
                        if self.current_game_state is not frame:
                            self._refresh_target_occurrences_locked()
                    return True
            if request.get("type") == "input_request":
                if is_terminal_input(self, request.get("id")):
                    return True
                request = self._public_input_request_locked(request)
            elif prior and prior.get("resolution") is not None:
                # Neither a retry nor late enrichment can reopen a resolved menu.
                return True
            self._observe_surface_identity_locked(request)
            surface_before = self._queued_act_surface_signature_locked()
            # Same opportunistic lifecycle progress as push_event: a fresh
            # decision point is a settle observation, while idle fallback must
            # not depend on somebody polling /transaction.
            finalized_snapshot = self._finalize_active_transaction_if_quiet_locked()
            req_id = request.get("id")
            is_enrichment = (req_id and self.pending_request
                             and self.pending_request.get("id") == req_id)

            if is_enrichment:
                request["_seq"] = self.pending_request.get("_seq")
            request["_set_at"] = time.time()
            previous = self.pending_request
            self.pending_request = request
            if not is_enrichment and request_decision_id(previous) != request_decision_id(request):
                retired = []
                if previous and self.current_game_state and not self.current_game_state.get("choice_request_id"):
                    retired = [entry["request"] for entry in self._choice_aliases_locked(request_decision_id(previous))]
                self._retire_menu_controls_locked(retired)
            self._refresh_target_occurrences_locked()
            if not is_enrichment:
                # A new menu or input prompt is the script running again:
                # a latched exception/anomaly no longer describes now.
                self._resolve_anomaly_latch_locked(
                    str(request.get("type") or "choice_request"),
                    request.get("_seq", self.event_counter),
                )
            if self._request_is_gameplay_evidence(request):
                if self._start_pending or not self._gameplay_seen:
                    confirmation_event = self._confirm_gameplay_locked(str(request.get("type") or ""), request)
                self._resume_progress_capture_locked()
                self._capture_live_progress_locked(request)
            if not is_enrichment:
                self._supersede_inputs_locked("request_replaced")
                if self.pending_action is not None:
                    # An accepted-but-unconsumed action is being discarded
                    # because the shim moved on to a NEW request.  The
                    # submitter already received "Action submitted." — make
                    # the loss visible instead of silently dropping it.
                    dropped = self.pending_action
                    self.event_counter += 1
                    superseded = {
                        "type": "action_superseded",
                        "request_id": dropped.get("request_id"),
                        "new_request_id": req_id,
                        "action_type": dropped.get("type"),
                        "text": (
                            "A submitted action was discarded before the game "
                            "consumed it (a new interaction replaced request "
                            "{!r}). Re-check the current state and act again."
                            .format(dropped.get("request_id"))
                        ),
                        "timestamp": time.time(),
                        "_seq": self.event_counter,
                    }
                    self.transcript.append(superseded)
                    self._log_event(superseded)
                self.pending_action = None
                if self.status != "ended":
                    self.status = "waiting_for_input"
                self.event_counter += 1
                request["_seq"] = self.event_counter
                (event_nonce, gate_revoked) = self._record_transaction_event_locked(request)
                if event_nonce:
                    transaction_event = (event_nonce, dict(request))
                    if gate_revoked:
                        transaction_snapshot = dict(self._act_transactions[event_nonce])
                if confirmation_event is not None and confirmation_event[2] and transaction_snapshot is None:
                    transaction_snapshot = dict(self._act_transactions[confirmation_event[0]])
                self.transcript.append(request)
                self._log_event(request)
                if req_id:
                    self.requests_by_id[req_id] = {
                        "request": self._request_identity(request), "resolution": None,
                    }
            elif req_id and req_id in self.requests_by_id:
                self.requests_by_id[req_id]["request"] = self._request_identity(request)
            if source_key is not None:
                self._delivered_source_events[source_key] = None
                while len(self._delivered_source_events) > self._MAX_SOURCE_EVENTS:
                    self._delivered_source_events.popitem(last=False)
                self._note_source_position_locked(source_id, source_seq)
            if not is_enrichment:
                settled = self._observe_transaction_settle_locked(pending=request)
                if settled is not None:
                    transaction_snapshot = dict(settled)
            if (
                surface_before is not None
                and self._actionable_surface_signature_locked() != surface_before
            ):
                canceled_transaction_snapshots.extend(self._cancel_stale_queued_acts_locked())
            self._trim_memory_locked()
        self._flush_log()
        if finalized_snapshot is not None:
            self._persist_transaction_snapshot(finalized_snapshot)
        if confirmation_event is not None:
            self._persist_transaction_event(*confirmation_event[:2])
        if transaction_event is not None:
            self._persist_transaction_event(*transaction_event)
        if transaction_snapshot is not None:
            self._persist_transaction_snapshot(transaction_snapshot)
        for canceled_snapshot in canceled_transaction_snapshots:
            self._persist_transaction_snapshot(canceled_snapshot)
        return True

    def _retire_request_ended_by_story_entry_locked(self, record: dict, event: dict) -> None:
        retired = decide_story_entry_request_retirement(
            self, record, event, now_wall=time.time(),
        )
        if retired is not None:
            target_request, retirement = retired
            self.event_counter += 1
            self._resolve_request_locked(target_request, retirement)
            self._log_event(retirement)

    def get_pending_request(self) -> dict | None:
        return self.get_pending_response()["pending"]

    def get_pending_response(self) -> dict:
        """Read a prompt and its timeline together, even across a concurrent restore."""
        with self._lock:
            if self._restoration_pending_locked() or self.pending_action is not None:
                return {"pending": None}
            request = self.pending_request
            if request and request.get("type") == "input_request":
                return {"pending": dict(request), "decision": decision_timeline(self)}
            return {"pending": request}

    def _supersede_inputs_locked(self, reason: str) -> None:
        for record in self._input_results.values():
            if record["status"] == "pending":
                record.update(status="superseded", reason=reason)

    def _remember_input_locked(self, request_id: str, record: dict) -> None:
        self._input_results[request_id] = record
        self._input_results.move_to_end(request_id)
        while len(self._input_results) > 256:
            self._input_results.popitem(last=False)

    def _record_input_outcome_locked(self, event: dict) -> bool:
        return record_input_outcome(self, event)

    def get_input_result(self, request_id: str, attempt_id=None, *, archived: bool = False) -> dict:
        with self._lock:
            return project_input_result_response(self, request_id, attempt_id, archived=archived)

    def _submit_input_locked(self, action: dict) -> tuple[bool, str]:
        return submit_input(
            self, action, minted_nonce=secrets.token_hex(16), now_wall=time.time(),
        )

    def submit_action(self, action: dict) -> tuple[bool, str]:
        """Accept leased text input; choices use the nonce-bound command path."""
        with self._lock:
            if self.lifecycle == SlotLifecycle.CLOSED and self._request_kind_locked('/act', action) != 'replay':
                return False, 'Slot is closed.'
            kind = self._admit_request_locked('/act', action)
            if kind != 'replay' and self._stream_closed_locked():
                return False, self._STREAM_CLOSED_MESSAGE
            if kind != 'replay' and self._restoration_pending_locked():
                return False, "Loaded presentation is not ready."
            if action.get("type") != "input":
                return False, _UNSUPPORTED_LEGACY_ACTION
            return self._submit_input_locked(action)

    def consume_action(self, request_id: str | None = None) -> dict | None:
        """Read leased input without acknowledging or resolving its request."""
        with self._lock:
            if self._slot_phase != SlotLifecycle.OPEN or self._generation_fence is not None or self.pending_action is None:
                return None
            action = self.pending_action
            if action.get("type") != "input":
                return None
            if request_id and action.get("request_id") != request_id:
                return None
            # A response can vanish after this read. Only native input_resolved
            # retires delivery; fetching must never resolve a story choice.
            return dict(action)

    # Maximum queued commands awaiting shim consumption.  The shim polls
    # GET /command several times a second, so a small bound is plenty;
    # the bound exists so a wedged game surfaces "queue full" errors to
    # callers instead of accumulating stale save/load/act commands.
    _MAX_PENDING_COMMANDS: int = 8

    # Retain recent command identities for replay dedup. Queued commands and
    # retained receipts also pin their identities, bounded by their own limits;
    # a receipt must never confirm a payload whose signature was discarded.
    _MAX_COMMAND_NONCES: int = 32
    _MAX_COMMAND_RESULT_NONCES: int = 64
    _MAX_SOURCE_EVENTS: int = 256
    _LATE_ROW_TYPES = LATE_ROW_TYPES

    def _note_source_position_locked(self, source_id: str, source_seq: int) -> None:
        if source_seq > self._source_high_water.get(source_id, 0):
            self._source_high_water[source_id] = source_seq
        self._source_high_water.move_to_end(source_id)
        while len(self._source_high_water) > 64:
            self._source_high_water.popitem(last=False)

    @property
    def pending_command(self) -> dict | None:
        """Backward-compat view of the head of the command queue."""
        with self._lock:
            return dict(self.pending_commands[0]) if self.pending_commands else None

    def submit_command(self, command: dict) -> tuple[bool, str]:
        """Submit a legacy command, serialized with transactional acceptance."""
        with self._act_submit_lock:
            return self._submit_command_serialized(command)

    # Admission is about the logical request, not the latest HTTP attempt.
    # A replay is an outcome lookup even when new mutations are fenced out.
    _ADMISSION = {'read': True, 'replay': True, 'mutation': False}

    def request_kind(self, route, body=None, *, read=False):
        with self._lock:
            return self._request_kind_locked(route, body, read=read)

    def _request_kind_locked(self, route, body=None, *, read=False):
        return classify_slot_request_kind(self, route, body, read=read)

    def admit_request(self, route, body=None, *, read=False):
        with self._lock:
            return self._admit_request_locked(route, body, read=read)

    def _admit_request_locked(self, route, body=None, *, read=False):
        kind = self._request_kind_locked(route, body, read=read)
        if not self._ADMISSION[kind]:
            lifecycle = self.lifecycle
            if lifecycle in (SlotLifecycle.CLOSED, SlotLifecycle.FAULTED):
                reason = AdmissionOutcome.blocked(kind, evidence=ApplicationEvidence.REFUSED, lifecycle=lifecycle).reason
                raise ReservationError(409, reason)
            if lifecycle != SlotLifecycle.OPEN:
                raise Busy(not_applied=True)
        return kind

    def _command_nonce_conflict_locked(self, name: str, nonce: str) -> bool:
        """Act and generic receipts share a queue, so their nonces cannot overlap."""
        if name == 'act':
            return (nonce in self._recent_command_nonces
                    or self._retained_command_result_locked(nonce) is not None)
        return nonce in self._act_transactions or nonce in self._offloaded_transaction_nonces

    def _submit_command_serialized(
        self,
        command: dict,
        *,
        ack: dict | None = None,
        effective_nonce_out: list[str | None] | None = None,
    ) -> tuple[bool, str]:
        with self._lock:
            cmd_name = command.get("name", "")
            generated_nonce = None
            if (
                "nonce" not in command
                and isinstance(cmd_name, str)
                and cmd_name
                and cmd_name not in {"act", "load", "back"}
            ):
                generated_nonce = secrets.token_hex(16)
            ok, msg, valid_nonce = submit_generic_command(
                self, command, now_mono=time.monotonic(), ack=ack, generated_nonce=generated_nonce,
            )
            if effective_nonce_out is not None:
                effective_nonce_out.append(valid_nonce)
            return ok, msg

    def _trim_command_admissions_locked(self) -> None:
        trim_command_admissions(self)

    def submit_command_with_ack(
        self, command: dict, *, observe_only: bool = False,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Submit a command, or observe a generic command without replaying it."""
        if 'nonce' in command and (not isinstance(command['nonce'], str) or not command['nonce'].strip()):
            return False, 'Command nonce must be a nonempty string when supplied.', {
                'reason': 'invalid_command_nonce', 'accepted': False,
                'delivery': DELIVERY_NOT_SENT, 'execution_applied': False}
        if observe_only:
            return self.observe_command_result(command)
        if command.get("name") == "load":
            ack: dict[str, Any] = {}
            with self._act_submit_lock:
                success, message = self._submit_command_serialized(command, ack=ack)
            return success, message, ack
        if (
            command.get("name") != "act"
            or not command.get("nonce")
            or "reset_generation" not in command
        ):
            with self._act_submit_lock:
                ack = {}
                nonce_box: list[str | None] = []
                success, message = self._submit_command_serialized(
                    command, ack=ack, effective_nonce_out=nonce_box)
                eff_nonce = nonce_box[0] if nonce_box else command.get("nonce")
                with self._lock:
                    receipt = self._retained_command_result_locked(eff_nonce)
                    if success and isinstance(receipt, dict):
                        ack["command_result"] = self._command_result_view_locked(dict(receipt))
                    elif (success and eff_nonce in self._recent_command_nonces
                          and not any(item.get('nonce') == eff_nonce
                                              for item in self.pending_commands)):
                        return False, "The accepted command's outcome is unavailable; it will not execute again. Inspect state before deciding what to do next.", {
                            'reason': 'command_result_unavailable', 'command_nonce': eff_nonce,
                            'outcome_unconfirmed': True, 'mutation_may_have_applied': True,
                            'confirmed': False, 'pending': False, 'retry_safe': False}
            return success, message, ack

        nonce = command["nonce"]
        # Acceptance is serialized on its OWN lock so the durable write can
        # happen with the state lock released (July's act-stall saga: never
        # flush under the state lock) while staying a single critical section.
        with self._act_submit_lock:
            success, message, ack = self._accept_act_transaction(command, nonce)
        if "delivery" not in ack:
            # A synthesized admission answer: a rejection never reached the
            # game; a storage failure cannot say whether admission happened.
            state = ack.get("transaction_state")
            if state == "rejected":
                ack["delivery"] = DELIVERY_NOT_SENT
            elif state == "acceptance_unknown":
                ack["delivery"] = DELIVERY_UNKNOWN
        return success, message, ack

    def command_name_for_nonce(self, nonce: str) -> str | None:
        """Identify retained command evidence without submitting or consuming it."""
        with self._lock:
            receipt = self._retained_command_result_locked(nonce)
            if isinstance(receipt, dict):
                name = receipt.get("command")
            else:
                prior = self._recent_command_nonces.get(nonce)
                if prior is None:
                    return None
                name = json.loads(prior["signature"]).get("name")
            return name if isinstance(name, str) and name != "act" else None

    def observe_command_result(self, command: dict) -> tuple[bool, str, dict[str, Any]]:
        with self._lock:
            return observe_generic_command(self, command)

    def _accept_act_transaction(
        self, command: dict, nonce: str,
    ) -> tuple[bool, str, dict[str, Any]]:
        env_err, env_prep = prepare_act_envelope(command, nonce)
        if env_err is not None:
            return env_err
        fingerprint, invocation, shim_command, payload_signature = env_prep
        lifecycle_snapshots: list[dict[str, Any]] = []
        with self._lock:
            if self._command_nonce_conflict_locked('act', nonce):
                return False, 'Action nonce was already used for another command.', dict(
                    action_nonce=nonce, transaction_state='rejected', pending=False,
                    reason='nonce_family_mismatch')
            if self.lifecycle == SlotLifecycle.CLOSED and self._request_kind_locked('/command', command) == 'mutation':
                return False, 'Slot is closed.', dict(action_nonce=nonce,
                    transaction_state='rejected', pending=False, reason='slot_closed')
            self._admit_request_locked('/command', command)
        try:
            self._rehydrate_transaction_from_journal(nonce)
        except TransactionJournalError:
            return False, "Could not read prior action transaction.", {
                "action_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "pending": True,
                "reason": "storage_error",
            }
        with self._lock:
            replay_is_durable = (nonce in self._act_transactions
                                 and nonce not in self._transaction_snapshot_backlog)
        if not replay_is_durable and not self._flush_transaction_snapshots():
            return False, "Could not durably record prior action state.", {
                "action_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "pending": True,
                "reason": "persistence_error",
            }
        try:
            supplied_generation = int(command.get("reset_generation"))
        except (TypeError, ValueError):
            return False, "Transactional act requires reset_generation.", {
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "missing_generation",
            }
        with self._lock:
            early_reply, decision_deadline = preflight_act_admission(
                self, command, nonce=nonce, payload_signature=payload_signature,
                supplied_generation=supplied_generation, now_mono=time.monotonic(),
                now_wall=time.time(),
            )
            if early_reply is not None:
                return early_reply
            finalized = self._finalize_active_transaction_if_quiet_locked()
            if finalized is not None:
                lifecycle_snapshots.append(finalized)
            lifecycle_snapshots.extend(self._expire_stale_transactions_locked())

        for lifecycle_snapshot in lifecycle_snapshots:
            if not self._persist_transaction_snapshot(lifecycle_snapshot):
                return False, "Could not durably record prior action state.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "persistence_error",
                }
        if not self._flush_transaction_snapshots():
            return False, "Could not durably record prior action state.", {
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "persistence_error",
            }

        with self._lock:
            cand_err, cand_ready = prepare_act_candidate(
                self, command, shim_command=shim_command, nonce=nonce, fingerprint=fingerprint,
                invocation=invocation, payload_signature=payload_signature,
                supplied_generation=supplied_generation, decision_deadline=decision_deadline,
                now_wall=time.time(), now_mono=time.monotonic(),
            )
            if cand_err is not None:
                return cand_err
            record, shim_command, admitted_over = cand_ready
            self._next_action_id += 1
            snapshot = dict(record)

        if not self._persist_transaction(snapshot):
            return False, "Could not confirm action acceptance. Retry the same action_nonce.", {
                "action_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "pending": True,
                "reason": "persistence_error",
            }
        with self._lock:
            ok_commit, msg_commit, ack, rejected_snapshot = commit_act_admission(
                self, record, shim_command=shim_command, nonce=nonce, admitted_over=admitted_over,
                decision_deadline=decision_deadline, now_mono=time.monotonic(),
                now_wall=time.time(),
            )
        if rejected_snapshot is not None:
            if not self._persist_transaction_snapshot(rejected_snapshot):
                return False, "Could not durably reject stale action.", {
                    "action_nonce": nonce,
                    "transaction_state": "acceptance_unknown",
                    "pending": True,
                    "reason": "persistence_error",
                }
            return False, msg_commit, ack
        return ok_commit, msg_commit, ack

    def _expire_stale_transactions_locked(self) -> list[dict[str, Any]]:
        if transport_health(self._transport_status_locked())["blocks_commands"]:
            return []
        expired: list[dict[str, Any]] = self._reap_idle_applied_transactions_locked()
        expired.extend(expire_stale_transactions(self, now_mono=time.monotonic()))
        return expired

    _QUEUED_COMMAND_MAX_AGE = 300.0

    def _apply_retired_queued_commands_locked(self, retired: Sequence[dict[str, Any]]) -> None:
        if not retired:
            return
        gone = {receipt["nonce"] for receipt in retired}
        for receipt in retired:
            accepted = self._recent_command_nonces.get(receipt["nonce"])
            if accepted is not None:
                accepted["cancelled_result"] = receipt
        self.pending_commands[:] = [cmd for cmd in self.pending_commands if cmd.get("nonce") not in gone]
        for receipt in retired:
            self.event_counter += 1
            receipt["_seq"] = self.event_counter
            self.transcript.append(receipt)
            self._log_event(receipt)
            self._delivered_command_result_nonces[receipt["nonce"]] = dict(receipt)
        while len(self._delivered_command_result_nonces) > self._MAX_COMMAND_RESULT_NONCES:
            self._delivered_command_result_nonces.popitem(last=False)

    def _expire_queued_commands_locked(self, now: float) -> None:
        retired = decide_expired_queued_commands(
            self.pending_commands,
            self._recent_command_nonces,
            now_mono=now,
            queued_max_age=self._QUEUED_COMMAND_MAX_AGE,
        )
        self._apply_retired_queued_commands_locked(retired)

    def _decision_binding_locked(self) -> dict:
        return build_decision_binding(self)

    def _act_decision_current_locked(self, command: dict, *, dispatched=False, require_binding=False,
                                     deadline=_DECISION_DEADLINE_UNSET) -> bool:
        return is_act_decision_current(
            self, command, dispatched=dispatched, require_binding=require_binding,
            deadline=ADMISSION_DEADLINE_UNSET if deadline is _DECISION_DEADLINE_UNSET else deadline,
            now_mono=time.monotonic(), now_wall=time.time(),
        )

    def consume_command(self, *, defer_handoff=False) -> dict | None:
        pending_snapshots: list[dict[str, Any]] = []
        command = None
        dispatch_reserved_at = None
        with self._lock:
            if self._slot_phase != SlotLifecycle.OPEN or self._generation_fence is not None:
                return None
            self._last_shim_command_poll_at = time.monotonic()
            if self._durability.current is not None and not self._durability.can_write():
                return None
            if self._durability.current is not None:
                self._durability.reserve()
            pending_snapshots.extend(self._expire_stale_transactions_locked())
            if self.pending_commands and self.pending_commands[0].get("name") == "act":
                pending_snapshots.extend(
                    expire_stale_head_acts(self, now_mono=time.monotonic(), now_wall=time.time())
                )
            if self.pending_commands and self._command_durable_locked(self.pending_commands[0]):
                command, dispatch_reserved_at, act_snapshot = lease_head_command(
                    self, now_mono=time.monotonic(),
                )
                if act_snapshot is not None:
                    pending_snapshots.append(act_snapshot)
        for snapshot in pending_snapshots:
            self._persist_transaction_snapshot(snapshot)
        if command is not None and command.get("name") == "act" and not defer_handoff:
            if not self.finalize_act_dispatch(command["nonce"], dispatch_reserved_at):
                self.release_undelivered_dispatch(command["nonce"], dispatch_reserved_at,
                                                  proved_not_delivered=True)
                return None
        return command

    def finalize_act_dispatch(self, nonce, reserved_at):
        with self._lock:
            ok, snapshots = finalize_act_dispatch_locked(
                self, nonce, reserved_at, now_mono=time.monotonic(), now_wall=time.time(),
            )
            if not ok:
                return False
        for snapshot in snapshots:
            self._persist_transaction_snapshot(snapshot)
        return True

    def _command_durable_locked(self, command):
        """Check the selected command after stale queue entries were removed."""
        nonce = command.get('nonce')
        return all(ticket is None or ticket.done.is_set() for ticket in (
            self._acceptance_tickets.get(nonce), self._snapshot_tickets.get(nonce)))

    def release_undelivered_dispatch(self, nonce, reserved_at, *, proved_not_delivered=False):
        """Release this lease; only a pre-response refusal proves no delivery.

        A socket failure can follow a partial/full write. A later failed retry
        also cannot erase evidence from an earlier possibly delivered lease.
        """
        with self._lock:
            record = self._act_transactions.get(nonce)
            if (record is not None and record.get('reserved_at') == reserved_at
                    and record.get('transaction_state') == 'accepted'):
                record.pop('reserved_at', None)
                if proved_not_delivered and record.get('_dispatch_previously_possible') is False:
                    record['dispatched'] = False
                    record.pop('dispatched_at', None)
            command = self._recent_command_nonces.get(nonce)
            if (command is not None and command.get('reserved_at') == reserved_at
                    and nonce not in self._delivered_command_result_nonces):
                command.pop('reserved_at', None)
                if proved_not_delivered and command.get('_dispatch_previously_possible') is False:
                    command['dispatched'] = False

    def _infer_endings_locked(self, event: dict) -> bool:
        return infer_endings_allowed(self.infer_endings, event)

    def _story_is_gameplay_evidence_locked(self, event: dict) -> bool:
        return story_is_gameplay_evidence(event, self.current_context)

    _request_is_gameplay_evidence = staticmethod(request_is_gameplay_evidence)

    def _confirm_gameplay_locked(self, observation_type: str = "narration", source=None):
        """Publish gameplay_confirmed once for the pending start, immediately
        before the observation that confirms it. It does not retire the
        timeline again. Caller holds _lock."""
        self._gameplay_seen = True
        pending, self._start_pending = self._start_pending, False
        if not pending:
            return None
        if self.status not in ("ended", "waiting_for_input"):
            self.status = "running"
        self._clear_title_hold_locked()
        if (self.current_context or {}).get("context") == "main_menu":
            # Story outran the rate-limited context sample (or a
            # programmatic load kept store.main_menu): this is gameplay.
            self.current_context = {
                "type": "context",
                "context": "in_game",
                "available_commands": ["save", "load", "quit"],
                "inferred": "gameplay_confirmed",
            }
            self._inherit_source(self.current_context, source)
        self.event_counter += 1
        row = {"type": "gameplay_confirmed", "timestamp": time.time(), "_seq": self.event_counter}
        self._stamp_stream_identity_locked(row)
        # Attributed like the observation it qualifies (an applied act that
        # crossed the start delivers it in its own scope). After the act
        # settled, only an observation that trails into it takes it along.
        nonce, gate_revoked = None, False
        if (self._active_action_nonce is not None
                or observation_type in self._ACTION_TRAILING_EVENT_TYPES):
            nonce, gate_revoked = self._record_transaction_event_locked(row)
        self.transcript.append(row)
        self._log_event(row)
        return (nonce, dict(row), gate_revoked) if nonce else None

    def get_context(self) -> dict | None:
        """Return the current game context."""
        with self._lock:
            return self.current_context

    def transport_status(self, report: dict | None = None, *, check_instance=False) -> dict:
        with self._lock:
            if report is not None:
                shim_reason = self._shim_transport.check('/transport', report) if check_instance else None
                mode, payload = validate_and_merge_transport_report(
                    report, self.transport, shim_check_reason=shim_reason, now_wall=time.time(),
                )
                if mode == "ignored_retired":
                    return payload
                if mode == "ignored_stale":
                    return dict(self._transport_status_locked(), status="ignored", **payload)
                self.transport = payload
            return self._transport_status_locked()

    @property
    def transport(self):
        return self._shim_transport.report

    @transport.setter
    def transport(self, report):
        self._shim_transport.report = report

    def _transport_status_locked(self):
        return project_transport_status(self, now_mono=time.monotonic())

    def retry_transport(self, suspension_id: str) -> dict:
        with self._lock:
            return decide_retry_transport(self, suspension_id, now_mono=time.monotonic())

    def get_state(self, since: int = 0, *, include_transcript: bool = True) -> dict:
        """
        Return the full game state, or events since a given sequence number.

        Without ``since`` the transcript keeps its newest rows within
        ``_MAX_STATE_TRANSCRIPT_BYTES``; ``transcript_truncated``
        counts the older rows left out (the /transcript route has them).
        ``include_transcript=False`` serves status readers no rows at all.
        """
        with self._lock:
            if not include_transcript:
                events = []
            elif since > 0:
                events = [e for e in self._transcript_rows_locked(since=since) if e.get("_seq", 0) > since]
            else:
                events = self._transcript_rows_locked()
            events = [self._command_result_view_locked(event) for event in events]

            # Read sticky anomaly flag; acknowledgement clears it.
            anomaly = self.anomaly_flag

            visible_pending = None if (self.pending_action is not None
                                       or self._restoration_pending_locked()) else self.pending_request
            result = {
                "status": self.status,
                "slot_id": self.slot_id,
                "game_id": self.game_id,
                "end_reason": self.end_reason,
                # A load temporarily clears game_state. Absence is not opt-out.
                "see_visuals": (self.current_game_state or {}).get("see_visuals"),
                "event_counter": self.event_counter,
                "transcript_seq": (max((e.get("_seq") or 0 for e in self.transcript), default=0)
                                   if self.status == "ended" else None),
                "instance_id": self.instance_id,
                "transcript_floor": self.transcript_floor,
                "transcript_floor_reason": self.transcript_floor_reason,
                "reset_generation": self.reset_generation,
                "transport": self._transport_status_locked(),
                "command_replay_epoch": self._command_replay_epoch,
                "decision": self._decision_binding_locked(),
                "restoration": dict(self.restoration) if self.restoration else None,
                "timeline_boundary": dict(self.timeline_boundary) if self.timeline_boundary else None,
                "restoration_invalidations": [dict(record) for record in self._restoration_invalidations.values()],
                "screen": None if self._restoration_pending_locked() else copy.deepcopy(self.current_screen),
                "pending_request": visible_pending,
                "has_pending_action": self.pending_action is not None,
                "has_pending_command": bool(self.pending_commands),
                "pending_command_count": len(self.pending_commands),
                "context": self.current_context,
                "gameplay_seen": self._gameplay_seen,
                "transcript": events,
                "config": {
                    "auto_advance": self.auto_advance, "auto_advance_delay": self.auto_advance_delay,
                    "infer_endings": self.infer_endings,
                },
                "inventory": {
                    "current": list(self.current_inventory), "version": self.inventory_version,
                },
            }
            if anomaly:
                result["anomaly"] = anomaly
            if self.current_game_state and not self._restoration_pending_locked():
                # Live during play; stats/inventory held at the previous
                # run's final snapshot while at the title.
                result["game_state"] = self._effective_game_state_locked()
                custom_commands = self.current_game_state.get("custom_commands")
                if isinstance(custom_commands, list):
                    result["custom_commands"] = list(custom_commands)
            if self.status == "ended":
                result["process"] = self._process_knowledge or "unconfirmed"
        return truncate_state_transcript_response(
            result, events, since=since, max_bytes=self._MAX_STATE_TRANSCRIPT_BYTES
        )

    def get_game_state(self, *, include_decision=False) -> dict | None:
        """Current game_state as served to clients (frozen when terminal)."""
        with self._lock:
            state = None if self._restoration_pending_locked() else self._effective_game_state_locked()
            if include_decision:
                # A lightweight observation still needs authority from this
                # exact read; a later /state may fail or see another surface.
                return copy.deepcopy(dict(game_state=state,
                    pending_request=None if self._restoration_pending_locked() else self.pending_request,
                    screen=None if self._restoration_pending_locked() else self.current_screen,
                    context=self.current_context, decision=self._decision_binding_locked()))
            return state

    def get_screen(self) -> dict | None:
        with self._lock:
            return None if self._restoration_pending_locked() else self.current_screen

    def get_screen_response(self, *, archived: bool = False) -> dict:
        with self._lock:
            return project_screen_response(self, archived=archived)

    def closure_barrier(self, archived: bool = False) -> tuple[str, int | None]:
        """Status and, for a closed stream, the last transcript position
        (the barrier readers drain to), read together."""
        with self._lock:
            return self._closure_barrier_locked(archived)

    def _closure_barrier_locked(self, archived):
        status = "ended" if archived else self.status
        if status != "ended":
            return status, None
        return status, max((event.get("_seq") or 0 for event in self.transcript), default=0)

    def _transcript_rows_locked(self, *, since: int = 0, start: int = 0) -> list[dict]:
        """Retained rows as received, passive snapshots rebuilt.

        ``since`` skips the leading rows a cursor has seen; ``start`` skips
        rows by index. Neither filter is exact; callers still apply their own.
        """
        if not isinstance(self.transcript, list):
            return list(self.transcript)  # An archived transcript stores full rows.
        if since > 0:
            # Rebuild from the first row past the cursor; earlier rows only
            # replay. The caller still filters every row by its _seq.
            first = next((index for index, row in enumerate(self.transcript)
                          if (row.get("_seq") or 0) > since), len(self.transcript))
            start = max(start, first)
        return self._passive_store.expand(self.transcript, start=start)

    def get_transcript_response(self, last_n: int | None = None) -> dict:
        """The /transcript reply: retained rows, the real retention floor and
        the timeline they belong to, read together."""
        with self._lock:
            return {"transcript": self._transcript_window_locked(last_n),
                    "transcript_floor": self.transcript_floor,
                    "transcript_floor_reason": self.transcript_floor_reason,
                    "instance_id": self.instance_id,
                    "reset_generation": self.reset_generation}

    def get_transcript(self, last_n: int | None = None) -> list[dict]:
        with self._lock:
            return self._transcript_window_locked(last_n)

    def _transcript_window_locked(self, last_n: int | None) -> list[dict]:
        # ``last=0`` is the explicit wire contract for fetching the
        # complete retained window (used by transcript cursor lookup).
        # Do not leave that behavior dependent on Python's ``-0 == 0``
        # slicing coincidence.
        if last_n is None or last_n == 0:
            return [self._command_result_view_locked(event) for event in self._transcript_rows_locked()]
        rows = self._transcript_rows_locked(start=max(0, len(self.transcript) - last_n))
        return [self._command_result_view_locked(event) for event in rows[-last_n:]]


    def get_visual_history(self, **options) -> dict:
        with self._lock:
            try:
                self._visual_history.configure()
            except ValueError as exc:
                self._report_visual_configuration_error(exc)
                return {'visual_frames': [], 'configuration_error': str(exc)}
            if options.get('automatic') and options.get('after') is not None:
                # The reader's cursor acknowledges its earlier replies. A closed
                # slot captures nothing new: release what it acknowledged.
                self._visual_history.acknowledge(
                    options['after'], release=self.lifecycle == SlotLifecycle.CLOSED)
            history = self._visual_history.detached()
            timeline = {'shim_instance': self._shim_transport.instance,
                        'timeline_serial': self._shim_timeline_serial}
        return dict(history.snapshot(**options, current_timeline=timeline), current_timeline=timeline)

    def _report_visual_configuration_error(self, exc):
        message = str(exc)
        if getattr(self, '_visual_history_error', None) != message:
            diagnostic('[bridge] Automatic images unavailable: ' + message, file=sys.stderr)
        self._visual_history_error = message

    def get_screenshot_snapshot(self, capture_id=None) -> dict:
        with self._lock:
            if capture_id and self._requested_frame and self._requested_frame[0] == capture_id:
                return {"screenshot": self._requested_frame[1], "capture_id": capture_id}
            return {"screenshot": self.latest_screenshot,
                    "capture_id": self.latest_screenshot_capture_id}

    def _retire_timeline_locked(self, reason: str, *, restore_event: dict | None = None):
        """Invalidate decision identity on every timeline retirement.

        A served act's outcome may still be unknown. Its old binding prevents
        further execution, and queue consumption terminalizes that record.
        """
        self._back_epoch += 1
        # A first send lost in transit belongs to the old timeline too.
        # Previously admitted nonces still resolve through their receipts.
        # A load replaces whatever timeline it finds, so it stays sendable.
        # A launch's settings stay sendable across the game's own start.
        self._command_replay_epoch += 1
        self._command_timeline_floor = self._command_replay_epoch
        if reason != "game_started":
            self._command_settings_floor = self._command_replay_epoch
        receipts = self._cancel_queued_commands_locked(reason)
        self._supersede_inputs_locked(reason)
        correlated_load = bool(restore_event and restore_event.get("reason") == "load"
                               and restore_event.get("restore_id"))
        generation = self.reset_generation + int(correlated_load)
        restoring_nonce = restore_event.get("command_nonce") if correlated_load else None
        self._discard_queued_loads_locked(reason, generation=generation, restoring_nonce=restoring_nonce)
        # A load can apply and leave before game_resumed(load) arrives.
        # Only the matching begin can still present its first frame. The
        # shim's preliminary reset takes a separate path and proves neither.
        for restore_id, receipt in list(self._load_applied_receipts.items()):
            if (correlated_load and restore_id == restore_event["restore_id"]
                    and restoring_nonce == receipt["command_nonce"]):
                continue
            self._retain_superseded_restoration_locked(receipt, reason, generation)
            del self._load_applied_receipts[restore_id]
        if not correlated_load:
            self._invalidate_restoration_locked(reason)
        self.pending_request = None
        self.pending_action = None
        snapshots = self._fail_stale_queued_acts_locked()
        self.pending_commands[:] = [command for command in self.pending_commands
            if command.get("name") == "act"
            or command.get("nonce") in self._recent_command_nonces]
        return receipts, snapshots

    _interrupted_command_result = staticmethod(interrupted_command_result)

    def _cancel_queued_commands_locked(self, reason: str, cause_nonce: str | None = None) -> list[dict]:
        return cancel_queued_commands(self, reason, cause_nonce=cause_nonce)

    def reset(self, cause_nonce: str | None = None, *, source=None, request_id=None,
              issued_against=None, receipt=None) -> bool:
        """Reset all state for a new game, serialized with act acceptance."""
        try:
            return self._commit_reset(cause_nonce, source=source, request_id=request_id,
                                      issued_against=issued_against, receipt=receipt)
        except Busy as exc:
            # Lock contention before preparation is unapplied. A retry can
            # instead be joining an already submitted, uncertain fence.
            with self._lock:
                known = self._request_kind_locked('/reset', dict(origin='client', request_id=request_id)) == 'replay'
                pending = (self._generation_fence is not None
                           and self._generation_fence.matches_reset(request_id, source))
            raise Busy(not_applied=not (known or pending)) from exc

    def _commit_reset(self, cause_nonce, *, source=None, request_id=None, issued_against=None, receipt=None):
        with self._durability.commit_lock, self._act_submit_lock, self._transaction_ack_lock:
            with self._lock:
                if request_id is not None and request_id in self._client_reset_receipts:
                    prior = self._client_reset_receipts[request_id]
                    if issued_against is not None and issued_against != prior['issued_against']:
                        raise ReservationError(409, 'reset_identity_mismatch')
                    if receipt is not None:
                        receipt.update(deduplicated=True, reset_generation=prior['generation'],
                                       outcome='already_applied')
                    return True
                fence = self._generation_fence
                if self.lifecycle == SlotLifecycle.FAULTED:
                    raise ReservationError(409, 'generation_transition_failed')
                if issued_against is not None and issued_against != dict(
                        instance_id=self.instance_id, reset_generation=self.reset_generation):
                    raise ReservationError(409, 'reset_scope_changed')
                if receipt is not None:
                    receipt.update(deduplicated=False, reset_generation=self.reset_generation + 1,
                                   outcome='reset')
            if fence is not None:
                # A retry joins the original reset rather than computing another
                # generation from state whose disk outcome is uncertain.
                if not fence.matches_reset(request_id, source):
                    raise Busy(not_applied=True)
                self._durability.barrier()
                return self._write_generation_fence()
            return self._prepare_reset(cause_nonce, source=source, request_id=request_id, issued_against=issued_against)

    def reset_scope(self):
        with self._lock:
            return dict(instance_id=self.instance_id, reset_generation=self.reset_generation)

    def _prepare_reset(self, cause_nonce, *, source=None, request_id=None, issued_against=None):
        with self._closing():
            if not self._seal_and_flush_transactions():
                return False
            # The reset discards the log buffer. Lines a failed write re-queued
            # are history the old log still owes: write them now, unwrapped so
            # an enclosing admission batch cannot defer them past the discard.
            type(self)._flush_log.__wrapped__(self)
            changes, snapshots = self._plan_reset(
                cause_nonce, carry_story=bool(source) and source.get('carry_story') is True,
                keep_history=bool(source) and source.get('keep_history') is True)
            with self._lock:
                self._generation_fence = GenerationFence(changes['reset_generation'],
                    self._next_action_id, snapshots=snapshots, changes=changes, source=source,
                    request_id=request_id, issued_against=issued_against,
                    now_wall=time.time(), now_mono=time.monotonic())
                # Closure belongs to sealing. The retained fence independently
                # pauses work and returns retryable replies while storage heals.
                self._slot_phase = SlotLifecycle.OPEN
            return self._write_generation_fence()

    def _plan_reset(self, cause_nonce=None, carry_story=False, keep_history=False):
        """Prepare fresh reset fields without changing any live value or disk.

        The transition helpers run on a projection with deeply owned data;
        nested transaction commands/events must never alias the live state.
        Locks and immutable slot configuration retain their existing owners.
        """
        with self._lock:
            projection = copy.copy(self)
            # These histories are discarded without being read by the reset.
            # Do not clone potentially large dialogue/request buffers just to
            # clear them; the projection owns a fresh container from the start.
            for name in RESET_FIELDS['clear']:
                setattr(projection, name, type(getattr(self, name))())
            # Cancellation reads these receipts before clearing the timeline.
            # It never edits the old rows, so only their containers need copying.
            for name in RESET_FIELDS['read_clear']:
                setattr(projection, name, copy.copy(getattr(self, name)))
            for name in RESET_FIELDS['rewrite']:
                setattr(projection, name, copy.deepcopy(getattr(self, name)))
        snapshots = projection._reset_serialized(cause_nonce=cause_nonce, carry_story=carry_story,
                                                 keep_history=keep_history)
        changes = {name: getattr(projection, name) for name, policy in RESET_POLICY.items()
                   if policy != 'keep'}
        return changes, snapshots

    def _reset_serialized(self, cause_nonce: str | None = None,
                          carry_story: bool = False, keep_history: bool = False) -> list[dict[str, Any]]:
        """Prepare reset memory on an isolated projection; perform no disk I/O.

        ``carry_story`` (the shim's reset after a game's own utter_restart)
        keeps the previous cycle's final story and status rows, those after
        its last decision, with their sequence numbers: a client that has read
        them skips them by its read position, and one that has not still
        receives them.

        ``keep_history`` (the shim's reset after an agent's load command)
        keeps every story, status, ending and lifecycle row, as a load from
        the game's own menu does (no reset there): the transcript still has
        the story before the load. They stay the previous
        timeline's rows; the load's restoration boundary follows them.
        """
        transaction_snapshots: list[dict[str, Any]] = []
        # Acquire the log write lock BEFORE the state lock — matching
        # _flush_log's established order (_log_write_lock -> _lock, never the
        # reverse) — so a reset can't close/clear the log out from under an
        # in-flight off-lock flush (which would write-after-close and swallow
        # the error).  This blocks until any active flush finishes.
        with self._log_write_lock, self._lock:
            self.anomaly_flag = None
            canceled_commands = self._cancel_queued_commands_locked("reset", cause_nonce=cause_nonce)
            # A shim reload starts a new serial sequence within this new reset
            # generation. Screenshots never establish timeline authority.
            self._shim_timeline_serial = None
            self._shim_interaction_owner = None
            self._abandon_rewind_landing_locked(self._rewind_awaiting)
            if self._rewind_capture is not None:
                self._abandon_rewind_landing_locked(self._rewind_capture["nonce"])
            self._rewind_capture = None
            self._rewind_awaiting = None
            # reset() deliberately sealed the slot before durably recording
            # the next generation and terminal transaction states.
            for record in self._act_transactions.values():
                state = record.get("transaction_state")
                if state == "applied" and record.get("operation") == "drag":
                    self._settle_transaction_locked(record)
                    transaction_snapshots.append(dict(record))
                elif (state == "applied" and not record.get("execution_pending")
                      and self._click_render_unconfirmed(record)):
                    self._fail_click_observation_locked(record, "slot_reset")
                    transaction_snapshots.append(dict(record))
                elif state == "applied" and not record.get("execution_pending"):
                    transaction_snapshots.append(self._retire_act_locked(
                        record, "settled", delivery=DELIVERY_SENT, settled_by="slot_reset"))
                elif state == "accepted":
                    transaction_snapshots.append(self._retire_act_locked(
                        record, "failed",
                        reason=None if record.get('dispatched') else 'reset_before_dispatch',
                        outcome_unconfirmed=bool(record.get('dispatched')), error=(
                            'Slot reset before the action outcome was confirmed.'
                            if record.get('dispatched') else
                            'Slot reset before the action was dispatched.'
                        )))
            self._active_action_nonce = None
            self._mark_settled_locked(None)
            # Sequence numbers survive reset. Every earlier transcript row
            # was discarded, including rows a client's cursor has not seen.
            # As for trim, the floor follows the last discarded row: state,
            # screen and screenshot events take sequence numbers but never
            # enter the transcript, so a caught-up client lost nothing.
            carried_floor, carried = (
                self._history_rows_locked()
                if keep_history
                else compute_final_story_rows(
                    self.transcript, decision_types=_DECISION_EVENT_TYPES,
                    story_types=_CARRIED_STORY_EVENT_TYPES, max_carried=self._MAX_CARRIED_STORY_ROWS,
                )
                if carry_story
                else (None, [])
            )
            if carried:
                self.transcript_floor = max(self.transcript_floor, carried_floor)
            elif self.transcript:
                self.transcript_floor = max(self.transcript_floor,
                    max(int(row.get("_seq", 0) or 0) for row in self.transcript) + 1)
            # Carried rows are story and status only, never stored passive
            # snapshots, so they need nothing from the store being replaced.
            self.transcript[:] = carried
            self._passive_store = self._passive_store.cleared()
            self.transcript_floor_reason = "reset"
            self._delivered_command_result_nonces.clear()
            for receipt in canceled_commands:
                self.event_counter += 1
                receipt["_seq"] = self.event_counter
                self.transcript.append(receipt)
                self._delivered_command_result_nonces[receipt["nonce"]] = dict(receipt)
            self._delivered_source_events.clear()
            self._source_high_water.clear()
            self._invalidate_restoration_locked("reset", generation=self.reset_generation + 1)
            self._back_epoch += 1
            self._supersede_inputs_locked("reset")
            self._discard_queued_loads_locked("reset", generation=self.reset_generation + 1)
            self._load_applied_receipts.clear()
            self.pending_request = None
            self.pending_action = None
            del self.pending_commands[:]
            self.current_context = None
            self.latest_screenshot = None
            self.latest_screenshot_capture_id = None
            self._requested_frame = None
            self._visual_history = VisualHistory(read_settings=False)
            self._reported_see_visuals = None  # The new history has seen no switch yet.
            self.current_screen = None
            self._snapshot_texts = None
            self._reset_passive_overlay_state_locked()
            self.current_game_state = None
            self._clear_title_hold_locked()
            # A brand-new session: the previous run's frozen values are gone
            # for good (the latch clear alone deliberately keeps them).
            self._live_progress = None
            self._progress_positions = {}
            self._live_progress_current = False
            self._progress_capture_suspended = False
            self.status = "idle"
            self.end_reason = None
            self._process_knowledge = None
            self._gameplay_seen = False
            self._start_pending = False
            # Sequence ids are monotonic across timeline resets. A client
            # retaining its cursor must still see every event in the new run.
            self.reset_generation += 1
            # Carried story opens the new run: a timeline boundary set at its
            # start must not abandon it as the previous timeline's story.
            self._generation_first_seq = (self.reset_generation,
                self.transcript_floor if carried and not keep_history else self.event_counter + 1)
            self.requests_by_id.clear()
            # Runtime configuration belongs to the slot, not to one story
            # generation.  Starting or loading a run resets transcript and
            # request ownership, but must not silently discard a profile the
            # caller applied while the game was at its main menu.
            # Reset inventory versioning
            self.inventory_version = 0
            self.current_inventory = []
            self._slot_phase = SlotLifecycle.OPEN
            # Discard any unflushed lines from the previous session — the
            # transcript/counter are being reset, so stale buffered lines
            # must not leak into the next log file.  We already hold
            # _log_write_lock, so inline the close (don't call _close_log,
            # which would re-acquire the non-reentrant write lock).
            del self._log_buffer[:]
            self._log_buffer_overflow_noted = False
            self._log_file = None
            self._log_path = None
            self._log_full_surface = {}
            # The reset's own receipts open the new run's transcript, so they
            # open its log too (queued after the discarded buffer).
            for receipt in canceled_commands:
                self._log_event(receipt)
        return transaction_snapshots

    def update_config(self, config: dict[str, Any]) -> dict[str, Any] | None:
        """Apply bridge configuration unless this slot has been closed."""
        with self._lock:
            if not self._phase_open_locked():
                return None
            self._admit_request_locked('/config', config)
            if "auto_advance" in config:
                self.auto_advance = bool(config["auto_advance"])
            if "auto_advance_delay" in config:
                self.auto_advance_delay = float(config["auto_advance_delay"])
            if "infer_endings" in config:
                value = config["infer_endings"]
                self.infer_endings = None if value is None else bool(value)
            return {
                "auto_advance": self.auto_advance,
                "auto_advance_delay": self.auto_advance_delay,
                "infer_endings": self.infer_endings,
            }

from .slot_manager import SlotManager
from .bridge_http import (
    BridgeHandler, ThreadedHTTPServer, _DeadlineSocketReader, _HeaderConnectionEvicted,
    _JSON_SURROGATE, _extra_allowed_hosts, _json_unicode_scalars, _schedule_shutdown,
    run_bridge_server,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="vnflight bridge server",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind to (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8385,
        help="Port to bind to (default: 8385)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=True,
        help="Enable verbose request logging (default: True)",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        default=False,
        help="Suppress request logging",
    )
    parser.add_argument(
        "--max-slots",
        type=int,
        default=16,
        help="Maximum concurrent game slots (default: 16)",
    )
    reject_token_arguments(parser, sys.argv[1:])
    args = parser.parse_args()
    verbose = args.verbose and not args.quiet

    run_bridge_server(host=args.host, port=args.port, verbose=verbose,
               max_slots=args.max_slots)


if __name__ == "__main__":
    main()
