"""A drag owns two displayed endpoints and one durable operation occurrence."""
from vnflight import act_handlers as _act_handlers
import copy
import json
from types import SimpleNamespace

import pytest

from vnflight import cli, handlers, mcp
from vnflight.client import BridgeClient, interaction_fingerprint
from vnflight.drag_history import DragHistory
from vnflight.handlers import HandlerContext, handle_tool
from test_handlers import MockClient, _state_with_decision
from test_adjust_projection import snapshot
from test_mcp_capabilities import provisioned_mcp_runtime


def drag_snapshot():
    state = snapshot()
    rows = state['game_state']['interactions']
    for identity, label, operations in [('gem', 'Gem', ['drag_source']), ('socket', 'Socket', ['drop_target'])]:
        row = dict(id='drag:' + identity, display_label=label, screen='puzzle', source='input',
                   type='drag', category='drags', control_id='input:' + identity,
                   operations=operations, binding_revision=10 if identity == 'gem' else 11,
                   binding_support='snapshot')
        rows.append(row)
        state['game_state']['screen_buttons'].append(dict(row, label=label, _category='drags'))
    return state


def context():
    class DragClient(MockClient):
        def act_transaction(self, target, **kwargs):
            self.drag_submission = dict(target=target, **kwargs)
            return dict(ok=True, success=True, operation='drag', resolved_as='input',
                        transaction_state='settled', settled_by='drag_render_completed', gesture_completed=True, release_delivered=True,
                        execution_applied=True, computed_target_status='observed',
                        computed_target_control_id='input:socket')
    client = DragClient()
    client._state = drag_snapshot()
    return HandlerContext(client=client)


@pytest.fixture(autouse=True)
def _private_drag_history(tmp_path, monkeypatch):
    # A real provisioned client has a per-reservation disk ledger. Wire tests
    # replace HTTP, so explicitly provide that storage without real credentials.
    monkeypatch.setattr(BridgeClient, '_drag_history_path', lambda self: tmp_path/'drag.sqlite3')


@pytest.mark.parametrize('source,target', [('4', '5'), ('Gem', 'Socket'), ('drag:gem', 'drag:socket')])
def test_handler_freezes_pair_from_one_presented_surface(source, target):
    ctx = context()
    state = handle_tool(ctx, 'state', {'format': 'json'})
    assert [row['label'] for row in state['controls']] == ['Continue', 'Key i', 'Power', 'Gem', 'Socket']
    result = handle_tool(ctx, 'drag', {'source': source, 'target': target, 'wait': False})
    assert result.get('success'), result
    call = ctx.client.drag_submission
    assert call['operation'] == 'drag'
    assert (call['target'], call['drag_target']) == ('drag:gem', 'drag:socket')
    assert call['expected_interaction']['binding_revision'] == 10
    assert call['expected_target_interaction']['binding_revision'] == 11
    assert call['expected_decision'] and call['expected_snapshot']
    assert call['drag_selectors'] == (source, target)
    assert not getattr(ctx.client, '_acted_request_id', None)


@pytest.mark.parametrize('which', [0, 1])
def test_either_stale_endpoint_refuses_without_submission(which):
    ctx = context()
    handle_tool(ctx, 'state', {'format': 'json'})
    ctx.client._state['game_state']['interactions'][3 + which]['binding_revision'] = 'changed'
    answer = handle_tool(ctx, 'drag', {'source': '4', 'target': '5', 'wait': False})
    assert answer['reason'] == 'stale_numbered_surface'
    assert answer['execution_applied'] is False
    assert not hasattr(ctx.client, 'drag_submission')


@pytest.mark.parametrize('source,target', [('5', '4'), ('1', '5'), ('4', '3'), ('4', 'missing')])
def test_invalid_roles_or_missing_endpoint_never_submit(source, target):
    ctx = context()
    handle_tool(ctx, 'state', {'format': 'json'})
    result = handle_tool(ctx, 'drag', {'source': source, 'target': target, 'wait': False})
    assert result['execution_applied'] is False
    assert not hasattr(ctx.client, 'drag_submission')


@pytest.mark.parametrize('value', [None, True, False, 1.5, {}, [], ''])
@pytest.mark.parametrize('field', ['source', 'target'])
def test_bad_selectors_refuse_before_io(field, value):
    client = MockClient()
    result = handle_tool(HandlerContext(client=client), 'drag', {'source': '4', 'target': '5', field: value})
    assert result['reason'] == 'invalid_drag_target'
    assert not client.calls


