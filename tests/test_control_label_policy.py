"""Inferred names are opt-in; display policy must not change act identity."""
from types import SimpleNamespace as NS

import pytest

from test_autoskip_handover import Button, Container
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
@pytest.mark.parametrize('source', ['jump', 'alt', 'tooltip', 'none', 'hidden_child', 'unbuilt'])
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
    # A built, opaque renderer exposes the control only through focus.
    # An unbuilt screen cannot yet rule out a masked sibling field.
    root.child = None if source == 'unbuilt' else Container()
    root.children = [] if root.child is None else [root.child]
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
        'Secret Route' if infer and source not in ('none', 'unbuilt') else '[unlabelled]')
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


def test_image_names_sort_by_position_and_follow_the_native_button():
    e = engine()
    author_environment(e)
    root = e.add('panel')
    root.children = [Button('', Action(value, e.calls)) for value in ('south', 'right', 'left')]
    root.child = root.children[0]
    sdk = e.ns['renpy']
    sdk.config.screen_width, sdk.config.screen_height = 800, 600
    sdk.display.focus.focus_list = [
        NS(widget=btn, x=x, y=y, w=40, h=20)
        for btn, (x, y) in zip(root.children, [(400, 490), (120, 40), (10, 40)])]
    actions = e.ns['_vnf_apply_action_transforms'].__globals__
    exec_shim_nodes(shim_nodes('_vnf_position_buttons', '_vnf_standard_action_name', '_vnf_focus_rectangles', '_vnf_cropped_focus_rects'), actions)
    actions['_vnf_action_transforms'].append((999, actions['_vnf_position_buttons']))
    rows = e.publish()['controls']
    assert [r['label'] for r in rows] == ['[image button, top left, x30 y50]',
        '[image button, top left, x140 y50]', '[image button, bottom center, x420 y500]']
    from vnflight.target_matching import control_label_ranked_match
    for match in (e.ns['_vnf_control_label_ranked_match'], control_label_ranked_match):
        assert match('bottom', rows, True)[0] is None
        assert match(rows[1]['label'], rows, True)[0] is rows[1]
    e.act(rows[1]['id'])
    assert e.calls == ['right']
    del root.children[1]
    del sdk.display.focus.focus_list[1]
    assert [r['label'] for r in e.publish()['controls']] == [rows[i]['label'] for i in (0, 2)]


def test_right_click_shares_the_position_name_and_gets_a_separate_badge():
    widget = object()
    row = dict(source='button', label='[unlabelled]', _displayable=widget, screen='board')
    alt = dict(row, label='[unlabelled] (right click)')
    rects = {id(widget): (40, 50, 160, 170)}
    refs = {key: (widget,) for key in ('left', 'right')}
    live = [dict(id=key, source='button', binding_revision=1) for key in refs]
    ns = load_shim_functions('_vnf_position_buttons', '_vnf_standard_action_name', '_vnf_mark_screenshot', namespace={
        'renpy': NS(config=NS(screen_width=200, screen_height=200)),
        '_vnf_runtime': NS(_vnf_current_interactions=live, _vnf_interaction_raw_refs=refs),
        '_vnf_control_label_is_hidden_chrome': lambda row: False,
        '_vnf_act_decision_is_current': lambda marks, row: True,
        '_vnf_focus_rectangles': lambda **kw: rects,
    })
    positioned = ns['_vnf_position_buttons']([row, alt], {})
    assert positioned[1]['label'] == positioned[0]['label'] + ' (right click)'
    badges = []
    def fill(color, box):
        if box[2] == 10 and box[3] == 14:
            badges.append(box[:2])
    image = NS(fill=fill)
    surface = NS(copy=lambda: image, get_size=lambda: (200, 200))
    marks = dict(rows={'left': [1, '1'], 'right': [1, '2']})
    assert ns['_vnf_mark_screenshot'](surface, marks) is image
    assert len(set(badges)) == 2
    badges.clear()
    marks['rows']['right'][0] = 2
    ns['_vnf_mark_screenshot'](surface, marks)
    assert len(badges) == 1


