"""Indexed binding evidence retains the prior typed, bounded comparison rules."""
from functools import lru_cache

import pytest
from hypothesis import given, settings, strategies as st

from test_action_binding_snapshot import bound_surface


@pytest.fixture(scope='module')
def binding():
    return bound_surface().ns


def old_dict_assessment(ns, before, after):
    """Pre-index all-pairs rule, including ambiguity and spent-budget keys."""
    if len(before[1]) != len(after[1]):
        return 'changed'
    compare = ns['_vnf_binding_value_assessment']
    parts = []
    for key, value in before[1]:
        matches, uncertain = [], False
        for new_key, new_value in after[1]:
            result = compare(key, new_key)
            if result == 'matched':
                matches.append(new_value)
            uncertain |= result == 'unverified'
        if len(matches) > 1:
            parts.append('unverified')
        elif not matches:
            if not uncertain:
                return 'changed'
            parts.append('unverified')
        else:
            parts.append(compare(value, matches[0]))
    return ns['_vnf_binding_reduce'](parts)


scalar = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), st.text(), st.binary())
scalar_evidence = st.one_of(st.just(('unknown',)), scalar.map(lambda v: ('value', type(v), v)))
@st.composite
def dictionary_pairs(draw):
    size = draw(st.integers(min_value=0, max_value=30))
    entries = st.lists(st.tuples(scalar_evidence, scalar_evidence), min_size=size, max_size=size)
    before = ('dict', tuple(draw(entries)))
    after = ('dict', tuple(draw(entries)))
    return before, after


@given(dictionary_pairs())
@settings(max_examples=300, deadline=None)
def test_index_matches_all_pairs_reference(pair):
    # Reuse only immutable functions; constructing the SDK/shim dominates this test.
    ns = _namespace()
    before, after = pair
    assert ns['_vnf_binding_value_assessment'](before, after) == old_dict_assessment(ns, before, after)


@lru_cache(maxsize=1)
def _namespace():
    return bound_surface().ns


@pytest.mark.parametrize('size,budget', [(0, 512), (1, 512), (250, 512), (300, 512), (10, 3)])
@pytest.mark.parametrize('change', ['equal', 'value', 'key', 'reverse'])
def test_captured_dictionary_budget_and_order(binding, size, budget, change):
    old = {str(i): i for i in range(size)}
    new = dict(reversed(list(old.items()))) if change == 'reverse' else dict(old)
    if size and change == 'value': new['0'] = 'changed'
    if size and change == 'key': new['replacement'] = new.pop('0')
    capture = binding['_vnf_capture_binding_value']
    before, after = (capture(value, budget=[budget]) for value in (old, new))
    assert binding['_vnf_binding_value_assessment'](before, after) == old_dict_assessment(binding, before, after)


def test_nan_duplicates_unknowns_and_numeric_type_identity(binding):
    compare = binding['_vnf_binding_value_assessment']
    value = lambda v: ('value', type(v), v)
    for keys in ([float('nan')], [float('nan'), float('nan')], [True, 1, 1.0], [b'a', 'a']):
        before = ('dict', tuple((value(k), value(i)) for i, k in enumerate(keys)))
        after = ('dict', tuple(reversed(before[1])))
        assert compare(before, after) == old_dict_assessment(binding, before, after)
    assert compare(('dict', ((value(True), value(1)),)), ('dict', ((value(1), value(1)),))) == 'changed'
    unknown = ('unknown',)
    before = ('dict', ((value('a'), value(1)), (unknown, unknown)))
    after = ('dict', ((value('a'), value(2)), (unknown, unknown)))
    assert compare(before, after) == 'changed'


def test_registry_replacement_mutation_and_metaclass_hooks(binding):
    calls = []
    class Meta(type):
        def __hash__(cls): calls.append('hash'); raise AssertionError()
        def __eq__(cls, other): calls.append('eq'); raise AssertionError()
    class Action(metaclass=Meta): pass
    class Other(metaclass=Meta): pass
    runtime = binding['_vnf_runtime']
    original = runtime.action_binding_types
    lookup = binding['_vnf_binding_type_name']
    try:
        runtime.action_binding_types = {(False, id(Action)): (Action, 'Return')}
        assert lookup(Action) == 'Return'
        assert lookup(Other) is None
        # Same-size mutations and replacement cannot leave a stale cached name.
        runtime.action_binding_types[(False, id(Action))] = (Action, 'Jump')
        assert lookup(Action) == 'Jump'
        runtime.action_binding_types = {(False, id(Action)): (Other, 'Return')}
        assert lookup(Action) is None
        runtime.action_binding_types[(True, id(Action))] = (Action, 'list')
        assert lookup(Action, container=True) == 'list'
        del runtime.action_binding_types[(True, id(Action))]
        assert lookup(Action, container=True) is None
        assert calls == []
    finally:
        runtime.action_binding_types = original


def test_scalar_fast_path_preserves_mode_validation_and_budget(binding):
    capture = binding['_vnf_capture_binding_value']
    for scalar in (None, True, 1, 1 << 80, 1.0, float('nan'), 'x', b'x'):
        for mode in ('items', 'identity_items', 'mapping', 'identity_mapping'):
            with pytest.raises(ValueError): capture(scalar, mode, atomic=True)
        assert capture(scalar, budget=[0]) == ('unknown',)
        result = capture(scalar, atomic=True, budget=[0])
        assert result[:2] == ('value', type(scalar))
        assert result[2] is scalar


def test_scalar_index_does_not_hash_or_compare_custom_values(binding):
    calls = []
    class ScalarLike(int):
        def __hash__(self): calls.append('hash'); raise AssertionError()
        def __eq__(self, other): calls.append('eq'); raise AssertionError()
    value = ScalarLike(1)
    assert binding['_vnf_binding_scalar_key'](('value', type(value), value)) is None
    assert calls == []
