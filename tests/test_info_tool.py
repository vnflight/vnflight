"""The info tool: read-only game information outside the current screen."""
import copy

import pytest

from test_handlers import MockClient
from vnflight import format as vnflight_format
from vnflight.handlers import HandlerContext, handle_tool
from test_input_retirement_http import bridge  # noqa: F401  (fixture)
from vnflight.result_json import friendly_json_result
from vnflight.tool_text import render_tool_text


STATS = {"_summary": "Day 3 | HP 3/4", "_inventory_label": "Inventory",
         "pc_hp": 3, "pc_hp_desc": "good - reasonably healthy", "coins": 12, "weather": "dry roads"}
INVENTORY = [{"name": "Rope", "type": "tool"}, {"name": "Rations", "quantity": 3},
             {"name": "Spent arrow", "quantity": 0}]


def game(stats=STATS, inventory=INVENTORY, info_blocks=None, **raw):
    state = {"stats": copy.deepcopy(stats), "inventory": copy.deepcopy(inventory)}
    if info_blocks is not None:
        state["info_blocks"] = copy.deepcopy(info_blocks)
    return dict({"status": "running", "game_state": state}, **raw)


def session(raw):
    client = MockClient()
    client.state = lambda **kwargs: copy.deepcopy(raw)
    return HandlerContext(client=client)


def info(ctx, **params):
    return handle_tool(ctx, "info", params)


def text(result):
    return render_tool_text("info", result)


LISTING = ("--- STATUS ---\nDay 3 | HP 3/4\n"
           "--- STATS ---\npc_hp: 3 (good - reasonably healthy)\ncoins: 12\nweather: dry roads\n"
           "--- INVENTORY (2) ---\n• Rope\n• Rations x3")


def test_listing_shows_every_built_in_block():
    out = info(session(game()))
    assert text(out) == LISTING
    # A read: no action verdict in the friendly result.
    assert "action_outcome" not in friendly_json_result("info", out)


@pytest.mark.parametrize("node,expected", [
    ("INVENTORY", "--- INVENTORY (2) ---\n• Rope\n• Rations x3"),
    ("  inventory ", "--- INVENTORY (2) ---\n• Rope\n• Rations x3"),
    ("Stats", "--- STATS ---\npc_hp: 3 (good - reasonably healthy)\ncoins: 12\nweather: dry roads"),
    ("status", "--- STATUS ---\nDay 3 | HP 3/4"),
])
def test_node_returns_one_block(node, expected):
    assert text(info(session(game()), node=node)) == expected


def test_a_labelled_inventory_is_named_only_as_its_header_reads():
    raw = game(stats=dict(STATS, _inventory_label="Evidence log"))
    assert "--- EVIDENCE LOG (2) ---" in text(info(session(raw)))
    assert text(info(session(raw), node="evidence log")).startswith("--- EVIDENCE LOG (2) ---")
    out = info(session(raw), node="INVENTORY")
    assert out["reason"] == "unknown_info_block"
    assert text(out) == 'No block named "INVENTORY". Blocks: "STATUS", "STATS", "EVIDENCE LOG".'


def test_a_renamed_built_in_block_is_named_only_by_its_header():
    raw = game(info_blocks={"STATS": {"header": "CHARACTER", "order": 0}})
    assert text(info(session(raw), node="Character")).startswith("--- CHARACTER ---")
    assert info(session(raw), node="STATS")["reason"] == "unknown_info_block"
    # No inventory data, no inventory block.
    assert "INVENTORY" not in text(info(session(game(inventory=[]))))


def test_unknown_node_refuses_naming_the_blocks():
    out = info(session(game()), node="Skills")
    assert out["reason"] == "unknown_info_block"
    assert text(out) == 'No block named "Skills". Blocks: "STATUS", "STATS", "INVENTORY".'
    assert friendly_json_result("info", out)["action_outcome"] == "refused"


def test_json_listing_and_node_shapes():
    listing = friendly_json_result("info", info(session(game()), format="json"))
    assert listing == {"blocks": [
        {"name": "STATUS", "text": "Day 3 | HP 3/4"},
        {"name": "STATS", "rows": [{"label": "pc_hp", "value": 3, "note": "good - reasonably healthy"},
                                   {"label": "coins", "value": 12},
                                   {"label": "weather", "value": "dry roads"}]},
        {"name": "INVENTORY", "rows": [{"label": "Rope", "type": "tool"},
                                       {"label": "Rations", "quantity": 3}]}]}
    node = friendly_json_result("info", info(session(game()), node="INVENTORY", format="json"))
    assert node == {"node": "INVENTORY", "rows": [{"label": "Rope", "type": "tool"},
                                                  {"label": "Rations", "quantity": 3}]}


