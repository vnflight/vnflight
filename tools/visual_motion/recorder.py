"""Capture-only motion experiment. Python 2 compatible; no engine objects in worker.

PNG readback is deliberately measured on the render thread in this first prototype.
The worker compresses/writes immutable bytes only. This is not installed in ordinary games.
"""
from __future__ import division

from collections import deque
import json
import math
import os
import struct
import threading
import time
import zlib

# Measure worker cost separately from the game's occasionally coarse event clock.
_worker_clock = getattr(time, 'perf_counter', None) or (time.clock if os.name == 'nt' else time.time)


def _png_chunk(kind, value):
    return (struct.pack('>I', len(value)) + kind + value
            + struct.pack('>I', zlib.crc32(kind + value) & 0xffffffff))


def recompress_png(data, level, max_bytes):
    """Lossless SDK PNG recompression; bounded input and inflated scanlines.

    Only non-interlaced 8-bit RGB/RGBA is supported. Unsupported/malformed inputs
    raise, letting the worker retain the original capture. No engine objects.
    max_bytes bounds EACH input/scanline/output payload, not process RSS.
    """
    if len(data) > max_bytes or data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('PNG input bound or signature')
    position, chunks, packed = 8, [], []
    expected = None
    ended = False
    idat_ended = False
    while position < len(data):
        if len(chunks) >= 1024 or position + 12 > len(data):
            raise ValueError('PNG chunk bounds')
        length = struct.unpack('>I', data[position:position+4])[0]
        end = position + 12 + length
        if end > len(data):
            raise ValueError('PNG chunk length')
        kind = data[position+4:position+8]
        value = data[position+8:end-4]
        crc = struct.unpack('>I', data[end-4:end])[0]
        if zlib.crc32(kind + value) & 0xffffffff != crc:
            raise ValueError('PNG checksum')
        if not chunks:
            if kind != b'IHDR' or length != 13:
                raise ValueError('PNG header')
            width, height, depth, color, codec, filters, interlace = struct.unpack('>IIBBBBB', value)
            if not width or not height or depth != 8 or color not in (2, 6) or codec or filters or interlace:
                raise ValueError('Unsupported PNG format')
            expected = height * (1 + width * (3 if color == 2 else 4))
            if expected > max_bytes:
                raise ValueError('PNG inflated bound')
        elif kind == b'IHDR':
            raise ValueError('Repeated PNG header')
        if kind == b'IDAT':
            if idat_ended:
                raise ValueError('Non-contiguous PNG data')
            packed.append(value)
        elif packed:
            idat_ended = True
        # Do not turn animated PNG into a misleading single-frame PNG.
        if kind in (b'acTL', b'fcTL', b'fdAT'):
            raise ValueError('Animated PNG is not an SDK still')
        chunks.append((kind, position, end))
        position = end
        if kind == b'IEND':
            if length or position != len(data):
                raise ValueError('PNG ending')
            ended = True
            break
    if not ended or not packed:
        raise ValueError('Incomplete PNG')
    packed = b''.join(packed)
    decoder = zlib.decompressobj()
    scanlines = decoder.decompress(packed, expected + 1)
    if (len(scanlines) != expected or decoder.unconsumed_tail or decoder.unused_data
            or len(packed) < 6
            or struct.unpack('>I', packed[-4:])[0] != zlib.adler32(scanlines) & 0xffffffff):
        raise ValueError('PNG scanline length or stream checksum')
    encoded = zlib.compress(scanlines, level)
    if len(encoded) >= len(packed):
        return data
    result, emitted = [data[:8]], False
    for kind, start, end in chunks:
        if kind == b'IDAT':
            if not emitted:
                result.append(_png_chunk(kind, encoded))
                emitted = True
        else:
            result.append(data[start:end])
    result = b''.join(result)
    return result if len(result) < len(data) else data


def positive(value, name):
    value = float(value)
    if not value > 0 or math.isinf(value) or math.isnan(value):
        raise ValueError(name + ' must be positive and finite')
    return value


