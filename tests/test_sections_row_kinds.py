"""Every kind of row keeps the action the reader was shown across a sections read.

A row the game rebinds after the reader saw it (same label, new binding
revision) must refuse by number and abbreviation after an unrelated
sections(show=...) read, and work after its own section (or a full state
read) shows it again. Two bridge shapes: the decision moves with the
rebinding ("moved"), or only the row's target occurrence does and the
decision's identity and surface stay ("same", the section_changed path).
"""
import copy

import pytest

from test_adjust_projection import snapshot
from test_handlers import MockClient, _state_with_decision
from test_tree_sections import ROW, revised
from vnflight.decision import decision_interactions, decision_target_key
from vnflight.handlers import HandlerContext, handle_tool


def rebound(before: dict, after: dict, shape: str) -> dict:
    """``after`` as the bridge would publish it: with its own decision, or
    with ``before``'s decision whose occurrences follow the rebound rows."""
    if shape == "moved":
        return after
    after = dict(after)
    after["decision"] = dict(copy.deepcopy(before["decision"]), target_occurrences={
        decision_target_key(row): 1 for row in decision_interactions(after)})
    return after


class Recorder(MockClient):
    def act_transaction(self, target, **kwargs):
        self.sent = getattr(self, "sent", []) + [target]
        kwargs.pop("operation", None)
        kwargs.pop("value", None)
        return super().act_transaction(target, **kwargs)


def controls_page(revision, row_id):
    raw = snapshot()
    for row in raw["game_state"]["interactions"]:
        if row["id"] == row_id:
            row["binding_revision"] = revision
    for row in raw["game_state"]["screen_buttons"]:
        if row["id"] == row_id:
            row["binding_revision"] = revision
    return _state_with_decision(raw)


# Rows of the adjust fixture: OTHER 1 Continue, KEY BINDINGS 2 Key i,
# SLIDERS 3 Power.
CONTROLS = {
    "slider": dict(row="bar:power", tool="adjust", number="3", abbreviation="Pow", exact="Power",
                   own="SLIDERS", unrelated="KEY BINDINGS"),
    "key": dict(row="key:i", tool="act", number="2", abbreviation="Key", exact="Key i",
                own="KEY BINDINGS", unrelated="SLIDERS"),
}


@pytest.mark.parametrize("shape", ["moved", "same"])
@pytest.mark.parametrize("kind", sorted(CONTROLS))
@pytest.mark.parametrize("read", ["unrelated", "own"])
# Sliders and key bindings answer to their number, exact label or id only;
# an abbreviation never names them, read or not.
@pytest.mark.parametrize("how", ["number", "exact"])
def test_a_rebound_slider_or_key_needs_its_own_read(shape, kind, read, how):
    spec = CONTROLS[kind]
    client = Recorder()
    client._act_result = dict(ok=True, success=True, resolved_as="button", execution_applied=True)
    first = controls_page("rev-1", spec["row"])
    client._state = first
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    client._state = rebound(first, controls_page("rev-2", spec["row"]), shape)
    shown = handle_tool(ctx, "sections", {"show": spec[read]})
    assert (spec["exact"] in shown["buttons"]) == (read == "own")
    params = {"target": spec[how], "wait": False}
    if spec["tool"] == "adjust":
        params["value"] = 60
    result = handle_tool(ctx, spec["tool"], params)
    if read == "own" or how == "exact":
        # Read as it is now, or named whole (live resolution by design).
        assert getattr(client, "sent", None) == [spec["row"]], result
    else:
        assert not getattr(client, "sent", None), result
        assert result["reason"] in {"section_changed", "section_closed"}, result
        if shape == "same":
            assert result["reason"] == "section_changed", result


def pending_page(revision):
    """A choice with the screen's buttons promoted into its block as
    pending actions; Continue is rebound between revisions."""
    raw = snapshot()
    for row in raw["game_state"]["interactions"] + raw["game_state"]["screen_buttons"]:
        if row["id"] == "continue":
            row["binding_revision"] = revision
    raw["pending_request"] = dict(type="choice_request", id="menu", choices=["Choose"],
                                  full_items=[dict(label="Choose", is_disabled=False)],
                                  interactions=raw["game_state"]["interactions"])
    raw["game_state"]["choices"] = ["Choose"]
    return _state_with_decision(raw)


