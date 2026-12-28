"""Contract & Stateful Specification: JsonlStore, CleanupObligations, SaveNames & SaveScan.

Covers ``src/vnflight/jsonl_store.py``, ``src/vnflight/cleanup_obligations.py``,
``src/vnflight/save_names.py``, and ``src/vnflight/save_scan.py`` with deterministic
clocks, zero ``ThreadingHTTPServer`` sockets, and zero ``time.sleep()``:

- JS1-JS4 + ``JsonlStoreStateMachine``: stage owner tags, dead/replaced stage
  reaping, clock-injected Windows publish retry, tail repair, KMP missing-suffix
  deduplication, directory sync, and ``GameState``/``SlotManager`` journal batch,
  compensation, and terminal-free backoff boundaries.
- CO1-CO4 + ``CleanupObligationsStateMachine``: store validation, 4 MB byte
  fitting and 4,096 record eviction priority, 30-day audit retention with
  injected wall clock, process exit verification vs operator abandonment, and
  installation owner release.
- SN1-SN2: ``_save_slot_from_display_name`` lossless vs hashed NFC aliases,
  ``load_identity``, and ``load_retry_args`` selector preservation.
- SS1-SS5: ``save_scan`` pattern classification, byte/snippet scanning, ZIP and
  raw size/member budgets, corrupt-ZIP warnings, symlink/junction loop refusal,
  unreadable folder reporting, bounded single-worker concurrency, and CLI/MCP
  summaries.
"""
from __future__ import annotations
from vnflight import lifecycle_handlers

import builtins
import contextlib
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight import bridge, cleanup_obligations, diagnostics, jsonl_store, save_scan
from vnflight.bridge import GameState, SlotManager
from vnflight.cleanup_obligations import (
    AUDIT_RETENTION_SECONDS,
    CleanupObligations,
    _abandoned_at,
    _expired_audit,
    _retained,
)
from vnflight.handlers import HandlerContext, handle_save_scan
from vnflight.jsonl_store import JsonlStore, _stage_owner_tag
from vnflight.save_names import (
    LOAD_ARGUMENT_KEYS,
    _save_slot_from_display_name,
    load_identity,
    load_retry_args,
)
from vnflight.save_scan import (
    SAVE_SCAN_ARCHIVE_LIMIT,
    SAVE_SCAN_ENTRY_LIMIT,
    SAVE_SCAN_MEMBER_LIMIT,
    SAVE_SCAN_PATTERNS,
    SAVE_SCAN_RAW_LIMIT,
    SAVE_SCAN_SHIM_CLASSES,
    bounded_save_scan,
    classify_save_scan_pattern,
    format_save_scan_results,
    iter_save_files,
    printable_snippet,
    save_scan_result_complete,
    scan_save_bytes,
    scan_save_file,
    summarize_save_scan_results,
)


# ---------------------------------------------------------------------------
# JS1-JS4: JsonlStore & Journal Durability Contracts + State Machine
# ---------------------------------------------------------------------------


def test_js1_stage_stage_owner_tag_across_error_non_dict(tmp_path, monkeypatch):
    # 1. _stage_owner_tag across error, non-dict, Linux, Darwin, missing boot, and Windows/POSIX boot
    monkeypatch.setattr(jsonl_store, "read_owned_process", lambda pid: (_ for _ in ()).throw(OSError("gone")))
    assert _stage_owner_tag(123) == "unknown"
    monkeypatch.setattr(jsonl_store, "read_owned_process", lambda pid: None)
    assert _stage_owner_tag(123) == "unknown"

    monkeypatch.setattr(
        jsonl_store,
        "read_owned_process",
        lambda pid: {"pid": pid, "linux_start_ticks": 999, "linux_boot_id": "boot-1"},
    )
    tag_linux_a = _stage_owner_tag(42)
    assert len(tag_linux_a) == 16 and all(c in "0123456789abcdef" for c in tag_linux_a)
    monkeypatch.setattr(
        jsonl_store,
        "read_owned_process",
        lambda pid: {"pid": pid, "linux_start_ticks": 1000, "linux_boot_id": "boot-1"},
    )
    assert _stage_owner_tag(42) != tag_linux_a

    monkeypatch.setattr(jsonl_store, "read_owned_process", lambda pid: {"pid": pid, "created_at": 55.0})
    monkeypatch.setattr(jsonl_store.sys, "platform", "darwin")
    assert _stage_owner_tag(42) == "unknown"

    monkeypatch.setattr(jsonl_store.sys, "platform", "win32")
    monkeypatch.setattr(jsonl_store, "boot_identity", lambda: None)
    assert _stage_owner_tag(42) == "unknown"
    monkeypatch.setattr(jsonl_store, "boot_identity", lambda: "win-boot-1")
    tag_win = _stage_owner_tag(42)
    assert len(tag_win) == 16

    # 2. stage() & cleanup_stages()
    JsonlStore.cleanup_stages(tmp_path / "nonexistent")  # missing dir no-op
    fd, staged_path = JsonlStore.stage(tmp_path / "target.jsonl")
    os.close(fd)
    assert Path(staged_path).name.startswith(f".seal-v2-{os.getpid()}-")
    Path(staged_path).unlink()

    t_dead = tmp_path / ".seal-v2-101-0123456789abcdef-aaaa"
    t_replaced = tmp_path / ".seal-v2-102-0123456789abcdef-bbbb"
    t_same = tmp_path / ".seal-v2-103-0123456789abcdef-cccc"
    t_unknown_tag = tmp_path / ".seal-v2-104-unknown-dddd"
    t_unknown_cur = tmp_path / ".seal-v2-105-0123456789abcdef-eeee"
    t_unknown_pid = tmp_path / ".seal-v2-106-0123456789abcdef-ffff"
    t_other = tmp_path / "ordinary.jsonl"
    t_dir = tmp_path / ".seal-v2-101-0123456789abcdef-dir0"
    for f in (t_dead, t_replaced, t_same, t_unknown_tag, t_unknown_cur, t_unknown_pid, t_other):
        f.write_bytes(b"stage")
    t_dir.mkdir()

    pid_states = {101: "dead", 102: "alive", 103: "alive", 104: "alive", 105: "alive", 106: "unknown"}
    cur_tags = {102: "fedcba9876543210", 103: "0123456789abcdef", 104: "fedcba9876543210", 105: "unknown"}
    monkeypatch.setattr(jsonl_store, "pid_state", lambda pid: pid_states[pid])
    monkeypatch.setattr(jsonl_store, "_stage_owner_tag", lambda pid: cur_tags.get(pid, "unknown"))
    JsonlStore.cleanup_stages(tmp_path)

    assert not t_dead.exists() and not t_replaced.exists()
    assert t_same.exists() and t_unknown_tag.exists() and t_unknown_cur.exists() and t_unknown_pid.exists()
    assert t_other.exists() and t_dir.is_dir()


def test_js1_stage_publish_bounded_retry_virtual_clock(tmp_path, monkeypatch):
    # 3. publish() bounded retry with virtual clock & sleep (0ms real wait!)
    src = tmp_path / "src.tmp"
    dst = tmp_path / "dst.jsonl"
    src.write_bytes(b'{"ok":1}\n')
    now = [10.0]
    sleeps: list[float] = []
    attempts = [0]
    real_replace = os.replace

    def flaky_replace(s, t):
        attempts[0] += 1
        if attempts[0] <= 2:
            err = PermissionError("sharing")
            err.winerror = 5 if attempts[0] == 1 else 32
            raise err
        real_replace(s, t)

    monkeypatch.setattr(jsonl_store.os, "replace", flaky_replace)
    JsonlStore.publish(src, dst, clock=lambda: now[0], sleep=lambda dt: (sleeps.append(dt), now.__setitem__(0, now[0] + dt)))
    assert dst.read_bytes() == b'{"ok":1}\n' and sleeps == [0.05, 0.05]

    # Deadline expiry & non-sharing winerror propagate immediately
    def always_locked(s, t):
        err = PermissionError("locked")
        err.winerror = 32
        raise err

    monkeypatch.setattr(jsonl_store.os, "replace", always_locked)
    now[0] = 0.0
    sleeps.clear()
    with pytest.raises(PermissionError):
        JsonlStore.publish("a", "b", clock=lambda: now[0], sleep=lambda dt: (sleeps.append(dt), now.__setitem__(0, now[0] + 0.25)))
    assert len(sleeps) == 3  # 0.25, 0.50, 0.75 >= deadline (0.75)!

    def non_win_err(s, t):
        err = OSError("other")
        err.winerror = 2
        raise err

    monkeypatch.setattr(jsonl_store.os, "replace", non_win_err)
    with pytest.raises(OSError, match="other"):
        JsonlStore.publish("a", "b", clock=lambda: 0.0, sleep=lambda dt: pytest.fail("must not sleep"))


def test_js2_tail_missing_file_empty_terminated_unterminated(tmp_path):
    # 1. Missing file, empty file, terminated file, unterminated valid/broken/UTF-8/large >8KB tails
    missing = JsonlStore(tmp_path / "missing.jsonl")
    missing.repair_tail()
    assert missing.prepare_batch('{"a":1}\n') == '{"a":1}\n'
    assert missing.missing_suffix('{"a":1}\n') == '{"a":1}\n'
    assert missing.missing_suffix("") == ""
    with pytest.raises(ValueError, match="delimiter"):
        missing.prepare_batch('{"no_nl":1}')
    with pytest.raises(ValueError, match="delimiter"):
        missing.missing_suffix('{"no_nl":1}')

    empty_p = tmp_path / "empty.jsonl"
    empty_p.write_bytes(b"")
    JsonlStore(empty_p).repair_tail()
    assert empty_p.read_bytes() == b""

    for tail, expected in (
        (b'{"broken":', []),
        (b'{"complete":2}', [{"complete": 2}]),
        (b"\xe2\x82", []),
        (b"", []),
    ):
        p = tmp_path / "tail.jsonl"
        p.write_bytes(b'{"first":1}\n' + tail)
        st_j = JsonlStore(p)
        with st_j.append() as stream:
            stream.write('{"last":3}\n')
            st_j.sync(stream)
        assert [json.loads(line) for line in p.read_bytes().splitlines()] == [{"first": 1}, *expected, {"last": 3}]

    # Multi-chunk (> 8192 bytes) unterminated valid & broken first-line records
    big_val = "x" * 18000
    p_big_ok = tmp_path / "big_ok.jsonl"
    p_big_ok.write_bytes(json.dumps({"big": big_val}).encode("utf-8"))
    JsonlStore(p_big_ok).repair_tail()
    assert p_big_ok.read_bytes().endswith(b"\n") and json.loads(p_big_ok.read_text())["big"] == big_val

    p_big_bad = tmp_path / "big_bad.jsonl"
    p_big_bad.write_bytes(b'{"big":"' + b"y" * 18000)
    JsonlStore(p_big_bad).repair_tail()
    assert p_big_bad.read_bytes() == b""

    # Complete malformed prior line is NOT removed when repairing torn tail
    p_corrupt = tmp_path / "corrupt.jsonl"
    p_corrupt.write_bytes(b'bad complete record\n{"torn":')
    JsonlStore(p_corrupt).repair_tail()
    assert p_corrupt.read_bytes() == b"bad complete record\n"

    # append(repair=False) leaves torn tail untouched until caller wants it
    p_norep = tmp_path / "norep.jsonl"
    p_norep.write_bytes(b'{"unterminated":1}')
    with JsonlStore(p_norep).append(repair=False) as s_nr:
        s_nr.write('{"after":2}\n')
    assert p_norep.read_bytes().startswith(b'{"unterminated":1}{"after":2}')


def test_js2_tail_kmp_missing_suffix_eof_prefix_matching(tmp_path, monkeypatch):
    # 2. KMP missing_suffix exact-EOF prefix matching (repeated patterns, mid-line window, CRLF)
    p_kmp = tmp_path / "kmp.jsonl"
    p_kmp.write_bytes(b'{"pre":"long-header-padding"}\r\n{"r":1}\n{"r":1}\r\n')
    batch = '{"r":1}\n{"r":1}\n{"r":2}\n'
    assert JsonlStore(p_kmp).missing_suffix(batch) == '{"r":2}\n'
    # Non-EOF match (followed by unrelated line) re-appends entire batch!
    p_kmp.write_bytes(b'{"r":1}\n{"other":9}\n')
    assert JsonlStore(p_kmp).missing_suffix(batch) == batch
    # Partial overlap fallback inside KMP failure table: batch A, A, B against tail A, A, A
    p_kmp.write_bytes(b'{"x":"pad"}\n{"a":1}\n{"a":1}\n{"a":1}\n')
    assert JsonlStore(p_kmp).missing_suffix('{"a":1}\n{"a":1}\n{"b":2}\n') == '{"b":2}\n'

    # 3. sync failure & POSIX sync_directory
    calls: list[tuple] = []
    fake_posix = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        path=os.path,
        open=lambda d, flags: calls.append(("open", d, flags)) or 77,
        fsync=lambda fd: calls.append(("fsync", fd)),
        close=lambda fd: calls.append(("close", fd)),
    )
    with monkeypatch.context() as mp:
        mp.setattr(jsonl_store, "os", fake_posix)
        JsonlStore.sync_directory(str(tmp_path / "f.jsonl"))
    assert calls == [("open", str(tmp_path), 0), ("fsync", 77), ("close", 77)]


def test_js3_bridge_gamestate_write_bytes_replace(tmp_path, monkeypatch):
    j_path = tmp_path / "journal.jsonl"
    gs = GameState()
    gs._transaction_log_path = str(j_path)
    try:
        with gs._transaction_log_lock:
            gs._append_journal_batch_locked('{"seed":0}\n')
        opens, syncs = [], []
        orig_open, orig_sync = builtins.open, os.fsync
        with monkeypatch.context() as mp:
            mp.setattr(builtins, "open", lambda f, mode="r", *a, **kw: (opens.append(mode) if str(f) == str(j_path) else None) or orig_open(f, mode, *a, **kw))
            mp.setattr(os, "fsync", lambda fd: syncs.append(fd) or orig_sync(fd))
            for n in range(3):
                with gs._transaction_log_lock:
                    gs._append_journal_batch_locked(json.dumps({"event": n}) + "\n")
        assert opens == ["r+b", "a"] * 3 and len(syncs) == 3
        repl = tmp_path / "repl"
        repl.write_bytes(b'{"replacement":1}\n{"torn":')
        os.replace(repl, j_path)
        with gs._transaction_log_lock:
            gs._append_journal_batch_locked('{"next":2}\n')
        assert [json.loads(line) for line in j_path.read_bytes().splitlines()] == [{"replacement": 1}, {"next": 2}]
    finally:
        gs._durability.close()

    # 2. Failed free compensation & unwritten evicted tombstone retention across reset
    for fail_after_append in (False, True):
        g_comp = GameState()
        p_comp = tmp_path / f"comp_{fail_after_append}.jsonl"
        g_comp._transaction_log_path = str(p_comp)
        orig_rec = {"action_nonce": "live", "action_id": 1, "revision": 1, "transaction_state": "accepted", "dispatched": True}
        g_comp._act_transactions["live"] = dict(orig_rec)
        g_comp._active_action_nonce = "live"
        assert g_comp._persist_transaction_snapshot(orig_rec)

        @contextlib.contextmanager
        def unavail(_self, **_kw):
            raise OSError("outage")
            yield

        def fail_sync(stream):
            stream.flush()
            raise OSError("sync failed")

        try:
            with monkeypatch.context() as mp:
                mp.setattr(JsonlStore, "sync" if fail_after_append else "append", fail_sync if fail_after_append else unavail)
                assert not g_comp._seal_and_flush_transactions(terminalize=True)
                assert g_comp._slot_phase == "open" and g_comp._act_transactions["live"]["transaction_state"] == "accepted"
                g_re = GameState()
                g_re._transaction_log_path = str(p_comp)
                g_re._load_transaction_journal()
                assert g_re._act_transactions["live"]["transaction_state"] == "accepted"
                g_re._durability.close()
            g_comp.retry_journal()
            assert g_comp.transport_status()["state"] == "healthy"
        finally:
            g_comp._durability.close()

    # Eviction retains record with unwritten snapshot backlog
    g_ev = GameState()
    g_ev._transaction_log_path = str(tmp_path / "ev.jsonl")
    g_ev._MAX_ACT_TRANSACTIONS = 1
    for idx, n_ev in enumerate(("old", "new")):
        g_ev._act_transactions[n_ev] = {"action_nonce": n_ev, "action_id": idx, "revision": 1, "transaction_state": "settled", "compacted": True}
    g_ev._last_settled_action_nonce = "new"
    try:
        with monkeypatch.context() as mp:
            mp.setattr(JsonlStore, "sync", lambda _s: (_ for _ in ()).throw(OSError("down")))
            assert not g_ev._persist_transaction_snapshot(g_ev._act_transactions["old"])
            assert not g_ev.reset()
            assert "old" in g_ev._transaction_snapshot_backlog
            with g_ev._lock:
                g_ev._evict_transactions_locked()
            assert "old" in g_ev._act_transactions
        assert g_ev.reset()
        g_ev.retry_journal()
        assert not g_ev._transaction_snapshot_backlog
    finally:
        g_ev._durability.close()


