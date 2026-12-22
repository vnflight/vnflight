"""Durable, read-only process evidence shared by all clients of a bridge."""
import copy
import json
import os
import threading
import time
from pathlib import Path

from .credentials import _replace_private_file, is_path_link
from .jsonl_store import JsonlStore
from .process_ownership import owned_process_state, pid_state, process_lifetime_state


# Pending obligations plus abandonment audits share one record cap. An audit
# ages out after 30 days and yields to a new obligation, oldest first.
_CAPACITY = 4096
# One byte bound for writer and reader: startup refuses a larger store, so a
# save never writes one.
_MAX_STORE_BYTES = 4 * 1024 * 1024
AUDIT_RETENTION_SECONDS = 30 * 24 * 60 * 60


def _abandoned_at(row):
    """When a finished record was abandoned or verified (0: unknown)."""
    audit = row.get('abandoned')
    at = audit.get('at') if isinstance(audit, dict) else row.get('verified_at')
    return at if isinstance(at, (int, float)) else 0


def _expired_audit(row, now):
    return not row['pending'] and now - _abandoned_at(row) > AUDIT_RETENTION_SECONDS


def _retained(records, *, now=None):
    """Pending obligations stay. A finished record (an abandonment audit, or
    a verified exit) stays for the audit period, so a stop that saw the
    obligation pending can still tell verified from abandoned or lost."""
    if now is None:
        now = time.time()
    return {key: row for key, row in records.items()
            if row['pending'] or not _expired_audit(row, now)}


class CleanupObligations:
    def __init__(self, directory, *, wall_clock=None, sleep=None):
        self.path = Path(directory) / 'cleanup_obligations.json'
        self.lock = threading.RLock()
        self.records = {}
        self.bridge_id = None
        self._wall_clock = wall_clock
        self._sleep = sleep
        try:
            if is_path_link(self.path) or self.path.stat().st_size > _MAX_STORE_BYTES:
                raise ValueError('Invalid cleanup obligation store')
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or data.get('version') != 1
                    or not isinstance(data.get('records'), dict)
                    or any(not isinstance(r, dict) or type(r.get('pending')) is not bool
                           for r in data['records'].values())):
                raise ValueError('Invalid cleanup obligation store')
            self.records = data['records']
        except FileNotFoundError:
            pass

    @staticmethod
    def _fit(records, keep):
        """Serialize within the reader's bound. Completed observations go
        first, then abandonment audits oldest first; pending obligations and
        ``keep`` never go. Too many pending obligations is a refusal."""
        records = dict(records)
        payload = json.dumps(dict(version=1, records=records))  # ASCII: chars are bytes.
        if len(payload) <= _MAX_STORE_BYTES:
            return records, payload
        disposable = sorted((key for key, row in records.items()
                             if not row['pending'] and key not in keep),
                            key=lambda key: (bool(records[key].get('abandoned')), _abandoned_at(records[key])))
        while len(payload) > _MAX_STORE_BYTES and disposable:
            first = disposable.pop(0)
            size = len(payload) - len(json.dumps({first: records.pop(first)}))
            while disposable and size > _MAX_STORE_BYTES:
                # The row's text and its ", " separator.
                nxt = disposable.pop(0)
                size -= len(json.dumps({nxt: records.pop(nxt)}))
            payload = json.dumps(dict(version=1, records=records))
        if len(payload) > _MAX_STORE_BYTES:
            raise OSError('Cleanup obligation capacity reached')
        return records, payload

    def _save(self, records, keep=()):
        records, payload = self._fit(records, keep)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if is_path_link(self.path) or is_path_link(self.path.parent):
            raise OSError('Cleanup obligation store is a link')
        fd, temporary = JsonlStore.stage(self.path)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(payload)
                JsonlStore.sync(stream)
            _replace_private_file(temporary, self.path, sleep=self._sleep, retry=(os.name == "nt"), replace_fn=os.replace)
        finally:
            Path(temporary).unlink(missing_ok=True)
        self.records = records

    def get(self, identity):
        with self.lock:
            return copy.deepcopy(self.records.get(identity))

    def pending(self, identity=None):
        with self.lock:
            return (bool((self.records.get(identity) or {}).get('pending')) if identity is not None
                    else any(r['pending'] and r.get('bridge_launch_id') == self.bridge_id
                             for r in self.records.values()))

    def retain(self, identity, bridge_id, slot_id, pid, process=None, lifetime=None, basis=None):
        with self.lock:
            existing = self.records.get(identity)
            if existing and (existing['pending'] or existing.get('abandoned')):
                return copy.deepcopy(existing)
            # Only registration-time identity belongs to this reservation. A
            # later PID lookup could capture an unrelated replacement process.
            record = dict(pending=True, bridge_launch_id=bridge_id, slot_id=slot_id,
                          pid=pid, observation=copy.deepcopy(process), lifetime=copy.deepcopy(lifetime))
            if basis is not None:
                record['basis'] = basis
            now_wall = time.time() if self._wall_clock is None else self._wall_clock()
            records = _retained(self.records, now=now_wall)
            # An abandonment audit yields to a pending obligation, oldest
            # first; pending obligations are never dropped.
            audits = sorted((key for key, row in records.items() if not row['pending']),
                            key=lambda key: (bool(records[key].get('abandoned')), _abandoned_at(records[key])))
            while len(records) >= _CAPACITY and identity not in records and audits:
                del records[audits.pop(0)]
            if len(records) >= _CAPACITY and identity not in records:
                raise OSError('Cleanup obligation capacity reached')
            records[identity] = record
            self._save(records, keep=(identity,))
            return copy.deepcopy(record)

    @staticmethod
    def state(record):
        process = record.get('observation')
        if process:
            state = owned_process_state(process)
            if state != 'unknown':
                return state
        if record.get('lifetime'):
            return process_lifetime_state(record['lifetime'])
        # A missing PID proves exit, but an occupied PID without its original
        # identity cannot prove that this game is alive or veto abandonment.
        return ('dead' if record.get('pid') and pid_state(record['pid']) == 'dead'
                else 'unknown')

    def finish(self, identity, *, abandon=False, live=False, owner_release=False):
        """``owner_release``: the retaining client's own census proved exit.

        Only an obligation retained on that basis ("installation") can be
        released this way; the bridge still refuses one it sees alive.
        """
        with self.lock:
            record = self.records.get(identity)
            if record is None:
                return None
            if not record['pending']:
                return copy.deepcopy(record)
            state = self.state(record)
            if owner_release and record.get('basis') != 'installation':
                raise ValueError('Only the bridge can verify this process exit')
            verified = owner_release or abandon or state in ('dead', 'mismatch')
            if live or state == 'alive' or not verified:
                raise ValueError('Process exit remains unverified')
            now = time.time() if self._wall_clock is None else self._wall_clock()
            updated = dict(record, pending=False)
            if not abandon:
                updated['verified_at'] = now
            if abandon:
                updated['abandoned'] = dict(at=now, last_observation=record.get('observation'),
                    reason='operator abandoned unverified cleanup; game may still be running')
            kept = {key: row for key, row in self.records.items() if not _expired_audit(row, now)}
            self._save(dict(kept, **{identity: updated}), keep=(identity,))
            return copy.deepcopy(updated)
