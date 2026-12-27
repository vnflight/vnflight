"""A system-clock correction must not change an owned dispatch lease."""
import time

import pytest

import vnflight.bridge as bridge_module
from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
from credential_helpers import post_shim_row, provision
from test_dispatch_handoff import shim_poll
from test_session_runtime import running_bridge
from vnflight.bridge import GameState


class Clock:
    def __init__(self, elapsed=1000.0):
        self.elapsed, self.epoch = elapsed, 1700000000.0

    def time(self):
        return self.epoch

    def monotonic(self):
        return self.elapsed

    def advance(self, seconds):
        self.elapsed += seconds
        self.epoch += seconds

    def __getattr__(self, name):
        return getattr(time, name)


def submit(state, name='act', nonce='first'):
    ok, message, ack = state.submit_command_with_ack(dict(
        name=name, nonce=nonce, args={'index': 1} if name == 'act' else {},
        reset_generation=state.reset_generation))
    assert ok, (message, ack)
    return ack


@pytest.mark.parametrize('name', ['act', 'save'])
@pytest.mark.parametrize('jump', [-3600.0, 3600.0])
@pytest.mark.parametrize('elapsed', [0.0, 2000000.0])
def test_http_lease_redelivery_follows_elapsed_time_and_preserves_fifo(
        running_bridge, monkeypatch, name, jump, elapsed):
    clock = install_clock(monkeypatch, Clock(elapsed), BRIDGE_CLOCK_MODULES)
    client = provision(running_bridge, 'owned-clock')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    submit(state, name)
    submit(state, 'save', 'second')
    assert shim_poll(client)[1]['command']['nonce'] == 'first'
    clock.epoch += jump
    assert shim_poll(client)[1]['command'] is None
    clock.advance(state._ACTION_LEASE_RESERVE_DELAY - 0.1)
    assert shim_poll(client)[1]['command'] is None
    clock.advance(0.2)
    assert shim_poll(client)[1]['command']['nonce'] == 'first'
    assert shim_poll(client)[1]['command'] is None
    # A busy journal retries the same event, without advancing the lease clock.
    client.fixture_source_sequence += 1
    post_shim_row(client, client._url('/event'), dict(
        type='command_result', command=name, nonce='first', success=True,
        _shim_instance=client.fixture_shim_instance, _source_lane='story',
        _source_id=client.fixture_shim_instance, _source_seq=client.fixture_source_sequence))
    assert shim_poll(client)[1]['command']['nonce'] == 'second'


@pytest.mark.parametrize('jump', [-3600.0, 3600.0])
def test_missing_act_receipt_warning_uses_elapsed_time_without_claiming_failure(monkeypatch, jump):
    clock = install_clock(monkeypatch, Clock(0), BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        submit(state)
        assert state.consume_command()['nonce'] == 'first'
        clock.epoch += jump
        early = state.get_action_transaction('first')
        assert early['transaction_state'] == 'accepted'
        assert early.get('reason') != 'shim_result_unconfirmed'
        clock.advance(state._ACTION_LEASE_TTL + 0.1)
        late = state.get_action_transaction('first')
        assert late['transaction_state'] == 'accepted' and late['pending']
        assert late['reason'] == 'shim_result_unconfirmed'
        assert late['outcome_unconfirmed'] is True and not late['retry_safe']
        assert late['accepted_at'] == 1700000000.0  # Public timestamps stay epoch based.
    finally:
        state._durability.close()


@pytest.mark.parametrize('elapsed', [0.0, 100.0])
def test_recovered_warning_window_starts_fresh_in_the_new_clock_domain(tmp_path, monkeypatch, elapsed):
    clock = install_clock(monkeypatch, Clock(2000000), BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, 'owned-clock', 1234)
    submit(state)
    assert state.consume_command()['nonce'] == 'first'
    state._durability.close()
    clock.elapsed, clock.epoch = elapsed, clock.epoch - 3600
    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, 'owned-clock', 1234)
        clock.epoch += 3600
        result = restored.get_action_transaction('first')
        assert result.get('reason') != 'shim_result_unconfirmed'
        clock.advance(restored._ACTION_LEASE_TTL + 0.1)
        assert restored.get_action_transaction('first')['reason'] == 'shim_result_unconfirmed'
        # The new bridge cannot execute a decision owned by the old instance.
        # Clock recovery must preserve this independent identity refusal.
        assert restored.consume_command() is None
        assert restored.get_action_transaction('first')['reason'] == 'timeline_superseded'
    finally:
        restored._durability.close()


@pytest.mark.parametrize('name', ['act', 'save'])
@pytest.mark.parametrize('proved', [False, True])
def test_undelivered_lease_is_retryable_even_at_clock_origin(monkeypatch, name, proved):
    clock = install_clock(monkeypatch, Clock(0), BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        submit(state, name)
        assert state.consume_command()['nonce'] == 'first'
        records = state._act_transactions if name == 'act' else state._recent_command_nonces
        lease = records['first']['reserved_at']
        state.release_undelivered_dispatch('first', lease, proved_not_delivered=proved)
        assert state.consume_command()['nonce'] == 'first'
        assert state.consume_command() is None
    finally:
        state._durability.close()
