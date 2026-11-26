"""Replay output is visible without becoming a new playthrough or an ending."""
from types import SimpleNamespace as NS

import pytest

from vnflight.bridge import GameState
from test_shim_startup_context import context_env
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('kind', ['narration', 'dialogue', 'choice_request', 'input_request'])
@pytest.mark.parametrize('rollback', [False, True])
def test_gallery_replay_returns_to_title_without_ending_reservation(kind, rollback):
    ns, _, now, screens, _, engine, runtime = context_env()
    game = GameState()
    sent = []

    def publish(event):
        event = ns['_vnf_stamp_startup_event'](event)
        sent.append(event)
        game.push_event(event)

    ns['_vnf_client'] = NS(push_event=publish, push_event_sync=publish)
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_time_module=NS(time=lambda: now[0]))
    ns = load_shim_functions('_vnf_start_callback', namespace=ns)
    # This is call_replay's lifecycle: clean store, set _in_replay, execute
    # _start_replay (which shares start_callbacks), then restore the old store.
    engine.store._in_replay = 'memory'
    ns['_vnf_start_callback']()
    assert not sent
    ns['_vnf_detect_context']()
    event = ns['_vnf_stamp_startup_event'](dict(type=kind, text='A memory',
        id='memory-request', choices=['Continue']))
    ns['_vnf_note_gameplay_event'](event)
    if kind.endswith('_request'):
        game.set_pending_request(event)
        assert game.pending_request['text'] == 'A memory'
    else:
        game.push_event(event)
        assert any(row.get('text') == 'A memory' for row in game.get_transcript())
    if rollback:
        publish(dict(type='game_resumed', reason='rollback'))
    assert not runtime._vnf_gameplay_seen and not game._gameplay_seen
    engine.store._in_replay = None
    engine.store.main_menu = True
    screens['main_menu'] = object()
    now[0] += 1
    ns['_vnf_detect_context']()
    assert not game._title_hold and game.status != 'ended'
    assert not any(row.get('type') in ('ending', 'left_to_title') for row in game.get_transcript())
    assert not any(row['type'] in ('ending', 'left_to_title') for row in sent)


def test_replay_cannot_overwrite_live_progress_or_erase_real_playthrough_evidence():
    game = GameState()
    game.push_event(dict(type='context', context='in_game'))
    game.push_event(dict(type='narration', text='The actual run'))
    game.push_event(dict(type='game_state', stats={'hp': 7}))
    expected = dict(game._live_progress)
    for event in [
        dict(type='game_started'), dict(type='context', context='in_game'),
        dict(type='game_state', stats={'hp': 100}),
        dict(type='stats_update', stats={'hp': 100}),
        dict(type='progress_change', game_terminal=True),
        dict(type='game_resumed', reason='rollback'),
        dict(type='context', context='main_menu'),
    ]:
        game.push_event(dict(event, replay=True))
        assert game._gameplay_seen
        assert game._live_progress == expected
        assert not game._title_hold and game.status != 'ended'
    # Leaving the real playthrough for the title still holds its final values.
    game.push_event(dict(type='left_to_title'))
    assert game._title_hold and game._live_progress == expected


@pytest.mark.parametrize('kind', ['narration', 'input_request', 'game_resumed', 'context', 'game_state'])
def test_replay_provenance_is_stamped_before_delivery_and_outlives_context(kind):
    ns, _, _, _, _, engine, runtime = context_env()
    engine.store._in_replay = 'memory'
    original = dict(type=kind, text='Visible replay content')
    queued = ns['_vnf_stamp_startup_event'](original)
    engine.store._in_replay = None
    ns['_vnf_note_gameplay_event'](queued)
    assert queued == dict(original, replay=True)
    assert 'replay' not in original and not runtime._vnf_gameplay_seen


def test_replay_snapshot_names_scope_and_start_callback_preserves_parent_history():
    ns, _, _, _, _, engine, runtime = context_env()
    engine.store._in_replay = 'memory'
    runtime._vnf_gameplay_seen = True
    ns = load_shim_functions('_vnf_start_callback', namespace=ns)
    previous = [('story_chapter', 1)]
    ns['_vnf_label_history'] = previous
    ns['_vnf_start_callback']()
    assert ns['_vnf_label_history'] is previous and runtime._vnf_gameplay_seen
    snapshot = ns['_vnf_detect_context'](snapshot_only=True)
    assert snapshot['replay'] is True


@pytest.mark.parametrize('already_reached', (False, True))
def test_replay_progress_tick_cannot_consume_or_rearm_a_live_ending(already_reached):
    ns, _, _, _, _, engine, _ = context_env()
    ns = load_shim_functions('_vnf_add_progress_node', '_vnf_periodic_progress_check', '_vnf_check_progress_nodes',
        '_vnf_resolve_graph_state', namespace=ns)
    game, events, checks = GameState(), [], []
    reached = [already_reached]
    ns.update(_vnf_progress_graph={}, _vnf_progress_emitted=set(), _vnf_progress_unknown=set(),
        _vnf_ending_edges_open=set(), _vnf_in_engine_startup=lambda: False,
        _vnf_current_progress_node=None, _vnf_label_history=())
    def check():
        checks.append(reached[0])
        return reached[0]
    def publish(event):
        event = ns['_vnf_stamp_startup_event'](event)
        events.append(event)
        game.push_event(event)
    ns['_vnf_client'] = NS(push_event=publish)
    ns['_vnf_add_progress_node']('owned-ending', check=check,
        terminal=True, game_terminal=True, label_trigger=False)
    tick = ns['_vnf_periodic_progress_check']
    tick()
    initial_checks, initial_events = list(checks), list(events)
    emitted = ns['_vnf_progress_emitted']
    before = set(emitted)
    # SDK replay saves/restores the store mapping, retaining this native set.
    # Neither a true nor a false replay sample may change the live edge.
    engine.store._in_replay = 'memory'
    reached[0] = not already_reached
    tick()
    assert ns['_vnf_progress_emitted'] is emitted and emitted == before
    assert checks == initial_checks and events == initial_events
    engine.store._in_replay = None
    reached[0] = True
    tick()
    progress = [e for e in events if e['type'] == 'progress_change']
    assert len(progress) == 1 and progress[0]['to'] == 'owned-ending'
    assert [e['type'] for e in events].count('ending') == 1
    for _ in range(3):
        tick()
    assert len(events) == 2  # one progress_change, one ending