def test_no_summary_no_status_block_and_nothing_to_show():
    out = text(info(session(game(stats={"hp": 2}, inventory=[]))))
    assert out == "--- STATS ---\nhp: 2"
    assert text(info(session(game(stats={}, inventory=[])))) == (
        "The game shows no information outside the current screen.")


@pytest.mark.parametrize("raw", [
    dict(game(), gameplay_seen=False),
    dict(game(), screen={"main_menu": True}, context={"context": "main_menu"}),
])
def test_title_screen_refuses(raw):
    out = info(session(raw))
    assert out["reason"] == "info_unavailable"
    assert "title screen" in text(out)


def test_ended_game_refuses():
    out = info(session(dict(game(), status="ended")))
    assert out["reason"] == "info_unavailable"


def test_unread_story_refuses():
    vnflight_format.set_text_interface("mcp")  # conftest restores the CLI wording
    raw = game(transcript=[{"type": "dialogue", "who": "Guard", "what": "Halt.", "_seq": 5}])
    ctx = session(raw)
    ctx.client.cursor = 2
    out = info(ctx)
    assert out["reason"] == "unread_story"
    assert text(out) == "Unread story comes first; call wait() to read it."
    ctx.client.cursor = 5
    assert text(info(ctx)) == LISTING


@pytest.mark.parametrize("held,navigation", [(True, False), (False, False), (True, True)])
def test_state_names_wait_for_a_late_line_with_no_control(held, navigation):
    """advance() would click past a line that arrived after the last reply."""
    vnflight_format.set_text_interface("mcp")
    raw = game(transcript=[{"type": "narration", "text": "A late line.", "_seq": 5}],
               screen={"texts": ["A late line."]}, context={"context": "in_game"})
    raw["game_state"]["playback_status"] = {
        "auto_advance_requested": False, "native_afm_enabled": False, "line_awaits_click": held}
    if navigation:  # A quick menu is nothing to decide.
        raw["game_state"]["interactions"] = [dict(
            category="navigation", type="nav", source="button", screen="quick_menu", index=1,
            action_names=["ShowMenu"], id="quick_menu:Settings", display_label="Settings")]
        # The shim lists the same button once more, without its category.
        raw["game_state"]["screen_buttons"] = [dict(
            id="quick_menu:Settings", label="Settings", screen="quick_menu", actions=["ShowMenu"])]
    ctx = session(raw)
    ctx.client.cursor = 2
    unread = render_tool_text("state", handle_tool(ctx, "state", {}))
    assert ("Call wait() to read it" in unread) is held, unread
    assert "call advance()" not in unread
    ctx.client.cursor = 5
    read = render_tool_text("state", handle_tool(ctx, "state", {}))
    assert "unread story" not in read
    assert ("call advance() to continue" in read) is held, read


@pytest.mark.parametrize("limit", ["retention", "read_size", "normal"])
def test_unread_story_a_read_no_longer_holds_refuses_without_a_menu(bridge, limit):  # noqa: F811
    """No menu is on screen; the line that changes the stats is unread but
    the state read does not hold it (a trimmed transcript, a capped read).
    The stats must wait for the stream to deliver it (or its gap notice)."""
    from credential_helpers import provision
    from test_input_retirement_http import shim
    peer = provision(bridge, "synthetic-game")
    server_state = bridge.slots.get(peer.credential.binding.slot_id)
    if limit == "retention":
        server_state._max_transcript = 2

    def event(**row):
        assert shim(peer, "POST", "event", row)[0] == 200
    event(type="context", context="in_game")
    event(type="narration", text="Already read.")
    peer.poll(timeout=0, one_shot=True)
    event(type="narration", text="The clock strikes midnight.")
    event(type="game_state", stats={"hour": 0})
    for i in range(5):
        event(type="command_result", command="inspect", nonce="fixture-%d" % i, success=True)
    if limit == "read_size":
        server_state._MAX_STATE_TRANSCRIPT_BYTES = 1
    raw = peer.state()
    if limit != "normal":
        assert peer.unread_transcript_gap(raw)[0], (raw["transcript_floor"], peer.cursor)
    result = handle_tool(HandlerContext(client=peer), "info", {"node": "STATS"})
    if limit == "read_size":
        remaining = peer.poll(timeout=0, one_shot=True)
        assert any(row.get("text") == "The clock strikes midnight." for row in remaining), remaining
    assert result.get("reason") == "unread_story", result


