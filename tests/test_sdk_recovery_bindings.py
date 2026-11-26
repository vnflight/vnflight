"""Exact SDK recovery contracts do not grant arbitrary functions or subclasses trust."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from sdk_action_bindings import install
from test_action_binding_snapshot import VERSIONS, bound_surface


def recovery_surface(version):
    p = bound_surface(version)
    rows = json.loads((Path(__file__).parent / 'fixtures/engine_recovery_bindings.json').read_text())[version]
    env = dict(renpy=NS(), Action=p.sdk.Action)
    for row in rows:
        exec(compile(row['source'], row['path'], 'exec'), env)
    p.ns['renpy'].display = NS(error=NS(rollback_action=env['rollback_action']))
    p.ns['renpy'].exports = NS(utter_restart=env['utter_restart'])
    setattr(p.ns['renpy'].store, '_m1__errorhandling__ErrorQuit', env['__ErrorQuit'])
    runtime = p.ns['_vnf_runtime']
    install(p.ns, version)
    runtime.action_binding_recovery_functions = p.ns['_vnf_capture_sdk_recovery_functions']()
    return p, env


@pytest.mark.parametrize('version', VERSIONS)
def test_exact_exception_rollback_and_quit_have_strict_contracts(version):
    p, env = recovery_surface(version)
    for before, current in [(env['rollback_action'], env['rollback_action']),
                            (env['utter_restart'], env['utter_restart']),
                            (env['__ErrorQuit'](), env['__ErrorQuit']())]:
        captured = p.ns['_vnf_capture_action_binding'](before)
        result = p.ns['_vnf_assess_action_binding'](captured, current)
        assert result == 'matched'
        assert p.ns['_vnf_binding_policy_refusal'](result) is None


@pytest.mark.parametrize('version', VERSIONS)
def test_ignore_uses_existing_sdk_curry_contract(version):
    p, env = recovery_surface(version)
    curry = getattr(p.sdk, 'Partial', None) or p.sdk.Curry
    before, same, changed = (curry(env['_returns'], value) for value in (False, False, True))
    captured = p.ns['_vnf_capture_action_binding'](before)
    assert p.ns['_vnf_assess_action_binding'](captured, same) == 'matched'
    assert p.ns['_vnf_assess_action_binding'](captured, changed) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_recovery_alias_replacement_and_subclass_do_not_gain_contract(version):
    p, env = recovery_surface(version)
    action = env['rollback_action']
    captured = p.ns['_vnf_capture_action_binding'](action)
    # A game can replace a module attribute; capture-once does not register it.
    replacement = lambda: None
    replacement.__name__ = 'rollback_action'
    p.ns['renpy'].display.error.rollback_action = replacement
    assert p.ns['_vnf_assess_action_binding'](captured, replacement) == 'changed'
    assert p.ns['_vnf_assess_action_binding'](
        p.ns['_vnf_capture_action_binding'](replacement), replacement) == 'unverified'
    subclass = type('_m1__errorhandling__ErrorQuit', (env['__ErrorQuit'],), {})
    value = subclass()
    assert p.ns['_vnf_assess_action_binding'](
        p.ns['_vnf_capture_action_binding'](value), value) == 'unverified'


@pytest.mark.parametrize('version', VERSIONS)
def test_retained_sdk_recovery_code_and_extra_fields_cannot_change_silently(version):
    p, env = recovery_surface(version)
    action = env['rollback_action']
    captured = p.ns['_vnf_capture_action_binding'](action)
    action.__code__ = (lambda: None).__code__
    assert p.ns['_vnf_assess_action_binding'](captured, action) == 'changed'
    altered = p.ns['_vnf_capture_action_binding'](action)
    assert p.ns['_vnf_assess_action_binding'](altered, action) == 'unverified'
    quit_action = env['__ErrorQuit']()
    captured = p.ns['_vnf_capture_action_binding'](quit_action)
    quit_action.target = 'another'
    assert p.ns['_vnf_assess_action_binding'](captured, quit_action) == 'changed'


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_retained_restart_default_change_is_negative_evidence(version):
    p, env = recovery_surface(version)
    action = env['utter_restart']
    captured = p.ns['_vnf_capture_action_binding'](action)
    action.__defaults__ = (True,)
    assert p.ns['_vnf_assess_action_binding'](captured, action) == 'changed'
