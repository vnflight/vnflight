"""Unknown evidence does not become a change, or mask a known target change."""
import pytest

from test_action_binding_snapshot import VERSIONS, bound_surface
from test_binding_classifier_evidence import assess


@pytest.mark.parametrize('version', VERSIONS)
def test_retained_opaque_hover_state_is_not_a_declared_target(version):
    p = bound_surface(version)
    class Item:
        def __init__(self, name): self.name, self.lifted = name, False
    item = Item('Sword')
    action = p.sdk.Function(p.use, item)
    record = p.ns['_vnf_capture_action_binding'](action)
    item.lifted = True
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'unverified'
    assert p.ns['_vnf_assess_action_binding'](record, p.sdk.Function(p.use, Item('Potion'))) == 'changed'
    p.ns['vnf_player'].strict_action_bindings = False
    assert p.ns['_vnf_binding_policy_refusal']('unverified') is None
    p.ns['vnf_player'].strict_action_bindings = True
    assert p.ns['_vnf_binding_policy_refusal']('unverified') == 'binding_unproven'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('shape', ['wide', 'deep'])
def test_unknown_dictionary_keys_do_not_prove_a_change(version, shape):
    p = bound_surface(version)
    def make():
        value = {str(i): i for i in range(300)} if shape == 'wide' else {'leaf': 1}
        if shape == 'deep':
            for _ in range(20): value = {'nested': value}
        return value
    assert assess(p, p.sdk.Return(make()), p.sdk.Return(make())) == 'unverified'
    # Evidence captured before exhaustion still wins over the unknown remainder.
    assert assess(p, p.sdk.Function(p.use, 'Sword', make()),
                  p.sdk.Function(p.use, 'Potion', make())) == 'changed'


def test_unknown_key_does_not_mask_known_sibling_difference():
    p = bound_surface()
    key = ('value', str, 'known')
    old = ('dict', ((('unknown',), ('unknown',)), (key, ('value', int, 1))))
    new = ('dict', ((('unknown',), ('unknown',)), (key, ('value', int, 2))))
    assert p.ns['_vnf_binding_value_assessment'](old, new) == 'changed'
    assert p.ns['_vnf_binding_value_assessment'](new, old) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_nan_value_stability_and_real_value_change(version):
    p = bound_surface(version)
    assert assess(p, p.sdk.Return(float('nan')), p.sdk.Return(float('nan'))) == 'matched'
    assert assess(p, p.sdk.Return(float('nan')), p.sdk.Return(1.0)) == 'changed'
    value = {float('nan'): 'A', float('nan'): 'B'}
    assert assess(p, p.sdk.Return(value), p.sdk.Return(value)) == 'unverified'


@pytest.mark.parametrize('version', VERSIONS)
def test_binding_capture_never_calls_unknown_metaclass_equality_or_hash(version):
    p = bound_surface(version)
    calls = []
    class Meta(type):
        def __eq__(cls, other): calls.append('eq'); return False
        def __hash__(cls): calls.append('hash'); return type.__hash__(cls)
    class Opaque(metaclass=Meta): pass
    item = Opaque()
    assert assess(p, p.sdk.Function(p.use, item), p.sdk.Function(p.use, item)) == 'unverified'
    assert assess(p, item, item) == 'unverified'
    def use(): return item
    assert assess(p, p.sdk.Function(use), p.sdk.Function(use)) == 'matched'
    assert calls == []
