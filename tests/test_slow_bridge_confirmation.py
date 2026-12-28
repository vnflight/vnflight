"""Slow native receipts and slow reads are not evidence of an absent bridge."""
import http.client
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripted_game import install_virtual_host_clock
from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge, shim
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
        assert budget - 1 < timeout <= budget + 1e-6
    if budget is None:
        assert observed[0]["caller_timeout"] is None
    else:
        assert budget - 1 < observed[0]["caller_timeout"] <= timeout + 1e-6


def test_a_save_receipt_after_six_seconds_is_confirmed_without_repeating(bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=bridge)
    peer = CounterPeer(bridge)
    calls = []

    def save(name, args):
        calls.append(args["slot"])
        return dict(success=True, slot=args["slot"])

    peer.namespace["_vnf_add_command_handler"]("save", save)
    orig_post = peer.client._post

    def post_and_schedule_slow_save(path, body, **kwargs):
        answer = orig_post(path, body, **kwargs)
        if path == "/command" and answer[0] == 200:
            def consume_now():
                code, polled = shim(peer.client, "GET", "command")
                assert code == 200 and polled["command"] is not None
                cmd = polled["command"]
                peer.dispatches.append(cmd["nonce"])
                ns = peer.namespace
                assert ns["_vnf_buffer_polled_command"](cmd, ns["_vnf_runtime"].command_poll_epoch)
                clock.after(6.0, ns["_vnf_execute_pending_command"])
            clock.after(0.02, consume_now)
        return answer

    peer.client._post = post_and_schedule_slow_save
    started = clock.monotonic()
    result = peer.client.command("save", slot="owned-slow-save", _deadline=started + 12)
    assert result["success"] and result["slot"] == "owned-slow-save", result
    assert calls == ["owned-slow-save"] and 6.0 <= clock.monotonic() - started < 10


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