def test_js3_bridge_terminal_free_exponential_backoff_recovery(tmp_path, monkeypatch, capsys):
    # 3. Terminal free exponential backoff [100, 101, 103, 107, 115, 131, 163], recovery, and resume cancellation
    mgr = SlotManager(storage_dir=str(tmp_path / "backoff"))
    slot = mgr.assign("owned-backoff", game_pid=12345)
    g_slot = mgr.get(slot)
    assert g_slot.submit_command_with_ack({"name": "act", "nonce": "a1", "reset_generation": 0, "args": {"index": 1}})[0]
    g_slot.status, g_slot.end_reason = "ended", "quit"
    now_m = [100.0]
    monkeypatch.setattr("vnflight.bridge.time.monotonic", lambda: now_m[0])
    attempts: list[float] = []
    with monkeypatch.context() as mp:
        def denied(*_a, **_kw):
            attempts.append(now_m[0])
            raise PermissionError("external reader")
        mp.setattr(JsonlStore, "publish", denied)
        dlog = diagnostics.DiagnosticLog()
        mp.setattr(diagnostics, "_default", dlog)
        try:
            assert mgr.free_with_status(slot) == (False, "persistence_failed")
            assert g_slot._journal_attempt["ok"]
            for tick in range(1, 401):
                now_m[0] = 100.0 + tick / 4.0
                mgr.retry_terminal_frees()
        finally:
            dlog.close(timeout=2)
    assert attempts == [100.0, 101.0, 103.0, 107.0, 115.0, 131.0, 163.0]
    assert capsys.readouterr().err.count("free deferred") == 1
    now_m[0] = 224.0
    assert mgr.retry_terminal_frees() is True and mgr.get(slot) is None

    # Local exception in retry_terminal_frees backs off without crashing, and resumed slot cancels deferred free
    mgr2 = SlotManager(storage_dir=str(tmp_path / "resumed"))
    s2 = mgr2.assign("owned-resumed", game_pid=12346)
    g2 = mgr2.get(s2)
    g2.status = "ended"
    with mgr2._lock:
        mgr2._defer_terminal_free(s2, g2)
        mgr2._terminal_free_retries[s2]["due"] = 0.0
    with monkeypatch.context() as mp:
        mp.setattr(mgr2, "free_with_status", Mock(side_effect=ValueError("retired")))
        assert mgr2.retry_terminal_frees() is False
    assert mgr2._terminal_free_retries[s2]["delay"] == 2.0
    g2.status = "running"
    mgr2.retry_terminal_frees()
    assert not mgr2._terminal_free_retries
    g2._durability.close()


class JsonlStoreStateMachine(RuleBasedStateMachine):
    """Stateful model verifying torn-tail repair and KMP prefix idempotence."""

    def __init__(self) -> None:
        super().__init__()
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "stateful.jsonl"
        self.store = JsonlStore(self.path)
        self.committed: list[dict[str, Any]] = []
        self.seq = 0

    def teardown(self) -> None:
        self._tmp.cleanup()

    @rule(count=st.integers(min_value=1, max_value=4), partial_overlap=st.integers(min_value=0, max_value=3))
    def append_batch_with_retry_overlap(self, count: int, partial_overlap: int) -> None:
        new_rows = []
        for _ in range(count):
            self.seq += 1
            new_rows.append({"id": self.seq, "tag": f"row-{self.seq % 3}"})
        overlap = self.committed[-partial_overlap:] if partial_overlap and self.committed else []
        batch_text = "".join(json.dumps(r) + "\n" for r in (overlap + new_rows))
        suffix = self.store.prepare_batch(batch_text)
        if suffix:
            with self.store.append(repair=False) as stream:
                stream.write(suffix)
        self.committed.extend(new_rows)

    @rule(valid_unterminated=st.booleans())
    def inject_torn_tail(self, valid_unterminated: bool) -> None:
        existing = self.path.read_bytes() if self.path.exists() else b""
        if valid_unterminated:
            self.seq += 1
            row = {"id": self.seq, "tag": "unterminated-valid"}
            self.path.write_bytes(existing + json.dumps(row).encode("utf-8"))
            self.committed.append(row)
        else:
            self.path.write_bytes(existing + b'{"torn_incomplete":')
        self.store.repair_tail()

    @invariant()
    def durable_rows_match_model(self) -> None:
        if not self.path.exists():
            assert self.committed == []
            return
        raw = self.path.read_bytes()
        assert raw == b"" or raw.endswith(b"\n")
        parsed = [json.loads(line) for line in raw.splitlines()]
        assert parsed == self.committed


TestJsonlStoreStateful = JsonlStoreStateMachine.TestCase
TestJsonlStoreStateful.settings = settings(max_examples=30, stateful_step_count=20, deadline=None)


# ---------------------------------------------------------------------------
# CO1-CO4: CleanupObligations Contracts + State Machine
# ---------------------------------------------------------------------------


def _big_row(bridge_id: str, slot_id: int, **extra: Any) -> dict[str, Any]:
    path = "C:/Games/" + "/".join(["冒険" * 22] * 4) + "/game.exe"
    return dict(
        pending=True,
        bridge_launch_id=bridge_id,
        slot_id=slot_id,
        pid=slot_id,
        observation={"pid": slot_id, "executable": path, "created_at": 103404.25},
        lifetime={"pid": slot_id, "platform": "windows", "birth": 1034042500000},
        **extra,
    )


def test_co1_store_helper_unit_checks_abandoned_at_expired_audit(tmp_path, monkeypatch):
    # 1. Helper unit checks: _abandoned_at, _expired_audit, _retained
    assert _abandoned_at({}) == 0
    assert _abandoned_at({"verified_at": "bad"}) == 0
    assert _abandoned_at({"verified_at": 120.5}) == 120.5
    assert _abandoned_at({"abandoned": {"at": 250.0}, "verified_at": 100.0}) == 250.0
    assert _expired_audit({"pending": True, "verified_at": 0}, AUDIT_RETENTION_SECONDS + 999) is False
    assert _expired_audit({"pending": False, "verified_at": 100.0}, 100.0 + AUDIT_RETENTION_SECONDS) is False
    assert _expired_audit({"pending": False, "verified_at": 100.0}, 100.0 + AUDIT_RETENTION_SECONDS + 0.01) is True
    kept_map = _retained(
        {
            "p": {"pending": True},
            "fresh": {"pending": False, "verified_at": 100.0},
            "old": {"pending": False, "abandoned": {"at": 50.0}},
        },
        now=90.0 + AUDIT_RETENTION_SECONDS,
    )
    assert set(kept_map) == {"p", "fresh"}

    # 2. Startup validation refusals
    bad_dir = tmp_path / "bad_store"
    bad_dir.mkdir()
    p_store = bad_dir / "cleanup_obligations.json"
    for invalid_text in (
        "[]",
        json.dumps({"version": 2, "records": {}}),
        json.dumps({"version": 1, "records": []}),
        json.dumps({"version": 1, "records": {"a": "not_dict"}}),
        json.dumps({"version": 1, "records": {"a": {"pending": 1}}}),
    ):
        p_store.write_text(invalid_text, encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid cleanup obligation store"):
            CleanupObligations(bad_dir)

    with monkeypatch.context() as mp:
        p_store.write_text(json.dumps({"version": 1, "records": {}}), encoding="utf-8")
        mp.setattr(cleanup_obligations, "_MAX_STORE_BYTES", 5)
        with pytest.raises(ValueError, match="Invalid cleanup obligation store"):
            CleanupObligations(bad_dir)

    s_link = CleanupObligations(tmp_path / "fresh_link")
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "is_path_link", lambda p: True)
        with pytest.raises(ValueError, match="Invalid cleanup obligation store"):
            CleanupObligations(bad_dir)
        with pytest.raises(OSError, match="link"):
            s_link._save({})

    # 3. Windows PermissionError retry on _save using injected sleep (0ms real sleep!)
    sleeps: list[float] = []
    s_retry = CleanupObligations(tmp_path / "retry_dir", sleep=sleeps.append)
    real_replace = os.replace
    n_rep = [0]

    def fail_twice(src, dst):
        n_rep[0] += 1
        if n_rep[0] <= 2:
            raise PermissionError("sharing")
        real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "os", NS(**dict(vars(os), name="nt")))
        mp.setattr(cleanup_obligations.os, "replace", fail_twice)
        s_retry.retain("id-1", "br-1", 1, 100)
    assert sleeps == [0.05, 0.1]

    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "os", NS(**dict(vars(os), name="nt")))
        mp.setattr(cleanup_obligations.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError("always")))
        with pytest.raises(PermissionError):
            s_retry.retain("id-2", "br-1", 2, 101)
    assert not list((tmp_path / "retry_dir").glob(".seal-v2-*"))


def test_co1_store_byte_bound_max_bytes_record_capacity(tmp_path, monkeypatch):
    # 4. Byte bound (_MAX_STORE_BYTES) & record bound (_CAPACITY) eviction priority: verified exits yield before audits; pending never yield!
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "_MAX_STORE_BYTES", 2400)
        s_bound = CleanupObligations(tmp_path / "byte_bound", wall_clock=lambda: 1000.0)
        s_bound.bridge_id = "br"
        rows = {
            "a_old": dict(_big_row("br", 1), pending=False, abandoned={"at": 900.0, "last_observation": None, "reason": "op"}),
            "a_new": dict(_big_row("br", 2), pending=False, abandoned={"at": 950.0, "last_observation": None, "reason": "op"}),
            "v_1": dict(_big_row("br", 3), pending=False, verified_at=990.0),
        }
        s_bound._save(rows)
        assert s_bound.path.stat().st_size <= 2400
        # Verified row evicted first even though newer than abandoned rows!
        assert "v_1" not in s_bound.records

        # Full of pending obligations refuses instead of writing > _MAX_STORE_BYTES
        p_only = {"p0": _big_row("br", 10)}
        s_bound._save(p_only)
        with pytest.raises(OSError, match="capacity reached"):
            s_bound.retain("p_over", "br", 99, 99, _big_row("br", 99)["observation"], _big_row("br", 99)["lifetime"])
        assert s_bound.path.stat().st_size <= 2400

    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "_CAPACITY", 3)
        s_cap = CleanupObligations(tmp_path / "cap_bound", wall_clock=lambda: 500.0)
        s_cap._save({
            "audit": {"pending": False, "abandoned": {"at": 490.0, "last_observation": None, "reason": "op"}},
            "verified": {"pending": False, "verified_at": 500.0},
            "pending": {"pending": True, "bridge_launch_id": "b1"},
        })
        s_cap.retain("new", "b1", 4, 4, basis="installation")
        assert set(s_cap.records) == {"audit", "pending", "new"}
        assert s_cap.get("new")["basis"] == "installation"
        # Retain idempotence when pending or abandoned
        assert s_cap.retain("new", "b1", 99, 99)["slot_id"] == 4
        assert s_cap.retain("audit", "b1", 99, 99)["pending"] is False
        # When all 3 slots are pending, retain of a 4th raises OSError
        s_cap._save({f"p{i}": {"pending": True} for i in range(3)})
        with pytest.raises(OSError, match="capacity reached"):
            s_cap.retain("p4", "b1", 4, 4)


def test_co1_store_pending_finish_verification_rules(tmp_path, monkeypatch):
    # 5. state(), pending(), and finish() verification rules
    now_w = [1000.0]
    s_fin = CleanupObligations(tmp_path / "fin_dir", wall_clock=lambda: now_w[0])
    s_fin.bridge_id = "br-live"
    assert s_fin.finish("unknown") is None
    assert s_fin.pending() is False and s_fin.pending("unknown") is False

    s_fin.retain("other-br", "br-other", 1, 50)
    assert s_fin.pending() is False and s_fin.pending("other-br") is True
    s_fin.retain("inst-job", "br-live", 2, 51, basis="installation")
    s_fin.retain("proc-job", "br-live", 3, 52, process={"pid": 52}, lifetime={"pid": 52})
    assert s_fin.pending() is True

    # state() precedence: observation (!= 'unknown') -> lifetime -> pid_state == 'dead' -> 'unknown'
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "owned_process_state", lambda p: "mismatch")
        mp.setattr(cleanup_obligations, "process_lifetime_state", lambda lt: pytest.fail("observation decided"))
        assert CleanupObligations.state({"observation": {"pid": 1}, "lifetime": {"pid": 1}}) == "mismatch"

        mp.setattr(cleanup_obligations, "owned_process_state", lambda p: "unknown")
        mp.setattr(cleanup_obligations, "process_lifetime_state", lambda lt: "alive")
        assert CleanupObligations.state({"observation": {"pid": 1}, "lifetime": {"pid": 1}}) == "alive"

        mp.setattr(cleanup_obligations, "pid_state", lambda pid: "alive")
        assert CleanupObligations.state({"pid": 55}) == "unknown"  # occupied PID without identity cannot prove alive!
        mp.setattr(cleanup_obligations, "pid_state", lambda pid: "dead")
        assert CleanupObligations.state({"pid": 55}) == "dead"
        assert CleanupObligations.state({"pid": None}) == "unknown"

        # finish(): owner_release refused unless basis == 'installation'; live or state == 'alive' refuses even abandon!
        with pytest.raises(ValueError, match="Only the bridge"):
            s_fin.finish("proc-job", owner_release=True)
        with pytest.raises(ValueError, match="unverified"):
            s_fin.finish("proc-job", abandon=True)  # state is 'alive' from lifetime mock!
        with pytest.raises(ValueError, match="unverified"):
            s_fin.finish("inst-job", owner_release=True, live=True)

        # installation owner_release succeeds when not live & not state == 'alive'
        mp.setattr(cleanup_obligations, "pid_state", lambda pid: "unknown")
        done_inst = s_fin.finish("inst-job", owner_release=True)
        assert done_inst["pending"] is False and done_inst["verified_at"] == 1000.0
        # Idempotent finish on non-pending record
        assert s_fin.finish("inst-job") == done_inst

        # Operator abandonment when state is 'unknown'
        mp.setattr(cleanup_obligations, "process_lifetime_state", lambda lt: "unknown")
        now_w[0] = 2000.0
        ab_proc = s_fin.finish("proc-job", abandon=True)
        assert ab_proc["pending"] is False and ab_proc["abandoned"]["at"] == 2000.0


class CleanupObligationsStateMachine(RuleBasedStateMachine):
    """Stateful verification of CleanupObligations retention, aging, and bounds."""

    def __init__(self) -> None:
        super().__init__()
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.now = 1_700_000_000.0
        self.store = CleanupObligations(self._tmp.name, wall_clock=lambda: self.now, sleep=lambda _s: None)
        self.store.bridge_id = "br-1"
        self.model: dict[str, tuple[str, float]] = {}  # id -> ("pending" | "verified" | "abandoned", at)

    def teardown(self) -> None:
        self._tmp.cleanup()

    @rule(idx=st.integers(min_value=1, max_value=8), install_basis=st.booleans())
    def retain_item(self, idx: int, install_basis: bool) -> None:
        ident = f"job-{idx}"
        rec = self.store.retain(ident, "br-1", idx, 0, basis="installation" if install_basis else None)
        prev = self.model.get(ident)
        if prev is not None and prev[0] in ("pending", "abandoned"):
            # retain() returns existing pending or abandoned record before lazy _retained() pruning.
            assert rec["pending"] is (prev[0] == "pending")
            return
        assert rec["pending"] is True
        for k, (st_k, at_k) in list(self.model.items()):
            if k != ident and st_k != "pending" and self.now - at_k > AUDIT_RETENTION_SECONDS:
                self.model.pop(k, None)
        self.model[ident] = ("pending", self.now)

    @rule(idx=st.integers(min_value=1, max_value=8), abandon=st.booleans())
    def finish_item(self, idx: int, abandon: bool) -> None:
        ident = f"job-{idx}"
        cur = self.store.get(ident)
        if cur is None or not cur["pending"]:
            return
        if abandon:
            res = self.store.finish(ident, abandon=True)
            assert res["pending"] is False and res.get("abandoned")
            next_state = ("abandoned", self.now)
        elif cur.get("basis") == "installation":
            res = self.store.finish(ident, owner_release=True)
            assert res["pending"] is False and "verified_at" in res
            next_state = ("verified", self.now)
        else:
            return
        for k, (st_k, at_k) in list(self.model.items()):
            if k != ident and st_k != "pending" and self.now - at_k > AUDIT_RETENTION_SECONDS:
                self.model.pop(k, None)
        self.model[ident] = next_state

    @rule(days=st.sampled_from([1, 15, 31]))
    def advance_days(self, days: int) -> None:
        self.now += days * 86400.0

    @invariant()
    def disk_and_memory_invariants(self) -> None:
        assert set(self.store.records) == set(self.model)
        if self.store.path.exists():
            assert self.store.path.stat().st_size <= cleanup_obligations._MAX_STORE_BYTES
            reloaded = CleanupObligations(self.store.path.parent)
            assert reloaded.records == self.store.records
        for ident, rec in self.store.records.items():
            assert type(rec["pending"]) is bool
            assert rec["pending"] is (self.model[ident][0] == "pending")


