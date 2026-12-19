"""Indexed spent drag nonces, durable before submission and never LRU-evicted.

Only compact endpoint evidence lives here. SQLite bounds its page cache; neither
clients nor CLI continuation JSON load the reservation's whole gesture history.
An unavailable/corrupt ledger cannot authorize another submission.
"""
from contextlib import contextmanager
import json
import hashlib
from pathlib import Path
import sqlite3
import stat
from .credentials import CredentialError


class DragHistoryError(RuntimeError):
    pass


def drag_history_path(binding, data_dir):
    scope = json.dumps([binding.bridge_url, binding.bridge_launch_id,
                        binding.game_launch_id, binding.slot_id])
    return Path(data_dir) / 'drag-history' / (hashlib.sha256(scope.encode('utf-8')).hexdigest() + '.sqlite3')


def remove_retired_drag_history(binding, data_dir):
    """Remove only this retired reservation's ledger, never follow links."""
    path = drag_history_path(binding, data_dir)
    try:
        directories = []
        for directory in reversed(path.parent.parents):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                return False
            directories.append((directory, info.st_dev, info.st_ino))
        try:
            parent = path.parent.lstat()
        except FileNotFoundError:
            return True
        if not stat.S_ISDIR(parent.st_mode) or getattr(parent, 'st_file_attributes', 0) & 0x400:
            return False
        directories.append((path.parent, parent.st_dev, parent.st_ino))
        entries = []
        for suffix in ('', '-journal', '-wal', '-shm'):
            entry = path.with_name(path.name + suffix)
            try:
                info = entry.lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & 0x400
                    or info.st_nlink != 1):
                return False
            entries.append((entry, info))
        for entry, info in entries:
            for directory, device, inode in directories:
                current = directory.lstat()
                if ((current.st_dev, current.st_ino) != (device, inode)
                        or not stat.S_ISDIR(current.st_mode)
                        or getattr(current, 'st_file_attributes', 0) & 0x400):
                    return False
            current = entry.lstat()
            if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                    or not stat.S_ISREG(current.st_mode)
                    or getattr(current, 'st_file_attributes', 0) & 0x400
                    or current.st_nlink != 1):
                return False
            entry.unlink()
        return True
    except OSError:
        return False


def drag_history_refusal(nonce):
    from .action_outcome import refusal
    return refusal('drag_history_unavailable',
                   'Drag history is unavailable. No new input was submitted. '
                   'Restore access to the local history before retrying; do not delete it.',
                   action_nonce=nonce, retry_safe=False)


class DragHistory:
    def __init__(self, path):
        # A callable follows explicit credential rebinding. None is for an
        # unprovisioned client (which cannot send gameplay commands).
        self.path = path

    @contextmanager
    def _database(self, create=False):
        connection = None
        try:
            path = self.path() if callable(self.path) else self.path
            if path is None:
                if create:
                    raise CredentialError('A provisioned slot is required before submitting a drag.')
                yield None
                return
            else:
                path = Path(path)
                if not create and not path.exists():
                    yield None
                    return
                if not create:
                    connection = sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=2)
                    yield connection
                    return
                path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(str(path), timeout=2)
            connection.execute('PRAGMA cache_size=-64')
            connection.execute('PRAGMA synchronous=FULL')
            connection.execute('CREATE TABLE IF NOT EXISTS drag_nonces '
                               '(nonce TEXT PRIMARY KEY, payload TEXT NOT NULL) WITHOUT ROWID')
            yield connection
        except CredentialError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError) as error:
            raise DragHistoryError('Cannot access drag nonce history') from error
        finally:
            if connection is not None:
                connection.close()

    def get(self, nonce, default=None):
        if nonce is None:
            return default
        with self._database() as db:
            if db is None:
                return default
            row = db.execute('SELECT payload FROM drag_nonces WHERE nonce=?', (nonce,)).fetchone()
            if row is None:
                return default
            value = json.loads(row[0])
            if not isinstance(value, dict) or not isinstance(value.get('args'), dict):
                raise DragHistoryError('Invalid drag nonce record')
            return value

    def claim(self, nonce, value):
        """Commit before POST. False means another caller already owns this nonce."""
        try:
            payload = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
        except (TypeError, ValueError):
            raise DragHistoryError('Invalid drag nonce record') from None
        with self._database(create=True) as db:
            with db:
                cursor = db.execute('INSERT OR IGNORE INTO drag_nonces VALUES (?, ?)', (nonce, payload))
            return cursor.rowcount == 1

    def __getitem__(self, nonce):
        value = self.get(nonce)
        if value is None:
            raise KeyError(nonce)
        return value
