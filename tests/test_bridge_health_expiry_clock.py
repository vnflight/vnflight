"""Health, retained diagnostics and admitted expiry have independent live clocks."""
import json
from pathlib import Path

import pytest

import vnflight.bridge as bridge_module
from vnflight.bridge import GameState, SlotManager
from vnflight.jsonl_store import JsonlStore
from test_lease_clock import Clock


@pytest.mark.parametrize('jump', [-3600, 3600])
@pytest.mark.parametrize('kind', ['storage', 'snapshot'])
def test_journal_degradation_tracks_elapsed_failure_age(tmp_path, monkeypatch, jump, kind):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, 'owned-health', 1234)
    sync = JsonlStore.sync
    def failed_sync(stream):
        raise OSError('owned storage outage')
    try:
        monkeypatch.setattr(JsonlStore, 'sync', failed_sync)
        if kind == 'snapshot':
            assert not state._persist_transaction_snapshot(dict(action_nonce='one', revision=1))
        else:
            assert not state._persist_transaction_meta()
        original = state.transport_status()['journal']['failure_since']
        clock.epoch += jump
        assert state.transport_status()['state'] == 'retrying'
        clock.advance(10.1)
        result = state.transport_status()
        assert result['state'] == 'degraded'
        assert result['journal']['failure_since'] == original == 1700000000.0
        assert not any(key.startswith('_') for key in result['journal'])
        monkeypatch.setattr(JsonlStore, 'sync', sync)
        assert state._flush_transaction_snapshots()
        assert state._persist_transaction_meta()
        assert state.transport_status()['state'] == 'healthy'
    finally:
        monkeypatch.setattr(JsonlStore, 'sync', sync)
        state._durability.close()


def test_oldest_failed_item_is_selected_by_elapsed_order(tmp_path, monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state._note_journal_attempt(False, item='first')
        first_epoch = clock.epoch
        clock.advance(2)
        clock.epoch -= 3600
        state._note_journal_attempt(False, item='second')
        assert state.transport_status()['journal']['failure_since'] == first_epoch
        clock.advance(8.1)
        assert state.transport_status()['state'] == 'degraded'
        state._note_journal_attempt(True, item='first')
        assert state.transport_status()['state'] == 'retrying'
        clock.advance(2)
        assert state.transport_status()['state'] == 'degraded'
    finally:
        state._durability.close()


def refusal(manager, clock, *, launch='one', deadline=None):
    manager.record_registration_rejection('fixture-token', reason='reservation_conflict',
        message='owned retry', game_id='owned', launch_id=launch, transient=True,
        retry_mode='launch', retry_until=clock.epoch + 10 if deadline is None else deadline)


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_registration_retry_and_retention_ignore_wall_steps(tmp_path, monkeypatch, jump):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    manager = SlotManager(storage_dir=str(tmp_path))
    refusal(manager, clock)
    deadline = clock.epoch + 10
    clock.epoch += jump
    initial = manager.registration_rejections('fixture-token')
    assert len(initial) == 1 and initial[0]['transient']
    assert initial[0]['rejected_at'] == 1700000000.0
    assert initial[0]['retry_until'] == deadline
    assert not any(key.startswith('_') for key in initial[0])
    # A repeated POST must not rebase the same retry window after a clock step.
    refusal(manager, clock, deadline=deadline)
    clock.advance(10.1)
    terminal = manager.registration_rejections('fixture-token')
    assert len(terminal) == 1 and not terminal[0]['transient']
    assert terminal[0]['promoted_at'] == clock.epoch
    clock.advance(manager._REGISTRATION_REJECTION_TTL)
    assert manager.registration_rejections('fixture-token') == []


def test_registration_recording_order_survives_backward_wall_step(tmp_path, monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    manager = SlotManager(storage_dir=str(tmp_path))
    refusal(manager, clock, launch='first')
    clock.advance(1)
    clock.epoch -= 3600
    refusal(manager, clock, launch='second')
    assert [r['launch_id'] for r in manager.registration_rejections('fixture-token')] == ['second', 'first']


def timed_act(state, clock):
    return dict(name='act', nonce='one', reset_generation=state.reset_generation,
                args={'index': 1}, decision_expires_at=clock.epoch + 10)


@pytest.mark.parametrize('jump', [-3600, 3600])
@pytest.mark.parametrize('elapsed', [2, 11])
def test_admitted_decision_expires_in_the_bridge_clock(monkeypatch, jump, elapsed):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState()
    try:
        command = timed_act(state, clock)
        assert state.submit_command_with_ack(command)[0]
        clock.epoch += jump
        clock.advance(elapsed)
        dispatched = state.consume_command()
        if elapsed < 10:
            assert dispatched and dispatched['nonce'] == 'one'
            assert dispatched['decision_expires_at'] == command['decision_expires_at']
        else:
            assert dispatched is None
            assert state.get_action_transaction('one')['transaction_state'] == 'failed'
    finally:
        state._durability.close()


def test_acceptance_io_cannot_restart_the_expiry_budget(tmp_path, monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, 'owned-expiry', 1234)
        persist = state._persist_transaction
        def slow_write(record):
            result = persist(record)
            clock.advance(11)
            clock.epoch -= 3600
            return result
        monkeypatch.setattr(state, '_persist_transaction', slow_write)
        accepted, _, outcome = state.submit_command_with_ack(timed_act(state, clock))
        assert not accepted and outcome['transaction_state'] == 'failed'
        assert state.consume_command() is None
    finally:
        state._durability.close()


def test_retry_cannot_extend_an_admitted_deadline_or_expose_its_clock(tmp_path, monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, 'owned-expiry', 1234)
        command = timed_act(state, clock)
        accepted, _, original = state.submit_command_with_ack(command)
        assert accepted and 'decision_deadline' not in original
        clock.advance(11)
        clock.epoch -= 3600
        retry = dict(command, decision_expires_at=clock.epoch + 9999)
        accepted, _, repeated = state.submit_command_with_ack(retry)
        assert accepted and repeated['deduplicated']
        assert repeated['action_id'] == original['action_id']
        assert state.consume_command() is None
        assert state.get_action_transaction('one')['transaction_state'] == 'failed'
        rows = [json.loads(line) for line in Path(state._transaction_log_path).read_text().splitlines()]
        records = [row['record'] for row in rows if row['journal_type'] == 'act_transaction']
        assert records and all('decision_deadline' not in record for record in records)
        assert records[0]['command']['decision_expires_at'] == command['decision_expires_at']
    finally:
        state._durability.close()


@pytest.mark.parametrize('expires', [float('inf'), float('-inf'), float('nan'), True, 'soon',
                                   10 ** 400, -(10 ** 400)])
def test_invalid_expiry_never_grants_admission(monkeypatch, expires):
    clock = Clock(0)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState()
    try:
        command = dict(timed_act(state, clock), decision_expires_at=expires)
        assert not state.submit_command_with_ack(command)[0]
        assert not state.pending_commands
    finally:
        state._durability.close()


@pytest.mark.parametrize('jump', [-3600, 3600])
def test_recovered_deadline_cannot_authorize_an_old_decision(tmp_path, monkeypatch, jump):
    clock = Clock(2000000)
    monkeypatch.setattr(bridge_module, 'time', clock)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, 'owned-expiry', 1234)
    assert state.submit_command_with_ack(timed_act(state, clock))[0]
    state._durability.close()
    clock.elapsed, clock.epoch = 0, clock.epoch + jump
    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, 'owned-expiry', 1234)
        assert restored.consume_command() is None
        assert restored.get_action_transaction('one')['transaction_state'] == 'failed'
    finally:
        restored._durability.close()
