"""Adapt an unbudgeted selection to the experimental screenshot event contract.

The caller supplies observed per-frame narration/timeline identity. Never infer
that identity from a filename, a rendered label, or the current scene at read time.
"""
import base64
import uuid


def recorded_events(selection, capture, read_image, *, segment=None):
    """Delivery from actual draw records. Capture-only legacy records refuse."""
    contexts = {sample['sequence']: sample.get('context', {})
                for sample in capture['samples']}
    selected = [contexts[frame['sequence']] for frame in selection['frames']]
    if not selected:
        return []
    instances = {context.get('shim_instance') for context in selected}
    if (len(instances) != 1 or not isinstance(selected[0].get('shim_instance'), str)
            or not selected[0]['shim_instance']):
        raise ValueError('Capture needs one recorded runtime')
    if any(context.get('input_masked') is not False for context in selected):
        raise ValueError('Capture needs an explicit unmasked observation')
    events = selected_events(selection, read_image, contexts=contexts,
        source='owned-motion', shim_instance=selected[0]['shim_instance'], segment=segment)
    if 'started_at' in capture:
        for event, frame in zip(events, selection['frames']):
            event['visual']['captured_at'] = capture['started_at'] + frame['at']
    return events


def selected_events(selection, read_image, *, contexts, source, shim_instance,
                    sequence_start=1, segment=None):
    if selection.get('deferred'):
        raise ValueError('Use an unbudgeted selection; reply delivery owns deferral')
    segment = segment or uuid.uuid4().hex
    frames = selection['frames']
    events = []
    for index, frame in enumerate(frames, 1):
        context = contexts[frame['sequence']]
        timeline = context.get('timeline_serial')
        if type(timeline) is not int or timeline < 0:
            raise ValueError('Capture needs its recorded timeline')
        anchor = context.get('after_story_id')
        if not (isinstance(anchor, str) and 0 < len(anchor) <= 128) and context.get('before_story') is not True:
            raise ValueError('Capture needs its recorded narration anchor')
        motion = dict(version=1, segment=segment, kind=selection['kind'],
                      frame=index, frames=len(frames), at=frame['at'],
                      observed_seconds=selection['observed_seconds'],
                      boundary=selection.get('boundary'),
                      last_observed='last_observed' in frame['reasons'],
                      transform_completed=any(r.startswith('transform_completed:') for r in frame['reasons']))
        if selection.get('loop'):
            motion['captured_cycles'] = selection['loop']['captured_cycles']
        visual = dict(sequence=sequence_start + index - 1, timeline_serial=timeline, motion=motion)
        visual.update(after_story_id=anchor) if anchor else visual.update(before_story=True)
        events.append(dict(type='screenshot', _source_id=source, _shim_instance=shim_instance,
                           image=base64.b64encode(read_image(frame['file'])).decode('ascii'), visual=visual))
    if len({e['visual']['timeline_serial'] for e in events}) > 1:
        raise ValueError('A motion segment cannot cross timelines')
    return events
