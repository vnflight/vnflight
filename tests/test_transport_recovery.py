"""Recovery retries receipt delivery, never the operation which produced it."""
import os
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from vnflight.bridge import GameState
from test_bridge_http import provisioned_bridge, strict_bridge, SLOT_TOKEN, _assign_slot
from test_shim_static import shim_nodes, exec_shim_nodes


def eventually(predicate):
    deadline = time.monotonic() + 2
    while not predicate() and time.monotonic() < deadline:
        time.sleep(.005)
    assert predicate()


@pytest.mark.parametrize("latency", [.10, .40, 1.50])
def test_lost_reply_then_sustained_latency_drains_the_same_ordered_head(shim_client, latency):
    """A retry must work when a healthy bridge is slower than the outage probe."""
    attempts, accepted = [], []
    drained = threading.Event()

    def post(path, data, timeout=2):
        if path == "/transport":
            return {"ok": True}
        attempts.append(dict(data))
        if len(attempts) == 1 or timeout < latency:
            return None  # One lost reply, then a fixed response latency.
        accepted.append(dict(data))
        if data.get("text") == "later story":
            drained.set()
        return {"ok": True}

    shim_client._post = post
    shim_client.push_event({"type": "game_state", "interactions": []})
    shim_client.push_event({"type": "narration", "text": "later story"})
    assert drained.wait(2), "A healthy slow bridge must not wedge the story behind an observation"
    eventually(lambda: shim_client._outbox_failure_streak == 0)
    assert [row["type"] for row in accepted] == ["game_state", "narration"]
    first = attempts[0]
    assert all(row == first for row in attempts if row["type"] == "game_state")
    assert accepted[1]["_source_seq"] > first["_source_seq"]


def test_real_http_lost_reply_then_slow_bridge_delivers_later_story(shim_client):
    import json
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    seen, committed = [], []
    drained = threading.Event()
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/event"):
                with lock:
                    seen.append(data)
                    first = len(seen) == 1
                    key = (data["_source_id"], data["_source_seq"])
                    if not any((row["_source_id"], row["_source_seq"]) == key for row in committed):
                        committed.append(data)
                if first:
                    self.close_connection = True  # Committed, but the reply was lost.
                    return
                time.sleep(.4)
            payload = b'{"ok": true}'
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                if data.get("text") == "later story":
                    drained.set()
            except OSError:
                pass  # A short client timeout is the regression under test.

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    shim_client.slot_id = "1"
    shim_client._cfg = SimpleNamespace(enabled=True, debug=False, shim_token="test-shim-token",
        bridge_url="http://127.0.0.1:%s" % server.server_port)
    shim_client._post.__func__.__globals__.update(
        _VNF_HAS_URLLIB=True, _vnf_is_legacy=False, _vnf_urllib_request=urllib.request,
        _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION)
    try:
        shim_client.push_event({"type": "game_state", "interactions": []})
        shim_client.push_event({"type": "narration", "text": "later story"})
        assert drained.wait(4), "The real HTTP outbox never reached the later story"
        eventually(lambda: shim_client._outbox_failure_streak == 0)
        assert [row["type"] for row in committed] == ["game_state", "narration"]
        assert seen[0] == seen[1]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)


@pytest.mark.parametrize("reused", [False, True])
def test_respawned_bridge_refuses_old_shim_without_new_provisioning(
    provisioned_bridge, shim_client, reused,
):
    import json
    import urllib.request
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    fx = provisioned_bridge
    foreign = _assign_slot(fx, "unrelated", token="foreign-token") if reused else None
    client = shim_client
    client.slot_id = 1
    client.game_id = "recovering-game"
    client._cfg = SimpleNamespace(
        enabled=True, debug=False, bridge_url="http://127.0.0.1:%s" % fx.port,
        shim_token="original-token", save_slot="original-save", _launch_id="original-launch",
    )
    ns = client._post.__func__.__globals__
    ns.update(_VNF_HAS_URLLIB=True, _vnf_is_legacy=False, _vnf_urllib_request=urllib.request,
              _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION, json=json,
              _vnf_read_launch_file=lambda: None)
    # No recovery mock: these errors and assignment replies come from the
    # real HTTP bridge, with native JSON dicts under Ren'Py store semantics.
    code, body, _ = fx.post("/1/event", {"type": "narration"}, token="original-token")
    assert code == 403
    # Restart recovery is intentionally explicit in credential model 1.
    # An old shim cannot create authority on the replacement bridge, even
    # when its former numeric slot is occupied by a different reservation.
    response = client._post("/event", {"type": "command_result", "command": "save",
                                      "nonce": "retained-receipt", "success": True})
    assert response is None or response.get("_vnf_delivery_rejected")
    assert fx.manager.get("recovering-game") is None
    assert len(fx.manager.list_slots()) == int(reused)
    if reused:
        assert not fx.manager.get(foreign).transcript


