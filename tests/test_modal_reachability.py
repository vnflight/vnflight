"""Ordered engine facts -> actual walker/publisher -> public controls/live act."""
import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from test_autoskip_handover import pipeline, Container, Button
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python, shim_nodes
from vnflight.format import build_state_data, format_state_text


class ScreenDisplayable(Container):
    def __init__(self, tag, layer, modal, label, action):
        super().__init__(Button(label, action))
        self.tag, self.layer, self.modal = tag, layer, modal
        self.screen, self.scope = NS(sensitive=True), {}
        self.copied_from = None
        self.phase, self.transient = 1, False


class Function:
    def __init__(self, label, calls):
        self.label, self.calls = label, calls
    def __call__(self):
        self.calls.append(self.label)


def engine():
    p = pipeline()
    ns = p.ns
    layers = {'screens': [], 'overlay': [], 'top': []}
    ns['renpy'].config.layers = ['screens', 'overlay']
    ns['renpy'].config.top_layers = ['top']
    ns['renpy'].display.screen = NS(ScreenDisplayable=ScreenDisplayable, OLD=4, HIDE=3,
        get_screen_variant=lambda name: NS(tag=name, layer='screens'))
    from native_screen_context import install_native_screen_context
    install_native_screen_context(ns)
    ns['renpy'].display.focus.focus_list = []
    ns['renpy'].python = NS(py_eval=lambda expression, **kw: expression)
    ns['renpy'].exports.scene_lists = lambda: NS(layers=layers)
    def get_screen(tag, layer='screens'):
        layer = layer or 'screens'
        return next((r.displayable for r in layers[layer] if r.tag == tag), None)
    ns['renpy'].exports.get_screen = get_screen
    ns['renpy'].exports.has_screen = lambda name: name == 'choice'
    ns['renpy'].exports.current_interact_type = lambda: 'misc'
    ns['renpy'].restart_interaction = lambda: None
    ns['renpy'].context = lambda: p.contexts[-1]
    ns['renpy'].game.JumpOutException = type('JumpOutException', (Exception,), {})
    ns['renpy'].run = lambda action: action()
    ns['_vnf_is_renpy6'] = False
    ns['vnf_player'].observation_delay_clicks = False
    ns['_vnf_move_mouse'] = lambda *args: None
    ns['_vnf_threading'] = NS(Thread=lambda **kwargs: NS(start=lambda: None))
    ns['_vnf_poll_worker'] = lambda *args: None
    ns['_vnf_visual_observe_screens'] = lambda per_screen: None  # Visual capture is off here.
    exec_shim_nodes(shim_nodes(
        '_vnf_resolve_act_interaction', '_vnf_cmd_act', '_vnf_act_decision_is_current',
        '_vnf_execute_native_action_once', '_vnf_begin_native_menu_entry',
        '_vnf_observe_native_menu_entry'), ns)
    calls = []
    def add(tag, layer='screens', modal=False, label=None, zorder=0):
        screen = ScreenDisplayable(tag, layer, modal, label or tag, Function(label or tag, calls))
        # Entry order is authoritative: SDK SceneList.find_index maintains it.
        layers[layer].append(NS(tag=tag, displayable=screen, zorder=zorder))
        return screen
    def publish(rename=None):
        per, buttons, modals = [], [], []
        for tag, root in ns['_vnf_get_showing_screens']():
            data = dict(_tag=tag, texts=[], choices=[], value_map={}, buttons=[], modal=root.modal)
            ns['_vnf_walk_screen'](root, data)
            for row in data['buttons']:
                row['screen'] = tag
                row['_native_locator'] = ns['_vnf_button_locator'](row['_displayable'], tag, root, row.get('_path'))
                if rename:
                    row['screen'] = rename
            per.append(data)
            buttons.extend(data['buttons'])
            if root.modal:
                modals.append(tag)
        ns['_vnf_push_game_state'](dict(texts=[], choices=[], value_map={}, buttons=buttons),
            per, modals, inventory_stats=([], {}, p.env['now']))
        return format_state_text(build_state_data(p.bridge.get_state()), fmt='json')
    def act(iid):
        ns['_vnf_cmd_act']('act', dict(id=iid, nonce='owned-act'))
        ns['_vnf_execute_native_action_once']()
    return NS(p=p, ns=ns, layers=layers, add=add, publish=publish, act=act, calls=calls)


