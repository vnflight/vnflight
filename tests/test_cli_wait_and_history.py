"""CLI follow-up waits, full-history reads and info paths."""
import json

import pytest

from scripted_game import AUTO
from test_rewind_landing_frame import rewinding_game
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import cli, format as vf
from vnflight.bridge import GameState
from vnflight.client import BridgeClient


def test_wait_help_discloses_possible_first_execution(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["wait", "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "wait may resend the original request and run it for the first time" in help_text
    assert "unconfirmed: exit 3" in help_text


def _run_cli(game, monkeypatch, argv, entry):
    vf.set_text_interface("cli")
    monkeypatch.setattr(cli, "_make_session", lambda *_: game.client)
    monkeypatch.setattr(cli, "_cli_context", lambda *_: game.ctx)
    monkeypatch.setattr(cli, "_save_session", lambda *_: None)
    args = cli.build_parser().parse_args(argv)
    return entry(args, {})


@pytest.mark.parametrize("command", ["rewind", "cmd rewind"])
def test_rewind_wait_leaves_landing_held(command, running_bridge, monkeypatch, capsys):  # noqa: F811
    """Raw and named rewind --wait send the same game commands: the rewind only."""
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    def release(peer, request):
        peer.ev("command_result", command="release_rewind_hold", nonce=request["nonce"],
                success=True, released=True)
        peer.frame(status=AUTO, new=True)
        peer.ev("narration", text="Past the landing.")
        peer.menu("next", ["Continue", "Leave"])

    game.script["release_rewind_hold"] = release
    try:
        entry = cli.cmd_cmd if command.startswith("cmd") else cli.cmd_rewind
        assert _run_cli(game, monkeypatch, [*command.split(), "--wait", "--timeout", "4"], entry) == 0
        output = capsys.readouterr().out
        assert "Landing line 1." in output
        assert "Past the landing." not in output
        assert [row["name"] for row in game.log] == ["rewind"], output
    finally:
        game.close()


def _stepping_game(server, monkeypatch, name):
    from scripted_game import Game
    game = Game(server, "steps-" + name.replace(" ", "-"), monkeypatch)

    def step(peer, request):
        peer.ev("command_result", command=request["name"], nonce=request.get("nonce"), success=True)
        peer.frame(status=AUTO, new=True)
        peer.ev("narration", text="After the step.")
        peer.menu("after", ["Stay", "Go"])

    game.script["advance"] = step
    game.frame(status=dict(AUTO, line_awaits_click=True))
    return game


@pytest.mark.parametrize("command", ["advance"])
def test_raw_and_named_wait_send_the_same_game_commands(command, running_bridge, monkeypatch, capsys):  # noqa: F811
    """A raw cmd <x> --wait decides its follow-up wait as its named twin does."""
    logs, outputs = {}, {}
    for argv, entry in (([command], getattr(cli, "cmd_" + command)), (["cmd", command], cli.cmd_cmd)):
        game = _stepping_game(running_bridge, monkeypatch, " ".join(argv))
        try:
            rc = _run_cli(game, monkeypatch, [*argv, "--wait", "--timeout", "4"], entry)
            outputs[argv[0]] = capsys.readouterr().out
            logs[argv[0]] = [row["name"] for row in game.log]
            assert rc == 0, outputs[argv[0]]
        finally:
            game.close()
    assert logs[command] == logs["cmd"], (logs, outputs)
    assert all("Go" in text for text in outputs.values()), outputs


def _history_client(game, monkeypatch, reads=None):
    """A client reading `game` through the bridge's own /state and /transcript replies."""
    client = BridgeClient()

    def read(path, params=None, **_):
        params = params or {}
        if reads is not None:
            reads.append(path)
        if path == "/transcript":
            return 200, game.get_transcript_response(int(params.get("last", 0) or 0))
        assert path == "/state"
        return 200, game.get_state(since=int(params.get("since", 0)))

    monkeypatch.setattr(client, "_get", read)
    return client


def _poll_all(client, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", lambda *_: client)
    monkeypatch.setattr(cli, "_save_session", lambda *_: None)
    args = cli.build_parser().parse_args(["--json", "poll", "--all"])
    rc = cli.cmd_poll(args, None)
    return rc, json.loads(capsys.readouterr().out)


def test_poll_all_reads_every_retained_row_past_the_response_cap(tmp_path, monkeypatch, capsys):
    """Six 1 MiB rows overflow the full-state reply; all six are still retained and shown."""
    game = GameState(storage_dir=str(tmp_path))
    try:
        for index in range(6):
            game.push_event(dict(type="narration", text=str(index) + "x" * (1024 * 1024)))
        retained = [row["_seq"] for row in game.get_transcript(0)]
        assert game.get_state().get("transcript_truncated")
        client = _history_client(game, monkeypatch)
        client.cursor = retained[-1]
        rc, response = _poll_all(client, monkeypatch, capsys)
        assert rc == 0
        received = [row["_seq"] for row in response["events"]
                    if row["type"] == "narration" and not row.get("event_gap")]
        gaps = [row["text"] for row in response["events"] if row.get("event_gap")]
        assert received == retained, (retained, received, gaps)
        assert not gaps
    finally:
        game._close_log()


def test_poll_all_still_reports_history_the_bridge_trimmed(tmp_path, monkeypatch, capsys):
    """Rows the bridge no longer retains stay a gap; retained rows past the cap are shown."""
    game = GameState(storage_dir=str(tmp_path))
    game._max_transcript = 4
    try:
        for index in range(6):
            game.push_event(dict(type="narration", text=str(index) + "x" * (1024 * 1024 + 1024)))
        retained = [row["_seq"] for row in game.get_transcript(0)]
        assert len(retained) == 4 and game.get_state().get("transcript_truncated")
        client = _history_client(game, monkeypatch)
        client.cursor = retained[-1]
        rc, response = _poll_all(client, monkeypatch, capsys)
        assert rc == 0
        received = [row["_seq"] for row in response["events"]
                    if row["type"] == "narration" and not row.get("event_gap")]
        gaps = [(row["gap_from"], row["gap_to"]) for row in response["events"] if row.get("event_gap")]
        assert received == retained
        assert gaps == [(1, retained[0] - 1)]
    finally:
        game._close_log()


def test_poll_all_refuses_history_from_another_game_instance(tmp_path, monkeypatch, capsys):
    """A retained-history read that lands on a replaced game is not shown as this game's."""
    game = GameState(storage_dir=str(tmp_path))
    try:
        for index in range(6):
            game.push_event(dict(type="narration", text=str(index) + "x" * (1024 * 1024)))
        client = _history_client(game, monkeypatch)
        client.cursor = game.get_transcript(0)[-1]["_seq"]
        original = game.get_transcript_response

        def replaced(last):
            return dict(original(last), instance_id="another-instance")

        monkeypatch.setattr(game, "get_transcript_response", replaced)
        rc, response = _poll_all(client, monkeypatch, capsys)
        assert rc != 0
        assert response.get("reason") == "history_read_incomplete", response
    finally:
        game._close_log()


_EARLIER = "fixture-earlier-action"


def _boundary_client():
    """Scripted bridge replies: a rollback at action 9, and a settled receipt from action 8."""
    import copy
    state = dict(instance_id="fixture-instance", reset_generation=0, status="running",
                 event_counter=17, transcript_floor=1,
                 transcript=[dict(type="game_resumed", reason="rollback", action_id=9, _seq=17)])
    receipt = dict(action_nonce=_EARLIER, action_id=8, reset_generation=0,
                   transaction_state="settled", delivery_end=16, success=True,
                   events=[dict(type="narration", text="Earlier timeline only.", action_id=8, _seq=15)],
                   settled_pending=dict(type="choice", id="earlier-menu", choices=["Earlier choice"]))
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, params=None, **_):
        if path == "/state":
            return 200, copy.deepcopy(state)
        if path == "/transaction":
            return 200, {"transaction": copy.deepcopy(receipt)}
        if path == "/screen":
            return 200, {"screen": None}
        raise AssertionError(path)

    client._get = get
    return client


def test_a_later_cli_call_keeps_the_rollback_fence_of_an_unresolved_action(tmp_path, monkeypatch, capsys):
    """A rollback one CLI call saw still fences the action's older receipt in the next call."""
    from vnflight.lib import ClientState
    work = str(tmp_path)
    args = cli.build_parser().parse_args(["state"])
    first = _boundary_client()
    # Admission lost the response naming the bridge action id.
    first._track_action_nonce(_EARLIER)
    cli._save_session(first, args, ClientState(work), strict=True)
    observer = _boundary_client()
    monkeypatch.setattr(cli, "_select_cli_session", lambda *_: observer)
    assert cli.cmd_state(args, ClientState(work)) == 0
    assert observer._action_boundary_floor_by_nonce.get(_EARLIER) == 9
    capsys.readouterr()
    later = _boundary_client()
    monkeypatch.setattr(cli, "_select_cli_session", lambda *_: later)
    wait_args = cli.build_parser().parse_args(["--json", "wait", "--action-nonce", _EARLIER, "--timeout", "0.2"])
    cli.cmd_wait(wait_args, ClientState(work))
    output = capsys.readouterr().out
    assert later._action_boundary_floor_by_nonce.get(_EARLIER) == 9 or _EARLIER not in later._active_action_nonces
    assert "Earlier timeline only." not in output, output
    assert "Earlier choice" not in output, output


@pytest.mark.parametrize("floors", [[], {"n": 0}, {"n": "9"}, {"": 3}])
def test_a_malformed_saved_rollback_fence_is_refused_on_read(tmp_path, floors):
    from vnflight.lib import ClientState
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"session": {"cursor": 1, "action_boundary_floors": floors}}), encoding="utf-8")
    # As any malformed continuation: set aside, and the reader starts over.
    assert ClientState._read_state_locked(path) == {}
    assert not path.exists() and list(tmp_path.glob("state.json.corrupt-*"))


