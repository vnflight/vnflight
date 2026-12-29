"""CLI adapters exercise the same consumption and receipt rules as MCP."""
from vnflight import lifecycle_handlers
from vnflight import navigation_handlers
import json
from argparse import Namespace

import pytest

from vnflight import cli, handlers
from vnflight.client import BridgeClient
from vnflight.lib import ClientState
from test_bridge_http import provisioned_bridge, _assign_slot
from test_handlers import MockClient


def args(**values):
    return Namespace(**dict({"json": False, "quiet": False, "verbose": False}, **values))


@pytest.fixture
def runtime(provisioned_bridge, monkeypatch, tmp_path):
    slot = _assign_slot(provisioned_bridge)
    game = provisioned_bridge.manager.get(slot)
    game.push_event({"type": "context", "context": "in_game"})
    client = BridgeClient("http://127.0.0.1:" + str(provisioned_bridge.port), credential=provisioned_bridge.clients[slot].credential)
    client.slot_prefix = "/" + str(slot)
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    state = ClientState(str(tmp_path / "cli-state"))
    return game, client, state


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("boundary", ["choice", "input", "timeout"])
def test_wait_preserves_story_at_each_exit(runtime, capsys, json_mode, boundary):
    game, client, state = runtime
    game.push_event({"type": "narration", "text": "Unique scene before the boundary."})
    if boundary == "choice":
        game.set_pending_request({"type": "choice_request", "id": "next", "choices": ["Stay", "Leave"]})
    elif boundary == "input":
        game.set_pending_request({"type": "input_request", "id": "name", "prompt": "Your name?"})
    assert cli._perform_wait(client, args(json=json_mode), state, 3.0) == 0
    output = capsys.readouterr().out
    assert output.count("Unique scene before the boundary.") == 1
    if boundary == "choice":
        assert "Stay" in output
        assert output.index("Unique scene") < output.index("Stay")
    if boundary == "input":
        assert "Your name?" in output
    if json_mode:
        assert json.loads(output)["story"][0]["text"] == "Unique scene before the boundary."
    assert state.get_cursor(client.bridge_url + client.slot_prefix) == client.cursor
    assert cli._perform_wait(client, args(json=json_mode), state, .1) == 0
    assert "Unique scene before the boundary." not in capsys.readouterr().out


def test_json_wait_keeps_response_disconnect_diagnostic_on_stderr(
        runtime, provisioned_bridge, monkeypatch, capsys):
    """A real HTTP response failure must not prefix the CLI's JSON payload."""
    import threading
    from urllib.parse import parse_qs, urlsplit
    from vnflight import diagnostics
    from vnflight.bridge import BridgeHandler

    game, client, state = runtime
    game.push_event({"type": "narration", "text": "Unique scene before the boundary."})
    consumed_cursor = game.event_counter
    original = BridgeHandler._respond_json
    injected = threading.Event()
    written = threading.Event()
    select_lock = threading.Lock()
    diagnostic = '[bridge] client closed connection mid-response (' + client.slot_prefix + '/state)'
    original_write = diagnostics.write_line

    def write_line(message):
        original_write(message)
        if str(message) == diagnostic:
            written.set()

    monkeypatch.setattr(diagnostics, 'write_line', write_line)

    def respond(handler, data, status=200, **kwargs):
        route = urlsplit(handler.path)
        eligible = (handler.server is provisioned_bridge.server
                    and not getattr(handler, '_buffer_response', False)
                    and route.path == client.slot_prefix + '/state'
                    and parse_qs(route.query).get('since') == [str(consumed_cursor)]
                    and status == 200)
        with select_lock:
            inject = eligible and not injected.is_set()
            if inject:
                injected.set()
        if not inject:
            return original(handler, data, status, **kwargs)
        underlying = handler.wfile

        class DisconnectOnBody:
            writes = 0

            def __getattr__(self, name):
                return getattr(underlying, name)

            def write(self, body):
                self.writes += 1
                if self.writes == 2:  # Headers were sent; fail the response body.
                    raise ConnectionResetError('Owned response-write fault')
                return underlying.write(body)

        handler.wfile = DisconnectOnBody()
        try:
            return original(handler, data, status, **kwargs)
        finally:
            handler.wfile = underlying

    monkeypatch.setattr(BridgeHandler, '_respond_json', respond)
    assert cli._perform_wait(client, args(json=True), state, 3.0) == 0
    assert injected.is_set()
    assert written.wait(2), 'Production diagnostic must reach its actual output stream'
    captured = capsys.readouterr()
    assert captured.out.count("Unique scene before the boundary.") == 1
    assert json.loads(captured.out)["story"][0]["text"] == "Unique scene before the boundary."
    assert captured.err.count(diagnostic) == 1
    assert diagnostic not in captured.out
    assert state.get_cursor(client.bridge_url + client.slot_prefix) == client.cursor
    assert cli._perform_wait(client, args(json=True), state, .1) == 0
    assert "Unique scene before the boundary." not in capsys.readouterr().out


