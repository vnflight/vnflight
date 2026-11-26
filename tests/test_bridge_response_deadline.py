"""Small fragments cannot renew a single HTTP operation's elapsed budget."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time

import pytest

from vnflight.client import BridgeClient


@contextmanager
def trickled_response(*, status, phase, delay=.08, count=12):
    stopped = threading.Event()
    received = []
    workers = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            workers.append(threading.current_thread())
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                if phase == "headers":
                    self.wfile.write(("HTTP/1.0 %d Owned\r\nX-Owned: " % status).encode())
                    fragment = b"x"
                else:
                    self.send_response(status)
                    self.send_header("Content-Length", str(count + len(b'{"owned": true}')))
                    self.end_headers()
                    fragment = b" "
                self.wfile.flush()
                for _ in range(count):
                    if stopped.wait(delay):
                        return
                    self.wfile.write(fragment)
                    self.wfile.flush()
                if phase == "headers":
                    self.wfile.write(b"\r\n\r\n")
                self.wfile.write(b'{"owned": true}')
            except (ConnectionError, OSError):
                pass  # The bounded client deliberately closes the response.

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
    thread.start()
    try:
        yield BridgeClient("http://127.0.0.1:%d" % server.server_port), received
    finally:
        stopped.set()
        server.shutdown()
        server.server_close()
        thread.join(2)
        assert not thread.is_alive()
        for worker in workers:
            worker.join(2)
            assert not worker.is_alive()


@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("phase", ["headers", "body"])
def test_trickled_reply_obeys_absolute_deadline_without_reposting(status, phase):
    with trickled_response(status=status, phase=phase) as (client, received):
        started = time.monotonic()
        code, result = client._post("/command", {"name": "owned_once"}, timeout=.3)
        elapsed = time.monotonic() - started
        # A generous scheduler margin remains far below the 0.96s body train.
        assert elapsed < .75, (elapsed, code, result)
        assert code in (0, 503) and result.get("error"), result
        assert result != {"owned": True}
        assert len(received) == 1
        assert client._bridge_up  # Connection succeeded; only observation expired.


@pytest.mark.parametrize("status", [200, 403])
def test_fragmented_success_and_error_bodies_complete_within_their_budget(status):
    with trickled_response(status=status, phase="body", delay=.01, count=6) as (client, received):
        result = client._request("POST", client.bridge_url + "/command", {"name": "owned_once"},
                                 timeout=1, deadline=time.monotonic() + 1)
        assert result == (status, {"owned": True})
        assert client.last_http_status == status and len(received) == 1
