"""Structured diagnostic ring: kept without debug, snapshotted off the action path.

The ring is bounded by entries and bytes, coalesced, written from a worker
thread, labelled a later snapshot, and has a writable fallback location.
"""
import collections
import json
import os
import threading
import time
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


class Worker:
    """Captures the snapshot thread so a test decides when it runs."""
    started = []

    def __init__(self, target, name=None):
        self.target, self.name, self.daemon = target, name, False

    def start(self):
        Worker.started.append(self)


def ring(tmp_path, debug_logs=None, savedir=None, entries=300, size=64 * 1024):
    Worker.started = []
    basedir = tmp_path / "installed game"
    basedir.mkdir(parents=True)
    ns = load_shim_functions(
        "_vnf_diag_short", "_vnf_diag_record", "_vnf_diag_note_decision", "_vnf_diag_note_receipt",
        "_vnf_diag_log_file", "_vnf_diag_snapshot", "_vnf_diag_write_pending",
        "_vnf_append_diagnostic_log", "_vnf_is_mapping",
        namespace=dict(
            _vnf_os_module=os, _vnf_time_module=time, _vnf_json_module=json,
            _vnf_threading_module=NS(Thread=Worker, Lock=threading.Lock),
            _vnf_anomaly_log_lock=threading.RLock(), _vnf_bi_open=open,
            _vnf_bi_max=max, _vnf_text=str,
            _VNF_DIAG_RING_ENTRIES=entries, _VNF_DIAG_RING_BYTES=size, _VNF_DIAG_LOG_LINES=60,
            _vnf_diag_ring=collections.deque(), _vnf_diag_lock=threading.Lock(),
            _vnf_diag_state=dict(bytes=0, seq=0, pending=None, writing=False, overflow=0),
            _VNF_DIAG_PENDING_LIMIT=32,
            _VNF_DIAG_ACTION_COMMANDS=frozenset(["act", "input", "input_text", "drag", "adjust"]),
            _vnf_log_ring=collections.deque(["[00:00:00] owned log line"], maxlen=200),
            vnf_player=NS(debug=False, debug_logs=debug_logs),
            renpy=NS(config=NS(basedir=str(basedir), savedir=savedir),
                     exports=NS(fsdecode=os.fsdecode))))
    return ns, basedir


def run_pending(ns):
    for worker in Worker.started:
        worker.target(delay=0) if worker.target is ns["_vnf_diag_write_pending"] else worker.target()
    Worker.started = []


def test_ring_is_bounded_by_entries_and_bytes(tmp_path):
    ns, _ = ring(tmp_path, entries=5, size=10 ** 6)
    for index in range(8):
        ns["_vnf_diag_record"]("fact", index=index)
    assert [json.loads(row)["index"] for row in ns["_vnf_diag_ring"]] == [3, 4, 5, 6, 7]
    ns, _ = ring(tmp_path / "bytes", entries=1000, size=400)
    for index in range(50):
        ns["_vnf_diag_record"]("fact", index=index, padding="x" * 40)
    assert sum(len(row) for row in ns["_vnf_diag_ring"]) <= 400
    assert ns["_vnf_diag_state"]["bytes"] == sum(len(row) for row in ns["_vnf_diag_ring"])


def test_refused_act_snapshots_off_the_action_path_with_its_nonce(tmp_path):
    ns, basedir = ring(tmp_path, debug_logs="logs")
    ns["_vnf_diag_note_decision"]({"choice_request_id": "r1", "timeline_serial": 4},
                                  [{"display_label": "Go north"}, {"display_label": "+1"}])
    ns["_vnf_diag_note_receipt"]("act", {"nonce": "n-7", "success": False,
                                         "reason": "focus_unconfirmed", "error": "did not run"})
    # Nothing is written until the worker runs: the caller never waits.
    path = basedir / "logs" / "vnflight_refusals.log"
    assert len(Worker.started) == 1 and Worker.started[0].daemon and not path.exists()
    run_pending(ns)
    text = path.read_text(encoding="utf-8")
    assert "later than its trigger" in text
    assert "refused nonce=n-7" in text and "focus_unconfirmed" in text
    assert '"+1"' in text and "owned log line" in text