@pytest.mark.parametrize("json_mode", [False, True])
def test_modal_close_wait_uses_current_choices(runtime, capsys, json_mode):
    game, client, state = runtime
    game.push_event({"type": "screen_content", "screens": ["audit"], "modal_screens": ["audit"],
                     "buttons": [{"label": "Old audit choice", "actions": ["Return"]}]})
    game.set_pending_request({"type": "choice_request", "id": "lab", "choices": ["Search partition", "Leave lab"]})
    game.push_event({"type": "screen_content", "screens": ["nvl", "hud"],
                     "texts": [], "choices": ["Search partition", "Leave lab"]})
    client.cursor = game.event_counter
    for _ in range(2):
        assert cli._perform_wait(client, args(json=json_mode), state, .5) == 0
        output = capsys.readouterr().out
        assert "Search partition" in output
        assert "Old audit choice" not in output


@pytest.mark.parametrize("result", [
    {"ok": False, "error": "load refused"},
    {"ok": False, "acceptance_unknown": True, "error": "load unconfirmed"},
    {"success": True},
])
def test_load_reconciles_only_a_confirmed_timeline(monkeypatch, capsys, result):
    client = MockClient()
    unread = {"type": "narration", "text": "Unread old timeline", "_seq": 7}
    client._prefetched_events = [unread]
    client.cursor = 7
    client.command = lambda *a, **kw: dict(result)
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    saved = []
    monkeypatch.setattr(cli, "_save_session", lambda *a: saved.append(list(client._prefetched_events)))
    rc = cli.cmd_load(args(slot="checkpoint", wait=False), object())
    assert rc == (3 if result.get("acceptance_unknown") else 0 if result.get("success") else 1)
    assert client.cursor == 7
    # An unqualified success receipt supplies no authoritative boundary.
    # Never discard unread output merely because the command returned.
    assert saved[-1] == [unread]


def test_unbounded_wait_keeps_waiting_through_empty_handler_returns(monkeypatch, capsys):
    client = MockClient()
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    calls = []
    def handle(ctx, name, params):
        calls.append((ctx, name, params))
        if len(calls) < 3:
            return {"text": "(no new events)"}
        return {"text": "Story finally arrives", "pending": "Choose Stay or Leave"}
    monkeypatch.setattr(cli, "handle_tool", handle)
    monkeypatch.setattr(cli.time, "sleep", lambda *a: None)
    assert cli._perform_wait(client, args(), object(), None) == 0
    assert len(calls) == 3
    assert all(row[1] == "wait" and row[0] is calls[0][0] for row in calls)
    # Chunks of at most 60 s; the first ones end early enough for the stall notice.
    assert all(0 < row[2]["timeout"] <= 60 for row in calls)
    output = capsys.readouterr().out
    assert output.count("Story finally arrives") == 1
    assert "no new events" not in output


@pytest.mark.parametrize("json_mode", [False, True])
def test_explicit_deadline_is_not_extended_by_story(monkeypatch, capsys, json_mode):
    client = MockClient()
    now = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    def handle(ctx, name, params):
        assert params["timeout"] == 2
        assert params["_result_deadline"] == 102
        now[0] = 102
        return {"story": [{"text": "Timed story"}]} if json_mode else {"text": "Timed story"}
    monkeypatch.setattr(cli, "handle_tool", handle)
    assert cli._perform_wait(client, args(json=json_mode), object(), 2) == 0
    assert capsys.readouterr().out.count("Timed story") == 1


