"""A profile is one confirmed bulk setting command, including on recovery."""
import time

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from vnflight.handlers import HandlerContext, handle_tool


@pytest.mark.parametrize('settings', [
    {'auto_advance': True, 'auto_advance_delay': .5},
    {'auto_advance': False, 'auto_advance_delay': .5},
    {'auto_advance_delay': .5},
])
def test_profile_recovery_preserves_receipt_without_fresh_settings(bridge, settings):
    peer = provision(bridge, 'owned-profile-recovery')
    context = HandlerContext(peer, config={'profiles': {'owned': settings}})
    initial = handle_tool(context, 'set_profile', dict(profile='owned', _transport_deadline=time.monotonic() + .2))
    assert initial['action_outcome'] == 'unconfirmed' and initial['acceptance_unknown']
    nonce = initial['command_nonce']
    command = shim(peer, 'GET', 'command')[1]['command']
    assert command['nonce'] == nonce and command['name'] == 'set'
    # The oracle is the requested profile, not a copied normalization rule:
    # delay-only never authorizes an auto_advance toggle.
    assert command['args']['changes'] == settings
    assert shim(peer, 'GET', 'command')[1]['command'] is None
    applied = [dict(key=key, value=value, old_value=False if key == 'auto_advance' else 1.0)
               for key, value in settings.items()]
    assert shim(peer, 'POST', 'event', dict(type='command_result', command='set', nonce=nonce,
        success=True, applied=applied))[0] == 200
    recovered = [handle_tool(context, 'set_profile', dict(profile='owned', command_nonce=nonce,
        _transport_deadline=time.monotonic() + .15)) for _ in range(9)]
    # Nine observations must leave capacity for an unrelated command; the
    # reported defect creates eight fresh follow-ups and exhausts the queue.
    assert peer.state()['pending_command_count'] == 0
    assert shim(peer, 'GET', 'command')[1]['command'] is None
    for result in recovered:
        assert result['action_outcome'] == 'applied' and result['ok']
        assert result['applied'] == applied and result['nonce'] == nonce
        assert not result.get('warning')
    admitted = peer._post('/command', dict(name='progress', nonce='owned-after-profile-observation'))
    assert admitted[0] == 200
    assert shim(peer, 'GET', 'command')[1]['command']['nonce'] == 'owned-after-profile-observation'


def test_profile_recovery_rejects_changed_settings_without_new_work(bridge):
    peer = provision(bridge, 'owned-profile-payload')
    context = HandlerContext(peer, config={'profiles': {'owned': {'auto_advance': False}}})
    result = handle_tool(context, 'set_profile', dict(profile='owned', _transport_deadline=time.monotonic() + .15))
    nonce = result['command_nonce']
    original = shim(peer, 'GET', 'command')[1]['command']
    context.config['profiles']['owned']['auto_advance'] = True
    # This checks payload identity, not sub-second HTTP scheduling. Give the
    # prerequisite state read time to finish so the mismatch is evaluated.
    refused = handle_tool(context, 'set_profile', dict(profile='owned', command_nonce=nonce,
        _transport_deadline=time.monotonic() + 5))
    assert refused['ok'] is False and refused['action_outcome'] == 'failed'
    assert 'different command or argument set' in refused['error']
    assert original['args']['changes'] == {'auto_advance': False}
    assert shim(peer, 'GET', 'command')[1]['command'] is None


def test_profile_recovery_expired_budget_never_resubmits(bridge, monkeypatch):
    peer = provision(bridge, 'owned-profile-expired')
    context = HandlerContext(peer, config={'profiles': {'owned': {'auto_advance': False}}})
    result = handle_tool(context, 'set_profile', dict(profile='owned',
        _transport_deadline=time.monotonic() + .15))
    nonce = result['command_nonce']
    original = shim(peer, 'GET', 'command')[1]['command']
    assert original['nonce'] == nonce
    calls = []
    def command(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError('An expired observation must not submit or observe')
    monkeypatch.setattr(peer, 'command', command)
    observed = handle_tool(context, 'set_profile', dict(profile='owned', command_nonce=nonce,
        _transport_deadline=time.monotonic() - 1))
    assert observed['ok'] is False and observed['action_outcome'] == 'unconfirmed'
    assert calls == []
    assert shim(peer, 'GET', 'command')[1]['command'] is None
