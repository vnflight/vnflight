"""A composite command shows the screen once: in the wait after its action.

The action's own reply (load, a raw command, back, back_all, advance,
replay with --wait) carries its outcome and story but no screen, and
binds and delivers nothing; the wait that follows renders, folds and binds
the screen (docs/DESIGN_TREE_SECTIONS.md). A rewind reads its own landing,
so its reply keeps the screen and no wait follows it.
"""
import pytest

from test_handlers import _scraped_button_state
from test_input_retirement_http import bridge  # noqa: F401  (fixture)
from test_tree_sections import chooser, session
from vnflight import cli
from vnflight.handlers import handle_tool
from vnflight.sections import section_view


def test_an_applied_action_with_a_deferred_screen_carries_and_binds_nothing():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    ctx.client.presented_decision = None
    view_before = repr(section_view(ctx.client))
    result = handle_tool(ctx, "act", {"target": "Weapons", "_screen_deferred": True})
    assert result.get("action_outcome") == "applied", result
    for key in ("buttons", "controls", "closed_sections"):
        assert key not in result, key
    assert ctx.client.presented_decision is None
    assert repr(section_view(ctx.client)) == view_before


def test_a_refused_action_keeps_its_screen():
    ctx = session(chooser(list_collapse="closed"))
    refused = handle_tool(ctx, "act", {"target": "Nothing here", "_screen_deferred": True})
    assert refused["action_outcome"] == "refused"


@pytest.mark.parametrize("command,tool", [
    (["load", "checkpoint", "--wait"], "load"),
    (["cmd", "load", "slot=1", "--wait"], "command"),
    (["back_all", "--wait"], "back_all"),
    (["back", "--wait"], "back"),
    (["advance", "--wait"], "advance"),
    (["rewind", "--wait"], "rewind"),
    (["replay", "--wait"], "replay"),
])
def test_every_cli_wait_composite_defers_the_actions_screen(monkeypatch, command, tool):
    # A rewind reads its own landing and no wait follows it, so its reply
    # keeps the screen.
    deferred = tool != "rewind"
    seen = {}

    def dispatch(ctx, name, params, **kwargs):
        seen.setdefault(name, params)
        return {"success": True, "ok": True, "execution_applied": True}
    monkeypatch.setattr(cli, "handle_tool", dispatch)
    monkeypatch.setattr(cli, "_make_session", lambda *a, **k: type("S", (), {})())
    monkeypatch.setattr(cli, "_cli_context", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_save_session", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_emit_cli_result", lambda *a, **k: 0)
    monkeypatch.setattr(cli, "_cli_command_retry_guidance", lambda args, session, result, *a, **k: result)
    monkeypatch.setattr(cli, "_perform_wait", lambda *a, **k: 0)
    args = cli.build_parser().parse_args(command)
    handler = {"load": cli.cmd_load, "cmd": cli.cmd_cmd, "back_all": cli.cmd_back_all, "back": cli.cmd_back,
               "advance": cli.cmd_advance, "rewind": cli.cmd_rewind, "replay": cli.cmd_replay}[command[0]]
    handler(args, None)
    assert (seen[tool].get("_screen_deferred") is True) is deferred, seen


def test_a_screen_only_in_a_nested_wait_is_folded_and_publishable():
    from vnflight.format import build_state_data, format_state_text
    from vnflight.sections import present_sections
    ctx = session(chooser(list_collapse="closed"))
    data = build_state_data(_scraped_button_state(chooser(list_collapse="closed")))
    nested = dict(format_state_text(data, verbose=True), _data=data)
    result = {"success": True, "command": "load", "wait": nested}
    present_sections(ctx, "load", result)
    assert "LIST (closed)" in nested["buttons"]
    assert result["_data"] is data and result["_closed_sections"]


@pytest.mark.parametrize("target", ["3", "Done"])
def test_a_screen_only_in_a_nested_wait_publishes_the_rows_it_printed(target):
    """A folded LIST and an open Done, printed only in the nested wait: the
    reply's table holds Done at its number and as delivered evidence."""
    from vnflight.format import build_state_data, format_state_text
    from vnflight.presented_table import publish_binding, read_table, rendered_binding
    from vnflight.sections import present_sections
    from test_tree_sections import act, acted
    ctx = session(chooser(list_collapse="closed"))
    data = build_state_data(_scraped_button_state(chooser(list_collapse="closed")))
    nested = dict(format_state_text(data, verbose=True), _data=data)
    result = {"success": True, "command": "load", "wait": nested}
    present_sections(ctx, "load", result)
    assert "3: Done" in nested["buttons"] and "LIST (closed)" in nested["buttons"]
    publish_binding(ctx, rendered_binding(result), result)
    table = read_table(ctx.client)
    assert [(row.get("number"), row.get("label")) for row in table.controls or ()
            if row.get("label") == "Done"] == [(3, "Done")]
    assert any(row.get("display_label") == "Done" for row in table.interactions or ())
    outcome = act(ctx, target)
    assert outcome.get("reason") is None and outcome.get("ok") is not False, outcome
    assert acted(ctx) == ["Done"]


