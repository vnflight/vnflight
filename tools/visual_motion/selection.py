"""Host-side selection of explicitly chosen motion segments, not a scene classifier.

Uses retained captures only. Pixel keys must hash decoded full-frame pixels, not
compressed PNG bytes. No engine access, future assets, or inferred missing frames.
"""
import math


def _loop(report, trace, frames, keys):
    schedules = trace.get('schedules', {})
    if trace.get('truncated') or len(schedules) != 1 or any(s['status'] != 'written' for s in report['samples']):
        return None
    token, schedule = next(iter(schedules.items()))
    count = schedule.get('child_steps', 0)
    if schedule.get('kind') != 'linear' or not schedule.get('repeating') or count < 2:
        return None
    events = [e for e in trace['events'] if str(e['object']) == str(token)]
    changes = [e for i,e in enumerate(events) if i == 0 or e.get('child_changed')]
    # A return to the first child closes an observed cycle. Do not derive a
    # count from elapsed time or from an engine scheduling counter.
    if len(changes) < count*2+1 or any(e.get('scheduled_repeat_delta', 0)>1 for e in events):
        return None
    pattern = [e['child'] for e in changes[:count]]
    if None in pattern or len(set(pattern)) != count:
        return None
    if any(e['child'] != pattern[i % count] for i,e in enumerate(changes)):
        return None
    by_id = {e['sequence']: e for e in events}
    intervals, child_keys = [], {}
    accounted = set()
    for i,event in enumerate(changes):
        end = changes[i+1]['sequence'] if i+1<len(changes) else float('inf')
        matching = [s for s in frames if any(event['sequence'] <= n < end and n in by_id for n in s.get('runtime', []))]
        # Ignore an uncaptured trailing render outside the sampling window;
        # it cannot close a complete observed cycle.
        if not matching:
            break
        hashes = {keys.get(s['sequence']) for s in matching}
        if None in hashes or len(hashes) != 1:
            return None
        key = next(iter(hashes))
        if event['child'] in child_keys and child_keys[event['child']] != key:
            return None  # Same sprite, independently changing scene/UI.
        child_keys[event['child']] = key
        intervals.append(matching[0])
        accounted.update(s['sequence'] for s in matching)
    if accounted != {s['sequence'] for s in frames} or len(intervals) < count*2+1:
        return None
    # The first render may already be midway through its child. Count cycles
    # from the first observed transition, never from that partial opening hold.
    first_transition = next((i for i, e in enumerate(changes[:len(intervals)])
                             if e.get('child_changed')), None)
    if first_transition is None:
        return None
    cycles = (len(intervals)-1-first_transition)//count
    return dict(representatives=[s['sequence'] for s in intervals[:count]],
                captured_cycles=cycles, scheduled_cycle_seconds=schedule.get('scheduled_cycle_seconds'),
                evidence='Captured child cycles between observed transitions with matching full-frame pixels; total runtime cycles unknown')


def select_frames(report, trace, pixel_keys, spacing_seconds=.5, max_image_bytes=None):
    """Return a chronological selection plus explicit deferred/missing evidence.

    max_image_bytes budgets encoded PNGs only, NOT an MCP/API request envelope.
    Deferred frames remain available to a later delivery; the outcome/text is not
    part of this function. Required endpoints get budget priority, not fake bytes.
    """
    if not math.isfinite(spacing_seconds) or spacing_seconds <= 0:
        raise ValueError('spacing_seconds must be positive and finite')
    if max_image_bytes is not None and (type(max_image_bytes) is not int or max_image_bytes < 0):
        raise ValueError('max_image_bytes must be a nonnegative integer or None')
    frames = sorted((s for s in report['samples'] if s['status']=='written'), key=lambda s:s['sequence'])
    if len({s.get('timeline') for s in frames}) > 1:
        raise ValueError('Motion segment crosses timelines')
    chosen, missing = {}, []
    def keep(frame, reason, priority):
        entry = chosen.setdefault(frame['sequence'], dict(sequence=frame['sequence'], at=frame['at'],
            file=frame['file'], bytes=frame.get('stored_bytes', frame['bytes']), reasons=[], priority=priority))
        entry['priority'] = min(priority, entry['priority'])
        if reason not in entry['reasons']:
            entry['reasons'].append(reason)
    if not frames:
        return dict(kind='empty', frames=[], deferred=[], missing=['no_retained_frames'], omitted=[], loop=None)
    keep(frames[0], 'start_observed', 1)
    keep(frames[-1], 'last_observed', 0)
    # Completion of each transform is kept, without asserting scene completion.
    for event in trace.get('events', []):
        if event.get('completed_now'):
            candidates = [s for s in frames if event['sequence'] in s.get('runtime', [])]
            if candidates:
                keep(candidates[0], 'transform_completed:%s' % event['object'], 0)
            else:
                missing.append(dict(reason='completion_frame_not_retained', event=event['sequence']))
    loop = _loop(report, trace, frames, pixel_keys)
    schedules = list(trace.get('schedules', {}).values())
    known = bool(schedules) and not trace.get('truncated') and all(s.get('kind')=='linear' for s in schedules)
    short = any(s.get('repeating') and 0 < s.get('scheduled_cycle_seconds', 0) < spacing_seconds*2 for s in schedules)
    if loop:
        kind = 'representative_loop'
        for s in frames:
            if s['sequence'] in loop['representatives']:
                keep(s, 'representative_cycle', 2)
    elif not known or short:
        kind = 'preserved_changes'
        # No tiny-pixel-difference threshold: mouth/eye changes remain visible.
        previous = None
        for s in frames:
            key = pixel_keys.get(s['sequence'])
            if key is None or key != previous:
                keep(s, 'visual_change' if key else 'unknown_pixels', 2)
            previous = key
    else:
        kind = 'sampled_motion'
        last = frames[0]['at']
        for s in frames[1:]:
            if s['at'] - last >= spacing_seconds:
                keep(s, 'spaced_sample', 3)
                last = s['at']
        # Discrete child changes are protected even inside smooth motion.
        for event in trace.get('events', []):
            if event.get('child_changed'):
                candidates = [s for s in frames if event['sequence'] in s.get('runtime', [])]
                if candidates:
                    keep(candidates[0], 'child_changed', 2)
                else:
                    missing.append(dict(reason='child_frame_not_retained', event=event['sequence']))
    selected, deferred, used = [], [], 0
    # Newest endpoint first for a constrained reply, then restore chronology.
    for entry in sorted(chosen.values(), key=lambda e:(e['priority'], -e['sequence'] if e['priority']==0 else e['sequence'])):
        if max_image_bytes is not None and used + entry['bytes'] > max_image_bytes:
            deferred.append(dict(entry, deferred_reason='image_byte_budget'))
        else:
            selected.append(entry)
            used += entry['bytes']
    selected.sort(key=lambda e:e['sequence'])
    deferred.sort(key=lambda e:e['sequence'])
    if loop:
        loop['representative_complete'] = set(loop['representatives']).issubset(s['sequence'] for s in selected)
    return dict(kind=kind, frames=selected, deferred=deferred, missing=missing,
                omitted=[s['sequence'] for s in frames if s['sequence'] not in chosen],
                loop=loop, selected_bytes=used, source_frames=len(frames),
                capture_losses=[s['sequence'] for s in report['samples'] if s['status']!='written'],
                observed_seconds=min(report['observed_seconds'], report['window_seconds']),
                boundary=report.get('ended_by'), scene_completion='not_established',
                scope='Experimental selection from a motion segment, not an agent delivery')
