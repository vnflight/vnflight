"""Incomplete foreign button data must not borrow a duplicate's identity."""
import pytest

from vnflight import handlers
from vnflight.format import build_state_data
from test_handlers import MockClient


@pytest.mark.parametrize("number", [1, 2])
def test_duplicate_buttons_do_not_borrow_the_last_matching_identity(number):
    client = MockClient()
    client._state = {"context": {"context": "in_game"}, "game_state": {
        "screen_buttons": [dict(label="Use", screen="panel", category="actions",
                                actions=["Function"]) for _ in range(2)],
        "interactions": [dict(id=identity, index=index, source="button", type="other",
                              display_label="Use", screen="panel")
                         for index, identity in [(1, "panel:Use"), (2, "panel:Use#2")]],
    }}
    data = build_state_data(client._state)
    assert all(not button.get("id") and "index" not in button for button in data["buttons"])
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, {})
    result = handlers.handle_act(ctx, {"target": str(number), "wait": False})
    if result["ok"]:
        # The canonical interaction list can independently provide a safe
        # numbered target; never invent it by taking the last matching label.
        identity = "panel:Use" if number == 1 else "panel:Use#2"
        assert [(name, value) for name, value in client.action_calls if name == "act"] == [("act", identity)]
    else:
        assert "unambiguous interaction identity" in result["error"]
        assert not [call for call in client.action_calls if call[0] == "act"]
