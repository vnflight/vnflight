"""An operator data-root alias is allowed; cleanup never follows child links."""
import os
import subprocess

import pytest

from test_retired_client_history import history
from test_session_runtime import running_bridge
from vnflight.client import BridgeClient
from vnflight.drag_history import drag_history_path


def directory_alias(link, target):
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(link), str(target)],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        link.symlink_to(target, target_is_directory=True)


def remove_alias(link):
    # Remove only the fixture's link, never walk the target directory.
    if os.name == 'nt':
        link.rmdir()
    else:
        link.unlink()


def expire(server, monkeypatch):
    authority = server.slots.authority
    now = authority._clock() + 86401
    monkeypatch.setattr(authority, '_clock', lambda: now)


@pytest.mark.parametrize('alias_at', ['root', 'ancestor'])
def test_retired_history_uses_operator_data_root_alias(
        running_bridge, tmp_path, monkeypatch, alias_at):
    physical = tmp_path / 'storage'
    physical.mkdir()
    client_root = tmp_path / 'client'
    alias = client_root / 'data' if alias_at == 'root' else client_root
    directory_alias(alias, physical)
    try:
        runtime, clients = history(running_bridge, client_root)
        root = runtime.data_dir.resolve()
        outside = physical / 'unrelated.txt'
        outside.write_bytes(b'keep outside the ledger')
        sibling = root / 'drag-history' / 'unrelated.sqlite3'
        sibling.write_bytes(b'keep unrelated ledger')
        assert runtime.prune_retired_history(keep=1) == []
        expire(running_bridge, monkeypatch)
        assert runtime.prune_retired_history(keep=1) == [
            client.credential.binding.game_launch_id for client in clients[:-1]]
        assert list(runtime.refresh()['reservations']) == [
            clients[-1].credential.binding.game_launch_id]
        assert not any(drag_history_path(client.credential.binding, root).exists()
                       for client in clients[:-1])
        assert drag_history_path(clients[-1].credential.binding, root).exists()
        assert outside.read_bytes() == b'keep outside the ledger'
        assert sibling.read_bytes() == b'keep unrelated ledger'
    finally:
        remove_alias(alias)


def test_retired_history_does_not_follow_a_link_below_the_data_root(
        running_bridge, tmp_path, monkeypatch):
    runtime, clients = history(running_bridge, tmp_path)
    before = runtime.refresh()
    original = runtime.data_dir / 'drag-history'
    moved = runtime.data_dir / 'protected-history'
    original.rename(moved)
    directory_alias(original, moved)
    try:
        expire(running_bridge, monkeypatch)
        assert runtime.prune_retired_history(keep=1) == []
        assert runtime.refresh() == before
        assert all(drag_history_path(client.credential.binding, runtime.data_dir).exists()
                   for client in clients)
    finally:
        remove_alias(original)


@pytest.mark.parametrize('replacement', ['retarget', 'missing', 'new_directory'])
def test_retirement_refuses_a_changed_data_root_during_bridge_query(
        running_bridge, tmp_path, monkeypatch, replacement):
    physical = tmp_path / 'storage'
    physical.mkdir()
    alias = tmp_path / 'client' / 'data'
    directory_alias(alias, physical)
    active_alias = True
    try:
        runtime, clients = history(running_bridge, alias.parent)
        # Keep the session document independent of the alias so a failed session
        # read cannot disguise an unsafe history deletion.
        runtime.path = runtime.path.resolve()
        before = runtime.refresh()
        expire(running_bridge, monkeypatch)
        request = BridgeClient._request
        redirected = tmp_path / 'other-storage'
        redirected.mkdir()
        expected = drag_history_path(clients[0].credential.binding, redirected)
        expected.parent.mkdir()
        expected.write_bytes(b'not the retired history')
        changed = False

        def query_then_replace(*args, **kwargs):
            nonlocal active_alias, changed
            reply = request(*args, **kwargs)
            if (not changed and reply[0] == 410
                    and reply[1].get('error') == 'reservation_retired'):
                changed = True
                if replacement == 'new_directory':
                    physical.rename(tmp_path / 'retired-root')
                    physical.mkdir()
                    replacement_ledger = drag_history_path(clients[0].credential.binding, physical)
                    replacement_ledger.parent.mkdir()
                    replacement_ledger.write_bytes(b'not the retired history')
                    # The session file stays usable in the original directory.
                    runtime.path = tmp_path / 'retired-root' / runtime.path.relative_to(physical)
                else:
                    remove_alias(alias)
                    active_alias = False
                    if replacement == 'retarget':
                        directory_alias(alias, redirected)
                        active_alias = True
            return reply

        monkeypatch.setattr(BridgeClient, '_request', query_then_replace)
        assert runtime.prune_retired_history(keep=1, max_checks=1) == []
        assert changed, 'the authenticated bridge retirement was not observed'
        assert runtime.refresh() == before
        assert expected.read_bytes() == b'not the retired history'
        retained = tmp_path / 'retired-root' if replacement == 'new_directory' else physical
        assert all(drag_history_path(client.credential.binding, retained).exists()
                   for client in clients)
        if replacement == 'new_directory':
            assert drag_history_path(clients[0].credential.binding, physical).read_bytes() == b'not the retired history'
    finally:
        if active_alias:
            remove_alias(alias)
