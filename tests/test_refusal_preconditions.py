"""Missing identity and missing readback cannot authorize or invent effects."""
import copy

import pytest

from test_drag_bridge import scenario as drag_scenario
from test_input_delivery_client import wire
from test_settlement_truth import fake_clock
from vnflight.client import BridgeClient


@pytest.mark.parametrize('field', ['instance_id', 'reset_generation'])
def test_input_without_current_identity_never_submits_or_borrows_a_receipt(wire, field):
    client, state, receipt, posts, _ = wire
    state.pop(field)
    receipt.update(status='resolved', success=True, value='earlier answer')
    result = client.input_text('new answer', wait=False)
    assert result['reason'] == 'input_identity_unavailable'
    assert result['success'] is False and result['confirmed'] is False
    assert posts == [] and not client._pending_input


@pytest.mark.parametrize('field', ['instance_id', 'reset_generation'])
def test_load_without_current_identity_never_sends_or_creates_a_continuation(monkeypatch, field):
    client = BridgeClient('http://127.0.0.1:1')
    state = dict(instance_id='owned', reset_generation=1, status='playing',
                 transcript=[], event_counter=0, command_replay_epoch=0)
    state.pop(field)
    monkeypatch.setattr(client, '_get', lambda *a, **k: (200, copy.deepcopy(state)))
    posts = []
    monkeypatch.setattr(client, '_post', lambda *a, **k: posts.append((a, k)))
    result = client.command('load', slot='owned-checkpoint')
    # The shared command identity check now rejects this before the older
    # load-only guard. Either missing field must prevent a POST.
    assert result['reason'] == 'command_replay_protocol_mismatch'
    assert result['success'] is False
    assert result['submission_attempted'] is False
    assert posts == [] and not client._pending_load


def test_load_wait_without_origin_cannot_consume_an_unrelated_completion(monkeypatch):
    client = BridgeClient('http://127.0.0.1:1')
    reads = []
    monkeypatch.setattr(client, '_get', lambda *a, **k: reads.append((a, k)))
    result = client._wait_command_result('load')
    assert result['reason'] == 'load_identity_required' and result['success'] is False
    assert reads == []


def test_completed_drag_without_readback_keeps_execution_but_no_invented_position(monkeypatch):
    now = fake_clock(monkeypatch)
    p = drag_scenario()
    p.admit()
    p.result('completed')
    p.screen(drag_completed_nonce='one')
    now[0] += 2
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == 'settled'
    assert result['release_delivered'] is True and result['execution_applied'] is True
    assert result['readback_status'] == 'unavailable'
    assert result['readback_reason'] == 'drag_readback_missing'
    assert 'final_position' not in result


@pytest.mark.parametrize('case', ['missing_adjust', 'missing_drag_source', 'same_drag_endpoint'])
def test_direct_client_never_submits_an_unresolved_or_identical_control_pair(monkeypatch, tmp_path, case):
    from test_adjust_client import client_wire
    from test_drag_client import wire as drag_wire

    monkeypatch.setattr(BridgeClient, '_drag_history_path', lambda self: tmp_path / 'drag.sqlite3')
    if case == 'missing_adjust':
        client, state, posts = client_wire(monkeypatch)
        result = client.act_transaction('missing', operation='adjust', value=60)
        expected = 'adjust_target_unavailable'
    else:
        client, state, posts = drag_wire(monkeypatch)
        source = 'missing'
        target = 'drag:socket'
        if case == 'same_drag_endpoint':
            source = target = 'drag:gem'
            state['game_state']['interactions'][3]['operations'].append('drop_target')
        result = client.act_transaction(source, operation='drag', drag_target=target)
        expected = 'drag_same_endpoint' if case == 'same_drag_endpoint' else 'drag_source_unavailable'
    assert result['reason'] == expected and result['execution_applied'] is False
    assert not posts
    assert not client._active_action_nonces and not client._uncertain_act_commands
