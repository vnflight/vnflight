"""A stalled diagnostic sink must not suppress HTTP retry responses."""
import json
import pytest
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
import threading
import time
from types import SimpleNamespace
from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight.client import BridgeClient


def shim_post(client, path, payload, timeout=3):
    request = Request(client._url(path), data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json', 'X-VNFlight-Shim-Token': client.fixture_shim_token,
                 'X-VNFlight-Shim-Protocol': str(SHIM_PROTOCOL_VERSION)})
    try:
        response = build_opener(ProxyHandler({})).open(request, timeout=timeout)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response)


def test_waiters_behind_durable_admission_release_http_workers(running_bridge):
    from concurrent.futures import ThreadPoolExecutor
    first = provision(running_bridge, 'held-admission')
    second = provision(running_bridge, 'unrelated')
    state = running_bridge.slots.get(first.credential.binding.slot_id)
    # This is the lock held by the fsync path. Each timed-out client must leave
    # a bounded server-side waiter, not an orphan worker until fsync completes.
    state._act_submit_lock.acquire(timeout=1)
    pool = ThreadPoolExecutor(max_workers=8)
    futures = []
    try:
        for i in range(8):
            futures.append(pool.submit(first._request, 'POST', first._url('/command'),
                dict(name='act', args={'index': 1}, nonce='blocked-' + str(i)), timeout=3))
        replies = [future.result(timeout=4) for future in futures]
        assert all(code == 503 and body.get('error_class') == 'retry'
                   for code, body in replies), replies
        assert second._get('/status', timeout=1)[0] == 200
        assert not state._act_transactions
    finally:
        state._act_submit_lock.release()
        pool.shutdown(wait=True)


def test_retirement_timeout_releases_writer_preference_and_schedules_retry(running_bridge):
    client = provision(running_bridge, 'bounded-free')
    slot_id = client.credential.binding.slot_id
    state = running_bridge.slots.get(slot_id)
    gate = running_bridge.slots.authority.operation_lock(slot_id)
    assert gate.acquire(shared=True, timeout=1)
    state.status, state.end_reason = 'ended', 'quit'
    results = []
    worker = threading.Thread(target=lambda: results.append(running_bridge.slots.free_with_status(slot_id)))
    try:
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        assert results == [(False, 'reservation_busy')]
        assert slot_id in running_bridge.slots._terminal_free_retries
        assert gate.acquire(shared=True, timeout=.1)
        gate.release(shared=True)
        # Recovery is in-memory; it must not queue for exclusive retirement.
        state.transport_status(dict(state='suspended', suspension_id='test', retryable=True))
        code, result = client._post('/transport/retry', dict(suspension_id='test'), timeout=.5)
        assert code == 200 and result['accepted']
    finally:
        gate.release(shared=True)
        worker.join(3)


def test_old_transport_report_cannot_overwrite_new_incarnation(running_bridge, monkeypatch):
    client = provision(running_bridge, 'health-race')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    held, release = threading.Event(), threading.Event()
    original = state.transport_status
    def delayed(report=None, **kwargs):
        if report is not None:
            held.set()
            assert release.wait(4)
        return original(report, **kwargs)
    monkeypatch.setattr(state, 'transport_status', delayed)
    results = []
    worker = threading.Thread(target=lambda: results.append(shim_post(client, '/transport', dict(
        _shim_instance=client.fixture_shim_instance, state='suspended', suspension_id='obsolete'), timeout=4)))
    try:
        worker.start()
        assert held.wait(1)
        with state._lock:
            state._shim_transport.claim('replacement', client.fixture_shim_instance)
            state.transport = dict(state='healthy')
        release.set()
        worker.join(3)
        assert results[0][0] == 200
        assert results[0][1]['reason'] == 'retired_shim_instance'
        assert original()['state'] == 'healthy'
    finally:
        release.set()
        worker.join(5)


