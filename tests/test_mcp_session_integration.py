"""Native stdio and process checks for the private MCP default."""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from vnflight.process_ownership import owned_process_state, read_owned_process
from vnflight.session_runtime import create_private_runtime
from test_session_runtime import running_bridge


@pytest.mark.parametrize("replace", [False, True, "after_crash"])
def test_private_mcp_stdio_owns_and_cleans_only_its_bridge(tmp_path, running_bridge, replace):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vnflight.credentials import build_child_env

    # No session: MCP must create a private bridge, never discover a shared one.
    environment = build_child_env(os.environ, kind="agent", data_dir=tmp_path,
                                  session_file=tmp_path / "unused.json")
    environment.pop("VNFLIGHT_SESSION_ENVELOPE")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONIOENCODING"] = "utf-8"
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    records = []
    from credential_helpers import agent_environment, provision
    foreign = provision(running_bridge, "other-agent", game_pid=other.pid)
    foreign_environment = agent_environment(foreign, tmp_path / "shared-agent", {})

    async def exercise():
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "vnflight.cli", "mcp", "--capabilities", "play,lifecycle"],
            env=environment)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert "launch" in {tool.name for tool in tools.tools}
                files = list(tmp_path.rglob("*.bridge.json"))
                assert len(files) == 1
                record = json.loads(files[0].read_text(encoding="utf-8"))["process"]
                records.append(record)
                assert owned_process_state(record) == "alive"
                assert other.poll() is None
                # Every tool follows the session format; read replies as JSON.
                await session.call_tool("set_format", {"format": "json"})
                switched = await session.call_tool("bridge_connect", {
                    "url": foreign.bridge_url,
                    "session_file": foreign_environment["VNFLIGHT_SESSION_ENVELOPE"],
                })
                payload = json.loads(switched.content[0].text)
                assert payload["ok"] is False and "provision" in payload["error"], payload
                assert owned_process_state(record) == "alive"
                if replace:
                    if replace == "after_crash":
                        from vnflight.process_ownership import terminate_owned_process
                        assert terminate_owned_process(record)
                        assert owned_process_state(record) == "dead"
                    replacement = await session.call_tool("bridge_connect", {"start": True})
                    result = json.loads(replacement.content[0].text)
                    assert result["ok"], result
                    assert owned_process_state(record) == "dead"
                    for path in tmp_path.rglob("*.bridge.json"):
                        candidate = json.loads(path.read_text(encoding="utf-8"))["process"]
                        if candidate not in records:
                            records.append(candidate)
                    assert len(records) == 2
                    assert owned_process_state(records[-1]) == "alive"


    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=45))
        assert len(records) == (2 if replace else 1)
        assert all(owned_process_state(record) == "dead" for record in records)
        assert other.poll() is None
        assert foreign.state() is not None
        assert running_bridge.slots.get(foreign.credential.binding.slot_id).pending_command is None
    finally:
        other.kill()
        other.wait(timeout=5)
        # Exact captured identity only, also when an assertion failed.
        from vnflight.process_ownership import terminate_owned_process
        for record in records:
            terminate_owned_process(record)


def test_private_provisioning_failure_cleans_captured_child(tmp_path, monkeypatch):
    from vnflight import session_runtime
    from vnflight.credentials import CredentialError
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path))
    captured = []
    original = session_runtime.start_session_bridge

    def start(*args, **kwargs):
        result = original(*args, **kwargs)
        captured.append(result[1])
        return result

    monkeypatch.setattr(session_runtime, "start_session_bridge", start)
    monkeypatch.setattr(session_runtime, "update_session",
        lambda *a, **k: (_ for _ in ()).throw(CredentialError("fixture disk failure")))
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = candidate.getsockname()[1]
    try:
        with pytest.raises(CredentialError, match="fixture disk failure"):
            create_private_runtime(port)
        assert len(captured) == 1
        assert owned_process_state(captured[0]) == "dead"
    finally:
        from vnflight.process_ownership import terminate_owned_process
        for record in captured:
            terminate_owned_process(record)


def test_client_setup_failure_cleans_private_bridge(tmp_path, monkeypatch):
    from vnflight import mcp as server
    from vnflight import session_runtime
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path))
    for key in ("VNFLIGHT_TOKEN", "VNFLIGHT_ADMIN_TOKEN", "VNFLIGHT_SESSION_ENVELOPE"):
        monkeypatch.delenv(key, raising=False)
    records = []
    def provision(*args, **kwargs):
        result = session_runtime.create_private_runtime(*args, **kwargs)
        records.append(result[3])
        return result
    monkeypatch.setattr(server, "create_private_runtime", provision)
    def broken(*args, **kwargs):
        raise RuntimeError("client setup interrupted")
    monkeypatch.setattr(server, "BridgeClient", broken)
    try:
        with pytest.raises(RuntimeError, match="client setup interrupted"):
            server.run_server()
        assert len(records) == 1
        assert owned_process_state(records[0]) == "dead"
    finally:
        from vnflight.process_ownership import terminate_owned_process
        for record in records:
            terminate_owned_process(record)
