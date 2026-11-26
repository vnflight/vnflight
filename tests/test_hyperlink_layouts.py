"""SDK6 cache expiry must await native redraw without losing link authority.

Cache methods and the cache-allocation slice of Text.render are exact SDK69912
source. Font layout allocation is scaffolded; Render focus/hit traversal is real
SDK source. No cache is restored by the product or by a fake successful helper.
"""
import ast
import copy
import types
import uuid
from types import SimpleNamespace as NS

import pytest

from test_hyperlink_geometry import CONTRACT, sdk_geometry
from test_shim_static import function_node, parse_shim_python


def functions(ns, *names):
    module = parse_shim_python()
    selected = ast.Module(body=[function_node(module, name) for name in names], type_ignores=[])
    exec(compile(selected, '<actual shim functions>', 'exec'), ns)


def cache_model(p, draw):
    ns, widget, renpy = p.ns, p.widget, p.ns['renpy']
    native_targets = dict(widget.layout.hyperlink_targets)
    env = dict(layout_cache_new={}, layout_cache_old={}, virtual_layout_cache_new={},
               virtual_layout_cache_old={}, LAYOUT_CACHE_SIZE=50)
    for name in ('layout_cache_tick', 'get_layout', 'get_virtual_layout', 'kill_layout'):
        exec(compile(CONTRACT['methods'][name], 'SDK69912/text.py:' + name, 'exec'), env)
    for name in ('get_layout', 'get_virtual_layout', 'kill_layout'):
        setattr(widget, name, types.MethodType(env[name], widget))
    env['Layout'] = lambda text, width, height, renders, **kwargs: NS(
        width=width, height=height, hyperlink_targets=dict(native_targets))
    allocation = compile(CONTRACT['methods']['text_layout_setup'], 'SDK69912/Text.render:layouts', 'exec')
    redraws = []
    renpy.display.render.redraw = lambda text, delay: redraws.append((text, delay))
    functions(ns, '_vnf_focus_snapshot_is_current')
    ns['_vnf_is_renpy6'] = True
    def frame(layout=True):
        if layout:
            exec(allocation, env, dict(self=widget, width=800, height=600, renders={}))
        draw()  # Native take_focuses replaces the list, even with cached rendering.
    def expire():
        env['layout_cache_tick']()
        assert widget.get_layout() is not None
        env['layout_cache_tick']()
        assert widget.get_layout() is None
    frame()
    p.cache, p.redraws, p.native_targets, p.frame, p.expire = env, redraws, native_targets, frame, expire
    p.prepare = lambda: ns['_vnf_prepare_hyperlink_layouts']()
    return p


def geometry():
    p = sdk_geometry()
    return cache_model(p, p.draw)


@pytest.mark.parametrize('prior_scrape', [False, True])
def test_cache_expiry_repairs_initial_or_previously_published_native_link(prior_scrape):
    p = geometry()
    old = p.rows()[0]['_native_locator'] if prior_scrape else None
    p.expire()
    assert p.facts() is None
    before = {key: dict(p.cache[key]) for key in p.cache if key.endswith(('_old', '_new'))}
    assert not p.prepare()
    assert p.redraws == [(p.widget, 0)]  # Two link focuses request one redraw.
    assert not p.ns['_vnf_focus_snapshot_is_current']()
    assert p.widget.get_layout() is None and not p.called
    assert before == {key: dict(p.cache[key]) for key in before}
    for _ in range(3):
        assert not p.prepare()
    assert len(p.redraws) == 1
    p.frame()
    assert p.ns['_vnf_focus_snapshot_is_current']() and p.prepare()
    assert not p.ns['_vnf_hyperlink_layout_pending']()
    rows = p.rows()
    assert [row['label'] for row in rows] == ['Nova', 'Visit']
    if old is not None:
        assert rows[0]['_native_locator'] is old
    rows[0]['_action_obj']()
    assert p.called == ['glossary']


@pytest.mark.parametrize('change', ['covered', 'wrong_hit_owner', 'retired_owner', 'modal', 'masked', 'no_focus'])
def test_missing_layout_without_current_native_authority_never_requests_redraw(change):
    p = geometry(); p.expire()
    if change == 'covered':
        p.render.focus_at_point = lambda *args: (object(), 1, p.owner)
    elif change == 'wrong_hit_owner':
        p.render.focus_at_point = lambda *args: (p.widget, 1, object())
    elif change == 'retired_owner':
        p.snapshot[0][:] = []
    elif change == 'modal':
        p.ns['_vnf_screen_root_blocker'] = lambda *args: 'cover'
    elif change == 'masked':
        p.widget.mask = '*'
    else:
        p.focus.focus_list = []
    assert p.prepare()
    assert not p.redraws and p.ns['_vnf_focus_snapshot_is_current']()
    assert not p.ns['_vnf_hyperlink_layout_pending']()