def test_input_runs_shared_post_input_hook_once_and_saves_held_story(monkeypatch, capsys):
    client = MockClient()
    def input_text(text, *, wait=False, timeout=5):
        assert wait, 'Default CLI input must observe native confirmation before its adapter hook'
        return {"ok": True, "success": True, "confirmed": True}
    client.input_text = input_text
    held = {"type": "narration", "text": "Answer narration"}
    calls = []
    def after_input(ctx, result, text, **kwargs):
        calls.append(text)
        ctx.client._prefetched_events = [held]
    monkeypatch.setattr(navigation_handlers, "_run_after_input_text_hook", after_input)
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    saved = []
    monkeypatch.setattr(cli, "_save_session", lambda *a: saved.append(list(client._prefetched_events)))
    default_args = cli.build_parser().parse_args(['--json', '--debug-json', 'input', 'Ada'])
    assert not default_args.wait  # This flag controls the subsequent story wait.
    assert cli.cmd_input(default_args, object()) == 0
    assert calls == ["Ada"]
    assert saved == [[held]]
    result = json.loads(capsys.readouterr().out)
    assert result["confirmed"] is True


@pytest.mark.parametrize("json_mode", [False, True])
def test_suspended_delivery_ends_wait_without_losing_consumed_story(runtime, capsys, json_mode):
    import time
    game, client, state = runtime
    game.push_event({"type": "narration", "text": "Delivered before outage"})
    game.transport_status({"state": "suspended", "suspension_id": "held", "retryable": True})
    started = time.monotonic()
    assert cli._perform_wait(client, args(json=json_mode), state, 20) == 1
    assert time.monotonic() - started < 5
    output = capsys.readouterr().out
    assert "Delivered before outage" in output
    assert "suspended" in output
    assert cli.cmd_recover(args(json=True, retry=True), state) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["accepted"] is True
    assert game.transport_status()["retry_requested"]
    assert not game.pending_commands


def test_json_wait_diagnostics_are_explicit(runtime, capsys):
    game, client, state = runtime
    game.push_event({"type": "narration", "text": "Diagnostic row"})
    assert cli._perform_wait(client, args(json=True, diag=True), state, .5) == 0
    output = json.loads(capsys.readouterr().out)
    assert any(e.get("text") == "Diagnostic row" and "_seq" in e for e in output["diag_events"])


@pytest.mark.parametrize("health", ["retrying", "degraded"])
def test_transient_transport_keeps_cli_wait_until_recovered_decision(runtime, capsys, health):
    import threading
    import time
    game, client, state = runtime
    game.push_event({"type": "narration", "text": "Delivered before retry"})
    game.transport_status({"state": health, "retryable": True})
    recovered = threading.Event()

    def recover():
        time.sleep(.3)
        game.transport_status({"state": "healthy"})
        game.set_pending_request({"type": "choice_request", "id": "after-retry", "choices": ["Continue after retry"]})
        recovered.set()

    worker = threading.Thread(target=recover)
    worker.start()
    try:
        assert cli._perform_wait(client, args(), state, 5) == 0
        assert recovered.is_set(), "An ambient retry must not end an in-flight wait"
        output = capsys.readouterr().out
        assert output.count("Delivered before retry") == 1
        assert "Continue after retry" in output
    finally:
        worker.join(timeout=2)
        assert not worker.is_alive()


def test_wait_does_not_checkpoint_consumed_story_if_output_fails(monkeypatch):
    client = MockClient()
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "handle_tool", lambda *a: {"text": "Not written", "ended": True})
    def broken_output(*args, **kwargs):
        raise BrokenPipeError()
    monkeypatch.setattr(cli, "_emit_cli_result", broken_output)
    monkeypatch.setattr(cli, "_save_session", lambda *a: pytest.fail("Unwritten output cannot advance the durable cursor"))
    with pytest.raises(BrokenPipeError):
        cli._perform_wait(client, args(), object(), 1)


@pytest.mark.parametrize("json_mode", [False, True])
def test_quiet_unbounded_wait_says_once_why_it_is_still_waiting(monkeypatch, capsys, json_mode):
    """A game idling on a click-to-continue line never reaches a decision."""
    client = MockClient()
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    monkeypatch.setattr(cli.time, "sleep", lambda *a: None)
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    calls = []
    def handle(ctx, name, params):
        calls.append(name)
        clock[0] += 20.0
        if len(calls) < 6:
            return {"text": "(no new events)"}
        return {"text": "At last", "pending": "Choose Stay or Leave"}
    monkeypatch.setattr(cli, "handle_tool", handle)

    assert cli._perform_wait(client, args(json=json_mode), object(), None) == 0

    captured = capsys.readouterr()
    assert captured.err.count("Still waiting: nothing new for 30 s") == 1
    assert "Still waiting" not in captured.out