def wire(monkeypatch, fail=False):
    client = BridgeClient()
    state = _state_with_decision(dict(drag_snapshot(), instance_id='game', reset_generation=1))
    for n, row in enumerate(state['game_state']['interactions'][3:], 4):
        row['index'] = n
    client._observe_instance(state)
    posts = []
    monkeypatch.setattr(client, '_get', lambda *a, **k: (200, copy.deepcopy(state)))
    def post(path, body, **kwargs):
        posts.append(copy.deepcopy(body))
        return (0, None) if fail else (200, dict(ok=True, action_nonce=body['nonce'], action_id=1,
                                              transaction_state='accepted'))
    monkeypatch.setattr(client, '_post', post)
    return client, state, posts


def test_wire_binds_both_endpoints_and_refuses_changed_target_fingerprint(monkeypatch):
    client, state, posts = wire(monkeypatch)
    source, target = state['game_state']['interactions'][3:]
    bad = interaction_fingerprint(target)
    bad['binding_revision'] = 'stale'
    result = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
                                    expected_target_interaction=bad)
    assert result['reason'] == 'stale_numbered_surface' and not posts
    result = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='once')
    assert result['transaction_state'] == 'accepted'
    args = posts[0]['args']
    assert posts[0]['name'] == 'act' and args['operation'] == 'drag'
    assert args['expected_interaction'] == interaction_fingerprint(source)
    assert args['expected_target_interaction'] == interaction_fingerprint(target)


@pytest.mark.parametrize('changed', [None, 'binding', 'surface', 'timeline'])
def test_fresh_cli_context_drag_uses_atomic_presentation_after_start_boundary(monkeypatch, changed):
    client, raw, _ = wire(monkeypatch)
    raw['transcript'] = [dict(type='game_started', _source_id='owned', _source_seq=1)]
    monkeypatch.setattr(client, '_get', lambda path, **kw:
                        (200, copy.deepcopy(raw)) if path == '/state' else (200, {}))
    handle_tool(HandlerContext(client=client), 'state', {'format': 'json'})
    earlier = copy.deepcopy(client.presented_decision)
    assert earlier['snapshot']
    if changed == 'binding':
        raw['game_state']['interactions'][4]['binding_revision'] += 1
    elif changed == 'surface':
        raw['game_state']['screen_buttons'][4]['label'] = 'Different socket'
        raw['game_state']['interactions'][4]['display_label'] = 'Different socket'
    elif changed == 'timeline':
        raw['reset_generation'] += 1
    submissions = []
    def submit(target, **kwargs):
        # The real state/read boundary reset happened. The handler must use
        # response evidence, not refill or silently trust this stale cache.
        assert client.last_actionable_snapshot is None
        assert client.presented_decision == earlier
        submissions.append(dict(target=target, **kwargs))
        return dict(ok=True, success=True, operation='drag', transaction_state='settled',
                    settled_by='drag_render_completed', gesture_completed=True,
                    release_delivered=True, execution_applied=True)
    monkeypatch.setattr(client, 'act_transaction', submit)
    result = handle_tool(HandlerContext(client=client), 'drag',
                         {'source': '4', 'target': '5', 'wait': False})
    if changed:
        assert not submissions
        assert result['reason'] in ('stale_numbered_surface', 'stale_game_instance')
    else:
        assert result.get('success'), result
        assert len(submissions) == 1
        assert submissions[0]['expected_snapshot'] == earlier['snapshot']
        assert submissions[0]['expected_target_interaction']['binding_revision'] == 11