class MotionRecorder(object):
    def __init__(self, directory, clock, fps=10, seconds=8, queue_bytes=8*1024**2,
                 total_bytes=64*1024**2, writer_delay=0, enabled=True,
                 compression_level=0, compression_max_bytes=8*1024**2,
                 recent_bytes=2*1024**2, stream=False):
        self.interval = 1 / positive(fps, 'fps')
        self.seconds = positive(seconds, 'seconds')
        self.queue_limit = int(positive(queue_bytes, 'queue_bytes'))
        self.total_limit = int(positive(total_bytes, 'total_bytes'))
        if min(self.queue_limit, self.total_limit) < 1:
            raise ValueError('byte limits must be at least one byte')
        if isinstance(compression_level, bool) or compression_level not in (0, 1, 6):
            raise ValueError('compression_level must be 0, 1 or 6')
        self.compression_level = int(compression_level)
        self.compression_limit = int(positive(compression_max_bytes, 'compression_max_bytes'))
        self.recent_limit = int(positive(recent_bytes, 'recent_bytes'))
        if min(self.compression_limit, self.recent_limit) < 1:
            raise ValueError('compression/recent bounds must be at least one byte')
        self.delay = float(writer_delay)
        if self.delay < 0 or math.isnan(self.delay) or math.isinf(self.delay):
            raise ValueError('writer_delay must be finite and nonnegative')
        self.directory, self.clock = directory, clock
        self.enabled = enabled
        self.stream = stream
        self.started = self.next_at = self.timeline = None
        self.closed = False
        self.condition = threading.Condition()
        self.queue = deque()
        self.recent = deque()
        self.recent_size = 0
        self.queued = self.inflight = self.accepted = 0
        self.worker = None
        self.data = dict(capture_only=True, samples=[], draw_times=[],
                         requested_fps=1/self.interval, window_seconds=self.seconds,
                         queue_bytes=self.queue_limit, total_bytes=self.total_limit,
                         peak_pending_bytes=0, encoded_bytes=0, written_bytes=0,
                         compression_level=self.compression_level,
                         compression_max_bytes=self.compression_limit,
                         recent_limit_bytes=self.recent_limit, peak_recent_bytes=0,
                         boundary='bounded observation; animation completion unknown')

    def observe(self, timeline, anchor, grab, runtime=None, force=False, context=None, selection_hint=None):
        """Called after an actual draw. grab runs here, never on the worker."""
        if not self.enabled or self.closed:
            return
        # Optional for old capture-only experiments. Delivery requires this
        # observed identity; never reconstruct it after compression completes.
        captured_context = None
        if context is not None:
            if context.get('input_masked') is not False:
                self.finish('privacy_boundary')
                return
            captured_context = dict((key, context[key]) for key in (
                'timeline_serial', 'shim_instance', 'after_story_id',
                'before_story', 'input_masked') if key in context)
            if captured_context.get('timeline_serial') != timeline:
                self.finish('timeline_changed')
                return
        now = self.clock()
        if self.started is None:
            self.started = self.next_at = now
            self.data['started_at'] = now
            self.timeline = timeline
            os.makedirs(self.directory)
            self.worker = threading.Thread(target=self._write)
            self.worker.daemon = True
            self.worker.start()
        self.data['draw_times'].append(now - self.started)
        if timeline != self.timeline:
            self.finish('timeline_changed')
            return
        if now - self.started >= self.seconds:
            self.finish('observation_window')
            return
        if now < self.next_at and not force:
            return
        # Do not catch up with bursts of identical screenshots after a slow draw.
        self.next_at = now + self.interval
        before = self.clock()
        try:
            raw = grab()
        except Exception as exc:
            self.data['capture_error'] = type(exc).__name__
            self.finish('capture_error')
            return
        elapsed = self.clock() - before
        if not raw:
            return
        with self.condition:
            if self.closed:
                return
            sample = dict(sequence=len(self.data['samples']) + 1,
                          at=now-self.started, timeline=timeline, anchor=anchor,
                          capture_seconds=elapsed, bytes=len(raw), status='queued',
                          runtime=runtime, trigger='runtime_change' if force else 'interval')
            if self.stream:
                # Owned probe timing evidence only; never used for wire ordering.
                sample['observed_wall'] = time.time()
            if captured_context is not None:
                sample['context'] = captured_context
            if selection_hint is not None:
                sample['selection_hint'] = dict(selection_hint)
            self.data['samples'].append(sample)
            self.data['encoded_bytes'] += len(raw)
            if self.accepted + len(raw) > self.total_limit:
                sample['status'] = 'total_budget'
                self._finish_locked('total_budget')
                return
            # Bound queued AND in-flight bytes; preserve recent samples under pressure.
            while self.queue and self.queued + self.inflight + len(raw) > self.queue_limit:
                old, pixels = self.queue.popleft()
                self.queued -= len(pixels)
                old['status'] = 'queue_evicted'
            if self.queued + self.inflight + len(raw) > self.queue_limit:
                sample['status'] = 'queue_budget'
                return
            self.accepted += len(raw)
            # Keep recent admitted originals independently of worker speed.
            # Same immutable objects may also be queued; count conservatively.
            while self.recent and self.recent_size + len(raw) > self.recent_limit:
                _, old = self.recent.popleft()
                self.recent_size -= len(old)
            if len(raw) <= self.recent_limit:
                self.recent.append((sample['sequence'], raw))
                self.recent_size += len(raw)
            self.data['peak_recent_bytes'] = max(self.data['peak_recent_bytes'], self.recent_size)
            self.queue.append((sample, raw))
            self.queued += len(raw)
            self.data['peak_pending_bytes'] = max(self.data['peak_pending_bytes'],
                                                  self.queued + self.inflight)
            self.condition.notify()

    def recent_frames(self):
        """Snapshot of admitted (sequence, original PNG) pairs, without disk I/O.

        Callers own references they retain; those are outside recorder budgets.
        These are already PNGs, not raw RGBA pixels, and may contain identical frames.
        """
        with self.condition:
            return list(self.recent)

    def clear_recent(self):
        with self.condition:
            self.recent.clear()
            self.recent_size = 0

    def _finish_locked(self, reason):
        if not self.closed:
            self.closed = True
            self.data['ended_by'] = reason
            self.data['observed_seconds'] = (self.clock()-self.started
                                              if self.started is not None else 0)
            self.condition.notifyAll()

    def finish(self, reason):
        with self.condition:
            self._finish_locked(reason)

    def join(self, timeout=10):
        if self.worker:
            self.worker.join(timeout)
            return not self.worker.is_alive()
        return True

    def _write(self):
        try:
            while True:
                with self.condition:
                    while not self.queue and not self.closed:
                        self.condition.wait()
                    if not self.queue:
                        break
                    sample, raw = self.queue.popleft()
                    self.queued -= len(raw)
                    self.inflight = len(raw)
                if self.delay:
                    time.sleep(self.delay)
                output = raw
                compression_error = None
                before = _worker_clock()
                if self.compression_level:
                    try:
                        output = recompress_png(raw, self.compression_level, self.compression_limit)
                    except Exception as exc:
                        # Never lose a captured frame because compression failed.
                        compression_error = type(exc).__name__
                compression_seconds = _worker_clock() - before
                filename = 'frame-%04d.png' % sample['sequence']
                with open(os.path.join(self.directory, filename), 'wb') as stream:
                    stream.write(output)
                with self.condition:
                    sample.update(status='written', file=filename, stored_bytes=len(output),
                                  compression_seconds=compression_seconds,
                                  compression='smaller' if len(output)<len(raw) else 'original')
                    if compression_error:
                        sample['compression_error'] = compression_error
                    self.data['written_bytes'] += len(output)
                    self.inflight = 0
                    published = dict(sample)
                if self.stream:
                    # PNG is immutable and closed before this append. No engine
                    # thread waits for disk, selection, or screenshot transport.
                    with open(os.path.join(self.directory, 'progress.jsonl'), 'ab') as stream:
                        stream.write((json.dumps(dict(type='sample', sample=published,
                            started_at=self.started)) + '\n').encode('ascii'))
                # Do not retain the previous payload while waiting for the next.
                raw = output = None
        except Exception as exc:
            with self.condition:
                self.data['writer_error'] = type(exc).__name__
                self._finish_locked('writer_error')
                for sample in self.data['samples']:
                    if sample['status'] == 'queued':
                        sample['status'] = 'writer_error'
                self.queue.clear()
                self.queued = self.inflight = 0
        finally:
            path = os.path.join(self.directory, 'capture.json')
            with open(path + '.tmp', 'w') as stream:
                json.dump(self.data, stream)
            os.rename(path + '.tmp', path)
