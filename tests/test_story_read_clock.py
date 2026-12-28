"""A story clock follows the public call through its nested reads."""
from vnflight import act_binding_handlers as _act_binding_handlers, act_settle_handlers as _act_settle_handlers
from types import SimpleNamespace

import pytest

from test_handlers import MockClient, MockWaitResult
from scripted_game import call, game, running_bridge  # noqa: F401
from vnflight import handlers, navigation_handlers


@pytest.mark.parametrize("route", ["wait", "input_text", "act"])
@pytest.mark.parametrize("stop,expected", [("steady", 237), ("late", 20), ("ticker", 21), ("screen", 50), ("quiet", 50), ("decision", 45),
                                           ("timeout", 36), ("deadline", 37)])
def test_shared_story_budget(monkeypatch, route, stop, expected):
    now = [1000.]
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

    fake_clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0],
                                 sleep=lambda secs: now.__setitem__(0, now[0] + secs))
    install_clock(monkeypatch, fake_clock, HANDLER_CLOCK_MODULES)
    client = MockClient()
    ctx = handlers.HandlerContext(client=client)
    answers = dict(id="fork", type="choice_request", choices=["East", "West"])
    stopped = []
    def wait(timeout, on_events, **kwargs):
        rows = []
        end = now[0] + timeout
        for elapsed in range(1, 306):
            if now[0] >= end:
                break
            now[0] += 1
            if stop == "decision" and elapsed == 45:
                stopped.append(elapsed)
                on_events([answers])
                return MockWaitResult(events=rows, pending=answers)
            batch = []
            if stop == "ticker":
                batch = [dict(type=kind, texts=["Countdown %d" % (500-elapsed)], _seq=elapsed)
                         for kind in ("screen_content", "screen_text")]
            elif stop == "late":
                batch = [dict(type="dialogue", text="Previous.", late_delivery=True, _seq=elapsed)]
            elif stop == "screen":
                if elapsed in (15, 30):
                    batch = [dict(type="screen_content", texts=["Start" if elapsed == 15 else "Done"])]
            elif not elapsed % 15 and (stop != "quiet" or elapsed <= 30):
                batch = [dict(type="narration", text="Echo.", _seq=elapsed)]
                rows.extend(batch)
            if on_events(batch):
                break
        stopped.append(now[0] - 1000)
        return MockWaitResult(events=rows)

    client.wait = wait
    args = {}
    if route == "input_text":
        args.update(text="Alex", request_id="confirmed")
        client._input_result = dict(success=True, confirmed=True, masked=True)
    if route == "act":
        args.update(target="1")
        # Enter the same scoped wait that starts post-action delivery.
        def settle(ctx, params):
            return handlers.handle_wait(ctx, dict(params, _act_story_handback=True,
                action_nonce="click", timeout=params.get("timeout", 290)))
        monkeypatch.setitem(handlers._HANDLERS, "act", settle)
    if stop == "timeout":
        args["timeout"] = expected
    if stop == "deadline":
        args["_result_deadline"] = now[0] + expected
    result, text, _ = call(ctx, route, args)
    assert stopped == [expected], text
    if stop == "steady":
        assert now[0] <= 1240  # includes the follow-up screen read
    if stop == "decision":
        assert "East" in text and "No choice yet" not in text, text
    if stop in ("steady", "quiet"):
        assert "No choice yet" in text, (text,result)


def test_input_followup_with_only_story_names_wait(game, monkeypatch):
    g = game("name-reply")
    g.frame(custom_commands=[])
    def submit(text, **kw):
        g.ev("narration", text="Welcome aboard.")
        return dict(success=True, confirmed=True, value=text)
    monkeypatch.setattr(g.client, "input_text", submit)
    result, text, _ = call(g.ctx, "input_text", {"text": "Alex", "timeout": 1})
    assert "Welcome aboard." in text and text.count("wait()") == 1, (text, result)
    assert text.index("Welcome aboard.") < text.index("wait()")