def test_lost_ack_numeric_retry_never_resolves_either_number_again(monkeypatch, tmp_path):
    client, state, posts = wire(monkeypatch, fail=True)
    client._drag_commands = DragHistory(tmp_path/'drag.sqlite3')
    first = client.act_transaction(4, operation='drag', drag_target=5, action_nonce='same')
    assert first['transaction_state'] == 'acceptance_unknown'
    frozen = copy.deepcopy(posts[0])
    state['game_state']['interactions'][3]['operations'].append('drop_target')
    state['game_state']['interactions'][4]['control_id'] = 'input:replacement'
    assert client._uncertain_act_commands['same'] == frozen
    assert client._drag_commands['same']['args']['expected_interaction_sha256'] == client._drag_fingerprint_hash(frozen['args']['expected_interaction'])
    client._uncertain_act_commands = json.loads(json.dumps(client._uncertain_act_commands))
    client._drag_commands = DragHistory(tmp_path/'drag.sqlite3')
    def no_get(*a, **k):
        raise AssertionError('An uncertain retry must not resolve a newer surface')
    monkeypatch.setattr(client, '_get', no_get)
    second = client.act_transaction(4, operation='drag', drag_target=5, action_nonce='same')
    assert second['transaction_state'] == 'acceptance_unknown'
    assert len(posts) == 4 and all(body == frozen for body in posts)
    for source, target in [(4, 6), (6, 5)]:
        assert client.act_transaction(source, operation='drag', drag_target=target,
                                      action_nonce='same')['reason'] == 'nonce_payload_mismatch'
    assert len(posts) == 4


@pytest.mark.parametrize('endpoint', [3, 4])
def test_endpoint_role_metadata_is_part_of_frozen_binding(monkeypatch, endpoint):
    client, state, posts = wire(monkeypatch)
    source, target = state['game_state']['interactions'][3:]
    old_source, old_target = interaction_fingerprint(source), interaction_fingerprint(target)
    state['game_state']['interactions'][endpoint]['operations'].append(
        'drop_target' if endpoint == 3 else 'drag_source')
    assert len((old_source if endpoint == 3 else old_target)['operations']) == 1
    result = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
        expected_interaction=old_source, expected_target_interaction=old_target)
    assert result['reason'] == 'stale_numbered_surface' and not posts


def test_acknowledged_partial_drag_retry_is_lookup_only(monkeypatch):
    client, _, posts = wire(monkeypatch)
    client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='once')
    partial = dict(action_nonce='once', transaction_state='failed', outcome='cancelled',
                   execution_applied=True, release_delivered=False, final_position=[12, 3])
    monkeypatch.setattr(client, 'action_transaction', lambda *a, **k: partial)
    answer = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='once')
    # A per-nonce lookup is definitive replay evidence. Its native outcome
    # remains intact and is not replaced by a local retry's uncertainty.
    assert answer == dict(partial, deduplicated=True) and len(posts) == 1
    assert 'deduplicated' not in partial


@pytest.mark.parametrize('fail', [False, True])
@pytest.mark.parametrize('field,endpoint', [('expected_interaction', 3), ('expected_target_interaction', 4)])
def test_retry_rejects_changed_supplied_evidence_even_with_same_ids(monkeypatch, fail, field, endpoint):
    client, state, posts = wire(monkeypatch, fail=fail)
    client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='once')
    count = len(posts)
    changed = interaction_fingerprint(state['game_state']['interactions'][endpoint])
    changed['binding_revision'] += 1
    monkeypatch.setattr(client, 'action_transaction', lambda *a, **k: pytest.fail('Mismatched evidence must not look up a different request'))
    answer = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
        action_nonce='once', **{field: changed})
    assert answer['reason'] == 'nonce_payload_mismatch' and len(posts) == count


def test_compact_history_has_no_lifetime_gesture_limit_or_old_nonce_replay(monkeypatch, tmp_path):
    client, state, posts = wire(monkeypatch)
    client._drag_commands = DragHistory(tmp_path/'drag.sqlite3')
    # Complete gestures need not keep their full binding/decision payload.
    for index in range(270):
        answer = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
                                        action_nonce='drag-%d' % index)
        assert answer['transaction_state'] == 'accepted'
    assert len(posts) == 270
    first = client._drag_commands['drag-0']
    assert set(first) == {'args'}
    assert 'expected_interaction' not in first['args'] and 'decision' not in first['args']
    assert len(first['args']['expected_interaction_sha256']) == 64
    # Persisted compact ownership survives a CLI restart and even a missing
    # server tombstone: that miss must not reinterpret or reapply the gesture.
    client._drag_commands = DragHistory(tmp_path/'drag.sqlite3')
    monkeypatch.setattr(client, 'action_transaction', lambda *a, **k: None)
    monkeypatch.setattr(client, '_get', lambda *a, **k: pytest.fail('No new surface for a spent nonce'))
    answer = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='drag-0')
    assert answer['reason'] == 'outcome_unconfirmed' and answer['retry_safe'] is False
    assert len(posts) == 270


