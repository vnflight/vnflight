"""A refusal or incomplete observation must preserve the caller's intent."""
import json
import time
from types import SimpleNamespace

import pytest

from vnflight import cli, handlers, lib, mcp, session_runtime
from vnflight.client import BridgeClient
from test_handlers import MockClient


@pytest.mark.parametrize("nonce", ["", " "])
def test_explicit_blank_nonce_never_becomes_a_gameplay_wait(monkeypatch, nonce):
    client = MockClient()
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    args = cli.build_parser().parse_args(["wait", "--action-nonce", nonce, "--timeout", "1"])
    assert cli.cmd_wait(args, object()) == 1
    assert not client.calls


def test_null_name_cannot_rotate_quick_saves():
    client = MockClient()
    args = mcp.normalize_tool_arguments(dict(name="save", args={"name": None}))
    reply = handlers.handle_tool(handlers.HandlerContext(client), "command", args)
    assert reply.get("reason") == "invalid_save_arguments"
    assert not [c for c in client.calls if c[0] == "command"]


def test_unclaimed_handoff_refuses_before_stopping_existing_game(monkeypatch, tmp_path):
    (tmp_path / "game").mkdir()
    (tmp_path / "owned.cmd").write_text("@echo off")
    (tmp_path / "game" / lib.LAUNCH_FILE_NAME).write_text(
        json.dumps(dict(launch_id="other", written_at=time.time())))
    game = dict(id="new", launch_cmd="owned.cmd", handoff="environment")
    monkeypatch.setattr(lib, "discover_games", lambda *_: [game])
    monkeypatch.setattr(lib, "shim_report", lambda *_: (None, None))
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *_: tmp_path)
    runtime = SimpleNamespace(data_dir=tmp_path / "private", refresh=lambda: dict(reservations={}),
                              binding=SimpleNamespace(bridge_url="http://127.0.0.1:8385", bridge_launch_id="test"))
    client = BridgeClient()
    client.slot_prefix = "/1"
    client.session_runtime = runtime
    client.credential = SimpleNamespace(binding=SimpleNamespace(game_launch_id="old"))
    client.is_up = lambda **kw: True
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda *a, **k: dict(
        bridge_launch_id="test", shim_protocol_version=session_runtime.SHIM_PROTOCOL_VERSION))
    ctx = handlers.HandlerContext(client, games_dir=tmp_path)
    calls = []
    ctx.hooks.run_cli = lambda *a, **kw: calls.append(a) or dict(error="unexpected command")
    params = mcp.apply_private_launch_policy("launch", {"game_id": "new"}, shared_bridge=False)
    result = handlers.handle_tool(ctx, "launch", params)
    assert not calls and client.slot_prefix == "/1"
    assert result.get("reason") == "launch_preflight_failed" and "unclaimed" in result["error"]


@pytest.mark.parametrize("rows", [False, True])
@pytest.mark.parametrize("fmt", ["text", "json", "debug"])
@pytest.mark.parametrize("status", [0, 403, 500])
def test_input_success_and_read_outage_are_both_delivered(rows, fmt, status):
    client = BridgeClient()
    client.slot_prefix = "/test"
    client._bridge_up = True
    state = dict(status="running", instance_id="game", reset_generation=0, transcript=[], game_state={},
                 pending_request=dict(type="input_request", id="name", prompt="Name?"))
    done = []

    def get(path, *args, **kwargs):
        if path == "/input-result":
            if done:
                done.append("confirmed")
                return 200, dict(status="resolved", request_id="name", instance_id="game", reset_generation=0,
                                 success=True, input_nonce="i1", masked=True, attempt_matches=True, resolved_by="external")
            return 200, dict(status="available", request_id="name", instance_id="game", reset_generation=0)
        if path == "/state" and len(done) < 2:
            return 200, dict(state)
        if path == "/state" and rows and len(done) == 2:
            done.append("story")
            return 200, dict(state, pending_request=None, event_counter=1,
                             transcript=[dict(type="narration", text="A bell rings.", _seq=1)])
        if path == "/screen" and rows:
            return 200, {"screen": {}}
        if status:
            client._mark_up()
            client.last_http_status = status
            client.last_http_error = "read failed"
            return status, {"error": "read failed"}
        client._bridge_up = False
        return 0, {}

    def post(path, data, *args, **kwargs):
        assert path == "/act"
        done.append("sent")
        return 200, dict(ok=True)

    client._get, client._post = get, post
    ctx = handlers.HandlerContext(client, output_format="json" if fmt == "debug" else fmt)
    result = handlers.handle_tool(ctx, "input_text", {"text": "Sam", "wait": True, "timeout": .4})
    rendered = mcp._mcp_result_text("input_text", {}, result, fmt)
    assert result["action_outcome"] == "applied" and done.count("sent") == 1
    if rows:
        assert "A bell rings." in rendered
    assert "bridge" in rendered.lower() and "do not resend" in rendered.lower()
