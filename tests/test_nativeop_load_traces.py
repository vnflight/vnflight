"""Pinned protocol-5 Load events, through production command and capture hooks.

Load has no shim deadline: a client deadline leaves restoration pending. Back
is a UI dismissal, not rollback; it does not supersede restoration. These
limitations are baseline behaviour, not guarantees invented by the refactor.
"""
import types

import pytest

from test_nativeop_back_traces import pipeline, admit, failure
from test_shim_static import load_shim_functions


SCREEN = dict(type='screen_content', texts=['Full restored frame'], buttons=[], screens=['say'], main_menu=False)
GAME = dict(type='game_state', interactions=[], snapshot_texts=list(SCREEN['texts']))
RESUME = dict(type='game_resumed', reason='load', timestamp=0.0, restore_id='restore-1', command_nonce='load-1')
APPLIED = dict(type='command_result', command='load', nonce='load-1', success=True, slot='1-checkpoint',
               restore_id='restore-1', presentation_ready=False, execution_pending=False)
READY = dict(type='load_ready', restore_id='restore-1', command_nonce='load-1',
             screen_content=SCREEN, game_state=GAME, pending_request=None)


def load_pipeline():
    ns, events, cache, clock, focus, screens, accepted, calls = pipeline()
    ns['vnf_player'].auto_advance = False
    ns['vnf_player'].scrape_screens = True
    ns['_vnf_disable_auto_advance'] = lambda: None
    class Loaded(Exception):
        pass
    def native_load(slot):
        calls.append(('load', slot))
        ns['renpy'].game.log = object()
        raise Loaded()
    ns['renpy'].game.log = object()
    ns['renpy'].exports.load = native_load
    ns['renpy'].loadsave = types.SimpleNamespace(list_slots=lambda: ['1-checkpoint'])
    ns['renpy'].config = types.SimpleNamespace(name='Probe', version='1', layers=['master'], top_layers=[])
    scene_lists = types.SimpleNamespace(layers={'master': []},
        get_displayable_by_tag=lambda layer, tag: None)
    context = types.SimpleNamespace(scene_lists=scene_lists, current='saved', return_stack=[])
    ns['renpy'].game.context = lambda: context
    ns['renpy'].game.contexts = [context]
    ns.update(_vnf_uuid_module=types.SimpleNamespace(uuid4=lambda: 'restore-1'),
        _vnf_is_load_success_exception=lambda exc: isinstance(exc, Loaded),
        _vnf_clear_active_request=lambda: None, _vnf_autoskip=ns["_VNFAutoSkipState"](),
        _vnf_pending_vis_check=[None], _vnf_is_renpy6=False,
        _vnf_mouse=types.SimpleNamespace(sync=lambda: None),
        _vnf_commit_pending_menu_caption=lambda: None, _vnf_baseline_nvl_capture_state=lambda: None,
        _vnf_reset_overlay_instance_generations=lambda: None, _vnf_current_menu_context=[None],
        _vnf_last_scrape_text_pairs=[], _vnf_prompt_bodies_shown=[],
        _vnf_rollback_resume_seen=[False],
        _vnf_get_inventory_stats=lambda: ({}, {}), _vnf_label_history=[],
        _vnf_reset_nvl_capture_state=lambda: None, _vnf_nvl_prepublished_callbacks=[])
    ns['_vnf_client'].reset_bridge = lambda **kw: None
    ns.update(load_shim_functions('_vnf_cmd_load', '_vnf_new_restore', '_vnf_after_load_callback',
        '_vnf_restore_request', '_vnf_begin_restore_capture', '_vnf_finish_restore_capture',
        '_vnf_start_callback', namespace=ns))
    for name, fn in tuple(ns.items()):
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith('_vnf_'):
            ns[name] = types.FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)
    def begin(native=False):
        if not native:
            with pytest.raises(Loaded):
                ns['_vnf_cmd_load']('load', dict(slot='checkpoint', nonce='load-1'))
        ns['_vnf_after_load_callback']()
    return ns, events, clock, focus, accepted, calls, begin


def capture(ns):
    assert ns['_vnf_begin_restore_capture']()
    ns['_vnf_record_restore_screen'](dict(SCREEN, texts=['delta']), SCREEN['texts'])
    assert ns['_vnf_restore_event'](GAME) == dict(GAME, restored_snapshot=True)
    ns['_vnf_finish_restore_capture']()


@pytest.mark.parametrize('native', [False, True])
def test_load_application_then_full_frame(native):
    ns, events, _, _, _, calls, begin = load_pipeline()
    begin(native)
    prefix = [dict((k, v) for k, v in RESUME.items() if k != 'command_nonce')] if native else [APPLIED, RESUME]
    assert events == prefix
    capture(ns)
    ready = dict((k, v) for k, v in READY.items() if k != 'command_nonce') if native else READY
    assert events == prefix + [ready]
    ns['_vnf_finish_restore_capture']()
    assert events == prefix + [ready]
    assert calls == ([] if native else [('load', '1-checkpoint')])


def test_new_game_supersedes_unfinished_load_without_ready_receipt():
    ns, events, _, _, _, _, begin = load_pipeline()
    begin()
    ns['_vnf_start_callback']()
    assert not ns['_vnf_begin_restore_capture']()
    ns['_vnf_finish_restore_capture']()
    assert events == [APPLIED, RESUME, dict(type='game_started', game_name='Probe', version='1')]


