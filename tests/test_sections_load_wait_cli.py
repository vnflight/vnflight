"""`load --wait` through the real CLI shows and binds one folded screen.

The load reply and the wait that follows it render the same screen; when a
closed section changed across the load, both must fold it the same way, so
the reader sees the changed rows once and their numbers stay bound
(docs/DESIGN_TREE_SECTIONS.md).
"""
import subprocess
import sys
import time

from credential_helpers import provision
from test_command_eviction_http import cli_environment
from test_handlers import _scraped_button_state
from test_input_retirement_http import bridge, shim  # noqa: F401  (fixture)
from test_tree_sections import chooser


def run(environment, cwd, *command, timeout=20):
    child = subprocess.run([sys.executable, "-m", "vnflight.cli", *command], env=environment, cwd=cwd,
                           capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    return child.returncode, child.stdout + child.stderr


def test_load_wait_shows_a_changed_closed_section_once_and_keeps_its_numbers(bridge, tmp_path):
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    before = _scraped_button_state(chooser(items=("Alpha", "Beta"), list_collapse="closed"))["game_state"]
    assert shim(peer, "POST", "event", dict(before, type="game_state"))[0] == 200
    code, out = run(environment, tmp_path, "state")
    assert code == 0 and "LIST (closed)" in out, out
    child = subprocess.Popen([sys.executable, "-m", "vnflight.cli", "load", "checkpoint", "--wait",
                              "--timeout", "1"], env=environment, cwd=tmp_path, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        deadline = time.monotonic() + 10
        request = None
        while time.monotonic() < deadline:
            request = shim(peer, "GET", "command")[1]["command"]
            if request:
                break
            time.sleep(.04)
        assert request and request["name"] == "load", child.poll()
        nonce = request["nonce"]
        game = _scraped_button_state(chooser(items=("Gamma", "Delta"), list_collapse="closed"))["game_state"]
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
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert child.returncode == 0, out + err
    assert out.count("LIST (closed; changed)") == 1, out
    assert "LIST (closed) ---" not in out, out
    assert out.count("1: Gamma") == 1, out
    code, acted = run(environment, tmp_path, "act", "1", "--no-wait", "--json")
    assert "section_closed" not in acted, acted
    request = shim(peer, "GET", "command")[1]["command"]
    assert request and request["name"] == "act", (acted, request)
