"""Public boundaries render the shared verdict, never their own success rule."""
import json

import pytest

from vnflight import cli, handlers
from vnflight.action_outcome import ACTION_SUBMISSION, action_verdict
from test_handlers import MockClient
from session_fixtures import agent_sessions


@pytest.mark.parametrize('name', ['back', 'back_all', 'advance', 'rewind'])
@pytest.mark.parametrize('body,kind,code', [
    ({'success': True, 'error': 'native failure'}, 'failed', 1),
    ({'success': False, 'transaction_state': 'accepted'}, 'pending', 0),
    ({'success': True, 'execution_pending': True}, 'pending', 0),
    ({'success': False, 'execution_applied': True, 'error': 'lost result'}, 'unconfirmed', 3),
    ({'transaction_state': 'failed', 'execution_applied': True, 'error': 'native failure'}, 'failed', 1),
])
@pytest.mark.parametrize('structured', [False, True])
def test_navigation_uses_verdict_for_both_text_and_exit(name, body, kind, code, structured,
                                                      monkeypatch, capsys):
    args = cli.build_parser().parse_args((['--json'] if structured else []) + [name])
    monkeypatch.setattr(cli, '_make_session', lambda *a: MockClient())
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: dict(body))
    assert getattr(cli, 'cmd_' + name)(args, None) == code
    output = capsys.readouterr().out
    if structured:
        assert json.loads(output)['action_outcome'] == kind
    else:
        assert '✓' not in output
        if kind == 'pending':
            assert 'pending' in output and 'applied.' not in output and 'failed' not in output
        elif kind == 'unconfirmed':
            assert 'unconfirmed' in output and '✗ ERROR:' not in output


@pytest.mark.parametrize('name', ['state', 'wait', 'command', 'save', 'load', 'advance', 'rewind', 'act'])
def test_public_dispatch_finalizes_every_family(name, monkeypatch):
    monkeypatch.setitem(handlers._HANDLERS, name, lambda *a: dict(ok=False, reason='stale_target'))
    params = dict(name='owned') if name == 'command' else {}
    result = handlers.handle_tool(handlers.HandlerContext(MockClient()), name, params)
    assert result['action_outcome'] == action_verdict(result).kind == 'failed'


@pytest.mark.parametrize('name,params', [('state', None), ('wait', {'timeout': -1}),
    ('command', {'name': ''}), ('not-a-tool', {})])
def test_early_public_refusals_have_a_verdict(name, params):
    result = handlers.handle_tool(handlers.HandlerContext(MockClient()), name, params)
    assert result['action_outcome'] == action_verdict(result).kind
    assert result['action_outcome'] not in {'applied', 'pending'}


def test_empty_handler_result_stays_unknown_after_public_metadata(monkeypatch, capsys):
    monkeypatch.setitem(handlers._HANDLERS, 'state', lambda *a: {})
    result = handlers.handle_tool(handlers.HandlerContext(MockClient()), 'state', {})
    assert action_verdict({}).kind == result['action_outcome'] == 'unconfirmed'
    result.update(command='state', action_nonce='unknown')
    twice = cli._cli_result_guidance(cli._cli_result_guidance(result))
    assert action_verdict(twice).kind == 'unconfirmed'
    assert cli._emit_cli_result(cli.build_parser().parse_args(['state']), twice) == 3
    assert 'unconfirmed' in capsys.readouterr().out


@pytest.mark.parametrize('body,expected,code', [
    ({'ok': False, 'reason': 'stale_target'}, 'stale_target', 1),
    ({'transaction_state': 'accepted'}, 'completion is still pending', 0),
])
def test_shared_emitter_never_hides_refusal_or_admission(body, expected, code, capsys):
    assert cli._emit_cli_result(cli.build_parser().parse_args(['state']), body) == code
    output = capsys.readouterr().out
    assert expected in output and '(no new events)' not in output


@pytest.mark.parametrize('operation', ['act', 'adjust'])
def test_same_nonce_real_receipt_preserves_accepted_pending(agent_sessions, monkeypatch, operation):
    from test_adjust_projection import snapshot
    client = agent_sessions[0].client
    game = agent_sessions[0].server.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    if operation == 'act':
        game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
        params = dict(target='Left', wait=False)
    else:
        game.push_event(dict(type='game_state', **snapshot()['game_state']))
        params = dict(target='Power', value=60, wait=False)
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, dict(format='json'))
    original = client._post
    def lose_reply(path, body, **kwargs):
        result = original(path, body, **kwargs)
        if path == '/command' and body.get('name') == 'act':
            assert result[0] == 200
            raise RuntimeError('reply lost after admission')
        return result
    with monkeypatch.context() as fault:
        fault.setattr(client, '_post', lose_reply)
        first = handlers.handle_tool(ctx, operation, params)
    assert first['action_outcome'] == 'unconfirmed'
    nonce = first['action_nonce']
    observed = client._wait_action_transaction(nonce, timeout=.05)
    assert observed.transaction['transaction_state'] == 'accepted'
    assert nonce not in client._uncertain_act_commands
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Known pending act must not resend'))
    result = handlers.handle_tool(ctx, operation, dict(params, action_nonce=nonce))
    assert result['action_nonce'] == nonce and result['deduplicated'] is True
    assert result['action_outcome'] == 'pending'
    assert game.get_action_transaction(nonce)['transaction_state'] == 'accepted'
    assert ACTION_SUBMISSION.get() is None
