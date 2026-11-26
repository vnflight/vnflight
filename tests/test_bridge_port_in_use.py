"""A bridge port held by another program is reported as such."""
import pytest

from vnflight.credentials import CredentialError


def test_a_port_held_by_another_http_program_is_named_as_such():
    import http.server
    import threading
    from vnflight.session_runtime import probe_bridge, _port_accepts_connections
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.SimpleHTTPRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = 'http://127.0.0.1:{}'.format(server.server_address[1])
        with pytest.raises(CredentialError) as refused:
            probe_bridge(url, timeout=2)
        message = str(refused.value)
        assert 'in use by another program (not a vnflight bridge)' in message
        assert str(server.server_address[1]) in message and 'credential model' not in message
        assert _port_accepts_connections(url)
    finally:
        server.shutdown()
        server.server_close()


def test_an_old_vnflight_bridge_keeps_the_migration_wording(monkeypatch):
    from vnflight import client, session_runtime
    monkeypatch.setattr(client.BridgeClient, '_request',
                        lambda self, *a, **k: (200, {'name': 'vnflight bridge', 'bridge_launch_id': 'x'}))
    with pytest.raises(CredentialError, match='credential model 1'):
        session_runtime.probe_bridge('http://127.0.0.1:1')


def test_a_listener_that_never_answers_is_detected():
    import socket
    from vnflight.session_runtime import _port_accepts_connections, _foreign_port_message
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    try:
        url = 'http://127.0.0.1:{}'.format(listener.getsockname()[1])
        assert _port_accepts_connections(url)
        assert '--bridge http://127.0.0.1:<port>' in _foreign_port_message(url)
    finally:
        listener.close()
    assert not _port_accepts_connections(url)


def _serve(status, body, content_type):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_busy_vnflight_bridge_is_not_called_another_program():
    from vnflight.session_runtime import BridgeBusy, probe_bridge
    server = _serve(503, b'{"error": "credential_overloaded", "retryable": true}', 'application/json')
    try:
        with pytest.raises(BridgeBusy) as busy:
            probe_bridge('http://127.0.0.1:{}'.format(server.server_address[1]), timeout=2)
        assert 'starting or busy' in str(busy.value) and 'another program' not in str(busy.value)
    finally:
        server.shutdown()
        server.server_close()


def test_a_non_json_reply_is_positively_another_program():
    from vnflight.session_runtime import probe_bridge
    server = _serve(503, b'<html>maintenance</html>', 'text/html')
    try:
        with pytest.raises(CredentialError, match='in use by another program'):
            probe_bridge('http://127.0.0.1:{}'.format(server.server_address[1]), timeout=2)
    finally:
        server.shutdown()
        server.server_close()


def test_a_reply_cut_short_is_busy_not_another_program():
    import socket
    import threading
    from vnflight.session_runtime import BridgeBusy, probe_bridge
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(8)

    def serve():
        for _ in range(4):
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(2)
                try:
                    connection.recv(4096)
                except OSError:
                    pass
                connection.sendall(b'HTTP/1.1 503 X\r\nContent-Length: 50\r\nConnection: close\r\n\r\n{"a"')
    threading.Thread(target=serve, daemon=True).start()
    try:
        with pytest.raises(BridgeBusy):
            probe_bridge('http://127.0.0.1:{}'.format(listener.getsockname()[1]), timeout=2)
    finally:
        listener.close()


def test_a_reply_too_large_to_inspect_is_not_called_another_program():
    import json
    from vnflight.session_runtime import BridgeBusy, probe_bridge
    body = json.dumps({"error": "temporarily unavailable", "detail": "x" * 70000}).encode()
    server = _serve(503, body, 'application/json')
    try:
        with pytest.raises(BridgeBusy):
            probe_bridge('http://127.0.0.1:{}'.format(server.server_address[1]), timeout=2)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize('case', ['large-html-200', 'json-404'])
def test_an_unidentified_listener_gets_no_migration_advice(case):
    from vnflight.session_runtime import probe_bridge
    server = (_serve(200, b'<html>' + b'x' * 70000 + b'</html>', 'text/html') if case == 'large-html-200'
              else _serve(404, b'{}', 'application/json'))
    try:
        with pytest.raises(CredentialError) as refused:
            probe_bridge('http://127.0.0.1:{}'.format(server.server_address[1]), timeout=2)
        message = str(refused.value)
        assert 'could not be identified as a vnflight bridge' in message and '--bridge' in message
        assert 'migrate' not in message
    finally:
        server.shutdown()
        server.server_close()
