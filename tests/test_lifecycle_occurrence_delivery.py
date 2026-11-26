"""Session boundaries survive outages without collapsing distinct occurrences."""
import threading

import pytest

from test_transport_recovery import shim_client, eventually
from test_story_server_errors import http_transport


@pytest.mark.parametrize("kind", ["game_started", "left_to_title", "process_exiting", "mod_loaded"])
def test_lifecycle_occurrence_retries_server_failure_before_later_story(shim_client, kind):
    attempts, delivered = [], []

    def respond(path, data):
        if path == "/transport":
            return 200, {"ok": True}
        attempts.append(dict(data))
        if len(attempts) == 1:
            return 503, {"error": "event_journal_unavailable"}
        delivered.append(dict(data))
        return 200, {"ok": True}

    http_transport(shim_client, respond)
    shim_client._queue_post("/event", {"type": kind})
    shim_client._queue_post("/event", {"type": "narration", "text": "After"})
    eventually(lambda: len(delivered) == 2)
    assert [row["type"] for row in delivered] == [kind, "narration"]
    assert attempts[0] == attempts[1]
    assert delivered[0]["_source_seq"] < delivered[1]["_source_seq"]


@pytest.mark.parametrize("kind", ["game_started", "left_to_title", "process_exiting", "mod_loaded"])
def test_lifecycle_occurrences_do_not_use_observation_capacity_or_coalesce(shim_client, kind):
    entered, release = threading.Event(), threading.Event()
    delivered = []
    shim_client._outbox_limit = 1

    def post(path, data, timeout=2):
        if path == "/transport":
            return {"ok": True}
        entered.set()
        assert release.wait(2)
        delivered.append(dict(data))
        return {"ok": True}

    shim_client._post = post
    try:
        shim_client._queue_post("/event", {"type": "game_state", "phase": "head"})
        assert entered.wait(1)
        shim_client._queue_post("/event", {"type": "game_state", "phase": "queued"})
        first = shim_client._queue_post("/event", {"type": kind}, return_item=True)
        second = shim_client._queue_post("/event", {"type": kind}, return_item=True)
        assert first is not None and second is not None
        assert first is not second
        assert shim_client.has_pending_critical_events()
    finally:
        release.set()
    eventually(lambda: not shim_client._critical_event_items)
    boundaries = [row for row in delivered if row["type"] == kind]
    assert len(boundaries) == 2
    assert boundaries[0]["_source_seq"] < boundaries[1]["_source_seq"]
