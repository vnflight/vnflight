"""A wait after a load that shows a custom-screen decision is as quick as after state().

Echoes' terminal menu is a screen of buttons with no menu request. state()
and act replies, like load, should let the next wait confirm a matching
decision on its first live read, including the called modal's own buttons.
"""
import pytest

from scripted_game import call, game, running_bridge  # noqa: F401

ROWS = [dict(id="terminal:%s" % n, index=i, source="button", type="other", screen="terminal_choice",
             display_label=n, action_names=["Return"], action_strs=["Return %s" % n])
        for i, n in enumerate(("Toolkit", "Equations"), 1)]
BUTTONS = [dict(id=r["id"], screen="terminal_choice", label=r["display_label"], actions=["Return"],
                action_strs=r["action_strs"], index=r["index"]) for r in ROWS]
SCREEN = dict(screens=["terminal_choice"], texts=[], main_menu=False, buttons=BUTTONS,
              interactions=ROWS, modal_screens=[], choices_covered=False)


def show_terminal(g):
    g.ev("screen_content", **SCREEN)
    g.frame(ROWS, BUTTONS, new=True, awaited_screens=["terminal_choice"])


@pytest.mark.parametrize("modal", [False, True])
def test_wait_confirms_a_shown_screen_on_the_first_poll(game, monkeypatch, modal):  # noqa: F811
    g = game("load-screen")
    # Echoes' called modal covers native choices, including when there is
    # no native menu. Its own Return buttons are the current decision.
    rows = [dict(r, type="choice", category="choices") for r in ROWS] if modal else ROWS
    screen = dict(SCREEN, interactions=rows, choices_covered=modal,
                  modal_screens=["terminal_choice"] if modal else [])
    frame = dict(interactions=rows, screen_buttons=BUTTONS, awaited_screens=["terminal_choice"],
                 modal_screens=screen["modal_screens"], choices_covered=modal, overlay_active=modal)
    g.ev("narration", text="The terminal waits.")
    g.ev("screen_content", **screen)
    g.ev("game_state", interaction_serial=g.serial, **frame)
    call(g.ctx, "wait", {"timeout": 20})
    _, text, _ = call(g.ctx, "state")
    assert "Toolkit" in text, text
    idle_reads = []
    get = g.client._get

    def counted_get(path, *args, **kwargs):
        code, data = get(path, *args, **kwargs)
        if path == "/state" and code == 200 and isinstance(data, dict) and data.get("transcript") == []:
            idle_reads.append(path)
        return code, data

    monkeypatch.setattr(g.client, "_get", counted_get)
    _, text, _ = call(g.ctx, "wait", {"timeout": 20})
    assert "Toolkit" in text, text
    after_state = len(idle_reads)

    def load(game, command):
        nonce = command["nonce"]
        game.ev("game_resumed", reason="load", restore_id="restore", command_nonce=nonce)
        game.ev("command_result", command="load", nonce=nonce, success=True, slot="1-terminal",
                restore_id="restore", presentation_ready=False)
        game.serial += 1
        game.ev("load_ready", restore_id="restore", command_nonce=nonce,
                screen_content=screen,
                game_state=dict(frame, interaction_serial=game.serial),
                pending_request=None)
    g.script["load"] = load
    _, text, _ = call(g.ctx, "load", {"slot": "1-terminal"})
    assert "Toolkit" in text, text
    idle_reads.clear()
    _, text, _ = call(g.ctx, "wait", {"timeout": 20})
    assert "Toolkit" in text, text
    # A fixed number of live confirmations, independent of host speed.
    after_load = len(idle_reads)
    idle_reads.clear()
    _, text, _ = call(g.ctx, "wait", {"timeout": 20})
    assert "Toolkit" in text, text
    counts = (after_state, after_load, len(idle_reads))
    assert all(0 < count <= 4 for count in counts), counts