def controls(output):
    return [(r['label'], r['id']) for r in output['controls']]


@pytest.mark.parametrize('tags', [('a_upper', 'z_lower'), ('z_upper', 'a_lower')])
def test_lower_modal_is_not_published_or_live_actable(tags):
    e = engine()
    lower = e.add(tags[1], modal=True, label='Lower', zorder=10)
    locator = e.ns['_vnf_button_locator'](lower.child, tags[1], lower)
    e.add(tags[0], modal=True, label='Upper', zorder=100)
    assert controls(e.publish()) == [('Upper', tags[0] + ':Upper')]
    assert e.ns['_vnf_live_button_action'](lower.child.action, tags[1], locator) is None
    e.act(tags[1] + ':Lower')
    assert e.calls == []


@pytest.mark.parametrize('layer', ['screens', 'overlay', 'top'])
def test_nonmodal_above_modal_remains_public_and_executes(layer):
    e = engine()
    e.add('lower', modal=True, label='Lower', zorder=10)
    e.add('upper', layer=layer, label='Upper', zorder=100)
    public = controls(e.publish())
    iid = ('@' + layer + ':' if layer != 'screens' else '') + 'upper:Upper'
    assert ('Upper', iid) in public
    e.act(iid)
    assert e.calls == ['Upper']


def test_deep_button_survives_publication_lookup_and_native_execution():
    e = engine()
    root = e.add('owned', label='Deep')
    for _ in range(72):
        root.child = Container(root.child)
    root.children = [root.child]
    assert controls(e.publish()) == [('Deep', 'owned:Deep')]
    e.act('owned:Deep')
    assert e.calls == ['Deep']


def test_cross_layer_modal_blocks_default_even_when_same_tag():
    e = engine()
    lower = e.add('same', label='Same')
    stale = e.ns['_vnf_button_locator'](lower.child, 'same', lower)
    upper = e.add('same', layer='overlay', modal=True, label='Same')
    assert controls(e.publish()) == [('Same', '@overlay:same:Same')]
    assert e.ns['_vnf_live_button_action'](lower.child.action, 'same', stale) is None
    e.act('@overlay:same:Same')
    assert e.calls == ['Same']
    assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'same'
    # Layer disappearance must not redirect the old overlay locator to default.
    locator = e.ns['_vnf_button_locator'](upper.child, 'same', upper)
    e.layers['overlay'].clear()
    assert e.ns['_vnf_live_button_action'](upper.child.action, 'same', locator) is None


def test_same_tag_nonmodal_layers_keep_distinct_binding_and_default_id():
    e = engine()
    e.add('same', label='Same')
    e.add('same', layer='overlay', label='Same')
    assert controls(e.publish()) == [('Same', '@overlay:same:Same'), ('Same', 'same:Same')]
    e.act('@overlay:same:Same')
    assert e.calls == ['Same']


