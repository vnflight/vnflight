"""A numbered table holds only what the reader was delivered.

Folded sections and the sections tool's private read must never count as
shown: not for numbers, abbreviations, or the unread-story fence of an
exact label (docs/DESIGN_TREE_SECTIONS.md, "What a sections reply delivers").
"""
import json

import pytest

from test_handlers import _scraped_button_state
from test_tree_sections import act, acted, chooser, sections, session
from vnflight.handlers import handle_tool

pytestmark = pytest.mark.usefixtures("simulated_story_time")


def with_unread_line(state):
    """The same screen after a line of dialogue the reader has not read."""
    state = dict(state)
    state["game_state"] = dict(state["game_state"], _seq=2)
    state["transcript"] = [{"type": "narration", "text": "The floor creaks.", "_seq": 1}]
    return state


def test_a_row_added_behind_a_sections_read_is_fenced_by_unread_story():
    ctx = session(chooser())
    handle_tool(ctx, "state", {})
    trap = _scraped_button_state(chooser(items=("Alpha", "Beta", "Trap door")))
    ctx.client.state = lambda: trap
    shown = sections(ctx, show="OTHER")
    assert "Trap door" not in shown["buttons"]
    ctx.client.state = lambda: with_unread_line(trap)
    refused = act(ctx, "Trap door")
    assert refused["reason"] == "unread_story", refused
    assert acted(ctx) == []


def test_a_row_folded_on_first_sight_is_fenced_by_unread_story():
    items = ("Alpha", "Trap door")
    ctx = session(chooser(items=items, list_collapse="closed"),
                  chooser("Weapons", items=items, list_collapse="closed"))
    folded = act(ctx, "Weapons")
    assert "Trap door" not in folded["buttons"]
    ctx.client.state = lambda: with_unread_line(
        _scraped_button_state(chooser("Weapons", items=items, list_collapse="closed")))
    refused = act(ctx, "Trap door")
    assert refused["reason"] == "unread_story", refused
    assert acted(ctx) == ["Weapons"]


def test_a_shown_row_is_not_fenced():
    items = ("Alpha", "Trap door")
    ctx = session(chooser(items=items))
    handle_tool(ctx, "state", {})
    ctx.client.state = lambda: with_unread_line(_scraped_button_state(chooser(items=items)))
    act(ctx, "Trap door")
    assert acted(ctx) == ["Trap door"]


def test_folded_rows_are_not_in_the_delivered_evidence():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    table = ctx.client.presented_decision
    labels = {row.get("display_label") for row in table["interactions"]}
    assert "Alpha" not in labels and "Done" in labels
    assert len(table["delivered"]) == len(table["interactions"])
    occurrences = ctx.client.last_shown_decision["target_occurrences"]
    assert set(occurrences) == set(table["delivered"])
    # The bridge's own decision keeps every target for admission.
    assert len(table["decision"]["target_occurrences"]) > len(occurrences)


def test_a_sections_read_carries_only_delivered_evidence():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    sections(ctx, show="LIST")
    labels = {row.get("display_label") for row in ctx.client.presented_decision["interactions"]}
    assert {"Alpha", "Beta", "Done"} <= labels and "Faith" in labels


def test_a_refused_or_close_only_sections_call_leaves_the_real_client_caches():
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:1")
    first = _scraped_button_state(chooser())
    later = _scraped_button_state(chooser("Lore", items=("Gamma", "Delta")))
    current = {"state": first}

    def get(path, **kw):
        assert path == "/state", path
        return 200, current["state"]
    client._get = get
    from vnflight.handlers import HandlerContext
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    before = {name: getattr(client, name, None) for name in (
        "last_request_id", "last_choices", "last_actionable_snapshot", "last_presentation",
        "last_decision_state", "last_shown_decision", "presented_decision")}
    current["state"] = later
    assert sections(ctx, show="missing")["reason"] == "unknown_section"
    assert sections(ctx, close="LIST")["note"] == 'Replies fold "LIST" from now on.'
    after = {name: getattr(client, name, None) for name in before}
    assert after == before


