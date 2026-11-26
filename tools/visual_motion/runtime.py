"""Passive SDK ATL observations. Python 2 compatible; no compile/visit/execute calls.

Only known compiled SDK statement types and scalar execution state are inspected.
No source, expression, child asset, context or future frame is serialized.
"""
import math


def number(value):
    if type(value) not in (int, float):
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    return value


def schedule(transform, sdk):
    block = getattr(transform, 'block', None)
    if type(block) is not sdk['Block']:
        return dict(kind='unknown', reason='not_compiled_block')
    statements = getattr(block, 'statements', None)
    if not isinstance(statements, (list, tuple)) or len(statements) > 64:
        return dict(kind='unknown', reason='statement_shape')
    rows, duration, children, repeated = [], 0.0, 0, False
    for index, statement in enumerate(statements):
        if type(statement) is sdk['Child']:
            # Do not inspect statement.child: it may be a future frame.
            children += 1
            rows.append(dict(kind='child', index=index))
            if getattr(statement, 'transition', None) is not None:
                return dict(kind='unknown', reason='child_transition')
        elif type(statement) is sdk['Interpolation']:
            seconds = number(getattr(statement, 'duration', None))
            if seconds is None or seconds < 0:
                return dict(kind='unknown', reason='duration')
            duration += seconds
            rows.append(dict(kind='timed', index=index, seconds=seconds))
        elif type(statement) is sdk['Repeat']:
            count = getattr(statement, 'repeats', None)
            if index != len(statements)-1 or (count is not None and
                    (type(count) is not int or count < 1)):
                return dict(kind='unknown', reason='repeat_shape')
            repeated = True
            rows.append(dict(kind='repeat', index=index, count=count))
        else:
            return dict(kind='unknown', reason='dynamic_or_nested_statement')
    return dict(kind='linear', steps=rows, scheduled_cycle_seconds=duration,
                child_steps=children, repeating=repeated)


class RuntimeTracker(object):
    def __init__(self, clock, sdk, max_objects=32, max_events=12000):
        self.clock, self.sdk = clock, sdk
        self.max_objects, self.max_events = max_objects, max_events
        self.started = clock()
        self.objects, self.children = [], []
        self.previous, self.latest = {}, {}
        self.events, self.schedules = [], {}
        self.pending_capture = False
        self.pending_completed = False
        self.truncated = False
        self.child_transition = 0
        self.loop_discontinuous = False

    def token(self, obj, collection):
        for i, prior in enumerate(collection):
            if obj is prior:
                return i+1
        if len(collection) >= self.max_objects*8:
            self.truncated = True
            return None
        collection.append(obj)  # Retain identity for this short observation only.
        return len(collection)

    def rendered(self, transform, predicting=False):
        if predicting:
            return
        if len(self.events) >= self.max_events:
            self.truncated = True
            return
        if not any(transform is x for x in self.objects) and len(self.objects) >= self.max_objects:
            self.truncated = True
            return
        token = self.token(transform, self.objects)
        if token not in self.schedules:
            self.schedules[token] = schedule(transform, self.sdk)
        raw = getattr(transform, 'raw_child', None)
        child = self.token(raw, self.children) if raw is not None else None
        state = getattr(transform, 'atl_state', None)
        row = dict(object=token, child=child, done=getattr(transform, 'done', False) is True)
        if isinstance(state, (tuple, list)) and len(state) == 6:
            for name, value in zip(('statement', 'statement_start', 'loop_start', 'repeats'), state[:4]):
                value = number(value)
                if value is not None:
                    row[name] = value
        properties = getattr(transform, 'state', None)
        for name in ('alpha', 'xoffset', 'yoffset', 'zoom', 'rotate'):
            value = number(getattr(properties, name, None))
            if value is not None:
                row[name] = value
        before = self.previous.get(token)
        if row == before:
            return
        self.previous[token] = dict(row)
        row.update(sequence=len(self.events)+1, at=self.clock()-self.started)
        if before is not None:
            row['child_changed'] = child != before.get('child')
            row['completed_now'] = row['done'] and not before.get('done')
            if 'repeats' in row and 'repeats' in before:
                row['scheduled_repeat_delta'] = row['repeats']-before['repeats']
        # A repeat counter jump is scheduling evidence, never proof of drawn cycles.
        if row.get('child_changed'):
            self.child_transition += 1
        if row.get('scheduled_repeat_delta', 0) not in (0, 1):
            self.loop_discontinuous = True
        self.pending_capture |= bool(self.schedules[token].get('child_steps') and
                                     (before is None or row.get('child_changed')))
        # Preserve the completed transform's actual draw even between sample
        # ticks. This is not proof the whole scene's animation has finished.
        self.pending_capture |= bool(row.get('completed_now'))
        self.pending_completed |= bool(row.get('completed_now'))
        self.events.append(row)
        self.latest[token] = row['sequence']

    def after_draw(self):
        force = self.pending_capture
        completed = self.pending_completed
        self.pending_capture = False
        self.pending_completed = False
        schedules = list(self.schedules.values())
        smooth = bool(schedules) and not self.truncated and all(
            s.get('kind') == 'linear' and not (s.get('repeating') and
                0 < s.get('scheduled_cycle_seconds', 0) < 1.0) for s in schedules)
        hint = dict(smooth=smooth, protected=force, completed=completed)
        if len(schedules) == 1 and not self.truncated and not self.loop_discontinuous:
            schedule = schedules[0]
            if (schedule.get('kind') == 'linear' and schedule.get('repeating')
                    and schedule.get('child_steps', 0) >= 2):
                row = next(iter(self.previous.values()))
                if row.get('child') is not None:
                    hint['loop'] = [schedule['child_steps'], self.child_transition, row['child']]
        return dict(events=sorted(self.latest.values()), request_capture=force,
                    selection_hint=hint)

    def report(self):
        return dict(started_at=self.started, schedules=self.schedules, events=self.events, truncated=self.truncated,
                    evidence='SDK render calls and scheduled state; visibility/occlusion not proven')
