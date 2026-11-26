"""Rule A audit: "rows poll() drops (restored_snapshot) are never delivered and never
count". _undelivered_story_count (handlers.py:10211-10235) excludes them;
_decision_prefix_delivered (handlers.py:2261-2295), the act/state withholding predicate,
counts them as unread. The shim marks the re-said line after ANY load as restored_snapshot
(vnflight.rpy:17339-17349), including a player's load from the in-game Load screen
(_vnf_new_restore without a command). Real GameState, real BridgeClient.poll."""
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight import handlers as h


def test_restored_row_counts_only_for_withholding():
    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.push_event({"type": "dialogue", "character": "Ann", "text": "Before the save."})
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, **kwargs):
        if path == "/screen":
            return 200, gs.get_screen_response()
        return 200, gs.get_state(since=int((kwargs.get("params") or {}).get("since", 0)))
    client._get = get
    first = client.poll(timeout=0.2)
    print(); print("first poll:", [(e.get("type"), e.get("text")) for e in first], "held:", list(getattr(client, "_prefetched_events", ())))
    print()
    print("cursor after first poll:", client.cursor)
    # The player loads a save from the in-game Load screen: the restored line
    # is re-said (marked restored_snapshot), then the saved menu reappears.
    gs.push_event({"type": "dialogue", "character": "Ann", "text": "Which way?", "restored_snapshot": True})
    gs.set_pending_request({"type": "choice_request", "id": "m1", "choices": ["Left", "Right"]})
    ctx = h.HandlerContext(client)
    raw = gs.get_state()
    # Rule A: rows poll() drops are never delivered and never withhold.
    assert h._decision_prefix_delivered(ctx, raw) is True
    assert h._undelivered_story_count(ctx) == 0
    data = {"pending": {"type": "choice"}}
    h._withhold_unread_decision(ctx, raw, data)
    print("state/act data after withholding:", data)
    events = client.poll(timeout=0.2)
    print("what wait()'s poll delivers:", [(e.get("type"), e.get("text")) for e in events])
    print("cursor after poll:", client.cursor, "| prefix delivered now:",
          h._decision_prefix_delivered(ctx, gs.get_state()))
