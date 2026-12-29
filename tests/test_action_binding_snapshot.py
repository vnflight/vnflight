"""Selected binding survives independently of cached widgets and source routes."""
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from sdk_action_bindings import install
from test_visible_action_scrape import shim, Button, Container, Text, NativeScreen, native_screen_roots
from test_tooltip_widget_identity import composite_source
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python

VERSIONS = ('6.99.12', '7.5.2', '8.5.2')


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
def test_sdk_curry_hash_cache_does_not_change_binding(version):
    p = bound_surface(version)
    action = p.sdk.Curry(p.use, 'Potion')
    captured = p.ns['_vnf_capture_action_binding'](action)
    hash(action)  # Native equality caches its hash during normal screen reuse.
    assert p.ns['_vnf_assess_action_binding'](captured, action) == 'matched'
    action.args = ('Sword',)
    assert p.ns['_vnf_assess_action_binding'](captured, action) == 'changed'


def bound_surface(version='7.5.2', *, clicked=False, native_id=False):
    ns = shim()
    # These historical invariants exercise the operator's strict policy.
    ns['vnf_player'].strict_action_bindings = True
    sdk = install(ns, version)
    effects = []
    def use(item): effects.append(item)
    action = sdk.Function(use, 'Potion')
    widget = composite_source(Button('Use', action), ('owned-binding.rpy', 10))
    if clicked:
        widget.clicked, widget.action = action, None
    box = Container(widget)
    box._location = ('owned-binding.rpy', 8)
    root = NativeScreen(Container(box))
    if native_id: root.widgets = {'selected': widget}
    native_screen_roots(ns, lambda:[('inventory', root)])
    locator = ns['_vnf_button_locator'](widget, 'inventory')
    return NS(ns=ns, sdk=sdk, effects=effects, use=use, action=action,
              widget=widget, box=box, root=root, locator=locator)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('change', ['replacement', 'args_mutation', 'kwargs_mutation', 'callable_mutation', 'action_list'])
@pytest.mark.parametrize('native_id', [False, True])
def test_retained_widget_and_action_do_not_waive_binding_snapshot(version, change, native_id):
    p = bound_surface(version, clicked=True, native_id=native_id)
    if change == 'kwargs_mutation':
        p.action.args, p.action.kwargs = (), {'item':'Potion'}
    elif change == 'action_list':
        p.widget.clicked = [p.action]
    p.locator = p.ns['_vnf_button_locator'](p.widget, 'inventory')
    if change == 'replacement': p.widget.clicked = p.sdk.Function(p.use, 'Herb')
    elif change == 'args_mutation': p.action.args = ('Herb',)
    elif change == 'kwargs_mutation': p.action.kwargs['item'] = 'Herb'
    elif change == 'callable_mutation': p.action.callable = lambda item:p.effects.append('wrong')
    else: p.widget.clicked[0] = p.sdk.Function(p.use, 'Herb')
    assert p.ns['_vnf_assess_action_binding'](p.locator[13], p.widget.clicked) == 'changed'
    assert p.ns['_vnf_live_button_action'](p.action, 'inventory', p.locator) is None
    assert p.effects == []


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('extra', [False, True])
@pytest.mark.parametrize('binding', ['same', 'changed', 'fresh_lambda'])
def test_actual_sdk_function_rebuilds_require_callable_and_argument_binding(version, extra, binding):
    p = bound_surface(version)
    current = p.sdk.Function(p.use, 'Potion' if binding == 'same' else 'Herb')
    if binding == 'fresh_lambda':
        p.widget.action = p.sdk.Function(lambda:p.use('Potion'))
        p.locator = p.ns['_vnf_button_locator'](p.widget, 'inventory')
        current = p.sdk.Function(lambda:p.use('Potion'))
    fresh = composite_source(Button('Use', current), ('owned-binding.rpy', 10))
    p.box.children = [fresh] + ([Text('Tooltip')] if extra else [])
    p.root.child = Container(p.box)
    p.root.children = [p.root.child]
    result = p.ns['_vnf_live_button_action'](p.widget.action, 'inventory', p.locator)
    assert result is (current if binding == 'same' else None)
    if result: result()
    assert p.effects == (['Potion'] if binding == 'same' else [])


