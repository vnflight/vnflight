"""Occurrence identity and selected action binding are independent checks."""
from types import SimpleNamespace as NS

from hypothesis import given, settings, strategies as st
import pytest

from test_visible_action_scrape import (
    shim, scrape, Button, Container, ShowIf, Return, ChoiceReturn,
    NativeScreen, native_screen_roots,
)


class CustomAction:
    def __init__(self, value): self.value = value


class Function:
    def __init__(self): self.function, self.arguments = lambda: None, [object()]


@settings(max_examples=60, deadline=None)
@given(visible=st.booleans(), sensitive=st.booleans(), replacement=st.booleans(),
       renamed=st.booleans(), action_kind=st.sampled_from(['custom', 'function', 'return']))
def test_rebuilt_live_widget_requires_a_provable_action_binding(
        visible, sensitive, replacement, renamed, action_kind):
    ns = shim()
    ns['vnf_player'].strict_action_bindings = True
    make = {'custom': lambda:CustomAction('chosen'), 'function':Function,
            'return': lambda:Return('chosen')}[action_kind]
    original = Button('Native label', make())
    root = NativeScreen(ShowIf(True, original))
    current = [root]
    ns['renpy'].exports.get_screen = lambda tag:current[0] if tag == 'nvl' else None
    ns['_vnf_get_showing_screens'] = lambda:[('nvl', current[0])]
    native_screen_roots(ns, lambda: [('nvl', current[0])])
    locator = ns['_vnf_button_locator'](original, 'nvl')
    fresh = Button('Native label', make(), sensitive)
    root.children[0] = ShowIf(visible, fresh)
    if replacement: current[0] = NativeScreen(ShowIf(visible, fresh))
    result = ns['_vnf_live_button_action'](
        original.action, 'tutorialtooltips' if renamed else 'nvl', locator)
    supported_binding = action_kind == 'return'
    assert result is (fresh.action if visible and sensitive and not replacement and supported_binding else None)


@pytest.mark.parametrize('change', ['label', 'return', 'route', 'action_type'])
def test_locator_never_retargets_a_changed_row(change):
    ns = shim()
    original = Button('Chosen', Return('chosen'))
    root = NativeScreen(original)
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](original, 'panel')
    fresh = Button('Chosen', Return('chosen'))
    if change == 'label': fresh.children[0].text = ['Other']
    if change == 'return': fresh.action = Return('other')
    if change == 'action_type': fresh.action = Function()
    root.children = [Container(fresh)] if change == 'route' else [fresh]
    assert ns['_vnf_live_button_action'](original.action, 'panel', locator) is None


def test_shared_action_and_identical_labels_still_select_only_the_bound_widget():
    ns = shim()
    shared = Function()
    first, second = Button('Same', shared), Button('Same', shared)
    root = NativeScreen(first, second)
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](second, 'panel')
    root.children = [Button('Same', shared), Button('Same', shared)]
    assert ns['_vnf_live_button_action'](shared, 'panel', locator) is root.children[1].action
    root.children[1].sensitive = False
    assert ns['_vnf_live_button_action'](shared, 'panel', locator) is None


@pytest.mark.parametrize('locations', [True, False])
@pytest.mark.parametrize('mutation', ['remove', 'insert', 'swap', 'rebuild'])
def test_identical_function_rows_cannot_slide_into_a_bound_route(locations, mutation):
    ns = shim()
    ns['vnf_player'].strict_action_bindings = True
    first, second = Button('Same', Function()), Button('Same', Function())
    if locations:
        first._location, second._location = ('screen.rpy', 10), ('screen.rpy', 11)
    root = NativeScreen(first, second)
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](first, 'panel')
    if mutation == 'remove': root.children = [second]
    elif mutation == 'insert': root.children.insert(0, Button('Same', Function()))
    elif mutation == 'swap': root.children = [second, first]
    else:
        fresh = Button('Same', Function())
        if locations: fresh._location = first._location
        root.children[0] = fresh
    result = ns['_vnf_live_button_action'](first.action, 'panel', locator)
    # A source statement cannot prove the binding of a fresh opaque action.
    assert result is None


