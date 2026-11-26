"""Exercise the real CLI entrypoint's continuation ownership across processes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from session_fixtures import agent_sessions


def test_overlapping_cli_alias_refuses_before_overwriting_cursor_or_held_rows(tmp_path, agent_sessions):
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"),
               VNFLIGHT_DATA_DIR=str(tmp_path / "state"), PYTHONIOENCODING="utf-8")
    fixture = agent_sessions[0]
    env.update(fixture.environment)
    url = fixture.client.bridge_url
    state_dir = Path(env["VNFLIGHT_DATA_DIR"])
    script = tmp_path / "invoke.py"
    script.write_text('''
import os, time
from pathlib import Path
from vnflight import cli

def handler(args, state):
    key = args.bridge + "/1"
    if os.environ.get("OWNER"):
        state.set_cursor(key, 99)
        state.set_deferred_events(key, [{"type": "narration", "text": "held", "_seq": 99}])
        state.save()
        Path("ready").touch()
        deadline = time.monotonic() + 30
        while not Path("release").exists():
            if time.monotonic() > deadline:
                raise RuntimeError("test owner was not released")
            time.sleep(.01)
    else:
        Path("contender-ran").touch()
        state.set_cursor(key, 5)
        state.set_deferred_events(key, [])
        state.save()
    return 0

cli.COMMAND_MAP["state"] = handler
raise SystemExit(cli.main())
''', encoding="utf-8")
    owner = subprocess.Popen(
        [sys.executable, str(script), "--bridge", url.replace("127.0.0.1", "localhost") + "/", "state"],
        cwd=tmp_path, env=dict(env, OWNER="1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8")
    try:
        deadline = time.monotonic() + 20
        while not (tmp_path / "ready").exists():
            assert owner.poll() is None, owner.communicate()
            assert time.monotonic() < deadline, "owner failed to acquire lock"
            time.sleep(.01)
        contender = subprocess.run(
            [sys.executable, str(script), "--bridge", url, "state"],
            cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)
        assert contender.returncode == 1
        assert "Another CLI invocation owns" in contender.stdout
        assert not (tmp_path / "contender-ran").exists()
        persisted = json.loads((state_dir / ".vnflight_state.json").read_text())
        record = persisted[url + "/1"]
        assert record["cursor"] == 99
        assert record["deferred_events"][0]["text"] == "held"
    finally:
        (tmp_path / "release").touch()
        try:
            out, err = owner.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            owner.kill()
            owner.communicate()
            raise
    assert owner.returncode == 0, out + err


def test_noop_reset_cannot_resurrect_another_bridges_cleared_rows(tmp_path):
    """Two unmodified CLI processes share storage but own different bridges."""
    from vnflight.lib import ClientState

    entered = threading.Event()
    release = threading.Event()

    class ResetEndpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"credential_model": 1, "bridge_launch_id": "reset-fixture"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != "/reset":
                self.send_error(404)
                return
            entered.set()
            if not release.wait(20):
                self.send_error(504)
                return
            body = b'{"success": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), ResetEndpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    env = dict(os.environ, PYTHONPATH=str(root / "src"),
               VNFLIGHT_DATA_DIR=str(state_dir), PYTHONIOENCODING="utf-8")
    bridge_a = "http://127.0.0.1:%d" % server.server_port
    from vnflight.credentials import CredentialBinding
    from vnflight.session_runtime import persist_operator_bridge
    persist_operator_bridge(state_dir, CredentialBinding(bridge_a, "reset-fixture"), "reset-admin")
    # B only resets local state; it does not need an HTTP listener.
    bridge_b = "http://127.0.0.1:1"
    state = ClientState(str(state_dir))
    state.set_cursor(bridge_b + "/1", 99)
    state.set_deferred_events(bridge_b + "/1", [
        {"type": "narration", "text": "previous held row", "_seq": 100}])
    state.save()
    owner = None
    try:
        owner = subprocess.Popen(
            [sys.executable, "-m", "vnflight.cli", "--bridge", bridge_a,
             "--json", "reset", "--bridge"],
            cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8")
        assert entered.wait(30), "first CLI did not reach reset after reading state"
        contender = subprocess.run(
            [sys.executable, "-m", "vnflight.cli", "--bridge", bridge_b,
             "--json", "reset"],
            cwd=tmp_path, env=env, capture_output=True, text=True,
            encoding="utf-8", timeout=10)
        assert contender.returncode == 0, contender.stdout + contender.stderr
        persisted = ClientState(str(state_dir)).data
        assert not persisted.get(bridge_b + '/1')
        # A owns a live reset continuation while its reply is deliberately held.
        assert persisted[bridge_a]['pending_reset_id']
        release.set()
        out, err = owner.communicate(timeout=10)
        assert owner.returncode == 0, out + err
        assert not any(ClientState(str(state_dir)).data.values())
    finally:
        release.set()
        if owner is not None and owner.poll() is None:
            owner.kill()
            owner.communicate(timeout=10)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
