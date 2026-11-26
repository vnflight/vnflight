"""Monotone selection: publish observed samples without inventing a final total.

First frame is immediate. One frame of look-behind keeps the last capture available
for closure. Smooth paths are spaced; unknown/short paths keep every pixel change.
No previously published frame can be retracted by later loop evidence.
"""
import math
import uuid

from .delivery import recorded_events


class IncrementalSelection:
    def __init__(self, spacing=.5):
        if not math.isfinite(spacing) or spacing <= 0:
            raise ValueError('Invalid sample spacing')
        self.spacing = spacing
        self.segment = uuid.uuid4().hex
        self.previous = None
        self.last_pixel = None
        self.identity = None
        self.ordinal = 0
        self.last_at = None
        self.last_source = None
        self.closed = False
        self.pattern = []
        self.loop_start = None
        self.last_transition = None
        self.loop_abandoned = False
        self.suppressed = 0

    def _repeat(self, sample, pixel_key):
        """Match observed child transitions and whole-frame pixels in capture order."""
        hint = sample.get('selection_hint') or {}
        loop = hint.get('loop')
        if self.loop_abandoned:
            return False
        if (not isinstance(loop, (list, tuple)) or len(loop) != 3
                or any(type(n) is not int for n in loop)
                or not 2 <= loop[0] <= 64 or pixel_key is None):
            self.loop_abandoned = True
            return False
        size, transition, child = loop
        if self.loop_start is None:
            self.loop_start = self.last_transition = transition
            self.loop_size = size
        previous = self.previous and self.previous['sample']
        if (size != self.loop_size or transition - self.last_transition not in (0, 1)
                or previous and (sample['sequence'] != previous['sequence'] + 1
                                 or sample['context'] != previous['context'])):
            self.loop_abandoned = True
            return False
        self.last_transition = transition
        step = transition - self.loop_start
        index = step % size
        observed = (child, pixel_key)
        if index == len(self.pattern):
            if any(old_child == child for old_child, _ in self.pattern):
                self.loop_abandoned = True
            else:
                self.pattern.append(observed)
            return False
        if self.pattern[index] != observed:
            self.loop_abandoned = True
            return False
        return step >= size

    def _emit(self, sample, *, closed=False, observed=None, boundary=None, cycles=None, losses=0):
        self.ordinal += 1
        hint = sample.get('selection_hint') or {}
        motion = dict(version=2, segment=self.segment, frame=self.ordinal, closed=closed,
            kind='sampled_motion' if hint.get('smooth') is True else 'preserved_changes',
            at=sample['at'], observed_seconds=sample['at'] if observed is None else observed,
            transform_completed=hint.get('completed') is True, last_observed=closed)
        if closed:
            motion.update(frames=self.ordinal, boundary=boundary, capture_losses=losses,
                          repeated_endpoint=self.last_source == sample['sequence'])
            if self.suppressed:
                motion['suppressed_repeats'] = self.suppressed
            if cycles:
                motion['captured_cycles'] = cycles
        self.last_at, self.last_source = sample['at'], sample['sequence']
        return dict(sample=sample, motion=motion)

    def push(self, sample, pixel_key):
        if self.closed:
            raise ValueError('Segment already closed')
        context = sample.get('context') or {}
        identity = (context.get('shim_instance'), context.get('timeline_serial'))
        if (context.get('input_masked') is not False or not isinstance(identity[0], str)
                or not identity[0] or type(identity[1]) is not int or identity[1] < 0
                or not (context.get('after_story_id') or context.get('before_story') is True)):
            raise ValueError('Unproven capture context')
        if (sample.get('status') != 'written' or type(sample.get('sequence')) is not int
                or sample['sequence'] < 1 or type(sample.get('at')) not in (float, int)
                or not math.isfinite(sample['at']) or not 0 <= sample['at'] <= 86400):
            raise ValueError('Invalid capture')
        if self.previous and (identity != self.identity
                or sample['sequence'] <= self.previous['sample']['sequence']
                or sample['at'] < self.previous['sample']['at']):
            raise ValueError('Capture order or timeline changed')
        self.identity = identity
        ready = []
        if self.previous and self.previous.get('suppressed'):
            self.suppressed += 1
        if self.previous and self.previous['candidate'] and self.last_source != self.previous['sample']['sequence']:
            ready.append(self._emit(self.previous['sample']))
        hint = sample.get('selection_hint') or {}
        changed = pixel_key is None or pixel_key != self.last_pixel
        candidate = (self.last_at is None or hint.get('protected') is True
                     or hint.get('completed') is True or changed and (
                         hint.get('smooth') is not True or sample['at']-self.last_at >= self.spacing))
        was_tracking = self.loop_start is not None and not self.loop_abandoned
        repeated = self._repeat(sample, pixel_key)
        if was_tracking and self.loop_abandoned:
            candidate = True  # Deliver the first deviation, even between spaced samples.
        elif not self.loop_abandoned:
            candidate |= changed  # Each first-cycle phase must actually be presented.
        suppressed = candidate and repeated and not hint.get('completed')
        self.previous = dict(sample=sample, candidate=candidate and not suppressed, suppressed=suppressed)
        self.last_pixel = pixel_key
        if self.last_at is None:
            ready.append(self._emit(sample))
        return ready

    def finish(self, *, observed_seconds, boundary, cycles=None, losses=0):
        if self.closed or self.previous is None:
            raise ValueError('No open captured segment')
        sample = self.previous['sample']
        if not math.isfinite(observed_seconds) or not sample['at'] <= observed_seconds <= 86400:
            raise ValueError('Invalid observed duration')
        self.closed = True
        return self._emit(sample, closed=True, observed=observed_seconds,
                          boundary=boundary, cycles=cycles, losses=losses)


def incremental_event(entry, read_image, started_at):
    """Reuse recorded-context validation; supply the open/closed wire annotation."""
    sample, motion = entry['sample'], entry['motion']
    selection = dict(kind=motion['kind'], observed_seconds=motion['observed_seconds'],
        loop=None, deferred=[], frames=[dict(sequence=sample['sequence'], file=sample['file'],
            at=sample['at'], reasons=['last_observed'] if motion['closed'] else [])])
    events = recorded_events(selection, dict(samples=[sample], started_at=started_at),
                             read_image, segment=motion['segment'])
    events[0]['visual']['motion'] = motion
    return events[0]
