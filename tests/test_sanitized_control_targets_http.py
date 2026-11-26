"""Displayed safe labels retain the original HTTP command's control identity."""
import copy

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge
from vnflight import handlers
from vnflight.render_text import render_game_label
from vnflight.target_matching import match_control_label


LABELS = [
    "Open \x1b[31mvault", "Open \x1b]0;window title\x07vault",
    "Open \x00vault", "Open\t vault", "Open\u2028vault",
]


@pytest.mark.parametrize("raw_label", LABELS)
def test_visible_label_beats_another_controls_prefix_without_changing_wire_identity(bridge, raw_label):
    assert render_game_label(raw_label) == "Open vault"
    client = provision(bridge, "owned-sanitized-label")
    game = bridge.slots.get(client.credential.binding.slot_id)
    rows = [dict(id="exact-vault", display_label=raw_label, label=raw_label,
                 source="button", type="shop", enabled=True),
            dict(id="north-vault", display_label="Open vault north", label="Open vault north",
                 source="button", type="shop", enabled=True)]
    original = copy.deepcopy(rows)
    game.push_event(dict(type="context", context="in_game"))
    game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows))
    ctx = handlers.HandlerContext(client)
    shown = handlers.handle_tool(ctx, "state", {})
    assert "1: Open vault" in handlers.render_tool_result_text(shown)
    result = handlers.handle_tool(ctx, "act", dict(target="Open vault", wait=False, timeout=5))
    assert result.get("ok"), result
    command = game.consume_command()
    assert command["args"]["id"] == "exact-vault"
    assert command["args"]["expected_interaction"]["display_label"] == raw_label
    assert rows == original
    assert game.consume_command() is None


def test_collapsed_display_labels_are_ambiguous_and_ids_remain_exact(bridge):
    client = provision(bridge, "owned-collapsed-labels")
    game = bridge.slots.get(client.credential.binding.slot_id)
    rows = [dict(id="first", source="button", type="shop", enabled=True,
                 display_label="Open \x1b[31mvault", label="Open \x1b[31mvault"),
            dict(id="second", source="button", type="shop", enabled=True,
                 display_label="Open vault", label="Open vault")]
    game.push_event(dict(type="context", context="in_game"))
    game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows))
    ctx = handlers.HandlerContext(client)
    shown = handlers.handle_tool(ctx, "state", {})
    assert handlers.render_tool_result_text(shown).count("Open vault") == 2
    refused = handlers.handle_tool(ctx, "act", dict(target="Open vault", wait=False))
    assert "matches more than one thing" in refused["error"]
    assert game.consume_command() is None
    accepted = handlers.handle_tool(ctx, "act", dict(target="second", wait=False))
    assert accepted.get("ok"), accepted
    assert game.consume_command()["args"]["id"] == "second"


def test_sanitized_author_aliases_keep_ambiguity_and_raw_id_priority():
    rows = [dict(id="first", display_label="First", description="Open \x1b[31mvault"),
            dict(id="second", display_label="Second", description="Open vault")]
    found, tied, exact = match_control_label("Open vault", rows)
    assert found is None and tied == rows and exact
    rows[1]["id"] = "Open vault"
    found, tied, exact = match_control_label("Open vault", rows)
    assert found is rows[1] and tied is None and exact
