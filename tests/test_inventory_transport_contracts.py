"""Adapter metadata and permanent receipt failures retain an honest surface."""
import time

import pytest

from screen_snapshot_helpers import snapshot_pipeline
from test_shim_static import load_shim_functions
from test_transport_recovery import shim_client, eventually
from vnflight.bridge import GameState
from vnflight.shim_schema import shim_payload_error, transport_health


@pytest.mark.parametrize("field", ["annotation", "original_label", "_category", "category"])
def test_adapter_metadata_is_text_on_every_published_surface(tmp_path, monkeypatch, field):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    def annotate(rows, context):
        for row in rows:
            row[field] = 123
        return rows
    f.ns["_vnf_action_transforms"].append((50, annotate))
    ns = load_shim_functions("_vnf_register_button_category", namespace=f.ns)
    # Public registration requires names; only the transformed row metadata
    # above is deliberately non-text in this serialization test.
    assert ns["_vnf_register_button_category"]("123", "456", compact="false") is True
    f.scrape("owned", button=True)
    packets = [row for row in f.wire if row.get("type") in {"game_state", "screen_content"}]
    assert {row["type"] for row in packets} == {"game_state", "screen_content"}
    for packet in packets:
        assert shim_payload_error(packet) is None, packet
        assert packet["button_categories"]["123"] == {"header": "456", "compact": False}
    assert f.reader.state()["game_state"]["interactions"]


@pytest.mark.parametrize("collapse", ["closed", "never"])
def test_section_collapse_default_travels_with_its_category(tmp_path, monkeypatch, collapse):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    def categorize(rows, context):
        for row in rows:
            row["_category"] = "owned_list"
        return rows
    f.ns["_vnf_action_transforms"].append((50, categorize))
    ns = load_shim_functions("_vnf_register_button_category", namespace=f.ns)
    assert ns["_vnf_register_button_category"]("owned_list", "OWNED", collapse=collapse) is True
    assert ns["_vnf_register_button_category"]("plain", "PLAIN") is True
    f.scrape("owned", button=True)
    packets = [row for row in f.wire if row.get("type") in {"game_state", "screen_content"}]
    assert packets
    for packet in packets:
        assert shim_payload_error(packet) is None, packet
        assert packet["button_categories"]["owned_list"] == {
            "header": "OWNED", "compact": False, "collapse": collapse}
        # The default is not spelled out: existing payloads are unchanged.
        assert packet["button_categories"]["plain"] == {"header": "PLAIN", "compact": False}


def test_section_collapse_payload_rejects_unknown_values():
    assert shim_payload_error({"type": "game_state", "button_categories": {
        "owned": {"header": "OWNED", "compact": False, "collapse": "folded"}}})
    assert shim_payload_error({"type": "game_state", "button_categories": {
        "owned": {"header": "OWNED", "compact": False, "collapse": "closed"}}}) is None


def test_content_rejected_frozen_receipt_cannot_claim_retry_will_repair_it(shim_client):
    state, sent = GameState(), []
    def post(path, payload, timeout=2):
        if path == "/transport":
            return state.transport_status(payload)
        sent.append(dict(payload))
        return dict(_vnf_delivery_rejected=True, status=400,
                    reason="invalid_payload", repairable=True)
    shim_client._post = post
    shim_client._queue_post("/event", dict(type="command_result", nonce="once", success=True))
    eventually(lambda: state.transport_status()["state"] == "suspended")
    report = state.transport_status()
    assert not report["retryable"]
    assert transport_health(report)["recovery"] == "restart"
    assert not state.retry_transport(report["suspension_id"]).get("accepted")
    # One minimal substitute is tried first; only its
    # rejection suspends delivery.
    assert len(sent) == 2 and sent[1]["reason"] == "receipt_rejected"
    assert shim_client.has_pending_critical_events()


def test_a_rejected_receipt_is_replaced_by_an_unknown_outcome_and_delivery_continues(shim_client):
    # A malformed receipt (often an adapter's) used to park
    # every later receipt and command forever. The substitute claims neither
    # success nor failure and keeps the occurrence's position.
    state, sent = GameState(), []
    def post(path, payload, timeout=2):
        if path == "/transport":
            return state.transport_status(payload)
        sent.append(dict(payload))
        if payload.get("reason") == "receipt_rejected":
            return {"status": "ok"}
        return dict(_vnf_delivery_rejected=True, status=400, reason="invalid_payload")
    shim_client._post = post
    shim_client._queue_post("/event", dict(type="command_result", command="act", nonce="once",
                                           success=True, bogus=object()))
    eventually(lambda: len(sent) == 2 and not shim_client.has_pending_critical_events())
    substitute = sent[1]
    assert substitute["nonce"] == "once" and substitute["command"] == "act"
    assert substitute["success"] is False and substitute["outcome_unconfirmed"] is True
    assert substitute["mutation_may_have_applied"] is True and substitute["retry_safe"] is False
    assert substitute["_source_seq"] == sent[0]["_source_seq"]
    assert shim_payload_error(substitute) is None
    assert state.transport_status()["state"] != "suspended"


def test_real_worker_failure_health_shape_is_accepted(shim_client):
    shim_client._outbox_worker_error = "ordered_worker_error"
    shim_client._delivery_head = dict(data=dict(type="command_result", _source_seq=1),
        last_result="worker_error", last_reason="ordered_worker_error",
        retry_started=time.monotonic() - 60)
    report = shim_client._delivery_health_report()
    assert report["last_result"] == "worker_error"
    state = GameState().transport_status(report)
    assert state["state"] == "degraded"
    assert state["reason"] == "ordered_worker_error"


