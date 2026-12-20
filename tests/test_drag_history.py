"""A durable, bounded-memory nonce index must fail closed without replay."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from vnflight.drag_history import DragHistory, DragHistoryError
from test_drag_client import wire
from vnflight import cli
from vnflight.lib import ClientState
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialError


def test_unprovisioned_history_is_thread_independent_and_cannot_authorize_drag():
    history = DragHistory(None)
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(history.get, ['one', 'two'])) == [None, None]
    with pytest.raises(CredentialError, match='provisioned slot'):
        history.claim('one', {'args': {}})


def test_ordinary_act_never_opens_the_drag_ledger(monkeypatch):
    client, _, posts = wire(monkeypatch)
    monkeypatch.setattr(client._drag_commands, 'get', lambda *a: pytest.fail('Unrelated drag lookup'))
    result = client.act_transaction('Continue', action_nonce='ordinary')
    assert result.get('transaction_state') == 'accepted', result
    assert len(posts) == 1


def test_history_is_indexed_not_loaded_and_survives_process_exit(tmp_path):
    path = tmp_path/'drag.sqlite3'
    # tracemalloc is process-wide: bridge/background threads left by unrelated
    # tests must not count against the ledger's bounded-memory contract.
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'))
    bounded = '''import sys,tracemalloc
from pathlib import Path
from vnflight.drag_history import DragHistory
history = DragHistory(Path(sys.argv[1]))
tracemalloc.start()
peak = 0
try:
    for number in range(1000):
        assert history.claim(str(number), {'args': {'id': 'source', 'target_id': str(number)}})
        if number % 100 == 99:
            # Python 3.13 can resize its global string-intern table in pathlib.
            # Count live ledger/JSON/SQLite allocations, not that interpreter table.
            snapshot = tracemalloc.take_snapshot().filter_traces([
                tracemalloc.Filter(False, '*/pathlib/*')])
            peak = max(peak, sum(trace.size for trace in snapshot.traces))
            del snapshot
            with open(sys.argv[2], 'ab') as progress:
                progress.write(b'.')
finally:
    tracemalloc.stop()
assert peak < 512 * 1024, peak
'''
    # Keep all 1,000 durable claims in one process. A busy CI disk can take
    # more than a minute overall, so bound stalls between progress reports.
    progress = tmp_path / 'progress'
    progress.touch()
    with subprocess.Popen([sys.executable, '-c', bounded, str(path), str(progress)], env=env) as child:
        previous = 0
        while True:
            try:
                code = child.wait(timeout=60)
                assert code == 0
                break
            except subprocess.TimeoutExpired:
                current = progress.stat().st_size
                if current == previous:
                    child.kill()
                    raise
                previous = current
    with sqlite3.connect(path) as db:
        plan = db.execute('EXPLAIN QUERY PLAN SELECT payload FROM drag_nonces WHERE nonce=?', ('0',)).fetchall()
        assert 'PRIMARY KEY' in str(plan)
    code = ('import os,sys; from vnflight.drag_history import DragHistory; '
            'assert DragHistory(sys.argv[1]).claim("crashed", {"args":{"id":"gem"}}); os._exit(0)')
    subprocess.run([sys.executable, '-c', code, str(path)], env=env, check=True)
    reopened = DragHistory(path)
    assert reopened.get('0')['args']['target_id'] == '0'
    assert reopened.get('crashed') == {'args': {'id': 'gem'}}
    assert not reopened.claim('crashed', {'args': {'id': 'replacement'}})
    assert reopened.get('crashed')['args']['id'] == 'gem'


def test_concurrent_claim_has_one_owner(tmp_path):
    path = tmp_path/'drag.sqlite3'
    barrier = threading.Barrier(2)
    def claim(_):
        barrier.wait(timeout=5)
        return DragHistory(path).claim('same', {'args': {'id':'source'}})
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, range(2))) == [False, True]


@pytest.mark.parametrize('fault', ['corrupt', 'blocked_directory'])
def test_storage_failure_never_submits(monkeypatch, tmp_path, fault):
    client, _, posts = wire(monkeypatch)
    path = tmp_path/'drag.sqlite3'
    if fault == 'corrupt':
        path.write_bytes(b'not a database')
    else:
        parent = tmp_path/'blocked'
        parent.write_text('not a directory')
        path = parent/'drag.sqlite3'
    client._drag_commands = DragHistory(path)
    result = client.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='once')
    assert result['reason'] == 'drag_history_unavailable'
    assert result['retry_safe'] is False
    assert posts == []


def test_claim_race_never_posts_twice(monkeypatch, tmp_path):
    first, _, posts = wire(monkeypatch)
    path = tmp_path/'drag.sqlite3'
    first._drag_commands = DragHistory(path)
    real_claim = first._drag_commands.claim
    def claim_other_first(nonce, value):
        assert DragHistory(path).claim(nonce, value)
        return real_claim(nonce, value)
    monkeypatch.setattr(first._drag_commands, 'claim', claim_other_first)
    monkeypatch.setattr(first, 'action_transaction', lambda *a, **k: None)
    result = first.act_transaction('drag:gem', operation='drag', drag_target='drag:socket', action_nonce='same')
    assert result['reason'] == 'outcome_unconfirmed'
    assert posts == []


def test_invalid_record_is_not_a_missing_nonce(tmp_path):
    path = tmp_path/'drag.sqlite3'
    history = DragHistory(path)
    history.claim('once', {'args': {}})
    with sqlite3.connect(path) as db:
        db.execute('UPDATE drag_nonces SET payload=?', ('{"not_args":1}',))
    with pytest.raises(DragHistoryError):
        history.get('once')


def test_cli_refuses_unsupported_replay_index_without_altering_it(monkeypatch, tmp_path):
    client, _, _ = wire(monkeypatch)
    client._drag_commands = DragHistory(tmp_path/'drag.sqlite3')
    state = ClientState(str(tmp_path/'continuation'))
    key = client.bridge_url + client.slot_prefix
    value = {'args': {'id':'gem', 'target_id':'socket'}}
    state.set_continuation_metadata(key, {'drag_commands': {'old':value}})
    state.save()
    monkeypatch.setattr(cli, '_select_cli_session', lambda *a: client)
    with pytest.raises(cli.CredentialError, match="Unsupported drag history"):
        cli._make_session(SimpleNamespace(), state)
    assert client._drag_commands.get('old') is None
    assert ClientState(str(tmp_path/'continuation')).data[key]['drag_commands'] == {'old': value}


def test_reservation_scopes_are_isolated_and_do_not_contain_credentials(tmp_path):
    def credential(game):
        return Credential('slot', CredentialBinding('http://127.0.0.1:8385', 'bridge', game, 1), 'private-secret')
    client = BridgeClient(credential=credential('one'))
    client.session_runtime = SimpleNamespace(data_dir=tmp_path)
    first_path = client._drag_history_path()
    assert 'private-secret' not in str(first_path)
    assert client._drag_commands.claim('same', {'args':{'id':'one'}})
    client.bind_credential(credential('two'))
    assert client._drag_history_path() != first_path
    assert client._drag_commands.get('same') is None
    client.bind_credential(credential('one'))
    assert client._drag_commands.get('same')['args']['id'] == 'one'