def test_retirement_failure_cannot_replace_acknowledged_event(running_bridge, monkeypatch):
    client = provision(running_bridge, 'free-error')
    slot_id = client.credential.binding.slot_id
    entered, release = threading.Event(), threading.Event()
    def broken(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        raise OSError('held journal')
    monkeypatch.setattr(running_bridge.slots, 'free_with_status', broken)
    try:
        code, result = shim_post(client, '/event', dict(type='process_exiting', reason='quit',
            _shim_instance=client.fixture_shim_instance, _source_lane='story', _source_seq=1), timeout=1)
        assert code == 200 and 'seq' in result
        assert entered.wait(1)
    finally:
        release.set()
    deadline = time.monotonic() + 2
    while slot_id not in running_bridge.slots._terminal_free_retries and time.monotonic() < deadline:
        time.sleep(.01)
    assert slot_id in running_bridge.slots._terminal_free_retries


def test_late_durability_contention_does_not_claim_nonacceptance(running_bridge, monkeypatch):
    from vnflight.reservations import Busy
    client = provision(running_bridge, 'uncertain-busy')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    def contend(command):
        raise Busy()  # A durability lane, not the admission mutex.
    monkeypatch.setattr(state, 'submit_command_with_ack', contend)
    code, body = client._request('POST', client._url('/command'),
        dict(name='act', args={'index': 1}, nonce='same'), timeout=2)
    assert code == 503 and body['error_class'] == 'retry'
    assert body['outcome'] == 'unconfirmed'
    assert not client._reservation_busy(code, body)


def test_disk_lanes_cannot_acquire_an_infinite_wait():
    from vnflight.bridge import GameState, BridgeHandler
    from vnflight.reservations import BoundedLock, _OperationGate, ReservationAuthority
    state = GameState()
    for name in ('_act_submit_lock', '_transaction_ack_lock', '_transaction_snapshot_lock',
                 '_transaction_log_lock', '_event_ingest_lock', '_log_write_lock'):
        assert isinstance(getattr(state, name), BoundedLock)
    for lock in (BoundedLock(), _OperationGate()):
        for timeout in (-1, None, float('inf')):
            with pytest.raises(ValueError):
                lock.acquire(timeout=timeout)
    assert {('GET', route) for route in ReservationAuthority.SLOT_READS} <= BridgeHandler.ROUTES.keys()
    assert {('POST', route) for route in ReservationAuthority.SLOT_WRITES} <= BridgeHandler.ROUTES.keys()
    assert {('POST', route) for route in ReservationAuthority.SLOT_BODY_READS} <= BridgeHandler.ROUTES.keys()


def test_stdout_stall_leaves_http_responsive_and_log_queue_bounded(running_bridge, monkeypatch):
    from vnflight import diagnostics
    client=provision(running_bridge, 'stdout')
    entered, release=threading.Event(), threading.Event()
    messages=[]
    def stalled_print(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        messages.append(args)
    monkeypatch.setattr(diagnostics, 'write_line', stalled_print)
    running_bridge.verbose=True
    try:
        assert client._get('/status', timeout=1)[0]==200
        assert entered.wait(1)
        for i in range(2000): running_bridge.log(str(i))
        assert running_bridge._access_log.qsize()<=1024
        assert running_bridge._access_log_dropped>0
        assert client._get('/status', timeout=1)[0]==200
        assert client._get('/state', timeout=1)[0]==200
    finally:
        release.set()
        running_bridge.verbose=False


def test_diagnostic_shutdown_accounts_for_held_and_dropped_lines(monkeypatch):
    from vnflight import diagnostics
    entered, release = threading.Event(), threading.Event()
    written = []
    write_line = diagnostics.write_line
    def held(message):
        # A previous HTTP access log may still be draining.
        if threading.current_thread() is not logger.thread:
            return write_line(message)
        entered.set()
        assert release.wait(5)
        written.append(message)
    logger = diagnostics.DiagnosticLog(capacity=2)
    monkeypatch.setattr(diagnostics, 'write_line', held)
    try:
        logger.log('held')
        assert entered.wait(1)
        for value in ('one', 'two', 'dropped'):
            logger.log(value)
        assert logger.close(timeout=.01) == dict(pending=3, dropped=1)
    finally:
        release.set()
        logger.close()
    assert written == ['held', 'one', 'two']


def test_bridge_has_no_synchronous_print_calls():
    import ast
    from pathlib import Path
    for _bfn in ('bridge.py', 'slot_manager.py', 'bridge_http.py'):
        tree = ast.parse((Path(__file__).parents[1] / 'src/vnflight' / _bfn).read_text(encoding='utf-8'))
        assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                       and n.func.id == 'print' for n in ast.walk(tree))


@pytest.mark.parametrize('sink', ['_flush_log','_persist_transaction_event'])
def test_journal_path_stall_returns_retry_and_replay_does_not_duplicate(running_bridge, monkeypatch, sink):
    client=provision(running_bridge, 'journal')
    state=running_bridge.slots.get(client.credential.binding.slot_id)
    entered, release=threading.Event(), threading.Event()
    state.submit_command_with_ack(dict(name="act", args={"index":1}, nonce="stall-act", reset_generation=0))
    state.consume_command()
    state.push_event(dict(type='command_result', command='act', nonce='stall-act',
                          success=True, execution_pending=False))
    from vnflight.jsonl_store import JsonlStore
    sink_returned = threading.Event()
    def stall():
        entered.set()
        try:
            assert release.wait(20)
        finally:
            sink_returned.set()
    if sink == '_flush_log':
        stream = state._log_file
        class SlowLog:
            def __getattr__(self, name):
                return getattr(stream, name)
            def flush(self):
                stall()
                return stream.flush()
        state._log_file = SlowLog()
    else:
        sync = JsonlStore.sync
        def stalled_sync(stream):
            if str(stream.name) == state._transaction_log_path:
                stall()
            return sync(stream)
        monkeypatch.setattr(JsonlStore, 'sync', stalled_sync)
    body=dict(type='dialogue', who='Fixture', what='exactly once',
        _shim_instance=client.fixture_shim_instance, _source_lane='story', _source_seq=1)
    def exchange(path, payload, timeout):
        request=Request(client._url(path), data=None if payload is None else json.dumps(payload).encode(),
            headers={'Content-Type':'application/json', 'X-VNFlight-Shim-Token':client.fixture_shim_token,
                     'X-VNFlight-Shim-Protocol':str(SHIM_PROTOCOL_VERSION)})
        try: response=build_opener(ProxyHandler({})).open(request,timeout=timeout)
        except HTTPError as exc: response=exc
        with response: return response.status,json.load(response)
    def post(timeout):
        return exchange('/event', body, timeout)
    result=[]
    worker=threading.Thread(target=lambda:result.append(post(8)))
    worker.start()
    other=BridgeClient(client.bridge_url, credential=client.credential)
    try:
        assert entered.wait(2)
        code,retry=post(5)
        assert code==503 and retry['error_class']=='retry'
        # The retry must arrive while the disk write is still blocked.
        assert not sink_returned.is_set()
        assert other._get('/status',timeout=1)[0]==200
        # Durable delivery may wait, but it must not own the command channel.
        assert exchange('/command', None, 1)[0] == 200
        assert other._post('/command', dict(name='get_stats', args={}, nonce='during-stall'), timeout=1)[0] == 200
        assert exchange('/command', None, 1)[1]['command']['nonce'] == 'during-stall'
        report = dict(_shim_instance=client.fixture_shim_instance,
                      state='healthy', report_seq=1)
        assert exchange('/transport', report, 1)[0] == 200
        # Keep the sink blocked until the original request returns its retry.
        # Releasing it first can legitimately complete that request with 200.
        worker.join(timeout=2)
        assert not worker.is_alive() and result[0][0] == 503
        assert result[0][1]['error_class'] == 'retry'
    finally:
        release.set(); worker.join(timeout=10)
    state._durability.barrier(5)
    code,replay=post(2)
    assert code==200 and replay['reason']=='duplicate_shim_position'
    assert len([e for e in state.transcript if e.get('what')=='exactly once'])==1