def _bound(client):
    return (client.last_request_id, client.last_choices, client.last_actionable_snapshot,
            client.last_rendered_epoch)


@pytest.mark.parametrize("deferred", [True, False])
def test_a_deferred_action_s_reads_record_no_binding(deferred):
    """back_all reads the screen it landed on. With its screen deferred that
    read shows no one, so the rendered decision and its timeline stay (the
    CLI session file saves them); shown, the read records them as before."""
    ctx = session(chooser(list_collapse="closed"))
    client = ctx.client
    client.instance_id = "owned-instance"
    client.last_request_id, client.last_choices = "earlier", ["Earlier"]
    client.last_actionable_snapshot, client.last_rendered_epoch = {"earlier": True}, ("earlier", 0)
    before = _bound(client)
    result = handle_tool(ctx, "back_all", {"_screen_deferred": True} if deferred else {})
    assert result.get("action_outcome") == "applied", result
    assert (_bound(client) == before) is deferred, _bound(client)


def test_a_held_private_read_records_its_binding_only_when_applied():
    from types import SimpleNamespace
    from vnflight import presented_table as pt
    client = SimpleNamespace(last_request_id="earlier", last_choices=None, last_actionable_snapshot=None,
                             last_rendered_epoch=("earlier", 0), instance_id="owned", _acted_request_id=None,
                             _instance_reset_generation=2)
    ctx = SimpleNamespace(client=client)
    reply = {"pending": "1: Open", "_pending_raw": {"id": "menu", "choices": ["Open"]}}
    held = pt.HeldRead()
    with pt.private_read(client, hold=held):
        pt.publish(ctx, reply, kind="read")
    assert (client.last_request_id, client.last_rendered_epoch) == ("earlier", ("earlier", 0))
    held.apply(client)
    assert (client.last_request_id, client.last_choices, client.last_rendered_epoch) == (
        "menu", ["Open"], ("owned", 2))


def test_a_deferred_reply_marks_its_receipt_and_attaches_its_images(monkeypatch):
    """A deferred reply is still the action's reply: its receipt line is
    marked shown (the wait after it does not print it again) and the story
    it delivered gets its images."""
    from vnflight import handlers
    marked, attached = [], []
    monkeypatch.setattr(handlers, "_mark_rendered_receipt", lambda context, result: marked.append(result))

    class Visual:
        def scope(self, client):
            return "scope"

        def begin(self, client, arguments):
            return "boundary"

        def attach(self, context, final, scope, arguments, **kwargs):
            attached.append(kwargs.get("tool_name"))
            return final

        def save_pending(self, client):
            pass
    ctx = session(chooser(list_collapse="closed"))
    ctx.visual_delivery = Visual()
    ctx.output_format = "text"
    result = handle_tool(ctx, "back_all", {"_screen_deferred": True})
    assert result.get("action_outcome") == "applied" and "buttons" not in result
    assert len(marked) == 1 and attached == ["back_all"]


def test_without_screen_removes_the_whole_screen_group():
    """Every field the renderer adds for the screen goes together: the menu,
    the buttons, the inputs with a named bar's guidance, the interaction
    rows, the decision's timer with its guidance; the story and the outcome
    stay. A renderer field the screen adds outside SCREEN_FIELDS fails here."""
    import copy
    from vnflight.format import SCREEN_FIELDS, build_state_data, format_state_text
    from vnflight.presented_table import without_screen
    meter = [dict(kind="bar", id="input:meter", label="Pressure", availability="discovery_only",
                  screen="panel", layer="screens", operations=[], value=3, range=4)]
    bare = {"status": "running", "game_state": {"stats": {"hp": 3}}}
    screen = chooser(list_collapse="closed")
    screen["game_state"].update(input_controls=meter, stats={"hp": 3})
    menu = copy.deepcopy(screen)
    menu["pending_request"] = {"type": "choice_request", "id": "owned", "choices": ["Open the box", "Walk away"]}
    timed = copy.deepcopy(menu)
    timed["game_state"]["timed_choice"] = {"held": True, "remaining": 7.0, "timer_count": 1,
                                           "outcomes": [{"kind": "game_defined"}]}
    deadline = copy.deepcopy(menu)
    deadline["game_state"]["timed_choice"] = {"held": True, "remaining": 7.0,
                                              "outcomes": [{"kind": "jump", "target": "too_late"}]}
    plain = format_state_text(build_state_data(_scraped_button_state(bare)), verbose=True)
    for raw in (screen, menu, timed, deadline):
        data = build_state_data(_scraped_button_state(raw))
        shown = format_state_text(data, verbose=True)
        added = {key for key in shown if key not in plain or shown[key] != plain[key]}
        # The timer's pacing sentence is the screen's while it is the timer's.
        screen_pacing = {"pacing_guidance"} if shown.get("_timer_pacing") else set()
        assert added - {"_presentation"} - screen_pacing <= set(SCREEN_FIELDS), added - set(SCREEN_FIELDS)
        reply = without_screen(dict(shown, _data=data, text="The lid creaks.", action_outcome="applied"))
        assert not set(reply) & set(SCREEN_FIELDS), set(reply) & set(SCREEN_FIELDS)
        assert "Pressure" not in repr(reply) and "Open the box" not in repr(reply)
        assert "timer" not in repr(reply).lower(), reply
        assert reply["text"] == "The lid creaks." and reply["action_outcome"] == "applied"


