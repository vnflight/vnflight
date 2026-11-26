"""Selection evidence and budgets, with owned synthetic records only."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('motion_selection',
    Path(__file__).resolve().parents[1]/'tools/visual_motion/selection.py')
selection = importlib.util.module_from_spec(spec)
spec.loader.exec_module(selection)


def records(times, children=0, repeating=False, cycle=2):
    samples = [dict(sequence=i+1, at=t, timeline=1, status='written', bytes=10,
                    stored_bytes=10, file='frame-%04d.png' % (i+1), runtime=[i+1]) for i,t in enumerate(times)]
    events = [dict(sequence=i+1, object=1, at=t, child=(i%children+1 if children else 1),
                   child_changed=bool(children and i)) for i,t in enumerate(times)]
    report = dict(samples=samples, observed_seconds=times[-1] if times else 0,
                  window_seconds=10, ended_by='observation_window')
    trace = dict(events=events, schedules={'1':dict(kind='linear', child_steps=children,
                  repeating=repeating, scheduled_cycle_seconds=cycle)}, truncated=False)
    keys = {s['sequence']:str(e['child']) if children else str(s['sequence']) for s,e in zip(samples,events)}
    return report, trace, keys


def test_loop_represents_only_captured_full_cycles():
    r,t,k = records([i*.2 for i in range(7)], children=3, repeating=True, cycle=.6)
    result = selection.select_frames(r,t,k)
    assert result['kind']=='representative_loop'
    assert [f['sequence'] for f in result['frames']]==[1,2,3,7]
    assert result['loop']['captured_cycles']==1  # Opening child may be partial.
    assert result['loop']['representative_complete']
    assert result['scene_completion']=='not_established'


def test_loop_count_starts_at_an_observed_transition():
    r,t,k = records([i*.2 for i in range(8)], children=3, repeating=True, cycle=.6)
    assert selection.select_frames(r,t,k)['loop']['captured_cycles']==2


@pytest.mark.parametrize('disturbance', ['overlay','missing','counter_jump','other_transform','truncated'])
def test_loop_not_collapsed_when_evidence_is_incomplete_or_scene_changes(disturbance):
    r,t,k = records([i*.2 for i in range(7)], children=3, repeating=True, cycle=.6)
    if disturbance=='overlay': k[4]='same-sprite-new-overlay'
    if disturbance=='missing': r['samples'][2]['status']='queue_evicted'
    if disturbance=='counter_jump': t['events'][3]['scheduled_repeat_delta']=8
    if disturbance=='other_transform': t['schedules']['2']=dict(t['schedules']['1'])
    if disturbance=='truncated': t['truncated']=True
    assert selection.select_frames(r,t,k)['loop'] is None


def test_motion_retains_endpoint_between_spaced_samples_and_last_observation():
    r,t,k = records([0,.1,.5,.6,.9,1.0,1.2])
    t['events'][4]['completed_now']=True
    result=selection.select_frames(r,t,k)
    assert [f['sequence'] for f in result['frames']]==[1,3,5,6,7]
    assert 'transform_completed:1' in result['frames'][2]['reasons']
    assert result['boundary']=='observation_window'


def test_short_expression_changes_and_unknown_segments_are_not_time_thinned():
    r,t,k=records([0,.08,.16,.24], repeating=True, cycle=.16)
    assert len(selection.select_frames(r,t,k)['frames'])==4
    t['schedules']['1']['kind']='unknown'
    k[3]=k[2]  # Exact duplicate only.
    assert [f['sequence'] for f in selection.select_frames(r,t,k)['frames']]==[1,2,4]


def test_budget_prioritizes_endpoints_and_explicitly_defers_rest():
    r,t,k=records([0,.5,1])
    t['events'][-1]['completed_now']=True
    result=selection.select_frames(r,t,k,max_image_bytes=10)
    assert [f['sequence'] for f in result['frames']]==[3]
    assert [f['sequence'] for f in result['deferred']]==[1,2]
    assert result['selected_bytes']==10
    result=selection.select_frames(r,t,k,max_image_bytes=0)
    assert not result['frames'] and len(result['deferred'])==3


def test_missing_endpoint_is_disclosed_not_replaced_with_earlier_frame():
    r,t,k=records([0,.5,1])
    t['events'][-1]['completed_now']=True
    r['samples'][-1]['status']='queue_budget'
    result=selection.select_frames(r,t,k)
    assert result['missing']==[dict(reason='completion_frame_not_retained',event=3)]
    assert all('transform_completed:1' not in f['reasons'] for f in result['frames'])


def test_partial_loop_delivery_does_not_claim_complete_representative_cycle():
    r,t,k=records([i*.2 for i in range(7)], children=3, repeating=True, cycle=.6)
    result=selection.select_frames(r,t,k,max_image_bytes=20)
    assert not result['loop']['representative_complete']
    assert result['deferred']


def test_no_cross_timeline_selection_and_no_empty_frame_invention():
    r,t,k=records([0,.5])
    r['samples'][1]['timeline']=2
    with pytest.raises(ValueError, match='timelines'):
        selection.select_frames(r,t,k)
    r,t,k=records([])
    result=selection.select_frames(r,t,k)
    assert result['missing']==['no_retained_frames'] and not result['frames']
