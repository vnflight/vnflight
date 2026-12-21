"""Story delivery: a reply never shows a decision ahead of its lead-up, and
says truthfully what it read when a read fails."""
import pytest

from transcript_fakes import Fake, ProbeClient
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers


class DownableClient(ProbeClient):
    down = False

    def _request(self, method, url, data=None, timeout=5.0, deadline=None, *, connect_probe=False):
        if self.down:
            self._mark_down()
            self.last_http_status = None
            return 0, None
        return super()._request(method, url, data, timeout, deadline, connect_probe=connect_probe)


def _public(reply):
    return {k: v for k, v in reply.items() if not k.startswith("_")}


# -- a wait that read rows, then lost the bridge, does not say "Nothing was done"

@pytest.mark.parametrize("row", [
    {"type": "notification", "text": "You gained the Silver Key."},
    {"type": "stats_update", "changed": {"courage": 3}},
    {"type": "ending", "text": "THE END", "ending": "good_end", "title": "A Quiet Dawn"},
])
def test_outage_after_a_shown_row_reports_the_row_as_read(row):
    fake = Fake()
    fake.push(type="narration", text="Earlier line (already read).")
    client = DownableClient(fake)
    client.poll(timeout=0)
    fake.push(**row)
    real = fake.handle

    def state_then_down(method, params, data):
        fake.hooks.pop("/state")
        query = "&".join("{}={}".format(k, v) for k, v in params.items())
        out = real(method, "http://x/state?" + query, data)
        if "since" in params:
            client.down = True  # one stream read is served, then the bridge dies
        else:
            fake.hooks["/state"] = state_then_down
        return out
    fake.hooks["/state"] = state_then_down
    reply = handlers.handle_tool(handlers.HandlerContext(client), "wait",
                                 {"timeout": 5, "_public_wait": True})
    assert client.cursor == 2  # the row was consumed and is in this reply
    assert reply.get("text") or reply.get("status")
    public = _public(reply)
    assert "Nothing was done" not in str(public), public
    assert public.get("retry_safe") is not True, public
    assert "story above was read" in str(public.get("warning")), public


def test_outage_with_nothing_read_keeps_the_refusal():
    fake = Fake()
    fake.push(type="narration", text="Earlier line (already read).")
    client = DownableClient(fake)
    client.poll(timeout=0)
    client.down = True
    reply = handlers.handle_tool(handlers.HandlerContext(client), "wait",
                                 {"timeout": 2, "_public_wait": True})
    assert reply.get("reason") == "bridge_unavailable"
    assert reply.get("retry_safe") is True
    assert "Nothing was done" in reply.get("error", "")


# -- a failed story read never puts the decision ahead of its lead-up ---------

CHOICE = {"type": "choice_request", "id": "req-1",
          "choices": [{"index": 0, "label": "Go left"}, {"index": 1, "label": "Go right"}]}


def _busy(times):
    calls = {"n": 0}

    def hook(method, params, data):
        calls["n"] += 1
        if calls["n"] > times:
            return None
        return 503, {"error": "busy", "error_reason": "credential_overloaded"}
    return calls, hook


def _install(fake, hook):
    real = fake.handle

    def handle(method, url, data):
        if url.split("?")[0].endswith("/state") and "since" in url or url.endswith("/state"):
            answer = hook(method, {}, data)
            if answer is not None:
                return answer
        return real(method, url, data)
    fake.handle = handle


def _held_story_client():
    """A command wait parked the menu's two lead-up lines (as it does)."""
    fake = Fake()
    fake.push(type="narration", text="Line one before the menu.")
    fake.push(type="dialogue", who="Ann", text="Line two before the menu.")
    fake.push(**dict(CHOICE))
    fake.pending = dict(CHOICE, _seq=fake.event_counter)
    client = ProbeClient(fake)
    rows = client.poll(timeout=0, include_prefetched=False)
    client._hold_events([r for r in rows if r.get("type") != "choice_request"])
    return fake, client


