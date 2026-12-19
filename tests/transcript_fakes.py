"""In-process bridge and client for testing transcript reads."""
import urllib.parse

from vnflight.client import BridgeClient


class Fake:
    """A transcript-backed bridge answering /state and /status."""

    def __init__(self):
        self.transcript = []
        self.event_counter = 0
        self.status = "running"
        self.anomaly = None
        self.pending = None
        self.screen = {}
        self.instance_id = "inst-1"
        self.reset_generation = 0
        self.floor = 1
        self.hooks = {}  # path -> callable(method, params, data) -> (code, payload)

    def push(self, **event):
        self.event_counter += 1
        event["_seq"] = self.event_counter
        self.transcript.append(event)
        return event

    def handle(self, method, url, data):
        parts = urllib.parse.urlsplit(url)
        path = parts.path
        params = dict(urllib.parse.parse_qsl(parts.query))
        if path in self.hooks:
            return self.hooks[path](method, params, data)
        if path == "/state":
            since = int(params.get("since", 0))
            return 200, {
                "instance_id": self.instance_id,
                "reset_generation": self.reset_generation,
                "event_counter": self.event_counter,
                "transcript": [dict(e) for e in self.transcript if e["_seq"] > since],
                "transcript_floor": self.floor,
                "status": self.status,
                "pending_request": self.pending,
                "game_state": {},
                "screen": self.screen,
                "context": {"context": "in_game"},
                "gameplay_seen": True,
                "transcript_seq": self.event_counter,
                "reservation_ended": self.status == "ended",
            }
        if path == "/status":
            out = {"status": self.status, "transcript_seq": self.event_counter}
            if self.anomaly is not None:
                out["anomaly"] = dict(self.anomaly)
            return 200, out
        if path == "/pending":
            return 200, {"pending": self.pending}
        if path == "/screen":
            return 200, {"screen": self.screen}
        return 404, {"error": "unknown"}


class ProbeClient(BridgeClient):
    def __init__(self, fake):
        super().__init__("http://127.0.0.1:59999")
        self.fake = fake

    def _request(self, method, url, data=None, timeout=5.0, deadline=None, *, connect_probe=False):
        code, payload = self.fake.handle(method, url, data)
        if code:
            self._mark_up()
        self.last_http_status = code or None
        return code, payload
