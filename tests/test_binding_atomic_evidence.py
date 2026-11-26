"""Cheap target evidence survives opaque tuple methods and expensive siblings."""
from collections import namedtuple

import pytest

from test_action_binding_snapshot import VERSIONS, bound_surface
from test_binding_classifier_evidence import assess


Point = namedtuple('Point', 'item count')


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['Function', 'Return'])
@pytest.mark.parametrize('changed', [False, True])
def test_namedtuple_payload_is_negative_only_binding_evidence(version, family, changed):
    p = bound_surface(version)
    def action(item):
        value = Point(item, 1)
        return p.sdk.Return(value) if family == 'Return' else p.sdk.Function(p.use, value)
    result = assess(p, action('Potion'), action('Herb' if changed else 'Potion'))
    assert result == ('changed' if changed else 'unverified')
    for strict in (False, True):
        p.ns['vnf_player'].strict_action_bindings = strict
        assert p.ns['_vnf_binding_policy_refusal'](result) == (
            'binding_changed' if changed else 'binding_unproven' if strict else None)


def test_tuple_payload_never_invokes_custom_methods_or_properties():
    p = bound_surface(); calls = []
    class OpaqueTuple(tuple):
        def __len__(self): calls.append('len'); raise AssertionError()
        def __iter__(self): calls.append('iter'); raise AssertionError()
        def __getitem__(self, key): calls.append('getitem'); raise AssertionError()
        def __eq__(self, other): calls.append('eq'); raise AssertionError()
        def __getattribute__(self, name): calls.append('getattribute'); raise AssertionError()
        @property
        def __dict__(self): calls.append('dict'); raise AssertionError()
    old, equal, changed = (tuple.__new__(OpaqueTuple, (item, 1)) for item in ('Potion', 'Potion', 'Herb'))
    assert assess(p, p.sdk.Return(old), p.sdk.Return(equal)) == 'unverified'
    assert assess(p, p.sdk.Return(old), p.sdk.Return(changed)) == 'changed'
    # This is argument-payload evidence, not permission to interpret an opaque
    # tuple subclass as a native action sequence.
    assert assess(p, old, changed) == 'unverified'
    assert calls == []


def test_tuple_payload_extension_preserves_existing_object_field_policy():
    p = bound_surface()
    class Item(tuple): pass
    old, new = Item(('same',)), Item(('same',))
    old.name, new.name = 'Potion', 'Herb'
    action = p.sdk.Return(old)
    record = p.ns['_vnf_capture_action_binding'](action)
    assert p.ns['_vnf_assess_action_binding'](record, p.sdk.Return(new)) == 'changed'
    old.name = 'Herb'
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('where', ['positional', 'keyword', 'late_keyword', 'before'])
@pytest.mark.parametrize('changed', [False, True])
def test_later_scalar_survives_exhausted_shared_payload_budget(version, where, changed):
    p = bound_surface(version)
    world = [[i, i, i, i] for i in range(130)]
    def action(item):
        if where == 'positional': return p.sdk.Function(p.use, world, item)
        if where == 'keyword': return p.sdk.Function(p.use, world=world, z_item=item)
        if where == 'late_keyword': return p.sdk.Function(p.use, world, item=item)
        return p.sdk.Function(p.use, item, world)
    assert assess(p, action('Potion'), action('Herb' if changed else 'Potion')) == (
        'changed' if changed else 'unverified')


def test_later_sdk_identity_field_survives_expensive_previous_field():
    p = bound_surface()
    # Show's transition is an explicitly identity-bound SDK field following
    # potentially expensive args and kwargs, including on SDK6.
    old, new = p.sdk.Show('panel'), p.sdk.Show('panel')
    old.args = new.args = ([[i] * 4 for i in range(130)],)
    old.transition, new.transition = object(), object()
    assert assess(p, old, new) == 'changed'
    new.transition = old.transition
    assert assess(p, old, new) == 'unverified'


@pytest.mark.parametrize('shape', ['wide', 'deep', 'cycle'])
def test_header_preservation_does_not_unbound_recursive_capture(shape):
    p = bound_surface(); count = [0]
    original = p.ns['_vnf_capture_binding_value']
    def counted(*args, **kwargs):
        count[0] += 1
        assert count[0] <= 10000, 'Payload capture must stay bounded'
        return original(*args, **kwargs)
    p.ns['_vnf_capture_binding_value'] = counted
    if shape == 'wide':
        # A small DAG representing a combinatorially large tree.
        payload = [0] * 512
        for _ in range(8): payload = [payload] * 512
    elif shape == 'deep':
        payload = Point('Potion', 1)
        for _ in range(100): payload = Point(payload, 1)
    else:
        child = []
        payload = Point(child, 1)
        child.append(payload)
    action = p.sdk.Function(p.use, payload, 'Potion')
    record = p.ns['_vnf_capture_action_binding'](action)
    capture_calls = count[0]
    count[0] = 0
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'
    assert capture_calls < 5000 and count[0] < 10000


def test_exhausted_recursive_dictionary_payload_stays_unverified():
    p = bound_surface()
    value = {str(i): i for i in range(300)}
    assert assess(p, p.sdk.Return(value), p.sdk.Return(dict(value))) == 'unverified'


def test_retained_native_payload_mutation_and_opaque_hover_policy_are_unchanged():
    p = bound_surface()
    value = ['Potion']; action = p.sdk.Return(value)
    record = p.ns['_vnf_capture_action_binding'](action)
    value[0] = 'Herb'
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'changed'
    class Item: pass
    item = Item(); item.hovered = False
    action = p.sdk.Function(p.use, item)
    record = p.ns['_vnf_capture_action_binding'](action)
    item.hovered = True
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'
