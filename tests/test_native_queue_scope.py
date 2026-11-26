"""Queued native work belongs to the context and timeline that admitted it."""
import pytest

from test_nativeop_back_traces import admit, pipeline as back_pipeline
from test_nativeop_click_traces import queue_click
from test_nativeop_lifecycle_traces import bind
from test_rewind_load_safety import rewind_pipeline


@pytest.mark.parametrize('change', ['context', 'timeline'])
def test_back_cannot_execute_after_its_owner_changes(change):
    ns, events, cache, _, _, _, _, calls = back_pipeline()
    admit(ns)
    if change == 'context':
        child = object()
        ns['renpy'].game.context = lambda: child
    else:
        ns['_vnf_runtime'].timeline_serial += 1
    ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert len(events) == 1 and events[0]['nonce'] == 'back-1'
    assert events[0]['success'] is False
    assert events[0]['execution_applied'] is False
    assert cache['back-1'] == events[0]
    assert ns['_vnf_runtime']._vnf_back_pending is None


@pytest.mark.parametrize('change', ['same', 'replaced', 'removed', 'discovery_error'])
def test_back_hides_only_the_panel_that_was_queued(change):
    ns, events, _, _, _, screens, _, calls = back_pipeline()
    screens['panel'] = object()
    action = lambda: None
    ns['_vnf_queue_back_action'](action, {'nonce': 'hide'}, target='panel')
    if change == 'replaced':
        screens['panel'] = object()
    elif change == 'removed':
        screens.pop('panel')
    elif change == 'discovery_error':
        def broken(*args, **kwargs):
            raise ValueError('owned discovery failure')
        ns['renpy'].exports.get_screen = broken
    ns['_vnf_execute_native_action_once']()
    assert calls == ([action] if change == 'same' else [])
    if change != 'same':
        assert len(events) == 1 and events[0]['success'] is False
        assert events[0]['execution_applied'] is False


@pytest.mark.parametrize('field', ['modal', 'called_screen', 'overlay', 'game_menu',
                                  'error_screen', 'confirmation_screen'])
def test_back_rechecks_permission_if_a_new_owner_appears_in_the_same_context(field):
    ns, events, _, _, _, _, _, calls = back_pipeline()
    owner = {}
    ns['_vnf_interaction_owner'] = lambda: dict(owner)
    admit(ns)
    owner[field] = 'new-owner'
    ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert len(events) == 1 and events[0]['success'] is False
    assert events[0]['execution_applied'] is False


@pytest.mark.parametrize('kind', ['click', 'back', 'rewind', 'advance', 'replay'])
def test_full_restart_cancels_unexecuted_actions_before_calling_the_engine(kind):
    if kind == 'back':
        ns, events, cache, _, _, _, _, calls = back_pipeline()
        admit(ns)
        nonce = 'back-1'
    else:
        ns, events, calls, cache, _ = rewind_pipeline()
        nonce = 'queued-' + kind
        if kind == 'click':
            queue_click(ns, lambda: None, nonce=nonce)
        else:
            assert ns['_vnf_cmd_' + kind](kind, {'nonce': nonce}) is None
    runtime = ns['_vnf_runtime']
    observed = []
    marker = object()
    def original(*args, **kwargs):
        observed.append((runtime._vnf_native_action_queue, list(events)))
        return marker
    ns['_vnf_orig_full_restart'] = original
    bind(ns, '_vnf_diag_full_restart')
    assert ns['_vnf_diag_full_restart']() is marker
    assert observed[0][0] is None
    assert len(observed[0][1]) == 1
    ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert len(events) == 1 and events[0]['nonce'] == nonce
    assert events[0]['success'] is False
    assert cache[nonce] == events[0]


def test_restart_preserves_the_action_that_is_already_executing():
    ns, events, calls, cache, _ = rewind_pipeline()
    class Restart(Exception):
        pass
    ns['_VNF_CONTROL_EXCEPTIONS'] = (Restart,)
    def original():
        raise Restart()
    ns['_vnf_orig_full_restart'] = original
    bind(ns, '_vnf_diag_full_restart')
    def action():
        ns['_vnf_diag_full_restart']()
    assert ns['_vnf_queue_native_command']('owned', {'nonce': 'running'}, action) is None
    with pytest.raises(Restart):
        ns['_vnf_execute_native_action_once']()
    assert calls == [action]
    assert len(events) == 1 and events[0]['nonce'] == 'running'
    assert 'Queued command was cancelled' not in str(events[0])


def test_restart_does_not_swallow_the_engine_error_after_observer_failure():
    ns, events, calls, cache, _ = rewind_pipeline()
    assert ns['_vnf_queue_native_command']('owned', {'nonce': 'queued'}, lambda: None) is None
    def original():
        assert ns['_vnf_runtime']._vnf_native_action_queue is None
        raise ValueError('native restart error')
    ns['_vnf_orig_full_restart'] = original
    bind(ns, '_vnf_diag_full_restart')
    def broken_observer(reason):
        raise ValueError('owned observer failure')
    ns['_vnf_cancel_button_observation'] = broken_observer
    with pytest.raises(ValueError, match='native restart error'):
        ns['_vnf_diag_full_restart']()
    assert calls == []
    assert len(events) == 1 and events[0]['success'] is False