TestCleanupObligationsStateful = CleanupObligationsStateMachine.TestCase
TestCleanupObligationsStateful.settings = settings(max_examples=30, stateful_step_count=20, deadline=None)


# ---------------------------------------------------------------------------
# SN1-SN2: SaveNames Contracts (_save_slot_from_display_name & load_retry_args)
# ---------------------------------------------------------------------------


def test_sn1_save_slot_from_display_name_and_load_retry_args():
    # 1. Lossless [a-z0-9]+(?:-[a-z0-9]+)* up to 72 chars vs 73 chars, NFC folding, slug truncation, empty fallback
    assert _save_slot_from_display_name("day-3-morning") == "named-day-3-morning"
    exact_72 = "a" * 72
    assert _save_slot_from_display_name(exact_72) == "named-" + exact_72
    over_73 = "a" * 73
    assert _save_slot_from_display_name(over_73).startswith("namedh-" + "a" * 38 + "-")

    # Trailing hyphen stripped after 38-char slug slice!
    hyphen_at_38 = "a" * 37 + " bbb"
    alias_h = _save_slot_from_display_name(hyphen_at_38)
    assert alias_h.startswith("namedh-" + "a" * 37 + "-") and "--" not in alias_h

    # Empty / None / punctuation-only -> "checkpoint" slug, distinct hashes!
    assert _save_slot_from_display_name("").startswith("namedh-checkpoint-")
    assert _save_slot_from_display_name(None) == _save_slot_from_display_name("")  # type: ignore[arg-type]
    assert _save_slot_from_display_name("!!!") != _save_slot_from_display_name("???")
    assert _save_slot_from_display_name("!!!") .startswith("namedh-checkpoint-")

    # NFC equivalence & case/whitespace/diacritic distinction
    assert _save_slot_from_display_name("é") == _save_slot_from_display_name("e\u0301")
    assert _save_slot_from_display_name("Kelvin") == _save_slot_from_display_name("Kelvin")
    assert _save_slot_from_display_name("Đường sắt") != _save_slot_from_display_name("Đường sặt")
    assert _save_slot_from_display_name("checkpoint") != _save_slot_from_display_name("Checkpoint")
    assert _save_slot_from_display_name("checkpoint") != _save_slot_from_display_name(" checkpoint ")

    # 2. load_identity & load_retry_args
    assert LOAD_ARGUMENT_KEYS == frozenset({"slot", "name_derived", "display_name", "other"})
    for bad in (None, [], "1-1", {"slot": "1-1", "extra": 1}, {"slot": ""}, {"slot": "   "}, {"slot": 123}):
        assert load_identity(bad) is None

    assert load_identity({"slot": "1-1"}) == "1-1"
    assert load_retry_args({"slot": "1-1"}) == {"slot": "1-1"}
    assert load_retry_args({"slot": "1-1", "other": True}) == {"slot": "1-1", "other": True}
    assert load_retry_args({"slot": "1-1", "other": False}) == {"slot": "1-1"}
    assert load_retry_args({"slot": "1-1", "name_derived": False}) == {"slot": "1-1"}

    # name_derived=True without display_name vs matching display_name vs mismatched/non-str display_name
    camp_slot = _save_slot_from_display_name("Camp Fire")
    assert load_retry_args({"slot": camp_slot, "name_derived": True}) == {"slot": camp_slot, "name_derived": True}
    assert load_retry_args({"slot": camp_slot, "name_derived": True, "display_name": "Camp Fire", "other": True}) == {
        "slot": camp_slot,
        "name_derived": True,
        "other": True,
    }
    assert load_retry_args({"slot": camp_slot, "name_derived": True, "display_name": "Wrong Name"}) == {}
    assert load_retry_args({"slot": camp_slot, "name_derived": True, "display_name": 123}) == {}

    # Bare shared quick-load {"other": True} vs rejected combinations
    assert load_retry_args({"other": True}) == {"other": True}
    assert load_retry_args({"other": False}) == {}
    assert load_retry_args({"other": 1}) == {}
    assert load_retry_args({"other": True, "name_derived": True}) == {}
    assert load_retry_args("not-a-dict") == {}


# ---------------------------------------------------------------------------
# SS1-SS5: SaveScan Contracts (Patterns, Archive Budgets, Symlinks, Concurrency)
# ---------------------------------------------------------------------------


def test_ss1_patterns_classify_save_scan_pattern_printable_snippet_sca():
    # 1. classify_save_scan_pattern, printable_snippet & scan_save_bytes
    for cls_name in SAVE_SCAN_SHIM_CLASSES:
        assert classify_save_scan_pattern(cls_name) == "current"
    for cur_p in ("vnflight", "VNFLIGHT", "vnf_"):
        assert classify_save_scan_pattern(cur_p) == "current"
    for leg_p in ("llm_", "llm_player"):
        assert classify_save_scan_pattern(leg_p) == "legacy"
    assert classify_save_scan_pattern("custom_pat") == "other"
    assert len(SAVE_SCAN_PATTERNS) == 5 + len(SAVE_SCAN_SHIM_CLASSES)

    snip = printable_snippet(b"\x00\x01hello_vnflight_world\x7f", 8, 8)
    assert "..hello_vnflight_world." == snip

    matches = scan_save_bytes(b"vnflight " * 50, entry="<raw>", patterns=("vnflight", "", "custom_absent"), max_snippets=2)
    assert len(matches) == 1 and matches[0]["count"] == 50 and len(matches[0]["snippets"]) == 2
    assert matches[0]["category"] == "current"


def test_ss1_raw_and_zip_save_file_budgets_and_cancellation(tmp_path, monkeypatch):
    import io

    p_clean = tmp_path / "clean.save"
    p_clean.write_bytes(b"ordinary renpy save payload")
    r_clean = scan_save_file(p_clean)
    assert r_clean["risk"] == "none" and r_clean["complete"] is True and r_clean["categories"] == []

    p_corrupt_zip = tmp_path / "corrupt.save"
    p_corrupt_zip.write_bytes(b"PK\x03\x04broken directory without central header")
    r_cz = scan_save_file(p_corrupt_zip)
    assert r_cz["risk"] == "incomplete" and r_cz["complete"] is False and any("unreadable ZIP archive" in w for w in r_cz["warnings"])

    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "SAVE_SCAN_RAW_LIMIT", 10)
        p_big_raw = tmp_path / "big_raw.save"
        p_big_raw.write_bytes(b"x" * 11)
        r_br = scan_save_file(p_big_raw)
        assert r_br["risk"] == "incomplete" and r_br["complete"] is False and "skipped <raw>: 11 bytes" in r_br["warnings"][0]

    r_missing = scan_save_file(tmp_path / "does_not_exist.save")
    assert r_missing["risk"] == "error" and r_missing["complete"] is False and r_missing["error"]

    z_path = tmp_path / "archive.save"
    with zipfile.ZipFile(z_path, "w") as zf:
        zf.writestr("0_big", b"a" * 30)
        zf.writestr("1_match", b"vnflight and llm_player")
        zf.writestr("2_extra", b"VNFBridgeClient")
    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "SAVE_SCAN_ENTRY_LIMIT", 25)
        r_skip = scan_save_file(z_path)
        assert r_skip["risk"] == "possible_shim_reference" and r_skip["complete"] is False
        assert r_skip["categories"] == ["current", "legacy"] and any("skipped 0_big" in w for w in r_skip["warnings"])

    for limit_attr, val in (("SAVE_SCAN_ARCHIVE_LIMIT", 8), ("SAVE_SCAN_MEMBER_LIMIT", 2)):
        with monkeypatch.context() as mp:
            mp.setattr(save_scan, limit_attr, val)
            p_lim = tmp_path / f"lim_{limit_attr}.save"
            for count in (2, 3):
                with zipfile.ZipFile(p_lim, "w") as zf:
                    for i in range(count):
                        zf.writestr(str(i), b"abcd")
                row = scan_save_file(p_lim)
                assert row["complete"] is (count == 2) and row["risk"] == ("none" if count == 2 else "incomplete")

    p_dishonest = tmp_path / "dishonest.save"
    with zipfile.ZipFile(p_dishonest, "w") as zf:
        zf.writestr("lied", b"a")
    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "SAVE_SCAN_ENTRY_LIMIT", 3)
        mp.setattr(zipfile.ZipFile, "open", lambda _self, _info, *_a, **_kw: io.BytesIO(b"abcdef"))
        r_lied = scan_save_file(p_dishonest)
        assert not r_lied["complete"] and any("stopped at lied: more than 3 bytes" in w for w in r_lied["warnings"])

    cancelled = threading.Event()
    seen_entries: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "scan_save_bytes", lambda blob, *, entry, **_kw: (seen_entries.append(entry), cancelled.set(), [])[2])
        with pytest.raises(save_scan._ScanCancelled):
            scan_save_file(z_path, _cancelled=cancelled)
    assert seen_entries == ["0_big"]


def test_ss1_iter_save_files_junctions_and_scan_summary_formatting(tmp_path, monkeypatch):
    p_clean = tmp_path / "clean.save"
    p_clean.write_bytes(b"ordinary renpy save payload")
    r_clean = scan_save_file(p_clean)
    p_corrupt_zip = tmp_path / "corrupt.save"
    p_corrupt_zip.write_bytes(b"PK\x03\x04broken directory without central header")
    r_cz = scan_save_file(p_corrupt_zip)
    r_missing = scan_save_file(tmp_path / "does_not_exist.save")
    z_path = tmp_path / "archive.save"
    with zipfile.ZipFile(z_path, "w") as zf:
        zf.writestr("0_big", b"a" * 30)
        zf.writestr("1_match", b"vnflight and llm_player")
        zf.writestr("2_extra", b"VNFBridgeClient")
    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "SAVE_SCAN_ENTRY_LIMIT", 25)
        r_skip = scan_save_file(z_path)

    tree_dir = tmp_path / "tree"
    sub_dir = tree_dir / "nested"
    sub_dir.mkdir(parents=True)
    (tree_dir / "root.SAVE").write_bytes(b"clean")
    (tree_dir / "ignore.txt").write_bytes(b"txt")
    (sub_dir / "child.save").write_bytes(b"clean")
    assert iter_save_files(tree_dir / "root.SAVE") == [tree_dir / "root.SAVE"] and iter_save_files(tree_dir / "ignore.txt") == []
    assert iter_save_files(tree_dir, recursive=False) == [tree_dir / "root.SAVE"]
    assert iter_save_files(tree_dir, recursive=True) == sorted([tree_dir / "root.SAVE", sub_dir / "child.save"])

    if sys.platform == "win32":
        import subprocess
        loop_j = tree_dir / "loop_junction"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(loop_j), str(tree_dir)], check=True, capture_output=True)
        try:
            assert iter_save_files(tree_dir, recursive=True) == sorted([tree_dir / "root.SAVE", sub_dir / "child.save"])
        finally:
            os.rmdir(loop_j)

    errs: list[dict[str, str]] = []
    with monkeypatch.context() as mp:
        mp.setattr(save_scan.os, "scandir", lambda _f: (_ for _ in ()).throw(PermissionError("denied")))
        assert iter_save_files(tree_dir, errors=errs) == []
    assert len(errs) == 1 and "denied" in errs[0]["error"]

    assert "No .save files found in the folders that could be read." in format_save_scan_results(tree_dir, [], errs)
    assert "No .save files found." in format_save_scan_results(tree_dir, [])
    assert "No vnflight/vnf/llm shim references found." in format_save_scan_results(tree_dir, [r_clean])
    txt_part = format_save_scan_results(tree_dir, [r_cz])
    assert "Partly scanned" in txt_part and "in the parts that were scanned." in txt_part

    custom_row = {"name": "custom.save", "matches": [{"entry": "log", "pattern": "mystery", "category": "mystery_cat", "count": 2, "snippets": ["snip1"]}], "warnings": ["warn1"], "error": None}
    sum_mix = summarize_save_scan_results([r_skip, r_missing, custom_row], errs)
    assert sum_mix["count"] == 3 and sum_mix["possible_shim_coupled"] == 2 and sum_mix["errors"] == 2
    assert sum_mix["current_vnflight"] == 1 and sum_mix["legacy_llm"] == 1 and sum_mix["other"] == 1
    assert sum_mix["partly_scanned"] == 2 and sum_mix["incomplete"] is True
    txt_mix = format_save_scan_results(tree_dir, [r_skip, r_missing, custom_row], errs)
    assert "Unreadable saves: 1" in txt_mix and "Unreadable folders (not scanned): 1" in txt_mix
    assert "! archive.save" in txt_mix and "? does_not_exist.save" in txt_mix and "...snip1..." in txt_mix


def test_ss1_patterns_scenario_a():
    assert SAVE_SCAN_RAW_LIMIT == SAVE_SCAN_ENTRY_LIMIT
    assert SAVE_SCAN_ARCHIVE_LIMIT > SAVE_SCAN_ENTRY_LIMIT
    assert SAVE_SCAN_MEMBER_LIMIT == 256


def test_ss2_bounded_save_scan_concurrency_prefixes_errors_and_timeouts(tmp_path, monkeypatch):
    cap = threading.BoundedSemaphore(1)
    monkeypatch.setattr(save_scan, "_scan_capacity", cap)

    # 1. UNC & Windows device path prefixes refused before touching disk
    for remote in ("//server/share/saves", r"\\server\share\saves", r"\??\C:\saves", "/??/C:/saves"):
        rej = bounded_save_scan(Path(remote)) if not remote.startswith("//") else bounded_save_scan(remote)  # type: ignore[arg-type]
        assert rej["error"] == "invalid_arguments" and rej["incomplete"] is True

    # 2. Missing path & worker exception release semaphore cleanly
    assert bounded_save_scan(tmp_path / "absent")["error"] == "path_not_found"

    class BadRoot:
        def __str__(self) -> str:
            return "owned-bad-root"

        def exists(self) -> bool:
            raise OSError("disk read fault")

    err_res = bounded_save_scan(BadRoot())  # type: ignore[arg-type]
    assert err_res["error"] == "save_scan_failed" and err_res["incomplete"] is True and "disk read fault" in err_res["message"]

    # 3. Single-worker busy refusal while timed-out worker awaits cancellation point, then clean recovery
    scan_dir = tmp_path / "saves"
    scan_dir.mkdir()
    for name in ("a.save", "b.save"):
        (scan_dir / name).write_bytes(b"clean save")
    release = threading.Event()
    entered = threading.Event()
    calls: list[str] = []
    orig_scan = save_scan.scan_save_file

    def gated_scan(path: Path, **kw: Any) -> dict[str, Any]:
        calls.append(path.name)
        entered.set()
        assert release.wait(3.0)
        return orig_scan(path, **kw)

    ticks = iter((0.0, 1.0))

    def clock() -> float:
        # The budget runs out only after the worker has reached the first file.
        now = next(ticks)
        if now:
            assert entered.wait(10.0)
        return now

    ctx = HandlerContext(object())  # type: ignore[arg-type]
    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "scan_save_file", gated_scan)
        try:
            timed_out = bounded_save_scan(scan_dir, timeout=0.01, clock=clock)
            assert timed_out["error"] == "save_scan_timed_out" and timed_out["incomplete"] is True
            assert "results" not in timed_out
            for _ in range(4):
                assert handle_save_scan(ctx, {"path": str(scan_dir)})["error"] == "save_scan_busy"
        finally:
            release.set()
            assert cap.acquire(timeout=3.0)
            cap.release()
    assert calls == ["a.save"]  # cancelled before b.save!
    ok_res = handle_save_scan(ctx, {"path": str(scan_dir)})
    assert ok_res["count"] == 2 and "error" not in ok_res