def _unread_story_client():
    """The reader is at one menu; a line and a newer menu are unread."""
    fake = Fake()
    fake.push(type="narration", text="Unread line A.")
    fake.push(**dict(CHOICE))
    fake.pending = dict(CHOICE, _seq=fake.event_counter)
    client = ProbeClient(fake)
    client.poll(timeout=0)
    fake.push(type="narration", text="New line C before the second menu.")
    second = dict(CHOICE, id="req-2", choices=[{"index": 0, "label": "Stay"}, {"index": 1, "label": "Leave"}])
    fake.push(**dict(second))
    fake.pending = dict(second, _seq=fake.event_counter)
    return fake, client


@pytest.mark.parametrize("setup, lead_up, menu", [
    (_held_story_client, "Line one before the menu.", "Go left"),
    (_unread_story_client, "New line C before the second menu.", "Stay"),
])
def test_a_failing_story_read_shows_no_decision_and_says_so(setup, lead_up, menu):
    fake, client = setup()
    calls, hook = _busy(times=10 ** 6)
    _install(fake, hook)
    ctx = handlers.HandlerContext(client)
    reply = handlers.handle_tool(ctx, "wait", {"timeout": 4, "_public_wait": True})
    public = str(_public(reply))
    assert menu not in public and not reply.get("pending"), public
    assert reply.get("transaction_state") == "read_unavailable", public
    assert reply.get("reason") == "state_read_failed" and reply.get("retry_safe") is True
    assert "Nothing was done" not in public
    # Once the stream answers, the lead-up comes first, then the menu.
    fake.handle = Fake.handle.__get__(fake)
    reply = handlers.handle_tool(ctx, "wait", {"timeout": 4, "_public_wait": True})
    assert lead_up in reply.get("text", ""), reply
    assert menu in str(reply.get("pending")), reply


@pytest.mark.parametrize("setup, lead_up, menu", [
    (_held_story_client, "Line two before the menu.", "Go left"),
    (_unread_story_client, "New line C before the second menu.", "Stay"),
])
def test_a_transient_story_read_failure_is_read_through(setup, lead_up, menu):
    fake, client = setup()
    calls, hook = _busy(times=1)
    _install(fake, hook)
    reply = handlers.handle_tool(handlers.HandlerContext(client), "wait",
                                 {"timeout": 6, "_public_wait": True})
    assert calls["n"] >= 2
    assert lead_up in reply.get("text", ""), reply
    assert menu in str(reply.get("pending")), reply
    assert not client._prefetched_events


def test_a_failed_composition_read_still_withholds_a_menu_behind_held_story():
    """Without a live read, held story below the decision still withholds it
    (the same prefix check the live read applies)."""
    fake, client = _held_story_client()
    _install(fake, _busy(times=10 ** 6)[1])
    data = {"pending": "--- CHOICE REQUIRED ---", "_pending_raw": dict(fake.pending),
            "controls": [{"label": "Choice"}]}
    handlers._replace_stale_pending_from_state(handlers.HandlerContext(client), data)
    assert "pending" not in data and "_pending_raw" not in data and data.get("unread_story") is True


def test_story_read_then_a_failing_read_delivers_the_story_and_no_decision():
    fake = Fake()
    fake.push(type="narration", text="Already read.")
    client = ProbeClient(fake)
    client.poll(timeout=0)
    fake.push(type="narration", text="A line read before the failure.")
    real = fake.handle
    served = {"n": 0}

    def handle(method, url, data):
        if url.split("?")[0].endswith("/state"):
            if not served["n"] and "since" in url:
                served["n"] += 1
                out = real(method, url, data)
                # More story and a menu arrive, but no read serves them.
                fake.push(type="narration", text="Unread lead-up.")
                fake.push(**dict(CHOICE))
                fake.pending = dict(CHOICE, _seq=fake.event_counter)
                return out
            if served["n"]:
                return 503, {"error": "busy", "error_reason": "credential_overloaded"}
        return real(method, url, data)
    fake.handle = handle
    reply = handlers.handle_tool(handlers.HandlerContext(client), "wait",
                                 {"timeout": 3, "_public_wait": True})
    public = _public(reply)
    assert "A line read before the failure." in reply.get("text", "")
    assert "Go left" not in str(public) and not reply.get("pending"), public
    assert "then the next part could not be read" in reply.get("warning", ""), public
    assert reply.get("ok") is not False and public.get("retry_safe") is not True


