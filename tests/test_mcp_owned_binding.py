"""Attachment regression; native cleanup scenarios live in test_mcp_session_integration."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import types
from urllib.parse import parse_qs, urlsplit


from vnflight.client import BridgeClient


@contextmanager
def bridge(instance, count=3):
    state = {"instance_id": instance, "reset_generation": 0,
             "event_counter": count, "pending_request": None,
             "transcript": [{"type": "narration", "text": f"old-{i}", "_seq": i}
                            for i in range(1, count + 1)]}
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers.get("X-Slot-Token")))
            path = urlsplit(self.path)
            if path.path.endswith("/state"):
                since = int(parse_qs(path.query).get("since", [0])[0])
                body = dict(state, transcript=[e for e in state["transcript"] if e["_seq"] > since])
            elif path.path == "/slots":
                body = {"slots": [{"slot_id": 1, "game_id": "fixture"}]}
            else:
                body = {"ok": True}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield types.SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}",
                                    port=server.server_port, state=state, requests=requests)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()






def test_attach_observes_restarted_instance_before_checkpoint():
    with bridge("before", 300) as running:
        from credential_helpers import scripted_credential
        client = BridgeClient(running.url, credential=scripted_credential(running.url))
        client.poll(timeout=0)
        assert client.instance_id == "before"
        running.state["instance_id"] = "after"
        assert client.attach_to_running_slot()
        assert client.instance_id == "after"
        assert client.cursor == 300
        assert client.poll(timeout=0) == []
