import importlib.util
import json
from pathlib import Path
import sys
import time

import pytest

from vnflight.visual_motion import motion_metadata, motion_caption
from vnflight.visual_history import VisualHistory
from test_visual_motion_delivery import motion_frame

TOOLS = Path(__file__).resolve().parents[1]/'tools'
sys.path.insert(0, str(TOOLS))
from visual_motion.incremental import IncrementalSelection, incremental_event
sys.path.pop(0)


def sample(n, at, *, smooth=True, protected=False, completed=False):
    return dict(sequence=n, at=at, status='written', file='frame-%04d.png' % n,
        context=dict(shim_instance='owned', timeline_serial=1, after_story_id='story', input_masked=False),
        selection_hint=dict(smooth=smooth, protected=protected, completed=completed))


def test_first_frame_is_immediate_and_has_no_invented_total():
    selector = IncrementalSelection()
    first, = selector.push(sample(1, 0), 'pixels')
    metadata = motion_metadata(first['motion'])
    assert metadata['closed'] is False and 'frames' not in metadata
    assert 'capture continuing' in motion_caption(metadata)
    assert 'observed' not in motion_caption(metadata)


def test_complete_segment_wire_cannot_omit_total_by_using_incremental_flag():
    event = motion_frame(1)['visual']['motion']
    event.pop('frames')
    event['closed'] = False
    assert motion_metadata(event) is None


def test_smooth_samples_keep_completion_and_final_actual_frame():
    selector = IncrementalSelection()
    entries = []
    for n in range(1, 22):
        entries.extend(selector.push(sample(n, (n-1)*.1, completed=n == 8), str(n)))
    entries.append(selector.finish(observed_seconds=2.1, boundary='observation_window'))
    sources = [e['sample']['sequence'] for e in entries]
    assert sources[0] == 1 and sources[-1] == 21 and 8 in sources
    assert len(sources) < 10 and sources == sorted(set(sources))
    final = motion_metadata(entries[-1]['motion'])
    assert final['closed'] and final['frames'] == len(entries)
    assert final['observed_seconds'] == 2.1 and final['last_observed']
    assert 'capture window ended' in motion_caption(final)


def test_unknown_small_changes_and_protected_short_frames_survive():
    for smooth in (False, True):
        selector = IncrementalSelection()
        entries = []
        for n in range(1, 5):
            entries.extend(selector.push(sample(n, n*.08, smooth=smooth, protected=smooth), str(n)))
        entries.append(selector.finish(observed_seconds=.4, boundary='fixture_boundary'))
        assert [e['sample']['sequence'] for e in entries] == [1, 2, 3, 4]


def test_identical_pixels_do_not_fill_replies_but_closure_keeps_endpoint():
    selector = IncrementalSelection()
    entries = []
    for n in range(1, 21):
        entries.extend(selector.push(sample(n, n*.1, smooth=False), 'same'))
    entries.append(selector.finish(observed_seconds=2.1, boundary='fixture_boundary', cycles=3))
    assert [e['sample']['sequence'] for e in entries] == [1, 20]
    assert '3 complete cycles observed' in motion_caption(motion_metadata(entries[-1]['motion']))


def test_single_frame_closure_explicitly_repeats_endpoint_without_fabricating_time():
    selector = IncrementalSelection()
    selector.push(sample(1, 0), 'same')
    closed = selector.finish(observed_seconds=.3, boundary='capture_error', losses=1)
    meta = motion_metadata(closed['motion'])
    assert meta['repeated_endpoint'] and meta['at'] == 0
    assert 'endpoint shown again' in motion_caption(meta)
    assert '1 captures unavailable' in motion_caption(meta)


