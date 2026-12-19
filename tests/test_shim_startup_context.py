from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


def context_env(stack=()):
    events, now, screens = [], [10.0], {}
    ctx = NS(current='splash-line' if stack else 'game-line', return_stack=list(stack), call_location_stack=[])
    def lookup(name):
        if name == 'splashscreen':
            return NS(name=name, get_children=lambda collect: [collect(NS(name=node)) for node in ('splashscreen', 'splash-line', 'splash-call')])
        return NS(filename='/owned/game/script.rpy')
    def node(name, children=(), **extra):
        return NS(name=name, filename='/owned/game/script.rpy',
                  get_children=lambda visit: [visit(child) for child in children], **extra)
    helper_line = node('helper-line')
    helper = node('helper', [helper_line])
    splash_line = node('splash-line')
    splash_call = node('splash-call', label='helper', expression=False)
    splash = node('splashscreen', [splash_line, splash_call])
    namemap = {item.name: item for item in (helper_line, helper, splash_line, splash_call, splash, node('game-line'))}
    runtime = NS(_vnf_last_context=None, _vnf_last_context_time=0, _vnf_gameplay_seen=False)
    engine = NS(store=NS(main_menu=False), game=NS(context=lambda: ctx, script=NS(lookup=lookup, namemap=namemap)),
        context=lambda: NS(_menu=False), exports=NS(get_screen=screens.get, can_rollback=lambda: False),
        loadsave=NS(list_slots=lambda: []))
    ns = load_shim_functions('_vnf_detect_context', '_vnf_note_gameplay_event', namespace={
        'renpy': engine, '_vnf_runtime': runtime, '_vnf_time': NS(time=lambda: now[0]),
        '_vnf_elapsed_time': lambda: now[0],
        'vnf_player': NS(enabled=True, debug=False, auto_advance=False, auto_advance_on_start=False),
        '_vnf_is_generic_game_menu_showing': lambda: False,
        '_vnf_get_inventory_stats': lambda: ({}, {}), '_vnf_log': lambda *args: None,
        '_VNF_NATIVE_DICT_TYPE': dict, '_vnf_time_module': NS(time=lambda: now[0]),
        '_vnf_client': NS(push_event=events.append)})
    return ns, events, now, screens, ctx, engine, runtime


@pytest.mark.parametrize('blocker', ['none', 'config', 'store', 'context', 'exception'])
def test_context_does_not_advertise_sdk6_checkpoint_without_rollback_permission(blocker):
    ns, _, _, screens, ctx, engine, _ = context_env()
    # This context-only fixture has no screen keymaps. Native override
    # behavior is exercised separately in test_screen_command_permissions.
    ns['_vnf_screen_input_snapshot'] = lambda: ([], {})
    engine.config = NS(rollback_enabled=blocker != 'config')
    engine.store._rollback = blocker != 'store'
    ctx.rollback = blocker != 'context'
    engine.exports.can_rollback = lambda: True  # SDK6 checks checkpoints only.
    if blocker == 'exception':
        screens['_exception'] = object()
    context = ns['_vnf_detect_context'](snapshot_only=True)
    assert context['can_rollback'] is (blocker == 'none')
    assert ('rollback' in context['available_commands']) is (blocker == 'none')


@pytest.mark.parametrize('story', [None, 'narration', 'choice_request', 'input_request'])
@pytest.mark.parametrize('startup', ['_call_splashscreen_1', ('/sdk/renpy/common/00start.rpy', 1480466919, 406)])
def test_splash_warning_or_interaction_does_not_count_as_playthrough(story, startup):
    ns, events, now, screens, ctx, engine, runtime = context_env([startup, 'nested_warning'])
    ns['_vnf_detect_context']()
    if story:
        event = dict(type=story, text='Startup warning')
        event = ns['_vnf_stamp_startup_event'](event)
        ns['_vnf_note_gameplay_event'](event)
        assert event['startup'] is True
    assert not runtime._vnf_gameplay_seen
    ctx.return_stack[:] = []
    ctx.current = 'game-line'
    engine.store.main_menu = True
    screens['main_menu'] = object()
    now[0] += 1
    ns['_vnf_detect_context']()
    assert not any(event['type'] in ('ending', 'left_to_title') for event in events)


