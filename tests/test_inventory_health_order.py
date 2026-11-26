"""Health evidence is ordered within its own shim incarnation."""
import threading
import pytest

from session_fixtures import agent_sessions
from credential_helpers import shim_request
from test_transport_recovery import shim_client
from vnflight.bridge import GameState


def test_late_health_report_cannot_restore_an_obsolete_suspension(agent_sessions, monkeypatch):
    fixture = agent_sessions[0]
    peer = fixture.shim_client
    state = fixture.server.slots.get(peer.credential.binding.slot_id)
    entered, release = threading.Event(), threading.Event()
    original = state.transport_status
    def delayed(report=None, **kw):
        if report and report.get("report_seq") == 1:
            entered.set()
            assert release.wait(3)
        return original(report, **kw)
    monkeypatch.setattr(state, "transport_status", delayed)
    url = peer._url("/transport")
    base = dict(_shim_instance=peer.fixture_shim_instance)
    replies = []
    thread = threading.Thread(target=lambda: replies.append(shim_request(peer, "POST", url,
        dict(base, report_seq=1, state="suspended", suspension_id="old", retryable=True))))
    thread.start()
    try:
        assert entered.wait(2)
        assert shim_request(peer, "POST", url, dict(base, report_seq=2, state="healthy"))[0] == 200
    finally:
        release.set()
        thread.join(4)
    assert not thread.is_alive()
    assert replies[0][0] == 200
    assert replies[0][1]["ignored_reason"] == "stale_transport_report"
    assert original()["state"] == "healthy"
    assert original()["report_seq"] == 2


@pytest.mark.parametrize("serial", [None, True, 0, -1, "1", 1.5])
def test_unsequenced_http_health_is_refused(agent_sessions, serial):
    peer = agent_sessions[0].shim_client
    body = dict(_shim_instance=peer.fixture_shim_instance, state="healthy")
    if serial is not None:
        body["report_seq"] = serial
    code, result = shim_request(peer, "POST", peer._url("/transport"), body)
    assert code == 400 and result["error_reason"] == "invalid_transport_position"


def test_suspension_retry_observer_keeps_identity_without_reapplying_health():
    state = GameState()
    state._shim_transport.claim("first")
    report = dict(_shim_instance="first", report_seq=1, state="suspended",
                  suspension_id="owned", retryable=True)
    state.transport_status(report, check_instance=True)
    assert state.retry_transport("owned")["accepted"]
    observed = state.transport_status(report, check_instance=True)
    assert observed["retry_requested"]
    assert observed["suspension_id"] == "owned"
    state._shim_transport.claim("second", "first")
    assert state.transport_status(dict(report, _shim_instance="second"),
                                  check_instance=True)["state"] == "suspended"


def test_shim_report_serial_is_not_a_story_position(shim_client):
    first = shim_client._delivery_health_report()
    second = shim_client._delivery_health_report()
    assert first["report_seq"] < second["report_seq"]
    assert shim_client._source_event_serial == 0