def _shared_path_info():
    from test_info_tool import game, session
    blocks = {
        "field": dict(header="Field", keys=["_area"], collapse="closed"),
        "mission": dict(header="Orders", parent="field", keys=["_mission"], collapse="closed"),
        "other": dict(header="Field/Orders", keys=["_backup"], collapse="closed"),
        "archive": dict(header="Archive"),
        "old": dict(header="Orders", parent="archive", keys=["_old"]),
    }
    stats = {"_area": "Hill", "_mission": "Meet the doctor", "_backup": "Spare kit", "_old": "Scout"}
    return session(game(stats=stats, inventory=[], info_blocks=blocks))


def test_a_full_name_two_blocks_share_is_refused_not_guessed():
    """A literal "Field/Orders" header and Orders inside Field: neither is picked by that name."""
    from test_info_tool import info
    ctx = _shared_path_info()
    direct = info(ctx, node="Field/Orders", format="json")
    assert direct.get("reason") == "ambiguous_info_block", direct
    assert direct["error"] == ('"Field/Orders" names 2 blocks; they cannot be told apart by that name. '
                               'Read "Field" to see the one inside it.')
    # The way the refusal gives reaches the nested block.
    parent = info(ctx, node="Field", format="json")
    assert parent["children"][0]["rows"][0]["value"] == "Meet the doctor"
    short = info(ctx, node="Orders", format="json")
    assert short["reason"] == "ambiguous_info_block"
    assert short["error"] == (
        '"Orders" names more than one block: "Archive/Orders", "Field/Orders". Use the full name. '
        '"Field/Orders" names 2 blocks; they cannot be told apart by that name. '
        'Read "Field" to see the one inside it.')
    # A full name only one block has still reads that block.
    assert info(ctx, node="Archive/Orders", format="json")["rows"][0]["value"] == "Scout"


