"""Reset gaps count only discarded transcript rows, not state/screen sequence numbers."""
import json

from vnflight.bridge import GameState
from vnflight.client import BridgeClient


def _client(box):
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, params=None, timeout=3.0, **kw):
        if path != "/state":
            return 404, None
        since = int((params or {}).get("since", 0))
        return 200, json.loads(json.dumps(box[0].get_state(since=since), default=str))
    client._get = get
    client._refresh_dynamic_slot = lambda: None
    return client


def _texts(events):
    return [e.get("text") for e in events if e.get("type") == "narration"]


def test_caught_up_client_sees_no_gap_after_reset():
    box = [GameState()]
    client = _client(box)
    box[0].push_event(dict(type="context", context="in_game"))
    box[0].push_event(dict(type="dialogue", who="A", what="hello"))
    client.poll(timeout=0.5, one_shot=True)
    for _ in range(5):  # sequence numbers that never enter the transcript
        box[0].push_event(dict(type="game_state", interactions=[], choices=[]))
        box[0].push_event(dict(type="screen_content", texts=["hello"]))
    client.poll(timeout=0.3, one_shot=True)
    box[0].reset()
    box[0].push_event(dict(type="context", context="main_menu"))
    events = client.poll(timeout=0.5, one_shot=True) + client.poll(timeout=0.5, one_shot=True)
    assert not any("transcript gap" in (text or "") for text in _texts(events))


def test_unread_row_discarded_by_reset_is_still_a_gap():
    box = [GameState()]
    client = _client(box)
    box[0].push_event(dict(type="context", context="in_game"))
    client.poll(timeout=0.5, one_shot=True)
    box[0].push_event(dict(type="dialogue", who="A", what="never read"))
    box[0].reset()
    box[0].push_event(dict(type="context", context="main_menu"))
    events = client.poll(timeout=0.5, one_shot=True) + client.poll(timeout=0.5, one_shot=True)
    assert any("transcript gap" in (text or "") for text in _texts(events))