@pytest.mark.parametrize('version', VERSIONS)
def test_sdk6_equal_setter_does_not_hide_changed_destination(version):
    ns = shim(); sdk = install(ns, version)
    target = NS(alpha=0, beta=0)
    old, current = sdk.SetField(target, 'alpha', 1), sdk.SetField(target, 'beta', 1)
    assert bool(old == current) is (version == '6.99.12')
    record = ns['_vnf_capture_action_binding'](old)
    assert ns['_vnf_assess_action_binding'](record, current) == 'changed'
    old.field = 'beta'
    assert ns['_vnf_assess_action_binding'](record, old) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_supported_sdk_profiles_preserve_stable_binding_and_capture_mutations(version):
    ns = shim(); sdk = install(ns, version)
    target, mapping = NS(), {}
    factories = [lambda:sdk.Return('A'), lambda:sdk.Jump('A'), lambda:sdk.Show('panel'),
        lambda:sdk.Hide('panel'), lambda:sdk.ShowMenu('panel'), lambda:sdk.NullAction(),
        lambda:sdk.SetField(target, 'alpha', 1), lambda:sdk.SetDict(mapping, 'alpha', 1),
        lambda:sdk.SetScreenVariable('alpha', 1),
        lambda:sdk.ChoiceReturn('Alpha', 1, location=('owned.rpy', 10)),
        lambda:sdk.ChoiceJump('Alpha', 'chosen', location=('owned.rpy', 10))]
    if hasattr(sdk, 'Call'): factories.append(lambda:sdk.Call('chosen'))
    for factory in factories:
        old, current = factory(), factory()
        record = ns['_vnf_capture_action_binding'](old)
        assert record[0] == 'sdk', (type(old), record)
        assert ns['_vnf_assess_action_binding'](record, current) == 'matched', type(old)
        for field, _ in ns['_vnf_action_binding_fields'](old):
            previous = getattr(old, field)
            if isinstance(getattr(type(old), field, None), property):
                # SDK7/8 chosen is engine-owned persistent lookup, SDK6 stores
                # the same destination directly on the action.
                sdk.renpy.game.persistent._chosen = {}
                assert ns['_vnf_assess_action_binding'](record, old) == 'changed'
                sdk.renpy.game.persistent._chosen = previous
                continue
            setattr(old, field, object())
            assert ns['_vnf_assess_action_binding'](record, old) != 'matched', (type(old), field)
            setattr(old, field, previous)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('name', ['SetField', 'ToggleField'])
@pytest.mark.parametrize('strict', [True, False])
def test_field_setters_recheck_the_dotted_owner_before_activation(version, name, strict):
    p = bound_surface(version)
    p.ns['vnf_player'].strict_action_bindings = strict
    holder = NS(selected=NS(item=NS(used=False)))
    action = p.widget.action = getattr(p.sdk, name)(holder, 'selected.item.used', True)
    locator = p.ns['_vnf_button_locator'](p.widget, 'inventory')
    holder.selected.item.used = True
    assert p.ns['_vnf_assess_action_binding'](locator[13], action) == 'matched'
    holder.selected.item = NS(used=True)
    live = p.ns['_vnf_live_button_action'](action, 'inventory', locator)
    if version == '6.99.12':
        assert live is action  # This SDK treats a dotted name as one literal field.
    else:
        assert live is None
        assert p.ns['_vnf_assess_action_binding'](locator[13], action) == 'changed'


@pytest.mark.parametrize('storage', ['descriptor', 'hidden'])
def test_hidden_instance_storage_cannot_prove_a_class_field_owner(storage):
    class Holder:
        selected = NS(used=False)

        @property
        def __dict__(self):
            pytest.fail('must not inspect custom storage')

        if storage == 'hidden':
            __dict__ = None

    p = bound_surface()
    holder = Holder()
    action = p.sdk.SetField(holder, 'selected.used', True)
    record = p.ns['_vnf_capture_action_binding'](action)
    holder.selected = NS(used=False)
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'


