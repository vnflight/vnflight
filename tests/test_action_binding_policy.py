"""Compatibility is explicit unverified dispatch, never changed-binding proof."""
import copy
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_action_binding_snapshot import bound_surface, VERSIONS
from test_action_binding_revision import surface, current
from test_binding_support_guidance import public
from vnflight import handlers


class Opaque:
    def __init__(self, effects, value): self.effects, self.payload = effects, value
    def __call__(self): self.effects.append(self.payload)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('kind', ['opaque', 'retained_opaque', 'lambda', 'computed', 'known_changed', 'named_changed'])
@pytest.mark.parametrize('strict', [False, True])
def test_actual_sdk_selected_gate_policy(version, kind, strict):
    p = bound_surface(version)
    p.ns['vnf_player'].strict_action_bindings = strict
    if kind in ('opaque', 'retained_opaque'):
        old = Opaque(p.effects, 'A')
        new = old if kind == 'retained_opaque' else Opaque(p.effects, 'B')
    elif kind == 'lambda':
        def create(): return p.sdk.Function(lambda: p.effects.append('A'))
        old, new = create(), create()
    elif kind == 'computed':
        a, b = ''.join(['value', ':1000']), ''.join(['value', ':1000'])
        assert a == b and a is not b
        old, new = p.sdk.Function(p.use, a), p.sdk.Function(p.use, b)
    else:
        def other(value): p.effects.append('wrong')
        old = p.sdk.Function(p.use, 'A')
        new = p.sdk.Function(other if kind == 'named_changed' else p.use,
                             'B' if kind == 'known_changed' else 'A')
    p.widget.action = old
    locator = p.ns['_vnf_button_locator'](p.widget, 'inventory')
    p.widget.action = new
    refusal, assessment = [], []
    result = p.ns['_vnf_live_button_action'](old, 'inventory', locator,
        refusal=refusal, binding_assessment=assessment)
    changed = kind in ('known_changed', 'named_changed')
    assert result is (None if changed or strict else new)
    assert refusal == (['binding_changed'] if changed else ['binding_unproven'] if strict else [])
    assert assessment == ([] if changed or strict else ['unverified'])
    if result is not None: result()
    assert bool(p.effects) is (not strict and not changed)


def test_unreadable_keyword_capture_cannot_hide_changed_named_callable():
    p = bound_surface()
    old = p.sdk.Function(p.use, 'A')
    record = p.ns['_vnf_capture_action_binding'](old)
    def other(value): pass
    new = p.sdk.Function(other, 'A'); new.kwargs = {object(): 1}
    assert p.ns['_vnf_assess_action_binding'](record, new) == 'changed'


@given(st.lists(st.booleans(), min_size=1, max_size=12))
@settings(max_examples=35, deadline=None)
def test_known_child_change_dominates_any_opaque_sequence(changes):
    p = bound_surface()
    old = [Opaque([], 'old')] + [p.sdk.Function(p.use, 'A') for _ in changes]
    new = [Opaque([], 'new')] + [p.sdk.Function(p.use, 'B' if changed else 'A') for changed in changes]
    record = p.ns['_vnf_capture_action_binding'](old)
    assert p.ns['_vnf_assess_action_binding'](record, new) == ('changed' if any(changes) else 'unverified')


@pytest.mark.parametrize('strict', [False, True])
def test_real_public_rebuild_retains_original_evidence_and_final_receipt(strict):
    e, sdk, root, use, effects = surface()
    e.ns['vnf_player'].strict_action_bindings = strict
    original = Opaque(effects, 'A'); root.child.action = original
    e.publish(); first = current(e); revision = first['binding_revision']
    locator = e.ns['_vnf_runtime'].action_binding_rows[first['id']][2]
    ctx, posts = public(e)
    def post(path, command, **kw):
        posts.append(command)
        result = e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
        assert not result or result.get('success') is not False, result
        return 200, dict(ok=True, success=True, action_id=1, transaction_state='accepted', pending=True)
    ctx.client._post = post
    handlers.handle_state(ctx, {'brief':False})
    for value in ('B', 'C', 'D'):
        root.child.action = Opaque(effects, value); e.publish()
        assert current(e)['binding_revision'] == revision
        assert e.ns['_vnf_runtime'].action_binding_rows[first['id']][2] is locator
        assert locator[13][1] is original
    result = handlers.handle_act(ctx, {'target':'1', 'wait':False})
    assert result.get('ok'), result
    e.ns['_vnf_execute_native_action_once']()
    receipts = [row for row in e.p.events if row.get('command') == 'act']
    receipt = receipts[-1]
    assert receipt['execution_pending'] is False
    if strict:
        assert effects == [] and receipt['reason'] == 'binding_unproven'
        assert receipt['binding_counts']['binding_unproven_refusals'] == 1
    else:
        assert effects == ['D'] and receipt['binding_validation'] == 'unverified'
        assert receipt['binding_counts']['unverified_executions'] == 1
    before = copy.deepcopy(e.ns['_vnf_runtime'].action_binding_counts)
    e.ns['_vnf_execute_native_action_once']()
    assert e.ns['_vnf_runtime'].action_binding_counts == before