@pytest.mark.parametrize("modals,awaited", [
    (["other"], ["terminal_choice"]),             # a different modal covers the decision
    (["other"], ["other"]),                       # only the underlying screen has buttons
    (["terminal_choice", "other"], ["terminal_choice"]),
    (["terminal_choice"], []),                    # a transient panel
])
def test_cover_does_not_promote_underlying_buttons(game, modals, awaited):
    g = game("covered-buttons")
    g.ev("screen_content", **dict(SCREEN, choices_covered=True, modal_screens=modals))
    g.frame(ROWS, BUTTONS, new=True, modal_screens=modals, choices_covered=True,
            awaited_screens=awaited)
    call(g.ctx, "state")
    data = g.client.state()
    assert g.client._same_delivered_screen(data["screen"])
    assert not g.client._shown_screen_still_awaits_action(data)


def test_a_topic_frame_after_input_story_ends_the_internal_wait(game):  # noqa: F811
    g = game("input-topic-frame")
    rows = [dict(row, category="topics", type="topic", action_names=["Jump"]) for row in ROWS]
    buttons = [dict(row, category="topics", actions=["Jump"]) for row in BUTTONS]
    g.ev("screen_content", **dict(SCREEN, buttons=buttons, interactions=rows))
    g.ev("narration", text="The answer opens two topics.")
    g.frame(rows, buttons, new=True)
    observed = g.client.wait(timeout=20, min_wait=1)
    assert observed.stop_reason == "decision", observed.stop_reason
    assert any(row.get("text") == "The answer opens two topics." for row in observed.events)


def test_a_screen_frame_cannot_jump_unread_story_or_revive_stale_buttons():
    from vnflight.client import _read_through_screen_decision
    row = dict(ROWS[0], type="topic")
    frame = {"_seq": 4, "interactions": [row], "_shim_instance": "active", "timeline_serial": 2}
    screen = {"buttons": BUTTONS, "_shim_instance": "active", "timeline_serial": 2}
    snapshot = {"game_state": frame, "screen": screen, "transcript": []}
    assert _read_through_screen_decision(snapshot, 3, 3)
    assert _read_through_screen_decision(dict(snapshot, game_state=dict(frame, _text_follows=5)), 5, 5)
    for change in ({"transcript": [{"type": "narration", "_seq": 4}]}, {"transcript_floor": 5},
                   {"screen": dict(screen, _shim_instance="previous")}, {"game_state": dict(frame, _seq=2)},
                   {"game_state": dict(frame, interactions=[dict(row, id="replacement")])},
                   {"game_state": dict(frame, interactions=[dict(row, disabled=True)])},
                   {"game_state": dict(frame, interactions=[dict(row, is_caption=True)])},
                   {"screen": dict(screen, buttons=[dict(BUTTONS[0], caption=True)])}):
        assert not _read_through_screen_decision(dict(snapshot, **change), 3, 3)


@pytest.mark.parametrize("kind", ["hud", "cleared", "disabled", "story", "rebound"])
def test_a_screen_hint_does_not_cut_off_the_next_exchange(game, monkeypatch, kind):
    g = game("shown-" + kind)
    if kind == "hud":
        rows = [dict(ROWS[0], type="nav", category="navigation", action_names=["ShowMenu"])]
        buttons = [dict(BUTTONS[0], category="navigation", actions=["ShowMenu"])]
        g.ev("screen_content", **dict(SCREEN, buttons=buttons, interactions=rows))
        g.frame(rows, buttons, new=True)
    else:
        show_terminal(g)
    assert "Toolkit" in call(g.ctx, "state")[1]
    if kind == "cleared":
        g.frame(new=True)
    elif kind == "disabled":
        g.frame([dict(r, disabled=True) for r in ROWS], [dict(b, disabled=True) for b in BUTTONS],
                new=True, awaited_screens=["terminal_choice"])
    elif kind == "story":
        g.ev("narration", text="First line.")
    elif kind == "rebound":
        g.frame([dict(r, action_strs=["Return another"]) for r in ROWS], BUTTONS,
                new=True, awaited_screens=["terminal_choice"])

    # Queue the next question during the ordinary idle poll. A shortcut
    # based only on the old screen scrape returns before this read.
    get = g.client._get
    empty = []

    def observed(path, *args, **kwargs):
        if path == "/state" and kwargs.get("params") is not None and "transcript" not in kwargs["params"]:
            if len(empty) == 3:
                g.ev("narration", text="Next question.")
                g.menu("next", ["East", "West"])
            empty.append(path)
        return get(path, *args, **kwargs)

    monkeypatch.setattr(g.client, "_get", observed)
    _, text, _ = call(g.ctx, "wait", {"timeout": 10})
    assert "Next question." in text and "East" in text, text


