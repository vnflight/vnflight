"""Use the stock CLI, bridge, and a synthetic shim peer on a disposable slot."""
import subprocess
import sys
import time

import pytest

from credential_helpers import provision
from test_command_eviction_http import cli_environment
from test_handlers import _scraped_button_state
from test_input_retirement_http import bridge, shim
from test_tree_sections import chooser


@pytest.mark.parametrize("command", [
    ["load", "checkpoint", "--wait", "--timeout", "1"],
    ["cmd", "load", "slot=checkpoint", "--wait", "--timeout", "1"],
])
def test_load_respects_closed_section(bridge, tmp_path, command):
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    child = subprocess.Popen([sys.executable, "-m", "vnflight.cli", *command],
                             env=environment, cwd=tmp_path, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            request = shim(peer, "GET", "command")[1]["command"]
            if request:
                break
            time.sleep(.04)
        assert request and request["name"] == "load", child.poll()
        nonce = request["nonce"]
        game = _scraped_button_state(chooser(list_collapse="closed"))["game_state"]
        for event in [
            dict(type="game_resumed", reason="load", restore_id="restore", command_nonce=nonce),
            dict(type="command_result", command="load", nonce=nonce, success=True,
                 slot="checkpoint", restore_id="restore"),
            dict(type="load_ready", restore_id="restore", command_nonce=nonce,
                 screen_content=dict(screens=["chooser"], texts=[], buttons=game["screen_buttons"]),
                 game_state=game, pending_request=None),
        ]:
            assert shim(peer, "POST", "event", event)[0] == 200
        out, err = child.communicate(timeout=15)
        print(out)
        assert child.returncode == 0, out + err
        assert "Alpha" not in out
        assert out.count("LIST (closed)") == 1
        assert "Done" in out
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()