@pytest.fixture
def shim_client():
    node, = shim_nodes(classes=("VNFBridgeClient",))
    # Ren'Py rebinds store dict; JSON replies are native Python dicts.
    ns = {"os": os, "threading": threading, "time": time, "uuid": uuid,
          "dict": type("RevertableDict", (dict,), {}),
          "_vnf_log": lambda message: None}
    exec_shim_nodes([node], ns)
    client = ns["VNFBridgeClient"](SimpleNamespace(enabled=True))
    client.slot_id = 1
    client._delivery_retry_delay = .001
    client._delivery_status_interval = .01
    yield client
    client._closed = True
    for condition in (client._outbox_condition, client._screenshot_outbox_condition):
        with condition:
            condition.notify_all()
    client._outbox_worker_thread.join(2)
    client._screenshot_worker_thread.join(2)
    assert not client._outbox_worker_thread.is_alive()


def test_finite_attempts_explicit_recovery_preserves_occurrence_and_order(shim_client):
    client = shim_client
    game = GameState()
    sent = []
    recovered = threading.Event()

    def post(path, data, timeout=2):
        if path == "/transport":
            return game.transport_status(data)
        sent.append(dict(data))
        if data.get("nonce") == "receipt" and not recovered.is_set():
            return {"_vnf_delivery_server_error": True}
        return {"seq": len(sent)}

    client._post = post
    client._queue_post("/event", {"type": "command_result", "nonce": "receipt"})
    client._queue_post("/event", {"type": "narration", "text": "later"})
    eventually(lambda: game.transport_status().get("state") == "suspended")
    time.sleep(.04)
    assert len(sent) == 4
    assert client.has_pending_critical_events()
    suspended = game.transport_status()
    assert game.retry_transport("old-suspension")["error"] == "transport_suspension_changed"
    recovered.set()
    assert game.retry_transport(suspended["suspension_id"])["accepted"]
    eventually(lambda: len(sent) == 6)
    assert all(row == sent[0] for row in sent[:5])
    assert sent[-1]["text"] == "later"
    eventually(lambda: not client.has_pending_critical_events())
    assert game.transport_status()["state"] == "healthy"


def test_each_retry_budget_has_a_new_suspension_identity(shim_client):
    game = GameState()
    sent = []
    def post(path, data, timeout=2):
        if path == "/transport":
            return game.transport_status(data)
        sent.append(data)
        return {"_vnf_delivery_server_error": True}
    shim_client._post = post
    shim_client._queue_post("/event", {"type": "command_result", "nonce": "once"})
    eventually(lambda: game.transport_status().get("state") == "suspended")
    first = game.transport_status()["suspension_id"]
    game.retry_transport(first)
    eventually(lambda: game.transport_status().get("suspension_id") != first)
    assert len(sent) == 8
    time.sleep(.04)
    assert len(sent) == 8
    assert game.retry_transport(first)["error"] == "transport_suspension_changed"


def test_execution_receipt_is_not_coalesced_with_scheduling_receipt(shim_client):
    started, release = threading.Event(), threading.Event()
    sent = []
    def post(path, data, timeout=2):
        sent.append(dict(data))
        if len(sent) == 1:
            started.set()
            release.wait(1)
        return {"ok": True}
    shim_client._post = post
    for pending in (True, False):
        shim_client._queue_post("/event", {"type": "command_result", "command": "act",
            "nonce": "same-action", "success": pending, "execution_pending": pending})
        if pending:
            assert started.wait(1)
    release.set()
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert [e["execution_pending"] for e in sent] == [True, False]
    assert sent[0]["_source_seq"] != sent[1]["_source_seq"]


