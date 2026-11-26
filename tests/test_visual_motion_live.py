"""Captured context and owned fixture transport boundary checks."""
import importlib.util
from pathlib import Path

import pytest


def module(name):
    spec = importlib.util.spec_from_file_location(name,
        Path(__file__).resolve().parents[1]/'tools/visual_motion'/(name+'.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def selected():
    return dict(kind='sampled_motion', observed_seconds=1, deferred=[], loop=None,
        frames=[dict(sequence=1, file='owned.png', at=1, reasons=['last_observed'])])


def context():
    return dict(timeline_serial=1, shim_instance='owned', after_story_id='line', input_masked=False)


@pytest.mark.parametrize('change', [{}, {'input_masked':True}, {'input_masked':None}, {'shim_instance':None}])
def test_recorded_delivery_requires_proven_context(change):
    value = context() if change else {}
    value.update(change)
    with pytest.raises(ValueError):
        module('delivery').recorded_events(selected(), dict(samples=[dict(sequence=1, context=value)]),
            lambda _: pytest.fail('unsafe pixels read'))


def test_recorded_delivery_uses_original_story_id():
    events = module('delivery').recorded_events(selected(), dict(samples=[dict(sequence=1, context=context())]),
        lambda _: b'png')
    assert events[0]['visual']['after_story_id'] == 'line'
    assert events[0]['_shim_instance'] == 'owned'


@pytest.mark.parametrize('change', [dict(timeline_serial=2), dict(shim_instance='restarted'), dict(input_masked=True)])
def test_publisher_does_not_send_across_load_restart_or_privacy_boundary(tmp_path, change):
    events = module('delivery').recorded_events(selected(), dict(samples=[dict(sequence=1, context=context())]),
        lambda _: b'png')
    publisher = module('publisher').FixturePublisher(str(tmp_path), lambda _: pytest.fail('stale frame sent'))
    publisher.observe(dict(context(), **change))
    assert publisher.publish(events[0]) == 'boundary_discarded'


def test_publisher_lets_real_transport_assign_source_sequence(tmp_path):
    event = module('delivery').recorded_events(selected(), dict(samples=[dict(sequence=1, context=context())]),
        lambda _: b'png')[0]
    sent = []
    publisher = module('publisher').FixturePublisher(str(tmp_path), lambda payload: sent.append(payload))
    publisher.observe(context())
    publisher.publish(event)
    assert '_shim_instance' not in sent[0] and '_source_id' not in sent[0]
    assert sent[0]['visual']['after_story_id'] == 'line'
