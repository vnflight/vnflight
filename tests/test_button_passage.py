"""An ordinary click can begin a passage while the preferences shortcut stays up."""
from vnflight import act_binding_handlers as _act_binding_handlers, act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
import pytest

from scripted_game import call, game, running_bridge, virtual_clock, virtual_game  # noqa: F401


def panel(g, name, screen, action, status, **frame):
    row = dict(id=screen + ':' + name, display_label=name, source='button',
               action_names=[action], type='nav' if action == 'ShowMenu' else 'other',
               screen=screen, index=1, disabled=False, binding_revision=g.serial)
    button = dict(id=row['id'], screen=screen, label=name, actions=[action], index=1,
                  action_strs=[action + ' screen=preferences'] if action == 'ShowMenu' else [])
    g.ev('screen_content', interactions=[row], buttons=[button], screens=[screen])
    g.frame([row], [button], new=True, status=status, **frame)


AFM = dict(auto_advance_requested=True, mode='afm', native_afm_enabled=True,
           pause_reason=None, line_awaits_click=True)


@pytest.mark.parametrize("render_pending", [False, True])
def test_settled_button_reads_ordinary_story_through_the_next_menu(virtual_game, render_pending):
    g = virtual_game('passage')
    panel(g, 'Route', 'routes', 'Jump', AFM)
    assert 'Route' in call(g.ctx, 'state')[1]

    def click(g, command):
        g.ev('command_result', command='act', nonce=command['nonce'], success=True,
             resolved_as='button', click_executed=True, execution_pending=False, label='Route',
             click_render_pending=render_pending)
        panel(g, 'Options', '_focus_list', 'ShowMenu', AFM)
        g.ev('narration', text='A new trail.')
        panel(g, 'Options', '_focus_list', 'ShowMenu', AFM)
        g.after(2.5, lambda: (
            g.ev('narration', text='Two paths.'),
            g.menu('fork', ['Left', 'Right']),
        ))
    g.script['act'] = click
    result, text, _ = call(g.ctx, 'act', {'target': '1', 'timeout': 12})
    assert text.count('A new trail.') == text.count('Two paths.') == 1, (text, result.get('settled_by'))
    assert '1: Left' in text


@pytest.mark.parametrize("screen,awaiting", [("_focus_list", True), ("toolbar", True), ("toolbar", False),
                                              ("focus_tools", True), ("focus_tools", False)])
def test_wait_ignores_preferences_shortcut_while_narration_advances(virtual_game, monkeypatch, screen, awaiting):
    g = virtual_game('passage-wait')
    g.ev('narration', text='A new trail.')
    if screen == "focus_tools":
        from test_navigation_passage import focus_rows
        rows = focus_rows()
        buttons = [dict(label=r["display_label"], actions=r["action_names"], screen=r["screen"],
                        id=r["id"], index=r["index"]) for r in rows]
        g.ev("screen_content", buttons=buttons, screens=[])
        g.frame(rows, buttons, new=True, status=dict(AFM, line_awaits_click=awaiting))
    else:
        panel(g, 'Options', screen, 'ShowMenu', dict(AFM, line_awaits_click=awaiting))
    poll = g.client.poll
    calls = []

    def next_batch(*args, **kwargs):
        calls.append(None)
        if len(calls) == 2:
            return []
        if len(calls) == 3:
            g.ev('narration', text='Two paths.')
            g.menu('fork', ['Left', 'Right'])
        return poll(*args, **kwargs)
    monkeypatch.setattr(g.client, 'poll', next_batch)
    result, text, _ = call(g.ctx, 'wait', {'timeout': 7})
    assert 'Two paths.' in text and '1: Left' in text, text


def test_a_prompt_or_a_paused_game_is_not_a_playback_shortcut():
    from vnflight.client import _only_playback_shortcuts
    button = dict(screen='_focus_list', actions=['ShowMenu'], label='Next')
    screen = dict(buttons=[button])
    assert _only_playback_shortcuts(screen, dict(playback_status=AFM))
    assert not _only_playback_shortcuts(screen, dict(playback_status=AFM, modal_screens=['menu']))
    assert not _only_playback_shortcuts(screen, dict(playback_status=dict(AFM, pause_reason='decision_controls')))
    assert not _only_playback_shortcuts(dict(buttons=[dict(button, actions=['Return'])]), dict(playback_status=AFM))
    toolbar = [dict(button, screen='toolbar', label=name) for name in ('Log', 'Options')]
    assert _only_playback_shortcuts(dict(buttons=toolbar), dict(playback_status=AFM))
    for guard in (dict(title_showing=True), dict(awaited_screens=['toolbar']),
                  dict(timed_choice={'seconds': 1}), dict(overlay_active=True)):
        assert not _only_playback_shortcuts(dict(buttons=toolbar), dict(playback_status=AFM, **guard))
    for extra in (dict(actions=['Return']), dict(actions=['Return', 'ShowMenu']),
                  dict(screen='map', actions=['ScrollToBottom', 'ShowMenu']),
                  dict(category='map'), dict(modal=True)):
        assert not _only_playback_shortcuts(dict(buttons=toolbar + [dict(button, **extra)]),
                                            dict(playback_status=AFM))


