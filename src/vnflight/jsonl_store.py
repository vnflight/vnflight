"""Durable JSONL mechanics; callers own locking and record validation.

Only an unterminated last record can be repaired. Complete malformed records
remain untouched, so an append never silently erases retry history.
"""
import json
import hashlib
import os
import re
import tempfile
import time
import sys
from contextlib import contextmanager
from .process_ownership import boot_identity, pid_state, read_owned_process


def _stage_owner_tag(pid):
    try:
        identity = read_owned_process(pid)
    except (OSError, ValueError):
        return 'unknown'
    if not isinstance(identity, dict):
        return 'unknown'
    # Executable paths can change while a process lives (Linux adds
    # ' (deleted)' after an interpreter upgrade). Only creation identity
    # and boot identity can prove PID reuse.
    if 'linux_start_ticks' in identity:
        stable = dict(pid=identity['pid'], start=identity['linux_start_ticks'],
                      boot=identity['linux_boot_id'])
    else:
        if sys.platform == 'darwin':
            # No monotonic creation identity is available from this adapter.
            # A clock adjustment must never authorize deleting a live stage.
            return 'unknown'
        boot = boot_identity()
        if boot is None:
            return 'unknown'
        stable = dict(pid=identity['pid'], created_at=identity['created_at'], boot=boot)
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode('utf-8')).hexdigest()[:16]


class JsonlStore:
    def __init__(self, path):
        self.path = path

    @staticmethod
    def stage(path):
        """Name unfinished publication files by their creating process identity."""
        owner = _stage_owner_tag(os.getpid())
        return tempfile.mkstemp(prefix='.seal-v2-{}-{}-'.format(os.getpid(), owner),
                                dir=os.path.dirname(os.path.abspath(path)))

    @staticmethod
    def cleanup_stages(directory):
        """Reap only attributable dead-owner files; never follow directories/links."""
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            return
        for entry in entries:
            match = re.fullmatch(r'\.seal-v2-(\d+)-([a-f0-9]{16}|unknown)-[a-z0-9_]+', entry.name)
            if not match or not entry.is_file(follow_symlinks=False):
                continue
            pid, tag = int(match[1]), match[2]
            state = pid_state(pid)
            replaced = state == 'alive' and tag != 'unknown' and _stage_owner_tag(pid) not in (tag, 'unknown')
            if state != 'dead' and not replaced:
                continue
            try:
                os.unlink(entry.path)
            except OSError:
                pass  # A reader may still hold it; a future startup can retry.

    @staticmethod
    def publish(source, target, *, clock=None, sleep=None):
        """Bounded retry for Windows readers that did not share DELETE access."""
        now_fn = time.monotonic if clock is None else clock
        sleep_fn = time.sleep if sleep is None else sleep
        deadline = now_fn() + .75
        while True:
            try:
                os.replace(source, target)
                return
            except OSError as exc:
                if getattr(exc, 'winerror', None) not in (5, 32) or now_fn() >= deadline:
                    raise
                sleep_fn(.05)

    def repair_tail(self, stream=None):
        if stream is None:
            try:
                stream = open(self.path, "r+b")
            except FileNotFoundError:
                return
            with stream:
                self.repair_tail(stream)
            return
        stream.seek(0, os.SEEK_END)
        end = stream.tell()
        if not end:
            return
        stream.seek(end - 1)
        if stream.read(1) == b"\n":
            return
        offset, chunks = end, []
        while offset:
            start = max(0, offset - 8192)
            stream.seek(start)
            chunk = stream.read(offset - start)
            boundary = chunk.rfind(b"\n")
            if boundary >= 0:
                chunks.append(chunk[boundary + 1:])
                offset = start + boundary + 1
                break
            chunks.append(chunk)
            offset = start
        try:
            json.loads(b"".join(reversed(chunks)))
        except (ValueError, UnicodeDecodeError):
            stream.truncate(offset)
        else:
            stream.seek(0, os.SEEK_END)
            stream.write(b"\n")
        self.sync(stream)

    def prepare_batch(self, text):
        """Repair and compare through one handle, under the caller's journal lock.

        Append with repair=False before releasing that same lock. No handle or
        evidence survives the operation, so replacement needs no cache invalidation.
        """
        if text and not text.endswith('\n'):
            raise ValueError('A journal batch must end with a record delimiter')
        try:
            stream = open(self.path, 'r+b')
        except FileNotFoundError:
            return text
        with stream:
            self.repair_tail(stream)
            return self.missing_suffix(text, stream)

    @staticmethod
    def sync(stream):
        stream.flush()
        os.fsync(stream.fileno())

    @staticmethod
    def sync_directory(path):
        if os.name != "nt":
            fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    @contextmanager
    def append(self, *, repair=True):
        if repair:
            self.repair_tail()
        with open(self.path, "a", encoding="utf-8",
                  opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            yield stream

    def missing_suffix(self, text, stream=None):
        """Return a frozen batch minus the complete prefix already at EOF.

        Match whole records, using the host's append newline convention. The
        caller holds the journal lock and repairs a torn tail first. Read at
        most one batch of bytes; prefix matching is linear even for repeats.
        """
        if not text:
            return text
        if not text.endswith('\n'):
            raise ValueError('A journal batch must end with a record delimiter')
        if stream is None:
            try:
                stream = open(self.path, 'rb')
            except FileNotFoundError:
                return text
            with stream:
                return self.missing_suffix(text, stream)
        encoded = text.replace('\n', os.linesep).encode('utf-8')
        records = [row.removesuffix(b'\r') for row in encoded.split(b'\n')[:-1]]
        stream.seek(0, os.SEEK_END)
        start = max(0, stream.tell() - len(encoded))
        stream.seek(max(0, start - 1))
        boundary = start == 0 or stream.read(1) == b'\n'
        tail = stream.read()
        if not boundary:
            tail = tail.partition(b'\n')[2]
        # KMP over complete lines: only an exact prefix at EOF can be reused.
        prefix, matched = [0] * len(records), 0
        for index in range(1, len(records)):
            while matched and records[index] != records[matched]:
                matched = prefix[matched - 1]
            if records[index] == records[matched]:
                matched += 1
            prefix[index] = matched
        matched = 0
        for record in tail.split(b'\n')[:-1]:
            # Tail repair supplies LF even when normal appends use CRLF.
            record = record.removesuffix(b'\r')
            while matched and (matched == len(records) or record != records[matched]):
                matched = prefix[matched - 1]
            if record == records[matched]:
                matched += 1
        return '\n'.join(text.split('\n')[matched:])
