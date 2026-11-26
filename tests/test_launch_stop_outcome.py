"""Replacement reports the prior stop independently of a new launch refusal."""
import json
from types import SimpleNamespace

import pytest

from test_handlers import client, ctx
from vnflight import handlers, session_runtime
from vnflight.action_outcome import action_verdict


@pytest.fixture
def replacement(ctx, monkeypatch, tmp_path):
    (tmp_path / 'fixture-game.exe').touch()
    (tmp_path / 'game').mkdir()
    monkeypatch.setattr(session_runtime, 'prepare_session_launch',
        lambda *a, **kw: dict(canonical='fixture', game={},
                             command='fixture-game.exe', root=tmp_path))
    clock = [100.0]
    monkeypatch.setattr(handlers.time, 'monotonic', lambda: clock[0])
    ctx.client.is_up = lambda **kw: True
    ctx.client.session_runtime = SimpleNamespace(data_dir=tmp_path / 'private')
    ctx.client.slot_prefix = '/old'
    ctx.client.credential = SimpleNamespace(
        binding=SimpleNamespace(game_launch_id='old-launch'))
    return ctx, clock


@pytest.mark.parametrize('elapsed,timeout,reason', [
    (90, 91, 'launch_timeout_exceeds_transport_window'),
    (180, 90, 'transport_timeout_after_pre_stop'),
    (179.5, 90, 'launch_startup_reserve_exceeds_budget_after_pre_stop'),
])
def test_completed_stop_is_retained_when_launch_cannot_fit(
        replacement, elapsed, timeout, reason):
    ctx, clock = replacement
    calls = []
    receipt = dict(success=True, game_launch_id='old-launch', slot_id='old')

    def run_cli(*args, **kwargs):
        calls.append(args)
        assert 'stop' in args
        clock[0] += elapsed
        return dict(ok=True, output=json.dumps(receipt))

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=timeout,
        _stop_existing=True, _transport_deadline=305.0))
    assert result['reason'] == reason
    assert 'prior game was stopped' in result['error'].lower()
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    assert len(calls) == 1 and ctx.client.slot_prefix == ''


@pytest.mark.parametrize('uncertain', [False, True])
def test_pre_stop_timeout_is_not_reported_as_a_refusal(replacement, uncertain):
    ctx, clock = replacement
    calls = []

    def run_cli(*args, **kwargs):
        calls.append(args)
        assert 'stop' in args
        if uncertain:
            clock[0] += kwargs['timeout']
            return dict(error='Command timed out', reason='cli_timeout')
        return dict(ok=False, error='Stop refused')

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
        _stop_existing=True, _transport_deadline=305.0))
    assert len(calls) == 1 and ctx.client.slot_prefix == '/old'
    assert result['prior_stop']['error'] in result['error']
    if uncertain:
        assert action_verdict(result).kind == 'unconfirmed'
        assert action_verdict(result['prior_stop']).kind == 'unconfirmed'
        assert 'may already have stopped' in result['error']
        assert 'could not be stopped' not in result['error']
        assert result['retry_safe'] is False
    else:
        assert action_verdict(result).kind == 'failed'
        assert 'failed or was refused' in result['error']


def test_pending_stop_cannot_authorize_replacement(replacement, monkeypatch):
    ctx, _clock = replacement
    monkeypatch.setattr(handlers, 'handle_stop', lambda *a: dict(
        ok=True, success=True, transaction_state='accepted', execution_pending=True))
    ctx.hooks.run_cli = lambda *a, **kw: pytest.fail('Pending stop cannot launch')
    result = handlers.handle_launch(ctx, dict(game_id='fixture', _stop_existing=True))
    assert 'stop is not confirmed' in result['error']
    assert action_verdict(result['prior_stop']).kind == 'pending'
    assert ctx.client.slot_prefix == '/old'


