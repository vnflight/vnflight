"""Timeline boundaries and check-based progress (ending events v3.1).

A load/rollback restores progress as a baseline; an engine start defers the
baseline to the first gameplay observation. A check still true across either
is not a newly reached node; a real False -> True edge afterwards is."""
import copy
from types import SimpleNamespace as NS

import pytest

from test_dialogue_timeline_dedup import dialogue_runtime
from test_shim_static import exec_shim_nodes, shim_nodes
from vnflight.bridge import GameState


@pytest.mark.parametrize('boundary', ['rollback', 'load', 'start'])
def test_a_check_still_true_across_a_timeline_boundary_is_a_baseline(tmp_path, boundary):
    runtime = dialogue_runtime()
    ns = runtime.ns
    exec_shim_nodes(shim_nodes('_vnf_add_progress_node', '_vnf_periodic_progress_check', '_vnf_check_progress_nodes',
                              '_vnf_resolve_graph_state', '_vnf_publish_adapter_ending',
                              '_vnf_baseline_progress_checks', '_vnf_defer_progress_baseline',
                              '_vnf_settle_unknown_progress_baseline'), ns)
    ns['_vnf_pref_sync_auto_advance'] = lambda: None
    reached = [True]
    ns['_vnf_progress_graph'] = {}
    ns['_vnf_progress_emitted'] = set()
    ns['_vnf_progress_unknown'] = set()
    ns['_vnf_ending_edges_open'] = set()
    ns['_vnf_current_progress_node'] = None
    ns['_vnf_label_history'] = []
    ns['_vnf_log'] = lambda *args: None
    ns['_vnf_in_engine_startup'] = lambda: False
    state = GameState(storage_dir=str(tmp_path))
    events = []

    def publish(event):
        event = copy.deepcopy(event)
        events.append(event)
        state.push_event(event)
    ns['_vnf_client'] = NS(push_event=publish, push_event_sync=publish,
                           cancel_request_retry=lambda *args: None)
    ns['_vnf_add_progress_node']('owned-ending', check=lambda: reached[0],
        terminal=True, game_terminal=True, label_trigger=False)
    try:
        state.push_event(dict(type='context', context='in_game'))
        tick = ns['_vnf_periodic_progress_check']
        tick()
        assert [e['type'] for e in events].count('ending') == 1
        runtime.transition(boundary)
        if boundary == 'rollback':
            ns['_vnf_observe_rollback_resume']()
        runtime.say(None, 'Owned restored line', interact=False)
        if boundary == 'start':
            ns['_vnf_settle_unknown_progress_baseline']()  # first gameplay observation
        event_type = 'game_started' if boundary == 'start' else 'game_resumed'
        assert any(e['type'] == event_type for e in events)
        for _ in range(3):
            tick()
        assert sum(e['type'] == 'progress_change' and not e.get('restored') for e in events) == 1
        assert [e['type'] for e in events].count('ending') == 1
        # A real false observation still rearms the ordinary edge.
        reached[0] = False
        tick()
        reached[0] = True
        tick()
        assert sum(e['type'] == 'progress_change' and not e.get('restored') for e in events) == 2
        assert [e['type'] for e in events].count('ending') == 2
    finally:
        state._durability.close(timeout=2)
        if state._durability._thread:
            state._durability._thread.join(timeout=2)
            assert not state._durability._thread.is_alive()


@pytest.mark.parametrize('boundary', ['rollback', 'load'])
@pytest.mark.parametrize('restored', ['ending', 'aged_history', 'chapter',
                                     'unknown', 'check_only', 'replay'])