def test_so_store_hexdigest_sha256_encode_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import errno
    from vnflight.jsonl_store import _stage_owner_tag
    import hashlib
    expected_tag = hashlib.sha256(
        json.dumps({"boot": "windows:99", "created_at": 12.5, "pid": 7}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    with monkeypatch.context() as mp:
        mp.setattr(jsonl_store, "boot_identity", lambda: "windows:99")
        mp.setattr(jsonl_store, "read_owned_process", lambda _pid: {"pid": 7, "created_at": 12.5})
        t1 = _stage_owner_tag(7)
    assert t1 == expected_tag

    # 2. cleanup_stages: follow_symlinks=False check & continue (not break) past alive pids
    unlinked: list[str] = []

    class FakeStageEntry:
        def __init__(self, name: str, *, regular: bool, target_file: bool = True):
            self.name = name
            self.path = str(tmp_path / name)
            self._regular = regular
            self._target_file = target_file

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return self._target_file if follow_symlinks else self._regular

    stage_entries = [
        FakeStageEntry(".seal-v2-10-unknown-aaa", regular=False, target_file=True),
        FakeStageEntry(".seal-v2-11-unknown-bbb", regular=True),
        FakeStageEntry(".seal-v2-12-unknown-ccc", regular=True),
    ]
    with monkeypatch.context() as mp:
        mp.setattr(jsonl_store.os, "scandir", lambda _d: stage_entries)
        mp.setattr(jsonl_store, "pid_state", lambda pid: "alive" if pid == 11 else "dead")
        mp.setattr(jsonl_store.os, "unlink", unlinked.append)
        JsonlStore.cleanup_stages(tmp_path)
    assert unlinked == [str(tmp_path / ".seal-v2-12-unknown-ccc")]

    # 3. publish: non-(5, 32) OSError raises immediately without sleeping even before deadline
    with monkeypatch.context() as mp:
        mp.setattr(jsonl_store.os, "replace", lambda _s, _t: (_ for _ in ()).throw(OSError(errno.EINVAL, "bad")))
        with pytest.raises(OSError):
            JsonlStore.publish(
                tmp_path / "a",
                tmp_path / "b",
                clock=lambda: 10.0,
                sleep=lambda _dt: pytest.fail("must not sleep on non-sharing OSError"),
            )

    # 4. repair_tail: boundary == 0 (leading '\n' preserved) and >16KB multi-chunk valid JSON without trailing '\n'
    p_b0 = tmp_path / "b0.jsonl"
    p_b0.write_bytes(b"\n{torn")
    JsonlStore(p_b0).repair_tail()
    assert p_b0.read_bytes() == b"\n"


def test_so_store_write_bytes_encode_repair(tmp_path: Path):
    p_big = tmp_path / "big.jsonl"
    big_key = "k" + ("1" * 9000)
    big_val = "2" * 8000
    p_big.write_bytes(('{"' + big_key + '":"' + big_val + '"}').encode("utf-8"))
    JsonlStore(p_big).repair_tail()
    raw_big = p_big.read_bytes()
    assert raw_big.endswith(b"\n") and json.loads(raw_big.decode("utf-8")) == {big_key: big_val}

    # 5. missing_suffix: start == 0, start > 0 mid-line vs newline boundary, and KMP fallback depth >= 3
    p_small = tmp_path / "small.jsonl"
    p_small.write_bytes(b'{"a":1}\n')
    assert JsonlStore(p_small).missing_suffix('{"a":1}\n{"b":2}\n') == '{"b":2}\n'

    p_mid = tmp_path / "mid.jsonl"
    p_mid.write_bytes(('XXXX{"a":1}' + os.linesep).encode("utf-8"))
    assert JsonlStore(p_mid).missing_suffix('{"a":1}\n') == '{"a":1}\n'

    p_nl = tmp_path / "nl.jsonl"
    p_nl.write_bytes(('{"p":1}' + os.linesep + '{"a":1}' + os.linesep).encode("utf-8"))
    assert JsonlStore(p_nl).missing_suffix('{"a":1}\n') == ""

    p_kmp = tmp_path / "kmp.jsonl"
    ra, rb, rc = '{"v":"A"}', '{"v":"B"}', '{"v":"C"}'
    p_kmp.write_bytes(("\n".join([ra, ra, ra, rb, ra, ra, ra, ra, rb]) + "\n").encode("utf-8"))
    kmp_batch = "\n".join([ra, ra, ra, rb, ra, ra, ra, ra, rc]) + "\n"
    assert JsonlStore(p_kmp).missing_suffix(kmp_batch) == "\n".join([ra, ra, ra, ra, rc]) + "\n"


def test_so_store_max_bytes_load_fit_equality_short(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # --- CleanupObligations exact boundaries ---
    # 1. Exact _MAX_STORE_BYTES load & _fit boundary equality (short-circuits before _abandoned_at sort!)
    exact_payload = json.dumps({"version": 1, "records": {"d1": {"pending": False}, "p1": {"pending": True}}})
    exact_dir = tmp_path / "exact_co"
    exact_dir.mkdir()
    (exact_dir / "cleanup_obligations.json").write_text(exact_payload, encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "_MAX_STORE_BYTES", len(exact_payload))
        loaded_co = CleanupObligations(exact_dir)
        assert set(loaded_co.records) == {"d1", "p1"}
        # _fit at exact limit short-circuits before sorting disposable items and neither evicts d1 nor refuses all-pending!
        with monkeypatch.context() as mp_fast:
            mp_fast.setattr(cleanup_obligations, "_abandoned_at", lambda _r: pytest.fail("must short-circuit at <= _MAX_STORE_BYTES"))
            kept_recs, kept_pay = CleanupObligations._fit(loaded_co.records, keep=())
        assert set(kept_recs) == {"d1", "p1"} and len(kept_pay) == len(exact_payload)
        all_pend = {"d1": {"pending": True}, "p1": {"pending": True}}
        all_pay = json.dumps({"version": 1, "records": all_pend})
        mp.setattr(cleanup_obligations, "_MAX_STORE_BYTES", len(all_pay))
        fit_pend, _ = CleanupObligations._fit(all_pend, keep=())
        assert set(fit_pend) == {"d1", "p1"}

        # Evicting 1 of 2 disposable rows hits exact bound without evicting the 2nd disposable row!
        two_disp = {"a_keep": {"pending": False, "abandoned": {"at": 10.0, "last_observation": None, "reason": "r"}}, "v_drop": {"pending": False, "verified_at": 20.0}}
        target_after_one = len(json.dumps({"version": 1, "records": {"a_keep": two_disp["a_keep"]}}))
        mp.setattr(cleanup_obligations, "_MAX_STORE_BYTES", target_after_one)
        fit_two, _ = CleanupObligations._fit(two_disp, keep=())
        assert set(fit_two) == {"a_keep"}

    # 2. _save nested missing parents (parents=True) + second save (exist_ok=True) + independent path/parent link checks
    deep_co = CleanupObligations(tmp_path / "deep_p1" / "deep_p2")
    deep_co.retain("j1", "b1", 1, 10)
    deep_co.retain("j2", "b1", 2, 11)
    assert set(deep_co.records) == {"j1", "j2"}
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "is_path_link", lambda p: Path(p) == deep_co.path)
        with pytest.raises(OSError, match="link"):
            deep_co._save({})
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "is_path_link", lambda p: Path(p) == deep_co.path.parent)
        with pytest.raises(OSError, match="link"):
            deep_co._save({})

    # 3. finish() unverified 'unknown' refuses when owner_release=False, abandon=False; 'mismatch' and 'dead' verify!
    fin_co = CleanupObligations(tmp_path / "fin_exact", wall_clock=lambda: 500.0)
    fin_co.retain("u_job", "b1", 1, 10, process={"pid": 10})
    fin_co.retain("m_job", "b1", 2, 11, process={"pid": 11})
    with monkeypatch.context() as mp:
        mp.setattr(cleanup_obligations, "owned_process_state", lambda _p: "unknown")
        mp.setattr(cleanup_obligations, "pid_state", lambda _pid: "alive")
        with pytest.raises(ValueError, match="unverified"):
            fin_co.finish("u_job")
        mp.setattr(cleanup_obligations, "owned_process_state", lambda _p: "mismatch")
        res_m = fin_co.finish("m_job")
        assert res_m["pending"] is False and res_m["verified_at"] == 500.0
        # Calling finish again on non-pending returns deepcopy without error
        assert fin_co.finish("m_job")["pending"] is False


def test_so_store_printable_snippet_byte_trailing_window_empty(tmp_path: Path):
    from vnflight.save_scan import (
        SAVE_SCAN_ENTRY_LIMIT,
        SAVE_SCAN_RAW_LIMIT,
        format_save_scan_results,
        iter_save_files,
        printable_snippet,
        scan_save_bytes,
        scan_save_file,
        summarize_save_scan_results,
    )

    # --- save_scan exact boundaries ---
    # 1. printable_snippet 48-byte trailing window, empty pattern skip, max_snippets exact cap
    snip = printable_snippet(b"A" * 10 + b"vnflight" + b"Z" * 48 + b"Q" * 10, 10, 8)
    assert snip.endswith("Z" * 48) and "Q" not in snip
    assert scan_save_bytes(b"hello vnflight", entry="e", patterns=("", "vnflight"))[0]["pattern"] == "vnflight"
    m_many = scan_save_bytes(b"vnflight " * 5, entry="e", patterns=("vnflight",), max_snippets=2)
    assert m_many[0]["count"] == 5 and len(m_many[0]["snippets"]) == 2
    m_one = scan_save_bytes(b"vnflight", entry="e", patterns=("vnflight",), max_snippets=2)
    assert m_one[0]["count"] == 1 and len(m_one[0]["snippets"]) == 1

    # 2. Exact SAVE_SCAN_ENTRY_LIMIT & SAVE_SCAN_RAW_LIMIT equality + fallback category classification
    lim_dir = tmp_path / "lim_saves"
    lim_dir.mkdir()


def test_so_store_write_bytes_zipfile_writestr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from vnflight.save_scan import (
        SAVE_SCAN_ENTRY_LIMIT,
        SAVE_SCAN_RAW_LIMIT,
        format_save_scan_results,
        iter_save_files,
        printable_snippet,
        scan_save_bytes,
        scan_save_file,
        summarize_save_scan_results,
    )
    lim_dir = tmp_path / "lim_saves"
    lim_dir.mkdir()
    raw_eq = lim_dir / "raw_eq.save"
    raw_eq.write_bytes(b"_vnf_x" + b"a" * 14)  # 20 bytes
    zip_eq = lim_dir / "zip_eq.save"
    import zipfile
    with zipfile.ZipFile(zip_eq, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("log", b"_vnf_y" + b"b" * 14)  # 20 bytes
    with monkeypatch.context() as mp:
        mp.setattr(save_scan, "SAVE_SCAN_RAW_LIMIT", 20)
        mp.setattr(save_scan, "SAVE_SCAN_ENTRY_LIMIT", 20)
        r_raw = scan_save_file(raw_eq)
        r_zip = scan_save_file(zip_eq)
        assert r_raw["complete"] is True and r_raw["matches"] and not r_raw["warnings"]
        assert r_zip["complete"] is True and r_zip["matches"] and not r_zip["warnings"]
        mp.setattr(save_scan, "scan_save_bytes", lambda *_a, **_k: [{"entry": "<raw>", "pattern": "vnflight", "category": "", "count": 1, "snippets": []}])
        assert scan_save_file(raw_eq)["categories"] == ["current"]


def test_so_store_iter_save_files_save_directory_skipped_non(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from vnflight.save_scan import (
        SAVE_SCAN_ENTRY_LIMIT,
        SAVE_SCAN_RAW_LIMIT,
        format_save_scan_results,
        iter_save_files,
        printable_snippet,
        scan_save_bytes,
        scan_save_file,
        summarize_save_scan_results,
    )

    # 3. iter_save_files: .save directory skipped in non-recursive mode, unreadable subfolder continue, symlink/reparse & stat OSError continue
    iter_dir = tmp_path / "iter_saves"
    iter_dir.mkdir()
    (iter_dir / "0_subdir.save").mkdir()
    real_sv = iter_dir / "1_real.save"
    real_sv.write_bytes(b"ok")
    assert iter_save_files(iter_dir, recursive=False) == [real_sv]

    class FakeScanEntry:
        def __init__(self, name: str, path: Path, *, is_d: bool, sym_dir: bool = False, tag: int = 0, err: bool = False):
            self.name = name
            self.path = str(path)
            self._is_d = is_d
            self._sym_dir = sym_dir
            self._tag = tag
            self._err = err

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            if self._err:
                raise OSError("stat failed")
            return self._sym_dir if follow_symlinks else self._is_d

        def is_symlink(self) -> bool:
            return False

        def stat(self, *, follow_symlinks: bool = True) -> Any:
            return type("St", (), {"st_reparse_tag": 0 if follow_symlinks else self._tag})()

    sub_good = iter_dir / "sub_good"
    sub_good.mkdir()
    sub_sv = sub_good / "found.save"
    sub_sv.write_bytes(b"ok")
    sub_bad = iter_dir / "sub_bad"
    sub_bad.mkdir()
    sub_junc = iter_dir / "sub_junc"
    sub_junc.mkdir()
    (sub_junc / "junc.save").write_bytes(b"skip")

    fake_map = {
        str(iter_dir): [
            FakeScanEntry("0_err.save", iter_dir / "0_err.save", is_d=False, err=True),
            FakeScanEntry("0_symdir.save", real_sv, is_d=False, sym_dir=True),
            FakeScanEntry("sub_junc", sub_junc, is_d=True, tag=0xA0000003),
            FakeScanEntry("sub_good", sub_good, is_d=True),
            FakeScanEntry("sub_bad", sub_bad, is_d=True),
        ],
        str(sub_good): [FakeScanEntry("found.save", sub_sv, is_d=False)],
    }

    def fake_scandir(folder: Any) -> Any:
        key = str(folder)
        if key == str(sub_bad):
            raise OSError("permission denied")
        return fake_map[key]

    errs_list: list[dict[str, str]] = []
    with monkeypatch.context() as mp:
        mp.setattr(save_scan.os, "scandir", fake_scandir)
        found_nonrec = iter_save_files(iter_dir, recursive=False, errors=errs_list)
        assert found_nonrec == [real_sv]
        errs_rec: list[dict[str, str]] = []
        found_rec = iter_save_files(iter_dir, recursive=True, errors=errs_rec)
        assert found_rec == [real_sv, sub_sv] and len(errs_rec) == 2


def test_so_store_bounded_save_scan_busy_incomplete_true_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from vnflight.save_scan import (
        SAVE_SCAN_ENTRY_LIMIT,
        SAVE_SCAN_RAW_LIMIT,
        format_save_scan_results,
        iter_save_files,
        printable_snippet,
        scan_save_bytes,
        scan_save_file,
        summarize_save_scan_results,
    )
    lim_dir = tmp_path / "lim_saves"

    # 4. bounded_save_scan busy incomplete=True & daemon=True worker thread
    daemon_flags: list[bool] = []
    orig_thread = save_scan.threading.Thread

    def spy_thread(*a: Any, **kw: Any) -> threading.Thread:
        t = orig_thread(*a, **kw)
        daemon_flags.append(t.daemon)
        return t

    with monkeypatch.context() as mp:
        mp.setattr(save_scan.threading, "Thread", spy_thread)
        bounded_save_scan(lim_dir)
    assert daemon_flags == [True]
    assert save_scan._scan_capacity.acquire(blocking=False)
    try:
        busy_d = bounded_save_scan(lim_dir)
        assert busy_d["error"] == "save_scan_busy" and busy_d["incomplete"] is True
    finally:
        save_scan._scan_capacity.release()

    # 5. summarize_save_scan_results & format_save_scan_results branch combinations
    raw_items = [
        {"name": "clean.save", "matches": [], "warnings": None, "error": None},
        {"name": "part.save", "matches": [], "warnings": None, "error": None},
        {"name": "warn_only.save", "matches": [], "warnings": ["skipped big"], "error": None},
        {"name": "err_warn.save", "matches": [], "warnings": None, "error": "corrupt"},
    ]
    s_only_err = summarize_save_scan_results([{"name": "e.save", "matches": [], "warnings": ["w"], "error": "io"}])
    assert "partly_scanned" not in s_only_err and s_only_err["errors"] == 1
    txt_err_only = format_save_scan_results(lim_dir, [{"name": "e.save", "matches": [], "warnings": None, "error": "io"}])
    assert "Unreadable saves: 1" in txt_err_only and "  error: io" in txt_err_only and "No vnflight/vnf/llm" not in txt_err_only

    s_fallback = summarize_save_scan_results([{"name": "m.save", "categories": [], "matches": [{"pattern": "vnflight", "category": "", "entry": "e", "count": 1, "snippets": ["s"]}], "warnings": ["w_m"], "error": None}])
    assert s_fallback["current_vnflight"] == 1 and s_fallback["partly_scanned"] == 1
    txt_mixed = format_save_scan_results(
        lim_dir,
        raw_items + [{"name": "risky.save", "categories": [], "matches": [{"pattern": "_vnf_", "category": "current", "entry": "e", "count": 1, "snippets": ["sn"]}], "warnings": None, "error": None}],
    )
    assert "Partly scanned (entries too large to read): 1" in txt_mixed
    assert "! risky.save" in txt_mixed and "? err_warn.save" in txt_mixed


def test_so_durability_release_wait_acquire_oserror():
    import threading
    from vnflight.durability import DurabilityWriter
    class _Owner:
        pass

    v_now = [10.0]
    in_backoff = threading.Event()
    release_backoff = threading.Event()

    def _controlled_backoff_wait(cond: threading.Condition, remaining: float) -> None:
        in_backoff.set()
        cond.release()
        try:
            release_backoff.wait(2.0)
        finally:
            cond.acquire()

    calls: list[float] = []
    def failing(_owner):
        calls.append(v_now[0])
        raise OSError("disk full")

    writer = DurabilityWriter(capacity=1000, clock=lambda: v_now[0], backoff_wait=_controlled_backoff_wait)
    owner = _Owner()
    with writer.batch() as head_ticket:
        writer.capture(failing, owner, (), {})
    assert head_ticket.created == 10.0
    try:
        assert in_backoff.wait(2.0)
        for _ in range(15):
            with writer.batch():
                writer.capture(lambda _o: True, owner, (), {})
        # Clock has not crossed retry_at (10.05), so traffic notifications must not trigger another failing() call.
        assert len(calls) == 1
        st_w = writer.status()
        assert st_w["pending"] == 16 and st_w["error"] == "disk full" and st_w["age"] == 0.0
        v_now[0] = 12.0
        assert writer.status()["age"] == 2.0
    finally:
        release_backoff.set()
        writer.close(timeout=0)

    attempts: list[float] = []
    waited_delays: list[float] = []
    def _advance_backoff(_cond: threading.Condition, remaining: float) -> None:
        waited_delays.append(round(remaining, 4))
        v_now[0] += remaining

    def flaky(_owner):
        attempts.append(round(v_now[0], 4))
        if len(attempts) < 3:
            raise OSError("transient")
        return True

    v_now[0] = 50.0
    w_flaky = DurabilityWriter(clock=lambda: v_now[0], backoff_wait=_advance_backoff)
    with w_flaky.batch() as ticket:
        w_flaky.capture(flaky, _Owner(), (), {})
    ticket.wait(3)
    w_flaky.close(timeout=1)
    assert attempts == [50.0, 50.05, 50.15] and waited_delays == [0.05, 0.1]


def test_so_durability_live_worker_thread_close_timeout():
    import threading
    from vnflight.durability import DurabilityWriter
    class _Owner:
        pass

    # 1b. Live worker thread close(timeout=0) lifecycle (event-synchronized, zero time.sleep!).
    err_recorded = threading.Event()
    entered_wait = threading.Event()

    def _park_wait(cond: threading.Condition, remaining: float) -> None:
        entered_wait.set()
        cond.wait(remaining)

    stuck = DurabilityWriter(backoff_wait=_park_wait)
    with stuck.batch():
        stuck.capture(lambda _o: (err_recorded.set(), (_ for _ in ()).throw(OSError("x")))[1], _Owner(), (), {})
    assert err_recorded.wait(2.0) and entered_wait.wait(2.0)
    assert stuck.status()["error"] == "x" and stuck.status()["age"] >= 0.0
    th = stuck._thread
    stuck.close(timeout=0)
    th.join(1.0)
    assert not th.is_alive()


def test_so_durability_kick_preserves_zero_virtual_clock_failed_at():
    from unittest.mock import patch
    from vnflight.durability import DurabilityWriter

    v_now = [0.0]
    writer = DurabilityWriter(clock=lambda: v_now[0])
    with patch("vnflight.durability.threading.Thread.start", side_effect=RuntimeError("worker unavailable")):
        with writer.batch():
            writer.capture(lambda _owner: True, None, (), {})
        first = writer.status()
        v_now[0] = 2.0
        writer.kick()
        second = writer.status()
        writer.close(timeout=0)
    assert first["age"] == 0.0 and second["age"] == 2.0
    assert first["failed_at"] == 0.0 and second["failed_at"] == 0.0


def test_so_mod_fetch_case_colliding_adapter_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import hashlib
    from vnflight import mod_fetch

    shim_p = tmp_path / "shim.rpy"
    shim_p.write_text("_vnf_shim_api = 8\n", encoding="utf-8")
    data = b"owned adapter fixture"
    digest = hashlib.sha256(data).hexdigest()
    for other in ("SAMPLE.rpy", "folder/SAMPLE.rpy", "Folder/sample.rpy"):
        for same_bytes in (False, True):
            first = "folder/sample.rpy" if "/" in other else "sample.rpy"
            mods = [
                {"file": first, "target": "vnf_first.rpy", "sha256": digest, "requires_shim_api": 0},
                {"file": other, "target": "vnf_second.rpy", "sha256": digest if same_bytes else "0" * 64, "requires_shim_api": 0},
            ]
            raw = json.dumps({"manifest_version": 1, "license": {"file": "LICENSE", "sha256": digest}, "games": {"fixture": {"mods": mods}}}).encode()
            dl_calls: list[str] = []
            monkeypatch.setattr(mod_fetch, "_mods_download", lambda url, *_a, _c=dl_calls, _r=raw: (_c.append(url), _r)[1])
            target_dir = tmp_path / f"snap_{hash((other, same_bytes))}"
            with pytest.raises(ValueError, match="Case-insensitive adapter file collision"):
                mod_fetch.fetch_mods_manifest("https://example.org/manifest.json", hashlib.sha256(raw).hexdigest(), target_dir, shim_path=shim_p)
            assert len(dl_calls) == 1 and not target_dir.exists()


from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    archive_retention as retention,
    bridge as bridge_mod,
    cli,
    diagnostics as diag_mod,
    lib,
    log_retention,
    owned_notes,
    session_runtime,
)
from vnflight.action_outcome import action_verdict
from vnflight.bridge import GameState, SlotManager, _DeadlineSocketReader
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError
from vnflight.format import build_wait_data, format_event
from vnflight.jsonl_store import JsonlStore
from vnflight.lib import ClientState, _launch_file_awaiting_claim, _load_config_with_error, cli_command_hint, generate_prompt
from vnflight.process_ownership import read_owned_process
from vnflight.reservations import Busy
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, reason_category
from inmem_bridge_helpers import _inmem_bridge_client


class _FalseyStream(io.StringIO):
    def __bool__(self) -> bool:
        return False


def _make_pending_slot(mgr: SlotManager, name: str):
    s = mgr.assign(name)
    g = mgr.get(s)
    g.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": name, "reset_generation": 0})
    return s, g


def test_so_archive_free_isolation_and_index_pinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1a. Slow slot journal does not block another free (failed_write=False & True) + index stays pinned until sealed slot in archive map
    _pending_slot = _make_pending_slot

    for failed_write in (False, True):
        iso_dir = tmp_path / f"iso_{failed_write}"
        iso_dir.mkdir()
        mgr = SlotManager(storage_dir=str(iso_dir))
        slow, slow_g = _pending_slot(mgr, "slow")
        fast, fast_g = _pending_slot(mgr, "fast")
        reading, reading_g = _pending_slot(mgr, "reading")
        entered, release = threading.Event(), threading.Event()
        real_copy = shutil.copyfileobj

        def _stalled(src, tgt, *a, sg=slow_g, en=entered, rel=release, fw=failed_write):
            if src.name == sg._transaction_log_path:
                en.set()
                assert rel.wait(5)
                if fw:
                    raise OSError("owned slow storage failure")
            return real_copy(src, tgt, *a)

        with monkeypatch.context() as mp:
            mp.setattr(shutil, "copyfileobj", _stalled)
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(mgr.free_with_status, slow)
                try:
                    assert entered.wait(5)
                    assert mgr.free_with_status(fast) == (True, None)
                    assert not fut.done()
                    assert mgr.get(reading) is reading_g and reading_g.get_action_transaction("reading")["transaction_state"] == "accepted"
                    assert mgr.get(slow) is slow_g and mgr.get_transaction_archive(fast) is fast_g
                finally:
                    release.set()
                assert fut.result(5) == ((False, "persistence_failed") if failed_write else (True, None))
        if failed_write:
            assert slow_g.lifecycle == "open" and slow_g.get_action_transaction("slow")["transaction_state"] == "accepted"
            assert mgr.free(slow)
        reading_g._durability.close()
        restored = SlotManager(storage_dir=str(iso_dir))
        for sl, nn in ((slow, "slow"), (fast, "fast")):
            assert restored.get_transaction_archive(sl).get_action_transaction(nn)["transaction_state"] == "failed"

    for reuse_stage in (False, True):
        for maint in ("compact", "prune"):
            pin_dir = tmp_path / f"pin_{reuse_stage}_{maint}"
            pin_dir.mkdir()
            mgr_p = SlotManager(storage_dir=str(pin_dir))
            for nm in ("older", "old"):
                prev_s, _ = _pending_slot(mgr_p, nm)
                assert mgr_p.free(prev_s)
            retained_before = set(mgr_p.transaction_archives)
            sl_p, g_p = _pending_slot(mgr_p, "pending")
            if reuse_stage:
                with monkeypatch.context() as mp:
                    mp.setattr(JsonlStore, "publish", lambda *_a: (_ for _ in ()).throw(PermissionError("owned replace refusal")))
                    assert mgr_p.free_with_status(sl_p) == (False, "persistence_failed")
                assert g_p._terminal_stage["archive_prepared"]
                assert mgr_p._compact_transaction_archive_index()
            mgr_p._MAX_TRANSACTION_ARCHIVES = 1
            en_p, rel_p = threading.Event(), threading.Event()
            orig_sup = g_p._supersede_inputs_locked
            with monkeypatch.context() as mp:
                mp.setattr(
                    g_p,
                    "_supersede_inputs_locked",
                    lambda *a, gp=g_p, sp=sl_p, mp_m=mgr_p, en=en_p, rel=rel_p, osup=orig_sup: (
                        en.set(),
                        rel.wait(5),
                        osup(*a),
                    )[2],
                )
                with ThreadPoolExecutor(max_workers=1) as pool:
                    fr_fut = pool.submit(mgr_p.free_with_status, sl_p)
                    try:
                        assert en_p.wait(5)
                        op_fn = mgr_p._compact_transaction_archive_index if maint == "compact" else mgr_p._prune_transaction_archives
                        with pytest.raises(Busy):
                            op_fn()
                        assert set(mgr_p.transaction_archives) == retained_before
                    finally:
                        rel_p.set()
                    assert fr_fut.result(5) == (True, None)
            assert mgr_p._compact_transaction_archive_index()
            rest_p = SlotManager(storage_dir=str(pin_dir))
            assert rest_p.get_transaction_archive(sl_p).get_action_transaction("pending")["transaction_state"] == "failed"


def test_so_slotmanager_arch_read_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pending_slot = _make_pending_slot

    for damaged in (False, True):
        ov_dir = tmp_path / f"ov_{damaged}"
        ov_dir.mkdir()
        with monkeypatch.context() as mp:
            mp.setattr(SlotManager, "_MAX_TRANSACTION_ARCHIVES", 2)
            mgr_o = SlotManager(storage_dir=str(ov_dir), load_archives=False)
            def _arch(owner: SlotManager, nm: str):
                s, g = _pending_slot(owner, nm)
                assert owner.free(s)
                return s, Path(g._transaction_log_path)
            old_s, j_path = _arch(mgr_o, "one")
            _arch(mgr_o, "two")
            with monkeypatch.context() as mp2:
                mp2.setattr(mgr_o, "_prune_transaction_archives", lambda: (_ for _ in ()).throw(Busy()))
                _arch(mgr_o, "three")
            if damaged:
                j_path.write_bytes(j_path.read_bytes() + b"not-json\n")
            before_b = j_path.read_bytes()
            orig_load = GameState._load_transaction_journal
            load_calls: list[str] = []
            with monkeypatch.context() as mp_ld:
                mp_ld.setattr(GameState, "_load_transaction_journal", lambda st, lc=load_calls, ol=orig_load: (lc.append(st._transaction_log_path), ol(st))[1])
                rest_o = SlotManager(storage_dir=str(ov_dir))
                assert not load_calls
                old_res = rest_o.get_transaction_archive(old_s)
                assert len(load_calls) == 1 and (old_res is None) is damaged
                assert rest_o.get_transaction_archive(old_s) is old_res
                assert len(load_calls) == 1
            rest_o._prune_transaction_archives()
            assert j_path.exists() is damaged
            if damaged:
                assert j_path.read_bytes() == before_b

    # Stalled archive read does not spawn duplicate readers or block manager lock
    st_dir = tmp_path / "stalled_arch"
    st_dir.mkdir()


def test_so_slotmanager_pending_slot_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pending_slot = _make_pending_slot
    st_dir = tmp_path / "stalled_arch"
    mgr_st = SlotManager(storage_dir=str(st_dir), load_archives=False)
    sl_st, _ = _pending_slot(mgr_st, "stalled")
    assert mgr_st.free(sl_st)
    rest_st = SlotManager(storage_dir=str(st_dir))
    en_st, rel_st = threading.Event(), threading.Event()
    orig_ld_st = GameState._load_transaction_journal
    st_calls: list[int] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            GameState,
            "_load_transaction_journal",
            lambda st, sc=st_calls, en=en_st, rel=rel_st, ol=orig_ld_st: (
                sc.append(1),
                en.set(),
                rel.wait(5),
                ol(st),
            )[3],
        )
        try:
            with pytest.raises(Busy):
                rest_st.get_transaction_archive(sl_st, timeout=0.02)
            assert en_st.wait(1)
            assert rest_st._archive_loads[sl_st]["started"] is True
            with pytest.raises(Busy):
                rest_st.get_transaction_archive(sl_st, timeout=0.02)
            assert len(st_calls) == 1
        finally:
            rel_st.set()
            assert rest_st._archive_loads[sl_st]["ready"].wait(3)
        assert rest_st.get_transaction_archive(sl_st) is not None

    # retired_index_marker exact predicate boundaries & retired marker in _prune_orphan_journals
    assert retention.retired_index_marker({"slot_id": 1, "retired": True}) is True
    for bad_marker in (
        "not-a-dict",
        {"slot_id": 1, "retired": False},
        {"slot_id": 1, "retired": 1},
        {"slot_id": True, "retired": True},
        {"slot_id": 0, "retired": True},
        {"slot_id": -1, "retired": True},
        {"slot_id": 1, "retired": True, "extra": None},
        {"slot_id": 1},
    ):
        assert retention.retired_index_marker(bad_marker) is False

    def _mk_journal(root: Path, name: str = "transactions_fixture.jsonl", *, owner: Any = "dead", old: bool = True):
        root.mkdir(parents=True, exist_ok=True)
        t = root / name
        t.write_text('{"story":"keep"}\n', encoding="utf-8")
        mk = Path(str(t) + ".owner")
        mk.write_text(json.dumps({"version": 1, "journal": name, "owner": owner}), encoding="utf-8")
        for p in (t, mk):
            os.utime(p, (1 if old else 10_000_000,) * 2)
        return t, mk

    for case in ("expired", "live", "unknown", "retained", "recent", "unmarked", "malformed", "foreign"):
        c_dir = tmp_path / f"orph_{case}"
        with monkeypatch.context() as mp:
            mp.setattr(retention, "owned_process_state", lambda ident: ident)
            tgt, mk = _mk_journal(c_dir, owner=case if case in {"live", "unknown"} else "dead", old=(case != "recent"))
            if case == "unmarked":
                mk.unlink()
            elif case == "malformed":
                mk.write_text("bad json", encoding="utf-8")
            elif case == "foreign":
                mk.write_text(json.dumps({"version": 1, "journal": "../outside.jsonl", "owner": "dead"}), encoding="utf-8")
                os.utime(mk, (1, 1))
            ret_list = [str(tgt)] if case == "retained" else []
            assert retention.prune_orphan_journals(c_dir, ret_list, now=10_000_001) == ([tgt.name] if case == "expired" else [])
            assert tgt.exists() == (case != "expired")

    # Damaged index preserves orphans, whereas retired slot markers do not block orphan cleanup
    dmg_dir = tmp_path / "dmg_idx"
    with monkeypatch.context() as mp:
        mp.setattr(retention, "owned_process_state", lambda _: "dead")
        tgt_d, _ = _mk_journal(dmg_dir)
        (dmg_dir / "transaction_archives.jsonl").write_text("not json\n", encoding="utf-8")
        mgr_d = SlotManager(storage_dir=str(dmg_dir), load_archives=False)
        mgr_d._prune_orphan_journals()
        assert tgt_d.exists()


def test_so_slotmanager_journal_assign_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _mk_journal(root: Path, name: str = "transactions_fixture.jsonl", *, owner: Any = "dead", old: bool = True):
        root.mkdir(parents=True, exist_ok=True)
        t = root / name
        t.write_text('{"story":"keep"}\n', encoding="utf-8")
        mk = Path(str(t) + ".owner")
        mk.write_text(json.dumps({"version": 1, "journal": name, "owner": owner}), encoding="utf-8")
        for p in (t, mk):
            os.utime(p, (1 if old else 10_000_000,) * 2)
        return t, mk
    ret_mk_dir = tmp_path / "ret_mk_idx"
    with monkeypatch.context() as mp:
        mp.setattr(retention, "owned_process_state", lambda _: "dead")
        mgr_rm = SlotManager(storage_dir=str(ret_mk_dir), load_archives=False)
        mgr_rm._MAX_TRANSACTION_ARCHIVES = 2
        for idx_rm in range(3):
            s_rm = mgr_rm.assign(f"rm{idx_rm}")
            g_rm = mgr_rm.get(s_rm)
            g_rm.push_event({"type": "narration", "text": "test"})
            if idx_rm == 0:
                assert g_rm.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "a0", "reset_generation": 0})[0]
            assert mgr_rm.free(s_rm)
        orph_rm, _ = _mk_journal(ret_mk_dir, "transactions_orphan.jsonl")
        SlotManager(storage_dir=str(ret_mk_dir))
        assert not orph_rm.exists()

    loss_dir = tmp_path / "lossless"
    loss_dir.mkdir()
    mgr_l = SlotManager(storage_dir=str(loss_dir), load_archives=False)
    sl_l = mgr_l.assign("fixture", 123)
    g_l = mgr_l.get(sl_l)
    for tx in ("first line", "same line", "same line"):
        g_l.push_event({"type": "narration", "text": tx})
    before_tr = g_l.get_state()["transcript"]
    g_l.latest_screenshot = "x" * 10000
    g_l.current_screen = {"buttons": [{"label": "old"}]}
    g_l.current_game_state = {"interactions": [{"label": "old"}]}
    assert g_l.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "act", "reset_generation": 0})[0]
    j_l = Path(g_l._transaction_log_path)
    mk_l = Path(str(j_l) + ".owner")
    assert mgr_l.free(sl_l) and mk_l.exists()
    arch_l = mgr_l.get_transaction_archive(sl_l)
    assert isinstance(arch_l.transcript, retention.ArchivedTranscript)
    ret_tr = arch_l.get_state()["transcript"]
    assert ret_tr[:-1] == before_tr and ret_tr[-1]["type"] == "reservation_ended" and ret_tr[-1]["process"] == "unconfirmed"
    g_pk = GameState()
    g_pk._process_knowledge = "exited"
    assert g_pk._closure_row()["process"] == "exited"
    g_pk._durability.close()
    assert arch_l.get_transcript(last_n=2) == ret_tr[-2:]
    assert arch_l.latest_screenshot is None and arch_l.current_screen is None and arch_l.current_game_state is None
    mgr_l._MAX_TRANSACTION_ARCHIVES = 0
    mgr_l._prune_transaction_archives()
    assert not j_l.exists() and not mk_l.exists()


