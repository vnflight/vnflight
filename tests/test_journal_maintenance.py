"""Size-based maintenance must not depend on a client's delivery acks."""
import json
import threading

import pytest

from test_journal_partial_append import retained_journal
from vnflight.bridge import GameState
from vnflight.durability import write_behind


def test_unacknowledged_history_compacts_without_losing_delivery_or_nonce(tmp_path, monkeypatch):
    state, path, event = retained_journal(tmp_path)
    state._load_transaction_journal()
    record = dict(state._act_transactions["retained"])
    for revision in range(2, 35):
        record["revision"] = revision
        assert state._persist_transaction_snapshot(record)
    before = path.stat().st_size
    monkeypatch.setattr(state, "_MAX_TRANSACTION_JOURNAL_BYTES", 1024)
    caller_thread = threading.get_ident()
    observed_threads = []
    rewrite = state._maybe_rewrite_transaction_journal.__wrapped__

    @write_behind(required=False)
    def observed(owner):
        observed_threads.append(threading.get_ident())
        return rewrite(owner)

    monkeypatch.setattr(state, "_maybe_rewrite_transaction_journal", observed.__get__(state))
    try:
        state.retry_journal()
        state._durability.barrier()
        assert observed_threads and caller_thread not in observed_threads
        assert path.stat().st_size < before / 2
        recovered = GameState()
        recovered._transaction_log_path = str(path)
        recovered._load_transaction_journal()
        result = recovered.get_action_transaction("retained")
        assert result["events"] == [event]
        assert recovered._act_transactions["retained"].get("drain_index", 0) == 0
        assert result["transaction_state"] == "settled"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        snapshots = [row for row in rows if row["journal_type"] == "act_transaction"]
        assert len(snapshots) == 1 and snapshots[0]["record"]["revision"] == 34
        # Frequent retry ticks do not repeatedly read or rewrite the file.
        for _ in range(20):
            state.retry_journal()
        state._durability.barrier()
        assert len(observed_threads) == 1
    finally:
        state._durability.close()


def test_optional_compaction_failure_cannot_block_later_writes(tmp_path, monkeypatch):
    state, path, _ = retained_journal(tmp_path)
    original = path.read_bytes()

    @write_behind(required=False)
    def broken(owner):
        raise RuntimeError("injected maintenance failure")

    monkeypatch.setattr(state, "_maybe_rewrite_transaction_journal", broken.__get__(state))
    try:
        state.retry_journal()
        state._durability.barrier()
        assert state._durability.status()["optional_failures"] == 1
        assert path.read_bytes() == original
        with state._durability.batch():
            state._persist_transaction_meta()
        state._durability.barrier()
        assert path.read_bytes().startswith(original)
        assert state._journal_attempt["ok"]
    finally:
        state._durability.close()


def test_a_reader_refusing_replacement_skips_compaction_without_pausing_actions(tmp_path, monkeypatch):
    """A Windows reader without delete sharing once made compaction count as
    a failed journal write, which paused the slot's acts."""
    import vnflight.jsonl_store as jsonl_store

    state, path, _ = retained_journal(tmp_path)
    original = path.read_bytes()
    monkeypatch.setattr(state, "_MAX_TRANSACTION_JOURNAL_BYTES", 10)
    attempts = []

    def held(source, target):
        attempts.append(target)
        error = PermissionError(13, "The process cannot access the file")
        error.winerror = 32
        raise error

    monkeypatch.setattr(jsonl_store.os, "replace", held)
    try:
        assert state._maybe_rewrite_transaction_journal.__wrapped__(state) is False
        assert len(attempts) > 1  # The bounded retry ran.
        assert path.read_bytes() == original
        assert state._journal_attempt["ok"]
        with state._lock:
            assert state._transport_status_locked()["state"] == "healthy"
    finally:
        state._durability.close()


@pytest.mark.parametrize("phase", ["fenced", "closed"])
def test_maintenance_never_rewrites_a_fenced_or_closed_slot(tmp_path, monkeypatch, phase):
    from vnflight.admission_outcome import SlotLifecycle
    state, path, _ = retained_journal(tmp_path)
    original = path.read_bytes()
    state._MAX_TRANSACTION_JOURNAL_BYTES = 1
    state._slot_phase = SlotLifecycle(phase)
    monkeypatch.setattr(state, "_maybe_rewrite_transaction_journal",
                        lambda: pytest.fail("non-open slot queued maintenance"))
    state.retry_journal()
    assert path.read_bytes() == original