@pytest.mark.parametrize('reordered', [False, True])
def test_explicit_widget_id_disambiguates_rebuilt_loop_rows(reordered):
    ns = shim()
    first, second = Button('Same', Function()), Button('Same', Function())
    first._location = second._location = ('screen.rpy', 10)
    root = NativeScreen(first, second)
    root.widgets = {'first': first, 'second': second}
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](first, 'panel')
    fresh_first, fresh_second = Button('Same', first.action), Button('Same', second.action)
    fresh_first._location = fresh_second._location = ('screen.rpy', 10)
    root.widgets = {'first': fresh_first, 'second': fresh_second}
    root.children = [fresh_second, fresh_first] if reordered else [fresh_first, fresh_second]
    assert ns['_vnf_live_button_action'](first.action, 'panel', locator) is (None if reordered else fresh_first.action)


def test_equal_count_same_location_function_loop_reorder_refuses():
    ns = shim()
    from sdk_action_bindings import install
    sdk = install(ns)
    def selected(value): pass
    first, second = Button('Same', sdk.Function(selected, 1)), Button('Same', sdk.Function(selected, 2))
    first._location = second._location = ('screen.rpy', 10)
    root = NativeScreen(first, second)
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](first, 'panel')
    root.children = [Button('Same', sdk.Function(selected, 2)), Button('Same', sdk.Function(selected, 1))]
    for row in root.children: row._location = first._location
    assert ns['_vnf_live_button_action'](first.action, 'panel', locator) is None


@settings(max_examples=70, deadline=None)
@given(data=st.data(), count=st.integers(1, 5), ids=st.booleans())
def test_generated_loop_reorder_and_visibility_never_execute_another_semantic_row(data, count, ids):
    ns = shim()
    from sdk_action_bindings import install
    sdk = install(ns)
    def selected_effect(value): pass
    order = data.draw(st.permutations(tuple(range(count))))
    selected = data.draw(st.integers(0, count - 1))
    initial_visible = data.draw(st.lists(st.booleans(), min_size=count, max_size=count))
    final_visible = data.draw(st.lists(st.booleans(), min_size=count, max_size=count))
    initial_visible[selected] = True
    def make(identity):
        button = Button('Same', sdk.Function(selected_effect, identity))
        button.action.semantic_id = identity
        button._location = ('loop.rpy', 10)
        return button
    original = [make(i) for i in range(count)]
    root = NativeScreen(*(ShowIf(initial_visible[i], button) for i, button in enumerate(original)))
    if ids: root.widgets = {str(i):button for i, button in enumerate(original)}
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](original[selected], 'panel')
    live = [make(i) for i in order]
    for identity, button in zip(order, live):
        button.action = original[identity].action
    root.children = [ShowIf(final_visible[i], button) for i, button in zip(order, live)]
    if ids: root.widgets = {str(i):button for i, button in zip(order, live)}
    result = ns['_vnf_live_button_action'](original[selected].action, 'panel', locator)
    if result is not None:
        assert result.semantic_id == selected and final_visible[selected]
    expected_live = order[selected] == selected and final_visible[selected]
    assert (result is not None) == expected_live


def test_widget_sensitivity_override_is_authoritative():
    ns = shim()
    original = Button('Override', Function(), True)
    root = NativeScreen(original)
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    ns['renpy'].exports.is_sensitive = lambda action:False
    locator = ns['_vnf_button_locator'](original, 'panel')
    assert ns['_vnf_live_button_action'](original.action, 'panel', locator) is original.action


def test_canonical_hidden_choice_label_survives_adapter_relabel():
    ns = shim()
    action = ChoiceReturn(1)
    action.label = 'Native choice'
    root = ShowIf(False, Button('Native choice', action))
    ns['renpy'].exports.get_screen = lambda tag:root if tag == 'choice' else None
    ns['_vnf_get_showing_screens'] = lambda:[]
    menu = dict(value_map={1:1}, choices=[dict(index=1, label='Adapter: Native choice',
                                            _native_choice_label='Native choice')])
    assert ns['_vnf_hidden_menu_indices'](menu) == {1}
    root.condition = True
    assert ns['_vnf_hidden_menu_indices'](menu) == set()