# -- the late-row pickup keeps story order ----------------------------------

def test_late_row_pickup_stops_at_a_shown_row_it_does_not_take():
    """A wait that returns at a menu picks up story recorded after it; it
    never takes a line from past a notification it leaves for the next wait."""
    import urllib.parse

    late_rows = [dict(type="narration", text="(late) The guard looks up."),
                 dict(type="notification", text="(late) Journal updated."),
                 dict(type="narration", text="(late) He waits for your answer.")]

    class TranscriptFake(Fake):
        emitted = False

        def handle(self, method, url, data):
            parts = urllib.parse.urlsplit(url)
            if parts.path == "/transcript":
                if not self.emitted:
                    # Emitted after the wait's stream read, before the pickup.
                    self.emitted = True
                    for row in late_rows:
                        self.push(**dict(row))
                last = int(dict(urllib.parse.parse_qsl(parts.query)).get("last") or 0)
                rows = [dict(e) for e in self.transcript]
                return 200, {"transcript": rows[-last:] if last else rows,
                             "transcript_floor": 1, "transcript_floor_reason": None}
            return super().handle(method, url, data)

    fake = TranscriptFake()
    fake.push(type="narration", text="You reach the gate.")
    fake.push(**dict(CHOICE))
    fake.pending = dict(CHOICE, _seq=fake.event_counter)
    ctx = handlers.HandlerContext(ProbeClient(fake))
    shown = []
    for timeout in (5, 3):
        reply = handlers.handle_tool(ctx, "wait", {"timeout": timeout, "_public_wait": True})
        shown += [line for line in (reply.get("text") or "").splitlines() if "(late)" in line]
    assert [line.split("(late) ")[1] for line in shown] == [
        "The guard looks up.", "Journal updated.", "He waits for your answer."], shown


# -- a navigation pre-read records nothing as shown --------------------------

def test_navigation_preread_does_not_record_an_unseen_menu_as_shown(running_bridge, monkeypatch):  # noqa: F811
    """advance/rewind/replay count unread story first, with a state read that
    shows the reader nothing: it must not become the client's rendered
    binding (last request, choices, snapshot, presentation)."""
    import copy
    import time
    from scripted_game import Game

    plain = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False,
                 line_awaits_click=True, pause_reason=None)
    game = Game(running_bridge, "nav", monkeypatch)
    try:
        game.ev("dialogue", character="Guide", text="Opening line.", mode="adv")
        game.frame(status=plain, new=True)
        deadline = time.monotonic() + 15
        handlers.handle_tool(game.ctx, "wait", dict(
            timeout=2, _public_wait=True, format="text",
            _transport_deadline=deadline, _response_deadline=deadline))
        client = game.client

        def binding():
            return copy.deepcopy((client.last_request_id, client.last_choices,
                                  client.last_actionable_snapshot, client.last_presentation,
                                  client.last_decision_state))
        before = binding()
        game.ev("dialogue", character="Guide", text="Unseen lead-up line.", mode="adv")
        game.menu("menu-unseen", ["Unseen A", "Unseen B"], status=plain)
        game.state._durability.barrier(timeout=3)
        assert handlers._undelivered_story_count(game.ctx) == 1
        assert binding() == before
    finally:
        game.close()


# -- the CLI "load it later" hint survives the shell --------------------------

@pytest.mark.parametrize("name", ["Before boss", "Ångström", "it's", " Trailing ",
                                  "a\tb", r"back\slash", 'Quote "x"', "Cost $5", "tick`s", "line\nbreak"])
