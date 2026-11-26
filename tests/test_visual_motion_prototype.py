"""Resource/lifecycle contracts of the opt-in capture-only prototype."""
import importlib.util
import json
from pathlib import Path
import threading

import pytest

spec = importlib.util.spec_from_file_location('motion_recorder',
    Path(__file__).resolve().parents[1] / 'tools/visual_motion/recorder.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def make(tmp_path, **kwargs):
    now = [0.0]
    recorder = module.MotionRecorder(str(tmp_path/'capture'), lambda: now[0], **kwargs)
    return recorder, now


def finish(recorder):
    recorder.finish('test_end')
    assert recorder.join()
    return json.loads((Path(recorder.directory)/'capture.json').read_text())


def test_off_does_no_capture_or_files(tmp_path):
    r, now = make(tmp_path, enabled=False)
    r.observe(1, 'a', lambda: pytest.fail('capture while off'))
    assert not Path(r.directory).exists()


def test_sampling_keeps_identical_frames_and_timing(tmp_path):
    r, now = make(tmp_path, fps=10)
    for at in (0, .02, .11, .14, .25):
        now[0] = at
        r.observe(1, 'story', lambda: b'png')
    data = finish(r)
    assert [x['at'] for x in data['samples']] == [0, .11, .25]
    assert all(x['status'] == 'written' for x in data['samples'])


def test_timeline_change_closes_before_new_frame(tmp_path):
    r, now = make(tmp_path)
    r.observe(1, 'old', lambda: b'png')
    now[0] = .2
    r.observe(2, 'loaded', lambda: pytest.fail('crossed timeline'))
    data = finish(r)
    assert data['ended_by'] == 'timeline_changed'
    assert len(data['samples']) == 1


def test_continuous_motion_stops_at_window(tmp_path):
    r, now = make(tmp_path, seconds=1)
    r.observe(1, 'loop', lambda: b'png')
    now[0] = 1
    r.observe(1, 'loop', lambda: pytest.fail('unbounded loop'))
    assert finish(r)['ended_by'] == 'observation_window'


def test_total_budget_is_a_stop_not_a_memory_overrun(tmp_path):
    r, now = make(tmp_path, total_bytes=5)
    r.observe(1, 'a', lambda: b'1234')
    now[0] = .2
    r.observe(1, 'b', lambda: b'1234')
    data = finish(r)
    assert data['ended_by'] == 'total_budget'
    assert data['written_bytes'] == 4
    assert data['samples'][1]['status'] == 'total_budget'


def test_queue_accounts_inflight_and_discloses_loss(tmp_path):
    r, now = make(tmp_path, queue_bytes=6, writer_delay=.1)
    for i in range(30):
        now[0] = i * .2
        r.observe(1, 'loop', lambda: b'1234')
    data = finish(r)
    assert data['peak_pending_bytes'] <= 6
    assert any(x['status'] in ('queue_evicted', 'queue_budget') for x in data['samples'])
    assert len(data['samples']) == 30


def test_capture_failure_does_not_escape_into_game(tmp_path):
    r, now = make(tmp_path)
    def broken():
        raise ValueError('owned fault')
    r.observe(1, 'a', broken)
    assert finish(r)['ended_by'] == 'capture_error'


def test_grab_is_on_observer_thread(tmp_path):
    r, now = make(tmp_path)
    threads = []
    def grab():
        threads.append(threading.current_thread())
        return b'png'
    r.observe(1, 'a', grab)
    finish(r)
    assert threads == [threading.current_thread()]


def test_capture_keeps_observed_context_not_later_mutation(tmp_path):
    r, now = make(tmp_path)
    context = dict(timeline_serial=1, shim_instance='owned', after_story_id='first', input_masked=False)
    r.observe(1, 'phase', lambda: b'png', context=context)
    context.update(after_story_id='later', timeline_serial=2, input_masked=True)
    saved = finish(r)['samples'][0]['context']
    assert saved == dict(timeline_serial=1, shim_instance='owned', after_story_id='first', input_masked=False)


@pytest.mark.parametrize('masked', [True, None])
def test_privacy_boundary_stops_before_readback(tmp_path, masked):
    r, now = make(tmp_path)
    context = dict(timeline_serial=1, shim_instance='owned', before_story=True, input_masked=False)
    r.observe(1, 'phase', lambda: b'png', context=context)
    now[0] = .2
    context['input_masked'] = masked
    r.observe(1, 'phase', lambda: pytest.fail('private pixels read'), context=context)
    data = finish(r)
    assert data['ended_by'] == 'privacy_boundary'
    assert len(data['samples']) == 1


@pytest.mark.parametrize('kwargs', [dict(fps=0), dict(seconds=float('nan')),
    dict(queue_bytes=0), dict(total_bytes=float('inf')), dict(writer_delay=-1)])
def test_invalid_limits_fail_at_setup(tmp_path, kwargs):
    with pytest.raises(ValueError):
        make(tmp_path, **kwargs)
