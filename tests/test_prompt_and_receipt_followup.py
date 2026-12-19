"""Prompt retries, reader timing and receipt reconciliation through public calls."""
import json
import time
from types import SimpleNamespace

import pytest

from test_handlers import MockClient, MockWaitResult
from vnflight import cli, client, handlers, mcp
from vnflight.bridge import GameState
from vnflight.client import BridgeClient, input_continuation_metadata


@pytest.fixture
def local(monkeypatch, tmp_path):
    reader = BridgeClient()
    game = GameState(storage_dir=str(tmp_path))
    posts = []

    def get(path, params=None, **kw):
        if path == "/transcript":
            return 200, {"events": []}
        if path == "/state":
            snap = game.get_state()
            since = int((params or {}).get("since", 0))
            snap["transcript"] = [row for row in snap["transcript"] if row["_seq"] > since]
            return 200, snap
        if path == "/pending":
            return 200, {"pending": game.pending_request}
        if path == "/game_state":
            return 200, {"game_state": {}}
        if path == "/screen":
            return 200, {"screen": {}}
        if path == "/status":
            return 200, {"status": "running"}
        if path == "/input-result":
            return 200, game.get_input_result(params["request_id"], params.get("attempt_id"))
        pytest.fail(path)

    def post(path, body, **kw):
        assert path == "/act"
        posts.append(body["request_id"])
        ok, message = game.submit_action(body)
        return (200 if ok else 409), dict(accepted=ok, message=message)

    def offline(*args, **kwargs):
        pytest.fail("unexpected network call")

    reader._get, reader._post = get, post
    reader._request = reader._request_once = offline
    return reader, game, posts


def resolve(game):
    action = game.consume_action("first")
    game.push_event(dict(type="input_resolved", request_id="first", input_nonce=action["input_nonce"],
                         success=True, masked=True, resolved_by="external"))


@pytest.mark.parametrize("restored", [True, False])
def test_retry_does_not_transfer_an_answer_to_an_unseen_prompt(local, monkeypatch, capsys, restored):
    reader, game, posts = local
    game.set_pending_request(dict(type="input_request", id="first", prompt="Code?", masked=True))
    reader.poll(timeout=0)
    assert reader.input_text("test-only", wait=False)["input_pending"]
    if restored:
        reader._pending_input = json.loads(json.dumps(input_continuation_metadata(reader._pending_input)))
    resolve(game)
    game.set_pending_request(dict(type="input_request", id="second", prompt="Display name?"))
    monkeypatch.setattr(cli, "_make_session", lambda *a: reader)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    args = cli.build_parser().parse_args(["--json", "--debug-json", "input", "test-only", "--wait", "--timeout", "0.2"])
    cli.cmd_input(args, None)
    assert posts == ["first"]
    if restored:
        assert json.loads(capsys.readouterr().out)["previous_input_confirmed"]
    assert game.consume_action("second") is None


@pytest.mark.parametrize("presented", ["state", "poll"])
def test_consumed_input_row_keeps_story_idle_timer(local, monkeypatch, presented):
    reader, game, posts = local
    clock = [1000.]
    fake = SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0], strftime=time.strftime,
                           sleep=lambda delay: clock.__setitem__(0, clock[0] + delay))
    monkeypatch.setattr(handlers, "time", fake)
    monkeypatch.setattr(client, "time", fake)
    game.set_pending_request(dict(type="input_request", id="first", prompt="Code?", masked=True))
    submit = reader._post

    def post(*args, **kw):
        result = submit(*args, **kw)
        resolve(game)
        game.push_event(dict(type="narration", text="Here we go."))
        return result

    reader._post = post
    ctx = handlers.HandlerContext(client=reader)
    if presented == "state":
        handlers.handle_tool(ctx, "state", {})
    else:
        reader.poll(timeout=0)
    result = handlers.handle_tool(ctx, "input_text", {"text": "test-only"})
    assert result["confirmed"] and posts == ["first"]
    assert "Here we go." in handlers.render_tool_result_text(result)
    assert 20 <= clock[0] - 1000 < 30


