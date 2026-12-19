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
from contextlib import contextmanager, nullcontext, ExitStack
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Any
from urllib.parse import parse_qs, urlparse

from .decision import (BINDING_FIELDS, decision_interactions, DecisionRef, decision_still_valid,
                       decision_target_key)
from .action_outcome import TERMINAL_UNKNOWN_COMMAND_REASONS
from .shim_schema import ADJUSTMENT_RESULT_FIELDS, DRAG_RESULT_FIELDS, DRAG_READBACK_FIELDS, DRAG_PHASES, drag_result_error, transport_health, TRANSPORT_HEALTH, bridge_error_payload
from . import __version__
from .reservations import ReservationAuthority, ReservationError, BoundedLock, Busy
from .credentials import credential_bridge_url, is_loopback_address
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
    write_refusal,
    EXTERNAL_LINK_RESULT_FIELDS, TIMER_RESULT_FIELDS,
    ACTIONABLE_ITEM_FIELDS,
    ACTIONABLE_REQUEST_FIELDS,
    ACTIONABLE_REQUEST_TARGET_FIELDS,
    SHIM_PROTOCOL_VERSION,
    SHIM_OPERATION_LOCK_TIMEOUT, SHIM_COMMAND_POLL_MARGIN,
)
from .jsonl_store import JsonlStore
from .admission_outcome import (
    AdmissionOutcome, ApplicationEvidence, SlotLifecycle,
    TransactionJournalError, GenerationTransitionError, operation_error_class,
)
from .reset_outcomes import summarize_reset
from .act_settle import navigation_receipt_is_nonstory
from .action_outcome import DELIVERY_NOT_SENT, DELIVERY_QUEUED, DELIVERY_SENT, DELIVERY_UNKNOWN, load_superseded_result
from .action_surface import (
    CHOICE_CONTENT_LABEL_FIELDS,
    CHOICE_CONTENT_VOLATILE_FIELDS,
    action_request_signature,
    action_screen_signature,
    actionable_request_content_signature,
    actionable_request_signature,
    actionable_request_surface,
    actionable_screen_signature,
    project_presented_actionable_items,
    decision_surface_rows,
    choice_screen_content_signature,
    enabled_button_content,
    enabled_button_content_signature,
    has_new_actionable_button,
    has_new_actionable_choice_button,
    is_interaction_successor,
    line_awaits_click,
    normalize_choice_content_label,
    project_bridge_actionable_items,
    project_choice_content_items,
    request_decision_id,
    drag_request_endpoints,
)
from .overlay import align_row_provenance, passive_rows_delta
from .reset_policy import RESET_FIELDS, RESET_POLICY

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


_ACT_PROCESS_CLOCK_FIELDS = frozenset({
    'last_event_at', 'settle_observed_at', 'settle_observed_first_at',
    'applied_elapsed_at', 'dispatched_at', 'reserved_at',
    'decision_deadline',
})
_DECISION_DEADLINE_UNSET = object()


def _bridge_expiry_deadline(expires):
    """Translate an optional wire epoch exactly once on process admission."""
    if expires is None:
        return None
    now = time.monotonic()
    try:
        if type(expires) in (int, float) and math.isfinite(expires):
            return now + max(0.0, expires - time.time())
    except OverflowError:
        pass  # JSON integers need not fit a clock value.
    return now  # Invalid expiry cannot grant a live decision.


def _act_record_delivery(record):
    """Did this act reach the game? A stored answer wins; older records derive it."""
    if record.get("delivery"):
        return record["delivery"]
    state = record.get("transaction_state")
    if state == "rejected":
        return DELIVERY_NOT_SENT
    if state in ("applied", "settled"):
        return DELIVERY_SENT
    if record.get("dispatched"):
        # Served to the shim's poll; its receipt has not arrived.
        return DELIVERY_UNKNOWN
    return DELIVERY_NOT_SENT if state == "failed" else DELIVERY_QUEUED


def _copy_receipt_error(record, event):
    """A shim receipt's error and its CLI wording travel together."""
    record["error"] = event.get("error") or event.get("message")
    if isinstance(event.get("error_cli"), str) and event.get("error"):
        record["error_cli"] = event["error_cli"]
    else:
        record.pop("error_cli", None)


def _transaction_without_process_clocks(record):
    """Elapsed clocks belong to this process, never to a journal or reply."""
    return {key: value for key, value in record.items() if key not in _ACT_PROCESS_CLOCK_FIELDS}


def _command_replay_signature(command):
    """A nonce's payload identity: the command without its nonce.

    A load keeps its original selector even if the engine later reports
    a different physical slot.
    """
    command = {key: value for key, value in command.items() if key != "nonce"}
    if "args" in command:
        command["args"] = _command_replay_args(command.get("name"), command["args"])
    return json.dumps(command, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def _command_replay_args(name, args):
    from .save_names import load_retry_args
    if name == "load":
        return load_retry_args(args) or args
    return args


class GenerationFence:
    """One frozen generation write and its not-yet-published transition.

    A failed fsync may leave the complete record on disk. Until this exact
    record is synced, neither the old generation nor the new one admits work.
    The slot writer retries it; a successful unrelated write cannot release it.
    """
    def matches_reset(self, request_id, source):
        # A shim occurrence and an unscoped operator reset both lack a
        # client request ID. Only the same source can resume a staged reset.
        return (self.kind == "reset" and self.record.get("reset_request_id") == request_id
                and self.source == source)

    def __init__(self, generation, next_action_id, *, snapshots=(), changes=None,
                 load_event=None, source=None, request_id=None, issued_against=None):
        self.record = dict(reset_generation=generation, next_action_id=next_action_id,
                           terminal_snapshots=copy.deepcopy(snapshots), timestamp=time.time(),
                           reset_request_id=request_id, reset_issued_against=issued_against)
        self.changes = changes
        self.kind = 'reset' if changes is not None else 'load'
        self.load_event = copy.deepcopy(load_event)
        self.source = copy.deepcopy(source)
        self.completion = []
        self.started = time.monotonic()
        self.failed = False
        self.durable = False
        self.state = 'pending_write'
        self.publication_error = None
        self.publication_failures = 0

    def note_result(self, error=None):
        """Storage contention retries indefinitely; publication faults are bounded."""
        if error is None or isinstance(error, Busy) or operation_error_class(error) == 'storage':
            self.publication_error = None
            self.publication_failures = 0
            return
        self.publication_failures += 1
        self.publication_error = type(error).__name__
        if operation_error_class(error) == 'permanent' or self.publication_failures >= 3:
            self.state = 'faulted'
            diagnostic('[bridge] Generation publication failed; bridge restart required (' + self.publication_error + ')')


_UNSUPPORTED_LEGACY_ACTION = (
    "Legacy action delivery only accepts text input. "
    "Use the nonce-bound act command for choices and buttons."
)


# Event types that prove the script is running again after an anomaly: a
# say statement, a menu, an input prompt, or a lifecycle boundary. Scrapes
# (screen_content, screen_text) are deliberately excluded: the exception
# screen itself is scraped, and must not count as progress.
_ANOMALY_RESOLVING_EVENTS = frozenset({
    "dialogue", "narration", "choice_request", "input_request",
    "game_started", "game_resumed", "left_to_title", "gameplay_confirmed",
    "process_exiting", "process_gone",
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

    # Transport envelope of an act command_result — everything else in the
    # event is the shim's resolution metadata and belongs on the record.
    _ACT_RESULT_ENVELOPE_KEYS = frozenset({
        "type", "command", "success", "nonce", "_seq", "timestamp",
        "action_id", "error", "request_fingerprint",
        # The acceptance-time source boundary anchors the client's claim
        # window; the result's own transport position must not replace it.
        "_source_id", "_source_seq", "_source_ts", "_shim_instance", "_source_lane",
        "_applied_source_id", "_applied_source_seq",
        "click_render_floor", "choice_render_floor", "drag_render_floor", "settled_by",
        # Bridge-owned receipt bookkeeping.
        "receipt_position", "late_outcome_confirmed", "retired_reason",
    }) | _ACT_PROCESS_CLOCK_FIELDS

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
    _ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE: float = (
        _ACTION_POST_SETTLE_GRACE
    )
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
    _missing_journal_record_logged: "OrderedDict[tuple[str, str, str], None]" = (
        OrderedDict()
    )
    _missing_journal_record_log_lock = threading.Lock()

    # A tombstone keeps identities, terminal state and the drain boundary.
    _TOMBSTONE_KEYS = frozenset({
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

    @staticmethod
    def _sanitize_act_invocation(value: Any) -> dict[str, Any] | None:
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
        if attempt_kind not in {
            "initial", "transport_retry", "resync_retry",
        }:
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

    @staticmethod
    def _transaction_pending(state: str) -> bool:
        return state in {"acceptance_unknown", "accepted", "applied"}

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

    @staticmethod
    def _touch_transaction_locked(record: dict[str, Any]) -> None:
        record["revision"] = int(record.get("revision", 0) or 0) + 1

    def _retire_act_locked(
        self, record: dict[str, Any], state: str, *, reason: str | None = None,
        error: str | None = None, delivery: str | None = None, **fields: Any,
    ) -> dict[str, Any]:
        """Move an act transaction to a terminal state; the one owner of that move.

        Sets the state, the reason and error when given, and ``delivery``:
        whether the act reached the game. A caller that knows (a shim receipt)
        passes it; otherwise an undispatched act was never sent and a
        dispatched one without a receipt is unknown. Bumps the revision and
        returns the receipt snapshot the caller persists to the transaction
        journal, as before. Admission bookkeeping (the active nonce, the
        settle window) stays with the caller.
        """
        delivery = delivery or (DELIVERY_SENT if state == "settled" else _act_record_delivery(
            dict(record, transaction_state=state)))
        record["transaction_state"] = state
        record["delivery"] = delivery
        if delivery == DELIVERY_NOT_SENT:
            record["execution_applied"] = False  # Never reached the game.
        if reason is not None:
            record["reason"] = reason
        if error is not None:
            record["error"] = error
            record.pop("error_cli", None)  # The bridge's own wording.
        record.update(fields)
        self._touch_transaction_locked(record)
        return dict(record)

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
        state = str(record.get("transaction_state", "accepted"))
        view = {
            key: value for key, value in record.items()
            if key not in _ACT_PROCESS_CLOCK_FIELDS and key not in {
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
                # Internal admission bookkeeping.  These names are NOT the
                # contract: clients (and handlers.py's resolution-copy loop,
                # which promotes every non-bookkeeping key to the act result)
                # read the documented pair below instead.
                "gate_released", "gate_released_by", "gate_released_at",
            }
        }
        view["pending"] = self._transaction_pending(state)
        view["delivery"] = _act_record_delivery(record)
        view["ok"] = state not in {"failed", "rejected"}
        view["success"] = view["ok"]
        if state == "accepted" and record.get("reason") == "shim_result_unconfirmed":
            view.update(ok=False, success=False, outcome_unconfirmed=True,
                        recovery_required=True, retry_safe=False,
                        error="The shim has not confirmed execution. Do not submit another act. "
                              "Recover suspended delivery and wait on this nonce; if the game is unresponsive, "
                              "ask the game owner to stop and relaunch it.")
        if record.get("gate_released"):
            # Documented contract: "this transaction is still applied and
            # pending, AND the bridge will admit another act for this slot."
            # Present only while admission is open — absent means closed, so a
            # caller never has to infer admission from timestamps or from the
            # transaction state alone.
            view["admission_open"] = True
            view["released_by"] = record.get("gate_released_by")
        if deduplicated:
            view["deduplicated"] = True
        return view

    # Story-ish events that a scoped drain must deliver.  Mirrors handle_wait's
    # own base_types: screen_text is Roadwarden/overlay story text and used to
    # vanish from action-scoped waits entirely.
    _ACTION_EVENT_TYPES = frozenset({
        "narration", "dialogue", "say", "scene", "show", "hide",
        "screen_text", "screen_content", "notification", "timed_choice_elapsed", "choice_resolved", "choice_withdrawn", "input_resolved",
        "command_result", "observation_started", "observation_progress",
        "choice_request",
        "input_request", "auto_skipped", "progress_change",
        "stats_update", "inventory_update", "left_to_title", "ending",
        "process_exiting", "process_gone", "gameplay_confirmed",
        # A Start/load screen action can cross a lifecycle boundary before its
        # trailing story settles. These inherit only an ACTIVE action; they
        # are intentionally absent from the post-settle trailing set below,
        # so native load/rollback/start callbacks remain unowned.
        "game_started", "game_resumed",
    })
    # The subset whose arrival with no active action may still be attributed to
    # the JUST-settled action (trailing output), and which extends the
    # settle-quiet window.
    _ACTION_TRAILING_EVENT_TYPES = frozenset({
        "narration", "dialogue", "say", "scene", "show", "hide",
        "screen_text", "screen_content", "notification", "auto_skipped", "progress_change", "stats_update",
        "inventory_update", "gameplay_confirmed",
    })
    # Attributed events that constitute an OBSERVED OUTCOME of an applied act:
    # state the game produced BECAUSE of it.  Two properties matter.
    #
    # * ``command_result`` is deliberately excluded.  It is the shim saying "I
    #   ran your click", not the game saying "and here is what happened" — the
    #   July act-stall saga's phantom ``ok: True`` is exactly the failure an
    #   ack-shaped boundary resurrects.  An act whose only attributed event is
    #   a command_result has produced no evidence of an effect and keeps its
    #   two-tier idle budget, unchanged.
    # * The test is BROAD on purpose, and is NOT the actionable-surface
    #   projection used for cancellation.  Those answer different questions:
    #   cancellation asks "can my queued act still resolve against this
    #   surface?" (so stats and context are rightly excluded), while settle
    #   asks "did anything at all happen because of my act?" — for which a
    #   stats delta under an identically re-rendered menu is a complete answer.
    _ACTION_OUTCOME_EVENT_TYPES = _ACTION_EVENT_TYPES - {
        "command_result", "observation_started", "observation_progress",
    }
    # Core commands that explicitly start a new game-side causal chain.
    # Extension commands are observational unless their result opts in with
    # ``causal_boundary: true``; command names alone cannot tell whether a mod
    # handler merely reports diagnostics or advances story state.
    _SUPERSEDING_COMMANDS = frozenset({
        "advance", "back", "backward", "forward", "load", "next", "quit",
        "replay", "rewind", "rollback", "start", "step", "story_back",
        "story_forward",
    })

    def _mark_settled_locked(self, nonce: str | None, settled_at: float | None = None) -> None:
        """Open (or close) the bounded post-settle attribution window.

        ``settled_at`` is when the act became eligible to settle. A quiet
        settle is noticed lazily (on the next event or read); measuring the
        window from that moment would hand the first unrelated event after an
        idle gap, and those after it, to the old act.
        """
        self._last_settled_action_nonce = nonce
        if nonce is None:
            self._last_settled_at = None
        else:
            now = time.monotonic()
            self._last_settled_at = now if settled_at is None else min(now, settled_at)
        self._post_settle_events = 0

    def _post_settle_attribution_nonce_locked(self) -> str | None:
        """The just-settled action, while its trailing output still belongs to it.

        Bounded in BOTH time and event count.  Without this, story events with
        no active action fell back to the last settled nonce forever: unrelated
        narration was tagged with a stale action_id and served by that
        transaction's scoped drain.
        """
        nonce = self._last_settled_action_nonce
        if nonce is None:
            return None
        if (
            self._post_settle_events >= self._ACTION_POST_SETTLE_MAX_EVENTS
            or self._last_settled_at is None
            or time.monotonic() - self._last_settled_at > self._ACTION_POST_SETTLE_GRACE
        ):
            self._mark_settled_locked(None)
            return None
        self._post_settle_events += 1
        return nonce

    def _dispatch_exit_error_locked(self) -> str | None:
        if self._process_knowledge == "gone":
            return "The game exited before this action could be sent."
        if self._process_knowledge == "exiting":
            return "The game is exiting. This action was cancelled before dispatch."
        return None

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

    def _revoke_released_admission_locked(
        self, record: dict[str, Any],
    ) -> bool:
        """Close a provisional idle gate.  Deliberately cancels nothing.

        An earlier version cancelled queued successors from here, so any attributed
        event did it.  Resumed output IS proof this transaction is alive —
        closing admission again is right — but it is no proof at all that a
        successor's target went away, and narration under a stable menu killed
        still-valid acts.  ``_cancel_stale_queued_acts_locked`` owns that
        decision now, on the actionable surface alone.
        """
        if not record.get("gate_released"):
            return False
        record.pop("gate_released", None)
        record.pop("gate_released_by", None)
        record.pop("gate_released_at", None)
        record["last_event_at"] = time.monotonic()
        self._touch_transaction_locked(record)
        return True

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
                and self._revoke_released_admission_locked(record)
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

    @staticmethod
    def _is_final_act_receipt(event: dict) -> bool:
        """An act's command_result that reports its outcome (not pending)."""
        return (event.get("type") == "command_result" and event.get("command") == "act"
                and type(event.get("success")) is bool and not event.get("execution_pending"))

    @staticmethod
    def _receipt_position(event: dict) -> list | None:
        """A receipt's source position: its shim instance and outbox sequence."""
        source, position = event.get("_shim_instance"), event.get("_source_seq")
        return [source, position] if isinstance(source, str) and type(position) is int else None

    def _act_receipt_mode_locked(self, record, event: dict, *, retired_instance: bool) -> str | None:
        """How an act receipt applies to its transaction: "live", "late" or not at all.

        live: the current instance's receipt for an act of the current
        generation; the act can still settle from what the game shows next.
        late: the act's timeline is gone (a reset or supersession retired it
        as unconfirmed, or a replaced instance sends the receipt), so only a
        final receipt applies and its outcome is final. Both accept a later
        failure that corrects a recorded success (a menu click that opened,
        then failed on return), including an observation that fails while
        the click's frame is still pending. A receipt at a position already
        applied is a repeat and changes nothing.
        """
        if (record is None or not record.get("dispatched")
                or event.get("type") != "command_result" or event.get("command") != "act"):
            return None
        position = self._receipt_position(event)
        prior = record.get("receipt_position")
        if (position is not None and isinstance(prior, list) and len(prior) == 2
                and type(prior[1]) is int and prior[0] == position[0] and position[1] <= prior[1]):
            return None
        state = record.get("transaction_state")
        correction = (event.get("success") is False and state in ("applied", "settled")
                      and event.get("nonce") == record.get("action_nonce")
                      and not (state == "settled" and event.get("observation_unconfirmed") is True
                               and record.get("click_render_pending") is not True))
        current = (not retired_instance
                   and int(record.get("reset_generation", -1)) == self.reset_generation)
        if current and (state == "accepted" or correction):
            return "live"
        if not self._is_final_act_receipt(event):
            return None
        if state == "failed" and record.get("outcome_unconfirmed"):
            return "late"
        if (state == "failed" and record.get("observation_reason") == "timeline_retired"
                and event.get("success") is False):
            # The bridge failed the act's observation when its timeline was
            # retired; the shim's own report of that observation refines it.
            return "late"
        if retired_instance and (state == "accepted" or correction):
            return "late"
        return None

    def _apply_act_receipt_locked(self, record: dict, event: dict, *, late: bool) -> dict:
        """Apply an admitted act receipt to its transaction; return its snapshot.

        One rule for the current instance and a replaced one. A late receipt
        only differs in what its timeline can no longer give: no later frame
        can settle it, so a success settles at once, and it carries the late
        markers (late_outcome_confirmed, retired_reason).
        """
        nonce = event.get("nonce")
        position = self._receipt_position(event)
        if position is not None:
            record["receipt_position"] = position
        self.pending_commands[:] = [
            queued for queued in self.pending_commands
            if not (queued.get("nonce") == nonce and queued.get("name") == "act")
        ]
        if record.get("reason") == "shim_result_unconfirmed":
            record.pop("reason", None)
        # The shim's own receipt: the act reached the game, even
        # when the shim reports that it did not execute.
        record["delivery"] = DELIVERY_SENT
        if late:
            return self._apply_late_act_receipt_locked(record, event)
        source_id, source_seq = event.get("_source_id"), event.get("_source_seq")
        if record.get("operation") == "drag":
            self._apply_drag_result_locked(record, event)
        elif event.get("success") is False:
            record["execution_pending"] = False
            self._copy_failed_receipt_fields(record, event)
            if self._active_action_nonce == nonce:
                self._active_action_nonce = None
            self._retire_act_locked(record, "failed", delivery=DELIVERY_SENT,
                reason=event.get("reason") or None)
        else:
            had_pending_receipt = bool(record.get("execution_pending"))
            record["transaction_state"] = "accepted" if event.get("execution_pending") else "applied"
            if not event.get("execution_pending") and record.get("execution_pending"):
                if any(e.get("type") in self._ACTION_OUTCOME_EVENT_TYPES
                       for e in record.get("events", [])):
                    record["settle_observed"] = True
                    record["settle_observed_by"] = "execution_completed_after_output"
                    record["settle_observed_at"] = record["settle_observed_first_at"] = time.monotonic()
            if (event.get("navigation_entered") is True
                    and record["transaction_state"] == "applied"
                    and (not record.get("settle_observed")
                         or record.get("settle_observed_by") == "attributed_state_change")):
                # The shim sends this receipt only once the entered
                # menu is showing, so it is the boundary itself.
                # The menu's first frame may reach the bridge
                # before or after it; either order settles.
                record["settle_observed"] = True
                record["settle_observed_by"] = "navigation_entered"
                record["settle_observed_at"] = time.monotonic()
                record.setdefault("settle_observed_first_at", record["settle_observed_at"])
            # Spec criterion 8: the applied event adds the ACTUAL
            # resolution.  Copy every payload key the shim reported
            # (resolved_as, interaction_type, wait_after_action,
            # label, screen, index, plus anything a mod adds)
            # rather than a whitelist that silently drops the
            # fields post-act routing needs.
            for key, value in event.items():
                if key in self._ACT_RESULT_ENVELOPE_KEYS:
                    continue
                record[key] = value
            if event.get("external_link_returned") and event.get("opened") is False:
                record["settled_by"] = "external_link_returned"
                self._settle_transaction_locked(record)
            self._retire_request_ended_by_story_entry_locked(
                record, event)
            if record["transaction_state"] == "applied" and had_pending_receipt:
                # The act announced itself (execution_pending) and
                # then ran after a highlight delay. The outbox is
                # ordered, so screen changes seen during that
                # delay (a HUD tick) are the baseline, not the
                # outcome.
                record["initial_screen_signature"] = self._action_screen_signature(
                    self.current_game_state)
                record["initial_screen_choice_content_signature"] = (
                    self._choice_screen_content_signature(self.current_game_state))
                record["initial_button_content_signature"] = (
                    enabled_button_content_signature(self.current_game_state))
                record["initial_interaction_serial"] = (
                    self.current_game_state or {}).get("interaction_serial")
                if (source_id == event.get("_shim_instance") == self._shim_transport.instance
                        and event.get("_source_lane") == "story"
                        and type(source_seq) is int
                        and event.get("timeline_serial") == self._shim_timeline_serial):
                    if event.get("click_executed") is True:
                        record["click_render_floor"] = (source_id, source_seq, self._shim_timeline_serial)
                    elif record.get("resolved_as") == "choice":
                        record["choice_render_floor"] = (source_id, source_seq, self._shim_timeline_serial)
            elif (record["transaction_state"] == "applied"
                  and self._active_action_nonce == nonce):
                # No announced delay: a successor REQUEST already
                # present (a lost receipt replayed after the
                # outcome) is this act's outcome. Check it now,
                # since it will not arrive again. A changed screen
                # alone is not enough here: a HUD re-render can
                # differ from the acceptance baseline too.
                self._observe_transaction_settle_locked(
                    pending=self.pending_request)
        if (record.get("transaction_state") in {"applied", "settled"}
                and isinstance(source_id, str) and type(source_seq) is int):
            record["_applied_source_id"], record["_applied_source_seq"] = source_id, source_seq
        record["applied_at"] = time.time()
        record["applied_elapsed_at"] = time.monotonic()
        self._touch_transaction_locked(record)
        return dict(record)

    def _apply_late_act_receipt_locked(self, record: dict, event: dict) -> dict:
        """A final receipt whose timeline is gone: its outcome is final."""
        if record.get("transaction_state") == "accepted" and self._active_action_nonce == event.get("nonce"):
            # Still open (its instance was replaced before a reset): nothing
            # can settle it any more. An already retired act's admission
            # bookkeeping stays as its retirement left it.
            self._active_action_nonce = None
        # Correct the outcome without reopening drained history (including
        # disk spills).
        event["action_id"] = record["action_id"]
        if not record.get("compacted"):
            record.setdefault("events", []).append(dict(event))
        # A second late receipt keeps the reason the first one retired.
        record.setdefault("retired_reason", record.get("reason"))
        record["execution_pending"] = False
        for key, value in event.items():
            if key not in self._ACT_RESULT_ENVELOPE_KEYS:
                record[key] = value
        record["success"] = event["success"]
        if event["success"]:
            record.pop("error", None)
            record.pop("error_cli", None)
        else:
            _copy_receipt_error(record, event)
        # The shim can itself report an uncertain outcome (a click that may
        # have taken effect, or a failed click whose hover already ran): that
        # receipt keeps the act unconfirmed, as action_outcome reads it.
        uncertain = (event.get("outcome_unconfirmed") is True
                     or (event["success"] is False and event.get("mutation_may_have_applied") is True))
        record["outcome_unconfirmed"] = uncertain
        self._retire_act_locked(
            record, "settled" if event["success"] else "failed",
            reason=event.get("reason") or "outcome_confirmed_after_supersession",
            delivery=DELIVERY_SENT, applied_at=time.time(), applied_elapsed_at=time.monotonic())
        if record.get("operation") == "drag" and event["success"]:
            # A late release cannot prove a render in a retired timeline.
            self._fail_drag_observation_locked(record, "timeline_retired")
        elif event["success"] and self._click_render_unconfirmed(record):
            # The click ran, but no frame of a retired timeline can show its
            # result (the live bridge fails it the same way when none comes).
            self._fail_click_observation_locked(record, "timeline_retired")
        record["late_outcome_confirmed"] = not (uncertain or record.get("observation_unconfirmed") is True)
        return dict(record)

    _FAILED_RECEIPT_FIELDS = ("binding_validation", "binding_counts", "target_hovered", "click_executed",
                              "execution_applied", "observation_unconfirmed", "retry_safe",
                              "outcome_unconfirmed", "mutation_may_have_applied",
                              "click_render_pending", "observation_reason",
                              *ADJUSTMENT_RESULT_FIELDS, *TIMER_RESULT_FIELDS)

    @classmethod
    def _copy_failed_receipt_fields(cls, record: dict, event: dict) -> None:
        for key in cls._FAILED_RECEIPT_FIELDS:
            if key in event:
                record[key] = event[key]
        _copy_receipt_error(record, event)

    def _record_transaction_event_locked(
        self, event: dict[str, Any], *, receipt_mode: Any = False,
    ) -> tuple[str | None, bool]:
        event_type = event.get("type")
        if event_type not in self._ACTION_EVENT_TYPES or event.get("late_delivery"):
            # A late row happened before the current action, not because of it.
            return None, False
        if event_type == "screen_content" and not event.get(
            "passive_overlay_snapshot"
        ):
            return None, False
        if event_type == "command_result":
            # Only the shim result for the transactional act belongs to this
            # transaction. Results from later commands carry their own nonce
            # and must not refresh the active act's attribution window.
            if event.get("command") != "act":
                return None, False
            nonce = event.get("nonce")
        else:
            nonce = self._active_action_nonce
            if nonce is None and event_type in self._ACTION_TRAILING_EVENT_TYPES:
                nonce = self._post_settle_attribution_nonce_locked()
        record = self._act_transactions.get(nonce or "")
        if not record or record.get("transaction_state") in {"failed", "rejected"}:
            return None, False
        receipt = event_type == "command_result" and event.get("command") == "act"
        if receipt and not record.get("dispatched"):
            event["ignored_reason"] = "act_not_dispatched"
            return None, False
        if receipt_mode is False:
            receipt_mode = (self._act_receipt_mode_locked(record, event, retired_instance=False)
                            if receipt else None)
        if receipt and receipt_mode != "live":
            # The one receipt rule decides; a row it would not apply is not
            # the transaction's either.
            event["ignored_reason"] = "act_result_already_recorded"
            return None, False
        if record.get("compacted"):
            return None, False
        if (
            not receipt
            and record.get("transaction_state") == "settled"
            and nonce != self._last_settled_action_nonce
        ):
            return None, False
        event["action_id"] = record["action_id"]
        events = record.setdefault("events", [])
        events.append(dict(event))
        # The idle release was provisional and this event disproves it, so
        # admission closes again.  It does NOT cancel a queued successor:
        # story resuming says nothing about whether the successor's TARGET
        # survived.  If the actionable surface really moved, the caller's own
        # surface-delta check cancels it a few lines later.
        gate_revoked = self._revoke_released_admission_locked(record)
        # The applied-idle TTL's clock, shared by BOTH expiry tiers.  Any event
        # attributed to this transaction is proof of life and resets it, so a
        # long story cannot be force-settled while it is still playing,
        # whatever the shim heartbeat says (see _ACTION_APPLIED_IDLE_TTL).
        record["last_event_at"] = time.monotonic()
        if event_type in self._ACTION_OUTCOME_EVENT_TYPES:
            if (
                not record.get("settle_observed")
                and record.get("transaction_state") == "applied"
                and record.get("operation") != "drag"
            ):
                # THE OUTCOME BOUNDARY.  Until this existed, the only boundaries
                # were a NEW pending request id and a DIFFERING screen signature
                # — neither of which a menu toggle produces, because it
                # re-renders the identical surface under the same request.  The
                # live overnight Roadwarden session wedged on exactly that: an
                # act that reported "Food: hungry -> full" via an attributed
                # stats_update sat applied-and-unreleased for the full 120 s
                # live-shim tier, rejecting every follow-up act with
                # ``action_in_flight`` (34 of them in 2,073 acts).  Requiring
                # ``applied`` keeps this strictly POST-outcome: output that
                # arrives before the shim has acknowledged running the command
                # cannot be that command's effect.
                record["settle_observed"] = True
                record["settle_observed_by"] = "attributed_state_change"
                record.setdefault("settle_observed_first_at", time.monotonic())
            if record.get("settle_observed"):
                # The settle GRACE clock, not the settle itself: every further
                # attributed state event pushes the boundary out again, so a
                # story still landing can never be cut short by the act that
                # started it.  This discipline is applied to
                # every state-bearing type rather than a narration subset —
                # a stats/inventory burst is proof of life just as much as a
                # spoken line.
                record["settle_observed_at"] = time.monotonic()
        return str(nonce), gate_revoked

    def _supersede_active_transaction_for_command_locked(
        self, event: dict[str, Any],
    ) -> dict[str, Any] | None:
        """End prior-act attribution before another command's effects land.

        The shim reports a queued Back/rewind/load/custom command before the
        resulting show/hide/stats events. Merely leaving that command_result
        unscoped is insufficient: while ``_active_action_nonce`` remains set,
        those later effects are still assigned to the older act and can close
        its admission gate indefinitely. A successful state-changing command
        establishes a new causal boundary. Failed and observational commands
        do not, because no new game-side effects are expected from them.
        """
        if (
            event.get("type") != "command_result"
            or event.get("command") in (None, "act")
            or event.get("success") is not True
            or (
                event.get("command") not in self._SUPERSEDING_COMMANDS
                and event.get("causal_boundary") is not True
            )
        ):
            return None
        record = self._act_transactions.get(self._active_action_nonce or "")
        if record is None or record.get("transaction_state") != "applied":
            # The opportunistic quiet-finalizer runs before this method and
            # may already have moved the act into its trailing attribution
            # window. The new command is still an explicit causal break.
            self._mark_settled_locked(None)
            return None
        record["settled_by"] = "superseded_by_command"
        record["superseding_command"] = str(event.get("command"))
        self._settle_transaction_locked(record)
        # This is an explicit causal break, not a normal story boundary. The
        # bounded trailing window opened by _settle_transaction_locked would
        # otherwise attribute the new command's first show/hide event back to
        # the old act and recreate the bug one branch later.
        self._mark_settled_locked(None)
        return dict(record)

    def _observe_transaction_settle_locked(
        self, *, pending: dict | None = None, ended: bool = False,
        screen: dict | None = None,
    ) -> dict[str, Any] | None:
        nonce = self._active_action_nonce
        record = self._act_transactions.get(nonce or "")
        if not record:
            return None
        if record.get("operation") == "drag":
            # Neither a movement frame, a HUD update nor removal of the owner
            # establishes native release. Only the nonce-owned terminal frame
            # below can settle this operation.
            return None
        if not ended and record.get("transaction_state") != "applied":
            # Before the shim confirms it ran the act (the highlight delay,
            # or before any receipt), a new request id or a HUD re-render is
            # not this act's outcome. Settling on it returned the pre-click
            # screen and reopened admission early.
            return None
        render_floor = record.get("click_render_floor") or record.get("choice_render_floor")
        if screen is not None and render_floor is not None:
            source, sequence, timeline = render_floor
            if (screen.get("_source_id") != source
                    or screen.get("_source_lane") != "story"
                    or screen.get("timeline_serial") != timeline
                    or type(screen.get("_source_seq")) is not int
                    or screen["_source_seq"] <= sequence):
                return None  # A late pre-click scrape is not an outcome.
        self._withdraw_held_line_settle_locked(record, screen)
        # An automatic frame is transient even when it opens a modal,
        # advances the interaction serial or returns from a custom screen.
        if not ended and not pending and (screen or {}).get("_auto_advancing"):
            return None
        pending_id = (pending or {}).get("id")
        pending_boundary = bool(
            pending_id
            and pending_id != record.get("initial_request_id")
        )
        screen_boundary = bool(
            screen is not None
            and self._action_screen_signature(screen)
            != record.get("initial_screen_signature")
        )
        # Resolving a Ren'Py choice necessarily removes its old menu before
        # the following dialogue and successor menu render. That transient
        # screen difference is not an end-of-act boundary: treating it as one
        # applies the short structural grace and can settle/compact the
        # transaction before the successor choice_request arrives. Screen
        # controls still use screen changes as their authoritative boundary.
        interaction_type = record.get("interaction_type")
        choice_resolution = (
            interaction_type == "choice"
            if interaction_type
            else record.get("resolved_as") == "choice"
        )
        custom_screen_choice = bool(
            choice_resolution
            and record.get("resolved_as") == "button"
        )
        rendered_successor = bool(
            choice_resolution and screen is not None and render_floor is not None
            and self.pending_request and self.pending_request.get("type") == "choice_request"
            and self.pending_request.get("id")
            and self.pending_request["id"] != record.get("initial_request_id")
            and screen.get("choice_request_id") == self.pending_request["id"]
        )
        if rendered_successor:
            # Equal text is normal in looping question menus. The occurrence
            # plus its owned frame after execution proves a fresh decision;
            # a reissued request alone still goes through the content guard.
            pending = self.pending_request
            pending_boundary = True
            record["settled_by"] = "choice_request_successor"
        if choice_resolution and pending_boundary and not rendered_successor:
            # Ren'Py may register the consumed menu again while executing the
            # selected branch. Its request id is new, but its controls still
            # describe the decision this act already answered. Treating that
            # transient registration as the successor boundary returns the
            # old menu beside new story text and makes the caller's next
            # numeric act stale. Identity still matters for admission; here,
            # at settlement, actionable content tells us whether the game has
            # actually reached a new decision.
            pending_content = self._actionable_request_content_signature(
                pending
            )
            if (
                pending_content
                and pending_content
                == record.get("initial_request_content_signature")
            ):
                pending_boundary = False
        if choice_resolution and not (pending_boundary or ended):
            # A custom call-screen Return is classified as a choice by the
            # interaction, but resolves as a button and has no Ren'Py pending
            # request. Its distinct actionable successor screen is therefore
            # the structural boundary. Keep ignoring the transient blank
            # frame that ordinary and custom choices both pass through.
            initial_choice_content = record.get(
                "initial_screen_choice_content_signature")
            choice_content = self._choice_screen_content_signature(screen)
            # Return() also closes ordinary dialogs. Its successor can be a
            # minigame with plain buttons, not another story-choice menu.
            # Preserve unset annotations: ordinary dialogs often have none.
            # Both unknown and explicitly non-story Returns need a genuinely
            # new actionable row in the ordered post-click frame. Merely
            # removing old choices to expose persistent HUD is not evidence.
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
                and has_new_actionable_button(screen,
                    record.get("initial_button_content_signature"))
            )
            completed_story_choice = bool(
                not ui_return
                and custom_screen_choice
                and screen_boundary
                and initial_choice_content
                and choice_content
                and choice_content != initial_choice_content
            )
            # A native menu may return to an adapter-classified map instead
            # or a title instead of another request. Both need an actionable
            # frame ordered after the execution receipt.
            completed_native_choice = bool(
                record.get("resolved_as") == "choice"
                and screen_boundary
                # A native pick that ran reports click_executed. Both
                # receipt shapes have passed the same ordering fence above.
                and render_floor is not None
                # A drawn title is itself the next decision, even if all
                # its buttons are navigation. A bare menu tag is not proof.
                and ((screen.get("title_showing") is True
                      and not self.pending_request
                      and any(row["screen"] != "quick_menu" and row["type"] != "info"
                              for row in enabled_button_content(screen)))
                     or has_new_actionable_choice_button(screen,
                         record.get("initial_screen_signature"),
                         record.get("initial_request_signature")))
            )
            if completed_native_choice:
                record["settled_by"] = "native_choice_screen_successor"
            if not (completed_ui_return or completed_story_choice or completed_native_choice):
                screen_boundary = False
        if (not (pending_boundary or ended)
                and (not screen_boundary or not record.get("settled_by"))
                and record.get("click_render_floor") is not None
                and is_interaction_successor(record.get("initial_interaction_serial"), screen)):
            # The click's ordered frame is a new interaction awaiting screens:
            # the click ended the interaction it answered. Named even when the
            # screen also changed (new text, same controls): the host takes
            # it as the act's successor decision.
            screen_boundary = True
            record["settled_by"] = "interaction_successor"
        if (not (pending_boundary or screen_boundary or ended)
                and self._held_line_successor(record, screen)):
            # Owner decision: a delivered line the game now waits
            # on IS the act's successor; a player reads it and clicks.
            screen_boundary = True
            record["settled_by"] = "held_line_successor"
        if not (pending_boundary or screen_boundary or ended):
            return None
        record.pop("held_line_frame", None)
        if record.get("settled_by") == "held_line_successor":
            record["held_line_frame"] = (screen.get("interaction_serial"), screen.get("_source_seq"))
        if (
            not record.get("settle_observed")
            or record.get("settle_observed_by") == "attributed_state_change"
        ):
            # Structural evidence is authoritative. A choice/input request is
            # first recorded as an attributed event, so it may have installed
            # the weaker inferred marker a few lines earlier; replace that
            # marker here so new requests/screens/endings retain the short
            # structural grace.
            record["settle_observed"] = True
            record["settle_observed_at"] = time.monotonic()
            # The admission hold's anchor is the FIRST outcome this act was
            # seen to produce, whichever kind of evidence supplied it.  An
            # upgrade from the inferred marker to a structural one shortens
            # the grace; it does not restart the clock.
            record.setdefault(
                "settle_observed_first_at", record["settle_observed_at"])
            record.pop("settle_observed_by", None)
        if pending is not None:
            record["settled_pending"] = dict(pending)
        if screen is not None:
            record["settled_screen"] = dict(screen)
        if ended:
            record["ended"] = True
        self._touch_transaction_locked(record)
        return record

    def _withdraw_held_line_settle_locked(
        self, record: dict[str, Any] | None, screen: dict | None,
    ) -> None:
        """A later frame shows the game left the held line by itself.

        Any newer frame of the act counts, with or without controls: a later
        interaction that is not itself a held line (a game timer the shim did
        not see ended the line, say) proves the game was not waiting on it.
        The act goes on to its next boundary under the inferred grace, as
        before the line. Agent cost: such an act returns at that boundary.
        """
        frame = (record or {}).get("held_line_frame")
        if (frame is None or not isinstance(screen, dict)
                or record.get("settled_by") != "held_line_successor"
                or record.get("transaction_state") != "applied"
                or screen.get("interaction_serial") == frame[0]
                or type(screen.get("_source_seq")) is not int or type(frame[1]) is not int
                or screen["_source_seq"] <= frame[1]
                or screen.get("_source_id") != (record.get("settled_screen") or {}).get("_source_id")
                or self._held_line_successor(record, screen)):
            return
        for key in ("settled_by", "settled_screen", "held_line_frame"):
            record.pop(key, None)
        record["settle_observed_by"] = "attributed_state_change"
        record["settle_observed_at"] = time.monotonic()

    @staticmethod
    def _held_line_successor(record: dict[str, Any], screen: dict | None) -> bool:
        """The act's ordered frame is a new interaction holding a line it said.

        Only when neither auto-advance nor the player's native AFM plays the
        line, no pause reason holds it, and the shim reports the drawn line or
        untimed pause ends only on a click (line_awaits_click): the game then
        waits for a click there. Otherwise it moves by itself ({nw}, {w=N}, a
        timed pause, a drawn game timer, a menu's frame), and the
        inferred-choice grace still covers the branch.
        """
        if not isinstance(screen, dict):
            return False
        if (not line_awaits_click(screen.get("playback_status"))
                or screen.get("_auto_advancing")):
            return False
        serial, initial = screen.get("interaction_serial"), record.get("initial_interaction_serial")
        if type(serial) is not int or type(initial) is not int or serial == initial:
            return False
        if screen.get("awaited_screens") or screen.get("choice_request_id"):
            return False
        lines = [event.get("_source_seq") for event in record.get("events") or ()
                 if event.get("type") in ("narration", "dialogue", "say", "nvl")
                 and type(event.get("_source_seq")) is int]
        return bool(lines) and type(screen.get("_source_seq")) is int and screen["_source_seq"] > max(lines)

    def _transaction_settle_grace(self, record: dict[str, Any]) -> float:
        """How much quiet this record's observed boundary needs to settle."""
        if record.get("settle_observed_by") != "attributed_state_change":
            # A native ChoiceReturn can draw as a button before the menu
            # publishes its prompt and owns the numbers. Give that preview
            # up to four seconds, ending immediately on the request. Custom
            # topic buttons keep their usual short settle.
            if (record.get("settled_by") == "native_choice_screen_successor"
                    and not record.get("settled_pending") and not record.get("ended")
                    and any(row.get("source") == "button" and row.get("type") == "choice"
                            and "ChoiceReturn" in (row.get("action_names") or ())
                            for row in (record.get("settled_screen") or {}).get("interactions") or ()
                            if isinstance(row, dict))):
                return 4.0
            return self._ACTION_SETTLE_GRACE
        interaction_type = record.get("interaction_type")
        choice_resolution = (
            interaction_type == "choice"
            if interaction_type
            else record.get("resolved_as") == "choice"
        )
        if choice_resolution:
            return self._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE
        return self._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE

    def _admission_hold_expiry_locked(
        self, record: dict[str, Any],
    ) -> float | None:
        """When an applied record stops holding the one-act-in-flight gate.

        ``None`` means "indefinitely, for now": the act's own outcome has
        never been observed, so anything that arrives next may BE that
        outcome, and a successor dispatched here would steal it.  Only the
        idle tiers may step over that record.

        Once an outcome HAS been observed, the hold is the trailing-attribution
        window for that kind of evidence (the same grace the settle path uses)
        measured from the FIRST observation — never refreshed by the rows that
        follow it.  That distinction is the whole fix: ``settle_observed_at``
        is deliberately pushed forward by every attributed row so a burst can
        never be settled mid-playback, and reusing it for admission turned
        "protect five seconds of delayed output" into "hold admission for the
        whole story".  A test run measured that as an `action_in_flight`
        rejection issued to an act whose blocker had applied ~45 s earlier and
        was merely still narrating; it is the long-story form of an earlier
        Roadwarden wedge (34 rejections in 2,073 acts under an identically
        re-rendered menu).

        After the grace has run from the first outcome, output that is STILL
        arriving is not delayed output — it is continuous output, and the
        bridge already has a rule for that: it belongs to this transaction
        until the successor is DISPATCHED (``consume_command`` settles the
        prior as ``superseded_by_next_act`` at that instant), which is strictly
        later than admission.  Nothing is dropped either way: the record keeps
        its events, its scoped drain stays replayable by nonce, and the same
        rows remain on the ordinary lane.
        """
        if not record.get("settle_observed"):
            return None
        observed_first_at = record.get("settle_observed_first_at")
        if not isinstance(observed_first_at, (int, float)):
            observed_first_at = record.get("settle_observed_at")
        if not isinstance(observed_first_at, (int, float)):
            return None
        return float(observed_first_at) + self._transaction_settle_grace(record)

    def _transaction_holds_admission_locked(
        self, record: dict[str, Any],
    ) -> bool:
        """Does *record* still occupy the one-act-in-flight gate?

        Three tiers, narrowest first:

        * ``accepted`` — the click has NOT run.  A second act here is a
          genuine double-act: two clicks queued against one rendered menu,
          the first of which consumes it.  Always blocks.
        * ``applied`` with no observed outcome — the click ran but produced
          nothing yet.  Blocks until an idle tier releases it.
        * ``applied`` with an observed outcome — blocks only for the
          trailing-attribution grace after the FIRST observation.  See
          ``_admission_hold_expiry_locked``.
        """
        state = record.get("transaction_state")
        if state == "accepted":
            return True
        if state != "applied":
            return False
        if record.get("gate_released"):
            return False
        hold_until = self._admission_hold_expiry_locked(record)
        if hold_until is None:
            return True
        return time.monotonic() < hold_until

    @staticmethod
    def _click_render_unconfirmed(record: dict) -> bool:
        """A button click ran and its rendered result is still unobserved.

        Only a frame after the click can confirm it; once its timeline ends
        (timeout, retired instance, reset, slot free) the click is
        unconfirmed, never applied.
        """
        return (record.get("click_render_pending") is True
                and record.get("click_executed") is True
                and record.get("resolved_as") == "button"
                and record.get("interaction_type") != "choice"
                and record.get("story_entry") is not True
                and not record.get("settle_observed"))

    @staticmethod
    def _click_render_failure(record: dict, reason: str) -> dict:
        """The fields that end an unobserved click's observation."""
        if record.get("operation") == "adjust":
            record.update(readback_status="unavailable", readback_reason=reason)
            record.pop("observed_value", None)
        return dict(
            reason="click_render_unconfirmed",
            error="The click ran, but its result was not observed directly. Do not repeat "
                  "it; read the story that follows.",
            execution_pending=False, click_render_pending=False, click_executed=True,
            execution_applied=True, observation_unconfirmed=True, retry_safe=False,
            observation_reason=reason)

    def _fail_click_observation_locked(self, record: dict, reason: str) -> None:
        if self._active_action_nonce == record.get("action_nonce"):
            self._active_action_nonce = None
        fields = self._click_render_failure(record, reason)
        self._retire_act_locked(record, "failed", delivery=DELIVERY_SENT, **fields)

    def _fail_drag_observation_locked(self, record: dict, reason: str) -> None:
        record.pop("final_position", None)
        record.pop("click_executed", None)
        if self._active_action_nonce == record.get("action_nonce"):
            self._active_action_nonce = None
        self._retire_act_locked(record, "failed", delivery=DELIVERY_SENT,
            reason="drag_render_unconfirmed",
            error="The drag result could not be confirmed. Read state before acting again; do not repeat this gesture.",
            execution_pending=False, drag_render_pending=False, observation_unconfirmed=True,
            retry_safe=False, outcome="observation_unconfirmed",
            observation_reason=reason, readback_status="unavailable", readback_reason=reason)

    def _drag_receipt_matches_locked(self, record: dict, event: dict) -> bool:
        if (event.get("operation") != "drag" or event.get("resolved_as") != "input"
                or event.get("interaction_type") != "drag" or drag_result_error(event)):
            return False
        if any(event.get(key) != record.get(key) for key in ("source_control_id", "target_control_id")):
            return False
        phase, previous = event.get("drag_phase"), record.get("drag_phase", "admitted")
        if phase not in DRAG_PHASES or DRAG_PHASES.index(phase) < DRAG_PHASES.index(previous):
            return False
        if any(record.get(key) is True and event.get(key) is False for key in (
                "input_started", "press_delivered", "movement_observed", "release_delivered",
                "execution_applied", "gesture_completed")):
            return False
        if ("initial_position" in record and "initial_position" in event
                and record["initial_position"] != event["initial_position"]):
            return False
        previous_callbacks = record.get("callback_observations") or []
        if "callback_observations" in event and event["callback_observations"][:len(previous_callbacks)] != previous_callbacks:
            return False
        return True

    def _apply_drag_result_locked(self, record: dict, event: dict) -> None:
        # Admission fixed both endpoint IDs. The guard above checked them;
        # receipts cannot replace requested identity or receipt provenance.
        for key in (*DRAG_RESULT_FIELDS, *EXTERNAL_LINK_RESULT_FIELDS, "execution_pending",
                    "outcome_unconfirmed", "observation_unconfirmed", "reason", "error"):
            if key in event:
                record[key] = copy.deepcopy(event[key])
        record.pop("click_executed", None)
        record.update(resolved_as="input", interaction_type="drag", retry_safe=False)
        if event.get("success") is False:
            if self._active_action_nonce == record.get("action_nonce"):
                self._active_action_nonce = None
            # A refusal is retry safe only if the shim proved no input/effect.
            _copy_receipt_error(record, event)
            self._retire_act_locked(record, "failed", delivery=DELIVERY_SENT,
                execution_pending=False, drag_render_pending=False,
                retry_safe=event.get("retry_safe") is True)
            return
        if event.get("execution_pending"):
            record["transaction_state"] = "accepted"
        else:
            record.update(transaction_state="applied", execution_pending=False,
                drag_render_pending=True, applied_at=time.time(), applied_elapsed_at=time.monotonic())
            # Completion authority begins at this terminal receipt, never at
            # admission, a posted phase or a partial native acknowledgment.
            record["drag_render_floor"] = (event["_source_id"], event["_source_seq"], event["timeline_serial"])
            for key in ("settle_observed", "settle_observed_at", "settle_observed_by", "settle_observed_first_at"):
                record.pop(key, None)
        self._touch_transaction_locked(record)

    def _finalize_transaction_if_quiet_locked(
        self, record: dict[str, Any],
    ) -> bool:
        """Settle at a boundary, or release admission after idle uncertainty.

        Two independent releases, and both are needed:

        * **Observed boundary** — a new request, a differing screen, a game
          end, or (since the toggle fix) any attributed state-bearing event
          after apply marked ``settle_observed``. Structural boundaries settle
          after ``_ACTION_SETTLE_GRACE`` of quiet. An inferred attributed-
          output boundary waits for the full post-settle attribution window,
          preventing a successor from stealing delayed output. The boundary
          only SUPPLIES evidence where an identical re-render produced none.
        * **Idle gate release, two tiers** — no boundary was ever observed and nothing
          has been attributed to the transaction for a while.  How long "a
          while" is depends on the shim's command-poll heartbeat, which
          MULTIPLIES the budget rather than vetoing expiry:

          - stale or absent heartbeat (a dead or never-started game): release
            after ``_ACTION_APPLIED_IDLE_TTL``, ``gate_released_by:
            "abandoned_shim"``;
          - live heartbeat (something is still polling, so a quiet cutscene or
            user-paced screen is plausible): expire after
            ``_ACTION_APPLIED_IDLE_TTL * _ACTION_LIVE_SHIM_IDLE_MULTIPLIER``,
            ``gate_released_by: "idle_ttl_live_shim"``.

          A live heartbeat must not be a hard conjunct: the shim stamps it from
          its BACKGROUND POLL thread, which survives a hung Ren'Py main loop,
          and an act that re-renders an identical surface produces neither a
          new pending request nor a differing screen — so "wait for the
          heartbeat to die" is a wedge that never resolves while the process
          lives.  Elapsed time since *apply* remains no evidence at all: a
          live story resets the clock on every line and is never truncated.
          Either tier releases admission for another act but leaves the
          transaction applied/pending. Resumed output revokes the release;
          dispatching a newly accepted act settles the old record as
          ``superseded_after_idle`` before activating the new nonce.

        """
        if record.get("transaction_state") != "applied":
            return False
        now = time.monotonic()
        if record.get("operation") == "drag" and not record.get("settle_observed"):
            if now - float(record.get("applied_elapsed_at", now)) >= self._CLICK_RENDER_OBSERVATION_TIMEOUT:
                self._fail_drag_observation_locked(record, "render_observation_timeout")
                return True
            return False
        if (self._click_render_unconfirmed(record)
                and record.get("click_render_floor") is not None
                and now - float(record.get("applied_elapsed_at", now)) >= self._CLICK_RENDER_OBSERVATION_TIMEOUT):
            self._fail_click_observation_locked(record, "render_observation_timeout")
            return True
        if record.get("settle_observed"):
            observed_at = float(record.get("settle_observed_at", now))
            grace = self._transaction_settle_grace(record)
            if now - observed_at < grace:
                return False
            self._settle_transaction_locked(record, settled_at=observed_at + grace)
            return True
        elif record.get("gate_released"):
            # Admission and completion are deliberately separate. Continued
            # silence cannot establish a story boundary.
            return False
        return self._release_idle_admission_locked(record, now)

    def _shim_heartbeat_alive_locked(self, now: float) -> bool:
        """Whether the shim's command poll was seen within the base idle TTL.

        Never polled (``None``) is the MOST abandoned state, not an exemption.
        A poll at elapsed origin zero is a real heartbeat.
        """
        shim_seen_at = self._last_shim_command_poll_at
        return (
            shim_seen_at is not None
            and now - shim_seen_at < self._ACTION_APPLIED_IDLE_TTL
        )

    def _release_idle_admission_locked(
        self, record: dict[str, Any], now: float,
    ) -> bool:
        """Open the admission gate for a record whose settle was never seen."""
        idle_since = float(record.get("last_event_at", record.get("applied_elapsed_at", now)))
        idle_for = now - idle_since
        if idle_for < self._ACTION_APPLIED_IDLE_TTL:
            return False
        if self._shim_heartbeat_alive_locked(now):
            if idle_for < (
                self._ACTION_APPLIED_IDLE_TTL
                * self._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
            ):
                return False
            record["gate_released_by"] = "idle_ttl_live_shim"
        else:
            record["gate_released_by"] = "abandoned_shim"
        record["gate_released"] = True
        record["gate_released_at"] = time.time()
        self._touch_transaction_locked(record)
        return True

    def _settle_transaction_locked(
        self, record: dict[str, Any], settled_at: float | None = None,
    ) -> None:
        """Move a record to ``settled`` and close its admission bookkeeping.

        Events are untouched: settling is not discarding, and the scoped drain
        (plus the registry's spill rules) works on the record exactly as it
        does for a boundary settle.
        """
        if record.get("operation") == "drag":
            if (record.get("drag_render_pending") is not False or not record.get("settle_observed")
                    or record.get("gesture_completed") is not True):
                self._fail_drag_observation_locked(record, "completion_observation_superseded")
                return
            record["settled_by"] = "drag_render_completed"
        record.pop("gate_released", None)
        record.pop("gate_released_by", None)
        record.pop("gate_released_at", None)
        nonce = record.get("action_nonce")
        if self._active_action_nonce == nonce:
            self._active_action_nonce = None
        self._mark_settled_locked(nonce, settled_at)
        self._retire_act_locked(record, "settled", delivery=DELIVERY_SENT)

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
        """Collapse a settled, fully drained transaction to a tombstone.

        The tombstone keeps identities, terminal state and the drain boundary
        so a late retry still deduplicates against the original transaction.
        Its events are dropped: the raw stream remains in the playthrough
        JSONL — the transaction journal is an index, not the archive.
        """
        if record.get("compacted"):
            return False
        if record.get("transaction_state") not in {"settled", "failed", "rejected"}:
            return False
        total = self._transaction_event_total(record)
        if int(record.get("drain_index", 0) or 0) < total:
            return False  # undrained output must stay recoverable by nonce
        record["event_count"] = int(
            record.get("events_truncated", 0) or 0) + total
        for key in list(record.keys()):
            if key not in self._TOMBSTONE_KEYS:
                del record[key]
        record["events"] = []
        record["drain_index"] = 0
        record["compacted"] = True
        self._touch_transaction_locked(record)
        return True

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

    # game_state keys that carry playthrough VALUES (as opposed to the UI
    # surface: interactions / choices / screen_buttons, which must stay live
    # so the main menu is still navigable after an ending).
    _PROGRESS_KEYS: tuple[str, ...] = ("stats", "inventory", "_stats_ts")

    def _at_menu_screen_locked(self) -> bool:
        """Whether the freshest scrape showed the main menu.

        The shim pushes screen_content immediately before game_state in the
        same scrape, so its explicit ``main_menu`` bit is the tightest signal
        that a scrape happened after Ren'Py reset its store — it lands even
        when the (rate limited, <=0.5s) context event that latches the terminal
        has not arrived yet. It keys off ``store.main_menu`` rather than a
        screen name, so it also works for games whose title screen is not
        literally called "main_menu" (Echoes of Tomorrow's is ``menu``).
        """
        if (self.current_context or {}).get("context") == "main_menu":
            return True  # rule D2: the main-menu context, nested or not
        # Screen tags are not lifecycle provenance. Ren'Py uses ``menu`` for
        # both a custom title menu and the in-game game-menu wrapper, and some
        # games leave ``main_menu`` mounted during play. The shim samples
        # store.main_menu in the same scrape, before the rate-limited context
        # event, so only that explicit bit can close the ordering window.
        return (self.current_screen or {}).get("main_menu") is True

    def _progress_sample_current_locked(self, event, key):
        # A newer line may have overtaken the latest inventory or stats.
        # Compare each sample with its own field and timeline.
        serial = event.get("timeline_serial")
        if type(serial) is int and serial < (self._shim_timeline_serial or 0):
            return False
        previous = self._progress_positions.get(key)
        if event.get("late_delivery") and previous and previous.get("_source_id") != event.get("_source_id"):
            return False
        return not self._older_sample(event, previous)

    def _capture_live_progress_locked(self, event: dict) -> None:
        """Remember a valid stats/inventory sample from any live shim surface.

        Skipped once the playthrough is terminal/ended (the store has reset)
        so ``_live_progress`` keeps the last PRE-terminal values.  Caller
        holds _lock.
        """
        if event.get("replay") is True or self._title_hold or self.status == "ended":
            return
        if self._progress_capture_suspended:
            return
        if self._at_menu_screen_locked():
            return
        progress = {k: event[k] for k in self._PROGRESS_KEYS if k in event and event[k] is not None
                    and self._progress_sample_current_locked(event, k)}
        if progress:
            position = {k: event.get(k) for k in ("_source_id", "_source_seq")}
            self._progress_positions.update(dict.fromkeys(progress, position))
            # Missing fields mean an unavailable observation, not an empty
            # inventory/stat set. Keep each last valid sample independently.
            previous = self._live_progress if self._live_progress_current else None
            self._live_progress = dict(previous or {}, **progress)
            self._live_progress_current = True
            # A periodic sample can be newer than the last full frame.
            # Serve it without mutating that frame's historical record.
            frame = self.current_game_state
            if (event.get("type") in ("inventory_update", "stats_update")
                    and frame and self._older_sample(frame, event)):
                self.current_game_state = dict(frame, **progress)
            # /state, /inventory and inspect read the same live sample.
            inventory = progress.get("inventory")
            if isinstance(inventory, list) and inventory != self.current_inventory:
                self.current_inventory = list(inventory)
                self.inventory_version += 1

    def _clear_title_hold_locked(self) -> None:
        """Release the previous run's held final snapshot.

        Called on confirmed gameplay, load/rollback or reset; an engine start
        callback is not enough (it also runs on the automatic title restart).
        Clearing it is what restores LIVE values. Caller holds _lock.
        """
        self._title_hold = False

    def _resume_progress_capture_locked(self) -> None:
        """Confirmed gameplay ends the previous timeline's terminal hold."""
        if not self._live_progress_current:
            self._live_progress = None
        self._progress_capture_suspended = False

    def _choice_aliases_locked(self, logical_id):
        """Wire records for one decision, even if its first publication was lost."""
        if not isinstance(logical_id, str) or not logical_id:
            return
        for entry in self.requests_by_id.values():
            request = entry.get("request") or {}
            if request.get("logical_request_id") == logical_id and request.get("type") == "choice_request":
                yield entry

    def _choice_resolution_locked(self, logical_id) -> dict | None:
        if not isinstance(logical_id, str):
            return None
        root = self.requests_by_id.get(logical_id)
        if root is not None:
            return root.get("resolution")
        # An ending may be the only publication of its wire id. Its
        # retained logical identity closes the missing original as well.
        return next((entry["resolution"] for entry in self._choice_aliases_locked(logical_id)
                     if entry.get("resolution")), None)

    def _resolve_request_locked(self, request: dict, event: dict) -> None:
        """Retire the identified request even if a successor is already live."""
        req_id = request["id"]
        pending = self.pending_request
        if request is pending or (pending and request.get("type") == pending.get("type") == "choice_request"
                                  and request_decision_id(pending) == request_decision_id(request)):
            self.pending_request = None
            self.pending_action = None
            if self.status == "waiting_for_input":
                self.status = "running"
        entry = self.requests_by_id.setdefault(req_id, {
            "resolution": None,
        })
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

    @staticmethod
    def _early_timer_key(publication: dict):
        owner = publication.get("interaction_owner")
        timeline = publication.get("timeline_serial")
        if not owner or timeline is None:
            return None
        timers = [row for row in publication.get("interactions") or ()
                  if row.get("screen") == "_timed_choice"]
        if len(timers) == 1:
            return owner, timeline, decision_target_key(timers[0])
        return None

    @staticmethod
    def _older_sample(sample, current):
        source, seq = sample.get("_source_id"), sample.get("_source_seq")
        return bool(current and source and type(seq) is int
                    and current.get("_source_id") == source
                    and type(current.get("_source_seq")) is int and current["_source_seq"] > seq)

    def _predecessor_frame_locked(self, frame: dict) -> bool:
        """A delayed scrape cannot replace a newer decision's rendered frame."""
        pending = self.pending_request
        current = self.current_game_state or {}
        rid = frame.get("choice_request_id")
        different_menu = pending and rid and rid != pending.get("id")
        if (different_menu and current.get("choice_request_id") == pending.get("id")
                and self._choice_resolution_locked(rid)):
            return True
        # A later frame from this publisher supersedes even an untagged
        # scrape or a redraw of the same menu. A request alone can overtake
        # its own first frame, so use its position only for a different menu.
        comparisons = (pending, current) if different_menu else (current,)
        return any(self._older_sample(frame, newer) for newer in comparisons)

    def _retire_menu_controls_locked(self, retired=()) -> None:
        """Withdraw a spent menu from both presentation and dispatch.

        A timer can appear just before the request acquires an id. In that
        frame require the same interaction and the same synthetic binding.
        Never edit the original event, which belongs to the event journal.
        """
        frame = self.current_game_state
        if not frame:
            return
        rid = frame.get("choice_request_id")
        if rid is None and retired:
            # Resync can refresh a timer binding. Only the exact early
            # binding of a just-retired alias can withdraw this frame.
            successor = self.pending_request
            if successor is None or frame.get("_seq", 0) < successor.get("_seq", self.event_counter + 1):
                key = self._early_timer_key(frame)
                if key is not None:
                    rid = next((r["id"] for r in retired if r.get("early_timer_key") == key), None)
        # A successor can be published before its first frame and before
        # the previous request's end event. Never include a known predecessor
        # in the successor's dispatch signature, even on a delayed scrape.
        if not isinstance(rid, str):
            return
        entry = self.requests_by_id.get(rid)
        if entry is None:
            # The root frame can arrive even if only its resync was delivered.
            entry = next(self._choice_aliases_locked(rid), None)
        if not entry:
            return
        known = entry["request"]
        superseded = (known.get("type") == "choice_request" and self.pending_request
                      and request_decision_id(known) != request_decision_id(self.pending_request))
        if not superseded and not entry.get("resolution"):
            return
        self.current_game_state = self._without_menu_controls(frame, rid)

    @staticmethod
    def _without_menu_controls(frame: dict, rid: str) -> dict:
        frame = dict(frame, choices=[], full_items=[], choice_request_id=None, ended_choice_request_id=rid,
                     interactions=[row for row in frame.get("interactions") or ()
                                   if row.get("source") != "choice" and row.get("screen") != "_timed_choice"])
        frame.pop("timed_choice", None)
        if "screen_buttons" in frame:
            frame["screen_buttons"] = [row for row in frame["screen_buttons"] or ()
                                       if row.get("screen") != "_timed_choice"]
        return frame

    def _terminal_input_locked(self, request_id: str) -> bool:
        retained = self._input_results.get(request_id)
        prior = self.requests_by_id.get(request_id)
        return bool((retained and retained["status"] != "pending") or (prior and prior.get("resolution")))

    def _retire_nested_request_locked(self, event: dict) -> bool:
        """Strip a closed request and report if its successor already owns the frame."""
        request = event.get("pending_request") or {}
        if request.get("type") == "input_request" and self._terminal_input_locked(request["id"]):
            # Reissued inputs can share a logical id. Each wire id owns a
            # different submission contract and its own terminal outcome.
            event["pending_request"] = None
            if self.pending_request and self.pending_request.get("id") != request["id"]:
                return True
        frame = event.get("game_state") or {}
        rid = frame.get("choice_request_id")
        retired_id = None
        if request.get("type") == "choice_request":
            logical_id = request_decision_id(request)
            prior = self.requests_by_id.get(request["id"]) or {}
            resolution = prior.get("resolution") or self._choice_resolution_locked(logical_id)
            if resolution:
                # A resync's wire id can surface here for the first time.
                self.requests_by_id.setdefault(request["id"], dict(
                    request=self._request_identity(request), resolution=resolution))
                event["pending_request"] = None
                retired_id = logical_id
                if rid is None:
                    rid = request["id"]
        if rid and self._choice_resolution_locked(rid):
            event["game_state"] = self._without_menu_controls(frame, rid)
            if not request:
                known = (self.requests_by_id.get(rid) or {}).get("request")
                retired_id = request_decision_id(known) or rid
        return bool(retired_id and self.pending_request
                    and request_decision_id(self.pending_request) != retired_id)

    def _effective_game_state_locked(self) -> dict | None:
        """The game_state to serve clients: live, or the held final snapshot.

        While the title hold is set the stored event keeps updating from
        post-menu scrapes (buttons/interactions must stay live), but the
        progress values are replaced with the last pre-terminal snapshot and
        tagged ``progress_frozen`` so callers can tell.  Caller holds _lock.
        """
        gs = self.current_game_state
        if gs is None:
            return gs
        if not self._title_hold:
            progress = (self._live_progress or {}) if (self._live_progress_current
                and not self._progress_capture_suspended and not self._at_menu_screen_locked()) else {}
            missing = {key: value for key, value in progress.items()
                       if key not in gs}
            # Explicit unavailable values stop legacy transcript fallbacks
            # from reviving progress belonging to a previous timeline.
            for key in ('stats', 'inventory'):
                if key not in gs and key not in missing:
                    missing[key] = None
            return dict(gs, **missing) if missing else gs
        gs = dict(gs)
        if self._live_progress and (self._live_progress_current or self._progress_capture_suspended):
            gs.update(self._live_progress)
            gs["progress_frozen"] = True
        for key in ('stats', 'inventory'):
            gs.setdefault(key, None)
        return gs

    _MAX_CARRIED_STORY_ROWS = 50

    def _history_rows_locked(self):
        """Every story, status, ending and lifecycle row with its sequence
        number, and the floor in front of them. Caller holds _lock."""
        from .format import LIFECYCLE_ROW_TYPES
        kept = _CARRIED_STORY_EVENT_TYPES | LIFECYCLE_ROW_TYPES
        rows = [row for row in self.transcript if row.get("type") in kept
                and not row.get("passive_overlay_snapshot") and type(row.get("_seq")) is int]
        if not rows:
            return None, []
        return min(self.transcript_floor, rows[0]["_seq"]), rows

    def _final_story_rows_locked(self):
        """The story and status rows after the transcript's last decision, and
        the floor that keeps every discarded row in front of them. Caller
        holds _lock."""
        start = 0
        for index in range(len(self.transcript) - 1, -1, -1):
            if self.transcript[index].get("type") in _DECISION_EVENT_TYPES:
                start = index + 1
                break
        tail = self.transcript[start:]
        rows = [row for row in tail if row.get("type") in _CARRIED_STORY_EVENT_TYPES
                and not row.get("passive_overlay_snapshot") and type(row.get("_seq")) is int]
        if not rows:
            return None, []
        if len(rows) > self._MAX_CARRIED_STORY_ROWS:
            rows = rows[-self._MAX_CARRIED_STORY_ROWS:]
            return rows[0]["_seq"], rows
        first = tail[0].get("_seq")
        return (first if type(first) is int and first <= rows[0]["_seq"] else rows[0]["_seq"]), rows

    def _trim_memory_locked(self) -> None:
        """Bound in-memory growth on long (multi-hour) runs. Caller holds _lock.

        The JSONL event log keeps full durable history; the in-memory
        transcript only needs a recent window. event_counter is never
        reset, so get_state(since=N) keeps working — a client whose cursor
        predates the trimmed floor simply receives events from the floor
        onward, with an explicit trim floor for gap reporting. Without this the
        transcript and requests_by_id grew unbounded (an 8h playthrough is
        exactly the scenario that exhausts memory).
        """
        if len(self.transcript) > self._max_transcript:
            self.transcript_floor = int(self.transcript[-self._max_transcript - 1].get("_seq", 0)) + 1
            self.transcript_floor_reason = "trim"
            self._passive_store.retire(self.transcript[:-self._max_transcript])
            del self.transcript[:-self._max_transcript]
        # requests_by_id accrues one entry per request forever; keep a
        # generous recent window. Late aliases can arrive while a different
        # request is still pending. Keep its identity even under such churn.
        _max_req = max(self._max_transcript, 1000)
        if len(self.requests_by_id) > _max_req:
            _excess = len(self.requests_by_id) - _max_req
            pending_id = (self.pending_request or {}).get("id")
            for _old_key in list(self.requests_by_id)[:_excess + 1]:
                if _old_key != pending_id:
                    del self.requests_by_id[_old_key]
                    _excess -= 1
                    if not _excess:
                        break

    @staticmethod
    def _passive_rows_delta(
        previous: tuple[str, ...], panel: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Return appended rows from an ordered, possibly rolling panel."""
        return tuple(passive_rows_delta(previous, panel))

    def _annotate_passive_overlay_delta_locked(
        self,
        event: dict[str, Any],
        contributors: tuple[str, ...],
        by_screen: dict[str, tuple[str, ...]],
        generations: dict[str, str],
        retained: set[str],
        passive_texts: tuple[str, ...],
    ) -> None:
        """Attach the new rows while updating the bridge-owned baseline."""
        event_seq = int(event["_seq"])
        delta: list[str] = []
        if by_screen:
            if (
                not self._passive_overlay_rows_by_screen
                and self._passive_overlay_rows
            ):
                # A shim can gain contributor provenance while the bridge is
                # running. Seed the richer ledger from the full snapshot, but
                # expose only the aggregate overlap delta at that boundary.
                delta.extend(self._passive_rows_delta(
                    self._passive_overlay_rows, passive_texts,
                ))
                self._passive_overlay_rows_by_screen = {
                    tag: by_screen.get(tag, ()) for tag in contributors
                }
                self._passive_overlay_row_seqs_by_screen = {
                    tag: (event_seq,) * len(by_screen.get(tag, ()))
                    for tag in contributors
                }
                self._passive_overlay_generations = {
                    tag: generations[tag]
                    for tag in contributors if tag in generations
                }
                self._passive_overlay_rows = passive_texts
                self._passive_overlay_row_seqs = tuple(
                    seq
                    for tag in contributors
                    for seq in self._passive_overlay_row_seqs_by_screen.get(
                        tag, ())
                )
                event["passive_overlay_delta"] = delta
                self._attach_passive_overlay_row_seqs_locked(
                    event, contributors, by_screen)
                return
            for tag in contributors:
                rows = by_screen.get(tag, ())
                prior_generation = self._passive_overlay_generations.get(tag)
                generation = generations.get(tag)
                previous = (
                    self._passive_overlay_rows_by_screen.get(tag, ())
                    if generation == prior_generation and (generation is not None or tag in retained)
                    else ()
                )
                previous_seqs = (
                    self._passive_overlay_row_seqs_by_screen.get(tag, ())
                    if previous else ()
                )
                # A short prefix is commonly an asynchronous stale scrape of
                # a cumulative panel. Do not shrink the durable baseline.
                if len(rows) < len(previous) and previous[:len(rows)] == rows:
                    continue
                # Retained overlays own their generation across an explicit
                # empty frame; reopening the same generation is not new.
                if not rows and tag in retained and generation == prior_generation:
                    continue
                delta.extend(self._passive_rows_delta(previous, rows))
                self._passive_overlay_row_seqs_by_screen[tag] = tuple(
                    align_row_provenance(
                        previous, rows, previous_seqs, event_seq)
                )
                self._passive_overlay_rows_by_screen[tag] = rows
                if generation is not None:
                    self._passive_overlay_generations[tag] = generation
                else:
                    self._passive_overlay_generations.pop(tag, None)
            self._prune_passive_overlay_contributors_locked(
                retained, set(contributors))
            self._passive_overlay_rows = passive_texts
            self._passive_overlay_row_seqs = tuple(
                seq
                for tag in contributors
                for seq in self._passive_overlay_row_seqs_by_screen.get(tag, ())
            )
            self._attach_passive_overlay_row_seqs_locked(
                event, contributors, by_screen)
        else:
            contributor_state = bool(
                self._passive_overlay_rows_by_screen
                or self._passive_overlay_generations
                or self._passive_overlay_row_seqs_by_screen
            )
            if contributor_state and not passive_texts:
                # A registry-only frame means the retained contributors are
                # hidden, not that their delivered occurrences disappeared.
                # Preserve those ledgers so an intervening passive screen
                # cannot force a schema-upgrade reset and replay them.
                self._prune_passive_overlay_contributors_locked(retained)
                self._passive_overlay_rows = ()
                self._passive_overlay_row_seqs = ()
                event["passive_overlay_row_seqs_by_screen"] = {}
                event["passive_overlay_row_seqs"] = []
                event["passive_overlay_delta"] = delta
                return
            previous = self._passive_overlay_rows
            if not (
                len(passive_texts) < len(previous)
                and previous[:len(passive_texts)] == passive_texts
            ):
                delta.extend(self._passive_rows_delta(previous, passive_texts))
                self._passive_overlay_row_seqs = tuple(
                    align_row_provenance(
                        previous,
                        passive_texts,
                        self._passive_overlay_row_seqs,
                        event_seq,
                    )
                )
                self._passive_overlay_rows = passive_texts
            self._passive_overlay_rows_by_screen = {}
            self._passive_overlay_generations = {}
            self._passive_overlay_row_seqs_by_screen = {}
            event["passive_overlay_row_seqs"] = list(
                self._passive_overlay_row_seqs)
        event["passive_overlay_delta"] = delta

    def _prune_passive_overlay_contributors_locked(
        self,
        retained: set[str],
        active: set[str] | None = None,
    ) -> None:
        """Retire hidden contributor ownership absent from the registry."""
        active = active or set()
        tracked = (
            set(self._passive_overlay_rows_by_screen)
            | set(self._passive_overlay_generations)
            | set(self._passive_overlay_row_seqs_by_screen)
        )
        for tag in tracked:
            if tag in active or tag in retained:
                continue
            self._passive_overlay_rows_by_screen.pop(tag, None)
            self._passive_overlay_generations.pop(tag, None)
            self._passive_overlay_row_seqs_by_screen.pop(tag, None)

    def _attach_passive_overlay_row_seqs_locked(
        self,
        event: dict[str, Any],
        contributors: tuple[str, ...],
        by_screen: dict[str, tuple[str, ...]],
    ) -> None:
        """Expose first-observed sequence numbers beside cumulative rows."""
        aligned = {
            tag: list(
                self._passive_overlay_row_seqs_by_screen.get(tag, ())[
                    :len(by_screen.get(tag, ()))
                ]
            )
            for tag in contributors
        }
        event["passive_overlay_row_seqs_by_screen"] = aligned
        event["passive_overlay_row_seqs"] = [
            seq for tag in contributors for seq in aligned.get(tag, ())
        ]

    def _retire_passive_overlay_resume_locked(self) -> None:
        self._passive_overlay_resume_pending = False
        self._passive_overlay_resume_first_snapshot = False
        self._passive_overlay_resume_rows = ()
        self._passive_overlay_resume_rows_by_screen = {}
        self._passive_overlay_resume_generations = {}
        self._passive_overlay_resume_row_seqs = ()
        self._passive_overlay_resume_row_seqs_by_screen = {}

    def _retain_passive_overlay_resume_locked(
        self,
        retained: set[str],
        preserve_first_snapshot: bool = False,
    ) -> bool:
        """Keep only hidden contributors explicitly retained by the shim."""
        first_snapshot = self._passive_overlay_resume_first_snapshot
        remaining = {
            tag for tag in self._passive_overlay_resume_rows_by_screen
            if tag in retained
        }
        if not remaining:
            self._retire_passive_overlay_resume_locked()
            return False
        self._passive_overlay_resume_pending = True
        self._passive_overlay_resume_first_snapshot = bool(
            preserve_first_snapshot and first_snapshot)
        self._passive_overlay_resume_rows = ()
        self._passive_overlay_resume_rows_by_screen = {
            tag: self._passive_overlay_resume_rows_by_screen[tag]
            for tag in remaining
        }
        self._passive_overlay_resume_generations = {
            tag: self._passive_overlay_resume_generations[tag]
            for tag in remaining
            if tag in self._passive_overlay_resume_generations
        }
        self._passive_overlay_resume_row_seqs = ()
        self._passive_overlay_resume_row_seqs_by_screen = {
            tag: self._passive_overlay_resume_row_seqs_by_screen.get(tag, ())
            for tag in remaining
        }
        return True

    def _reset_passive_overlay_state_locked(self) -> None:
        self._passive_overlay_signature = None
        self._passive_overlay_rows = ()
        self._passive_overlay_rows_by_screen = {}
        self._passive_overlay_generations = {}
        self._passive_overlay_row_seqs = ()
        self._passive_overlay_row_seqs_by_screen = {}
        self._retire_passive_overlay_resume_locked()

    def _prime_resumed_passive_overlay_locked(
        self,
        event: dict[str, Any],
        contributors: tuple[str, ...],
        by_screen: dict[str, tuple[str, ...]],
        generations: dict[str, str],
        retained: set[str],
        passive_texts: tuple[str, ...],
    ) -> None:
        """Seed first-resume differencing from already delivered rows."""
        if not self._passive_overlay_resume_pending:
            return
        first_snapshot = self._passive_overlay_resume_first_snapshot
        carried_rows = dict(self._passive_overlay_resume_rows_by_screen)
        carried_generations = dict(
            self._passive_overlay_resume_generations)
        carried_seqs = dict(
            self._passive_overlay_resume_row_seqs_by_screen)
        seeded = False
        if by_screen:
            for tag in contributors:
                if tag not in carried_rows and not first_snapshot:
                    continue
                if (
                    not first_snapshot
                    and tag in carried_generations
                    and generations.get(tag) != carried_generations[tag]
                ):
                    continue
                seeded = True
                generation_changed = bool(
                    first_snapshot
                    and tag in carried_generations
                    and generations.get(tag) != carried_generations[tag]
                )
                current_rows = by_screen.get(tag, ())
                baseline_rows = carried_rows.get(tag, current_rows)
                baseline_seqs = carried_seqs.get(tag, ())
                if first_snapshot and current_rows and baseline_rows[:len(current_rows)] == current_rows:
                    # Rollback restored a shorter transcript. Rows appended
                    # again are new occurrences, even with identical text.
                    baseline_rows = current_rows
                    baseline_seqs = baseline_seqs[:len(current_rows)]
                if generation_changed:
                    # A shared prompt does not prove occurrence continuity
                    # across generations. The first synchronous scrape is
                    # restored history; later growth is fresh output.
                    baseline_rows = current_rows
                    baseline_seqs = ()
                self._passive_overlay_rows_by_screen[tag] = baseline_rows
                self._passive_overlay_row_seqs_by_screen[tag] = baseline_seqs
                if tag in generations:
                    # A rollback can restore an older generation value. The
                    # carried rows are occurrence ownership, so compare them
                    # to this restored generation rather than replaying them
                    # merely because its value changed.
                    self._passive_overlay_generations[tag] = generations[tag]
        elif passive_texts and (
            self._passive_overlay_resume_rows or first_snapshot
        ):
            seeded = True
            self._passive_overlay_rows = (
                self._passive_overlay_resume_rows or passive_texts
            )
            self._passive_overlay_row_seqs = (
                self._passive_overlay_resume_row_seqs
                if self._passive_overlay_resume_rows
                else (int(event["_seq"]),) * len(passive_texts)
            )
            if first_snapshot and self._passive_overlay_rows[:len(passive_texts)] == passive_texts:
                self._passive_overlay_rows = passive_texts
                self._passive_overlay_row_seqs = self._passive_overlay_row_seqs[:len(passive_texts)]
        if seeded:
            event["passive_overlay_resumed_baseline"] = True
        remaining_tags = {
            tag for tag in carried_rows
            if tag not in contributors and tag in retained
        }
        if remaining_tags:
            self._passive_overlay_resume_pending = True
            self._passive_overlay_resume_first_snapshot = False
            self._passive_overlay_resume_rows = ()
            self._passive_overlay_resume_rows_by_screen = {
                tag: carried_rows[tag] for tag in remaining_tags
            }
            self._passive_overlay_resume_generations = {
                tag: carried_generations[tag]
                for tag in remaining_tags if tag in carried_generations
            }
            self._passive_overlay_resume_row_seqs = ()
            self._passive_overlay_resume_row_seqs_by_screen = {
                tag: carried_seqs.get(tag, ()) for tag in remaining_tags
            }
        else:
            self._retire_passive_overlay_resume_locked()

    def _prepare_screen_content_locked(self, event: dict) -> None:
        # The shim already pushes every rendered screen snapshot. Keep
        # ordinary UI state latest-only, but retain changed passive
        # overlay text so a short-lived terminal/log cannot appear and
        # vanish between client polls. Exact repeats stay state-only.
        passive_texts = tuple(
            str(text).strip()
            for text in (event.get("overlay_texts") or [])
            if str(text).strip()
        )
        if not event.get("overlay_active"):
            passive_signature = None
            contributors = tuple(
                str(tag) for tag in (
                    event.get("overlay_screens") or []
                )
            )
            raw_by_screen = event.get("overlay_texts_by_screen")
            by_screen = {}
            if isinstance(raw_by_screen, dict):
                by_screen = {
                    str(tag): tuple(
                        str(text).strip()
                        for text in (texts or [])
                        if str(text).strip()
                    )
                    for tag, texts in raw_by_screen.items()
                    if isinstance(texts, list)
                }
            raw_generations = event.get("overlay_generations") or {}
            if not isinstance(raw_generations, dict):
                raw_generations = {}
            generations = {
                str(tag): str(generation)
                for tag, generation in raw_generations.items()
            }
            retained = {
                str(tag) for tag in (
                    event.get("overlay_retained_screens") or []
                )
            }
            if passive_texts or contributors or by_screen:
                passive_signature = (
                    contributors,
                    tuple(
                        (tag, generations[tag])
                        for tag in contributors
                        if tag in generations
                    ),
                    tuple(
                        tag for tag in contributors if tag in retained
                    ),
                    tuple(
                        (tag, by_screen.get(tag, ()))
                        for tag in contributors
                    ),
                    passive_texts,
                )
            if (
                (passive_signature is not None
                 or self._passive_overlay_signature is not None)
                and passive_signature != self._passive_overlay_signature
            ):
                event["passive_overlay_snapshot"] = True
                self._prime_resumed_passive_overlay_locked(
                    event, contributors, by_screen, generations,
                    retained, passive_texts,
                )
                self._annotate_passive_overlay_delta_locked(
                    event,
                    contributors,
                    by_screen,
                    generations,
                    retained,
                    passive_texts,
                )
            elif passive_signature is not None:
                # Protocol marker for latest-state reads: this bridge
                # evaluated the cumulative panel and found no new
                # occurrences. Absence of the field remains the legacy
                # fallback signal for older bridges.
                event["passive_overlay_delta"] = []
                if by_screen:
                    self._attach_passive_overlay_row_seqs_locked(
                        event, contributors, by_screen)
                else:
                    event["passive_overlay_row_seqs"] = list(
                        self._passive_overlay_row_seqs)
            self._passive_overlay_signature = passive_signature
            self._prune_passive_overlay_contributors_locked(
                retained, set(contributors))
            if (
                self._passive_overlay_resume_pending
                and passive_signature is None
            ):
                # The restored interaction has no visible passive
                # panel. Preserve only contributors the shim still
                # identifies as retained; otherwise a later panel is
                # a new story surface.
                self._retain_passive_overlay_resume_locked(retained)
        else:
            # A blocking/modal frame is authoritative too. It cannot
            # carry passive text, but may explicitly retain hidden
            # contributors whose occurrence ownership still applies.
            retained = {
                str(tag) for tag in (
                    event.get("overlay_retained_screens") or []
                )
            }
            visible_overlays = {
                str(tag) for tag in (
                    event.get("overlay_screens") or []
                )
            }
            blocking_overlays = {
                str(tag) for tag in (
                    event.get("active_overlays") or []
                )
            }
            visible_passive = visible_overlays - blocking_overlays
            self._prune_passive_overlay_contributors_locked(
                retained, visible_passive)
            tracked = (
                set(self._passive_overlay_rows_by_screen)
                | set(self._passive_overlay_generations)
                | set(self._passive_overlay_row_seqs_by_screen)
            )
            if not tracked.intersection(visible_passive):
                self._passive_overlay_signature = None
                self._passive_overlay_rows = ()
                self._passive_overlay_row_seqs = ()
            if self._passive_overlay_resume_pending:
                self._retain_passive_overlay_resume_locked(
                    retained | visible_passive,
                    preserve_first_snapshot=bool(visible_passive),
                )

    @staticmethod
    def _validate_restoration_event(event: dict) -> None:
        """Reject malformed restore boundaries before mutating any state."""
        for key in ("restore_id", "command_nonce"):
            value = event.get(key)
            if key == "restore_id" or value is not None:
                if not isinstance(value, str) or not value or len(value) > 256:
                    raise ValueError("Invalid restoration " + key)
        if event.get("type") != "load_ready":
            return
        for key in ("screen_content", "game_state"):
            value = event.get(key)
            if not isinstance(value, dict):
                raise ValueError("load_ready requires " + key)
            if value.get("type", key) != key:
                raise ValueError("Invalid load_ready snapshot type")
            for field in ("buttons", "screen_buttons", "interactions", "inventory",
                          "screens", "choices", "overlay_texts", "overlay_screens",
                          "overlay_retained_screens", "active_overlays"):
                if field in value and not isinstance(value[field], list):
                    raise ValueError("Invalid load_ready snapshot " + field)
            for field in ("buttons", "screen_buttons", "interactions"):
                if any(not isinstance(item, dict) for item in value.get(field, [])):
                    raise ValueError("Invalid load_ready control")
            for field in ("stats", "overlay_texts_by_screen", "overlay_generations"):
                if field in value and not isinstance(value[field], dict):
                    raise ValueError("Invalid load_ready snapshot " + field)
            if any(not isinstance(rows, list) for rows in
                   value.get("overlay_texts_by_screen", {}).values()):
                raise ValueError("Invalid load_ready overlay rows")
        if "pending_request" not in event:
            raise ValueError("load_ready requires pending_request (possibly null)")
        request = event["pending_request"]
        if request is not None:
            if (not isinstance(request, dict)
                    or request.get("type") not in ("choice_request", "input_request")
                    or not isinstance(request.get("id"), str) or not request["id"]):
                raise ValueError("Invalid load_ready pending_request")
            if (request["type"] == "choice_request"
                    and not isinstance(request.get("choices"), list)):
                raise ValueError("Invalid load_ready choices")

    def _restoration_pending_locked(self) -> bool:
        return bool(self.restoration and not self.restoration["ready"])

    def _known_restoration_locked(self, restore_id: str) -> bool:
        # A receipt interrupted before its begin has only an invalidation.
        # Its delayed begin must not commit another generation barrier.
        return restore_id in self._seen_restorations or restore_id in self._restoration_invalidations

    def _load_identity_locked(self, nonce: str) -> dict:
        return (self._recent_command_nonces.get(nonce) or {}).get("load_identity", {})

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
        # A native result or restoration can still arrive after a timeline
        # boundary. Keep proven pre-dispatch cancellation authoritative.
        key = ("queued_load", nonce)
        prior = self._restoration_invalidations.get(key)
        if prior and prior.get("dispatch_started"):
            return self._restoration_invalidations.pop(key)
        return None

    def _remember_load_receipt_locked(self, event: dict) -> None:
        restore_id, nonce = event.get("restore_id"), event.get("nonce")
        interrupted = None
        if event.get("command") == "load" and isinstance(nonce, str) and not event.get("execution_pending"):
            interrupted = self._replace_uncertain_load_boundary_locked(nonce)
        if (event.get("command") != "load" or event.get("success") is not True
                or event.get("execution_pending")
                or not isinstance(restore_id, str) or not restore_id
                or not isinstance(nonce, str) or not nonce):
            return
        # Before the matching begin, native success is the only proven
        # application boundary. It does not certify a rendered frame.
        receipt = dict(command_nonce=nonce, restore_id=restore_id, boundary_seq=event["_seq"],
                       instance_id=self.instance_id, reset_generation=self.reset_generation,
                       ready=False, ready_seq=None, applied=True, **self._load_identity_locked(nonce))
        # The shim reports the engine-normalized slot after applying the load.
        # It describes the outcome, never the requested selector.
        if isinstance(event.get("slot"), str) and event["slot"]:
            receipt["slot"] = event["slot"]
        # Once a begin has arrived, its boundary and readiness outrank
        # the receipt. Late application evidence can still confirm it.
        known = (self.restoration if self.restoration and self.restoration["restore_id"] == restore_id
                 else self._restoration_invalidations.get(restore_id))
        if known is not None:
            if known.get("command_nonce") == nonce:
                known["applied"] = True
                if "slot" in receipt:
                    known["slot"] = receipt["slot"]
            return
        if interrupted is not None:
            # Late proof of application cannot reopen a timeline that ended.
            # Keep its original interruption, including the pre-reset identity.
            interrupted.update(restore_id=restore_id, applied=True, boundary_seq=receipt["boundary_seq"])
            if "slot" in receipt:
                interrupted["slot"] = receipt["slot"]
            self._restoration_invalidations[restore_id] = interrupted
            return
        if restore_id not in self._load_applied_receipts:
            self._load_applied_receipts[restore_id] = receipt
            while len(self._load_applied_receipts) > self._MAX_COMMAND_RESULT_NONCES:
                self._load_applied_receipts.popitem(last=False)

    def _discard_queued_loads_locked(self, reason: str, *, generation: int | None = None,
                                     restoring_nonce: str | None = None) -> None:
        """Keep cancellation evidence only for commands never handed to the shim.

        A reset or restoration may belong to the dispatched load itself.
        Other timeline boundaries end observation, even if a later reset
        or transcript trimming hides the row. Dispatch remains uncertain.
        """
        loads = {cmd.get("nonce"): cmd for cmd in self.pending_commands if cmd.get("name") == "load"}
        if reason != "reset":
            # A lease retry may have acknowledged handoff and removed the
            # load from the queue while the outcome was still pending.
            for nonce, accepted in self._recent_command_nonces.items():
                if accepted.get("execution_pending") and "load_identity" in accepted:
                    loads.setdefault(nonce, json.loads(accepted["signature"]))
        for nonce, command in loads.items():
            accepted = self._recent_command_nonces.get(nonce)
            if accepted is None:
                continue
            dispatched = bool(accepted.get("dispatched") or accepted.get("execution_pending"))
            if dispatched and (reason == "reset" or nonce == restoring_nonce):
                # The load's own reset can clear the queue before its
                # receipt. Retain handoff until the next real boundary.
                if reason == "reset":
                    accepted["execution_pending"] = True
                continue
            if ((self.restoration and self.restoration.get("command_nonce") == nonce)
                    or any(receipt.get("command_nonce") == nonce for receipt in self._load_applied_receipts.values())):
                continue
            accepted.pop("execution_pending", None)
            self._restoration_invalidations[("queued_load", nonce)] = {
                "restore_id": None, "command_nonce": nonce,
                "instance_id": command.get("instance_id"),
                "reset_generation": command.get("reset_generation"),
                "boundary_seq": None, "ready": False, "ready_seq": None,
                "applied": False, "dispatch_started": dispatched,
                "superseded": True, "superseded_by": reason,
                "superseded_seq": self.event_counter,
                "superseded_generation": self.reset_generation if generation is None else generation,
                **self._load_identity_locked(nonce),
            }
            while len(self._restoration_invalidations) > self._MAX_COMMAND_RESULT_NONCES:
                self._restoration_invalidations.popitem(last=False)
        self.pending_commands[:] = [command for command in self.pending_commands if command.get("name") != "load"]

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
            "restore_id": restore_id, "command_nonce": nonce,
            "boundary_seq": event["_seq"], "ready": False, "ready_seq": None,
            "instance_id": self.instance_id, "reset_generation": self.reset_generation,
            "applied": applied,
        }
        self.timeline_boundary = {key: self.restoration[key] for key in
                                  ("boundary_seq", "instance_id", "reset_generation")}
        if nonce:
            self.restoration.update(self._load_identity_locked(nonce))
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
        self.current_inventory = list(state.get("inventory") or [])
        self.inventory_version += 1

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
        """Replay history owns identity, never the live screen's payload."""
        identity = dict(id=request.get("id"), type=request.get("type"),
                        logical_request_id=request_decision_id(request),
                        masked=request.get("masked") is True)
        if request.get("type") == "choice_request":
            prior = (self.requests_by_id.get(identity["id"]) or {}).get("request") or {}
            key = prior.get("early_timer_key") or self._early_timer_key(request)
            if key is not None:
                identity["early_timer_key"] = key
        return identity

    def _ending_request_locked(self, event: dict) -> dict | None:
        """Keep the wire id from the ending, even if its request was lost."""
        request_id = event.get("request_id")
        if not request_id:
            return None
        pending = self.pending_request
        if pending and pending.get("id") == request_id:
            return pending
        if event["type"] == "input_resolved":
            return None
        entry = self.requests_by_id.get(request_id)
        if entry:
            prior = entry.get("request") or {}
            if prior.get("type") == "choice_request" and not entry.get("resolution"):
                return prior
            return None
        # Closing the menu can cancel its outstanding /request, while a
        # frame carrying that same wire id can still arrive on either side
        # of this event. Retain only identity, never a new pending request.
        return dict(type="choice_request", id=request_id,
                    logical_request_id=event.get("logical_request_id") or request_id)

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

    _MAX_REWIND_LANDINGS = 32
    _REWIND_LANDING_ROWS = 64

    def _capture_rewind_landing_locked(self, event: dict) -> None:
        """Keep an agent rewind's landing on its command, once, as shown.

        The landing starts at the rolled-back notice the shim tags with the
        rewind's command nonce and ends at the first frame: a frame held for
        that same command completes it; any other frame (the hold already
        released), another notice or a lifecycle boundary abandons it. An
        applied rewind whose notice is not the next one is abandoned too.
        An abandoned landing is recorded as such, so a reply waiting for it
        stops at once. The record never changes after that, whatever the
        game does next.
        """
        etype = event.get("type")
        nonce = event.get("rewind_nonce")
        if etype == "command_result":
            receipt_nonce = event.get("nonce")
            if (event.get("command") == "rewind" and event.get("success") is True
                    and not event.get("execution_pending") and isinstance(receipt_nonce, str)
                    and receipt_nonce and receipt_nonce not in self._rewind_landings
                    and (self._rewind_capture or {}).get("nonce") != receipt_nonce):
                # The game runs the rollback right after this receipt.
                self._abandon_rewind_landing_locked(self._rewind_awaiting)
                self._rewind_awaiting = receipt_nonce
        elif etype == "game_resumed" and event.get("reason") == "rollback" and isinstance(nonce, str) and nonce:
            if self._rewind_awaiting != nonce:
                self._abandon_rewind_landing_locked(self._rewind_awaiting)
            self._rewind_awaiting = None
            if self._rewind_capture is not None:
                self._abandon_rewind_landing_locked(self._rewind_capture["nonce"])
            self._rewind_capture = dict(nonce=nonce, rows=[dict(event)])
            return
        elif etype in ("game_resumed", "game_started", "left_to_title", "game_ended", "load_ready"):
            # Another notice (a player's own rollback included) or a
            # lifecycle boundary: neither landing is coming.
            self._abandon_rewind_landing_locked(self._rewind_awaiting)
            self._rewind_awaiting = None
            if self._rewind_capture is not None:
                self._abandon_rewind_landing_locked(self._rewind_capture["nonce"])
            self._rewind_capture = None
            return
        capture = self._rewind_capture
        if capture is None:
            return
        if etype == "game_state":
            notice_serial = capture["rows"][0].get("timeline_serial")
            if (type(notice_serial) is int and type(event.get("timeline_serial")) is int
                    and event["timeline_serial"] < notice_serial):
                return  # A frame from before the rollback, published late.
            self._rewind_capture = None
            status = event.get("playback_status")
            if (isinstance(status, dict) and status.get("rewind_nonce") == capture["nonce"]
                    and status.get("pause_reason") in ("held_for_advance", "fixed_rollback")):
                self._keep_rewind_landing_locked(capture["nonce"], dict(
                    rows=capture["rows"], status=dict(status), frame_seq=event.get("_seq"),
                    truncated=bool(capture.get("truncated")),
                    pending_type=(self.pending_request or {}).get("type")))
            else:
                self._abandon_rewind_landing_locked(capture["nonce"])
            return
        if len(capture["rows"]) < self._REWIND_LANDING_ROWS:
            capture["rows"].append(dict(event))
        else:
            capture["truncated"] = True  # The rest is read by the next wait.

    def _keep_rewind_landing_locked(self, nonce: str, record: dict) -> None:
        self._rewind_landings[nonce] = record
        self._rewind_landings.move_to_end(nonce)
        while len(self._rewind_landings) > self._MAX_REWIND_LANDINGS:
            self._rewind_landings.popitem(last=False)

    def _abandon_rewind_landing_locked(self, nonce: str | None) -> None:
        """No landing will be kept for this rewind: say so, once."""
        if isinstance(nonce, str) and nonce and nonce not in self._rewind_landings:
            self._keep_rewind_landing_locked(nonce, dict(abandoned=True))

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

    def _back_receipt_matches_locked(self, event: dict) -> bool:
        if type(event.get("success")) is not bool:
            return False
        record = self._recent_command_nonces.get(event.get("nonce"))
        if record and record.get("cancelled_result") == event:
            return True
        identity = record.get("back_identity") if record else None
        return bool(identity and record.get("dispatched")
                    and identity == (self.instance_id, self.reset_generation, self._back_epoch)
                    and event.get("instance_id") == identity[0]
                    and type(event.get("reset_generation")) is int
                    and event["reset_generation"] == identity[1])

    def _back_presentation_is_current_locked(self, event: dict) -> bool:
        record = self._recent_command_nonces.get(event.get("nonce"))
        return bool(self._back_receipt_matches_locked(event)
                    and record.get("back_serial") == self._back_dispatch_serial)

    _BACK_DECISION_IDENTITY = ("instance_id", "reset_generation", "epoch", "request_id", "surface",
                               "interaction_owner", "timeline_serial", "shim_instance", "target_occurrences")

    def _back_decision_is_live_locked(self, event: dict) -> bool:
        """The receipt's frame is still the live decision, not just equally request-free.

        Two screens with no pending request can offer different controls, so
        compare the decision binding stamped when the receipt was applied
        (request and presented surface) with the live one. A receipt without
        that binding cannot prove its frame is current.
        """
        shown = event.get("decision")
        if not isinstance(shown, dict):
            return False
        live = self._decision_binding_locked()
        return all(shown.get(key) == live.get(key) for key in self._BACK_DECISION_IDENTITY)

    def _command_result_view_locked(self, event: dict) -> dict:
        """Keep native outcomes recoverable without offering an obsolete frame."""
        if (event.get("type") == "command_result" and event.get("command") == "back"
                and event.get("success") is True
                and not (self._back_presentation_is_current_locked(event)
                         # Recovering the nonce must not show a dead menu.
                         and self._back_decision_is_live_locked(event))):
            # Project on every read, including nonce recovery after a receipt
            # was originally current. Keep the source receipt intact for logs.
            result = dict(event)
            for field in ("screen_content", "game_state", "context", "pending_request"):
                result.pop(field, None)
            result.update(presentation_ready=False, presentation_superseded=True,
                          note="Native back completed; its presentation was superseded. Read state for current controls.")
            return result
        return event

    def _retained_command_result_locked(self, nonce, *, include_cancellation=True) -> dict | None:
        """Recover receipt bodies without granting permission to execute."""
        receipt = self._delivered_command_result_nonces.get(nonce)
        if (receipt is not None and not receipt.get('execution_pending')) or not nonce:
            return receipt
        # The fast receipt cache can expire before its transcript occurrence.
        # Prefer a later native completion over a synthetic interruption.
        pending = receipt
        for event in reversed(self.transcript):
            if (event.get('type') == 'command_result' and event.get('command') != 'act'
                    and event.get('nonce') == nonce):
                if not event.get('execution_pending'):
                    return event
                if pending is None:
                    pending = event
        cancelled = ((self._recent_command_nonces.get(nonce) or {}).get('cancelled_result')
                     if include_cancellation else None)
        if cancelled is not None:
            return cancelled
        if pending is not None and self._slot_phase == SlotLifecycle.CLOSED:
            return self._interrupted_command_result(pending['command'], nonce, 'slot_closed', True)
        return pending

    def _record_post_render_items_locked(self, event: dict) -> None:
        """Keep the menu rows the player saw on its stored transcript row.

        The shim's choice_request is pre-render; transient augmenter rows can
        vanish once the screen renders. game_state is never stored in the
        transcript, so record its first matching full_items on a copy of the
        request row (once, so cursors already handed out stay valid).
        """
        request_id = event.get("choice_request_id")
        items = event.get("full_items")
        # Only a frame the request still owns may rewrite its row; equal labels
        # are no proof (an unidentified later menu can repeat them).
        if not isinstance(items, list) or not request_id:
            return
        for index in range(len(self.transcript) - 1, max(-1, len(self.transcript) - 65), -1):
            row = self.transcript[index]
            if row.get("type") != "choice_request":
                continue
            # The latest menu only.
            if row.get("id") == request_id and not row.get("_post_render_items"):
                # Keep the pre-render items so the row's transcript cursor
                # (a hash of the row as first served) stays the same.
                self.transcript[index] = dict(row, full_items=copy.deepcopy(items),
                                              _post_render_items=True,
                                              _pre_render_full_items=row.get("full_items"),
                                              _pre_render_had_items="full_items" in row)
            return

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
        from .shim_schema import shim_payload_error
        payload_error = shim_payload_error(event)
        if payload_error:
            raise ValueError(payload_error)
        # Serialize admission through journal persistence, so concurrent
        # producers cannot all pass the backlog limit before their writes fail.
        is_load_begin = (event.get("type") == "game_resumed"
                         and event.get("reason") == "load"
                         and "restore_id" in event)
        if is_load_begin or event.get("type") == "load_ready":
            self._validate_restoration_event(event)
        if event.get("type") == "screenshot" and isinstance(event.get("visual"), dict):
            # Engines write uncompressed PNG. Recompress image-history frames
            # once, losslessly, before any ingest lock is taken.
            from .visual_history import deflate_png_base64
            event = dict(event, image=deflate_png_base64(event.get("image")))
        if (event.get("type") == "command_result" and event.get("command") == "back"
                and event.get("success") is True):
            if event.get("presentation_ready") is not True:
                raise ValueError("Back success requires a rendered presentation.")
            context = event.get("context")
            if (not isinstance(context, dict)
                    or context.get("context") not in {"in_game", "game_menu", "main_menu"}):
                raise ValueError("Back success requires its rendered context.")
            self._validate_restoration_event(dict(event, type="load_ready", restore_id="back"))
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
                            load_event=event)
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
            if etype in ("context", "screen_content"):
                current = self.current_context if etype == "context" else self.current_screen
                if self._older_sample(event, current):
                    return self.event_counter
            historical_frame = etype == "game_state" and self._predecessor_frame_locked(event)
            if historical_frame:
                # The frame may still be the sole execution readback for an
                # active click or drag. Keep the existing correlation checks
                # below, but never install it as the live presentation.
                active = self._active_action_nonce
                if not active or active not in (event.get("click_completed_nonce"), event.get("drag_completed_nonce")):
                    return self.event_counter
            historical_back = (etype == "command_result" and event.get("command") == "back"
                               and not self._back_presentation_is_current_locked(event))
            if (etype == "command_result" and event.get("command") == "back"
                    and not self._back_receipt_matches_locked(event)):
                return self.event_counter
            if etype == "command_result" and event.get("command") == "act":
                drag_record = self._act_transactions.get(str(event.get("nonce") or ""))
                if drag_record and drag_record.get("operation") == "drag":
                    if not self._drag_receipt_matches_locked(drag_record, event):
                        return self.event_counter
                    if not drag_record.get("outcome_unconfirmed") and (
                            event.get("_source_id") != event.get("_shim_instance")
                            or event.get("_shim_instance") != self._shim_transport.instance
                            or event.get("_source_lane") != "story"
                            or type(event.get("_source_seq")) is not int
                            or event.get("timeline_serial") != self._shim_timeline_serial):
                        return self.event_counter
            if etype == "load_ready":
                restoration = self.restoration
                if (restoration is None or restoration["ready"]
                        or restoration["restore_id"] != event["restore_id"]
                        or restoration["command_nonce"] != event.get("command_nonce")):
                    # A retained outbox item from a superseded load must never
                    # overwrite the current scene, including after reset.
                    return self.event_counter
            source_id = event.get("_source_id")
            source_seq = event.get("_source_seq")
            source_key = None
            if (isinstance(source_id, str)
                    and isinstance(source_seq, int)):
                source_key = (source_id, source_seq)
                if source_key in self._delivered_source_events:
                    self._delivered_source_events.move_to_end(source_key)
                    return self.event_counter
            # The bridge decides lateness: a row is late only when a later
            # position from its source was already accepted. The shim's flag
            # only says why it was resent (connection problem or restart).
            hint = event.pop("late_delivery", None)
            if (source_key is not None and etype in self._LATE_ROW_TYPES
                    and self._source_high_water.get(source_id, 0) > source_seq):
                event["late_delivery"] = "restart" if hint == "restart" else "connection"
            if etype not in ("game_state", "screenshot") and type(event.get('timeline_serial')) is int:
                self._shim_timeline_serial = max(self._shim_timeline_serial or 0, event['timeline_serial'])
            if etype in ("choice_resolved", "choice_withdrawn", "input_resolved"):
                record = self.requests_by_id.get(event.get("request_id"))
                prior_resolution = (
                    record.get("resolution") if record is not None else None
                )
                if (
                    isinstance(prior_resolution, dict)
                    and prior_resolution.get("type") == etype
                ):
                    return self.event_counter
            if (etype == "command_result"
                    and event.get("command") != "act"):
                result_nonce = event.get("nonce")
                if isinstance(result_nonce, str) and result_nonce:
                    prior_result = self._retained_command_result_locked(result_nonce, include_cancellation=False)
                    completing = (isinstance(prior_result, dict)
                        and prior_result.get("execution_pending")
                        and not event.get("execution_pending")
                        and prior_result.get("command") == event.get("command"))
                    correcting = (isinstance(prior_result, dict)
                        and prior_result.get("command_retired")
                        and prior_result.get("outcome_unconfirmed")
                        and not event.get("command_retired")
                        and not event.get("execution_pending")
                        and prior_result.get("command") == event.get("command")
                        # The synthetic retirement also carries the dispatch
                        # verdict when an earlier pending acknowledgment has
                        # outlived the admission cache. A never-sent command
                        # has neither uncertainty nor possible mutation.
                        and ((self._recent_command_nonces.get(result_nonce) or {}).get("dispatched")
                             or (prior_result.get("reason") == "timeline_superseded"
                                 and prior_result.get("mutation_may_have_applied") is True)))
                    if prior_result is not None and not (completing or correcting):
                        self._delivered_command_result_nonces[result_nonce] = dict(prior_result)
                        self._delivered_command_result_nonces.move_to_end(
                            result_nonce)
                        while len(self._delivered_command_result_nonces) > self._MAX_COMMAND_RESULT_NONCES:
                            self._delivered_command_result_nonces.popitem(last=False)
                        self.pending_commands[:] = [
                            cmd for cmd in self.pending_commands
                            if not (cmd.get("nonce") == result_nonce
                                    and cmd.get("name") == event.get("command"))
                        ]
                        return self.event_counter
            if etype == "input_resolved" and not self._record_input_outcome_locked(event):
                return self.event_counter
            if etype == "input_blocked":
                record = self._input_results.get(event.get("request_id"))
                if (not record or record.get("status") != "pending"
                        or not event.get("input_nonce")
                        or record.get("input_nonce") != event["input_nonce"]):
                    return self.event_counter
                record["blocked"] = str(event.get("reason") or "Dismiss the blocking modal to resume input.")
            # Redact before state, receipt, transaction and log diverge.
            nested = event.get("pending_request")
            if isinstance(nested, dict) and nested.get("type") == "input_request":
                event["pending_request"] = self._public_input_request_locked(nested)
            superseded_frame = False
            if etype == "load_ready" or (etype == "command_result" and event.get("command") == "back"
                                          and event.get("success") is True and not historical_back):
                superseded_frame = self._retire_nested_request_locked(event)
                if superseded_frame:
                    # Even a sanitized snapshot would clear the newer request
                    # and restore the old interaction owner.
                    historical_back = etype == "command_result"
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
            if etype == "ending" and event.get("replay") is True:
                return self.event_counter
            if etype == "ending" and event.get("basis") == "inferred" and not self._infer_endings_locked(event):
                diagnostic("[bridge] inferred ending not published (infer_endings off or adapter-declared)")
                return self.event_counter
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
                    and event.get("success") is True and not historical_back):
                self._apply_back_presentation_locked(event)
                event["decision"] = self._decision_binding_locked()

            # Track status from certain event types.
            superseded_snapshot = (
                None if historical_back else self._supersede_active_transaction_for_command_locked(event)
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
                    and self._progress_sample_current_locked(event, "inventory")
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
                    transaction_snapshot = dict(
                        self._act_transactions[event_nonce]
                    )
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
                resume_rows_by_screen = dict(
                    self._passive_overlay_rows_by_screen)
                resume_generations = dict(self._passive_overlay_generations)
                resume_row_seqs = self._passive_overlay_row_seqs
                resume_row_seqs_by_screen = dict(
                    self._passive_overlay_row_seqs_by_screen)
                self._reset_passive_overlay_state_locked()
                self._passive_overlay_resume_pending = True
                self._passive_overlay_resume_first_snapshot = True
                self._passive_overlay_resume_rows = resume_rows
                self._passive_overlay_resume_rows_by_screen = (
                    resume_rows_by_screen)
                self._passive_overlay_resume_generations = resume_generations
                self._passive_overlay_resume_row_seqs = resume_row_seqs
                self._passive_overlay_resume_row_seqs_by_screen = (
                    resume_row_seqs_by_screen)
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
                request = self._ending_request_locked(event)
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
                drag_floor = (record or {}).get("drag_render_floor")
                if (record and record.get("operation") == "drag" and drag_floor is not None
                        and record.get("transaction_state") == "applied"
                        and record.get("gesture_completed") is True and record.get("release_delivered") is True
                        and record.get("drag_render_pending") is True
                        and event.get("drag_completed_nonce") == record.get("action_nonce")
                        and source_id == event.get("_shim_instance") == self._shim_transport.instance == drag_floor[0]
                        and event.get("_source_lane") == "story"
                        and type(source_seq) is int and source_seq > drag_floor[1]
                        and event.get("timeline_serial") == self._shim_timeline_serial == drag_floor[2]
                        and record.get("reset_generation") == self.reset_generation):
                    readback = event.get("drag_readback")
                    if (isinstance(readback, dict) and not drag_result_error(readback, readback=True)
                            and all(readback.get(key) == record.get(key)
                                    for key in ("source_control_id", "target_control_id"))):
                        for key in ("final_position", "coordinate_space", "readback_status", "readback_reason"):
                            if key in readback:
                                record[key] = copy.deepcopy(readback[key])
                        # Native callback/target observations from release are
                        # evidence already held, not values to re-query or
                        # erase when final geometry becomes unavailable.
                        if record.get("computed_target_status") not in ("observed", "none"):
                            for key in ("computed_target_status", "computed_target_control_id"):
                                if key in readback:
                                    record[key] = copy.deepcopy(readback[key])
                        callbacks = readback.get("callback_observations")
                        previous = record.get("callback_observations") or []
                        if (isinstance(callbacks, list) and callbacks[:len(previous)] == previous
                                and readback.get("callback_observation_status") != "unavailable"):
                            record["callback_observations"] = copy.deepcopy(callbacks)
                            record["callback_observation_status"] = (
                                "truncated" if record.get("callback_observation_status") == "truncated"
                                else readback["callback_observation_status"])
                        if readback.get("readback_status") == "unavailable":
                            record.pop("final_position", None)
                        elif readback.get("readback_status") == "observed" and "readback_reason" not in readback:
                            # A settled snap: the release's pending reason no longer applies.
                            record.pop("readback_reason", None)
                        if record.get("computed_target_status") != "observed":
                            record.pop("computed_target_control_id", None)
                    else:
                        record.update(readback_status="unavailable", readback_reason="drag_readback_missing")
                        record.pop("final_position", None)
                    record.update(drag_render_pending=False, settled_by="drag_render_completed",
                        settle_observed=True, settle_observed_at=time.monotonic(), settled_screen=dict(event))
                    record.setdefault("settle_observed_first_at", time.monotonic())
                    record.pop("settle_observed_by", None)
                    self._touch_transaction_locked(record)
                    transaction_snapshot = dict(record)
                floor = (record or {}).get("click_render_floor")
                if (floor is not None and record.get("transaction_state") == "applied"
                        and record.get("click_render_pending") is True
                        and event.get("click_completed_nonce") == record.get("action_nonce")
                        and source_id == event.get("_shim_instance") == self._shim_transport.instance == floor[0]
                        and event.get("_source_lane") == "story"
                        and type(source_seq) is int and source_seq > floor[1]
                        and event.get("timeline_serial") == self._shim_timeline_serial == floor[2]
                        and record.get("reset_generation") == self.reset_generation
                        and record.get("interaction_type") != "choice"
                        and not record.get("story_entry")):
                    # A nonce-owned frame captured after execution completes a
                    # synchronous screen click even if its controls are unchanged.
                    record["settle_observed"] = True
                    record["settle_observed_at"] = time.monotonic()
                    record.setdefault("settle_observed_first_at", time.monotonic())
                    record.pop("settle_observed_by", None)
                    record["click_render_pending"] = False
                    if record.get("operation") == "adjust":
                        readback = event.get("adjustment_readback")
                        if (isinstance(readback, dict)
                                and readback.get("control_id") == record.get("control_id")):
                            # Only this nonce-owned, post-execution frame can
                            # confirm the rebuilt slider. It cannot replace the
                            # requested/applied values from the execution receipt.
                            for key in ("observed_value", "readback_status", "readback_reason"):
                                if key in readback:
                                    record[key] = readback[key]
                                else:
                                    record.pop(key, None)
                        else:
                            record.update(readback_status="unavailable",
                                          readback_reason="adjustment_readback_missing")
                            record.pop("observed_value", None)
                    record["settled_screen"] = dict(event)
                    record["settled_by"] = "click_render_completed"
                    self._touch_transaction_locked(record)
                    transaction_snapshot = dict(record)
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
                canceled_transaction_snapshots.extend(
                    self._cancel_stale_queued_acts_locked()
                )

            if (etype == "command_result"
                    and event.get("command") != "act"):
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
                            if (not event.get("command_retired")
                                    and (accepted.get("cancelled_result") or {}).get("outcome_unconfirmed")):
                                accepted.pop("cancelled_result", None)
                    while (len(self._delivered_command_result_nonces)
                           > self._MAX_COMMAND_RESULT_NONCES):
                        self._delivered_command_result_nonces.popitem(last=False)

            if source_key is not None:
                self._delivered_source_events[source_key] = None
                while (len(self._delivered_source_events)
                       > self._MAX_SOURCE_EVENTS):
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
        """Mark the anomaly latch resolved on story progress.

        Called from push_event for streamed story events and from
        set_pending_request for the menu/input requests the shim delivers
        through /request (they never pass through push_event). Caller
        holds the lock.
        """
        if (
            (etype in _ANOMALY_RESOLVING_EVENTS
             or (etype == "exception_screen_closed"
                 and (self.anomaly_flag or {}).get("kind") == "renpy_exception"))
            and self.anomaly_flag is not None
            and "_resolved_at" not in self.anomaly_flag
        ):
            resolved = dict(self.anomaly_flag)
            resolved["_resolved_at"] = time.time()
            resolved["_resolved_by"] = etype
            resolved["_resolved_seq"] = seq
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
                resolution = self._choice_resolution_locked(request_decision_id(request))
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
                if self._terminal_input_locked(request.get("id")):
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
                (
                    event_nonce,
                    gate_revoked,
                ) = self._record_transaction_event_locked(request)
                if event_nonce:
                    transaction_event = (event_nonce, dict(request))
                    if gate_revoked:
                        transaction_snapshot = dict(
                            self._act_transactions[event_nonce]
                        )
                if confirmation_event is not None and confirmation_event[2] and transaction_snapshot is None:
                    transaction_snapshot = dict(self._act_transactions[confirmation_event[0]])
                self.transcript.append(request)
                self._log_event(request)
                if req_id:
                    self.requests_by_id[req_id] = {
                        "request": self._request_identity(request),
                        "resolution": None,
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
                canceled_transaction_snapshots.extend(
                    self._cancel_stale_queued_acts_locked()
                )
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

    def _retire_request_ended_by_story_entry_locked(
        self, record: dict, event: dict,
    ) -> None:
        """Drop the menu a story-entering screen button just killed.

        A screen button whose click runs script (a map destination, Start)
        ends the Ren'Py interaction that was showing the menu, so the
        choice_request that was pending when the act was ACCEPTED is dead
        the moment the shim reports the click applied.  Nothing else clears
        it in time: no choice_resolved arrives (it was not a choice), and the
        narration auto-clear only fires on the arrival prose -- which is the
        same event the act settles on -- so a state() between the click and
        the successor menu rendered the old village list under the new
        location (Roadwarden: a Gale Rocks menu over a Creeks footer, three
        times in one run).

        Retire the decision captured at acceptance, including a resync
        of it. A genuine successor and its action remain untouched.
        """
        if event.get("resolved_as") != "button":
            return
        if not (event.get("story_entry") or event.get("_story_entry")):
            return
        initial_id = record.get("initial_request_id")
        if not initial_id:
            return
        pending = self.pending_request
        entry = self.requests_by_id.get(initial_id) or {}
        request = entry.get("request")
        if entry.get("resolution"):
            return
        if pending and (pending.get("id") == initial_id or (
                pending.get("type") == "choice_request" and request
                and request.get("type") == "choice_request"
                and request_decision_id(pending) == request_decision_id(request))):
            if self.pending_action is not None:
                return
            request = pending
        elif not request or request.get("type") != "choice_request":
            return
        self.event_counter += 1
        retirement = {
            "type": "pending_request_retired",
            "request_id": initial_id,
            "action_nonce": record.get("action_nonce"),
            "reason": "story_entry_button",
            "timestamp": time.time(),
            "_seq": self.event_counter,
        }
        self._resolve_request_locked(request, retirement)
        self._log_event(retirement)

    def get_pending_request(self) -> dict | None:
        with self._lock:
            if self._restoration_pending_locked():
                return None
            if self.pending_action is not None:
                return None
            return self.pending_request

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
        request_id = event.get("request_id")
        if not isinstance(request_id, str) or type(event.get("success")) is not bool:
            return False
        record = self._input_results.get(request_id)
        request = self.pending_request
        masked = bool((record or {}).get("masked") or (
            request and request.get("id") == request_id and request.get("masked") is True))
        if event["success"] and not masked and not isinstance(event.get("value"), str):
            return False
        if record is not None:
            native_without_delivery = (not event.get("input_nonce")
                                       and (event.get("resolved_by") == "user"
                                            or event["success"] is False))
            if (record["status"] != "pending"
                    or (event.get("input_nonce") != record["input_nonce"] and not native_without_delivery)):
                return False
        else:
            request = self.pending_request
            if (request is None or request.get("id") != request_id
                    or request.get("type") != "input_request" or event.get("input_nonce")):
                return False
            record = {"request_id": request_id, "input_nonce": None,
                      "instance_id": self.instance_id, "reset_generation": self.reset_generation,
                      "submitted_text": None}
        # A newly masked field can cancel an originally public attempt.
        # Redact the completion without rewriting the accepted identity.
        private = masked or event.get("masked") is True
        if private:
            event["masked"] = True
            event.pop("value", None)
        if masked:
            record["masked"] = True
        if event.get("external_link_returned"):
            if private:
                event["urls"] = ["[masked]"]
            record.update(external_link_returned=True, opened=False, urls=list(event["urls"]))
            if event.get("outcome_unconfirmed") is True:
                record["outcome_unconfirmed"] = True
        record.update(status="resolved" if event["success"] else "cancelled",
                      value=event.get("value"), resolved_by=event.get("resolved_by"),
                      reason=event.get("reason"))
        if event["success"] and event.get("ended_while_typing") is True:
            record["ended_while_typing"] = True
        if event["success"] and private and event.get("text_altered") is True:
            record["text_altered"] = True
        if event["success"] and event.get("screen_open") is True:
            # A screen input was filled but its screen is still open; the
            # agent must use the screen's own confirm control.
            record.update(screen_open=True, next_step=str(event.get("next_step") or ""))
        if not event["success"] and event.get("outcome_unconfirmed") is True:
            # Enter ran, then the field changed: not a cancellation before
            # submission, and not a confirmed result either.
            record["outcome_unconfirmed"] = True
        record.pop("blocked", None)
        self._remember_input_locked(request_id, record)
        return True

    def get_input_result(self, request_id: str, attempt_id=None) -> dict:
        with self._lock:
            record = self._input_results.get(request_id)
            if record is None:
                available = (self._slot_phase == SlotLifecycle.OPEN and not self._restoration_pending_locked()
                             and self.pending_request is not None
                             and self.pending_request.get("id") == request_id
                             and self.pending_request.get("type") == "input_request")
                record = {"request_id": request_id, "instance_id": self.instance_id,
                          "reset_generation": self.reset_generation,
                          "status": "available" if available else "unknown"}
            return dict(public_input_record(record), current_instance_id=self.instance_id,
                        current_reset_generation=self.reset_generation,
                        **({'attempt_matches': bool(attempt_id and secrets.compare_digest(str(attempt_id).encode('utf-8'), str(record.get('attempt_id') or '').encode('utf-8')))}
                           if record.get('masked') and record.get('input_nonce') else {}),
                        success=record["status"] == "resolved")

    def _submit_input_locked(self, action: dict) -> tuple[bool, str]:
        request_id = action.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            return False, "Input requires a request_id."
        text = str(action.get("text", action.get("value", "")))
        prior = self._input_results.get(request_id)
        if prior is not None:
            if any(action.get(key) != prior.get(key) for key in ('instance_id', 'reset_generation')):
                return False, 'This input belongs to a different timeline.'
            if prior.get('masked'):
                if not action.get('attempt_id') or not secrets.compare_digest(
                        str(action['attempt_id']).encode('utf-8'), str(prior.get('attempt_id') or '').encode('utf-8')):
                    return False, 'This request belongs to a different input attempt.'
            elif prior.get("submitted_text") != text:
                return False, "Input request already has another submitted value."
            # Observation only: never put a completed or superseded input on
            # a new timeline, even when the acceptance response was lost.
            return True, "Input already accepted; observe its native outcome."
        if (action.get("instance_id") != self.instance_id
                or type(action.get("reset_generation")) is not int
                or action["reset_generation"] != self.reset_generation):
            return False, "Input instance or reset generation is stale or missing."
        request = self.pending_request
        if (request is None or request.get("id") != request_id
                or request.get("type") != "input_request"):
            return False, "No matching pending input request."
        if request.get('masked') and (not isinstance(action.get('attempt_id'), str)
                or len(action['attempt_id']) != 32 or any(c not in '0123456789abcdef' for c in action['attempt_id'])):
            return False, 'Masked input requires a random attempt_id (32 hex characters).'
        action.update(text=text, input_nonce=secrets.token_hex(16), submitted_at=time.time())
        self.pending_action = dict(action)
        self._remember_input_locked(request_id, {
            "request_id": request_id, "input_nonce": action["input_nonce"],
            "instance_id": self.instance_id, "reset_generation": self.reset_generation,
            "status": "pending", "submitted_text": text, "masked": request.get("masked") is True,
            "attempt_id": action.get('attempt_id'),
        })
        return True, "Input accepted; waiting for native completion."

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
    # Rows a result tells as story or a change; only these can be late.
    _LATE_ROW_TYPES = frozenset({"dialogue", "narration", "notification", "screen_text", "auto_skipped",
                                 "user_choice", "inventory_update", "stats_update"})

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
        body = body or {}
        if read or route in {'/command-result', '/visual-history'}:
            return 'read'
        if route in {'/event', '/request', '/reset'} and '_shim_instance' in body:
            if self._shim_transport.check(route, body) in {
                    'duplicate_shim_position', 'expired_shim_position',
                    'stale_screenshot_position', 'retired_shim_instance'}:
                return 'replay'
            fence_source = getattr(self._generation_fence, 'source', None)
            if (route == '/reset' and fence_source and all(body.get(key) == fence_source.get(key)
                    for key in ('_shim_instance', '_source_id', '_source_seq', '_source_lane'))):
                return 'replay'
        nonce = body.get('nonce')
        if route == '/command' and isinstance(nonce, str):
            if ((body.get('name') == 'act' and (nonce in self._act_transactions
                                              or nonce in self._offloaded_transaction_nonces))
                    or (body.get('name') != 'act' and nonce in self._recent_command_nonces)):
                return 'replay'
        if route == '/act' and body.get('type') == 'input':
            if isinstance(body.get('request_id'), str) and body['request_id'] in self._input_results:
                return 'replay'
        if route == '/event':
            restore_id = body.get('restore_id')
            fence_event = getattr(self._generation_fence, 'load_event', None) or {}
            if (isinstance(restore_id, str) and body.get('type') == 'game_resumed'
                    and (self._known_restoration_locked(restore_id)
                         or restore_id == fence_event.get('restore_id'))):
                return 'replay'
            position = (body.get('_source_id'), body.get('_source_seq'))
            if isinstance(position[0], str) and type(position[1]) is int:
                if position in self._delivered_source_events:
                    return 'replay'
        if route == '/reset' and body.get('origin') == 'client':
            request_id = body.get('request_id')
            if isinstance(request_id, str) and (request_id in self._client_reset_receipts or (
                    self._generation_fence is not None
                    and request_id == self._generation_fence.record.get('reset_request_id'))):
                return 'replay'
        return 'mutation'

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

    def _command_replay_window_matches_locked(self, command: dict) -> bool:
        """Absence is proof while all admissions after the first send survive.

        The wire's replay epoch is an admission position. Evicting an older
        identity cannot invalidate a later sender's proof; forgetting an
        admission after that position must invalidate it. A retry never
        refreshes its original instance, generation or position.
        """
        return (command.get('instance_id') == self.instance_id
                and type(command.get('reset_generation')) is int
                and command['reset_generation'] == self.reset_generation
                and type(command.get('command_replay_epoch')) is int
                and self._command_replay_floor <= command['command_replay_epoch']
                    <= self._command_replay_epoch)

    def _submit_command_serialized(self, command: dict, *, ack: dict | None = None) -> tuple[bool, str]:
        """
        External client submits a game command (start, save, load, rollback, quit).
        Returns (success, message).

        Commands are queued FIFO (bounded).  When the queue is full the
        submission is REJECTED so the caller knows the command was not
        accepted — the old behaviour overwrote the previous command,
        whose caller had already received a success response.
        """
        with self._lock:
            if 'nonce' in command and (not isinstance(command['nonce'], str) or not command['nonce'].strip()):
                if ack is not None:
                    ack.update(reason='invalid_command_nonce', accepted=False,
                               delivery=DELIVERY_NOT_SENT, execution_applied=False)
                return False, 'Command nonce must be a nonempty string when supplied.'
            cmd_name = command.get("name", "")
            if cmd_name == 'act':
                return False, 'Act requires transactional submission with a nonce and reset_generation.'
            if not cmd_name:
                return False, "Missing 'name' field in command."
            if cmd_name == "back" and (not isinstance(command.get("nonce"), str) or not command["nonce"]):
                return False, "Back requires a command nonce."
            if cmd_name not in {"load", "back"} and not command.get("nonce"):
                command = dict(command, nonce=secrets.token_hex(16))
            def reject_load(reason: str, message: str) -> tuple[bool, str]:
                if ack is not None:
                    ack.update(reason=reason, command_nonce=command.get("nonce"), retry_safe=False,
                               delivery=DELIVERY_NOT_SENT, accepted=False)
                    if reason != "load_already_applied":
                        ack["execution_applied"] = False
                return False, message

            def reject_superseded_load(nonce: str) -> tuple[bool, str]:
                # The invalidation record says whether the load was ever
                # handed to the shim; the ack carries that evidence.
                result = load_superseded_result(nonce, self._restoration_invalidations.values())
                if ack is not None:
                    ack.update({key: result[key] for key in (
                        "reason", "command_nonce", "retry_safe", "mutation_may_have_applied",
                        "outcome_unconfirmed", "delivery", "execution_applied") if key in result})
                return False, result["error"]

            if cmd_name == "load":
                if not isinstance(command.get("nonce"), str) or not command["nonce"]:
                    return reject_load("missing_nonce", "Load requires a command nonce.")
                if not isinstance(command.get("instance_id"), str) or not command["instance_id"]:
                    return reject_load("missing_instance", "Load requires a game instance identity.")
                if type(command.get("reset_generation")) is not int:
                    return reject_load("missing_generation", "Load requires an integer reset generation.")
            # Idempotency: a command carrying a nonce we already accepted is a
            # transport-timeout replay (the first POST enqueued fine but its
            # HTTP response was lost, so the client re-sent the SAME logical
            # command).  Return the ORIGINAL success ack without enqueuing
            # again — enqueuing a duplicate would double-apply the act once the
            # shim polls.  Nonce-less commands skip this entirely.
            nonce = command.get("nonce")
            if nonce:
                if self._command_nonce_conflict_locked(cmd_name, nonce):
                    if ack is not None:
                        ack.update(reason='nonce_family_mismatch', command_nonce=nonce, retry_safe=False,
                                   delivery=DELIVERY_NOT_SENT, execution_applied=False, accepted=False)
                    return False, 'Command nonce was already used for an action transaction.'
                prior_record = self._recent_command_nonces.get(nonce)
                if prior_record is not None:
                    self._recent_command_nonces.move_to_end(nonce)
                    if (cmd_name == "back" and prior_record.get("back_identity")
                            != (self.instance_id, self.reset_generation, self._back_epoch)):
                        if ack is not None:
                            # This replay adds nothing; the original admission
                            # may have run before the timeline moved on.
                            ack.update(reason="back_timeline_superseded", command_nonce=nonce,
                                       accepted=False, retry_safe=False, outcome_unconfirmed=True,
                                       mutation_may_have_applied=True)
                        return False, "Back command belongs to a superseded game timeline."
                    signature = _command_replay_signature(command)
                    if signature != prior_record.get("signature"):
                        if cmd_name == "load":
                            return reject_load("load_retry_payload_mismatch", "Load nonce was already used for another command or argument set.")
                        if ack is not None:
                            # The nonce's original payload was admitted and may have run.
                            ack.update(reason="command_retry_payload_mismatch", command_nonce=nonce,
                                       accepted=False, retry_safe=False, outcome_unconfirmed=True,
                                       mutation_may_have_applied=True)
                        return False, (
                            "Command nonce was already used for a different "
                            "command or argument set."
                        )
                    if prior_record.get("cancelled_result"):
                        if cmd_name == "load":
                            cancelled = prior_record["cancelled_result"]
                            rejected = reject_load(
                                "load_superseded_before_dispatch" if cancelled.get("delivery") == DELIVERY_NOT_SENT
                                else "load_superseded", cancelled["error"])
                            if ack is not None:
                                # Keep the retired receipt's dispatch evidence.
                                ack.update({key: cancelled[key] for key in (
                                    "retry_safe", "mutation_may_have_applied", "outcome_unconfirmed",
                                    "delivery", "execution_applied") if key in cancelled})
                            return rejected
                        # Return the original admission plus its retained
                        # terminal receipt; never create another queue entry.
                        return tuple(prior_record["result"])
                    prior = tuple(prior_record["result"])
                    if cmd_name == 'load' and ack is not None:
                        ack['start_seq'] = prior_record.get('start_seq')
                    if self._generation_fence is not None or self._slot_phase != SlotLifecycle.OPEN:
                        # No recovery requeue across a pending timeline change.
                        return prior
                    if cmd_name == "load":
                        # Native load advances the generation. Its original
                        # nonce remains observable but cannot execute anew.
                        if any(record.get("command_nonce") == nonce for record in self._restoration_invalidations.values()):
                            return reject_superseded_load(nonce)
                        if (any(record.get("command_nonce") == nonce for record in self._load_applied_receipts.values())
                                or (self.restoration and self.restoration.get("command_nonce") == nonce)):
                            return prior
                        if (command["instance_id"] != self.instance_id
                                or command["reset_generation"] != self.reset_generation):
                            # The shim can reset the bridge before publishing
                            # its successful load receipt/begin. That epoch
                            # edge alone proves neither failure nor safe replay.
                            # Keep the accepted nonce observable without putting
                            # another execution onto the new timeline.
                            return prior
                    if isinstance(self._delivered_command_result_nonces.get(nonce), dict):
                        # Load supersession must win over its older receipt.
                        # Otherwise retained evidence never needs re-execution.
                        return prior
                    if any(
                        queued.get("nonce") == nonce
                        for queued in self.pending_commands
                    ):
                        return prior
                    # Generic commands stay leased until a receipt or timeline
                    # retirement removes them. Absence from this queue is never
                    # permission to execute again: the shim's cache can expire.
                    return prior
            if ('command_replay_epoch' in command
                    and not self._command_replay_window_matches_locked(command)):
                if ack is not None:
                    ack.update(reason='command_replay_window_expired', command_nonce=nonce,
                               outcome_unconfirmed=True, mutation_may_have_applied=True,
                               confirmed=False, pending=False, retry_safe=False)
                return False, 'Original command replay window expired; inspect state before deciding what to do next.'
            if self.lifecycle == SlotLifecycle.CLOSED:
                if ack is not None:
                    ack.update(reason="slot_closed", accepted=False, retry_safe=False,
                               delivery=DELIVERY_NOT_SENT, execution_applied=False)
                return False, 'Slot is closed.'
            self._admit_request_locked('/command', command)
            if self._stream_closed_locked():
                if ack is not None:
                    ack.update(reason='stream_closed', accepted=False, retry_safe=False,
                               delivery=DELIVERY_NOT_SENT, execution_applied=False,
                               mutation_may_have_applied=False)
                return False, self._STREAM_CLOSED_MESSAGE
            if cmd_name in {"input", "advance", "choose"} and self._restoration_pending_locked():
                if ack is not None:
                    ack.update(reason="load_presentation_pending", accepted=False, retry_safe=True,
                               delivery=DELIVERY_NOT_SENT, execution_applied=False)
                return False, "Loaded presentation is not ready."
            if cmd_name == "load":
                # Validate and enqueue under the same state/admission locks;
                # the client's preflight alone cannot prevent a reset race.
                if command["instance_id"] != self.instance_id:
                    return reject_load("stale_game_instance", "Game instance changed before load submission.")
                if command["reset_generation"] != self.reset_generation:
                    return reject_load("stale_generation", "Game timeline changed before load submission.")
                if any(record.get("command_nonce") == nonce for record in self._restoration_invalidations.values()):
                    return reject_superseded_load(nonce)
                if (any(record.get("command_nonce") == nonce for record in self._load_applied_receipts.values())
                        or (self.restoration and self.restoration.get("command_nonce") == nonce)):
                    return reject_load("load_already_applied", "Load has retained execution evidence; observe the existing restoration.")
            if self._retained_command_result_locked(nonce) is not None:
                # A delayed receipt can arrive after both bounded caches expired.
                # It proves an outcome, but cannot validate a new retry payload.
                if ack is not None:
                    ack.update(reason="command_retry_identity_unavailable",
                               command_nonce=nonce, retry_safe=False,
                               outcome_unconfirmed=True, mutation_may_have_applied=True)
                return False, ("Command retry payload cannot be verified because its command "
                               "identity is no longer retained. Inspect state before a new command.")
            if len(self.pending_commands) >= self._MAX_PENDING_COMMANDS:
                queued = [c.get("name", "?") for c in self.pending_commands]
                # A full queue is retryable — do NOT record the nonce, so a
                # later retry with the same nonce can still enqueue once the
                # shim drains the backlog.
                if ack is not None:
                    ack.update(reason="queue_full", accepted=False, retry_safe=True,
                               delivery=DELIVERY_NOT_SENT, execution_applied=False)
                return (
                    False,
                    "Command queue is full ({} pending: {}). The game is not "
                    "consuming commands; retry once it catches up.".format(
                        len(queued), ", ".join(queued)
                    ),
                )
            self.pending_commands.append(command)
            result = (True, f"Command '{cmd_name}' submitted.")
            if nonce:
                self._command_replay_epoch += 1
                signature = _command_replay_signature(command)
                self._recent_command_nonces[nonce] = {
                    "signature": signature,
                    "result": result,
                    "dispatched": False,
                    "admission": self._command_replay_epoch,
                    "queued_at": time.monotonic(),
                    "queued_behind": len(self.pending_commands) > 1,
                }
                if cmd_name == 'load':
                    # A later observer must distinguish retained history from
                    # boundaries that followed this original admission.
                    from .save_names import load_retry_args
                    identity = load_retry_args(command.get("args"))
                    if "slot" in identity:
                        # Keep slot as the display fallback until the native
                        # receipt supplies the actual filename.
                        identity["requested_slot"] = identity["slot"]
                    elif identity:
                        identity["load_latest"] = True
                    self._recent_command_nonces[nonce].update(
                        start_seq=self.event_counter, load_identity=identity)
                    if ack is not None:
                        ack['start_seq'] = self.event_counter
                if cmd_name == "back":
                    self._recent_command_nonces[nonce]["back_identity"] = (
                        self.instance_id, self.reset_generation, self._back_epoch)
                self._trim_command_admissions_locked()
            return result

    def _trim_command_admissions_locked(self) -> None:
        if len(self._recent_command_nonces) <= self._MAX_COMMAND_NONCES:
            return
        pinned = {item.get("nonce") for item in self.pending_commands}
        pinned.update(self._delivered_command_result_nonces)
        # A load handoff can outlive both its queue lease and its receipt,
        # including across its preliminary reset. Bound its own window.
        pending_loads = [key for key, record in self._recent_command_nonces.items()
                         if record.get("execution_pending") and "load_identity" in record]
        pinned.update(pending_loads[-self._MAX_COMMAND_RESULT_NONCES:])
        for key in list(self._recent_command_nonces):
            if len(self._recent_command_nonces) <= self._MAX_COMMAND_NONCES:
                break
            if key not in pinned:
                forgotten = self._recent_command_nonces.pop(key)
                self._command_replay_floor = max(
                    self._command_replay_floor,
                    forgotten.get("admission", self._command_replay_epoch))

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
                success, message = self._submit_command_serialized(
                    command, ack=ack)
                with self._lock:
                    receipt = self._retained_command_result_locked(command.get("nonce"))
                    if success and isinstance(receipt, dict):
                        ack["command_result"] = self._command_result_view_locked(dict(receipt))
                    elif (success and command.get('nonce') in self._recent_command_nonces
                          and not any(item.get('nonce') == command.get('nonce')
                                              for item in self.pending_commands)):
                        return False, "The accepted command's outcome is unavailable; it will not execute again. Inspect state before deciding what to do next.", {
                            'reason': 'command_result_unavailable', 'command_nonce': command.get('nonce'),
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
        """A retry is a read, even after all bounded identity evidence expires.

        Omitted args request the outcome by identity. Supplied args must match
        the accepted payload; a receipt alone cannot prove that payload.
        Nothing here changes a lease, retention order or the command queue.
        """
        name, nonce = command.get('name'), command.get('nonce')
        if (not isinstance(name, str) or not name or name == 'act'
                or not isinstance(nonce, str) or not nonce.strip()
                or set(command) - {'name', 'nonce', 'args', 'instance_id',
                                  'reset_generation', 'command_replay_epoch'}
                or ('args' in command and not isinstance(command['args'], dict))):
            return False, 'Receipt observation requires a command name and nonce.', {}

        def unknown(reason):
            return False, ('The original command outcome cannot be verified. '
                           'It will not execute again; inspect state before deciding what to do next.'), dict(
                reason=reason, command_nonce=nonce, outcome_unconfirmed=True,
                mutation_may_have_applied=True, confirmed=False, pending=False,
                retry_safe=False, submission_attempted=False)

        with self._lock:
            if self._command_nonce_conflict_locked(name, nonce):
                return False, 'Command nonce was already used for an action transaction.', dict(
                    reason='nonce_family_mismatch', command_nonce=nonce, retry_safe=False)
            prior = self._recent_command_nonces.get(nonce)
            receipt = self._retained_command_result_locked(nonce)
            load_identity = {}
            if prior is not None:
                accepted = json.loads(prior['signature'])
                if (accepted.get('name') != name or ('args' in command
                        and json.dumps(accepted.get('args') or {}, sort_keys=True, ensure_ascii=False, default=str)
                        != json.dumps(_command_replay_args(name, command['args']), sort_keys=True,
                                      ensure_ascii=False, default=str))):
                    return False, 'Command nonce was already used for a different command or argument set.', dict(
                        reason='command_retry_payload_mismatch', command_nonce=nonce, retry_safe=False)
                if name == 'load':
                    # Payload proof for a stateless observer, not an envelope
                    # it may resubmit with fresh admission pins.
                    load_identity = dict(command_args=accepted.get('args') or {},
                                         instance_id=accepted.get('instance_id'),
                                         start_generation=accepted.get('reset_generation'),
                                         start_seq=prior.get('start_seq'))
            elif receipt is None and 'command_replay_epoch' in command:
                if self._command_replay_window_matches_locked(command):
                    return False, 'Command was not received; resend the original envelope with the same nonce.', dict(
                        reason='command_not_received', command_nonce=nonce,
                        accepted=False, mutation_may_have_applied=False,
                        outcome_unconfirmed=False, confirmed=True, pending=False,
                        retry_safe=True, submission_attempted=False)
                return unknown('command_replay_window_expired')
            elif 'args' in command:
                return unknown('save_retry_identity_unavailable' if name == 'save'
                               else 'command_retry_identity_unavailable')
            if isinstance(receipt, dict):
                if receipt.get('command') != name:
                    return False, 'Command nonce was already used for a different command or argument set.', dict(
                        reason='command_retry_payload_mismatch', command_nonce=nonce, retry_safe=False)
                landing = self._rewind_landings.get(nonce) if name == 'rewind' else None
                return True, 'Retained command result.', dict(
                    command_result=self._command_result_view_locked(dict(receipt)), **load_identity,
                    **({'rewind_landing': copy.deepcopy(landing)} if landing is not None else {}))
            # A native load can reset the bridge between handoff and its
            # final result. The reset clears the queue and provisional receipt
            # while the original admission still owns the transfer.
            # A native success awaiting game_resumed can also outlive both
            # generic caches. Its restoration evidence still owns the nonce.
            load_in_flight = name == 'load' and (
                (prior and prior.get('execution_pending'))
                or (self.restoration and self.restoration.get('command_nonce') == nonce
                    and not (self.restoration.get('ready') and self.restoration.get('applied')))
                or any(row.get('command_nonce') == nonce for row in self._load_applied_receipts.values()))
            if load_in_flight or (prior is not None and any(
                    item.get('nonce') == nonce for item in self.pending_commands)):
                return True, 'Original command is still pending.', dict(command_nonce=nonce, pending=True,
                                                                        **load_identity)
            return unknown('command_result_unavailable' if prior is not None
                           else 'command_retry_identity_unavailable')

    @staticmethod
    def _act_payload_signature(command):
        payload = {key: value for key, value in command.items()
                   if key not in ("nonce", "_invocation", "decision_expires_at")}
        return hashlib.sha256(json.dumps(payload, sort_keys=True,
            ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")).hexdigest()

    def _accept_act_transaction(
        self, command: dict, nonce: str,
    ) -> tuple[bool, str, dict[str, Any]]:
        fingerprint = command.get("request_fingerprint")
        if fingerprint is not None and (not isinstance(fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None):
            return False, "Invalid original action request fingerprint.", {
                "action_nonce": nonce, "transaction_state": "rejected",
                "pending": False, "reason": "invalid_payload"}
        lifecycle_snapshots: list[dict[str, Any]] = []
        invocation = self._sanitize_act_invocation(
            command.get("_invocation"))
        shim_command = dict(command, args=dict(command.get("args") or {}))
        shim_command.pop("_invocation", None)
        payload_signature = self._act_payload_signature(shim_command)
        # Refuse new work without reading or flushing unrelated journal work.
        with self._lock:
            if self._command_nonce_conflict_locked('act', nonce):
                return False, 'Action nonce was already used for another command.', dict(
                    action_nonce=nonce, transaction_state='rejected', pending=False,
                    reason='nonce_family_mismatch')
            if self.lifecycle == SlotLifecycle.CLOSED and self._request_kind_locked('/command', command) == 'mutation':
                return False, 'Slot is closed.', dict(action_nonce=nonce,
                    transaction_state='rejected', pending=False, reason='slot_closed')
            self._admit_request_locked('/command', command)
        # Deduplication must survive the registry bound: a retry of a nonce
        # whose record was spilled to the journal has to return the ORIGINAL
        # transaction, not mint a second action_id and apply the choice twice.
        # This is a set-membership check for every ordinary act; only a real
        # spilled-nonce retry pays for the journal read.
        try:
            self._rehydrate_transaction_from_journal(nonce)
        except TransactionJournalError:
            return False, "Could not read prior action transaction.", {
                "action_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "pending": True,
                "reason": "storage_error",
            }
        # A prior attempt may have made a terminal correction in memory after
        # its durable acceptance (for example, a stale-surface rejection) but
        # failed to append that correction. Do not deduplicate against memory
        # until disk has caught up, or a restart could still apply an action
        # whose retry was told it had failed.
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
            prior = self._act_transactions.get(nonce)
            if prior is not None:
                prior_signature = prior.get("payload_signature")
                if prior_signature is None and isinstance(prior.get("command"), dict):
                    prior_signature = self._act_payload_signature(prior["command"])
                if prior_signature != payload_signature:
                    return False, "Action nonce was already used for a different action.", {
                        "action_nonce": nonce, "transaction_state": "rejected",
                        "pending": False, "reason": "act_retry_payload_mismatch",
                    }
                prior_view = self._transaction_view_locked(
                    prior, deduplicated=True)
                if prior.get("transaction_state") in {"failed", "rejected"}:
                    return False, str(
                        prior.get("error") or "Action was not accepted."
                    ), prior_view
                return True, "Action already accepted.", prior_view
            if self.lifecycle == SlotLifecycle.CLOSED:
                return False, 'Slot is closed.', dict(action_nonce=nonce,
                    transaction_state='rejected', pending=False, reason='slot_closed')
            self._admit_request_locked('/command', command)
            if self._stream_closed_locked():
                return False, self._STREAM_CLOSED_MESSAGE, dict(action_nonce=nonce,
                    transaction_state='rejected', pending=False, reason='stream_closed')
            # An exact retry is an outcome lookup, not new admission. The
            # generation guard applies only after nonce-first deduplication.
            if supplied_generation != self.reset_generation:
                return False, "Stale reset generation.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "stale_generation",
                    "reset_generation": supplied_generation,
                    "current_reset_generation": self.reset_generation,
                }
            if (command.get("instance_id") is not None
                    and command["instance_id"] != self.instance_id):
                return False, "Game instance changed before submission.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "stale_game_instance",
                }
            decision = command.get("args", {}).get("decision")
            decision_deadline = _bridge_expiry_deadline(command.get('decision_expires_at'))
            if decision_deadline is None:
                # A queued act never waits forever, even from a client that
                # sent no expiry.
                decision_deadline = time.monotonic() + self._QUEUED_COMMAND_MAX_AGE
            if isinstance(decision, dict) and not isinstance(decision.get("target_occurrences"), dict):
                return False, 'The decision is missing its occurrence evidence. Read state again.', {
                    'action_nonce': nonce, 'transaction_state': 'rejected',
                    'pending': False, 'reason': 'invalid_decision',
                }
            if not self._act_decision_current_locked(command, deadline=decision_deadline):
                return False, 'The decision changed before submission.', {
                    'action_nonce': nonce, 'transaction_state': 'rejected',
                    'pending': False, 'reason': 'timeline_superseded',
                }
            if self._restoration_pending_locked():
                return False, "Loaded presentation is not ready.", {
                    "action_nonce": nonce, "transaction_state": "rejected",
                    "pending": False, "reason": "load_not_ready",
                }
            # Never block on a transaction that only LOOKS in flight: settle
            # what has gone quiet, and expire leases the shim never answered.
            finalized = self._finalize_active_transaction_if_quiet_locked()
            if finalized is not None:
                lifecycle_snapshots.append(finalized)
            lifecycle_snapshots.extend(self._expire_stale_transactions_locked())

        # Lifecycle transitions performed while deciding whether the channel
        # is free must be durable even when this submission is later rejected
        # (for example because the legacy command queue is full). Keep failed
        # snapshots for the next submission attempt.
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
            # Reset/free and every command submission share _act_submit_lock,
            # but event ingestion can still settle a transaction while the
            # journal write runs. Re-read authoritative state before building
            # and persisting the new acceptance.
            if self.lifecycle == SlotLifecycle.CLOSED:
                return False, "Slot is closed.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "slot_closed",
                }
            if supplied_generation != self.reset_generation:
                return False, "Stale reset generation.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "stale_generation",
                    "reset_generation": supplied_generation,
                    "current_reset_generation": self.reset_generation,
                }
            prior = self._act_transactions.get(nonce)
            if prior is not None:
                prior_signature = prior.get("payload_signature")
                if prior_signature is None and isinstance(prior.get("command"), dict):
                    prior_signature = self._act_payload_signature(prior["command"])
                if prior_signature != payload_signature:
                    return False, "Action nonce was already used for a different action.", {
                        "action_nonce": nonce, "transaction_state": "rejected",
                        "pending": False, "reason": "act_retry_payload_mismatch",
                    }
                prior_view = self._transaction_view_locked(
                    prior, deduplicated=True)
                if prior.get("transaction_state") in {"failed", "rejected"}:
                    return False, str(
                        prior.get("error") or "Action was not accepted."
                    ), prior_view
                return True, "Action already accepted.", prior_view
            if not self._act_decision_current_locked(command, deadline=decision_deadline):
                return False, 'The decision changed before submission.', {
                    'action_nonce': nonce, 'transaction_state': 'rejected',
                    'pending': False, 'reason': 'timeline_superseded',
                }
            in_flight = next((
                record for record in self._act_transactions.values()
                if int(record.get("reset_generation", -1)) == self.reset_generation
                and self._transaction_holds_admission_locked(record)
            ), None)
            if in_flight is not None:
                retry_after = None
                if in_flight.get("transaction_state") == "applied":
                    hold_until = self._admission_hold_expiry_locked(in_flight)
                    if hold_until is not None:
                        retry_after = max(0.0, hold_until - time.monotonic())
                blocked_unconfirmed = in_flight.get("reason") == "shim_result_unconfirmed"
                message = ("Prior action outcome is unconfirmed. Recover delivery and wait on its nonce, "
                           "or ask the game owner to stop and relaunch if unresponsive. Do not repeat the action."
                           if blocked_unconfirmed else "Another action is still in flight.")
                return False, message, {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "action_recovery_required" if blocked_unconfirmed else "action_in_flight",
                    **({"recovery_required": True, "retry_safe": False} if blocked_unconfirmed else {}),
                    "blocking_action_id": in_flight.get("action_id"),
                    "blocking_transaction_state": in_flight.get(
                        "transaction_state"),
                    # When the blocker is applied and its outcome has been
                    # observed, the bridge knows EXACTLY when it stops holding
                    # the gate.  Saying so lets the client come back at that
                    # instant instead of polling blind (and lets it stop
                    # polling a blocker that cannot open inside its budget).
                    # Absent when the answer is "not on a clock" — an accepted
                    # act, or an applied one that has produced nothing yet.
                    **({"admission_retry_after": round(retry_after, 3)}
                       if retry_after is not None else {}),
                    # The blocker's nonce, so a client can POLL it (GET
                    # /transaction is keyed by nonce and nothing else) instead
                    # of re-POSTing the whole act to discover whether the
                    # channel freed up.  Nothing is recorded under the REJECTED
                    # nonce here: the rejection is synthesized, never stored
                    # and never journalled, so this exact submission stays
                    # replayable and idempotent.
                    "blocking_action_nonce": in_flight.get("action_nonce"),
                }
            # Capture every live transaction this admission steps over, and
            # the interaction surface the decision relies on.  Event ingestion
            # continues while acceptance is written off-lock, so all of it must
            # still be authoritative at commit.
            admitted_over = [
                str(other.get("action_nonce") or "")
                for other in self._act_transactions.values()
                if other.get("transaction_state") == "applied"
                and int(other.get("reset_generation", -1)) == self.reset_generation
            ]
            if len(self.pending_commands) >= self._MAX_PENDING_COMMANDS:
                return False, "Command queue is full; retry once the game catches up.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "queue_full",
                }
            args = command.get("args") or {}
            if shim_command["args"].get("decision") is None:
                shim_command["args"]["decision"] = self._decision_binding_locked()
            # Samples and requests share the story source counter but many
            # never enter the transcript. Anchor against all ingested rows.
            positions = list(self._delivered_source_events)
            source = self._shim_transport.instance or (positions[-1][0] if positions else None)
            sequence = max([seq for sid, seq in positions if sid == source]
                           + [self._shim_transport.positions.get('story', 0)])
            source_position = (source, sequence) if source and sequence else None
            record = {
                "action_nonce": nonce,
                "action_id": self._next_action_id,
                "slot_id": self.slot_id,
                "reset_generation": self.reset_generation,
                "submitted_target": args.get("index", args.get("label")),
                **({"request_fingerprint": fingerprint} if fingerprint is not None else {}),
                "transaction_state": "accepted",
                "initial_request_id": (self.pending_request or {}).get("id"),
                "initial_request_signature": self._action_request_signature(
                    self.pending_request
                ),
                "initial_request_content_signature": (
                    self._actionable_request_content_signature(
                        self.pending_request
                    )
                ),
                "events": [],
                "drain_index": 0,
                "accepted_at": time.time(),
                "accepted_event_seq": self.event_counter,
                "decision_deadline": decision_deadline,
                "command": dict(shim_command),
                "payload_signature": payload_signature,
                **({"invocation": invocation} if invocation else {}),
                "initial_screen_signature": self._action_screen_signature(
                    self.current_game_state
                ),
                "initial_screen_choice_content_signature": (
                    self._choice_screen_content_signature(
                        self.current_game_state)
                ),
                "initial_button_content_signature": enabled_button_content_signature(
                    self.current_game_state),
                "initial_interaction_serial": (self.current_game_state or {}).get("interaction_serial"),
                "revision": 1,
            }
            if args.get("operation") == "drag":
                endpoints = drag_request_endpoints(args, self._decision_interactions_locked())
                if endpoints is None:
                    return False, "Drag endpoints changed before submission.", {
                        "action_nonce": nonce, "transaction_state": "rejected", "pending": False,
                        "reason": "timeline_superseded"}
                record.update(operation="drag", resolved_as="input", interaction_type="drag",
                    source_control_id=endpoints[0]["control_id"], target_control_id=endpoints[1]["control_id"],
                    drag_phase="admitted", execution_pending=True, retry_safe=False)
            if source_position is not None:
                record["_source_id"], record["_source_seq"] = source_position
            self._next_action_id += 1
            snapshot = dict(record)
        # Acceptance must be on disk before either the shim or a retry can
        # observe this transaction. A persisted-but-not-yet-queued record is
        # safe after a crash: reconstruction queues it exactly once.  The write
        # happens with the state lock RELEASED — _act_submit_lock still makes
        # this a critical section, so no second act can interleave.
        if not self._persist_transaction(snapshot):
            # A failed sync can leave a complete acceptance record that
            # recovery will queue. Only the original nonce may be retried.
            return False, "Could not confirm action acceptance. Retry the same action_nonce.", {
                "action_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "pending": True,
                "reason": "persistence_error",
            }
        with self._lock:
            if self.lifecycle == SlotLifecycle.CLOSED:
                return False, "Slot is closed.", {
                    "action_nonce": nonce,
                    "transaction_state": "rejected",
                    "pending": False,
                    "reason": "slot_closed",
                }
            current_request_id = (self.pending_request or {}).get("id")
            current_request_signature = self._action_request_signature(
                self.pending_request
            )
            current_screen_signature = self._action_screen_signature(
                self.current_game_state
            )
            # Re-run the SAME admission predicate on every prior we stepped
            # over.  An idle release is provisional — resumed output revokes
            # it, and (if that output is the act's first observed outcome) it
            # opens a fresh trailing-attribution hold — so a prior that is
            # blocking again must fail this acceptance rather than interleave
            # with it.  An outcome-grace release, by contrast, is anchored to
            # a fixed instant and cannot flap.
            release_still_valid = not any(
                (
                    (prior_record := self._act_transactions.get(
                        prior_nonce
                    )) is not None
                    and self._transaction_holds_admission_locked(prior_record)
                )
                for prior_nonce in admitted_over
            )
            surface_still_valid = (
                self._act_decision_current_locked(shim_command, deadline=decision_deadline)
                and current_request_id == record.get("initial_request_id")
                and current_request_signature
                == record.get("initial_request_signature")
                and current_screen_signature
                == record.get("initial_screen_signature")
            )
            exit_error = self._dispatch_exit_error_locked()
            if exit_error or not release_still_valid or not surface_still_valid:
                # Never queued for the shim: authoritative non-execution.
                self._retire_act_locked(record, "failed",
                    reason="admission_revoked_before_dispatch" if exit_error else "stale_surface",
                    delivery=DELIVERY_NOT_SENT, error=exit_error or (
                        "The interaction changed while the action was being "
                        "accepted; inspect the current state and act again."
                    ))
                self._act_transactions[nonce] = record
                self._evict_transactions_locked()
                rejected_snapshot = dict(record)
                ack = self._transaction_view_locked(record)
            else:
                rejected_snapshot = None
                self._act_transactions[nonce] = record
                self._evict_transactions_locked()
                self.pending_commands.append(shim_command)
                ack = self._transaction_view_locked(record)
        # The accepted snapshot is already durable. If the surface changed in
        # that window, its terminal rejection must be durable before the
        # caller can safely retry with a new nonce.
        if rejected_snapshot is not None:
            if not self._persist_transaction_snapshot(rejected_snapshot):
                return False, "Could not durably reject stale action.", {
                    "action_nonce": nonce,
                    "transaction_state": "acceptance_unknown",
                    "pending": True,
                    "reason": "persistence_error",
                }
            return False, str(record["error"]), ack
        return True, "Command 'act' submitted.", ack

    def _expire_stale_transactions_locked(self) -> list[dict[str, Any]]:
        """Release every transaction that can no longer make progress.

        Two bounds, applied together from the same opportunistic sites
        (``consume_command``, ``get_action_transaction``, the next acceptance):

        * **Lease warning.** ``consume_command`` retains a dispatched act so
          a lost response cannot lose it. Missing evidence is flagged after
          the TTL, but does not prove failure or release admission. A late
          native receipt can still establish its outcome.
        * **Applied idle gate.** An applied record whose settle was never
          observed is swept by ``_reap_idle_applied_transactions_locked`` so it
          cannot hold the one-in-flight guard forever.  What releases it is
          SILENCE — no event attributed to the transaction — never elapsed
          time since apply, which a long story would trip while still
          playing.  The silence budget is two-tier: ``_ACTION_APPLIED_IDLE_TTL``
          when the shim's command-poll heartbeat is stale or absent, and that
          TTL times ``_ACTION_LIVE_SHIM_IDLE_MULTIPLIER`` when the heartbeat is
          live (a quiet cutscene deserves more rope, but not infinite rope —
          the poll thread outlives a hung main loop).
        """
        if transport_health(self._transport_status_locked())["blocks_commands"]:
            return []
        expired: list[dict[str, Any]] = self._reap_idle_applied_transactions_locked()
        now = time.monotonic()
        overdue = []
        for nonce, record in self._act_transactions.items():
            if record.get("transaction_state") != "accepted":
                continue
            if not record.get("dispatched"):
                # Still queued. Past its decision deadline it can never run:
                # consume_command retires it only at the head, so an earlier
                # command that never gets a receipt kept it, and the
                # one-in-flight gate, forever.
                # Undispatched acts hold no lease, so an expired one is retired
                # wherever it sits, the head included.
                deadline = record.get("decision_deadline")
                if deadline is not None and not now < deadline:
                    overdue.append(nonce)
                continue
            dispatched_at = float(record.get("dispatched_at", 0) or 0)
            if now - dispatched_at < self._ACTION_LEASE_TTL:
                continue
            if record.get("reason") == "shim_result_unconfirmed":
                continue
            # Dispatch is not revocable: a slow shim may already hold this
            # command. Keep its nonce and admission until evidence arrives.
            record["reason"] = "shim_result_unconfirmed"
            self._touch_transaction_locked(record)
            expired.append(dict(record))
        if overdue:
            self.pending_commands[:] = [
                command for command in self.pending_commands
                if not (command.get("name") == "act" and str(command.get("nonce")) in overdue)]
            for nonce in overdue:
                expired.append(self._retire_act_locked(
                    self._act_transactions[nonce], "failed",
                    reason="decision_expired_before_dispatch", delivery=DELIVERY_NOT_SENT,
                    outcome_unconfirmed=False, error=(
                        "This action was not applied: the decision it targeted expired while an earlier "
                        "command was still waiting for its result. Re-read the state before acting again.")))
        self._expire_queued_commands_locked(now)
        return expired

    _QUEUED_COMMAND_MAX_AGE = 300.0

    def _expire_queued_commands_locked(self, now: float) -> None:
        """Retire generic commands that waited too long behind an unanswered head.

        A dispatched command keeps its lease until a receipt or a timeline
        change, so one lost receipt (a save, say) held every later save,
        back or advance undispatched until the 8-slot queue refused new
        work. A follower that was never dispatched
        cannot have run: it is retired with a not-applied receipt.
        """
        retired = []
        for index, command in enumerate(self.pending_commands):
            if command.get("name") in ("act", "load"):
                continue
            accepted = self._recent_command_nonces.get(command.get("nonce"))
            # A head receipt may promote an overdue follower just before
            # this sweep. Keep its original age limit until first dispatch.
            if index == 0 and not (accepted and accepted.get("queued_behind")):
                continue
            if (accepted is None or accepted.get("dispatched") or accepted.get("cancelled_result")
                    or now - float(accepted.get("queued_at", now)) < self._QUEUED_COMMAND_MAX_AGE):
                continue
            receipt = dict(type="command_result", command=command.get("name"), nonce=command.get("nonce"),
                success=False, confirmed=True, pending=False, execution_pending=False,
                command_retired=True, reason="queue_expired_before_dispatch",
                delivery=DELIVERY_NOT_SENT, execution_applied=False,
                outcome_unconfirmed=False, mutation_may_have_applied=False, retry_safe=True,
                error="Command not applied: it waited too long behind an earlier command whose "
                      "result never arrived. Read state; transport recovery can retry the earlier one.")
            accepted["cancelled_result"] = receipt
            retired.append(receipt)
        if not retired:
            return
        gone = {receipt["nonce"] for receipt in retired}
        self.pending_commands[:] = [cmd for cmd in self.pending_commands if cmd.get("nonce") not in gone]
        for receipt in retired:
            self.event_counter += 1
            receipt["_seq"] = self.event_counter
            self.transcript.append(receipt)
            # The playthrough log is the durable history: no _seq hole.
            self._log_event(receipt)
            self._delivered_command_result_nonces[receipt["nonce"]] = dict(receipt)
        while len(self._delivered_command_result_nonces) > self._MAX_COMMAND_RESULT_NONCES:
            self._delivered_command_result_nonces.popitem(last=False)

    def _decision_binding_locked(self) -> dict:
        """Identity of the decision a caller is allowed to act on."""
        # Keep revisions in publication and queued-change detection, but do
        # not make an unrelated rebuilt HUD action retire every numbered row.
        # The selected fingerprint/occurrence still owns its full binding.
        fields = self._ACTIONABLE_ITEM_FIELDS - BINDING_FIELDS
        # Only rows a presentation can number belong to its digest; hidden
        # quick-menu chrome or an information pop-up closing on its own timer
        # must not retire an unchanged numbered menu.
        # Each source's rows are classified by that source's interactions.
        def presented(value):
            return project_presented_actionable_items(
                value, item_fields=fields,
                interactions=(self.current_game_state or {}).get("interactions"))
        def request_surface(request):
            def presented_request(value):
                return project_presented_actionable_items(
                    value, item_fields=fields, interactions=(request or {}).get("interactions"))
            return actionable_request_surface(
                request, item_fields=fields,
                target_fields=self._ACTIONABLE_REQUEST_TARGET_FIELDS,
                project_items=presented_request)
        presentation = "{}\x1f{}".format(
            actionable_screen_signature(self.current_game_state, item_fields=fields,
                project_items=presented),
            actionable_request_signature(self.pending_request, item_fields=fields,
                target_fields=self._ACTIONABLE_REQUEST_TARGET_FIELDS,
                project_request=request_surface))
        return {
            "instance_id": self.instance_id,
            "reset_generation": self.reset_generation,
            "epoch": self._back_epoch,
            "request_id": request_decision_id(self.pending_request),
            "timeline_serial": self._shim_timeline_serial,
            "shim_instance": self._shim_transport.instance,
            "interaction_owner": self._shim_interaction_owner,
            "target_occurrences": dict(self._target_occurrences),
            "surface": hashlib.sha256(presentation.encode("utf-8", "backslashreplace")).hexdigest(),
            # Diagnostics only: lets a refused numbered act name what changed.
            "surface_rows": decision_surface_rows(
                self.current_game_state,
                request_surface(self.pending_request) if self.pending_request else {},
                presented),
        }

    def _act_decision_current_locked(self, command: dict, *, dispatched=False, require_binding=False,
                                     deadline=_DECISION_DEADLINE_UNSET) -> bool:
        binding = (command.get("args") or {}).get("decision")
        if not dispatched:
            if deadline is _DECISION_DEADLINE_UNSET:
                record = self._act_transactions.get(command.get('nonce'))
                deadline = (record.get('decision_deadline') if record is not None else
                            _bridge_expiry_deadline(command.get('decision_expires_at')))
            if deadline is not None and not time.monotonic() < deadline:
                return False
        args = command.get("args") or {}
        # A raw index resolves against the shim's live interaction list.
        # An explicitly retired, empty menu has no row for it to select.
        if (not dispatched and args.get("index") is not None and "id" not in args
                and (self.current_game_state or {}).get("ended_choice_request_id")
                and not self.pending_request and not self._decision_interactions_locked()):
            return False
        if binding is None:
            return not require_binding and args.get("operation") != "drag"
        interactions = self._decision_interactions_locked()
        current = self._decision_binding_locked()
        if args.get("operation") == "drag" and not dispatched:
            if drag_request_endpoints(args, interactions) is None:
                return False
        targets = ("expected_interaction", "expected_target_interaction") if args.get("operation") == "drag" else ("expected_interaction",)
        return all(decision_still_valid(
            DecisionRef.from_binding(binding, target=args.get(target),
                numbered=args.get("decision_kind") == "numbered"), current,
            interactions=interactions, dispatched=dispatched) for target in targets)

    def consume_command(self, *, defer_handoff=False) -> dict | None:
        """
        Ren'Py mod consumes the oldest pending command.

        Commands are LEASED rather than popped: the shim dedups by nonce
        and replays its cached command_result, so a lost response on either
        side loses neither the action nor its result.  The lease is bounded on
        dispatch — it is not re-served within ``_ACTION_LEASE_RESERVE_DELAY``
        while the shim is presumably still executing it. A receipt, not an
        elapsed timeout, releases the command.

        Ordering stays strict FIFO: a lease blocks the commands behind it.
        ``act`` mutates game state, and a ``save``/``load`` reordered ahead of
        a pending act would snapshot or restore the wrong moment.

        This is the hot poll path: no disk I/O happens under the state lock.
        HTTP defers the act handoff until the prepared lease is durable. A
        failed wait must not settle the preceding act or redirect its output.
        """
        pending_snapshots: list[dict[str, Any]] = []
        command = None
        with self._lock:
            if self._slot_phase != SlotLifecycle.OPEN or self._generation_fence is not None:
                return None
            self._last_shim_command_poll_at = time.monotonic()
            if self._durability.current is not None and not self._durability.can_write():
                return None
            if self._durability.current is not None:
                self._durability.reserve()
            pending_snapshots.extend(self._expire_stale_transactions_locked())
            # The queue is an ordering index, not authority to execute. Loads,
            # recovery and receipts can retire a record independently of this
            # list; never let such an entry run or block the next command.
            while self.pending_commands:
                queued = self.pending_commands[0]
                if queued.get("name") != "act":
                    break
                record = self._act_transactions.get(queued.get("nonce"))
                if (record is not None
                        and record.get("transaction_state") == "accepted"
                        and record.get("reset_generation") == self.reset_generation
                        and self._act_decision_current_locked(queued, dispatched=bool(record.get("dispatched")), require_binding=True)):
                    break
                self.pending_commands.pop(0)
                if record is not None and record.get("transaction_state") == "accepted":
                    pending_snapshots.append(self._retire_act_locked(
                        record, "failed", reason="timeline_superseded",
                        outcome_unconfirmed=bool(record.get("dispatched")), error=(
                            "The timeline changed before this action's outcome was confirmed."
                            if record.get("dispatched") else
                            "The timeline changed before this action was dispatched."
                        )))
            if not self.pending_commands or not self._command_durable_locked(self.pending_commands[0]):
                command = None
            else:
                command = self.pending_commands[0]
                nonce = command.get("nonce")
                if command.get("name") == "act" and nonce in self._act_transactions:
                    record = self._act_transactions[nonce]
                    now = self._lease_stamp_locked()
                    if record.get("dispatched"):
                        # reserved_at tracks the last actual SERVE (the
                        # re-serve delay); dispatched_at tracks the lease TTL.
                        # Both are process-local elapsed times, not epochs.
                        # They differ after a bridge restart, where the
                        # reconstructed lease must be servable immediately.
                        reserved_at = record.get("reserved_at")
                        if reserved_at is not None and now - reserved_at < self._ACTION_LEASE_RESERVE_DELAY:
                            # Already handed to the shim moments ago; re-serving
                            # it on every poll made the shim's result cache the
                            # only thing preventing double execution.
                            command = None
                        else:
                            record["_dispatch_previously_possible"] = True
                            record["reserved_at"] = now
                    else:
                        record["_dispatch_previously_possible"] = False
                        record["dispatched"] = True
                        record["dispatched_at"] = now
                        record["reserved_at"] = now
                        self._touch_transaction_locked(record)
                        pending_snapshots.append(dict(record))
                    if command is not None:
                        dispatch_reserved_at = record["reserved_at"]
                else:
                    accepted = self._recent_command_nonces.get(nonce)
                    if accepted is None:
                        command = self.pending_commands.pop(0)
                    elif (command.get("name") == "back" and accepted.get("back_identity")
                          != (self.instance_id, self.reset_generation, self._back_epoch)):
                        # A back for an earlier screen is never served, so it
                        # is never marked dispatched (checked before the lease).
                        command = None
                    else:
                        now = self._lease_stamp_locked()
                        reserved = accepted.get("reserved_at")
                        if reserved is not None and now - reserved < self._ACTION_LEASE_RESERVE_DELAY:
                            command = None
                        else:
                            accepted["_dispatch_previously_possible"] = bool(accepted.get("dispatched"))
                            accepted["reserved_at"] = now
                            accepted["dispatched"] = True
                if command is not None and command.get("name") == "load":
                    accepted = self._recent_command_nonces.get(command.get("nonce"))
                    if accepted is not None:
                        accepted["dispatched"] = True
                if command is not None and command.get("name") == "back":
                    accepted = self._recent_command_nonces.get(command.get("nonce"))
                    identity = accepted.get("back_identity") if accepted else None
                    if identity != (self.instance_id, self.reset_generation, self._back_epoch):
                        command = None
                    else:
                        if accepted.get("back_serial") is None:
                            self._back_dispatch_serial += 1
                            accepted["back_serial"] = self._back_dispatch_serial
                        accepted["dispatched"] = True
                        command = dict(command, instance_id=identity[0], reset_generation=identity[1])
        # Durability with the state lock released — this path runs several
        # times a second and must never block on disk (act-stall saga).
        for snapshot in pending_snapshots:
            self._persist_transaction_snapshot(snapshot)
        if command is not None and command.get("name") == "act" and not defer_handoff:
            if not self.finalize_act_dispatch(command["nonce"], dispatch_reserved_at):
                self.release_undelivered_dispatch(command["nonce"], dispatch_reserved_at,
                                                  proved_not_delivered=True)
                return None
        return command

    def _lease_stamp_locked(self):
        """Monotonic time that is unique per serve.

        ``reserved_at`` doubles as the lease identity checked by
        finalize/release. A coarse clock (about 16 ms on some Windows
        Pythons) can repeat a value for two serves, letting a stale release
        drop the newer lease, so each stamp is strictly above the last one.
        """
        stamp = max(time.monotonic(), self._last_lease_stamp + 1e-6)
        self._last_lease_stamp = stamp
        return stamp

    def finalize_act_dispatch(self, nonce, reserved_at):
        """Hand output to a prepared act only when its command can be served.

        The write-ahead dispatch remains conservative across crashes: it can
        mean delivery was possible. Live HTTP callers reach this point only
        after that write succeeds, and do not wait on another write afterwards.
        Prior settlement snapshots use the normal durable-read watermark.
        """
        snapshots = []
        with self._lock:
            record = self._act_transactions.get(nonce)
            if (self._slot_phase != SlotLifecycle.OPEN or self._generation_fence is not None
                    or record is None or record.get('transaction_state') != 'accepted'
                    or record.get('reset_generation') != self.reset_generation
                    or record.get('reserved_at') != reserved_at or not record.get('dispatched')
                    or not self.pending_commands or self.pending_commands[0].get('nonce') != nonce
                    or not self._act_decision_current_locked(self.pending_commands[0],
                        dispatched=bool(record.get('_dispatch_previously_possible')), require_binding=True)):
                return False
            # Recovery may retain an earlier applied record beside the new
            # write-ahead dispatch. Close every earlier live act, not just the
            # active pointer reconstructed from the newest dispatched snapshot.
            for prior in self._act_transactions.values():
                if (prior.get('action_id', 0) < record.get('action_id', 0)
                        and prior.get('transaction_state') in {'accepted', 'applied'}):
                    prior['settled_by'] = ('superseded_after_idle'
                        if prior.get('gate_released') or prior.get('gate_released_at')
                        else 'superseded_by_next_act')
                    self._settle_transaction_locked(prior)
                    snapshots.append(dict(prior))
            self._mark_settled_locked(None)
            self._active_action_nonce = nonce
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
        """Operator policy > the adapter's runtime declaration > default on."""
        if self.infer_endings is not None:
            return self.infer_endings
        return event.get("adapter_declared") is not True

    def _story_is_gameplay_evidence_locked(self, event: dict) -> bool:
        """An observed gameplay say line: not startup, replay, restored,
        title-side (rule D2 stamp, else the sampled nested title), an
        adapter notice or a vnflight notice."""
        if event.get("type") not in ("narration", "dialogue", "say", "nvl"):
            return False
        if (event.get("startup") is True or event.get("replay") is True or event.get("late_delivery")
                or event.get("restored_snapshot") or event.get("source") in ("adapter", "vnflight")):
            return False
        if "main_menu_context" in event:
            return event.get("main_menu_context") is not True
        context = self.current_context or {}
        return not (context.get("context") == "main_menu" and context.get("title_context") == "nested")

    @staticmethod
    def _request_is_gameplay_evidence(request: dict) -> bool:
        return (request.get("startup") is not True and request.get("replay") is not True
                and request.get("main_menu_context") is not True)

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
                if check_instance:
                    reason = self._shim_transport.check('/transport', report)
                    if reason == 'retired_shim_instance':
                        return dict(status='ignored', reason=reason)
                    if reason == 'stale_transport_report':
                        return dict(self._transport_status_locked(), status="ignored",
                                    ignored_reason=reason)
                    if reason:
                        raise ReservationError(400 if reason.startswith('invalid') else 409, reason)
                if not isinstance(report.get("state"), str) or report["state"] not in TRANSPORT_HEALTH:
                    raise ValueError("Invalid transport state")
                if report.get("state") == "suspended" and not report.get("suspension_id"):
                    raise ValueError("Missing suspension_id")
                if "suspension_id" in report and not isinstance(report["suspension_id"], str):
                    raise ValueError("Invalid suspension_id")
                if "retryable" in report and not isinstance(report["retryable"], bool):
                    raise ValueError("Invalid retryable flag")
                if "head_age" in report and (type(report["head_age"]) not in (int, float)
                        or not 0 <= report["head_age"] < float("inf")):
                    raise ValueError("Invalid delivery head age")
                if "last_result" in report and report["last_result"] not in {
                        "busy", "no_response", "server_error", "rejected", "worker_error"}:
                    raise ValueError("Invalid delivery result class")
                if "rejected_gap_count" in report and (type(report["rejected_gap_count"]) is not int or report["rejected_gap_count"] < 0):
                    raise ValueError("Invalid rejected gap count")
                rejected_gap_count = max(self.transport.get("rejected_gap_count", 0), report.get("rejected_gap_count", 0))
                retry = (self.transport.get("retry_requested", False)
                         if report.get("suspension_id") == self.transport.get("suspension_id")
                         else False)
                self.transport = {key: report[key] for key in (
                    "state", "suspension_id", "source_id", "source_seq",
                    "event_type", "attempts", "reason", "retryable", "head_age", "last_result", "report_seq",
                ) if key in report}
                self.transport.update(retry_requested=retry, updated_at=time.time())
                if rejected_gap_count:
                    self.transport["rejected_gap_count"] = rejected_gap_count
            return self._transport_status_locked()

    @property
    def transport(self):
        return self._shim_transport.report

    @transport.setter
    def transport(self, report):
        self._shim_transport.report = report

    def _transport_status_locked(self):
        result = dict(self.transport)
        attempt = self._journal_attempt
        since = attempt.get("failure_since")
        result["journal"] = dict({key: value for key, value in attempt.items() if not key.startswith('_')},
                                 event_backlog=len(self._transaction_event_backlog),
                                 snapshot_backlog=len(self._transaction_snapshot_backlog))
        writer = self._durability.status()
        result['journal']['writer'] = writer
        fence = self._generation_fence
        if fence is not None:
            age = time.monotonic() - fence.started
            result['journal']['generation_fence'] = dict(live=self.reset_generation,
                target=fence.record['reset_generation'], pending=True, durable=fence.durable,
                transition_state=fence.state)
            if fence.state == 'faulted':
                result.update(state='suspended', reason='generation_transition_failed', retryable=False,
                    suspension_id='generation:' + str(fence.record['reset_generation']))
                result['journal']['generation_fence'].update(
                    error=fence.publication_error, failures=fence.publication_failures,
                    remediation='Restart the bridge to recover the durable generation record.')
                return result
            if result.get('state') != 'suspended':
                result.update(state='degraded' if age >= 10 else 'retrying',
                              reason='generation_commit_pending', retryable=True)
            return result
        if since is not None and result.get("state") != "suspended":
            result.update(state="degraded" if time.monotonic() - attempt['_failure_started'] >= 10.0 else "retrying",
                          reason="event_journal_unavailable", retryable=True)
        elif writer['pending'] and (writer['error'] or writer['age'] >= 10) and result.get('state') != 'suspended':
            # Ordinary writes are healthy. A long-running write is observable
            # even when the OS has not returned an error yet.
            result.update(state='degraded' if writer['age'] >= 10 else 'retrying',
                          reason='event_journal_unavailable', retryable=True)
            if writer['error'] and writer['error'] != 'Journal write will be retried':
                result['journal'].setdefault('error', writer['error'])
        return result

    def retry_transport(self, suspension_id: str) -> dict:
        with self._lock:
            report = self._transport_status_locked()
            if (report.get('reason') == 'generation_transition_failed'
                    and report.get('suspension_id') == suspension_id):
                return {'success': False, 'error': 'transport_requires_restart',
                        'transport': report}
            if (self.transport.get("state") != "suspended"
                    or self.transport.get("suspension_id") != suspension_id):
                return {"success": False, "error": "transport_suspension_changed"}
            if not self.transport.get("retryable", True):
                return {"success": False, "error": "transport_requires_restart",
                        "transport": dict(self.transport)}
            self.transport["retry_requested"] = True
            return {"accepted": True, "confirmed": False,
                    "suspension_id": suspension_id,
                    "message": "Receipt delivery retry requested; no game action was replayed."}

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
                    "auto_advance": self.auto_advance,
                    "auto_advance_delay": self.auto_advance_delay,
                    "infer_endings": self.infer_endings,
                },
                "inventory": {
                    "current": list(self.current_inventory),
                    "version": self.inventory_version,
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
        if since <= 0 and events:
            # Sized off the state lock, like the response serialization.
            kept, size = len(events), 0
            for index in range(len(events) - 1, -1, -1):
                size += len(json.dumps(events[index], default=str))
                if size > self._MAX_STATE_TRANSCRIPT_BYTES:
                    kept = len(events) - 1 - index
                    break
            if kept < len(events):
                result["transcript"] = events[len(events) - kept:]
                result["transcript_truncated"] = len(events) - kept
                # For this read the first kept row is the floor, so a full
                # re-read reports the rows it skipped as the usual gap.
                first = result["transcript"][0] if kept else None
                result["transcript_floor"] = (int(first.get("_seq") or 0) if first
                                              else int(events[-1].get("_seq") or 0) + 1)
                if result["transcript_floor_reason"] == "reset":
                    result["transcript_floor_reason"] = "trim"
        return result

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

    def get_screen_response(self) -> dict:
        """Legacy screen view plus separately observed full ordinary texts."""
        with self._lock:
            if self._restoration_pending_locked():
                return {"screen": None}
            result = {"screen": copy.deepcopy(self.current_screen)}
            if self._snapshot_texts is not None:
                result["snapshot_texts"] = list(self._snapshot_texts)
                # The texts belong to this game_state; a reader pairs them
                # with controls from the same observation only.
                seq = (self.current_game_state or {}).get("_seq")
                if type(seq) is int:
                    result["snapshot_texts_seq"] = seq
            return result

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

    @staticmethod
    def _interrupted_command_result(name, nonce, reason, dispatched):
        return dict(type="command_result", command=name, nonce=nonce,
            success=False, confirmed=not dispatched, pending=False, execution_pending=False,
            command_retired=True, reason="timeline_superseded", superseded_by=reason,
            outcome_unconfirmed=dispatched, mutation_may_have_applied=dispatched,
            retry_safe=not dispatched,
            # Never dispatched is proven non-execution, a refusal; a dispatched
            # command keeps its uncertainty (host side).
            **({} if dispatched else dict(delivery=DELIVERY_NOT_SENT, execution_applied=False)),
            error=("The command outcome was not confirmed before " + reason +
                   ". It will not be dispatched again; inspect state before deciding what to do next."
                   if dispatched else "Command cancelled before dispatch by " + reason + "."))

    def _cancel_queued_commands_locked(self, reason: str,
                                       cause_nonce: str | None = None) -> list[dict]:
        """Retire existing queue/ack evidence without inventing execution failure."""
        candidates = {command.get("nonce"): command for command in self.pending_commands}
        for nonce, accepted in self._recent_command_nonces.items():
            if accepted.get("execution_pending"):
                candidates.setdefault(nonce, dict(json.loads(accepted["signature"]), nonce=nonce))
        # An acknowledgement can outlive either fast cache in the bounded
        # transcript. Include it without introducing another nonce ledger.
        latest = {row.get("nonce"): row for row in self.transcript
                  if row.get("type") == "command_result" and row.get("command") != "act"}
        latest.update(self._delivered_command_result_nonces)
        for nonce, receipt in latest.items():
            if receipt.get("execution_pending"):
                candidates.setdefault(nonce, dict(name=receipt["command"], nonce=nonce))
        receipts = []
        for nonce, queued in candidates.items():
            # Loads have their own restoration invalidation protocol. Leave
            # their live queue entries for _discard_queued_loads_locked.
            if queued.get("name") == "act" or (queued.get("name") == "load" and reason != "slot_closed"):
                continue
            accepted = self._recent_command_nonces.get(nonce)
            if (reason == "reset" and cause_nonce and nonce == cause_nonce
                    and queued.get("name") == "start" and accepted and accepted.get("dispatched")):
                continue
            if reason == "game_started" and queued.get("name") in ("set", "auto_advance_on", "auto_advance_off"):
                continue
            prior = latest.get(nonce)
            if (prior is not None and not prior.get("execution_pending")) or (accepted and accepted.get("cancelled_result")):
                continue
            dispatched = bool(accepted is None or accepted.get("dispatched")
                              or accepted.get("execution_pending") or (prior or {}).get("execution_pending"))
            receipt = self._interrupted_command_result(queued["name"], nonce, reason, dispatched)
            if accepted is not None:
                accepted["cancelled_result"] = receipt
                accepted.pop("execution_pending", None)
            receipts.append(receipt)
        canceled = {receipt["nonce"] for receipt in receipts}
        self.pending_commands[:] = [cmd for cmd in self.pending_commands if cmd.get("nonce") not in canceled]
        return receipts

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
                    request_id=request_id, issued_against=issued_against)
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
            carried_floor, carried = (self._history_rows_locked() if keep_history
                                      else self._final_story_rows_locked() if carry_story
                                      else (None, []))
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


# ---------------------------------------------------------------------------
# Slot Manager
# ---------------------------------------------------------------------------


class SlotManager:
    """Manages multiple concurrent game slots, each with its own GameState."""

    _MAX_TRANSACTION_ARCHIVES = 128
    _MAX_REGISTRATION_REJECTIONS = 256
    _MAX_REGISTRATION_REJECTIONS_PER_TOKEN = 16
    _MAX_UNAUTHENTICATED_REGISTRATION_REJECTIONS = 16
    _REGISTRATION_REJECTION_TTL = 300.0

    def __init__(self, max_slots: int = 16, admin_token: str | None = None,
                 require_token: bool = False, storage_dir: str | None = None,
                 load_archives: bool = True) -> None:
        self._storage_dir = os.path.abspath(storage_dir or os.path.join("bridge", "logs"))
        from .cleanup_obligations import CleanupObligations
        self.cleanup_obligations = CleanupObligations(self._storage_dir)
        self.max_slots = max_slots
        self.slots: dict[int, GameState] = {}
        self.game_to_slot: dict[str, int] = {}
        self.slot_to_game: dict[int, str] = {}
        self.transaction_archives: dict[int, GameState] = {}
        self._archive_loads = {}
        self._archive_readers = threading.BoundedSemaphore(2)
        self.archived_slot_to_game: dict[int, str] = {}
        self._next_slot = 1
        self._lock = threading.Lock()
        self._assignment_lock = BoundedLock()
        self._archive_maintenance_lock = BoundedLock(reentrant=True)
        self._archive_generation = 0
        self._archive_retention_scope = None
        # Slots whose teardown is in progress. free_with_status releases the
        # manager lock across per-slot disk I/O; this keeps that release
        # exclusive without holding the lock for the writes.
        self._freeing: set[int] = set()
        self._terminal_free_retries = {}
        self._pid_watchdog_stop = threading.Event()
        self._pid_watchdog_thread = None
        # Token management.
        self.admin_token: str = admin_token or secrets.token_urlsafe(16)
        self.require_token: bool = require_token
        self._slot_tokens: dict[int, str] = {}  # slot_id -> token
        self._token_to_slot: dict[str, int] = {}  # token -> slot_id
        self._archived_token_hashes: dict[int, str] = {}
        self._archive_cleanup_backlog: set[str] = set()
        self._unavailable_archive_paths: set[str] = set()
        # Failed slot assignments are not slots and their tokens must never
        # become bridge credentials. Keep only a bounded, short-lived record
        # keyed by the token hash so the owning launcher can diagnose a stale
        # shim that predates filesystem registration receipts.
        self._registration_rejections: "OrderedDict[str, dict[str, Any]]" = (
            OrderedDict()
        )
        # Recording order, for callers that sort by rejected_at: a coarse
        # clock (Windows, ~16 ms) stamps back-to-back rejections identically.
        self._registration_seq = itertools.count(1)
        self._transaction_archive_path = os.path.join(
            self._storage_dir, "transaction_archives.jsonl",
        )
        JsonlStore.cleanup_stages(self._storage_dir)
        if load_archives:
            self._load_transaction_archives()
            self._prune_orphan_journals()

    def enable_session_retention(self):
        """Operator-only bookkeeping; no archive absence is proof until compaction."""
        self._archive_retention_scope = create_archive_retention_scope(self._storage_dir)
        return self._archive_retention_scope

    def _prune_orphan_journals(self):
        # A damaged index gives no evidence that a journal is unreferenced.
        try:
            with open(self._transaction_archive_path, encoding='utf-8') as stream:
                rows = [json.loads(line) for line in stream if line.strip()]
            rows = [row for row in rows if not retired_index_marker(row)]
            paths = [row['journal_path'] for row in rows]
            if any(not isinstance(path, str) or not path for path in paths):
                return
            retained = [path for row, path in zip(rows, paths) if row.get('seal_id')]
        except FileNotFoundError:
            retained = []
        except (OSError, ValueError, TypeError, KeyError):
            return
        prune_orphan_journals(self._storage_dir, retained)

    def activate_credentials(self, bridge_launch_id):
        self.bridge_launch_id = bridge_launch_id
        self.cleanup_obligations.bridge_id = bridge_launch_id
        self.require_token = True
        self._lock = threading.RLock()
        self.authority = ReservationAuthority(bridge_launch_id, self.admin_token,
            lock=self._lock, max_slots=self.max_slots, first_slot_id=self._next_slot,
            audit=self._audit_override)
        self.authority.cleanup_pending = self.cleanup_obligations.pending
        for sid, gs in self.transaction_archives.items():
            old_bridge = getattr(gs, "bridge_launch_id", None)
            old_game = gs.registration_launch_id
            hashed = self._archived_token_hashes.get(sid)
            if old_bridge and old_game and hashed:
                try:
                    self.authority.restore_archive_authority(bridge_launch_id=old_bridge,
                        game_launch_id=old_game, slot_id=sid, token_hash=hashed)
                except ReservationError:
                    # Preserve the journal for diagnosis, but grant no authority
                    # from a malformed identity. Other archives remain usable.
                    diagnostic("[bridge] Invalid archived reservation identity; access refused", file=sys.stderr)

    def _audit_override(self, record):
        os.makedirs(self._storage_dir, exist_ok=True)
        with open(os.path.join(self._storage_dir, "admin_overrides.jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(record, timestamp=time.time())) + "\n")
            JsonlStore.sync(stream)

    # The operating system's answer to "which process holds this connection".
    # A class attribute, so a fixture can stand in for a simulated game.
    connection_owned_by = staticmethod(tcp_connection_owned_by)

    def _verify_registering_process(self, pid, connection):
        """The reported game PID must hold the registering TCP connection.

        A shim reports its own process ID, and the launcher may later stop that
        process. The launch secret proves which launch registers, not which
        process; the operating system's connection owner proves the process.
        An owner that cannot be determined refuses rather than trusting the
        report.
        """
        client, server = connection
        try:
            owned = self.connection_owned_by(pid, client, server)
        except ConnectionNotListed:
            # The shim gave up on this request and closed it (a slow bridge):
            # nothing is registered, and its retry is checked afresh.
            raise ReservationError(409, "registration_connection_closed", detail=(
                "The registering connection closed before the bridge could check its owner; "
                "no process was registered. The game's next registration attempt is checked again.")) from None
        except (OSError, ValueError) as exc:
            raise ReservationError(403, "registration_process_unverified", detail=(
                "The bridge could not determine which process owns the registering connection ({}); "
                "no process was registered. Registration needs the operating system to name that "
                "owner, which vnflight supports on Windows and Linux.".format(exc))) from None
        if not owned:
            raise ReservationError(403, "registration_process_unverified", detail=(
                "The registering connection does not belong to the reported game process {}; no "
                "process was registered. The game must register from its own process: a "
                "compatibility layer or sandbox that reports another process ID (such as Wine, "
                "Proton or a PID namespace) is not supported.".format(pid)))

    def claim_registration(self, headers, body, *, connection=None):
        """Register the shim's game process for its reservation.

        ``connection`` is the (client, server) address pair of the HTTP
        request; the route always supplies it. Only an in-process caller with
        no network peer omits it.
        """
        if body.get("shim_protocol_version") != SHIM_PROTOCOL_VERSION:
            raise ReservationError(409, "shim_protocol_mismatch")
        shim_instance = body.get("shim_instance")
        if not ShimTransportWindow.valid_instance(shim_instance):
            raise ReservationError(400, "invalid_shim_instance")
        identity = body.get("launch_id")
        game_id, pid = body.get("game_id"), body.get("game_pid")
        if not isinstance(game_id, str) or not game_id or type(pid) is not int or pid < 1:
            raise ReservationError(400, "invalid_registration_identity")
        access = self.authority.authorize("POST", "/slots/assign", headers)
        existing = self.get(access.slot_id)
        if existing is not None:
            existing._durability.barrier()
            with existing._lock:
                if existing._generation_fence is not None:
                    raise Busy(not_applied=True)
            error = existing._shim_transport.claim_error(shim_instance, body.get("replaces"))
            if error:
                raise ReservationError(409, error)
        candidate = None
        if existing is None:
            # Journal setup may block on disk. The dispatcher's reservation gate
            # excludes competing claims/frees; metadata is rechecked by claim().
            try:
                candidate = GameState(storage_dir=self._storage_dir)
                candidate.configure_identity(access.slot_id, game_id, pid,
                    reservation_binding=(self.bridge_launch_id, access.game_launch_id))
            except (OSError, TransactionJournalError) as exc:
                # Name the cause: otherwise every claim fails with an opaque
                # retryable 503 while the bridge reports ready.
                diagnostic("[bridge] Game claim storage unavailable under {}: {}".format(
                    self._storage_dir, exc), file=sys.stderr)
                raise ReservationError(503, "claim_effect_unavailable") from None
            # Capture once at the authenticated claim, never from a later PID
            # lookup by stop/reaper. An unavailable identity grants no signal.
            try:
                candidate.game_process, candidate.game_process_lifetime = capture_registered_process(pid)
            except (OSError, ValueError):
                candidate.game_process = None
        if connection is not None:
            # After the capture: a PID reused in between cannot hold this
            # still-open connection, so the captured identity is the owner's.
            self._verify_registering_process(pid, connection)
        def publish(slot_id):
            gs = candidate
            gs.registration_launch_id = identity
            gs.process_verified = connection is not None
            gs.bridge_launch_id = self.bridge_launch_id
            gs.credential_hash = self.authority.agent_token_hash(identity)
            gs.registered_at = time.time()
            self.slots[slot_id] = gs
            self.slot_to_game[slot_id] = game_id
            self._refresh_game_mapping_locked(game_id)
        result = self.authority.claim(headers, game_launch_id=identity, game_id=game_id,
            game_pid=pid, effect=publish)
        # A reload claims the same reservation without replacing its transcript or
        # retained commands. Its fresh poller must not inherit a suspended outbox.
        gs = self.slots[result["slot_id"]]
        with gs._lock:
            if gs._shim_transport.claim(shim_instance, body.get("replaces")):
                gs._shim_timeline_serial = None
                gs._shim_interaction_owner = None
        gs.shim_protocol_version = SHIM_PROTOCOL_VERSION
        return dict(result, status="assigned", game_id=game_id,
                    shim_protocol_version=SHIM_PROTOCOL_VERSION,
                    command_poll_timeout=SHIM_OPERATION_LOCK_TIMEOUT + SHIM_COMMAND_POLL_MARGIN)

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _registration_value(value: Any, limit: int = 200) -> Any:
        """Normalize untrusted diagnostic fields without retaining large trees."""
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return value[:limit]
        return f"<{type(value).__name__}>"

    def _prune_registration_rejections_locked(self, now: float) -> None:
        cutoff = now - self._REGISTRATION_REJECTION_TTL
        while self._registration_rejections:
            _key, record = next(iter(self._registration_rejections.items()))
            if record['_recorded_at'] >= cutoff:
                break
            self._registration_rejections.popitem(last=False)
        # Retain a few stale-shim hints, but never let unknown secrets displace
        # the diagnostics belonging to provisioned launches.
        untrusted = [key for key, record in self._registration_rejections.items()
                     if not record.get('_authorized', True)]
        authorized_count = len(self._registration_rejections) - len(untrusted)
        untrusted_budget = min(self._MAX_UNAUTHENTICATED_REGISTRATION_REJECTIONS,
                               max(0, self._MAX_REGISTRATION_REJECTIONS - authorized_count))
        for key in untrusted[:max(0, len(untrusted) - untrusted_budget)]:
            self._registration_rejections.pop(key)
        while len(self._registration_rejections) > self._MAX_REGISTRATION_REJECTIONS:
            self._registration_rejections.popitem(last=False)

    @staticmethod
    def _registration_attempt_key(
        token_hash: str,
        game_id: Any,
        game_pid: Any,
        launch_id: Any,
        retry_mode: Any,
    ) -> str:
        """Return an internal key for one process-level registration attempt."""
        provenance = json.dumps(
            [
                game_identity_key(game_id),
                game_pid if isinstance(game_pid, int) else None,
                str(launch_id) if launch_id is not None else None,
                str(retry_mode) if retry_mode is not None else None,
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        suffix = hashlib.sha256(provenance.encode("utf-8")).hexdigest()[:16]
        return f"{token_hash}:{suffix}"

    def record_registration_rejection(
        self,
        token: str | None,
        *,
        reason: str,
        message: str,
        game_id: Any = None,
        game_pid: Any = None,
        expected_protocol: Any = None,
        received_protocol: Any = None,
        launch_id: Any = None,
        transient: bool | None = None,
        first_rejected_at: Any = None,
        retry_mode: Any = None,
        retry_until: Any = None,
        authorized: bool = True,
    ) -> None:
        """Remember one token-owned assignment refusal without storing secrets."""
        if not token:
            return
        if transient is None:
            from .shim_schema import BRIDGE_ERROR_CLASSES
            transient = BRIDGE_ERROR_CLASSES.get(reason) == "retry"
        now = time.time()
        record = {
            "_recorded_at": time.monotonic(),
            "_retry_deadline": _bridge_expiry_deadline(retry_until),
            "_authorized": bool(authorized),
            "reason": str(reason)[:80],
            "message": str(message)[:500],
            "game_id": self._registration_value(game_id),
            "game_pid": game_pid if isinstance(game_pid, int) else None,
            "expected_protocol": self._registration_value(
                expected_protocol, limit=80,
            ),
            "received_protocol": self._registration_value(
                received_protocol, limit=80,
            ),
            "launch_id": self._registration_value(launch_id, limit=128),
            "transient": bool(transient),
            "first_rejected_at": (
                float(first_rejected_at)
                if isinstance(first_rejected_at, (int, float)) else now
            ),
            "retry_mode": self._registration_value(retry_mode, limit=32),
            "retry_until": (
                float(retry_until)
                if isinstance(retry_until, (int, float)) else None
            ),
            "rejected_at": now,
        }
        token_hash = self._token_hash(str(token))
        record["reservation_id"] = token_hash[:16]
        record["_token_hash"] = token_hash
        record["_seq"] = next(self._registration_seq)
        attempt_key = self._registration_attempt_key(
            token_hash, game_id, game_pid, launch_id, retry_mode,
        )
        with self._lock:
            previous = self._registration_rejections.get(attempt_key)
            if previous is not None and previous['retry_until'] == record['retry_until']:
                record['_retry_deadline'] = previous['_retry_deadline']
            self._registration_rejections[attempt_key] = record
            self._registration_rejections.move_to_end(attempt_key)
            token_attempts = [
                key for key, stored in self._registration_rejections.items()
                if stored.get("_token_hash") == token_hash
            ]
            for stale_key in token_attempts[
                :-self._MAX_REGISTRATION_REJECTIONS_PER_TOKEN
            ]:
                self._registration_rejections.pop(stale_key, None)
            self._prune_registration_rejections_locked(time.monotonic())

    def registration_rejections(
        self,
        token: str | None,
        *,
        game_id: Any = None,
        launch_id: Any = None,
        launch_started_at: Any = None,
    ) -> list[dict[str, Any]]:
        """Return this token's current attempt-matching assignment refusals."""
        if not token:
            return []
        now = time.time()
        token_hash = self._token_hash(str(token))
        try:
            started_at = float(launch_started_at)
        except (TypeError, ValueError):
            started_at = None
        with self._lock:
            self._prune_registration_rejections_locked(time.monotonic())
            matches: list[dict[str, Any]] = []
            for attempt_key, stored in list(self._registration_rejections.items()):
                if stored.get("_token_hash") != token_hash:
                    continue
                if (
                    game_id is not None
                    and game_identity_key(stored.get("game_id"))
                    != game_identity_key(game_id)
                ):
                    continue
                stored_launch_id = stored.get("launch_id")
                if (
                    launch_id is not None
                    and stored_launch_id is not None
                    and str(stored_launch_id) != str(launch_id)
                ):
                    continue
                if (
                    launch_id is not None
                    and stored_launch_id is None
                    and started_at is not None
                    and float(stored.get("rejected_at", 0.0) or 0.0)
                    < started_at
                ):
                    continue
                record = stored
                if (
                    record.get("reason") == "reservation_conflict"
                    and record.get("transient") is True
                    and record.get("retry_mode") != "recovery"
                    and (
                        record['_retry_deadline'] is None
                        or time.monotonic() >= record['_retry_deadline']
                    )
                ):
                    record = dict(record)
                    record["transient"] = False
                    # Promotion changes terminality, not attempt provenance.
                    # Keep rejected_at as the last POST time used to correlate
                    # launch-id-less shims; a diagnostic GET must not make an
                    # old attempt look newer than the launch reading it.
                    record["promoted_at"] = now
                    self._registration_rejections[attempt_key] = record
                public = dict(record)
                public.pop("_token_hash", None)
                public.pop("_authorized", None)
                public.pop("_recorded_at", None)
                public.pop("_retry_deadline", None)
                matches.append(public)
            # A terminal failure must not be hidden by a newer retryable record
            # from another process sharing the same platform launch handoff.
            matches.sort(key=lambda item: (
                item.get("transient") is not True,
                int(item.get("_seq", 0) or 0),
            ), reverse=True)
            for item in matches:
                item.pop("_seq", None)
            return matches

    def registration_rejection(
        self,
        token: str | None,
        *,
        game_id: Any = None,
        launch_id: Any = None,
        launch_started_at: Any = None,
    ) -> dict[str, Any] | None:
        """Return the highest-priority refusal owned by this launch token."""
        matches = self.registration_rejections(
            token,
            game_id=game_id,
            launch_id=launch_id,
            launch_started_at=launch_started_at,
        )
        return matches[0] if matches else None

    def clear_registration_attempt(
        self,
        token: str | None,
        *,
        game_id: Any,
        game_pid: Any,
        launch_id: Any,
    ) -> None:
        """Clear stale diagnostics for the process that just assigned."""
        if not token:
            return
        token_hash = self._token_hash(str(token))
        normalized_game = game_identity_key(game_id)
        normalized_launch = str(launch_id) if launch_id is not None else None
        with self._lock:
            self._clear_registration_attempt_locked(
                token_hash, normalized_game, game_pid, normalized_launch,
            )

    def _clear_registration_attempt_locked(
        self,
        token_hash: str,
        normalized_game: str,
        game_pid: Any,
        normalized_launch: str | None,
    ) -> None:
        """Clear one attempt while the caller holds ``self._lock``."""
        for attempt_key, record in list(self._registration_rejections.items()):
            if (
                record.get("_token_hash") == token_hash
                and game_identity_key(record.get("game_id")) == normalized_game
                and record.get("game_pid") == game_pid
                and (
                    str(record.get("launch_id"))
                    if record.get("launch_id") is not None else None
                ) == normalized_launch
            ):
                self._registration_rejections.pop(attempt_key, None)

    def _load_transaction_archives(self) -> None:
        """Rebuild freed-slot nonce recovery from its durable archive index."""
        path = self._transaction_archive_path
        deadline = time.monotonic() + 1.0
        while True:
            try:
                stream = open(path, "r+b")
                break
            except FileNotFoundError:
                return
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or isinstance(exc, IsADirectoryError):
                    raise
                time.sleep(min(.05, remaining))
        # Only absence proves a fresh namespace. An unreadable existing index
        # must fail startup before credentials can allocate old slot numbers.
        latest: dict[int, dict[str, Any]] = {}
        with stream:
            JsonlStore(path).repair_tail(stream)
            stream.seek(0)
            for row_number, line in enumerate(stream, 1):
                entry = _decode_archive_index_entry(line, path, row_number)
                latest[entry["slot_id"]] = entry
        self._next_slot = max(latest, default=0) + 1
        # Transcript-only archives are memory snapshots, not recoverable
        # transaction journals. Older index compaction wrote null seals for
        # them; do not grant historical authority or pin those files forever.
        latest = {slot: row for slot, row in latest.items() if row.get('seal_id')}
        # An index entry is an intention to seal, not proof that publication
        # finished. Retention may delete only journals whose seal was verified.
        self._unavailable_archive_paths.update(
            os.path.realpath(str(entry['journal_path']))
            for entry in latest.values() if entry.get('journal_path'))
        retained = sorted(
            latest.items(),
            key=lambda item: float(item[1].get("timestamp", 0) or 0),
        )
        # A failed prune can leave more indexed seals than the retention cap.
        # Keep a lazy shell for each so authenticated reads and maintenance can
        # verify it. Dropping the shell here pins an unverified journal forever.
        for slot_id, entry in retained:
            journal_path = str(entry.get("journal_path") or "")
            if not journal_path:
                continue
            if os.path.dirname(os.path.realpath(journal_path)) != os.path.realpath(self._storage_dir):
                diagnostic(f"[bridge] Ignoring archive outside owned storage: {journal_path}", file=sys.stderr)
                continue
            # Parse lazily, on an authenticated read or before retention.
            # A temporarily missing file does not erase the index's identity.
            # Keep its shell so the bounded reader can recover after restoration.
            gs = self._archive_shell(slot_id, entry)
            self._archive_loads[slot_id] = dict(entry=dict(entry), ready=threading.Event(),
                                               started=False, failed=False)
            self.transaction_archives[slot_id] = gs
            self.archived_slot_to_game[slot_id] = gs.game_id
            token_hash = entry.get("token_hash")
            if isinstance(token_hash, str) and token_hash:
                self._archived_token_hashes[slot_id] = token_hash
        # Recovery never rewrites journals or the archive index.

    def _archive_shell(self, slot_id, entry):
        gs = GameState(storage_dir=self._storage_dir)
        gs.slot_id = slot_id
        gs.game_id = str(entry.get('game_id') or '')
        gs.game_pid = entry.get('game_pid')
        gs.bridge_launch_id = entry.get('bridge_launch_id')
        gs.registration_launch_id = entry.get('game_launch_id')
        gs._transaction_log_path = str(entry['journal_path'])
        gs._transaction_seal_id = entry.get('seal_id')
        gs._slot_phase = SlotLifecycle.CLOSED
        return gs

    def _read_archive(self, slot_id, pending, shell):
        try:
            gs = self._archive_shell(slot_id, pending['entry'])
            gs._transaction_seal_id = None  # The journal, not its index, must prove the seal.
            gs._load_transaction_journal()
            expected = pending['entry'].get('seal_id')
            if not expected or gs._transaction_seal_id != expected:
                # Fresh live slots may start without a journal; an indexed
                # archive may not. Distinguish an absent file from a readable
                # journal whose seal is wrong before classifying the failure.
                os.stat(gs._transaction_log_path)
                raise TransactionJournalError('Uncommitted archive entry')
            with self._lock:
                if self.transaction_archives.get(slot_id) is shell:
                    self.transaction_archives[slot_id] = gs
                    self._unavailable_archive_paths.discard(os.path.realpath(gs._transaction_log_path))
        except Exception as exc:
            with self._lock:
                pending['failed'] = True
                # A sharing violation or unavailable disk is not evidence of
                # a malformed archive. Keep its authority/files intact and
                # let a later reader retry, without busy-looping on the disk.
                # Both journal read boundaries preserve their original error
                # as the explicit cause; decoding failures have non-I/O causes.
                read_error = exc.__cause__ if isinstance(exc, TransactionJournalError) else exc
                delay = min(60.0, .25 * 2 ** min(pending.get('failures', 0), 8))
                pending['retry_at'] = time.monotonic() + delay if isinstance(read_error, OSError) else None
                pending['failures'] = pending.get('failures', 0) + 1
                self._unavailable_archive_paths.add(os.path.realpath(shell._transaction_log_path))
            diagnostic('[bridge] Archive unavailable; preserving {}: {}'.format(shell._transaction_log_path, exc))
        finally:
            pending['ready'].set()
            self._archive_readers.release()

    def _persist_transaction_archive(
        self, slot_id: int, game_id: str, gs: GameState, token: str | None,
        seal_id: str,
    ) -> bool:
        path = self._transaction_archive_path
        entry = {
            "slot_id": slot_id,
            "seal_id": seal_id,
            "game_id": game_id,
            "game_pid": getattr(gs, "game_pid", None),
            "bridge_launch_id": getattr(gs, "bridge_launch_id", None),
            "game_launch_id": gs.registration_launch_id,
            "journal_path": (
                os.path.abspath(gs._transaction_log_path)
                if gs._transaction_log_path else None
            ),
            "token_hash": self._token_hash(token) if token else getattr(gs, "credential_hash", None),
            "timestamp": time.time(),
        }
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with JsonlStore(path).append() as stream:
                stream.write(json.dumps(entry, ensure_ascii=True) + "\n")
                JsonlStore.sync(stream)
            JsonlStore.sync_directory(path)
            return True
        except OSError:
            return False

    def _compact_transaction_archive_index(self) -> bool:
        with self._archive_maintenance_lock:
            return self._compact_transaction_archive_index_locked()

    def _compact_transaction_archive_index_locked(self) -> bool:
        """Atomically rewrite the archive index from retained tombstones."""
        path = self._transaction_archive_path
        temp_path = None
        retained_paths = {
            os.path.realpath(gs._transaction_log_path)
            for gs in self.transaction_archives.values()
            if gs._transaction_log_path
        }
        unavailable_entries = {}
        high_water = 0
        # Re-read the old index before replacement. If an earlier compaction
        # failed, its pruned entries are still here and become cleanup work for
        # this attempt instead of leaking their journals permanently.
        try:
            JsonlStore(path).repair_tail()
            with open(path, "rb") as old_stream:
                for row_number, line in enumerate(old_stream, 1):
                    try:
                        old_entry = _decode_archive_index_entry(line, path, row_number)
                        # The index can be prepared before a slot has committed
                        # its terminal seal. Reserve the number even then.
                        if old_entry.get("seal_id") or old_entry.get("retired") is True:
                            high_water = max(high_water, old_entry["slot_id"])
                        old_path = str(old_entry.get("journal_path") or "")
                    except TransactionJournalError as exc:
                        diagnostic(f"[bridge] Archive index compaction refused: {exc}", file=sys.stderr)
                        return False
                    # A failed or unverified seal is still recovery work. Keep
                    # its index authority even when its shell is outside the
                    # loaded archive window, including across bridge restarts.
                    if (old_entry.get('seal_id') and old_path
                            and os.path.realpath(old_path) in self._unavailable_archive_paths
                            and old_entry['slot_id'] not in self.transaction_archives):
                        unavailable_entries[old_entry['slot_id']] = old_entry
                    # A legacy null-seal row never established a completed
                    # transaction archive. Its file belongs to age/owner-based
                    # orphan retention, not seal-authorized eager deletion.
                    if old_entry.get('seal_id') and old_path and os.path.realpath(old_path) not in retained_paths:
                        self._archive_cleanup_backlog.add(old_path)
        except FileNotFoundError:
            pass
        except OSError:
            # An unreadable index cannot establish which archive authority a
            # replacement would discard. Keep it intact for the next retry.
            return False
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, temp_path = JsonlStore.stage(path)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                # Empty runs can evict the last sealed slot. Keep its number
                # in the verified index for retirement and restart allocation.
                kept = [slot for slot, gs in self.transaction_archives.items() if gs._transaction_seal_id]
                if high_water > max(kept + list(unavailable_entries), default=0):
                    stream.write(json.dumps(dict(slot_id=high_water, retired=True)) + "\n")
                for entry in unavailable_entries.values():
                    stream.write(json.dumps(entry, ensure_ascii=True) + "\n")
                for slot_id, gs in sorted(self.transaction_archives.items()):
                    if not gs._transaction_seal_id:
                        continue
                    entry = {
                        "slot_id": slot_id,
                        "seal_id": gs._transaction_seal_id,
                        "game_id": self.archived_slot_to_game.get(slot_id, ""),
                        "game_pid": getattr(gs, "game_pid", None),
            "bridge_launch_id": getattr(gs, "bridge_launch_id", None),
            "game_launch_id": gs.registration_launch_id,
                        "journal_path": (
                            os.path.abspath(gs._transaction_log_path)
                            if gs._transaction_log_path else None
                        ),
                        "token_hash": self._archived_token_hashes.get(slot_id),
                        "timestamp": time.time(),
                    }
                    stream.write(json.dumps(entry, ensure_ascii=True) + "\n")
                JsonlStore.sync(stream)
            os.replace(temp_path, path)
            # Pending stages detect this at commit, under the same archive
            # lock. Compaction never reaches into another slot's journal state.
            self._archive_generation += 1
            JsonlStore.sync_directory(path)
            if self._archive_retention_scope is not None:
                publish_archive_retirement(self._archive_retention_scope)
            return True
        except OSError:
            try:
                if temp_path is not None:
                    os.remove(temp_path)
            except OSError:
                pass
            return False

    def _delete_archived_journals(self, paths: list[str]) -> None:
        """Delete pruned journals, constrained to the bridge log directory."""
        log_dir = os.path.realpath(os.path.dirname(self._transaction_archive_path))
        retained = {
            os.path.realpath(gs._transaction_log_path)
            for gs in (
                list(self.transaction_archives.values())
                + list(self.slots.values())
            )
            if gs._transaction_log_path
        }
        for path in paths:
            resolved = os.path.realpath(path)
            basename = os.path.basename(resolved)
            if (
                os.path.dirname(resolved) != log_dir
                or not basename.startswith("transactions_")
                or not basename.endswith(".jsonl")
            ):
                self._archive_cleanup_backlog.discard(path)
                continue
            if resolved in retained or resolved in self._unavailable_archive_paths:
                continue
            try:
                try:
                    os.remove(resolved)
                except FileNotFoundError:
                    pass
                retire_journal_marker(resolved)
                self._archive_cleanup_backlog.discard(path)
            except OSError:
                pass

    def _prune_transaction_archives(self) -> None:
        """Bound recovery tombstones without treating them as live slots."""
        with self._archive_maintenance_lock:
            self._prune_transaction_archives_locked()

    def _prune_transaction_archives_locked(self) -> None:
        with self._lock:
            excess = len(self.transaction_archives) - self._MAX_TRANSACTION_ARCHIVES
            ordered = sorted(self.transaction_archives)
        verified: list[int] = []
        for slot_id in ordered:
            if len(verified) >= excess:
                break
            with self._lock:
                pending = self._archive_loads.get(slot_id)
                unavailable = (pending is not None and pending['ready'].is_set()
                               and pending['failed'] and pending.get('retry_at') is not None)
            try:
                self.get_transaction_archive(slot_id, timeout=0)
            except Busy:
                if unavailable:
                    # An unreadable journal stays recoverable, and must not
                    # pin the verified archives after it.
                    continue
                # Optional maintenance must not extend a successful free. A
                # later prune resumes this same bounded reader.
                return
            verified.append(slot_id)
        # The archive lock covers index publication and archive map updates.
        # Also exclude new assignments while deleting old pid paths.
        # Readers and existing games never wait for filesystem work here.
        with self._assignment_lock:
            with self._lock:
                excess = len(self.transaction_archives) - self._MAX_TRANSACTION_ARCHIVES
                if excess <= 0:
                    return
                oldest = [slot_id for slot_id in verified if slot_id in self.transaction_archives][:excess]
                pruned_paths: list[str] = []
                for slot_id in oldest:
                    gs = self.transaction_archives.pop(slot_id, None)
                    self._archive_loads.pop(slot_id, None)
                    if gs and gs._transaction_log_path:
                        pruned_paths.append(gs._transaction_log_path)
                    self.archived_slot_to_game.pop(slot_id, None)
                    self._archived_token_hashes.pop(slot_id, None)
                    authority = getattr(self, "authority", None)
                    if authority and getattr(gs, "bridge_launch_id", None) == self.bridge_launch_id:
                        authority.mark_result_unavailable(gs.registration_launch_id)
                self._archive_cleanup_backlog.update(pruned_paths)
            if self._compact_transaction_archive_index():
                self._delete_archived_journals(list(self._archive_cleanup_backlog))

    def _slot_ids_for_game_locked(self, game_id: str) -> list[int]:
        """Return slot ids whose game_id matches case-insensitively.

        Caller must hold ``_lock``. Case-only duplicates are still ambiguous:
        a game-id hint must never silently pick one active slot over another.
        """
        gid_lower = game_identity_key(game_id)
        return sorted(
            sid for sid, gid in self.slot_to_game.items()
            if game_identity_key(gid) == gid_lower
        )

    def _unique_slot_id_for_game_locked(self, game_id: str) -> int | None:
        """Return the unique slot for a game id, or None when absent/ambiguous."""
        matches = self._slot_ids_for_game_locked(game_id)
        return matches[0] if len(matches) == 1 else None

    def _refresh_game_mapping_locked(self, game_id: str | None) -> None:
        """Keep legacy game_to_slot populated only for unique game ids."""
        if not game_id:
            return
        for gid in list(self.game_to_slot):
            if game_identity_key(gid) == game_identity_key(game_id):
                self.game_to_slot.pop(gid, None)
        slot_id = self._unique_slot_id_for_game_locked(game_id)
        if slot_id is not None:
            self.game_to_slot[self.slot_to_game[slot_id]] = slot_id

    def assign(
        self,
        game_id: str,
        game_pid: int | None = None,
        shim_protocol_version: int = SHIM_PROTOCOL_VERSION,
    ) -> int | None:
        """Assign a slot to a game. Returns slot_id or None if full.

        When *game_pid* is provided, a new slot is allocated even if another
        slot already exists for the same game_id (multi-instance mode).
        Without game_pid, reuses existing slot (case-insensitive).
        """
        result = self.assign_reserved(
            game_id,
            game_pid=game_pid,
            token=None,
            shim_protocol_version=shim_protocol_version,
        )
        return result.get("slot_id") if "error" not in result else None

    def assign_reserved(
        self,
        game_id: str,
        game_pid: int | None,
        token: str | None,
        shim_protocol_version: int = SHIM_PROTOCOL_VERSION,
        launch_id: Any = None,
        reserve_for_launch: bool = False,
    ) -> dict:
        """Assign and optionally reserve a shim slot as one operation."""
        if hasattr(self, "authority"):
            raise RuntimeError("Legacy allocator is disabled; create and claim a reservation")
        with self._assignment_lock:
            return self._assign_reserved_serialized(
                game_id, game_pid, token, shim_protocol_version, launch_id, reserve_for_launch)

    def _assign_reserved_serialized(
        self, game_id: str, game_pid: int | None, token: str | None,
        shim_protocol_version: int, launch_id: Any, reserve_for_launch: bool = False,
    ) -> dict:
        with self._lock:
            slot_id = None
            if game_pid is not None:
                for sid, gs in self.slots.items():
                    if (
                        getattr(gs, "game_pid", None) == game_pid
                        and game_identity_key(self.slot_to_game.get(sid))
                        == game_identity_key(game_id)
                    ):
                        slot_id = sid
                        break
            elif not reserve_for_launch:
                slot_id = self._unique_slot_id_for_game_locked(game_id)

            created = False
            if slot_id is None and token in self._token_to_slot:
                reserved_id = self._token_to_slot[token]
                reserved = self.slots.get(reserved_id)
                if (reserved is not None and reserved.game_pid is None
                        and game_identity_key(self.slot_to_game.get(reserved_id)) == game_identity_key(game_id)):
                    slot_id = reserved_id
            if slot_id is None:
                if len(self.slots) >= self.max_slots:
                    return {"error": "All slots are full.", "status": "full"}
                slot_id = self._next_slot
                self._next_slot += 1
                gs = GameState(storage_dir=self._storage_dir)
                gs.shim_protocol_version = shim_protocol_version
                if game_pid is not None:
                    gs.game_pid = game_pid
                # The candidate is not published yet. Serialize assignments,
                # but let unrelated slots answer while this journal loads.
                self._lock.release()
                try:
                    if reserve_for_launch:
                        gs.configure_identity(slot_id, game_id, game_pid, registration_pending=True)
                    else:
                        gs.configure_identity(slot_id, game_id, game_pid)
                finally:
                    self._lock.acquire()
                self.slots[slot_id] = gs
                self.slot_to_game[slot_id] = game_id
                self._refresh_game_mapping_locked(game_id)
                created = True

            existing = self._slot_tokens.get(slot_id)
            if existing and not token:
                return {"error": "Slot requires its reservation token", "slot_id": slot_id, "status": "reserved"}
            if token:
                token_slot = self._token_to_slot.get(token)
                if token_slot is not None and token_slot != slot_id:
                    if created:
                        self.slots.pop(slot_id, None)
                        self.slot_to_game.pop(slot_id, None)
                        self._refresh_game_mapping_locked(game_id)
                    return {
                        "error": f"Token already reserves slot {token_slot}",
                        "slot_id": token_slot,
                        "status": "reserved",
                    }
                existing = self._slot_tokens.get(slot_id)
                if existing and not secrets.compare_digest(existing, token):
                    if created:
                        self.slots.pop(slot_id, None)
                        self.slot_to_game.pop(slot_id, None)
                        self._refresh_game_mapping_locked(game_id)
                    return {
                        "error": f"Slot {slot_id} already reserved",
                        "slot_id": slot_id,
                        "status": "reserved",
                    }
                if not existing:
                    self._slot_tokens[slot_id] = token
                    self._token_to_slot[token] = slot_id
                self._clear_registration_attempt_locked(
                    self._token_hash(str(token)),
                    game_identity_key(game_id),
                    game_pid,
                    str(launch_id) if launch_id is not None else None,
                )

            gs = self.slots[slot_id]
            if gs.game_pid is None and game_pid is not None:
                # The authorized placeholder has its own journal. Bind the
                # real process before exposing it as a registered game.
                candidate = GameState(storage_dir=self._storage_dir)
                self._lock.release()
                try:
                    candidate.configure_identity(slot_id, game_id, game_pid)
                finally:
                    self._lock.acquire()
                with gs._lock:
                    gs._slot_phase = SlotLifecycle.CLOSED
                self.slots[slot_id] = gs = candidate
            gs.shim_protocol_version = shim_protocol_version
            if game_pid is not None:
                gs.game_pid = game_pid
            gs.registration_launch_id = (
                str(launch_id) if launch_id is not None else None
            )
            gs.registered_at = time.time()
            gs.transport_status({"state": "healthy"})

            result = {
                "status": "assigned",
                "slot_id": slot_id,
                "game_id": game_id,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            }
            if token:
                result["token"] = token
            return result

    def get(self, key: int | str) -> GameState | None:
        """Look up a slot by slot_id (int) or game_id (str, case-insensitive)."""
        with self._lock:
            if isinstance(key, int):
                return self.slots.get(key)
            slot_id = self._unique_slot_id_for_game_locked(key)
            return self.slots.get(slot_id) if slot_id is not None else None


    def get_transaction_archive(self, key: int | str, *, timeout=1.0) -> GameState | None:
        """Load only the requested archive, outside shared locks and with a bound."""
        with self._lock:
            if isinstance(key, int):
                slot_id = key
            else:
                matches = [sid for sid, game_id in self.archived_slot_to_game.items()
                           if game_identity_key(game_id) == game_identity_key(key)]
                if len(matches) != 1:
                    return None
                slot_id = matches[0]
            gs = self.transaction_archives.get(slot_id)
            pending = self._archive_loads.get(slot_id)
            if gs is None or pending is None:
                return gs
            if pending['ready'].is_set() and pending['failed']:
                retry_at = pending.get('retry_at')
                if retry_at is None:
                    return None  # Invalid rows/seals require operator repair.
                if time.monotonic() < retry_at:
                    raise Busy()
                # Each attempt owns its Event: readers already waiting on the
                # previous attempt must not accidentally wait on the next one.
                pending = dict(entry=pending['entry'], ready=threading.Event(),
                               started=False, failed=False,
                               failures=pending['failures'])
                self._archive_loads[slot_id] = pending
            if not pending['started']:
                if not self._archive_readers.acquire(blocking=False):
                    raise Busy()
                pending['started'] = True
                try:
                    threading.Thread(target=self._read_archive, args=(slot_id, pending, gs),
                                     name='vnflight-archive-reader', daemon=True).start()
                except Exception:
                    pending['started'] = False
                    self._archive_readers.release()
                    raise
        if not pending['ready'].wait(timeout):
            raise Busy()
        with self._lock:
            if pending['failed'] and pending.get('retry_at') is not None:
                raise Busy()
            return None if pending['failed'] else self.transaction_archives.get(slot_id)

    def free_with_status(self, key: int | str, *, terminal_only=False) -> tuple[bool, str | None]:
        if hasattr(self, "authority"):
            with self._lock:
                slot_id = self._unique_slot_id_for_game_locked(key) if isinstance(key, str) else key
                if slot_id not in self.slots:
                    return False, "not_found"
            try:
                with self.authority.operation_lock(slot_id):
                    return self._free_with_status_guarded(slot_id, terminal_only=terminal_only)
            except Busy as exc:
                with self._lock:
                    gs = self.slots.get(slot_id)
                    outcome = AdmissionOutcome.for_exception('mutation', exc,
                        lifecycle=gs.lifecycle if gs is not None else SlotLifecycle.CLOSED)
                    if outcome.retry == 'never':
                        self._terminal_free_retries.pop(slot_id, None)
                        return False, outcome.reason
                    if gs is not None and gs.status == 'ended':
                        self._defer_terminal_free(slot_id, gs)
                return False, 'reservation_busy'
        return self._free_with_status_guarded(key, terminal_only=terminal_only)

    def _free_with_status_guarded(self, key, *, terminal_only=False):
        with self._lock:
            slot_id = self._unique_slot_id_for_game_locked(key) if isinstance(key, str) else key
            if slot_id not in self.slots or slot_id in self._freeing:
                return False, "not_found"
            self._freeing.add(slot_id)
            gs = self.slots[slot_id]
            if gs.lifecycle == SlotLifecycle.FAULTED:
                self._freeing.discard(slot_id)
                self._terminal_free_retries.pop(slot_id, None)
                return False, 'generation_transition_failed'
        try:
            result = self._free_with_status_serialized(slot_id, terminal_only=terminal_only)
            with self._lock:
                if result == (False, 'persistence_failed') and gs.status == 'ended':
                    self._defer_terminal_free(slot_id, gs)
                else:
                    self._terminal_free_retries.pop(slot_id, None)
            return result
        finally:
            with self._lock:
                self._freeing.discard(slot_id)

    def _free_with_status_serialized(self, key: int | str, *, terminal_only=False) -> tuple[bool, str | None]:
        """Release a slot and distinguish lookup from persistence failures.

        LOCK ORDERING CONTRACT (do not collapse these back together):
        the per-slot teardown — ``gs._act_submit_lock`` ->
        ``gs._transaction_ack_lock`` -> journal/archive disk writes — runs with
        the SlotManager lock RELEASED.  Holding the manager lock across those
        writes meant one hung write on one slot stalled ``assign``/``get``/
        ``free`` for every other slot.  ``_freeing`` is what the manager lock
        protects instead: it makes the release exclusive per slot while the
        slot is still mapped, so two concurrent frees cannot both tear down.

        The seal-before-unmap property is preserved: ``gs.lifecycle`` reaches closed at
        ``_seal_and_flush_transactions`` before the manager lock is retaken to
        remove the mappings, so any request that resolved this GameState
        earlier still rejects once it reaches ``gs._lock``.
        """
        with self._lock:
            if isinstance(key, str):
                slot_id = self._unique_slot_id_for_game_locked(key)
                if slot_id is None:
                    return False, "not_found"
            else:
                slot_id = key
            if slot_id not in self.slots:
                return False, "not_found"
            gs = self.slots[slot_id]
            game_id = self.slot_to_game.get(slot_id, "")
            token = self._slot_tokens.get(slot_id)
        with gs._durability.commit_lock, gs._act_submit_lock, gs._transaction_ack_lock, ExitStack() as archive_guard:
            index_pinned = False

            def pin_archive_generation():
                nonlocal index_pinned
                if not index_pinned:
                    archive_guard.enter_context(self._archive_maintenance_lock)
                    index_pinned = True
                return self._archive_generation

            # Staging and syncing this slot's journal need no bridge-wide lock.
            # The generation callback pins the index immediately before its
            # prepared row is read/written, including when a stage is reused.
            # Keep it pinned through publication AND the archive map update:
            # otherwise compaction could erase the just-committed index row.
            if not gs._seal_and_flush_transactions(terminalize=True,
                    require_ended=terminal_only,
                    prepare_archive=lambda seal_id: self._persist_transaction_archive(
                        slot_id, game_id, gs, token, seal_id),
                    archive_generation=pin_archive_generation):
                return False, "persistence_failed"
            # Empty journals and already-published seals skip the callback.
            pin_archive_generation()
            with gs._lock:
                gs._supersede_inputs_locked("slot_closed")
                # Archive only drainable story and terminal outcomes. Live screen
                # caches/screenshots have no use once the reservation is closed.
                gs.transcript = ArchivedTranscript(gs._transcript_rows_locked())
                gs._passive_store = PassiveSnapshotStore()
                gs.latest_screenshot = None
                gs._requested_frame = None
                # Ending pictures still belong with the final narration: keep
                # unacknowledged frames one reply can carry until a read
                # acknowledges them.
                gs._visual_history.keep_reply_tail()
                gs.current_screen = None
                gs.current_game_state = None
                gs.pending_request = None
                gs.pending_action = None
                gs.requests_by_id.clear()
                # These bounded receipts survive only in this bridge's memory.
                # Keep random attempt proof, never a retired masked input value.
                for request_id, record in gs._input_results.items():
                    gs._input_results[request_id] = dict(public_input_record(record),
                        attempt_id=record.get('attempt_id'))
                gs._snapshot_texts = None
                for field in tuple(vars(gs)):
                    if field.startswith('_passive_overlay_'):
                        value = getattr(gs, field)
                        if isinstance(value, (dict, tuple, list)):
                            setattr(gs, field, type(value)())
            # Sealed: safe to unmap. Retake the manager lock only for the
            # in-memory bookkeeping, never for the disk work above.
            with self._lock:
                game_id = self.slot_to_game.pop(slot_id, None)
                if game_id:
                    self._refresh_game_mapping_locked(game_id)
                gs = self.slots.pop(slot_id)
                if gs._act_transactions or gs.transcript or gs._input_results:
                    self.transaction_archives[slot_id] = gs
                    self.archived_slot_to_game[slot_id] = game_id or ""
                    if getattr(gs, "credential_hash", None):
                        self._archived_token_hashes[slot_id] = gs.credential_hash
                    if token:
                        self._archived_token_hashes[slot_id] = self._token_hash(
                            token)
                        self._slot_tokens.pop(slot_id, None)
                        self._token_to_slot.pop(token, None)
                else:
                    token = self._slot_tokens.pop(slot_id, None)
                    if token:
                        self._token_to_slot.pop(token, None)
            archive_guard.close()
            try:
                self._prune_transaction_archives()
            except Exception as exc:
                diagnostic('[bridge] Slot freed; optional archive pruning failed: {}'.format(exc))
            finally:
                # Once unmapped, retirement must not depend on optional archive
                # maintenance or log I/O succeeding. The seal is already durable.
                try:
                    if hasattr(self, "authority"):
                        self.authority.finish(gs.registration_launch_id, reason="freed")
                finally:
                    try:
                        # Write the closure and slot-closed receipts while
                        # this slot's log is still open: once closed, a
                        # flush would start a stray new log file.
                        gs._flush_log()
                        gs._close_log()
                    except (Busy, OSError) as exc:
                        diagnostic('[slots] Slot already freed; log close unavailable: {}'.format(exc))
        return True, None

    def _defer_terminal_free(self, slot_id, state):
        """Caller holds the manager lock. One diagnostic per recovery episode."""
        prior = self._terminal_free_retries.get(slot_id)
        first = not prior or prior['state'] is not state
        delay = 1.0 if first else min(60.0, prior['delay'] * 2)
        self._terminal_free_retries[slot_id] = dict(state=state, delay=delay,
            due=time.monotonic() + delay)
        if first:
            diagnostic('[slots] Slot {} free deferred; retrying with backoff up to 60s. '
                  'Journal and ownership are retained.'.format(slot_id), file=sys.stderr)

    def retry_terminal_frees(self):
        """Retry only ended slots, never a resumed or replacement game."""
        with self._lock:
            pending = list(self._terminal_free_retries.items())
        freed_any = False
        for slot_id, retry in pending:
            state = retry['state']
            if self.get(slot_id) is not state or state.status != 'ended':
                with self._lock:
                    self._terminal_free_retries.pop(slot_id, None)
                continue
            if time.monotonic() < retry['due']:
                continue
            try:
                freed, _ = self.free_with_status(slot_id, terminal_only=True)
                freed_any = freed_any or freed
            except Exception as exc:
                # A retired reservation or another slot's error must not kill
                # the shared retry worker. Preserve ownership and back off.
                with self._lock:
                    self._defer_terminal_free(slot_id, state)
                diagnostic('[slots] Slot {} free retry failed: {}'.format(slot_id, exc), file=sys.stderr)
        return freed_any

    def free(self, key: int | str) -> bool:
        """Release a slot by slot_id or game_id. Returns True if freed."""
        freed, _ = self.free_with_status(key)
        return freed


    def list_slots(self) -> list[dict[str, Any]]:
        """List all active slots."""
        with self._lock:
            result = []
            for slot_id, gs in sorted(self.slots.items()):
                game_id = self.slot_to_game.get(slot_id, "")
                result.append({
                    "slot_id": slot_id,
                    "game_id": game_id,
                    "status": gs.status,
                    "event_counter": gs.event_counter,
                    "reset_scope": gs.reset_scope(),
                    "has_pending_request": gs.pending_request is not None,
                    "game_pid": gs.game_pid,
                    "launch_id": gs.registration_launch_id,
                    "registered_at": gs.registered_at,
                    "reserved": bool(getattr(gs, "credential_hash", None)) or slot_id in self._slot_tokens,
                    "shim_protocol_version": gs.shim_protocol_version,
                    "reservation_id": (
                        hashlib.sha256(
                            self._slot_tokens[slot_id].encode("utf-8")
                        ).hexdigest()[:16]
                        if slot_id in self._slot_tokens else None
                    ),
                })
            authority = getattr(self, "authority", None)
            if authority is not None:
                for record in authority.pending_statuses():
                    result.append(dict(record, status="pending", game_pid=None))
            return result


    def find_slot_id(self, gs: GameState) -> int | None:
        """Find the slot_id for a given GameState instance."""
        with self._lock:
            for sid, s in self.slots.items():
                if s is gs:
                    return sid
            return None


    def is_empty(self) -> bool:
        with self._lock:
            authority = getattr(self, "authority", None)
            return (not self.slots and (authority is None or authority.is_empty())
                    and not self.cleanup_obligations.pending())

    def _pid_alive(self, pid: int) -> bool:
        """Only a confirmed exit authorizes the watchdog to reap a slot."""
        return pid_state(pid) != "dead"

    def reap_dead_slots(self) -> list[int]:
        """Reap captured identities, without adopting a successor's PID."""
        from contextlib import nullcontext
        with self._lock:
            candidates = list(self.slots.items())
        dead = []
        for slot_id, gs in candidates:
            process, pid = gs.game_process, gs.game_pid
            lifetime = gs.game_process_lifetime
            if process:
                gone = owned_process_state(process) == 'dead'
            elif lifetime:
                gone = process_lifetime_state(lifetime) == 'dead'
            else:
                gone = pid and not self._pid_alive(pid)
            if not gone:
                continue
            try:
                with (self.authority.operation_lock(slot_id) if hasattr(self, 'authority') else nullcontext()):
                    with self._lock:
                        if self.slots.get(slot_id) is not gs:
                            continue
                    if getattr(gs, "status", None) != "ended" or gs._process_knowledge != "gone":
                        # Verified: the PID is gone. Record it in the archived
                        # stream rather than end silently; a reported exit
                        # (process_exiting) is confirmed, not contradicted.
                        reported = gs._process_knowledge == "exiting"
                        try:
                            # Queued behind the slot's earlier durable writes,
                            # as every event the game posts is: the record of
                            # the exit never lands ahead of the story before it.
                            # A full queue refuses (Busy) before anything is
                            # recorded; the next watchdog tick retries the reap.
                            with gs._durability.batch():
                                gs.push_event({"type": "process_gone",
                                               "reason": "process_exit" if reported else "process_exit_unreported"})
                        except Busy:
                            raise
                        except Exception:
                            pass  # Reaping must not depend on the record.
                    if self.free(slot_id):
                        dead.append(slot_id)
                        diagnostic(f"[bridge] Reaped dead slot {slot_id} (game={gs.game_id}, pid={pid})")
            except Busy:
                pass  # The next watchdog tick retries the same identity.
        return dead

    def start_pid_watchdog(self, interval: float = 10.0, on_empty=None) -> None:
        """Start a background thread that reaps dead slots periodically."""
        if self._pid_watchdog_thread is not None and self._pid_watchdog_thread.is_alive():
            return
        self._pid_watchdog_stop.clear()
        def _watchdog():
            while not self._pid_watchdog_stop.wait(interval):
                try:
                    if self.reap_dead_slots() and self.is_empty() and on_empty is not None:
                        on_empty()
                except Exception:
                    pass
        t = threading.Thread(target=_watchdog, daemon=True)
        self._pid_watchdog_thread = t
        t.start()

    def stop_pid_watchdog(self) -> None:
        self._pid_watchdog_stop.set()
        thread = self._pid_watchdog_thread
        if thread is not None and thread is not threading.current_thread():
            # A blocked filesystem operation in a reap must not hold shutdown
            # forever. The daemon retains its stop signal and cannot start a
            # subsequent reap after the current one returns.
            thread.join(timeout=1.0)

    # -- Token management --

    def reserve(self, slot_hint: str, token: str | None = None,
                force: bool = False) -> dict:
        """Reserve a slot. Returns {"slot_id", "token"} or {"error"}.

        slot_hint: game_id, slot number, or partial match.
        token: optional pre-generated token; bridge generates if omitted.
        force: replace an existing reservation (admin override).  Handled
            here, under the manager lock, so the check-then-unreserve is
            atomic (the old handler-side dance raced concurrent reserves).
        """
        if hasattr(self, "authority"):
            raise RuntimeError("Legacy reservation API is disabled; use the reservation authority")
        with self._lock:
            try:
                int(slot_hint)
            except ValueError:
                matches = self._slot_ids_for_game_locked(slot_hint)
                if len(matches) > 1:
                    return {
                        "error": (
                            f"Ambiguous slot hint '{slot_hint}': "
                            + ", ".join(str(sid) for sid in matches)
                            + ". Use a numeric slot id."
                        ),
                        "status": "ambiguous",
                        "matches": matches,
                    }
            # Resolve hint to slot_id.
            slot_id = self._resolve_hint(slot_hint)
            if slot_id is None:
                return {"error": f"No slot matching '{slot_hint}'"}
            if slot_id not in self.slots:
                return {"error": f"Slot {slot_id} does not exist"}
            if token and token in self._token_to_slot and self._token_to_slot[token] != slot_id:
                return {"error": "Token already reserves another slot", "status": "reserved"}
            # Check if already reserved.
            if slot_id in self._slot_tokens:
                existing = self._slot_tokens[slot_id]
                if token and secrets.compare_digest(existing, token):
                    game_id = self.slot_to_game.get(slot_id, "")
                    return {"slot_id": slot_id, "game_id": game_id,
                            "token": existing}
                if force:
                    # Admin override: atomically drop the old reservation
                    # and fall through to create the new one.
                    self._slot_tokens.pop(slot_id, None)
                    self._token_to_slot.pop(existing, None)
                else:
                    return {"error": f"Slot {slot_id} already reserved",
                            "slot_id": slot_id, "status": "reserved"}
            # Generate or use provided token.
            slot_token = token or secrets.token_urlsafe(16)
            self._slot_tokens[slot_id] = slot_token
            self._token_to_slot[slot_token] = slot_id
            game_id = self.slot_to_game.get(slot_id, "")
            return {"slot_id": slot_id, "game_id": game_id,
                    "token": slot_token}

    def unreserve(self, slot_id: int) -> bool:
        """Release a slot's reservation. Returns True if unreserved."""
        with self._lock:
            token = self._slot_tokens.pop(slot_id, None)
            if token:
                self._token_to_slot.pop(token, None)
                return True
            return False




    def _resolve_hint(self, hint: str) -> int | None:
        """Resolve a slot hint to a slot_id. Must hold _lock."""
        # Numeric slot ID?
        try:
            sid = int(hint)
            if sid in self.slots:
                return sid
            return None
        except ValueError:
            pass
        # Game ID, case-insensitive. Duplicate game ids are ambiguous;
        # callers must use a numeric slot id then.
        return self._unique_slot_id_for_game_locked(hint)


def _schedule_shutdown(server: "ThreadedHTTPServer") -> None:
    """Shut down the server after a grace period, unless a new game connects.

    Setting VNFLIGHT_KEEP_ALIVE=1 in the bridge's environment disables
    the auto-shutdown so the bridge stays up even when all games have
    disconnected.  Useful for interactive human-in-the-loop workflows
    where the bridge needs to survive game restarts.
    """
    if server.keep_alive:
        diagnostic("[slots] All games disconnected — staying alive "
              "(VNFLIGHT_KEEP_ALIVE=1).")
        return
    server.schedule_idle_shutdown()


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------


_JSON_SURROGATE = re.compile("[\ud800-\udfff]")


def _json_unicode_scalars(value):
    """Replace lone UTF-16 halves after JSON has combined valid escaped pairs.

    MCP and UTF-8 clients cannot serialize lone surrogates. Repair content once
    before storing it; refuse key collisions rather than silently losing fields.
    """
    if isinstance(value, str):
        return _JSON_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_json_unicode_scalars(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            clean_key = _json_unicode_scalars(key)
            if clean_key in result:
                raise ValueError("JSON keys collide after Unicode repair")
            result[clean_key] = _json_unicode_scalars(item)
        return result
    return value


class _HeaderConnectionEvicted(ConnectionError):
    """The accept loop closed an incomplete connection before setup ran."""


class _DeadlineSocketReader(io.RawIOBase):
    """Reset the remaining header budget on every underlying socket read."""
    def __init__(self, connection, deadline):
        self.connection = connection
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        try:
            if self.deadline is not None:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTP headers exceeded deadline")
                self.connection.settimeout(remaining)
            return self.connection.recv_into(buffer)
        except TimeoutError:
            raise
        except OSError:
            # A peer reset or deliberate header eviction is EOF, not an
            # application exception that should flood the server error log.
            return 0


class BridgeHandler(BaseHTTPRequestHandler):
    """Handles HTTP requests for the bridge."""

    HEADER_TIMEOUT = 5.0
    OPERATION_LOCK_TIMEOUT = SHIM_OPERATION_LOCK_TIMEOUT
    # Shared lifetime leases allow GameState's independent lanes to progress.
    # Its state locks never cover journal writes. Exclusive operations are
    # lifecycle commit points (registration, reset and free); no live caller
    # may upgrade a shared lease to an exclusive one.
    # Every slot endpoint declares its lifetime and delivery policy here.
    # Registration and global free/reset use the same bounded exclusive gate
    # inside ReservationAuthority/SlotManager.
    ROUTES = {
        **{('GET', name): dict(gate='none', delivery=False, incarnation=False)
           for name in ReservationAuthority.SLOT_READS},
        **{('POST', name): dict(gate='exclusive', delivery=False, incarnation=False)
           for name in ReservationAuthority.SLOT_WRITES},
        **{('POST', name): dict(gate='none', delivery=False, incarnation=False)
           for name in ReservationAuthority.SLOT_BODY_READS},
    }
    for _name in ('event', 'request', 'command', 'act', 'config'):
        ROUTES['POST', _name]['gate'] = 'shared'
    for _name in ('action', 'command'):
        ROUTES['GET', _name]['gate'] = 'shared'
    for _name in ('event', 'request', 'reset'):
        ROUTES['POST', _name].update(delivery=True, incarnation=True)
    ROUTES['POST', 'transport'].update(gate='none', incarnation=True)
    ROUTES['POST', 'transport/retry']['gate'] = 'none'
    ROUTES['POST', 'event']['after_response'] = 'stream_closed'

    def _route_policy(self, method):
        if self._access.slot_id is None:
            return dict(gate='none', delivery=False, incarnation=False)
        raw_route = self._route
        if method == 'GET' and (raw_route.startswith('/reservations/') or raw_route == '/registration-rejection'):
            return dict(gate='none', delivery=False, incarnation=False)
        route = self._resolve_slot()[0].lstrip('/')
        if method == 'GET' and route == 'transaction' and 'ack' in self._parse_query():
            return dict(gate='shared', delivery=False, incarnation=False)
        return self.ROUTES.get((method, route), dict(gate='exclusive', delivery=False, incarnation=False))


    def setup(self):
        try:
            self.request.settimeout(5.0)
            super().setup()
        except OSError:
            if self.request.fileno() < 0:
                raise _HeaderConnectionEvicted() from None
            raise
        self.rfile.close()
        self._header_reader = _DeadlineSocketReader(
            self.connection, time.monotonic() + self.HEADER_TIMEOUT)
        self.rfile = io.BufferedReader(self._header_reader)

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            # Body/response paths own their existing independent budgets.
            self._header_reader.deadline = None
            try:
                self.connection.settimeout(5.0)
            except OSError:
                pass  # The accept thread may have evicted this socket.

    def log_message(self, format: str, *args: Any) -> None:
        if self.server.verbose:  # type: ignore[attr-defined]
            timestamp = datetime.now().strftime("%H:%M:%S")
            self.server.log(f"[{timestamp}] {self.address_string()} {format % args}")

    # -- helpers --

    def _read_json(self) -> dict | None:
        if hasattr(self, "_credential_body"):
            return self._credential_body
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return None
        if content_length <= 0 or content_length > 32 * 1024 * 1024:
            return None
        chunks = []
        remaining = content_length
        deadline = time.monotonic() + 5.0
        previous_timeout = self.connection.gettimeout()
        try:
            while remaining:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    return None
                self.connection.settimeout(budget)
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
        except (OSError, TimeoutError):
            self.close_connection = True
            return None
        finally:
            self.connection.settimeout(previous_timeout)
        raw = b"".join(chunks)
        try:
            def reject_constant(value):
                raise ValueError("Non-finite JSON number")
            def finite_float(value):
                import math
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError("Non-finite JSON number")
                return number
            value = json.loads(raw.decode("utf-8"), parse_constant=reject_constant, parse_float=finite_float)
            return _json_unicode_scalars(value) if isinstance(value, dict) else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None

    def _respond_json(self, data: Any, status: int = 200, *, error_reason=None) -> None:
        if status >= 400:
            data = bridge_error_payload(data, error_reason)
        if getattr(self, "_buffer_response", False):
            self._credential_response = ("json", data, status)
            return
        if self._route == "/status" and status == 200 and isinstance(data, dict):
            data = dict(data, bridge_pid=os.getpid(),
                        launch_id=self.server.bridge_launch_id,
                        bridge_launch_id=self.server.bridge_launch_id, credential_model=1,
                        reservations_empty=self.server.slots.is_empty(),
                        cleanup_pending=self.server.slots.cleanup_obligations.pending(),
                        registration_requires_authorization=self.server.slots.require_token)
        # NOTE: deliberately NO Access-Control-Allow-Origin header.  The
        # bridge has no in-browser consumers (web front ends
        # proxy through their own servers), and a CORS wildcard let any
        # webpage read full game/agent state from localhost.
        body = json.dumps(data, ensure_ascii=True, default=str).encode("ascii")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # Includes sockets deliberately closed by admission eviction.
            # The client hung up mid-response — a poll loop timing out its
            # own request and retrying.  Routine under load (a live session
            # logged 156 of these as full socketserver stack dumps); one
            # quiet line keeps the log honest without burying real errors.
            lease = getattr(self, '_dispatch_lease', None)
            if lease is not None:
                lease[0].release_undelivered_dispatch(*lease[1:])
                self._dispatch_lease = None
            self.server.log("[bridge] client closed connection mid-response "
                            f"({self.path.split('?')[0]})")

    def _respond_error(self, status: int, reason: str, message: str) -> None:
        self._respond_json({"error": message}, status=status, error_reason=reason)

    def _respond_ok(self, message: str = "ok") -> None:
        self._respond_json({"status": message})

    def _get_token(self) -> str | None:
        """Diagnostics use the authenticated caller's secret, never role inference."""
        return self.headers.get("X-VNFlight-Shim-Token") or self.headers.get("X-Slot-Token")

    def _check_shim_protocol(self) -> bool:
        """Reject shim traffic that did not complete the current handshake."""
        received = self.headers.get("X-VNFlight-Shim-Protocol")
        try:
            received_version = int(received) if received is not None else None
        except (TypeError, ValueError):
            received_version = None
        if received_version == SHIM_PROTOCOL_VERSION:
            return True
        self._respond_json(
            {
                "error": "Installed vnflight shim protocol mismatch.",
                "reason": "shim_protocol_mismatch",
                "expected": SHIM_PROTOCOL_VERSION,
                "received": received,
                "remediation": (
                    "Run install-shim for this game, then restart the game "
                    "and bridge."
                ),
            },
            status=409, error_reason="shim_protocol_mismatch",
        )
        return False

    def _check_slot_access(self, gs):
        # A refusal always answers; callers only return.
        if self._access.slot_id == gs.slot_id:
            return True
        self._respond_error(403, "route_role_forbidden", "This credential is not bound to this slot.")
        return False

    def _check_admin(self):
        if self._access.role == "admin":
            return True
        self._respond_error(403, "route_role_forbidden", "This route requires the admin credential.")
        return False

    def _slots_metadata_allowed(self):
        return self._access.role == "admin"

    # -- request-level hardening ------------------------------------------

    _LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}

    @classmethod
    def _hostname_is_local(cls, hostname: str) -> bool:
        """True for localhost names and any raw IP literal.

        IP literals are safe from DNS rebinding (the attack needs a DNS
        name the attacker controls); non-local DNS names are not.
        """
        hostname = hostname.strip("[]").lower()
        if not hostname:
            return False
        if hostname in cls._LOCAL_HOSTNAMES:
            return True
        try:
            ipaddress.ip_address(hostname)
            return True
        except ValueError:
            return False

    @classmethod
    def _origin_is_local(cls, hostname: str, extra: set) -> bool:
        """True only for loopback origins or explicitly allowed hosts.

        Unlike the Host check, an IP literal is not enough here: a page
        served from any public IP would otherwise pass as "local" and drive
        the bridge from a browser.
        """
        hostname = hostname.strip("[]").lower()
        if not hostname:
            return False
        if hostname in cls._LOCAL_HOSTNAMES or hostname in extra:
            return True
        try:
            return is_loopback_address(ipaddress.ip_address(hostname))
        except ValueError:
            return False

    def _request_allowed(self) -> bool:
        """Cheap browser-attack guards applied to every request.

        1. Host allowlist: a DNS-rebinding attack reaches the bridge with
           the attacker's hostname in the Host header.  Only localhost
           names, IP literals, and explicitly allowed hosts pass.
        2. Origin/Referer check: browser-initiated cross-origin requests
           carry an Origin (fetch/XHR/forms) or Referer (subresource
           loads) header.  Non-local web origins are rejected — this cuts
           off "simple" GET/POSTs that skip the CORS preflight entirely.

        Native clients (shim, CLI, MCP, integrations) send neither header, or send
        a local Host, so they are unaffected.  Sends 403 when denied.
        """
        host = self.headers.get("Host")
        if host:
            try:
                hostname = urlparse("//" + host).hostname or ""
            except ValueError:
                self._drain_refused_body()
                self._respond_error(403, 'origin_rejected', "Malformed Host header.")
                return False
            extra = getattr(self.server, "allowed_hosts", None) or set()
            if (not self._hostname_is_local(hostname)
                    and hostname.lower() not in extra):
                self._drain_refused_body()
                self._respond_error(
                    403, 'origin_rejected', "Host not allowed (possible DNS rebinding).")
                return False
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if not value:
                continue
            if value == "null":
                self._drain_refused_body()
                self._respond_error(403, 'origin_rejected', f"{header} not allowed.")
                return False
            try:
                origin_host = (urlparse(value).hostname or "").lower()
            except ValueError:
                self._drain_refused_body()
                self._respond_error(403, 'origin_rejected', f"Malformed {header} header.")
                return False
            extra_hosts = {h.lower() for h in (getattr(self.server, "allowed_hosts", None) or set())}
            if origin_host and not self._origin_is_local(origin_host, extra_hosts):
                self._drain_refused_body()
                self._respond_error(
                    403, 'origin_rejected', f"Cross-origin requests are not allowed ({header}).")
                return False
        return True

    def _check_post_content_type(self) -> bool:
        """Require application/json on POST bodies.

        Browsers cannot attach this Content-Type to a cross-origin
        request without triggering a CORS preflight (which the bridge
        never approves), so this single check turns every body-bearing
        POST route into a non-"simple" request.  All in-repo clients
        (shim included) already send application/json.
        """
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._respond_error(400, 'invalid_payload', "Invalid Content-Length")
            return False
        if content_length < 0 or content_length > 32 * 1024 * 1024:
            self._respond_error(400, 'invalid_payload', "Content-Length out of range")
            return False
        if content_length == 0:
            return True
        # The media type itself must be application/json: a substring test
        # let "text/plain; x=application/json" (a CORS-safelisted type that
        # browsers send without a preflight) through.
        media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media_type == "application/json":
            return True
        self._drain_refused_body()
        self._respond_error(
            415, 'invalid_payload', "Content-Type must be application/json.")
        return False

    def _drain_refused_body(self) -> None:
        """Read a bounded request body before a pre-routing refusal.

        Replying while the client is still sending, or closing with its body
        unread, can turn the refusal into a TCP reset that the client sees
        instead of the status (Windows reports it as WinError 10053).
        """
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            content_length = 0
        if 0 < content_length <= 32 * 1024 * 1024:
            previous_timeout = self.connection.gettimeout()
            try:
                deadline = time.monotonic() + 2.0
                remaining = content_length
                while remaining:
                    budget = deadline - time.monotonic()
                    if budget <= 0:
                        break
                    self.connection.settimeout(budget)
                    chunk = self.rfile.read1(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except (OSError, TimeoutError):
                pass
            finally:
                self.connection.settimeout(previous_timeout)

    def _respond_png(self, data_b64: str) -> None:
        from .shim_schema import screenshot_png
        try:
            raw = screenshot_png(data_b64)
        except ValueError as error:
            self._respond_error(409, 'screenshot_unavailable', str(error))
            return
        if getattr(self, "_buffer_response", False):
            self._credential_response = ("png", data_b64, 200)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass  # The screenshot reader disconnected.


    def _parse_query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        # Flatten: take first value for each key.
        return {k: v[0] for k, v in qs.items()}

    @property
    def _route(self) -> str:
        return urlparse(self.path).path.rstrip("/") or "/"

    def _resolve_slot(self, *, load_archive=True):
        if hasattr(self, "_authorized_slot_snapshot"):
            return self._authorized_slot_snapshot
        raw = self._route
        action = raw.strip("/")
        if action not in (ReservationAuthority.SLOT_READS | ReservationAuthority.SLOT_WRITES
                          | ReservationAuthority.SLOT_BODY_READS):
            action = action.split("/", 1)[-1]
        access = self._access
        gs = self.server.slots.get(access.slot_id) if not access.historical else None
        if gs is None and action in (ReservationAuthority.ENDED_READS
                                     | ReservationAuthority.SLOT_BODY_READS | {"transaction"}):
            if load_archive:
                gs = self.server.slots.get_transaction_archive(access.slot_id)
            else:
                with self.server.slots._lock:
                    gs = self.server.slots.transaction_archives.get(access.slot_id)
            if gs is not None and (getattr(gs, "bridge_launch_id", None), gs.registration_launch_id) != (
                    access.bridge_launch_id, access.game_launch_id):
                gs = None
            self._reading_archive = gs is not None
        return "/" + action, gs, "Result unavailable" if action == "transaction" else "No registered game"

    def _shim_source_POST(self):
        """Serialize source check/apply/commit without owning command polling."""
        route, gs, _ = self._resolve_slot()
        if route == '/reset' and self._access.role == 'shim' and self._credential_body.get('origin') == 'client':
            self._respond_error(403, 'route_role_forbidden',
                                'Client reset requires the slot credential.')
            return
        if (route == '/reset' and self._access.role != 'shim'
                and any(key in self._credential_body for key in
                        ('_shim_instance', '_source_id', '_source_seq', 'cause_nonce', 'carry_story',
                        'keep_history'))):
            self._respond_error(403, 'shim_credential_required',
                                'Shim reset requires the shim credential.')
            return
        if gs is None or not self._route_policy('POST')['delivery']:
            return self._sequenced_shim_POST()
        if not gs._shim_delivery_lock.acquire(timeout=self.OPERATION_LOCK_TIMEOUT):
            raise Busy(not_applied=True)
        try:
            return self._sequenced_shim_POST()
        finally:
            gs._shim_delivery_lock.release()

    def _sequenced_shim_POST(self):
        route, gs, _ = self._resolve_slot()
        if gs is None or not self._route_policy('POST')['incarnation']:
            return self._authorized_POST()
        if route == '/transport':
            # Unsequenced health effects check their incarnation atomically
            # with the in-memory update, not before a registration can race.
            return self._authorized_POST()
        if not self._check_shim_protocol():
            return
        body = self._credential_body
        # The slot owner may reset observations without impersonating the
        # shim's sequenced outbox. This is the public BridgeClient reset.
        if route == '/reset' and body.get('origin') == 'client' and set(body) <= {'origin', 'request_id', 'issued_against'}:
            if not isinstance(body.get('request_id'), str) or not 0 < len(body['request_id']) <= 128:
                self._respond_error(400, 'invalid_payload', 'Client reset requires a request_id (1-128 characters).')
                return
            return self._authorized_POST()
        with gs._lock:
            reason = gs._shim_transport.check(route, body)
        if reason in {"retired_shim_instance", "duplicate_shim_position", "stale_screenshot_position"}:
            # Acknowledge retirement without executing *any* effect, including
            # stream-closed auto-free and reset. The old outbox can drain safely.
            # One exception: an act receipt still settles that act's outcome
            # (an in-game restart replaced the instance after it ran the act).
            if reason == "retired_shim_instance" and route == "/event" and gs._is_final_act_receipt(body):
                gs.confirm_retired_instance_act(body)
            self._respond_json({"status": "ignored", "reason": reason})
            return
        if reason:
            self._respond_json({"error": reason}, status=400 if reason.startswith("invalid") else 409, error_reason=reason)
            return
        self._authorized_POST()
        response = getattr(self, "_credential_response", None)
        if response is not None and 200 <= response[2] < 300:
            with gs._lock:
                gs._shim_transport.commit(route, body)

    def _after_stream_closed(self, gs, body):
        if body and body.get("type") in ("process_exiting", "process_gone"):  # type: ignore[union-attr]
            reason = body.get("reason", "unknown")
            slot_id = self.server.slots.find_slot_id(gs)
            if slot_id is not None:
                game_id = self.server.slots.slot_to_game.get(slot_id, "?")
                if True:
                    diagnostic(f"[slots] Game '{game_id}' closed its stream ({reason}) — freeing slot {slot_id}")
                    try:
                        freed, free_error = self.server.slots.free_with_status(slot_id)
                    except Exception:
                        with self.server.slots._lock:
                            self.server.slots._defer_terminal_free(slot_id, gs)
                        raise
                    if not freed and free_error in {"persistence_failed", "reservation_busy"}:
                        diagnostic(
                            f"[slots] Slot {slot_id} archive failed; "
                            "keeping it active for retry.",
                            file=sys.stderr,
                        )
                    if freed and self.server.slots.is_empty():
                        diagnostic("[slots] All games disconnected — scheduling shutdown.")
                        _schedule_shutdown(self.server)


    def _run_slot_operation(self, method, policy):
        """Memory commit under the gate; durability wait belongs to dispatch."""
        _, gs, _ = self._resolve_slot()
        operation = self._authorized_GET if method == 'GET' else self._shim_source_POST
        if gs is None or policy['gate'] != 'shared':
            return operation()
        query = self._parse_query() if method == 'GET' else {}
        body = getattr(self, '_credential_body', None) or {}
        nonce = ((query.get('action_nonce') or query.get('nonce'))
                 if self._route.endswith('/transaction') else
                 body.get('nonce') if body.get('name') == 'act' or self._route.endswith('/act') else None)
        if not isinstance(nonce, str):
            nonce = None
        # A replay's disk recovery runs outside the memory-commit mutex. The
        # pin prevents another admission evicting it before this one uses it.
        with gs.reading_transaction(nonce):
            return self._run_memory_operation(gs, method, operation)

    def _run_memory_operation(self, gs, method, operation):
        body = getattr(self, '_credential_body', None) or {}
        query = self._parse_query() if method == 'GET' else {}
        nonce = ((query.get('action_nonce') or query.get('nonce'))
                 if self._route.endswith('/transaction') else
                 body.get('nonce') if body.get('name') == 'act' else None)
        if not isinstance(nonce, str):
            nonce = None
        route = '/' + self._route.rsplit('/', 1)[-1]
        replay = gs.request_kind(route, body) == 'replay'
        with gs._durability.batch(reserve=method != 'GET' and not replay) as ticket:
            gs.admit_request(route, body, read=method == 'GET')
            gs._acceptance_tickets = {nonce: prior for nonce, prior in gs._acceptance_tickets.items()
                                      if not prior.done.is_set()}
            gs._snapshot_tickets = {nonce: prior for nonce, prior in gs._snapshot_tickets.items()
                                    if not prior.done.is_set()}
            gs._event_tickets = {nonce: prior for nonce, prior in gs._event_tickets.items()
                                 if not prior.done.is_set()}
            operation()
        if ticket.operations:
            self._durability_ticket = ticket
        elif nonce:
            # An old nonce owes only its own record, not unrelated later work.
            with gs._lock:
                self._durability_ticket = gs._transaction_reply_ticket_locked(nonce)
        elif self._route.rsplit('/', 1)[-1] in {'event', 'request', 'transaction', 'act'} or (
                method == 'POST' and (getattr(self, '_credential_body', None) or {}).get('name') == 'act'):
            # Deduplicated replies owe the original write, even though they
            # produce no new operations. Empty polls never wait on storage.
            self._durability_ticket = getattr(ticket, 'predecessor', None)

    def _credential_dispatch(self, method):
        for field in ("_authorized_slot_snapshot", "_credential_response", "_credential_body", "_reading_archive", "_after_operation", "_durability_ticket", "_dispatch_lease", "_dispatch_handoff"):
            self.__dict__.pop(field, None)
        if not self._request_allowed():
            return
        self._buffer_response = False
        refused_body = 0
        try:
            manager = self.server.slots
            authority = manager.authority
            headers = list(self.headers.items())
            with manager._lock:
                self._access = authority.authorize(method, self.path, headers, audit=False)
                access = self._access
                # Reserve the peer's share before reading a body or waiting on
                # a slot. A slow authenticated upload must not own the pool.
                if not self.server.admit_authorized_request(self.request, access):
                    raise ReservationError(503, 'credential_overloaded')
                action = self._route.rsplit("/", 1)[-1]
                consuming = action in ("action", "command") or (
                    action == "transaction" and "ack" in self._parse_query())
                if method == "GET" and not consuming:
                    if access.slot_id in manager.slots and not access.historical:
                        self._authorized_slot_snapshot = self._resolve_slot()
            if (method == "GET" and not consuming and access.slot_id is not None
                    and not hasattr(self, '_authorized_slot_snapshot')):
                self._authorized_slot_snapshot = self._resolve_slot()
            # Only authorized requests leave the small admission budget.
            self.server.header_complete(self.request)
            if method == "POST":
                if not self._check_post_content_type():
                    return
                body = self._read_json()
                if body is None and self.headers.get("Content-Length", "0") == "0":
                    body = {}
                if body is None:
                    self._respond_error(400, 'invalid_payload', "Expected a JSON object with finite numbers.")
                    return
                self._credential_body = body
            self._buffer_response = True
            policy = self._route_policy(method)
            if policy['gate'] == 'none':
                authority.audit_access(method, self.path, access)
            if method == "GET" and policy['gate'] == 'none':
                self._authorized_GET()
            elif method == 'POST' and access.slot_id is not None and policy['gate'] == 'none':
                # Read-only body lookups and diagnostic facts carry no source
                # sequence; they remain available even during a seal.
                self._shim_source_POST()
            elif access.slot_id is not None:
                # Wait outside metadata lock; authorize again after acquiring the
                # reservation gate so a concurrent free cannot leave stale authority.
                gate = authority.operation_lock(access.slot_id)
                shared = policy['gate'] == 'shared'
                if not gate.acquire(timeout=self.OPERATION_LOCK_TIMEOUT, shared=shared):
                    raise Busy(not_applied=True)
                else:
                    try:
                        self._access = authority.authorize(method, self.path, headers)
                        self._run_slot_operation(method, policy)
                    finally:
                        gate.release(shared=shared)
            else:
                # Global authority operations lock their own metadata. No game I/O
                # runs under the bridge-wide lock, including global reset below.
                if method == "GET":
                    self._authorized_GET()
                else:
                    self._authorized_POST()
            ticket = getattr(self, '_durability_ticket', None)
            if ticket is not None:
                # No slot, delivery, admission or lifetime lock is held here.
                # A timeout is uncertain acceptance, never permission to mint
                # a replacement nonce. The writer continues independently.
                ticket.wait(self.OPERATION_LOCK_TIMEOUT)
            handoff = getattr(self, '_dispatch_handoff', None)
            if handoff is not None:
                gs, nonce, reserved_at = handoff
                # Reserve write capacity before changing attribution. This
                # short memory commit never waits for disk; a queue refusal
                # follows the same undelivered-lease path as the first wait.
                with gs._durability.batch():
                    if not gs.finalize_act_dispatch(nonce, reserved_at):
                        gs.release_undelivered_dispatch(nonce, reserved_at, proved_not_delivered=True)
                        self._respond_json({'command': None})
        except Busy as exc:
            lease = getattr(self, '_dispatch_lease', None)
            if lease is not None:
                lease[0].release_undelivered_dispatch(*lease[1:], proved_not_delivered=True)
            # A lock timeout cannot undo an earlier acceptance of this identity.
            # Recheck after the failed attempt, which may itself have admitted it.
            route, current, _ = self._resolve_slot(load_archive=False)
            kind = (current.request_kind(route, getattr(self, '_credential_body', None),
                                         read=method == 'GET') if current is not None else 'read' if method == 'GET' else 'slotless')
            outcome = AdmissionOutcome.for_exception(kind, exc,
                lifecycle=current.lifecycle if current is not None else SlotLifecycle.OPEN)
            status, refusal = outcome.response()
            self._respond_json(refusal, status=status, error_reason=outcome.reason)
        except GenerationTransitionError as exc:
            route, current, _ = self._resolve_slot()
            kind = current.request_kind(route, getattr(self, '_credential_body', None)) if current is not None else 'slotless'
            outcome = AdmissionOutcome.for_exception(kind, exc)
            status, refusal = outcome.response()
            self._respond_json(refusal, status=status, error_reason=outcome.reason)
        except TransactionJournalError:
            body = getattr(self, '_credential_body', None) or {}
            nonce = body.get('nonce') if body.get('name') == 'act' else None
            self._respond_json(dict(error='Transaction recovery storage is temporarily unavailable.',
                **({'action_nonce': nonce} if isinstance(nonce, str) else {}),
                transaction_state='acceptance_unknown', reason='storage_error', pending=True),
                status=503, error_reason='transaction_storage_unavailable')
        except ReservationError as exc:
            if method == "POST" and not hasattr(self, "_credential_body"):
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length > 0:
                    refused_body = min(length, 32 * 1024 * 1024)
                self.close_connection = True
            if method == "POST" and self._route == "/slots/assign" and exc.code == "reservation_credential_required":
                body = getattr(self, "_credential_body", None) or {}
                if not body and self._get_token() and 0 < refused_body <= 16 * 1024:
                    # Stale shims need a token- and launch-scoped diagnostic.
                    # This optional metadata has an absolute small budget and
                    # remains under unauthenticated admission/eviction limits.
                    self._header_reader.deadline = time.monotonic() + .05
                    try:
                        raw = self.rfile.read(refused_body)
                        refused_body -= len(raw)
                        parsed = _json_unicode_scalars(json.loads(raw.decode("utf-8")))
                        if isinstance(parsed, dict):
                            body = parsed
                    except (OSError, ValueError, UnicodeError, RecursionError):
                        pass
                    finally:
                        self._header_reader.deadline = None
                self.server.slots.record_registration_rejection(self.server.slots.authority.registration_digest(list(self.headers.items())),
                    reason=exc.code, message="Reservation is unknown to this bridge; restart through vnflight launch.",
                    game_id=body.get("game_id"), game_pid=body.get("game_pid"),
                    launch_id=body.get("launch_id"), expected_protocol=SHIM_PROTOCOL_VERSION,
                    received_protocol=body.get("shim_protocol_version"), authorized=False)
            if exc.code == 'credential_overloaded':
                self._respond_json(dict(error='credential_overloaded', retryable=True,
                    message='Too many requests from this peer. Retry the same operation identity after outstanding requests finish.'),
                    status=503, error_reason=exc.code)
            elif exc.code in {'slot_closed', 'generation_transition_failed'}:
                route, current, _ = self._resolve_slot()
                kind = current.request_kind(route, getattr(self, '_credential_body', None)) if current is not None else 'slotless'
                lifecycle = SlotLifecycle.CLOSED if exc.code == 'slot_closed' else SlotLifecycle.FAULTED
                outcome = getattr(exc, 'outcome', None) or AdmissionOutcome.blocked(
                    kind, evidence=ApplicationEvidence.REFUSED, lifecycle=lifecycle)
                status, refusal = outcome.response()
                self._respond_json(refusal, status=status, error_reason=outcome.reason)
            elif exc.code in {'reset_scope_changed', 'reset_identity_mismatch'}:
                self._respond_json(dict(error=exc.code, outcome='scope_changed', retryable=False,
                    message='This reset identity cannot be reconciled against the current target. Observe the slot before issuing another reset.'),
                    status=exc.status, error_reason=exc.code)
            else:
                self._respond_json({"error": exc.code, "credential_model": 1,
                "remediation": (exc.detail if exc.detail else
                    "This empty bridge is shutting down. Start or connect to a new bridge."
                    if exc.code == "bridge_closing" else
                    "This reservation has ended and its retained metadata has expired."
                    if exc.code == "reservation_retired" else
                    "This reservation has ended: the game session is closed and has no live controls. "
                    "Its transcript stays readable; launch the game again for a new session."
                    if exc.code == "reservation_ended" else
                    "The bridge could not prepare this game's storage; check that its data "
                    "folder is writable and has space (see the bridge log), then retry."
                    if exc.code == "claim_effect_unavailable" else
                    "Use a provisioned session and role-specific credential; legacy open mode and generic admin tokens are not supported.")}, status=exc.status, error_reason=exc.code)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception("Bridge credential dispatch failed")
            # An internal error does not mean the bridge vanished, nor prove
            # that a write was rejected. Keep clients on the nonce lookup path.
            route, current, _ = self._resolve_slot()
            if current is not None and current.lifecycle == SlotLifecycle.FAULTED:
                outcome = AdmissionOutcome.for_exception(
                    current.request_kind(route, getattr(self, '_credential_body', None)),
                    exc, lifecycle=current.lifecycle)
                status, refusal = outcome.response()
                self._respond_json(refusal, status=status, error_reason=outcome.reason)
            else:
                self._respond_json({"error": "internal_error",
                    "message": "Bridge handler failed; outcome may be unconfirmed."}, status=500, error_reason="bridge_fault")
        finally:
            self._buffer_response = False
        response = getattr(self, "_credential_response", None)
        if response:
            kind, data, status = response
            if kind == "png":
                self._respond_png(data)
            else:
                self._respond_json(data, status)
        after = getattr(self, '_after_operation', None)
        if after is not None:
            # The event reply was sent; retirement still drains durability.
            # Cleanup cannot rewrite
            # its outcome; failed retirement is retained by the retry scheduler.
            try:
                after()
            except Exception as exc:
                diagnostic('[slots] Deferred retirement failed: {}'.format(exc))
        if refused_body:
            # Publish the refusal before discarding a bounded amount of input.
            # Closing with unread bytes can otherwise replace the 403 with RST.
            try:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
                deadline = time.monotonic() + .25
                while refused_body and time.monotonic() < deadline:
                    self.connection.settimeout(max(.001, deadline - time.monotonic()))
                    chunk = self.rfile.read1(min(refused_body, 65536))
                    if not chunk:
                        break
                    refused_body -= len(chunk)
            except OSError:
                pass

    def do_GET(self):
        self._credential_dispatch("GET")

    def do_POST(self):
        self._credential_dispatch("POST")

    # -- CORS preflight --

    def do_OPTIONS(self) -> None:
        # No CORS approval headers: browser preflights fail, so pages
        # cannot make non-simple cross-origin requests to the bridge.
        if not self._request_allowed():
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- GET routes --

    def _authorized_GET(self) -> None:
        if not self._request_allowed():
            return
        raw_route = self._route
        query = self._parse_query()

        # --- Admin endpoints (no slot prefix) ---

        if raw_route == "/slots":
            if not self._slots_metadata_allowed():
                # Wording keeps the "missing token" marker that clients
                # use to detect token mismatches on /slots reads.
                self._respond_error(
                    403, 'invalid_credential', "Invalid or missing token for this bridge.")
                return
            self._respond_json({"slots": self.server.slots.list_slots()})
            return

        if raw_route == "/status":
            self._respond_json({"status": "ready", "version": __version__,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION})
            return
        if raw_route == "/":
            self._respond_json({"name": "vnflight bridge", "version": __version__, "credential_model": 1,
                "help": "Provision a launcher, create a reservation, then launch its game."})
            return
        if raw_route.startswith("/reservations/"):
            from urllib.parse import unquote
            identity = unquote(raw_route[len("/reservations/"):])
            result = self.server.slots.authority.status(list(self.headers.items()), identity)
            gs = self.server.slots.get(result["slot_id"])
            if gs is not None:
                # process_verified: the reported PID held the registering
                # connection. The launcher adopts no unverified registration.
                result.update(game_pid=gs.game_pid, game_process=gs.game_process,
                              registered_at=gs.registered_at, process_verified=gs.process_verified)
            obligation = self.server.slots.cleanup_obligations.get(identity)
            if obligation is not None:
                result['cleanup'] = obligation
            self._respond_json(result)
            return

        if raw_route == "/registration-rejection":
            # A rejected reservation token is deliberately not a bridge
            # credential, but possession of it proves ownership of this one
            # diagnostic. Never permit tokenless/game-id/PID lookups.
            token = self.server.slots.authority.registration_digest(list(self.headers.items()))
            if not token:
                self._respond_error(403, 'reservation_credential_required', "Registration token required.")
                return
            rejection = self.server.slots.registration_rejection(
                token,
                game_id=query.get("game_id"),
                launch_id=query.get("game_launch_id"),
                launch_started_at=query.get("launch_started_at"),
            )
            if rejection is None:
                self._respond_error(403 if self._access.slot_id is None else 404,
                                    'registration_rejection_unavailable', "No registration rejection available for this credential and binding.")
                return
            self._respond_json({"registration_rejection": rejection})
            return

        # --- Slot-scoped endpoints ---

        route, gs, err = self._resolve_slot()
        if gs is None:
            if route.lstrip("/") in ReservationAuthority.ENDED_READS | {"transaction"}:
                self._respond_json({"error": "result_unavailable"}, status=410, error_reason="result_unavailable")
                return
            self._respond_error(400, 'no_registered_game', err or "No game state available.")
            return

        # Slot-scoped GETs carry gameplay data (/state, /transcript,
        # /screenshot) or CONSUME state (/action pops the pending action,
        # /command pops queued commands).  All of them require the slot
        # capability already checked by the role gate. There is no open mode.
        if not self._check_slot_access(gs):
            return

        if route in {"/action", "/command"}:
            if not self._check_shim_protocol():
                return

        archived = getattr(self, "_reading_archive", False)
        if route == "/status":
            diagnostics = self.server._diagnostics.status()
            with gs._lock:
                status_now, closing_seq = gs._closure_barrier_locked(archived)
                resp = {
                    "status": status_now,
                    "version": __version__,
                    "shim_protocol_version": SHIM_PROTOCOL_VERSION,
                    "diagnostics": diagnostics,
                    "end_reason": gs.end_reason,
                    "event_counter": gs.event_counter,
                    "transcript_seq": closing_seq,
                    "game_pid": gs.game_pid,
                    "has_pending_request": not archived and gs.pending_request is not None,
                    "has_pending_command": not archived and bool(gs.pending_commands),
                    "context": gs.current_context,
                    "config": {
                        "auto_advance": gs.auto_advance,
                        "auto_advance_delay": gs.auto_advance_delay,
                        "infer_endings": gs.infer_endings,
                    },
                }
                # Include sticky anomaly flag (not cleared on read).
                if gs.anomaly_flag:
                    resp["anomaly"] = gs.anomaly_flag
            self._respond_json(resp)

        elif route == "/transport":
            self._respond_json(gs.transport_status())

        elif route == "/state":
            try:
                since = int(query.get("since", 0))
                if since < 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._respond_error(400, 'invalid_payload', "since must be a non-negative integer")
                return
            # transcript=none: a status reader skips the transcript.
            if query.get("transcript", "all") not in ("all", "none"):
                self._respond_error(400, 'invalid_payload', "transcript must be all or none")
                return
            state = gs.get_state(since=since, include_transcript=query.get("transcript", "all") == "all")
            if archived:
                state.update(status="ended", reservation_ended=True, screen=None,
                             pending_request=None, has_pending_action=False,
                             has_pending_command=False, pending_command_count=0,
                             restoration=None, custom_commands=[])
                state["game_state"] = {}
            self._respond_json(state)

        elif route == "/screen":
            self._respond_json({"screen": None} if archived else gs.get_screen_response())

        elif route == "/game_state":
            self._respond_json(dict({"game_state": {}} if archived else gs.get_game_state(include_decision=True),
                                    reservation_ended=archived))

        elif route == "/pending":
            req = None if archived else gs.get_pending_request()
            if req is None:
                self._respond_json({"pending": None})
            else:
                self._respond_json({"pending": req})

        elif route == "/transcript":
            last_n = query.get("last")
            try:
                last_n = int(last_n) if last_n else None
                if last_n is not None and last_n < 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._respond_error(400, 'invalid_payload', "last must be a non-negative integer")
                return
            self._respond_json(gs.get_transcript_response(last_n=last_n))

        elif route == "/action":
            request_id = query.get("request_id")
            action = gs.consume_action(request_id=request_id)
            if action is not None:
                self._respond_json({"action": action})
            else:
                self._respond_json({"action": None})

        elif route == "/input-result":
            request_id = query.get("request_id")
            if not request_id:
                self._respond_error(400, 'invalid_payload', "Missing request_id.")
                return
            result = gs.get_input_result(request_id, query.get('attempt_id'))
            if archived:
                result['reservation_ended'] = True
            self._respond_json(result)

        elif route == "/command":
            cmd = gs.consume_command(defer_handoff=True)
            if cmd is not None:
                with gs._lock:
                    records = gs._act_transactions if cmd.get('name') == 'act' else gs._recent_command_nonces
                    record = records.get(cmd.get('nonce')) or {}
                    self._dispatch_lease = (gs, cmd.get('nonce'), record.get('reserved_at'))
                    if cmd.get('name') == 'act':
                        self._dispatch_handoff = self._dispatch_lease
                self._respond_json({"command": cmd})
            else:
                self._respond_json({"command": None})

        elif route == "/transaction":
            nonce = query.get("action_nonce") or query.get("nonce")
            if not nonce:
                self._respond_error(400, 'invalid_payload', "Missing action_nonce.")
                return
            if "ack" in query:
                try:
                    acknowledged = gs.acknowledge_action_events(
                        nonce, int(query["ack"])
                    )
                except (TypeError, ValueError):
                    self._respond_error(400, 'invalid_payload', "Invalid transaction ack cursor.")
                    return
                if acknowledged == "unknown_nonce":
                    self._respond_error(404, 'unknown_action_nonce', "Unknown action nonce.")
                    return
                if acknowledged != "ok":
                    # Storage failure, not a missing transaction: the drain is
                    # still replayable, so the client must retry, not give up.
                    self._respond_error(
                        503,
                        'transaction_storage_unavailable', "Could not durably record the transaction ack "
                        "(reason: {}).".format(acknowledged),
                    )
                    return
            try:
                transaction = gs.get_action_transaction(nonce, independent="ack" not in query)
            except TransactionJournalError:
                self._respond_error(
                    503, 'transaction_storage_unavailable', "Transaction recovery storage is temporarily unavailable."
                )
                return
            if transaction is None:
                command_name = gs.command_name_for_nonce(nonce)
                if command_name:
                    self._respond_json(dict(
                        reason="nonce_family_mismatch", command=command_name, command_nonce=nonce,
                        error="This is a command nonce, not an action nonce. "
                              "Use the original command tool with command_nonce to observe its result."),
                        status=409, error_reason="nonce_family_mismatch")
                else:
                    self._respond_error(404, 'unknown_action_nonce', "Unknown action nonce.")
            else:
                self._respond_json({"transaction": transaction, "transport": gs.transport_status()})

        elif route == "/context":
            ctx = gs.get_context()
            self._respond_json({"context": ctx})

        elif route == "/inventory":
            with gs._lock:
                snapshot = {"inventory": list(gs.current_inventory),
                            "version": gs.inventory_version}
            self._respond_json(snapshot)

        elif route == "/screenshot":
            snapshot = gs.get_screenshot_snapshot(query.get("capture_id"))
            screenshot = snapshot["screenshot"]
            if screenshot is None:
                self._respond_error(404, 'screenshot_unavailable', "No screenshot available.")
            else:
                accept = self.headers.get("Accept", "")
                if "image/png" in accept:
                    self._respond_png(screenshot)
                else:
                    self._respond_json(snapshot)

        else:
            self._respond_error(404, 'unknown_route', f"Unknown route: {raw_route}")

    # -- POST routes --

    @staticmethod
    def _valid_reset_scope(scope):
        return (isinstance(scope, dict) and set(scope) == {'instance_id', 'reset_generation'}
                and isinstance(scope['instance_id'], str) and bool(scope['instance_id'])
                and type(scope['reset_generation']) is int and scope['reset_generation'] >= 0)

    def _authorized_POST(self) -> None:
        if not self._request_allowed():
            return
        if not self._check_post_content_type():
            return
        raw_route = self._route
        body = self._read_json()
        if body is None and self.headers.get("Content-Length", "0") == "0":
            body = {}
        if body is None:
            self._respond_error(400, 'invalid_payload', "Expected a JSON object with finite numbers.")
            return
        def valid_fields(value, protocol_fields=False):
            if isinstance(value, dict):
                for key, item in value.items():
                    if protocol_fields and key in {"id", "request_id", "nonce", "action_nonce"} and isinstance(item, (list, dict)):
                        return False
                    if protocol_fields and key in {"name", "type", "token"} and item is not None and not isinstance(item, str):
                        return False
                    if protocol_fields and key == "config" and not isinstance(item, dict):
                        return False
                    if protocol_fields and key == "args" and not isinstance(item, dict):
                        return False
                    if protocol_fields and key == "auto_advance_delay":
                        try:
                            if not math.isfinite(float(item)) or float(item) < 0:
                                return False
                        except (ValueError, TypeError, OverflowError):
                            return False
                    if not valid_fields(item, protocol_fields and key in {
                            "config", "playback_config", "pending_request", "game_state"}):
                        return False
            elif isinstance(value, list):
                return all(valid_fields(item) for item in value)
            elif isinstance(value, float) and not math.isfinite(value):
                return False
            return True
        if not valid_fields(body, True):
            self._respond_error(400, 'invalid_payload', "Invalid request field type or non-finite number.")
            return

        # --- Admin endpoints (no slot prefix) ---

        headers = list(self.headers.items())
        authority = self.server.slots.authority
        if raw_route == "/launchers":
            self._respond_json(authority.mint_launcher(headers), 201)
            return
        if raw_route == "/admission":
            # stop --bridge-only closes admission atomically with its final
            # emptiness check (the idle shutdown's rule), and reopens it if
            # the stop then fails.
            if body not in ({"operation": "close"}, {"operation": "reopen"}):
                self._respond_error(400, 'invalid_payload', "operation must be close or reopen")
                return
            if body["operation"] == "close":
                with self.server.slots._lock:
                    closed = self.server.slots.is_empty() and authority.close_if_empty()
            else:
                authority.reopen()
                closed = False
            self._respond_json({"closed": bool(closed)})
            return
        if raw_route == "/launchers/revoke":
            authority.revoke_launcher(headers, body.get("launcher_id"))
            self._respond_ok()
            return
        if raw_route == "/reservations":
            if set(body) != {"game_id", "game_launch_id", "slot_token", "shim_token_hash"}:
                raise ReservationError(400, "invalid_reservation_fields")
            status, result = authority.create(headers, **body)
            self._respond_json(result, status)
            return
        if raw_route.startswith("/reservations/") and raw_route.endswith("/cancel"):
            from urllib.parse import unquote
            identity = unquote(raw_route[len("/reservations/"):-len("/cancel")])
            self._respond_json(authority.cancel(headers, identity))
            return
        if raw_route.startswith('/reservations/') and raw_route.endswith('/cleanup'):
            from urllib.parse import unquote
            identity = unquote(raw_route[len('/reservations/'):-len('/cleanup')])
            # basis "installation": the stopping client's own claim census is
            # uncertain, which this bridge cannot observe; that client
            # releases it after its census proves the exit.
            if (set(body) - {'operation', 'basis'} or 'operation' not in body
                    or body['operation'] not in ('retain', 'verify', 'abandon', 'release')
                    or ('basis' in body and (body['operation'] != 'retain'
                                             or body['basis'] != 'installation'))):
                raise ReservationError(400, 'invalid_cleanup_operation')
            if body['operation'] == 'abandon' and self._access.role != 'admin':
                raise ReservationError(403, 'admin_required')
            record = authority.status(headers, identity, allow_admin=True)
            obligations = self.server.slots.cleanup_obligations
            if body['operation'] == 'retain':
                gs = self.server.slots.get(record['slot_id'])
                obligation = obligations.retain(identity, self.server.bridge_launch_id, record['slot_id'],
                    gs.game_pid if gs is not None else record.get('game_pid'),
                    gs.game_process if gs is not None else None,
                    gs.game_process_lifetime if gs is not None else None,
                    basis=body.get('basis'))
            else:
                try:
                    obligation = obligations.finish(identity, abandon=body['operation'] == 'abandon',
                        live=record['state'] not in ('ended', 'cancelled', 'expired'),
                        owner_release=body['operation'] == 'release')
                except ValueError as exc:
                    raise ReservationError(409, 'cleanup_unverified') from exc
            self._respond_json({'cleanup': obligation})
            if self.server.slots.is_empty():
                _schedule_shutdown(self.server)
            return
        if raw_route == "/slots/assign":
            try:
                result = self.server.slots.claim_registration(headers, body, connection=(
                    self.client_address, self.connection.getsockname()))
                self.server.slots.clear_registration_attempt(
                    self.server.slots.authority.registration_digest(list(self.headers.items())), game_id=body.get("game_id"),
                    game_pid=body.get("game_pid"), launch_id=body.get("launch_id"))
                self._respond_json(result)
            except ReservationError as exc:
                self.server.slots.record_registration_rejection(self.server.slots.authority.registration_digest(list(self.headers.items())),
                    reason=exc.code, message=exc.detail or exc.code, game_id=body.get("game_id"),
                    game_pid=body.get("game_pid"), launch_id=body.get("launch_id"),
                    expected_protocol=SHIM_PROTOCOL_VERSION, received_protocol=body.get("shim_protocol_version"),
                    retry_mode=body.get("registration_retry_mode"),
                    retry_until=body.get("registration_retry_until"),
                    first_rejected_at=body.get("registration_first_rejected_at"))
                if exc.code == "shim_protocol_mismatch":
                    self._respond_json({"error": exc.code, "reason": exc.code,
                        "expected": SHIM_PROTOCOL_VERSION,
                        "received": self.server.slots._registration_value(body.get("shim_protocol_version")),
                        "remediation": "Run install-shim for this game, then restart it."}, status=409, error_reason="shim_protocol_mismatch")
                    return
                raise
            return
        if raw_route.startswith("/slots/free/"):
            slot_id = self._access.slot_id
            def release(_):
                if self.server.slots.get(slot_id) is not None:
                    ok, error = self.server.slots.free_with_status(slot_id)
                    if not ok:
                        if error == 'reservation_busy':
                            raise Busy(not_applied=True)
                        if error == 'generation_transition_failed':
                            raise GenerationTransitionError(error)
                        raise OSError("archive_unavailable")
            self._respond_json(authority.end(headers, slot_id, effect=release, audit=False))
            if self.server.slots.is_empty():
                _schedule_shutdown(self.server)
            return

        # Global reset (no slot prefix) — admin only.
        if raw_route == "/reset":
            if not self._check_shim_protocol():
                return
            if not self._check_admin():
                return
            request_id = body.get('request_id') if body.get('origin') == 'client' else None
            if body.get('origin') == 'client' and (not isinstance(request_id, str) or not 0 < len(request_id) <= 128):
                self._respond_error(400, 'invalid_payload', 'Client reset requires a request_id (1-128 characters).')
                return
            targets = body.get('issued_against') if request_id is not None else None
            if request_id is not None and (not isinstance(targets, dict) or any(
                    not key.isdecimal() or not self._valid_reset_scope(scope) for key, scope in targets.items())):
                self._respond_error(400, 'invalid_payload', 'Reset requires the observed scope of each target slot.')
                return
            with self.server.slots._lock:
                slots = (list(self.server.slots.slots.items()) if targets is None else
                         [(int(key), self.server.slots.slots.get(int(key))) for key in targets])
            results = []
            for slot_id, gs in slots:
                receipt = {}
                if gs is None:
                    results.append(dict(slot_id=slot_id, outcome='retired'))
                    continue
                try:
                    with authority.operation_lock(slot_id):
                        if self.server.slots.get(slot_id) is not gs:
                            result = 'retired'
                        else:
                            result = ('retired' if gs._sealed_transactions is not None else
                                      'reset' if gs.reset(request_id=request_id,
                                          issued_against=targets.get(str(slot_id)) if targets is not None else None,
                                          receipt=receipt) else 'persistence_failed')
                            if result == 'reset':
                                result = receipt['outcome']
                except Busy as exc:
                    classification = gs.request_kind('/reset', body)
                    blocked = AdmissionOutcome.for_exception(classification, exc,
                                                       lifecycle=gs.lifecycle)
                    result = ('retired' if blocked.reason == 'slot_closed' else
                              'generation_transition_failed' if blocked.retry == 'never' else
                              'busy' if blocked.applied == 'no' else 'unconfirmed')
                except ReservationError as exc:
                    result = exc.code
                except Exception as exc:
                    blocked = AdmissionOutcome.for_exception(gs.request_kind('/reset', body), exc,
                                                               lifecycle=gs.lifecycle)
                    result = ('generation_transition_failed' if blocked.reason == 'generation_transition_failed'
                              else 'unconfirmed')
                with gs._lock:
                    pending = (gs._generation_fence is not None and gs._generation_fence.kind == 'reset'
                               and gs._generation_fence.record.get('reset_request_id') == request_id)
                if pending and result not in ('reset', 'retired', 'generation_transition_failed', 'reset_identity_mismatch', 'reset_scope_changed'):
                    result = 'unconfirmed'
                slot_result = dict(slot_id=slot_id, outcome='scope_changed' if result in (
                    'reset_identity_mismatch', 'reset_scope_changed') else result)
                if slot_result['outcome'] == 'scope_changed':
                    slot_result['reason'] = result
                if result in ('reset', 'already_applied'):
                    slot_result.update(receipt)
                if pending:
                    slot_result['pending'] = True
                results.append(slot_result)
            summary = summarize_reset(results)
            status, reason = summary.pop('status'), summary.pop('error_reason')
            self._respond_json(dict(summary, slots=results), status=status, error_reason=reason)
            return

        # --- Slot-scoped endpoints ---

        if body is None and raw_route not in ("/reset",):
            # Check if it's a slot-prefixed reset.
            _, route_check, _ = self._resolve_slot()
            if route_check != "/reset":
                self._respond_error(400, 'invalid_payload', "Invalid or missing JSON body.")
                return

        if raw_route == "/inventory":
            self._respond_error(
                400,
                'invalid_payload', "Inventory updates require an explicit slot prefix.",
            )
            return

        route, gs, err = self._resolve_slot()
        if gs is None:
            if route.lstrip('/') in ReservationAuthority.SLOT_BODY_READS:
                self._respond_error(410, 'result_unavailable', 'Retained command result is unavailable.')
                return
            self._respond_error(400, 'no_registered_game', err or "No game state available.")
            return

        # Token check for slot writes.  /event and /request (shim pushes)
        # are gated too: a forged POST /event with type=process_exiting frees
        # the slot, and forged /request events poison the transcript.
        # The shim authenticates with the token handed to the game
        # process via the VNFLIGHT_SHIM_TOKEN environment variable. Agent slot secrets cannot publish shim effects.
        _GATED_ROUTES = {"/act", "/command", "/command-result", "/visual-history", "/config", "/inventory",
                         "/reset", "/event", "/request", "/transport", "/transport/retry"}
        if route in _GATED_ROUTES:
            if not self._check_slot_access(gs):
                return
        if route in {"/event", "/request", "/reset", "/transport"}:
            if not self._check_shim_protocol():
                return

        if route == '/visual-history':
            try:
                if (set(body) - {'after', 'limit', 'images', 'automatic', 'eligibility', 'status_only', 'view'}
                        or len(json.dumps(body).encode('utf-8')) > 2 * 1024 * 1024
                        or type(body.get('automatic', False)) is not bool):
                    raise ValueError('Invalid visual history request')
                history = gs.get_visual_history(**body)
            except ValueError as exc:
                self._respond_error(400, 'invalid_payload', str(exc))
                return
            self._respond_json(history)
            return

        if route == '/command-result':
            success, message, ack = gs.observe_command_result(body)
            self._respond_json(ack if success else {"error": message, **ack},
                               status=200 if success else 409,
                               error_reason=None if success
                               else 'result_unavailable' if ack.get('reason') in TERMINAL_UNKNOWN_COMMAND_REASONS
                               else 'command_rejected')
            return

        if route == "/transport":
            try:
                self._respond_json(gs.transport_status(body, check_instance=True))
            except ReservationError:
                raise
            except ValueError as exc:
                self._respond_error(400, 'invalid_transport_report', str(exc))
            return

        if route == "/transport/retry":
            result = gs.retry_transport(str(body.get("suspension_id") or ""))
            self._respond_json(result, status=409 if result.get("error") else 200, error_reason="transport_recovery_refused")
            return

        if route in {"/act", "/command"}:
            transport = gs.transport_status()
            if transport_health(transport)["blocks_commands"] and gs.request_kind(route, body) != 'replay':
                self._respond_json({"success": False,
                    "delivery": DELIVERY_NOT_SENT, "execution_applied": False, "accepted": False,
                    "error": transport_health(transport)["message"],
                    "reason": "shim_transport_" + transport["state"], "transport": transport}, status=409,
                    error_reason="shim_transport_" + transport["state"])
                return

        if route == "/event":
            from .shim_schema import shim_payload_error
            error = shim_payload_error(body)
            if error:
                self._respond_error(400, 'invalid_payload', error)
                return
            try:
                seq = gs.push_event(body)  # type: ignore[arg-type]
            except TransactionJournalError as exc:
                # No event acknowledgment: preserve the source occurrence until
                # the journal can accept it again, even after a long outage.
                # The failed flush already recorded the OS cause; this wrapper
                # ("backlog is full") must not overwrite it.
                gs._note_journal_failure(exc.__cause__ if isinstance(exc.__cause__, OSError) else None)
                self._respond_json({"error": "event_journal_unavailable",
                    "message": str(exc), "error_class": "retry",
                    "retryable": True}, status=503, error_reason="event_journal_unavailable")
                return
            except ValueError as exc:
                self._respond_error(400, 'invalid_payload', str(exc))
                return
            if seq is None:
                self._respond_error(409, 'slot_closed', "Slot is closed.")
                return
            self._respond_json({"seq": seq})

            if (body and body.get("type") in ("process_exiting", "process_gone")
                    and self._route_policy('POST').get('after_response') == 'stream_closed'):
                self._after_operation = lambda: self._after_stream_closed(gs, body)

        elif route == "/request":
            from .shim_schema import shim_payload_error
            error = shim_payload_error(body)
            if error:
                self._respond_error(400, 'invalid_payload', error)
                return
            if gs.set_pending_request(body):  # type: ignore[arg-type]
                self._respond_ok("Request registered.")
            else:
                self._respond_error(409, 'slot_closed', "Slot is closed.")

        elif route == "/act":
            success, message = gs.submit_action(body)  # type: ignore[arg-type]
            if success:
                outcome = gs.get_input_result(body["request_id"])
                self._respond_json({**outcome, "message": message,
                                    "ok": True, "accepted": True,
                                    "confirmed": outcome["status"] == "resolved",
                                    "success": outcome["status"] == "resolved"})
            elif message == _UNSUPPORTED_LEGACY_ACTION:
                self._respond_json({"error": message, "success": False,
                                    "reason": "unsupported_legacy_action"}, status=400, error_reason="unsupported_legacy_action")
            else:
                self._respond_error(409, 'input_conflict', message)

        elif route == "/command":
            success, message, ack = gs.submit_command_with_ack(body)  # type: ignore[arg-type]
            if success:
                self._respond_json({
                    "status": "accepted", "message": message, **ack,
                })
            else:
                # 503 when recovery storage is the problem (retry the same
                # nonce), 409 for a state conflict the caller can wait out or
                # must resolve — a full queue, a stale generation, a closed
                # slot, another act still in flight — and 400 only for a
                # malformed command.  action_in_flight is a conflict, not a
                # client error: the request is well-formed and becomes valid
                # once the prior transaction settles.  client.py treats 400 and
                # 409 identically (no retry, return the body), so the change is
                # transparent to it.
                if ack.get("reason") in {"persistence_error", "storage_error"}:
                    status = 503
                elif (
                    ack.get("reason") in {
                        "queue_full", "load_presentation_pending", "back_timeline_superseded",
                        "stale_generation", "slot_closed", "stream_closed", "action_in_flight",
                        "stale_surface", "admission_revoked_before_dispatch",
                        "stale_game_instance", "load_superseded", "load_superseded_before_dispatch",
                        "load_already_applied",
                        "act_retry_payload_mismatch", "command_retry_identity_unavailable",
                        "command_result_unavailable",
                        "nonce_family_mismatch",
                    }
                ):
                    status = 409
                else:
                    status = 400
                # A retired command's outcome cannot be read again: not a
                # repairable rejection beside retry_safe=False (R1-3).
                self._respond_json({"error": message, **ack}, status=status,
                    error_reason="command_storage_unavailable" if ack.get("reason") in {
                        "persistence_error", "storage_error"}
                    else "result_unavailable" if ack.get("reason") in TERMINAL_UNKNOWN_COMMAND_REASONS
                    else "command_rejected")

        elif route == "/config":
            if body:
                config = body.get("config", {})
                if "auto_advance" in config and type(config["auto_advance"]) is not bool:
                    self._respond_error(400, 'invalid_payload', "auto_advance must be a boolean.")
                    return
                if "infer_endings" in config and not (config["infer_endings"] is None
                                                      or type(config["infer_endings"]) is bool):
                    self._respond_error(400, 'invalid_payload', "infer_endings must be a boolean or null.")
                    return
                updated_config = gs.update_config(config)
                if updated_config is None:
                    self._respond_error(409, 'slot_closed', "Slot is closed.")
                    return
                self._respond_json(
                    {
                        "status": "accepted",
                        "config": updated_config,
                    }
                )
            else:
                self._respond_json(
                    {
                        "status": "ok",
                        "config": {
                            "auto_advance": gs.auto_advance,
                            "auto_advance_delay": gs.auto_advance_delay,
                            "infer_endings": gs.infer_endings,
                        },
                    }
                )

        elif route == "/reset":
            if self._access.role != 'shim' and any(key in body for key in (
                    '_shim_instance', '_source_id', '_source_seq', 'cause_nonce', 'carry_story',
                        'keep_history')):
                self._respond_error(403, 'shim_credential_required', 'Shim reset evidence requires the shim credential.')
                return
            cause_nonce = body.get("cause_nonce") if isinstance(body, dict) else None
            source = body if isinstance(body, dict) and '_shim_instance' in body else None
            request_id = body.get('request_id') if body.get('origin') == 'client' else None
            scope = body.get('issued_against') if request_id is not None else None
            if request_id is not None and not self._valid_reset_scope(scope):
                self._respond_error(400, 'invalid_payload', 'Reset requires the observed instance and generation.')
                return
            receipt = {}
            if gs.reset(cause_nonce=cause_nonce if isinstance(cause_nonce, str) else None, source=source,
                        request_id=request_id, issued_against=scope, receipt=receipt):
                self._respond_json(dict(ok=True, **receipt,
                    message='Reset already applied; no new reset performed.' if receipt.get('deduplicated') else 'State reset.'))
            elif gs._generation_fence is not None:
                if gs.lifecycle == SlotLifecycle.FAULTED:
                    raise ReservationError(409, 'generation_transition_failed')
                self._respond_json(dict(error='generation_commit_pending', retryable=True,
                    outcome='unconfirmed', pending=True,
                    message='Reset commit is pending; the same reset will retry automatically.'),
                    status=503, error_reason='generation_commit_pending')
            elif gs.lifecycle == SlotLifecycle.CLOSED:
                self._respond_error(409, 'slot_closed', "Slot is closed.")
            else:
                status, refusal = write_refusal("reset_storage_unavailable")
                self._respond_json(refusal, status=status, error_reason="reset_storage_unavailable")

        elif route == "/inventory":
            self._respond_error(410, 'inventory_writes_retired', "Inventory writes are retired. Adapter inventory_modify commands require the local operator debug marker.")

        else:
            self._respond_error(404, 'unknown_route', f"Unknown route: {raw_route}")


# ---------------------------------------------------------------------------
# Threaded HTTP Server
# ---------------------------------------------------------------------------


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """An HTTP server that handles each request in a new thread."""
    request_queue_size = 128

    def __init__(self, address, handler, *, manager=None, manager_factory=None,
                 bridge_launch_id=None, keep_alive=None, creator_process=None):
        if manager is not None and manager_factory is not None:
            raise ValueError("Supply a manager or a manager factory, not both")
        self.slots = None
        self._request_slots = threading.BoundedSemaphore(64)
        self._header_lock = threading.Lock()
        self._header_connections = {}
        self._header_limit = 16
        self._credential_limit = 8
        self._credential_requests = {}
        self._credential_counts = {}
        self._overload_connections = {}
        self._closed = threading.Event()
        self._serving = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._shutdown_deadline = None
        self._creator_process = creator_process
        self._creator_gone = False
        self._diagnostics = DiagnosticLog(start=False)
        self._access_log = self._diagnostics.queue
        self._access_log_thread = self._diagnostics.thread
        self._access_log_shutdown = None
        self.shutdown_grace_seconds = 10.0
        self.bridge_launch_id = (bridge_launch_id or os.environ.get("VNFLIGHT_BRIDGE_LAUNCH_ID")
                                 or secrets.token_hex(24))
        self.keep_alive = (os.environ.get("VNFLIGHT_KEEP_ALIVE") == "1"
                           if keep_alive is None else bool(keep_alive))
        self.allowed_hosts = set()
        host, port = address[:2]
        credential_bridge_url("http://{}:{}".format("[{}]".format(host) if ":" in host else host, port or 1))
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)
        try:
            self.slots = (manager if manager is not None else
                          manager_factory(self.server_address) if manager_factory is not None else
                          SlotManager(load_archives=False))
            self.slots.activate_credentials(self.bridge_launch_id)
            self._diagnostics.thread.start()
            self._journal_retry_thread = threading.Thread(
                target=self._retry_journals, name="bridge-journal-retry", daemon=True)
            self._journal_retry_thread.start()
            self._lifecycle_thread = threading.Thread(
                target=self._watch_lifecycle, name="bridge-lifecycle", daemon=True)
            self._lifecycle_thread.start()
        except BaseException:
            self.server_close()
            raise

    @property
    def _access_log_dropped(self):
        return self._diagnostics.status()['dropped']

    def log(self, message):
        self._diagnostics.log(message)

    def serve_forever(self, poll_interval=.5):
        self._serving.set()
        try:
            return super().serve_forever(poll_interval)
        finally:
            self._serving.clear()

    def schedule_idle_shutdown(self):
        # Repeated empty notifications share one deadline and one watcher thread.
        with self._lifecycle_lock:
            if self._shutdown_deadline is None:
                self._shutdown_deadline = time.monotonic() + self.shutdown_grace_seconds

    def _watch_lifecycle(self):
        next_creator_check = 0.0
        while not self._closed.wait(.05):
            now = time.monotonic()
            if self._creator_process is not None and not self._creator_gone and now >= next_creator_check:
                next_creator_check = now + 1.0
                try:
                    self._creator_gone = owned_process_state(self._creator_process) == "dead"
                except Exception:
                    pass  # An unavailable identity query cannot prove death.
            if self._creator_gone:
                self.schedule_idle_shutdown()
            with self._lifecycle_lock:
                if self._shutdown_deadline is None or now < self._shutdown_deadline:
                    continue
                if not self._serving.is_set():
                    continue
                self._shutdown_deadline = None
            # Reservation admission uses this same manager lock. Closing the
            # authority prevents a new launch between this check and shutdown.
            with self.slots._lock:
                stop = self.slots.is_empty() and self.slots.authority.close_if_empty()
            if stop:
                diagnostic("[slots] Empty bridge lifecycle ended — shutting down.")
                self.shutdown()
                return

    def _retry_journals(self):
        # Do not do filesystem I/O in the HTTP accept loop. Each live slot's
        # existing journal/snapshot locks serialize this with request writers.
        diagnostic_after = {}
        def failed(owner, error):
            key = (id(owner), type(error))
            now = time.monotonic()
            if now >= diagnostic_after.get(key, 0):
                diagnostic_after[key] = now + 30.0
                self.log('Journal retry failed ({}): {}'.format(type(error).__name__, error))
        while not self._closed.wait(.25):
            with self.slots._lock:
                states = list(self.slots.slots.values())
            owners = {id(self.slots)} | {id(state) for state in states}
            diagnostic_after = {key: after for key, after in diagnostic_after.items()
                                if key[0] in owners}
            for state in states:
                if self._closed.is_set():
                    return
                try:
                    state.retry_journal()
                except Busy:
                    continue
                except OSError as error:
                    state._note_journal_failure(error)
                except Exception as error:
                    # Domain failures and a broken optional task must not stop
                    # retries, terminal frees, or shutdown for every other slot.
                    state._note_journal_failure()
                    failed(state, error)
            try:
                if self.slots.retry_terminal_frees() and self.slots.is_empty():
                    _schedule_shutdown(self)
            except Busy:
                pass
            except Exception as error:
                failed(self.slots, error)

    def header_complete(self, request):
        with self._header_lock:
            self._header_connections.pop(request, None)

    def admit_authorized_request(self, request, access):
        # Authorization supplies the binding; aliases and query strings cannot
        # mint new budgets. Agent and shim retain separate shares. Slotless
        # public, operator and launcher requests each share their role's budget.
        key = (access.role, access.bridge_launch_id,
               access.game_launch_id if access.role in {'slot', 'shim'} else None)
        with self._header_lock:
            if request in self._credential_requests:
                return self._credential_requests[request] == key
            count = self._credential_counts.get(key, 0)
            if count >= self._credential_limit:
                return False
            self._credential_requests[request] = key
            self._credential_counts[key] = count + 1
            self._header_connections.pop(request, None)
            return True

    def release_request_budget(self, request):
        with self._header_lock:
            self._header_connections.pop(request, None)
            key = self._credential_requests.pop(request, None)
            if key is not None:
                remaining = self._credential_counts[key] - 1
                if remaining:
                    self._credential_counts[key] = remaining
                else:
                    del self._credential_counts[key]

    def refuse_overloaded_connection(self, request):
        # A tiny, non-blocking response needs neither a worker nor a parsed
        # request. It contains no route/credential data and grants no CORS access.
        body = json.dumps(bridge_error_payload(dict(error='bridge_overloaded', retryable=True,
            message='Bridge workers are busy. Retry the same operation identity.'),
            'bridge_overloaded')).encode('ascii')
        response = (b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n'
            b'Content-Type: application/json\r\nRetry-After: 1\r\nContent-Length: '
            + str(len(body)).encode('ascii') + b'\r\n\r\n' + body)
        try:
            request.setblocking(False)
            request.sendall(response)
            request.shutdown(socket.SHUT_WR)
        except OSError:
            self.shutdown_request(request)
            return  # A saturated/closed socket cannot stall the accept loop.
        # A close with unread request bytes can erase the reply with TCP RST.
        # Drain without workers or blocking the accept loop; retain at most one
        # header budget of sockets, each for a short bounded grace period.
        with self._header_lock:
            oldest = None
            if len(self._overload_connections) >= self._header_limit:
                oldest = next(iter(self._overload_connections))
                self._overload_connections.pop(oldest)
            self._overload_connections[request] = time.monotonic() + .25
        if oldest is not None:
            self.shutdown_request(oldest)

    def service_actions(self):
        super().service_actions()
        with self._header_lock:
            pending = list(self._overload_connections.items())
        for request, deadline in pending:
            done = time.monotonic() >= deadline
            try:
                # Read a bounded chunk per accept-loop turn, even if the peer
                # keeps sending. No body is parsed or dispatched here.
                done = not request.recv(65536) or done
            except BlockingIOError:
                pass
            except OSError:
                done = True
            if done:
                with self._header_lock:
                    self._overload_connections.pop(request, None)
                self.shutdown_request(request)

    def process_request(self, request, client_address):
        # Unauthenticated connections have a smaller, oldest-first eviction budget.
        # Keep refused bodies here too; neither slow headers nor uploads may
        # monopolize the pool used by authenticated work.
        with self._header_lock:
            oldest = None
            if len(self._header_connections) >= self._header_limit:
                oldest = next(iter(self._header_connections))
                self._header_connections.pop(oldest)
            self._header_connections[request] = None
        if oldest is not None:
            try:
                oldest.shutdown(socket.SHUT_RDWR)
                oldest.close()
            except OSError:
                pass
        # Never block the accept loop on a worker or an overload response.
        if not self._request_slots.acquire(blocking=False):
            self.header_complete(request)
            self.refuse_overloaded_connection(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.header_complete(request)
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.release_request_budget(request)
            self._request_slots.release()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], _HeaderConnectionEvicted):
            return
        super().handle_error(request, client_address)

    def server_close(self):
        self._closed.set()
        with self._header_lock:
            overloaded = list(self._overload_connections)
            self._overload_connections.clear()
        for request in overloaded:
            self.shutdown_request(request)
        lifecycle_thread = getattr(self, "_lifecycle_thread", None)
        if lifecycle_thread is not None and lifecycle_thread is not threading.current_thread():
            lifecycle_thread.join(timeout=1.0)
        self._access_log_shutdown = self._diagnostics.close()
        if any(self._access_log_shutdown.values()):
            diagnostic('[bridge] Diagnostic shutdown: {} pending, {} dropped.'.format(
                self._access_log_shutdown['pending'], self._access_log_shutdown['dropped']))
        retry_thread = getattr(self, "_journal_retry_thread", None)
        if retry_thread is not None and retry_thread is not threading.current_thread():
            retry_thread.join(timeout=1.0)
        try:
            if self.slots is not None:
                self.slots.stop_pid_watchdog()
                with self.slots._lock:
                    active = list({id(state): state for state in (
                        list(self.slots.slots.values()) + list(self.slots.transaction_archives.values()))}.values())
                shutdown_deadline = time.monotonic() + 5.0
                for state in active:
                    try:
                        pending = state._durability.close(timeout=max(0.0, shutdown_deadline - time.monotonic()))
                        if pending:
                            diagnostic('[bridge] Shutdown with {} unacknowledged write batches.'.format(pending))
                        try:
                            if not pending:
                                state._flush_log()
                        finally:
                            state._close_log()
                    except Busy:
                        diagnostic('[bridge] Log writer still busy at shutdown; continuing cleanup.')
                    except Exception as exc:
                        diagnostic('[bridge] Slot writer cleanup failed: {}; continuing cleanup.'.format(exc))
        finally:
            super().server_close()

    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        # Windows SO_REUSEADDR permits a second listener on the same endpoint;
        # endpoint ownership also protects the bridge's durable storage.
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
    daemon_threads = True
    verbose: bool = False
    # Extra hostnames accepted in the Host header (beyond localhost
    # names and IP literals).  Populated from the bind host and the
    # VNFLIGHT_ALLOWED_HOSTS environment variable (comma-separated).
    allowed_hosts: set[str]


def _extra_allowed_hosts(bind_host: str) -> set[str]:
    hosts = set()
    if bind_host and bind_host not in ("0.0.0.0", "::"):
        hosts.add(bind_host.lower())
    env_hosts = os.environ.get("VNFLIGHT_ALLOWED_HOSTS", "")
    for h in env_hosts.split(","):
        h = h.strip().lower()
        if h:
            hosts.add(h)
    return hosts


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def run_bridge_server(host: str = "127.0.0.1", port: int = 8385, verbose: bool = True,
                      max_slots: int = 16, admin_token: str | None = None,
                      require_token: bool = False) -> str:
    """Start the bridge server. Returns the admin token."""
    admin_token = admin_token or os.environ.get("VNFLIGHT_ADMIN_TOKEN") or secrets.token_urlsafe(32)
    if "VNFLIGHT_TOKEN" in os.environ:
        raise ValueError("VNFLIGHT_TOKEN is retired; use VNFLIGHT_ADMIN_TOKEN for bridge startup")
    def manager_factory(address):
        # Called only after bind: a duplicate endpoint must not touch its journals.
        endpoint = f"{address[0].replace(':', '_')}-{address[1]}"
        from .lib import user_data_dir
        storage_dir = os.path.join(user_data_dir(), "bridge", "logs", "endpoints", endpoint)
        if os.environ.get("VNFLIGHT_PRIVATE_BRIDGE") == "1":
            # One owned private incarnation, never a reusable per-port store.
            identity = os.environ.get("VNFLIGHT_BRIDGE_LAUNCH_ID", "")
            if not identity or any(c not in '0123456789abcdef' for c in identity):
                raise ValueError('Private bridge requires a generated launch identity')
            storage_dir = os.path.join(user_data_dir(), "bridge", "private", identity)
        return SlotManager(max_slots=max_slots, admin_token=admin_token,
                           require_token=require_token, storage_dir=storage_dir)
    creator_process = None
    if os.environ.get("VNFLIGHT_PRIVATE_BRIDGE") == "1":
        from .process_ownership import _valid_owned_record
        creator_process = json.loads(os.environ.get("VNFLIGHT_BRIDGE_CREATOR", "null"))
        if creator_process is not None and not _valid_owned_record(creator_process, persisted=True):
            raise ValueError("Private bridge creator identity is invalid")
    server = ThreadedHTTPServer((host, port), BridgeHandler, manager_factory=manager_factory,
                               creator_process=creator_process)
    slots = server.slots
    server.verbose = verbose
    server.allowed_hosts = _extra_allowed_hosts(host)

    try:
        if os.environ.get("VNFLIGHT_PRIVATE_BRIDGE") != "1":
            from .session_runtime import persist_operator_bridge
            from .credentials import CredentialBinding
            from .lib import user_data_dir
            bind_host, bind_port = server.server_address[:2]
            url_host = "[{}]".format(bind_host) if ":" in bind_host else bind_host
            persist_operator_bridge(user_data_dir(), CredentialBinding(
                "http://{}:{}".format(url_host, bind_port), server.bridge_launch_id), slots.admin_token,
                archive_scope=slots.enable_session_retention())
        diagnostic("vnflight bridge {}: credential model 1, loopback {}:{}".format(__version__, host, server.server_address[1]))

        slots.start_pid_watchdog(interval=10.0, on_empty=lambda: _schedule_shutdown(server))
    except BaseException:
        server.server_close()
        raise

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        diagnostic("\nShutting down bridge server...")
        server.shutdown()
        diagnostic("Goodbye!")
    finally:
        server.server_close()
    return slots.admin_token


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ren'Py LLM Player — Bridge Server",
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
    parser.add_argument(
        "--token",
        default=None,
        help="Admin token (generated if omitted)",
    )
    parser.add_argument(
        "--require-token",
        action="store_true",
        default=False,
        help="Deprecated no-op: authentication is always required",
    )

    args = parser.parse_args()
    if args.token is not None:
        parser.error("--token is retired; pass VNFLIGHT_ADMIN_TOKEN at bridge startup")
    verbose = args.verbose and not args.quiet

    run_bridge_server(host=args.host, port=args.port, verbose=verbose,
               max_slots=args.max_slots, admin_token=args.token,
               require_token=args.require_token)


if __name__ == "__main__":
    main()
