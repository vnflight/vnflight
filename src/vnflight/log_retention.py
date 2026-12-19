"""Retention limits for the log files vnflight itself creates.

Every new playthrough transcript and bridge/game stdout log is recorded in an
append-only list (``.vnflight_owned_logs``) in its log directory. Pruning only
ever removes files on that list, so logs that existed before retention was
introduced, or that anything else wrote into the directory, are never touched:
removing those is a separate, deliberate step.

Pruning keeps the newest files of each family within a file-count cap and a
total-size cap. Recent files are exempt from the count cap, not the size cap:
rotated transcripts younger than a day could otherwise fill a disk.
A live writer's file is never removed: Windows refuses to delete an open
output handle, and on POSIX writers retain a shared file lock for the
lifetime of their output handle, including inherited stdout.
"""
from __future__ import annotations

import os
import stat
import threading
import uuid
import time

try:
    import fcntl as _log_fcntl
except ImportError:
    _log_fcntl = None

OWNED_LOGS_MANIFEST = ".vnflight_owned_logs"

# Family prefix -> (max files kept, max total bytes kept).
LOG_RETENTION_LIMITS = {
    "playthrough_": (200, 2 * 1024 * 1024 * 1024),
    "bridge_": (100, 512 * 1024 * 1024),
    "startup_": (100, 512 * 1024 * 1024),
    "game_": (100, 512 * 1024 * 1024),
}
# Recent closed logs get a grace period from the count cap. This is not proof
# that an older file is inactive: POSIX deletion additionally requires its
# exclusive lock.
LOG_RETENTION_LIVE_SECONDS = 24 * 60 * 60
# Pruning scans the directory; do it at most this often per directory.
LOG_RETENTION_INTERVAL_SECONDS = 10 * 60

_retention_lock = threading.Lock()
_last_prune_at: dict[str, float] = {}


def _log_retention_disabled() -> bool:
    return os.environ.get("VNFLIGHT_LOG_RETENTION", "").strip().lower() in {"0", "off", "false", "no"}


def note_owned_log(path: str, *, handle=None) -> None:
    """Record ownership, protecting a live writer through its open handle.

    flock belongs to the open file description: a child inheriting stdout
    retains the lock after its launching parent closes its duplicate. If a
    filesystem cannot provide the lock, do not add this live log to retention.
    Call without a handle only for a file whose writers have already closed it.
    """
    try:
        if handle is not None and os.name == 'posix':
            if _log_fcntl is None:
                return
            _log_fcntl.flock(handle.fileno(), _log_fcntl.LOCK_SH | _log_fcntl.LOCK_NB)
        directory, name = os.path.split(os.path.abspath(path))
        if not name or "\n" in name:
            return
        manifest = os.path.join(directory, OWNED_LOGS_MANIFEST)
        # One short O_APPEND write per entry: concurrent writers interleave
        # whole lines, never partial ones.
        fd = os.open(manifest, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (name + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass


def _remove_inactive_log(path: str, now: float, *, recent: bool = False) -> bool:
    if os.name != 'posix':
        # Windows refuses unlinking the output handles opened by our writers.
        os.remove(path)
        return True
    if _log_fcntl is None:
        return False
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    try:
        _log_fcntl.flock(fd, _log_fcntl.LOCK_EX | _log_fcntl.LOCK_NB)
        current = os.fstat(fd)
        if (not stat.S_ISREG(current.st_mode)
                or not os.path.samestat(current, os.stat(path, follow_symlinks=False))
                or (not recent and now - current.st_mtime < LOG_RETENTION_LIVE_SECONDS)):
            return False
        os.remove(path)
        return True
    finally:
        os.close(fd)


def prune_owned_logs(directory: str, *, force: bool = False, now: float | None = None) -> list[str]:
    """Remove owned logs beyond the retention limits; return removed names.

    Only names listed in the directory's owned-logs manifest are candidates.
    Unlisted files are never removed. ``now`` controls file age; the scan
    cooldown uses elapsed time independently of wall-clock adjustments.
    """
    if _log_retention_disabled():
        return []
    directory = os.path.abspath(directory)
    now = time.time() if now is None else now
    elapsed = time.monotonic()
    with _retention_lock:
        previous = _last_prune_at.get(directory)
        if not force and previous is not None and elapsed - previous < LOG_RETENTION_INTERVAL_SECONDS:
            return []
        _last_prune_at[directory] = elapsed
    manifest = os.path.join(directory, OWNED_LOGS_MANIFEST)
    try:
        with open(manifest, encoding="utf-8") as handle:
            listed = [line.strip() for line in handle if line.strip()]
    except OSError:
        return []
    owned: dict[str, tuple[float, int]] = {}
    absent: set[str] = set()
    for name in dict.fromkeys(listed):
        if os.path.basename(name) != name or name == OWNED_LOGS_MANIFEST:
            continue
        try:
            st = os.stat(os.path.join(directory, name))
        except FileNotFoundError:
            absent.add(name)
            continue
        except OSError:
            continue
        owned[name] = (st.st_mtime, st.st_size)
    removed: list[str] = []
    for prefix, (max_files, max_bytes) in LOG_RETENTION_LIMITS.items():
        family = sorted((name for name in owned if name.startswith(prefix)),
                        key=lambda n: owned[n][0], reverse=True)
        kept_files = 0
        kept_bytes = 0
        for name in family:
            mtime, size = owned[name]
            live = now - mtime < LOG_RETENTION_LIVE_SECONDS
            if kept_bytes + size <= max_bytes and (live or kept_files < max_files):
                kept_files += 1
                kept_bytes += size
                continue
            try:
                if _remove_inactive_log(os.path.join(directory, name), now, recent=live):
                    removed.append(name)
                    continue
            except OSError:
                pass
            # A locked active log is still occupying its share of the budget.
            kept_files += 1
            kept_bytes += size
    if removed or absent:
        # Rewrite the manifest without the removed names. An entry appended
        # by another process meanwhile may be lost; that file then stays
        # unowned and is simply never pruned.
        gone = set(removed) | absent
        remaining = [name for name in dict.fromkeys(listed) if name not in gone]
        tmp = manifest + ".tmp-" + uuid.uuid4().hex
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write("".join(name + "\n" for name in remaining))
            os.replace(tmp, manifest)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return removed
