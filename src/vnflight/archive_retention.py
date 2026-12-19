"""Retired observations and conservative cleanup of crashed bridge journals."""
from collections.abc import Sequence
from functools import lru_cache
import json
import hashlib
import math
import os
from pathlib import Path
import secrets
import stat
import time
import zlib

from .credentials import is_path_link, record_has_no_handoff, record_is_settled
from .admission_outcome import TransactionJournalError
from .owned_notes import write_owned_note
from .process_ownership import read_owned_process, owned_process_state

JOURNAL_RETENTION_SECONDS = 30 * 24 * 60 * 60


def _decode_archive_index_entry(line, path, row_number):
    """A damaged complete row cannot prove either slot identity or retention."""
    try:
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("archive entry must be an object")
        slot_id = entry["slot_id"]
        if type(slot_id) is not int or slot_id <= 0:
            raise ValueError("archive slot must be a positive integer")
        timestamp = float(entry.get("timestamp", 0) or 0)
        if not math.isfinite(timestamp):
            raise ValueError("non-finite archive timestamp")
        return entry
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise TransactionJournalError(
            f"Invalid archive index row {row_number} in {path}; preserving file. "
            "Restore or repair the index before restarting; do not delete it "
            "to bypass recovery."
        ) from exc


def _retention_root(directory):
    root = Path(directory).absolute()
    if any(is_path_link(path) for path in (root, *root.parents)):
        raise ValueError('Linked archive retention root')
    return root


def _retention_read(root, name, limit):
    """Read one regular, unchanged metadata file without following a link."""
    _retention_root(root)
    root_info = root.lstat()
    path = root / name
    before = path.lstat()
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if (is_path_link(path) or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1 or before.st_size > limit):
        raise ValueError('Unverified archive retention file')
    with path.open('rb') as stream:
        if identity(os.fstat(stream.fileno())) != identity(before):
            raise ValueError('Archive retention file changed')
        payload = stream.read(limit + 1)
        if (len(payload) > limit or identity(os.fstat(stream.fileno())) != identity(before)
                or identity(path.lstat()) != identity(before) or is_path_link(path)):
            raise ValueError('Archive retention file changed')
    current_root = root.lstat()
    if ((root_info.st_dev, root_info.st_ino) != (current_root.st_dev, current_root.st_ino)
            or _retention_root(root) != root):
        raise ValueError('Archive retention root changed')
    return payload, list(identity(before))


def _retention_scope_matches(scope):
    if (not isinstance(scope, dict) or set(scope) != {'root', 'id'}
            or not isinstance(scope['root'], str) or not Path(scope['root']).is_absolute()
            or not isinstance(scope['id'], str) or len(scope['id']) != 32
            or any(char not in '0123456789abcdef' for char in scope['id'])):
        raise ValueError('Invalid archive retention scope')
    root = _retention_root(scope['root'])
    payload, _ = _retention_read(root, 'archive_scope.json', 4096)
    document = json.loads(payload)
    if (not isinstance(document, dict) or type(document.get('version')) is not int
            or document != dict(version=1, id=scope['id'])):
        raise ValueError('Archive retention scope changed')
    return root


def create_archive_retention_scope(directory):
    """Optional immutable store identity; failure disables session pruning."""
    try:
        root = _retention_root(directory)
        root.mkdir(parents=True, exist_ok=True)
        path = root / 'archive_scope.json'
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(json.dumps(dict(version=1, id=secrets.token_hex(16))).encode('ascii'))
                stream.flush()
                os.fsync(stream.fileno())
            from .jsonl_store import JsonlStore
            JsonlStore.sync_directory(path)
        payload, _ = _retention_read(root, path.name, 4096)
        document = json.loads(payload)
        scope = dict(root=str(root), id=document['id'])
        _retention_scope_matches(scope)
        return scope
    except (OSError, ValueError, TypeError, KeyError):
        return None


def retired_index_marker(row):
    return (isinstance(row, dict) and row.get("retired") is True
            and type(row.get("slot_id")) is int and row["slot_id"] > 0
            and set(row) == {"slot_id", "retired"})


def _retention_index(root):
    payload, identity = _retention_read(root, 'transaction_archives.jsonl', 8 * 1024 * 1024)
    if payload and not payload.endswith(b'\n'):
        raise ValueError('Incomplete archive index')
    slots = set()
    high_water = 0
    for row_number, line in enumerate(payload.splitlines(), 1):
        row = _decode_archive_index_entry(line, root / 'transaction_archives.jsonl', row_number)
        high_water = max(high_water, row["slot_id"])
        if not retired_index_marker(row):
            slots.add(row["slot_id"])
    return slots, high_water, identity, hashlib.sha256(payload).hexdigest()


