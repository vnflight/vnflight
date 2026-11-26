"""Rows the reader sees in story order fence a later decision on every path.

Through the real bridge: a stat change, a notice or a line queued ahead of a
new menu keeps that menu from being presented, bound or acted on (by number,
by a label shared with the earlier menu, or after a state read) until wait
delivers the rows. Each refusal says to call wait.
"""

from unittest.mock import patch

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim  # noqa: F401
from vnflight import handlers
from vnflight.client import preserve_prefetched_events

ROWS = {
    "stats": dict(type="stats_update", changed={"gold": 15}, previous={"gold": 10}, stats={"gold": 15}),
    "notice": dict(type="notification", text="Bell sounds."),
    "line": dict(type="narration", text="A stranger blocks the gate."),
}


def _withheld_menu(bridge, kind, name):
    client = provision(bridge, name)
    game = bridge.slots.get(client.credential.binding.slot_id)
    ctx = handlers.HandlerContext(client, output_format="json")
    assert shim(client, "POST", "request", dict(type="choice_request", id="first", choices=["Go", "Leave"]))[0] == 200
    handlers.handle_tool(ctx, "state", {})
    assert client.presented_decision
    assert shim(client, "POST", "event", ROWS[kind])[0] == 200
    assert shim(client, "POST", "request",
                dict(type="choice_request", id="second", choices=["Open gate", "Leave"]))[0] == 200
    # The act's settle polled past the row without showing it.
    events = client.poll(timeout=0.5)
    preserve_prefetched_events(client, [e for e in events if e.get("type") != "choice_request"])
    live = handlers.handle_state(ctx, {"brief": False})
    assert not live.get("pending")  # state already holds the menu back

    def act(c, a):
        return dict(live, ok=True, transaction_state="applied", execution_applied=True)
    with patch.dict(handlers._HANDLERS, act=act):
        reply = handlers.handle_tool(ctx, "act", {"target": "Go"})
    assert not reply.get("pending")
    return client, game, ctx


@pytest.mark.parametrize("kind", sorted(ROWS))
@pytest.mark.parametrize("route", ["number", "previous_label", "state_then_number", "unpolled_number",
                                   "new_label", "unpolled_new_label", "new_label_after_withhold",
                                   "unshown_label_after_withhold"])
def test_a_withheld_menu_cannot_be_acted_on_before_wait(bridge, kind, route):
    if route.startswith("unpolled"):
        # The rows are still only on the bridge; nothing was polled past.
        client = provision(bridge, "q-%s-%s" % (kind, route))
        game = bridge.slots.get(client.credential.binding.slot_id)
        ctx = handlers.HandlerContext(client, output_format="json")
        assert shim(client, "POST", "request", dict(type="choice_request", id="first", choices=["Go", "Stay"]))[0] == 200
        handlers.handle_tool(ctx, "state", {})
        assert shim(client, "POST", "event", ROWS[kind])[0] == 200
        assert shim(client, "POST", "request",
                    dict(type="choice_request", id="second", choices=["Open gate", "Leave"]))[0] == 200
    else:
        client, game, ctx = _withheld_menu(bridge, kind, "q-%s-%s" % (kind, route))
    if route.endswith("_after_withhold"):
        # An act reply that withheld its successor leaves nothing presented.
        client.presented_decision = None
    if route == "state_then_number":
        state = handlers.handle_tool(ctx, "state", {})
        assert not state.get("pending") and [e["type"] for e in client._prefetched_events]
    # "Open gate" is only on the withheld menu; "Leave" is on both menus.
    target = {"previous_label": "Leave", "new_label": "Open gate",
              "unpolled_new_label": "Open gate", "new_label_after_withhold": "Open gate",
              # A choice the reader expects once the unread lines play out.
              "unshown_label_after_withhold": "Gamma"}.get(route, "1")
    result = handlers.handle_tool(ctx, "act", dict(target=target, wait=False))
    assert result.get("reason") == "unread_story" and "wait" in result["error"]
    assert game.consume_command() is None


@pytest.mark.parametrize("kind", sorted(ROWS))
def test_wait_delivers_the_rows_and_then_the_menu_can_be_chosen(bridge, kind):
    client, game, ctx = _withheld_menu(bridge, kind, "w-%s" % kind)
    waited = handlers.handle_tool(ctx, "wait", {"timeout": 0.5})
    assert waited.get("pending")
    assert handlers.handle_tool(ctx, "act", dict(target="1", wait=False)).get("ok") is not False
    assert (game.consume_command() or {}).get("name") == "act"