@pytest.mark.parametrize("redraw", [False, True])
def test_act_reads_past_an_auto_forward_redraw_with_a_menu_shortcut(virtual_game, redraw):
    g = virtual_game("shortcut-redraw")
    panel(g, "Route", "routes", "Jump", AFM)
    assert "Route" in call(g.ctx, "state")[1]
    between = dict(AFM, line_awaits_click=False)

    def click(g, command):
        g.ev("command_result", command="act", nonce=command["nonce"], success=True,
             resolved_as="button", click_executed=True, execution_pending=False, label="Route")
        g.ev("narration", text="First page.", mode="nvl")
        panel(g, "Options", "_focus_list", "ShowMenu", AFM if redraw else between)
        if redraw:
            g.after(0.5, lambda: (
                g.ev("narration", text="Second page.", mode="nvl"),
                panel(g, "Options", "_focus_list", "ShowMenu", between),
            ))
        g.after(3.5 if redraw else 3.0, lambda: (
            g.ev("narration", text="A question.", mode="nvl"),
            g.menu("fork", ["Left", "Right"]),
        ))

    g.script["act"] = click
    _, text, _ = call(g.ctx, "act", {"target": "1", "timeout": 12})
    assert text.count("First page.") == text.count("A question.") == 1, text
    assert text.count("Second page.") == int(redraw), text
    assert "1: Left" in text and "No choice yet" not in text, text


def test_a_redraw_requires_positive_evidence_of_a_playback_shortcut():
    from vnflight.handlers import _automatic_passage_frame
    between = dict(AFM, line_awaits_click=False)
    button = dict(screen="_focus_list", source="button", action_names=["ShowMenu"])

    def automatic(*rows, status=between, **extra):
        return _automatic_passage_frame(dict(_data=dict(
            playback_status=status, _interactions=list(rows), **extra)))

    assert automatic(button)
    assert not automatic(button, status=dict(between, native_afm_enabled=False))
    assert not automatic(button, status=dict(between, pause_reason="decision_controls"))
    assert not automatic(button, _live_prompt_screens=["prompt"])
    assert not automatic(button, _overlay_active=True)
    assert not automatic(button, timed_choice={"seconds": 2})
    assert not automatic(dict(button, modal=True))
    assert not automatic(dict(button, action_names=["Return"]))
    assert not automatic(button, dict(button, action_names=["Return"]))
    assert not automatic(dict(button, screen="title"))
    assert not automatic()


@pytest.mark.parametrize("passage,reading,split", [
    (True, False, False), (False, False, False), (False, True, False), (True, False, True), (True, False, "early"), (True, False, "menu"),
    (True, False, "shim-redraw")])
def test_completed_click_before_a_first_line_reads_once_or_names_wait(virtual_game, passage, reading, split):
    g = virtual_game("early-frame")
    label = "[image button, middle center, x320 y240]"
    panel(g, label, "_focus_list", "Jump", AFM)
    assert label in call(g.ctx, "state")[1]

    def click(g, command):
        ack = dict(command="act", nonce=command["nonce"], success=True,
                   resolved_as="button", interaction_type="other", label=label)
        g.ev("command_result", execution_pending=True, **ack)
        g.ev("command_result", execution_pending=False, target_hovered=True,
             click_executed=True, click_render_pending=True, **ack)
        if split == "shim-redraw":
            g.ev("narration", text="The path widens.")
            g.frame(new=True, click_completed_nonce=command["nonce"])
            g.after(2.3, lambda: (
                g.ev("narration", text="A fork."),
                g.menu("fork", ["Left", "Right"]),
            ))
            return
        if split != "menu":
            panel(g, "Options", "_focus_list", "ShowMenu", dict(AFM, line_awaits_click=reading),
                  click_completed_nonce=command["nonce"])
        if not passage:
            return
        first_delay = 0.05 if split in ("early", "menu") else 2.1

        def send_first():
            g.ev("narration", text="The path widens.")
            panel(g, "Options", "_focus_list", "ShowMenu", AFM)
            if split == "menu":
                g.ev("narration", text="A fork.")
                g.menu("fork", ["Left", "Right"])
            else:
                g.after(2.3, lambda: (
                    g.ev("narration", text="A fork."),
                    g.menu("fork", ["Left", "Right"]),
                ))

        g.after(first_delay, send_first)

    g.script["act"] = click
    if split:
        call(g.ctx, "act", {"target": 1, "wait": False})
        result, text, elapsed = call(g.ctx, "wait", {"timeout": 12})
    else:
        result, text, elapsed = call(g.ctx, "act", {"target": 1, "timeout": 12})
    assert result.get("transaction_state") == "settled" and ("Clicked" if split else "Clicked 1") in text, text
    if passage:
        assert text.count("The path widens.") == text.count("A fork.") == 1, text
        assert "1: Left" in text and "No choice yet" not in text, text
    else:
        assert "No choice yet" in text and "wait()" in text, text
        # With no first line the caller's 12 s deadline beats the idle limit.
        assert 10 <= elapsed < 15, elapsed


