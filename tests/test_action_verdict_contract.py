"""One execution verdict survives frontend and transport boundaries."""
from vnflight import act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
import shlex

import pytest

from session_fixtures import agent_sessions
from vnflight import cli, handlers
from vnflight.action_outcome import ACTION_SUBMISSION, action_verdict
from vnflight.client import BridgeClient


@pytest.mark.parametrize('result,kind,code', [
    ({'ok': True}, 'applied', 0),
    ({'transaction_state': 'accepted', 'outcome_confirmed': False}, 'pending', 0),
    ({'transaction_state': 'accepted', 'outcome_confirmed': False,
      'presentation_lane_superseded': True}, 'unconfirmed', 3),
    ({'transaction_state': 'accepted', 'outcome_confirmed': False,
      'interrupted': True}, 'unconfirmed', 3),
    ({'execution_pending': True, 'error': 'refused'}, 'failed', 1),
    ({'error': 'blocked', 'execution_applied': False}, 'refused', 1),
    ({'success': False, 'execution_applied': True}, 'unconfirmed', 3),
    ({'success': False, 'reason': 'input_outcome_unknown'}, 'unconfirmed', 3),
    ({'success': False, 'reason': 'input_outcome_unverified'}, 'unconfirmed', 3),
    ({'success': True, 'auto_confirm_unconfirmed': True}, 'unconfirmed', 3),
    ({'transaction': {'transaction_state': 'failed'}, 'error': 'game error'}, 'failed', 1),
    ({'transaction': {'transaction_state': 'rejected'}, 'error': 'busy'}, 'refused', 1),
    ({'transaction': {'transaction_state': 'acceptance_unknown', 'pending': False,
                     'auto_selection_retired': 'outcome_unconfirmed'}}, 'unconfirmed', 3),
])
def test_verdict_table_shared_by_frontends(result, kind, code):
    verdict = action_verdict(result)
    assert (verdict.kind, verdict.exit_code) == (kind, code)
    assert verdict.accepted is (kind in {'applied', 'pending'})
    assert cli._cli_result_guidance(result)['action_outcome'] == kind


@pytest.mark.parametrize('fault_at', ['reply', 'settle'])
def test_exception_after_real_admission_keeps_nonce_and_uncertainty(agent_sessions, monkeypatch, fault_at):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({'type': 'context', 'context': 'in_game'})
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, {'format': 'text', 'brief': False})
    def broken(*args, **kwargs):
        raise RuntimeError('probe after submission')
    if fault_at == 'settle':
        monkeypatch.setattr(_act_handlers, '_settle_act_after_submission', broken)
    else:
        original = client._post
        def lose_reply(path, data, **kwargs):
            answer = original(path, data, **kwargs)
            if path == '/command':
                assert answer[0] == 200
                broken()
            return answer
        monkeypatch.setattr(client, '_post', lose_reply)
    result = handlers.handle_act(ctx, {'target': '1', 'wait': False})
    nonce = result['action_nonce']
    assert action_verdict(result).kind == 'unconfirmed'
    assert game.get_action_transaction(nonce)['transaction_state'] == 'accepted'
    assert nonce in client._uncertain_act_commands
    assert ACTION_SUBMISSION.get() is None
    warning = cli._cli_result_guidance(result)['warning']
    command = next(part for part in warning.split('`') if part.startswith('wait --'))
    assert cli.build_parser().parse_args(shlex.split(command)).action_nonce == nonce


def test_rebind_discards_only_old_load_continuation():
    client = BridgeClient('http://127.0.0.1:1')
    client._pending_load = {'restore_id': 'old', 'slot': 'previous'}
    client.reset_binding()
    assert client._pending_load is None


