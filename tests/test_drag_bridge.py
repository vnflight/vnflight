"""Native drag phases, two-endpoint identity, and release-owned settlement."""
from types import SimpleNamespace as NS

import pytest

from vnflight.bridge import GameState
from vnflight.act_settle import drag_receipt_completed
from vnflight.shim_schema import DRAG_RESULT_FIELDS, shim_payload_error
from test_drag_projection import drag_row, endpoints
from test_settlement_truth import fake_clock


def scenario():
    game = GameState()
    game._shim_transport.claim('drag-shim')
    sequence = [0]
    rows = [drag_row(), drag_row('Socket', ['drop_target'])]
    def event(kind, **fields):
        sequence[0] += 1
        result = dict(type=kind, _source_id='drag-shim', _shim_instance='drag-shim',
            _source_lane='story', _source_seq=sequence[0], timeline_serial=0, **fields)
        assert shim_payload_error(result) is None
        game.push_event(result)
        return result
    def screen(**fields):
        return event('game_state', interactions=rows, **fields)
    screen()
    def command(nonce='one'):
        return dict(name='act', nonce=nonce, reset_generation=game.reset_generation,
            args=dict(operation='drag', decision_kind='numbered', decision=game._decision_binding_locked(),
                      source_selector='1', target_selector='2', **endpoints(rows)))
    def admit():
        sent = command()
        ok, error, receipt = game.submit_command_with_ack(sent)
        assert ok, error
        assert game.consume_command()['nonce'] == 'one'
        return sent
    def result(phase='prepared', **fields):
        pressed = phase in ('pressed', 'moved', 'released', 'completed')
        completed = phase == 'completed'
        payload = dict(command='act', nonce='one', operation='drag', resolved_as='input', interaction_type='drag',
            source_control_id='input:Gem', target_control_id='input:Socket', drag_phase=phase,
            success=True, execution_pending=not completed, input_started=pressed,
            press_delivered=pressed, movement_observed=phase in ('moved', 'released', 'completed'),
            release_delivered=phase in ('released', 'completed'), gesture_completed=completed,
            execution_applied=pressed, retry_safe=False)
        payload.update(fields)
        return event('command_result', **payload)
    return NS(game=game, rows=rows, event=event, screen=screen, command=command, admit=admit, result=result)


def readback(**fields):
    return dict(dict(source_control_id='input:Gem', target_control_id='input:Socket',
        readback_status='observed', coordinate_space='draggroup_local', final_position=[500, 100],
        computed_target_status='observed', computed_target_control_id='input:Socket', callback_observations=[],
        callback_observation_status='complete'), **fields)


def test_progress_and_pre_release_frames_never_settle(monkeypatch):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit()
    for phase in ('prepared', 'pressed', 'moved', 'released'):
        p.result(phase)
        p.screen(drag_completed_nonce='one', drag_readback=readback())
        p.event('stats_update', stats={'movement': phase})
        now[0] += 2
        tx = p.game.get_action_transaction('one')
        assert tx['transaction_state'] == 'accepted'
        assert tx['drag_phase'] == phase and 'click_executed' not in tx
        assert not drag_receipt_completed(tx)
    p.result('completed')
    now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'
    p.screen(drag_completed_nonce='one', drag_readback=readback())
    now[0] += 2
    tx = p.game.get_action_transaction('one')
    assert drag_receipt_completed(tx)
    assert tx['final_position'] == [500, 100]
    record = p.game._act_transactions['one']
    record['drain_index'] = p.game._transaction_event_total(record)
    expected = {k: record[k] for k in DRAG_RESULT_FIELDS if k in record}
    assert p.game._compact_transaction_locked(record)
    assert {k: record[k] for k in expected} == expected


@pytest.mark.parametrize('mutation', ['nonce', 'source', 'target', 'timeline', 'before_floor'])
def test_wrong_completion_provenance_cannot_copy_readback(monkeypatch, mutation):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit(); terminal = p.result('completed')
    if mutation in ('source', 'target'):
        fields = {('source_control_id' if mutation == 'source' else 'target_control_id'): 'input:other'}
        p.screen(drag_completed_nonce='one', drag_readback=readback(**fields))
        now[0] += 2
        tx = p.game.get_action_transaction('one')
        assert tx['readback_status'] == 'unavailable' and 'final_position' not in tx
        assert tx['source_control_id'] == 'input:Gem' and tx['target_control_id'] == 'input:Socket'
        return
    frame = dict(type='game_state', interactions=p.rows, drag_completed_nonce='one', drag_readback=readback(),
        _source_id='drag-shim', _shim_instance='drag-shim', _source_lane='story',
        _source_seq=terminal['_source_seq']+1, timeline_serial=0)
    if mutation == 'nonce': frame['drag_completed_nonce'] = 'other'
    if mutation == 'timeline': frame['timeline_serial'] = 1
    if mutation == 'before_floor': frame['_source_seq'] = terminal['_source_seq']-1
    p.game.push_event(frame)
    now[0] += 2
    tx = p.game.get_action_transaction('one')
    assert not drag_receipt_completed(tx) and 'final_position' not in tx


