"""Runtime reads must never compile, execute, predict, or expose future assets."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS

from test_visual_motion_prototype import make, finish
from optional_tools import needs_tool

spec = importlib.util.spec_from_file_location('motion_runtime',
    Path(__file__).resolve().parents[1]/'tools/visual_motion/runtime.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


@needs_tool('run_visual_motion_native.py')
def test_coverage_uses_recorded_render_ids_and_excludes_overshot_window(tmp_path, monkeypatch):
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    from run_visual_motion_native import runtime_coverage
    trace = dict(started_at=0, truncated=False, schedules={'1': {'child_steps': 3}}, events=[
        dict(sequence=1, object=1, child=1, at=0),
        dict(sequence=2, object=1, child=2, at=.4, child_changed=True),
        dict(sequence=3, object=1, child=3, at=.48, child_changed=True),
        dict(sequence=4, object=1, child=1, at=.81, child_changed=True)])
    (tmp_path / 'runtime.json').write_text(json.dumps(trace))
    report = dict(started_at=0, observed_seconds=.85, window_seconds=.8, samples=[
        # Same clock tick as the later child change, but captured render 1.
        dict(sequence=1, at=.4, status='written', runtime=[1]),
        dict(sequence=2, at=.4, status='written', runtime=[2]),
        dict(sequence=3, at=.48, status='written', runtime=[3])])
    coverage = runtime_coverage(tmp_path, report)
    assert coverage['missed_intervals'] == 0
    assert [item['captured_sequences'] for item in coverage['child_intervals']] == [[1], [2], [3]]
    assert len(coverage['child_intervals']) == 3  # Render 4 is past the sample window.


class Block:
    def __init__(self, statements): self.statements = statements


class Child:
    transition = None
    @property
    def child(self): raise AssertionError('read a future frame')


class Interpolation:
    def __init__(self, seconds): self.duration = seconds


class Repeat:
    def __init__(self, count=None): self.repeats = count


SDK = dict(Block=Block, Child=Child, Interpolation=Interpolation, Repeat=Repeat)


class Transform:
    def __init__(self):
        self.block = Block([Child(),Interpolation(.4),Child(),Interpolation(.08),
                            Child(),Interpolation(.32),Repeat()])
        self.raw_child = object()
        self.atl_state = (1,0,0,0,[],None)
        self.done = False
        self.state = NS(alpha=1)
    def compile(self): raise AssertionError('compiled game code')
    def execute(self): raise AssertionError('executed game code')
    def visit(self): raise AssertionError('visited future children')
    @property
    def atl(self): raise AssertionError('read raw game source')
    @property
    def context(self): raise AssertionError('read game context')


def test_simple_schedule_reads_durations_not_frame_assets():
    s = runtime.schedule(Transform(), SDK)
    assert s['kind']=='linear' and s['child_steps']==3 and s['repeating']
    assert abs(s['scheduled_cycle_seconds']-.8)<.001


def test_uncompiled_is_unknown_without_compilation():
    t = Transform(); t.block = None
    assert runtime.schedule(t, SDK)['kind']=='unknown'


def test_custom_or_nested_statement_is_unknown():
    t = Transform(); t.block.statements.append(NS(callback=lambda: None))
    assert runtime.schedule(t, SDK)['kind']=='unknown'


def test_prediction_does_not_become_render_evidence():
    tracker = runtime.RuntimeTracker(lambda: 0, SDK)
    tracker.rendered(Transform(), predicting=True)
    assert not tracker.events and not tracker.schedules


def test_child_change_is_observed_but_skipped_cycles_not_fabricated():
    tracker = runtime.RuntimeTracker(lambda: 0, SDK)
    t = Transform(); tracker.rendered(t)
    assert tracker.after_draw()['request_capture']
    assert not tracker.after_draw()['request_capture']
    tracker.rendered(t)
    assert len(tracker.events)==1
    t.raw_child = object(); t.atl_state=(1,8,8,10,[],None)
    tracker.rendered(t)
    assert len(tracker.events)==2
    assert tracker.events[-1]['scheduled_repeat_delta']==10
    assert tracker.events[-1]['child_changed']


def test_runtime_capture_preserves_brief_draw_between_interval_samples(tmp_path):
    recorder, now = make(tmp_path, fps=5)
    recorder.observe(1,'a',lambda: b'red',runtime=[1])
    now[0]=.04
    recorder.observe(1,'a',lambda: b'green',runtime=[2],force=True)
    now[0]=.08
    recorder.observe(1,'a',lambda: b'blue',runtime=[3],force=True)
    data=finish(recorder)
    assert [s['runtime'] for s in data['samples']]==[[1],[2],[3]]
    assert [s['trigger'] for s in data['samples']]==['interval','runtime_change','runtime_change']


def test_tracker_bounds_are_explicit():
    tracker=runtime.RuntimeTracker(lambda:0,SDK,max_events=1)
    t=Transform(); tracker.rendered(t); t.raw_child=object(); tracker.rendered(t)
    assert tracker.report()['truncated'] and len(tracker.events)==1


def test_transform_completion_forces_sample_between_ticks(tmp_path):
    recorder, now = make(tmp_path, fps=5)
    tracker = runtime.RuntimeTracker(lambda: now[0], SDK)
    t = Transform()
    tracker.rendered(t)
    trace = tracker.after_draw()
    recorder.observe(1, 'moving', lambda: b'start', runtime=trace['events'], force=trace['request_capture'])
    now[0] = .04
    t.done = True
    tracker.rendered(t)
    trace = tracker.after_draw()
    assert trace['request_capture']
    assert tracker.events[-1]['completed_now']
    recorder.observe(1, 'settled', lambda: b'end', runtime=trace['events'], force=trace['request_capture'])
    assert not tracker.after_draw()['request_capture']
    tracker.rendered(t)
    assert not tracker.after_draw()['request_capture']
    report = finish(recorder)
    assert [s['at'] for s in report['samples']] == [0, .04]
    assert (Path(recorder.directory)/report['samples'][-1]['file']).read_bytes() == b'end'