def test_handler_compact_nonce_retry_looks_up_original_pair(monkeypatch):
    client, _, posts = wire(monkeypatch)
    client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
                           drag_selectors=('4', '5'), action_nonce='same')
    terminal = dict(operation='drag', action_nonce='same', transaction_state='failed',
                    outcome='cancelled', execution_applied=True, release_delivered=False)
    monkeypatch.setattr(client, 'action_transaction', lambda *a, **k: terminal)
    monkeypatch.setattr(_act_handlers, 'handle_state', lambda *a, **k: pytest.fail('No new surface for compact retry'))
    result = handle_tool(HandlerContext(client=client), 'drag',
                         dict(source='4', target='5', action_nonce='same', wait=False))
    assert result['outcome'] == 'cancelled' and result['execution_applied'] is True
    assert len(posts) == 1


def test_handler_uncertain_retry_uses_cached_pair_without_state_reads(monkeypatch):
    client, _, posts = wire(monkeypatch, fail=True)
    client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
                           drag_selectors=('4', '5'), action_nonce='same')
    ctx = HandlerContext(client=client)
    monkeypatch.setattr(_act_handlers, 'handle_state', lambda *a, **k: pytest.fail('No retry re-resolution'))
    result = handle_tool(ctx, 'drag', dict(source='4', target='5', action_nonce='same', wait=False))
    assert result['transaction_state'] == 'acceptance_unknown'
    assert len(posts) == 4 and all(body == posts[0] for body in posts)


@pytest.mark.parametrize('endpoint', [3, 4])
def test_wait_404_never_resends_if_either_endpoint_changed(monkeypatch, endpoint):
    client, state, posts = wire(monkeypatch, fail=True)
    client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='same')
    changed = copy.deepcopy(state)
    changed['game_state']['interactions'][endpoint]['binding_revision'] = 'replacement'
    monkeypatch.setattr(client, 'state', lambda **kwargs: changed)
    monkeypatch.setattr(client, '_get', lambda *a, **k: (404, {}))
    result = client._wait_action_transaction('same', timeout=1)
    assert result.transaction['reason'] == 'outcome_unconfirmed'
    assert len(posts) == 2


def test_proven_admission_busy_retries_exact_pair_not_lookup_only(monkeypatch):
    client, state, posts = wire(monkeypatch)
    def post(path, body, **kwargs):
        posts.append(copy.deepcopy(body))
        if len(posts) <= 4:
            return 503, {'error': 'reservation_busy', 'retryable': True, 'outcome': 'not_applied'}
        return 200, dict(ok=True, action_nonce=body['nonce'], action_id=1, transaction_state='accepted')
    monkeypatch.setattr(client, '_post', post)
    result = client.act_transaction(4, operation='drag', drag_target=5, action_nonce='same')
    assert result['reason'] == 'reservation_busy' and result['retry_safe'] is True
    assert not result['mutation_may_have_applied']
    monkeypatch.setattr(client, '_get', lambda *a, **k: pytest.fail('Busy retry must preserve its pair'))
    result = client.act_transaction(4, operation='drag', drag_target=5, action_nonce='same')
    assert result['transaction_state'] == 'rejected' and not result['mutation_may_have_applied']
    assert 'same' not in client._uncertain_act_commands
    result = client.act_transaction(4, operation='drag', drag_target=5, action_nonce='same')
    assert result['transaction_state'] == 'accepted'
    assert len(posts) == 5 and all(body == posts[0] for body in posts)


def test_terminal_partial_cancel_drains_its_own_output(monkeypatch):
    import time
    ctx = context()
    ctx.client._active_action_nonces = ['same']
    partial = dict(action_nonce='same', operation='drag', transaction_state='failed',
                   outcome='cancelled', execution_applied=True, release_delivered=False,
                   final_position=[12, 3], retry_safe=False)
    seen = []
    def wait(context, params):
        seen.append(params['action_nonce'])
        return dict(text='The gem moved partway.', _data={'transaction': partial})
    monkeypatch.setattr(_act_handlers, 'handle_wait', wait)
    call = handlers._ActCall(params={}, target='drag:gem', operation='drag',
                             act_deadline=time.monotonic() + 1, do_wait=True)
    result = handlers._settle_drag_after_submission(ctx, call, dict(partial))
    assert seen == ['same']
    assert result['text'] == 'The gem moved partway.'
    assert result['execution_applied'] is True and result['release_delivered'] is False
    assert result['success'] is False and result['retry_safe'] is False
    assert 'click_executed' not in result


