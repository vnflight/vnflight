"""A decision, a continuation or a receipt at short and long reading boundaries."""
from format_helpers import patch_text_interface
import pytest

from test_button_passage import AFM, panel
from scripted_game import call, game, running_bridge  # noqa: F401
from vnflight import handlers


@pytest.mark.parametrize("final_line", ["none", "rescued", "pending"])
def test_exit_during_act_only_promises_an_unread_line(game, monkeypatch, final_line):
    g = game("closing-act")
    panel(g, "Done", "week", "Jump", AFM)
    assert "Done" in call(g.ctx, "state")[1]

    def click(g, command):
        g.ev("command_result", command="act", nonce=command["nonce"], success=True,
             execution_pending=False, click_executed=True, resolved_as="button", label="Done")
        g.ev("narration", text="Week 29 - Morning")
        g.menu("next", ["Stay", "Go"])

    g.script["act"] = click
    wait = g.client.wait

    def exit_after_read(**kwargs):
        result = wait(**kwargs)
        if any(e.get("text") == "Week 29 - Morning" for e in result.events):
            if final_line == "pending":
                g.ev("choice_withdrawn", request_id="next", id="next")
            if final_line != "none":
                g.ev("narration", text="Week 29 - Afternoon")
            g.ev("process_exiting", reason="quit")
        return result

    monkeypatch.setattr(g.client, "wait", exit_after_read)
    _, text, _ = call(g.ctx, "act", {"target": 1, "timeout": 8})
    assert "Clicked" in text and text.count("Week 29 - Morning") == 1, text
    assert text.count("Week 29 - Afternoon") == int(final_line == "rescued"), text
    if final_line == "pending":
        assert text.count("wait()") == 1 and "session is over" not in text, text
    else:
        assert text.count("session is over") == 1 and "wait()" not in text, text
    _, tail, _ = call(g.ctx, "wait", {"timeout": 2})
    assert "Morning" not in tail and "Game closing" in tail, tail
    assert tail.count("Week 29 - Afternoon") == int(final_line == "pending"), tail


@pytest.mark.parametrize("arrives", [False, True])
def test_map_transition_with_only_settings_waits_or_names_wait(game, arrives):
    g = game("early-settings")
    label = "[image button, middle center, x320 y240]"
    panel(g, label, "_focus_list", "Jump", AFM)
    assert label in call(g.ctx, "state")[1]

    if arrives:
        # The reader requests a marked screenshot just before clicking the map.
        from test_visual_history import PNG

        def capture(g, command):
            g.ev("command_result", command="screenshot", nonce=command["nonce"], success=True)
            g.ev("screenshot", image=PNG, capture_id=command["args"]["capture_id"])

        g.script["screenshot"] = capture
        assert call(g.ctx, "screenshot")[0]["screenshot_base64"] == PNG

    def click(g, command):
        ack = dict(command="act", nonce=command["nonce"], success=True,
                   resolved_as="button", interaction_type="other", label=label)
        g.ev("command_result", execution_pending=True, **ack)
        g.ev("command_result", execution_pending=False, target_hovered=True,
             click_executed=True, click_render_pending=True, **ack)
        between = dict(AFM, line_awaits_click=False, native_afm_enabled=False)
        panel(g, "Settings", "_focus_list" if arrives else "hud", "ShowMenu", between,
              click_completed_nonce=command["nonce"])
        if arrives and not g.stop.wait(3.0):
            g.ev("narration", text="The lantern lights up.")
            g.menu("fork", ["Stay", "Go"])

    g.script["act"] = click
    _, text, _ = call(g.ctx, "act", {"target": 1, "timeout": 7})
    assert "Clicked 1" in text, text
    if arrives:
        assert text.count("The lantern lights up.") == 1 and "1: Stay" in text, text
    else:
        assert text.count("wait()") == 1, text


def test_repeat_wait_confirms_the_panel_shown_by_the_previous_wait_tail(game, monkeypatch):
    from test_load_screen_decision_wait import show_terminal

    g = game("wait-tail")
    panel(g, "Start", "title", "Jump", AFM)
    assert "Start" in call(g.ctx, "state")[1]

    def start(g, command):
        g.ev("command_result", command="act", nonce=command["nonce"], success=True,
             execution_pending=False, click_executed=True, resolved_as="button", label="Start")
        g.ev("narration", text="First line.")
        panel(g, "SETTINGS", "_focus_list", "ShowMenu", AFM)

    g.script["act"] = start
    call(g.ctx, "act", {"target": 1, "wait": False})
    wait = g.client.wait
    drains = []

    def read(**kwargs):
        if kwargs.get("ordinary_only") and not drains:
            drains.append(True)
            g.ev("narration", text="Last line.")
            show_terminal(g)
        return wait(**kwargs)

    monkeypatch.setattr(g.client, "wait", read)
    _, text, _ = call(g.ctx, "wait", {"timeout": 16})
    assert drains and "First line." in text and "Last line." in text and "Toolkit" in text, text
    # A cached pre-drain SETTINGS screen costs three idle polls on the
    # next wait. Only shorten a poll if the live decision still agrees.
    _, text, _ = call(g.ctx, "wait", {"timeout": 10})
    assert g.client._last_poll_fast_screen and "Toolkit" in text and "Last line." not in text, text


