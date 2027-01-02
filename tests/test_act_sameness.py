"""Act sameness (project policy, Nov 2 2026) through the real HTTP bridge.

'seen' (default): a number is proven against what the agent was shown -- the
printed table, the chosen row's binding, and the game identity. Unprinted
changes do not refuse; a shown control that moved is followed to its current
number, never reinterpreted. 'raw': the complete published surface must be
unchanged.
"""
import pytest

from test_act_observation_receipts_http import make_hub
from test_input_retirement_http import bridge  # noqa: F401  (fixture)
from vnflight import handlers


@pytest.fixture(params=["seen", "raw"])
def sameness(request, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", request.param)
    return request.param


def publish(game, rows):
    game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows,
                         screen_texts=["Gold: 5"]))


def act_one(ctx):
    return handlers.handle_tool(ctx, "act", dict(target="1", wait=False))


@pytest.mark.parametrize("change", ["unlisted_interaction", "other_row_action"])
def test_unprinted_change_acts_in_seen_and_refuses_in_raw(bridge, sameness, change):
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-unprinted-%s-%s" % (change, sameness))
    handlers.handle_tool(ctx, "state", {})
    if change == "unlisted_interaction":
        # Roadwarden: a coin pop-up's "+1" rows appear among the interactions only.
        plus = dict(id="plus", source="button", type="button", display_label="+1", label="+1",
                    screen="notify", enabled=True)
        game.push_event(dict(type="game_state", interactions=rows + [plus], screen_buttons=rows,
                             screen_texts=["Gold: 5"]))
    else:
        # The row the agent did not choose changed what it does.
        publish(game, [rows[0], dict(rows[1], action_strs=["Jump label=elsewhere"])])
    result = act_one(ctx)
    command = game.consume_command()
    if sameness == "seen":
        assert not result.get("error"), result
        assert command is not None
    else:
        assert result.get("error") and command is None


def test_moved_control_is_followed_not_reinterpreted(bridge, sameness):
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-moved-" + sameness)
    handlers.handle_tool(ctx, "state", {})
    # "Tavern" was 1; a new row now sits above it, so Tavern is 2.
    inn = dict(id="inn", source="button", type="shop", display_label="Inn", label="Inn",
               screen="hub", enabled=True)
    publish(game, [inn] + rows)
    result = act_one(ctx)
    command = game.consume_command()
    if sameness == "raw":
        assert result.get("error") and command is None
        return
    assert not result.get("error"), result
    args = command["args"]
    # The command names the shown control (Tavern), never row 1 now (Inn).
    assert args.get("expected_interaction", {}).get("display_label") == "Tavern"
    assert args.get("index") != 1 and "inn" not in str(args.get("label", "")).lower()


def test_gone_control_refuses_plainly(bridge, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "seen")
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-gone")
    handlers.handle_tool(ctx, "state", {})
    publish(game, [rows[1]])
    result = act_one(ctx)
    assert result.get("error") == "Did not act: that choice is no longer on screen."
    assert game.consume_command() is None
    text = handlers.render_tool_result_text(result)
    assert text.startswith("Did not act: that choice is no longer on screen.")


def test_changed_binding_of_the_chosen_control_still_refuses(bridge, sameness):
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-binding-" + sameness)
    handlers.handle_tool(ctx, "state", {})
    publish(game, [dict(rows[0], action_strs=["Jump label=elsewhere"]), rows[1]])
    result = act_one(ctx)
    assert result.get("error"), result
    assert game.consume_command() is None


def test_moved_control_with_unread_story_is_never_followed(bridge, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "seen")
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-story")
    handlers.handle_tool(ctx, "state", {})
    game.push_event(dict(type="narration", text="The tavern burns down."))
    publish(game, list(reversed(rows)))
    result = act_one(ctx)
    assert result.get("error"), result
    assert game.consume_command() is None


def test_unknown_setting_means_seen(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "loose")
    assert handlers._act_sameness() == "seen"
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", " RAW ")
    assert handlers._act_sameness() == "raw"
    monkeypatch.delenv("VNFLIGHT_ACT_SAMENESS")
    assert handlers._act_sameness() == "seen"


