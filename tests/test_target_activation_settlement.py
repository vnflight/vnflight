"""Ordered activation observation is not itself execution or settlement proof."""
from types import SimpleNamespace as NS
import threading

import pytest
from hypothesis import given, settings, strategies as st

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.shim_schema import shim_payload_error
from test_settlement_truth import fake_clock
from test_target_hover_activation import setup
from test_transport_recovery import shim_client, eventually


def scenario():
    game = GameState()
    game._shim_transport.claim('owned-shim')
    sequence = [0]
    rows = [dict(id='sword', source='button', type='other', index=1,
                 display_label='Sword', screen='inventory', binding_revision=1),
            dict(id='use', source='button', type='other', index=2,
                 display_label='Use', screen='inventory', binding_revision=3)]
    def event(kind, **fields):
        sequence[0] += 1
        row = dict(type=kind, _source_id='owned-shim', _shim_instance='owned-shim',
                   _source_lane='story', _source_seq=sequence[0], timeline_serial=0)
        row.update(fields)
        assert shim_payload_error(row) is None
        game.push_event(row)
        return row
    def screen(revision=3, **fields):
        return event('game_state', interactions=[rows[0], dict(rows[1], binding_revision=revision)],
                     screen_buttons=[dict(label='Sword', screen='inventory', index=1),
                                     dict(label='Use', screen='inventory', index=2)], **fields)
    screen()
    def admit(nonce='one'):
        ok, error, receipt = game.submit_command_with_ack(
            dict(name='act', nonce=nonce, reset_generation=game.reset_generation, args=dict(id='sword')))
        assert ok, error
        assert game.consume_command()['nonce'] == nonce
        event('command_result', command='act', nonce=nonce, success=True,
              execution_pending=True, resolved_as='button', interaction_type='other')
        return receipt
    def marker(**fields):
        return event('target_activation_started', **dict(dict(nonce='one'), **fields))
    def final(**fields):
        return event('command_result', **dict(dict(command='act', nonce='one', success=True,
            execution_pending=False, target_hovered=True, click_executed=True,
            resolved_as='button', interaction_type='other'), **fields))
    return NS(game=game, event=event, screen=screen, admit=admit, marker=marker, final=final)


@pytest.mark.parametrize('wait_after_action', [False, True])
def test_public_state_act_wait_observes_activation_successor(monkeypatch, wait_after_action):
    now = fake_clock(monkeypatch)
    p = scenario(); client = BridgeClient('http://127.0.0.1:1')
    nonce = []
    def get(path, params=None, **kw):
        state = p.game.get_state(int((params or {}).get('since', 0)))
        if path == '/transaction':
            if 'ack' in (params or {}):
                p.game.acknowledge_action_events(nonce[0], params['ack'])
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
                execution_pending=True, resolved_as='button', interaction_type='other',
                wait_after_action=wait_after_action)
        p.marker(nonce=nonce[0])
        p.screen(4)  # Same labels/selected binding: only Use now consumes Sword.
        p.final(nonce=nonce[0], wait_after_action=wait_after_action, click_render_pending=True)
        p.screen(4, click_completed_nonce=nonce[0])
        return 200, dict(receipt, ok=True, success=True)
    client._get = get; client._post = post
    ctx = handlers.HandlerContext(client)
    rendered = handlers.handle_state(ctx, {'brief': False})
    assert 'Sword' in handlers.render_tool_result_text(rendered)
    result = handlers.handle_act(ctx, dict(target='Sword', timeout=5))
    assert result.get('ok'), result
    assert result['transaction_state'] == 'settled', result
    assert p.game.get_action_transaction(nonce[0])['click_executed'] is True
    assert now[0] < 1005


@pytest.mark.parametrize('case', ['missing', 'noop', 'pre_marker_hud', 'revert',
    'wrong_nonce', 'not_dispatched', 'wrong_instance', 'wrong_timeline', 'reset',
    'new_timeline', 'final_wrong_source', 'final_wrong_timeline', 'hover_failed',
    'click_refused', 'no_click', 'no_hover'])
