"""Selection proof and linear observation work across a complete screen."""
from types import SimpleNamespace as NS
import pytest
from test_modal_reachability import engine
from test_visible_action_scrape import Button, Container
from native_focus_model import ENGINE_FOCUS, Render, install_layout, focus_cases
from test_shim_static import load_shim_functions


def test_one_scrape_labels_each_peer_once_even_in_a_shared_loop():
    e = engine()
    root = e.add('inventory')
    buttons = [Button('Item %d' % n, root.child.action) for n in range(200)]
    for button in buttons: button._location = ('owned.rpy', 20)
    root.child = Container(*buttons)
    root.children = [root.child]
    labels = []
    original = e.ns['_vnf_button_label']
    def label(*args, **kwargs):
        labels.append(args[0])
        return original(*args, **kwargs)
    e.ns['_vnf_button_facts'].__globals__['_vnf_button_label'] = label
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    locators = [e.ns['_vnf_button_locator'](button, 'inventory', root, input_snapshot=snapshot)
                for button in buttons]
    assert len(labels) == len(buttons)
    assert [locator[4] for locator in locators] == ['Item %d' % n for n in range(200)]
    assert all(not locator[9] for locator in locators)


@pytest.mark.parametrize('case,verdict', [
    ('plain', 'reachable'), ('clipped', 'clipped'), ('frame', 'covered'),
    ('dismiss', 'covered'), ('partly', 'reachable'), ('ring', 'reachable'),
    ('ring_outside_frame', 'reachable'), ('callable_elsewhere', 'reachable'),
    ('callable_cover', 'covered'), ('old_frame', 'stale'), ('not_drawn', 'stale'),
])
@pytest.mark.parametrize('sdk', focus_cases())
def test_discovery_and_executor_share_the_real_reachability_verdict(case, verdict, sdk):
    e = engine()
    lower = e.add('lower')
    target = lower.child
    mask = (lambda x, y: 20 < ((x - 50)**2 + (y - 20)**2)**.5 < 22) if case.startswith('ring') else None
    rendered = Render(target, focus=True, rect=(0, 100 if case == 'clipped' else 0, 100, 40), mask=mask)
    children = [Render(lower, children=[rendered], clip=(0, 0, 100, 50))]
    if case in ('frame', 'partly', 'ring_outside_frame'):
        rect = {'frame': (0, 0, 100, 50), 'partly': (0, 0, 20, 50),
                'ring_outside_frame': (500, 500, 100, 50)}[case]
        children.append(Render(modal=ENGINE_FOCUS[sdk]['window'], rect=rect, engine=sdk))
        if sdk == '699' and case == 'frame':
            verdict = 'reachable'  # SDK6 Window has no style.modal render cut.
    if case.startswith('callable'):
        children.append(Render(modal=lambda ev,x,y,w,h: case == 'callable_cover', engine=sdk))
        if sdk == '699':
            verdict = 'covered'  # SDK6 treats any truthy modal value as global.
    if case == 'dismiss':
        children.append(Render(modal='default'))
    if case == 'not_drawn':
        children = []
    install_layout(e.ns, Render(children=children))
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    if case == 'old_frame':
        e.ns['_vnf_focus_snapshot_is_current'] = lambda: False
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    locator = e.ns['_vnf_button_locator'](target, 'lower', lower, input_snapshot=snapshot)
    assert e.ns['_vnf_pointer_target_verdict'](target, snapshot) == verdict
    admitted = verdict in ('reachable', 'clipped')
    assert e.ns['_vnf_locator_reachable'](locator, snapshot) == admitted
    assert (e.ns['_vnf_live_button_action'](target.action, 'lower', locator) is target.action) == admitted


@pytest.mark.parametrize('grid', [False, True])
def test_subsurface_pruned_render_keeps_viewport_row_but_not_a_new_undrawn_widget(grid):
    e = engine()
    root = e.add('list')
    target = root.child
    class Viewport(Container): pass
    class VPGrid(Viewport): pass
    vp = (VPGrid if grid else Viewport)(target)
    root.child, root.children = vp, [vp]
    e.ns['renpy'].display.viewport = NS(Viewport=Viewport)
    install_layout(e.ns, Render(root, children=[Render(vp)]))
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    assert e.ns['_vnf_pointer_target_verdict'](target, snapshot) == 'clipped'
    assert e.ns['_vnf_live_button_action'](target.action, 'list',
        e.ns['_vnf_button_locator'](target, 'list', root)) is target.action
    assert e.ns['_vnf_pointer_target_verdict'](Button('new'), snapshot) == 'stale'


@pytest.mark.parametrize('sdk', focus_cases(('741', '752', '852')))
@pytest.mark.parametrize('cut', ['disjoint', 'vertical', 'mixed', 'overlap', 'transform', 'callable'])
@pytest.mark.parametrize('grid', [False, True])
def test_pruned_viewport_row_requires_proof_every_cut_is_disjoint(sdk, cut, grid):
    e = engine()
    root = e.add('list')
    target = root.child
    class Viewport(Container): pass
    class VPGrid(Viewport): pass
    class Window(Container): pass
    vp, window = (VPGrid if grid else Viewport)(target), Window()
    window.style = NS(modal=True)
    e.ns['renpy'].display.viewport = NS(Viewport=Viewport)
    e.ns['renpy'].display.layout = NS(Window=Window)
    root.child, root.children = vp, [vp]
    modal = ENGINE_FOCUS[sdk]['window']
    if cut == 'callable':
        modal = window.style.modal = lambda *a: True
    popup = Render(window, modal=modal, engine=sdk, rect=(0, 0, 100, 100))
    layout = Render(root, children=[Render(vp, rect=(0, 0, 100, 100))])
    layout.children.append((popup, 0 if cut in ('overlap', 'vertical') else 500,
                            500 if cut == 'vertical' else 0, True, True))
    if cut == 'mixed':
        layout.children.append((Render(window, modal=modal, engine=sdk), 0, 0, True, True))
    if cut == 'transform':
        popup.forward = object()
    install_layout(e.ns, layout)
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    verdict = e.ns['_vnf_pointer_target_verdict'](target, e.ns['_vnf_screen_input_snapshot']())
    assert verdict == ('clipped' if cut in ('disjoint', 'vertical') else 'covered')


