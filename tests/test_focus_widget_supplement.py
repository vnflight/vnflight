"""Complete scraper -> bridge -> public projection for focus supplementation."""
import ast
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from screen_snapshot_helpers import snapshot_pipeline, Container, Button, Return
from test_shim_static import shim_nodes, load_shim_functions
from vnflight.format import build_state_data, format_state_text, button_for_display_index


class Function:
    def __init__(self, value):
        self.value = value


def focused_menu(widgets, focus_widgets, transform=None):
    f = snapshot_pipeline()
    exec(compile(ast.Module(body=shim_nodes(
        '_vnf_is_generic_game_menu_showing', '_vnf_get_focus_screen_name'), type_ignores=[]),
        '<actual focus provenance>', 'exec'), f.ns)
    f.p.contexts[-1]._menu = True
    f.ns['renpy'].context = lambda: f.p.contexts[-1]
    f.ns['renpy'].exports.current_interact_type = lambda: 'misc'
    if transform is not None:
        f.ns['_vnf_screen_transforms'] = [(50, transform)]
    root = Container(*widgets)
    root.modal = False
    f.p.screens['menu'] = root
    f.ns['renpy'].display.focus.focus_list = [NS(widget=w, arg=None, screen=NS(screen_name=('menu',)))
                                            for w in focus_widgets]
    f.ns['_vnf_scrape_visible_screens'](force=True)
    state = f.reader.state()
    public = format_state_text(build_state_data(state), fmt='json')
    return f, state['game_state']['interactions'], public


def test_same_multiline_widget_is_not_republished_with_normalized_label():
    widget = Button('Alpha\nBeta', Function('owned'))
    f, rows, public = focused_menu([widget], [widget])
    assert [row['display_label'] for row in rows] == ['Alpha\nBeta']
    assert public['buttons']['navigation'] == ['Alpha\nBeta']
    assert public['controls'] == []


def assert_numbered_binding(f, public, number, widget):
    data = build_state_data(f.reader.state())
    projected = button_for_display_index(data['buttons'], number, data.get('_button_categories'))
    shown = next(row for row in public['controls'] if row['number'] == number)
    assert projected['id'] == shown['id']
    raw = f.ns['_vnf_runtime']._vnf_interaction_raw_refs[shown['id']]
    assert raw[0] is widget
    assert raw[1] is widget.action


@pytest.mark.parametrize('second_label', ['[Same]', '[Other]'])
def test_partial_tree_retains_distinct_focus_widget_without_changing_categories(second_label):
    first = Button('[Same]', Return('first'))
    second = Button(second_label, Return('second'))
    f, rows, public = focused_menu([first], [first, second, second])
    assert len(rows) == 2
    assert len({row['id'] for row in rows}) == 2
    refs = f.ns['_vnf_runtime']._vnf_interaction_raw_refs
    assert {id(refs[row['id']][0]) for row in rows} == {id(first), id(second)}
    # The existing tree Return is compact navigation in this generic menu;
    # the supplemented Return already carries the choices category. Both the
    # same-label and differently labelled controls retain that policy.
    assert public['buttons']['navigation'] == ['[Same]']
    assert [row['number'] for row in public['controls']] == [1]
    assert_numbered_binding(f, public, 1, second)


def test_distinct_same_label_focus_controls_keep_both_public_numbers():
    first, second = Button('[Same]', Return('first')), Button('[Same]', Return('second'))
    f, rows, public = focused_menu([], [first, second, first, second])
    assert len(rows) == 2
    assert len({row['id'] for row in rows}) == 2
    assert [row['number'] for row in public['controls']] == [1, 2]
    assert_numbered_binding(f, public, 1, first)
    assert_numbered_binding(f, public, 2, second)


def test_same_disabled_widget_does_not_gain_a_focus_control():
    widget = Button('[Locked]', Return('locked'), sensitive=False)
    f, rows, public = focused_menu([widget], [widget, widget])
    assert len(rows) == 1
    assert rows[0]['disabled'] is True
    assert public['controls'] == []


