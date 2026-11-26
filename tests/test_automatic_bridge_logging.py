"""Automatic bridge startup keeps diagnostics without logging every poll."""
import sys

import pytest

from vnflight import bridge, cli, lib, session_runtime


@pytest.mark.parametrize("artifact", [False, True])
def test_automatic_bridge_disables_request_logging(tmp_path, monkeypatch, artifact):
    commands = []
    monkeypatch.setattr(lib, "_single_file_artifact",
                        lambda: tmp_path / "vnflight.py" if artifact else None)
    def spawn(command, **kwargs):
        commands.append(command)
        kwargs["stdout"].write(b"retained startup diagnostic\n")
        raise OSError("fixture stops before process creation")
    monkeypatch.setattr(session_runtime.subprocess, "Popen", spawn)
    with pytest.raises(OSError, match="fixture"):
        session_runtime.start_session_bridge("http://127.0.0.1:8385", tmp_path)
    assert commands[0][-1] == "--quiet"
    if artifact:
        assert cli.build_parser().parse_args(commands[0][2:]).quiet
    else:
        assert commands[0][1:3] == ["-m", "vnflight.bridge"]
    logs = list((tmp_path / "bridge").glob("startup_*.log"))
    assert len(logs) == 1
    assert logs[0].read_text() == "retained startup diagnostic\n"


@pytest.mark.parametrize("quiet", [False, True])
def test_artifact_bridge_quiet_reaches_server_without_changing_manual_default(monkeypatch, quiet):
    calls = []
    monkeypatch.setattr(bridge, "run_bridge_server", lambda **kw: calls.append(kw))
    monkeypatch.setattr(sys, "argv", ["vnflight.py", "bridge"] + (["--quiet"] if quiet else []))
    assert cli.main() == 0
    assert len(calls) == 1 and calls[0]["verbose"] is not quiet