def test_restored_label_fact_publishes_after_fresh_values(tmp_path, boundary, restored):
    runtime = dialogue_runtime()
    ns = runtime.ns
    exec_shim_nodes(shim_nodes('_vnf_add_progress_node', '_vnf_on_label',
                              '_vnf_publish_inventory_stats', '_vnf_inventory_delta',
                              '_vnf_stats_delta'), ns)
    ns.update(_vnf_progress_graph={}, _vnf_progress_emitted=set(),
              _vnf_current_progress_node=None, _vnf_label_history=(),
              _VNF_MAX_LABEL_HISTORY=2, _vnf_log=lambda *args: None)
    ns['vnf_player'].debug = False
    ns['_vnf_pref_sync_auto_advance'] = lambda: None
    ns['_vnf_runtime']._vnf_last_inventory = None
    ns['_vnf_runtime']._vnf_last_stats = None
    state = GameState(storage_dir=str(tmp_path))
    events, checks = [], []

    def publish(event):
        event = copy.deepcopy(event)
        events.append(event)
        state.push_event(event)

    def passive_check():
        checks.append(True)
        raise AssertionError('Restoring a label fact must not run a game check')

    ns['_vnf_client'] = NS(push_event=publish, push_event_sync=publish,
                           cancel_request_retry=lambda *args: None)
    ns['_vnf_add_progress_node']('owned-ending', check=passive_check,
                                 terminal=True, game_terminal=True)
    ns['_vnf_add_progress_node']('owned-chapter')
    try:
        state.push_event(dict(type='context', context='in_game'))
        ns['_vnf_publish_inventory_stats']([dict(name='old')], dict(score=1))
        ns['_vnf_on_label']('owned-ending')
        if restored == 'aged_history':
            # Bounded visit history may forget a still-authoritative node.
            for label in ('owned-line-a', 'owned-line-b', 'owned-line-c'):
                ns['_vnf_on_label'](label)
            assert all(name != 'owned-ending' for name, _ in ns['_vnf_label_history'])
        elif restored == 'chapter':
            ns['_vnf_current_progress_node'] = 'owned-chapter'
        elif restored == 'unknown':
            ns['_vnf_current_progress_node'] = 'unregistered'
        elif restored == 'check_only':
            ns['_vnf_progress_graph']['owned-ending']['label_trigger'] = False
        elif restored == 'replay':
            ns['_vnf_in_replay'] = lambda: True
        ns['_vnf_get_inventory_stats'] = lambda: ([dict(name='restored')], dict(score=9))
        events.clear()
        runtime.transition(boundary)
        if boundary == 'rollback':
            ns['_vnf_observe_rollback_resume']()
            ns['_vnf_observe_rollback_resume']()  # Same edge cannot republish twice.
        expected_progress = restored in ('ending', 'aged_history', 'chapter')
        progress = [event for event in events if event['type'] == 'progress_change']
        assert len(progress) == int(expected_progress)
        assert all(event.get('restored') is True for event in progress)
        assert not any(event['type'] == 'ending' for event in events)  # restored, not reached
        assert checks == []
        if expected_progress:
            kinds = [event['type'] for event in events]
            assert kinds.index('game_resumed') < kinds.index('inventory_update')
            assert kinds.index('inventory_update') < kinds.index('stats_update')
            assert kinds.index('stats_update') < kinds.index('progress_change')
            assert progress[0]['to'] == ns['_vnf_current_progress_node']
            assert progress[0]['from'] is None
            assert state._live_progress == dict(inventory=[dict(name='restored')], stats=dict(score=9))
            # The subsequent menu/default scrape must retain the restored
            # ending's values, not the abandoned timeline or default store.
            snapshot = dict(type='game_state', inventory=[], stats=dict(score=0))
            if boundary == 'load':
                resumed = next(event for event in events if event['type'] == 'game_resumed')
                state.push_event(dict(type='load_ready', restore_id=resumed['restore_id'],
                    screen_content=dict(texts=[], screens=['say'], buttons=[]),
                    game_state=snapshot, pending_request=None))
            else:
                state.push_event(snapshot)
            # A restored ending holds nothing (no title transition happened).
            served = state.get_state()['game_state']
            assert 'progress_frozen' not in served
            ns['_vnf_on_label'](ns['_vnf_current_progress_node'])
            assert sum(event['type'] == 'progress_change' for event in events) == 1
    finally:
        state._durability.close(timeout=2)
        if state._durability._thread:
            state._durability._thread.join(timeout=2)
            assert not state._durability._thread.is_alive()


def test_new_game_does_not_restore_the_previous_label_ending():
    runtime = dialogue_runtime()
    ns = runtime.ns
    exec_shim_nodes(shim_nodes('_vnf_add_progress_node', '_vnf_on_label'), ns)
    ns.update(_vnf_progress_graph={}, _vnf_current_progress_node=None,
              _vnf_label_history=(), _VNF_MAX_LABEL_HISTORY=2)
    ns['_vnf_add_progress_node']('owned-ending', terminal=True, game_terminal=True)
    ns['_vnf_on_label']('owned-ending')
    runtime.events.clear()
    runtime.transition('start')
    assert ns['_vnf_current_progress_node'] is None
    assert not any(event['type'] == 'progress_change' for event in runtime.events)


def test_label_node_stays_visited_after_leaving_the_capped_history():
    """A check-less node reached once stays visited for the run."""
    runtime = dialogue_runtime()
    ns = runtime.ns
    exec_shim_nodes(shim_nodes('_vnf_on_label', '_vnf_resolve_graph_state'), ns)
    ns.update(_vnf_progress_graph={}, _vnf_current_progress_node=None,
              _vnf_label_history=(), _vnf_visited_progress_nodes=(), _VNF_MAX_LABEL_HISTORY=2)
    # A graph as _vnf_add_progress_node stores it (registration is init-only).
    ns['_vnf_progress_graph'].update(chapter_2={'next': ['chapter_3']}, chapter_3={})
    ns['_vnf_on_label']('chapter_2')
    for label in ('walk', 'talk', 'rest'):
        ns['_vnf_on_label'](label)
    assert 'chapter_2' not in [name for name, _ in ns['_vnf_label_history']]
    assert 'chapter_2' in ns['_vnf_resolve_graph_state']()['nodes']['visited']
    runtime.transition('start')
    assert ns['_vnf_visited_progress_nodes'] == ()