def test_real_story_after_splash_still_ends_on_return_to_title():
    ns, events, now, screens, ctx, engine, runtime = context_env(['_call_splashscreen_1'])
    ns['_vnf_note_gameplay_event'](dict(type='narration', text='Warning'))
    ctx.return_stack[:] = []
    ctx.current = 'game-line'
    ns['_vnf_note_gameplay_event'](dict(type='narration', text='A short story'))
    assert runtime._vnf_gameplay_seen
    engine.store.main_menu = True
    screens['main_menu'] = object()
    ns['_vnf_detect_context']()
    # The splash warning was startup content; the short story is evidence.
    assert [e['type'] for e in events if e['type'] in ('ending', 'left_to_title')] == ['ending', 'left_to_title']
    assert runtime._vnf_story_observed == 0


@pytest.mark.parametrize('on_start', [False, True])
def test_current_auto_advance_and_start_policy_are_separate(on_start):
    ns, _, _, _, _, _, runtime = context_env()
    runtime._vnf_last_context = 'main_menu'
    ns['vnf_player'].auto_advance_on_start = on_start
    runtime._vnf_auto_advance_active = False
    enabled = []
    ns['_vnf_enable_auto_advance'] = lambda: enabled.append(True)
    ns['_vnf_detect_context']()
    assert enabled == ([True] if on_start else [])


@pytest.mark.parametrize('filename,expected', [
    ('/sdk/renpy/common/00gltest.rpy', True),
    ('C:\\sdk\\renpy\\common\\00start.rpy', True),
    ('/game/00start.rpy', False), ('/game/chapter.rpy', False)])
def test_engine_bootstrap_names_resolve_without_excluding_game_scripts(filename, expected):
    ns, _, _, _, ctx, engine, _ = context_env()
    ctx.current = 'named-engine-return'
    engine.game.script = NS(namemap={'named-engine-return': NS(filename=filename)})
    assert ns['_vnf_in_engine_startup']() is expected


def test_splash_jump_into_story_does_not_inherit_its_engine_return_site():
    ns, _, _, _, ctx, _, runtime = context_env(['_call_splashscreen_1'])
    assert ns['_vnf_in_engine_startup']()
    ctx.current = 'game-line'  # jump start leaves the engine caller's return site.
    ctx.call_location_stack = [('/sdk/renpy/common/00start.rpy', 1, 2)]
    assert not ns['_vnf_in_engine_startup']()
    ns['_vnf_note_gameplay_event'](dict(type='narration', text='Story after splash jump'))
    assert runtime._vnf_gameplay_seen
    assert ns['_vnf_flow_command_refusal']('save', {'slot': 'agent'}) is None


def test_helper_called_by_real_splash_is_still_startup():
    ns, _, _, _, ctx, _, _ = context_env(['_call_splashscreen_1'])
    ctx.current = 'helper-line'
    ctx.call_location_stack = ['splash-call']
    assert ns['_vnf_in_engine_startup']()
    assert ns['_vnf_flow_command_refusal']('save', {'slot': 'agent'})['reason'] == 'engine_startup'


@pytest.mark.parametrize('current,calls,expected', [
    ('nested-splash-line', [], True),
    ('helper-line', ['nested-splash-call'], True),
    ('story-line', [('/sdk/renpy/common/00start.rpy', 1, 2)], False),
])
def test_old_sdk_get_children_list_walks_nested_splash_nodes(current, calls, expected):
    ns, _, _, _, ctx, engine, _ = context_env(['_call_splashscreen_1'])
    def node(name, children=()):
        return NS(name=name, filename='/owned/game/script.rpy', get_children=lambda: list(children))
    splash = node('splashscreen', [node('if-node', [node('nested-splash-line'), node('nested-splash-call')])])
    engine.game.script.lookup = lambda name: splash if name == 'splashscreen' else node(name)
    engine.game.script.namemap = {splash.name: splash, current: node(current)}
    ctx.current, ctx.call_location_stack = current, calls
    assert ns['_vnf_in_engine_startup']() is expected


