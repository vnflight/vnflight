"""Inferred names are opt-in; display policy must not change act identity."""
from types import SimpleNamespace as NS

import pytest

from test_autoskip_handover import Button
from test_author_control_text import author_environment
from test_modal_reachability import engine as base_engine
from test_shim_static import _launch_file_namespace, exec_shim_nodes, load_shim_functions, shim_nodes
from vnflight.setting_types import SETTING_TYPES


def engine():
    e = base_engine()
    # The general action fixture suppresses this optional source. Exercise its
    # real implementation here, including Jump/Start/ShowMenu hints.
    exec_shim_nodes(shim_nodes('_vnf_action_label_hint', '_vnf_labelize_action_identifier'),
                    e.ns['_vnf_button_label'].__globals__)
    return e


class Action:
    def __init__(self, value, calls):
        self.value, self.calls = value, calls

    def __call__(self):
        self.calls.append(self.value)


@pytest.mark.parametrize('infer', [False, True])
def test_two_unlabelled_controls_keep_distinct_native_targets(infer):
    e = engine()
    author_environment(e)
    e.ns['vnf_player'].infer_control_labels = infer
    root = e.add('panel')
    root.children = [Button('', Action(value, e.calls)) for value in ('north', 'south')]
    root.child = root.children[0]
    public = e.publish()
    controls = public['controls']
    assert [row['label'] for row in controls] == (
        ['[north]', '[south]'] if infer else ['[unlabelled]', '[unlabelled]'])
    assert len({row['id'] for row in controls}) == 2
    # Ambiguous neutral text is not evidence of which control the agent meant.
    if not infer:
        found, tied, _ = e.ns['_vnf_match_control_label']('[unlabelled]', controls)
        assert found is None and len(tied) == 2
    e.act(controls[1]['id'])
    assert e.calls == ['south']


@pytest.mark.parametrize('kind, inferred', [
    ('value', '[secret_route]'), ('jump', 'Secret Route'), ('image', '[Image: secret-route.png]'),
])
@pytest.mark.parametrize('infer', [False, True])
def test_internal_identifiers_require_explicit_opt_in(kind, inferred, infer):
    e = engine()
    author_environment(e)
    # Missing configuration has the same safe default as False.
    if infer:
        e.ns['vnf_player'].infer_control_labels = True
    root = e.add('panel')
    widget = root.child
    widget.children[0].text = ['']
    if kind == 'value':
        widget.action = Action('secret_route', e.calls)
    elif kind == 'jump':
        class Jump:
            label = 'secret_route'
        widget.action = Jump()
    else:
        class ImageButton(Button):
            pass
        e.ns['renpy'].display.behavior.ImageButton = ImageButton
        widget = ImageButton('', widget.action)
        widget.state_children = {'idle_': NS(filename='secret-route.png')}
        root.child, root.children = widget, [widget]
    provenance = {}
    label = e.ns['_vnf_button_label'](widget, widget.action, type(widget).__name__, provenance=provenance)
    assert label == (inferred if infer else '')
    assert provenance['_label_source'] == (
        {'value': 'action_value', 'jump': 'action_hint', 'image': 'image'}[kind] if infer else 'unlabelled')
    assert e.publish()['controls'][0]['label'] == (inferred if infer else '[unlabelled]')


@pytest.mark.parametrize('infer', [False, True])
@pytest.mark.parametrize('source', ['text', 'alt', 'tooltip'])
def test_visible_or_author_text_wins_in_both_modes(infer, source):
    e = engine()
    author_environment(e)
    e.ns['vnf_player'].infer_control_labels = infer
    root = e.add('panel', label='Visible label')
    widget = root.child
    widget.action = Action('secret_route', e.calls)
    if source != 'text':
        widget.children[0].text = ['']
        if source == 'alt':
            widget.style.alt = 'Author label'
        else:
            widget._get_tooltip = lambda: 'Author label'
    assert e.publish()['controls'][0]['label'] == ('Visible label' if source == 'text' else 'Author label')


