"""A slow read may finish late; it cannot pin the tool or multiply workers."""
import threading
import time
import zipfile

import pytest

from vnflight import save_scan
from vnflight.handlers import HandlerContext, handle_save_scan


@pytest.fixture
def budget(monkeypatch):
    capacity = threading.BoundedSemaphore(1)
    monkeypatch.setattr(save_scan, '_scan_capacity', capacity)
    monkeypatch.setattr(save_scan, 'MCP_SAVE_SCAN_TIMEOUT', .05)
    return capacity


def test_mcp_timeout_is_incomplete_and_retries_cannot_accumulate_readers(tmp_path, monkeypatch, budget):
    for name in ('a.save', 'b.save'):
        (tmp_path / name).write_bytes(b'ordinary save bytes')
    release = threading.Event()
    calls = []
    original = save_scan.scan_save_file
    def slow(path, **kwargs):
        calls.append(path.name)
        assert release.wait(3)
        return original(path, **kwargs)
    monkeypatch.setattr(save_scan, 'scan_save_file', slow)
    ctx = HandlerContext(object())
    started = time.monotonic()
    try:
        result = handle_save_scan(ctx, {'path': str(tmp_path)})
        assert time.monotonic() - started < 2
        assert result['error'] == 'save_scan_timed_out' and result['incomplete']
        assert 'results' not in result and 'possible_shim_coupled' not in result
        assert calls == ['a.save']
        for _ in range(8):
            assert handle_save_scan(ctx, {'path': str(tmp_path)})['error'] == 'save_scan_busy'
        assert calls == ['a.save']
    finally:
        release.set()
        assert budget.acquire(timeout=3)
        budget.release()
    assert calls == ['a.save']  # Cancellation stops before the next file.
    result = handle_save_scan(ctx, {'path': str(tmp_path)})
    assert result['count'] == 2 and 'error' not in result
    assert all(path.read_bytes() == b'ordinary save bytes' for path in tmp_path.iterdir())


def test_metadata_stall_is_inside_budget_and_cancellation_precedes_enumeration(budget):
    release = threading.Event()
    class SlowRoot:
        def __str__(self):
            return 'owned fixture'
        def exists(self):
            assert release.wait(3)
            return True
        def is_file(self):
            pytest.fail('cancelled scan must not start enumerating')
    try:
        result = save_scan.bounded_save_scan(SlowRoot())
        assert result['error'] == 'save_scan_timed_out'
    finally:
        release.set()
        assert budget.acquire(timeout=3)
        budget.release()


def test_worker_error_releases_capacity(tmp_path, budget):
    class BadRoot:
        def __str__(self):
            return 'owned fixture'
        def exists(self):
            raise OSError('fixture read failed')
    result = save_scan.bounded_save_scan(BadRoot())
    assert result['error'] == 'save_scan_failed' and result['incomplete']
    assert 'fixture read failed' in result['message']
    assert budget.acquire(timeout=1)
    budget.release()
    assert save_scan.bounded_save_scan(tmp_path)['count'] == 0


def test_many_matches_keep_exact_count_and_only_requested_snippets():
    matches = save_scan.scan_save_bytes(b'vnflight ' * 100000, entry='<raw>',
                                       patterns=('vnflight', ''), max_snippets=2)
    assert len(matches) == 1
    assert matches[0]['count'] == 100000 and len(matches[0]['snippets']) == 2


def test_cancellation_stops_between_zip_entries(tmp_path, monkeypatch):
    path = tmp_path / 'owned.save'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('first', 'one')
        archive.writestr('second', 'two')
    cancelled = threading.Event()
    seen = []
    def finish_first(blob, *, entry, **kwargs):
        seen.append(entry)
        cancelled.set()
        return []
    monkeypatch.setattr(save_scan, 'scan_save_bytes', finish_first)
    with pytest.raises(save_scan._ScanCancelled):
        save_scan.scan_save_file(path, _cancelled=cancelled)
    assert seen == ['first']


@pytest.mark.parametrize("limit,value", [
    ("SAVE_SCAN_ARCHIVE_LIMIT", 8),
    ("SAVE_SCAN_MEMBER_LIMIT", 2),
])
def test_archive_scan_stops_before_exceeding_either_budget(tmp_path, monkeypatch, limit, value):
    monkeypatch.setattr(save_scan, limit, value)
    path = tmp_path / "test.save"
    opened = []
    original = zipfile.ZipFile.open

    def track(archive, member, *args, **kwargs):
        opened.append(member.filename)
        return original(archive, member, *args, **kwargs)

    for count in (2, 3):
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for index in range(count):
                archive.writestr(str(index), b"abcd")
        opened.clear()
        with monkeypatch.context() as m:
            m.setattr(zipfile.ZipFile, "open", track)
            row = save_scan.scan_save_file(path)
        assert opened == ["0", "1"]
        assert row["complete"] is (count == 2)
        assert row["risk"] == ("none" if count == 2 else "incomplete")


def test_partial_scan_keeps_prior_matches_and_counts_zero_length_members(tmp_path, monkeypatch):
    monkeypatch.setattr(save_scan, "SAVE_SCAN_MEMBER_LIMIT", 2)
    path = tmp_path / "test.save"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a", b"vnflight")
        archive.writestr("b", b"")
        archive.writestr("c", b"vnflight")
    row = save_scan.scan_save_file(path)
    assert not row["complete"] and row["warnings"]
    assert {match["entry"] for match in row["matches"]} == {"a"}
