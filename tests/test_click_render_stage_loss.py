"""An executed click cannot wait forever for a frame its scope cannot publish."""
import pytest
import threading

from vnflight import handlers
from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario
from test_target_hover_activation import setup
from test_transport_recovery import shim_client, eventually


def lost_receipt(**fields):
    return dict(command='act', nonce='one', success=False, execution_pending=False,
                click_executed=True, execution_applied=True, observation_unconfirmed=True,
                retry_safe=False, click_render_pending=False, reason='click_render_unconfirmed',
                observation_reason='click_scope_lost', error='The click executed; read state; do not repeat.',
                **fields)


@pytest.mark.parametrize('loss', ['owner', 'context', 'disable'])
def test_lost_postclick_scope_reports_execution_without_claiming_settlement(monkeypatch, loss):
    now = fake_clock(monkeypatch)
    native = setup()
    native.queue(); native.ns['_vnf_execute_native_action_once']()
    native.frame(); native.ns['_vnf_execute_native_action_once']()
    executed = native.ending()[0]
    assert executed['success'] and executed['click_executed']
    assert executed['click_render_pending']
    bridge = scenario(); bridge.admit('target-hover')
    bridge.final(nonce='target-hover', click_render_pending=True)
    if loss == 'owner': native.e.layers['screens'].clear()
    elif loss == 'context': native.e.p.contexts[-1].current = 'new-node'
    else: native.ns['vnf_player'].enabled = False
    before = len(native.e.p.events)
    native.frame()
    assert native.ns['_vnf_click_render_ready']() is None
    for event in native.e.p.events[before:]:
        bridge.event(event['type'], **{k: v for k, v in event.items()
            if k != 'type' and not k.startswith('_') and k != 'timeline_serial'})
    now[0] += bridge.game._CLICK_RENDER_OBSERVATION_TIMEOUT + 0.1 if loss == 'disable' else 1
    result = bridge.game.get_action_transaction('target-hover')
    assert result['transaction_state'] == 'failed', result
    assert result['click_executed'] is True
    assert result['observation_unconfirmed'] is True
    assert result['retry_safe'] is False
    assert result.get('settled_by') is None
    assert not result['pending']


@pytest.mark.parametrize('order', ['receipt_first', 'loss_first', 'timeout'])
def test_original_execution_receipt_and_late_frame_cannot_revive_failed_observation(monkeypatch, order):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit()
    if order != 'loss_first': p.final(click_render_pending=True)
    if order == 'timeout':
        now[0] += p.game._CLICK_RENDER_OBSERVATION_TIMEOUT + .1
    else:
        p.event('command_result', **lost_receipt())
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == 'failed'
    p.final(click_render_pending=True)
    p.screen(4, click_completed_nonce='one')
    now[0] += 2
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == 'failed' and result['execution_applied']
    assert result['observation_unconfirmed'] and result['retry_safe'] is False
    assert not result.get('late_outcome_confirmed')
    # Same nonce is a replay of the terminal observation, never another click.
    ok, _, replay = p.game.submit_command_with_ack(dict(name='act', nonce='one',
        reset_generation=p.game.reset_generation, args=dict(id='sword')))
    assert replay['transaction_state'] == 'failed'
    assert p.game.consume_command() is None


@pytest.mark.parametrize('case', ['choice', 'story', 'not_executed', 'not_render_pending', 'no_floor'])
def test_render_deadline_does_not_shorten_unrelated_action_contracts(monkeypatch, case):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit()
    fields = dict(click_render_pending=True)
    if case == 'choice': fields['interaction_type'] = 'choice'
    if case == 'story': fields['story_entry'] = True
    if case == 'not_executed': fields['click_executed'] = False
    if case == 'not_render_pending': fields['click_render_pending'] = False
    if case == 'no_floor': fields['_source_lane'] = 'screenshot'
    p.final(**fields)
    now[0] += p.game._CLICK_RENDER_OBSERVATION_TIMEOUT + 1
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == 'applied'
    assert not result.get('observation_unconfirmed')


def test_slow_but_timely_frame_settles_normally_and_late_loss_does_not_downgrade(monkeypatch):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.final(click_render_pending=True)
    now[0] += p.game._CLICK_RENDER_OBSERVATION_TIMEOUT - 1
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'
    p.screen(click_completed_nonce='one')
    now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'settled'
    p.event('command_result', **lost_receipt())
    assert p.game.get_action_transaction('one')['transaction_state'] == 'settled'


