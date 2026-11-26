"""Small wire contract for selected motion captures, never engine introspection."""
import math
import re


def motion_metadata(value):
    """Reject an invalid optional annotation without rejecting its screenshot."""
    if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] not in (1, 2):
        return None
    if not isinstance(value.get('segment'), str) or not re.fullmatch(r'[0-9a-f]{32}', value['segment']):
        return None
    if value.get('kind') not in ('representative_loop', 'sampled_motion', 'preserved_changes'):
        return None
    incremental = value['version'] == 2
    if incremental and type(value.get('closed')) is not bool:
        return None
    closed = value['closed'] if incremental else True
    if any(type(value.get(k)) is not int or not 1 <= value[k] <= 1000000
           for k in (('frame', 'frames') if closed else ('frame',))):
        return None
    if closed and (value['frame'] > value['frames'] or incremental and value['frame'] != value['frames']):
        return None
    if not closed and any(k in value for k in ('frames', 'captured_cycles', 'boundary')):
        return None
    if any(type(value.get(k)) not in (int, float) or not math.isfinite(value[k])
           or not 0 <= value[k] <= 86400 for k in ('at', 'observed_seconds')):
        return None
    if value['at'] > value['observed_seconds']:
        return None
    result = {k: value[k] for k in ('version', 'segment', 'kind', 'frame', 'at', 'observed_seconds')}
    if closed:
        result['frames'] = value['frames']
    if incremental:
        result['closed'] = closed
        if not closed and (value.get('last_observed') or value.get('repeated_endpoint')):
            return None
        result['repeated_endpoint'] = value.get('repeated_endpoint') is True
    for k in ('transform_completed', 'last_observed'):
        result[k] = value.get(k) is True
    if value.get('boundary') in ('observation_window', 'fixture_boundary', 'timeline_changed',
                                 'total_budget', 'capture_error', 'privacy_boundary', 'writer_error'):
        result['boundary'] = value['boundary']
    cycles = value.get('captured_cycles')
    if type(cycles) is int and 1 <= cycles <= 1000000 and (result['kind'] == 'representative_loop' or incremental and closed):
        result['captured_cycles'] = cycles
    losses = value.get('capture_losses')
    repeats = value.get('suppressed_repeats')
    if incremental and closed and type(repeats) is int and 1 <= repeats <= 1000000:
        result['suppressed_repeats'] = repeats
    if incremental and closed and type(losses) is int and 0 <= losses <= 1000000:
        result['capture_losses'] = losses
    return result


def motion_caption(motion, *, earlier_narration=False):
    incremental = motion['version'] == 2
    label = ('Motion sample {} at {:.2f}s'.format(motion['frame'], motion['at'])
             if incremental else 'Motion sample {}/{} at {:.2f}s'.format(motion['frame'], motion['frames'], motion['at']))
    if incremental and not motion['closed']:
        label += '; capture continuing'
    if earlier_narration:
        label += '; recorded after narration from an earlier reply'
    if motion.get('transform_completed'):
        label += '; transform completion'
    if motion.get('last_observed'):
        label += '; last observed frame'
        label += {'observation_window': '; capture window ended',
                  'timeline_changed': '; timeline changed',
                  'total_budget': '; capture budget reached',
                  'capture_error': '; capture interrupted',
                  'writer_error': '; capture interrupted',
                  'privacy_boundary': '; capture stopped at input'}.get(motion.get('boundary'), '')
    if incremental and motion.get('repeated_endpoint'):
        label += '; endpoint shown again to close the segment'
    if (incremental and motion['closed']) or (not incremental and motion['frame'] == 1):
        label += '; {:.2f}s observed'.format(motion['observed_seconds'])
        if motion.get('captured_cycles'):
            label += ('; {} complete cycles observed' if incremental else
                      '; representative loop, {} complete cycles observed').format(motion['captured_cycles'])
    if motion.get('capture_losses'):
        label += '; {} captures unavailable'.format(motion['capture_losses'])
    if motion.get('suppressed_repeats'):
        label += '; {} repeated samples omitted'.format(motion['suppressed_repeats'])
    return '(' + label + ')'


def defer_reply_frames(page, retained):
    """Move a proposed cursor back before omitted frames, retaining delivered ids.

    Runs before the reader checkpoint is written, inside its presentation lane.
    Retention still bounds the underlying bridge history, not this ledger.
    """
    frames = page.get('visual_frames', [])
    omitted = {f['seq'] for f in frames if f['seq'] not in retained}
    if not omitted:
        return
    epoch, cursor = page['next_cursor'].split(':')
    cursor = min(int(cursor), min(omitted) - 1)
    page['next_cursor'] = epoch + ':' + str(cursor)
    # An omitted frame was not delivered: it must stay deliverable.
    # Frames the bridge's count sample skipped stay skipped behind the moved cursor.
    page['consumed_sequences'] = sorted(n for n in (
        set(page.get('consumed_sequences', [])) | set(page.get('_previous_consumed', []))
        | set(page.get('skipped_sequences', [])) | retained)
        if n > cursor and n not in omitted)
    # A still omitted here already won the bridge's count sample: it goes
    # first next time instead of being sampled again against newer captures.
    # Without a count sample (no deferred_sequences) the cursor suffices.
    if 'deferred_sequences' in page:
        page['deferred_sequences'] = sorted(n for n in (
            set(page['deferred_sequences']) | set(page.get('_previous_deferred', [])) | omitted)
            if n > cursor and n not in retained)
    page['has_more'] = True
    page['deferred_frames'] = page.get('deferred_frames', 0) + len(omitted)
    page['visual_frames'] = [f for f in frames if f['seq'] in retained]
