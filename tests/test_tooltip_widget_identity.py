"""Tooltip siblings do not invalidate a proven native widget occurrence."""
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import exec_shim_nodes, function_node, parse_shim_python
from test_visible_action_scrape import shim, NativeScreen, native_screen_roots, Button, Container, Text, ShowIf, Return


class CustomAction:
    def __init__(self, value): self.value = value


def composite_source(button, location):
    # ui._textbutton supplies this shape; SLDisplayable assigns to d._main.
    button._location = None
    button._main = button.children[0]
    button._composite_parts = [button._main]
    button._main._location = location
    return button


def surface(*, native_id=False, wrapped=False):
    ns = shim()
    chosen = Button('North', CustomAction('north'))
    chosen._location = ('owned-tooltip.rpy', 10)
    peer = Button('South', CustomAction('south'))
    peer._location = ('owned-tooltip.rpy', 11)
    box = Container(chosen, peer)
    root = NativeScreen(ShowIf(True, box))
    root.widgets = {'north': chosen} if native_id else {}
    if wrapped:
        # Actual screen roots may be under a single-child Transform. Native
        # object identity still proves the cached widget without an ID lookup.
        original_root = root
        root = type('Transform', (), {})()
        root.child = original_root
        ns['renpy'].config = NS(layers=['screens'], top_layers=[])
        ns['renpy'].python = NS(py_eval=lambda expression, **kw: expression)
        ns['renpy'].display = NS(screen=NS(ScreenDisplayable=NativeScreen, OLD=4, HIDE=3))
        from native_focus_model import install_fixture_renderer
        install_fixture_renderer(ns)
        original_root.layer, original_root.tag = 'screens', 'panel'
        ns['renpy'].exports.scene_lists = lambda: NS(layers={'screens':[NS(tag='panel', displayable=root)]})
    else:
        native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](chosen, 'panel')
    return ns, root, box, chosen, peer, locator


@pytest.mark.parametrize('native_id', [False, True])
@pytest.mark.parametrize('replacement', [False, True])
def test_append_tooltip_does_not_prove_replaced_opaque_binding(native_id, replacement):
    ns, root, box, chosen, peer, locator = surface(native_id=native_id)
    current = chosen
    if replacement:
        current = Button('North', CustomAction('north'))
        current._location = chosen._location
        box.children[0] = current
        if native_id: root.widgets['north'] = current
    box.children.append(Text('Tooltip'))
    assessment = []
    result = ns['_vnf_live_button_action'](chosen.action, 'adapter-only-name', locator, binding_assessment=assessment)
    assert result is current.action and assessment == ['unverified']
    ns['vnf_player'].strict_action_bindings = True
    assert ns['_vnf_live_button_action'](chosen.action, 'adapter-only-name', locator) is None


@pytest.mark.parametrize('change', ['hidden', 'disabled', 'label', 'location', 'action_type', 'lost_id', 'wrong_id'])
def test_tooltip_identity_never_waives_other_execution_checks(change):
    ns, root, box, chosen, peer, locator = surface(native_id=True)
    current = Button('North', chosen.action)
    current._location = chosen._location
    box.children = [current, peer, Text('Tooltip')]
    root.widgets['north'] = current
    if change == 'hidden': root.children[0].condition = False
    elif change == 'disabled': current.sensitive = False
    elif change == 'label': current.children[0].text = ['Other']
    elif change == 'location': current._location = ('owned-tooltip.rpy', 30)
    elif change == 'action_type': current.action = Return('north')
    elif change == 'lost_id': root.widgets.clear()
    elif change == 'wrong_id': root.widgets['north'] = peer
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is None


def test_nested_sibling_changes_and_native_transform_keep_exact_widget_identity():
    ns, root, box, chosen, peer, locator = surface(wrapped=True)
    root.child.children.append(Text('outer tooltip'))
    box.children.append(Text('inner tooltip'))
    assert ns['_vnf_live_button_action'](chosen.action, 'renamed presentation', locator) is chosen.action


@pytest.mark.parametrize('native_id', [False, True])
def test_control_inserted_before_target_does_not_retarget_another_control(native_id):
    ns, root, box, chosen, peer, locator = surface(native_id=native_id)
    decoy = Button('North', CustomAction('decoy'))
    decoy._location = chosen._location
    box.children.insert(0, decoy)
    # The observed widget itself moved along; it is still the one that runs.
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is chosen.action
    box.children[1] = Button('North', chosen.action)
    box.children[1]._location = chosen._location
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is None