@pytest.mark.parametrize('change', ['cover', 'reorder', 'layer_move', 'missing_layer', 'callable', 'discovery'])
def test_queued_click_rechecks_current_native_reachability(change):
    e = engine()
    e.add('modal', modal=True)
    target = e.add('target')
    assert ('target', 'target:target') in controls(e.publish())
    e.ns['_vnf_cmd_act']('act', dict(id='target:target', nonce='owned-act'))
    if change == 'cover':
        e.add('cover', modal=True)
    elif change == 'reorder':
        e.layers['screens'].reverse()
    elif change == 'layer_move':
        e.layers['overlay'].append(e.layers['screens'].pop())
        target.layer = 'overlay'
    elif change == 'missing_layer':
        del e.layers['top']
    elif change == 'callable':
        e.add('unknown', modal=lambda *args: False)
    else:
        e.ns['renpy'].exports.scene_lists = lambda: (_ for _ in ()).throw(RuntimeError('lost discovery'))
    e.ns['_vnf_execute_native_action_once']()
    assert e.calls == []
    assert any(ev.get('command') == 'act' and ev.get('success') is False for ev in e.p.events)


def test_equal_zorder_uses_native_insertion_order_not_tag_sort():
    e = engine()
    first = e.add('z_first', modal=True, zorder=100)
    second = e.add('a_second', zorder=100)
    assert [x[0] for x in controls(e.publish())] == ['a_second', 'z_first']
    # Native replacement/reordering is represented by actual entry order.
    e.layers['screens'].reverse()
    assert controls(e.publish()) == [('z_first', 'z_first:z_first')]


def test_unknown_discovery_removes_controls_then_recovers():
    e = engine()
    e.add('known')
    assert controls(e.publish())
    saved = e.layers.pop('overlay')
    assert controls(e.publish()) == []
    e.layers['overlay'] = saved
    assert controls(e.publish()) == [('known', 'known:known')]


@pytest.mark.parametrize('legacy', [False, True])
def test_native_screen_sensitivity_contract_and_hidden_phase(legacy):
    e = engine()
    lower = e.add('lower')
    upper = e.add('upper', modal=True)
    e.ns['_vnf_is_renpy6'] = legacy
    if legacy:
        del upper.screen.sensitive  # SDK6 has no screen-level sensitivity.
        assert controls(e.publish()) == [('upper', 'upper:upper')]
    else:
        upper.screen.sensitive = False
        # SDK focus marks modal independently of screen sensitivity.
        assert controls(e.publish()) == []
        assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'upper'
    upper.phase = 3  # Real SDK HIDE, even before '$' removal is visible.
    assert controls(e.publish()) == [('lower', 'lower:lower')]


def test_scrape_exclusion_does_not_remove_modal_cut_and_explicit_list_is_respected():
    e = engine()
    low = e.add('low')
    e.add('ignored', modal=True)
    e.ns['_VNF_VISIBLE_SCRAPE_SKIP'].add('ignored')
    assert controls(e.publish()) == []
    assert [tag for tag, root in e.ns['_vnf_get_showing_screens'](['ignored'])] == ['ignored']
    locator = e.ns['_vnf_button_locator'](low.child, 'low', low)
    assert e.ns['_vnf_live_button_action'](low.child.action, 'low', locator) is None


def test_adapter_retagging_preserves_native_layer_and_root_binding():
    e = engine()
    e.add('native', layer='overlay', label='Owned')
    assert controls(e.publish(rename='adapter')) == [('Owned', '@overlay:adapter:Owned')]
    raw = e.ns['_vnf_runtime']._vnf_interaction_raw_refs['@overlay:adapter:Owned']
    assert raw[4][10:12] == ('overlay', 'native')
    e.act('@overlay:adapter:Owned')
    assert e.calls == ['Owned']


def test_opaque_focus_requires_current_focus_and_no_unknown_modal_side():
    e = engine()
    widget = Button('Opaque', Function('Opaque', e.calls))
    e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    e.ns['renpy'].display.focus.focus_list = [NS(widget=widget)]
    locator = e.ns['_vnf_button_locator'](widget, '_focus_list')
    assert locator[1] is None
    assert e.ns['_vnf_live_button_action'](widget.action, '_focus_list', locator) is widget.action
    e.add('modal', modal=True)
    assert e.ns['_vnf_live_button_action'](widget.action, '_focus_list', locator) is None