@pytest.mark.parametrize('kind', ['narration', 'dialogue', 'choice_request', 'input_request'])
def test_bridge_keeps_startup_content_without_inferring_an_ending(kind):
    from vnflight.bridge import GameState
    gs = GameState()
    gs.push_event(dict(type='game_started'))
    gs.push_event(dict(type='context', context='in_game'))
    event = dict(type=kind, text='Warning', startup=True, id='startup-prompt', choices=['Agree'])
    if kind.endswith('_request'):
        gs.set_pending_request(event)
        assert gs.pending_request['id'] == 'startup-prompt'
    else:
        gs.push_event(event)
        assert any(row.get('text') == 'Warning' for row in gs.get_transcript())
    gs.push_event(dict(type='context', context='main_menu'))
    assert not gs._gameplay_seen and gs._start_pending
    assert not any(row.get('type') in ('gameplay_confirmed', 'ending', 'left_to_title')
                   for row in gs.get_transcript())
    # Same content during the actual playthrough confirms gameplay.
    gs.push_event(dict(type='context', context='in_game'))
    event = dict(event, startup=False)
    if kind.endswith('_request'):
        event['id'] = 'story-prompt'
        gs.set_pending_request(event)
    else:
        gs.push_event(event)
    assert gs._gameplay_seen
    assert [row.get('type') for row in gs.get_transcript()].count('gameplay_confirmed') == 1


@pytest.mark.parametrize('sync', [False, True])
def test_startup_is_stamped_before_outbox_copies_event(sync):
    import collections
    ns, _, _, _, _, _, _ = context_env(['_call_splashscreen_1'])
    ns.update(_vnf_event_hooks=[], _vnf_stringify=str)
    ns = load_shim_functions('push_event', 'push_event_sync', '_prepare_event', '_dedup_event', namespace=ns)
    sent = []
    client = NS(_cfg=NS(enabled=True), _scene_texts=collections.OrderedDict(),
        _wait_for_delivery=lambda: False,
        _request_caption_texts=set(), _remember_scene_text=lambda text: None,
        _post_async=lambda path, event: sent.append(dict(event)),
        _queue_post=lambda path, event, **kwargs: sent.append(dict(event)))
    import threading
    ns["_vnf_threading_module"] = threading
    client._engine_thread = threading.current_thread()
    client._outbox_condition = threading.Condition()
    client._dedup_event = lambda event: ns['_dedup_event'](client, event)
    client._prepare_event = lambda event: ns['_prepare_event'](client, event)
    original = dict(type='narration', text='Visible warning')
    ns['push_event_sync' if sync else 'push_event'](client, original)
    # Both paths stamp the rule-D2 fact in _prepare_event (the fake store has
    # no main_menu flag, so the line is gameplay-side).
    assert sent == [dict(original, startup=True, timeline_serial=0, main_menu_context=False)]
    assert original == dict(type='narration', text='Visible warning')


@pytest.mark.parametrize('current,expected', [('helper-line', True), ('game-line', False)])
def test_static_helper_jump_is_classified_by_current_node(current, expected):
    ns, _, _, _, ctx, _, _ = context_env(['_call_splashscreen_1'])
    ctx.current = current
    ctx.call_location_stack = ['splash-call']
    assert ns['_vnf_in_engine_startup']() is expected


@pytest.mark.parametrize('unknown', [False, True])
def test_startup_observation_never_invokes_missing_label_callback(unknown):
    ns, _, _, _, ctx, engine, _ = context_env(['_call_splashscreen_1'])
    invoked = []
    engine.game.script.lookup = lambda name: invoked.append(name) or pytest.fail('Observer ran game dispatch')
    ctx.current = 'helper-line'
    ctx.call_location_stack = ['splash-call']
    if unknown:
        engine.game.script.namemap['splash-call'].label = 'resolved_by_game_callback'
    assert ns['_vnf_in_engine_startup']()
    assert invoked == []