def test_completed_stop_is_retained_when_the_new_launch_fails(replacement):
    from vnflight import mcp
    ctx, _clock = replacement
    calls = []

    def run_cli(*args, **kwargs):
        if 'stop' in args:
            calls.append('stop')
            return dict(ok=True, output=json.dumps(
                dict(success=True, game_launch_id='old-launch', slot_id='old')))
        assert 'launch' in args
        calls.append('launch')
        return dict(output=json.dumps(dict(success=False, error='New game executable unavailable')))

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
        _stop_existing=True, _transport_deadline=305.0))
    assert calls == ['stop', 'launch'] and ctx.client.slot_prefix == ''
    assert result['success'] is False
    assert action_verdict(result).kind == 'failed'
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    text = mcp._mcp_result_text('launch', {}, result, 'text')
    assert 'prior game was stopped' in text.lower()
    assert 'New game executable unavailable' in text


@pytest.mark.parametrize('failure', ['token', 'profile'])
def test_completed_stop_is_retained_when_the_new_game_is_not_adopted(
        replacement, failure):
    from vnflight import mcp
    ctx, _clock = replacement

    def refresh():
        if failure == 'token':
            raise OSError('session read failed')

    ctx.client.session_runtime.refresh = refresh
    ctx.client.session_runtime.client = lambda selector: SimpleNamespace(
        credential=ctx.client.credential)
    ctx.client.bind_credential = lambda credential: None
    launched = dict(success=True, slot_id=2)
    if failure == 'profile':
        launched.update(profile_error='profile command refused', profile_name='fast')

    def run_cli(*args, **kwargs):
        if 'stop' in args:
            return dict(ok=True, output=json.dumps(
                dict(success=True, game_launch_id='old-launch', slot_id='old')))
        return dict(ok=True, output=json.dumps(launched))

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
        _stop_existing=True, _transport_deadline=305.0))
    assert result['partial_launch'] is True and result['slot_id'] == 2
    assert result['reason'] == ('launch_token_adoption_failed' if failure == 'token'
                                else 'launch_profile_failed')
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    text = mcp._mcp_result_text('launch', {}, result, 'text')
    assert 'prior game was stopped' in text.lower()
    assert 'slot 2' in text and 'not launched' not in text


@pytest.mark.parametrize('child_ready', [True, False])
@pytest.mark.parametrize('attaches', [True, False])
def test_replacement_reports_slot_and_stop_whether_or_not_it_attaches(
        replacement, child_ready, attaches):
    from vnflight import mcp
    from vnflight.format import set_text_interface, _TEXT_INTERFACE
    ctx, _clock = replacement
    bound = []

    def refresh():
        if not attaches:
            raise OSError('session read failed')

    ctx.client.session_runtime.refresh = refresh
    ctx.client.session_runtime.client = lambda selector: SimpleNamespace(
        credential='credential-' + selector)
    ctx.client.bind_credential = bound.append
    launched = dict(success=child_ready, slot_id=2, launch_id='new-launch')
    if not child_ready:
        launched.update(partial_launch=True, error='registered but not ready',
                        slow_start=dict(registered=True, slot_id=2, game_id='fixture',
                                        timeout=15, store=False))

    def run_cli(*args, **kwargs):
        if 'stop' in args:
            return dict(ok=True, output=json.dumps(
                dict(success=True, game_launch_id='old-launch', slot_id='old')))
        return dict(ok=child_ready, output=json.dumps(launched))

    ctx.hooks.run_cli = run_cli
    previous = _TEXT_INTERFACE[0]
    set_text_interface('mcp')
    try:
        result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
            _stop_existing=True, _transport_deadline=305.0))
        text = mcp._mcp_result_text('launch', {}, result, 'text')
    finally:
        set_text_interface(previous)
    assert result['slot_id'] == 2 and ctx.client.slot_prefix == '/2'
    assert bound == (['credential-2'] if attaches else [])
    if child_ready and attaches:
        assert result['ok'] is True
        return
    assert result['partial_launch'] is True
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    assert 'prior game was stopped' in text.lower() and 'slot 2' in text
    if not child_ready:
        assert result['launch_id'] == 'new-launch' and result['slow_start']['slot_id'] == 2
        assert result['recovery_attached'] is attaches
    if not attaches:
        assert 'session read failed' in text
        # Waiting picks the game up only for a client attached to its slot.
        assert 'wait()' not in text
    else:
        assert 'wait()' in text
