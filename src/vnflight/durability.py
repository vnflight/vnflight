"""Ordered write-behind tickets. No disk work runs on an admission thread."""
from __future__ import annotations

import copy
import errno
import itertools
import math
import threading
import time
from collections import deque
from contextlib import contextmanager
from functools import wraps

from .reservations import BoundedLock, Busy

def storage_error_text(error):
    """The OS cause of a failed journal write, named for agents and logs."""
    if error is None or isinstance(error, str):
        return error or None
    text = str(error) or type(error).__name__
    # Windows reports a full disk as ERROR_DISK_FULL (112, errno ENOSPC) or
    # ERROR_HANDLE_DISK_FULL (39), which Python maps to errno 22 (EINVAL).
    if isinstance(error, OSError) and (
            error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112)):
        return "disk full: " + text
    return text


# Longest backoff for a failed write. It stays under the bridge's 1 s ticket
# wait, so the first event after the disk recovers is acknowledged, not refused.
RETRY_DELAY_MAX = .5


class DurabilityTicket:
    # Creation order. The monotonic clock ticks every ~15.6 ms on Windows
    # before Python 3.13, so two tickets could share `created` and max()
    # returned the older one.
    _order = itertools.count()

    def __init__(self, *, created=None):
        self.done = threading.Event()
        self.operations = []
        self.cursor = 0
        self.created = time.monotonic() if created is None else created
        self.order = next(DurabilityTicket._order)
        self.failed_at = None
        self.error = None

    def wait(self, timeout=1.0):
        if timeout is None or not math.isfinite(timeout) or timeout < 0:
            raise ValueError('A finite nonnegative durability timeout is required')
        barrier = getattr(self, "predecessor", None) or self
        if not barrier.done.wait(timeout):
            raise Busy()  # Accepted in memory; retry the SAME identity.


