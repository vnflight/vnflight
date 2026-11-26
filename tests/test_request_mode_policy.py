"""Live mode switches preserve the request while reconciling its input claim."""
import ast
import sys
from types import SimpleNamespace as NS

import pytest

from test_autoskip_mouse_ownership import MouseEvents
from test_legacy_transport_workers import fixture
from test_shim_static import function_node, parse_shim_python


def mode_fixture(monkeypatch, kind='choice'):
    ns, activate, clock, events, released, starts, critical, context = fixture(kind)
    mouse = MouseEvents((False, False, False))
    monkeypatch.setitem(sys.modules, 'pygame_sdl2', NS(event=mouse,
        MOUSEMOTION=0, MOUSEBUTTONDOWN=1, MOUSEBUTTONUP=2))
    names = ('_vnf_set_config_key', '_vnf_block_mouse', '_vnf_unblock_mouse')
    exec(compile(ast.Module(body=[function_node(parse_shim_python(), name)
        for name in names], type_ignores=[]), '<actual-mode-policy>', 'exec'), ns)
    ns['_vnf_validate_setting'] = lambda key, value, **kw: value
    # These preference restorers have no request or mouse-ownership effect;
    # the configuration setter, retirement, activation and collectors are real.
    for name in ('_vnf_refresh_dialogue_advance_preferences', '_vnf_restore_turbo',
                 '_vnf_disable_fast_forward', '_vnf_pref_restore_all'):
        ns[name] = lambda: None
    scope, owner = activate('menu')
    return ns, activate, scope, owner, clock, events, mouse, context


@pytest.mark.parametrize('kind', ['choice', 'input'])
def test_switch_reconciles_deadline_without_replacing_request(monkeypatch, kind):
    ns, activate, scope, owner, clock, events, mouse, _ = mode_fixture(monkeypatch, kind)
    request = ns['_vnf_request']
    token = request.poll_token
    assert request.poll_deadline == 102
    ns['_vnf_set_config_key']('allow_user_override', True)
    assert not request.external_mode and request.poll_deadline == 0
    assert not any(mouse.blocked.values())
    clock[0] = 110
    ns['_vnf_collect_request_poll']()
    assert events == []
    ns['_vnf_set_config_key']('allow_user_override', False)
    assert request.external_mode and request.poll_deadline == 112
    assert mouse.blocked == {0: False, 1: kind == 'choice', 2: kind == 'choice'}
    clock[0] = 111
    activate('menu', scope)
    assert request.poll_deadline == 112
    assert ns['_vnf_runtime'].request_poll_owner is owner
    assert request.poll_token is token


@pytest.mark.parametrize('kind', ['choice', 'input'])
@pytest.mark.parametrize('collected', [False, True])
def test_switch_never_discards_or_reacquires_a_delivered_action(monkeypatch, kind, collected):
    ns, _, _, owner, clock, _, _, _ = mode_fixture(monkeypatch, kind)
    request = ns['_vnf_request']
    action = dict(index=1, text='answer', input_nonce='one-delivery')
    assert ns['_vnf_publish_polled_action'](owner, action, 101)
    if collected:
        ns['_vnf_collect_request_poll']()
    ns['_vnf_set_config_key']('allow_user_override', True)
    ns['_vnf_set_config_key']('allow_user_override', False)
    assert request.poll_deadline == 0
    assert owner['acquired'] and ns['_vnf_runtime'].request_poll_owner is owner
    ns['_vnf_collect_request_poll']()
    assert request.received_action['input_nonce'] == 'one-delivery'
    assert not ns['_vnf_publish_polled_action'](owner, {'index': 2}, clock[0])


@pytest.mark.parametrize('kind', ['choice', 'input'])
def test_timed_out_request_keeps_explicit_input_policy_after_resync_or_mode_toggle(monkeypatch, kind):
    ns, activate, scope, owner, clock, events, mouse, _ = mode_fixture(monkeypatch, kind)
    clock[0] = 103
    ns['_vnf_collect_request_poll']()
    assert [event['type'] for event in events] == ['external_timeout']
    activate('menu', scope)
    ns['_vnf_set_config_key']('allow_user_override', True)
    ns['_vnf_set_config_key']('allow_user_override', False)
    request = ns['_vnf_request']
    assert request.poll_timed_out and request.external_mode
    assert request.poll_deadline == 0
    assert mouse.blocked == {0: False, 1: kind == 'choice', 2: kind == 'choice'}
    assert ns['_vnf_runtime'].request_poll_owner is owner