def test_cli_load_hint_round_trips_through_the_shell(name):
    import re
    import shlex
    from vnflight import format as F, tool_text
    from vnflight.save_names import _save_slot_from_display_name

    slot = "1-vnfabc123_" + _save_slot_from_display_name(name)
    F.set_text_interface("cli")
    try:
        line = tool_text._save_text({"success": True, "slot": slot, "_load_name": name})[-1]
    finally:
        F.set_text_interface("mcp")
    command = re.search(r"`(load [^`]*)`", line).group(1)
    # Double quotes keep the value as typed in bash and PowerShell only
    # without backslashes, quotes, $, backticks or control characters.
    quoted = re.findall(r'"([^"]*)"', command)
    assert all(not re.search(r'[\\"$`\x00-\x1f\x7f]', value) for value in quoted), command
    argv = shlex.split(command)
    assert argv in (["load", "--name", name], ["load", slot]), (name, command)


def test_a_failing_read_with_no_decision_does_not_mention_one():
    """A persistent 503 with no decision reported says only that the story
    could not be read, naming the bridge's reason."""
    fake = Fake()
    fake.push(type="narration", text="Already read.")
    client = ProbeClient(fake)
    client.poll(timeout=0)
    fake.push(type="narration", text="Unread.")
    _install(fake, _busy(times=10 ** 6)[1])
    reply = handlers.handle_tool(handlers.HandlerContext(client), "wait",
                                 {"timeout": 2, "_public_wait": True})
    assert reply.get("reason") == "state_read_failed", reply
    assert "decision" not in reply["error"] and "credential_overloaded" in reply["error"], reply["error"]


# -- a load's own observation reports rows it moves across that were trimmed --

def test_a_recovered_load_reports_the_trimmed_rows_it_moved_across(monkeypatch):
    """A resumed load reads the full retained history to recover its receipt.
    Moving the cursor from 10 past a floor of 20 says rows 11-19 are gone, as
    the ordinary poll would."""
    import time as _time
    from test_load_readiness import client, reader
    c = client()
    reader(monkeypatch, c, [dict(instance_id='bridge', reset_generation=2, event_counter=21,
                                 transcript_truncated=10, transcript_floor=20, transcript_floor_reason='trim',
                                 transcript=[dict(type='narration', text='Retained story', _seq=20)])])
    failure = dict(type='command_result', command='load', nonce='load', success=False, error='Missing save')
    monkeypatch.setattr(c, '_post', lambda *args, **kwargs: (200, {'command_result': failure}))
    assert c.command('load', _nonce='load', _deadline=_time.monotonic() + 1)['error'] == 'Missing save'
    assert c.cursor == 20
    rows = c.poll(timeout=0) + c.poll(timeout=0)
    gaps = [e for e in rows if e.get('event_gap')]
    assert [(e['gap_from'], e['gap_to']) for e in gaps] == [(11, 19)], rows


# -- CLI hints keep a value that starts with "-" -------------------------------

def test_cli_load_hint_for_a_dash_name_parses():
    import re
    import shlex
    from vnflight import cli, format as F, tool_text
    from vnflight.save_names import _save_slot_from_display_name
    name = "--epilogue"
    slot = "1-vnfabc123_" + _save_slot_from_display_name(name)
    F.set_text_interface("cli")
    try:
        line = tool_text.render_tool_text("save", dict(success=True, slot=slot, _load_name=name))
    finally:
        F.set_text_interface("mcp")
    parsed = cli.build_parser().parse_args(shlex.split(re.search(r"`(load [^`]*)`", line).group(1)))
    assert parsed.name == name, line


def test_cli_act_hint_for_a_dash_label_parses():
    import re
    import shlex
    from vnflight import cli, format as F
    F.set_text_interface("cli")
    try:
        hint = F.tool_ref("act", target="-- Leave --")
        dashed = F.tool_ref("act", target="--weird")
    finally:
        F.set_text_interface("mcp")
    for text, label in ((hint, "-- Leave --"), (dashed, "--weird")):
        argv = shlex.split(re.search(r"`([^`]*)`", text).group(1))
        parsed = cli.build_parser().parse_args(argv)
        assert parsed.target == label, (text, vars(parsed))