def test_resync_retry_reply_loss_reports_latest_submission(agent_sessions, monkeypatch):
    client = agent_sessions[0].client
    game = agent_sessions[0].server.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, dict(format='text', brief=False))
    original = client._post
    sent = []
    def post(path, data, **kwargs):
        answer = original(path, data, **kwargs)
        if path == '/command' and data.get('name') == 'act':
            sent.append(data['nonce'])
            assert answer[0] == 200
            if len(sent) == 1:
                game.consume_command()
                game.push_event(dict(type='command_result', command='act', nonce=data['nonce'],
                    success=False, execution_applied=False, error='No active choice request for choice resolution'))
            else:
                raise RuntimeError('lost retry reply after admission')
        return answer
    monkeypatch.setattr(client, '_post', post)
    monkeypatch.setattr(_act_settle_handlers, '_run_resync_for_act_retry', lambda *a, **kw: dict(ok=True))
    # This checks the retry's identity/outcome, not HTTP latency. Allow the
    # threaded bridge to complete both submissions on a loaded test host.
    result = handlers.handle_act(ctx, dict(target='Left', wait=True, timeout=5))
    assert len(sent) == 2
    assert result['action_nonce'] == sent[-1]
    assert action_verdict(result).kind == 'unconfirmed'
    assert game.get_action_transaction(sent[-1])['transaction_state'] == 'accepted'
    assert sent[-1] in client._uncertain_act_commands


# progress is a read-only query: a lost reply is a failed read (see
# test_cli_progress_lost_reply_is_a_failed_read_not_an_unconfirmed_action).
@pytest.mark.parametrize('name', ['autoplay', 'resync'])
def test_cli_command_uncertainty_keeps_receipt_and_exit(name, monkeypatch, capsys):
    args = cli.build_parser().parse_args(['--json', name])
    receipt = dict(success=False, error='reply unavailable', acceptance_unknown=True,
        mutation_may_have_applied=True, command_nonce='lost-command',
        reason='command_result_timeout_after_submission')
    monkeypatch.setattr(cli, '_make_session', lambda *a: object())
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    monkeypatch.setattr(cli, '_send_and_wait_command_result', lambda *a, **kw: (False, receipt['error'], receipt))
    assert getattr(cli, 'cmd_' + name)(args, object()) == 3
    import json
    output = json.loads(capsys.readouterr().out)
    assert output['command_nonce'] == 'lost-command'
    assert output['mutation_may_have_applied'] is True


@pytest.mark.parametrize('operation', ['act', 'adjust'])
@pytest.mark.parametrize('retry_problem', ['read_outage', 'deadline'])
@pytest.mark.parametrize('observed_pending', [False, True])
def test_known_uncertain_nonce_cannot_be_refused_by_a_local_preflight(
        agent_sessions, monkeypatch, operation, retry_problem, observed_pending):
    from test_adjust_projection import snapshot
    import time
    client = agent_sessions[0].client
    game = agent_sessions[0].server.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    if operation == 'act':
        game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
        params = dict(target='Left', wait=False, timeout=1.5)
    else:
        game.push_event(dict(type='game_state', **snapshot()['game_state']))
        params = dict(target='Power', value=60, wait=False, timeout=1.5)
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, dict(format='json'))
    invoke = getattr(handlers, 'handle_' + operation)
    original = client._post
    sent = []
    def post(path, body, **kwargs):
        result = original(path, body, **kwargs)
        if path == '/command' and body.get('name') == 'act':
            sent.append(body['nonce'])
            assert result[0] == 200
            raise RuntimeError('lost reply after admission')
        return result
    with monkeypatch.context() as fault:
        fault.setattr(client, '_post', post)
        first = invoke(ctx, params)
    nonce = first['action_nonce']
    assert action_verdict(first).kind == 'unconfirmed'
    assert sent == [nonce]
    if observed_pending:
        observed = client._wait_action_transaction(nonce, timeout=.05)
        assert observed.transaction['transaction_state'] == 'accepted'
        assert nonce not in client._uncertain_act_commands
        assert nonce in client._active_action_nonces
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Preflight retry must not send'))
    params = dict(params, action_nonce=nonce)
    if retry_problem == 'read_outage':
        monkeypatch.setattr(client, '_get', lambda *a, **kw: (0, None))
    else:
        params['_result_deadline'] = time.monotonic() - 1
    retry = invoke(ctx, params)
    assert retry['action_nonce'] == nonce
    assert retry['mutation_may_have_applied']
    assert action_verdict(retry).exit_code == 3
    assert game.get_action_transaction(nonce)['transaction_state'] == 'accepted'
    assert nonce in client._active_action_nonces
    assert ACTION_SUBMISSION.get() is None