def test_config_default_and_set_are_explicit_and_typed(tmp_path):
    ns, _ = _launch_file_namespace(tmp_path)
    config = ns['VNFPlayerConfig']()
    assert config.infer_control_labels is False
    assert SETTING_TYPES['infer_control_labels'] == 'bool'
    ns = load_shim_functions('_vnf_set_config_key', '_vnf_setting_schema',
                             namespace={'vnf_player': config})
    assert ns['_vnf_setting_schema']()['infer_control_labels'] == ('bool', None, None, True)
    assert ns['_vnf_set_config_key']('infer_control_labels', 'true') == (False, True)
    assert ns['_vnf_set_config_key']('infer_control_labels', 'false') == (True, False)
    with pytest.raises(ValueError):
        ns['_vnf_set_config_key']('infer_control_labels', 'perhaps')
    assert config.infer_control_labels is False


def test_policy_switch_refuses_a_stale_target_until_republished():
    e = engine()
    author_environment(e)
    player = e.ns['vnf_player']
    player.infer_control_labels = True
    root = e.add('panel')
    root.child.children[0].text = ['']
    root.child.action = Action('secret_route', e.calls)
    old = e.publish()['controls'][0]
    player.infer_control_labels = False
    e.act(old['id'])
    assert e.calls == []
    fresh = e.publish()['controls'][0]
    assert fresh['label'] == '[unlabelled]'
    e.act(fresh['id'])
    assert e.calls == ['secret_route']


@pytest.mark.parametrize('infer', [False, True])
@pytest.mark.parametrize('source', ['jump', 'alt', 'tooltip', 'none', 'hidden_child'])
def test_focus_only_controls_use_the_same_label_policy_and_native_binding(infer, source):
    from test_own_modal_choice_publication import install_scraper
    from test_visible_action_scrape import ShowIf, Text

    e = engine()
    scrape = install_scraper(e)
    author_environment(e)
    exec_shim_nodes(shim_nodes('_vnf_is_generic_game_menu_showing', '_vnf_get_focus_screen_name'), e.ns)
    e.p.contexts[-1]._menu = True
    e.ns['vnf_player'].infer_control_labels = infer
    root = e.add('menu')
    root.child, root.children = None, []  # opaque native renderer
    root.screen_name = ('menu',)

    class Jump:
        label = 'secret_route'
        def __call__(self):
            e.calls.append('secret_route')

    widget = Button('', Jump())
    if source == 'alt':
        widget.style.alt = 'Author label'
    elif source == 'tooltip':
        widget._get_tooltip = lambda: 'Author tooltip'
    elif source == 'hidden_child':
        widget.children = [ShowIf(False, Text('Hidden route name'))]
        widget.child = widget.children[0]
    elif source == 'none':
        # A native Return has no hint and must still receive a placeholder.
        from test_visible_action_scrape import Return
        widget.action = Return(None)

    e.ns['renpy'].display.focus.focus_list = [NS(widget=widget, arg=None,
        screen=root)]
    scrape()
    state = e.p.bridge.get_state()
    rows = state['game_state']['interactions']
    assert len(rows) == 1
    expected = {'alt': 'Author label', 'tooltip': 'Author tooltip'}.get(source,
        'Secret Route' if infer and source != 'none' else '[unlabelled]')
    assert rows[0]['display_label'] == expected
    if expected == '[unlabelled]' and source != 'none':
        assert rows[0].get('category') != 'choices'
        assert 'CHOICES' not in str(state.get('pending', ''))
    assert 'Hidden route name' not in str(state)
    binding = e.ns['_vnf_runtime']._vnf_interaction_raw_refs[rows[0]['id']]
    assert binding[0] is widget and binding[1] is widget.action
    if source != 'none':
        e.act(rows[0]['id'])
        assert e.calls == ['secret_route'], [(row.get('error'), row.get('reason')) for row in e.p.events[-2:]]
