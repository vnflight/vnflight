"""wait() rides out a starting game's registration within its own timeout.

A GOG game took 13.7 s to register; the agent's wait(timeout=100) returned
"reservation still pending" at once, seven calls failed within 10 s and the
agent gave up one second before the game came up.
"""
from types import SimpleNamespace

import vnflight.client as client_module
from vnflight.client import BridgeClient, RESERVATION_PENDING_MESSAGE


def starting_client(monkeypatch, *, pending_polls):
    client = BridgeClient("http://127.0.0.1:1")
    client._bridge_up = True
    now = [100.0]
    polls = []

    def sleep(seconds):
        now[0] += seconds

    def poll(*, timeout=0, **kwargs):
        polls.append(timeout)
        now[0] += 0.01
        if len(polls) <= pending_polls:
            client.last_http_status, client.last_http_error = 409, "reservation_not_claimed"
            return []
        client.last_http_status, client.last_http_error = 200, None
        return [dict(type="narration", text="The game has started.", _seq=len(polls))]

    monkeypatch.setattr(client_module, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=sleep, strftime=lambda *a: "00:00:00", time=lambda: now[0]))
    monkeypatch.setattr(client, "poll", poll)
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: (200, {}))
    return client, now, polls


def test_wait_keeps_polling_until_the_game_registers(monkeypatch):
    client, now, polls = starting_client(monkeypatch, pending_polls=20)
    result = client.wait(timeout=30)
    assert any(event.get("text") == "The game has started." for event in result.events)
    assert not (result.transaction or {}).get("reason") == "reservation_pending"
    assert len(polls) > 20  # polled through registration, not refused at once


def test_wait_reports_pending_only_after_its_own_deadline(monkeypatch):
    client, now, polls = starting_client(monkeypatch, pending_polls=10 ** 6)
    result = client.wait(timeout=5)
    assert result.transaction["reason"] == "reservation_pending"
    assert result.transaction["error"] == RESERVATION_PENDING_MESSAGE
    assert now[0] - 100.0 >= 5 - 0.6 and len(polls) > 1


def test_deadline_crossed_while_registering_still_reports_pending(monkeypatch):
    client, now, polls = starting_client(monkeypatch, pending_polls=10 ** 6)
    original = client.poll

    def slow_poll(**kwargs):
        result = original(**kwargs)
        now[0] += 0.4  # the request itself takes time
        return result

    monkeypatch.setattr(client, "poll", slow_poll)
    result = client.wait(timeout=2)
    assert (result.transaction or {}).get("reason") == "reservation_pending"
