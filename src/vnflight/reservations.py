"""Credential-model-1 reservation authority, owned by one bridge instance.

The HTTP adapter shares its lock with SlotManager and uses this allocator for
all new reservation slot ids. Old
transaction bodies stay in the existing journal; this core retains authority only.
"""
from __future__ import annotations

import hashlib
import math
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit
from .shim_schema import SHIM_OPERATION_LOCK_TIMEOUT
from .admission_outcome import AdmissionOutcome, GenerationTransitionError, TransactionJournalError
from .game_ids import game_identity_key

PENDING_RESERVATION_SECONDS = 900


class ReservationError(ValueError):
    def __init__(self, status, code, *, outcome=None, detail=None):
        self.status = status
        self.code = code
        self.outcome = outcome
        self.detail = detail  # Plain-language cause and remedy, where the code alone is not enough.
        super().__init__(code)


def _reservation_effect(effect, slot_id, unavailable):
    try:
        effect(slot_id)
    except (GenerationTransitionError, TransactionJournalError, OSError) as exc:
        outcome = AdmissionOutcome.for_exception('mutation', exc)
        status, _ = outcome.response()
        raise ReservationError(status, outcome.reason if outcome.retry == 'never' else unavailable,
                               outcome=outcome) from None


class Busy(Exception):
    """Contention, deliberately distinct from invalid-payload ValueError."""
    def __init__(self, *, not_applied=False):
        self.not_applied = not_applied
        super().__init__('reservation_busy')


class BoundedLock:
    """A disk-lane mutex with no indefinite acquisition, including ``with``.

    Background retry workers use the same bound as requests: contention is a
    retryable outcome, never another thread parked for the duration of an fsync.
    """
    def __init__(self, *, reentrant=False, admission=False):
        self.admission = admission
        self._mutex = threading.RLock() if reentrant else threading.Lock()

    def acquire(self, blocking=True, timeout=SHIM_OPERATION_LOCK_TIMEOUT):
        if timeout is None or not math.isfinite(timeout) or timeout < 0:
            raise ValueError('A finite nonnegative lock timeout is required')
        return self._mutex.acquire(timeout=timeout) if blocking else self._mutex.acquire(False)

    def release(self):
        self._mutex.release()

    def __enter__(self):
        if not self.acquire():
            raise Busy(not_applied=self.admission)
        return self

    def __exit__(self, *exc):
        self.release()


class _OperationGate:
    """Concurrent live operations; exclusive registration/reset/retirement.

    GameState owns state, admission and journal ordering. This gate protects
    its lifetime, without making an fsync block unrelated command polls.
    Exclusive callers may re-enter (authority effects do so).
    """
    def __init__(self, *, clock=None):
        self._condition = threading.Condition()
        self._readers = {}
        self._writer = None
        self._depth = 0
        self._waiting = 0
        self._clock = clock

    def acquire(self, blocking=True, timeout=SHIM_OPERATION_LOCK_TIMEOUT, *, shared=False):
        if timeout is None or not math.isfinite(timeout) or timeout < 0:
            raise ValueError('A finite nonnegative gate timeout is required')
        owner = threading.get_ident()
        now_fn = time.monotonic if self._clock is None else self._clock
        deadline = now_fn() + timeout
        with self._condition:
            if not shared and owner in self._readers and self._writer != owner:
                raise RuntimeError('Release the live operation before retiring a slot')
            if not shared:
                self._waiting += 1
            try:
                while True:
                    if shared:
                        ready = (self._writer == owner or (self._writer is None
                            and (not self._waiting or owner in self._readers)))
                    else:
                        ready = self._writer == owner or (self._writer is None and not self._readers)
                    if ready:
                        if shared:
                            self._readers[owner] = self._readers.get(owner, 0) + 1
                        else:
                            self._writer, self._depth = owner, self._depth + 1
                        return True
                    remaining = deadline - now_fn()
                    if not blocking or remaining <= 0:
                        return False
                    self._condition.wait(remaining)
            finally:
                if not shared:
                    self._waiting -= 1
                    self._condition.notify_all()

    def release(self, *, shared=False):
        owner = threading.get_ident()
        with self._condition:
            if shared:
                if owner not in self._readers:
                    raise RuntimeError('Shared operation gate is not owned by this thread')
                count = self._readers[owner] - 1
                if count:
                    self._readers[owner] = count
                else:
                    del self._readers[owner]
            else:
                if self._writer != owner:
                    raise RuntimeError('Operation gate is not owned by this thread')
                self._depth -= 1
                if not self._depth:
                    self._writer = None
            self._condition.notify_all()

    def __enter__(self):
        if not self.acquire():
            raise Busy(not_applied=True)
        return self

    def __exit__(self, *exc):
        self.release()