def test_control_that_disappeared_and_returned_is_not_followed(bridge, sameness):
    # A returned control is a new occurrence; seen keeps
    # the chosen target's occurrence check, like a label/id act.
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-returned-" + sameness)
    handlers.handle_tool(ctx, "state", {})
    publish(game, [rows[1]])
    publish(game, rows)
    result = act_one(ctx)
    assert result.get("error"), result
    assert game.consume_command() is None


def test_modal_taking_input_ownership_refuses_in_seen(bridge, monkeypatch):
    # A hidden modal changes interaction ownership: the game identity no
    # longer matches, so seen never follows past it.
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "seen")
    client, game, rows, ctx = make_hub(bridge, "owned-sameness-modal")
    handlers.handle_tool(ctx, "state", {})
    game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows,
                         screen_texts=["Gold: 5"], modal_screens=["confirm_quit"],
                         interaction_owner="modal:confirm_quit"))
    result = act_one(ctx)
    assert result.get("error"), result
    assert game.consume_command() is None


def test_coin_popup_beside_a_story_menu_does_not_refuse_in_seen(bridge, sameness):
    # Roadwarden: two '-1' coin rows faded between the read and the act.
    # Presented choices carry no id and their number skips the caption, so a
    # choice's binding is found by its label within the same request.
    from test_act_decision_binding import provision
    client = provision(bridge, "sameness-coin-" + sameness)
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="in_game"))
    choices = [dict(label="You reach for your pouch.", caption=True), dict(label="I'd like a meal."),
               dict(label="Your group cooks?"), dict(label="I step away.")]
    game.set_pending_request(dict(type="choice_request", id="menu", timeline_serial=1, choices=choices))
    story = [dict(id=str(i + 1), index=i + 1, source="choice", type="choice", caption=bool(c.get("caption")),
                  display_label=c["label"]) for i, c in enumerate(choices)]
    nav = [dict(id=label.lower(), source="button", type="button", display_label=label, label=label,
                screen="nav", enabled=True) for label in ("Character", "Inventory")]
    coins = [dict(id="coin%d" % i, source="button", type="button", display_label="-1", label="-1",
                  screen="notify", enabled=True) for i in range(2)]

    def show(extra):
        game.push_event(dict(type="game_state", choice_request_id="menu", choices=choices,
                             interactions=story + extra + nav, screen_buttons=nav, screen_texts=["Day 3"]))

    show(coins)
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "state", {})
    show([])
    result = handlers.handle_tool(ctx, "act", dict(target="3", wait=False))
    command = game.consume_command()
    if sameness == "raw":
        assert result.get("error") and command is None
        return
    assert not result.get("error"), result
    assert command is not None and "I step away." in str(command["args"])


@pytest.mark.parametrize("change", ["kept", "replaced", "new_request"])
def test_choice_listed_without_its_id_is_still_the_same_choice(bridge, monkeypatch, change):
    # A reply listed the choices with ids "1" and "2"; the next sample of the
    # same menu listed them without ids, beside a button that had just appeared.
    from test_act_decision_binding import provision
    from vnflight.presented_table import table_record
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "seen")
    client = provision(bridge, "sameness-no-id-" + change)
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="in_game"))

    def show(request, labels, ids, buttons=()):
        choices = [dict(label=label, **(dict(id=str(i + 1)) if ids else {})) for i, label in enumerate(labels)]
        game.set_pending_request(dict(type="choice_request", id=request, timeline_serial=1, choices=choices))
        story = [dict(id=str(i + 1), index=i + 1, source="choice", type="choice", display_label=label)
                 for i, label in enumerate(labels)]
        rows = [dict(id=label.lower(), source="button", type="button", display_label=label, label=label,
                     screen="nav", enabled=True) for label in buttons]
        game.push_event(dict(type="game_state", choice_request_id=request, choices=choices,
                             interactions=story + rows, screen_buttons=rows, screen_texts=["Day 3"]))

    show("menu", ["Yes", "No"], True)
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "state", {})
    assert [row.get("id") for row in table_record(client)["controls"]] == ["1", "2"]
    show("menu" if change != "new_request" else "menu-2",
         ["Yes", "No"] if change != "replaced" else ["Maybe", "No"], False, ["Bag"])
    result = handlers.handle_tool(ctx, "act", dict(target="1", wait=False))
    command = game.consume_command()
    if change == "kept":
        assert not result.get("error"), result
        assert command is not None and "Yes" in str(command["args"])
    else:
        assert result.get("error") and command is None