@pytest.mark.parametrize("image", [False, True])
def test_first_line_probe_requires_an_image_and_no_decision(virtual_game, monkeypatch, image):
    from vnflight import handlers
    g = virtual_game("no-probe")
    label = "[image button, middle center, x320 y240]" if image else "Open"
    panel(g, label, "_focus_list", "Jump", AFM)
    assert label in call(g.ctx, "state")[1]

    def click(g, command):
        ack = dict(command="act", nonce=command["nonce"], success=True,
                   resolved_as="button", interaction_type="other", label=label)
        g.ev("command_result", execution_pending=True, **ack)
        g.ev("command_result", execution_pending=False, target_hovered=True,
             click_executed=True, click_render_pending=True, **ack)
        button = ("Travel", "routes", "Jump") if image else ("Options", "_focus_list", "ShowMenu")
        panel(g, *button, dict(AFM, line_awaits_click=False), click_completed_nonce=command["nonce"])

    waits = []
    real_wait = handlers.handle_wait
    def track(ctx, params):
        waits.append(params)
        return real_wait(ctx, params)

    for _m in (_act_binding_handlers, _act_settle_handlers, _act_handlers):
        monkeypatch.setattr(_m, "handle_wait", track)
    g.script["act"] = click
    result, text, _ = call(g.ctx, "act", {"target": 1, "timeout": 12})
    assert result["transaction_state"] == "settled" and "Clicked 1" in text, text
    assert waits and not any(p.get("_ordinary_only") for p in waits), waits


@pytest.mark.parametrize("lost_reply", [False, True])
@pytest.mark.parametrize("restore_cli", [False, True])
def test_plain_wait_reports_the_submitted_menu_choice_once(virtual_game, restore_cli, lost_reply, tmp_path, monkeypatch):
    g = virtual_game("menu-receipt")
    g.menu("fork", ["Left", "Right"])
    assert "2: Right" in call(g.ctx, "wait", {"timeout": 3})[1]

    def choose(g, command):
        # A menu returns its value without a button's click_executed flag.
        ack = dict(command="act", nonce=command["nonce"], success=True)
        g.ev("command_result", execution_pending=True, resolved_as="choice", label="Right", **ack)
        g.ev("command_result", execution_pending=False, **ack)
        g.ev("choice_resolved", request_id="fork")
        g.ev("narration", text="The path widens.")
        g.menu("crossing", ["Right", "Stop"])

    g.script["act"] = choose
    if lost_reply:
        # The bridge took the act but its reply never arrived: the client resends it.
        post, answers = g.client._post, []

        def lose_first(*args, **kwargs):
            answers.append(post(*args, **kwargs))
            return (0, {"error": "timed out"}) if len(answers) == 1 else answers[-1]

        monkeypatch.setattr(g.client, "_post", lose_first)
    pending, text, _ = call(g.ctx, "act", {"target": "2", "wait": False})
    assert pending["transaction_state"] == "accepted" and "Selected" not in text
    assert pending.get("deduplicated") or not lost_reply
    if restore_cli:
        from vnflight import cli, handlers
        from vnflight.client import BridgeClient
        from vnflight.lib import ClientState
        args = cli.build_parser().parse_args(["wait"])
        cli._save_session(g.client, args, ClientState(str(tmp_path)), strict=True)
        fresh = BridgeClient(g.client.bridge_url, credential=g.client.credential)
        monkeypatch.setattr(cli, "_select_cli_session", lambda *_: fresh)
        g.ctx = handlers.HandlerContext(cli._make_session(args, ClientState(str(tmp_path))))
    result, text, _ = call(g.ctx, "wait", {"timeout": 4})
    assert result.get("action_nonce") == pending["action_nonce"], text
    assert text.count("Selected 2: Right") == 1, text
    assert "The path widens." in text and "1: Right" in text
    assert "Selected" not in call(g.ctx, "wait", {"timeout": 2})[1]