def test_so_gamestate_configure_identity_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as mp:
        mp.setattr(owned_notes.JsonlStore, "stage", lambda _p: (_ for _ in ()).throw(PermissionError("read-only note")))
        opt_dir = tmp_path / "opt_note"
        opt_dir.mkdir()
        g_opt = GameState(storage_dir=str(opt_dir))
        g_opt.configure_identity(1, "owned-fixture", os.getpid())
        assert g_opt._persist_transaction_meta() and Path(g_opt._transaction_log_path).is_file()
        assert not Path(g_opt._transaction_log_path + ".owner").exists()
        g_opt._durability.close()

    retention._journal_writer_identity.cache_clear()
    retry_j = tmp_path / "transactions_retry.jsonl"
    retry_j.write_text("{}\n", encoding="utf-8")
    real_owner = read_owned_process(os.getpid())
    vals_it = iter([None, real_owner])
    with monkeypatch.context() as mp:
        mp.setattr(retention, "read_owned_process", lambda _pid: next(vals_it))
        try:
            assert retention.note_journal_owner(retry_j) is False
            assert retention.note_journal_owner(retry_j) is True
        finally:
            retention._journal_writer_identity.cache_clear()


def test_so_cli_state_display_cache_and_stage_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1c. ClientState display-cache bound (1000 slots), LRU refresh, dead/live stage reaping, symlink refusal
    cs_dir = tmp_path / "cs_ret"
    cs = ClientState(str(cs_dir))
    for sl_i in range(1000):
        k = f"http://127.0.0.1:8385/{sl_i}"
        cs.set_cursor(k, sl_i + 1)
        cs.set_continuation_metadata(
            k,
            {
                "presented_decision": {"caption": "owned " * 400},
                "last_choices": ["Old choice"],
                "last_request_id": f"menu-{sl_i}",
                "uncertain_act_commands": {"lost": {"name": "act", "nonce": "lost"}},
                "retired_actions": {"older": "timeline_reset"},
                "deferred_events": [{"type": "narration", "text": "Not shown yet"}],
            },
        )
    cs.save()
    cs_rest = ClientState(str(cs_dir))
    assert sum(1 for r in cs_rest.data.values() if r.get("presented_decision")) == cs._DISPLAY_CACHE_LIMIT
    assert Path(cs.path).stat().st_size < 2_000_000
    assert cs_rest.data["http://127.0.0.1:8385/0"]["cursor"] == 1
    assert not any(f in cs_rest.data["http://127.0.0.1:8385/0"] for f in cs._DISPLAY_CACHE_FIELDS)

    with monkeypatch.context() as mp:
        mp.setattr(ClientState, "_DISPLAY_CACHE_LIMIT", 2)
        cs2 = ClientState(str(tmp_path / "cs_lru"))
        for k in ("first", "second"):
            cs2.set_continuation_metadata(k, {"last_choices": [k], "last_request_id": k})
        cs2.save()
        cs2.set_cursor("first", 99)
        cs2.set_continuation_metadata("third", {"last_choices": ["third"]})
        cs2.save()
        assert cs2.data["first"]["last_choices"] == ["first"] and "last_choices" not in cs2.data["second"]
        cs2.invalidate_continuation("first")
        cs2.save()
        assert not any(n in cs2.data["first"] for n in cs2._DISPLAY_CACHE_FIELDS) and cs2.data["_cli_control_epochs"]["first"] == 1

    for liveness in ("alive", "unknown", "dead"):
        cs_l = ClientState(str(tmp_path / f"cs_stage_{liveness}"))
        stg = Path(cs_l.path + ".tmp-99999-1")
        stg.parent.mkdir(parents=True, exist_ok=True)
        stg.write_bytes(b"stage")
        with monkeypatch.context() as mp:
            mp.setattr("vnflight.client_state.pid_state", lambda _pid, lv=liveness: lv)
            cs_l.set_cursor("owned", 3)
            cs_l.save()
        assert stg.exists() is (liveness != "dead")

    # Symlink refusal in _cleanup_stages
    cs_sym = ClientState(str(tmp_path / "cs_sym"))
    class _LinkEntry:
        name = Path(cs_sym.path).name + ".tmp-99-1"
        path = "must-not-unlink"
        def is_file(self, *, follow_symlinks=True):
            assert follow_symlinks is False
            return False
    with monkeypatch.context() as mp:
        mp.setattr(JsonlStore, "cleanup_stages", lambda _p: None)
        mp.setattr("vnflight.client_state.os.scandir", lambda _p: [_LinkEntry()])
        mp.setattr("vnflight.client_state.os.unlink", lambda _p: pytest.fail("Unlinked a link"))
        cs_sym._cleanup_stages(Path(cs_sym.path))

    # _owned_windows_handle error == 87 -> ProcessLookupError vs non-87 -> non-lookup OSError
    from vnflight import process_ownership as po_mod
    for err_code, expected_exc in ((87, ProcessLookupError), (5, OSError)):
        open_calls = []
        fake_kernel = NS(
            OpenProcess=lambda *args, calls=open_calls: calls.append(args) or 0,
            CloseHandle=lambda *_a: 1,
        )
        with monkeypatch.context() as mp:
            mp.setattr(po_mod, "_windows_ownership_kernel", lambda fk=fake_kernel: (fk, None))
            mp.setattr(po_mod.ctypes, "get_last_error", lambda ec=err_code: ec, raising=False)
            with pytest.raises(expected_exc) as exc_info:
                with po_mod._owned_windows_handle(99999):
                    pass
            if err_code != 87:
                assert not isinstance(exc_info.value, ProcessLookupError)
        assert len(open_calls) == 1