@pytest.mark.parametrize('kind', ['choice', 'input'])
@pytest.mark.parametrize('resume', ['reenable', 'same_scope_rebind', 'rollback'])
def test_expired_native_request_does_not_get_another_timeout(monkeypatch, kind, resume):
    ns, activate, scope, _, clock, events, mouse, _ = mode_fixture(monkeypatch, kind)
    clock[0] = 103
    ns['_vnf_collect_request_poll']()
    assert [event['type'] for event in events] == ['external_timeout']
    clock[0] = 110
    if resume == 'reenable':
        ns['_vnf_set_config_key']('enabled', False)
        ns['_vnf_set_config_key']('enabled', True)
    elif resume == 'same_scope_rebind':
        ns['_vnf_retire_request_poll']()
        activate('menu', scope)
    else:
        saved = ns['_vnf_capture_request_poll_boundary']()
        ns['_vnf_runtime'].timeline_serial += 1
        ns['_vnf_runtime'].command_poll_epoch = object()
        ns['_vnf_rearm_request_poll_boundary'](saved)
    clock[0] = 113
    ns['_vnf_collect_request_poll']()
    assert [event['type'] for event in events] == ['external_timeout']
    assert ns['_vnf_request'].poll_timed_out
    assert ns['_vnf_request'].external_mode
    assert ns['_vnf_request'].poll_deadline == 0
    assert mouse.blocked == {0: False, 1: kind == 'choice', 2: kind == 'choice'}

    # A different native invocation owns a new wait, even with the same wire ID.
    activate('menu')
    assert ns['_vnf_request'].external_mode
    assert not ns['_vnf_request'].poll_timed_out
    clock[0] = 116
    ns['_vnf_collect_request_poll']()
    assert [event['type'] for event in events] == ['external_timeout', 'external_timeout']


def test_switch_releases_only_the_requests_mouse_claim(monkeypatch):
    ns, _, _, owner, _, _, mouse, _ = mode_fixture(monkeypatch)
    ns['_vnf_claim_mouse_events']('interaction', ('MOUSEMOTION', 'MOUSEBUTTONDOWN', 'MOUSEBUTTONUP'))
    ns['_vnf_stop_request_acquisition']()
    ns['_vnf_request'].obs_start = 101
    ns['_vnf_set_config_key']('allow_user_override', True)
    assert all(mouse.blocked.values())
    ns['_vnf_release_mouse_claim']('interaction')
    assert not any(mouse.blocked.values())
    ns['_vnf_set_config_key']('allow_user_override', False)
    assert ns['_vnf_request'].poll_deadline == 0 and owner['acquired']


def test_suspended_parent_reconciles_only_after_its_scope_resumes(monkeypatch):
    ns, activate, scope, owner, clock, _, mouse, context = mode_fixture(monkeypatch)
    ns['_vnf_set_config_key']('allow_user_override', True)
    original = context.current
    context.current = object()
    ns['_vnf_set_config_key']('allow_user_override', False)
    assert not any(mouse.blocked.values())
    assert not ns['_vnf_request'].external_mode
    context.current = original
    clock[0] = 101
    activate('menu', scope)
    assert ns['_vnf_request'].external_mode
    assert ns['_vnf_request'].poll_deadline == 103
    assert mouse.blocked == {0: False, 1: True, 2: True}
    assert ns['_vnf_runtime'].request_poll_owner is owner


@pytest.mark.parametrize('override', [False, True])
def test_policy_changed_while_disabled_is_applied_when_polling_resumes(monkeypatch, override):
    ns, _, _, _, _, _, mouse, _ = mode_fixture(monkeypatch)
    ns['_vnf_retire_request_poll']()
    ns['_vnf_release_mouse_claim'](None, all_owners=True)
    ns['vnf_player'].enabled = False
    ns['_vnf_set_config_key']('allow_user_override', override)
    ns['_vnf_set_config_key']('enabled', True)
    assert ns['_vnf_request'].external_mode is (not override)
    assert bool(ns['_vnf_request'].poll_deadline) is (not override)
    assert mouse.blocked == {0: False, 1: not override, 2: not override}


@pytest.mark.parametrize('retired', ['disabled', 'finished', 'request', 'owner'])
def test_policy_change_does_not_claim_mouse_for_retired_request(monkeypatch, retired):
    ns, _, scope, _, _, _, mouse, _ = mode_fixture(monkeypatch)
    ns['_vnf_set_config_key']('allow_user_override', True)
    if retired == 'disabled':
        ns['vnf_player'].enabled = False
    elif retired == 'finished':
        scope.finished = True
    elif retired == 'request':
        ns['_vnf_request'].request_id = 'new'
    else:
        ns['_vnf_runtime'].request_poll_owner = None
    ns['_vnf_set_config_key']('allow_user_override', False)
    assert not any(mouse.blocked.values())
