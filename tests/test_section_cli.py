import json

from test_cli_slot_concurrency import slots
from test_handlers import _scraped_button_state
from test_tree_sections import chooser
from vnflight.bridge import GameState


def test_cli_carries_only_shown_bindings(slots, monkeypatch):
    original = GameState.get_state
    revision = 1

    def fixture_state(game, *args, **kwargs):
        live = original(game, *args, **kwargs)
        live.pop("pending_request", None)
        page = _scraped_button_state(chooser(items=("Copper cup", "Chalk")))
        for row in page["game_state"]["interactions"]:
            if row.get("label") == "Copper cup":
                row["binding_revision"] = revision
        live.update(page)
        live["transcript"] = []
        return live

    monkeypatch.setattr(GameState, "get_state", fixture_state)
    slots.release.set()
    slots.finish(slots.start(1, "state"))
    revision = 2
    data = json.loads(slots.finish(slots.start(1, "sections", "show", "OTHER")))
    assert data["buttons"]["other"] == ["Done"]
    for target in ("1", "Copper"):
        refusal = json.loads(slots.finish(slots.start(1, "act", target, "--no-wait"), expected=1))
        assert refusal["reason"] == "section_changed"
    assert not slots.posts