def test_native_transform_wrapper_preserves_original_root_locator():
    e = engine()
    screen = e.add('wrapped', layer='overlay', modal=True)
    wrapper = NS(child=screen)
    e.layers['overlay'][0].displayable = wrapper
    records, reachable = e.ns['_vnf_screen_input_snapshot']()
    assert records[0][2] is wrapper and records[0][3] is screen
    assert id(wrapper) in reachable
    locator = e.ns['_vnf_button_locator'](screen.child, 'wrapped', wrapper)
    assert locator[1] is wrapper and locator[10:12] == ('overlay', 'wrapped')
    assert e.ns['_vnf_live_button_action'](screen.child.action, 'wrapped', locator) is screen.child.action
    e.add('cover', layer='top', modal=True)
    assert e.ns['_vnf_live_button_action'](screen.child.action, 'wrapped', locator) is None


@pytest.mark.parametrize('automatic', [False, True])
@pytest.mark.parametrize('cover', [False, True])
def test_actual_menu_wrapper_owns_its_modal_root_but_not_foreign_same_tag(automatic, cover):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = automatic
    own = e.add('choice', modal=True, label='Continue')
    own.child.action = e.p.action
    # The menu is excluded from ordinary screen scraping, not from native input.
    assert e.ns['_vnf_get_showing_screens']() == []
    def native(items):
        assert e.ns['_vnf_has_modal_overlay'](strict=True) is None
        if cover:
            e.add('choice', layer='overlay', modal=True, label='Foreign')
            assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'choice'
        if automatic:
            e.p.env['now'] = 12
            e.ns['_vnf_periodic_auto_resolve']()
        else:
            request = e.ns['_vnf_request']
            request.action_nonce, request.obs_target = 'owned-choice', 1
            e.ns['_vnf_finish_observation']()
        assert e.p.ends == ([] if cover else [0])
        return 0
    assert e.ns['_vnf_make_menu_wrapper'](native)([('Continue', e.p.action)]) == 0
    assert e.ns['_vnf_current_menu_context'][0] is None
    assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'choice'


@pytest.mark.parametrize('change', ['serial', 'timeline', 'context'])
def test_modal_menu_exemption_does_not_survive_owner_change(change):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    own = e.add('choice', modal=True, label='Continue')
    own.child.action = e.p.action
    def native(items):
        assert e.ns['_vnf_has_modal_overlay'](strict=True) is None
        if change == 'serial':
            e.ns['_vnf_runtime'].active_menu_serial += 1
        elif change == 'timeline':
            e.ns['_vnf_runtime'].timeline_serial += 1
        else:
            e.p.contexts.append(NS(current=('new.rpy', 1)))
        assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'choice'
        return 0
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', e.p.action)])


SDK_MENU = json.loads((Path(__file__).parent / 'fixtures/engine_display_menu.json').read_text())


def sdk_node(version, name):
    """Exact licensed SDK definitions, bundled with source hashes/provenance."""
    definition = SDK_MENU[version][name]
    source = definition['source']
    assert hashlib.sha256(source.encode()).hexdigest() == definition['source_sha256']
    return ast.parse(source).body[0]