@pytest.mark.parametrize("argv", [["wait", "--timeout", "nan"], ["wait", "--timeout", "-5"],
                                  ["wait", "--timeout", "inf"],
                                  ["load", "1-1", "--wait", "--timeout", "nan"],
                                  ["cmd", "advance", "--wait", "--timeout", "-1"]])
def test_cli_refuses_a_timeout_mcp_refuses_before_anything_runs(argv, monkeypatch, capsys):
    import sys

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("ran with an invalid timeout")

    monkeypatch.setattr(sys, "argv", ["vnflight", "--json", *argv])
    monkeypatch.setattr(cli, "_make_session", must_not_run)
    monkeypatch.setattr(cli, "ClientState", must_not_run)
    assert cli.main() == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["reason"] == "invalid_timeout", reply
    assert "finite nonnegative number" in reply["error"]


def test_raw_save_and_load_take_an_integer_slot_as_the_named_tools_do(monkeypatch):
    from types import SimpleNamespace as NS
    from vnflight import handlers, presented_table
    seen = {}

    def record(name):
        def handler(ctx, params):
            seen[name] = params
            return {"ok": True}
        return handler

    for name in ("save", "load"):
        monkeypatch.setitem(handlers._HANDLERS, name, record(name))
    monkeypatch.setattr(handlers, "_HANDLERS", dict(handlers._HANDLERS, command=lambda ctx, params: (
        handlers._HANDLERS[params["name"]](ctx, params["args"]))))
    monkeypatch.setattr(handlers, "run_public_tool", lambda ctx, name, params, handler: handler(ctx, params))
    monkeypatch.setattr(presented_table, "publish_binding", lambda *a, **k: None)
    ctx = NS(output_format="text", _presentation_lane_epoch=0, client=NS())
    for name in ("save", "load"):
        result = handlers._dispatch_tool(ctx, "command", {"name": name, "args": {"slot": 3}})
        assert result.get("reason") != "invalid_arguments", result
        assert seen[name]["slot"] == "3"


