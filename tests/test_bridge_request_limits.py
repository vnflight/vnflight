"""Slow unauthenticated peers cannot retain unbounded bridge workers."""
import socket
import http.client
import threading
import time
import urllib.request
import pytest

from vnflight.bridge import BridgeHandler
from test_session_runtime import running_bridge


@pytest.mark.parametrize("prefix", [b"GET /", b"GET /status HTTP/1.1\r\nHost: localhost\r\nX-Slow: "])
def test_trickled_headers_have_absolute_deadline(running_bridge, monkeypatch, prefix):
    monkeypatch.setattr(BridgeHandler, "HEADER_TIMEOUT", 0.3, raising=False)
    with socket.create_connection(running_bridge.server_address, timeout=2) as peer:
        peer.sendall(prefix)
        stop = threading.Event()
        def trickle():
            while not stop.wait(0.03):
                try:
                    peer.sendall(b"x")
                except OSError:
                    break
        sender = threading.Thread(target=trickle)
        sender.start()
        try:
            peer.settimeout(1.5)
            try:
                assert peer.recv(1024) == b""
            except (ConnectionResetError, ConnectionAbortedError):
                pass
        finally:
            stop.set()
            sender.join(timeout=2)


def test_worker_cap_refuses_excess_connection_and_recovers(running_bridge):
    running_bridge._request_slots = threading.BoundedSemaphore(2)
    started, ready = [], threading.Event()
    class CountedHandler(BridgeHandler):
        def setup(self):
            started.append(self)
            if len(started) == 2:
                ready.set()
            super().setup()
    running_bridge.RequestHandlerClass = CountedHandler
    peers = []
    try:
        for _ in range(2):
            peer = socket.create_connection(running_bridge.server_address, timeout=2)
            peer.sendall(b"GET /status HTTP/1.1\r\n")
            peers.append(peer)
        assert ready.wait(2)
        with socket.create_connection(running_bridge.server_address, timeout=2) as extra:
            extra.sendall(b"GET /status HTTP/1.1\r\nHost: localhost\r\n\r\n")
            response = http.client.HTTPResponse(extra)
            response.begin()
            assert response.status == 503
            assert b'bridge_overloaded' in response.read()
        assert len(started) == 2
    finally:
        for peer in peers:
            peer.close()
    deadline = time.monotonic() + 3
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:{}/status".format(running_bridge.server_port), timeout=1) as response:
                assert response.status == 200
            break
        except OSError:
            assert time.monotonic() < deadline
            time.sleep(0.02)


def test_busy_reservation_releases_workers_and_preserves_other_slot(running_bridge, monkeypatch):
    from credential_helpers import provision, shim_request
    running_bridge._request_slots = threading.BoundedSemaphore(2)
    a = provision(running_bridge, 'blocked')
    b = provision(running_bridge, 'healthy')
    slot_id = a.credential.binding.slot_id
    gate = running_bridge.slots.authority.operation_lock(slot_id)
    monkeypatch.setattr(BridgeHandler, 'OPERATION_LOCK_TIMEOUT', .05)
    def poll():
        return shim_request(a, 'GET', a._url('/command'))
    before = poll()
    with gate:
        for _ in range(5):
            code, reply = poll()
            assert code == 503
            assert reply['error'] == 'reservation_busy'
            assert reply['retryable'] is True
            assert reply.get('outcome') != 'unconfirmed'  # This is a read, not a mutation replay.
            assert b._get('/state')[0] == 200
    assert poll() == before
    assert running_bridge.slots.get(slot_id).pending_command is None


def test_idle_headers_cannot_monopolize_workers(running_bridge):
    peers = []
    try:
        for _ in range(64):
            peers.append(socket.create_connection(running_bridge.server_address, timeout=2))
        with urllib.request.urlopen('http://127.0.0.1:{}/status'.format(
                running_bridge.server_port), timeout=2) as response:
            assert response.status == 200
        with running_bridge._header_lock:
            assert len(running_bridge._header_connections) <= running_bridge._header_limit
        # Old incomplete clients are evicted rather than renewed indefinitely.
        peers[0].settimeout(1)
        try:
            assert peers[0].recv(1) == b''
        except (ConnectionAbortedError, ConnectionResetError):
            pass
    finally:
        for peer in peers:
            peer.close()


@pytest.mark.parametrize("route", [b"/1/event", b"/slots/assign"])
def test_refused_small_body_does_not_hold_workers_until_upload_finishes(running_bridge, capsys, route):
    peers = []
    try:
        for _ in range(64):
            peer = socket.create_connection(running_bridge.server_address, timeout=2)
            peer.sendall(b"POST " + route + b" HTTP/1.1\r\nHost: localhost\r\nX-Slot-Token: wrong\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n{")
            peers.append(peer)
        with urllib.request.urlopen('http://127.0.0.1:{}/status'.format(
                running_bridge.server_port), timeout=2) as response:
            assert response.status == 200
        peers[-1].settimeout(1)
        assert b'403' in peers[-1].recv(4096)
    finally:
        for peer in peers:
            peer.close()
    assert 'Traceback' not in capsys.readouterr().err


def test_evicted_socket_is_eof_but_timeout_remains_a_timeout():
    from vnflight.bridge import _DeadlineSocketReader
    class ClosedSocket:
        def recv_into(self, buffer):
            raise OSError(10038, 'not a socket')
    assert _DeadlineSocketReader(ClosedSocket(), None).readinto(bytearray(1)) == 0
    class TimedOut:
        def recv_into(self, buffer):
            raise TimeoutError('budget expired')
    with pytest.raises(TimeoutError):
        _DeadlineSocketReader(TimedOut(), None).readinto(bytearray(1))