@pytest.mark.parametrize('version', SDK_MENU)
@pytest.mark.parametrize('automatic', [False, True])
@pytest.mark.parametrize('cover', [False, True])
@pytest.mark.parametrize('empty_caption', [False, True])
def test_actual_sdk_raw_display_menu_scope_owns_only_current_reachable_root(
        version, automatic, cover, empty_caption, callback_mode=None, delegated=False):
    e = engine()
    r = e.ns['renpy']
    e.ns['vnf_player'].auto_skip_single_choice = automatic
    r.config.__dict__.update(choice_empty_window=False, auto_choice_delay=0,
        fix_rollback_without_choice=False, choice_screen_chosen=False,
        choice_layer='screens', nvl_choice_layer='screens', menu_showed_window=False,
        implicit_with_none=False, menu_arguments_callback=None)
    r.game.persistent = NS(_chosen={})
    r.exports.__dict__.update(mode=lambda mode: None, roll_forward_info=lambda: None,
        in_fixed_rollback=lambda: False, has_screen=lambda name: True,
        checkpoint=lambda value: None, log=lambda text: None, shown_window=lambda: None,
        menu_args=None, menu_kwargs={})
    sdk = dict(renpy=r, Action=object, choice_for_skipping=lambda: None,
        in_fixed_rollback=lambda: False, has_screen=lambda name: True,
        get_menu_args=lambda: ((), {}), log=lambda text: None,
        checkpoint=lambda value: None)
    nodes = [sdk_node(version, name) for name in ('ChoiceActionBase', 'ChoiceReturn')]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<SDK ui>', 'exec'), sdk)
    r.ui = NS(ChoiceReturn=sdk['ChoiceReturn'], Choice=type('Choice', (), {}))
    # Production captures these exact SDK classes after common engine init.
    e.ns['_vnf_runtime'].action_binding_types.update(e.ns['_vnf_capture_sdk_action_types']())
    class MenuEntry(tuple):
        pass
    sdk['MenuEntry'] = MenuEntry
    callback_calls = []
    replacement_callback = lambda *a, **kw: (a, kw)
    def menu_arguments(*args, **kwargs):
        assert r.config.menu_arguments_callback is menu_arguments
        callback_calls.append((args, dict(kwargs)))
        if callback_mode == 'relocate':
            kwargs.update(screen='alternate_choice', _layer='overlay', _tag='owned_menu')
        if callback_mode == 'error':
            raise ValueError('Owned menu argument failure')
        if callback_mode == 'malformed':
            return (args,)
        if callback_mode == 'replacement':
            r.config.menu_arguments_callback = replacement_callback
        if callback_mode == 'generator':
            return iter((args, kwargs))
        return args, kwargs
    if callback_mode:
        r.config.menu_arguments_callback = menu_arguments
    if callback_mode == 'cached':
        r.exports.menu_args, r.exports.menu_kwargs = (), {'owned_arg': 7}
        sdk['get_menu_args'] = lambda: (r.exports.menu_args, r.exports.menu_kwargs)
    before_entry = []
    if not automatic:
        stale = e.add('choice', modal=True, label='Continue')
        stale.child.action = sdk['ChoiceReturn']('Continue', 0, e.p.contexts[-1].current)
        stale.scope['items'] = [('Caption', None), ('Continue', stale.child.action)]
        activate = e.ns['_vnf_set_active_choice_request']
        def observed_activate(*args, **kwargs):
            activate(*args, **kwargs)
            before_entry.append(e.ns['_vnf_has_modal_overlay'](strict=True))
        e.ns['_vnf_set_active_choice_request'] = observed_activate
    shown = []
    def show(screen, items, _layer=None, **kwargs):
        layer = _layer or 'screens'
        tag = kwargs.get('_tag', screen)
        e.layers[layer][:] = [entry for entry in e.layers[layer] if entry.tag != tag]
        root = e.add(tag, layer=layer, modal=True, label='Continue')
        root.scope['items'] = items
        root.child.action = next((item[1] for item in items if item[1] is not None), None)
        shown[:] = [root]
    sdk['show_screen'] = r.exports.show_screen = show
    def interact(**kwargs):
        assert len(shown) == 1
        if callback_mode == 'cached':
            assert callback_calls == []
        elif callback_mode:
            assert callback_calls == [((), {'owned_arg': 7})]
        if callback_mode == 'relocate':
            assert shown[0].tag == 'owned_menu' and shown[0].layer == 'overlay'
        if empty_caption:
            menu = e.ns['_vnf_current_menu_context'][0] or e.ns['_vnf_autoskip'].resolve_menu
            assert menu['choices'][1]['caption'] is True
            assert menu['choices'][1]['index'] is None
            assert menu['value_map'] == {1: 0}
        assert e.ns['_vnf_has_modal_overlay'](strict=True) is None
        if cover:
            foreign = e.add('choice', layer='overlay', modal=True, label='Continue')
            # Same label/value/location and valid SDK scope still cannot claim
            # another layer's bound renderer.
            foreign.child.action = sdk['ChoiceReturn']('Continue', 0, e.p.contexts[-1].current)
            foreign.scope['items'] = [('Continue', foreign.child.action)]
            assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'choice'
        if automatic:
            e.p.env['now'] = 12
            e.ns['_vnf_periodic_auto_resolve']()
        else:
            req = e.ns['_vnf_request']
            req.action_nonce, req.obs_target = 'raw-choice', 1
            e.ns['_vnf_finish_observation']()
        assert e.p.ends == ([] if cover else [0])
        return 0
    r.ui.interact = interact
    native = sdk_node(version, 'display_menu')
    exec(compile(ast.Module(body=[native], type_ignores=[]), '<SDK display_menu>', 'exec'), sdk)
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = sdk['display_menu']
    wrapper = e.ns['_vnf_make_menu_wrapper'](sdk['display_menu'])
    if delegated:
        inner = wrapper
        def custom_menu(items, *args, **kwargs):
            return inner(items, *args, **kwargs)
        wrapper = e.ns['_vnf_make_menu_wrapper'](custom_menu, public_name='menu')
    rows = [('Caption', None), ('Continue', 0)]
    if empty_caption:
        rows.insert(1, ('', 'not_a_button'))
    if callback_mode in ('error', 'malformed'):
        with pytest.raises(ValueError):
            wrapper(rows, _kwargs={'owned_arg': 7})
        assert e.p.ends == [] and e.ns['_vnf_request'].request_id is None
        assert callback_calls == [((), {'owned_arg': 7})]
    else:
        assert wrapper(rows, **({'_kwargs': {'owned_arg': 7}}
                               if callback_mode not in (None, 'cached') else {})) == 0
    if callback_mode:
        assert r.config.menu_arguments_callback is (
            replacement_callback if callback_mode == 'replacement' else menu_arguments)
    assert e.ns['_vnf_autoskip'].resolve_native_input is None
    assert e.ns['_vnf_current_menu_context'][0] is None
    assert before_entry == ([] if automatic else ['choice'])


