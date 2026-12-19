import json

from test_cli_slot_concurrency import slots
from test_handlers import _scraped_button_state
from test_tree_sections import chooser
from vnflight.bridge import GameState
from vnflight.lib import ClientState


def test_separate_cli_invocations_keep_the_read_and_preference(slots, monkeypatch):
    original = GameState.get_state

    def fixture_state(game, *args, **kwargs):
        state = original(game, *args, **kwargs)
        state.pop("pending_request", None)
        state.update(_scraped_button_state(chooser(list_collapse="closed")))
        state["transcript"] = []
        return state

    monkeypatch.setattr(GameState, "get_state", fixture_state)
    slots.release.set()
    opened = json.loads(slots.finish(slots.start(1, "sections", "open", "LIST")))
    assert [row["number"] for row in opened["controls"]] == [1, 2]
    data = json.loads(slots.finish(slots.start(1, "sections", "show", "LIST")))
    assert data["buttons"]["demo_list"] == ["Alpha", "Beta"] and "action_outcome" not in data
    closed = slots.finish(slots.start(1, "sections", "close", "LIST"))
    assert "fold" in closed
    assert json.loads(slots.finish(slots.start(1, "sections", "show", "LIST")))["buttons"] == data["buttons"]
    assert any(prefs.get("list") is False
               for record in ClientState(str(slots.directory)).data.values()
               for prefs in record.get("section_view", {}).get("open", {}).values())
    assert not slots.posts