@pytest.mark.parametrize("change", ["story", "held", "cleared"])
@pytest.mark.parametrize("modal", [False, True])
def test_fast_poll_rechecks_the_decision_after_pending_reads(game, monkeypatch, change, modal):
    g = game("pending-" + change)
    if modal:
        coverage = dict(choices_covered=True, modal_screens=["terminal_choice"])
        g.ev("screen_content", **dict(SCREEN, **coverage))
        g.frame(ROWS, BUTTONS, new=True, awaited_screens=["terminal_choice"], **coverage)
    else:
        show_terminal(g)
    assert "Toolkit" in call(g.ctx, "state")[1]
    get = g.client._get
    reads = []

    def observed(path, *args, **kwargs):
        if path == "/status" and not reads:
            # The first short poll has just seen the unchanged terminal.
            if change == "story":
                g.ev("narration", text="New question.")
            elif change == "held":
                g.frame(ROWS, BUTTONS, new=True, awaited_screens=["terminal_choice"], _text_follows=5)
            else:
                g.frame(new=True)
            reads.append(path)
        if path == "/state" and reads:
            # Only the following poll will get the rest of the exchange.
            if len(reads) == 2:
                g.ev("narration", text="More story.")
                g.menu("next", ["East", "West"])
            reads.append(path)
        return get(path, *args, **kwargs)

    monkeypatch.setattr(g.client, "_get", observed)
    _, text, _ = call(g.ctx, "wait", {"timeout": 9})
    assert "More story." in text and "East" in text, text
    if change == "story":
        assert text.index("New question.") < text.index("More story.")


@pytest.mark.parametrize("when", ["before_read", "during_hold"])
def test_new_topics_do_not_end_input_wait_ahead_of_their_story(game, monkeypatch, when):
    from vnflight import client
    from types import SimpleNamespace

    g = game("topics-" + when)
    rows = [dict(row, category="topics", type="topic", action_names=["Jump"]) for row in ROWS]
    buttons = [dict(row, category="topics", actions=["Jump"]) for row in BUTTONS]
    g.frame(new=True)
    g.client.state()
    g.ev("narration", text="First line.")
    now = [0.0]
    get = g.client._get
    published = []

    def observed(path, *args, **kwargs):
        if path == "/status" and now[0] >= 5 and not published:
            g.ev("screen_content", **dict(SCREEN, buttons=buttons, interactions=rows))
            g.frame(rows, buttons, new=True, _text_follows=5)
            published.append(path)
            if when == "before_read":
                g.ev("narration", text="Next question.")
        elif path == "/state" and published and when == "during_hold":
            if len(published) == 2:
                g.ev("narration", text="Next question.")
            published.append(path)
        return get(path, *args, **kwargs)

    monkeypatch.setattr(g.client, "_get", observed)
    monkeypatch.setattr(client, "time", SimpleNamespace(
        sleep=lambda delay: now.__setitem__(0, now[0] + delay),
        monotonic=lambda: now[0], time=client.time.time))
    result = g.client.wait(timeout=21, min_wait=5)
    assert [row.get("text") for row in result.events if row.get("type") == "narration"] == [
        "First line.", "Next question."]
    assert result.stop_reason == "decision"


def test_a_repaint_is_not_a_new_topic_decision(game, monkeypatch):
    from vnflight import client
    from types import SimpleNamespace

    g = game("topic-repaint")
    rows = [dict(row, category="topics", type="topic", action_names=["Jump"]) for row in ROWS]
    buttons = [dict(row, category="topics", actions=["Jump"]) for row in BUTTONS]
    g.ev("screen_content", **dict(SCREEN, buttons=buttons, interactions=rows))
    g.frame(rows, buttons, new=True)
    g.client.poll(timeout=0.1)
    g.client.state()
    g.ev("narration", text="One moment.")
    g.frame(rows, buttons)
    now = [0.0]

    def sleep(delay):
        now[0] += delay
        if now[0] >= 13 and not g.state.pending_request:
            g.ev("narration", text="Next question.")
            g.menu("next", ["East", "West"])

    monkeypatch.setattr(client, "time", SimpleNamespace(
        sleep=sleep, monotonic=lambda: now[0], time=client.time.time))
    observed = g.client.wait(timeout=21, min_wait=5)
    assert any(row.get("text") == "Next question." for row in observed.events), observed