def test_permanent_rejection_does_not_release_barrier(shim_client):
    game = GameState()
    sent = []
    def post(path, data, timeout=2):
        if path == "/transport":
            return game.transport_status(data)
        sent.append(data)
        return {"_vnf_delivery_rejected": True, "status": 422}
    shim_client._post = post
    shim_client._queue_post("/event", {"type": "command_result", "nonce": "once"})
    eventually(lambda: game.transport_status().get("state") == "suspended")
    report = game.transport_status()
    assert report["retryable"] is False
    assert game.retry_transport(report["suspension_id"])["error"] == "transport_requires_restart"
    # The original, then one minimal substitute; only
    # the substitute's rejection suspends delivery.
    assert len(sent) == 2 and sent[1]["reason"] == "receipt_rejected"
    assert shim_client.has_pending_critical_events()


def test_recovery_routes_are_authenticated_and_do_not_queue_actions(strict_bridge):
    fx = strict_bridge
    slot = _assign_slot(fx, token=SLOT_TOKEN)
    path = "/" + str(slot)
    report = {"state": "suspended", "suspension_id": "one", "retryable": True}
    for route in ("/transport", "/transport/retry"):
        assert fx.post(path + route, report, token=None)[0] == 403
    assert fx.get(path + "/transport", token=None)[0] == 403
    assert fx.post(path + "/transport", report)[0] == 200
    status, result, _ = fx.post(path + "/command", {"name": "advance"}, token=SLOT_TOKEN)
    assert status == 409
    assert result["reason"] == "shim_transport_suspended"
    assert fx.post(path + "/transport/retry", {"suspension_id": "one"}, token=SLOT_TOKEN)[0] == 200
    assert not fx.manager.get(slot).pending_commands
    assert fx.get(path + "/state", token=SLOT_TOKEN)[1]["transport"]["retry_requested"]


def test_http_recovery_refuses_permanent_suspension_without_queuing_actions(strict_bridge):
    fx = strict_bridge
    slot = _assign_slot(fx, token=SLOT_TOKEN)
    path = '/' + str(slot)
    report = dict(state='suspended', suspension_id='permanent', retryable=False)
    assert fx.post(path + '/transport', report)[0] == 200
    status, result, _ = fx.post(path + '/transport/retry',
                               {'suspension_id': 'permanent'}, token=SLOT_TOKEN)
    assert status == 409 and result['error'] == 'transport_requires_restart'
    assert result['error_reason'] == 'transport_recovery_refused'
    state = fx.get(path + '/transport', token=SLOT_TOKEN)[1]
    assert state['state'] == 'suspended' and not state.get('retry_requested')
    assert not fx.manager.get(slot).pending_commands


def test_request_timeout_keeps_one_original_occurrence(shim_client):
    sent = []
    started, release = threading.Event(), threading.Event()
    def post(path, data, timeout=2):
        sent.append(dict(data))
        started.set()
        release.wait(1)
        return {"ok": True}
    shim_client._post = post
    result = shim_client._queue_post("/request", {"type": "input_request", "id": "name"}, timeout=.01, wait=True)
    assert started.is_set()
    assert result[0] is shim_client.POST_ACCEPTANCE_UNKNOWN
    release.set()
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert len(sent) == 1


def test_engine_lifecycle_notices_never_wait_behind_outage_and_deliver_in_order(shim_client):
    client = shim_client
    started, release = threading.Event(), threading.Event()
    delivered = []
    def post(path, data, timeout=2):
        if data.get('text') == 'before':
            started.set()
            assert release.wait(5)
        delivered.append((path, dict(data)))
        return {'ok': True}
    client._post = post
    client.push_event({'type': 'narration', 'text': 'before'})
    assert started.wait(1)
    try:
        begin = time.monotonic()
        client.push_event_sync({'type': 'rollback', 'steps': 1})
        client.push_event_sync({'type': 'command_result', 'command': 'load',
                                'nonce': 'load', 'success': True})
        client.reset_bridge(cause_nonce='start')
        client.push_event_sync({'type': 'command_result', 'command': 'start',
                                'nonce': 'start', 'success': True})
        assert client.push_request('choice_request', req_id='after', choices=['Continue']) == 'after'
        client.push_event({'type': 'left_to_title'})
        assert time.monotonic() - begin < .5
        assert delivered == []
    finally:
        release.set()
    eventually(lambda: len(delivered) == 7)
    assert [data.get('type', path) for path, data in delivered] == [
        'narration', 'rollback', 'command_result', '/reset',
        'command_result', 'choice_request', 'left_to_title']
    assert [data['_source_seq'] for _, data in delivered] == list(range(1, 8))
    eventually(lambda: not client.has_pending_critical_events())


