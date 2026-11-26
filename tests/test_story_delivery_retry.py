"""Story occurrences survive failed requests and lost acknowledgements."""
import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_transport_recovery import shim_client, eventually


@pytest.mark.parametrize("kind", ["dialogue", "narration"])
@pytest.mark.parametrize("failure", ["before_commit", "lost_reply", "busy"])
def test_story_retry_keeps_source_order_without_duplicate_lines(
    provisioned_bridge, shim_client, kind, failure,
):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    shim_client._source_id = fx.clients[slot].fixture_shim_instance
    game = fx.manager.get(slot)
    attempts = []

    def post(path, data, timeout=2):
        attempts.append(dict(data))
        fail = data.get("text") == "Line 2" and sum(
            row.get("text") == "Line 2" for row in attempts) == 1
        if fail and failure == "before_commit":
            return None
        if fail and failure == "busy":
            return {"_vnf_delivery_busy": True}
        code, response, _ = fx.post("/" + str(slot) + path, data)
        assert code == 200, response
        return None if fail and failure == "lost_reply" else response

    shim_client._post = post
    for index in range(1, 5):
        shim_client._queue_post("/event", {
            "type": kind, "character": "Ann", "text": "Line %d" % index,
        })
    eventually(lambda: any(row.get("text") == "Line 4" for row in game.transcript))
    eventually(lambda: not shim_client._story_event_items)
    assert [row["text"] for row in game.transcript if row.get("type") == kind] == [
        "Line 1", "Line 2", "Line 3", "Line 4",
    ]
    assert [row["text"] for row in attempts] == [
        "Line 1", "Line 2", "Line 2", "Line 3", "Line 4",
    ]
    assert attempts[1] == attempts[2]


@pytest.mark.parametrize("kind", ["dialogue", "narration"])
def test_three_second_story_outage_recovers_without_suspending_or_manual_step(
    provisioned_bridge, shim_client, kind,
):
    import time
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    shim_client._source_id = fx.clients[slot].fixture_shim_instance
    game = fx.manager.get(slot)
    start = time.monotonic()
    attempts = []
    shim_client._delivery_retry_delay = .1

    def post(path, data, timeout=2):
        if path == "/transport":
            assert data["state"] != "suspended", "Story retries must recover automatically"
        attempts.append(dict(data))
        if time.monotonic() - start < 3:
            return None  # Connection outage before the real HTTP bridge.
        code, response, _ = fx.post("/" + str(slot) + path, data)
        assert code == 200, response
        return response

    shim_client._post = post
    for index in range(6):
        shim_client._queue_post("/event", {"type": kind, "text": "Line %d" % index})
    assert not shim_client.has_pending_critical_events()
    deadline = start + 7
    while len(game.transcript) < 6 and time.monotonic() < deadline:
        assert not shim_client.has_pending_critical_events()
        assert game.transport_status()["state"] != "suspended"
        time.sleep(.02)
    assert [row["text"] for row in game.transcript] == ["Line %d" % i for i in range(6)]
    first = [row for row in attempts if row.get("text") == "Line 0"]
    assert len(first) > shim_client._delivery_attempt_limit
    assert all(row == first[0] for row in first)
    eventually(lambda: shim_client._transport_suspension is None)
    assert any(row.get("state") == "retrying" for row in attempts)
    eventually(lambda: not shim_client._story_event_items)


