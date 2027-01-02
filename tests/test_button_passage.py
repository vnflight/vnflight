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


AUTO_ON = dict(actions=['SetField'], action_strs=['SetField field=afm_enable value=True'], playback_control=True)
AUTO_TOGGLE = dict(actions=['ToggleField'], action_strs=['ToggleField field=afm_enable'], playback_control=True)


def toolbar(g, screen, auto, status, **frame):
    """A game's own quick menu: Back, Auto, Save, Load and Settings."""
    menu = lambda page: dict(actions=['ShowMenu'], action_strs=['ShowMenu screen=' + page])
    specs = [('BACK', dict(actions=['Rollback'], action_strs=['Rollback']))] if screen == '_focus_list' else []
    specs += [('AUTO', auto), ('SAVE', menu('save')), ('LOAD', menu('load')), ('SETTINGS', menu('preferences'))]
    rows, buttons = [], []
    for index, (label, action) in enumerate(specs, 1):
        same = dict(id=screen + ':' + label, screen=screen, index=index, action_strs=action['action_strs'],
                    is_selected=label == 'AUTO')
        if action.get('playback_control'):
            same['playback_control'] = True
        rows.append(dict(same, display_label=label, source='button', disabled=False, binding_revision=g.serial,
                         action_names=action['actions'], type='nav' if action['actions'] == ['ShowMenu'] else 'other'))
        buttons.append(dict(same, label=label, is_disabled=False, actions=action['actions']))
    g.ev('screen_content', interactions=rows, buttons=buttons, screens=[screen])
    g.frame(rows, buttons, new=True, status=status, **frame)


@pytest.mark.parametrize("screen", ["_focus_list", "toolbar"])
@pytest.mark.parametrize("auto", [AUTO_ON, AUTO_TOGGLE, dict(actions=['Skip'], action_strs=['Skip'], playback_control=True)])
def test_one_wait_reads_past_a_games_own_auto_button(virtual_game, screen, auto):
    # Preference("auto-forward", "enable") is a SetField, not a ToggleField:
    # each page of a game with that button used to end the wait.
    g = virtual_game('own-toolbar')
    between = dict(AFM, line_awaits_click=False)

    def page(n):
        g.ev('narration', text='Page %d.' % n)
        toolbar(g, screen, auto, AFM)
        if n < 9:
            g.after(6.0, lambda: toolbar(g, screen, auto, between))
            g.after(7.0, lambda: page(n + 1))
        else:
            g.after(7.0, lambda: (g.ev('narration', text='A fork.'), g.menu('fork', ['Left', 'Right'])))
    page(1)
    _, text, _ = call(g.ctx, 'wait', {'timeout': 200})
    assert all('Page %d.' % n in text for n in range(1, 10)), text
    assert '1: Left' in text, text


@pytest.mark.parametrize("screen", ["_focus_list", "toolbar"])
@pytest.mark.parametrize("lead", ["line", "redraw"])
def test_an_act_reads_past_a_games_own_auto_button(virtual_game, screen, lead):
    # The opening act used to end at its first line, offering "1: AUTO".
    g = virtual_game('own-toolbar-act')
    panel(g, 'Route', 'routes', 'Jump', AFM)
    assert 'Route' in call(g.ctx, 'state')[1]
    between = dict(AFM, line_awaits_click=False)

    def page(n):
        g.ev('narration', text='Page %d.' % n)
        toolbar(g, screen, AUTO_ON, AFM)
        if n < 6:
            g.after(6.0, lambda: toolbar(g, screen, AUTO_ON, between))
            g.after(7.0, lambda: page(n + 1))
        else:
            g.after(7.0, lambda: (g.ev('narration', text='A fork.'), g.menu('fork', ['Left', 'Right'])))

    def click(g, command):
        g.ev('command_result', command='act', nonce=command['nonce'], success=True, resolved_as='button',
             click_executed=True, execution_pending=False, label='Route')
        if lead == "redraw":
            toolbar(g, screen, AUTO_ON, between)
            g.after(0.7, lambda: page(1))
        else:
            page(1)
    g.script['act'] = click
    _, text, _ = call(g.ctx, 'act', {'target': '1', 'timeout': 200})
    assert all('Page %d.' % n in text for n in range(1, 7)), text
    assert '1: Left' in text, text


@pytest.mark.parametrize("asks", [
    None, "awaited_screens", "modal_screens", "overlay_active", "timed_choice", "title_showing", "off", "held", "request"])