@pytest.mark.parametrize('change', [None, 'rebuilt', 'rebuilt_opaque', 'same_item_twice', 'reordered', 'longer', 'item_changed', 'gone', 'hidden'])
def test_item_moved_along_by_its_own_description_is_still_clicked(change):
    """An inventory draws unlabelled image buttons in a loop. Hovering one
    draws its description before them and rebuilds the box around them;
    SDK 6 rebuilds the buttons too. A rebuilt one counts as the same only
    while its row stands and its action provably returns the same item."""
    ns = shim()
    items = [object() for _ in range(5)]
    def button(value):
        row = Button('', CustomAction(value) if change == 'rebuilt_opaque' else Return(value))
        row._location = ('owned-grid.rpy', 12)
        return row
    def page(*children, shown=True):
        box = Container(*children)
        box._location = ('owned-grid.rpy', 10)
        body = ShowIf(shown, box)
        body._location = ('owned-grid.rpy', 9)
        return body
    rows = [button(item) for item in items]
    root = NativeScreen(page(Text('Bag'), *rows))
    native_screen_roots(ns, lambda: [('inventory', root)])
    chosen = rows[4]
    action = chosen.action
    locator = ns['_vnf_button_locator'](chosen, 'inventory')
    if change in ('rebuilt', 'rebuilt_opaque'): rows = [button(item) for item in items]
    elif change == 'same_item_twice': rows = [button(item) for item in items[:3] + items[4:] * 2]
    elif change == 'reordered': rows = [button(item) for item in reversed(items)]
    elif change == 'longer': rows = [button(item) for item in [object()] + items]
    elif change == 'item_changed': chosen.action = Return(items[0])
    elif change == 'gone': rows.pop()
    root.children = [page(Text('Bag'), Text('A bucket.'), *rows, shown=change != 'hidden')]
    result = ns['_vnf_live_button_action'](action, 'inventory', locator)
    if change == 'rebuilt':
        assert result is rows[4].action and result.value is items[4]
    else:
        assert result is (None if change else action)


@pytest.mark.parametrize('reordered', [False, True])
@pytest.mark.parametrize('tooltip', [False, True])
def test_fresh_opaque_loop_still_refuses_even_when_all_action_fields_compare_equal(reordered, tooltip):
    ns = shim()
    ns['vnf_player'].strict_action_bindings = True
    meanings = {}
    class Opaque:
        # The effect is outside __dict__; equal fields cannot prove semantics.
        def __init__(self, value):
            self.kind = 'pick'
            meanings[id(self)] = value
        def __call__(self): return meanings[id(self)]
    def make(value):
        button = Button('Pick', Opaque(value))
        button._location = ('owned-loop.rpy', 10)
        return button
    old = [make(0), make(1), make(2)]
    root = NativeScreen(*old)
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](old[1], 'panel')
    root.children = [make(i) for i in ((0, 2, 1) if reordered else (0, 1, 2))]
    if tooltip: root.children.append(Text('tip'))
    assert vars(old[1].action) == vars(root.children[1].action)
    assert root.children[1].action() == (2 if reordered else 1)
    assert ns['_vnf_live_button_action'](old[1].action, 'panel', locator) is None


@settings(max_examples=90, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(['append', 'remove_tip', 'rebuild', 'hide', 'show', 'disable', 'enable']),
                         st.integers(0, 3)), min_size=1, max_size=30), st.booleans(), st.booleans())
def test_generated_tooltip_transitions_preserve_bound_control_or_refuse(events, native_id, composite):
    # Native textbutton IDs map to main, not the Button; no ID expansion is
    # claimed in this correction. Its unique source path proves these cases.
    native_id = native_id and not composite
    ns, root, box, chosen, peer, locator = surface(native_id=native_id)
    location = chosen._location
    if composite:
        composite_source(chosen, location)
        locator = ns['_vnf_button_locator'](chosen, 'panel')
    current, visible, sensitive = chosen, True, True
    for operation, amount in events:
        if operation == 'append': box.children.extend(Text('tip') for _ in range(amount+1))
        elif operation == 'remove_tip': box.children = box.children[:2]
        elif operation == 'rebuild':
            current = Button('North', CustomAction('north'), sensitive)
            current._location = chosen._location
            if composite: composite_source(current, location)
            box.children[0] = current
            if native_id: root.widgets['north'] = current
        elif operation in ('hide', 'show'):
            visible = operation == 'show'
            root.children[0].condition = visible
        else:
            sensitive = operation == 'enable'
            current.sensitive = sensitive
        assessment = []
        result = ns['_vnf_live_button_action'](chosen.action, 'adapter-only-name', locator, binding_assessment=assessment)
        expected = visible and sensitive
        assert result is (current.action if expected else None)
        assert assessment == (['unverified'] if expected else [])