def publish_archive_retirement(scope):
    """Publish proof only after the caller durably compacted verified archives."""
    try:
        root = _retention_scope_matches(scope)
        slots, high_water, identity, digest = _retention_index(root)
        return write_owned_note(root / 'archive_retirement.json', dict(
            version=1, scope=scope['id'], complete=True,
            retired_through=high_water, index_identity=identity, index_sha256=digest))
    except (OSError, ValueError, TypeError, KeyError, TransactionJournalError):
        return False


def archived_session_history_retired(scope, records):
    """Missing archives alone never authorize discarding their credentials."""
    try:
        root = _retention_scope_matches(scope)
        payload, _ = _retention_read(root, 'archive_retirement.json', 4096)
        proof = json.loads(payload)
        slots, high_water, identity, digest = _retention_index(root)
        if (not isinstance(proof, dict) or type(proof.get('version')) is not int or proof['version'] != 1
                or proof.get('scope') != scope['id'] or proof.get('complete') is not True
                or proof.get('index_identity') != identity or proof.get('index_sha256') != digest
                or type(proof.get('retired_through')) is not int
                or proof['retired_through'] != high_water):
            return False
        return bool(records) and all(
            record_is_settled(record) and record_has_no_handoff(record)
            # A terminal row that never received a slot holds no credential
            # for any archive (a refused or offline-stopped launch intent).
            and (record.get('slot_id') is None
                 or (type(record.get('slot_id')) is int
                     and 0 < record['slot_id'] <= proof['retired_through']
                     and record['slot_id'] not in slots))
            for record in records.values())
    except (OSError, ValueError, TypeError, KeyError, TransactionJournalError):
        return False


@lru_cache(maxsize=4)
def _journal_writer_identity(pid):
    # The writer is this process, whose birth identity cannot change. The PID
    # key also makes a fork capture its own identity rather than its parent's.
    identity = read_owned_process(pid)
    if identity is None:
        raise OSError('Journal writer identity is temporarily unavailable')
    return identity


class ArchivedTranscript(Sequence):
    """Keep unread final story losslessly without retaining its mutable object graph."""
    def __init__(self, rows):
        self._count = len(rows)
        self._payload = zlib.compress(json.dumps(list(rows), ensure_ascii=True).encode('utf-8'))

    def __len__(self):
        return self._count

    def __iter__(self):
        return iter(json.loads(zlib.decompress(self._payload)))

    def __getitem__(self, index):
        return json.loads(zlib.decompress(self._payload))[index]

    def __reversed__(self):
        return reversed(json.loads(zlib.decompress(self._payload)))


def note_journal_owner(path):
    """A missing cleanup hint must never fail registration or a durable write."""
    try:
        target = Path(path).absolute()
        if not target.is_file() or is_path_link(target):
            return False
        owner = _journal_writer_identity(os.getpid())
        if owner is None:
            return False
        return write_owned_note(str(target) + '.owner',
                                dict(version=1, journal=target.name, owner=owner))
    except Exception:
        # Optional retention metadata must not turn any platform census or
        # encoding failure into failure of the caller's durable operation.
        return False


def retire_journal_marker(path):
    """Remove the sidecars of a journal the caller has already retired."""
    target = Path(path)
    marker = Path(str(target) + '.owner')
    if is_path_link(marker):
        return
    if marker.exists():
        if marker.stat().st_size > 16384:
            return
        try:
            record = json.loads(marker.read_text(encoding='utf-8'))
        except (ValueError, UnicodeError):
            return
        if not isinstance(record, dict) or record.get('journal') != target.name:
            return
        marker.unlink()
    lock = Path(str(marker) + '.lock')
    if not is_path_link(lock):
        lock.unlink(missing_ok=True)


def prune_orphan_journals(directory, retained, *, now=None):
    """Only remove old, unindexed journals with a provably dead recorded writer.

    Unmarked legacy journals, live/unknown owners, links and malformed markers stay.
    The caller must supply every archive-index path, including unavailable archives.
    """
    root = Path(directory).absolute()
    if is_path_link(root) or not root.is_dir():
        return []
    now = time.time() if now is None else now
    protected = {os.path.normcase(os.path.realpath(p)) for p in retained}
    removed = []
    for marker in root.glob('transactions_*.jsonl.owner'):
        target = marker.with_suffix('')
        try:
            if is_path_link(marker) or is_path_link(target) or marker.stat().st_size > 16384:
                continue
            if os.path.normcase(str(target.resolve())) in protected:
                continue
            if target.resolve().parent != root.resolve():
                continue
            if now - max(target.stat().st_mtime, marker.stat().st_mtime) < JOURNAL_RETENTION_SECONDS:
                continue
            record = json.loads(marker.read_text(encoding='utf-8'))
            if (record.get('version') != 1 or record.get('journal') != target.name
                    or owned_process_state(record.get('owner')) != 'dead'):
                continue
            # Recheck the lexical paths: unlink never follows a leaf link.
            if is_path_link(root) or is_path_link(target) or is_path_link(marker):
                continue
            target.unlink()
            retire_journal_marker(target)
            removed.append(target.name)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return removed