def test_field_setter_does_not_evaluate_a_property_to_prove_its_owner():
    class Holder:
        @property
        def selected(self):
            pytest.fail('must not evaluate game code')
    p = bound_surface()
    action = p.sdk.SetField(Holder(), 'selected.used', True)
    record = p.ns['_vnf_capture_action_binding'](action)
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'


def test_opaque_compatibility_is_identity_continuity_not_state_snapshot():
    ns = shim()
    class Opaque:
        def __init__(self, value): self.value = value
        def __eq__(self, other): return True  # Not a trusted SDK contract.
    old = Opaque('Potion')
    record = ns['_vnf_capture_action_binding'](old)
    assert ns['_vnf_assess_action_binding'](record, Opaque('Potion')) == 'unverified'
    old.value = 'Herb'
    # Deliberate compatibility limit: arbitrary opaque internals are not read.
    assert ns['_vnf_assess_action_binding'](record, old) == 'unverified'


def test_game_alias_replacement_does_not_gain_a_sdk_binding_contract():
    p = bound_surface()
    class Function:
        def __init__(self): self.callable, self.args, self.kwargs, self.update_screens = p.use, ('Potion',), {}, True
        def __eq__(self, other): return True
    p.ns['renpy'].store.Function = Function
    first, second = Function(), Function()
    record = p.ns['_vnf_capture_action_binding'](first)
    assert record[0] == 'opaque'
    assert p.ns['_vnf_assess_action_binding'](record, second) == 'unverified'
    # The original SDK type remains recognized after the namespace alias moves.
    assert p.ns['_vnf_capture_action_binding'](p.action)[0] == 'sdk'


def test_malformed_and_cyclic_bindings_fail_closed_without_execution():
    p = bound_surface()
    p.action.args = None
    assert p.ns['_vnf_capture_action_binding'](p.action) == ('invalid',)
    cyclic = []; cyclic.append(cyclic)
    record = p.ns['_vnf_capture_action_binding'](cyclic)
    assert p.ns['_vnf_assess_action_binding'](record, cyclic) == 'unverified'


def test_missing_historical_binding_cannot_enable_known_sdk_action():
    p = bound_surface()
    assert p.ns['_vnf_live_button_action'](p.action, 'inventory') is None
    assert p.ns['_vnf_live_button_action'](p.action, 'inventory', p.locator[:13]) is None


@pytest.mark.parametrize('same_binding', [False, True])
def test_repeated_loop_ancestor_is_not_a_unique_route_when_only_one_row_is_actionable(same_binding):
    p = bound_surface()
    def row(name, action=None):
        children = [Text(name)]
        if action is not None:
            children.append(composite_source(Button('Use', action), ('owned-binding.rpy', 20)))
        result = Container(*children)
        result._location = ('owned-binding.rpy', 18)
        return result
    p.box.children = [row('Rock'), row('Potion', p.action)]
    chosen = p.box.children[1].children[1]
    locator = p.ns['_vnf_button_locator'](chosen, 'inventory')
    current = p.action if same_binding else p.sdk.Function(p.use, 'Herb')
    p.box.children = [row('Rock'), row('Herb', current), row('Stone')]
    # Even retained opaque/action identity cannot manufacture a unique source
    # occurrence for a rebuilt repeated ancestor when sibling counts change.
    assert p.ns['_vnf_live_button_action'](p.action, 'inventory', locator) is None


