"""Private reads on a real BridgeClient record no rendered decision.

A composite command's applied action (``_screen_deferred``) and the act
auto-retry's re-read show the reader nothing. The client's own read caches
(request id, choices, actionable snapshot, presentation) are what the CLI
session file saves, so these reads must leave them as they were: the
interrupted CLI cases below print the checkpoint between the action's reply
and the wait that would have shown the menu.
"""
from vnflight import navigation_handlers
import json
import subprocess
import sys
import time

from credential_helpers import provision
from test_command_eviction_http import cli_environment
from test_input_retirement_http import bridge, shim  # noqa: F401  (fixture)
from vnflight import handlers, presented_table


MENU = dict(type="choice_request", id="owned", choices=["Open the box", "Walk away"])


def _cached(client):
    return dict(request=client.last_request_id, choices=client.last_choices,
                snapshot=client.last_actionable_snapshot, presentation=client.last_presentation,
                decision_state=client.last_decision_state)


def _peer_at_menu(bridge):
    peer = provision(bridge, "synthetic-game")
    assert shim(peer, "POST", "event", dict(type="context", context="in_game"))[0] == 200
    assert shim(peer, "POST", "request", MENU)[0] == 200
    return peer


def test_a_deferred_back_all_leaves_a_real_client_s_read_caches(bridge, monkeypatch):
    peer = _peer_at_menu(bridge)
    monkeypatch.setattr(navigation_handlers, "_run_transport_bounded_command",
                        lambda *a, **k: {"success": False, "nothing_to_close": True})
    before = _cached(peer)
    assert before["request"] != "owned"
    result = handlers.handle_tool(handlers.HandlerContext(peer), "back_all", {"_screen_deferred": True})
    assert result.get("action_outcome") == "applied", result
    assert _cached(peer) == before


def test_a_shown_back_all_still_records_the_menu(bridge, monkeypatch):
    peer = _peer_at_menu(bridge)
    monkeypatch.setattr(navigation_handlers, "_run_transport_bounded_command",
                        lambda *a, **k: {"success": False, "nothing_to_close": True})
    handlers.handle_tool(handlers.HandlerContext(peer), "back_all", {})
    assert peer.last_request_id == "owned"
    assert peer.last_choices == MENU["choices"]


def test_the_auto_retry_s_private_reread_leaves_a_real_client_s_read_caches(bridge):
    peer = _peer_at_menu(bridge)
    before = _cached(peer)
    shown = {"decision": {"kind": "choice", "request_id": "elsewhere"}, "controls": [], "interactions": []}
    presented_table.retry_rebind(handlers.HandlerContext(peer), time.monotonic() + 5, shown, 1)
    assert _cached(peer) == before


_CHECKPOINT_PROBE = """from vnflight import cli, navigation_handlers
import json
if {stub_back}:
    navigation_handlers._run_transport_bounded_command = lambda *a, **k: {{"success": False, "nothing_to_close": True}}
def inspect_read(s, *args, **kwargs):
    print(json.dumps(dict(binding=s.last_request_id, choices=s.last_choices,
                          disk_request=args[1].get_last_request_id(cli._cli_state_key(s))), default=str))
    return 0
cli._perform_wait = inspect_read
raise SystemExit(cli.main())
"""


def _interrupted(environment, tmp_path, command, *, stub_back):
    """Run ``command --wait`` but stop where its wait would start: print the
    session the CLI saved after the action's reply."""
    script = _CHECKPOINT_PROBE.format(stub_back=stub_back)
    return subprocess.Popen([sys.executable, "-c", script, "--json"] + command + ["--wait", "--timeout", "2"],
                            env=environment, cwd=tmp_path, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8")


def _assert_unseen_menu_not_saved(peer, environment, tmp_path, out):
    checkpoint = json.loads(out.splitlines()[-1])
    assert checkpoint["disk_request"] != "owned", checkpoint
    assert checkpoint["binding"] != "owned", checkpoint
    second = subprocess.run([sys.executable, "-m", "vnflight.cli", "--json", "act", "1", "--no-wait"],
                            env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert second.returncode != 0, second.stdout
    assert shim(peer, "GET", "action?request_id=owned")[1].get("action") is None


def test_an_interrupted_back_all_wait_saves_no_unseen_menu(bridge, tmp_path):
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    shim(peer, "POST", "event", dict(type="context", context="in_game"))
    check = subprocess.run([sys.executable, "-m", "vnflight.cli", "--json", "state"], env=environment,
                           cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert check.returncode == 0, check.stdout
    assert shim(peer, "POST", "request", MENU)[0] == 200
    proc = _interrupted(environment, tmp_path, ["back_all"], stub_back=True)
    try:
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, out + err
        _assert_unseen_menu_not_saved(peer, environment, tmp_path, out)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _command(peer, deadline=15):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        command = shim(peer, "GET", "command")[1]["command"]
        if command:
            return command
        time.sleep(.025)
    return None


def test_an_interrupted_load_wait_saves_no_unseen_menu(bridge, tmp_path):
    peer = provision(bridge, "synthetic-game")
    environment = cli_environment(peer, tmp_path / "agent")
    proc = _interrupted(environment, tmp_path, ["load", "checkpoint"], stub_back=False)
    try:
        command = _command(peer)
        assert command and command["name"] == "load"
        nonce = command["nonce"]
        game = dict(input_controls=[dict(kind="bar", id="input:meter", label="Pressure",
                                         availability="discovery_only", screen="panel", layer="screens",
                                         operations=[], value=3, range=4)])
        for event in [
            dict(type="game_resumed", reason="load", restore_id="restore", command_nonce=nonce),
            dict(type="command_result", command="load", nonce=nonce, success=True,
                 slot="checkpoint", restore_id="restore"),
            dict(type="load_ready", restore_id="restore", command_nonce=nonce,
                 screen_content=dict(screens=["choice"], texts=[], buttons=[]),
                 game_state=game, pending_request=MENU),
        ]:
            code, reply = shim(peer, "POST", "event", event)
            assert code == 200, (event["type"], reply)
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, out + err
        _assert_unseen_menu_not_saved(peer, environment, tmp_path, out)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