def test_partial_cancel_is_failed_with_effects_and_never_a_click(monkeypatch):
    fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.result('moved')
    p.result('cancelled', success=False, execution_pending=False, input_started=True, press_delivered=True,
        movement_observed=True, execution_applied=True, release_delivered=False, gesture_completed=False,
        outcome='cancelled', cancellation_reason='owner_changed', cleanup_status='retained',
        readback_status='observed', coordinate_space='draggroup_local', final_position=[350, 100])
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'failed' and tx['execution_applied'] is True
    assert tx['retry_safe'] is False and tx['release_delivered'] is False
    assert tx['final_position'] == [350, 100] and 'click_executed' not in tx
    p.screen(drag_completed_nonce='one', drag_readback=readback())
    assert p.game.get_action_transaction('one')['transaction_state'] == 'failed'


def test_out_of_order_or_other_endpoint_receipt_does_not_regress_progress(monkeypatch):
    fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.result('moved')
    p.result('pressed')
    p.result('completed', target_control_id='input:other')
    tx = p.game.get_action_transaction('one')
    assert tx['drag_phase'] == 'moved' and tx['target_control_id'] == 'input:Socket'
    assert tx['transaction_state'] == 'accepted'


def test_missing_terminal_render_times_out_without_denial_of_effects(monkeypatch):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.result('completed')
    now[0] += p.game._CLICK_RENDER_OBSERVATION_TIMEOUT + 1
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'failed' and tx['outcome'] == 'observation_unconfirmed'
    assert tx['release_delivered'] is True and tx['execution_applied'] is True
    assert tx['readback_status'] == 'unavailable' and tx['retry_safe'] is False
    assert 'click_executed' not in tx


def test_second_endpoint_and_original_selector_participate_in_nonce_identity(monkeypatch):
    fake_clock(monkeypatch)
    p = scenario(); sent = p.admit()
    for change in ({'target_id': 'drag:other'}, {'target_selector': '3'},
                   {'expected_target_interaction': dict(sent['args']['expected_target_interaction'], binding_revision=9)}):
        command = dict(sent, args=dict(sent['args'], **change))
        ok, _, receipt = p.game.submit_command_with_ack(command)
        assert not ok and receipt['reason'] == 'act_retry_payload_mismatch'


@pytest.mark.parametrize('endpoint', [0, 1])
def test_stale_endpoint_cannot_be_admitted_or_dispatched(monkeypatch, endpoint):
    fake_clock(monkeypatch)
    p = scenario(); sent = p.command()
    p.rows[endpoint] = dict(p.rows[endpoint], binding_revision=2)
    p.screen()
    ok, _, _ = p.game.submit_command_with_ack(sent)
    assert not ok
    sent = p.command()
    assert p.game.submit_command_with_ack(sent)[0]
    p.rows[endpoint] = dict(p.rows[endpoint], binding_revision=3)
    p.screen()
    assert p.game.consume_command() is None


def test_reset_before_terminal_render_does_not_manufacture_settlement(monkeypatch):
    fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.result('completed')
    assert p.game.reset()
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'failed'
    assert tx['release_delivered'] is True and tx['retry_safe'] is False
    assert not drag_receipt_completed(tx) and 'click_executed' not in tx


@pytest.mark.parametrize('caught', [True, False])
def test_drag_link_retains_partial_execution_and_urls(caught):
    p = scenario()
    p.admit()
    url = 'https://example.invalid/drop'
    p.result('completed' if caught else 'cancelled', execution_pending=False, success=caught,
             input_started=True, press_delivered=True, movement_observed=True, release_delivered=True,
             execution_applied=True, gesture_completed=caught, drag_render_pending=caught,
             external_link_returned=True, opened=False, urls=[url], outcome_unconfirmed=True,
             **({} if caught else dict(reason='drag_external_link_returned', cancellation_reason='drag_external_link_returned')))
    tx = p.game.get_action_transaction('one')
    assert tx['urls'] == [url] and tx['external_link_returned'] and not tx['opened']
    assert tx['outcome_unconfirmed'] and not tx['retry_safe'] and tx['execution_applied']
    assert tx['gesture_completed'] == caught
