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
        other.wait(timeout=30)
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


_FLAKY_PRIVATE_SERVER = """
import sys
import vnflight.mcp as server
original = server.create_private_runtime
calls = [0]
def flaky(port):
    calls[0] += 1
    if calls[0] == 2:
        raise server.CredentialError("fixture: private bridge did not become ready")
    return original(port)
server.create_private_runtime = flaky
from vnflight.cli import main
sys.argv = ["vnflight", "mcp", "--capabilities", "play,lifecycle"]
raise SystemExit(main())
"""


def test_failed_bridge_start_keeps_the_current_bridge(tmp_path):
    """A replacement bridge that fails to start leaves the server on its bridge, and a retry recovers."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vnflight.credentials import build_child_env

    script = tmp_path / "flaky_private_server.py"
    script.write_text(_FLAKY_PRIVATE_SERVER, encoding="utf-8")
    data_dir = tmp_path / "data"
    environment = build_child_env(os.environ, kind="agent", data_dir=data_dir,
                                  session_file=tmp_path / "unused.json")
    environment.pop("VNFLIGHT_SESSION_ENVELOPE")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONIOENCODING"] = "utf-8"
    records = []
    replies = {}

    def owner_records():
        for path in data_dir.rglob("*.bridge.json"):
            record = json.loads(path.read_text(encoding="utf-8"))["process"]
            if record not in records:
                records.append(record)

    async def exercise():
        params = StdioServerParameters(command=sys.executable, args=[str(script)], env=environment)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("set_format", {"format": "json"})
                owner_records()
                assert len(records) == 1
                failed = await session.call_tool("bridge_connect", {"start": True})
                replies["failed"] = json.loads(failed.content[0].text)
                replies["old_after_failure"] = owned_process_state(records[0])
                state = await session.call_tool("state", {})
                replies["state"] = state.content[0].text
                retried = await session.call_tool("bridge_connect", {"start": True})
                replies["retried"] = json.loads(retried.content[0].text)
                owner_records()

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=60))
        assert replies["failed"]["ok"] is False
        assert "Nothing was stopped" in replies["failed"]["error"], replies["failed"]
        assert replies["old_after_failure"] == "alive"
        assert "No such file" not in replies["state"], replies["state"]
        assert replies["retried"]["ok"] is True, replies["retried"]
        assert len(records) == 2
        assert all(owned_process_state(record) == "dead" for record in records)
    finally:
        from vnflight.process_ownership import terminate_owned_process
        for record in records:
            terminate_owned_process(record)


@pytest.mark.parametrize("accepted", [False, True])
def test_unconfirmed_launch_reservation_does_not_wedge_the_session(tmp_path, accepted):
    """The slot-less row a lost reservation reply leaves: play tools refuse, stop() ends it."""
    import hashlib
    import secrets
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vnflight.credentials import build_child_env, update_session

    environment = build_child_env(os.environ, kind="agent", data_dir=tmp_path,
                                  session_file=tmp_path / "unused.json")
    environment.pop("VNFLIGHT_SESSION_ENVELOPE")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONIOENCODING"] = "utf-8"
    records = []
    replies = {}
    identity = secrets.token_hex(16)

    async def exercise():
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "vnflight.cli", "mcp", "--capabilities", "play,lifecycle"], env=environment)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("set_format", {"format": "json"})
                owner = next(tmp_path.rglob("*.bridge.json"))
                records.append(json.loads(owner.read_text(encoding="utf-8"))["process"])
                path = owner.with_name(owner.name[:-len(".bridge.json")] + ".json")
                shim_hash = hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest()

                def pending(document):  # what reserve_game() saves before its POST
                    document["reservations"][identity] = dict(
                        game_id="fixture_game", slot_id=None, slot_token=secrets.token_urlsafe(32),
                        shim_token_hash=shim_hash, status="pending")
                    document["active_reservation"] = identity
                document = update_session(path, pending)
                if accepted:  # the bridge took the reservation; its reply was lost
                    from vnflight.client import BridgeClient
                    from vnflight.credentials import Credential, CredentialBinding
                    url = document["bridge"]["url"]
                    launcher = BridgeClient(url, credential=Credential("launcher", CredentialBinding(
                        url, document["bridge"]["bridge_launch_id"]), document["launcher_token"]))
                    row = document["reservations"][identity]
                    code, _ = launcher._request("POST", url + "/reservations", dict(
                        game_id="fixture_game", game_launch_id=identity, slot_token=row["slot_token"],
                        shim_token_hash=shim_hash))
                    assert code == 201
                for name in ("state", "stop"):
                    reply = await session.call_tool(name, {})
                    replies[name] = json.loads(reply.content[0].text)
                reply = await session.call_tool("bridge_connect", {"start": True})
                replies["bridge_connect"] = json.loads(reply.content[0].text)
                for path in tmp_path.rglob("*.bridge.json"):
                    record = json.loads(path.read_text(encoding="utf-8"))["process"]
                    if record not in records:
                        records.append(record)

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=60))
        assert replies["state"].get("reason") == "no_game_bound", replies["state"]
        assert replies["stop"].get("ok") is True, replies["stop"]
        assert replies["stop"].get("game_launch_id") == identity
        assert replies["bridge_connect"].get("ok") is True, replies["bridge_connect"]
    finally:
        from vnflight.process_ownership import terminate_owned_process
        for record in records:
            terminate_owned_process(record)


def test_mcp_stop_of_a_game_not_held_gives_mcp_advice(tmp_path):
    """The stop child words its errors for the MCP agent: no CLI-only --slot."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vnflight.credentials import build_child_env

    environment = build_child_env(os.environ, kind="agent", data_dir=tmp_path,
                                  session_file=tmp_path / "unused.json")
    environment.pop("VNFLIGHT_SESSION_ENVELOPE")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONIOENCODING"] = "utf-8"
    records = []
    replies = {}

    async def exercise():
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "vnflight.cli", "mcp", "--capabilities", "play,lifecycle"], env=environment)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                owner = next(tmp_path.rglob("*.bridge.json"))
                records.append(json.loads(owner.read_text(encoding="utf-8"))["process"])
                await session.call_tool("set_format", {"format": "json"})
                reply = await session.call_tool("stop", {"game": "not_held_here"})
                replies["stop"] = json.loads(reply.content[0].text)

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=60))
        error = replies["stop"].get("error") or ""
        assert "is not running in this session" in error, replies["stop"]
        assert "--slot" not in error and "with game" in error, error
    finally:
        from vnflight.process_ownership import terminate_owned_process
        for record in records:
            terminate_owned_process(record)