class DurabilityWriter:
    """One bounded FIFO per slot, with a short memory-commit mutex.

    Reserve capacity before applying an effect. Seal the batch before releasing
    the memory mutex. Only the writer invokes its operations, in commit order;
    a failed operation stays at the head and retries without replaying the
    successful prefix. Ticket waits belong outside all admission locks.
    """
    def __init__(self, capacity=64, *, clock=None, backoff_wait=None):
        self.capacity = capacity
        self._clock = time.monotonic if clock is None else clock
        self._backoff_wait = backoff_wait
        self.commit_lock = BoundedLock(admission=True)
        self._condition = threading.Condition()
        self._queue = deque()
        self._local = threading.local()
        # The last queued ticket until it is written. ``engaged``
        # separately records that this slot ever used write-behind.
        self._tail = None
        self.engaged = False
        self._thread = None
        self._stopping = False
        self._optional_failures = 0
        self._optional_error = None

    def kick(self):
        """Retry a failed thread start without losing its queued ticket."""
        with self._condition:
            if self._queue and self._thread is None and not self._stopping:
                thread = threading.Thread(target=self._run, name='slot-durability', daemon=True)
                try:
                    thread.start()
                except Exception as exc:
                    head = self._queue[0]
                    if head.failed_at is None:
                        head.failed_at = self._clock()
                    head.error = storage_error_text(exc)
                else:
                    self._thread = thread

    @property
    def current(self):
        return getattr(self._local, 'batch', None)

    @property
    def tail(self):
        with self._condition:
            return self._tail

    @contextmanager
    def batch(self, *, reserve=True):
        with self.commit_lock:
            with self._condition:
                if self._stopping or (reserve and len(self._queue) >= self.capacity):
                    raise Busy(not_applied=True)
            ticket = DurabilityTicket(created=self._clock())
            ticket.reserved = reserve
            self._local.batch = ticket
            try:
                yield ticket
            finally:
                self._local.batch = None
                with self._condition:
                    if ticket.operations:
                        self._queue.append(ticket)
                        self._tail = ticket
                        self.engaged = True
                        self.kick()
                        self._condition.notify_all()
                    else:
                        # A replay with no new writes still owes the preceding
                        # durability barrier. Never acknowledge an unwritten row.
                        ticket.predecessor = self._tail
                        ticket.done.set()

    def capture(self, function, owner, args, kwargs, *, required=True, retry=None):
        ticket = self.current
        if ticket is None:
            return False
        if not ticket.reserved:
            self.reserve()
        ticket.operations.append((function, owner, copy.deepcopy(args), copy.deepcopy(kwargs), required, retry))
        return True

    def can_write(self):
        """Inside a batch, capacity cannot be taken by another producer."""
        with self._condition:
            return not self._stopping and len(self._queue) < self.capacity

    def reserve(self):
        """Call before mutating state in a batch that began as a read."""
        if not self.can_write():
            raise Busy(not_applied=True)
        self.current.reserved = True

    def barrier(self, timeout=1.0):
        self.kick()
        ticket = self.tail
        if ticket is not None:
            ticket.wait(timeout)

    def status(self):
        with self._condition:
            head = self._queue[0] if self._queue else None
            return dict(pending=len(self._queue), age=(self._clock() - head.created if head else 0),
                        failed_at=head.failed_at if head else None,
                        error=head.error if head else None,
                        optional_failures=self._optional_failures, optional_error=self._optional_error)

    def _run(self):
        delay = .05
        while True:
            with self._condition:
                while not self._queue and not self._stopping:
                    if not self._condition.wait(5.0) and not self._queue:
                        # Retired slots retain their history, not an idle thread.
                        self._thread = None
                        return
                if self._stopping:
                    return
                ticket = self._queue[0]
            try:
                while ticket.cursor < len(ticket.operations):
                    function, owner, args, kwargs, required, retry = ticket.operations[ticket.cursor]
                    try:
                        result = function(owner, *args, **kwargs)
                    except Exception as exc:
                        if required:
                            raise
                        with self._condition:
                            self._optional_failures += 1
                            self._optional_error = str(exc)
                        result = None
                    if result is False and required:
                        if retry is not None:
                            # The event writer retains the failed line itself.
                            # Retry that backlog, not another copy of the event.
                            ticket.operations[ticket.cursor] = (
                                getattr(owner, retry).__wrapped__, owner, (), {}, True, None)
                        raise OSError('Journal write will be retried')
                    ticket.cursor += 1
            except Exception as exc:
                with self._condition:
                    if ticket.failed_at is None:
                        ticket.failed_at = self._clock()
                    ticket.error = storage_error_text(exc)
                    # Every batch exit notifies; under traffic a plain wait
                    # retried the failed head on each event. New work stays
                    # queued behind it until the backoff elapses.
                    retry_at = self._clock() + delay
                    while not self._stopping:
                        remaining = retry_at - self._clock()
                        if remaining <= 0:
                            break
                        if self._backoff_wait is not None:
                            self._backoff_wait(self._condition, remaining)
                        else:
                            self._condition.wait(remaining)
                delay = min(RETRY_DELAY_MAX, delay * 2)
                continue
            with self._condition:
                self._queue.popleft()
                ticket.operations.clear()
                ticket.done.set()
                if self._tail is ticket:
                    self._tail = None  # Written: nothing later owes it.
            delay = .05

    def close(self, timeout=1.0):
        deadline = self._clock() + timeout
        try:
            self.barrier(timeout)
        except Busy:
            pass
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            pending = len(self._queue)
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - self._clock()))
        return pending


def write_behind(function=None, *, required=True, retry=None, empty=None, event=False, snapshot=False):
    """Capture a frozen write during memory admission; otherwise run directly.

    Direct calls are used by initial recovery and exclusive seal/reset paths,
    which drain the writer first. Nested calls from the writer stay synchronous.
    """
    if function is None:
        return lambda method: write_behind(method, required=required, retry=retry,
                                           empty=empty, event=event, snapshot=snapshot)

    @wraps(function)
    def wrapped(self, *args, **kwargs):
        writer = self._durability
        if snapshot:
            # Events have their own ordered journal operations and watermarks.
            # Freeze only snapshot fields, before capture walks mutable values.
            record = args[0] if args else kwargs['record']
            record = {key: value for key, value in record.items() if key != 'events'}
            if args:
                args = (record,) + args[1:]
            else:
                kwargs = dict(kwargs, record=record)
        if writer.current is not None and empty is not None and empty(self):
            return True
        if writer.capture(function, self, args, kwargs, required=required, retry=retry):
            if event and args:
                self._event_tickets[args[0]] = writer.current
            if snapshot:
                self._snapshot_tickets[record['action_nonce']] = writer.current
                if record.get('transaction_state') == 'accepted' and not record.get('dispatched'):
                    self._acceptance_tickets.setdefault(record['action_nonce'], writer.current)
            return True
        return function(self, *args, **kwargs)
    return wrapped