def test_a_native_choice_button_can_precede_the_request_and_its_question(game):
    import threading
    g = game("early-native")
    g.menu("first", ["Explore", "Leave"])
    assert "Explore" in call(g.ctx, "wait", {"timeout": 3})[1]
    label = "Approach quietly."
    def choose(g, command):
        g.ack_choice(command, "Explore")
        g.ev("narration", text="The path curves.")
        row = dict(id="nvl:" + label, source="button", type="choice", category="choices",
                   screen="nvl", display_label=label, action_names=["ChoiceReturn", "SetField"],
                   index=1)
        button = dict(screen="nvl", label=label, actions=row["action_names"], index=1)
        g.ev("screen_content", screens=["nvl"], interactions=[row], buttons=[button])
        g.frame([row], [button], new=True)
        if g.stop.wait(4.4):
            return
        items = [dict(label="A raven watches.", is_caption=True), dict(label=label, is_caption=False)]
        choices = [dict(id="1", source="choice", type="choice", display_label=label, choice_index=1, index=1)]
        g.seq += 1
        g.state.set_pending_request(dict(id="second", type="choice_request", choices=[label],
            is_nvl=True, full_items=items, timeline_serial=0, interactions=choices,
            _source_id=g.sid, _shim_instance=g.sid, _source_lane="story", _source_seq=g.seq))
        g.frame(choices, choices=[label], full_items=items, choice_request_id="second")
    g.script["act"] = choose
    result, text, _ = call(g.ctx, "act", {"target": "1", "timeout": 12})
    assert "A raven watches." in text and "1: " + label in text, (text, result.get("reason"))
    sent = threading.Event()
    g.script["act"] = lambda g, cmd: sent.set()
    again, response, _ = call(g.ctx, "act", {"target": "1", "wait": False})
    assert sent.wait(3), (response, again.get("reason"))


@pytest.mark.parametrize("nonce", [None, "operation"])
def test_scoped_wait_does_not_stop_at_an_already_shown_decision(nonce):
    client = MockClient()
    observed = []
    def wait(**kwargs):
        observed.append(bool(getattr(client, "_caller_wait", False)))
        return MockWaitResult(events=[])
    client.wait = wait
    call(handlers.HandlerContext(client=client), "wait", {"action_nonce": nonce} if nonce else {})
    assert observed == [nonce is None]


def test_preview_needs_a_trackable_interaction_and_no_publication_refusal():
    from vnflight.act_settle import text_follows_marker
    row = dict(screen="nvl", source="button", type="choice", action_names=["ChoiceReturn", "SetField"])
    preview = dict(interactions=[row], interaction_serial=3)
    assert text_follows_marker(preview)
    assert not text_follows_marker(dict(preview, publication_refused=True))
    assert not text_follows_marker(dict(preview, interaction_serial=None))


@pytest.mark.parametrize("passage", [["Welcome back.", "Access granted.", "New transmission."],
                                     ["Knock."] * 4, ["Room %d secured." % i for i in range(4)]])
def test_growing_terminal_extends_the_read_until_the_menu(game, monkeypatch, passage):
    import threading
    from vnflight import settle as settle_mod
    monkeypatch.setattr(handlers, "WAIT_IDLE_SECONDS", 2.0)
    monkeypatch.setattr(_act_binding_handlers, "WAIT_IDLE_SECONDS", 2.0)
    monkeypatch.setattr(_act_settle_handlers, "WAIT_IDLE_SECONDS", 2.0)
    monkeypatch.setattr(settle_mod, "WAIT_IDLE_SECONDS", 2.0)
    g = game("growing-terminal")
    g.frame()

    def feed():
        lines = []
        for line in passage:
            if g.stop.wait(.75):
                return
            lines.append(line)
            if line.startswith("Room "):
                lines = lines[-2:]  # fixed-height scrolling terminal
            g.ev("screen_content", screens=["terminal"], texts=list(lines),
                 overlay_texts=list(lines), overlay_screens=["terminal"])
        if not g.stop.wait(.75):
            g.menu("where", ["Home", "Away"])

    threading.Thread(target=feed, daemon=True).start()
    _, text, _ = call(g.ctx, "wait", {"timeout": 7})
    assert "Home" in text and passage[-1] in text, text
