"""Continuation evidence survives HTTP retries and short-lived CLI clients."""
import copy
from argparse import Namespace

import pytest

from vnflight import cli
from vnflight.action_outcome import action_exit_code, action_outcome, action_recovery
from vnflight.client import BridgeClient
from vnflight.lib import ClientState
from test_adjust_client import client_wire


def test_completed_play_does_not_accumulate_retirement_notes():
    client = BridgeClient()
    client._retire_auto_action_nonce("uncertain", "outcome_unconfirmed")
    client._retire_auto_action_nonce("earlier-timeline", "timeline_reset")
    protected = dict(client._auto_action_nonce_retired)
    for index in range(10000):
        nonce = "completed-" + str(index)
        client._track_action_nonce(nonce, index + 1)
        client._retire_auto_action_nonce(nonce, ("settled", "failed", "rejected")[index % 3])
    assert client._auto_action_nonce_retired == protected
    assert not client._active_action_nonces
    assert not client._action_ids_by_nonce
    assert not client._action_nonce_started
    assert not client._action_nonce_age_deadlines
    assert not client._action_nonce_unknown_streak
    # A late definitive receipt can remove uncertainty, but never changes a
    # fact that this occurrence belongs to an abandoned story timeline.
    client._retire_auto_action_nonce("uncertain", "settled")
    client._retire_auto_action_nonce("earlier-timeline", "settled")
    assert client._auto_action_nonce_retired == {"earlier-timeline": "timeline_reset"}


@pytest.mark.parametrize('changed', [dict(value=70), dict(target='other'), dict(operation='act')])
def test_accepted_adjust_remembers_payload_before_any_retry_lookup(monkeypatch, changed):
    client, state, posts = client_wire(monkeypatch)
    args = dict(target='bar:power', operation='adjust', value=60, action_nonce='known')
    assert client.act_transaction(**args)['transaction_state'] == 'accepted'
    monkeypatch.setattr(client, 'action_transaction', lambda *a, **kw: pytest.fail('Wrong payload reached lookup'))
    answer = client.act_transaction(**dict(args, **changed))
    assert answer['reason'] == 'nonce_payload_mismatch' and len(posts) == 1


def test_accepted_same_payload_is_observed_without_resubmission(monkeypatch):
    client, state, posts = client_wire(monkeypatch)
    client.act_transaction('bar:power', operation='adjust', value=60, action_nonce='known')
    observed = []
    def lookup(nonce, **kw):
        observed.append(nonce)
        return dict(action_nonce=nonce, transaction_state='settled', applied_value=60)
    monkeypatch.setattr(client, 'action_transaction', lookup)
    result = client.act_transaction('bar:power', operation='adjust', value=60, action_nonce='known')
    assert result['deduplicated'] and result['applied_value'] == 60
    assert observed == ['known'] and len(posts) == 1


@pytest.mark.parametrize('retirement', ['age', 'streak'])
def test_cli_restores_payload_and_auto_wait_limits(monkeypatch, tmp_path, retirement):
    import time
    client, state, posts = client_wire(monkeypatch)
    client.act_transaction('bar:power', operation='adjust', value=60, action_nonce='known')
    client._action_nonce_started['known'] = time.time() - (601 if retirement == 'age' else 20)
    client._action_nonce_unknown_streak['known'] = 3 if retirement == 'streak' else 1
    before = copy.deepcopy(client._accepted_act_commands)
    store = ClientState(str(tmp_path))
    cli._save_session(client, Namespace(), store)
    fresh, _, _ = client_wire(monkeypatch)
    monkeypatch.setattr(cli, '_select_cli_session', lambda *a: fresh)
    restored = cli._make_session(Namespace(), ClientState(str(tmp_path)))
    assert restored._accepted_act_commands == before
    assert restored._action_nonce_started == client._action_nonce_started
    assert restored._action_nonce_unknown_streak == client._action_nonce_unknown_streak
    assert restored._next_auto_action_nonce() == 'known'
    assert restored._auto_action_nonce_retired['known'] == ('age_cap' if retirement == 'age' else 'unknown_streak')
    assert 'known' not in restored._accepted_act_commands


def test_explicit_unknown_nonce_is_unconfirmed_not_a_refusal(monkeypatch):
    client = BridgeClient()
    monkeypatch.setattr(client, '_get', lambda *a, **kw: (404, {}))
    result = client._wait_action_transaction('not-retained', timeout=.1, unknown_is_pending=False)
    assert result.transaction['transaction_state'] == 'acceptance_unknown'
    assert result.transaction['pending'] is False
    assert action_outcome(result.transaction) == 'unconfirmed'
    assert action_exit_code(result.transaction) == 3 and action_recovery(result.transaction) == 'state'


def test_cli_no_wait_reports_acceptance_not_execution(monkeypatch, capsys):
    from test_cli import _stub_handle_tool, _wait_args, FakeClientState
    _stub_handle_tool(monkeypatch, dict(ok=True, success=True, label='Continue',
        transaction_state='accepted', action_nonce='known'))
    assert cli.cmd_act(_wait_args(target='Continue', wait=False, timeout=None), FakeClientState()) == 0
    output = capsys.readouterr().out
    assert 'accepted' in output and 'not yet confirmed' in output and 'Acted' not in output


@pytest.mark.parametrize('field,value', [('action_started', float('nan')),
    ('action_started', float('inf')), ('action_started', 10 ** 400),
    ('action_started', 'yesterday'), ('action_unknown_streak', -1), ('action_unknown_streak', True)])
def test_malformed_persisted_limits_are_quarantined(tmp_path, field, value):
    import json
    path = tmp_path / '.vnflight_state.json'
    path.write_text(json.dumps({'http://localhost:1': {field: {'known': value}}}), encoding='utf-8')
    state = ClientState(str(tmp_path))
    assert state.data == {} and not path.exists()