@pytest.mark.parametrize('deviation', ['pixel', 'anchor', 'skipped_transition', 'capture_gap', 'unknown'])
def test_repeated_child_cycle_suppresses_only_matching_draws(deviation):
    selector = IncrementalSelection()
    entries = []
    for i in range(12):
        n = i + 1 + int(deviation == 'capture_gap' and i >= 7)
        draw = sample(n, i * .1, protected=True, completed=i == 5)
        child = i % 3
        draw['selection_hint']['loop'] = [3, i, child+1]
        pixel = str(child)
        if i == 7:
            if deviation == 'pixel':
                pixel += '-changed-mouth'
            elif deviation == 'anchor':
                draw['context']['after_story_id'] = 'new-line'
            elif deviation == 'skipped_transition':
                draw['selection_hint']['loop'][1] += 1
            elif deviation == 'unknown':
                del draw['selection_hint']['loop']
        entries.extend(selector.push(draw, pixel))
    entries.append(selector.finish(observed_seconds=1.2, boundary='observation_window'))
    assert [round(e['sample']['at']*10) for e in entries] == [0, 1, 2, 5, 7, 8, 9, 10, 11]
    closing = motion_metadata(entries[-1]['motion'])
    assert closing['suppressed_repeats'] == 3
    assert 'captured_cycles' not in closing


@pytest.mark.parametrize('change', [dict(timeline_serial=2), dict(shim_instance='new'), dict(input_masked=True)])
def test_boundary_cannot_join_old_and_new_samples(change):
    selector = IncrementalSelection()
    selector.push(sample(1, 0), 'first')
    changed = sample(2, .1)
    changed['context'].update(change)
    with pytest.raises(ValueError):
        selector.push(changed, 'new')
    assert selector.ordinal == 1


@pytest.mark.parametrize('change', [dict(frames=99), dict(captured_cycles=3), dict(last_observed=True), dict(boundary='fixture_boundary')])
def test_open_wire_annotation_cannot_claim_final_evidence(change):
    selector = IncrementalSelection()
    first, = selector.push(sample(1, 0), 'first')
    assert motion_metadata(dict(first['motion'], **change)) is None


def test_open_and_closed_motion_keep_chronological_budget_deferral():
    selector, history = IncrementalSelection(), VisualHistory()
    first, = selector.push(sample(1, 0), 'first')
    selector.push(sample(2, .1), 'second')
    last = selector.finish(observed_seconds=.2, boundary='fixture_boundary')
    for n, entry in enumerate((first, last), 1):
        event = motion_frame(n)
        event['visual']['motion'] = entry['motion']
        history.append(event)
    page = history.snapshot(automatic=True, limit=1, eligibility=dict(anchors=[], consumed=[], current_view=''))
    assert page['visual_frames'][0]['motion']['closed'] is False
    assert page['deferred_frames'] == 1
    end = history.snapshot(after=page['next_cursor'], automatic=True, limit=1,
                          eligibility=dict(anchors=[], consumed=[], current_view=''))
    assert end['visual_frames'][0]['motion']['last_observed']


def test_worker_publishes_immutable_progress_before_recorder_closes(tmp_path):
    spec = importlib.util.spec_from_file_location('owned_recorder', TOOLS/'visual_motion/recorder.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    now = [0.0]
    recorder = module.MotionRecorder(str(tmp_path/'capture'), lambda: now[0], stream=True)
    context = sample(1, 0)['context']
    recorder.observe(1, 'owned', lambda: b'owned pixels', context=context,
                     selection_hint=dict(smooth=False))
    progress = tmp_path/'capture/progress.jsonl'
    deadline = time.monotonic()+3
    row = None
    try:
        while time.monotonic() < deadline:
            if progress.exists():
                data = progress.read_bytes()
                if data.endswith(b'\n'):
                    row = json.loads(data)
                    break
            time.sleep(.01)
        assert row and not recorder.closed and not (tmp_path/'capture/capture.json').exists()
        assert (tmp_path/'capture'/row['sample']['file']).read_bytes() == b'owned pixels'
        assert row['sample']['context'] == context
    finally:
        recorder.finish('test_end')
        assert recorder.join()