def test_modern_engine_does_not_request_legacy_cache_repair():
    p = geometry(); p.expire(); p.ns['_vnf_is_renpy6'] = False
    assert p.prepare() and not p.redraws
    assert p.ns['_vnf_focus_snapshot_is_current']()


@pytest.mark.parametrize('change', ['draw', 'context', 'timeline', 'node'])
def test_layout_marker_retires_with_its_actual_interaction(change):
    p = geometry(); p.expire(); assert not p.prepare()
    assert p.ns['_vnf_hyperlink_layout_pending']()
    if change == 'draw': p.frame()
    elif change == 'context': p.context_ref[0] = NS(current='new')
    elif change == 'timeline': p.runtime.timeline_serial += 1
    else: p.context.current = 'new'
    assert not p.ns['_vnf_hyperlink_layout_pending']()
    assert p.runtime.hyperlink_layout_pending is None


@pytest.mark.parametrize('signal_base', [Exception, BaseException])
def test_native_layout_control_exception_is_preserved(signal_base):
    p = geometry()
    class NativeSignal(signal_base): pass
    signal = NativeSignal('owned native unwind')
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (NativeSignal,)
    def fail(): raise signal
    p.widget.get_layout = fail
    with pytest.raises(NativeSignal) as raised: p.prepare()
    assert raised.value is signal and not p.redraws


def test_current_say_holds_for_layout_before_any_scraper_runs_but_hud_does_not():
    p = geometry(); p.expire()
    p.ns['_vnf_presented_say'] = lambda: dict(widget=p.widget, text=p.widget.text[0])
    assert p.ns['_vnf_dialogue_links_waiting']()
    assert p.redraws == [(p.widget, 0)] and not p.called
    p.frame()
    assert p.ns['_vnf_dialogue_links_waiting']()
    p.expire()
    unrelated = type(p.widget)()
    unrelated.tokens, unrelated.text = [], ['Ordinary dialogue.']
    p.ns['_vnf_presented_say'] = lambda: dict(widget=unrelated, text=unrelated.text[0])
    assert not p.ns['_vnf_dialogue_links_waiting']()
    assert len(p.redraws) == 1 and p.ns['_vnf_focus_snapshot_is_current']()


def publication():
    from screen_snapshot_helpers import snapshot_pipeline
    s = snapshot_pipeline(); ns = s.ns
    p = geometry()
    # Keep the full owned scraper/transport pipeline. Supply its drawn Text and
    # native geometry using the existing exact-SDK geometry fixture.
    p.ns, p.runtime = ns, ns['_vnf_runtime']
    ns['renpy'].text.text = p.renpy.text.text
    ns['renpy'].text.textsupport = p.renpy.text.textsupport
    ns['renpy'].display.render = p.renpy.display.render
    ns['renpy'].display.focus = p.focus
    p.renpy = ns['renpy']
    from sdk_hyperlink_contracts import install
    install(p, '6.99.4')
    ns['_vnf_screen_input_snapshot'] = lambda: p.snapshot
    ns['_vnf_screen_root_blocker'] = lambda root, *args: None if root is p.root else 'absent'
    ns['_vnf_get_showing_screens'] = lambda *args, **kwargs: []
    cache_model(p, p.draw)
    return NS(p=p, ns=ns, scrape=lambda: ns['_vnf_scrape_visible_screens'](force=True),
              wire=s.wire, bridge=s.p.bridge, pipeline=s)


def test_scrape_defers_before_any_publication_or_replacing_action_bindings():
    s = publication(); p, ns = s.p, s.ns
    s.scrape()
    bindings = p.runtime.hyperlink_bindings
    assert len(bindings) == 2
    actions = tuple(getattr(p.runtime, key) for key in ('key_actions', 'slider_actions', 'drag_actions'))
    wire = copy.deepcopy(s.wire)
    interactions = p.runtime._vnf_current_interactions
    p.expire(); s.scrape()
    assert s.wire == wire and p.runtime.hyperlink_bindings is bindings
    assert p.runtime._vnf_current_interactions is interactions
    assert all(getattr(p.runtime, key) is value for key, value in
               zip(('key_actions', 'slider_actions', 'drag_actions'), actions))
    assert p.redraws == [(p.widget, 0)]
    p.frame(); s.scrape()
    assert len(p.runtime.hyperlink_bindings) == 2
    assert all(p.runtime.hyperlink_bindings[key] is value for key, value in bindings.items())


