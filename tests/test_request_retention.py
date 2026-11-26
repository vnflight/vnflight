"""Old request identities do not retain full screen snapshots or input payloads."""
import json

import pytest

from vnflight.bridge import GameState


@pytest.mark.parametrize('resolve', [False, True])
def test_request_history_keeps_identity_without_wide_screen_payload(resolve):
    game = GameState()
    game._max_transcript = 16
    try:
        for index in range(120):
            request = dict(type='choice_request', id='r%d' % index,
                logical_request_id='l%d' % index, choices=['Next'],
                inventory=[dict(name='item-%d-%d' % (index, n), description='x' * 400)
                           for n in range(64)])
            game.set_pending_request(request)
            assert game.get_pending_request()['inventory'] == request['inventory']
            if resolve:
                game.push_event(dict(type='choice_resolved', request_id=request['id'],
                                     index=1, label='Next'))
            assert len(request['inventory']) == 64  # The transcript's row was not mutated.
        assert len(game.requests_by_id) == 120
        assert len(json.dumps(game.requests_by_id)) < 40000
        assert all('inventory' not in row['request'] and 'choices' not in row['request']
                   for row in game.requests_by_id.values())
        assert len(game.transcript) <= 16
    finally:
        game._close_log()


@pytest.mark.parametrize('identity_field', [
    'logical_request_id', 'reissue_root_request_id', 'reissued_from_request_id'])
def test_compact_alias_accepts_late_resolution_without_reopening(identity_field):
    game = GameState()
    old = dict(type='choice_request', id='old', choices=['Next'],
               **{identity_field: 'native'})
    game.set_pending_request(dict(old))
    game.set_pending_request(dict(type='choice_request', id='new',
                                  logical_request_id='native', choices=['Next']))
    game.push_event(dict(type='choice_resolved', request_id='old', label='Next'))
    assert game.pending_request is None
    count = game.event_counter
    game.set_pending_request(dict(type='choice_request', id='new', choices=['Next']))
    game.push_event(dict(type='choice_resolved', request_id='new', label='Next'))
    assert game.pending_request is None and game.event_counter == count


def test_compact_input_identity_preserves_mask_on_enrichment_and_receipt():
    game = GameState()
    game.set_pending_request(dict(type='input_request', id='secret', masked=True, prompt='PIN'))
    game.set_pending_request(dict(type='input_request', id='secret', prompt='PIN again'))
    assert game.pending_request['masked'] is True
    action = dict(type='input', request_id='secret', text='owned-secret', attempt_id='a' * 32,
                  instance_id=game.instance_id, reset_generation=game.reset_generation)
    assert game.submit_action(action)[0]
    delivery = game.consume_action('secret')
    assert 'owned-secret' not in json.dumps(game.requests_by_id)
    game.push_event(dict(type='input_resolved', request_id='secret',
                        input_nonce=delivery['input_nonce'], value='owned-secret', success=True))
    assert game.get_input_result('secret')['success']
    assert 'owned-secret' not in json.dumps(game.requests_by_id)


def test_restored_request_history_retains_only_identity():
    from test_load_readiness_bridge import begin, ready
    game = GameState()
    begin(game)
    game.push_event(ready())
    assert game.pending_request['choices'] == ['Continue', 'Wait']
    assert 'choices' not in game.requests_by_id['restored-menu']['request']