def test_loss_receipt_retries_after_local_outbox_capacity_returns():
    p = setup(); p.queue(); p.ns['_vnf_execute_native_action_once']()
    p.frame(); p.ns['_vnf_execute_native_action_once']()
    push = p.ns['_vnf_client'].push_event; attempts = []
    def admit(event, **kw):
        if event.get('observation_unconfirmed'):
            attempts.append(dict(event))
            if len(attempts) == 1: return None
        return push(event, **kw)
    p.ns['_vnf_client'].push_event = admit
    p.e.layers['screens'].clear()
    assert p.ns['_vnf_click_render_ready']() is None
    assert p.ns['_vnf_runtime'].click_render_pending is not None
    assert p.ns['_vnf_click_render_ready']() is None
    assert p.ns['_vnf_runtime'].click_render_pending is None
    assert len(attempts) == 2 and attempts[0] == attempts[1]


def test_render_loss_has_separate_durable_phase_and_lost_ack_retries_only_receipt(shim_client):
    client = shim_client
    started, release = threading.Event(), threading.Event()
    sent = []
    def post(path, data, timeout=2):
        sent.append(dict(data))
        if not data.get('observation_unconfirmed'):
            started.set(); assert release.wait(2)
        elif len([r for r in sent if r.get('observation_unconfirmed')]) == 1:
            return None  # The terminal observation's HTTP acknowledgement was lost.
        return {'seq': len(sent)}
    client._post = post
    first = dict(type='command_result', command='act', nonce='one',
                 success=True, execution_pending=False, click_executed=True,
                 click_render_pending=True)
    client._queue_post('/event', first)
    assert started.wait(2)
    terminal = client._queue_post('/event', dict(type='command_result', **lost_receipt()), return_item=True)
    assert terminal is not None
    release.set()
    eventually(lambda: len([r for r in sent if r.get('observation_unconfirmed')]) == 2)
    observations = [r for r in sent if r.get('observation_unconfirmed')]
    assert len(observations) == 2 and observations[0] == observations[1]
    assert observations[0]['_source_seq'] > sent[0]['_source_seq']
    assert len([r for r in sent if not r.get('observation_unconfirmed')]) == 1


def test_public_result_says_executed_observation_failed_and_never_safe_to_repeat(monkeypatch):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.final(click_render_pending=True)
    now[0] += p.game._CLICK_RENDER_OBSERVATION_TIMEOUT + 1
    transaction = p.game.get_action_transaction('one')
    result = dict(ok=True, success=True, message="Command 'act' submitted.",
                  warning='The action was accepted, but its result is still settling.')
    handlers._apply_transaction_to_output(result, transaction)
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert result['ok'] is False and result['success'] is False
    assert result['execution_applied'] is True and result['click_executed'] is True
    assert result['observation_unconfirmed'] is True and result['retry_safe'] is False
    assert 'do not repeat' in result['message'].lower() and 'click ran' in result['message']
    assert not result.get('outcome_unconfirmed')


@pytest.mark.parametrize('completion', ['receipt', 'deadline'])
def test_public_act_returns_terminal_observation_failure_without_waiting_sixty_seconds(monkeypatch, completion):
    from vnflight.client import BridgeClient
    now = fake_clock(monkeypatch)
    p = scenario(); client = BridgeClient('http://127.0.0.1:1')
    nonce = []
    def get(path, params=None, **kw):
        state = p.game.get_state(int((params or {}).get('since', 0)))
        if path == '/transaction':
            return 200, {'transaction': p.game.get_action_transaction(nonce[0])}
        return 200, {'/state': state, '/screen': {'screen': state['screen']},
                     '/pending': {'pending': state['pending_request']},
                     '/game-state': {'game_state': state['game_state']}}[path]
    def post(path, command, **kw):
        nonce.append(command['nonce'])
        ok, error, receipt = p.game.submit_command_with_ack(command)
        assert ok, error
        assert p.game.consume_command()['nonce'] == nonce[0]
        p.event('command_result', command='act', nonce=nonce[0], success=True,
                execution_pending=True, resolved_as='button', interaction_type='other')
        p.final(nonce=nonce[0], click_render_pending=True)
        if completion == 'receipt':
            terminal = lost_receipt(); terminal['nonce'] = nonce[0]
            p.event('command_result', **terminal)
        return 200, dict(receipt, ok=True, success=True)
    client._get = get; client._post = post
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, {'brief': False})
    result = handlers.handle_act(ctx, dict(target='Sword', timeout=20))
    assert result['transaction_state'] == 'failed', result
    assert result['execution_applied'] is True and result['retry_safe'] is False
    assert 'do not repeat' in str(result).lower()
    assert now[0] < 1012