def command_pipeline():
    s = publication(); ns = s.ns
    functions(ns, '_vnf_prepare_ui_command', '_vnf_execute_pending_command')
    ns['_vnf_client'].has_pending_critical_events = lambda: False
    ns['_vnf_client'].push_event_sync = ns['_vnf_client'].push_event
    calls = []
    ns['_vnf_command_handlers'] = {'act': lambda *args: calls.append(args) or dict(success=True)}
    ns['_vnf_command_capabilities'] = {'act': ('remote', None)}
    ns['_vnf_command_causal_boundaries'] = {'act': False}
    ns['_vnf_command_result_cache'] = {}
    def remember(nonce, result): ns['_vnf_command_result_cache'][nonce] = result
    ns['_vnf_remember_command_result'] = remember
    cmd = dict(name='act', nonce='layout-admission', args=dict(id='owned', expected_interaction={'id': 'owned'}))
    ns['_vnf_pending_command_box'] = [cmd]
    s.command, s.calls = cmd, calls
    s.execute = ns['_vnf_execute_pending_command']
    return s


def test_admission_waits_for_post_scrape_frame_then_dispatches_once():
    s = command_pipeline(); s.scrape(); s.p.expire()
    s.execute()
    assert not s.calls and s.ns['_vnf_pending_command_box'][0] is s.command
    assert 'native_frame_deadline' in s.command and not s.command.get('_vnf_surface_changed')
    s.p.frame(); s.execute(); s.execute()
    assert len(s.calls) == 1 and s.ns['_vnf_pending_command_box'][0] is None


@pytest.mark.parametrize('scrape_first', [False, True])
@pytest.mark.parametrize('redraw', ['never', 'empty_frame', 'stale_next_frame'])
def test_no_completed_layout_draw_yields_one_bounded_admission_refusal(scrape_first, redraw):
    s = command_pipeline(); s.scrape(); s.p.expire()
    if scrape_first: s.scrape()
    s.execute()
    deadline = s.command['native_frame_deadline']
    for _ in range(3):
        s.pipeline.p.env['now'] += .25
        if redraw != 'never':
            s.p.frame(layout=False)
            if redraw == 'stale_next_frame': s.ns['_vnf_mark_focus_snapshot_stale']()
        s.execute()
        assert s.command['native_frame_deadline'] == deadline and not s.calls
    s.pipeline.p.env['now'] = deadline + .01
    s.execute(); s.execute()
    assert not s.calls and s.ns['_vnf_pending_command_box'][0] is None
    result = s.ns['_vnf_command_result_cache']['layout-admission']
    assert result['success'] is False and result['reason'] == 'stale_surface'
    receipts = [row for row in s.wire if row.get('nonce') == 'layout-admission']
    assert len(receipts) == 1 and receipts[0].get('execution_pending', False) is False


@pytest.mark.parametrize('invalidation', ['focus', 'key_frame'])
def test_admission_rechecks_frame_after_the_actual_forced_scrape(invalidation):
    s = command_pipeline(); s.scrape()
    scrape = s.ns['_vnf_scrape_visible_screens']
    def interrupted_capture(*args, **kwargs):
        scrape(*args, **kwargs)
        if invalidation == 'focus': s.ns['_vnf_mark_focus_snapshot_stale']()
        else: s.ns['_vnf_key_frame_pending'] = lambda: True
    s.ns['_vnf_scrape_visible_screens'] = interrupted_capture
    s.execute()
    assert not s.calls and s.ns['_vnf_pending_command_box'][0] is s.command
    assert not s.command.get('_vnf_surface_changed')