def test_raw_save_and_load_replies_read_as_the_named_tools():
    from vnflight import tool_text
    from vnflight.action_outcome import finalize_action_result
    vf.set_text_interface("mcp")
    save = finalize_action_result(dict(success=True, ok=True, confirmed=True, command="save",
                                       slot="namedh-before-boss-0123", nonce="n2", _load_name="Before boss!"))
    load = finalize_action_result(dict(success=True, ok=True, confirmed=True, command="load", slot="1-3",
                                       nonce="n1", text="Alice: We are back."))
    for name, result in (("save", save), ("load", load)):
        assert tool_text.answering_tool("command", result) == name
        assert (tool_text.render_tool_text(tool_text.answering_tool("command", result), result)
                == tool_text.render_tool_text(name, result))
    assert 'load(name="Before boss!")' in tool_text.render_tool_text(tool_text.answering_tool("command", save), save)


@pytest.mark.parametrize("history", [[], [dict(type="narration", text="Earlier.", _seq=1)]])
@pytest.mark.parametrize("json_output", [True, False])
def test_poll_all_reports_a_failed_live_read_even_with_history(history, json_output, monkeypatch, capsys):
    session = BridgeClient()
    responses = iter([
        (200, dict(instance_id="same", reset_generation=0, transcript=history)),
        (503, dict(error="reservation_busy", reason="reservation_busy", retryable=True)),
    ])
    monkeypatch.setattr(session, "_get", lambda *a, **kw: next(responses))
    monkeypatch.setattr(cli, "_make_session", lambda *_: session)
    monkeypatch.setattr(cli, "_save_session", lambda *_: None)
    args = cli.build_parser().parse_args((["--json"] if json_output else []) + ["poll", "--all"])
    assert cli.cmd_poll(args, None) == 1
    captured = capsys.readouterr()
    assert session.cursor == 0 and not session._prefetched_events
    if json_output:
        reply = json.loads(captured.out)
        assert reply["success"] is False and reply["http_status"] == 503
        assert reply.get("events", []) == history
        if history:
            assert reply["reason"] == "history_read_incomplete"
            assert reply["error_reason"] == "reservation_busy"
    else:
        assert ("Earlier." in captured.out) == bool(history)
        assert "reservation_busy" in captured.out + captured.err
        if history:
            assert "incomplete" in captured.err


