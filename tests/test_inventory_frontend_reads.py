"""Read contracts survive command loss, Unicode filenames and selected config."""
import json
import sys
from types import SimpleNamespace as NS

import pytest

from vnflight import cli, handlers, mcp
from vnflight.action_outcome import action_verdict, mcp_tool_failed
from test_load_readiness import client, frame, reader
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


def test_fresh_slotless_load_does_not_borrow_a_retained_slot(monkeypatch):
    c = client()
    # The pending-load guard reads state to retire completed loads. A read must
    # neither borrow the retained payload nor turn a fresh call into a retry.
    reader(monkeypatch, c, [frame(ready=False)])
    monkeypatch.setattr(c, "_post", lambda *a, **k: pytest.fail("slotless load submitted"))
    monkeypatch.setattr(c, "_wait_load_ready", lambda *a, **k: pytest.fail("fresh load resumed old slot"))
    result = c.command("load")
    assert result["reason"] == "load_in_progress"
    assert c._pending_load["args"] == {"slot": "checkpoint"}


def test_explicit_load_continuation_can_omit_the_payload(monkeypatch):
    c = client()
    reader(monkeypatch, c, [frame(ready=True)])
    assert c.command("load", _nonce="load")["presentation_ready"]


@pytest.mark.parametrize("name", ["progress", "auto_skip"])
def test_readonly_command_loss_can_be_retried_without_a_nonce(name):
    lost = dict(success=False, acceptance_unknown=True, mutation_may_have_applied=True,
                command_nonce="lost", reason="transport_timeout_after_submission",
                retry_safe=False, retry_guidance="Observe command_nonce; never send fresh.")
    ctx = handlers.HandlerContext(client=NS(command=lambda *a, **k: dict(lost)))
    result = getattr(handlers, "handle_" + name)(ctx, {})
    assert result["retry_safe"] and result["read_only"]
    assert not result["mutation_may_have_applied"]
    assert "command_nonce" not in result
    assert action_verdict(result).kind == "refused"
    assert mcp_tool_failed(name, result)
    # The mutating form must retain its uncertainty.
    if name == "auto_skip":
        update = handlers.handle_auto_skip(ctx, {"enabled": True})
        assert update["mutation_may_have_applied"]
        assert update["command_nonce"] == "lost"


@pytest.mark.parametrize("fmt", ["json", "text", "quiet"])
def test_mcp_content_serializes_surrogate_filename_without_losing_connection(monkeypatch, fmt):
    from mcp.types import CallToolResult, JSONRPCMessage, JSONRPCResponse, TextContent
    filename = "ĐàLạt-\ud800.save"
    if fmt != "json":
        monkeypatch.setattr(mcp, "render_tool_text", lambda name, result: filename)
    text = mcp._mcp_result_text("state", {}, {"filename": filename}, fmt)
    response = CallToolResult(content=[TextContent(type="text", text=text)])
    wire = JSONRPCMessage(root=JSONRPCResponse(
        jsonrpc="2.0", id=1, result=response.model_dump())).model_dump_json()
    wire.encode("utf-8")
    if fmt == "json":
        assert json.loads(text)["filename"] == filename
    else:
        assert "ĐàLạt" in text and "\\ud800" in text


@pytest.mark.parametrize("entry", ["cli", "standalone"])
def test_mcp_entry_forwards_selected_games_directory(monkeypatch, tmp_path, entry):
    captured = {}
    monkeypatch.setattr(mcp, "run_server", lambda **kw: captured.update(kw))
    path = str(tmp_path / "games")
    if entry == "cli":
        monkeypatch.setattr(sys, "argv", ["vnflight", "--games-dir", path, "mcp"])
        assert cli.main() == 0
    else:
        assert mcp.mcp_main(["--games-dir", path]) == 0
    assert captured["games_dir"] == path


def test_mcp_selected_config_reaches_profiles_and_child_commands(monkeypatch, tmp_path):
    from vnflight import lib
    config_reads, commands = [], []
    root = str(tmp_path / "custom-games")
    monkeypatch.setattr(lib, "_load_config_with_error",
                        lambda path=None: (config_reads.append(path) or {}, None))
    def dispatch(ctx, name, params):
        assert ctx.games_dir == root
        ctx.hooks.run_cli = lambda *args, **kw: commands.append(args) or {"ok": True}
        return handlers._run_cli(ctx, "games", "--json")
    _capture_tool_arguments(monkeypatch, mcp, "state", {},
                            on_dispatch=dispatch, server_options={"games_dir": root})
    assert root in config_reads
    assert commands == [("--games-dir", root, "games", "--json")]