def test_auto_is_listed_as_navigation_only_while_the_story_plays(asks):
    # Beside a real question the button can be one of the answers.
    from vnflight.action_surface import with_playback_navigation
    auto = dict(AUTO_ON, id='toolbar:AUTO', screen='toolbar')
    other = dict(actions=['SetField'], action_strs=AUTO_ON['action_strs'], id='toolbar:Fly', screen='toolbar')
    status = dict(AFM)
    if asks == "off":
        status.update(auto_advance_requested=False, native_afm_enabled=False)
    if asks == "held":
        status.update(pause_reason='held_for_advance')
    raw = dict(game_state=dict(playback_status=status, interactions=[auto, other], screen_buttons=[auto, other]),
               screen=dict(buttons=[auto, other]), pending_request={'id': 'r'} if asks == "request" else None)
    if asks and asks not in ("off", "held", "request"):
        raw['game_state'][asks] = ['toolbar']
    shown = with_playback_navigation(raw)
    for rows in (shown['game_state']['interactions'], shown['game_state']['screen_buttons'], shown['screen']['buttons']):
        assert rows[0].get('category') == (None if asks else 'navigation')
        assert 'category' not in rows[1]
    assert 'category' not in auto  # The bridge's own snapshot stays as it was.


def test_a_games_own_auto_button_still_answers_to_its_name(virtual_game):
    g = virtual_game('own-toolbar-click')
    g.ev('narration', text='Page 1.')
    toolbar(g, 'toolbar', AUTO_ON, AFM)
    call(g.ctx, 'wait', {'timeout': 3})
    text = call(g.ctx, 'state')[1]
    assert 'AUTO' in text and '1: AUTO' not in text, text
    clicked = []

    def click(g, command):
        clicked.append(command['args'].get('id') or command['args'].get('expected_interaction', {}).get('id'))
        g.ev('command_result', command='act', nonce=command['nonce'], success=True, resolved_as='button',
             click_executed=True, execution_pending=False, label='AUTO')
    g.script['act'] = click
    call(g.ctx, 'act', {'target': 'AUTO', 'timeout': 5})
    assert clicked == ['toolbar:AUTO']


def test_a_mark_the_current_frame_no_longer_carries_does_not_hide_a_button(virtual_game):
    # The game rebinds the same Auto button to its own state; the cached
    # screen still carries the mark from before.
    from vnflight.client import _only_playback_shortcuts
    cached = dict(AUTO_ON, id='toolbar:AUTO', screen='toolbar', label='AUTO')
    rebound = {key: value for key, value in cached.items() if key != 'playback_control'}
    assert _only_playback_shortcuts(dict(buttons=[cached]), dict(playback_status=AFM, screen_buttons=[cached]))
    assert not _only_playback_shortcuts(dict(buttons=[cached]), dict(playback_status=AFM, screen_buttons=[rebound]))
    g = virtual_game('rebound')
    g.ev('narration', text='The door opens.')
    toolbar(g, 'toolbar', AUTO_ON, AFM)
    own = dict(rebound, index=1, is_disabled=False)
    row = dict(id=own['id'], screen='toolbar', index=1, display_label='AUTO', source='button', type='other',
               action_names=own['actions'], action_strs=own['action_strs'], disabled=False, binding_revision=9)
    g.frame([row], [own], new=True, status=AFM)
    g.after(9.0, lambda: (g.ev('narration', text='The door shuts.'), g.menu('end', ['North', 'South'])))
    _, text, _ = call(g.ctx, 'wait', {'timeout': 30})
    assert '1: AUTO' in text and 'North' not in text, text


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
    own_auto = [dict(AUTO_ON, screen='toolbar', label='AUTO'), dict(AUTO_TOGGLE, screen='toolbar', label='Auto')]
    assert _only_playback_shortcuts(dict(buttons=toolbar + own_auto), dict(playback_status=AFM))
    # A game's own Skip class, or its own afm_enable field, looks the same.
    for other in (dict(actions=['Skip'], action_strs=['Skip']),
                  dict(actions=['SetField'], action_strs=['SetField field=afm_enable value=True']),
                  dict(actions=['SetField', 'Jump'], action_strs=['SetField field=afm_enable value=True', 'Jump end']),
                  dict(actions=['Skip', 'Return'], action_strs=['Skip', 'Return'])):
        row = dict(other, screen='toolbar', label='AUTO')
        assert not _only_playback_shortcuts(dict(buttons=toolbar + [row]), dict(playback_status=AFM)), other
    # Shown on a screen the game waits on, the button is one of its answers.
    assert not _only_playback_shortcuts(dict(buttons=own_auto, awaited_screens=['toolbar']), dict(playback_status=AFM))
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


@pytest.mark.parametrize("decision", [False, True])
@pytest.mark.parametrize("image", [False, True])
def test_a_click_reads_on_only_while_nothing_answers_it(virtual_game, monkeypatch, image, decision):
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
        button = ("Travel", "routes", "Jump") if decision else ("Options", "_focus_list", "ShowMenu")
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
    assert waits and any(p.get("_ordinary_only") for p in waits) is not decision, waits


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
    assert "were waiting to be delivered" not in text, text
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