def test_fast_drag_probe_keeps_settlement_proof_and_failure_reason(monkeypatch):
    ctx = context()
    transaction = dict(operation='drag', action_nonce='same', transaction_state='settled',
                       settled_by='drag_render_completed', gesture_completed=True, release_delivered=True,
                       events=[{'type': 'dialogue', 'text': 'Do not consume through a probe'}])
    monkeypatch.setattr(ctx.client, 'action_transaction', lambda *a, **k: transaction)
    result = handlers._probe_act_resolution(ctx, {'action_nonce': 'same', 'transaction_state': 'accepted'})
    assert result['settled_by'] == 'drag_render_completed'
    assert 'events' not in result['transaction']
    transaction.update(transaction_state='failed', reason='player_takeover', release_delivered=False,
                       execution_applied=True)
    result = handlers._probe_act_resolution(ctx, {'action_nonce': 'same'})
    assert result['reason'] == 'player_takeover' and result['execution_applied'] is True
    assert result['release_delivered'] is False and 'click_executed' not in result


@pytest.mark.parametrize('release,completed', [(False, False), (False, True), (True, False)])
def test_settled_record_without_native_completion_is_not_success(release, completed):
    ctx = context()
    call = handlers._ActCall(params={}, target='drag:gem', operation='drag', act_deadline=0, do_wait=False)
    answer = handlers._settle_drag_after_submission(ctx, call, dict(transaction_state='settled',
        release_delivered=release, gesture_completed=completed, execution_applied=True))
    assert answer['success'] is False and answer['retry_safe'] is False
    assert 'click_executed' not in answer


def test_cli_mcp_surface_and_deadline(monkeypatch):
    from test_mcp_capabilities import _capture_tool_arguments
    args = cli.build_parser().parse_args(['drag', '4', '--to', '5', '--no-wait', '--action-nonce', 'once'])
    assert (args.source, args.to, args.wait, args.action_nonce) == ('4', '5', False, 'once')
    tool = next(row for row in mcp._TOOLS if row['name'] == 'drag')
    assert tool['parameters']['required'] == ['source', 'target']
    assert not {'x', 'y', 'duration', 'path'} & set(tool['parameters']['properties'])
    parameters = _capture_tool_arguments(monkeypatch, mcp, 'drag', {'source': '4', 'target': '5'})
    assert parameters['_result_deadline'] == parameters['_transport_deadline']
    assert parameters['_mcp_call_id']


def test_cli_partial_cancel_preserves_pair_effects_and_failure_exit(monkeypatch):
    args = cli.build_parser().parse_args(['drag', '4', '--to', '5', '--no-wait'])
    submitted, output = [], []
    session = object()
    monkeypatch.setattr(cli, '_make_session', lambda *a: session)
    monkeypatch.setattr(cli, '_cli_context', lambda *a: object())
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    def dispatch(ctx, name, params):
        submitted.append((name, params))
        return dict(operation='drag', transaction_state='failed', success=False,
                    reason='player_takeover', execution_applied=True, release_delivered=False)
    monkeypatch.setattr(cli, 'handle_tool', dispatch)
    monkeypatch.setattr(cli, '_output', lambda *a, **k: output.append((a, k)))
    assert cli.cmd_drag(args, None) == 1
    assert submitted[0][0] == 'drag'
    assert (submitted[0][1]['source'], submitted[0][1]['target']) == ('4', '5')
    assert 'input started' in output[0][0][1]
    assert output[0][0][2]['execution_applied'] is True
    assert output[0][0][2]['release_delivered'] is False


def test_drag_owns_public_presentation_lane():
    from vnflight.presentation_lane import _PRESENTATION_RESULT_TOOLS, _OVERLAY_PRESENTATION_RESULT_TOOLS
    assert 'drag' in _PRESENTATION_RESULT_TOOLS
    assert 'drag' in _OVERLAY_PRESENTATION_RESULT_TOOLS