def test_three_full_screen_hit_areas_keep_three_visible_numbers():
    keys = ('one', 'two', 'three')
    refs = {key: (object(),) for key in keys}
    rects = {id(ref[0]): (0, 0, 640, 480) for ref in refs.values()}
    live = [dict(id=key, source='button', binding_revision=1) for key in keys]
    ns = load_shim_functions('_vnf_mark_screenshot', namespace={
        'renpy': NS(config=NS(screen_width=640, screen_height=480)),
        '_vnf_runtime': NS(_vnf_current_interactions=live, _vnf_interaction_raw_refs=refs),
        '_vnf_act_decision_is_current': lambda marks, row: True,
        '_vnf_focus_rectangles': lambda **kw: rects,
    })
    badges = []
    def fill(color, box):
        x, y, w, h = box
        if w > 4 and h > 4:
            badges.append({(i, j) for i in range(x, x+w) for j in range(y, y+h)})
    image = NS(fill=fill)
    surface = NS(copy=lambda: image, get_size=lambda: (640, 480))
    marks = dict(rows={key: [1, str(n)] for n, key in enumerate(keys, 1)})
    assert ns['_vnf_mark_screenshot'](surface, marks) is image
    assert len(badges) == 3
    assert len(set.union(*badges)) == sum(map(len, badges))


@pytest.mark.parametrize("masked", [False, True])
def test_large_panel_keeps_author_labels_unless_a_field_is_masked(masked):
    e = engine()
    author_environment(e)
    e.ns['vnf_player'].infer_control_labels = False
    root = e.add('panel', label='Visible')
    widget = root.child
    widget.children[0].text = ['']
    widget.style.alt = 'Author label'
    root.children = [widget] + [Container() for _ in range(4200)]
    if masked:
        widget.children[0].mask = '*'
    assert e.publish()['controls'][0]['label'] == ('[unlabelled]' if masked else 'Author label')


def test_unreadable_sibling_keeps_visible_label_but_not_inferred_form_text():
    from test_visible_action_scrape import Text
    from test_own_modal_choice_publication import install_scraper
    from vnflight.format import build_state_data, format_state_text
    e = engine()
    scrape = install_scraper(e)
    author_environment(e)
    root = e.add("panel", label="Submit")
    field = Text("test-private")
    field.mask = "*"
    root.child.style.alt = "Entered: test-private"

    class Broken:
        reads = 0

        @property
        def children(self):
            self.reads += 1
            if self.reads == 1:
                raise ValueError("unavailable")
            return [field]

    root.children = [root.child, Broken()]
    scrape()
    result = format_state_text(build_state_data(e.p.bridge.get_state()), fmt="json")
    assert result["controls"][0]["label"] == "Submit"
    assert "test-private" not in repr(result["controls"])


def test_author_label_still_matches_on_large_screen():
    e = engine()
    author_environment(e)
    root = e.add('panel', label='Button')
    widget = root.child
    widget.children[0].text = ['']
    widget.style.alt = 'Author label'
    root.child = Container(widget, *(Container() for _ in range(16400)))
    root.children = [root.child]
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    locator = e.ns['_vnf_button_locator'](widget, 'panel', root, input_snapshot=snapshot)
    assert e.ns['_vnf_live_button_action'](widget.action, 'panel', locator) is widget.action


def test_full_canvas_image_buttons_use_their_own_drawn_masks():
    class Render:
        forward = None
        def __init__(self, children=()):
            self.children = children
            self.focuses = []
        def get_size(self):
            return 640, 480

    class Texture:
        __module__ = "renpy.gl2.gl2texture"
        def get_size(self):
            return 80, 60

    root = Render([])
    buttons = [object() for _ in range(3)]
    def forbidden(*args):
        pytest.fail("No game callback during label discovery")

    for widget, (x, y) in zip(buttons, [(440, 350), (30, 20), (260, 200)]):
        image = Render([(Texture(), x, y, True, True)])
        button = Render([(image, 0, 0, True, True)])
        button.focuses.append((widget, None, 0, 0, 640, 480, 0, 0, button))
        root.children.append((button, 0, 0, True, True))
    focus = [NS(widget=w, x=0, y=0, w=640, h=480) for w in buttons]
    ns = load_shim_functions('_vnf_position_buttons', '_vnf_standard_action_name', '_vnf_focus_rectangles', '_vnf_cropped_focus_rects', namespace={
        'renpy': NS(config=NS(screen_width=640, screen_height=480),
                    display=NS(focus=NS(focus_list=focus), render=NS(screen_render=root, Render=Render))),
        '_vnf_focus_snapshot_is_current': lambda: True,
        '_vnf_control_label_is_hidden_chrome': lambda row: False,
    })
    def labels():
        actions = [dict(source="button", label="[unlabelled]", _displayable=w) for w in buttons]
        return [r["label"] for r in ns["_vnf_position_buttons"](actions, {})]

    assert labels() == ["[image button, top left, x70 y50]", "[image button, middle center, x300 y230]",
                        "[image button, bottom right, x480 y380]"]
    assert ns["_vnf_focus_rectangles"](last_draw=True)[id(buttons[0])] == (440, 350, 520, 410)
    # Legacy renderers keep the full canvas. Losing the texture between
    # state and act must not change the label or the button's row id.
    class Image:
        pass
    owner = Image()
    surface = NS(get_size=lambda: (640, 480), get_bounding_rect=lambda: (440, 350, 80, 60))
    entries = {0: NS(what=owner, surf=surface)}
    ns["renpy"].display.im = NS(Image=Image, cache=NS(cache=entries))
    button = root.children[0][0]
    mask = button.children[0][0]
    mask.render_of = [owner]
    mask.children = [(object(), 0, 0, True, True)]
    for _ in range(2):
        assert labels()[-1] == "[image button, bottom right, x480 y380]"
        entries.clear()
    mask.render_of = [Image()]
    assert "x480" not in repr(labels())
    button.focuses[0] = button.focuses[0][:-1] + (forbidden,)
    root.children[1][0].forward = object()
    root.children[2][0].children.append((Texture(), 0, 0, True, True))
    assert labels() == ["[image button, middle center, x320 y240]"] * 3