def test_quiet_flag_suppresses_the_stall_notice(monkeypatch, capsys):
    client = MockClient()
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    monkeypatch.setattr(cli.time, "sleep", lambda *a: None)
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    calls = []
    def handle(ctx, name, params):
        calls.append(name)
        clock[0] += 20.0
        if len(calls) < 4:
            return {"text": "(no new events)"}
        return {"text": "At last", "pending": "Choose"}
    monkeypatch.setattr(cli, "handle_tool", handle)

    assert cli._perform_wait(client, args(quiet=True), object(), None) == 0
    assert "Still waiting" not in capsys.readouterr().err


def test_bounded_wait_has_no_stall_notice(monkeypatch, capsys):
    client = MockClient()
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    monkeypatch.setattr(cli.time, "sleep", lambda *a: None)
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    def handle(ctx, name, params):
        clock[0] += 40.0
        return {"text": "(no new events)"}
    monkeypatch.setattr(cli, "handle_tool", handle)
    wall = [0.0]
    monkeypatch.setattr(cli.time, "time", lambda: wall.__setitem__(0, wall[0] + 1.0) or wall[0])

    assert cli._perform_wait(client, args(), object(), 3) == 0
    assert "Still waiting" not in capsys.readouterr().err


def test_unbounded_wait_prints_a_sticky_transport_notice_once(monkeypatch, capsys):
    """An unchanged rejected-gap notice must not repeat on every idle return."""
    client = MockClient()
    now = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    monkeypatch.setattr(cli.time, "sleep", lambda *a: None)
    transport = {"state": "healthy", "rejected_gap_count": 2,
                 "message": "Delivery is healthy. 2 story gap(s) were rejected; the transcript may be incomplete."}
    calls = []
    def handle(ctx, name, params):
        calls.append(params)
        now[0] += params["timeout"]
        if now[0] - 100.0 > cli._WAIT_STALL_NOTICE_S + 60:
            return {"text": "Story finally arrives", "pending": "Choose", "transport": dict(transport)}
        return {"text": "(no new events)", "transport": dict(transport)}
    monkeypatch.setattr(cli, "handle_tool", handle)
    assert cli._perform_wait(client, args(), object(), None) == 0
    captured = capsys.readouterr()
    assert captured.out.count("story gap(s) were rejected") == 1
    assert "Still waiting" in captured.err or str(cli._WAIT_STALL_NOTICE_S) in captured.err


@pytest.mark.parametrize("json_mode", [False, True])
def test_cli_progress_lost_reply_is_a_failed_read_not_an_unconfirmed_action(monkeypatch, capsys, json_mode):
    client = MockClient()
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    monkeypatch.setattr(lifecycle_handlers, "_run_transport_bounded_command", lambda *a, **k: {
        "ok": False, "success": False, "outcome_unconfirmed": True, "reason": "command_result_timeout"})
    rc = cli.cmd_progress(args(json=json_mode), object())
    out = capsys.readouterr().out
    assert rc == 1
    assert "Retry the same read-only query" in out
    assert "unconfirmed" not in out.lower() or json_mode


@pytest.mark.parametrize("requested,budget", [(None, 240), (2, 2), (330, 330)])
def test_plain_wait_uses_one_budget_across_story_chunks(requested, budget, monkeypatch, capsys):
    client = MockClient()
    now = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli.time, "sleep", lambda dt: None)
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_mark_current_events_seen_for_explicit_wait", lambda *a: None)
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *a: True)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    def handle(ctx, name, params):
        assert 0 < params["timeout"] <= 60 and now[0] < 100 + budget
        now[0] += params["timeout"]
        return {"text": "Read through %s" % now[0]}
    monkeypatch.setattr(cli, "handle_tool", handle)
    assert cli.cmd_wait(args(timeout=requested), object()) == 0
    out = capsys.readouterr().out
    assert now[0] == 100 + budget
    assert "Read through %s" % now[0] in out and out.count("No choice yet") == 1, out


