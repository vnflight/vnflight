"""Observation failures cannot manufacture removals or change native commands."""
import ast
import copy
import traceback
from types import SimpleNamespace as NS

import pytest

from test_shim_static import (
    SHIM, exec_shim_nodes, function_node, load_shim_functions, parse_shim_python,
)
from vnflight.format import build_wait_data


def inventory_env():
    values = [[{'name': 'Sword'}], {'health': 20, 'nullable': 1}]
    events = []
    def sample():
        if isinstance(values[0], Exception):
            raise values[0]
        return tuple(values)
    ns = load_shim_functions(
        '_vnf_capture_inventory_stats', '_vnf_publish_inventory_stats',
        '_vnf_stats_delta', '_vnf_inventory_delta', '_vnf_periodic_inventory_update',
        '_vnf_cmd_get_stats', namespace={
            '_vnf_get_inventory_stats': sample, '_vnf_tb_module': traceback,
            '_vnf_client': NS(push_event=lambda event: events.append(copy.deepcopy(event))),
            '_vnf_last_inventory': None, '_vnf_last_stats': None,
            'vnf_player': NS(debug=False), '_vnf_time': NS(time=lambda: 1.0),
        })
    return ns, values, events


def test_hook_failure_preserves_baseline_without_removal_or_readdition():
    ns, values, events = inventory_env()
    tick = ns['_vnf_periodic_inventory_update']
    tick()
    assert len(events) == 2 and all(e['baseline'] for e in events)
    previous = copy.deepcopy(values)
    values[0] = ValueError('temporary adapter error')
    tick()
    assert len(events) == 2
    assert ns['_vnf_runtime']._vnf_last_inventory == previous[0]
    assert ns['_vnf_runtime']._vnf_last_stats == previous[1]
    failure = ns['_vnf_cmd_get_stats']('get_stats', {})
    assert failure['success'] is False and failure['reason'] == 'observation_unavailable'
    values[:] = previous
    tick()
    assert len(events) == 2
    values[1]['health'] = 17
    tick()
    assert len(events) == 3 and events[-1]['previous'] == {'health': 20}
    assert build_wait_data(events[2:])['status']['stats'] == [dict(stat='health', value=17, delta=-3)]
    # A successful empty sample really does remove state, unlike an exception.
    values[:] = [[], {}]
    tick()
    assert events[-2]['removed'] == [{'name': 'Sword'}]
    assert set(events[-1]['removed']) == {'health', 'nullable'}


def test_unavailable_sample_is_omitted_from_canonical_screen_state():
    from screen_snapshot_helpers import snapshot_pipeline
    pipeline = snapshot_pipeline()
    pipeline.ns['_vnf_capture_inventory_stats'] = lambda: (None, None)
    result = pipeline.scrape('owned', 'Visible story', button=True)
    states = [event for event in result['wire'] if event['type'] == 'game_state']
    assert states
    assert all('inventory' not in event and 'stats' not in event and '_stats_ts' not in event for event in states)
    assert result['state']['controls']


def test_public_state_retains_valid_progress_but_honours_observed_empty():
    from screen_snapshot_helpers import snapshot_pipeline
    from vnflight.format import build_state_data
    pipeline = snapshot_pipeline()
    pipeline.p.bridge.push_event(dict(type='context', context='in_game'))
    pipeline.say('Owned story begins.')
    values = [[dict(name='Sword')], dict(health=20)]
    pipeline.ns['_vnf_capture_inventory_stats'] = lambda: tuple(values)
    pipeline.scrape('owned', 'Baseline')
    baseline = build_state_data(pipeline.reader.state())
    assert baseline['inventory'] == ['Sword'] and baseline['stats'] == {'health': 20}
    # Include historic stats to prove a later valid empty sample cannot revive it.
    pipeline.p.bridge.push_event(dict(type='stats_update', stats={'health': 20}))
    values[:] = [None, None]
    pipeline.scrape('owned', 'Observation failed')
    failed = build_state_data(pipeline.reader.state())
    assert failed['inventory'] == ['Sword'] and failed['stats'] == {'health': 20}
    values[:] = [[], {}]
    pipeline.scrape('owned', 'Valid empty sample')
    empty = build_state_data(pipeline.reader.state())
    assert not empty.get('inventory') and not empty.get('stats')


@pytest.mark.parametrize('boundary', ['rollback', 'game_started', 'reset'])
def test_unavailable_progress_never_borrows_from_an_abandoned_timeline(boundary):
    from vnflight.bridge import GameState
    from vnflight.format import build_state_data
    game = GameState()
    game.push_event(dict(type='narration', text='Old story'))
    game.push_event(dict(type='game_state', inventory=[dict(name='Old sword')], stats={'health': 99}))
    game.push_event(dict(type='stats_update', stats={'health': 99}))
    if boundary == 'reset':
        game.reset()
    elif boundary == 'rollback':
        game.push_event(dict(type='game_resumed', reason='rollback'))
    else:
        game.push_event(dict(type='game_started'))
    game.push_event(dict(type='context', context='in_game'))
    game.push_event(dict(type='narration', text='New story'))
    game.push_event(dict(type='game_state', interactions=[]))
    result = build_state_data(game.get_state())
    assert not result.get('inventory') and not result.get('stats')
    # The first new sample cannot merge missing fields from the old snapshot.
    game.push_event(dict(type='game_state', stats={'health': 10}))
    result = build_state_data(game.get_state())
    assert result['stats'] == {'health': 10} and not result.get('inventory')