def queued_link():
    from test_native_focus_actions import focus_setup
    from test_hyperlink_controls import Text, TEXT, TAG, PARAGRAPH
    from sdk_hyperlink_contracts import install
    from vnflight.format import build_state_data, format_state_text
    p = focus_setup(); ns, renpy = p.ns, p.ns['renpy']
    p.widget = text = Text()
    text.tokens = [(TAG, 'a=glossary'), (TEXT, 'Owned link'), (TAG, '/a')]
    text.layout = NS(hyperlink_targets={1: 'glossary'})
    text.style = NS(hyperlink_functions=(None, lambda target: None, None), slow_abortable=True)
    text.hovered = lambda: pytest.fail('A hyperlink must not acquire button hover')
    renpy.text.text = NS(Text=Text)
    renpy.text.textsupport = NS(TEXT=TEXT, TAG=TAG, PARAGRAPH=PARAGRAPH)
    install(NS(renpy=renpy, widget=text, ns=ns, runtime=ns['_vnf_runtime'], called=p.effects), '6.99.4')
    p.hit = [text, 1, p.owner]
    renpy.display.render = NS(screen_render=NS(focus_at_point=lambda x, y, owner:
        tuple(p.hit) if 20 <= x < 110 and 30 <= y < 55 else None))
    def draw():
        renpy.display.focus.focus_list = [NS(widget=text, arg=1, screen=p.owner, x=20, y=30, w=90, h=25)]
    cache_model(p, draw)
    ns['_vnf_uuid_module'] = uuid
    ns['vnf_player'].external_links = 'return'
    rows = ns['_vnf_hyperlink_rows'](ns['_vnf_screen_input_snapshot']())
    ns['_vnf_push_game_state'](dict(texts=['Owned link'], choices=[], value_map={}, buttons=rows),
        [], [], inventory_stats=([], {}, p.e.p.env['now']))
    public = format_state_text(build_state_data(p.e.p.bridge.get_state()), fmt='json')
    control = next(row for row in public['controls'] if row['label'] == 'Owned link')
    ns['_vnf_cmd_act']('act', dict(id=control['id'], nonce='target-hover'))
    assert ns['_vnf_runtime']._vnf_native_action_queue is ns['_vnf_runtime']._vnf_pending_click_action
    p.execute = ns['_vnf_execute_native_action_once']
    return p


def test_admitted_link_ages_out_before_execution_and_native_redraw_retains_exact_binding():
    p = queued_link(); runtime = p.ns['_vnf_runtime']
    pending, action = runtime._vnf_pending_click, runtime._vnf_native_action_queue
    locator = pending['native_locator']; p.expire(); p.execute()
    assert runtime._vnf_pending_click is pending and runtime._vnf_native_action_queue is action
    assert pending['native_locator'] is locator and '_target_activation' not in pending
    assert p.redraws == [(p.widget, 0)] and not p.effects and not p.ending()
    p.frame(); p.execute(); p.execute()
    assert p.effects == ['glossary'] and len(p.ending()) == 1
    assert p.ending()[0]['success'] is True and runtime._vnf_native_action_queue is None


@pytest.mark.parametrize('change', ['target', 'callback', 'owner', 'covered', 'context', 'timeline'])
def test_redraw_cannot_launder_changed_queued_link(change):
    p = queued_link(); p.expire(); p.execute()
    if change == 'target': p.native_targets[1] = 'changed'
    elif change == 'callback': p.widget.style.hyperlink_functions = (None, lambda target: p.effects.append('wrong'), None)
    elif change == 'owner': p.hit[2] = object()
    elif change == 'covered': p.hit[0] = object()
    elif change == 'context': p.e.p.contexts.append(NS(current='new'))
    else: p.ns['_vnf_runtime'].timeline_serial += 1
    p.frame(); p.execute()
    assert not p.effects and len(p.ending()) == 1 and p.ending()[0]['success'] is False


@pytest.mark.parametrize('redraw', ['never', 'empty_frame', 'key_pending'])
def test_queued_layout_wait_uses_one_deadline_and_refuses_without_click(redraw):
    p = queued_link(); p.expire(); p.execute()
    pending = p.ns['_vnf_runtime']._vnf_pending_click
    deadline = pending['native_frame_deadline']
    for _ in range(3):
        p.e.p.env['now'] += .25
        if redraw == 'empty_frame': p.frame(layout=False)
        if redraw == 'key_pending':
            p.frame(); p.ns['_vnf_key_frame_pending'] = lambda: True
        p.execute()
        assert pending['native_frame_deadline'] == deadline
    p.e.p.env['now'] = deadline + .01
    p.execute(); p.execute()
    assert not p.effects and len(p.ending()) == 1
    assert p.ending()[0]['success'] is False
    assert p.ending()[0]['reason'] == 'hyperlink_frame_timeout'
    assert p.ns['_vnf_runtime']._vnf_native_action_queue is None