def test_input_handler_keeps_the_prompt_boundary_across_hook_polling(game, monkeypatch):
    from types import SimpleNamespace
    from vnflight import client, handlers
    from vnflight.settle import poll_preserving_events

    g = game("hook-topics")
    g.frame(custom_commands=["after_input_text"])
    g.client.state()
    before = g.client.last_decision_state["game_state"]["interaction_serial"]
    observed = []
    wait = g.client.wait

    def submit(text, **kwargs):
        rows = [dict(row, category="topics", type="topic", action_names=["Jump"]) for row in ROWS]
        buttons = [dict(row, category="topics", actions=["Jump"]) for row in BUTTONS]
        g.ev("screen_content", **dict(SCREEN, buttons=buttons, interactions=rows))
        g.ev("narration", text="The answer opens two topics.")
        g.frame(rows, buttons, new=True, custom_commands=["after_input_text"])
        return dict(success=True, confirmed=True, value=text)

    def hook(ctx, command, *args, **kwargs):
        assert command == "after_input_text"
        poll_preserving_events(g.client)
        return dict(success=True)

    def observe(**kwargs):
        serial = g.client.last_decision_state["game_state"]["interaction_serial"]
        assert g.client._prefetched_events
        # Charge the decision loop for its own delays, not loopback scheduling.
        # Keep the real hook, prefetched narration and frame reads.
        now = client.time.monotonic()

        def sleep(delay):
            nonlocal now
            now += delay

        with monkeypatch.context() as patch:
            patch.setattr(client, "time", SimpleNamespace(
                sleep=sleep, monotonic=lambda: now, time=client.time.time))
            result = wait(**kwargs)
        observed.append((serial, result.stop_reason))
        return result

    monkeypatch.setattr(g.client, "input_text", submit)
    from vnflight import navigation_handlers as _navigation_handlers
    monkeypatch.setattr(_navigation_handlers, "_run_transport_bounded_command", hook)
    monkeypatch.setattr(g.client, "wait", observe)
    result = handlers.handle_input_text(g.ctx, dict(text="open", timeout=8))
    assert observed == [(before, "decision")], observed
    assert "The answer opens two topics." in result["wait"]["text"]


@pytest.mark.parametrize("blocked", [dict(disabled=True), dict(hidden=True), dict(is_caption=True),
                                     dict(sensitive=False), dict(enabled=False)])
def test_topics_becoming_available_after_a_menu_are_new_decisions(blocked):
    from vnflight.action_surface import has_new_actionable_choice_button
    from vnflight.bridge import GameState
    row = dict(ROWS[0], type="topic")
    before = {"interactions": [dict(row, **blocked)]}
    old = GameState._action_screen_signature(before)
    for label in ("Leave", "Toolkit"):
        request = dict(before, type="choice_request", choices=[label])
        prior = GameState._action_request_signature(request)
        assert has_new_actionable_choice_button({"interactions": [row]}, old, prior) == (label == "Leave")


@pytest.mark.parametrize("flag", ["hidden", "caption", "is_caption", "disabled"])
@pytest.mark.parametrize("source", ["both", "interaction", "button"])
def test_projection_keeps_unavailable_topics_out_of_the_decision(flag, source):
    from vnflight import format as vf, handlers
    row = dict(ROWS[0], category="topics", type="topic")
    button = dict(BUTTONS[0], category="topics")
    if source != "button":
        row[flag] = True
    if source != "interaction":
        button[flag] = True
    data = vf.build_state_data(dict(status="running",
        game_state=dict(interactions=[row], screen_buttons=[button])))
    reply = dict(ok=True, success=True, text="[N] Still going.", _data=data)
    handlers._mark_story_only_act_result_continues(reply)
    assert reply.get("story_continues"), data
    assert not handlers._rendered_game_controls(reply)
    if flag == "hidden":
        assert not data.get("buttons")
    else:
        assert data["buttons"][0]["disabled"]


