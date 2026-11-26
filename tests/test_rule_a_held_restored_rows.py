"""Regression. Rule A: rows poll() drops (restored_snapshot) are never delivered.
Reachable path: poll(ordinary_action_id=A) crosses a foreign action row; every
later row, including a restored_snapshot dialogue, goes to the held lane via
_hold_events (client.py:1757-1774) BEFORE the restored filter (client.py:1787).
The next poll serves the held lane with no restored filter (client.py:1665-1684).
handlers._undelivered_story_count drops the row (handlers.py:10230), but
_decision_prefix_delivered counts it (held list unfiltered, handlers.py:2281-2292).
Real BridgeClient + handlers; fake /state transport."""
from vnflight.client import BridgeClient
from vnflight import handlers as h

INST = "inst-1"


def test_restored_row_through_foreign_boundary():
    rows = [
        {"type": "dialogue", "character": "Ann", "text": "You chose left.", "_seq": 5, "action_id": 1},
        {"type": "command_result", "command": "load", "success": True, "_seq": 6, "action_id": 2},
        {"type": "game_resumed", "reason": "load", "_seq": 7, "action_id": 2},
        {"type": "dialogue", "character": "Ann", "text": "Which way?", "_seq": 8,
         "restored_snapshot": True},
    ]
    pending = {"type": "choice_request", "id": "m1", "choices": ["Left", "Right"], "_seq": 9}
    state = {"instance_id": INST, "reset_generation": 0, "event_counter": 9, "status": "waiting_for_input",
             "transcript_floor": 1, "pending_request": pending}

    client = BridgeClient("http://127.0.0.1:1")
    client.instance_id = INST
    client.cursor = 4

    def get(path, params=None, **kw):
        since = int((params or {}).get("since", 0))
        return 200, dict(state, transcript=[r for r in rows if r["_seq"] > since] + ([dict(pending)] if since < 9 else []))
    client._get = get
    first = client.poll(timeout=0, ordinary_action_id=1, one_shot=True)
    print()
    print("scoped poll delivered:", [(e["type"], e.get("text")) for e in first])
    print("held lane:", [(e["type"], e.get("text"), e.get("restored_snapshot")) for e in client._prefetched_events])
    ctx = h.HandlerContext(client)
    raw = dict(state, transcript=rows + [dict(pending)])
    client._get = lambda path, params=None, **kw: (200, dict(raw))
    print("undelivered story count (rewind warning):", h._undelivered_story_count(ctx))
    print("decision prefix delivered (state/act controls):", h._decision_prefix_delivered(ctx, raw))
    client._get = get
    second = client.poll(timeout=0, one_shot=True)
    print("next poll delivers:", [(e["type"], e.get("text"), e.get("restored_snapshot")) for e in second])
    assert not any(e.get("restored_snapshot") for e in client._prefetched_events)
    assert not any(e.get("restored_snapshot") for e in second)