def test_info_records_nothing():
    ctx = session(game())
    client = ctx.client
    before = (copy.deepcopy(client.presented_decision), client.cursor, client.last_request_id,
              copy.deepcopy(client.last_actionable_snapshot), copy.deepcopy(getattr(client, "section_view", None)))
    info(ctx)
    info(ctx, node="STATS")
    info(ctx, node="nothing")
    after = (copy.deepcopy(client.presented_decision), client.cursor, client.last_request_id,
             copy.deepcopy(client.last_actionable_snapshot), copy.deepcopy(getattr(client, "section_view", None)))
    assert after == before


def test_unknown_argument_refuses():
    out = info(session(game()), brief=False)
    assert out["reason"] == "invalid_arguments"
    assert "info takes node" in text(out)


# ---------------------------------------------------------------------------
# CLI: `info [NODE]`; the game briefing is `briefing <game>`.
# ---------------------------------------------------------------------------
import json

from test_cli_slot_concurrency import slots  # noqa: F401  (fixture)
from vnflight.bridge import GameState
from vnflight.cli import build_parser


def test_cli_parses_info_and_briefing():
    parser = build_parser()
    assert parser.parse_args(["info"]).node is None
    assert parser.parse_args(["info", "STATS/Skills"]).node == "STATS/Skills"
    assert parser.parse_args(["briefing", "demo"]).game == "demo"


def test_cli_info_reads_one_block(slots, monkeypatch):  # noqa: F811
    original = GameState.get_state

    def fixture_state(game, *args, **kwargs):
        state = original(game, *args, **kwargs)
        state.pop("pending_request", None)
        state["game_state"] = dict(state.get("game_state") or {}, stats=dict(STATS), inventory=list(INVENTORY))
        state["transcript"] = []
        return state

    monkeypatch.setattr(GameState, "get_state", fixture_state)
    slots.release.set()
    node = json.loads(slots.finish(slots.start(1, "info", "inventory")))
    assert node == {"node": "INVENTORY", "rows": [{"label": "Rope", "type": "tool"},
                                                  {"label": "Rations", "quantity": 3}]}
    listing = json.loads(slots.finish(slots.start(1, "info")))
    assert [block["name"] for block in listing["blocks"]] == ["STATUS", "STATS", "INVENTORY"]
    assert not slots.posts


# ---------------------------------------------------------------------------
# state keeps the screen and one status line; information is info's.
# ---------------------------------------------------------------------------
def test_state_shows_the_status_line_but_no_stats_inventory_or_config():
    raw = game(config={"auto_advance": False})
    for params in ({}, {"brief": False}):
        out = handle_tool(session(raw), "state", params)
        shown = render_tool_text("state", out)
        assert "Day 3 | HP 3/4" in shown
        for hidden in ("Stats:", "Config:", "Rope", "pc_hp", "auto_advance"):
            assert hidden not in shown, hidden
    data = friendly_json_result("state", handle_tool(session(raw), "state", {"format": "json"}))
    assert data["status"] == "Day 3 | HP 3/4"
    assert not {"stats", "inventory", "config"} & set(data)


def test_state_shows_no_status_line_without_the_adapters_summary():
    raw = game(stats={"hp": 2, "coins": 5})
    shown = render_tool_text("state", handle_tool(session(raw), "state", {}))
    assert "hp" not in shown and "coins" not in shown and "items:" not in shown and "Rope" not in shown
    data = friendly_json_result("state", handle_tool(session(raw), "state", {"format": "json"}))
    assert "status" not in data


# ---------------------------------------------------------------------------
# Adapter blocks (_vnf_register_info_block): nesting, labels, fold defaults.
# ---------------------------------------------------------------------------
BLOCK_STATS = dict(STATS, _skill_a=5, _skill_b=0, _hidden=1)
BLOCKS = {
    "character": {"header": "Character", "parent": "STATS", "keys": ["pc_hp", "coins"],
                  "labels": {"pc_hp": "HP"}, "order": 0},
    "skills": {"header": "Skills", "parent": "STATS", "keys": ["_skill_a", "_skill_b"],
               "labels": {"_skill_a": "Archery", "_skill_b": "Botany"}, "collapse": "closed", "order": 1},
    "INVENTORY": {"header": "PACK", "order": 2},
}


def adapter_game(blocks=BLOCKS, stats=BLOCK_STATS):
    return game(stats=stats, info_blocks=blocks)