def test_a_substituted_receipt_is_what_a_same_nonce_replay_returns(shim_client):
    # After the substitute replaced a rejected receipt, the nonce cache once
    # still replayed the malformed original.
    import threading
    import types
    ns = shim_client._prepare_event.__func__.__globals__
    ns['_vnf_command_result_cache'] = {}
    ns['_vnf_command_result_order'] = []
    ns['_vnf_runtime'].command_result_lock = threading.RLock()
    remember = load_shim_functions('_vnf_remember_command_result', namespace=ns)['_vnf_remember_command_result']
    ns['_vnf_remember_command_result'] = types.FunctionType(remember.__code__, ns)
    sent = []
    def post(path, data, timeout=2):
        if path == '/transport':
            return {'ok': True}
        sent.append(dict(data))
        if shim_payload_error(data) is None:
            return {'ok': True}
        return dict(_vnf_delivery_rejected=True, status=400, reason='invalid_payload')
    shim_client._post = post
    shim_client.push_event(dict(type='command_result', command='save', nonce='substitute-save',
                                success=True, execution_pending=False, stats=[]))
    eventually(lambda: len(sent) == 2 and not shim_client.has_pending_critical_events())
    cached = ns['_vnf_command_result_cache']['substitute-save']
    assert cached.get('reason') == 'receipt_rejected' and cached.get('outcome_unconfirmed') is True


def test_a_substitute_for_an_older_receipt_never_overwrites_a_newer_final_one(shim_client):
    # A rejected scheduled receipt's substitute once replaced the newer final
    # success that had been cached while it was in flight.
    import threading
    import types
    ns = shim_client._prepare_event.__func__.__globals__
    ns['_vnf_command_result_cache'] = {}
    ns['_vnf_command_result_order'] = []
    ns['_vnf_runtime'].command_result_lock = threading.RLock()
    remember = load_shim_functions('_vnf_remember_command_result', namespace=ns)['_vnf_remember_command_result']
    ns['_vnf_remember_command_result'] = types.FunctionType(remember.__code__, ns)
    started, release = threading.Event(), threading.Event()
    sent = []
    def post(path, data, timeout=2):
        if path == '/transport':
            return {'ok': True}
        sent.append(dict(data))
        if data.get('execution_pending'):
            started.set()
            assert release.wait(3)
        if shim_payload_error(data) is not None:
            return dict(_vnf_delivery_rejected=True, status=400, reason='invalid_payload')
        return {'ok': True}
    shim_client._post = post
    shim_client.push_event(dict(type='command_result', command='act', nonce='race',
                                success=True, execution_pending=True, stats=[]))
    try:
        assert started.wait(2)
        shim_client.push_event(dict(type='command_result', command='act', nonce='race',
                                    success=True, execution_pending=False))
    finally:
        release.set()
    eventually(lambda: len(sent) == 3 and not shim_client.has_pending_critical_events())
    cached = ns['_vnf_command_result_cache']['race']
    assert sent[-1]['success'] is True and sent[-1]['execution_pending'] is False
    assert cached['success'] is True and cached['execution_pending'] is False


def test_a_substitute_compares_and_replaces_the_cached_receipt_atomically(shim_client):
    # A final receipt cached between the substitute's comparison and its
    # write was once overwritten; both run under one lock.
    # The publisher runs on its own thread, as in the shim.
    import threading
    import types
    ns = shim_client._prepare_event.__func__.__globals__
    read_old, continue_worker = threading.Event(), threading.Event()
    main_thread = threading.current_thread()

    class PausedRead(dict):
        armed = True
        def get(self, key, default=None):
            value = super().get(key, default)
            if self.armed and key == 'atomic' and threading.current_thread() is not main_thread:
                self.armed = False
                read_old.set()
                # Place a normal context switch just after the worker's read.
                assert continue_worker.wait(3)
            return value

    ns['_vnf_command_result_cache'] = PausedRead()
    ns['_vnf_command_result_order'] = []
    ns['_vnf_runtime'].command_result_lock = threading.RLock()
    fn = load_shim_functions('_vnf_remember_command_result', namespace=ns)['_vnf_remember_command_result']
    ns['_vnf_remember_command_result'] = types.FunctionType(fn.__code__, ns)
    sent = []
    def post(path, data, timeout=2):
        if path == '/transport':
            return {'ok': True}
        sent.append(dict(data))
        if shim_payload_error(data) is not None:
            return dict(_vnf_delivery_rejected=True, status=400, reason='invalid_payload')
        return {'ok': True}
    shim_client._post = post
    shim_client.push_event(dict(type='command_result', command='act', nonce='atomic',
                               success=True, execution_pending=True, stats=[]))
    try:
        assert read_old.wait(2)
        lock = ns['_vnf_runtime'].command_result_lock
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        assert not acquired, 'worker must hold cache lock while comparing'
        entered, finished = threading.Event(), threading.Event()
        def publish_final():
            entered.set()
            shim_client.push_event(dict(type='command_result', command='act', nonce='atomic',
                                       success=True, execution_pending=False))
            finished.set()
        publisher = threading.Thread(target=publish_final)
        publisher.start()
        assert entered.wait(1)
        assert not finished.wait(.05), 'final publisher must wait for the replacement lock'
        continue_worker.set()
        publisher.join(3)
        assert not publisher.is_alive() and finished.is_set()
        assert ns['_vnf_command_result_cache']['atomic']['execution_pending'] is False
    finally:
        continue_worker.set()
    eventually(lambda: len(sent) == 3 and not shim_client.has_pending_critical_events())
    cached = ns['_vnf_command_result_cache']['atomic']
    assert sent[-1]['success'] is True
    assert cached.get('success') is True and cached.get('execution_pending') is False