def test_digit_label_never_becomes_a_different_rows_id():
    from vnflight.target_matching import control_label_ranked_match
    e = engine()
    rows = [dict(id=str(n), display_label=str(n + 1)) for n in range(1, 4)]
    for match in (e.ns["_vnf_control_label_ranked_match"], control_label_ranked_match):
        assert match("3", rows, True)[0] is rows[1]
        assert match("1", rows, True)[0] is None


@pytest.mark.parametrize("layer,alt", [("screens", None), ("screens", "Option"), ("overlay", None), (None, None)])
def test_called_picker_using_menu_tag_keeps_only_its_own_buttons(layer, alt):
    from test_own_modal_choice_publication import install_scraper
    from vnflight.format import build_state_data, format_state_text

    e = engine()
    scrape = install_scraper(e)
    author_environment(e)
    sdk = e.ns['renpy']
    sdk.config.screen_width, sdk.config.screen_height = 800, 600
    e.ns['_vnf_menu_screens'] = {'menu', 'navigation'}
    sdk.exports.current_interact_type = lambda: 'screen' if layer else 'say'
    e.ns['_vnf_runtime'].called_screen_owner = (e.p.contexts[-1], dict(screen='menu', layer=layer))
    exec_shim_nodes(shim_nodes('_vnf_called_screen_owner'), e.ns)
    root = e.add('menu')
    root.transient = True
    root.screen_name = ('boot_picker',)
    root.children = [Button('', Action(value, e.calls)) for value in ('south', 'north')]
    for widget in root.children:
        widget.action.alt = alt
    root.child = root.children[0]
    e.add('navigation', label='Underlying navigation')
    sdk.display.focus.focus_list = [
        NS(screen=root, widget=btn, arg=None, x=100, y=y, w=180, h=70)
        for btn, y in zip(root.children, [200, 100])]
    actions = e.ns['_vnf_apply_action_transforms'].__globals__
    exec_shim_nodes(shim_nodes('_vnf_position_buttons', '_vnf_standard_action_name', '_vnf_focus_rectangles', '_vnf_cropped_focus_rects'), actions)
    actions['_vnf_action_transforms'].append((999, actions['_vnf_position_buttons']))
    scrape()
    state = e.p.bridge.get_state()
    controls = format_state_text(build_state_data(state), fmt='json')['controls']
    if layer != 'screens':
        assert not controls
        return
    assert [(r['number'], r['label']) for r in controls] == [
        (1, '[image button, top left, x190 y135]'), (2, '[image button, middle left, x190 y235]')]
    if alt:
        assert all(not row.get("description") for row in state["screen"]["buttons"])
    from test_handlers import ScriptedBridgeClient
    from vnflight.handlers import HandlerContext, handle_act
    client = ScriptedBridgeClient(state=state)
    client.set_screen(state['screen'])
    missing = handle_act(HandlerContext(client=client), {"target": "missing", "wait": False})
    assert missing["reason"] == "target_not_visible"
    assert "back" not in missing["error"].lower()
    assert "panel is open" not in missing["error"].lower()
    e.act(controls[1]['id'])
    assert e.calls == ['south']


def test_back_on_called_menu_does_not_invent_close_or_history():
    from test_shim_static import _run_cmd_back
    result, = _run_cmd_back(called_screen="menu")
    assert result["reason"] == "custom_called_screen"
    assert "state()" in result["error"]
    assert "Close" not in result["error"] and "rewind" not in result["error"]
