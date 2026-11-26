"""A temporary Windows reader must not strand an ended game."""
import os
import threading
import time
import pytest
from vnflight.bridge import SlotManager
from vnflight.jsonl_store import JsonlStore
from test_journal_free_commit import live_slot


@pytest.mark.skipif(os.name != 'nt', reason='Windows file sharing')
def test_reader_releases_during_bounded_publication_retry(tmp_path):
    manager, slot, game = live_slot(tmp_path)
    reader = open(game._transaction_log_path, 'rb')
    release = threading.Timer(.15, reader.close)
    release.start()
    try:
        assert manager.free_with_status(slot) == (True, None)
    finally:
        release.join()
        reader.close()


def test_ended_free_retries_automatically_but_not_after_resume(tmp_path, monkeypatch):
    manager, slot, game = live_slot(tmp_path)
    game.status, game.end_reason = 'ended', 'quit'
    with monkeypatch.context() as patch:
        def denied(*args): raise PermissionError('owned long reader')
        patch.setattr(JsonlStore, 'publish', denied)
        assert manager.free_with_status(slot) == (False, 'persistence_failed')
        assert game._journal_attempt['ok'], 'Publication failure is not a failed write'
    manager._terminal_free_retries[slot]["due"] = 0
    manager.retry_terminal_frees()
    assert manager.get(slot) is None
    assert not manager._terminal_free_retries


def test_retry_exception_is_local_and_last_free_schedules_shutdown(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from vnflight import bridge
    manager, slot, game = live_slot(tmp_path)
    game.status, game.end_reason = 'ended', 'quit'
    with manager._lock:
        manager._defer_terminal_free(slot, game)
        manager._terminal_free_retries[slot]['due'] = 0
    with monkeypatch.context() as patch:
        patch.setattr(manager, 'free_with_status', Mock(side_effect=ValueError('owned retired reservation')))
        assert manager.retry_terminal_frees() is False
    assert manager._terminal_free_retries[slot]['delay'] == 2
    manager._terminal_free_retries[slot]['due'] = 0
    server = SimpleNamespace(slots=manager, _closed=Mock())
    server._closed.wait.side_effect = [False, True]
    server._closed.is_set.return_value = False
    shutdown = Mock()
    monkeypatch.setattr(bridge, '_schedule_shutdown', shutdown)
    bridge.ThreadedHTTPServer._retry_journals(server)
    shutdown.assert_called_once_with(server)
    assert manager.is_empty()


def test_external_reader_retries_back_off_and_recover(tmp_path, monkeypatch, capsys):
    from vnflight import diagnostics
    manager, slot, game = live_slot(tmp_path)
    game.status, game.end_reason = 'ended', 'quit'
    now = [100.0]
    monkeypatch.setattr('vnflight.bridge.time.monotonic', lambda:now[0])
    attempts = []
    with monkeypatch.context() as patch:
        def denied(*args):
            attempts.append(now[0])
            raise PermissionError('owned external reader')
        patch.setattr(JsonlStore, 'publish', denied)
        logger = diagnostics.DiagnosticLog()
        patch.setattr(diagnostics, '_default', logger)
        try:
            assert manager.free_with_status(slot) == (False, 'persistence_failed')
            for tick in range(1, 401):
                now[0] = 100 + tick/4.0
                manager.retry_terminal_frees()
        finally:
            # Capture stays open until this test's asynchronous writer drains.
            diagnostic_status = logger.close(timeout=2)
    assert attempts == [100, 101, 103, 107, 115, 131, 163]
    assert not logger.thread.is_alive()
    assert diagnostic_status == dict(pending=0, dropped=0)
    assert capsys.readouterr().err.count('free deferred') == 1
    now[0] = 224
    assert manager.retry_terminal_frees()
    assert manager.get(slot) is None
    manager, slot, game = live_slot(tmp_path/'resumed')
    game.status, game.end_reason = 'ended', 'quit'
    with monkeypatch.context() as patch:
        patch.setattr(JsonlStore, 'publish', denied)
        assert manager.free_with_status(slot) == (False, 'persistence_failed')
    game.status = 'running'
    manager.retry_terminal_frees()
    assert manager.get(slot) is game and game._slot_phase == 'open'
    assert not manager._terminal_free_retries