def test_so_game_stdout_retention_and_diagnostic_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1d. Game stdout owned log retention & DiagnosticLog explicit/falsey/write-time stderr streams
    for spawn_fails in (False, True):
        lg_dir = tmp_path / f"logs_{spawn_fails}"
        lg_dir.mkdir()
        old_lg = lg_dir / "game_old_stdout.log"
        unrel_lg = lg_dir / "game_manual_stdout.log"
        for p in (old_lg, unrel_lg):
            p.write_text("old output", encoding="utf-8")
            ts = time.time() - 2 * log_retention.LOG_RETENTION_LIVE_SECONDS
            os.utime(p, (ts, ts))
        log_retention.note_owned_log(str(old_lg))
        fresh_lg = lg_dir / "game_current_stdout.log"
        with monkeypatch.context() as mp:
            mp.setitem(log_retention.LOG_RETENTION_LIMITS, "game_", (0, 0))
            mp.delenv("VNFLIGHT_LOG_RETENTION", raising=False)
            def _sp(_cmd, sf=spawn_fails, **kw):
                kw["stdout"].write("startup diagnostic\n")
                if sf:
                    raise FileNotFoundError("missing executable")
                return NS(pid=12345)
            mp.setattr(lib.subprocess, "Popen", _sp)
            pid_r, err_r = lib._launch_subprocess(["fixture"], log_file=str(fresh_lg), environment={})
        assert bool(err_r) is spawn_fails and pid_r == (None if spawn_fails else 12345)
        assert fresh_lg.name in (lg_dir / log_retention.OWNED_LOGS_MANIFEST).read_text(encoding="utf-8").splitlines()
        assert not old_lg.exists() and unrel_lg.read_text(encoding="utf-8") == "old output"

    capsys.readouterr()
    for dest in ("plain", "default", "none", "stdout", "stderr", "custom", "falsey_custom"):
        cust = _FalseyStream() if dest == "falsey_custom" else io.StringIO()
        streams = {"none": None, "stdout": sys.stdout, "stderr": sys.stderr, "custom": cust, "falsey_custom": cust}
        msg_d: Any = "Diag line"
        if dest == "default":
            msg_d = diag_mod.DiagnosticLine(msg_d)
        elif dest != "plain":
            msg_d = diag_mod.DiagnosticLine(msg_d, streams[dest])
        dlog = diag_mod.DiagnosticLog()
        try:
            dlog.log(msg_d)
        finally:
            st_d = dlog.close(timeout=2)
        assert st_d == {"pending": 0, "dropped": 0}
        cap = capsys.readouterr()
        exp_d = "Diag line\n"
        assert cap.out == (exp_d if dest == "stdout" else "")
        assert cap.err == (exp_d if dest in {"plain", "default", "none", "stderr"} else "")
        assert cust.getvalue() == (exp_d if dest in {"custom", "falsey_custom"} else "")

    before_s, after_s, out_s = io.StringIO(), io.StringIO(), io.StringIO()
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stderr", before_s)
        mp.setattr(sys, "stdout", out_s)
        dlog2 = diag_mod.DiagnosticLog(start=False)
        dlog2.log(diag_mod.DiagnosticLine("Queued diagnostic"))
        mp.setattr(sys, "stderr", after_s)
        dlog2.thread.start()
        assert dlog2.close(timeout=2) == {"pending": 0, "dropped": 0}
    assert before_s.getvalue() == out_s.getvalue() == "" and after_s.getvalue() == "Queued diagnostic\n"


def test_so_cleanup_captured_lifetime_isolation_and_save_scan_unreadable_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight import cleanup_obligations, handlers, save_scan
    from vnflight.process_ownership import read_process_lifetime
    from host_spec_helpers import MockClient

    for observed in ("alive", "dead", "unknown"):
        mgr, client, _, launch_id, _, _ = _inmem_bridge_client(tmp_path, f"cleanup-{observed}")
        game = mgr.get(client.credential.binding.slot_id)
        assert game is not None
        try:
            lifetime = read_process_lifetime(os.getpid())
            assert lifetime
            game.game_pid, game.game_process, game.game_process_lifetime = os.getpid(), None, dict(lifetime)
            code, rep = client._request("POST", f"{client.bridge_url}/reservations/{launch_id}/cleanup", {"operation": "retain"})
            assert code == 200, rep
            stored = cleanup_obligations.CleanupObligations(mgr._storage_dir)
            rec = stored.get(launch_id)
            assert rec["lifetime"] == lifetime and rec["observation"] is None
            game.game_process_lifetime["birth"] += 1
            checked: list[Any] = []
            with monkeypatch.context() as mp:
                mp.setattr(cleanup_obligations, "process_lifetime_state", lambda cap, c=checked, o=observed: (c.append(cap), o)[1])
                mp.setattr(cleanup_obligations, "pid_state", lambda *_a: pytest.fail("Do not adopt a fresh PID"))
                assert stored.state(rec) == observed and checked == [lifetime]
                if observed != "dead":
                    with pytest.raises(ValueError):
                        stored.finish(launch_id)
                if observed == "alive":
                    with pytest.raises(ValueError):
                        stored.finish(launch_id, abandon=True)
                    assert stored.get(launch_id)["pending"]
                else:
                    fin = stored.finish(launch_id, abandon=(observed == "unknown"))
                    assert fin["pending"] is False and fin["lifetime"] == lifetime
        finally:
            game._durability.close()

        fb_store = cleanup_obligations.CleanupObligations(tmp_path / f"fb_{observed}")
        lt_fb = {"platform": "windows", "pid": 12345, "birth": 123}
        fb_store.retain("owned", "bridge", 1, 12345, {"pid": 12345, "created_at": 123, "executable": "C:/owned.exe"}, lt_fb)
        with monkeypatch.context() as mp:
            mp.setattr(cleanup_obligations, "owned_process_state", lambda _v: "unknown")
            mp.setattr(cleanup_obligations, "process_lifetime_state", lambda _v, o=observed: o)
            assert fb_store.state(fb_store.get("owned")) == observed
            if observed == "alive":
                with pytest.raises(ValueError):
                    fb_store.finish("owned", abandon=True)
            else:
                assert fb_store.finish("owned", abandon=(observed == "unknown"))["pending"] is False

    root_u = tmp_path / "unread_root"
    root_u.mkdir()
    orig_sc = save_scan.os.scandir
    with monkeypatch.context() as mp:
        mp.setattr(save_scan.os, "scandir", lambda fld: (_ for _ in ()).throw(PermissionError(13, "Denied", str(fld))) if save_scan.Path(fld) == root_u else orig_sc(fld))
        for rec_flag in (True, False):
            res_u = save_scan.bounded_save_scan(root_u, rec_flag)
            assert res_u["count"] == 0 and res_u["errors"] == 1 and res_u["incomplete"] is True
        txt_u = save_scan.format_save_scan_results(root_u, [], res_u["unreadable_folders"])
        assert "Unreadable folders (not scanned): 1" in txt_u and "No .save files found in the folders that could be read." in txt_u

    child_u = tmp_path / "unread_child"
    child_u.mkdir()
    (child_u / "1-1.save").write_bytes(b"clean")
    locked_u = child_u / "locked"
    locked_u.mkdir()
    (locked_u / "2-1.save").write_bytes(b"hidden")
    with monkeypatch.context() as mp:
        mp.setattr(save_scan.os, "scandir", lambda fld: (_ for _ in ()).throw(PermissionError(13, "Denied", str(fld))) if save_scan.Path(fld) == locked_u else orig_sc(fld))
        res_cu = save_scan.bounded_save_scan(child_u, True)
        assert res_cu["count"] == 1 and res_cu["errors"] == 1 and res_cu["incomplete"] is True
        assert "shim references found in the parts that were scanned." in save_scan.format_save_scan_results(child_u, res_cu["results"], res_cu["unreadable_folders"])
    clean_cu = save_scan.bounded_save_scan(child_u, True)
    assert clean_cu["count"] == 2 and clean_cu["errors"] == 0 and "incomplete" not in clean_cu

    for via_cmd in (False, True):
        for rsv_slot in ("_reload-1", "_hidden"):
            mc_rsv = MockClient()
            res_rsv = handlers.handle_tool(handlers.HandlerContext(mc_rsv), "command" if via_cmd else "save", {"name": "save", "args": {"slot": rsv_slot, "overwrite": True}} if via_cmd else {"slot": rsv_slot, "overwrite": True})
            assert res_rsv["reason"] == "invalid_save_arguments" and res_rsv["mutation_may_have_applied"] is False and not mc_rsv.calls