@pytest.mark.parametrize('change', ['unknown_target', 'unknown_ancestor', 'moved_ancestor', 'ancestor_type', 'legacy_locator'])
def test_count_change_requires_known_native_route_when_widget_is_rebuilt(change):
    ns, root, box, chosen, peer, locator = surface()
    if change == 'unknown_target':
        chosen._location = None
        locator = ns['_vnf_button_locator'](chosen, 'panel')
    current = Button('North', chosen.action)
    current._location = chosen._location
    replacement_box = Container(current, peer, Text('tip'))
    if change == 'unknown_ancestor': root.children[0].children[0] = replacement_box
    elif change in ('moved_ancestor', 'ancestor_type'):
        box._location = ('owned-tooltip.rpy', 4)
        locator = ns['_vnf_button_locator'](chosen, 'panel')
        replacement_box._location = ('owned-tooltip.rpy', 5 if change == 'moved_ancestor' else 4)
        if change == 'ancestor_type': replacement_box = NS(children=replacement_box.children, _location=replacement_box._location)
        root.children[0].children[0] = replacement_box
    else: box.children = replacement_box.children
    if change == 'legacy_locator': locator = locator[:12]
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is None


def test_rebuilt_route_uses_each_native_source_and_type():
    ns, root, box, chosen, peer, locator = surface()
    box._location = ('owned-tooltip.rpy', 4)
    root.children[0]._location = ('owned-tooltip.rpy', 3)
    locator = ns['_vnf_button_locator'](chosen, 'panel')
    current = Button('North', chosen.action)
    current._location = chosen._location
    rebuilt_box = Container(current, peer, Text('tip'))
    rebuilt_box._location = box._location
    rebuilt_if = ShowIf(True, rebuilt_box)
    rebuilt_if._location = root.children[0]._location
    root.children = [rebuilt_if]
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is current.action


@pytest.mark.parametrize('change', [None, 'nested_unknown', 'replaced_screen', 'extra_root_child', 'wrong_child_type', 'child_mismatch', 'ambiguous_loop'])
def test_native_screen_generated_child_rebuild_has_exact_ownership(change):
    ns, root, box, chosen, peer, locator = surface()
    # SDK6/7/8 ScreenDisplayable.update creates a fresh default_fixed and
    # stores it as both .child and the sole .children element each update.
    box._location = ('owned-tooltip.rpy', 4)
    root.children = [Container(box)]
    root.child = root.children[0]
    if change == 'ambiguous_loop':
        peer.children[0].text = ['North']
        peer._location = chosen._location
    locator = ns['_vnf_button_locator'](chosen, 'panel')
    current = Button('North', chosen.action)
    current._location = chosen._location
    current_box = Container(current, peer, Text('tip'))
    current_box._location = None if change == 'nested_unknown' else box._location
    default_fixed = Container(current_box)
    if change == 'wrong_child_type': default_fixed = NS(children=[current_box])
    root.children = [default_fixed]
    if change != 'child_mismatch': root.child = default_fixed
    if change == 'extra_root_child': root.children.append(Text('unexpected'))
    if change == 'replaced_screen':
        replacement = NativeScreen(default_fixed)
        native_screen_roots(ns, lambda: [('panel', replacement)])
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is (None if change else current.action)