def test_registered_blocks_nest_label_and_fold():
    assert text(info(session(adapter_game()))) == (
        "--- STATUS ---\nDay 3 | HP 3/4\n"
        "--- STATS ---\nweather: dry roads\n"
        "--- STATS/Character ---\nHP: 3 (good - reasonably healthy)\ncoins: 12\n"
        "--- STATS/Skills (closed) ---\n2 entries\n"
        "--- PACK (2) ---\n\u2022 Rope\n\u2022 Rations x3")


@pytest.mark.parametrize("node", ["Skills", "stats/skills", "STATS / Skills", "skills"])
def test_a_child_is_named_by_its_path_or_bare_name_and_shown_in_full(node):
    assert text(info(session(adapter_game()), node=node)) == (
        "--- STATS/Skills ---\nArchery: 5\nBotany: 0")


def test_a_parent_node_shows_its_children_in_full():
    assert text(info(session(adapter_game()), node="STATS")) == (
        "--- STATS ---\nweather: dry roads\n"
        "--- STATS/Character ---\nHP: 3 (good - reasonably healthy)\ncoins: 12\n"
        "--- STATS/Skills ---\nArchery: 5\nBotany: 0")


def test_unknown_child_names_the_parents_blocks():
    out = info(session(adapter_game()), node="STATS/Mood")
    assert out["reason"] == "unknown_info_block"
    assert text(out) == 'No block named "STATS/Mood". STATS holds: "STATS/Character", "STATS/Skills".'


def test_a_shared_name_refuses_with_full_paths():
    blocks = dict(BLOCKS, notes_a={"header": "Notes", "parent": "STATS", "keys": ["day"], "order": 3},
                  notes_b={"header": "Notes", "parent": "INVENTORY", "keys": ["weather"], "order": 4})
    out = info(session(adapter_game(blocks, dict(BLOCK_STATS, day=3))), node="notes")
    assert out["reason"] == "ambiguous_info_block"
    assert text(out) == '"notes" names more than one block: "STATS/Notes", "PACK/Notes". Use the full name.'
    assert text(info(session(adapter_game(blocks, dict(BLOCK_STATS, day=3))), node="PACK/Notes")) == (
        "--- PACK/Notes ---\nweather: dry roads")


def test_json_nests_children_and_folds_closed_blocks():
    out = friendly_json_result("info", info(session(adapter_game()), format="json"))
    stats = out["blocks"][1]
    assert stats == {"name": "STATS", "rows": [{"label": "weather", "value": "dry roads"}], "children": [
        {"name": "STATS/Character", "rows": [
            {"label": "HP", "value": 3, "note": "good - reasonably healthy"}, {"label": "coins", "value": 12}]},
        {"name": "STATS/Skills", "folded": True, "summary": "2 entries"}]}
    node = friendly_json_result("info", info(session(adapter_game()), node="Skills", format="json"))
    assert node == {"node": "STATS/Skills", "rows": [{"label": "Archery", "value": 5},
                                                     {"label": "Botany", "value": 0}]}


def test_unknown_or_circular_parents_sit_at_the_top_and_empty_blocks_are_left_out():
    blocks = {"a": {"header": "A", "parent": "b", "keys": ["coins"], "order": 0},
              "b": {"header": "B", "parent": "a", "keys": ["weather"], "order": 1},
              "c": {"header": "C", "parent": "missing", "keys": ["pc_hp"], "order": 2},
              "d": {"header": "D", "keys": ["absent"], "order": 3},
              "e": {"bad": True}}
    shown = text(info(session(adapter_game(blocks, STATS))))
    assert "--- A ---\ncoins: 12" in shown and "--- B ---\nweather: dry roads" in shown
    assert "--- C ---\npc_hp: 3 (good - reasonably healthy)" in shown
    assert "--- D ---" not in shown and "--- STATS ---" not in shown


@pytest.mark.parametrize("blocks", [None, BLOCKS], ids=["built-in", "registered"])
def test_a_description_whose_stat_is_none_is_its_own_row(blocks):
    """A note pairs with its stat's row only when that row is shown: with
    the stat None the description stays, as a row of its own."""
    stats = dict(STATS, pc_hp=None)
    shown = text(info(session(game(stats=stats, info_blocks=blocks))))
    assert "pc_hp_desc: good - reasonably healthy" in shown, shown
    assert "pc_hp:" not in shown.replace("pc_hp_desc:", ""), shown


def test_starting_picker_does_not_claim_the_title_is_visible():
    raw = game(gameplay_seen=False, context=dict(context="in_game"), status="starting",
               screen=dict(main_menu=False, title_showing=False))
    result = info(session(raw))
    assert result["reason"] == "info_unavailable"
    assert "title screen" not in text(result)
    assert "once play begins" in text(result)