def test_widget_identity_uses_locator_fallback_and_not_label_or_equality():
    same, distinct = Button('Equal', Return('first')), Button('Equal', Return('second'))
    root = Container(same, distinct)
    f = snapshot_pipeline()
    ns = load_shim_functions('_vnf_focus_fallback_existing_widgets', namespace=f.ns)
    locate = ns['_vnf_button_locator']
    first = locate(same, 'menu', root=root, input_snapshot=([], []))
    second = locate(distinct, 'menu', root=root, input_snapshot=([], []))
    assert first[0] == second[0] == 'menu'
    assert first[3] is same and second[3] is distinct
    result = ns['_vnf_focus_fallback_existing_widgets']([
        {'label': 'Equal', '_displayable': same, '_native_locator': second},
        {'label': 'Wrong label', '_native_locator': first},
        {'label': 'Wrong label', '_native_locator': second},
        {'label': 'Equal'}, None])
    assert result == {id(same), id(distinct)}
    for invalid in [None, 'menu', {'widget': same}] + [first[:n] for n in range(4)]:
        assert ns['_vnf_focus_fallback_existing_widgets']([{'_native_locator': invalid}]) == set()


@pytest.mark.parametrize('extra_widget', [False, True])
def test_actual_scraper_locator_survives_adapter_label_changes(extra_widget):
    first = Button('Alpha\nBeta', Function('first'))
    second = Button('Alpha\nBeta', Function('second'))
    def adapter(screens):
        for screen in screens:
            for row in screen['buttons']:
                if row.get('_displayable') is first:
                    assert row['_native_locator'][3] is first
                    row['label'] = 'Adapter name'
        return screens
    f, rows, public = focused_menu([first], [first, second] if extra_widget else [first], adapter)
    expected = ['Adapter name', 'Alpha Beta'] if extra_widget else ['Adapter name']
    assert [row['display_label'] for row in rows] == expected
    assert public['buttons']['navigation'] == expected
    assert len({row['id'] for row in rows}) == len(expected)


@settings(max_examples=30, deadline=None)
@given(labels=st.lists(st.sampled_from(['Alpha\nBeta', 'Alpha Beta', '[Same]']), min_size=1, max_size=5),
       drawn=st.integers(min_value=0, max_value=5), repeat=st.integers(min_value=1, max_value=3))
def test_focus_additions_follow_widget_identity_oracle(labels, drawn, repeat):
    widgets = [Button(label, Return(i)) for i, label in enumerate(labels)]
    count = min(drawn, len(widgets))
    f, rows, public = focused_menu(widgets[:count], widgets * repeat)
    refs = f.ns['_vnf_runtime']._vnf_interaction_raw_refs
    assert len(rows) == len(widgets)
    assert {id(refs[row['id']][0]) for row in rows} == {id(w) for w in widgets}
    assert len({row['id'] for row in rows}) == len(widgets)
    assert [row['number'] for row in public['controls']] == list(range(1, len(widgets) - count + 1))
    for number, widget in enumerate(widgets[count:], 1):
        assert_numbered_binding(f, public, number, widget)


def focused_story(focus):
    """Focus fallback outside a game menu: (widget, provenance screen) pairs."""
    f = snapshot_pipeline()
    exec(compile(ast.Module(body=shim_nodes(
        '_vnf_is_generic_game_menu_showing', '_vnf_get_focus_screen_name'), type_ignores=[]),
        '<actual focus provenance>', 'exec'), f.ns)
    f.p.contexts[-1]._menu = False
    f.ns['renpy'].context = lambda: f.p.contexts[-1]
    f.ns['renpy'].display.focus.focus_list = [NS(widget=w, arg=None, screen=NS(screen_name=(screen,)))
                                            for w, screen in focus]
    f.ns['_vnf_scrape_visible_screens'](force=True)
    return f.reader.state()['game_state']['interactions']


def test_image_only_quick_menu_focus_widget_is_not_a_control():
    # Slay the Princess: an unlabelled quick-menu image button (auto-forward
    # toggle) entered the story menu as "[unlabelled]" plus a right-click row
    # whenever it held focus, and numbered acts refused as "decision changed".
    toggle, history = Button('', Function('afm')), Button('History', Function('history'))
    story = Button('[Take the blade.]', Return('blade'))
    rows = focused_story([(story, 'choice'), (toggle, 'quick_menu'), (history, 'quick_menu')])
    labels = [row['display_label'] for row in rows]
    assert '[unlabelled]' not in labels and not any('right click' in label for label in labels)
    assert '[Take the blade.]' in labels and 'History' in labels


def test_image_only_focus_widget_elsewhere_still_publishes():
    hotspot = Button('', Function('hotspot'))
    rows = focused_story([(hotspot, 'map')])
    assert [row['display_label'] for row in rows] == ['[unlabelled]']