def test_claims_defaults_to_account_counts(monkeypatch, capsys):
    from vnflight import launch_execution
    monkeypatch.setattr(launch_execution, "list_claims", lambda **kw: [
        {"phase": "pending", "id": "other-project"}, {"phase": "claimed"}])
    for flags in ([], ["--all"]):
        assert cli.cmd_claims(cli.build_parser().parse_args(["claims", *flags])) == 0
        out = capsys.readouterr().out
        assert ("other-project" in out) == bool(flags)
        assert "pending" in out and "claimed" in out


def test_stream_end_restored_only_for_same_incarnation(tmp_path, monkeypatch):
    state = ClientState(str(tmp_path))
    first = BridgeClient()
    first.instance_id = "one"
    first._stream_closed_seen = True
    first._stream_process = "gone"
    cli._write_session(first, args(), state)
    def reopen(live):
        fresh = BridgeClient()
        monkeypatch.setattr(cli, "_select_cli_session", lambda *_: fresh)
        fresh._get = lambda *a, **k: (200, live) if live else (0, {})
        return cli._make_session(args(), ClientState(str(tmp_path)))
    offline = reopen({})
    assert offline._stream_closed_seen and offline._stream_process == "gone"
    replacement = reopen(dict(instance_id="two", status="playing"))
    assert not replacement._stream_closed_seen and replacement._stream_process is None


def test_operator_exit_requires_newest_file_and_reader_agreement(tmp_path, monkeypatch):
    from vnflight import credentials
    from types import SimpleNamespace
    import os
    monkeypatch.delenv("VNFLIGHT_SESSION_ENVELOPE", raising=False)
    monkeypatch.delenv("VNFLIGHT_PRINCIPAL", raising=False)
    monkeypatch.setattr(credentials, "operator_session_directory", lambda *_: tmp_path)
    paths = [tmp_path / (key * 64 + ".json") for key in ("a", "b")]
    data = {}
    url = "http://127.0.0.1:12345"
    for i, path in enumerate(paths):
        path.write_text("{}")
        os.utime(path, (1000 + i, 1000 + i))
        session = SimpleNamespace(bridge_url=url, slot_prefix="/1",
            session_runtime=SimpleNamespace(path=path, principal=credentials.Principal.OPERATOR))
        data[cli._cli_state_key(session)] = dict(stream_end=dict(
            launch="game", bridge=path.stem, process="gone"))
    monkeypatch.setattr(credentials, "load_session", lambda path: dict(
        bridge=dict(url=url, bridge_launch_id=path.stem), principal="operator",
        active_reservation="game", reservations={"game": dict(status="ended", slot_id=1)}))
    monkeypatch.setattr(credentials, "session_credentials", lambda doc, key: dict(slot=SimpleNamespace(
        binding=SimpleNamespace(slot_id=1, bridge_url=url, game_launch_id=key,
                                bridge_launch_id=doc["bridge"]["bridge_launch_id"]))))
    opts = args(session_file=None, bridge=url, target_slot=None)
    state = SimpleNamespace(data=data)
    assert cli._offline_stream_end(opts, state)._stream_process == "gone"
    opts.slot_token_file = "other"
    assert cli._offline_stream_end(opts, state) is None
    opts.slot_token_file = None
    latest = data[next(reversed(data))]
    latest["deferred_events"] = [{"type": "ending", "_seq": 7}]
    assert cli._offline_stream_end(opts, state) is None
    latest.pop("deferred_events")
    latest["active_actions"] = [["action", 1]]
    assert cli._offline_stream_end(opts, state) is None
    latest.clear()
    assert cli._offline_stream_end(opts, state) is None
    os.utime(paths[0], (1002, 1002))
    assert cli._offline_stream_end(opts, state) is None


@pytest.mark.parametrize("timeout,remaining", [(None, 240), (15, 5), (8, 0)])
def test_launch_wait_does_not_spend_its_budget_twice(timeout, remaining, monkeypatch):
    now = [0]
    def launch(*a, **kwargs):
        now[0] += 10
        return True, "Connected", 1
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli, "launch_game", launch)
    monkeypatch.setattr(cli, "_make_session", lambda *a: object())
    monkeypatch.setattr(cli, "_checkpoint_launched_slot", lambda *a: None)
    monkeypatch.setattr(cli, "_perform_wait", lambda *a: a[3])
    opts = args(game="test", bridge=None, games_dir=None, quiet=True, wait=True,
                defer_default_profile=True, timeout=timeout)
    assert cli.cmd_launch(opts, object()) == remaining