@pytest.mark.parametrize("shape", ["moved", "same"])
@pytest.mark.parametrize("how", ["2", "Contin"])
def test_a_rebound_pending_action_needs_a_full_read(shape, how):
    client = Recorder()
    client._act_result = dict(ok=True, success=True, resolved_as="button", execution_applied=True)
    first = pending_page("rev-1")
    client._state = first
    ctx = HandlerContext(client=client)
    shown = handle_tool(ctx, "state", {})
    assert "2: Continue" in shown["pending"]
    client._state = rebound(first, pending_page("rev-2"), shape)
    # Pending actions sit inside the choice block, which is no section: the
    # sections tool finds none and changes nothing.
    refused = handle_tool(ctx, "sections", {"show": "SLIDERS"})
    assert refused["reason"] == "no_sections"
    result = handle_tool(ctx, "act", {"target": how, "wait": False})
    assert not getattr(client, "sent", None), result
    handle_tool(ctx, "state", {})
    handle_tool(ctx, "act", {"target": how, "wait": False})
    assert client.sent == ["continue"]


# Compact rows have no number.
@pytest.mark.parametrize("kind, how", [("numbered", "number"), ("numbered", "abbreviation"),
                                       ("compact", "abbreviation")])
def test_a_same_screen_rebinding_is_refused_as_changed(kind, how):
    """The ROW kinds of test_tree_sections with the decision kept: the
    section_changed path, per row kind."""
    from test_tree_sections import act, acted, chooser, sections, session
    number, abbreviation, exact, section = ROW[kind]
    target = {"number": number, "abbreviation": abbreviation}[how]
    ctx = session(chooser())
    first = revised(1, kind)
    ctx.client.state = lambda: first
    handle_tool(ctx, "state", {})
    second = rebound(first, revised(2, kind), "same")
    ctx.client.state = lambda: second
    sections(ctx, show="OTHER")
    refused = act(ctx, target)
    assert refused["reason"] == "section_changed", refused
    assert refused["section"] == section
    assert acted(ctx) == []
    sections(ctx, show=section)
    act(ctx, target)
    assert acted(ctx) == [exact]


@pytest.mark.parametrize("kind", sorted(CONTROLS))
def test_an_abbreviation_never_names_a_slider_or_key(kind):
    spec = CONTROLS[kind]
    client = Recorder()
    client._state = controls_page("rev-1", spec["row"])
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    params = {"target": spec["abbreviation"], "wait": False}
    if spec["tool"] == "adjust":
        params["value"] = 60
    assert handle_tool(ctx, spec["tool"], params)["reason"] == "target_not_visible"
    assert not getattr(client, "sent", None)


def test_an_idless_rebound_numbered_row_is_refused_as_changed():
    """A numbered row without an id keeps its section in the table, so its
    rebinding is seen (section_changed) after an unrelated sections read."""
    from test_tree_sections import act, acted, chooser, sections, session
    from test_handlers import _scraped_button_state

    def page(revision):
        state = _scraped_button_state(chooser(items=("Copper cup", "Chalk")))
        for key in ("interactions", "screen_buttons"):
            for row in state["game_state"][key]:
                row.pop("id", None)
                if (row.get("display_label") or row.get("label")) == "Copper cup":
                    row["binding_revision"] = revision
        state.pop("decision", None)
        return _state_with_decision(state)

    ctx = session(chooser())
    first = page(1)
    ctx.client.state = lambda: first
    handle_tool(ctx, "state", {})
    second = rebound(first, page(2), "same")
    ctx.client.state = lambda: second
    sections(ctx, show="OTHER")
    refused = act(ctx, "1")
    assert refused["reason"] == "section_changed" and refused["section"] == "LIST", refused
    assert acted(ctx) == []


def test_a_rebound_focus_choice_is_reported_as_changed_after_a_section_read():
    from test_tree_sections import act, acted, chooser, sections, session
    from test_handlers import _scraped_button_state

    def page(revision):
        state = _scraped_button_state(chooser())
        frame = state["game_state"]
        for index, name in enumerate(("Copper door", "Silver door"), 1):
            label = "\u2022 " + name
            identity = "_focus_list:" + label
            frame["interactions"].append(dict(
                id=identity, source="button", type="choice", category="choices", screen="_focus_list",
                display_label=label, index=index, action_names=["Return"], binding_revision=revision))
            frame["screen_buttons"].append(dict(
                id=identity, label=label, actions=["Return"], is_disabled=False,
                screen="_focus_list", index=index, category="choices"))
        state.pop("decision", None)
        return _state_with_decision(state)

    first = page(1)
    ctx = session(chooser())
    ctx.client.state = lambda: first
    shown = handle_tool(ctx, "state", {})
    assert "1: Copper door" in shown["pending"], shown
    second = rebound(first, page(2), "same")
    ctx.client.state = lambda: second
    assert not sections(ctx, show="OTHER").get("error")
    refused = act(ctx, "1")
    assert refused["reason"] == "section_changed", refused
    assert "changed" in refused["error"] and "state" in refused["error"]
    assert acted(ctx) == []
