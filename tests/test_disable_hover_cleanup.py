"""Disabling releases shim resources even when a live game's unhover unwinds."""
import sys
from types import SimpleNamespace as NS

import pytest

from test_hover_control_exit import retained_hover
from test_legacy_transport_workers import add_production
from test_target_hover_activation import RECORDS, setup


def disable_fixture(p):
    ns = p.ns
    add_production(ns, '_vnf_set_config_key')
    ns['_vnf_sys_mod'] = sys
    ns['_vnf_validate_setting'] = lambda key, value, **kwargs: value
    ns['vnf_player'].fast_forward = True
    resources = dict(poll=True, mouse=True, turbo=True, fast_forward=True,
                     preferences=True, autoskip=True, scroll=True)

    def release(name):
        resources[name] = False

    ns['_vnf_release_choice_scroll'] = lambda: release('scroll')
    ns['_vnf_scroll'] = NS(reset=lambda: None)
    ns['_vnf_retire_request_poll'] = lambda: release('poll')
    ns['_vnf_autoskip'] = NS(clear_resolve=lambda: release('autoskip'))
    ns['_vnf_release_mouse_claim'] = lambda owner, all_owners: release('mouse')
    ns['_vnf_restore_turbo'] = lambda: release('turbo')

    def disable_fast_forward():
        release('fast_forward')
        ns['vnf_player'].fast_forward = False

    ns['_vnf_disable_fast_forward'] = disable_fast_forward
    ns['_vnf_pref_restore_all'] = lambda: release('preferences')
    runtime = ns['_vnf_runtime']
    runtime.click_render_pending = object()
    runtime._vnf_screenshot_pending = object()
    before_token = runtime.poll_enabled_token
    return resources, before_token


def assert_disabled(p, resources, before_token):
    runtime = p.ns['_vnf_runtime']
    assert p.ns['vnf_player'].enabled is False
    assert p.ns['vnf_player'].fast_forward is True  # Preserve requested playback setting.
    assert not any(resources.values()), resources
    assert runtime.poll_enabled_token is not before_token
    assert runtime.click_render_pending is None
    assert runtime._vnf_screenshot_pending is None
    assert runtime.target_hover_claim is None
    assert p.ns['renpy'].current_screen() is p.poller
    assert p.ns['renpy'].display.screen.current_screen_stack == []


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('claim', ['retained', 'pending', 'both'])
@pytest.mark.parametrize('base', [Exception, BaseException])
def test_disable_finishes_cleanup_and_preserves_first_callback_exception(version, claim, base):
    p = retained_hover(version)
    runtime = p.ns['_vnf_runtime']
    retained = runtime.target_hover_claim
    # Both producers can own hover stages. The release primitive validates each
    # original scope; this second stage deliberately shares that live owner.
    pending = dict(retained, released=False)
    runtime._vnf_pending_click = {'_target_activation': pending} if claim != 'retained' else None
    if claim == 'pending':
        runtime.target_hover_claim = None
    resources, before_token = disable_fixture(p)
    calls = []
    original = type('NativeUnwind', (base,), {})('first callback')
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (type(original),) if base is BaseException else ()

    def fail(name, error):
        def callback():
            assert p.ns['renpy'].current_screen() is p.owner
            calls.append(name)
            raise error
        return callback

    retained['unhovered'] = fail('retained', original)
    pending['unhovered'] = fail('pending', original if claim == 'pending'
                               else RuntimeError('secondary callback'))
    with pytest.raises(type(original)) as raised:
        p.ns['_vnf_set_config_key']('enabled', False)
    assert raised.value is original
    assert calls == {'retained': ['retained'], 'pending': ['pending'],
                     'both': ['retained', 'pending']}[claim]
    assert_disabled(p, resources, before_token)
    assert all(stage['released'] for stage in
               ([retained] if claim == 'retained' else [pending] if claim == 'pending'
                else [retained, pending]))
    # Retired callbacks never run again, even if the user repeats disable.
    p.ns['_vnf_set_config_key']('enabled', False)
    assert len(calls) == (2 if claim == 'both' else 1)


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('boundary', ['load', 'rollback', 'context', 'owner'])
def test_disable_never_runs_stale_hover_callbacks(version, boundary):
    p = retained_hover(version)
    runtime = p.ns['_vnf_runtime']
    stage = runtime.target_hover_claim
    runtime._vnf_pending_click = {'_target_activation': stage}
    calls = []
    stage['unhovered'] = lambda: calls.append('stale')
    if boundary == 'load':
        runtime.command_poll_epoch = object()
    elif boundary == 'rollback':
        runtime.timeline_serial += 1
    elif boundary == 'context':
        p.e.p.contexts[-1].current = 'restored-node'
    else:
        p.e.layers['screens'].clear()
    resources, before_token = disable_fixture(p)
    assert p.ns['_vnf_set_config_key']('enabled', False) == (True, False)
    assert calls == [] and stage['released'] is True
    assert_disabled(p, resources, before_token)


@pytest.mark.parametrize('version', list(RECORDS))
def test_disable_after_real_pending_hover_releases_once(version):
    p = setup(version)
    calls = []
    p.owner.child.unhovered = lambda: calls.append('unhovered')
    p.queue()
    p.ns['_vnf_execute_native_action_once']()  # Hover is staged; no click has fired.
    runtime = p.ns['_vnf_runtime']
    stage = runtime._vnf_pending_click['_target_activation']
    resources, before_token = disable_fixture(p)
    assert p.ns['_vnf_set_config_key']('enabled', False) == (True, False)
    assert calls == ['unhovered'] and stage['released'] is True
    assert p.effects == []
    assert_disabled(p, resources, before_token)


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('native_control', [False, True])
def test_remote_set_reports_ordinary_error_but_preserves_native_control(batch, native_control):
    p = retained_hover('7.5.2')
    resources, before_token = disable_fixture(p)
    add_production(p.ns, '_vnf_cmd_set')
    p.ns['_vnf_setting_schema'] = lambda: {'enabled': ('bool', None, None, True)}
    original = type('JumpException' if native_control else 'CallbackError',
                    (Exception,), {})('unhover failed')
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (type(original),) if native_control else ()

    def unhover():
        raise original

    p.ns['_vnf_runtime'].target_hover_claim['unhovered'] = unhover
    command = ({'changes': {'enabled': False}} if batch else {'key': 'enabled', 'value': False})
    command['nonce'] = 'disable-callback'
    if native_control:
        with pytest.raises(type(original)) as caught:
            p.ns['_vnf_cmd_set']('set', command)
        assert caught.value is original
    else:
        p.ns['_vnf_cmd_set']('set', command)
    assert_disabled(p, resources, before_token)
    receipts = [row for row in p.e.p.events if row.get('nonce') == 'disable-callback']
    if native_control:
        assert receipts == []  # The engine owns Jump/Call; do not turn it into a refusal.
    else:
        assert len(receipts) == 1 and receipts[0]['success'] is False
        assert 'unhover failed' in str(receipts[0].get('errors') or receipts[0].get('error'))