@pytest.mark.parametrize('replacement', [False, True])
@pytest.mark.parametrize('unsafe', [None, 'hidden', 'disabled', 'modal'])
@pytest.mark.parametrize('composite', [False, True])
def test_public_control_passive_outline_external_tooltip_and_queued_execution(replacement, unsafe, composite):
    from test_modal_reachability import engine, controls
    e = engine()
    ns = e.ns
    screen = e.add('panel', label='North')
    chosen = screen.child
    chosen._location = ('owned-tooltip.rpy', 10)
    if composite: composite_source(chosen, ('owned-tooltip.rpy', 10))
    box = Container(chosen, Button('South', CustomAction('south')))
    box._location = ('owned-tooltip.rpy', 4)
    visible = ShowIf(True, box)
    visible._location = ('owned-tooltip.rpy', 3)
    screen.child = Container(visible)
    screen.children = [screen.child]
    # A fresh arbitrary action uses no value/field semantic comparison.
    class FreshAction:
        def __call__(self): e.calls.append('North')
    chosen.action = FreshAction()
    public = controls(e.publish(rename='adapter display name'))
    north_id = next(iid for label, iid in public if label == 'North')
    module = parse_shim_python()
    exec_shim_nodes([function_node(module, name) for name in (
        '_vnf_show_button_outline', '_vnf_button_outline_geometry',
        '_vnf_execute_button_observation')], ns)
    player = ns['vnf_player']
    player.observation_delay_clicks = True
    player.click_delay_speed = player.click_delay_offset = 0
    player.lock_input_during_observation = False
    ns['_vnf_client']._closed = False
    ns['_vnf_runtime'].button_outline_displayable = None
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['renpy'].config.screen_width = ns['renpy'].config.screen_height = 100
    highlight_calls = []
    def external_tooltip(entry):
        highlight_calls.append(entry.widget)
        screen.child = Container(visible)
        screen.children = [screen.child]
        if replacement:
            current = Button('North', FreshAction())
            current._location = chosen._location
            if composite: composite_source(current, chosen._main._location)
            box.children[0] = current
        box.children.append(Text('Tooltip'))
    focus = NS(widget=chosen, x=1, y=1, w=10, h=10)
    ns['renpy'].display.focus.focus_list = [focus]
    ns['renpy'].display.focus.change_focus = lambda *a, **kw: pytest.fail('passive observation changed focus')
    ns['_vnf_move_mouse'] = lambda *a, **kw: pytest.fail('passive observation moved pointer')
    ns['_vnf_cmd_act']('act', dict(id=north_id, nonce='tooltip-click'))
    assert highlight_calls == []
    assert len(box.children) == 2
    # A real external redraw can still introduce tooltip siblings during the
    # delay. Passive viewer feedback itself must not run hovered callbacks.
    external_tooltip(focus)
    assert highlight_calls == [chosen]
    assert len(box.children) == 3
    assert e.calls == []
    if unsafe == 'hidden': visible.condition = False
    elif unsafe == 'disabled': box.children[0].sensitive = False
    elif unsafe == 'modal': e.add('cover', modal=True)
    e.p.env['now'] += 1
    ns['_vnf_execute_button_observation']()
    ns['_vnf_execute_native_action_once']()
    permitted = unsafe is None  # Default compatibility, explicitly unverified below.
    assert e.calls == (['North'] if permitted else [])
    assert ns['_vnf_runtime']._vnf_native_action_queue is None
    endings = [ev for ev in e.p.events if ev.get('nonce') == 'tooltip-click'
               and ev.get('execution_pending') is False]
    assert len(endings) == 1
    assert endings[0]['success'] is permitted
    if permitted:
        assert endings[0]['binding_validation'] == 'unverified'
        assert endings[0]['binding_counts']['unverified_executions'] == 1


@pytest.mark.parametrize('change', [None, 'detached', 'foreign', 'not_a_part', 'wrong_main_type', 'wrong_source', 'unknown_source', 'outer_type'])
def test_native_composite_source_must_belong_to_the_live_button(change):
    ns, root, box, chosen, peer, _ = surface()
    location = chosen._location
    composite_source(chosen, location)
    locator = ns['_vnf_button_locator'](chosen, 'panel')
    current = composite_source(Button('North', chosen.action), location)
    if change in ('detached', 'foreign'):
        current._main = chosen._main if change == 'foreign' else Text('North')
        current._main._location = location
        current._composite_parts = [current._main]
    elif change == 'not_a_part': current._composite_parts = []
    elif change == 'wrong_main_type':
        current._main = type('OtherText', (), {} )()
        current._main.text = ['North']
        current._main._location = location
        current._composite_parts = current.children = [current._main]
    elif change == 'wrong_source': current._main._location = ('owned-tooltip.rpy', 99)
    elif change == 'unknown_source': current._main._location = None
    elif change == 'outer_type':
        current = composite_source(type('OtherButton', (Button,), {})('North', chosen.action), location)
    box.children = [current, peer, Text('Tooltip')]
    assert ns['_vnf_live_button_action'](chosen.action, 'panel', locator) is (None if change else current.action)