@pytest.mark.parametrize('source', ['request', 'periodic'])
def test_first_valid_sample_can_come_from_request_or_periodic_before_scrape(source):
    from vnflight.bridge import GameState
    from vnflight.format import build_state_data
    game = GameState()
    game.push_event(dict(type='narration', text='Current story'))
    sample = dict(stats={'health': 20}, inventory=[dict(name='Sword')])
    if source == 'request':
        game.set_pending_request(dict(sample, type='choice_request', id='menu', choices=['Continue']))
    else:
        game.push_event(dict(type='stats_update', stats=sample['stats']))
        game.push_event(dict(type='inventory_update', inventory=sample['inventory']))
    game.push_event(dict(type='game_state', interactions=[]))
    result = build_state_data(game.get_state())
    assert result['stats'] == sample['stats'] and result['inventory'] == ['Sword']


def test_new_ending_without_sample_does_not_freeze_previous_run_progress():
    from vnflight.bridge import GameState
    game = GameState()
    game.push_event(dict(type='narration', text='First run'))
    game.push_event(dict(type='game_state', stats={'health': 99}))
    game.push_event(dict(type='game_started'))
    game.push_event(dict(type='context', context='in_game'))
    game.push_event(dict(type='narration', text='Second run'))
    game.push_event(dict(type='game_state', interactions=[]))
    game.push_event(dict(type='progress_change', game_terminal=True))
    state = game.get_state()['game_state']
    assert state.get('stats') is None and not state.get('progress_frozen')
    game.push_event(dict(type='game_started'))
    game.push_event(dict(type='screen_content', screens=['main_menu'], main_menu=True))
    game.push_event(dict(type='game_state', interactions=[]))
    state = game.get_state()['game_state']
    assert state.get('stats') is None and not state.get('progress_frozen')


def test_adapter_defaults_are_frozen_after_adapters_and_restore_all_domains():
    events = []
    player = NS(scrape_screens=False, scrape_visible_list=None,
                screenshot_size=(640, 360), enabled=True, shim_token='never returned')
    ns = load_shim_functions('_vnf_snapshot_config_defaults', '_vnf_cmd_get_defaults',
        namespace={'vnf_player': player, '_vnf_client': NS(push_event=events.append)})
    player.scrape_screens = True  # An adapter at init -989.
    player.scrape_visible_list = ['navigation', 'owned_panel']
    source = SHIM.read_text(encoding='utf-8')
    assert source.index('init 999 python:') < source.index(
        '_vnf_config_defaults = _vnf_snapshot_config_defaults()')
    assignments = [node for node in parse_shim_python().body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == '_vnf_snapshot_config_defaults']
    assert len(assignments) == 1
    exec_shim_nodes(assignments, ns)
    player.scrape_screens = False
    player.scrape_visible_list.append('later_profile')
    player.screenshot_size = None
    ns['_vnf_cmd_get_defaults']('get_defaults', {})
    defaults = events[-1]['defaults']
    assert defaults['scrape_screens'] is True
    assert defaults['scrape_visible_list'] == ['navigation', 'owned_panel']
    assert defaults['screenshot_size'] == [640, 360]
    assert 'shim_token' not in defaults
    player.scrape_visible_list = None
    ns['_vnf_config_defaults'] = ns['_vnf_snapshot_config_defaults']()
    ns['_vnf_cmd_get_defaults']('get_defaults', {})
    assert events[-1]['defaults']['scrape_visible_list'] is None
    assert events[-1]['defaults']['screenshot_size'] is None


def test_last_say_pacing_is_runtime_state_cleared_at_timeline_boundary():
    ns = load_shim_functions('_vnf_reset_timeline_state',
        namespace={'_vnf_clear_active_request': lambda: None})
    runtime = ns['_vnf_runtime']
    runtime.last_say_text = 'Text from the old timeline'
    ns['_vnf_reset_timeline_state']('load')
    assert runtime.last_say_text is None
    tree = parse_shim_python()
    assert not any(isinstance(node, ast.Name) and node.id == '_vnf_last_what'
                   for node in ast.walk(tree))
    callback = function_node(tree, '_vnf_character_callback')
    assert any(isinstance(node, ast.Attribute) and node.attr == 'last_say_text'
               and isinstance(node.ctx, ast.Store) for node in ast.walk(callback))


@pytest.mark.parametrize('panel', ['save', 'load', 'preferences', 'about', 'help'])
def test_game_menu_does_not_advertise_rollback_the_executor_refuses(panel):
    page = NS(screen_name=(panel,))
    engine = NS(store=NS(main_menu=True),
        exports=NS(get_screen=lambda name: page if name in ('menu', panel) else None,
                   can_rollback=lambda: True),
        loadsave=NS(list_slots=lambda: []))
    ns = load_shim_functions('_vnf_detect_context', namespace={
        'renpy': engine, 'vnf_player': NS(enabled=True, debug=False),
        '_vnf_time': NS(time=lambda: 0)})
    result = ns['_vnf_detect_context'](snapshot_only=True)
    assert result['context'] == 'game_menu'
    assert result['available_commands'] == ['return', 'save', 'load', 'quit']