def test_computed_argument_continuity_keeps_old_evidence_then_retires_known_change():
    e, sdk, root, use, effects = surface()
    old = ''.join(['value', ':1000']); root.child.action = sdk.Function(use, old)
    e.publish(); initial = current(e); locator = e.ns['_vnf_runtime'].action_binding_rows[initial['id']][2]
    root.child.action = sdk.Function(use, ''.join(['value', ':1000'])); e.publish()
    assert current(e)['binding_revision'] == initial['binding_revision']
    assert e.ns['_vnf_runtime'].action_binding_rows[initial['id']][2] is locator
    root.child.action.args = ('changed',); e.publish()
    assert current(e)['binding_revision'] != initial['binding_revision']


@pytest.mark.parametrize('strict', [False, True])
@given(order=st.permutations((0,1,2)), sensitive=st.booleans(), selected=st.integers(0,2))
@settings(max_examples=30, deadline=None)
def test_opaque_loop_position_is_unverified_not_semantic_proof(strict, order, sensitive, selected):
    from test_visible_action_scrape import shim, Button, NativeScreen, native_screen_roots
    ns = shim(); ns['vnf_player'].strict_action_bindings = strict; effects = []
    def make(payload):
        button = Button('Use', Opaque(effects,payload), sensitive)
        button._location = ('owned-loop.rpy', 10)
        return button
    old = [make(i) for i in range(3)]
    root = NativeScreen(*old); native_screen_roots(ns, lambda:[('panel',root)])
    locator = ns['_vnf_button_locator'](old[selected],'panel')
    root.children = [make(i) for i in order]
    assessment = []
    result = ns['_vnf_live_button_action'](old[selected].action,'panel',locator,binding_assessment=assessment)
    if strict or not sensitive:
        assert result is None and effects == []
    else:
        assert result is root.children[selected].action and assessment == ['unverified']
        result()
        assert effects == [order[selected]]  # Explicit positional compatibility, never claimed old semantics.


@pytest.mark.parametrize('target', ['instance','lambda','method'])
def test_known_named_callable_change_is_not_unknown_compatibility(target):
    p=bound_surface(); p.ns['vnf_player'].strict_action_bindings=False
    class Other:
        def __call__(self,*args): pass
        def method(self,*args): pass
    other=Other()
    current=other if target=='instance' else other.method if target=='method' else lambda *args:None
    action=p.sdk.Function(current,'Potion')
    assert p.ns['_vnf_assess_action_binding'](p.locator[13],action)=='changed'


def test_known_setter_field_change_survives_other_missing_field():
    p=bound_surface(); obj=NS(a=0,b=0)
    old=p.sdk.SetField(obj,'a',1); record=p.ns['_vnf_capture_action_binding'](old)
    new=p.sdk.SetField(obj,'b',1); del new.value
    assert p.ns['_vnf_assess_action_binding'](record,new)=='changed'


@pytest.mark.parametrize('strict', [False, True])
def test_actual_setup_step_counts_dispatch_or_refusal_and_reports_choice(strict):
    from test_shim_static import load_shim_functions, parse_shim_python, exec_shim_nodes
    e,sdk,root,use,effects=surface(); ns=e.ns
    ns=load_shim_functions('_vnf_execute_pre_resolve_steps','_vnf_match_step_button',namespace=ns)
    exec_shim_nodes([node for node in parse_shim_python().body if getattr(node,'name',None)=='_VNFPreResolveState'],ns)
    ns['_vnf_preresolve']=ns['_VNFPreResolveState']()
    ns['vnf_player'].strict_action_bindings=strict
    ns['vnf_player'].pre_resolve_step_delay=1
    ns['_vnf_time_module']=NS(time=lambda:e.p.env['now'])
    root.child.action=Opaque(effects,'setup')
    step=dict(type='click_button',label='Use',delay=1)
    ns['_vnf_preresolve'].steps=[step]; ns['_vnf_preresolve'].button_only=True
    ns['_vnf_request'].action_nonce='setup-act'
    ns['_vnf_highlight_button']=lambda *args:True
    ns['_vnf_execute_pre_resolve_steps']()
    e.p.env['now']+=2
    ns['_vnf_execute_pre_resolve_steps']()
    if not strict: ns['_vnf_report_pending_choice'](True)
    receipt=[event for event in e.p.events if event.get('nonce')=='setup-act'][-1]
    assert receipt['success'] is (not strict), receipt.get('error')
    assert effects == ([] if strict else ['setup'])
    key='binding_unproven_refusals' if strict else 'unverified_executions'
    assert receipt['binding_counts'][key]==1
    if not strict: assert receipt['binding_validation']=='unverified'
