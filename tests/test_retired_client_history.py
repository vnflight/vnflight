"""Retirement is proof from the bridge, not age or an unavailable response."""
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from credential_helpers import agent_environment, provision
from test_session_runtime import running_bridge
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialBinding
from vnflight.drag_history import DragHistory, drag_history_path, remove_retired_drag_history
from vnflight.lib import ClientState
from vnflight.session_runtime import open_session


def history(running_bridge, tmp_path):
    clients = [provision(running_bridge, 'history-' + str(i)) for i in range(3)]
    runtime = open_session(environment=agent_environment(clients[0], tmp_path / 'data', {}))
    def fill(document):
        for client in clients:
            binding = client.credential.binding
            document['reservations'][binding.game_launch_id] = dict(
                game_id=client.fixture_game_id, slot_id=binding.slot_id,
                slot_token=client.credential.token, status='ended')
        document['active_reservation'] = clients[-1].credential.binding.game_launch_id
    runtime.mutate(fill)
    for client in clients:
        assert client.free_slot(client.credential.binding.slot_id)[0]
        DragHistory(drag_history_path(client.credential.binding, runtime.data_dir)).claim(
            'old-drag', {'args': {'source': '1', 'target': '2'}})
    return runtime, clients


def test_real_authenticated_retirement_prunes_only_old_closed_history(
        running_bridge, tmp_path, monkeypatch):
    runtime, clients = history(running_bridge, tmp_path)
    # Locally ended does not mean the late result has expired at the bridge.
    assert runtime.prune_retired_history(keep=1) == []
    authority = running_bridge.slots.authority
    now = authority._clock() + 86401
    monkeypatch.setattr(authority, '_clock', lambda: now)
    removed = runtime.prune_retired_history(keep=1)
    assert removed == [c.credential.binding.game_launch_id for c in clients[:-1]]
    assert list(runtime.refresh()['reservations']) == [clients[-1].credential.binding.game_launch_id]
    for client in clients[:-1]:
        assert not drag_history_path(client.credential.binding, runtime.data_dir).exists()
    assert drag_history_path(clients[-1].credential.binding, runtime.data_dir).exists()


@pytest.mark.parametrize('reply', [(0, {}), (403, {'error': 'reservation_credential_required'}),
                                  (410, {'error': 'result_unavailable'}), (503, {'error': 'busy'})])
def test_uncertain_or_unavailable_reply_never_discards_history(
        running_bridge, tmp_path, monkeypatch, reply):
    runtime, clients = history(running_bridge, tmp_path)
    before = runtime.refresh()
    monkeypatch.setattr(BridgeClient, '_request', lambda *a, **kw: reply)
    assert runtime.prune_retired_history(keep=1) == []
    assert runtime.refresh() == before
    assert all(drag_history_path(c.credential.binding, runtime.data_dir).exists() for c in clients)


def test_cleanup_record_added_during_query_survives(running_bridge, tmp_path, monkeypatch):
    runtime, clients = history(running_bridge, tmp_path)
    queried = []
    def response(self, method, url, *args, **kwargs):
        # Pruning samples which old rows it checks; the queried row changes.
        identity = url.rsplit('/', 1)[1]
        queried.append(identity)
        runtime.mutate(lambda d: d['reservations'][identity].update(
            launch_resources={'claim': str(tmp_path / 'claim'), 'storage_roots': {}}))
        return 410, {'error': 'reservation_retired'}
    monkeypatch.setattr(BridgeClient, '_request', response)
    assert runtime.prune_retired_history(keep=1, max_checks=1) == []
    client = next(c for c in clients if c.credential.binding.game_launch_id == queried[0])
    assert len(queried) == 1 and queried[0] in runtime.refresh()['reservations']
    assert drag_history_path(client.credential.binding, runtime.data_dir).exists()


