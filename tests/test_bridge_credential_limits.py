"""A stalled authenticated upload cannot consume another game's workers."""
import http.client
import json
import socket
import threading
import time

import pytest

from credential_helpers import provision, shim_request
from test_session_runtime import running_bridge
from vnflight.bridge import BridgeHandler
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def slow_upload(server, client, role, alias=False):
    peer = socket.create_connection(server.server_address, timeout=2)
    if role == 'shim':
        route, name, token = 'event', 'X-VNFlight-Shim-Token', client.fixture_shim_token
    else:
        route, name, token = 'command', 'X-Slot-Token', client.credential.token
    slot = client.fixture_game_id if alias else client.credential.binding.slot_id
    peer.sendall(('POST /{}/{} HTTP/1.1\r\nHost: localhost\r\n{}: {}\r\n'
        'X-VNFlight-Shim-Protocol: {}\r\nContent-Type: application/json\r\n'
        'Content-Length: 4000\r\n\r\n{{').format(slot,
        route, name, token, SHIM_PROTOCOL_VERSION).encode('ascii'))
    return peer


@pytest.mark.parametrize('role', ['slot', 'shim'])
def test_stalled_peer_is_limited_before_reading_body_and_other_peers_stay_live(running_bridge, role):
    running_bridge._request_slots = threading.BoundedSemaphore(6)
    running_bridge._credential_limit = 2
    a, b = provision(running_bridge, 'blocked'), provision(running_bridge, 'healthy')
    entered, ready = [], threading.Event()
    class CountedHandler(BridgeHandler):
        def _read_json(self):
            if self.headers.get('Content-Length') == '4000':
                entered.append(threading.get_ident())
                if len(entered) == 2: ready.set()
            return super()._read_json()
    running_bridge.RequestHandlerClass = CountedHandler
    held = []
    try:
        held.extend(slow_upload(running_bridge, a, role) for _ in range(2))
        assert ready.wait(2), 'Both owned uploads must be inside the body read.'
        for index in range(6):
            with slow_upload(running_bridge, a, role, alias=bool(index % 2)) as excess:
                response = http.client.HTTPResponse(excess)
                response.begin()
                payload = json.loads(response.read())
                assert response.status == 503 and payload['retryable'] is True
                assert payload['error_reason'] == 'credential_overloaded'
                # A nonce may already have been accepted by another request.
                assert 'not_applied' not in payload and 'mutation_may_have_applied' not in payload
            assert b._get('/state')[0] == 200
            # Separate agent/shim credentials retain independent budgets.
            if role == 'slot':
                assert shim_request(a, 'GET', a._url('/command'))[0] == 200
            else:
                assert a._get('/state')[0] == 200
        assert len(entered) == 2, 'Refused uploads must never enter the body reader.'
        assert running_bridge.slots.get(a.credential.binding.slot_id).pending_command is None
    finally:
        for peer in held: peer.close()
    deadline = time.monotonic() + 3
    while running_bridge._credential_requests:
        assert time.monotonic() < deadline
        time.sleep(.01)
    assert not running_bridge._credential_counts
    assert a._get('/state')[0] == 200


def test_full_pool_returns_an_http_overload_without_starting_another_worker(running_bridge):
    running_bridge._request_slots = threading.BoundedSemaphore(2)
    running_bridge._header_limit = 3
    entered, ready = [], threading.Event()
    class CountedHandler(BridgeHandler):
        def setup(self):
            entered.append(self)
            if len(entered) == 2: ready.set()
            super().setup()
    running_bridge.RequestHandlerClass = CountedHandler
    peers = []
    try:
        for _ in range(2):
            peer = socket.create_connection(running_bridge.server_address, timeout=2)
            peer.sendall(b'GET /status HTTP/1.1\r\n')
            peers.append(peer)
        assert ready.wait(2)
        for _ in range(5):
            peer = socket.create_connection(running_bridge.server_address, timeout=2)
            peers.append(peer)
            peer.sendall(b'GET /status HTTP/1.1\r\nHost: localhost\r\n\r\n')
            response = http.client.HTTPResponse(peer)
            response.begin()
            payload = json.loads(response.read())
            assert response.status == 503
            assert payload['error_reason'] == 'bridge_overloaded'
            assert payload['retryable'] is True
            assert 'not_applied' not in payload
            with running_bridge._header_lock:
                assert len(running_bridge._overload_connections) <= 3
        assert len(entered) == 2
    finally:
        for peer in peers: peer.close()


@pytest.mark.parametrize('failure', ['invalid_json', 'content_type', 'handler_fault'])
def test_failed_request_releases_its_peer_budget(running_bridge, monkeypatch, failure):
    client = provision(running_bridge, 'owned')
    if failure == 'handler_fault':
        def broken(self): raise RuntimeError('owned body-reader fault')
        monkeypatch.setattr(BridgeHandler, '_read_json', broken)
    connection = http.client.HTTPConnection(*running_bridge.server_address, timeout=2)
    try:
        connection.request('POST', '/{}/command'.format(client.credential.binding.slot_id),
            body='not json', headers={'X-Slot-Token': client.credential.token,
                'Content-Type': 'text/plain' if failure == 'content_type' else 'application/json'})
        response = connection.getresponse()
        assert response.status == (500 if failure == 'handler_fault' else 415 if failure == 'content_type' else 400)
        response.read()
    finally:
        connection.close()
    deadline = time.monotonic() + 3
    while running_bridge._credential_requests:
        assert time.monotonic() < deadline, 'Failed HTTP request retained its quota.'
        time.sleep(.01)
    assert not running_bridge._credential_counts
    assert client._get('/state')[0] == 200


def test_unwritable_overload_response_never_waits_or_retains_a_socket(running_bridge):
    class Unwritable:
        closed = False
        blocking = None
        def setblocking(self, value): self.blocking = value
        def sendall(self, packet):
            assert self.blocking is False and packet.startswith(b'HTTP/1.1 503')
            raise BlockingIOError('owned saturated send buffer')
        def shutdown(self, how): pass
        def close(self): self.closed = True
    peer = Unwritable()
    running_bridge.refuse_overloaded_connection(peer)
    assert peer.closed and not running_bridge._overload_connections