def test_ordinary_wait_rechecks_a_mark_first_seen_at_the_idle_read(game, monkeypatch):
    g = game("late-text")
    g.ev("narration", text="The lesson ends.")
    pending, get = g.client._poll_pending, g.client._get
    checks = []
    sent = []

    def publish(*args, **kwargs):
        result = pending(*args, **kwargs)
        checks.append(result)
        # One check after narration, two after the idle poll.
        if len(checks) == 3:
            g.ev("screen_content", **SCREEN)
            g.frame(ROWS, BUTTONS, new=True, awaited_screens=["terminal_choice"], _text_follows=3)
        return result

    def send_question(path, **kwargs):
        code, data = get(path, **kwargs)
        if path == "/state" and (data.get("game_state") or {}).get("_text_follows") and not sent:
            sent.append(True)
            g.ev("screen_text", texts=["Where next?"], screens=["terminal_choice"])
        return code, data

    monkeypatch.setattr(g.client, "_poll_pending", publish)
    monkeypatch.setattr(g.client, "_get", send_question)
    _, reply, _ = call(g.ctx, "wait", {"timeout": 18})
    assert sent and "Where next?" in reply and "Toolkit" in reply, reply
    assert reply.index("Where next?") < reply.index("Toolkit")


def _draw_page(g, main, expanded=False):
    screen = 'notice'
    labels = ['Fold' if expanded else 'Expand', 'Close']
    lines = ['Header', 'Introduction']
    if expanded:
        lines += ['First entry', 'Second entry']
    rows = [dict(id=screen + ':' + label, display_label=label, source='button',
                 type='other', screen=screen, action_names=['SetScreenVariable'], index=i,
                 action_strs=['SetScreenVariable expanded=' + str(expanded)], binding_revision=g.serial)
            for i, label in enumerate(labels, 1)]
    buttons = [dict(id=r['id'], screen=screen, label=r['display_label'], index=r['index'],
                    actions=r['action_names'], action_strs=r['action_strs']) for r in rows]
    g.ev('screen_content', interactions=rows, buttons=buttons, screens=[screen], texts=lines,
         modal_screens=[], main_menu=main, title_showing=False)
    g.ev('screen_text', texts=lines[2:] if expanded else lines, screens=[screen])
    g.frame(rows, buttons, new=True, modal_screens=[], awaited_screens=[screen],
            modal_texts_by_screen={screen: lines})


@pytest.mark.parametrize("main", [True, False])
def test_expansion_shows_the_page_once_with_its_heading_first(game, main):
    g = game("entry")
    _draw_page(g, main)
    assert 'Expand' in call(g.ctx, "wait", {"timeout": 3})[1]

    def click(g, command):
        g.ev('command_result', command='act', nonce=command['nonce'], success=True,
             resolved_as='button', execution_pending=False, click_executed=True, label='Expand')
        _draw_page(g, main, expanded=True)

    g.script["act"] = click
    _, text, _ = call(g.ctx, 'act', {'target': '1', 'timeout': 8})
    assert "title screen" not in text, text
    assert text.count("First entry") == text.count("Second entry") == 1, text
    assert text.index("Header") < text.index("First entry") < text.index("Fold"), text


@pytest.mark.parametrize("change", ["none", "replacement", "unread"])
def test_cli_rechecks_the_exact_called_page_before_shortening_wait(game, tmp_path, monkeypatch, change):
    from argparse import Namespace
    from vnflight import cli
    from vnflight.client import BridgeClient
    from vnflight.lib import ClientState

    g = game("page-resume")
    _draw_page(g, False)
    call(g.ctx, "wait", {"timeout": 3})
    assert "Expand" in call(g.ctx, "state")[1]
    cli._save_session(g.client, Namespace(), ClientState(str(tmp_path)))
    if change == "replacement":
        _draw_page(g, False)
    if change == "unread":
        g.ev("narration", text="Fresh update.")
    fresh = BridgeClient(g.client.bridge_url, credential=g.client.credential)
    monkeypatch.setattr(cli, "_select_cli_session", lambda *_: fresh)
    restored = cli._make_session(Namespace(), ClientState(str(tmp_path)))
    if change == "unread":
        assert "Fresh update." in call(cli._cli_context(restored), "wait", {"timeout": 3})[1]
    else:
        assert restored._same_delivered_screen(restored.state()["screen"]) == (change == "none")