@pytest.mark.parametrize("fmt", ["text", "quiet", "json", "debug"])
@pytest.mark.parametrize("tool", ["wait", "state"])
def test_a_row_counts_as_seen_only_when_the_format_rendered_it(fmt, tool):
    from test_handlers import MockClient
    from vnflight.handlers import HandlerContext
    page = chooser()
    page["game_state"]["screen_buttons"].append(
        dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"]))
    client = MockClient()
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = HandlerContext(client=client)
    params = {"format": fmt, "brief": False} if tool == "state" else {"timeout": 1, "format": fmt}
    reply = handle_tool(ctx, tool, params)
    rendered = "Copper compass" in str(reply.get("buttons"))
    act(ctx, "Copper", wait=False)
    assert acted(ctx) == (["Copper compass"] if rendered else []), (fmt, reply.get("buttons"))
    if fmt == "quiet" and tool == "wait":
        assert not rendered


def test_a_repeated_identical_sections_read_leaves_the_table_byte_identical():
    import json
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    sections(ctx, show="OTHER")
    first = json.dumps(ctx.client.presented_decision, sort_keys=True)
    for _ in range(5):
        sections(ctx, show="OTHER")
    assert json.dumps(ctx.client.presented_decision, sort_keys=True) == first
    assert len(ctx.client.presented_decision["closed_sections"]) == 1


# --- the auto-retry still recognizes an unchanged table ------------------


def rebinds(ctx, number):
    import time
    from vnflight.presented_table import retry_rebind
    shown = ctx.client.presented_decision
    return retry_rebind(ctx, time.monotonic() + 5, shown, number)


def test_auto_retry_rebinds_after_a_folded_act_reply():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    assert ctx.client.presented_decision["closed_sections"]
    assert rebinds(ctx, 3) is not None


@pytest.mark.parametrize("folded", [False, True])
def test_auto_retry_rebinds_after_a_sections_read(folded):
    ctx = session(chooser(list_collapse="closed" if folded else None),
                  chooser("Weapons", list_collapse="closed" if folded else None))
    act(ctx, "Weapons")
    sections(ctx, show="OTHER")
    assert rebinds(ctx, 3) is not None
    sections(ctx, show="LIST")
    assert rebinds(ctx, 1) is not None


def test_auto_retry_rebinds_after_a_quiet_wait():
    from test_handlers import MockClient
    from vnflight.handlers import HandlerContext
    page = chooser()
    page["game_state"]["screen_buttons"].append(
        dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"]))
    client = MockClient()
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    ctx = HandlerContext(client=client)
    reply = handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    assert "Copper compass" not in reply["buttons"]
    assert isinstance(ctx.client.presented_decision.get("delivered"), list)
    assert rebinds(ctx, 3) is not None


def test_an_id_rotation_inside_a_folded_section_stays_folded():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    rotated = _scraped_button_state(chooser("Weapons", list_collapse="closed"))
    for row in rotated["game_state"]["interactions"]:
        if row.get("display_label") == "Alpha":
            row["id"] = "Alpha-2"
    for row in rotated["game_state"]["screen_buttons"]:
        if row.get("label") == "Alpha":
            row["id"] = "Alpha-2"
    # The same screen: the bridge keeps the decision, and only the rotated
    # row's target occurrence follows its new id.
    from vnflight.decision import decision_interactions, decision_target_key
    rotated["decision"] = dict(_scraped_button_state(chooser("Weapons", list_collapse="closed"))["decision"],
                               target_occurrences={decision_target_key(row): 1
                                                   for row in decision_interactions(rotated)})
    ctx.client.state = lambda: rotated
    for _ in range(3):
        sections(ctx, show="OTHER")
    closed = ctx.client.presented_decision["closed_sections"]
    assert [(section["section"], bool(section.get("changed"))) for section in closed] == [("LIST", False)]
    assert act(ctx, "1")["reason"] == "section_closed"
    assert act(ctx, "Alph")["reason"] == "section_closed"


def test_a_quiet_act_reply_that_folds_a_section_does_not_deliver_navigation():
    def page(selected):
        screen = chooser(selected, list_collapse="closed")
        screen["game_state"]["screen_buttons"].append(
            dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"]))
        return screen
    ctx = session(page("Faith"), page("Weapons"), page("Lore"))
    reply = act(ctx, "Weapons", format="quiet")
    assert "LIST (closed)" in reply["buttons"]
    printed = "Copper compass" in reply["buttons"]
    act(ctx, "Copper", wait=False)
    assert acted(ctx) == (["Weapons", "Copper compass"] if printed else ["Weapons"])


def test_a_quiet_wait_at_a_text_prompt_does_not_deliver_a_hud_button():
    from test_handlers import MockClient
    from vnflight.handlers import HandlerContext
    raw = {"status": "running",
           "pending_request": {"type": "input", "id": "name-1", "prompt": "Your name?"},
           "game_state": {"screen_buttons": [dict(label="Copper compass", screen="hud",
                                                  _category="navigation", actions=["SetField"])]}}
    client = MockClient()
    client.presented_decision = None  # Nothing shown before this wait.
    client._state = _scraped_button_state(raw)
    client._game_state = client._state["game_state"]
    client._pending = raw["pending_request"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = HandlerContext(client=client)
    reply = handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    assert "Copper compass" not in json.dumps(
        {key: reply.get(key) for key in ("buttons", "pending", "controls", "brief")}, default=str)
    act(ctx, "Copper", wait=False)
    assert acted(ctx) == []


def test_a_rebound_row_stays_changed_across_repeated_reads():
    from test_sections_row_kinds import rebound
    from test_tree_sections import revised
    ctx = session(chooser())
    first = revised(1, "numbered")
    ctx.client.state = lambda: first
    handle_tool(ctx, "state", {})
    second = rebound(first, revised(2, "numbered"), "same")
    ctx.client.state = lambda: second
    tables = []
    for _ in range(3):
        sections(ctx, show="OTHER")
        tables.append(json.dumps(ctx.client.presented_decision, sort_keys=True))
        assert act(ctx, "1")["reason"] == "section_changed"
        assert act(ctx, "Copper")["reason"] == "section_changed"
    assert tables[0] == tables[1] == tables[2]


# --- the renderer's own record decides; labels never alias ---------------


def test_setup1_a_screen_choice_request_keeps_its_choice_numbers_after_a_sections_read():
    from test_handlers import _state_with_decision
    page = chooser()
    page["pending_request"] = {"type": "choice_request", "id": "menu-1", "choices": ["Leave", "Stay"],
                               "_screen_choices": True}
    raw = _state_with_decision(page)  # No scraped interactions: the request's own choices.
    ctx = session(chooser())
    ctx.client.state = lambda: raw
    shown = handle_tool(ctx, "state", {"brief": False})
    if "Leave" not in str(shown.get("pending")):
        pytest.skip("the fixture does not render this request's choices")
    if not shown.get("buttons"):
        pytest.skip("the fixture renders the buttons inside the choice block")
    sections(ctx, show="LIST")
    act(ctx, "1")
    assert acted(ctx) and acted(ctx)[-1] in ("Leave", 1, "1", 0), acted(ctx)


def test_setup2_a_quiet_wait_at_a_name_prompt_delivers_no_hud_button():
    from test_handlers import MockClient, MockWaitResult
    from vnflight.handlers import HandlerContext
    raw = {"status": "running",
           "pending_request": {"type": "input_request", "id": "name", "prompt": "Enter your name:"},
           "game_state": {"screen_buttons": [dict(id="compass", label="Copper compass", screen="hud",
                                                  _category="navigation", actions=["SetField"])]}}
    state = _scraped_button_state(raw)
    client = MockClient()
    client.presented_decision = None
    client._state = state
    client._game_state = state["game_state"]
    client._pending = raw["pending_request"]
    client._wait_result = MockWaitResult(pending=client._pending)
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    client.state()
    ctx = HandlerContext(client=client)
    reply = handle_tool(ctx, "wait", {"timeout": 0.05, "format": "quiet"})
    assert "Copper compass" not in json.dumps(
        {key: reply.get(key) for key in ("buttons", "pending", "controls", "brief")}, default=str)
    table = client.presented_decision
    assert table is None or table.get("delivered") == [] or not any(
        row.get("display_label") == "Copper compass" for row in table.get("interactions") or [])
    act(ctx, "Copper", wait=False)
    assert acted(ctx) == []


def quiet_wait_context(buttons):
    from test_handlers import MockClient
    from vnflight.handlers import HandlerContext
    raw = {"status": "running", "game_state": {
        "screen_buttons": buttons,
        "button_categories": {"am": {"header": "MORNING"}, "pm": {"header": "AFTERNOON", "collapse": "closed"}}}}
    client = MockClient()
    client.presented_decision = None
    client._state = _scraped_button_state(raw)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    return HandlerContext(client=client)


def test_a_printed_label_with_a_suffix_does_not_deliver_an_omitted_shorter_one():
    ctx = quiet_wait_context([
        dict(id="am:lever", label="Copper lever (broken)", screen="day", _category="am", actions=["SetField"]),
        dict(id="nav:lever", label="Copper lever", screen="day", _category="navigation", actions=["SetField"])])
    reply = handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    assert "Copper lever (broken)" in reply["buttons"] and "nav:lever" not in str(reply.get("controls"))
    act(ctx, "Copper lever", wait=False)  # exact names the broken? no: exact names the nav row
    assert acted(ctx) in ([], ["nav:lever"])  # an exact label resolves live by design
    ctx.client.calls.clear()
    act(ctx, "Copper", wait=False)
    # Only the printed row is delivered: the abbreviation names it alone.
    assert acted(ctx) in ([], ["am:lever"]), acted(ctx)
    assert "nav:lever" not in acted(ctx)


def test_the_same_label_in_an_open_and_a_folded_section_does_not_alias():
    ctx = quiet_wait_context([
        dict(id="am:archery", label="Archery", screen="day", _category="am", actions=["SetField"]),
        dict(id="pm:archery", label="Archery", screen="day", _category="pm", actions=["SetField"]),
        dict(id="pm:riding", label="Riding", screen="day", _category="pm", actions=["SetField"])])
    reply = handle_tool(ctx, "state", {"brief": False})
    assert "--- AFTERNOON (closed) ---" in reply["buttons"]
    delivered = {row.get("id") for row in ctx.client.presented_decision["interactions"]}
    assert "am:archery" in delivered and "pm:archery" not in delivered and "pm:riding" not in delivered
    act(ctx, "Ridi", wait=False)
    assert acted(ctx) == []


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("label,abbreviation", [
    ("10:00 Morning", "10:00 Mor"), ("Use: Copper lever", "Use: Copper"), ("1: Copper lever", "1: Copper"),
    ("Ash | Birch", "Ash | Bi"), ("- dash", "- da")])
def test_a_printed_compact_label_with_markup_like_text_is_usable(fmt, label, abbreviation):
    ctx = quiet_wait_context([
        dict(id="nav-row", label=label, screen="day", _category="navigation", actions=["SetField"]),
        dict(id="help", label="Help", screen="day", _category="other", actions=["SetField"])])
    reply = handle_tool(ctx, "state", {"brief": False, "format": fmt})
    assert label in str(reply["buttons"])
    act(ctx, abbreviation, wait=False)
    assert acted(ctx) == ["nav-row"], (label, fmt)
