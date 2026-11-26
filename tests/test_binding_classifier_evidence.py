"""Both sides of the selected-binding policy, using verbatim SDK actions."""
import functools
from types import SimpleNamespace as NS

import pytest

from test_action_binding_snapshot import VERSIONS, bound_surface


def assess(p, old, new):
    return p.ns['_vnf_assess_action_binding'](p.ns['_vnf_capture_action_binding'](old), new)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['Function', 'Return', 'Partial', 'Curry', 'Confirm', 'ToggleField'])
@pytest.mark.parametrize('changed', [False, True])
def test_actual_sdk_rebuilt_values_distinguish_known_changes(version, family, changed):
    p = bound_surface(version); sdk = p.sdk
    if not hasattr(sdk, family): pytest.skip('This SDK has no such wrapper')
    destination = NS()
    def make(item):
        payload = ['buy', {'item': item, 'amount': 1}]
        if family in ('Function', 'Partial', 'Curry'):
            return getattr(sdk, family)(p.use, payload)
        if family == 'Return': return sdk.Return(payload)
        if family == 'Confirm': return sdk.Confirm('Continue?', sdk.Jump(item))
        return sdk.ToggleField(destination, item)
    old, new = make('Potion'), make('Herb' if changed else 'Potion')
    result = assess(p, old, new)
    assert result == ('changed' if changed else 'unverified' if family in ('Function', 'Partial', 'Curry') else 'matched')
    for strict in (False, True):
        p.ns['vnf_player'].strict_action_bindings = strict
        assert p.ns['_vnf_binding_policy_refusal'](result) == (
            'binding_changed' if changed else 'binding_unproven' if strict and result == 'unverified' else None)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['Function', 'Return', 'Partial', 'Confirm'])
def test_retained_action_cannot_hide_nested_mutation(version, family):
    p = bound_surface(version)
    if not hasattr(p.sdk, family): pytest.skip('This SDK has no such wrapper')
    value = {'item': ['Potion']}
    old = (p.sdk.Return(value) if family == 'Return' else
           p.sdk.Confirm('Buy?', p.sdk.Return(value)) if family == 'Confirm' else
           getattr(p.sdk, family)(p.use, value))
    record = p.ns['_vnf_capture_action_binding'](old)
    value['item'][0] = 'Herb'
    assert p.ns['_vnf_assess_action_binding'](record, old) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_plain_argument_field_changes_are_negative_evidence_without_game_callbacks(version):
    p = bound_surface(version); calls = []
    class Item:
        def __init__(self, name): self.name = name
        def __getattribute__(self, name):
            calls.append('attribute'); return object.__getattribute__(self, name)
        def __eq__(self, other): calls.append('eq'); return False
        def __ne__(self, other): calls.append('ne'); return True
        def __deepcopy__(self, memo): calls.append('copy'); raise AssertionError()
    a = Item('Potion')
    old = p.sdk.Function(p.use, a)
    record = p.ns['_vnf_capture_action_binding'](old)
    assert p.ns['_vnf_assess_action_binding'](record, p.sdk.Function(p.use, Item('Potion'))) == 'unverified'
    assert p.ns['_vnf_assess_action_binding'](record, p.sdk.Function(p.use, Item('Herb'))) == 'changed'
    a.name = 'Herb'
    assert p.ns['_vnf_assess_action_binding'](record, old) == 'unverified'
    assert calls == []


def test_properties_and_arbitrary_container_protocols_never_run():
    p = bound_surface(); calls = []
    class PropertyObject:
        @property
        def __dict__(self): calls.append('property'); return {'item': 'Herb'}
        def __eq__(self, other): calls.append('eq'); return False
    class CustomList(list):
        def __len__(self): calls.append('len'); raise AssertionError()
        def __iter__(self): calls.append('iter'); raise AssertionError()
        def __eq__(self, other): calls.append('eq'); raise AssertionError()
    for obj in (PropertyObject(), CustomList(['Potion'])):
        assert assess(p, p.sdk.Function(p.use, obj), p.sdk.Function(p.use, obj)) == 'unverified'
    assert assess(p, CustomList([p.sdk.Return('Potion')]), CustomList([p.sdk.Return('Herb')])) == 'unverified'
    assert calls == []