def test_marker_cannot_manufacture_settlement(monkeypatch, case):
    now = fake_clock(monkeypatch); p = scenario(); p.admit()
    if case == 'pre_marker_hud': p.screen(4)
    record = p.game._act_transactions['one']
    if case == 'not_dispatched': record['dispatched'] = False
    if case == 'reset': record['reset_generation'] -= 1
    marker_fields = {'wrong_nonce': dict(nonce='old'),
                     'wrong_instance': dict(_shim_instance='old'),
                     'wrong_timeline': dict(timeline_serial=-1)}.get(case, {})
    if case != 'missing': p.marker(**marker_fields)
    record['dispatched'] = True
    record['reset_generation'] = p.game.reset_generation
    if case not in ('noop', 'pre_marker_hud'): p.screen(4)
    if case == 'revert': p.screen(3)
    if case == 'new_timeline': p.event('game_state', interactions=p.game.current_game_state['interactions'], timeline_serial=1)
    final_fields = {'final_wrong_source': dict(_source_id='old', _shim_instance='old'),
                    'final_wrong_timeline': dict(timeline_serial=1),
                    'hover_failed': dict(success=False, click_executed=False, error='hover raised'),
                    'click_refused': dict(success=False, click_executed=False, reason='binding_changed'),
                    'no_click': dict(click_executed=False),
                    'no_hover': dict(target_hovered=False)}.get(case, {})
    p.final(**final_fields)
    now[0] += 2
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == ('failed' if case in ('hover_failed', 'click_refused') else 'applied')
    assert not record.get('settle_observed'), record
    assert 'target_activation_baseline' not in result


def test_marker_duplicate_does_not_replace_original_baseline(monkeypatch):
    now = fake_clock(monkeypatch); p = scenario(); p.admit()
    first = p.marker(); p.screen(4)
    p.game.push_event(first)  # Lost acknowledgement retry.
    p.marker()  # Same nonce must not launder already-observed activation.
    p.final(); now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'


@pytest.mark.parametrize('payload', [None, [], 'fabricated', {'signature': []}])
def test_receipt_metadata_cannot_fabricate_or_overwrite_private_proof(monkeypatch, payload):
    now = fake_clock(monkeypatch); p = scenario(); p.admit(); p.screen(4)
    p.final(click_render_floor=payload, settled_by='click_render_completed')
    now[0] += 2
    receipt = p.game.get_action_transaction('one')
    assert receipt['transaction_state'] == 'applied'
    assert 'click_render_floor' not in receipt
    assert 'settled_by' not in receipt


def test_postclick_frame_retries_in_order_without_coalescing_receipts(shim_client):
    client = shim_client; sent = []; release = threading.Event()
    def post(path, payload, timeout=2, **kw):
        if path == '/transport': return {'state': 'healthy'}
        sent.append(dict(payload))
        if payload.get('click_completed_nonce') and not release.is_set():
            release.set(); return None  # Lost first acknowledgement.
        return {'seq': len(sent)}
    client._post = post
    scheduled = dict(type='command_result', nonce='one', execution_pending=True)
    frame = dict(type='game_state', click_completed_nonce='one')
    final = dict(type='command_result', nonce='one', execution_pending=False)
    assert len({client._critical_event_key(row) for row in (scheduled, final, frame)}) == 3
    for row in (scheduled, dict(type='game_state'), final, frame):
        client._queue_post('/event', row)
    eventually(lambda: len(sent) == 5 and not client.has_pending_critical_events())
    assert [r['type'] for r in sent] == ['command_result', 'game_state', 'command_result', 'game_state', 'game_state']
    assert sent[3] == sent[4]
    assert sent[0]['_source_seq'] < sent[1]['_source_seq'] < sent[2]['_source_seq'] < sent[3]['_source_seq']


def test_marker_alone_preserves_public_decision_and_pending_outcome():
    p = scenario(); p.admit()
    before = p.game.get_state()['decision']
    p.marker()
    assert p.game.get_state()['decision'] == before
    receipt = p.game.get_action_transaction('one')
    assert receipt['transaction_state'] == 'accepted'
    assert receipt['execution_pending'] is True
    assert not p.game._act_transactions['one'].get('settle_observed')
    assert not any(row['type'] == 'target_activation_started' for row in receipt['events'])


@settings(max_examples=30, deadline=None)
@given(st.lists(st.integers(min_value=3, max_value=6), min_size=0, max_size=10))
def test_current_successor_model_does_not_accept_an_intermediate_change(revisions):
    p = scenario(); p.admit(); p.marker()
    for revision in revisions: p.screen(revision)
    p.final()
    assert not p.game._act_transactions['one'].get('settle_observed')
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'