def observed_legacy_menu(e, value):
    runtime, game = e.ns['_vnf_runtime'], e.ns['renpy'].game
    items, location = (('custom caption', value),), ('owned-menu.rpy', 100)
    menu = dict(value_map={1: value}, native_input=(runtime.active_menu_serial,
        runtime.timeline_serial, game.context(), len(game.contexts), (), None),
        frame=dict(items=items, location=location, legacy_rendered=False, sdk_renderer=True,
                   resolved_by=None, index=None))
    e.ns['_vnf_current_menu_context'][0] = menu
    observer = load_shim_functions('_vnf_observe_legacy_menu',
        '_vnf_choice_return_value', namespace=e.ns)['_vnf_observe_legacy_menu']
    observer(items, location=location)
    assert menu['frame']['legacy_rendered']
    return menu


@pytest.mark.parametrize('kind', ['ChoiceReturn', 'Return'])
def test_legacy_and_custom_menu_return_share_the_modal_cut(kind):
    e = engine()
    if kind == 'ChoiceReturn':
        menu = observed_legacy_menu(e, 17)
    else:
        runtime, game = e.ns['_vnf_runtime'], e.ns['renpy'].game
        menu = e.ns['_vnf_current_menu_context'][0] = dict(value_map={1: 17},
            native_input=(runtime.active_menu_serial, runtime.timeline_serial, game.context(), len(game.contexts), (), None),
            frame=dict(items=(('original caption', 17),), location=game.context().current, legacy_rendered=False,
                       called_screen=dict(screen='custom', layer='screens')),
            choices=[dict(index=1, label='original caption', _native_choice_label='original caption',
                          _choice_policy=dict(source='custom_menu', selectable_by='widget'))])
    action = type(kind, (), {'value': 17})()
    if kind == 'ChoiceReturn':
        action.location = menu['frame']['location']  # Native ui.menu records this owner.
    # Native action types and the actual call_screen owner are captured at
    # engine intake. A same-named game class grants neither kind of authority.
    e.ns['_vnf_runtime'].action_binding_types[(False, id(type(action)))] = (type(action), kind)
    # A plain Return(position) carries no identity: the control must also show
    # the row's label. ChoiceReturn binds by identity alone.
    target = Button('custom caption' if kind == 'ChoiceReturn' else 'original caption', action)
    root = e.add('custom')
    root.child, root.children = target, [target]
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    rendered = Render(root, children=[Render(target, focus=True)])
    install_layout(e.ns, Render(children=[rendered]))
    assert e.ns['_vnf_plan_choice'](menu, 1)['widget'] is target
    assert e.ns['_vnf_menu_pointer_verdict'](17) == 'reachable'
    install_layout(e.ns, Render(children=[rendered, Render(modal='default')]))
    assert e.ns['_vnf_menu_pointer_verdict'](17) == 'covered'


def test_unrelated_return_with_same_value_cannot_uncover_an_owned_menu():
    e = engine()
    original = type('ChoiceReturn', (), {'value': 17, 'get_sensitive': lambda self: True})()
    target = Button('choice', original)
    unrelated = Button('popup', type('Return', (), {'value': 17})())
    for action, kind in ((original, 'ChoiceReturn'), (unrelated.action, 'Return')):
        e.ns['_vnf_runtime'].action_binding_types[(False, id(type(action)))] = (type(action), kind)
    menu = observed_legacy_menu(e, 17)
    menu['native_input'] = menu['native_input'][:4] + ((original,), None)
    e.ns['renpy'].exports.is_sensitive = lambda action: action.get_sensitive()
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    install_layout(e.ns, Render(children=[Render(target, focus=True)]))
    assert e.ns['_vnf_plan_choice'](menu, 1)['widget'] is target
    assert e.ns['_vnf_menu_pointer_verdict'](17) == 'reachable'
    install_layout(e.ns, Render(children=[Render(target, focus=True),
        Render(modal='default', children=[Render(unrelated, focus=True)])]))
    assert e.ns['_vnf_menu_pointer_verdict'](17) == 'covered'


@pytest.mark.parametrize('rect', [(-70, 5, 90, 20), (730, 5, 100, 20), (100, 601, 25, 30)])
def test_modal_samples_only_the_visible_portion_of_a_focus(rect):
    e = engine()
    lower = e.add('lower')
    target = lower.child
    e.ns['renpy'].config.screen_width, e.ns['renpy'].config.screen_height = 800, 600
    root = Render(children=[Render(lower, children=[Render(target, focus=True, rect=rect)]),
                            Render(modal='default')])
    hit = root.focus_at_point
    root.focus_at_point = lambda x, y, s: hit(x, y, s) if 0 <= x < 800 and 0 <= y < 600 else None
    install_layout(e.ns, root)
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    assert e.ns['_vnf_pointer_target_verdict'](target, snapshot) == 'covered'