@pytest.mark.parametrize('callback_mode', ['identity', 'relocate', 'cached', 'generator', 'replacement'])
@pytest.mark.parametrize('automatic', [False, True])
@pytest.mark.parametrize('cover', [False, True])
@pytest.mark.parametrize('delegated', [False, True])
def test_sdk_menu_arguments_callback_owns_the_resolved_renderer(callback_mode, automatic, cover, delegated):
    test_actual_sdk_raw_display_menu_scope_owns_only_current_reachable_root(
        '8.5.2', automatic, cover, False, callback_mode=callback_mode, delegated=delegated)


@pytest.mark.parametrize('callback_mode', ['error', 'malformed'])
@pytest.mark.parametrize('automatic', [False, True])
@pytest.mark.parametrize('delegated', [False, True])
def test_sdk_menu_argument_errors_propagate_and_restore_the_callback(callback_mode, automatic, delegated):
    test_actual_sdk_raw_display_menu_scope_owns_only_current_reachable_root(
        '8.5.2', automatic, False, False, callback_mode=callback_mode, delegated=delegated)


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('disabled', [False, True])
def test_duplicate_return_values_use_selected_row_and_refusal_writes_no_presets(legacy, disabled):
    e = engine()
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_observe_legacy_menu')], e.ns)
    r = e.ns['renpy']
    e.ns['vnf_player'].auto_skip_single_choice = False
    r.exports.has_screen = lambda name: not legacy
    r.config.fix_rollback_without_choice = False
    r.exports.in_fixed_rollback = lambda: False
    r.game.persistent = NS(_chosen={})
    sdk = dict(renpy=r, Action=object)
    exec(compile(ast.Module(body=[sdk_node('7.5.2', name) for name in
        ('ChoiceActionBase', 'ChoiceReturn')], type_ignores=[]), '<native choice>', 'exec'), sdk)
    cls = sdk['ChoiceReturn']
    e.ns['_vnf_runtime'].action_binding_types[(False, id(cls))] = (cls, 'ChoiceReturn')
    calls = []
    def native(items, screen='choice'):
        root = e.add('choice' if not legacy else 'legacy', modal=not legacy)
        actions = [sdk['ChoiceReturn'](label, value, e.p.contexts[-1].current) for label, value in items]
        root.scope['items'] = list(zip([label for label, value in items], actions))
        root.child = Container(*(Button(label, action) for (label, value), action in zip(items, actions)))
        root.children = [root.child]
        for number, button in enumerate(root.child.children):
            button.rect = (0, number * 25, 100, 20)
        root.child.children[1].sensitive = not disabled
        actions[1].sensitive = not disabled
        menu = e.ns['_vnf_current_menu_context'][0]
        assert (menu['native_input'][5] is None) is legacy
        if legacy:
            e.ns['_vnf_observe_legacy_menu'](items, location=e.p.contexts[-1].current)
        menu['pre_sets'] = {2: [('selected_flag', True)]}
        r.store.selected_flag = False
        req = e.ns['_vnf_request']
        req.action_nonce, req.obs_target = 'duplicate-selected', 2
        e.ns['_vnf_finish_observation']()
        assert r.store.selected_flag is (not disabled)
        assert e.p.ends == ([] if disabled else ['same'])
        chosen = {key[1] for key, value in r.game.persistent._chosen.items() if value}
        assert chosen == (set() if disabled else {'Examine'})
        calls.append(menu['frame']['index'])
        return 'same'
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = native
    e.ns['_vnf_make_menu_wrapper'](native)([('Look', 'same'), ('Examine', 'same')])
    assert calls == [None if disabled else 2]