def test_raw_locator_is_not_rebuilt_from_adapter_display_fields():
    from test_shim_static import load_shim_functions
    ns = shim()
    ns = load_shim_functions('_vnf_build_action_list', '_vnf_build_interactions', namespace=ns)
    original = Button('Native label', Function())
    root = NativeScreen(original)
    ns['renpy'].exports.get_screen = lambda tag:root if tag == 'nvl' else None
    ns['_vnf_get_showing_screens'] = lambda:[('nvl', root)]
    native_screen_roots(ns, lambda: [('nvl', root)])
    row = scrape(ns, root)['buttons'][0]
    row['screen'] = 'nvl'
    row['_native_locator'] = ns['_vnf_button_locator'](original, 'nvl', root, row['_path'])
    row.update(screen='tutorialtooltips', label='Tutorial: explained')
    actions, context = ns['_vnf_build_action_list']([], [row], [])
    assert actions[0]['_native_locator'] is row['_native_locator']
    ns.update(_vnf_alias_providers=[], _vnf_interaction_type_map={},
              _vnf_normalize_quotes=lambda value:value,
              _vnf_category_rules=[], _vnf_categorize_action=lambda a:'button')
    interactions = ns['_vnf_build_interactions'](actions)
    raw = ns['_vnf_runtime']._vnf_interaction_raw_refs[interactions[0]['id']]
    fresh = Button('Native label', original.action)
    root.children[0] = fresh
    assert ns['_vnf_live_button_action'](raw[1], raw[3], raw[4]) is fresh.action


@pytest.mark.parametrize('visible', [False, True])
@pytest.mark.parametrize('highlighted', [False, True])
def test_delayed_setup_rebuild_uses_native_locator_and_hidden_setup_cannot_run(visible, highlighted):
    from test_shim_static import load_shim_functions
    ns = shim()
    ns = load_shim_functions('_vnf_execute_pre_resolve_steps', '_vnf_match_step_button', namespace=ns)
    now, executed, failures = [10.0], [], []
    original = Button('Setup', Function())
    root = NativeScreen(ShowIf(True, original))
    step = dict(type='click_button', label='Setup', delay=1)
    pre = NS(steps=[step], step_idx=0, step_start=None, step_focus=False, button_only=True)
    ns.update(vnf_player=NS(enabled=True, pre_resolve_step_delay=1),
              _vnf_preresolve=pre, _vnf_time_module=NS(time=lambda:now[0]), _vnf_elapsed_time=lambda:now[0],
              _vnf_highlight_button=lambda *args:highlighted,
              _vnf_unblock_mouse=lambda:None,
              _vnf_fail_pre_resolve=lambda error, **kw:failures.append(str(error)),
              _vnf_get_showing_screens=lambda:[('panel', root)])
    ns['renpy'].exports.get_screen = lambda tag:root
    native_screen_roots(ns, lambda: [('panel', root)])
    execution_owners = []
    def run_in_screen(action):
        execution_owners.append(ns['renpy'].current_screen())
        executed.append(action)
    ns['renpy'].run = run_in_screen
    ns['_vnf_execute_pre_resolve_steps']()
    assert step['_native_locator'][0] == 'panel' and not executed
    fresh = Button('Setup', original.action)
    root.children[0] = ShowIf(visible, fresh)
    now[0] = 12.0
    ns['_vnf_execute_pre_resolve_steps']()
    assert executed == ([fresh.action] if visible else [])
    assert bool(failures) is not visible
    assert execution_owners == ([root] if visible else [])


@pytest.mark.parametrize('legacy', [False, True])
def test_native_fixture_retains_real_locator_and_unknown_discovery_refusal(legacy):
    ns = shim()
    button = Button('Chosen', Return('chosen'))
    root = NativeScreen(button)
    native_screen_roots(ns, lambda: [('panel', root)])
    ns['_vnf_screen_input_snapshot'].__globals__['_vnf_is_renpy6'] = legacy
    locator = ns['_vnf_button_locator'](button, 'panel')
    assert locator[:4] == ('panel', root, (0,), button)
    assert locator[10:12] == ('screens', 'panel')
    assert ns['_vnf_live_button_action'](button.action, 'adapter tag', locator) is button.action
    scene_lists = ns['renpy'].exports.scene_lists
    ns['renpy'].exports.scene_lists = lambda: NS(layers={})
    with pytest.raises(RuntimeError, match='Native screen layer is unavailable'):
        ns['_vnf_screen_input_snapshot']()
    assert ns['_vnf_live_button_action'](button.action, 'panel', locator) is None
    ns['renpy'].exports.scene_lists = scene_lists
    assert ns['_vnf_live_button_action'](button.action, 'panel', locator) is button.action