@pytest.mark.parametrize('retry', [False, True])
def test_pre_resolve_captures_before_hover_and_does_not_recapture_on_retry(retry):
    from test_shim_static import load_shim_functions
    p = bound_surface()
    ns = load_shim_functions('_vnf_execute_pre_resolve_steps', '_vnf_match_step_button', namespace=p.ns)
    now, failures, highlights = [10.0], [], []
    step = dict(type='click_button', label='Use', delay=1)
    def highlight(*args):
        highlights.append(True)
        p.action.args = ('Herb',)
        return not retry
    ns.update(vnf_player=NS(enabled=True, pre_resolve_step_delay=1),
        _vnf_preresolve=NS(steps=[step],step_idx=0,step_start=None,step_focus=False,button_only=True),
        _vnf_time_module=NS(time=lambda:now[0]), _vnf_elapsed_time=lambda:now[0], _vnf_highlight_button=highlight,
        _vnf_unblock_mouse=lambda:None, _vnf_fail_pre_resolve=lambda error, **kw:failures.append((error,kw)),
        _vnf_get_showing_screens=lambda:[('inventory',p.root)])
    ns['renpy'].run = lambda action:action()
    ns['_vnf_execute_pre_resolve_steps']()
    recorded = step['_native_locator']
    assert ns['_vnf_assess_action_binding'](recorded[13], p.action) == 'changed'
    now[0] += 2
    ns['_vnf_execute_pre_resolve_steps']()
    assert step['_native_locator'] is recorded
    assert highlights and failures and p.effects == []
    assert failures[0][1] == {'reason':'binding_changed', 'refused':True}


@settings(max_examples=90, deadline=None)
@given(st.lists(st.sampled_from(['redraw', 'same', 'other', 'mutate_same', 'mutate_other',
                               'append_tip', 'remove_tip', 'disable', 'enable']), min_size=1, max_size=25),
       st.sampled_from(VERSIONS), st.booleans())