def test_retained_custom_callable_does_not_supply_positive_binding_proof():
    p = bound_surface()
    class Use:
        def __init__(self): self.item = 'Potion'
        def __call__(self): return self.item
        def __eq__(self, other): raise AssertionError('must not run')
    function = Use(); action = p.sdk.Function(function)
    record = p.ns['_vnf_capture_action_binding'](action)
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'
    function.item = 'Herb'
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'


def test_registered_revertable_containers_use_native_iteration_and_keep_mutation_evidence():
    p = bound_surface(); calls = []
    class EngineList(list):
        def __iter__(self): calls.append('iter'); raise AssertionError()
    class EngineDict(dict):
        def items(self): calls.append('items'); raise AssertionError()
    p.ns['_vnf_runtime'].action_binding_types[(True, id(EngineList))] = (EngineList, 'list')
    p.ns['_vnf_runtime'].action_binding_types[(True, id(EngineDict))] = (EngineDict, 'dict')
    old = p.sdk.Return(EngineList([EngineDict(item='Potion')]))
    assert assess(p, old, p.sdk.Return(EngineList([EngineDict(item='Potion')]))) == 'matched'
    assert assess(p, old, p.sdk.Return(EngineList([EngineDict(item='Herb')]))) == 'changed'
    assert calls == []


@pytest.mark.parametrize('changed', [False, True])
def test_factory_closure_and_lambda_defaults_are_difference_evidence(changed):
    p = bound_surface()
    def factory(item):
        def buy(): return item
        return buy
    def with_default(item): return lambda item=item: item
    for make in (factory, with_default):
        old, new = make('Potion'), make('Herb' if changed else 'Potion')
        assert assess(p, p.sdk.Function(old), p.sdk.Function(new)) == ('changed' if changed else 'unverified')


def test_unknown_part_cannot_hide_a_known_difference_and_capture_is_bounded():
    p = bound_surface(); cyclic = []; cyclic.append(cyclic)
    for opaque in (cyclic, list(range(10000)), object()):
        assert assess(p, p.sdk.Function(p.use, opaque, 'Potion'),
                      p.sdk.Function(p.use, opaque, 'Herb')) == 'changed'
    assert assess(p, p.sdk.Return(cyclic), p.sdk.Return(cyclic)) == 'unverified'


def test_native_partial_is_registered_without_game_module_or_alias():
    p = bound_surface()
    assert assess(p, functools.partial(p.use, 'Potion'), functools.partial(p.use, 'Herb')) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_sdk6_equal_setter_and_different_method_receivers_remain_changed(version):
    p = bound_surface(version); destination = NS()
    assert assess(p, p.sdk.SetField(destination, 'a', 1), p.sdk.SetField(destination, 'b', 1)) == 'changed'
    class Receiver:
        def use(self): pass
        def __eq__(self, other): raise AssertionError('not observational')
    assert assess(p, p.sdk.Function(Receiver().use), p.sdk.Function(Receiver().use)) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_exact_inherited_sdk_dictionary_equality_supplies_only_negative_evidence(version):
    p = bound_surface(version)
    class Custom(p.sdk.Action, p.sdk.DictEquality):
        def __init__(self, item): self.item = [item]
        def __call__(self): raise AssertionError('must not execute while comparing')
    old = Custom('Potion')
    assert assess(p, old, Custom('Potion')) == 'unverified'
    assert assess(p, old, Custom('Herb')) == 'changed'
    record = p.ns['_vnf_capture_action_binding'](old)
    old.item[0] = 'Herb'
    assert p.ns['_vnf_assess_action_binding'](record, old) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_overridden_or_fake_dictionary_equality_does_not_acquire_sdk_contract(version):
    p = bound_surface(version); calls = []
    class Custom(p.sdk.Action, p.sdk.DictEquality):
        def __init__(self, item): self.item = item
        def __eq__(self, other): calls.append('eq'); return self.item == other.item
    class DictEquality:
        def __init__(self, item): self.item = item
        def __eq__(self, other): calls.append('fake_eq'); return self.item == other.item
    for cls in (Custom, DictEquality):
        assert assess(p, cls('Potion'), cls('Herb')) == 'unverified'
    assert calls == []