# -- a menu screen's question recorded just after its controls -----------------

def test_a_button_screen_decision_takes_its_late_question_above_it(monkeypatch):
    """A wait that returns at a screen of buttons picks up a line recorded
    just after the screen's controls (the screen's question), as it does for
    a menu request: the question comes above the options in that reply."""
    import urllib.parse
    from vnflight.client import WaitResult

    question = "Now that you've finished studying, what will you do for the weekend?"

    class TranscriptFake(Fake):
        def handle(self, method, url, data):
            parts = urllib.parse.urlsplit(url)
            if parts.path == "/transcript":
                return 200, {"transcript": [dict(e) for e in self.transcript],
                             "transcript_floor": 1, "transcript_floor_reason": None}
            return super().handle(method, url, data)

    fake = TranscriptFake()
    fake.push(type="narration", text="[+1 Cheerful]")
    client = ProbeClient(fake)
    client.poll(timeout=0)  # the lead-up so far was read by an earlier call
    fake.push(type="narration", text=question)  # recorded after the screen's controls
    screen = {"buttons": [{"label": "Walk in the Gardens", "screen": "castle", "actions": ["Jump"]},
                          {"label": "Attend Court", "screen": "castle", "actions": ["Jump"]}]}
    monkeypatch.setattr(client, "wait", lambda **kw: WaitResult(events=[], screen=screen,
                                                                stop_reason="decision"))
    reply = handlers.handle_tool(handlers.HandlerContext(client), "wait", {"timeout": 2, "_public_wait": True})
    text = handlers.render_tool_result_text(reply)
    assert question in text, text


# -- an act reply shows a decision only after its lead-up -----------------------

def _act_reply_with_menu():
    return {"ok": True, "transaction_state": "settled", "text": "Clicked Done",
            "pending": "--- CASTLE ---\n  1: Walk in the Gardens",
            "controls": [{"label": "Walk in the Gardens", "disabled": False}],
            "_data": {"pending": {"type": "choice", "choices": [{"label": "Walk in the Gardens"}]}}}


def test_an_act_reply_withholds_a_decision_behind_unread_story():
    """Week 1's "Done": the reply showed the weekend options while their
    question was still unread; state() right after said unread_story. The act
    reply applies the same check and withholds the options (the trailing
    read then delivers question and options in order)."""
    import time as _time
    fake = Fake()
    fake.push(type="narration", text="[+1 Cheerful]")
    client = ProbeClient(fake)
    client.poll(timeout=0)
    fake.push(type="narration", text="Now that you've finished studying, what will you do?")
    fake.push(**dict(CHOICE))
    fake.pending = dict(CHOICE, _seq=fake.event_counter)
    result = _act_reply_with_menu()
    handlers._withhold_act_decision_behind_unread_story(
        handlers.HandlerContext(client), result, {"_result_deadline": _time.monotonic() + 10})
    assert result.get("unread_story") is True and not result.get("pending") and result["controls"] == []
    assert "unread story" in result.get("pacing_guidance", "")
    assert client.cursor == 1  # a private check: nothing was read or delivered


def test_an_act_reply_whose_lead_up_was_read_keeps_its_decision():
    import time as _time
    fake = Fake()
    fake.push(type="narration", text="Now that you've finished studying, what will you do?")
    fake.push(**dict(CHOICE))
    fake.pending = dict(CHOICE, _seq=fake.event_counter)
    client = ProbeClient(fake)
    client.poll(timeout=0)
    result = _act_reply_with_menu()
    handlers._withhold_act_decision_behind_unread_story(
        handlers.HandlerContext(client), result, {"_result_deadline": _time.monotonic() + 10})
    assert result.get("pending") and "unread_story" not in result

