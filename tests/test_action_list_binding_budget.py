"""A large action payload cannot erase later bounded SDK target evidence."""
import pytest

from test_action_binding_snapshot import VERSIONS, bound_surface
from test_binding_classifier_evidence import assess


def target(sdk, family, value):
    if family == 'Confirm':
        return sdk.Confirm('Continue?', sdk.Jump(value))
    if family == 'SetVariable':
        return sdk.SetVariable(value, 1)
    return getattr(sdk, family)(value)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['Jump', 'Hide', 'SetVariable', 'Call', 'Confirm'])
@pytest.mark.parametrize('changed', [False, True])
def test_later_sdk_target_survives_large_first_action_in_both_policies(version, family, changed):
    p = bound_surface(version)
    if not hasattr(p.sdk, family):
        pytest.skip('This SDK does not define this action')
    world = [[i] * 5 for i in range(150)]
    old = [p.sdk.Function(p.use, world), target(p.sdk, family, 'a')]
    new = [p.sdk.Function(p.use, world), target(p.sdk, family, 'b' if changed else 'a')]
    outcome = assess(p, old, new)
    assert outcome == ('changed' if changed else 'unverified')
    for strict in (False, True):
        p.ns['vnf_player'].strict_action_bindings = strict
        assert p.ns['_vnf_binding_policy_refusal'](outcome) == (
            'binding_changed' if changed else 'binding_unproven' if strict else None)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('direction', ['small_to_large', 'large_to_small'])
def test_payload_budget_boundary_does_not_hide_later_changed_target(version, direction):
    p = bound_surface(version)
    worlds = ([], [[i] * 5 for i in range(150)])
    if direction == 'large_to_small':
        worlds = worlds[::-1]
    assert assess(p, [p.sdk.Function(p.use, worlds[0]), p.sdk.Jump('a')],
                     [p.sdk.Function(p.use, worlds[1]), p.sdk.Jump('b')]) == 'changed'


def test_retained_action_list_freezes_later_target_even_after_large_payload():
    p = bound_surface()
    actions = [p.sdk.Function(p.use, [[i] * 5 for i in range(150)]), p.sdk.Jump('a')]
    record = p.ns['_vnf_capture_action_binding'](actions)
    actions[1].label = 'b'
    assert p.ns['_vnf_assess_action_binding'](record, actions) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['Function', 'Partial', 'Curry'])
@pytest.mark.parametrize('change', ['none', 'callable', 'argument', 'keyword', 'receiver'])
def test_later_callable_and_scalar_arguments_keep_negative_evidence(version, family, change):
    p = bound_surface(version)
    if not hasattr(p.sdk, family):
        pytest.skip('This SDK does not define this wrapper')
    class Receiver:
        def use(self, item): pass
    receiver = Receiver()
    def other(item): pass
    before = receiver.use if change == 'receiver' else p.use
    after = Receiver().use if change == 'receiver' else other if change == 'callable' else before
    factory = getattr(p.sdk, family)
    old = factory(before, item='a') if change == 'keyword' else factory(before, 'a')
    new = factory(after, item='b') if change == 'keyword' else factory(after, 'b' if change == 'argument' else 'a')
    world = [[i] * 5 for i in range(150)]
    outcome = assess(p, [p.sdk.Function(p.use, world), old], [p.sdk.Function(p.use, world), new])
    assert outcome == ('unverified' if change == 'none' else 'changed')
    for strict in (False, True):
        p.ns['vnf_player'].strict_action_bindings = strict
        assert p.ns['_vnf_binding_policy_refusal'](outcome) == (
            'binding_changed' if change != 'none' else 'binding_unproven' if strict else None)


def test_full_callable_record_and_header_record_do_not_falsely_differ():
    p = bound_surface()
    action = p.sdk.Function(p.use, 'a')
    normal = p.ns['_vnf_capture_action_binding'](action)
    header = p.ns['_vnf_capture_action_binding'](action, budget=[-1, 512])
    compare = p.ns['_vnf_compare_action_binding_records']
    assert compare(normal, header) == compare(header, normal) == 'unverified'


def test_action_headers_have_an_independent_shared_bound():
    p = bound_surface()
    original = p.ns['_vnf_action_binding_fields']
    original_capture = p.ns['_vnf_capture_action_binding']
    original_header = p.ns['_vnf_capture_binding_header']
    visits = []
    capture_calls = [0]
    def counted(action):
        visits.append(action)
        assert len(visits) <= 512
        return original(action)
    p.ns['_vnf_action_binding_fields'] = counted
    def counted_capture(*args, **kwargs):
        capture_calls[0] += 1
        # At most 512 admitted headers plus the pending siblings along the
        # bounded depth-first route; exhausted branches never expand again.
        assert capture_calls[0] <= 512 * 17
        return original_capture(*args, **kwargs)
    p.ns['_vnf_capture_action_binding'] = counted_capture
    p.ns['_vnf_capture_binding_header'] = lambda *args, **kwargs: counted_header(*args, **kwargs)
    def counted_header(*args, **kwargs):
        capture_calls[0] += 1
        assert capture_calls[0] <= 512 * 17
        return original_header(*args, **kwargs)
    payload = p.sdk.Jump('a')
    for _ in range(15):
        payload = [payload] * 512
    record = p.ns['_vnf_capture_action_binding'](payload)
    assert record[0] == 'sequence'
    assert 0 < len(visits) <= 512


def test_exhausted_action_headers_do_not_invoke_custom_container_hooks():
    p = bound_surface(); calls = []
    class CustomList(list):
        def __len__(self): calls.append('len'); raise AssertionError()
        def __iter__(self): calls.append('iter'); raise AssertionError()
        def __eq__(self, other): calls.append('eq'); raise AssertionError()
    world = [[i] * 5 for i in range(150)]
    old = [p.sdk.Function(p.use, world), CustomList([p.sdk.Jump('a')])]
    new = [p.sdk.Function(p.use, world), CustomList([p.sdk.Jump('b')])]
    assert assess(p, old, new) == 'unverified'
    assert calls == []