def test_after_load_includes_visible_caption_without_replaying_it_as_story():
    from test_normal_play_surface_followup import text_namespace
    ns, events, _, _, _, _, begin = load_pipeline()
    text_ns, _ = text_namespace([])
    ns['renpy'].text = text_ns['renpy'].text
    ns['renpy'].display.image = text_ns['renpy'].display.image
    ns['renpy'].display.transform = text_ns['renpy'].display.transform
    ns['_vnf_plain_text'] = text_ns['_vnf_plain_text']
    shown = ns['renpy'].text.text.Text('Restored chapter')
    scenes = ns['renpy'].game.context().scene_lists
    scenes.layers['master'] = [types.SimpleNamespace(tag='text', displayable=shown)]
    scenes.get_displayable_by_tag = lambda layer, tag: shown if (layer, tag) == ('master', 'text') else None
    begin()
    capture(ns)
    assert [event['type'] for event in events] == ['command_result', 'game_resumed', 'load_ready']
    assert events[-1]['screen_content']['texts'] == ['Full restored frame', 'Restored chapter']
    assert events[-1]['game_state']['snapshot_texts'] == ['Full restored frame', 'Restored chapter']
    assert ns['_vnf_layer_caption_state']() == {('master', 'text'): 'Restored chapter'}


def test_load_without_coherent_frame_stays_pending_past_client_deadline():
    ns, events, clock, _, _, _, begin = load_pipeline()
    begin()
    ns['_vnf_deferred_choice'][0] = object()
    for instant in (0, 31, 601):
        clock[0] = instant
        capture(ns)
        assert not ns['_vnf_restore']['ready']
        assert events == [APPLIED, RESUME]


def test_back_during_pending_load_keeps_independent_receipts():
    ns, events, clock, _, _, calls, begin = load_pipeline()
    begin()
    admit(ns)
    ns['_vnf_execute_native_action_once']()
    capture(ns)  # Scraper prioritizes Load; Back still needs its own fresh frame.
    clock[0] = 31
    ns['_vnf_back_watchdog']()
    assert events == [APPLIED, RESUME, READY,
        failure('Back did not reach a coherent successor frame before its deadline.', True)]
    assert len(calls) == 2


def test_load_retries_capture_after_outbox_refusal():
    ns, events, _, _, accepted, _, begin = load_pipeline()
    begin()
    accepted[0] = False
    capture(ns)
    assert events == [APPLIED, RESUME]
    accepted[0] = True
    capture(ns)
    assert events == [APPLIED, RESUME, READY]


def test_rejected_frame_does_not_leak_text_into_next_restore_frame():
    ns, events, _, _, _, _, begin = load_pipeline()
    begin()
    ns['_vnf_deferred_choice'][0] = object()
    capture(ns)
    assert events == [APPLIED, RESUME]
    ns['_vnf_deferred_choice'][0] = None
    assert ns['_vnf_begin_restore_capture']()
    empty_game = dict(GAME, snapshot_texts=[])
    ns['_vnf_restore_event'](empty_game)
    ns['_vnf_finish_restore_capture']()
    # No screen text arrived on this frame: never reuse the rejected frame's text.
    assert events == [APPLIED, RESUME, dict(READY,
        screen_content=dict(type='screen_content', texts=[], buttons=[], screens=[], main_menu=False),
        game_state=empty_game)]


def test_a_faulting_after_load_reset_still_finishes_the_load():
    # The success receipt once sat after six resets inside
    # the after-load callback, whose errors the observer hook swallows.
    ns, events, _, _, _, _, begin = load_pipeline()
    def broken_sync():
        raise RuntimeError('mouse sync failed')
    ns['_vnf_mouse'] = types.SimpleNamespace(sync=broken_sync)
    begin()
    assert events[:2] == [APPLIED, RESUME]


def test_a_load_whose_after_load_hook_never_ran_is_finished_by_the_watchdog():
    # An earlier after_load callback that raises skips vnflight's, and the
    # load once stayed pending with no deadline.
    ns, events, clock, _, _, _, _ = load_pipeline()
    ns.update(load_shim_functions('_vnf_load_transfer_watchdog', namespace=ns))
    for name, fn in tuple(ns.items()):
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith('_vnf_'):
            ns[name] = types.FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)
    ns['_vnf_clock'] = lambda: clock[0]
    with pytest.raises(Exception):
        ns['_vnf_cmd_load']('load', dict(slot='checkpoint', nonce='load-1'))
    ns['_vnf_load_transfer_watchdog']()
    assert APPLIED not in events  # Still inside the engine's own after-load window.
    clock[0] += 6.0
    ns['_vnf_load_transfer_watchdog']()
    resume = dict(RESUME, timestamp=6.0)
    assert events[:2] == [APPLIED, resume]
    ns['_vnf_after_load_callback']()  # The late real hook does not sync twice.
    assert events.count(resume) == 1


@pytest.mark.parametrize('game_hook', [False, True])
def test_a_failed_load_after_the_games_before_load_code_is_unconfirmed(game_hook):
    # 8.5 runs the game's before_load label and
    # callbacks before unpickling; a later failure cannot say nothing changed.
    ns, events, _, _, _, _, _ = load_pipeline()
    def failing_load(slot):
        raise ValueError('unpickle failed')
    ns['renpy'].exports.load = failing_load
    labels = {'_before_load'} | ({'before_load'} if game_hook else set())
    ns['renpy'].exports.has_label = labels.__contains__
    ns['renpy'].config.before_load_callbacks = []
    ns['_vnf_cmd_load']('load', dict(slot='checkpoint', nonce='load-1'))
    receipt = [event for event in events if event.get('command') == 'load'][-1]
    assert receipt['success'] is False
    if game_hook:
        assert receipt['mutation_may_have_applied'] is True and receipt['retry_safe'] is False
        assert receipt['outcome_unconfirmed'] is True
    else:
        assert receipt['mutation_may_have_applied'] is False and receipt['execution_applied'] is False
