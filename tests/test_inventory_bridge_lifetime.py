"""Private bridge creator identity and shutdown admission under real HTTP."""
from vnflight import bridge_http
from vnflight import slot_manager
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest

from vnflight import bridge
from vnflight.process_ownership import owned_process_state, terminate_owned_process
from test_bridge_server_instances import request, assign


def until(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.02)
    assert predicate()


@contextmanager
def running(tmp_path, *, creator=None, keep_alive=True):
    manager = bridge.SlotManager(storage_dir=str(tmp_path), admin_token="owned-admin", require_token=True)
    server = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler,
        manager=manager, bridge_launch_id="owned-bridge", keep_alive=keep_alive, creator_process=creator)
    server.shutdown_grace_seconds = .03
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
    thread.start()
    try:
        yield server, thread
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        assert not thread.is_alive()
        assert not server._lifecycle_thread.is_alive()


@pytest.mark.parametrize("state", ["alive", "unknown", "mismatch", "dead"])
def test_empty_private_bridge_only_retires_for_confirmed_creator_death(tmp_path, monkeypatch, state):
    observed = threading.Event()
    creator = {"owned": "captured"}
    def census(record):
        assert record is creator
        observed.set()
        return state
    (monkeypatch.setattr(slot_manager, 'owned_process_state', census), monkeypatch.setattr(bridge_http, 'owned_process_state', census))
    with running(tmp_path, creator=creator) as (server, thread):
        assert observed.wait(2)
        if state == "dead":
            thread.join(3)
            assert not thread.is_alive()
        else:
            # Read the creator watcher's decision without inventing process death
            # or waiting out an arbitrary startup timeout.
            assert not server._creator_gone
            assert server._shutdown_deadline is None
            assert request(server, "GET", "/status")[0] == 200


def test_dead_creator_does_not_end_a_live_game(tmp_path, monkeypatch):
    state = ["alive"]
    (monkeypatch.setattr(slot_manager, 'owned_process_state', lambda record: state[0]), monkeypatch.setattr(bridge_http, 'owned_process_state', lambda record: state[0]))
    with running(tmp_path, creator={"owned": "creator"}) as (server, thread):
        assign(server, "slot", "game")
        state[0] = "dead"
        until(lambda: server._creator_gone)
        # Let the scheduled decision finish with a live slot.
        until(lambda: server._shutdown_deadline is not None)
        until(lambda: server._shutdown_deadline is None)
        assert thread.is_alive()
        assert request(server, "GET", "/1/state", token="slot")[0] == 200
        assert request(server, "POST", "/slots/free/1", {}, token="slot")[0] == 200
        thread.join(3)
        assert not thread.is_alive()


def test_pending_reservation_blocks_shutdown_and_repeated_schedules_share_one_worker(tmp_path):
    with running(tmp_path, keep_alive=False) as (server, thread):
        code, launcher = request(server, "POST", "/launchers", {}, token="owned-admin", role="admin")
        assert code == 201
        code, _ = request(server, "POST", "/reservations",
            dict(game_id="game", game_launch_id="launch", slot_token="slot",
                 shim_token_hash=hashlib.sha256(b"shim").hexdigest()),
            token=launcher["launcher_token"], role="launcher")
        assert code == 201
        worker = server._lifecycle_thread
        for _ in range(500):
            bridge._schedule_shutdown(server)
        until(lambda: server._shutdown_deadline is None)
        assert thread.is_alive() and worker is server._lifecycle_thread and worker.is_alive()
        assert request(server, "GET", "/status")[0] == 200


def test_final_empty_check_seals_admission_before_shutdown(tmp_path, monkeypatch):
    with running(tmp_path, keep_alive=False) as (server, thread):
        code, launcher = request(server, "POST", "/launchers", {}, token="owned-admin", role="admin")
        assert code == 201
        entered, release = threading.Event(), threading.Event()
        original = server.shutdown
        def delayed():
            entered.set()
            assert release.wait(3)
            original()
        monkeypatch.setattr(server, "shutdown", delayed)
        try:
            bridge._schedule_shutdown(server)
            assert entered.wait(2)
            code, result = request(server, "POST", "/reservations",
                dict(game_id="game", game_launch_id="launch", slot_token="slot",
                     shim_token_hash=hashlib.sha256(b"shim").hexdigest()),
                token=launcher["launcher_token"], role="launcher")
            assert code == 503 and result["error_reason"] == "bridge_closing"
            assert result["repairable"] is False
            assert server.slots.is_empty()
        finally:
            release.set()
            monkeypatch.setattr(server, "shutdown", original)
        thread.join(3)
        assert not thread.is_alive()


def test_real_private_bridge_exits_after_creator_is_hard_killed(tmp_path):
    # No game/desktop is started. The child creates the same private runtime
    # used by MCP, then is killed without running its normal cleanup.
    code = """
import json, sys, time
from pathlib import Path
from vnflight.session_runtime import create_private_runtime
runtime, owner, process, record = create_private_runtime(int(sys.argv[1]))
staged = Path(sys.argv[2] + '.tmp')
staged.write_text(json.dumps(record), encoding='utf-8')
staged.replace(sys.argv[2])
time.sleep(90)
"""
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = candidate.getsockname()[1]
    record_path = tmp_path / "owned-bridge.json"
    environment = dict(os.environ, VNFLIGHT_DATA_DIR=str(tmp_path / "data"),
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    record = None
    with (tmp_path / "creator.log").open("wb") as log:
        creator = subprocess.Popen([sys.executable, "-u", "-c", code, str(port), str(record_path)],
            env=environment, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kwargs)
        try:
            until(lambda: record_path.exists() or creator.poll() is not None, timeout=15)
            assert creator.poll() is None, (tmp_path / "creator.log").read_text(errors="replace")
            record = json.loads(record_path.read_text(encoding="utf-8"))
            assert owned_process_state(record) == "alive"
            creator.kill()
            creator.wait(30)
            until(lambda: owned_process_state(record) == "dead", timeout=20)
        finally:
            if creator.poll() is None:
                creator.kill()
            creator.wait(30)
            if record is not None:
                terminate_owned_process(record)