@pytest.mark.parametrize('observed_pending', [False, True])
def test_client_expired_retry_does_not_disprove_earlier_submission(monkeypatch, observed_pending):
    client = BridgeClient('http://127.0.0.1:1')
    client._uncertain_act_commands['earlier'] = dict(name='act', nonce='earlier', args=dict(id='button'))
    if observed_pending:
        client._uncertain_act_commands.clear()
        client._track_action_nonce('earlier')
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Expired retry must not send'))
    result = client.act_transaction('button', action_nonce='earlier', accept_timeout=0)
    assert action_verdict(result).kind == 'unconfirmed'
    assert result['action_nonce'] == 'earlier'
    assert result['mutation_may_have_applied'] is True


def test_tracked_nonce_without_payload_is_not_resubmitted_or_declared_refused(monkeypatch):
    client = BridgeClient('http://127.0.0.1:1')
    client._track_action_nonce('known')
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Missing payload must not be reconstructed'))
    result = client.act_transaction('new screen button', action_nonce='known', accept_timeout=5)
    assert result['reason'] == 'nonce_payload_unavailable'
    assert action_verdict(result).kind == 'unconfirmed'
    assert result['mutation_may_have_applied'] is True
    assert 'known' in client._active_action_nonces


@pytest.mark.parametrize('reason', ['outcome_unconfirmed', 'age_cap', 'unknown_streak'])
def test_retired_retry_keeps_state_guidance(monkeypatch, reason):
    client = BridgeClient('http://127.0.0.1:1')
    client._auto_action_nonce_retired['earlier'] = reason
    monkeypatch.setattr(_act_handlers, '_handle_act_pipeline', lambda *a, **kw: dict(error='Preflight failed'))
    result = handlers.handle_act(handlers.HandlerContext(client), dict(target='button', action_nonce='earlier'))
    verdict = action_verdict(result)
    assert (verdict.kind, verdict.recovery) == ('unconfirmed', 'state')
    assert 'wait(' not in result['warning']


def test_native_failed_receipt_resolves_a_lost_reply_on_replay(agent_sessions, monkeypatch):
    client = agent_sessions[0].client
    game = agent_sessions[0].server.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, dict(format='json'))
    original = client._post
    def lose_reply(path, body, **kwargs):
        response = original(path, body, **kwargs)
        if path == '/command' and body.get('name') == 'act':
            assert response[0] == 200
            raise RuntimeError('Lost acknowledgement')
        return response
    with monkeypatch.context() as fault:
        fault.setattr(client, '_post', lose_reply)
        first = handlers.handle_act(ctx, dict(target='Left', wait=False))
    nonce = first['action_nonce']
    assert game.consume_command()['nonce'] == nonce
    game.push_event(dict(type='command_result', command='act', nonce=nonce,
        success=False, execution_applied=False, error='Native action failed'))
    result = handlers.handle_act(ctx, dict(target='Left', action_nonce=nonce, wait=False))
    assert result['action_nonce'] == nonce
    assert action_verdict(result).exit_code == 1
    assert 'Native action failed' in str(result)
    assert nonce not in client._uncertain_act_commands

def test_stale_surface_is_a_refusal_not_a_failure():
    # Roadwarden: the title card moved on before "act Enter" ran; nothing executed.
    from vnflight.action_outcome import action_verdict
    result = {"transaction": {"transaction_state": "failed", "reason": "stale_surface",
                              "execution_applied": False},
              "transaction_state": "failed", "reason": "stale_surface", "success": False,
              "error": "Did not act: the screen changed before this action could run."}
    assert action_verdict(result).kind == "refused"
    applied = dict(result, execution_applied=True)
    assert action_verdict(applied).kind != "refused"