@pytest.mark.parametrize("second_read", ["transcript_fails", "state_fails", "another_restart"])
@pytest.mark.parametrize("json_output", [True, False])
def test_a_restart_during_poll_all_without_its_history_is_reported_incomplete(
        second_read, json_output, monkeypatch, capsys):
    """The new game's history read failed: the rows the poll got are shown as only those, exit 1."""
    session = BridgeClient()
    session.instance_id = "old"
    session._instance_reset_generation = 0
    session.cursor = 5
    reads = []

    def get(path, **_):
        reads.append(path)
        if len(reads) == 1:
            return 200, dict(transcript=[dict(type="narration", text="old", _seq=1)],
                             instance_id="old", reset_generation=0)
        if path == "/state":
            if second_read == "state_fails":
                return 503, {}
            if second_read == "another_restart":
                return 200, dict(transcript=[dict(type="narration", text="third", _seq=1)],
                                 instance_id="third", reset_generation=0)
            return 200, dict(transcript_truncated=True, instance_id="new", reset_generation=0)
        assert path == "/transcript"
        return 503, {}

    def poll(**_):
        session.instance_id = "new"
        session.cursor = 7
        return [dict(type="narration", text="only the tail", _seq=7)]

    session._get, session.poll = get, poll
    monkeypatch.setattr(cli, "_make_session", lambda *_: session)
    monkeypatch.setattr(cli, "_save_session", lambda *_: None)
    args = cli.build_parser().parse_args((["--json"] if json_output else []) + ["poll", "--all"])
    assert cli.cmd_poll(args, None) == 1
    captured = capsys.readouterr()
    if json_output:
        reply = json.loads(captured.out)
        assert reply["reason"] == "history_read_incomplete" and reply["success"] is False
        assert [row["text"] for row in reply["events"]][-1] == "only the tail"
        assert "only the rows received since" in reply["events"][0]["text"]
    else:
        assert "only the tail" in captured.out and "could not be read" in captured.out
        assert "Retry poll --all" in captured.err


from scripted_game import game, running_bridge  # noqa: E402, F401


def test_cli_wait_at_title_prints_once_and_exits(game, monkeypatch):
    import argparse
    import contextlib
    import io
    from types import SimpleNamespace
    from clock_helpers import CLI_CLOCK_MODULES, HANDLER_CLOCK_MODULES, install_clock
    from vnflight import client as client_mod, handlers

    clock = SimpleNamespace(now=1000.0)
    clock.monotonic = lambda: clock.now
    clock.time = lambda: clock.now
    clock.sleep = lambda delay: setattr(clock, "now", clock.now + delay)
    install_clock(monkeypatch, clock, (*CLI_CLOCK_MODULES, *HANDLER_CLOCK_MODULES, client_mod))

    g = game("title-cli-loop")
    buttons = [
        {"id": f"main_menu:{label}", "screen": "main_menu", "label": label, "actions": [action], "action_strs": [action], "index": i}
        for i, (label, action) in enumerate((("Start", "Start"), ("Load", "ShowMenu"), ("Quit", "Quit")), 1)
    ]
    g.ev("context", context="main_menu")
    g.ev("screen_content", texts=["The Question"], buttons=buttons, screens=["main_menu"], main_menu=True, choices_covered=False, modal_screens=[])
    prev = vf._TEXT_INTERFACE[0]
    vf.set_text_interface("cli")
    rounds = []
    real_handle_tool = cli.handle_tool

    def counted_handle_tool(ctx, name, params):
        res = real_handle_tool(ctx, name, params)
        rounds.append(res)
        return res

    try:
        monkeypatch.setattr(cli, "handle_tool", counted_handle_tool)
        monkeypatch.setattr(cli, "_cli_context", lambda _session, _args: g.ctx)
        monkeypatch.setattr(cli, "_save_session", lambda *_a, **_k: None)
        args = argparse.Namespace(json=False, quiet=False, verbose=False, format=None, all=False)
        output = io.StringIO()
        started = clock.now
        with contextlib.redirect_stdout(output):
            assert cli._perform_wait(g.client, args, None, None) == 0
        assert len(rounds) == 1, rounds
        assert handlers.wait_reached_stop(rounds[0]), rounds[0]
        assert clock.now - started < 8.0, clock.now - started
        assert output.getvalue().count("title screen") == 1, output.getvalue()
    finally:
        vf.set_text_interface(prev)