def test_without_screen_keeps_a_pacing_notice_that_is_not_the_timer_s():
    from vnflight.presented_table import without_screen
    timer = "A game timer on this screen is held."
    kept = without_screen({"pacing_guidance": "Auto-advance is off.", "_timer_pacing": timer,
                           "timed_choice": {"held": True}})
    assert kept == {"pacing_guidance": "Auto-advance is off."}
    assert without_screen({"pacing_guidance": timer, "_timer_pacing": timer}) == {}


@pytest.mark.parametrize("timer", [False, True], ids=["untimed", "held-timer"])
@pytest.mark.parametrize("as_json", [False, True])
def test_cli_load_wait_shows_the_restored_screen_once(bridge, tmp_path, as_json, timer):  # noqa: F811
    """A real CLI load --wait against a bridge: the restored narration
    appears once, the choice, a named bar's value and a held timer only in
    the wait half, in text and in friendly JSON."""
    import json
    import subprocess
    import sys
    import time
    from credential_helpers import provision
    from test_command_eviction_http import cli_environment
    from test_input_retirement_http import shim
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    command = [sys.executable, "-m", "vnflight.cli"] + (["--json"] if as_json else []) + [
        "load", "checkpoint", "--wait", "--timeout", "2"]
    proc = subprocess.Popen(command, env=environment, cwd=tmp_path, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        deadline = time.monotonic() + 15
        sent = None
        while time.monotonic() < deadline and not sent:
            sent = shim(peer, "GET", "command")[1]["command"]
            time.sleep(.025)
        assert sent and sent["name"] == "load"
        nonce = sent["nonce"]
        meter = dict(kind="bar", id="input:meter", label="Pressure", availability="discovery_only",
                     screen="panel", layer="screens", operations=[], value=3, range=4)
        for event in [
            dict(type="game_resumed", reason="load", restore_id="restore", command_nonce=nonce),
            dict(type="command_result", command="load", nonce=nonce, success=True,
                 slot="checkpoint", restore_id="restore"),
            dict(type="narration", text="The lid creaks."),
            dict(type="load_ready", restore_id="restore", command_nonce=nonce,
                 screen_content=dict(screens=["choice"], texts=[], buttons=[]),
                 game_state=dict(input_controls=[meter], **(dict(timed_choice=dict(
                     held=True, remaining=7.0, timer_count=1,
                     outcomes=[dict(kind="game_defined")])) if timer else {})),
                 pending_request=dict(type="choice_request", id="owned",
                                      choices=["Open the box", "Walk away"])),
        ]:
            code, reply = shim(peer, "POST", "event", event)
            assert code == 200, (event["type"], reply)
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, out + err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert out.count("The lid creaks.") == 1, out
    if as_json:
        docs, rest = [], out
        while rest.strip():
            doc, end = json.JSONDecoder().raw_decode(rest.lstrip())
            docs.append(doc)
            rest = rest.lstrip()[end:]
        assert len(docs) >= 2, docs
        assert "Open the box" not in json.dumps(docs[0]) and "Pressure" not in json.dumps(docs[0]), docs[0]
        assert "Open the box" in json.dumps(docs[-1]) and "Pressure" in json.dumps(docs[-1]), docs[-1]
        assert "timer" not in json.dumps(docs[0]).lower(), docs[0]
        assert ("timed_choice" in docs[-1] and "game timer" in json.dumps(docs[-1])) is timer, docs[-1]
    else:
        assert out.count("1: Open the box") == 1 and out.count("Pressure 3/4") == 1, out
        assert out.count("A game timer on this screen") == out.count("Timer actions:") == int(timer), out


def test_a_closed_stream_and_withheld_story_retire_the_whole_decision_surface():
    """The decision surface is one group (format.DECISION_FIELDS): a closed
    stream and a decision withheld behind unread story drop all of it,
    the decision's interaction rows included."""
    from vnflight import handlers
    from vnflight.format import DECISION_FIELDS
    data = {key: ["owned"] for key in DECISION_FIELDS}
    data.update(text="The lid creaks.", unread_story=True)
    handlers._strip_live_surface(data)
    assert data == {"text": "The lid creaks."}
    data = {key: ["owned"] for key in DECISION_FIELDS}
    ctx = session(chooser())
    ctx.client.cursor = 1
    raw = {"pending_request": {"id": "owned", "_seq": 5},
           "transcript": [{"type": "narration", "text": "The lid creaks.", "_seq": 4}]}
    handlers._withhold_unread_decision(ctx, raw, data)
    assert not set(data) & set(DECISION_FIELDS) and data["unread_story"] is True, data