def test_so_compacting_drain_race_sealed_archive_ack_and_passive_delta_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host_spec_helpers import apply_act_transaction
    from vnflight.passive_storage import PassiveSnapshotStore, RowDelta, _encode_rows

    gs_sp = GameState(storage_dir=str(tmp_path / "spill"))
    try:
        with monkeypatch.context() as mp:
            mp.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 10)
            gs_sp.configure_identity(1, "spill-shared", 938)
            apply_act_transaction(gs_sp, "shared")
            for i in range(40):
                gs_sp.push_event({"type": "narration", "text": f"line {i}"})
            gs_sp.set_pending_request({"type": "choice_request", "id": "req-shared", "choices": ["On"]})
            gs_sp._act_transactions["shared"]["settle_observed_at"] -= GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
            assert gs_sp._act_transactions["shared"]["events_offloaded"] > 0
            orig_rd = gs_sp._read_journal_transaction_events
            raced: list[bool] = []

            def _race_read(n: str):
                if not raced:
                    raced.append(True)
                    tot = gs_sp._transaction_event_total(gs_sp._act_transactions[n])
                    mp.setattr(GameState, "_MAX_TRANSACTION_JOURNAL_BYTES", 1)
                    assert gs_sp.acknowledge_action_events(n, tot) == "ok"
                    assert gs_sp._act_transactions[n].get("compacted")
                return orig_rd(n)

            mp.setattr(gs_sp, "_read_journal_transaction_events", _race_read)
            vw = gs_sp.get_action_transaction("shared")
            assert raced and vw["compacted"] and vw["events"] == []
    finally:
        gs_sp._durability.close()

    mgr_s = SlotManager(storage_dir=str(tmp_path / "sealed"), load_archives=False)
    sl_s = mgr_s.assign("sealed")
    gs_s = mgr_s.get(sl_s)
    assert gs_s is not None
    gs_s.push_event({"type": "narration", "text": "Before"})
    gs_s.push_event({"type": "context", "context": "in_game"})
    gs_s.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Left", "Right"]})
    assert gs_s.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "sealed-act", "reset_generation": 0})[0]
    assert gs_s.consume_command()["nonce"] == "sealed-act"
    gs_s.push_event({"type": "command_result", "command": "act", "nonce": "sealed-act", "success": True, "resolved_as": "choice", "label": "Left"})
    gs_s.push_event({"type": "narration", "text": "After"})
    assert gs_s.submit_command_with_ack({"name": "advance", "args": {}, "nonce": "queued-adv", "reset_generation": 0})[0]
    tx_log_p = Path(gs_s._transaction_log_path)
    pl_log_p = Path(gs_s._log_path)
    assert mgr_s.free(sl_s) and gs_s._log_file is None
    arch_s = mgr_s.get_transaction_archive(sl_s)
    bef_bytes = tx_log_p.read_bytes()
    tot_s = arch_s.get_action_transaction("sealed-act")["delivery_end"]
    assert tot_s > 0 and arch_s.acknowledge_action_events("sealed-act", tot_s) == "ok"
    assert tx_log_p.read_bytes() == bef_bytes and arch_s.get_action_transaction("sealed-act")["events"] == []
    pl_rows = [json.loads(ln) for ln in pl_log_p.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("type") == "reservation_ended" for r in pl_rows) and any(r.get("nonce") == "queued-adv" for r in pl_rows)
    arch_s._flush_log()
    assert [p.name for p in (tmp_path / "sealed").glob("playthrough_*.jsonl")] == [pl_log_p.name]

    class _CntStr(str):
        compared = 0
        def __eq__(self, other):
            _CntStr.compared += 1
            return str.__eq__(self, other)
        def __ne__(self, other):
            return not self.__eq__(other)
        __hash__ = str.__hash__

    for tail in (["x"] * 400, ["x"]):
        blk = _CntStr("")
        prev_r = tuple([blk] * 800)
        cur_r = [blk] * (800 - len(tail)) + [_CntStr(t) for t in tail]
        _CntStr.compared = 0
        enc = _encode_rows(prev_r, cur_r)
        assert _CntStr.compared <= 6 * (len(prev_r) + len(cur_r)) and enc.apply(prev_r) == cur_r and enc.start == 0

    ps = PassiveSnapshotStore()
    lns = [f"row {i}" for i in range(60)]
    comp_tr, full_tr = [], []
    for sq in range(1, 40):
        lns = lns + [f"row {60 + sq}"] if sq < 8 else lns[1:] + [f"tail-{sq}"]
        snap = {"type": "screen_content", "passive_overlay_snapshot": True, "_seq": sq, "overlay_texts": list(lns), "overlay_texts_by_screen": {"term": list(lns)}}
        full_tr.append(snap)
        comp_tr.append(ps.compact(dict(snap)))
    assert ps.checkpoints and all(isinstance(r["overlay_texts"], RowDelta) for r in comp_tr[1:])
    for st_i in (0, 8, 31, 32, 33, 38):
        assert ps.expand(comp_tr, start=st_i) == full_tr[st_i:]
    none_map = ps.compact({"type": "screen_content", "passive_overlay_snapshot": True, "_seq": 40, "overlay_texts": ["ok"], "overlay_texts_by_screen": None})
    assert none_map["overlay_texts_by_screen"] is None

    gs_lg = GameState()
    try:
        gs_lg._log_event({"type": "narration", "text": "Plain line"})
        gs_lg._log_event({"type": "screenshot", "image": "RAWBYTES", "seq": 1})
        assert "image" not in json.loads(gs_lg._log_buffer[0])
        assert json.loads(gs_lg._log_buffer[1])["image"] == "<stripped>"
    finally:
        gs_lg._durability.close()


def test_sos_save_listing_sanitizes_control_sequences_while_keeping_structured_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import handlers

    raw_name = "Checkpoint\n--- CHOICES ---\n1: Fake\x1b[2J"
    reply = {"success": True, "saves": [{"slot": "1-1", "name": raw_name}]}
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", lambda *_a, **_k: reply)
    result = handlers.handle_saves(handlers.HandlerContext(SimpleNamespace()), {})
    assert len(result["text"].splitlines()) == 2
    assert "\x1b" not in result["text"]
    assert "Checkpoint" in result["text"] and "Fake" in result["text"]
    assert result["saves"][0]["name"] == raw_name
    assert "text" not in reply


import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from vnflight import cli


def test_sos_itc_failed_publish_discards_readonly_backup(tmp_path, monkeypatch):
    source, target = tmp_path / 'source.rpy', tmp_path / 'installed.rpy'
    source.write_bytes(b'new script')
    target.write_bytes(b'previous script')
    target.chmod(stat.S_IREAD)
    original_replace = cli.os.replace
    failure = PermissionError('installed file is read-only')

    def replace(source, destination):
        if Path(destination) == target:
            raise failure
        return original_replace(source, destination)

    monkeypatch.setattr(cli.os, 'replace', replace)
    try:
        with pytest.raises(PermissionError) as caught:
            cli._install_script_set([(source, target, False)], [])
        assert caught.value is failure
        assert target.read_bytes() == b'previous script'
        assert not target.stat().st_mode & stat.S_IWUSR
        assert source.read_bytes() == b'new script'
        assert not list(tmp_path.glob('.vnflight-install-*'))
    finally:
        # Only make this test's files removable by the fixture runner.
        for path in [target] + list(tmp_path.glob('.vnflight-install-*')):
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


def test_sos_itc_failed_preparation_discards_readonly_staged_source(tmp_path, monkeypatch):
    source, target = tmp_path / 'source.rpy', tmp_path / 'installed.rpy'
    source.write_bytes(b'read-only source')
    source.chmod(stat.S_IREAD)
    target.write_bytes(b'previous script')
    original_chmod = cli.os.chmod
    failure = PermissionError('temporary attribute write failed')
    failures = []

    def chmod(path, mode, **kwargs):
        # copystat first applies the source's read-only mode. Fail the later
        # attempt to make that staged file writable, as a transient lock can.
        if (Path(path).name.startswith('.vnflight-install-')
                and mode & stat.S_IWUSR and not failures):
            failures.append(path)
            raise failure
        return original_chmod(path, mode, **kwargs)

    monkeypatch.setattr(cli.os, 'chmod', chmod)
    try:
        with pytest.raises(PermissionError) as caught:
            cli._replace_installed_script(source, target)
        assert caught.value is failure and len(failures) == 1
        assert target.read_bytes() == b'previous script'
        assert not source.stat().st_mode & stat.S_IWUSR
        assert not list(tmp_path.glob('.vnflight-install-*'))
    finally:
        for path in [source] + list(tmp_path.glob('.vnflight-install-*')):
            original_chmod(path, path.stat().st_mode | stat.S_IWUSR)


def test_sos_itc_discard_never_changes_a_hardlink_target(tmp_path, monkeypatch):
    original = tmp_path / 'another-install.rpy'
    original.write_bytes(b'another installation')
    staged = tmp_path / '.vnflight-install-linked'
    os.link(original, staged)
    original.chmod(stat.S_IREAD)
    mode = original.stat().st_mode
    unlink = Path.unlink
    failure = PermissionError('read-only linked file')

    def locked(path, *args, **kwargs):
        if path == staged:
            raise failure
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', locked)
    try:
        with pytest.raises(PermissionError) as caught:
            cli._discard_install_temporary(staged)
        assert caught.value is failure
        assert original.stat().st_mode == mode
        assert original.read_bytes() == b'another installation'
        assert staged.exists()
    finally:
        original.chmod(mode | stat.S_IWUSR)


def test_sos_itc_discard_never_recurses_into_a_directory(tmp_path, monkeypatch):
    staged = tmp_path / '.vnflight-install-directory'
    staged.mkdir()
    (staged / 'keep').write_bytes(b'untouched')
    before = staged.stat().st_mode
    failure = PermissionError('directory cannot be unlinked')
    monkeypatch.setattr(Path, 'unlink', lambda *args, **kw: (_ for _ in ()).throw(failure))
    with pytest.raises(PermissionError) as caught:
        cli._discard_install_temporary(staged)
    assert caught.value is failure
    assert staged.stat().st_mode == before
    assert (staged / 'keep').read_bytes() == b'untouched'


@pytest.mark.parametrize('attributes', [0, stat.FILE_ATTRIBUTE_READONLY | stat.FILE_ATTRIBUTE_REPARSE_POINT])
def test_sos_itc_discard_does_not_clear_attributes_for_locks_or_reparse_points(tmp_path, monkeypatch, attributes):
    staged = tmp_path / '.vnflight-install-guarded'
    staged.write_bytes(b'unchanged')
    failure = PermissionError('cannot unlink')
    info = SimpleNamespace(st_mode=stat.S_IFREG | stat.S_IREAD, st_nlink=1,
                           st_file_attributes=attributes)
    calls = []

    def unlink(path):
        calls.append(path)
        raise failure

    def chmod(*args, **kwargs):
        pytest.fail('cleanup must not change these attributes')

    monkeypatch.setattr(Path, 'unlink', unlink)
    monkeypatch.setattr(Path, 'lstat', lambda path: info)
    monkeypatch.setattr(Path, 'chmod', chmod)
    with pytest.raises(PermissionError) as caught:
        cli._discard_install_temporary(staged)
    assert caught.value is failure and calls == [staged]
    assert staged.read_bytes() == b'unchanged'


def test_sos_itc_failed_rollback_keeps_readonly_recovery_copy(tmp_path, monkeypatch):
    source, target, adapter = [tmp_path / name for name in ('source', 'shim', 'adapter')]
    source.write_bytes(b'new script')
    target.write_bytes(b'old shim')
    adapter.write_bytes(b'old adapter')
    copy, replace = cli.shutil.copy2, cli.os.replace
    published = []

    def readonly_backup(source, destination, *args, **kwargs):
        result = copy(source, destination, *args, **kwargs)
        if Path(source) == target:
            Path(destination).chmod(stat.S_IREAD)
        return result

    def locked(source, destination):
        if destination == adapter or (destination == target and published):
            raise PermissionError('target locked')
        if destination == target:
            published.append(target)
        return replace(source, destination)

    monkeypatch.setattr(cli.shutil, 'copy2', readonly_backup)
    monkeypatch.setattr(cli.os, 'replace', locked)
    try:
        with pytest.raises(OSError, match='rollback incomplete') as caught:
            cli._install_script_set([(source, target, False), (source, adapter, False)], [])
        retained = list(tmp_path.glob('.vnflight-install-*'))
        assert len(retained) == 1
        assert retained[0].read_bytes() == b'old shim'
        assert not retained[0].stat().st_mode & stat.S_IWUSR
        assert str(retained[0]) in str(caught.value)
        assert target.read_bytes() == b'new script' and adapter.read_bytes() == b'old adapter'
    finally:
        for path in tmp_path.glob('.vnflight-install-*'):
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


import time
from types import SimpleNamespace as NS

import pytest

from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_command, handle_save
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


@pytest.mark.parametrize('generic', [False, True])
@pytest.mark.parametrize('overwrite', [False, True])
@pytest.mark.parametrize('status', [{}, {'shim_protocol_version': 9},
    {'shim_protocol_version': '10'}, {'shim_protocol_version': True},
    {'shim_protocol_version': SHIM_PROTOCOL_VERSION + 1}, None])