def test_generated_selected_effect_invariant(events, version, native_id):
    p = bound_surface(version, native_id=native_id)
    current, selected, sensitive = p.widget, 'Potion', True
    for event in events:
        if event == 'redraw':
            current = composite_source(Button('Use', current.action, sensitive), ('owned-binding.rpy', 10))
            p.box.children[0] = current
            if native_id: p.root.widgets['selected'] = current
        elif event in ('same', 'other'):
            selected = 'Potion' if event == 'same' else 'Herb'
            current.action = p.sdk.Function(p.use, selected)
        elif event in ('mutate_same', 'mutate_other'):
            selected = 'Potion' if event == 'mutate_same' else 'Herb'
            current.action.args = (selected,)
        elif event == 'append_tip': p.box.children.append(Text('tooltip'))
        elif event == 'remove_tip': p.box.children = p.box.children[:1]
        else:
            sensitive = event == 'enable'
            current.sensitive = sensitive
        result = p.ns['_vnf_live_button_action'](p.action, 'inventory', p.locator)
        if result:
            result()
            assert p.effects[-1] == 'Potion'
        # If original action was mutated, engine equality may additionally
        # refuse a restored rebuilt action; no false permission is allowed.
        if selected != 'Potion' or not sensitive: assert result is None


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('change', ['none', 'hover_target', 'same_action_mutation', 'lambda', 'modal', 'opaque'])
def test_actual_public_number_act_observation_revalidates_external_redraw(version, change):
    from test_modal_reachability import engine
    from test_covered_menu_projection import context_for
    from vnflight import handlers
    from vnflight.client import BridgeClient
    e = engine(); ns = e.ns; sdk = install(ns, version)
    ns['vnf_player'].strict_action_bindings = True
    effects = []
    def use(item): effects.append(item)
    root = e.add('inventory', label='Use')
    chosen = root.child
    chosen.action = sdk.Function(use, 'Potion')
    if change == 'lambda': chosen.action = sdk.Function(lambda:use('Potion'))
    class Opaque:
        def __call__(self): use('Potion')
    if change == 'opaque': chosen.action = Opaque()
    composite_source(chosen, ('owned-binding.rpy', 10))
    box = Container(chosen); box._location = ('owned-binding.rpy', 8)
    root.child = Container(box); root.children = [root.child]
    e.publish(rename='Adapter inventory')
    context = context_for(e.p.bridge.get_state())
    rendered = handlers.handle_state(context, {'brief':False})
    assert 'Use' in handlers.render_tool_result_text(rendered)
    tree = parse_shim_python()
    exec_shim_nodes([function_node(tree, name) for name in
        ('_vnf_apply_visual_highlight','_vnf_highlight_button','_vnf_execute_button_observation')], ns)
    ns['vnf_player'].__dict__.update(observation_delay_clicks=True,
        click_delay_speed=0, click_delay_offset=0, lock_input_during_observation=False)
    def redraw():
        if change == 'same_action_mutation': chosen.action.args = ('Herb',)
        else:
            action = sdk.Function(use, 'Herb' if change == 'hover_target' else 'Potion')
            if change == 'lambda': action = sdk.Function(lambda:use('Potion'))
            if change == 'opaque': action = Opaque()
            box.children[0] = composite_source(Button('Use', action), ('owned-binding.rpy', 10))
        box.children.append(Text('Tooltip'))
        root.child = Container(box); root.children = [root.child]
        if change == 'modal': e.add('cover', modal=True)
    ns['renpy'].display.focus.focus_list = [NS(widget=chosen,x=1,y=1,w=10,h=10)]
    focus_calls=[]
    ns['renpy'].display.focus.change_focus = lambda *a,**kw:focus_calls.append((a,kw))
    client = BridgeClient('http://127.0.0.1:1')
    client._get = lambda path, **kwargs:(200,e.p.bridge.get_state())
    sent = []
    def post(path, command, **kwargs):
        sent.append(command)
        ns['_vnf_cmd_act']('act',dict(command['args'],nonce=command['nonce']))
        return 200,dict(ok=True,success=True,action_id=1,transaction_state='accepted',pending=True)
    client._post = post
    context.client.act_transaction = client.act_transaction
    result = handlers.handle_act(context, {'target':'1','wait':False})
    assert result.get('ok') and len(sent) == 1, result
    assert effects == [] and focus_calls == []
    # An external redraw during the observation must remain guarded even when
    # a passive highlight deliberately never invokes native focus callbacks.
    redraw()
    e.p.env['now'] += 1
    ns['_vnf_execute_button_observation']()
    ns['_vnf_execute_native_action_once']()
    assert effects == (['Potion'] if change == 'none' else [])
    ending = [ev for ev in e.p.events if ev.get('nonce') == sent[0]['nonce']
              and ev.get('execution_pending') is False]
    assert len(ending) == 1 and ending[0]['success'] is (change == 'none')
    if change != 'none':
        assert ending[0]['reason'] == ('control_unavailable' if change == 'modal' else
            'binding_unproven' if change == 'opaque' else 'binding_changed')
        assert 'was not executed' in ending[0]['error']
        assert 'Highlighting may have changed' in ending[0]['error']
        assert 'Re-read state' in ending[0]['error']
        if change == 'opaque': assert 'needs binding support' in ending[0]['error']


@pytest.mark.parametrize('boundary', ['load','rollback','start'])
def test_sdk_registry_has_process_lifetime_and_survives_timeline_reset(boundary):
    from test_shim_static import load_shim_functions
    ns = load_shim_functions('_vnf_reset_timeline_state', namespace={
        'renpy':NS(), '_vnf_clear_active_request':lambda:None})
    sdk = install(ns, '7.5.2')
    registry = ns['_vnf_runtime'].action_binding_types
    assert ns['_vnf_state_lifetimes']()['runtime']['action_binding_types'] == ('process', None)
    ns['_vnf_reset_timeline_state'](boundary)
    assert ns['_vnf_runtime'].action_binding_types is registry
    assert ns['_vnf_binding_type_name'](sdk.Function) == 'Function'
    assert registry[(False, id(sdk.Function))] == (sdk.Function, 'Function')


def test_binding_refusal_classifier_distinguishes_unproven_opaque_replacement():
    p = bound_surface()
    class Opaque:
        def __call__(self): pass
    p.widget.action = Opaque()
    locator = p.ns['_vnf_button_locator'](p.widget, 'inventory')
    original = p.widget.action
    p.widget.action = Opaque()
    refusal = []
    assert p.ns['_vnf_live_button_action'](original, 'inventory', locator, refusal=refusal) is None
    assert refusal == ['binding_unproven']
