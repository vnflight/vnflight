"""Bounded, non-blocking bridge diagnostics, separate from durable journals."""
import atexit
import queue
import sys
import threading


class DiagnosticLine(str):
    def __new__(cls, message, stream=None):
        line = super().__new__(cls, message)
        line.stream = stream
        return line


def write_line(message):
    stream = getattr(message, 'stream', None)
    print(message, file=sys.stderr if stream is None else stream, flush=True)


class DiagnosticLog:
    def __init__(self, capacity=1024, *, start=True):
        self.queue = queue.Queue(maxsize=capacity)
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.dropped = 0
        self.inflight = 0
        self.thread = threading.Thread(target=self._run, name='bridge-diagnostics', daemon=True)
        if start:
            self.thread.start()

    def log(self, message):
        with self.lock:
            if self.closed.is_set():
                self.dropped += 1
                return
            try:
                self.queue.put_nowait(message)
            except queue.Full:
                self.dropped += 1

    def status(self):
        with self.lock:
            return dict(pending=self.queue.qsize() + self.inflight, dropped=self.dropped)

    def _run(self):
        while not self.closed.is_set() or not self.queue.empty():
            try:
                message = self.queue.get(timeout=.1)
            except queue.Empty:
                continue
            with self.lock:
                self.inflight = 1
            try:
                write_line(message)
            except (OSError, ValueError):
                with self.lock:
                    self.dropped += 1
            finally:
                with self.lock:
                    self.inflight = 0

    def close(self, timeout=1):
        self.closed.set()
        if self.thread.ident is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout)
        return self.status()


_default = None
_lock = threading.Lock()


def diagnostic(*args, **kwargs):
    """Legacy print-shaped call sites enqueue only; never touch a stream."""
    global _default
    with _lock:
        if _default is None:
            _default = DiagnosticLog()
        logger = _default
    logger.log(DiagnosticLine(kwargs.get('sep', ' ').join(str(value) for value in args),
                              kwargs.get('file')))


def drain_default(timeout=1):
    """Bounded exit drain; a stuck stdout cannot hang interpreter shutdown."""
    with _lock:
        logger = _default
    return logger.close(timeout) if logger is not None else dict(pending=0, dropped=0)


atexit.register(drain_default)
