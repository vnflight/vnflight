"""Wall-clock corrections cannot advance or stall the bridge's live waits."""
import json
from pathlib import Path

import pytest

import vnflight.bridge as bridge_module
from vnflight.bridge import GameState
from test_lease_clock import Clock, submit


@pytest.fixture
def clock_state(monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState()
    yield clock, state
    state._durability.close()


def apply(state, nonce='first'):
    submit(state, nonce=nonce)
    assert state.consume_command()['nonce'] == nonce
    state.push_event(dict(type='command_result', command='act', nonce=nonce,
                          success=True, resolved_as='choice', label='Go'))
    return state._act_transactions[nonce]


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_observed_boundary_waits_for_elapsed_quiet(clock_state, jump):
    clock, state = clock_state
    apply(state)
    state.set_pending_request(dict(type='choice_request', id='next', choices=['On']))
    clock.epoch += jump
    assert state.get_action_transaction('first')['transaction_state'] == 'applied'
    clock.advance(state._ACTION_SETTLE_GRACE + .1)
    result = state.get_action_transaction('first')
    assert result['transaction_state'] == 'settled'
    assert result['applied_at'] == 1700000000.0


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_first_outcome_bounds_admission_even_while_story_continues(clock_state, jump):
    clock, state = clock_state
    record = apply(state)
    state.push_event(dict(type='narration', text='First result'))
    grace = state._transaction_settle_grace(record)
    clock.advance(grace / 2)
    state.push_event(dict(type='narration', text='Still speaking'))
    clock.epoch += jump
    assert state._transaction_holds_admission_locked(record)
    clock.advance(grace / 2 + .1)
    assert not state._transaction_holds_admission_locked(record)
    assert not state._finalize_transaction_if_quiet_locked(record)
    assert record['transaction_state'] == 'applied'


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_silent_shim_releases_only_after_elapsed_idle(clock_state, jump):
    clock, state = clock_state
    apply(state)
    clock.epoch += jump
    assert not state.get_action_transaction('first').get('admission_open')
    clock.advance(state._ACTION_APPLIED_IDLE_TTL + .1)
    result = state.get_action_transaction('first')
    assert result['admission_open'] and result['released_by'] == 'abandoned_shim'
    assert result['transaction_state'] == 'applied' and result['pending']


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_heartbeat_at_elapsed_origin_is_live(clock_state, jump):
    clock, state = clock_state
    assert state.consume_command() is None
    clock.epoch += jump
    assert state._shim_heartbeat_alive_locked(clock.elapsed)
    clock.advance(state._ACTION_APPLIED_IDLE_TTL + .1)
    assert not state._shim_heartbeat_alive_locked(clock.elapsed)


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_trailing_attribution_has_an_elapsed_expiry(clock_state, jump):
    clock, state = clock_state
    apply(state)
    state.set_pending_request(dict(type='choice_request', id='next', choices=['On']))
    clock.advance(state._ACTION_SETTLE_GRACE + .1)
    assert state.get_action_transaction('first')['transaction_state'] == 'settled'
    clock.epoch += jump
    state.push_event(dict(type='narration', text='Immediate trailing output'))
    assert any(e.get('text') == 'Immediate trailing output'
               for e in state.get_action_transaction('first')['events'])
    clock.advance(state._ACTION_POST_SETTLE_GRACE + .1)
    state.push_event(dict(type='narration', text='Unrelated later output'))
    assert not any(e.get('text') == 'Unrelated later output'
                   for e in state.get_action_transaction('first')['events'])


@pytest.mark.parametrize('jump', [-3600, 3600])
@pytest.mark.parametrize('kind', ['click', 'drag'])
def test_render_observation_timeout_follows_elapsed_time(clock_state, jump, kind):
    clock, state = clock_state
    record = apply(state)
    if kind == 'drag':
        record.update(operation='drag', drag_render_pending=True)
    else:
        record.update(resolved_as='button', interaction_type='input', click_executed=True,
                      click_render_pending=True, click_render_floor=('shim', 1, 0))
    clock.epoch += jump
    assert state.get_action_transaction('first')['transaction_state'] == 'applied'
    clock.advance(state._CLICK_RENDER_OBSERVATION_TIMEOUT + .1)
    result = state.get_action_transaction('first')
    assert result['transaction_state'] == 'failed'
    assert result['observation_unconfirmed'] and not result['retry_safe']
    assert result['observation_reason'] == 'render_observation_timeout'


@pytest.mark.parametrize('outcome', [False, True])
def test_recovery_restarts_live_waits_without_reusing_old_clock_origin(tmp_path, monkeypatch, outcome):
    clock = Clock(2000000)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, 'owned-clock', 1234)
    record = apply(state)
    if outcome:
        state.set_pending_request(dict(type='choice_request', id='next', choices=['On']))
    original_epoch = record['applied_at']
    state._durability.close()
    clock.elapsed, clock.epoch = 0, clock.epoch + 3600
    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, 'owned-clock', 1234)
        early = restored.get_action_transaction('first')
        assert early['transaction_state'] == 'applied' and not early.get('admission_open')
        assert early['applied_at'] == original_epoch
        clock.epoch -= 7200
        clock.advance((restored._ACTION_SETTLE_GRACE if outcome else restored._ACTION_APPLIED_IDLE_TTL) + .1)
        late = restored.get_action_transaction('first')
        assert late['transaction_state'] == ('settled' if outcome else 'applied')
        assert outcome or late['admission_open']
    finally:
        restored._durability.close()


@pytest.mark.parametrize('boundary', ['append', 'compact', 'reset', 'load', 'free'])
def test_process_clocks_are_not_persisted_or_returned(tmp_path, monkeypatch, boundary):
    clock = Clock(17)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, 'owned-clock', 1234)
        apply(state)
        state.set_pending_request(dict(type='choice_request', id='next', choices=['On']))
        if boundary == 'compact':
            monkeypatch.setattr(state, '_MAX_TRANSACTION_JOURNAL_BYTES', 1)
            assert state._maybe_rewrite_transaction_journal()
        elif boundary == 'reset':
            assert state.reset()
        elif boundary == 'load':
            state.push_event(dict(type='game_resumed', reason='load', restore_id='load-clock'))
        elif boundary == 'free':
            assert state._seal_and_flush_transactions(terminalize=True)
        rows = [json.loads(line) for line in Path(state._transaction_log_path).read_text().splitlines()]
        snapshots = [row['record'] for row in rows if row['journal_type'] == 'act_transaction']
        snapshots += [record for row in rows for record in row.get('terminal_snapshots', [])]
        assert snapshots
        # Independent contract: none of these values has meaning in a different
        # process. accepted_at/applied_at and event timestamps still do.
        private = {'applied_elapsed_at', 'last_event_at', 'settle_observed_at',
                   'settle_observed_first_at', 'dispatched_at', 'reserved_at', 'decision_deadline'}
        assert all(not private.intersection(record) for record in snapshots)
        assert snapshots[-1]['accepted_at'] == clock.epoch
        assert snapshots[-1]['applied_at'] == clock.epoch
        result = state.get_action_transaction('first')
        assert not private.intersection(result)
        assert result['applied_at'] == clock.epoch
    finally:
        state._durability.close()
