"""A wait's story hand-back never says "No choice yet" beside shown choices.

On Long Live the Queen's weekend map (a category of buttons, no menu
request) a wait that the story window ended listed the activities and
still said "No choice yet; call wait() to continue." The hand-back hint now
follows the same rule as the act's: a game control in the reply is a
decision, so the reply carries no invitation to wait for one.
"""
from vnflight import act_binding_handlers as _act_binding_handlers, act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
import threading
import time

import pytest

from vnflight import handlers, settle, wait_handlers
from scripted_game import _travel_rows, call, game, running_bridge, virtual_clock, virtual_game  # noqa: F401


@pytest.mark.parametrize("controls", [True, False])
def test_the_story_window_hint_is_left_out_when_controls_are_shown(game, monkeypatch, controls):  # noqa: F811
    monkeypatch.setattr(handlers, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(_act_settle_handlers, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(wait_handlers, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(settle, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    g = game("handback-%s" % controls)
    g.ev("narration", text="A fork.")
    g.menu("m1", ["Left", "Right"])
    call(g.ctx, "wait", {"timeout": 3})
    g.ev("choice_resolved", request_id="m1", id="m1", label="Left", resolved_by="player")
    assert not g.state.pending_request
    rows, buttons = _travel_rows("castle")
    cats = {"castle": {"header": "CASTLE", "compact": False}}
    if controls:
        g.frame(rows, buttons, new=True, button_categories=cats, awaited_screens=["travel"])
    else:
        g.frame(new=True)
    stop = threading.Event()

    def story():
        for n in range(20):
            if stop.wait(0.2):
                return
            g.ev("narration", text="Line %d." % n)
    writer = threading.Thread(target=story)
    writer.start()
    try:
        result, text, _ = call(g.ctx, "wait", {"timeout": 30})
    finally:
        stop.set()
        writer.join()
    assert "Line 0." in text, text
    if controls:
        assert "Lake" in text, text
        assert "No choice yet" not in text, text
        assert not result.get("story_continues")
    else:
        assert "No choice yet" in text, text
        assert result.get("story_continues")


@pytest.mark.parametrize("case", ["disabled", "compact"])
def test_only_a_selectable_game_control_suppresses_the_hand_back(game, monkeypatch, case):  # noqa: F811
    """Disabled buttons offer nothing: the story is handed back. A compact
    category is answered by label (absent from the numbered controls) and
    is a decision."""
    monkeypatch.setattr(handlers, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(_act_settle_handlers, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(wait_handlers, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    monkeypatch.setattr(settle, "story_handback_seconds", lambda *args, **kwargs: 1.0)
    g = game("handback-%s" % case)
    g.ev("narration", text="A fork.")
    g.menu("m1", ["Left", "Right"])
    call(g.ctx, "wait", {"timeout": 3})
    g.ev("choice_resolved", request_id="m1", id="m1", label="Left", resolved_by="player")
    rows, buttons = _travel_rows("castle")
    if case == "disabled":
        for row in rows + buttons:
            row["disabled"] = True
            row["index"] = None
    cats = {"castle": {"header": "CASTLE", "compact": case == "compact"}}
    g.frame(rows, buttons, new=True, button_categories=cats, awaited_screens=["travel"])
    stop = threading.Event()

    def story():
        for n in range(40):
            if stop.wait(0.2):
                return
            g.ev("narration", text="Line %d." % n)
    writer = threading.Thread(target=story)
    writer.start()
    try:
        result, text, _ = call(g.ctx, "wait", {"timeout": 30})
    finally:
        stop.set()
        writer.join()
    assert "Line 0." in text and "Lake" in text, text
    assert bool(result.get("story_continues")) == (case == "disabled"), text


@pytest.mark.parametrize("compact", [False, True])
def test_the_answered_menu_in_the_act_prefix_does_not_disarm_the_story_window(game, monkeypatch, compact):
    # Make the window due at the first line. Keep that frame stable:
    # another line during the final read would correctly hide its controls.
    monkeypatch.setattr(handlers, "story_handback_seconds", lambda *a, **k: 0.0)
    monkeypatch.setattr(_act_settle_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
    monkeypatch.setattr(wait_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
    monkeypatch.setattr(settle, "story_handback_seconds", lambda *a, **k: 0.0)
    g = game("answer-prefix")
    g.menu("intro", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    # The pending read showed the menu before the stream delivered its row.
    g.client._prefetched_events.append(dict(type="choice_request", id="intro",
                                            choices=["Begin", "Go back"], _seq=g.client.cursor))
    rows, buttons = _travel_rows("aux") if compact else ([], [])
    cats = {"aux": {"header": "UI", "compact": True}}

    ready = threading.Event()
    fired = threading.Event()

    class Window(handlers._WaitStoryHandback):
        def __call__(self, batch):
            verdict = super().__call__(batch)
            if self.fired:
                # The bridge can deliver the line before its frame.
                assert ready.wait(5)
                fired.set()
            return verdict

    monkeypatch.setattr(wait_handlers, "_WaitStoryHandback", Window)

    def passage(g, command):
        g.ack_choice(command, "Begin")
        g.ev("narration", text="Passage 0.")
        g.frame(rows, buttons, new=True, button_categories=cats)
        ready.set()

    g.script["act"] = passage
    result, text, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 12})
    # A timeout can produce the same hint. Require the timer itself to fire.
    assert fired.is_set() and result.get("_ended_by") == "story_window", text
    assert "Passage 0." in text, text
    assert ("No choice yet" in text) != compact, text
    assert ("Lake" in text) == compact
    assert result.get("transaction_state") in ("applied", "settled")
    if compact:
        assert "successor menu" not in text and "wait(" in text, text
        assert not result["transaction"].get("successor_actionable")


@pytest.mark.parametrize("redraw", [False, True])
@pytest.mark.parametrize("ordinary", [False, True])
def test_story_window_at_a_new_button_reads_its_late_caption(virtual_game, monkeypatch, redraw, ordinary):
    if not ordinary:
        monkeypatch.setattr(handlers, "story_handback_seconds", lambda *a, **k: 0.0)
        monkeypatch.setattr(_act_settle_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
        monkeypatch.setattr(wait_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
        monkeypatch.setattr(settle, "story_handback_seconds", lambda *a, **k: 0.0)
    g = virtual_game("caption-tail")
    g.menu("intro", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    rows, buttons = _travel_rows("castle")
    fired = []
    observed = []
    sent = []

    def schedule_question():
        if fired:
            return
        fired.append(True)

        def emit_question():
            if redraw:
                g.frame(rows[1:], buttons[1:], new=True, awaited_screens=["travel"])
            sent.append(g.clock.monotonic())
            g.ev("narration", text="Where now?")

        g.after(0.3 if ordinary else 2.6, emit_question)

    class Window(handlers._WaitStoryHandback):
        def __call__(self, batch):
            verdict = super().__call__(batch)
            if self.fired:
                schedule_question()
            return verdict

    monkeypatch.setattr(wait_handlers, "_WaitStoryHandback", Window)
    original = handlers._read_caption_at_story_window

    def on_surface(ctx, result, params):
        if ordinary:
            schedule_question()
        original(ctx, result, params)
        observed.append(g.clock.monotonic())

    monkeypatch.setattr(_act_settle_handlers, "_read_caption_at_story_window", on_surface)

    def passage(g, command):
        g.ack_choice(command, "Begin")
        g.ev("narration", text="The sun sets.")
        g.frame(rows[:1], buttons[:1], new=True, awaited_screens=["travel"])

    g.script["act"] = passage
    result, text, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 12})
    target = "Forest" if redraw else "Lake"
    assert fired and target in text, text
    assert text.count("Where now?") == 1, text
    assert 0 <= observed[0] - sent[0] < 2, "caption should end the probe"
    assert text.index("The sun sets.") < text.index("Where now?") < text.index(target), text
    if redraw:
        assert "Lake" not in text, text
    number, = [row["number"] for row in result["controls"] if row["label"] == target]
    pressed = []
    g.script["act"] = lambda game, command: pressed.append(True)
    again, response, _ = call(g.ctx, "act", {"target": str(number), "wait": False})
    g.clock.sleep(0.05)
    assert pressed and "Where now?" not in response, (response, again.get("reason"))
    assert g.log[-1]["args"]["id"] == "travel:" + target


@pytest.mark.parametrize("route", ["act", "scoped_wait", "plain_wait"])
def test_a_settling_action_with_only_navigation_never_promises_choices(game, monkeypatch, route):
    from test_button_passage import panel, AFM
    if route == "act":
        monkeypatch.setattr(handlers, "story_handback_seconds", lambda *a, **k: 0.0)
        monkeypatch.setattr(_act_settle_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
        monkeypatch.setattr(wait_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
        monkeypatch.setattr(settle, "story_handback_seconds", lambda *a, **k: 0.0)
    g = game("navigation-during-story")
    g.menu("a", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    ready = threading.Event()

    def passage(g, command):
        g.ack_choice(command, "Begin")
        panel(g, "Settings", "_focus_list", "ShowMenu", AFM)
        g.ev("narration", text="The torch flickers.")
        ready.set()

    g.script["act"] = passage
    result, text, _ = call(g.ctx, "act", {"target": "1", "wait": route == "act", "result_timeout": 8})
    assert ready.wait(3)
    if route != "act":
        args = {"timeout": 1.2}
        if route == "scoped_wait":
            args["action_nonce"] = result["action_nonce"]
        result, text, _ = call(g.ctx, "wait", args)
    assert "Settings" in text and "The torch flickers." in text
    assert "Not ready for a choice yet" not in text
    assert "Not ready for a choice yet" not in ((result.get("wait") or {}).get("warning") or "")
    assert text.count("wait(") == 1
    if route == "scoped_wait":
        assert 'wait(action_nonce="' + args["action_nonce"] + '")' in text
        assert text.index("The torch flickers.") < text.index("wait(action_nonce=")


@pytest.mark.parametrize("game_control", [True, False])
def test_settling_note_names_only_real_choices_if_an_older_action_is_active(game_control, monkeypatch):
    from types import SimpleNamespace
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    button = (dict(label="Lake", screen="travel", actions=["Return"]) if game_control
              else dict(label="Settings", screen="quick_menu", actions=["ShowMenu"], type="nav"))
    out = dict(buttons=button["label"], _data=dict(buttons=[button]),
               transaction=dict(transaction_state="applied", action_nonce="a", pending=True))
    ctx = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=["older", "a"]))
    handlers._ensure_transaction_recovery_guidance(out)
    if not game_control:
        handlers._mark_act_story_continues(out)
    handlers._plain_settling_continuation(ctx, {}, out)
    assert ("Not ready for a choice yet" in out["warning"]) == game_control
    assert out["warning"].count("wait(") == 1 and 'wait(action_nonce="a")' in out["warning"]


def test_plain_wait_on_an_applied_action_gives_one_continuation_after_story(game, monkeypatch):
    monkeypatch.setattr(handlers, "story_handback_seconds", lambda *a, **k: 0.0)
    monkeypatch.setattr(_act_settle_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
    monkeypatch.setattr(wait_handlers, "story_handback_seconds", lambda *a, **k: 0.0)
    monkeypatch.setattr(settle, "story_handback_seconds", lambda *a, **k: 0.0)
    g = game("plain-continuation")
    g.menu("a", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    ready = threading.Event()

    def passage(g, command):
        g.ack_choice(command, "Begin")
        g.ev("narration", text="The torch flickers.")
        ready.set()

    g.script["act"] = passage
    call(g.ctx, "act", {"target": "1", "wait": False})
    assert ready.wait(3)
    result, text, _ = call(g.ctx, "wait", {"timeout": 2})
    assert text.count("wait(") == 1 and "wait()" in text, (text, result)
    assert text.index("The torch flickers.") < text.index("wait()")


def test_accepted_act_has_one_instruction_before_execution(game):
    g = game("pending")
    g.menu("a", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    unblock = threading.Event()
    g.script["act"] = lambda *_: unblock.wait(3)
    try:
        result, text, _ = call(g.ctx, "act", {"target": "1", "wait": False})
        assert text.count("wait(") == 1 and "not confirmed" in text, (text, result)
    finally:
        unblock.set()


@pytest.mark.parametrize("heading,shown", [("MAP", True), ("NAVIGATION", False), ("INFO", False)])
def test_settling_note_preserves_formatted_controls_without_a_raw_frame(heading, shown):
    out = dict(buttons="--- " + heading + " ---\n  Lake",
               transaction=dict(transaction_state="applied", action_nonce="a", pending=True))
    handlers._ensure_transaction_recovery_guidance(out)
    assert ("Not ready for a choice yet" in out["warning"]) == shown


@pytest.mark.parametrize("kind", ["unread", "discovery"])
def test_handback_keeps_only_the_specific_wait_guidance(monkeypatch, kind):
    from test_handlers import MockClient
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])

    def read(ctx, params):
        if kind == "unread":
            result = vf._attach_playback_status({}, {"unread_story": True})
        else:
            result = vf._attach_input_controls({}, {"input_controls": [{"kind": "key"}]})
        handlers._mark_act_story_continues(result)
        return result

    monkeypatch.setitem(handlers._HANDLERS, "wait", read)
    result, text, _ = call(handlers.HandlerContext(client=MockClient()), "wait", {})
    assert text.count("wait()") == 1, (text, result)
    assert ("No choice yet" in text) == (kind != "unread"), text
    assert "if it is still moving" not in text
    assert ("unread story" if kind == "unread" else "discovery only") in text


def test_caption_at_idle_boundary(virtual_game):
    g = virtual_game("caption-idle")
    g.menu("intro", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    rows, buttons = _travel_rows("castle")

    def passage(g, command):
        g.ack_choice(command, "Begin")
        g.ev("narration", text="The sun sets.")
        g.frame(new=True)
        g.after(19.5, lambda: (
            g.frame(rows[:1], buttons[:1], new=True, awaited_screens=["travel"]),
            g.after(1.35, lambda: (
                g.frame(rows[1:], buttons[1:], new=True, awaited_screens=["travel"]),
                g.ev("narration", text="Where now?"),
            )),
        ))

    g.script["act"] = passage
    result, text, elapsed = call(g.ctx, "act", {"target": "1", "result_timeout": 35})
    assert "1: Lake" not in text
    assert ("Forest" in text and "Where now?" in text) or "wait(" in text


def _probe_after_long_passage(monkeypatch):
    probing = threading.Event()
    real = handlers._read_caption_at_story_window

    def long_passage(ctx, result, params):
        # The last narration just restarted the idle timer. Simulate the
        # earlier part of the call without making the test sleep 18 s.
        clock = handlers._STORY_READ.get()
        clock.started -= clock.idle_seconds - 2
        probing.set()
        real(ctx, result, params)

    monkeypatch.setattr(_act_settle_handlers, "_read_caption_at_story_window", long_passage)
    return probing


@pytest.mark.parametrize("redraw", [False, True])
def test_late_story_resets_idle_without_cutting_the_caption_read(game, monkeypatch, redraw):
    g = game("caption-after-long-passage")
    g.menu("intro", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    probing = _probe_after_long_passage(monkeypatch)

    def passage(g, command):
        g.ack_choice(command, "Begin")
        g.ev("narration", text="The sun sets.")
        rows, buttons = _travel_rows("other")
        g.frame(rows[:1], buttons[:1], new=True, awaited_screens=["travel"])
        if not probing.wait(6):
            return
        if redraw:
            g.frame(new=True)
        if g.stop.wait(2):
            return
        g.frame(rows[:1], buttons[:1], new=True, awaited_screens=["travel"])
        g.ev("narration", text="Where now?")

    g.script["act"] = passage
    _, text, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 14})
    assert text.count("Where now?") == 1 and "1: Lake" in text, text
    assert text.index("The sun sets.") < text.index("Where now?") < text.index("1: Lake"), text
    assert "wait(" not in text, text


@pytest.mark.parametrize("old_question_in_probe, delayed_ack", [
    (True, False), (False, False), (False, True),
])
def test_provisional_caption_does_not_bind_the_lone_button(
        virtual_game, monkeypatch, old_question_in_probe, delayed_ack):
    g = virtual_game("provisional")
    g.menu("intro", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    if delayed_ack:
        probe = handlers._probe_act_resolution
        monkeypatch.setattr(
            _act_handlers,
            "_probe_act_resolution",
            lambda ctx, result, *, timeout: probe(ctx, result, timeout=min(timeout, 0.1)),
        )
    published = []

    def publish(revision):
        rows, buttons = _travel_rows("other")
        rows[0]["binding_revision"] = revision
        published.append(rows[0])
        g.frame(rows[:1], buttons[:1], new=True, awaited_screens=["travel"])

    real_caption_read = handlers._read_caption_at_story_window

    def on_caption_window(ctx, result, params):
        clock = handlers._STORY_READ.get()
        clock.started -= clock.idle_seconds - 2
        if old_question_in_probe:
            g.ev("narration", text="Ready?")
        g.ev("notification", text="+1 Energy")
        g.after(1.35, lambda: (
            publish(2),
            g.ev("narration", text="Where now?"),
        ))
        real_caption_read(ctx, result, params)

    monkeypatch.setattr(_act_settle_handlers, "_read_caption_at_story_window", on_caption_window)

    def passage(g, command):
        def emit_initial():
            g.ack_choice(command, "Begin")
            g.ev("narration", text="The sun sets.")
            if not old_question_in_probe:
                g.ev("narration", text="Ready?")
            publish(1)

        if delayed_ack:
            g.after(0.15, emit_initial)
        else:
            emit_initial()

    g.script["act"] = passage
    _, text, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 14})
    for part in ("Ready?", "+1 Energy", "Where now?", "1: Lake"):
        assert text.count(part) == 1, text
    assert text.index("Ready?") < text.index("Where now?") < text.index("1: Lake"), text
    assert "wait(" not in text, text
    pressed = []
    g.script["act"] = lambda game, command: pressed.append(True)
    _, follow, _ = call(g.ctx, "act", {"target": "1", "wait": False})
    g.clock.sleep(0.05)
    assert pressed and "Where now?" not in follow, follow
    from vnflight.decision import interaction_fingerprint
    assert g.log[-1]["args"]["id"] == "travel:Lake"
    assert g.log[-1]["args"]["expected_interaction"] == interaction_fingerprint(published[1])


@pytest.mark.parametrize("nonce,state,kind,promoted", [
    ("other", "settled", "choice", None),
    ("a", "accepted", "choice", None),
    ("a", "settled", "button", None),
    ("a", "settled", "choice", "button"),
])
def test_caption_probe_requires_this_actions_confirmed_choice(
        game, monkeypatch, nonce, state, kind, promoted):
    g = game("caption-receipt")
    result = dict(action_nonce="a", transaction_state="settled", initial_request_id="intro",
                  resolved_as=promoted, _carries_script_story=True,
                  controls=[dict(source="button", number=1)],
                  transaction=dict(action_nonce=nonce, transaction_state=state, resolved_as=kind))
    monkeypatch.setattr(_act_binding_handlers, "handle_wait", lambda *args: pytest.fail("unexpected caption read"))
    handlers._read_caption_at_story_window(g.ctx, result, {})


def test_ordinary_lone_button_does_not_pay_the_idle_caption_grace(game, monkeypatch):
    g = game("ordinary-button")
    g.menu("intro", ["Begin", "Go back"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]
    probes = []
    real_wait = handlers.handle_wait

    def track(ctx, params):
        if params.get("_caption_probe"):
            probes.append(params["timeout"])
        return real_wait(ctx, params)

    def passage(g, command):
        g.ack_choice(command, "Begin")
        g.ev("narration", text="The sun sets.")
        rows, buttons = _travel_rows("castle")
        g.frame(rows[:1], buttons[:1], new=True, awaited_screens=["travel"])

    for _m in (_act_binding_handlers, _act_settle_handlers, _act_handlers):
        monkeypatch.setattr(_m, "handle_wait", track)
    g.script["act"] = passage
    _, text, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 12})
    assert "Lake" in text and text.count("The sun sets.") == 1
    assert all(seconds <= 1 for seconds in probes), probes


@pytest.mark.parametrize("surface,follow", [
    ("nvl", "act"), ("nvl", "scoped"), ("nvl", "timeout"), ("nvl_choice", "wait"), ("choice", "retry"),
])
def test_automatic_menu_preview_does_not_repeat_its_later_caption(game, monkeypatch, surface, follow):
    # A long caption can still be on screen at hand-back. Its narration
    # only reaches the bridge as the game takes the automatic option.
    from vnflight import settle as settle_mod
    monkeypatch.setattr(handlers, "WAIT_IDLE_SECONDS", 1.0)
    monkeypatch.setattr(_act_binding_handlers, "WAIT_IDLE_SECONDS", 1.0)
    monkeypatch.setattr(_act_settle_handlers, "WAIT_IDLE_SECONDS", 1.0)
    monkeypatch.setattr(settle_mod, "WAIT_IDLE_SECONDS", 1.0)
    g = game("automatic-caption")
    caption = "The first bend.\n\nBeyond the path.\n\nComing home."
    rows, buttons = _travel_rows("topics")
    g.frame(rows, buttons, new=True, awaited_screens=["travel"])
    assert "Lake" in call(g.ctx, "state")[1]

    def preview(label, text):
        row = dict(category="choices", index=1, type="choice", screen=surface, id="nvl:" + label,
                   action_names=["ChoiceReturn", "SetField"], source="button", display_label=label,
                   _auto_advancing=True, disabled=False)
        button = dict(category="choices", index=1, actions=row["action_names"],
                      screen=surface, id=row["id"], label=label)
        g.ev("screen_content", texts=[text], screens=[surface], choices=[label],
             buttons=[button], interactions=[row])
        g.frame([row], [button], new=True, _auto_advancing=True)

    def click(g, command):
        ack = dict(command="act", nonce=command["nonce"], success=True,
                   resolved_as="button", interaction_type="other", label="Lake")
        g.ev("command_result", execution_pending=True, **ack)
        g.ev("command_result", execution_pending=False, target_hovered=True, click_executed=True, **ack)
        if follow == "timeout":
            g.ev("narration", text="A line before the turn.")
        preview("Tell me.", caption)

    g.script["act"] = click
    receipt, first, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 5 if follow == "timeout" else 12})
    if follow == "timeout":
        assert "A line before the turn." in first and first.count("wait(") == 1, first
        assert first.index("A line before the turn.") < first.index("wait(")
        assert not first.startswith("Note:"), first
        return
    if follow == "retry":
        _, early, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 3})
        assert early.count("wait(") == 1 and caption not in early, early
    g.ev("narration", text=caption, menu_caption=True, mode="nvl")
    g.ev("auto_skipped", text=caption, label="Tell me.")
    preview("Continue", "Next page.")
    if follow == "act":
        _, second, _ = call(g.ctx, "act", {"target": "1", "result_timeout": 12})
        assert "Did not submit" in second, second
    else:
        params = {"timeout": 1.5}
        if follow == "scoped":
            params["action_nonce"] = receipt["action_nonce"]
        _, second, _ = call(g.ctx, "wait", params)
    assert "Clicked 1" in first, first
    assert (first + second).count(caption) == 1, (first, second)
    for reply in (first, second):
        assert "SCENE CONTINUES" in reply and reply.count("wait(") == 1, reply
        assert reply.index("wait(") > reply.index("SCENE CONTINUES"), reply
        assert "numbers are not confirmed" not in reply, reply
    assert len(g.log) == 1


def test_virtual_host_clock_delegates_perf_counter_and_clock_info(monkeypatch):
    from scripted_game import install_virtual_host_clock

    clock = install_virtual_host_clock(monkeypatch)
    t0 = clock.perf_counter()
    clock.sleep(1.25)
    assert clock.perf_counter() == pytest.approx(t0 + 1.25)
    assert clock.get_clock_info("monotonic").resolution > 0