@pytest.mark.parametrize('positional_location', [False, True])
def test_legacy_choice_does_not_adopt_an_equal_return_from_another_location(positional_location):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    e.ns['renpy'].exports.has_screen = lambda name: False
    def native(items, screen='choice'):
        foreign = type(e.p.action)('shared')
        foreign.label, foreign.location = 'Continue', ('unrelated.rpy', 5)
        root = e.add('unrelated', label='Continue')
        root.child.action = foreign
        menu = e.ns['_vnf_current_menu_context'][0]
        # Model display_menu's successful native ui.menu call, including the
        # observation hook; no screen-binding guess authorizes this fallback.
        from test_shim_static import load_shim_functions
        helpers = load_shim_functions('_vnf_wrap_legacy_menu', '_vnf_observe_legacy_menu', namespace=e.ns)
        legacy = helpers['_vnf_wrap_legacy_menu'](lambda *a, **kw: None)
        if positional_location:
            legacy(items, *(('style',) * 6 + (e.p.contexts[-1].current,)))
        else:
            legacy(items, location=e.p.contexts[-1].current)
        plan = e.ns['_vnf_plan_choice'](menu, 1)
        assert plan['action'] is None and plan['kind'] == 'legacy_value'
        own = type(e.p.action)('shared')
        own.label, own.location = 'Continue', e.p.contexts[-1].current
        root = e.add('legacy', label='Continue')
        root.child.action = own
        root.child.rect = (0, 30, 100, 20)
        assert e.ns['_vnf_plan_choice'](menu, 1)['action'] is own
        req = e.ns['_vnf_request']
        req.action_nonce, req.obs_target = 'legacy-owned', 1
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == ['shared']
        return 'shared'
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = native
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', 'shared')])