def test_debug_wait_names_the_screen_exit_in_both_frontends(virtual_game, monkeypatch, capsys):
    import argparse
    import json
    from vnflight import cli, mcp

    g = virtual_game("screen-exit")
    panel(g, "Route", "routes", "Return", AFM)
    poll = g.client.poll
    monkeypatch.setattr(g.client, "poll", lambda *a, **kw: poll(timeout=0))
    result, _, _ = call(g.ctx, "wait", {"timeout": 5, "format": "json"})
    cli._emit_cli_result(argparse.Namespace(json=True, debug_json=True, quiet=False),
                         result, json_tool="wait")
    for raw in (capsys.readouterr().out, mcp._mcp_result_text("wait", {"format": "debug"}, result, "text")):
        data = json.loads(raw)
        assert data["stop_reason"] == "screen_buttons" and data["ended_by"] == "decision", data
        assert "_wait_stop_reason" not in data


@pytest.mark.parametrize("reason", ["dialogue_links", "held_for_advance", None])
def test_advance_reads_through_a_held_line(virtual_game, reason, monkeypatch):
    from vnflight import presentation_lane
    flush = presentation_lane._merge_passive_overlay_text
    flushed = []
    def tracked(*args, **kwargs):
        flushed.append(True)
        return flush(*args, **kwargs)
    monkeypatch.setattr(presentation_lane, "_merge_passive_overlay_text", tracked)
    from scripted_game import HELD
    g = virtual_game("advance")
    g.ev("context", context="in_game")
    g.ev("narration", text="Still unread.")
    g.frame(status=dict(HELD, pause_reason=reason), new=True)

    def advance(g, command):
        g.ev("command_result", command="advance", nonce=command["nonce"],
             success=True, execution_applied=True)
        g.after(0.12, lambda: (
            g.ev("narration", text="Past the old line."),
            g.menu("fork", ["Left", "Right"]),
        ))
    g.script["advance"] = advance
    result, text, _ = call(g.ctx, "advance", {"timeout": 5})
    assert result.get("success") and text.count("Past the old line.") == 1, text
    assert "Still unread." in text and not result.get("unread_story"), result
    assert flushed == [True]
    assert "were waiting to be delivered" in text, text
    assert "1: Left" in text, text


@pytest.mark.parametrize("replaced", [False, True])
def test_extra_button_drawn_at_final_menu_read(virtual_game, monkeypatch, replaced):
    from vnflight import handlers
    g = virtual_game("trade")
    panel(g, "Trade", "topics", "Jump", AFM)
    call(g.ctx, "state")
    def click(g, command):
        g.ev("command_result", command="act", nonce=command["nonce"], success=True,
             resolved_as="button", click_executed=True, execution_pending=False, label="Trade")
        g.ev("narration", text="The offer.")
        g.menu("offer", ["Decline"])
    g.script["act"] = click
    bind = handlers._bind_returned_pending
    def draw_before_bind(ctx, result, **kwargs):
        if handlers._pending_request_id(result) == "offer" and not drawn:
            drawn.append(True)
            button = dict(id="shop:take", screen="shop", index=2, label="Take", actions=["Return"])
            row = dict(id=button["id"], display_label="Take", source="button", screen="shop",
                       type="other", index=2, action_names=["Return"], disabled=False)
            if replaced:
                g.ev("choice_withdrawn", id="offer", request_id="offer")
                g.menu("other", ["Decline"], extra_inter=[row], extra_btn=[button])
            else:
                g.frame(list(g.state.pending_request["interactions"]) + [row], [button],
                        choices=["Decline"], choice_request_id="offer")
        return bind(ctx, result, **kwargs)
    drawn = []
    monkeypatch.setattr(_act_handlers, "_bind_returned_pending", draw_before_bind)
    result, text, _ = call(g.ctx, "act", {"target": "1", "timeout": 7})
    assert drawn and text.count("The offer.") == 1, text
    assert ("2: Take" in text) is not replaced, text
    if not replaced:
        clicked = []
        def take(g, command):
            clicked.append(True)
            g.ev("command_result", command="act", nonce=command["nonce"], success=True,
                 resolved_as="button", click_executed=True, execution_pending=False, label="Take")
        g.script["act"] = take
        _, reply, _ = call(g.ctx, "act", {"target": "2", "wait": False})
        g.clock.sleep(0.05)
        assert clicked, reply
        assert "shop:take" in str(g.log[-1]), g.log[-1]
