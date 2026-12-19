import asyncio
import subprocess
import sys
import time

import pytest
from credential_helpers import provision
from test_command_eviction_http import cli_environment
from test_handlers import _scraped_button_state
from test_input_retirement_http import bridge, shim
from test_tree_sections import chooser


def frame(first="Alpha", second="Beta"):
    return _scraped_button_state(chooser(items=(first, second), list_collapse="closed"))["game_state"]


def run(environment, cwd, *command):
    child = subprocess.run([sys.executable, "-m", "vnflight.cli", *command], env=environment,
                           cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=15)
    return child.returncode, child.stdout + child.stderr


def complete_load(peer, game):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        command = shim(peer, "GET", "command")[1]["command"]
        if command:
            break
        time.sleep(.025)
    assert command and command["name"] == "load"
    nonce = command["nonce"]
    for event in [
        dict(type="game_resumed", reason="load", restore_id="restore", command_nonce=nonce),
        dict(type="command_result", command="load", nonce=nonce, success=True, slot="checkpoint", restore_id="restore"),
        dict(type="load_ready", restore_id="restore", command_nonce=nonce,
             screen_content=dict(screens=["chooser"], texts=[], buttons=game["screen_buttons"]),
             game_state=game, pending_request=None),
    ]:
        assert shim(peer, "POST", "event", event)[0] == 200


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_mcp_raw_load(bridge, tmp_path, fmt):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    async def exercise():
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "vnflight.mcp", "--bridge", peer.bridge_url, "--capabilities", "play,admin"], env=environment)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("set_format", {"format": fmt})
                async with asyncio.TaskGroup() as group:
                    group.create_task(asyncio.to_thread(complete_load, peer, frame()))
                    task = group.create_task(session.call_tool("command", {"name":"load","args":{"slot":"checkpoint"}}))
                reply = task.result()
                assert not reply.isError, reply
                text = "\n".join(part.text for part in reply.content)
                assert "Alpha" not in text and "LIST" in text, text
                if fmt == "text":
                    assert text.count("LIST (closed)") == 1, text
    asyncio.run(asyncio.wait_for(exercise(), 25))


@pytest.mark.parametrize("rebind", [False, True])
def test_load_wait_compares_to_the_screen_just_delivered(bridge, tmp_path, rebind):
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    before = frame()
    assert shim(peer, "POST", "event", dict(before, type="game_state"))[0] == 200
    code, before_page = run(environment, tmp_path, "state")
    assert code == 0 and "LIST (closed)" in before_page
    # Hold the CLI at a real scheduling boundary after printing and saving
    # the load and before polling again. Only the fixture controls game time.
    script = """from pathlib import Path
import time
from vnflight import cli
wait = cli._perform_wait
def follow_up(*args, **kwargs):
    Path('load-printed').touch()
    deadline = time.monotonic() + 10
    while not Path('continue').exists() and time.monotonic() < deadline:
        time.sleep(.01)
    return wait(*args, **kwargs)
cli._perform_wait = follow_up
raise SystemExit(cli.main())
"""
    proc = subprocess.Popen([sys.executable, "-c", script, "load","checkpoint","--wait","--timeout","2"],
                            cwd=tmp_path, env=environment, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        try:
            complete_load(peer, frame("Gamma","Delta"))
        except AssertionError:
            if proc.poll() is not None:
                pytest.fail(repr(proc.communicate()))
            raise
        deadline = time.monotonic() + 10
        while not (tmp_path/"load-printed").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (tmp_path/"load-printed").exists()
        after = before
        if rebind:
            changed = chooser(items=("Gamma", "Delta"), list_collapse="closed")
            for row in changed["game_state"]["screen_buttons"]:
                if row["label"] == "Gamma":
                    row.update(id="replacement", actions=["Jump"])
            after = _scraped_button_state(changed)["game_state"]
        assert shim(peer, "POST", "event", dict(after, type="game_state"))[0] == 200
        (tmp_path/"continue").touch()
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, out + err
        # One screen: the load's reply leaves it to the wait, which shows the
        # screen as it is then, folded against what the reader had read.
        assert out.count("--- LIST") == 1, out
        if rebind:
            assert "--- LIST (closed; changed) ---" in out and "1: Gamma" in out, out
            code, acted = run(environment, tmp_path, "act", "1", "--no-wait", "--json")
            sent = shim(peer, "GET", "command")[1]["command"]
            target = sent["args"].get("id") if sent else None
            # The number names the row this output printed: the replacement.
            assert not sent or target in (None, "replacement"), (out, acted, sent)
        else:
            # Back to the screen the reader last read: unchanged, so folded.
            assert "Gamma" not in out and "--- LIST (closed) ---\n2 items" in out, out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