@pytest.mark.parametrize('reordered', [False, True])
@pytest.mark.parametrize('tooltip', [False, True])
def test_composite_source_duplicate_loops_still_refuse(reordered, tooltip):
    ns = shim()
    ns['vnf_player'].strict_action_bindings = True
    def make(value):
        return composite_source(Button('Pick', CustomAction(value)), ('owned-loop.rpy', 10))
    original = [make(0), make(1), make(2)]
    root = NativeScreen(*original)
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](original[1], 'panel')
    root.children = [make(i) for i in ((0,2,1) if reordered else (0,1,2))]
    if tooltip: root.children.append(Text('Tip'))
    assert ns['_vnf_live_button_action'](original[1].action, 'panel', locator) is None


@pytest.mark.parametrize('kept', [False, True])
@pytest.mark.parametrize('equal_items', [False, True])
def test_rebuilt_item_button_needs_its_whole_action_proven(kept, equal_items):
    """A shared return code, or an equal item, does not name the taken item."""
    ns = shim()
    compared = []
    class Item:
        def __eq__(self, other):
            compared.append(other)
            return equal_items
        __hash__ = object.__hash__
    class Take:
        def __init__(self, item): self.item = item
    def row(action):
        button = Button('Pick', action)
        button._location = ('owned-grid.rpy', 12)
        return button
    rope, sword, potion = Item(), Item(), Item()
    def click(old, new, chosen=0):
        root = NativeScreen(*map(row, old))
        native_screen_roots(ns, lambda: [('panel', root)])
        button = root.children[chosen]
        locator = ns['_vnf_button_locator'](button, 'panel')
        root.children = [Text('tooltip'), *map(row, new)]
        return ns['_vnf_live_button_action'](button.action, 'panel', locator)
    first = rope if kept else sword
    assert click([[Take(rope), Return(True)], [Take(sword), Return(True)]],
                 [[Take(first), Return(True)], [Take(potion), Return(False)]]) is None
    result = click([Return(rope), Return(sword)], [Return(first), Return(potion)])
    assert (result.value is rope) if kept else result is None
    assert not compared  # Deciding never asks the game whether two items match.


@pytest.mark.parametrize('chosen', [0, 1])
@pytest.mark.parametrize('rebuilt', [False, True])
@pytest.mark.parametrize('after', ['moved', 'one_row_gone'])
def test_tooltip_replacing_a_footer_does_not_shift_the_clicked_row(chosen, rebuilt, after):
    """The same number of children does not mean they stand where they did."""
    ns = shim()
    def row(item):
        button = Button('Pick', CustomAction(item))
        button._location = ('owned-grid.rpy', 12)
        return button
    rows = [row('rope'), row('sword')]
    root = NativeScreen(*rows, Text('footer'))
    native_screen_roots(ns, lambda: [('panel', root)])
    action = rows[chosen].action
    locator = ns['_vnf_button_locator'](rows[chosen], 'panel')
    if rebuilt:
        rows = [row('rope'), row('sword')]
    root.children = ([Text('tooltip'), *rows] if after == 'moved'
                     else [rows[1], Text('tooltip'), Text('footer')])
    result = ns['_vnf_live_button_action'](action, 'panel', locator)
    survives = not rebuilt and (after == 'moved' or chosen == 1)
    assert result is (action if survives else None)


def test_loop_growing_from_one_row_does_not_pass_the_click_to_the_new_one():
    """A second item takes the footer's place, so the count stays the same."""
    ns = shim()
    def row(item):
        button = Button('Pick', CustomAction(item))
        button._location = ('owned-grid.rpy', 12)
        return button
    rope = row('rope')
    root = NativeScreen(rope, Text('footer'))
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](rope, 'panel')
    root.children = [row('sword'), row('rope')]
    assert ns['_vnf_live_button_action'](rope.action, 'panel', locator) is None
    root.children = [row('sword'), rope]
    assert ns['_vnf_live_button_action'](rope.action, 'panel', locator) is rope.action


def test_direct_native_location_wins_over_composite_main_location():
    ns, root, box, chosen, peer, _ = surface()
    composite_source(chosen, ('owned-tooltip.rpy', 99))
    chosen._location = ('owned-tooltip.rpy', 10)
    assert ns['_vnf_displayable_source_location'](chosen) == chosen._location
