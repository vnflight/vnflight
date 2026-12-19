"""Installed engine entries preserve game exceptions and first-story policy."""
import ast
from collections import OrderedDict
import json
from pathlib import Path
import time
from types import SimpleNamespace as N

import pytest

from native_input_submission_helpers import execute_sdk
from native_screen_context import install_native_screen_context
from test_modal_reachability import controls, engine
from test_shim_startup_context import context_env
from test_shim_static import exec_shim_nodes, parse_shim_python, shim_nodes

FIXTURES = Path(__file__).parent / 'fixtures'
SDK = json.loads((FIXTURES / 'engine_periodic_story_entry.json').read_text(encoding='utf-8'))
DISPATCH = json.loads((FIXTURES / 'engine_input_screen_dispatch.json').read_text(encoding='utf-8'))


def installed_pump(version, entry, error_kind='success'):
    e = engine()
    ns, effects, logs = e.ns, [], []
    screen = e.add('_exception' if entry == 'error_screen_action_pump' else 'owned_modal',
                   modal=True, label='Fault')
    sdk = {}
    execute_sdk(SDK[version]['jump_exception'], sdk)
    ns['_VNF_CONTROL_EXCEPTIONS'] = (sdk['JumpException'],)
    error = (ValueError('owned game action failed') if error_kind == 'ordinary' else
             sdk['JumpException']('owned_label') if error_kind == 'control' else None)
    install_native_screen_context(ns, version=version)
    behavior = {}
    execute_sdk(DISPATCH[version]['run'], behavior)
    ns['renpy'].run = behavior['run']

    def action():
        assert ns['renpy'].current_screen() is screen
        effects.append('entered')
        if error is not None:
            raise error

    screen.child.action = action
    iid = next(iid for label, iid in controls(e.publish()) if label == 'Fault')
    ns['_vnf_cmd_act']('act', {'id': iid, 'nonce': 'owned-pump'})
    assert ns['_vnf_runtime']._vnf_native_action_queue is action
    ns.update(_vnf_log=logs.append, _vnf_time_module=time, _vnf_pending_command_box=[None])
    ns['renpy'].config.periodic_callbacks = []
    exec_shim_nodes(shim_nodes('_vnf_engine_entry', '_vnf_guard_hook', '_vnf_observer_hook',
        '_vnf_install_hook', '_register_periodic', '_vnf_clock',
        '_vnf_missing_poller_observation_pump', '_vnf_poller_timers_live',
        '_vnf_error_screen_action_pump'), ns)
    ns['_vnf_error_screen_visible'][0] = entry == 'error_screen_action_pump'
    if entry == 'direct':
        callback = ns['_vnf_execute_native_action_once']
    else:
        pump = '_vnf_' + entry
        registration = next(node for node in parse_shim_python().body
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
            and getattr(node.value.func, 'id', None) == '_register_periodic'
            and node.value.args and getattr(node.value.args[0], 'id', None) == pump)
        exec(compile(ast.Module(body=[registration], type_ignores=[]), '<actual registration>', 'exec'), ns)
        assert len(ns['renpy'].config.periodic_callbacks) == 1
        callback = lambda: execute_sdk(SDK[version]['periodic_dispatch'], {'renpy': ns['renpy']})
    return N(e=e, ns=ns, action=action, error=error, effects=effects, logs=logs, callback=callback)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('entry', ('direct', 'missing_poller_observation_pump', 'error_screen_action_pump'))
@pytest.mark.parametrize('kind', ('success', 'ordinary', 'control'))
def test_installed_periodic_native_action_preserves_sdk_exception_and_receipt(version, entry, kind):
    p = installed_pump(version, entry, kind)
    if p.error is None:
        p.callback()
    else:
        with pytest.raises(type(p.error)) as raised:
            p.callback()
        assert raised.value is p.error
    receipts = [event for event in p.e.p.events if event.get('nonce') == 'owned-pump'
                and event.get('execution_pending') is False]
    assert p.effects == ['entered'] and len(receipts) == 1
    assert receipts[0]['success'] is (kind != 'ordinary')
    assert p.ns['_vnf_runtime']._vnf_native_action_queue is None
    assert p.ns['renpy'].display.screen.current_screen_stack == []
    assert not any('Engine observer' in line for line in p.logs)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('phase', ('focus', 'scrape'))