@pytest.mark.parametrize("entry", ["existing_client", "new_cli"])
@pytest.mark.parametrize("dispatched", [False, True])
def test_load_between_cli_calls_keeps_act_without_replaying_input(
    running_bridge, tmp_path, monkeypatch, entry, dispatched
):  # noqa: F811
    from argparse import Namespace
    from credential_helpers import provision
    from vnflight.lib import ClientState

    client = provision(running_bridge, "owned-timeline-continuation")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(
        {
            "type": "game_state",
            "interactions": [
                {
                    "id": "owned-control",
                    "source": "button",
                    "type": "other",
                    "index": 1,
                    "display_label": "Owned control",
                    "screen": "owned",
                    "binding_revision": 1,
                }
            ],
        }
    )
    game.push_event({"type": "narration", "text": "Before the load"})
    assert client.state()["instance_id"] == game.instance_id
    accepted = client.act_transaction("owned-control", action_nonce="in-flight")
    assert accepted["transaction_state"] == "accepted"
    if dispatched:
        assert game.consume_command()["nonce"] == "in-flight"
    client.cursor = game.event_counter
    client._hold_events([{"type": "narration", "text": "Abandoned held row", "_seq": client.cursor}])
    client.last_request_id = "old-request"
    client.presented_decision = {"request_id": "old-request"}
    payload = dict(client._accepted_act_commands)
    started = dict(client._action_nonce_started)
    cli._save_session(client, Namespace(), ClientState(str(tmp_path / "continuation")))

    boundary = game.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
    game.push_event(
        {
            "type": "load_ready",
            "restore_id": "restore-1",
            "command_nonce": None,
            "screen_content": {"screens": ["story"], "texts": ["Loaded"], "buttons": []},
            "game_state": {"interactions": []},
            "pending_request": {"type": "choice_request", "id": "restored-menu", "choices": ["Continue", "Wait"]},
        }
    )
    game.push_event({"type": "narration", "text": "After the load"})
    if entry == "new_cli":
        fresh = BridgeClient(client.bridge_url, credential=client.credential)
        monkeypatch.setattr(cli, "_select_cli_session", lambda *args: fresh)
        client = cli._make_session(Namespace(), ClientState(str(tmp_path / "continuation")))
    else:
        client.state()
    assert client._active_action_nonces == ["in-flight"]
    assert client._accepted_act_commands == payload
    assert client._action_nonce_started == started
    assert client.cursor == boundary - 1
    assert not client._prefetched_events and client.presented_decision is None
    assert client.last_request_id is None
    nonce = client._next_auto_action_nonce()
    assert nonce == "in-flight"
    monkeypatch.setattr(client, "_post", lambda *a, **k: pytest.fail("Input resubmitted after load"))
    assert nonce not in client._uncertain_act_commands
    # The outcome is already final: one read with its usual request budget.
    transaction = client._wait_action_transaction(nonce, timeout=0).transaction
    assert transaction["transaction_state"] == "failed"
    assert transaction["action_nonce"] == "in-flight" and transaction.get("error")