def test_partial_receipt_text_never_says_nothing_happened():
    text = handlers.render_tool_result_text(dict(operation='drag', execution_applied=True,
        release_delivered=False, drag_phase='cancelled', readback_status='observed',
        final_position=[12, 3], coordinate_space='draggroup_local'))
    assert 'input started' in text and 'do not repeat' in text
    assert 'nothing was moved' not in text and 'gesture completed' not in text


@pytest.mark.parametrize('status', ['truncated', 'unavailable'])
def test_callback_observation_limits_are_visible(status):
    text = handlers.render_tool_result_text(dict(operation='drag', callback_observations=[],
                                                callback_observation_status=status))
    assert 'callback observations: ' + status in text


def test_prepared_without_effect_is_pending_not_refused():
    text = handlers.render_tool_result_text(dict(operation='drag', transaction_state='accepted',
        drag_phase='prepared', execution_applied=False, input_started=False))
    assert 'still pending' in text and 'refused' not in text and 'nothing was moved' not in text


@pytest.mark.parametrize('applied', [None, False, True])
def test_terminal_unconfirmed_drag_never_manufactures_click_or_effect(applied):
    transaction = dict(operation='drag', observation_unconfirmed=True, release_delivered=False)
    if applied is not None:
        transaction['execution_applied'] = applied
    result = dict(transaction_state='failed', transaction=transaction)
    handlers._normalize_terminal_act_result(result)
    assert 'click_executed' not in result
    assert result.get('execution_applied') is applied
    assert result['release_delivered'] is False and result['retry_safe'] is False


@pytest.mark.parametrize('operation', ['drag', 'adjust'])
@pytest.mark.parametrize('successor_screen', [False, True])
def test_persisted_native_input_wait_returns_terminal_receipt_once(
        monkeypatch, tmp_path, operation, successor_screen):
    """Real client/handler + disk continuation; only bridge HTTP is simulated."""
    nonce = 'owned-' + operation
    receipt = dict(action_nonce=nonce, action_id=1, reset_generation=1,
                   operation=operation, transaction_state='accepted', pending=True,
                   execution_pending=True, success=True, retry_safe=False)
    state = dict(instance_id='owned-instance', reset_generation=1, events=[],
                 pending_request=None, screen=None, game_state=None)
    calls = []
    args = SimpleNamespace()

    def fresh_client():
        client = BridgeClient()
        def get(path, **kwargs):
            calls.append((path, kwargs.get('params')))
            if path == '/transaction':
                assert kwargs['params']['action_nonce'] == nonce
                return 200, {'transaction': copy.deepcopy(receipt)}
            assert path in ('/state', '/game_state', '/screen', '/transcript', '/status'), path
            return 200, copy.deepcopy(state)
        monkeypatch.setattr(client, '_get', get)
        monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Wait must not resubmit input'))
        monkeypatch.setattr(cli, '_select_cli_session', lambda *a: client)
        return client

    first = fresh_client()
    first.instance_id = state['instance_id']
    first._instance_reset_generation = 1
    first._track_action_nonce(nonce, 1)
    cli._save_session(first, args, cli.ClientState(str(tmp_path)))

    # First new invocation returns pending, retaining ownership on disk.
    pending_client = fresh_client()
    disk = cli.ClientState(str(tmp_path))
    assert cli._make_session(args, disk) is pending_client
    assert pending_client._active_action_nonces == [nonce]
    pending = handlers.handle_wait(cli._cli_context(pending_client), {'timeout': .02})
    assert pending['transaction']['action_nonce'] == nonce
    assert pending['transaction_state'] == 'accepted'
    cli._save_session(pending_client, args, disk)

    receipt.update(transaction_state='settled', pending=False, execution_pending=False,
                   execution_applied=True, readback_status='observed')
    if operation == 'drag':
        receipt.update(drag_phase='completed', gesture_completed=True, release_delivered=True,
                       settled_by='drag_render_completed', final_position=[500, 100],
                       coordinate_space='draggroup_local')
    else:
        receipt.update(requested_value=60, applied_value=60, observed_value=60)
    if successor_screen:
        receipt['settled_screen'] = {'buttons': [{'label': 'Done', 'screen': 'owned'}]}

    # The next invocation observes native completion without an explicit nonce.
    completed_client = fresh_client()
    disk = cli.ClientState(str(tmp_path))
    cli._make_session(args, disk)
    completed = handlers.handle_wait(cli._cli_context(completed_client), {'timeout': .2})
    assert completed['transaction']['action_nonce'] == nonce
    assert completed['transaction_state'] == 'settled'
    assert completed['readback_status'] == 'observed'
    assert completed['operation'] == operation
    assert completed_client._active_action_nonces == []
    cli._save_session(completed_client, args, disk)
    saved = cli.ClientState(str(tmp_path)).data[completed_client.bridge_url + completed_client.slot_prefix]
    assert saved['active_actions'] == []
    assert any(path == '/transaction' for path, _ in calls)