def test_session_selection_hint_follows_the_interface():
    from vnflight import format as fmt
    from vnflight.credentials import CredentialError
    from vnflight.session_runtime import _session_selection
    document = {"active_reservation": "a", "reservations": {
        "a": {"game_id": "one", "slot_id": 1, "status": "claimed"},
        "b": {"game_id": "two", "slot_id": 2, "status": "claimed"}}}
    messages = {}
    previous = fmt._TEXT_INTERFACE[0]
    try:
        for interface in ("cli", "mcp"):
            fmt.set_text_interface(interface)
            for selector in (None, "nothing"):
                with pytest.raises(CredentialError) as raised:
                    _session_selection(document, selector)
                messages[interface, selector] = str(raised.value)
    finally:
        fmt.set_text_interface(previous)
    assert "use --slot" in messages["cli", None]
    assert "use a game ID or --slot" in messages["cli", "nothing"]
    assert all("--slot" not in messages["mcp", selector] for selector in (None, "nothing"))
    assert "stop(game=...)" in messages["mcp", None]


def test_bare_stop_names_the_games_it_cannot_choose_between(tmp_path):
    """A bare stop() whose attach failed says why, with the games and how to stop one."""
    import hashlib
    import secrets
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vnflight.credentials import build_child_env, update_session

    environment = build_child_env(os.environ, kind="agent", data_dir=tmp_path,
                                  session_file=tmp_path / "unused.json")
    environment.pop("VNFLIGHT_SESSION_ENVELOPE")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONIOENCODING"] = "utf-8"
    records = []
    replies = {}
    running, pending = secrets.token_hex(16), secrets.token_hex(16)

    async def exercise():
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "vnflight.cli", "mcp", "--capabilities", "play,lifecycle"], env=environment)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("set_format", {"format": "json"})
                owner = next(tmp_path.rglob("*.bridge.json"))
                records.append(json.loads(owner.read_text(encoding="utf-8"))["process"])
                path = owner.with_name(owner.name[:-len(".bridge.json")] + ".json")

                def two_games(document):  # a running game next to a lost-reply launch
                    for identity, slot_id, status in ((running, 1, "claimed"), (pending, None, "pending")):
                        document["reservations"][identity] = dict(
                            game_id="fixture_game", slot_id=slot_id, slot_token=secrets.token_urlsafe(32),
                            shim_token_hash=hashlib.sha256(secrets.token_bytes(8)).hexdigest(),
                            status=status)
                    document["active_reservation"] = running
                update_session(path, two_games)
                reply = await session.call_tool("stop", {})
                replies["stop"] = json.loads(reply.content[0].text)
                reply = await session.call_tool("stop", {"game": pending})
                replies["named"] = json.loads(reply.content[0].text)

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=60))
        error = replies["stop"].get("error") or ""
        assert "Multiple games in this session" in error, replies["stop"]
        assert "stop(game=...)" in error and "--slot" not in error, error
        # Each game is named so that stop(game=...) selects exactly it.
        assert "slot 1" in error and pending in error, error
        assert replies["named"].get("ok") is True, replies["named"]
        assert replies["named"].get("game_launch_id") == pending
    finally:
        from vnflight.process_ownership import terminate_owned_process
        for record in records:
            terminate_owned_process(record)