def test_background_barrier_still_waits_for_delivery(shim_client):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    def post(path, data, timeout=2):
        started.set()
        assert release.wait(3)
        return {'ok': True}
    shim_client._post = post
    def background():
        shim_client.push_event_sync({'type': 'command_result', 'command': 'save',
                                     'nonce': 'background', 'success': True})
        finished.set()
    thread = threading.Thread(target=background)
    thread.start()
    try:
        assert started.wait(1)
        assert not finished.is_set()
    finally:
        release.set()
        thread.join(2)
    assert finished.is_set()


def test_request_failure_retries_same_payload_then_can_be_cancelled(shim_client):
    game, sent = GameState(), []
    def post(path, data, timeout=2):
        if path == "/transport":
            return game.transport_status(data)
        sent.append(dict(data))
        return {"_vnf_delivery_server_error": True} if data.get("id") == "old" else {"ok": True}
    shim_client._post = post
    shim_client.push_request("choice_request", req_id="old", choices=["Old"])
    eventually(lambda: game.transport_status()["state"] == "suspended")
    assert len(sent) == 4 and all(row == sent[0] for row in sent)
    shim_client.cancel_request_retry("old")
    shim_client.push_request("choice_request", req_id="new", choices=["New"])
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert len(sent) == 5 and sent[-1]["id"] == "new"
    assert game.transport_status()["state"] == "healthy"


def test_cancelled_queued_request_never_publishes(shim_client):
    started, release = threading.Event(), threading.Event()
    sent = []
    def post(path, data, timeout=2):
        sent.append(dict(data))
        if data.get("type") == "narration":
            started.set()
            release.wait(1)
        return {"ok": True}
    shim_client._post = post
    shim_client._queue_post("/event", {"type": "narration"})
    assert started.wait(1)
    shim_client._queue_post("/request", {"type": "choice_request", "id": "old"})
    shim_client.cancel_request_retry("old")
    release.set()
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert all(row.get("id") != "old" for row in sent)
    shim_client.cancel_request_retry("already-closed")
    assert not shim_client._critical_event_items


def test_request_enrichment_does_not_replace_inflight_payload(shim_client):
    started, release = threading.Event(), threading.Event()
    sent = []
    def post(path, data, timeout=2):
        sent.append(dict(data))
        if len(sent) == 1:
            started.set()
            release.wait(1)
        return {"ok": True}
    shim_client._post = post
    shim_client._queue_post("/request", {"type": "choice_request", "id": "one", "choices": ["A"]})
    assert started.wait(1)
    shim_client._queue_post("/request", {"type": "choice_request", "id": "one", "choices": ["A", "B"]})
    release.set()
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert [row["choices"] for row in sent] == [["A"], ["A", "B"]]
    assert sent[0]["_source_seq"] < sent[1]["_source_seq"]


def test_lost_http_receipt_responses_recover_without_duplicate_bridge_events(shim_client, provisioned_bridge):
    from vnflight.client import BridgeClient
    from vnflight.handlers import HandlerContext, handle_tool
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    shim_client._source_id = fx.clients[slot].fixture_shim_instance
    game = fx.manager.get(slot)
    shim_client.DELIVERY_HEALTH_RETRY_SECONDS = .01
    shim_client.DELIVERY_HEALTH_DEGRADED_SECONDS = .03
    drop_response = threading.Event()
    drop_response.set()
    def post(path, data, timeout=2):
        code, response, _ = fx.post("/" + str(slot) + path, data)
        assert code == 200, response
        if path == "/event" and data.get("nonce") == "executed-once" and drop_response.is_set():
            return None  # the bridge committed, but the shim never saw the reply
        return response
    shim_client._post = post
    shim_client._queue_post("/event", {"type": "command_result", "command": "save",
                                      "nonce": "executed-once", "success": True})
    shim_client._queue_post("/event", {"type": "narration", "text": "Successor story"})
    eventually(lambda: game.transport_status()["state"] == "degraded")
    assert sum(e.get("nonce") == "executed-once" for e in game.transcript) == 1
    assert not any(e.get("text") == "Successor story" for e in game.transcript)
    client = BridgeClient("http://127.0.0.1:" + str(fx.port), credential=fx.clients[slot].credential)
    drop_response.clear()
    eventually(lambda: any(e.get("text") == "Successor story" for e in game.transcript))
    assert sum(e.get("nonce") == "executed-once" for e in game.transcript) == 1
    assert game.transport_status()["state"] == "healthy"
    assert not game.pending_commands


