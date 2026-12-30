"""A connection dropped without a reply is asked again before it counts as a silent bridge."""
import json
import socket
import threading

import pytest

import vnflight.session_runtime as sr


class DroppingPort:
    """A loopback port that drops its first connections, then closes or answers."""

    def __init__(self, drops, reply=None, leave=True):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = "http://127.0.0.1:{}".format(self.listener.getsockname()[1])
        self.drops, self.reply, self.leave, self.accepted = drops, reply, leave, 0
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        try:
            while self.accepted < self.drops or self.reply is not None:
                peer, _ = self.listener.accept()
                with peer:
                    peer.settimeout(5)
                    if self.accepted + 1 == self.drops and self.reply is None and self.leave:
                        self.listener.close()
                    if not peer.recv(65536):
                        continue  # Only checking whether anything listens.
                    self.accepted += 1
                    if self.accepted > self.drops:
                        body = json.dumps(self.reply).encode()
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                                     + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        except OSError:
            pass  # The test closed the listener.


@pytest.fixture
def dropping():
    ports = []

    def make(*args, **kwargs):
        ports.append(DroppingPort(*args, **kwargs))
        return ports[-1]
    yield make
    for port in ports:
        port.listener.close()


def test_a_listener_that_drops_one_connection_and_leaves_is_no_bridge(dropping):
    port = dropping(1)
    assert sr.probe_bridge(port.url) is None
    assert port.accepted == 1


def test_a_bridge_that_drops_one_connection_is_still_found(dropping):
    port = dropping(1, reply=dict(credential_model=1, bridge_launch_id="a" * 32))
    assert sr.probe_bridge(port.url)["bridge_launch_id"] == "a" * 32
    assert port.accepted == 2


def test_a_port_that_keeps_dropping_connections_is_not_free(dropping):
    port = dropping(50)
    with pytest.raises(sr.BridgeUnanswered):
        sr.probe_bridge(port.url)
    assert port.accepted == 3


SLOW_CONNECT = dict(error="Connection failed: timed out", reason="request_timeout", request_not_sent=True)
UNREACHABLE = dict(error="Connection failed: too many open files", reason="bridge_unreachable")
DROP = dict(error="Remote end closed connection without response", reply_dropped=True)
URL = "http://127.0.0.1:9"


@pytest.fixture
def scripted(monkeypatch):
    """Replies in order on a fake clock; `refuses` answers the port check."""
    from vnflight.client import BridgeClient

    def make(replies, refuses=False, cost=0):
        clock, sent = [0.0], []

        def request(self, method, url, data=None, timeout=5.0, deadline=None, *, connect_probe=False):
            sent.append(timeout)
            clock[0] += min(cost, timeout)
            return 0, dict(replies[min(len(sent), len(replies)) - 1])
        monkeypatch.setattr(BridgeClient, "_request", request)
        monkeypatch.setattr(sr, "_port_refuses", lambda url, timeout: refuses)
        monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(sr.time, "sleep", lambda wait: clock.__setitem__(0, clock[0] + wait))
        return clock, sent
    return make


@pytest.mark.parametrize("later", [SLOW_CONNECT, UNREACHABLE])
def test_a_failed_connection_after_a_drop_does_not_mean_the_bridge_left(scripted, later):
    scripted([DROP, later])
    with pytest.raises(sr.BridgeUnanswered):
        sr.probe_bridge(URL)
    scripted([DROP, later])
    assert sr._bridge_may_answer(type("Binding", (), dict(bridge_url=URL, bridge_launch_id="a" * 32)))


def test_a_refusal_after_a_drop_means_nothing_is_there(scripted, monkeypatch):
    scripted([DROP], refuses=True)
    assert sr.probe_bridge(URL) is None
    scripted([DROP, UNREACHABLE])
    answers = iter([False, True])  # It left between the check and the next request.
    monkeypatch.setattr(sr, "_port_refuses", lambda url, timeout: next(answers))
    assert sr.probe_bridge(URL) is None


def test_a_slow_connection_alone_is_still_no_bridge(scripted):
    scripted([SLOW_CONNECT])
    assert sr.probe_bridge(URL) is None


def test_retries_share_one_time_budget(scripted):
    clock, sent = scripted([DROP], cost=1.4)
    with pytest.raises(sr.BridgeUnanswered):
        sr.probe_bridge(URL, timeout=3)
    assert clock[0] <= 3 and len(sent) == 2
    clock, sent = scripted([DROP], cost=.05)
    with pytest.raises(sr.BridgeUnanswered):
        sr.probe_bridge(URL, timeout=.1)
    assert clock[0] <= .1 and len(sent) == 1


@pytest.mark.parametrize("refuses", [False, True])
def test_a_patient_probe_needs_a_refusal_once_the_bridge_was_silent(monkeypatch, refuses):
    answers = iter([sr.BridgeUnanswered("silent"), None])

    def probe(url):
        answer = next(answers)
        if answer is not None:
            raise answer
    monkeypatch.setattr(sr, "probe_bridge", probe)
    monkeypatch.setattr(sr, "_port_refuses", lambda url, timeout: refuses)
    monkeypatch.setattr(sr.time, "sleep", lambda wait: None)
    if refuses:
        assert sr._probe_patiently(URL) is None
    else:
        with pytest.raises(sr.BridgeUnanswered):
            sr._probe_patiently(URL)