@pytest.mark.parametrize('failure', ['focus_before', 'key_before', 'scrape_error', 'focus_after', 'key_after'])
def test_non6_ui_preparation_deferral_has_one_terminal_refusal(failure):
    # A nonce can arrive after an adapter already queued a native transition.
    # Once that action has changed the target, unavailable frame preparation
    # must not retain the incoming nonce forever or execute its stale handler.
    s = command_pipeline(); ns = s.ns
    ns['_vnf_is_renpy6'] = False
    flags = dict(focus=True, key=False)
    ns['_vnf_focus_snapshot_is_current'] = lambda: flags['focus']
    ns['_vnf_key_frame_pending'] = lambda: flags['key']
    def scrape(**kwargs):
        if failure == 'scrape_error': raise RuntimeError('owned scrape failure')
        if failure == 'focus_after': flags['focus'] = False
        if failure == 'key_after': flags['key'] = True
    ns['_vnf_scrape_visible_screens'] = scrape
    if failure == 'focus_before': flags['focus'] = False
    if failure == 'key_before': flags['key'] = True
    assert 'native_frame_deadline' not in s.command
    s.execute()
    deadline = s.command['native_frame_deadline']
    assert ns['_vnf_pending_command_box'][0] is s.command and not s.calls
    for _ in range(3):
        s.pipeline.p.env['now'] += .25
        s.execute()
        assert s.command['native_frame_deadline'] == deadline and not s.calls
    s.pipeline.p.env['now'] = deadline
    s.execute(); s.execute()
    assert ns['_vnf_pending_command_box'][0] is None and not s.calls
    receipts = [row for row in s.wire if row.get('nonce') == 'layout-admission']
    assert len(receipts) == 1
    assert receipts[0]['success'] is False and receipts[0]['reason'] == 'stale_surface'
    # The frame deadline passed without a current frame: unverified, not
    # proven changed; the refusal names the wait.
    import re
    assert re.fullmatch(
        r'Did not act: the current screen could not be confirmed in time '
        r'\(waited on: (layout|focus|restart|key_frame|scrape)\), so this action did not run\. '
        r'Read state and choose again\.', receipts[0]['error']), receipts[0]['error']
    assert receipts[0]['defer_reason'] in ('layout', 'focus', 'restart', 'key_frame', 'scrape')
    assert receipts[0].get('execution_pending', False) is False


def test_non6_ui_preparation_fresh_frame_executes_once_without_deadline():
    s = command_pipeline(); ns = s.ns
    ns['_vnf_is_renpy6'] = False
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['_vnf_key_frame_pending'] = lambda: False
    ns['_vnf_scrape_visible_screens'] = lambda **kwargs: None
    s.execute(); s.execute()
    assert len(s.calls) == 1 and 'native_frame_deadline' not in s.command


def test_non6_ui_preparation_recovers_before_deadline_without_refusal():
    s = command_pipeline(); ns = s.ns
    ns['_vnf_is_renpy6'] = False
    ns['_vnf_focus_snapshot_is_current'] = lambda: False
    ns['_vnf_key_frame_pending'] = lambda: False
    ns['_vnf_scrape_visible_screens'] = lambda **kwargs: None
    s.execute(); deadline = s.command['native_frame_deadline']
    s.pipeline.p.env['now'] = deadline - .01
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    s.execute(); s.execute()
    assert len(s.calls) == 1 and not s.command.get('_vnf_surface_changed')


def test_surface_change_and_frame_timeout_set_distinct_refusal_flags():
    from types import SimpleNamespace as NS
    from test_shim_static import load_shim_functions
    now, current = [0.0], NS(_vnf_current_interactions=[{'id': 'a'}])
    ns = load_shim_functions('_vnf_prepare_ui_command', '_vnf_signature_value', namespace=dict(
        _vnf_runtime=current, _vnf_is_renpy6=False, _vnf_key_frame_pending=lambda: False,
        _vnf_time_monotonic=lambda: now[0]))
    # A current frame shows a different surface: changed, verified.
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['_vnf_scrape_visible_screens'] = lambda **kw: current._vnf_current_interactions.append({'id': 'b'})
    changed = {'name': 'act', 'args': {}}
    assert ns['_vnf_prepare_ui_command'](changed)
    assert changed['_vnf_surface_changed'] is True and not changed.get('_vnf_surface_unverified')
    # No current frame before the deadline: unverified, not proven changed.
    ns['_vnf_focus_snapshot_is_current'] = lambda: False
    waiting = {'name': 'act', 'args': {}}
    assert ns['_vnf_prepare_ui_command'](waiting) is False
    now[0] = 5.0
    assert ns['_vnf_prepare_ui_command'](waiting) is True
    assert waiting['_vnf_surface_changed'] is True and waiting['_vnf_surface_unverified'] is True
    assert waiting['_vnf_defer_reason'] == 'focus'
