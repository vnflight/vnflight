"""A document continuation is a bound SDK consumer, never a generic Return."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


class IgnoreEvent(Exception):
    pass


class SayBehavior:
    text = afm_length = allow_dismiss = None
    dismiss = ['dismiss']
    def is_focused(self):
        return self.context.scene_lists.focused is self
    def event(self, event, x, y, st):
        assert event.mod == 0  # Native SDK8 mouse keysyms read modifiers too.
        assert self.context.scene_lists.focused is self
        self.calls.append((event, x, y))
        if self.veto:
            raise IgnoreEvent()
        return True


def environment():
    context = NS(scene_lists=NS(focused=None))
    widget = SayBehavior()
    widget.context, widget.calls, widget.veto = context, [], False
    entry = NS(widget=widget, arg=None)
    focus = NS(global_focus=entry, focus_list=[entry], get_grab=lambda: None,
               get_focused=lambda: context.scene_lists.focused, argument='old')
    root = NS(children=[], pass_focuses=[], modal=False, focus_at_point=lambda *args: None)
    scope = dict(context=context, kind='misc', native_pause=None)
    runtime = NS(native_dismiss_scope=scope, timeline_serial=1,
        key_event_frame=(widget, context, 1), key_route_functions=(),
        key_route_prelude=(None, None, None, None, None, ()),
        native_dismiss_type=SayBehavior, native_dismiss_binding=None, native_dismiss_types={})
    renpy = NS(game=NS(context=lambda: context, preferences=NS(desktop_rollback_side='disable')),
        config=NS(skipping=None, screen_width=800, screen_height=600, rollback_side_size=.2),
        store=NS(main_menu=False, _dismiss_pause=True), mobile=False,
        display=NS(focus=focus, render=NS(screen_render=root), core=NS(IgnoreEvent=IgnoreEvent),
            emulator=NS(emulator=None), interface=NS(touch=False),
            behavior=NS(pygame=NS(MOUSEBUTTONUP=6, event=NS(Event=lambda kind, **kw: NS(type=kind, **kw))),
                        event_cache={}, map_event=lambda *args: True)))
    ns = load_shim_functions('_vnf_native_dismiss_rows', '_vnf_run_native_dismiss',
        '_vnf_native_dismiss_target', '_vnf_title_showing', '_vnf_native_dismiss_current',
        '_vnf_native_dismiss_route', '_vnf_drag_pointer_tree', '_vnf_key_maps_native',
        '_vnf_drag_route_passive', '_vnf_drag_passive', '_vnf_drag_methods_native',
        '_vnf_drag_single_child', '_vnf_drag_nonmodal_style',
        '_vnf_slider_methods_native', '_vnf_slider_number', namespace={
        'renpy': renpy, '_vnf_runtime': runtime, '_vnf_request': NS(request_id=None),
        '_vnf_presented_say': lambda: None, '_vnf_current_pause': lambda: None,
        '_vnf_menu_is_current': lambda: False, '_vnf_key_frame_pending': lambda: False,
        '_vnf_screen_input_snapshot': lambda: ([], []),
        '_vnf_capture_action_binding': lambda action: ('opaque', action),
        '_VNF_CONTROL_EXCEPTIONS': (),
    })
    # The shared extractor installs its own screen-snapshot helper. This fixture
    # models the engine surface explicitly; exercise the real dismissal proof.
    ns['_vnf_screen_input_snapshot'] = lambda: ([], [])
    runtime.native_dismiss_event = ns['_vnf_key_function'](SayBehavior.event)
    runtime.native_dismiss_focused = ns['_vnf_key_function'](SayBehavior.is_focused)
    return NS(ns=ns, widget=widget, runtime=runtime, scope=scope, context=context,
              focus=focus, root=root, renpy=renpy, rows=ns['_vnf_native_dismiss_rows'])


def test_observation_is_passive_and_execution_calls_native_consumer_once():
    p = environment()
    before = p.context.scene_lists.focused
    first, = p.rows()
    second, = p.rows()
    assert first['_native_locator'] is second['_native_locator']
    assert not p.widget.calls
    assert first['_action_obj']() is True
    assert len(p.widget.calls) == 1
    assert p.context.scene_lists.focused is before and p.focus.argument == 'old'


def test_legacy_sdk_without_rollback_side_size_can_dismiss():
    p = environment()
    del p.renpy.config.rollback_side_size
    row, = p.rows()
    assert row['_action_obj']() is True
    assert len(p.widget.calls) == 1


def test_ui_interact_pause_is_not_a_script_timer_or_hard_pause():
    p = environment()
    p.scope['kind'] = 'pause'
    row, = p.rows()
    assert row['_action_obj']() is True
    p.scope['native_pause'] = 5
    assert p.rows() == []


def test_empty_afm_sentinel_is_not_a_presented_line():
    p = environment()
    p.widget.afm_length = 1
    assert len(p.rows()) == 1
    p.widget.text_tuple = (object(),)
    assert p.rows() == []


def test_raw_native_dismiss_does_not_reinterpret_the_global_pause_flag():
    p = environment()
    p.renpy.store._dismiss_pause = False
    # The native consumer itself still accepts the ordinary dismiss event.
    row, = p.rows()
    assert row['_action_obj']() is True
    p.widget.dismiss = ['dismiss_hard_pause']
    assert p.rows() == []


@pytest.mark.parametrize('kind', ['bar', 'image', 'viewport'])
@pytest.mark.parametrize('mutation', ['none', 'event', 'focused', 'subclass'])
def test_viewer_sibling_proof_requires_exact_native_methods(kind, mutation):
    p = environment()
    class Native:
        def event(self, *args): pytest.fail('proof ran event')
        def is_focused(self): pytest.fail('proof ran focus')
    node = Native()
    node.children, node.offsets, node.edge_size = [p.widget], [(0, 0)], 0
    p.runtime.native_dismiss_types[id(Native)] = (Native, kind, tuple(
        (name, p.ns['_vnf_key_function'](getattr(Native, name))) for name in ('event', 'is_focused')))
    p.ns['_vnf_key_match'] = lambda event, key: False
    if mutation == 'event': node.event = Native().event
    elif mutation == 'focused': node.is_focused = lambda: True
    elif mutation == 'subclass': node.__class__ = type('Custom', (Native,), {})
    assert p.ns['_vnf_native_dismiss_passive'](node, p.widget, (object(),), 0, [50]) is (mutation == 'none')


@pytest.mark.parametrize('mutation', ['grab', 'edge', 'wheel', 'layout'])
def test_viewport_side_effects_are_not_passive(mutation):
    p = environment()
    class Native:
        def event(self, *args): pytest.fail('proof ran event')
        def is_focused(self): pytest.fail('proof ran focus')
    node = Native()
    node.children, node.offsets, node.edge_size = [p.widget], [(0, 0)], 0
    p.runtime.native_dismiss_types[id(Native)] = (Native, 'viewport', tuple(
        (name, p.ns['_vnf_key_function'](getattr(Native, name))) for name in ('event', 'is_focused')))
    p.ns['_vnf_key_match'] = lambda event, key: mutation == 'wheel'
    if mutation == 'grab': p.focus.get_grab = lambda: node
    elif mutation == 'edge': node.edge_size = 1
    elif mutation == 'layout': node.offsets = []
    assert not p.ns['_vnf_native_dismiss_passive'](node, p.widget, (object(),), 0, [50])


@pytest.mark.parametrize('mutation', ['none', 'subclass', 'getter', 'range'])
def test_draggable_viewport_requires_native_adjustment_getters(mutation, monkeypatch):
    p = environment()
    class Adjustment:
        @property
        def range(self): return self._range
    class Viewport:
        def event(self, *args): pytest.fail('proof ran event')
        def is_focused(self): pytest.fail('proof ran focus')
    node, adjustment = Viewport(), Adjustment()
    node.children, node.offsets, node.edge_size = [p.widget], [(0, 0)], 0
    node.draggable, node.xadjustment, node.yadjustment = True, adjustment, adjustment
    adjustment._range = 100
    p.runtime.native_dismiss_types[id(Viewport)] = (Viewport, 'viewport', tuple(
        (name, p.ns['_vnf_key_function'](getattr(Viewport, name))) for name in ('event', 'is_focused')))
    p.runtime.slider_methods = {id(Adjustment): (Adjustment, (), (('range', Adjustment.range),))}
    p.ns['_vnf_key_match'] = lambda event, key: False
    if mutation == 'subclass': adjustment.__class__ = type('Custom', (Adjustment,), {})
    elif mutation == 'getter':
        monkeypatch.setattr(Adjustment, 'range', property(lambda self: pytest.fail('custom getter ran')))
    elif mutation == 'range': adjustment._range = object()
    assert p.ns['_vnf_native_dismiss_passive'](node, p.widget, (object(),), 0, [50]) is (mutation == 'none')


@pytest.mark.parametrize('blocker', ['say', 'pause', 'timed', 'hard', 'input', 'menu',
    'scope', 'context', 'frame', 'modal', 'displayable_modal', 'focus', 'grab',
    'subclass', 'callback', 'method', 'focus_method', 'text', 'afm', 'keymap', 'skipping'])
def test_no_native_dismiss_authority_for_unproven_or_protected_interaction(blocker):
    p = environment()
    if blocker == 'say': p.ns['_vnf_presented_say'] = lambda: object()
    elif blocker == 'pause': p.ns['_vnf_current_pause'] = lambda: {'hard': True}
    elif blocker == 'timed': p.scope['native_pause'] = 5
    elif blocker == 'hard': p.widget.dismiss = ['dismiss_hard_pause']
    elif blocker == 'input': p.ns['_vnf_request'].request_id = 'input'
    elif blocker == 'menu': p.ns['_vnf_menu_is_current'] = lambda: True
    elif blocker == 'scope': p.runtime.native_dismiss_scope = None
    elif blocker == 'context': p.scope['context'] = object()
    elif blocker == 'frame': p.ns['_vnf_key_frame_pending'] = lambda: True
    elif blocker == 'modal': p.ns['_vnf_screen_input_snapshot'] = lambda: ([('', '', None, None, None, True)], [])
    elif blocker == 'displayable_modal': p.root.focus_at_point = lambda *args: object()
    elif blocker == 'focus': p.focus.global_focus = None
    elif blocker == 'grab': p.focus.get_grab = lambda: object()
    elif blocker == 'subclass': p.widget.__class__ = type('CustomSay', (SayBehavior,), {})
    elif blocker == 'callback': p.widget.allow_dismiss = lambda: pytest.fail('discovery called game code')
    elif blocker == 'method': p.widget.event = lambda *args: pytest.fail('custom event called')
    elif blocker == 'focus_method': p.widget.is_focused = lambda *args: pytest.fail('custom focus called')
    elif blocker == 'text': p.widget.text = object()
    elif blocker == 'afm': p.widget.afm_length = 10
    elif blocker == 'keymap': p.widget.dismiss = ['other_key']
    elif blocker == 'skipping': p.renpy.config.skipping = 'fast'
    assert p.rows() == []
    assert not p.widget.calls


def test_callable_modal_is_not_executed_by_discovery():
    p = environment()
    p.root.modal = lambda *args: pytest.fail('modal callback ran')
    assert p.rows() == []


@pytest.mark.parametrize('position', ['root', 'child', 'pass_focuses'])
@pytest.mark.parametrize('after_publish', [False, True])
def test_callable_focus_mask_never_runs_in_observation_or_delayed_execution(position, after_publish):
    p = environment()
    row = p.rows()[0] if after_publish else None
    def mask(*args):
        pytest.fail('observation must not call a game focus mask')
    render = NS(children=[], pass_focuses=[], modal=False,
                focuses=[(object(), None, 0, 0, 800, 600, 0, 0, mask)])
    if position == 'root': p.root.focuses = render.focuses
    elif position == 'child': p.root.children = [(render, 0, 0, True, True)]
    else: p.root.pass_focuses = [render]
    # The SDK calls this mask while hit testing, before dispatching a click.
    p.root.focus_at_point = lambda x, y, screen: mask(x, y)
    assert p.rows() == []
    if row is not None:
        assert row['_action_obj']() is p.ns['_VNF_NATIVE_DISMISS_STALE']
    assert not p.widget.calls


@pytest.mark.parametrize('focused', ['none', 'consumer', 'bar', 'button', 'button_callback'])
@pytest.mark.parametrize('after_publish', [False, True])
def test_focus_transfer_requires_passive_previous_owner(focused, after_publish):
    p = environment()
    row = p.rows()[0] if after_publish else None
    class Bar:
        def event(self, *args): pytest.fail('bar callback ran')
        def is_focused(self): return p.focus.get_focused() is self
    class Button: pass
    p.renpy.display.behavior.Button = Button
    p.renpy.display.layout = NS(MultiBox=type('MultiBox', (), {}))
    p.runtime.drag_methods = {id(Button): (Button, {})}
    p.ns['_vnf_key_route_type'] = lambda node: 'Button' if type(node) is Button else None
    bar = Bar()
    bar.unhovered = lambda: pytest.fail('unhover callback ran')
    p.runtime.native_dismiss_types[id(Bar)] = (Bar, 'bar', tuple(
        (name, p.ns['_vnf_key_function'](getattr(Bar, name)))
        for name in ('event', 'is_focused')))
    # A native Bar may be an unfocused sibling; its focus-loss policy is
    # distinct from whether Bar.event passes the dismiss event through.
    assert p.ns['_vnf_native_dismiss_passive'](bar, p.widget, (), 0, [50])
    button = Button()
    button.child, button.children = None, [None]
    button.style = NS(modal=False, child=None)
    if focused == 'button_callback': button.unhovered = bar.unhovered
    p.context.scene_lists.focused = dict(none=None, consumer=p.widget, bar=bar,
                                       button=button, button_callback=button)[focused]
    # With no native passive displayable types recorded, _vnf_drag_passive
    # returns False for the button before its explicit native Button proof.
    p.renpy.display.imagelike = NS(Solid=type('Solid', (), {}), Frame=type('Frame', (), {}))
    p.renpy.text = NS(text=NS(Text=type('Text', (), {})))
    p.renpy.display.layout.Window = type('Window', (), {})
    allowed = focused in ('none', 'consumer', 'button')
    assert bool(p.rows()) is allowed
    if row is not None:
        assert row['_action_obj']() is (True if allowed else p.ns['_VNF_NATIVE_DISMISS_STALE'])
    assert len(p.widget.calls) == (1 if after_publish and allowed else 0)


@pytest.mark.parametrize('change', ['context', 'scope', 'timeline', 'covered', 'consumer'])
def test_delayed_click_rechecks_the_published_owner(change):
    p = environment()
    row, = p.rows()
    if change == 'context': p.renpy.game.context = lambda: object()
    elif change == 'scope': p.runtime.native_dismiss_scope = dict(p.scope)
    elif change == 'timeline': p.runtime.timeline_serial += 1
    elif change == 'covered': p.root.focus_at_point = lambda *args: object()
    elif change == 'consumer': p.focus.global_focus = NS(widget=SayBehavior())
    # Not current any more: nothing ran, unlike the consumer's veto (None).
    assert row['_action_obj']() is p.ns['_VNF_NATIVE_DISMISS_STALE']
    assert not p.widget.calls


def test_consumer_veto_is_not_a_success_and_restores_focus():
    p = environment()
    row, = p.rows()
    old = p.context.scene_lists.focused
    p.widget.veto = True
    assert row['_action_obj']() is None
    assert p.context.scene_lists.focused is old


def test_native_hit_test_selects_outside_and_avoids_rollback_edge():
    p = environment()
    p.renpy.game.preferences.desktop_rollback_side = 'left'
    p.root.focus_at_point = lambda x, y, _: None if x < 200 else object()
    assert p.rows() == []
    p.renpy.game.preferences.desktop_rollback_side = 'disable'
    row, = p.rows()
    assert row['_action_obj']() is True
    assert p.widget.calls[0][1:] == (80, 300)


def test_mobile_variant_edge_is_excluded_even_on_desktop():
    p = environment()
    p.renpy.game.preferences.mobile_rollback_side = 'left'
    p.root.focus_at_point = lambda x, y, _: None if x < 200 else object()
    assert p.rows() == []


def test_replaced_native_focus_class_method_is_not_called(monkeypatch):
    p = environment()
    monkeypatch.setattr(SayBehavior, 'is_focused', lambda self: pytest.fail('custom callback'))
    assert p.rows() == []


@pytest.mark.parametrize('name', ['event', 'is_focused'])
def test_borrowed_native_method_cannot_change_the_proven_receiver(name):
    p = environment()
    other = SayBehavior()
    setattr(p.widget, name, getattr(other, name))
    assert p.rows() == []


def test_temporary_route_withdrawal_keeps_evidence_but_not_permission():
    p = environment()
    p.runtime.action_binding_rows = {}
    p.runtime.action_binding_serial = 0
    row, = p.rows()
    def public():
        return dict(id='continue', source='button', _raw_ref=(p.widget,
            row['_action_obj'], row['label'], row['screen'], row['_native_locator']))
    first = public()
    p.ns['_vnf_bind_interaction_revisions']([first], True)
    p.ns['_vnf_bind_interaction_revisions']([], True)
    # Evidence may survive a redraw; execution still proves the new frame.
    p.ns['_vnf_key_frame_pending'] = lambda: True
    assert row['_action_obj']() is p.ns['_VNF_NATIVE_DISMISS_STALE']
    second = public()
    p.ns['_vnf_bind_interaction_revisions']([second], True)
    assert second['binding_revision'] == first['binding_revision']
    p.runtime.native_dismiss_scope = None
    p.ns['_vnf_bind_interaction_revisions']([], True)
    assert p.runtime.action_binding_rows == {}


@pytest.mark.parametrize('change', ['skip', 'emulator', 'touch', 'native_method'])
def test_native_prelude_must_not_intercept_dismissal(change):
    p = environment()
    if change == 'skip':
        p.runtime.key_route_prelude = (None, None, None, None, None, ('skip',))
        p.ns['_vnf_key_match'] = lambda event, key: True
    elif change == 'emulator': p.renpy.display.emulator.emulator = object()
    elif change == 'touch': p.renpy.display.interface.touch = True
    elif change == 'native_method':
        p.runtime.key_route_functions = ((SayBehavior, 'event', p.runtime.native_dismiss_focused),)
    assert p.rows() == []


@pytest.mark.parametrize('kind,allowed', [('key_other', True), ('key_dismiss', False),
    ('native_child_alias', True),
    ('unknown', False), ('hidden_target', False), ('positioned_target', False), ('detached', False),
    ('reused_target', False), ('reused_subtree', False), ('hidden_duplicate', False), ('cycle', False)])
def test_real_pointer_route_rejects_interceptors_and_inactive_target(kind, allowed):
    p = environment()
    display = p.renpy.display
    display.layout = NS(LiveTile=type('Tile', (), {}))
    display.im = NS(Image=type('Image', (), {}), Tile=type('ImageTile', (), {}))
    display.image = NS(ImageReference=type('ImageReference', (), {}))
    p.ns['_vnf_drag_passive'] = lambda node: False
    p.ns['_vnf_key_route_type'] = lambda node: getattr(node, 'kind', 'unknown')
    p.ns['_vnf_binding_instance_dict'] = vars
    p.ns['_vnf_key_match'] = lambda event, key: event.button == 1 and key == 'mouseup_1'
    child = NS(kind='Keymap', keymap={('mouseup_1' if kind == 'key_dismiss' else 'K_x'): object()})
    if kind == 'unknown': child = object()
    root = NS(kind='MultiBox', children=[p.widget, child], offsets=[(0, 0), (0, 0)])
    if kind == 'hidden_target':
        root = NS(kind='Transform', state=NS(events=False), children=[p.widget])
    elif kind == 'positioned_target': root.offsets[0] = (640, 0)
    elif kind == 'detached': root.children, root.offsets = [child], [(0, 0)]
    elif kind == 'native_child_alias':
        root.children, root.offsets = [child, p.widget], [(0, 0), (0, 0)]
        root.child = p.widget
    elif kind == 'reused_target': root.children, root.offsets = [p.widget, p.widget], [(0, 0), (640, 0)]
    elif kind == 'reused_subtree':
        parent = NS(kind='MultiBox', children=[p.widget], offsets=[(0, 0)])
        root.children, root.offsets = [parent, parent], [(0, 0), (640, 0)]
    elif kind == 'hidden_duplicate':
        root.children[1] = NS(kind='Transform', state=NS(events=False), children=[p.widget])
    elif kind == 'cycle':
        hidden = NS(kind='Transform', state=NS(events=False))
        hidden.children = [hidden]
        root.children[1] = hidden
    p.runtime.key_event_frame = (root, p.context, 1)
    assert bool(p.rows()) is allowed
    assert not p.widget.calls


@pytest.mark.parametrize('positional', [False, True])
def test_native_interact_boundary_captures_pause_and_restores_nested_scope(positional):
    p = environment()
    p.renpy.exports = NS(current_interact_type=lambda: 'pause')
    ns = load_shim_functions('_vnf_wrap_dismiss_interact', '_vnf_wrap_engine_call', namespace={
        '_vnf_runtime': p.runtime, 'renpy': p.renpy, 'vnf_player': NS(enabled=True),
        '_vnf_engine_entry': lambda function, *args, **kw: function(*args, **kw)})
    class GameError(Exception): pass
    def interact(interface, clear=True, suppress_window=False, trans_pause=False, pause=None):
        assert p.runtime.native_dismiss_scope is not p.scope
        assert p.runtime.native_dismiss_scope['native_pause'] == pause == 5
        assert p.rows() == []
        raise GameError()
    wrapped = ns['_vnf_wrap_dismiss_interact'](interact)
    with pytest.raises(GameError):
        if positional: wrapped(object(), True, False, False, 5)
        else: wrapped(object(), pause=5)
    assert p.runtime.native_dismiss_scope is p.scope


def test_games_own_dismiss_veto_still_declines_and_keeps_pacing():
    p = environment()
    preferences = p.renpy.game.preferences
    preferences.using_afm_enable = preferences.afm_enable = True
    preferences.afm_after_click = False
    p.widget.veto = True
    row, = p.rows()
    assert row['_action_obj']() is None
    assert preferences.afm_enable is True and preferences.afm_after_click is False