def _reservation_string(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or value.strip() != value or any(
        ord(c) < 32 or ord(c) == 127 for c in value
    ):
        raise ReservationError(400, "invalid_field")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ReservationError(400, "invalid_field") from None
    return value


def _reservation_slot_id(value):
    try:
        if (not isinstance(value, str) or not value or len(value) > 20
                or any(c not in "0123456789" for c in value)):
            raise ValueError
        result = int(value)
        if result < 1:
            raise ValueError
        return result
    except (ValueError, TypeError):
        raise ReservationError(400, "invalid_slot_id") from None


def _reservation_hash(secret):
    try:
        secret = _reservation_string(secret)
    except ReservationError:
        raise ReservationError(403, "invalid_credential") from None
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@dataclass
class _ReservationRecord:
    game_launch_id: str
    game_id: str
    slot_id: int
    issuer: str
    token_hash: str = field(repr=False)
    shim_token_hash: str = field(repr=False)
    deadline: float
    expires_at: float
    state: str = "pending"
    game_pid: int | None = None
    end_reason: str | None = None
    result_available: bool = True
    ended_at: float | None = None

    def view(self):
        result = dict(game_launch_id=self.game_launch_id, slot_id=self.slot_id,
                      state=self.state, expires_at=self.expires_at)
        if self.game_pid is not None:
            result["was_claimed"] = True
        elif self.state in ("ended", "cancelled", "expired"):
            result["was_claimed"] = False
        if self.end_reason:
            result["end_reason"] = self.end_reason
        return result


@dataclass(frozen=True)
class ReservationAccess:
    role: str
    bridge_launch_id: str
    game_launch_id: str | None = None
    slot_id: int | None = None
    historical: bool = False


class ReservationAuthority:
    """Retained metadata bounded separately from evictable result bodies.

    Headers are a sequence of pairs (HTTPMessage.items works), so duplicates are
    rejected rather than silently collapsed. Tokens are stored only as hashes.
    Mutation authorization and effects share a per-slot operation lock. The shared
    metadata lock is held only for identity/state checks, not free/archive I/O.
    Effects must be atomic or idempotent across a raised error and retry.
    """
    SLOT_READS = frozenset({"status", "state", "screen", "game_state", "pending",
        "transcript", "input-result", "context", "inventory", "screenshot", "transport",
        "transaction", "action", "command"})
    # Read-only lookups with potentially large payloads use bounded JSON bodies.
    SLOT_BODY_READS = frozenset({"command-result", "visual-history"})
    SLOT_WRITES = frozenset({"act", "command", "config", "reset", "inventory",
                            "transport/retry", "event", "request", "transport"})
    # Current-bridge final story and receipts. Consuming shim GETs are excluded.
    ENDED_READS = frozenset({"state", "status", "screen", "pending", "game_state",
                             "transcript", "input-result", "command-result"})
    ROUTE_ROLES = {
        **{('GET', name): frozenset({'slot', 'admin'}) for name in SLOT_READS},
        ('GET', 'pending'): frozenset({'slot', 'shim', 'admin'}),
        **{('POST', name): frozenset({'slot', 'admin'}) for name in SLOT_WRITES},
        **{('POST', name): frozenset({'slot', 'admin'}) for name in SLOT_BODY_READS},
        ('GET', 'action'): frozenset({'shim'}),
        ('GET', 'command'): frozenset({'shim'}),
        ('POST', 'event'): frozenset({'shim'}),
        ('POST', 'request'): frozenset({'shim'}),
        ('POST', 'transport'): frozenset({'shim'}),
        ('POST', 'reset'): frozenset({'slot', 'shim', 'admin'}),
        ('POST', 'free'): frozenset({'slot', 'admin'}),
    }

    def __init__(self, bridge_launch_id, admin_token, *, clock=None, wall_clock=None,
                 lock=None, capacity=4096, max_slots=16, first_slot_id=1, audit=None, terminal_retention=86400):
        self.bridge_launch_id = _reservation_string(bridge_launch_id)
        self._admin_hash = _reservation_hash(admin_token)
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self._lock = lock if lock is not None else threading.RLock()
        if any(type(v) is not int or v < 1 for v in (capacity, max_slots, first_slot_id)):
            raise ValueError("Reservation limits must be positive integers")
        if terminal_retention < 0 or not math.isfinite(terminal_retention):
            raise ValueError("Terminal retention must be finite and nonnegative")
        self._terminal_retention = terminal_retention
        # Fixed-memory, fail-closed membership for retired identities/secrets.
        # Bits are never cleared: false positives may refuse a fresh launch,
        # but a forgotten credential can NEVER become valid for another slot.
        # Four independent digest slices in 8M bits; restart an idle bridge if
        # the filter saturates after millions of launches.
        self._retired = bytearray(1024 * 1024)
        self._capacity = capacity
        self._max_slots = max_slots
        self._next_slot_id = first_slot_id
        self._audit = audit
        self._launchers = {}
        self._launcher_hashes = {}
        self._records = {}
        self._slot_ids = {}
        self._slot_hashes = {}
        self._shim_hashes = {}
        self._historical = {}
        self._operation_locks = {}
        self._closers = set()
        self._reopened = deque(maxlen=256)

    def operation_lock(self, slot_id):
        """Only call for a known live/historical slot; never wait under _lock."""
        with self._lock:
            return self._operation_locks.setdefault(slot_id, _OperationGate())

    @staticmethod
    def _headers(headers):
        names = {"x-vnflight-admin-token": "admin", "x-vnflight-launcher-token": "launcher",
                 "x-slot-token": "slot", "x-vnflight-shim-token": "shim"}
        found = []
        override = False
        override_seen = False
        for key, value in headers:
            name = key.lower()
            if name in names:
                found.append((names[name], _reservation_hash(value)))
            elif name == "x-vnflight-admin-override":
                if override_seen or value != "1":
                    raise ReservationError(400, "invalid_admin_override")
                override_seen = override = True
        if len(found) > 1:
            raise ReservationError(400, "multiple_credentials")
        role, token_hash = found[0] if found else (None, None)
        if override and role != "admin":
            raise ReservationError(403, "admin_override_requires_admin")
        return role, token_hash, override, role == "shim"

    def _require_admin(self, role, token_hash):
        if role != "admin" or token_hash != self._admin_hash:
            raise ReservationError(403, "admin_required")

    def _require_launcher(self, role, token_hash):
        issuer = self._launcher_hashes.get(token_hash) if role == "launcher" else None
        if issuer is None or self._launchers[issuer]["revoked"]:
            raise ReservationError(403, "launcher_required")
        return issuer

    def _retired_positions(self, kind, value):
        digest = hashlib.sha256((kind + ":" + value).encode("utf-8")).digest()
        return [int.from_bytes(digest[i:i + 8], "big") % (len(self._retired) * 8)
                for i in range(0, 32, 8)]

    def _was_retired(self, kind, value):
        return all(self._retired[p // 8] & (1 << (p % 8))
                   for p in self._retired_positions(kind, value))

    def _expire(self):
        now = self._clock()
        for identity, record in list(self._records.items()):
            if record.state == "pending" and now >= record.deadline:
                record.state, record.end_reason = "expired", "unclaimed_timeout"
                record.ended_at = record.deadline
            if record.state not in ("ended", "cancelled", "expired"):
                continue
            if getattr(self, 'cleanup_pending', lambda identity: False)(identity):
                continue
            if record.ended_at is None:
                record.ended_at = now
            if now - record.ended_at < self._terminal_retention:
                continue
            for kind, value in (("token", record.token_hash), ("token", record.shim_token_hash), ("identity", identity),
                                ("slot_binding", record.token_hash + ":" + identity),
                                ("launcher_binding", record.issuer + ":" + identity)):
                for bit in self._retired_positions(kind, value):
                    self._retired[bit // 8] |= 1 << (bit % 8)
            self._records.pop(identity)
            self._slot_ids.pop(record.slot_id, None)
            self._slot_hashes.pop(record.token_hash, None)
            self._shim_hashes.pop(record.shim_token_hash, None)
            self._operation_locks.pop(record.slot_id, None)

    def _record(self, identity):
        record = self._records.get(_reservation_string(identity))
        if record is None:
            raise ReservationError(403, "unknown_reservation")
        return record

    def mint_launcher(self, headers):
        with self._lock:
            self._require_admin(*self._headers(headers)[:2])
            if self._closing:
                raise ReservationError(503, "bridge_closing")
            identity, token = secrets.token_urlsafe(18), secrets.token_urlsafe(32)
            hashed = _reservation_hash(token)
            if (identity in self._launchers or hashed in self._launcher_hashes or hashed in self._slot_hashes or hashed in self._shim_hashes
                    or hashed == self._admin_hash or hashed in self._historical.values()
                    or self._was_retired("token", hashed)):
                raise ReservationError(503, "credential_generation_conflict")
            self._launchers[identity] = {"token_hash": hashed, "revoked": False}
            self._launcher_hashes[hashed] = identity
            return dict(launcher_id=identity, launcher_token=token, bridge_launch_id=self.bridge_launch_id)

    def revoke_launcher(self, headers, launcher_id):
        with self._lock:
            self._require_admin(*self._headers(headers)[:2])
            self._expire()
            launcher_id = _reservation_string(launcher_id)
            if launcher_id not in self._launchers:
                raise ReservationError(409, "unknown_launcher")
            self._launchers[launcher_id]["revoked"] = True
            for record in self._records.values():
                if record.issuer == launcher_id and record.state == "pending":
                    record.state, record.end_reason = "cancelled", "launcher_revoked"
                    record.ended_at = self._clock()

    def create(self, headers, *, game_id, game_launch_id, slot_token, shim_token_hash):
        with self._lock:
            issuer = self._require_launcher(*self._headers(headers)[:2])
            if self._closing:
                raise ReservationError(503, "bridge_closing")
            game_id = game_identity_key(_reservation_string(game_id))
            game_launch_id = _reservation_string(game_launch_id)
            token_hash = _reservation_hash(_reservation_string(slot_token))
            if (not isinstance(shim_token_hash, str) or len(shim_token_hash) != 64
                    or any(c not in '0123456789abcdef' for c in shim_token_hash)):
                raise ReservationError(400, 'invalid_shim_credential_digest')
            self._expire()
            prior = self._records.get(game_launch_id)
            if prior is not None:
                if (prior.game_id, prior.issuer, prior.token_hash, prior.shim_token_hash) != (game_id, issuer, token_hash, shim_token_hash):
                    raise ReservationError(409, "reservation_payload_conflict")
                return 200, prior.view()
            if (self._was_retired("token", token_hash) or self._was_retired("token", shim_token_hash)
                    or self._was_retired("identity", game_launch_id)):
                raise ReservationError(409, "reservation_identity_retired")
            if token_hash == shim_token_hash or any(
                    hashed in self._slot_hashes or hashed in self._shim_hashes or hashed in self._launcher_hashes
                    or hashed == self._admin_hash or hashed in self._historical.values()
                    for hashed in (token_hash, shim_token_hash)):
                raise ReservationError(409, "credential_already_bound")
            if len(self._records) >= self._capacity:
                raise ReservationError(503, "reservation_capacity_exhausted")
            if sum(r.state in ("pending", "claimed") for r in self._records.values()) >= self._max_slots:
                raise ReservationError(503, "slot_capacity_exhausted")
            record = _ReservationRecord(game_launch_id, game_id, self._next_slot_id, issuer,
                token_hash, shim_token_hash, self._clock() + PENDING_RESERVATION_SECONDS,
                self._wall_clock() + PENDING_RESERVATION_SECONDS)
            self._next_slot_id += 1
            self._records[game_launch_id] = record
            self._slot_ids[record.slot_id] = game_launch_id
            self._slot_hashes[token_hash] = game_launch_id
            self._shim_hashes[shim_token_hash] = game_launch_id
            return 201, record.view()

    def status(self, headers, game_launch_id, *, allow_admin=False):
        with self._lock:
            role, token_hash, _, _ = self._headers(headers)
            self._expire()
            identity = _reservation_string(game_launch_id)
            if identity not in self._records:
                # A tombstone is a terminal refusal, never permission to use a
                # slot. Keep the credential/identity pairing for local cleanup.
                if role == "launcher":
                    issuer = self._require_launcher(role, token_hash)
                    retired = self._was_retired("launcher_binding", issuer + ":" + identity)
                else:
                    retired = role == "slot" and self._was_retired(
                        "slot_binding", token_hash + ":" + identity)
                if retired:
                    raise ReservationError(410, "reservation_retired")
            record = self._record(identity)
            if role == 'admin' and allow_admin:
                self._require_admin(role, token_hash)
            elif role == "launcher":
                if self._require_launcher(role, token_hash) != record.issuer:
                    raise ReservationError(403, "foreign_reservation")
            elif role != "slot" or token_hash != record.token_hash:
                raise ReservationError(403, "reservation_credential_required")
            return dict(record.view(), game_pid=record.game_pid) if allow_admin else record.view()

    def cancel(self, headers, game_launch_id):
        with self._lock:
            issuer = self._require_launcher(*self._headers(headers)[:2])
            self._expire()
            record = self._record(_reservation_string(game_launch_id))
            if record.issuer != issuer:
                raise ReservationError(403, "foreign_reservation")
            if record.state == "claimed":
                raise ReservationError(409, "already_claimed")
            if record.state in ("ended", "expired"):
                raise ReservationError(410, "reservation_ended")
            if record.state == "pending":
                record.state, record.end_reason = "cancelled", "launcher_cancelled"
                record.ended_at = self._clock()
            return record.view()

    def claim(self, headers, *, game_launch_id, game_id, game_pid, effect=None):
        with self._lock:
            role, token_hash, _, _ = self._headers(headers)
            self._expire()
            record = self._record(_reservation_string(game_launch_id))
            if role != "shim" or token_hash != record.shim_token_hash:
                raise ReservationError(403, "reservation_credential_required")
            if record.state in ("ended", "cancelled", "expired"):
                raise ReservationError(410, "reservation_ended")
            if type(game_pid) is not int or game_pid < 1:
                raise ReservationError(400, "invalid_game_pid")
            if game_identity_key(_reservation_string(game_id)) != record.game_id:
                raise ReservationError(409, "game_identity_conflict")
            if record.state == "claimed":
                if game_pid != record.game_pid:
                    raise ReservationError(409, "process_identity_conflict")
                return record.view()
            if effect is not None:
                _reservation_effect(effect, record.slot_id, 'claim_effect_unavailable')
            record.game_pid, record.state = game_pid, "claimed"
            return record.view()

    def agent_token_hash(self, game_launch_id):
        """Internal archive binding. Never derive agent authority from a shim header."""
        with self._lock:
            return self._record(game_launch_id).token_hash

    def end(self, headers, slot_id, *, reason="freed", effect=None, audit=True):
        with self.operation_lock(slot_id):
            access = self.authorize("POST", "/slots/free/" + str(slot_id), headers, audit=audit)
            return self.finish(access.game_launch_id, reason=reason, effect=effect)

    def finish(self, game_launch_id, *, reason, effect=None):
        """Trusted lifecycle callback after the manager verifies the exact game binding.

        Used by game exit/reaping without manufacturing a client's credential. The
        adapter must never expose this method directly as an unauthenticated route.
        Terminal retries preserve the original outcome and do not repeat effects.
        """
        with self._lock:
            slot_id = self._record(game_launch_id).slot_id
        with self.operation_lock(slot_id):
            with self._lock:
                self._expire()
                record = self._record(game_launch_id)
                reason = _reservation_string(reason)
                if record.state in ("ended", "cancelled", "expired"):
                    return record.view()
            if effect is not None:
                _reservation_effect(effect, record.slot_id, 'free_effect_unavailable')
            with self._lock:
                if record.state not in ("ended", "cancelled", "expired"):
                    record.state, record.end_reason = "ended", reason
                    record.ended_at = self._clock()
                return record.view()

    def mark_result_unavailable(self, game_launch_id):
        """Result-body eviction does not shorten the metadata retention window."""
        with self._lock:
            record = self._records.get(game_launch_id)
            if record is not None:
                record.result_available = False

    def pending_statuses(self):
        """Snapshot for administrator inventory; never includes credentials."""
        with self._lock:
            self._expire()
            return [dict(r.view(), game_id=r.game_id) for r in self._records.values() if r.state == "pending"]

    def is_empty(self):
        with self._lock:
            self._expire()
            return not any(r.state in ("pending", "claimed") for r in self._records.values())

    @property
    def _closing(self):
        return bool(self._closers)

    def close_if_empty(self, closer=None):
        """Stop admission atomically with the final empty-reservation check.

        Overlapping stops each close it under their own ``closer``. One that
        already reopened is over: its delayed close must not apply.
        """
        with self._lock:
            if not self.is_empty() or getattr(self, 'cleanup_pending', lambda: False)():
                return False
            if closer is not None and closer in self._reopened:
                return False
            self._closers.add(closer)
            return True

    def reopen(self, closer=None):
        """Undo ``closer``'s close_if_empty when its stop did not stop.

        Admission stays closed while another stop still holds it.
        """
        with self._lock:
            self._closers.discard(closer)
            if closer is not None:
                self._reopened.append(closer)

    def restore_archive_authority(self, *, bridge_launch_id, game_launch_id, slot_id, token_hash):
        """Trusted archive loader only; old bindings never enter the live token index."""
        bridge_launch_id = _reservation_string(bridge_launch_id)
        game_launch_id = _reservation_string(game_launch_id)
        if type(slot_id) is not int or slot_id < 1 or not isinstance(token_hash, str) or len(token_hash) != 64 or any(
            c not in "0123456789abcdef" for c in token_hash
        ):
            raise ReservationError(400, "invalid_archive_binding")
        if bridge_launch_id == self.bridge_launch_id:
            raise ReservationError(409, "archive_requires_old_bridge")
        with self._lock:
            if token_hash in self._slot_hashes or token_hash in self._shim_hashes or token_hash in self._launcher_hashes or token_hash == self._admin_hash:
                raise ReservationError(409, "archive_credential_conflict")
            key = (bridge_launch_id, game_launch_id, slot_id)
            if key not in self._historical and len(self._historical) >= 128:
                raise ReservationError(503, "archive_metadata_capacity")
            if key in self._historical and self._historical[key] != token_hash:
                raise ReservationError(409, "archive_binding_conflict")
            self._historical[key] = token_hash

    def authorize(self, method, target, headers, *, audit=True):
        access = self._authorize(method, target, headers)
        if audit:
            self.audit_access(method, target, access)
        return access

    def registration_digest(self, headers):
        """Both launch peers can inspect the same bounded registration diagnostic."""
        with self._lock:
            role, digest, _, _ = self._headers(headers)
            index = self._shim_hashes if role == 'shim' else self._slot_hashes
            record = self._records.get(index.get(digest)) if role in {'slot', 'shim'} else None
            return record.token_hash if record is not None else digest

    def audit_access(self, method, target, access):
        """Persist an admitted override outside all shared metadata locks."""
        if access.role != 'admin' or access.slot_id is None:
            return
        try:
            self._audit(dict(method=method.upper(), route=urlsplit(target).path,
                bridge_launch_id=access.bridge_launch_id, game_launch_id=access.game_launch_id,
                slot_id=access.slot_id))
        except OSError:
            raise ReservationError(503, 'override_audit_unavailable') from None

    def _authorize(self, method, target, headers):
        """Route/role gate only; does not execute game operations or acknowledge story."""
        with self._lock:
            role, token_hash, override, shim = self._headers(headers)
            try:
                target = _reservation_string(target)
                method = _reservation_string(method).upper()
                parts = urlsplit(target)
            except (ValueError, UnicodeError):
                raise ReservationError(400, "invalid_route") from None
            if not target.startswith("/") or parts.scheme or parts.netloc or parts.fragment:
                raise ReservationError(400, "invalid_route")
            route = parts.path
            query = parse_qs(parts.query, keep_blank_values=True)
            self._expire()
            if (method, route) in (("GET", "/status"), ("GET", "/")):
                return ReservationAccess("public", self.bridge_launch_id)
            if route in ("/reserve", "/unreserve") or (method, route) == ("POST", "/inventory"):
                raise ReservationError(400, "retired_or_unscoped_route")
            if (method, route) in (("GET", "/slots"), ("POST", "/reset"), ("POST", "/admission"),
                                  ("POST", "/launchers"), ("POST", "/launchers/revoke")):
                self._require_admin(role, token_hash)
                return ReservationAccess("admin", self.bridge_launch_id)
            if method == "POST" and route == "/reservations":
                self._require_launcher(role, token_hash)
                return ReservationAccess("launcher", self.bridge_launch_id)
            raw_bits = route.strip("/").split("/")
            try:
                bits = [unquote(bit, errors="strict") for bit in raw_bits]
            except UnicodeError:
                raise ReservationError(400, "invalid_route") from None
            # The bridge routes on the raw path. Only the identity segment (a
            # reservation id, a slot or game alias) may be percent-encoded; an
            # encoded route word would be authorized (and gated) here as a
            # route the bridge then does not know.
            identity_at = 1 if bits[0] == "reservations" else 2 if bits[:2] == ["slots", "free"] else 0
            if any(bit != raw for index, (bit, raw) in enumerate(zip(bits, raw_bits)) if index != identity_at):
                raise ReservationError(400, "unknown_route")
            if bits[0] == "reservations" and (
                (method == "GET" and len(bits) == 2)
                or (method == "POST" and len(bits) == 3 and bits[2] in ("cancel", "cleanup"))
            ):
                if method == "POST" and bits[2] == 'cancel':
                    self._require_launcher(role, token_hash)
                if method == 'POST' and bits[2] == 'cleanup' and role not in ('slot', 'admin'):
                    raise ReservationError(403, 'route_role_forbidden')
                self.status(headers, bits[1], allow_admin=method == 'POST' and bits[2] == 'cleanup')
                record = self._record(bits[1])
                return ReservationAccess(role, self.bridge_launch_id, record.game_launch_id, record.slot_id)
            if role in {"slot", "shim"} and token_hash not in (self._shim_hashes if role == "shim" else self._slot_hashes) and self._was_retired("token", token_hash):
                raise ReservationError(410, "reservation_retired")
            if (method, route) in (("POST", "/slots/assign"), ("GET", "/registration-rejection")):
                if method == "POST" and role != "shim":
                    raise ReservationError(403, "shim_credential_required")
                index = self._shim_hashes if role == 'shim' else self._slot_hashes
                identity = index.get(token_hash) if role in {"slot", "shim"} else None
                if identity is None:
                    if method == "GET" and role in {"slot", "shim"} and len(query.get("game_launch_id", [])) == 1:
                        _reservation_string(query["game_launch_id"][0])
                        # Only a bounded rejection keyed by this exact secret and
                        # launch identity is readable, never inventory or game data.
                        return ReservationAccess("slot", self.bridge_launch_id)
                    raise ReservationError(403, "reservation_credential_required")
                record = self._record(identity)
                if method == "GET":
                    if query.get("game_launch_id") != [identity]:
                        raise ReservationError(403, "registration_binding_conflict")
                elif record.state in ("ended", "cancelled", "expired"):
                    raise ReservationError(410, "reservation_ended")
                return ReservationAccess(role, self.bridge_launch_id, identity, record.slot_id)
            free = method == "POST" and len(bits) == 3 and bits[:2] == ["slots", "free"]
            if free:
                bits = [str(_reservation_slot_id(bits[2])), "free"]
            if len(bits) >= 2 and bits[0].isdigit():
                slot_id = _reservation_slot_id(bits[0])
                action = "/".join(bits[1:])
            elif len(bits) >= 2 and route.lstrip("/") not in self.SLOT_READS | self.SLOT_WRITES | self.SLOT_BODY_READS:
                action = "/".join(bits[1:])
                if role in {"slot", "shim"}:
                    index = self._shim_hashes if role == 'shim' else self._slot_hashes
                    identity = index.get(token_hash)
                    bound = self._records.get(identity)
                    slot_id = bound.slot_id if bound and bound.game_id == game_identity_key(bits[0]) else None
                elif role == "admin" and override:
                    self._require_admin(role, token_hash)
                    matches = [r.slot_id for r in self._records.values()
                               if r.game_id == game_identity_key(bits[0]) and r.state == "claimed"]
                    if len(matches) > 1:
                        raise ReservationError(409, "ambiguous_game_alias")
                    slot_id = matches[0] if matches else None
                else:
                    slot_id = None
            else:
                if shim:
                    raise ReservationError(400, "shim_requires_slot_prefix")
                action = route.lstrip("/")
                identity = self._slot_hashes.get(token_hash) if role == "slot" else None
                slot_id = self._records[identity].slot_id if identity else None
            allowed = ((method == "GET" and action in self.SLOT_READS)
                       or (method == "POST" and action in self.SLOT_WRITES | self.SLOT_BODY_READS) or free)
            if not allowed:
                raise ReservationError(400, "unknown_route")
            if role not in self.ROUTE_ROLES.get((method, action), ()):
                raise ReservationError(403, "route_role_forbidden")
            if action == "transaction" and method == "GET":
                if any(len(query.get(k, [])) != 1 for k in ("bridge_launch_id", "game_launch_id")):
                    raise ReservationError(400, "transaction_binding_required")
                requested_bridge = query["bridge_launch_id"][0]
                requested_game = query["game_launch_id"][0]
                if requested_bridge != self.bridge_launch_id:
                    expected = self._historical.get((requested_bridge, requested_game, slot_id))
                    if role != "slot" or expected is None or expected != token_hash:
                        raise ReservationError(403, "historical_credential_required")
                    return ReservationAccess("slot", requested_bridge, requested_game, slot_id, True)
            index = self._shim_hashes if role == 'shim' else self._slot_hashes
            record = self._records.get(index.get(token_hash)) if role in {"slot", "shim"} else None
            if role == "admin" and override:
                self._require_admin(role, token_hash)
                record = self._records.get(self._slot_ids.get(slot_id))
                if record is None:
                    raise ReservationError(403, "unknown_reservation")
                if self._audit is None:
                    raise ReservationError(503, "override_audit_unavailable")
            if record is None or record.slot_id != slot_id:
                raise ReservationError(403, "reservation_credential_required")
            if action == "transaction" and method == "GET":
                if requested_game != record.game_launch_id:
                    raise ReservationError(403, "transaction_binding_conflict")
                if not record.result_available:
                    raise ReservationError(410, "result_unavailable")
            elif record.state == "ended" and (
                    (method == "GET" and action in self.ENDED_READS)
                    or (method == "POST" and action in self.SLOT_BODY_READS)):
                if not record.result_available:
                    raise ReservationError(410, "result_unavailable")
            elif record.state in ("ended", "cancelled", "expired"):
                raise ReservationError(410, "reservation_ended")
            elif record.state != "claimed" and not free:
                raise ReservationError(409, "reservation_not_claimed")
            return ReservationAccess(role, self.bridge_launch_id, record.game_launch_id, record.slot_id)