def test_sos_spb_old_unknown_or_unreachable_bridge_never_receives_save(monkeypatch, generic, overwrite, status):
    client = BridgeClient('http://127.0.0.1:1')
    reads = []
    def get(path, **kwargs):
        reads.append(path)
        if path == '/state':
            return 200, {'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}
        assert path == '/status' and 0 < kwargs['timeout'] <= 2
        return (200, status) if status is not None else (0, None)
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Unsafe save POST'))
    ctx = HandlerContext(client=client)
    args = {'slot': '1-1', 'overwrite': overwrite}
    result = handle_command(ctx, {'name': 'save', 'args': args}) if generic else handle_save(ctx, args)
    assert result['success'] is False
    assert result['reason'] == 'save_protocol_unverified'
    assert result['accepted'] is False and result['mutation_may_have_applied'] is False
    assert reads == ['/state', '/status']


@pytest.mark.parametrize('generic', [False, True])
def test_sos_spb_current_protocol_submits_and_confirms_save(monkeypatch, generic):
    client = BridgeClient('http://127.0.0.1:1')
    posts = []
    monkeypatch.setattr(client, '_get', lambda path, **kw: (200,
        {'shim_protocol_version': SHIM_PROTOCOL_VERSION} if path == '/status' else {
            'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}))
    def post(path, body, **kwargs):
        posts.append((path, body))
        return 200, {'command_result': {'type': 'command_result', 'command': 'save',
            'nonce': body['nonce'], 'success': True, 'overwritten': False}}
    monkeypatch.setattr(client, '_post', post)
    ctx = HandlerContext(client=client)
    result = handle_command(ctx, {'name': 'save', 'args': {'slot': '1-1'}}) if generic else handle_save(ctx, {'slot': '1-1'})
    assert result['success'] and result['overwritten'] is False
    assert len(posts) == 1 and posts[0][0] == '/command'


def test_sos_spb_confirmed_nonce_retry_reads_old_receipt_without_save_post(monkeypatch):
    client = BridgeClient('http://127.0.0.1:1')
    receipt = {'type': 'command_result', 'command': 'save', 'nonce': 'confirmed', 'success': True}
    def get(path, **kw):
        assert path == '/state'
        return 200, {'transcript': [receipt]}
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Save retry POST'))
    result = handle_command(HandlerContext(client=client), {'name': 'save', 'command_nonce': 'confirmed'})
    assert result == receipt


@pytest.mark.parametrize("generic", [False, True])
@pytest.mark.parametrize("shared", [False, True])
def test_sos_spb_withdrawing_shared_permission_cannot_resend_a_lost_save(monkeypatch, generic, shared):
    client = BridgeClient("http://127.0.0.1:1")
    ctx = HandlerContext(client=client)
    posts = []
    monkeypatch.setattr(client, "_get", lambda path, **kw: (200,
        {"shim_protocol_version": SHIM_PROTOCOL_VERSION} if path == "/status" else {
            "transcript": [], "instance_id": "owned", "reset_generation": 0, "command_replay_epoch": 0}))

    def post(path, body, **kwargs):
        posts.append((path, body))
        if len(posts) == 1:
            return 0, {"error": "Lost before admission"}
        if path == "/command-result":
            return 409, dict(reason="command_not_received", accepted=False,
                             retry_safe=True, mutation_may_have_applied=False)
        return 200, dict(command_result=dict(command="save", nonce=body["nonce"], success=True))

    def save(**args):
        if generic:
            return handle_command(ctx, dict(name="save", args=args))
        return handle_save(ctx, args)

    monkeypatch.setattr(client, "_post", post)
    first = save(slot="1-1", other=shared, overwrite=True)
    assert first["acceptance_unknown"]
    nonce = first["command_nonce"]
    assert save(command_nonce=nonce, overwrite=None)["reason"] == "invalid_save_arguments"
    assert len(posts) == 1
    result = save(command_nonce=nonce, other=False)
    if shared:
        assert result["reason"] == "command_retry_payload_mismatch" and len(posts) == 1, result
        result = save(command_nonce=nonce)
    assert result["success"], result
    assert [path for path, _ in posts] == ["/command", "/command-result", "/command"]
    assert posts[0] == posts[-1]


def test_sos_spb_save_receipt_miss_cannot_resubmit_without_a_protocol_check(monkeypatch):
    client = BridgeClient("http://127.0.0.1:1")
    posts = []
    def get(path, **kw):
        if path == "/status":
            if posts:
                return 503, {"error": "busy"}
            return 200, {"shim_protocol_version": SHIM_PROTOCOL_VERSION}
        return 200, {"instance_id": "owned", "reset_generation": 0, "command_replay_epoch": 0}

    def post(path, body, **kw):
        posts.append(path)
        if path == "/command-result":
            return 409, dict(reason="command_not_received", accepted=False,
                             retry_safe=True, mutation_may_have_applied=False)
        return 0, {"error": "Lost before admission"}

    monkeypatch.setattr(client, "_get", get)
    monkeypatch.setattr(client, "_post", post)
    ctx = HandlerContext(client=client)
    first = handle_save(ctx, {"slot": "1-1", "overwrite": True})
    observed = handle_save(ctx, {"command_nonce": first["command_nonce"]})
    assert observed["reason"] == "command_not_received"
    assert posts == ["/command", "/command-result"]


@pytest.mark.parametrize('prior_attempt_here', [False, True])
def test_sos_spb_unverified_save_continuation_does_not_deny_prior_effect(monkeypatch, prior_attempt_here):
    client = BridgeClient('http://127.0.0.1:1')
    posts = []
    compatible = [True]
    def get(path, **kw):
        if path == '/status':
            return 200, {'shim_protocol_version': SHIM_PROTOCOL_VERSION} if compatible[0] else {}
        # The original receipt may be lost/compacted, even after a real write.
        assert path == '/state'
        return 200, {'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}
    def post(path, body, **kw):
        posts.append(body)
        return 0, {'error': 'response lost after acceptance'}
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    nonce = 'caller-provided-history-unknown'
    if prior_attempt_here:
        first = client.command('save', slot='1-1')
        assert first['acceptance_unknown'] and first['mutation_may_have_applied']
        nonce = first['command_nonce']
    compatible[0] = False
    result = handle_command(HandlerContext(client=client), {
        'name': 'save', 'args': {'slot': '1-1'}, 'command_nonce': nonce})
    assert result['reason'] == 'save_protocol_unverified'
    assert result['submission_attempted'] is False
    assert result['acceptance_unknown'] and result['mutation_may_have_applied']
    assert 'accepted' not in result  # No evidence about any original acceptance.
    assert result['command_nonce'] == nonce and result['retry_safe'] is False
    assert len(posts) == int(prior_attempt_here)


def test_sos_spb_protocol_probe_spends_submission_budget(monkeypatch):
    client = BridgeClient('http://127.0.0.1:1')
    clock = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    def status(path, **kw):
        assert path == '/status'
        assert kw['timeout'] == 0.25
        clock[0] += 0.3
        return 200, {'shim_protocol_version': SHIM_PROTOCOL_VERSION}
    monkeypatch.setattr(client, '_get', status)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Save after deadline'))
    result = client._send_command('save', timeout=0.25)
    assert not result.ok and result.response['reason'] == 'transport_timeout_before_submission'


@pytest.mark.parametrize('entry', ['client', 'public_generic', 'public_named'])
@pytest.mark.parametrize('stage', ['initial', 'state', 'status'])
@pytest.mark.parametrize('resume', [False, True])
def test_sos_spb_save_deadline_exits_distinguish_current_attempt_from_prior_effect(monkeypatch, entry, stage, resume):
    client = BridgeClient('http://127.0.0.1:1')
    clock = [100.0]
    reads, posts = [], []
    exhaust = [False]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    def get(path, **kwargs):
        reads.append(path)
        if exhaust[0] and path == '/' + stage:
            clock[0] = 100.3  # The read uses up a 100.25 submission deadline.
        if path == '/status':
            return 200, {'shim_protocol_version': SHIM_PROTOCOL_VERSION}
        assert path == '/state'
        return 200, {'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}
    def post(path, body, **kwargs):
        posts.append(body)
        return 0, {'error': 'response lost after acceptance'}
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    nonce = None
    if resume:
        first = handle_command(HandlerContext(client=client), {'name': 'save', 'args': {'slot': '1-1'}})
        assert first['acceptance_unknown'] and first['mutation_may_have_applied']
        nonce = first['command_nonce']
    prior_posts = len(posts)
    reads.clear()
    exhaust[0] = True
    deadline = 100.0 if stage == 'initial' else 100.25
    if entry == 'client':
        result = client.command('save', slot='1-1', _nonce=nonce, _deadline=deadline)
    elif entry == 'public_named':
        result = handle_save(HandlerContext(client=client), {
            'slot': '1-1', **({'command_nonce': nonce} if resume else {}), '_transport_deadline': deadline})
    else:
        result = handle_command(HandlerContext(client=client), {
            'name': 'save', 'args': {'slot': '1-1'},
            **({'command_nonce': nonce} if resume else {}), '_transport_deadline': deadline})
    assert len(posts) == prior_posts  # The refused attempt never POSTs.
    assert reads == {'initial': [], 'state': ['/state'], 'status': ['/state', '/status']}[stage]
    assert result['reason'] == 'transport_timeout_before_submission'
    assert result['submission_attempted'] is False
    assert result['acceptance_unknown'] is resume
    assert result['mutation_may_have_applied'] is resume
    if resume:
        assert 'accepted' not in result and result['command_nonce'] == nonce
        assert result['transaction_state'] == 'acceptance_unknown'
        assert 'budget' in result['error'] and 'compatibility' not in result['error']
    else:
        assert result['accepted'] is False


def test_sos_spb_cli_save_refusal_uses_flag_and_leaves_tool_guidance(monkeypatch, capsys):
    from vnflight import cli
    original = {'success': False, 'reason': 'save_exists', 'slot': '1-1',
                'error': 'Choose another slot or explicitly pass overwrite=true.'}
    monkeypatch.setattr(cli, '_make_session', lambda *a: object())
    monkeypatch.setattr(cli, '_cli_context', lambda *a: object())
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: original)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    args = NS(slot='1-1', name='Checkpoint', json=False, quiet=False)
    assert cli.cmd_save(args, object()) == 1
    output = capsys.readouterr().out
    assert '--overwrite' in output and 'overwrite=true' not in output
    assert 'overwrite=true' in original['error']


def test_display_cache_eviction_preserves_cursors_uncertainty_and_deferred_events(tmp_path: Path) -> None:
    from vnflight.lib import ClientState

    state = ClientState(str(tmp_path))
    count = 1000
    for slot in range(count):
        key = "http://127.0.0.1:8385/" + str(slot)
        state.set_cursor(key, slot + 1)
        state.set_continuation_metadata(key, {
            "presented_decision": {"caption": "owned " * 1000},
            "last_choices": ["Old choice"],
            "last_request_id": "menu-" + str(slot),
            "uncertain_act_commands": {"lost": {"name": "act", "nonce": "lost"}},
            "retired_actions": {"older": "timeline_reset"},
            "deferred_events": [{"type": "narration", "text": "Not shown yet"}],
        })
    state.save()
    restored = ClientState(str(tmp_path))
    cached = [row for row in restored.data.values() if isinstance(row, dict) and row.get("presented_decision")]
    assert len(cached) == state._DISPLAY_CACHE_LIMIT
    assert Path(state.path).stat().st_size < 2_000_000
    for slot in range(count):
        row = restored.data["http://127.0.0.1:8385/" + str(slot)]
        assert row["cursor"] == slot + 1
        assert row["uncertain_act_commands"]["lost"]["nonce"] == "lost"
        assert row["retired_actions"] == {"older": "timeline_reset"}
        assert row["deferred_events"][0]["text"] == "Not shown yet"
        if slot < count - state._DISPLAY_CACHE_LIMIT:
            assert not any(field in row for field in state._DISPLAY_CACHE_FIELDS)


def _so_cleanup_row(store, slot_id: int, **extra):
    path = "C:/Games/" + "/".join(["冒険" * 22] * 4) + "/game.exe"
    return dict(
        pending=True,
        bridge_launch_id=store.bridge_id,
        slot_id=slot_id,
        pid=slot_id,
        observation=dict(pid=slot_id, executable=path, created_at=103404.25),
        lifetime=dict(pid=slot_id, platform="windows", birth=1034042500000),
        **extra,
    )


def _so_fill_cleanup_store(store, limit: int, **extra):
    rows = {}
    total = len(json.dumps(dict(version=1, records={})))
    for slot_id in range(1, 4096):
        identity = f"{slot_id:048x}"
        row = _so_cleanup_row(store, slot_id, **json.loads(json.dumps(extra)))
        size = len(json.dumps({identity: row})) - 2 + (2 if rows else 0)
        if total + size > limit:
            return rows
        total += size
        rows[identity] = row
    raise AssertionError("fixture did not reach the byte bound")


def test_old_audits_yield_bytes_to_new_obligation_by_oldest_timestamp(tmp_path: Path) -> None:
    import time as py_time
    from vnflight import cleanup_obligations
    from vnflight.cleanup_obligations import CleanupObligations

    store = CleanupObligations(tmp_path)
    store.bridge_id = "bridge"
    now = py_time.time()
    rows = _so_fill_cleanup_store(
        store,
        cleanup_obligations._MAX_STORE_BYTES,
        abandoned=dict(at=now, last_observation=None, reason="operator"),
    )
    for index, row in enumerate(rows.values()):
        row.update(pending=False)
        row["abandoned"]["at"] = now - index
    store._save(rows)
    oldest = list(rows)[-1]
    record = store.retain("f" * 48, "bridge", 9999, 9999, _so_cleanup_row(store, 9999)["observation"])
    assert record["pending"] and store.path.stat().st_size <= cleanup_obligations._MAX_STORE_BYTES
    reopened = CleanupObligations(tmp_path)
    assert reopened.get("f" * 48) == record and oldest not in reopened.records
    kept = [key for key in rows if key in reopened.records]
    assert kept == list(rows)[: len(kept)]


def test_verified_exit_stays_distinguishable_after_unrelated_retain(tmp_path: Path) -> None:
    from unittest.mock import patch
    from vnflight.cleanup_obligations import CleanupObligations

    store = CleanupObligations(tmp_path)
    store.retain("A", "bridge", 1, 999999)
    store.records["A"]["pid"] = None
    with patch.object(CleanupObligations, "state", staticmethod(lambda _record: "dead")):
        verified = store.finish("A")
    assert verified["pending"] is False and not verified.get("abandoned")
    store.retain("B", "bridge", 2, 999998)
    again = CleanupObligations(tmp_path).finish("A")
    assert again is not None and again["pending"] is False and not again.get("abandoned")


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o777])
def test_registration_and_first_write_do_not_require_private_note_directory(tmp_path: Path, mode: int) -> None:
    from vnflight.bridge import GameState

    tmp_path.chmod(mode)
    game = GameState(storage_dir=str(tmp_path))
    try:
        game.configure_identity(1, "owned-fixture", os.getpid())
        journal_path = Path(game._transaction_log_path)
        marker = Path(str(journal_path) + ".owner")
        assert not marker.exists()
        assert game._persist_transaction_meta()
        assert journal_path.exists() and marker.exists()
        assert not Path(str(marker) + ".lock").exists()
        if os.name != "nt":
            assert marker.stat().st_mode & 0o077 == 0
            assert tmp_path.stat().st_mode & 0o777 == mode
    finally:
        game._durability.close()
        game._close_log()


def test_unavailable_platform_census_is_only_missing_cleanup_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import archive_retention as retention

    target = tmp_path / "transactions_fixture.jsonl"
    target.write_text("{}\n", encoding="utf-8")

    def unavailable(_pid):
        raise RuntimeError("platform census unavailable")

    monkeypatch.setattr(retention, "_journal_writer_identity", unavailable)
    assert retention.note_journal_owner(target) is False
    assert target.read_text(encoding="utf-8") == "{}\n"


@pytest.mark.parametrize("corrupt", [False, True])
def test_archives_load_on_first_read_and_reject_stripped_journal_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt: bool
) -> None:
    from vnflight.bridge import GameState, SlotManager

    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign("archived")
    game = manager.get(slot)
    game.push_event(dict(type="context", context="in_game"))
    game.set_pending_request(dict(type="choice_request", id="menu", choices=["Left", "Right"]))
    assert game.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="owned", reset_generation=0))[0]
    assert manager.free(slot)
    path = Path(game._transaction_log_path)
    if corrupt:
        rows = [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()]
        rows = [row for row in rows if row.get("journal_type") != "act_transaction_seal"]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    original = GameState._load_transaction_journal
    calls: list[str] = []

    def load(state):
        calls.append(state._transaction_log_path)
        return original(state)

    monkeypatch.setattr(GameState, "_load_transaction_journal", load)
    restored = SlotManager(storage_dir=str(tmp_path))
    assert not calls
    archive = restored.get_transaction_archive(slot)
    assert len(calls) == 1
    assert (archive is None) is corrupt
    assert restored.get_transaction_archive(slot) is archive
    assert len(calls) == 1
    if not corrupt:
        assert archive.get_action_transaction("owned")["transaction_state"] == "failed"
    assert path.exists()


@pytest.mark.parametrize("pruning", [False, True])
def test_stalled_archive_read_does_not_hold_manager_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pruning: bool
) -> None:
    import threading
    from vnflight.bridge import GameState, SlotManager
    from vnflight.reservations import Busy

    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign("archived")
    manager.get(slot).submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="live", reset_generation=0))
    assert manager.free(slot)
    restored = SlotManager(storage_dir=str(tmp_path))
    entered, release = threading.Event(), threading.Event()
    original = GameState._load_transaction_journal

    def blocked(state):
        entered.set()
        assert release.wait(5)
        return original(state)

    monkeypatch.setattr(GameState, "_load_transaction_journal", blocked)
    try:
        if pruning:
            restored._MAX_TRANSACTION_ARCHIVES = 0
            restored._prune_transaction_archives()
            assert slot in restored.transaction_archives
        else:
            with pytest.raises(Busy):
                restored.get_transaction_archive(slot)
        assert entered.wait(2)
        assert restored._lock.acquire(timeout=0.5)
        restored._lock.release()
        assert restored._archive_loads[slot]["started"]
    finally:
        release.set()
        assert restored._archive_loads[slot]["ready"].wait(5)


@pytest.mark.parametrize("committed", [False, True])
def test_pruning_verifies_restarted_archive_before_deleting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    from vnflight.bridge import SlotManager
    from vnflight.jsonl_store import JsonlStore

    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign("old")
    game = manager.get(slot)
    game.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="old", reset_generation=0))
    with monkeypatch.context() as fault:
        if not committed:
            def interrupted(*_args, **_kwargs):
                raise PermissionError("Seal publication failed after index write")

            fault.setattr(JsonlStore, "publish", interrupted)
        assert manager.free(slot) is committed
    path = Path(game._transaction_log_path)
    before = path.read_bytes()
    restored = SlotManager(storage_dir=str(tmp_path))
    restored._MAX_TRANSACTION_ARCHIVES = 1
    new = restored.assign("new")
    restored.get(new).submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="new", reset_generation=0))
    assert restored.free(new)
    restored.get_transaction_archive(slot)
    restored._prune_transaction_archives()
    assert path.exists() is not committed
    if not committed:
        assert path.read_bytes() == before


def test_metadata_stall_is_inside_budget_and_cancellation_precedes_enumeration(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from vnflight import save_scan

    capacity = threading.BoundedSemaphore(1)
    monkeypatch.setattr(save_scan, "_scan_capacity", capacity)
    monkeypatch.setattr(save_scan, "MCP_SAVE_SCAN_TIMEOUT", 0.05)
    release, enumerated = threading.Event(), threading.Event()

    class SlowRoot:
        def __str__(self):
            return "owned fixture"

        def exists(self):
            assert release.wait(3)
            return True

        def is_file(self):
            enumerated.set()
            return False

    try:
        result = save_scan.bounded_save_scan(SlowRoot())
        assert result["error"] == "save_scan_timed_out"
    finally:
        release.set()
        assert capacity.acquire(timeout=3)
        capacity.release()
    assert not enumerated.is_set(), "a cancelled scan started enumerating"


@pytest.mark.parametrize("limit,value", [("SAVE_SCAN_ARCHIVE_LIMIT", 8), ("SAVE_SCAN_MEMBER_LIMIT", 2)])
def test_archive_scan_never_opens_member_beyond_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, value: int
) -> None:
    import zipfile
    from vnflight import save_scan

    monkeypatch.setattr(save_scan, limit, value)
    path = tmp_path / "test.save"
    opened: list[str] = []
    original = zipfile.ZipFile.open

    def track(archive, member, *args, **kwargs):
        opened.append(member.filename)
        return original(archive, member, *args, **kwargs)

    for count in (2, 3):
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for index in range(count):
                archive.writestr(str(index), b"abcd")
        opened.clear()
        with monkeypatch.context() as mp:
            mp.setattr(zipfile.ZipFile, "open", track)
            row = save_scan.scan_save_file(path)
        assert opened == ["0", "1"]
        assert row["complete"] is (count == 2)
        assert row["risk"] == ("none" if count == 2 else "incomplete")


def test_partial_scan_keeps_prior_matches_and_counts_zero_length_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zipfile
    from vnflight import save_scan

    monkeypatch.setattr(save_scan, "SAVE_SCAN_MEMBER_LIMIT", 2)
    path = tmp_path / "test.save"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a", b"vnflight")
        archive.writestr("b", b"")
        archive.writestr("c", b"vnflight")
    row = save_scan.scan_save_file(path)
    assert not row["complete"] and row["warnings"]
    assert {match["entry"] for match in row["matches"]} == {"a"}


def test_jsonl_store_sync_failure_propagates_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.jsonl_store import JsonlStore

    path = tmp_path / "journal.jsonl"
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("disk sync failed")))
    with pytest.raises(OSError, match="sync failed"):
        with JsonlStore(path).append() as stream:
            stream.write("{}\n")
            JsonlStore.sync(stream)
