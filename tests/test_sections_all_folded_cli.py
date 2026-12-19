import json

from test_cli_slot_concurrency import slots
from test_handlers import _scraped_button_state
from vnflight.bridge import GameState


def test_cli_all_folded_replaces_last_shown_numbers(slots, monkeypatch):
    original = GameState.get_state
    def fixture(game, *args, **kw):
        raw = original(game, *args, **kw)
        raw.pop("pending_request", None)
        raw.update(_scraped_button_state({"status":"running","game_state":{
            "screen_buttons":[dict(label="Copper lever", screen="panel", id="lever",
                                   _category="lever_bank", actions=["SetField"])],
            "button_categories":{"lever_bank":{"header":"LEVERS", "collapse":"closed"}}}}))
        raw["transcript"] = []
        return raw
    monkeypatch.setattr(GameState, "get_state", fixture)
    slots.release.set()
    read = json.loads(slots.finish(slots.start(1,"sections","show","LEVERS")))
    assert read["controls"][0]["number"] == 1
    page = json.loads(slots.finish(slots.start(1,"state")))
    assert page["closed_sections"][0]["section"] == "LEVERS" and not page.get("controls")
    child = slots.start(1,"act","1","--no-wait")
    stdout, stderr = child.communicate(timeout=30)
    assert not slots.posts, (len(slots.posts), child.returncode, stdout[:400])
    assert child.returncode == 1 and json.loads(stdout).get("reason") == "section_closed"