def test_successful_or_non_action_results_do_not_snapshot(tmp_path):
    ns, _ = ring(tmp_path)
    ns["_vnf_diag_note_receipt"]("act", {"nonce": "n-1", "success": True})
    ns["_vnf_diag_note_receipt"]("save", {"nonce": "n-2", "success": False})
    assert Worker.started == [] and len(ns["_vnf_diag_ring"]) == 2


def test_uncertain_outcome_snapshots_as_uncertain(tmp_path):
    ns, basedir = ring(tmp_path)
    ns["_vnf_diag_note_receipt"]("input_text", {"nonce": "n-3", "success": True,
                                                "outcome_unconfirmed": True})
    run_pending(ns)
    assert "uncertain nonce=n-3" in (basedir / "vnflight_refusals.log").read_text(encoding="utf-8")


def test_requests_during_a_pending_write_coalesce_into_one_snapshot(tmp_path):
    ns, basedir = ring(tmp_path)
    first = ns["_vnf_diag_snapshot"]("refused", "a")
    second = ns["_vnf_diag_snapshot"]("autoskip_handback")
    assert first != second and len(Worker.started) == 1
    run_pending(ns)
    text = (basedir / "vnflight_refusals.log").read_text(encoding="utf-8")
    assert text.count("--- shim snapshot") == 1
    assert first in text and second in text
    assert ns["_vnf_diag_state"]["pending"] is None


def test_unwritable_log_folder_falls_back_to_the_save_folder(tmp_path):
    savedir = tmp_path / "saves"
    ns, basedir = ring(tmp_path, savedir=str(savedir))
    real = ns["_vnf_append_diagnostic_log"]
    ns["_vnf_diag_write_pending"].__globals__["_vnf_append_diagnostic_log"] = (
        lambda path, text: False if str(basedir) in path else real(path, text))
    ns["_vnf_diag_snapshot"]("refused", "n-9")
    run_pending(ns)
    assert "n-9" in (savedir / "vnflight_refusals.log").read_text(encoding="utf-8")


def test_failed_writes_are_dropped_and_the_next_request_still_runs(tmp_path):
    ns, _ = ring(tmp_path)
    ns["_vnf_diag_write_pending"].__globals__["_vnf_append_diagnostic_log"] = (
        lambda path, text: (_ for _ in ()).throw(OSError("disk full")))
    ns["_vnf_diag_snapshot"]("refused", "n-1")
    run_pending(ns)
    assert ns["_vnf_diag_state"]["pending"] is None
    ns["_vnf_diag_snapshot"]("refused", "n-2")
    assert len(Worker.started) == 1


def test_requests_during_a_write_join_the_one_writer(tmp_path):
    # A request made while the writer is on disk must not start a
    # second thread; the same writer drains it afterwards.
    ns, basedir = ring(tmp_path)
    real = ns["_vnf_append_diagnostic_log"]
    calls = []

    def stalled_then_real(path, text):
        calls.append(path)
        if len(calls) == 1:
            ns["_vnf_diag_snapshot"]("refused", "during-write")
            assert len(Worker.started) == 1  # still only the running writer
        return real(path, text)

    ns["_vnf_diag_write_pending"].__globals__["_vnf_append_diagnostic_log"] = stalled_then_real
    ns["_vnf_diag_snapshot"]("refused", "first")
    run_pending(ns)
    text = (basedir / "vnflight_refusals.log").read_text(encoding="utf-8")
    assert text.count("--- shim snapshot") == 2
    assert "nonce=first" in text and "nonce=during-write" in text
    assert ns["_vnf_diag_state"]["writing"] is False and ns["_vnf_diag_state"]["pending"] is None


def test_pending_triggers_are_bounded_with_an_overflow_count(tmp_path):
    ns, basedir = ring(tmp_path)
    for index in range(40):
        ns["_vnf_diag_snapshot"]("refused", "n-%d" % index)
    assert len(Worker.started) == 1
    run_pending(ns)
    text = (basedir / "vnflight_refusals.log").read_text(encoding="utf-8")
    triggers = [line for line in text.splitlines() if line.startswith("trigger ")]
    assert len(triggers) == 32 and "(8 more triggers not listed)" in text
    assert ns["_vnf_diag_state"]["overflow"] == 0
