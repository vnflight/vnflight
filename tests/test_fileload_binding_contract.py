"""The real SDK6 FileLoad has no slot field; its declared target still binds."""
import pytest

from test_action_binding_snapshot import VERSIONS, bound_surface


@pytest.mark.parametrize('version', VERSIONS)
def test_fileload_sdk_rebuild_matches_without_inventing_old_engine_fields(version):
    p = bound_surface(version)
    before = p.sdk.FileLoad('checkpoint', confirm=False, page='private')
    after = p.sdk.FileLoad('checkpoint', confirm=False, page='private')
    assert hasattr(before, 'slot') is (version != '6.99.12')
    captured = p.ns['_vnf_capture_action_binding'](before)
    result = p.ns['_vnf_assess_action_binding'](captured, after)
    assert result == 'matched'
    assert p.ns['_vnf_binding_policy_refusal'](result) is None
    assert hasattr(before, 'slot') is (version != '6.99.12')


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('field,value', [
    ('name', 'other'), ('page', 'other'), ('confirm', True), ('newest', False),
])
def test_fileload_retained_declared_field_change_is_never_waived(version, field, value):
    p = bound_surface(version)
    action = p.sdk.FileLoad('checkpoint', confirm=False, page='private')
    captured = p.ns['_vnf_capture_action_binding'](action)
    setattr(action, field, value)
    assert p.ns['_vnf_assess_action_binding'](captured, action) == 'changed'


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_fileload_native_slot_mode_remains_part_of_binding(version):
    p = bound_surface(version)
    action = p.sdk.FileLoad('checkpoint', confirm=False, page='private')
    captured = p.ns['_vnf_capture_action_binding'](action)
    action.slot = True
    assert p.ns['_vnf_assess_action_binding'](captured, action) == 'changed'