@pytest.mark.parametrize('callback', [False, True])
def test_unproven_screen_renderer_never_uses_scalar_legacy_fallback(callback):
    from test_visible_action_scrape import Return
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    if callback:
        e.ns['renpy'].config.menu_arguments_callback = lambda *a, **kw: (a, kw)
    def native(items, screen='choice'):
        root = e.add('choice', label='Continue')
        root.child.action = [Function('setup', e.calls), Return('shared')]
        menu = e.ns['_vnf_current_menu_context'][0]
        assert e.ns['_vnf_plan_choice'](menu, 1)['error'] is not None
        req = e.ns['_vnf_request']
        req.action_nonce, req.obs_target = 'unknown-renderer', 1
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == [] and e.calls == []
        return 'shared'
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = native
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', 'shared')])


@pytest.mark.parametrize('recreated', [False, True])
def test_raw_menu_needs_native_recreation_even_if_transform_is_retained(recreated):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    stale = e.add('choice', modal=True, label='Continue')
    stale.child.action = e.p.action
    stale.scope['items'] = [('Continue', e.p.action)]
    transform = NS(child=stale)
    e.layers['screens'][0].displayable = transform
    def native(items):
        if recreated:
            fresh = ScreenDisplayable('choice', 'screens', True, 'Continue', e.p.action)
            fresh.scope['items'] = [('Continue', e.p.action)]
            transform.child = fresh
        assert e.ns['_vnf_has_modal_overlay'](strict=True) == (None if recreated else 'choice')
        request = e.ns['_vnf_request']
        request.action_nonce, request.obs_target = 'stale-raw', 1
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == ([0] if recreated else [])
        return 0
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = native
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', 0)])


@pytest.mark.parametrize('corruption', ['scope_identity', 'location', 'item_sequence'])
def test_raw_menu_binding_needs_complete_scope_identity_and_known_renderer(corruption):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    def native(items):
        own = e.add('choice', modal=True, label='Continue')
        own.child.action = e.p.action
        scope_action = e.p.action
        if corruption == 'scope_identity':
            scope_action = type(e.p.action)(0)
            scope_action.label, scope_action.location = 'Continue', e.p.contexts[-1].current
        elif corruption == 'location':
            e.p.action.location = ('other.rpy', 20)
        own.scope['items'] = [('Continue', scope_action)]
        if corruption == 'item_sequence':
            own.scope['items'].append(('Extra', scope_action))
        assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'choice'
        req = e.ns['_vnf_request']
        req.action_nonce, req.obs_target = 'raw-negative', 1
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == []
        return 0
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = native
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', 0)])


@pytest.mark.parametrize('version', SDK_MENU)
def test_raw_renderer_binding_follows_actual_sdk_argument_contract_without_mutation(version):
    e = engine()
    sdk = {}
    exec(compile(ast.Module(body=[sdk_node(version, 'display_menu')], type_ignores=[]), '<SDK>', 'exec'), sdk)
    native = sdk['display_menu']
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = native
    e.ns['renpy'].config.choice_layer = 'screens'
    e.ns['renpy'].exports.menu_args = ()
    e.ns['renpy'].exports.has_screen = lambda name: True
    inherited = {'screen': 'inherited'}
    e.ns['renpy'].exports.menu_kwargs = inherited
    kwargs = dict(screen='explicit', _layer='overlay', _kwargs={'screen': 'modern', '_layer': 'top'})
    binding = e.ns['_vnf_native_menu_screen_binding'](native, [('Continue', 0)], (), kwargs)
    expected = {'6.99.12': ('explicit', 'screens'), '7.5.2': ('inherited', 'screens'),
                '8.5.2': ('modern', 'top')}[version]
    assert (binding['screen'], binding['layer']) == expected
    assert inherited == {'screen': 'inherited'} and kwargs['_kwargs'] == {'screen': 'modern', '_layer': 'top'}
