"""Snapshot tickets never copy the separately journalled event history."""
import json

import pytest

from vnflight.bridge import GameState


@pytest.mark.parametrize('method', ['_persist_transaction', '_persist_transaction_snapshot'])
@pytest.mark.parametrize('keyword', [False, True])
def test_snapshot_freezes_metadata_without_walking_event_tail(tmp_path, method, keyword):
    class EventTail(list):
        def __deepcopy__(self, memo):
            pytest.fail('snapshot copied separately journalled events')
    game = GameState()
    game._transaction_log_path = str(tmp_path / 'transactions.jsonl')
    events = EventTail([dict(type='narration', text='wide retained history') for _ in range(1601)])
    record = dict(action_nonce='one', action_id=1, reset_generation=0,
                  transaction_state='accepted', dispatched=False, revision=1,
                  events=events, evidence={'observed': ['before']})
    with game._durability.batch() as ticket:
        writer = getattr(game, method)
        assert writer(record=record) if keyword else writer(record)
        assert game._snapshot_tickets['one'] is ticket
        assert game._acceptance_tickets['one'] is ticket
        function, owner, args, kwargs, _, _ = ticket.operations.pop()
        captured = args[0] if args else kwargs['record']
        assert 'events' not in captured
        record['evidence']['observed'].append('after')
    # Execute the captured real writer after leaving the admission lock.
    assert function(owner, *args, **kwargs)
    rows = [json.loads(row) for row in (tmp_path / 'transactions.jsonl').read_text().splitlines()]
    stored = next(row['record'] for row in rows if row['journal_type'] == 'act_transaction')
    assert stored['evidence'] == {'observed': ['before']}
    assert 'events' not in stored and record['events'] is events
    game._durability.close()