def test_missing_poller_contains_only_observation_faults(version, phase):
    p = installed_pump(version, 'missing_poller_observation_pump')
    def fault():
        raise ValueError('owned observation failed')
    p.ns['_vnf_focus_snapshot_is_current' if phase == 'focus' else '_vnf_scrape_visible_screens'] = fault
    p.callback()
    assert any('Engine observer' in line for line in p.logs)
    assert p.effects == ([] if phase == 'focus' else ['entered'])
    assert p.ns['_vnf_runtime']._vnf_native_action_queue is (p.action if phase == 'focus' else None)


def story_pipeline():
    ns, events, now, screens, context, renpy, runtime = context_env()
    exec_shim_nodes(shim_nodes('_vnf_enable_auto_advance', '_vnf_character_callback',
        '_vnf_publish_story_event', '_vnf_fire_event_hooks', '_prepare_event',
        '_dedup_event', '_remember_scene_text', 'push_event'), ns)
    player = ns['vnf_player']
    player.dialogue_dedup = False
    runtime.timeline_serial, runtime._vnf_auto_advance_active = 0, False
    runtime._vnf_last_shim_action_time = None
    runtime.display_say_payload = (None, 'First owned story line.')
    ns['_vnf_plain_text'] = lambda text, **kw: text
    preference_syncs = []
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: preference_syncs.append(kw)
    ns['_vnf_event_hooks'] = [ns['_vnf_note_gameplay_event']]
    Client = type('SourceExecutedClient', (), {name: ns[name] for name in
        ('_prepare_event', '_dedup_event', '_remember_scene_text', 'push_event')})
    client = Client()
    import threading
    ns["_vnf_threading_module"] = threading
    client._engine_thread = threading.current_thread()
    client._outbox_condition = threading.Condition()
    client._cfg, client._scene_texts, client._request_caption_texts = player, OrderedDict(), set()
    client._post_async = lambda path, event: events.append(dict(event))
    client.notify_game_ended = lambda **kw: events.append(dict(type='game_ended', **kw))
    ns['_vnf_client'] = client
    renpy.store.main_menu = True
    screens['main_menu'] = object()
    ns['_vnf_detect_context']()
    assert runtime._vnf_last_context == 'main_menu'
    return N(ns=ns, events=events, now=now, screens=screens, context=context,
             renpy=renpy, runtime=runtime, player=player, syncs=preference_syncs)


def sdk_begin(p, version):
    if 'callbacks_class' in SDK[version]:
        p.renpy.config = N(character_callback_compat=None)
        sdk = {'renpy': p.renpy}
        execute_sdk(SDK[version]['callbacks_class'], sdk)
        callback = sdk['Callbacks']([p.ns['_vnf_character_callback']], True, 'say', {}, None)
        namespace = dict(callback=callback)
    else:
        namespace = dict(callback=[p.ns['_vnf_character_callback']], interact=True, type='say', cb_args={})
    execute_sdk(SDK[version]['begin_callback'], namespace)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('event_first', (True, False), ids=('story-first', 'sample-first'))
@pytest.mark.parametrize('on_start', (True, False))
def test_first_sdk_story_event_preserves_auto_start_policy(version, event_first, on_start):
    p = story_pipeline()
    p.player.auto_advance_on_start = on_start
    p.renpy.store.main_menu = False
    p.screens.clear()
    p.now[0] += 1
    if not event_first:
        p.ns['_vnf_detect_context']()
    sdk_begin(p, version)
    assert any(event.get('type') == 'narration' for event in p.events)
    for _ in range(3):
        p.now[0] += 1
        p.ns['_vnf_detect_context']()
    assert p.runtime._vnf_last_context == 'in_game'
    assert p.player.auto_advance is on_start and p.runtime._vnf_auto_advance_active is on_start
    assert len(p.syncs) == int(on_start)  # Test replaces only preference I/O.


@pytest.mark.parametrize('boundary', ('startup-event', 'startup-engine', 'replay-event', 'replay-engine', 'main-menu'))
def test_non_gameplay_evidence_does_not_enable_start_policy(boundary):
    p = story_pipeline()
    p.player.auto_advance_on_start = True
    p.renpy.store.main_menu = boundary == 'main-menu'
    event = dict(type='narration', text='Owned non-story text')
    if boundary == 'startup-event':
        event['startup'] = True
    elif boundary == 'replay-event':
        event['replay'] = True
    elif boundary == 'startup-engine':
        p.ns['_vnf_in_engine_startup'] = lambda: True
    elif boundary == 'replay-engine':
        p.ns['_vnf_in_replay'] = lambda: True
    p.ns['_vnf_note_gameplay_event'](event)
    assert not p.player.auto_advance and not p.runtime._vnf_auto_advance_active
    assert not p.runtime._vnf_gameplay_seen and p.syncs == []