@pytest.mark.parametrize("rejection", [{"status": 422}, {"status": 400}, {"error": "cannot serialize"}])
def test_rejected_story_becomes_visible_ordered_gap_without_command_suspension(
    provisioned_bridge, shim_client, rejection,
):
    from vnflight.format import build_wait_data, format_wait_text, format_event
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    shim_client._source_id = fx.clients[slot].fixture_shim_instance
    game = fx.manager.get(slot)
    attempts = []
    lost_gap_reply = [False]

    def post(path, data, timeout=2):
        assert path != "/transport"
        attempts.append(dict(data))
        if data.get("text") == "Rejected line":
            return dict(rejection, _vnf_delivery_rejected=True)
        code, response, _ = fx.post("/" + str(slot) + path, data)
        assert code == 200, response
        if data.get("type") == "delivery_gap" and not lost_gap_reply[0]:
            lost_gap_reply[0] = True
            return None
        return response

    shim_client._post = post
    for text in ("Before", "Rejected line", "After"):
        shim_client._queue_post("/event", {"type": "narration", "text": text})
    eventually(lambda: any(row.get("text") == "After" for row in game.transcript))
    rows = list(game.transcript)
    assert [row['type'] for row in rows] == ['narration', 'delivery_gap', 'narration']
    assert rows[1]['reason'] == 'delivery_rejected' and rows[1]['count'] == 1
    assert [row['_source_seq'] for row in rows] == [1, 2, 3]
    assert sum(row.get('text') == 'Rejected line' for row in attempts) == 1
    gaps = [row for row in attempts if row.get('type') == 'delivery_gap']
    assert len(gaps) == 2 and gaps[0] == gaps[1]
    public = build_wait_data(rows)
    assert [row['text'] for row in public['story']] == ['Before', 'After']
    assert 'transcript gap' in public['delivery_gaps'][0]['text']
    for fmt in ('text', 'json', 'quiet'):
        assert 'transcript gap' in str(format_wait_text(public, fmt=fmt))
    assert 'transcript gap' in format_event(rows[1], verbose=False)
    assert not shim_client.has_pending_critical_events()
    assert game.transport_status()['state'] == 'healthy'


def test_identical_story_text_is_two_occurrences_not_one_coalesced_event(shim_client):
    import threading
    entered, release = threading.Event(), threading.Event()
    attempts = []

    def post(path, data, timeout=2):
        attempts.append(dict(data))
        entered.set()
        release.wait(1)
        return {"ok": True}

    shim_client._post = post
    row = {"type": "narration", "text": "Again."}
    try:
        shim_client._queue_post("/event", row)
        assert entered.wait(1)
        shim_client._queue_post("/event", row)
    finally:
        release.set()
    eventually(lambda: not shim_client._story_event_items)
    assert len(attempts) == 2
    assert attempts[0]["_source_seq"] < attempts[1]["_source_seq"]


def test_story_budget_keeps_rows_and_coalesces_explicit_gap_without_using_lifecycle_budget(shim_client):
    import threading
    entered, release = threading.Event(), threading.Event()
    logs = []
    shim_client._story_event_limit = 2
    shim_client._queue_post.__func__.__globals__["_vnf_log"] = logs.append

    def post(path, data, timeout=2):
        entered.set()
        release.wait(1)
        return {"ok": True}

    shim_client._post = post
    try:
        first = shim_client._queue_post("/event", {"type": "narration", "text": "One"}, return_item=True)
        assert entered.wait(1)
        second = shim_client._queue_post("/event", {"type": "narration", "text": "Two"}, return_item=True)
        rejected = shim_client._queue_post("/event", {"type": "narration", "text": "Three"}, return_item=True)
        assert first is not None and second is not None and rejected is None
        assert len(shim_client._story_event_items) == 2
        assert not shim_client.has_pending_critical_events()
        for _ in range(5):
            assert shim_client._queue_post("/event", {"type": "narration", "text": "overflow"}, return_item=True) is None
        gaps = [row for row in shim_client._outbox if row["data"].get("type") == "delivery_gap"]
        assert len(gaps) == 1 and gaps[0]["data"]["count"] == 6
        assert len(shim_client._outbox) == 2  # second line plus one compact gap
        receipt = shim_client._queue_post("/event", {"type": "command_result", "nonce": "owned"}, return_item=True)
        assert receipt is not None and shim_client.has_pending_critical_events()
        assert any("outbox full" in message for message in logs)
    finally:
        release.set()
    eventually(lambda: not shim_client._story_event_items)


def test_gap_only_notice_is_public_but_not_story_progress():
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import (_rendered_has_story_text, _rendered_has_script_story,
                                   render_tool_result_text)
    data = build_wait_data([dict(type='delivery_gap', reason='queue_full', count=3)])
    assert data['story'] == []
    for fmt in ('text', 'json', 'quiet'):
        result = format_wait_text(data, fmt=fmt)
        assert not _rendered_has_story_text(result)
        assert not _rendered_has_script_story(result)
        assert 'transcript gap' in render_tool_result_text(result)


