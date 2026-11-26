"""Keyword names retain native bytes/text types; values retain SDK semantics."""
import pytest

from sdk_action_bindings import install
from test_visible_action_scrape import shim


@pytest.mark.parametrize('version,profile', [
    (version, profile) for version in ('6.99.12', '7.5.2', '8.5.2')
    for profile in ('Function', 'Show', 'Call')
    if not (version == '6.99.12' and profile == 'Call')])
def test_actual_sdk_keyword_binding_stable_and_mutated(version, profile):
    ns = shim(); sdk = install(ns, version)
    effects = []
    def callback(**kw): effects.append(kw)
    def make(**kw):
        return getattr(sdk, profile)(callback if profile == 'Function' else 'owned', **kw)
    action = make(item=1)
    record = ns['_vnf_capture_action_binding'](action)
    assert record[0] == 'sdk'
    assert ns['_vnf_assess_action_binding'](record, make(item=1)) == 'matched'
    assert ns['_vnf_assess_action_binding'](record, make(other=1)) == 'changed'
    assert ns['_vnf_assess_action_binding'](record, make(item=2)) == 'changed'
    action.kwargs['item'] = 2
    assert ns['_vnf_assess_action_binding'](record, action) == 'changed'
    if profile == 'Function':
        make(item=1)()
        assert effects == [{'item': 1}]


@pytest.mark.parametrize('mode', ['mapping', 'identity_mapping'])
def test_native_byte_keyword_keys_are_not_lost_under_unicode_compilation(mode):
    ns = shim(); capture = ns['_vnf_capture_binding_value']
    record = capture({b'item': 1}, mode)
    assert record[0] == 'mapping' and record[1][0][0] == b'item'
    assert type(record[1][0][0]) is bytes
    assert ns['_vnf_binding_value_assessment'](record, capture({b'item': 1}, mode)) == 'matched'
    assert ns['_vnf_binding_value_assessment'](record, capture({b'other': 1}, mode)) == 'changed'
    with pytest.raises(ValueError): capture({1: 1}, mode)
