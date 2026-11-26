"""Connection refusal is fast; an already connected slow bridge keeps its budget."""
import http.client
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from vnflight.client import BridgeClient, _BridgeHTTPConnection
from vnflight.session_runtime import probe_bridge
from vnflight import client as client_module


@pytest.mark.parametrize("budget,expected", [(3, .25), (.08, .08)])
def test_connection_timeout_is_short_and_read_timeout_is_restored(monkeypatch, budget, expected):
    monkeypatch.setattr(client_module.time, "monotonic", lambda: 0)
    observed = []
    class Sock:
        def settimeout(self, value):
            observed.append(("read", value))
    def connect(self):
        observed.append(("connect", self.timeout))
        self.sock = Sock()
    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    connection = _BridgeHTTPConnection("127.0.0.1", timeout=budget)
    connection.connect()
    assert observed == [("connect", expected), ("read", budget)]
    assert connection.timeout == budget


@pytest.mark.parametrize("probe,success,attempts", [
    (False, True, 2), (False, False, 2), (True, True, 1)])
def test_only_connect_timeouts_retry_within_the_original_budget(monkeypatch, probe, success, attempts):
    now, seen = [0.0], []
    class Sock:
        def settimeout(self, value):
            seen.append(("read", value))
    def connect(self):
        seen.append(("connect", self.timeout))
        if success and len(seen) == 2:
            self.sock = Sock()
            return
        now[0] += self.timeout
        raise TimeoutError("accept backlog full")
    monkeypatch.setattr(client_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    connection = _BridgeHTTPConnection("127.0.0.1", timeout=1, connect_probe=probe)
    if success and not probe:
        connection.connect()
        assert seen[-1] == ("read", .75)
    else:
        with pytest.raises(TimeoutError):
            connection.connect()
    assert len([row for row in seen if row[0] == "connect"]) == attempts
    assert now[0] <= 1


def test_mutating_request_is_not_replayed_after_a_read_timeout():
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            time.sleep(.25)
            self.close_connection = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = BridgeClient("http://127.0.0.1:%d" % server.server_port)
        code, _ = client._request("POST", client.bridge_url + "/act",
                                  {"action_nonce": "same"}, timeout=.1)
        assert code == 0
        assert len(received) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_accept_queue_stall_does_not_lose_normal_connections():
    from concurrent.futures import ThreadPoolExecutor
    from vnflight.bridge import ThreadedHTTPServer
    assert ThreadedHTTPServer.request_queue_size >= 128
    # Force an old, small queue to also exercise connect retries. Only our
    # local ephemeral listener is stalled; no engine or shared port is used.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.settimeout(.1)
        stop = threading.Event()
        def accept():
            stop.wait(.4)
            while not stop.is_set():
                try:
                    connection, _ = listener.accept()
                    connection.close()
                except TimeoutError:
                    pass
        acceptor = threading.Thread(target=accept, daemon=True)
        acceptor.start()
        def connect(_):
            connection = _BridgeHTTPConnection("127.0.0.1", listener.getsockname()[1], timeout=3)
            try:
                connection.connect()
                return True
            finally:
                connection.close()
        try:
            with ThreadPoolExecutor(max_workers=24) as pool:
                assert all(pool.map(connect, range(24)))
        finally:
            stop.set()
            acceptor.join(2)


def test_closed_loopback_port_is_bounded_without_an_extra_probe():
    # Bind but do not listen: nobody can claim the port during the measurement.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        start = time.monotonic()
        assert probe_bridge("http://127.0.0.1:%d" % reserved.getsockname()[1]) is None
        assert time.monotonic() - start < 1.0


def test_connected_slow_reply_is_not_mistaken_for_an_absent_bridge():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            time.sleep(.4)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ready": true}')
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = BridgeClient("http://127.0.0.1:%d" % server.server_port)
        assert client._request("GET", client.bridge_url + "/status", timeout=2) == (200, {"ready": True})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
