"""Messages a new user meets first name the cause and the next step."""
import json
import sys
import types
from types import SimpleNamespace as NS

import pytest

from vnflight import cli, cli_install, game_discovery, mcp, read_handlers, session_runtime
from vnflight.credentials import CredentialError


def test_windows_backslashes_in_the_config_are_explained(tmp_path):
    path = tmp_path / game_discovery.CONFIG_FILENAME
    path.write_text(r'{"games": {"one": {"launch": "C:\Games\one.exe"}}}', encoding="utf-8")
    assert "In Windows paths write / or \\\\" in game_discovery._load_config_with_error(str(tmp_path))[1]
    path.write_text('{"games": }', encoding="utf-8")
    assert "Windows paths" not in game_discovery._load_config_with_error(str(tmp_path))[1]


def test_install_reports_an_unquoted_launch_path(tmp_path, capsys, monkeypatch):
    launch = (tmp_path / "Built Game" / "Built Game.exe").as_posix()
    (tmp_path / game_discovery.CONFIG_FILENAME).write_text(
        json.dumps({"games": {"one": {"launch": launch}}}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["vnflight", "--games-dir", str(tmp_path), "--yes", "install-shim", "one"])
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert "Launch executable not found" in output and "quote a path that contains spaces" in output
    assert "game_dir" not in output


@pytest.mark.parametrize("launch", ["steam://rungameid/1", "game.exe", "", None, 3])
def test_only_a_missing_file_path_is_a_launch_path_problem(tmp_path, launch):
    assert cli_install._launch_path_problem(dict(launch=launch), str(tmp_path)) is None


def test_an_existing_launch_path_is_no_problem(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/game.exe").touch()
    assert cli_install._launch_path_problem(dict(launch="bin/game.exe"), str(tmp_path)) is None


def test_selecting_a_game_that_is_not_running_says_so():
    document = dict(reservations={}, active_reservation=None)
    with pytest.raises(CredentialError, match="'my_game' is not running in this session"):
        session_runtime._session_selection(document, "my_game")
    with pytest.raises(CredentialError, match="'my_game' is not running in this session"):
        session_runtime._session_selection(document, "latest:my_game")


def test_an_ended_game_names_the_next_step():
    client = NS(state=lambda: None, last_http_status=410, last_http_error="result_unavailable")
    raw, reply = read_handlers._read_raw_state(NS(client=client), 1)
    assert raw is None and reply["reason"] == "reservation_ended"
    assert reply["text"].startswith("This game has ended, or never connected")
    assert "launch it again" in reply["text"]


@pytest.mark.parametrize("server", [None, type("Server", (), {})])
def test_a_missing_or_newer_mcp_package_names_the_supported_version(monkeypatch, capsys, server):
    if server is None:
        for name in ("mcp", "mcp.server", "mcp.server.stdio", "mcp.types"):
            monkeypatch.setitem(sys.modules, name, None)  # Another test may have loaded a part.
    else:
        for name in ("mcp", "mcp.server", "mcp.server.stdio", "mcp.types"):
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        sys.modules["mcp.server"].Server = server
        sys.modules["mcp.server.stdio"].stdio_server = None
        for name in ("CallToolResult", "ImageContent", "TextContent", "Tool"):
            setattr(sys.modules["mcp.types"], name, object)
    with pytest.raises(SystemExit):
        mcp.run_server()
    assert '"mcp>=1.26,<2"' in capsys.readouterr().err


def test_a_missing_session_file_is_named(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    missing = str(tmp_path / "gone.json")
    monkeypatch.setenv("VNFLIGHT_SESSION_ENVELOPE", missing)
    with pytest.raises(CredentialError, match="Session file not found") as caught:
        mcp.run_server(session_file=missing)
    assert missing in str(caught.value) and "delegate" in str(caught.value)