def test_sqlite_companions_removed_without_touching_other_ledger(tmp_path):
    binding = CredentialBinding('http://127.0.0.1:8385', 'bridge', 'game', 1)
    path = drag_history_path(binding, tmp_path)
    path.parent.mkdir()
    for suffix in ('', '-journal', '-wal', '-shm'):
        path.with_name(path.name + suffix).write_bytes(b'owned')
    other = path.parent / 'other.sqlite3'
    other.write_bytes(b'keep')
    assert remove_retired_drag_history(binding, tmp_path)
    assert list(path.parent.iterdir()) == [other]


@pytest.mark.parametrize('where', ['data', 'history'])
def test_retired_cleanup_refuses_directory_links(tmp_path, where):
    binding = CredentialBinding('http://127.0.0.1:8385', 'bridge', 'game', 1)
    data = tmp_path / 'data'
    foreign = tmp_path / 'foreign'
    foreign.mkdir()
    link = data if where == 'data' else data / 'drag-history'
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(link), str(foreign)],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        link.symlink_to(foreign, target_is_directory=True)
    try:
        path = drag_history_path(binding, data)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'foreign sentinel')
        assert not remove_retired_drag_history(binding, data)
        assert path.read_bytes() == b'foreign sentinel'
    finally:
        if os.name == 'nt':
            link.rmdir()
        else:
            link.unlink()


@pytest.mark.parametrize('key_size', [2, 24])
def test_old_slot_locks_are_reaped_only_after_the_owner_releases(tmp_path, key_size):
    from vnflight import lib
    state = ClientState(str(tmp_path))
    url = 'http://127.0.0.1:8385'
    bridge_key = hashlib.sha256(url.encode()).hexdigest()[:24]
    old = tmp_path / ('cli-' + bridge_key + '-slot-' + 'f' * key_size + '.lock')
    old.write_bytes(b'\0')
    fd, _ = lib._acquire_launch_lockfile(old, 0, timeout=0)
    assert fd is not None
    try:
        for scope in (None, 'later'):
            with pytest.raises(RuntimeError, match='Another CLI'):
                with state.invocation(url, slot=scope, timeout=0):
                    pytest.fail('unresolved older lock admitted an operation')
        assert old.exists()
    finally:
        lib._release_launch_lockfile(fd, old)
    with state.invocation(url, slot='later', timeout=0):
        assert not old.exists()
    assert not list(tmp_path.glob('cli-*-slot-*.lock'))
    with state.invocation(url):
        with pytest.raises(RuntimeError, match='Another CLI'):
            with ClientState(str(tmp_path)).invocation(url, slot='later', timeout=0):
                pytest.fail('global operation admitted a new slot')


def test_pending_cleanup_rows_do_not_starve_retired_history_pruning(tmp_path, monkeypatch):
    import random
    from types import SimpleNamespace as NS
    from vnflight import session_runtime as session_runtime_module
    from vnflight.session_runtime import SessionRuntime
    records = {str(index): dict(game_id="fixture", slot_id=index + 1, slot_token="synthetic", status="ended")
               for index in range(10)}
    document = dict(reservations=records, active_reservation="9")
    checked = []

    def client(selector):
        def read(*args, **kwargs):
            checked.append(selector)
            if selector != "8":
                return 200, dict(state="ended", cleanup=dict(pending=True))
            return 410, dict(error="reservation_retired")
        return NS(_request=read)
    runtime = NS(data_dir=tmp_path, document=document, refresh=lambda: document, client=client,
                 mutate=lambda callback: callback(document),
                 binding=NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge"))
    monkeypatch.setattr(session_runtime_module, "random", random.Random(0))
    removed = []
    for _ in range(20):
        before = len(checked)
        removed += SessionRuntime.prune_retired_history(runtime, keep=1)
        assert len(checked) - before <= 8  # The existing bound holds.
        if removed:
            break
    assert removed == ["8"]
    assert set(records) == {str(index) for index in range(10)} - {"8"}  # Pending rows are kept.