@pytest.mark.parametrize('operation', ['drag', 'adjust', 'act'])
def test_plain_wait_still_hides_unowned_settled_input_receipt(operation):
    from test_handlers import MockWaitResult
    client = MockClient()
    client._wait_result = MockWaitResult(events=[], transaction=dict(
        action_nonce='earlier-action', action_id=1, operation=operation,
        transaction_state='settled', pending=False))
    answer = handlers.handle_wait(HandlerContext(client=client), {'timeout': 0})
    assert 'transaction' not in answer and 'transaction_state' not in answer

@pytest.mark.parametrize('label', ['Gem\nBlue', 'Gem\x1b[31mBlue'])
@pytest.mark.parametrize('raw_json', [False, True])
def test_drag_accepts_exact_displayed_escaped_label(label, raw_json):
    from vnflight.render_text import render_game_label
    ctx = context()
    ctx.client._state['game_state']['interactions'][3]['display_label'] = label
    ctx.client._state['game_state']['screen_buttons'][3]['label'] = label
    handle_tool(ctx, 'state', {'format': 'json' if raw_json else 'text'})
    result = handle_tool(ctx, 'drag', {'source': label if raw_json else render_game_label(label), 'target': 'Socket', 'wait': False})
    assert result.get('success'), result
    assert ctx.client.drag_submission['target'] == 'drag:gem'


def test_drag_retry_with_a_different_by_mode_is_refused(monkeypatch):
    """A drag nonce is bound to its selector mode: "4" by number is not "4" by label."""
    client, _, posts = wire(monkeypatch, fail=True)
    client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket',
                           drag_selectors=('4', '5'), drag_mode='number', action_nonce='same')
    ctx = HandlerContext(client=client)
    sent = len(posts)
    result = handle_tool(ctx, 'drag', dict(source='4', target='5', by='label', action_nonce='same', wait=False))
    assert result['reason'] == 'nonce_payload_mismatch' and len(posts) == sent


def test_applied_drag_without_waiting_is_still_pending():
    from vnflight.action_outcome import action_verdict
    from vnflight.act_settle import drag_receipt_completed
    ctx = context()
    call = handlers._ActCall(params={}, target='drag:gem', operation='drag', act_deadline=0, do_wait=False)
    receipt = dict(ok=True, success=True, operation='drag', resolved_as='input', action_nonce='owned-drag',
                   transaction_state='applied', execution_applied=True, release_delivered=True,
                   gesture_completed=True)
    answer = handlers._settle_drag_after_submission(ctx, call, dict(receipt))
    # The release arrived, but the drag's completion check (its render) has not.
    assert not drag_receipt_completed(answer)
    assert action_verdict(answer).kind == 'pending'



def test_a_wait_on_an_applied_drag_transaction_is_still_pending():
    from vnflight.action_outcome import action_verdict
    waited = dict(ok=True, success=True, action_nonce='owned-drag', transaction_state='applied',
                  transaction=dict(action_nonce='owned-drag', operation='drag', transaction_state='applied',
                                   execution_applied=True, release_delivered=True, gesture_completed=True))
    assert action_verdict(waited).kind == 'pending'


def test_drag_without_waiting_names_the_wait_that_observes_it():
    ctx = context()
    call = handlers._ActCall(params={}, target='drag:gem', operation='drag', act_deadline=0, do_wait=False)
    answer = handlers._settle_drag_after_submission(ctx, call, dict(
        ok=True, success=True, operation='drag', action_nonce='owned-drag', transaction_state='applied',
        execution_applied=True, release_delivered=True, gesture_completed=True))
    assert 'owned-drag' in answer['warning'] and 'wait' in answer['warning']
    assert not answer.get('observation_unconfirmed')
