"""Slider results use the click's correlated rebuilt frame, including no-op sets."""

import pytest

from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario
from vnflight.shim_schema import ADJUSTMENT_RESULT_FIELDS, shim_payload_error


def begin():
    p = scenario()
    p.admit()
    p.final(click_render_pending=True, operation='adjust', interaction_type='adjust',
            control_id='input:power', units='adjustment_position', requested_value=60,
            applied_value=60, readback_status='pending')
    return p


def readback(**fields):
    return dict(dict(control_id='input:power', observed_value=60, readback_status='observed'), **fields)


def test_unchanged_adjust_settles_only_after_owned_frame_and_retains_receipt(monkeypatch):
    now = fake_clock(monkeypatch)
    p = begin()
    p.screen(adjustment_readback=readback())  # No nonce, despite correct value.
    now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'
    assert p.game.get_action_transaction('one')['readback_status'] == 'pending'
    p.screen(click_completed_nonce='one', adjustment_readback=readback())
    now[0] += 2
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'settled'
    assert tx['settled_by'] == 'click_render_completed'
    assert tx['requested_value'] == tx['applied_value'] == tx['observed_value'] == 60
    assert tx['readback_status'] == 'observed'
    # A compacted nonce remains an honest replay of the original result.
    record = p.game._act_transactions['one']
    record['drain_index'] = p.game._transaction_event_total(record)
    expected = {key: record[key] for key in ADJUSTMENT_RESULT_FIELDS if key in record}
    assert p.game._compact_transaction_locked(record)
    assert {key: record[key] for key in expected} == expected


@pytest.mark.parametrize('kind', ['no_readback', 'wrong_control', 'unavailable'])
def test_rendered_adjustment_without_matching_readback_never_invents_value(monkeypatch, kind):
    now = fake_clock(monkeypatch)
    p = begin()
    fields = {}
    if kind == 'wrong_control':
        fields['adjustment_readback'] = readback(control_id='input:other')
    elif kind == 'unavailable':
        fields['adjustment_readback'] = readback(observed_value=None, readback_status='unavailable',
                                               readback_reason='owner_gone')
    p.screen(click_completed_nonce='one', **fields)
    now[0] += 2
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'settled'
    assert tx['applied_value'] == 60
    assert tx.get('observed_value') is None
    assert tx['readback_status'] == 'unavailable'


def test_failure_keeps_adjustment_application_and_unknown_readback(monkeypatch):
    fake_clock(monkeypatch)
    p = begin()
    p.final(success=False, execution_applied=True, observation_unconfirmed=True,
            operation='adjust', control_id='input:power', units='adjustment_position',
            requested_value=60, applied_value=60, observed_value=None,
            readback_status='unavailable', readback_reason='context_changed')
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'failed'
    assert tx['execution_applied'] is True
    assert tx['applied_value'] == 60
    assert tx['readback_reason'] == 'context_changed'


def test_render_timeout_finishes_readback_as_unavailable_without_denial_of_execution(monkeypatch):
    now = fake_clock(monkeypatch)
    p = begin()
    now[0] += p.game._CLICK_RENDER_OBSERVATION_TIMEOUT + 1
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'failed'
    assert tx['execution_applied'] is True
    assert tx['retry_safe'] is False
    assert tx['requested_value'] == tx['applied_value'] == 60
    assert tx['readback_status'] == 'unavailable'
    assert tx['readback_reason'] == 'render_observation_timeout'
    assert tx.get('observed_value') is None


@pytest.mark.parametrize('change', [
    {'control_id': 'wrong'}, {'readback_status': 'pending'}, {'observed_value': True},
    {'observed_value': float('nan')}, {'readback_status': 'unavailable'},
    {'requested_value': 123}, {'readback_reason': []},
])
def test_readback_schema_rejects_invalid_or_execution_metadata(change):
    assert shim_payload_error(dict(adjustment_readback=readback())) is None
    assert shim_payload_error(dict(adjustment_readback=readback(**change)))