def test_input_continuation_preserves_real_deadline():
    reader = MockClient()
    reader._wait_result = MockWaitResult(events=[dict(type="narration", text="A line.")])
    reader._wait_result.stop_reason = "deadline"
    params = dict(text="test", request_id="first", timeout=1, format="json")
    result = handlers.handle_tool(handlers.HandlerContext(client=reader), "input_text", params)
    output = json.loads(mcp._mcp_result_text("input_text", params, result, "text"))
    assert output["wait"]["ended_by"] == "deadline"


def test_read_through_load_needs_an_application_receipt(local):
    reader, game, posts = local
    command = dict(name="load", nonce="n", instance_id=game.instance_id,
                   reset_generation=game.reset_generation, args={"slot": "slot-1"})
    assert game.submit_command_with_ack(command)[0]
    assert game.consume_command()
    game.push_event(dict(type="game_resumed", reason="load", restore_id="r",
                         command_nonce="n", slot="slot-1"))
    game.push_event(dict(type="load_ready", restore_id="r", command_nonce="n",
                         pending_request=None, game_state={}, screen_content={}))
    reader.poll()
    ctx = handlers.HandlerContext(client=reader)
    ctx.overlay.terminal_presentation_receipts.add((10, "journal"))
    cursor = reader.cursor
    game.push_event(dict(type="narration", text="A later chapter"))
    game.set_pending_request(dict(type="choice_request", id="next", choices=["One", "Two"]))
    lookup = dict(command_nonce="n", _transport_deadline=time.monotonic() + 1)
    result = handlers.handle_tool(ctx, "load", lookup)
    assert not result.get("confirmed") and result["reason"] == "load_confirmation_pending"
    assert reader.cursor == cursor and reader._pending_load is None
    game.push_event(dict(type="command_result", command="load", success=True, nonce="n",
                         restore_id="r", slot="slot-1"))
    result = handlers.handle_tool(ctx, "load", lookup)
    assert result["confirmed"] and not result.get("story")
    assert reader.cursor == cursor and ctx.overlay.terminal_presentation_receipts == {(10, "journal")}
    assert not posts
    game._recent_command_nonces.clear()
    ok, _, ack = game.submit_command_with_ack(dict(command, reset_generation=game.reset_generation))
    assert not ok and ack["reason"] == "load_already_applied"
    assert ack.get("execution_applied") is not False


def test_delayed_progress_overtaken_only_by_dialogue_still_counts(local):
    _, game, _ = local

    def send(seq, kind, **fields):
        game.push_event(dict(type=kind, _source_seq=seq, _source_id="shim", **fields))

    send(1, "game_state", stats={"hp": 1}, inventory=[], context="gameplay")
    send(6, "narration", text="Reward")
    send(4, "stats_update", stats={"hp": 8})
    send(5, "inventory_update", inventory=[{"name": "Coin"}])
    send(2, "stats_update", stats={"hp": 2})
    send(3, "inventory_update", inventory=[])
    assert game.get_state()["inventory"]["current"] == [{"name": "Coin"}]
    send(7, "left_to_title")
    frozen = game.get_state()["game_state"]
    assert frozen["stats"] == {"hp": 8}
    assert frozen["inventory"] == [{"name": "Coin"}]


@pytest.mark.parametrize("answer", ["Alex", "Gale"])
def test_cli_checkpoint_can_answer_a_presented_successor(local, monkeypatch, capsys, answer):
    reader, game, posts = local
    game.set_pending_request(dict(type="input_request", id="first", prompt="First?"))
    reader.poll(timeout=0)
    assert reader.input_text("Alex", wait=False)["input_pending"]
    reader._pending_input = json.loads(json.dumps(input_continuation_metadata(reader._pending_input)))
    action = game.consume_action("first")
    game.push_event(dict(type="input_resolved", request_id="first", input_nonce=action["input_nonce"],
                         success=True, value="Alex", resolved_by="external"))
    game.set_pending_request(dict(type="input_request", id="second", prompt="Last?"))
    handlers.handle_tool(handlers.HandlerContext(client=reader), "state", {})
    assert reader.last_request_id == "second"
    monkeypatch.setattr(cli, "_make_session", lambda *a: reader)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    args = cli.build_parser().parse_args(["--json", "input", answer, "--wait", "--timeout", "0.2"])
    cli.cmd_input(args, None)
    assert posts == ["first", "second"], capsys.readouterr().out
    assert game.consume_action("second")["text"] == answer