def test_declared_label_override_can_jump_out_without_becoming_dynamic():
    ns, _, _, _, ctx, engine, _ = context_env(['_call_splashscreen_1'])
    engine.game.script.namemap['splash-call'].label = 'redirected_helper'
    engine.config = NS(label_overrides={'redirected_helper': 'helper'})
    ctx.call_location_stack = ['splash-call']
    ctx.current = 'helper-line'
    assert ns['_vnf_in_engine_startup']()
    ctx.current = 'game-line'
    assert not ns['_vnf_in_engine_startup']()


@pytest.mark.parametrize('sdk6', [False, True])
@pytest.mark.parametrize('owner', ['splashscreen', 'helper'])
def test_translated_owned_blocks_remain_startup_without_following_their_jump(sdk6, owner):
    ns, _, _, _, ctx, engine, _ = context_env(['_call_splashscreen_1'])
    def node(name, children=(), **extra):
        return NS(name=name, filename='/owned/game/tl/de/script.rpy',
                  get_children=(lambda: list(children)) if sdk6 else
                    (lambda visit: [visit(child) for child in children]), **extra)
    line = node('translated-line')
    translated = node('translated-block', [line])
    default = node('default-block', identifier='owned_text', alternate=None, language=None)
    root = node(owner, [default])
    engine.game.script.namemap[owner] = root
    engine.game.preferences = NS(language='de')
    engine.game.script.translator = NS(language_translates={('owned_text', 'de'): translated})
    ctx.call_location_stack = ['splash-call'] if owner == 'helper' else []
    ctx.current = line.name
    assert ns['_vnf_in_engine_startup']()
    assert ns['_vnf_stamp_startup_event']({'type': 'dialogue', 'text': 'Owned translation'})['startup']
    ctx.current = 'game-line'
    assert not ns['_vnf_in_engine_startup']()


@pytest.mark.parametrize('sync', [False, True])
def test_new_run_after_a_custom_title_reaches_the_bridge_as_gameplay(sync):
    # Through the real prepare path of both push methods:
    # the stamp outranks the bridge's stale nested-title context sample.
    import collections
    from vnflight.bridge import GameState
    gs = GameState()
    gs.push_event({'type': 'game_started'})
    gs.push_event({'type': 'context', 'context': 'in_game'})
    gs.push_event({'type': 'dialogue', 'character': None, 'text': 'Previous run finished.'})
    gs.push_event({'type': 'left_to_title'})
    gs.push_event({'type': 'game_started'})
    gs.push_event({'type': 'context', 'context': 'main_menu', 'title_context': 'nested'})
    ns, _, _, _, _, engine, _ = context_env()
    ns.update(_vnf_event_hooks=[], _vnf_stringify=str)
    ns = load_shim_functions('push_event', 'push_event_sync', '_prepare_event', '_dedup_event', namespace=ns)
    client = NS(_cfg=NS(enabled=True), _scene_texts=collections.OrderedDict(),
        _wait_for_delivery=lambda: False,
        _request_caption_texts=set(), _remember_scene_text=lambda text: None,
        _post_async=lambda path, event: gs.push_event(dict(event)),
        _queue_post=lambda path, event, **kwargs: gs.push_event(dict(event)))
    import threading
    ns["_vnf_threading_module"] = threading
    client._engine_thread = threading.current_thread()
    client._outbox_condition = threading.Condition()
    client._dedup_event = lambda event: ns['_dedup_event'](client, event)
    client._prepare_event = lambda event: ns['_prepare_event'](client, event)
    push = ns['push_event_sync' if sync else 'push_event']
    engine.store.main_menu = True
    push(client, dict(type='narration', text='Choose a chapter.'))
    assert gs._title_hold and not gs._gameplay_seen
    engine.store.main_menu = False  # native Start left the menu context
    push(client, dict(type='narration', text='The new run begins.'))
    assert gs.status == 'running' and not gs._title_hold


def test_initial_empty_in_game_sample_is_not_a_title_return():
    ns, events, now, screens, ctx, engine, runtime = context_env()
    ns['_vnf_detect_context']()
    assert runtime._vnf_last_context == "in_game"
    engine.store.main_menu = True
    screens['main_menu'] = object()
    now[0] += 1
    ns['_vnf_detect_context']()
    assert runtime._vnf_last_context == "main_menu"
    assert not any(e["type"] == "left_to_title" for e in events)
