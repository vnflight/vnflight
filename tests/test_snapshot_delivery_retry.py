"""Visible text is an occurrence; dropped snapshots are freshly sampled again."""
import threading

import pytest

from screen_snapshot_helpers import snapshot_pipeline, Container, Button, Return
from test_story_server_errors import http_transport
from test_transport_recovery import shim_client, eventually


@pytest.mark.parametrize("kind", ["screen_text", "auto_skipped"])
def test_visible_occurrence_retries_with_same_identity(shim_client, kind):
    received = []

    def respond(path, row):
        if path == "/transport":
            return 200, {"ok": True}
        received.append(dict(row))
        return (503, {"error": "temporary journal error"}) if len(received) == 1 else (200, {"ok": True})

    http_transport(shim_client, respond)
    shim_client._queue_post("/event", dict(type=kind, text="First"))
    shim_client._queue_post("/event", dict(type="narration", text="Next"))
    eventually(lambda: any(row.get("text") == "Next" for row in received))
    assert [row["type"] for row in received] == [kind, kind, "narration"]
    assert received[0] == received[1]


@pytest.mark.parametrize("kind", ["game_state", "screen_content"])
def test_full_observation_segment_keeps_latest_unsent_snapshot(shim_client, kind):
    entered, release = threading.Event(), threading.Event()
    received = []
    shim_client._outbox_limit = 1

    def post(path, row, timeout=2):
        if path == "/transport":
            return {"ok": True}
        entered.set()
        assert release.wait(2)
        received.append(dict(row))
        return {"ok": True}

    shim_client._post = post
    try:
        head = shim_client._queue_post("/event", dict(type=kind, page=1), return_item=True)
        assert entered.wait(1)
        old = shim_client._queue_post("/event", dict(type=kind, page=2), return_item=True)
        latest = shim_client._queue_post("/event", dict(type=kind, page=3), return_item=True)
        assert latest is not None
        assert head["data"]["page"] == 1
        assert old["cancelled"] and old["done"].is_set()
    finally:
        release.set()
    eventually(lambda: len(received) == 2)
    assert [row["page"] for row in received] == [1, 3]
    assert received[0]["_source_seq"] < received[1]["_source_seq"]


def test_snapshot_coalescing_cannot_cross_story_boundary(shim_client):
    entered, release = threading.Event(), threading.Event()
    received = []
    shim_client._outbox_limit = 1

    def post(path, row, timeout=2):
        if path == "/transport":
            return {"ok": True}
        entered.set()
        assert release.wait(2)
        received.append(dict(row))
        return {"ok": True}

    shim_client._post = post
    try:
        shim_client._queue_post("/event", dict(type="game_state", page=1))
        assert entered.wait(1)
        shim_client._queue_post("/event", dict(type="game_state", page=2))
        shim_client._queue_post("/event", dict(type="narration", text="Boundary"))
        assert shim_client._queue_post("/event", dict(type="game_state", page=3), return_item=True) is None
        assert shim_client.take_snapshot_retry()
        assert not shim_client.take_snapshot_retry()
    finally:
        release.set()
    eventually(lambda: len(received) == 3)
    assert [row.get("page", row.get("text")) for row in received] == [1, 2, "Boundary"]


@pytest.mark.parametrize("failed_kind", ["game_state", "screen_content"])
def test_idle_scraper_republishes_same_surface_after_failed_delivery(shim_client, failed_kind):
    f = snapshot_pipeline()
    shim_client.slot_id = "owned"
    f.ns["_vnf_client"] = shim_client
    failed = threading.Event()
    received = []

    def post(path, row, timeout=2):
        if path == "/transport":
            return {"ok": True}
        if row["type"] == failed_kind and not failed.is_set():
            failed.set()
            return {"_vnf_delivery_server_error": True}
        received.append(dict(row))
        return {"ok": True}

    shim_client._post = post
    screen = Container(Button("Current", Return("current")))
    screen.modal = False
    f.p.screens["owned"] = screen
    f.ns["_vnf_scrape_visible_screens"](force=False)
    assert failed.wait(1)
    eventually(lambda: shim_client._snapshot_republish_needed)
    f.ns["_vnf_scrape_visible_screens"](force=False)
    eventually(lambda: any(row["type"] == failed_kind for row in received))
    rows = [row for row in received if row["type"] == failed_kind]
    controls = rows[-1]["interactions"]
    assert controls[0]["display_label"] == "Current"
