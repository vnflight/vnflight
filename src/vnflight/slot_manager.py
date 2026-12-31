"""Multi-slot reservation, registration, and transaction-archive manager for the bridge."""

from __future__ import annotations

from typing import List, Optional
from .game_ids import game_identity_key
from .process_ownership import (
    pid_state, owned_process_state, capture_registered_process, process_lifetime_state,
    tcp_connection_owned_by, ConnectionNotListed,
)
from .shim_transport import ShimTransportWindow
from .input_contract import public_input_record
import hashlib
import itertools
import json
import os
import queue
import secrets
import sys
import threading
import time
from collections import OrderedDict
from contextlib import nullcontext, ExitStack
from typing import Any
from .reservations import (
    ReservationAuthority, ReservationError, BoundedLock, Busy,
)
from .passive_storage import PassiveSnapshotStore
from .archive_retention import (
    ArchivedTranscript, prune_orphan_journals, retire_journal_marker,
    create_archive_retention_scope, publish_archive_retirement, retired_index_marker,
    _decode_archive_index_entry,
)
from .diagnostics import diagnostic
from .shim_schema import (
    SHIM_PROTOCOL_VERSION, SHIM_OPERATION_LOCK_TIMEOUT, SHIM_COMMAND_POLL_MARGIN,
)
from .jsonl_store import JsonlStore
from .admission_outcome import (
    AdmissionOutcome, SlotLifecycle, TransactionJournalError,
)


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
        # A delayed prune may leave more seals than historical bindings.
        # Prioritize the slots that oldest-slot-first pruning will keep,
        # even if wall time went backwards while the index was written.
        for sid in sorted(self.transaction_archives, reverse=True):
            gs = self.transaction_archives[sid]
            old_bridge = getattr(gs, "bridge_launch_id", None)
            old_game = gs.registration_launch_id
            hashed = self._archived_token_hashes.get(sid)
            if old_bridge and old_game and hashed:
                try:
                    self.authority.restore_archive_authority(bridge_launch_id=old_bridge,
                        game_launch_id=old_game, slot_id=sid, token_hash=hashed)
                except ReservationError as exc:
                    if exc.code == "archive_metadata_capacity":
                        break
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
        # publish() runs under the authority's lock and edits the slot maps.
        # Take the manager's lock first, the order every other path uses.
        with self._lock:
            result = self.authority.claim(headers, game_launch_id=identity, game_id=game_id,
                game_pid=pid, effect=publish)
            gs = self.slots[result["slot_id"]]
        # A reload claims the same reservation without replacing its transcript or
        # retained commands. Its fresh poller must not inherit a suspended outbox.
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

from .bridge import (
    GameState, _bridge_expiry_deadline,
)