def receipt_environment(client):
    ns = client.push_event.__globals__
    exec_shim_nodes(shim_nodes('_vnf_remember_command_result', '_vnf_publish_command_result',
                               '_vnf_publish_back_result', '_vnf_finish_quit'), ns)
    ns['_vnf_client'] = client
    ns['_vnf_runtime'].timeline_serial = 12
    return ns, ns['_vnf_command_result_cache']


def test_duplicate_in_flight_pending_cannot_downgrade_cached_terminal(shim_client):
    ns, cache = receipt_environment(shim_client)
    started, release = threading.Event(), threading.Event()

    def post(path, data, timeout=2):
        if path != '/event':
            return {'ok': True}
        started.set()
        release.wait(5)
        return {'ok': True}

    shim_client._post = post
    pending = dict(type='command_result', command='act', nonce='one', execution_pending=True)
    try:
        shim_client.push_event(pending)
        assert started.wait(5)
        shim_client.push_event(dict(pending, execution_pending=False, success=True))
        assert cache['one']['success']
        shim_client.push_event(pending)
        assert cache['one']['execution_pending'] is False
    finally:
        release.set()


def test_retrying_receipt_only_advances_cache_after_outbox_admission(shim_client):
    ns, cache = receipt_environment(shim_client)
    shim_client._post = lambda *a, **kw: {'ok': True}
    receipt = dict(type='command_result', command='act', nonce='one', execution_pending=False,
                   success=False, observation_unconfirmed=True, click_executed=True)
    ns['_vnf_remember_command_result']('one', dict(receipt, execution_pending=True))

    def publish():
        return ns['_vnf_publish_command_result']('one', receipt,
            lambda event: shim_client.push_event(event, return_item=True), retried=True)

    shim_client._critical_event_limit = 0
    assert publish() is None
    assert cache['one']['execution_pending'] is True
    shim_client._critical_event_limit = 8
    assert publish() is not None
    assert cache['one']['execution_pending'] is False


def test_retried_back_uses_event_pipeline_after_enablement(shim_client):
    ns, cache = receipt_environment(shim_client)
    runtime = ns['_vnf_runtime']
    state = dict(phase='executed', instance_id='game', reset_generation=0,
                 action=object(), nonce='back-1')
    runtime._vnf_back_pending = state
    sent = []
    delivered = threading.Event()

    def post(path, data, timeout=2):
        if path == '/event':
            sent.append(data)
            delivered.set()
        return {'ok': True}

    shim_client._post = post
    shim_client._cfg.enabled = False
    ns['_vnf_publish_back_result'](False, 'cancelled')
    assert runtime._vnf_back_pending is state and not cache
    shim_client._cfg.enabled = True
    ns['_vnf_publish_back_result'](False, 'cancelled')
    assert runtime._vnf_back_pending is None
    assert delivered.wait(5), sent
    assert sent[0]['timeline_serial'] == 12 and sent[0]['nonce'] == 'back-1'
    assert cache['back-1']['reason'] == 'back_not_completed'


def test_quit_cancellation_is_cached_even_when_delivery_is_lost(shim_client):
    ns, cache = receipt_environment(shim_client)
    shim_client._queue_post = lambda *a, **kw: None
    ns['_vnf_runtime'].quit_nonce = 'q'
    shim_client.push_event_sync(dict(type='command_result', command='quit',
        nonce='q', success=True, execution_pending=True, reason='quit_requested'))
    assert cache['q']['execution_pending']
    ns['_vnf_finish_quit'](False, 'quit_cancelled')
    assert cache['q']['reason'] == 'quit_cancelled' and not cache['q']['execution_pending']