@pytest.mark.parametrize("read_between", [False, True])
def test_state_between_cli_calls_keeps_story_parked_before_rollback(
    running_bridge, tmp_path, monkeypatch, read_between
):  # noqa: F811
    from argparse import Namespace
    from credential_helpers import provision
    from vnflight.client import preserve_prefetched_events
    from vnflight.handlers import _latest_fresh_timeline_boundary, handle_tool
    from vnflight.lib import ClientState

    client = provision(running_bridge, "owned-rollback-parked")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "game_started", "game": "owned-rollback-parked"})

    def _proc():
        fresh = BridgeClient(client.bridge_url, credential=client.credential)
        monkeypatch.setattr(cli, "_select_cli_session", lambda *args: fresh)
        return cli._make_session(Namespace(), ClientState(str(tmp_path / "continuation")))

    def _tool(session, name, params):
        res = handle_tool(cli._cli_context(session, Namespace()), name, params)
        cli._save_session(session, Namespace(), ClientState(str(tmp_path / "continuation")))
        return res

    _tool(_proc(), "wait", {"timeout": 1.5, "_min_wait": 0})
    game.push_event({"type": "narration", "text": "Line shown before the rollback"})
    game.push_event({"type": "game_resumed", "reason": "rollback"})
    game.push_event({"type": "narration", "text": "Rollback landing line"})
    session = _proc()
    preserve_prefetched_events(session, session.poll(timeout=0))
    cli._save_session(session, Namespace(), ClientState(str(tmp_path / "continuation")))
    if read_between:
        _tool(_proc(), "state", {})
    session = _proc()
    if read_between:
        assert _latest_fresh_timeline_boundary(cli._cli_context(session), session._prefetched_events) is None
    text = _tool(session, "wait", {"timeout": 1.5, "_min_wait": 0}).get("text", "")
    assert text.count("Line shown before the rollback") == 1
    assert text.count("Rollback landing line") == 1
    assert text.index("Line shown before the rollback") < text.index("Rollback landing line")


@pytest.mark.parametrize("selector", [True, False])
def test_quiet_launch_then_first_wait_reads_opening_story_with_or_without_selector(
    running_bridge, tmp_path, monkeypatch, selector
):  # noqa: F811
    from argparse import Namespace
    from credential_helpers import provision
    from vnflight.lib import ClientState

    client = provision(running_bridge, "owned-launch-opening")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    slot = str(client.credential.binding.slot_id)
    monkeypatch.setattr(cli, "_select_cli_session", lambda *args: BridgeClient(client.bridge_url, credential=client.credential))
    monkeypatch.setattr(cli, "launch_game", lambda *a, **k: (True, "Launched", slot))
    state = ClientState(str(tmp_path / "continuation"))
    args = Namespace(
        game="owned",
        bridge=client.bridge_url,
        games_dir=None,
        fast_forward=False,
        auto=False,
        timeout=None,
        save_slot=None,
        quiet=True,
        json=False,
        wait=False,
        target_slot=None,
        token=None,
        defer_default_profile=True,
    )
    assert cli.cmd_launch(args, state) == 0
    game.push_event({"type": "game_started", "game": "owned-launch-opening"})
    game.push_event({"type": "narration", "text": "Opening line one"})
    game.push_event({"type": "dialogue", "character": "Mira", "text": "Opening line two"})
    later = Namespace(target_slot=slot if selector else None)
    session = cli._make_session(later, ClientState(str(tmp_path / "continuation")))
    cli._mark_current_events_seen_for_explicit_wait(session, later)
    texts = [event.get("text") for event in session.poll(timeout=0)]
    assert "Opening line one" in texts and "Opening line two" in texts


from session_fixtures import agent_sessions  # noqa: F401


@pytest.mark.parametrize("json_mode", [False, True])
def test_missing_explicit_slot_refuses_mutating_act_without_queueing(
    monkeypatch, tmp_path, capsys, json_mode, agent_sessions
):  # noqa: F811
    import sys

    fixture = agent_sessions[0]
    for key, value in fixture.environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli, "default_state_dir", lambda: str(tmp_path / "continuation"))
    monkeypatch.setattr(
        sys,
        "argv",
        ["vnflight", "--slot", "missing"] + (["--json"] if json_mode else []) + ["act", "Start"],
    )
    assert cli.main() == 1
    output = capsys.readouterr().out
    message = json.loads(output)["error"] if json_mode else output
    assert "is not running in this session" in message
    assert fixture.server.slots.get(fixture.client.credential.binding.slot_id).pending_command is None