@pytest.mark.parametrize("label,continues", [
    ("[image button, middle center, x320 y240]", True), ("Start", True), ("Done", False)])
def test_navigation_on_the_final_refresh_does_not_hide_the_continuation(monkeypatch, label, continues):
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    row = dict(screen="_focus_list", source="button", type="nav", action_names=["ShowMenu"])
    result = dict(buttons="Settings", _data=dict(_interactions=[row]), transaction=dict(
        transaction_state="settled", resolved_as="button", click_executed=True,
        label=label), label=label)
    handlers._note_story_left_open(result)
    assert ("wait()" in result.get("warning", "")) is continues
    for field in ("timed_choice", "_live_prompt_screens", "_overlay_active"):
        assert not handlers._before_first_line(dict(_data=dict(_interactions=[row], **{field: True})))


def test_partial_word_in_disabled_information_is_not_a_target(game):
    g = game("journal")
    labels = ["Map", "I traveled here by boat."]
    rows = [dict(id="hud:"+label, screen="hud", source="button", display_label=label,
                 type="info" if i else "nav", category="info" if i else "navigation",
                 disabled=bool(i), index=i+1, action_names=["NullAction" if i else "Show"])
            for i, label in enumerate(labels)]
    buttons = [dict(row, label=label, actions=row["action_names"]) for row, label in zip(rows, labels)]
    g.ev("screen_content", screens=["hud"], buttons=buttons, interactions=rows)
    g.frame(rows, buttons, new=True)
    assert "Map" in call(g.ctx, "state")[1]
    result, text, _ = call(g.ctx, "act", {"target": "Travel"})
    assert result.get("reason") == "target_not_visible" and "Map" in text, text
    assert call(g.ctx, "act", {"target": labels[1]})[0]["reason"] == "interaction_disabled"
    assert not g.log


def test_missing_label_suggests_only_navigation_shown_and_still_available(game):
    g = game("not-found")
    rows = [dict(id="hud:" + name, screen="hud", source="button", display_label=name,
                 type="nav", category="navigation", disabled=name == "Wait", index=i,
                 action_names=["ShowMenu"]) for i, name in enumerate(("Inventory", "Wait", "Map"), 1)]
    buttons = [dict(row, label=row["display_label"], actions=row["action_names"]) for row in rows]
    g.ev("screen_content", screens=["hud"], buttons=buttons, interactions=rows)
    g.frame(rows, buttons, new=True)
    assert "Map" in call(g.ctx, "state")[1]
    result, text, _ = call(g.ctx, "act", {"target": "Travel"})
    assert result.get("reason") == "target_not_visible", text
    assert "Map" in text and "Inventory" in text and "Wait" not in text, text
    assert not g.log


@pytest.mark.parametrize("nonce", [True, False])
@pytest.mark.parametrize("navigation", [True, False])
def test_confirmed_input_with_empty_short_read_keeps_a_receipt(running_bridge, monkeypatch, nonce, navigation):
    from functools import wraps
    from test_input_retirement_http import input_peer, resolve, shim

    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    peer, _, posts = input_peer(running_bridge, monkeypatch)
    shim(peer, "POST", "event", dict(type="game_state", custom_commands=[]))
    ctx = handlers.HandlerContext(peer)
    call(ctx, "state")
    get = peer._get
    answered = []

    def observe(path, *args, **kwargs):
        if path == "/input-result" and posts and not answered:
            answered.append(resolve(peer))
            if navigation:
                row = dict(id="_focus_list:SETTINGS", display_label="SETTINGS", source="button",
                           action_names=["ShowMenu"], type="nav", screen="_focus_list",
                           index=1, disabled=False, binding_revision=2)
                button = dict(id=row["id"], screen="_focus_list", label="SETTINGS", actions=["ShowMenu"],
                              index=1, action_strs=["ShowMenu screen=preferences"])
                for kind in ("screen_content", "game_state"):
                    shim(peer, "POST", "event", dict(type=kind, custom_commands=[], interactions=[row],
                        buttons=[button], screens=["_focus_list"], playback_status=AFM))
        return get(path, *args, **kwargs)

    monkeypatch.setattr(peer, "_get", observe)
    if not nonce:
        # A caller's adapter may expose the confirmation without its nonce.
        original = peer.input_text

        @wraps(original)
        def submit(text, **kwargs):
            receipt = original(text, **kwargs)
            receipt.pop("input_nonce", None)
            return receipt
        monkeypatch.setattr(peer, "input_text", submit)
    result, text, _ = call(ctx, "input_text", dict(text="validated-result", timeout=2))
    assert len(posts) == 1 and result.get("confirmed") and answered, text
    assert text.count("wait()") == 1, text
    if navigation:
        assert "SETTINGS" in text
    if nonce:
        assert text.count("Submitted.") == 1, text


@pytest.mark.parametrize("state", ["applied", "settled"])
def test_story_cap_invites_reading_on(monkeypatch, state):
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    now = handlers.time.monotonic()
    window = handlers._StoryWindow(now - 240, 237, 20)
    window.observe(now)
    token = handlers._STORY_READ.set(window)
    try:
        result = dict(text="The train pulls in.", transaction=dict(
            transaction_state=state, action_nonce="board"))
        handlers._mark_act_result_timeout(result)
        note = result["warning"]
        assert "no additional story" not in note and "story" in note and "wait()" in note, note
    finally:
        handlers._STORY_READ.reset(token)
