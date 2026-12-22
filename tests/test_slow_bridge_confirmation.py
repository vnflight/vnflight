"""Slow native receipts and slow reads are not evidence of an absent bridge."""
import http.client
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge
from vnflight.client import BridgeClient


@pytest.mark.parametrize("command,args", [
    ("save", {"slot": "owned"}), ("advance", {}), ("rewind", {}),
    ("replay", {}), ("back", {}), ("set", {"key": "typing_speed", "value": 5}),
    ("owned_noop", {}),
])
@pytest.mark.parametrize("budget", [2, 12, None])
def test_nonce_confirmation_uses_the_remaining_caller_budget(bridge, monkeypatch, command, args, budget, simulated_host_time):
    peer = CounterPeer(bridge)
    observed = []
    deadline = simulated_host_time.monotonic() + budget if budget is not None else None
    def wait(name, **kwargs):
        observed.append(kwargs)
        return dict(type="command_result", command=name, nonce=kwargs["command_nonce"], success=True)
    monkeypatch.setattr(peer.client, "_wait_command_result", wait)
    result = peer.client.command(command, _deadline=deadline, **args)
    assert result["success"] and len(observed) == 1, result
    timeout = observed[0]["timeout"]
    if budget is None:
        assert timeout == 45
    else:
        assert budget - 1 < timeout <= budget
    if budget is None:
        assert observed[0]["caller_timeout"] is None
    else:
        assert budget - 1 < observed[0]["caller_timeout"] <= timeout


def test_a_save_receipt_after_six_seconds_is_confirmed_without_repeating(bridge):
    peer = CounterPeer(bridge)
    calls, failures = [], []
    stop = threading.Event()
    def save(name, args):
        calls.append(args["slot"])
        stop.wait(6)
        return dict(success=True, slot=args["slot"])
    peer.namespace["_vnf_add_command_handler"]("save", save)
    def worker():
        try:
            while not stop.is_set():
                if peer.dispatch():
                    return
                stop.wait(.01)
        except Exception as exc:
            failures.append(exc)
    thread = threading.Thread(target=worker)
    thread.start()
    started = time.monotonic()
    try:
        result = peer.client.command("save", slot="owned-slow-save", _deadline=time.monotonic() + 12)
    finally:
        # Do not wake the simulated native save early when the old client
        # incorrectly returns after five seconds.
        thread.join(8)
        stop.set()
        thread.join(2)
    assert not failures and not thread.is_alive()
    assert result["success"] and result["slot"] == "owned-slow-save", result
    assert calls == ["owned-slow-save"] and time.monotonic() - started < 10


@pytest.mark.parametrize("initially_down", [False, True])
def test_connected_read_timeouts_do_not_mark_the_bridge_unreachable(initially_down):
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            received.append(self.path)
            time.sleep(.4)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ready":true}')
            except OSError:
                pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        client = BridgeClient("http://127.0.0.1:%d" % server.server_port)
        if initially_down:
            for _ in range(3):
                client._mark_down()
        for _ in range(3):
            code, error = client._request("GET", client.bridge_url + "/status", timeout=.27)
            assert code == 0 and error['reason'] == 'request_timeout'
        assert len(received) == 3
        assert client._bridge_up and client._consecutive_failures == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_actual_connection_failures_still_mark_the_bridge_down(monkeypatch):
    def refused(self):
        raise ConnectionRefusedError("owned closed port")
    monkeypatch.setattr(http.client.HTTPConnection, "connect", refused)
    client = BridgeClient("http://127.0.0.1:1")
    for _ in range(3):
        assert client._request("GET", client.bridge_url + "/status", timeout=1)[0] == 0
    assert not client._bridge_up