def test_overflow_gaps_do_not_cross_causal_boundaries_or_expire(shim_client):
    import threading
    entered, release = threading.Event(), threading.Event()
    sent = []
    shim_client._story_event_limit = 1
    def post(path, data, timeout=2):
        sent.append((path, dict(data)))
        entered.set()
        release.wait(2)
        return {'ok': True}
    shim_client._post = post
    try:
        shim_client._queue_post('/event', dict(type='narration', text='retained'))
        assert entered.wait(1)
        shim_client._queue_post('/event', dict(type='narration', text='lost before',
            timeline_serial=1, action_id='first'), wait=True, timeout=0)
        shim_client._queue_post('/reset', dict(reason='load'), return_item=True)
        shim_client._queue_post('/event', dict(type='narration', text='lost after',
            timeline_serial=2, action_id='second'), wait=True, timeout=0)
        assert len(shim_client._outbox) == 3
        assert [row['data'].get('type') for row in shim_client._outbox] == ['delivery_gap', None, 'delivery_gap']
    finally:
        release.set()
    eventually(lambda: len(sent) == 4)
    assert sent[1][1]['timeline_serial'] == 1 and sent[1][1]['action_id'] == 'first'
    assert sent[2][0] == '/reset'
    assert sent[3][1]['timeline_serial'] == 2 and sent[3][1]['action_id'] == 'second'
    assert sent[1][1]['count'] == sent[3][1]['count'] == 1


def test_consumed_gap_survives_later_settlement_render_once():
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import _merge_newer_render, _rendered_has_story_text
    first = format_wait_text(build_wait_data([dict(type='delivery_gap', reason='queue_full',
        count=1, _source_id='one', _source_seq=1, _seq=10)]))
    second = format_wait_text(build_wait_data([dict(type='delivery_gap', reason='queue_full',
        count=1, _source_id='one', _source_seq=2, _seq=11)]))
    result = dict(first)
    _merge_newer_render(result, {'text': '(no new events)'}, keep_story=False)
    assert result['delivery_gaps'] == first['delivery_gaps']
    _merge_newer_render(result, first, keep_story=False)
    assert len(result['delivery_gaps']) == 1
    _merge_newer_render(result, second, keep_story=False)
    assert len(result['delivery_gaps']) == 2
    assert not _rendered_has_story_text(result)


def test_unpromoted_gap_only_wait_is_retained_without_story_evidence():
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import _merge_newer_render, _rendered_has_script_story
    wait = format_wait_text(build_wait_data([dict(type='delivery_gap', reason='delivery_rejected',
        _source_id='one', _source_seq=1, _seq=1)]))
    result = {'success': True}
    _merge_newer_render(result, wait, keep_story=True, adopt_state=False)
    _merge_newer_render(result, wait, keep_story=True, adopt_state=False)
    assert len(result['delivery_gaps']) == 1
    assert 'transcript gap' in result['delivery_note']
    assert not _rendered_has_script_story(result)


def test_rendered_screen_ack_cannot_discard_gap_prefetch_or_receipt(monkeypatch):
    from vnflight.client import BridgeClient, WaitResult
    client = BridgeClient()
    gap = dict(type='delivery_gap', reason='queue_full', count=1, action_id=3, _seq=5)
    screen = dict(type='screen_content', texts=['represented'], action_id=3, _seq=6)
    client._prefetched_events = [gap, screen]
    monkeypatch.setattr(client, '_wait_action_transaction', lambda *args, **kw:
        WaitResult(events=[gap, screen], transaction={'action_nonce': 'owned', 'transaction_state': 'settled'}))
    receipt = client.discard_rendered_action_transaction('owned', action_id=3)
    assert client._prefetched_events == [gap]
    assert receipt.events == [gap]


def test_failed_rendered_receipt_read_preserves_story_and_unknown_outcome(monkeypatch):
    from vnflight.client import BridgeClient
    from vnflight.action_outcome import action_outcome
    client = BridgeClient()
    client._track_action_nonce('owned', 3)
    story = dict(type='narration', text='The observed story.', action_id=3, _seq=4)
    gap = dict(type='delivery_gap', reason='queue_full', count=1, action_id=3, _seq=5)
    screen = dict(type='screen_content', texts=['represented'], action_id=3, _seq=6)
    client._prefetched_events = [story, gap, screen]
    def unavailable(*args, **kwargs):
        raise OSError('owned receipt read failed')
    monkeypatch.setattr(client, '_wait_action_transaction', unavailable)
    receipt = client.discard_rendered_action_transaction('owned', action_id=3)
    assert receipt.transaction['reason'] == 'rendered_action_receipt_unavailable'
    assert action_outcome(receipt.transaction) == 'unconfirmed'
    assert client._prefetched_events == [story, gap]
    assert not client._active_action_nonces
