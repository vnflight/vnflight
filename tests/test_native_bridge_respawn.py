"""Keep raw-poller URL coverage under the terminal reservation policy."""
import json
import socket
import threading
from types import SimpleNamespace as NS

import pytest

from test_bridge_http import provisioned_bridge
from test_transport_recovery import shim_client
from test_interaction_followup import configure, worker_namespace


def socket_boundary(monkeypatch, response, host, timeout, send_error=False):
    """Model only socket IO; run the actual raw reader and worker policy."""
    requests, peers = [], []
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    address = (host, 8477, 0, 0) if family == socket.AF_INET6 else (host, 8477)
    def addresses(name, port, requested_family, kind):
        assert (name, port, requested_family, kind) == (host, 8477, 0, socket.SOCK_STREAM)
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', address)]
    class Socket:
        def __init__(self, actual_family, kind, protocol):
            assert (actual_family, kind, protocol) == (family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            if peers:
                pytest.fail('Terminal poll unexpectedly opened another socket')
            self.response, self.closed, self.connected = response, False, False
            self.timeouts = []
            peers.append(self)
        def settimeout(self, remaining):
            assert 0 < remaining <= timeout
            self.timeouts.append(remaining)
        def connect(self, actual_address):
            assert actual_address == address and self.timeouts
            self.connected = True
        def sendall(self, request):
            assert self.connected
            if send_error:
                raise OSError('owned socket failure')
            requests.append(request)
        def recv(self, size):
            assert self.connected and size > 0
            data, self.response = self.response, b''
            return data
        def close(self):
            self.closed = True
    monkeypatch.setattr(socket, 'getaddrinfo', addresses)
    monkeypatch.setattr(socket, 'socket', Socket)
    monkeypatch.setattr(socket, 'create_connection', lambda *a, **kw:
        pytest.fail('Raw poll socket fixture no longer matches the connection boundary'))
    return requests, peers


def bounded_worker(client):
    ns = worker_namespace(client, threading.Event())
    def unexpected_retry(worker, interval):
        # The worker intentionally catches ordinary IO errors. A fixture/API
        # mismatch must fail this test rather than retry forever or reach8477.
        pytest.fail('Terminal raw poll unexpectedly retried')
    ns['_vnf_wait_poll_worker'] = unexpected_retry
    return ns['_vnf_command_poll_worker']


@pytest.mark.parametrize('url,prefix,host', [
    ('http://127.0.0.1:8477', '', '127.0.0.1'),
    ('http://[::1]:8477', '', '::1'),
    ('http://[::1]:8477/bridge/', '/bridge', '::1'),
])
def test_terminal_raw_poll_preserves_url_and_never_adopts(
        provisioned_bridge, shim_client, monkeypatch, url, prefix, host):
    # The URL socket is a stand-in; its terminal body comes from a real bridge.
    fx, client = provisioned_bridge, shim_client
    configure(client, fx)
    code, body, _ = fx.get('/1/command', token='obsolete-token')
    assert code == 403 and body['error'] == 'route_role_forbidden'
    response = ('HTTP/1.0 403 Forbidden\r\nContent-Type: application/json\r\n\r\n'
                + json.dumps(body)).encode()
    requests, peers = socket_boundary(monkeypatch, response, host, client.command_poll_timeout)
    client._cfg.bridge_url = url
    client.assign_slot = lambda **kwargs: pytest.fail('must not adopt a replacement launch')
    bounded_worker(client)()
    assert client._closed and not client._cfg.enabled
    assert client.slot_id == 1 and client._cfg.shim_token == 'obsolete-token'
    assert client._cfg.bridge_url == url
    assert [r.split(b' ')[1] for r in requests] == [(prefix + '/1/command').encode()]
    authority = '[::1]:8477' if ':' in host else '127.0.0.1:8477'
    assert ('Host: ' + authority + '\r\n').encode() in requests[0]
    assert b'X-VNFlight-Shim-Token: obsolete-token\r\n' in requests[0]
    assert len(peers) == 1 and peers[0].closed and peers[0].timeouts


@pytest.mark.parametrize('send_error', [False, True])
def test_terminal_fixture_guard_fails_promptly_on_retry(shim_client, monkeypatch, send_error):
    # Negative fixture controls: either swallowed IO failure or a nonterminal
    # status must reach the guard, not silently turn into an unbounded worker.
    client = shim_client
    configure(client, NS(port=8477))
    requests, peers = socket_boundary(monkeypatch,
        b'HTTP/1.0 503 Unavailable\r\n\r\n{}', '127.0.0.1',
        client.command_poll_timeout, send_error=send_error)
    with pytest.raises(pytest.fail.Exception, match='Terminal raw poll unexpectedly retried'):
        bounded_worker(client)()
    assert not client._closed
    assert len(peers) == 1 and peers[0].closed
    assert len(requests) == (0 if send_error else 1)
