"""Contract specification and state-machine tests for ``shim_transport.py``,
``admission_outcome.py``, ``reset_outcomes.py``, ``reset_policy.py``,
``GenerationFence``, and ``GameState`` journal/reset/log-rotation boundaries.

Zero ``ThreadingHTTPServer`` sockets and zero ``time.sleep`` calls:

- ST1: ``ShimTransportWindow`` claims, lineage, lane checks, retention &
  ``ShimTransportStateMachine``
- ST2: ``AdmissionOutcome``, ``SlotLifecycle``, ``ApplicationEvidence`` &
  ``operation_error_class``
- ST3: ``summarize_reset`` & ``reset_lines``
- ST4: ``RESET_FIELDS`` / ``RESET_POLICY`` & ``GenerationFence`` fault budget
- ST5: ``GameState`` snapshot isolation, generation fence persistence/recovery,
  size-based journal maintenance, retained reset receipts & log rotation
"""
from __future__ import annotations
from vnflight import bridge_http

import copy
import json
from pathlib import Path
import threading

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

import vnflight.bridge as bridge_module
from vnflight.admission_outcome import (
    AdmissionOutcome,
    ApplicationEvidence,
    GenerationTransitionError,
    SlotLifecycle,
    TransactionJournalError,
    operation_error_class,
)
from vnflight.bridge import GameState, SlotManager
from vnflight.durability import write_behind
from vnflight.jsonl_store import JsonlStore
from vnflight.reservations import Busy
from vnflight.reset_outcomes import reset_lines, summarize_reset
from vnflight.reset_policy import RESET_FIELDS, RESET_POLICY
from vnflight.shim_transport import ShimTransportWindow
from vnflight.slot_transactions import GenerationFence


# ---------------------------------------------------------------------------
# ST1: ShimTransportWindow & ShimTransportStateMachine
# ---------------------------------------------------------------------------


def test_st1_shim_transport_window_contracts():
    win = ShimTransportWindow()
    # valid_instance bounds: non-empty str <= 128 chars
    assert win.valid_instance("") is False
    assert win.valid_instance(None) is False
    assert win.valid_instance(123) is False
    assert win.valid_instance("x" * 129) is False
    assert win.valid_instance("x" * 128) is True

    # Before any claim: check rejects invalid or unclaimed instances
    assert win.check("/event", {"_shim_instance": ""}) == "invalid_shim_instance"
    assert win.check("/event", {"_shim_instance": "unclaimed", "_source_lane": "story", "_source_seq": 1}) == "unclaimed_shim_instance"

    # Initial claim & idempotent re-claim
    with pytest.raises(ValueError, match="invalid_shim_instance"):
        win.claim("")
    assert win.claim("shim-1") is True
    assert win.claim("shim-1") is False  # same instance -> False, not retired!
    assert "shim-1" not in win.retired

    # Predecessor lineage validation on takeover (str or 1..8 valid str list containing current)
    assert win.claim_error("shim-2", replaces=None) == "shim_predecessor_mismatch"
    assert win.claim_error("shim-2", replaces=[]) == "shim_predecessor_mismatch"
    assert win.claim_error("shim-2", replaces=["shim-1"] * 9) == "shim_predecessor_mismatch"
    assert win.claim_error("shim-2", replaces=["shim-1", ""]) == "shim_predecessor_mismatch"
    assert win.claim_error("shim-2", replaces=["other"]) == "shim_predecessor_mismatch"
    assert win.claim_error("shim-2", replaces="shim-1") is None
    assert win.claim_error("shim-2", replaces=["older", "shim-1"]) is None

    # /transport route checks report_seq (int >= 1, strictly increasing)
    for bad_seq in (None, True, 0, -1, "1", 1.5):
        assert win.check("/transport", {"_shim_instance": "shim-1", "report_seq": bad_seq}) == "invalid_transport_position"
    assert win.check("/transport", {"_shim_instance": "shim-1", "report_seq": 1}) is None
    win.commit("/transport", {"_shim_instance": "shim-1", "report_seq": 1})  # no-op on positions/committed
    assert win.positions == {} and win.committed == {}
    win.report = {"state": "suspended", "report_seq": 2}
    assert win.check("/transport", {"_shim_instance": "shim-1", "report_seq": 2}) == "stale_transport_report"
    assert win.check("/transport", {"_shim_instance": "shim-1", "report_seq": 1}) == "stale_transport_report"
    assert win.check("/transport", {"_shim_instance": "shim-1", "report_seq": 3}) is None

    # Lane & position validation on /event and /request
    for bad_payload in (
        {"_shim_instance": "shim-1", "_source_lane": "bogus", "_source_seq": 1},
        {"_shim_instance": "shim-1", "_source_lane": 123, "_source_seq": 1},
        {"_shim_instance": "shim-1", "_source_lane": "story", "_source_seq": 0},
        {"_shim_instance": "shim-1", "_source_lane": "story", "_source_seq": True},
    ):
        assert win.check("/event", bad_payload) == "invalid_shim_position"

    # Screenshot events must use "screenshot" lane; everything else must use "story" lane
    assert win.check("/event", {"_shim_instance": "shim-1", "type": "screenshot", "_source_lane": "story", "_source_seq": 1}) == "invalid_shim_lane"
    assert win.check("/event", {"_shim_instance": "shim-1", "type": "narration", "_source_lane": "screenshot", "_source_seq": 1}) == "invalid_shim_lane"
    assert win.check("/request", {"_shim_instance": "shim-1", "type": "screenshot", "_source_lane": "screenshot", "_source_seq": 1}) == "invalid_shim_lane"

    # Screenshot lane rejects <= floor (stale_screenshot_position) as well as duplicates
    s_frame2 = {"_shim_instance": "shim-1", "type": "screenshot", "_source_lane": "screenshot", "_source_seq": 2}
    assert win.check("/event", s_frame2) is None
    win.commit("/event", s_frame2)
    assert win.check("/event", s_frame2) == "duplicate_shim_position"
    assert win.check("/event", dict(s_frame2, _source_seq=1)) == "stale_screenshot_position"
    assert win.check("/event", dict(s_frame2, _source_seq=3)) is None
    win.positions["screenshot"] = 4
    assert win.check("/event", dict(s_frame2, _source_seq=4)) == "stale_screenshot_position"

    # Story lane allows out-of-order within RETENTION (4096), rejects duplicates and <= floor - RETENTION
    st10 = {"_shim_instance": "shim-1", "type": "narration", "_source_lane": "story", "_source_seq": 10}
    assert win.check("/event", st10) is None
    win.commit("/event", st10)
    assert win.check("/event", st10) == "duplicate_shim_position"
    st5 = dict(st10, _source_seq=5)
    assert win.check("/event", st5) is None
    win.commit("/event", st5)
    assert win.positions["story"] == 10  # max preserved!

    # Exact boundary eviction: seq == floor - RETENTION is evicted from committed!
    win.commit("/event", dict(st10, _source_seq=5 + win.RETENTION))
    assert 5 not in win.committed["story"] and 10 in win.committed["story"]
    assert win.check("/event", st5) == "expired_shim_position"

    st5000 = dict(st10, _source_seq=5000)
    win.commit("/event", st5000)
    cutoff = 5000 - win.RETENTION  # 904
    assert 5 not in win.committed["story"] and 10 not in win.committed["story"]
    assert win.check("/event", dict(st10, _source_seq=cutoff)) == "expired_shim_position"
    assert win.check("/event", dict(st10, _source_seq=cutoff + 1)) is None

    # Takeover retires shim-1, clears positions/committed, resets report
    assert win.claim("shim-2", replaces=["shim-1"]) is True
    assert "shim-1" in win.retired
    assert win.positions == {} and win.committed == {} and win.report == {"state": "healthy"}
    assert win.check("/event", st10) == "retired_shim_instance"
    with pytest.raises(ValueError, match="retired_shim_instance"):
        win.claim("shim-1", replaces="shim-2")


class ShimTransportStateMachine(RuleBasedStateMachine):
    """Stateful model checking ShimTransportWindow claims, lanes, and retention."""

    def __init__(self) -> None:
        super().__init__()
        self.win = ShimTransportWindow()
        self.current: str | None = None
        self.retired: set[str] = set()
        self.story_floor = 0
        self.story_seen: set[int] = set()
        self.shot_floor = 0
        self.next_id = 1

    @rule()
    def claim_next(self) -> None:
        inst = f"inst-{self.next_id}"
        self.next_id += 1
        changed = self.win.claim(inst, replaces=self.current)
        assert changed is True
        if self.current is not None:
            self.retired.add(self.current)
        self.current = inst
        self.story_floor = 0
        self.story_seen.clear()
        self.shot_floor = 0

    @rule(seq=st.integers(min_value=1, max_value=30))
    def send_story(self, seq: int) -> None:
        if self.current is None:
            return
        payload = {"_shim_instance": self.current, "type": "narration", "_source_lane": "story", "_source_seq": seq}
        err = self.win.check("/event", payload)
        if seq in self.story_seen:
            assert err == "duplicate_shim_position"
        elif seq <= self.story_floor - self.win.RETENTION:
            assert err == "expired_shim_position"
        else:
            assert err is None
            self.win.commit("/event", payload)
            self.story_floor = max(self.story_floor, seq)
            self.story_seen.add(seq)

    @rule(seq=st.integers(min_value=1, max_value=30))
    def send_screenshot(self, seq: int) -> None:
        if self.current is None:
            return
        payload = {"_shim_instance": self.current, "type": "screenshot", "_source_lane": "screenshot", "_source_seq": seq}
        err = self.win.check("/event", payload)
        if seq == self.shot_floor and seq > 0:
            assert err == "duplicate_shim_position"
        elif seq < self.shot_floor:
            assert err in ("stale_screenshot_position", "duplicate_shim_position")
        else:
            assert err is None
            self.win.commit("/event", payload)
            self.shot_floor = max(self.shot_floor, seq)

    @invariant()
    def retired_never_admitted(self) -> None:
        for old in self.retired:
            p = {"_shim_instance": old, "_source_lane": "story", "_source_seq": 1}
            assert self.win.check("/event", p) == "retired_shim_instance"


TestShimTransportStateMachine = ShimTransportStateMachine.TestCase
TestShimTransportStateMachine.settings = settings(max_examples=40, stateful_step_count=15, deadline=None)


# ---------------------------------------------------------------------------
# ST2 - ST4: AdmissionOutcome, ResetOutcomes, ResetPolicy & GenerationFence
# ---------------------------------------------------------------------------


def test_st2_admission_outcome_complete_matrix():
    assert operation_error_class(GenerationTransitionError("bad")) == "permanent"
    assert operation_error_class(TransactionJournalError("io")) == "storage"
    assert operation_error_class(OSError("disk")) == "storage"
    assert operation_error_class(ValueError("bug")) == "unexpected"

    for lifecycle in SlotLifecycle:
        for kind in ("mutation", "replay", "read", "slotless"):
            for evidence in ApplicationEvidence:
                out = AdmissionOutcome.blocked(kind, evidence=evidence, lifecycle=lifecycle)
                expected_no = kind == "read" or (evidence == ApplicationEvidence.REFUSED and kind != "replay")
                assert out.applied == ("no" if expected_no else "unknown")
                expected_never = (
                    (lifecycle == SlotLifecycle.CLOSED and kind == "mutation")
                    or (lifecycle == SlotLifecycle.FAULTED and kind != "read")
                )
                assert out.retry == ("never" if expected_never else "same_id")
                status, body = out.response()
                assert body["retryable"] is (out.retry != "never")
                assert body["outcome"] == ("not_applied" if out.applied == "no" else "unconfirmed")
                if out.reason in ("slot_closed", "generation_transition_failed"):
                    assert status == 409
                else:
                    assert status == 503

    # for_exception upgrades permanent errors to FAULTED and reads exc.not_applied
    perm = AdmissionOutcome.for_exception("mutation", GenerationTransitionError("perm"), lifecycle=SlotLifecycle.OPEN)
    assert perm.reason == "generation_transition_failed" and perm.retry == "never" and perm.applied == "unknown"
    refused_busy = Busy(not_applied=True)
    ref_out = AdmissionOutcome.for_exception("mutation", refused_busy, lifecycle=SlotLifecycle.OPEN)
    assert ref_out.reason == "reservation_busy" and ref_out.applied == "no"
    unknown_busy = AdmissionOutcome.for_exception("mutation", Busy(not_applied=False), lifecycle=SlotLifecycle.OPEN)
    assert unknown_busy.reason == "event_journal_unavailable" and unknown_busy.applied == "unknown"


def test_st3_reset_outcomes_summary_and_lines():
    cases = [
        ([], ("no_targets", True, False, False, 200, None)),
        (["reset", "already_applied", "retired"], ("completed", True, False, False, 200, None)),
        (["scope_changed"], ("scope_changed", False, False, False, 409, "reset_scope_changed")),
        (["reset", "scope_changed"], ("partial", False, False, False, 409, "reset_scope_changed")),
        (["reset", "scope_changed", "unconfirmed"], ("partial", False, True, True, 503, "event_journal_unavailable")),
        (["already_applied", "busy"], ("partial", False, True, True, 503, "reservation_busy")),
        (["busy", "scope_changed"], ("not_applied", False, True, True, 503, "reservation_busy")),
        (["persistence_failed"], ("not_applied", False, True, True, 503, "event_journal_unavailable")),
        (["unconfirmed"], ("unconfirmed", False, True, True, 503, "event_journal_unavailable")),
        (["generation_transition_failed"], ("restart_required", False, False, True, 409, "generation_transition_failed")),
        (["mystery_failure"], ("not_applied", False, False, True, 409, "reset_scope_changed")),
    ]
    for outcomes, expected in cases:
        summary = summarize_reset([{"slot_id": i + 1, "outcome": v} for i, v in enumerate(outcomes)])
        got = (
            summary["outcome"],
            summary["ok"],
            summary["retryable"],
            summary["retain_identity"],
            summary["status"],
            summary["error_reason"],
        )
        assert got == expected, (outcomes, got, expected)

    lines = reset_lines([
        {"slot_id": 1, "outcome": "reset"},
        {"slot_id": 2, "outcome": "already_applied"},
        {"slot_id": 3, "outcome": "retired"},
        {"slot_id": 4, "outcome": "busy"},
        {"slot_id": 5, "outcome": "unconfirmed"},
        {"slot_id": 6, "outcome": "persistence_failed"},
        {"slot_id": 7, "outcome": "scope_changed"},
        {"slot_id": 8, "outcome": "generation_transition_failed"},
        {"slot_id": 9, "outcome": "unexpected_code"},
    ])
    assert lines[0] == "Slot 1: reset applied."
    assert lines[7] == "Slot 8: restart the bridge; observe retained outcomes."
    assert lines[8] == "Slot 9: outcome unavailable; observe this slot before retrying."


def test_st4_reset_policy_completeness_and_generation_fence_budget(tmp_path, monkeypatch):
    game = GameState(storage_dir=str(tmp_path))
    try:
        assert set(RESET_POLICY) == set(vars(game))
        assert sum(map(len, RESET_FIELDS.values())) == len(RESET_POLICY)
    finally:
        game._durability.close()

    # GenerationFence reset vs load kind, matches_reset, and consecutive failure counter
    reset_fence = GenerationFence(
        1, 5, changes={"reset_generation": 1}, source={"_shim_instance": "s1"},
        request_id="req-1", issued_against={"instance_id": "i1", "reset_generation": 0},
        now_wall=1700000000.0, now_mono=10.0,
    )
    assert reset_fence.kind == "reset"
    assert reset_fence.failed is False and reset_fence.durable is False
    assert reset_fence.record["timestamp"] == 1700000000.0 and reset_fence.started == 10.0
    assert reset_fence.matches_reset("req-1", {"_shim_instance": "s1"}) is True
    assert reset_fence.matches_reset("other", {"_shim_instance": "s1"}) is False
    assert reset_fence.matches_reset("req-1", {"_shim_instance": "s2"}) is False

    load_fence = GenerationFence(1, 5, load_event={"restore_id": "r1"}, request_id="req-1", source={"s": 1})
    assert load_fence.kind == "load"
    assert load_fence.matches_reset("req-1", {"s": 1}) is False

    # Non-consecutive failures reset on None, Busy, or storage OSError; 3 consecutive unexpected errors fault!
    diags = []
    monkeypatch.setattr("vnflight.slot_transactions.diagnostic", lambda msg, **kw: diags.append(msg))
    for err in (RuntimeError(), None, ValueError(), OSError("disk"), RuntimeError(), Busy()):
        reset_fence.note_result(err)
        assert reset_fence.state == "pending_write"
    for err in (ValueError(), RuntimeError()):
        reset_fence.note_result(err)
        assert reset_fence.state == "pending_write"
    assert reset_fence.publication_failures == 2
    reset_fence.note_result(TypeError())
    assert reset_fence.state == "faulted" and reset_fence.publication_failures == 3
    assert len(diags) == 1 and "TypeError" in diags[0]

    imm = GenerationFence(2, 1)
    imm.note_result(GenerationTransitionError("perm"))
    assert imm.state == "faulted" and imm.publication_failures == 1


# ---------------------------------------------------------------------------
# ST5: Journal recovery, snapshot isolation, maintenance & log rotation
# ---------------------------------------------------------------------------


def test_st5_snapshot_isolation_and_retained_reset_evidence(tmp_path):
    # 1. Snapshot tickets never deepcopy separately journalled event history (absorbs test_snapshot_capture.py)
    class EventTail(list):
        def __deepcopy__(self, memo):
            pytest.fail("snapshot copied separately journalled events")

    for method in ("_persist_transaction", "_persist_transaction_snapshot"):
        for keyword in (False, True):
            g = GameState()
            jpath = tmp_path / f"tx_{method}_{keyword}.jsonl"
            g._transaction_log_path = str(jpath)
            events = EventTail([{"type": "narration", "text": "wide"} for _ in range(1601)])
            rec = {
                "action_nonce": "one", "action_id": 1, "reset_generation": 0,
                "transaction_state": "accepted", "dispatched": False, "revision": 1,
                "events": events, "evidence": {"observed": ["before"]},
            }
            try:
                with g._durability.batch() as ticket:
                    writer = getattr(g, method)
                    assert writer(record=rec) if keyword else writer(rec)
                    assert g._snapshot_tickets["one"] is ticket
                    assert g._acceptance_tickets["one"] is ticket
                    fn, owner, args, kwargs, _, _ = ticket.operations.pop()
                    captured = args[0] if args else kwargs["record"]
                    assert "events" not in captured
                    rec["evidence"]["observed"].append("after")
                assert fn(owner, *args, **kwargs)
                rows = [json.loads(r) for r in jpath.read_text(encoding="utf-8").splitlines()]
                stored = next(r["record"] for r in rows if r["journal_type"] == "act_transaction")
                assert stored["evidence"] == {"observed": ["before"]} and "events" not in stored
            finally:
                g._durability.close()

    # 2. _plan_reset retained command evidence (absorbs test_reset_retained_command_evidence.py)
    for source in ("transcript", "delivered"):
        for pending in (False, True):
            rg = GameState(storage_dir=str(tmp_path / f"ret_{source}_{pending}"))
            receipt = {"type": "command_result", "command": "save", "nonce": "retained",
                       "success": True, "execution_pending": pending, "_seq": 1}
            if source == "transcript":
                rg.transcript.append(receipt)
            else:
                rg._delivered_command_result_nonces["retained"] = receipt
            if not pending:
                rg.pending_commands.append({"name": "save", "nonce": "retained"})
            before = copy.deepcopy((rg.transcript, rg._delivered_command_result_nonces, rg.pending_commands))
            try:
                fields, _ = rg._plan_reset()
                assert (rg.transcript, rg._delivered_command_result_nonces, rg.pending_commands) == before
                rows = [r for r in fields["transcript"] if r.get("nonce") == "retained"]
                if pending:
                    assert len(rows) == 1 and rows[0]["outcome_unconfirmed"] is True and rows[0]["success"] is False
                    assert fields["_delivered_command_result_nonces"]["retained"] == rows[0]
                else:
                    assert rows == []
            finally:
                rg._durability.close(2)


def test_st5_journal_superseded_recovery_distinguishes_dispatched_state(tmp_path):
    def recovered(p: Path) -> GameState:
        g = GameState()
        g._transaction_log_path = str(p)
        g._load_transaction_journal()
        return g

    # 1. Superseded recovery distinguishes never-dispatched vs dispatched, and recovery matches _scan_transaction_journal
    for dispatched in (False, True):
        p = tmp_path / f"disp_{dispatched}.jsonl"
        p.write_text(
            json.dumps({"journal_type": "act_transaction", "record": {
                "action_nonce": "a", "transaction_state": "accepted", "reset_generation": 0, "dispatched": dispatched,
            }}) + "\n" + json.dumps({"journal_type": "act_transaction_meta", "reset_generation": 1}) + "\n",
            encoding="utf-8",
        )
        rg = recovered(p)
        try:
            res = rg.get_action_transaction("a")
            assert res["transaction_state"] == "failed" and res["outcome_unconfirmed"] is dispatched
        finally:
            rg._durability.close()

    for state in ("accepted", "applied", "settled", "failed", "rejected"):
        for gen in (0, 1):
            p = tmp_path / f"scan_{state}_{gen}.jsonl"
            ev = {"type": "command_result", "_seq": 1, "success": True, "nonce": "a"}
            rows = [
                {"journal_type": "act_transaction_meta", "reset_generation": 1},
                {"journal_type": "act_transaction", "record": {
                    "action_nonce": "a", "action_id": 1, "reset_generation": gen, "transaction_state": state,
                    "revision": 9, "dispatched": True, "execution_pending": True, "operation": "drag", "drain_index": 1,
                }},
                {"journal_type": "act_transaction_event", "action_nonce": "a", "event": ev},
            ]
            p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            raw_bytes = p.read_bytes()
            rg = recovered(p)
            try:
                scan, events = rg._scan_transaction_journal("a")
                expected = "failed" if gen == 0 and state in ("accepted", "applied") else state
                assert rg._act_transactions["a"]["transaction_state"] == scan["a"]["transaction_state"] == expected
                assert events["a"] == [ev] and p.read_bytes() == raw_bytes
            finally:
                rg._durability.close()

    # Malformed embedded terminal_snapshots rejected by both _load_transaction_journal and _scan_transaction_journal
    for bad_snap in (None, [], {}, {"action_nonce": []}, {"action_nonce": "a", "revision": "bad"}):
        p = tmp_path / "bad_meta.jsonl"
        p.write_text(json.dumps({"journal_type": "act_transaction_meta", "reset_generation": 1, "terminal_snapshots": [bad_snap]}) + "\n", encoding="utf-8")
        with pytest.raises(TransactionJournalError):
            recovered(p)
        g_scan = GameState()
        g_scan._transaction_log_path = str(p)
        try:
            with pytest.raises(TransactionJournalError):
                g_scan._scan_transaction_journal("a")
        finally:
            g_scan._durability.close()


def test_st5_journal_failed_fsync_generation_fence_blocks(tmp_path, monkeypatch):
    # 2. Failed fsync generation fence blocks mutations, tolerates repeated sync failures without duplicating meta, and auto-recovers!
    mgr = SlotManager(storage_dir=str(tmp_path / "mgr"))
    gs = mgr.get(mgr.assign("owned_fixture"))
    assert gs.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "live", "reset_generation": 0})[0]
    jpath = Path(gs._transaction_log_path)
    real_sync = JsonlStore.sync
    outage = [True]

    def fail_meta_sync(stream):
        stream.flush()
        last = json.loads(jpath.read_text(encoding="utf-8").splitlines()[-1])
        if outage[0] and last.get("journal_type") == "act_transaction_meta":
            raise OSError("fsync failure")
        real_sync(stream)

    monkeypatch.setattr(JsonlStore, "sync", fail_meta_sync)
    try:
        assert not gs.reset()
        assert not gs.reset()  # repeated sync failure reuses frozen generation record!
        assert jpath.read_text(encoding="utf-8").count("act_transaction_meta") == 1
        assert gs.transport_status()["reason"] == "generation_commit_pending"
        with pytest.raises(Busy):
            gs.submit_command({"name": "advance"})
        assert gs.consume_command() is None
        outage[0] = False
        gs.retry_journal()
        gs._durability.barrier(3)
        assert gs._generation_fence is None and gs.reset_generation == 1
    finally:
        monkeypatch.setattr(JsonlStore, "sync", real_sync)
        gs._durability.close(3)


def test_st5_journal_gamestate_load_transaction(tmp_path, monkeypatch, simulated_host_time):
    def recovered(p: Path) -> GameState:
        g = GameState()
        g._transaction_log_path = str(p)
        g._load_transaction_journal()
        return g
    import vnflight.jsonl_store as jsonl_store_mod
    maint_dir = tmp_path / "maint"
    maint_dir.mkdir(parents=True, exist_ok=True)
    m_state = GameState()
    m_path = maint_dir / "transactions.jsonl"
    m_state._transaction_log_path = str(m_path)
    m_ev = {"type": "narration", "text": "Retained story", "_seq": 1, "action_id": 1}
    m_rows = [
        {"journal_type": "act_transaction", "record": {"action_nonce": "retained", "action_id": 1, "reset_generation": 0, "transaction_state": "settled", "revision": 1}},
        {"journal_type": "act_transaction_event", "action_nonce": "retained", "event": m_ev},
    ]
    m_path.write_text("".join(json.dumps(r) + "\n" for r in m_rows), encoding="utf-8")
    m_state._offloaded_transaction_nonces["retained"] = None
    m_state._load_transaction_journal()
    rec = dict(m_state._act_transactions["retained"])
    for rev in range(2, 35):
        rec["revision"] = rev
        assert m_state._persist_transaction_snapshot(rec)
    before_sz = m_path.stat().st_size
    m_state._MAX_TRANSACTION_JOURNAL_BYTES = 1024
    try:
        # Windows PermissionError(winerror=32) skips compaction without degrading slot health
        orig_replace = jsonl_store_mod.os.replace
        def win_locked(src, dst):
            err = PermissionError(13, "locked")
            err.winerror = 32
            raise err
        monkeypatch.setattr(jsonl_store_mod, "time", simulated_host_time)
        monkeypatch.setattr(jsonl_store_mod.os, "replace", win_locked)
        assert m_state._maybe_rewrite_transaction_journal.__wrapped__(m_state) is False
        assert m_state._journal_attempt["ok"]
        monkeypatch.setattr(jsonl_store_mod.os, "replace", orig_replace)

        # Fenced or closed slot never queues maintenance
        for phase in (SlotLifecycle.FENCED, SlotLifecycle.CLOSED):
            m_state._slot_phase = phase
            m_state.retry_journal()
        assert m_path.stat().st_size == before_sz
        m_state._slot_phase = SlotLifecycle.OPEN

        # Normal write-behind compaction shrinks file while preserving unacknowledged events
        m_state.retry_journal()
        m_state._durability.barrier(3)
        assert m_path.stat().st_size < before_sz / 2
        rec_after = recovered(m_path)
        try:
            assert rec_after.get_action_transaction("retained")["events"] == [m_ev]
        finally:
            rec_after._durability.close()
    finally:
        m_state._durability.close()


def test_st5_log_rotation_starts_new_file_with_full_surface(tmp_path, monkeypatch):
    # Absorbs both log-rotation contracts from test_late_act_receipts_and_log_rotation.py
    game = GameState(storage_dir=str(tmp_path / "logs"))
    surface = {"type": "game_state", "screen_buttons": [{"label": "Map"}]}
    game.push_event(dict(surface))
    old_path = game._log_path
    open_log = game._open_log

    def open_log_during_next_event():
        open_log()
        t = threading.Thread(target=lambda: (game._lock.acquire(), game._log_event(dict(surface, _seq=3)), game._lock.release()))
        t.start()
        t.join(timeout=3)
        assert not t.is_alive()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(game, "_open_log", open_log_during_next_event)
            patch.setattr(game, "_MAX_LOG_BYTES", 0)
            game.push_event({"type": "narration", "text": "A line."})
        game._flush_log()
        assert game._log_path != old_path
        rows = [json.loads(line) for line in Path(game._log_path).read_text(encoding="utf-8").splitlines()]
        assert rows[0].get("screen_buttons") == surface["screen_buttons"]

        # Written-size threshold controls rotation timing
        second_file = game._log_path
        monkeypatch.setattr(game, "_MAX_LOG_BYTES", 10 ** 6)
        game.push_event({"type": "narration", "text": "Still fits."})
        assert game._log_path == second_file
        monkeypatch.setattr(game, "_MAX_LOG_BYTES", 1)
        game.push_event({"type": "narration", "text": "Fills it."})
        assert game._log_file is None
        game.push_event({"type": "narration", "text": "Third file."})
        assert game._log_path not in (None, second_file)
    finally:
        game._close_log()
        game._durability.close()


def test_st6_reset_discarding_held_title_screen():
    from vnflight.client import BridgeClient, STATUS_ONLY, preserve_prefetched_events
    def _wire_client(gs: GameState, url: str = "http://127.0.0.1:9591", cred=None) -> BridgeClient:
        c = BridgeClient(url, credential=cred)
        def get(path, params=None, timeout=3.0, **_kw):
            if path != "/state":
                return 404, None
            p = params or {}
            since = int(p.get("since", 0))
            st = gs.get_state(since=since, include_transcript=not p.get("status_only"))
            return 200, json.loads(json.dumps(st, default=str))
        c._get = get
        c._refresh_dynamic_slot = lambda: None
        return c

    # 1. Reset discarding held title-screen rows emits a gap ONLY when story rows were parked unread.
    for held_story in (False, True):
        gs_t = GameState()
        try:
            ct = _wire_client(gs_t)
            ct.poll(timeout=0.1, one_shot=True)
            for ev in (
                {"type": "mod_loaded"}, {"type": "game_started", "name": "probe"},
                {"type": "scene", "name": "bg title"}, {"type": "show", "name": "logo"},
                {"type": "stats_update", "stats": {}}, {"type": "context", "context": "main_menu"},
            ):
                gs_t.push_event(ev)
            if held_story:
                gs_t.push_event({"type": "narration", "text": "Synthetic unread line."})
            rows = list(gs_t.get_state(since=ct.cursor)["transcript"])
            ct.cursor = max(e["_seq"] for e in rows)
            preserve_prefetched_events(ct, rows)
            gs_t.reset()
            gs_t.push_event({"type": "narration", "text": "Synthetic first line."})
            evs = ct.poll(timeout=0.1, one_shot=True) + ct.poll(timeout=0.1, one_shot=True)
            assert "Synthetic first line." in [e.get("text") for e in evs if e.get("type") == "narration"]
            assert bool([e for e in evs if e.get("event_gap")]) is held_story
        finally:
            gs_t._durability.close()


def test_st6_reset_native_load_observed_non_polling(tmp_path, monkeypatch):
    from argparse import Namespace
    from credential_helpers import scripted_credential
    from host_spec_helpers import ready_bridge_load as ready
    from vnflight import cli
    from vnflight.client import BridgeClient, STATUS_ONLY, preserve_prefetched_events
    from vnflight.lib import ClientState
    def _wire_client(gs: GameState, url: str = "http://127.0.0.1:9591", cred=None) -> BridgeClient:
        c = BridgeClient(url, credential=cred)
        def get(path, params=None, timeout=3.0, **_kw):
            if path != "/state":
                return 404, None
            p = params or {}
            since = int(p.get("since", 0))
            st = gs.get_state(since=since, include_transcript=not p.get("status_only"))
            return 200, json.loads(json.dumps(st, default=str))
        c._get = get
        c._refresh_dynamic_slot = lambda: None
        return c

    # 2. Native load observed via a non-polling `state` call (MCP or CLI restart) preserves floor & reports 1 unread gap.
    for entry in ("mcp", "cli"):
        gs_l = GameState()
        try:
            url = "http://127.0.0.1:9592"
            cred = scripted_credential(url)
            cl = _wire_client(gs_l, url, cred)
            gs_l.push_event({"type": "narration", "text": "read"})
            assert [e.get("text") for e in cl.poll(one_shot=True) if e.get("type") == "narration"] == ["read"]
            store_dir = str(tmp_path / f"sess_{entry}")
            cli._save_session(cl, Namespace(), ClientState(store_dir))
            gs_l.push_event({"type": "narration", "text": "unread-before-load"})
            gs_l.push_event({"type": "ending", "ending_id": "death", "label": "Death", "source": "adapter"})
            gs_l.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
            gs_l.push_event(ready(nonce=None))
            gs_l.push_event({"type": "narration", "text": "after-load"})

            def spawn_cli_session(_gs=gs_l, _url=url, _cred=cred, _store=store_dir):
                fresh = _wire_client(_gs, _url, _cred)
                monkeypatch.setattr(cli, "_select_cli_session", lambda *_a: fresh)
                return cli._make_session(Namespace(), ClientState(_store))

            if entry == "cli":
                cli._save_session(spawn_cli_session(), Namespace(), ClientState(store_dir))
                reader = spawn_cli_session()
            else:
                cl.state()
                reader = cl

            drained = []
            for _ in range(4):
                drained += reader.poll(one_shot=True)
            gaps = [e for e in drained if e.get("event_gap")]
            assert len(gaps) == 1 and "1 unread line(s) from before the load" in gaps[0]["text"]
            non_gap = [e for e in drained if not e.get("event_gap")]
            assert [e.get("type") for e in non_gap if e.get("type") in {"narration", "ending", "game_resumed"}] == [
                "ending", "game_resumed", "narration",
            ]
            assert [e.get("text") for e in non_gap if e.get("type") == "narration"] == ["after-load"]
        finally:
            gs_l._durability.close()


def test_st6_reset_capped_full_state_read_emits(monkeypatch):
    from vnflight.client import BridgeClient, STATUS_ONLY, preserve_prefetched_events
    def _wire_client(gs: GameState, url: str = "http://127.0.0.1:9591", cred=None) -> BridgeClient:
        c = BridgeClient(url, credential=cred)
        def get(path, params=None, timeout=3.0, **_kw):
            if path != "/state":
                return 404, None
            p = params or {}
            since = int(p.get("since", 0))
            st = gs.get_state(since=since, include_transcript=not p.get("status_only"))
            return 200, json.loads(json.dumps(st, default=str))
        c._get = get
        c._refresh_dynamic_slot = lambda: None
        return c

    # 3. Capped full /state read emits an event_gap for omitted rows, then none on subsequent read.
    gs_cap = GameState()
    try:
        monkeypatch.setattr(gs_cap, "_MAX_STATE_TRANSCRIPT_BYTES", 50_000)
        c_cap = _wire_client(gs_cap)
        for idx in range(10):
            gs_cap.push_event({"type": "narration", "text": "x" * 20_000 + str(idx)})
        evs_cap = c_cap.poll(one_shot=True)
        gap_cap = [e for e in evs_cap if e.get("event_gap")]
        story_cap = [e for e in evs_cap if not e.get("event_gap") and e.get("type") == "narration"]
        assert len(gap_cap) == 1 and story_cap and story_cap[-1]["text"].endswith("9")
        assert gap_cap[0]["gap_to"] == story_cap[0]["_seq"] - 1 and "transcript gap" in gap_cap[0]["text"]
        assert not [e for e in c_cap.poll(one_shot=True) if e.get("event_gap")]
    finally:
        gs_cap._durability.close()

    # 4. Command start signature uses STATUS_ONLY unless resuming a command nonce.
    import time as _time
    for resumed_save in (False, True):
        c_sig = BridgeClient("http://127.0.0.1:1")
        reads: list[tuple[str, Any]] = []
        c_sig._get = lambda path, params=None, *, timeout, **_kw: (
            reads.append((path, params)),
            (200, {"instance_id": "owned", "reset_generation": 1, "command_replay_epoch": 0, "status": "running", "event_counter": 3, "transcript": []}),
        )[1]
        c_sig._post = lambda *_a, **_kw: (409, {"ok": False, "error": "busy", "reason": "command_rejected"})
        if resumed_save:
            c_sig.command("save", _nonce="resumed", _deadline=_time.monotonic() + 0.3)
        else:
            c_sig.command("screenshot", _deadline=_time.monotonic() + 0.3)
        first_params = [p for path, p in reads if path == "/state"][0]
        assert first_params == (None if resumed_save else STATUS_ONLY)


def test_st6_new_bridge_instance_refetches_first_rows_and_two_observers_native_load():
    from host_spec_helpers import ready_bridge_load as ready
    from vnflight.client import BridgeClient
    from vnflight.format import build_wait_data

    def _wire(gs: GameState) -> BridgeClient:
        c = BridgeClient("http://127.0.0.1:9593")
        def get(path, params=None, timeout=3.0, **_kw):
            if path != "/state":
                return 404, None
            p = params or {}
            st = gs.get_state(since=int(p.get("since", 0)), include_transcript=not p.get("status_only"))
            return 200, json.loads(json.dumps(st, default=str))
        c._get = get
        c._refresh_dynamic_slot = lambda: None
        return c

    # 1. A client carrying a cursor from a previous bridge instance refetches from 0 and delivers first rows immediately.
    game_new = GameState()
    try:
        client = _wire(game_new)
        client.instance_id, client.reset_generation, client.cursor = "previous-instance", 0, 999
        game_new.push_event({"type": "narration", "text": "new-run"})
        assert [e["text"] for e in client.poll() if e.get("type") == "narration"] == ["new-run"]
    finally:
        game_new._durability.close()

    # 2. Independent observers preserve new story after native load and report parked unread rows from the abandoned branch.
    game_obs = GameState()
    try:
        clients = [_wire(game_obs), _wire(game_obs)]
        for index in range(5):
            game_obs.push_event({"type": "narration", "text": f"old-{index}"})
        for c in clients:
            assert len([e for e in c.poll() if e.get("type") == "narration"]) == 5
        clients[1]._hold_events([{"type": "narration", "text": "abandoned", "_seq": 5}])
        game_obs.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
        game_obs.push_event(ready(nonce=None))
        game_obs.push_event({"type": "narration", "text": "after-load"})
        for index, c in enumerate(clients):
            events = c.poll()
            notices = [e for e in events if e.get("event_gap")]
            assert len(notices) == index and all("1 unread line(s)" in e["text"] for e in notices)
            events = [e for e in events if not e.get("event_gap")]
            assert [e["text"] for e in events if e.get("type") == "narration"] == ["after-load"]
            story = build_wait_data(events)["story"]
            assert story[0]["source"] == "timeline_boundary" and "Game loaded" in story[0]["text"]
            assert story[-1]["text"] == "after-load"
            assert not any(e.get("type") == "transcript_gap" for e in events)
            assert c.poll() == []
    finally:
        game_obs._durability.close()


def test_st_reset_retry_after_persistence_failure_preserves_live_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight.reset_policy import RESET_FIELDS, RESET_POLICY

    game = GameState(storage_dir=str(tmp_path))
    try:
        assert set(RESET_POLICY) == set(vars(game))
        assert sum(map(len, RESET_FIELDS.values())) == len(RESET_POLICY)
        game.configure_identity(1, "owned", 1)
        with monkeypatch.context() as patch:
            patch.setattr(game, "_persist_transaction_meta", lambda **_kwargs: False)
            assert not game.reset()
            game.transport = {"state": "suspended", "reason": "fresh-report"}
        game.retry_journal()
        game._durability.barrier(5)
        assert game.transport == {"state": "suspended", "reason": "fresh-report"}
    finally:
        game._durability.close(5)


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


def test_st7_fleet_terminal_recovery() -> None:
    # 3a. Fleet terminal recovery (ending/left_to_title/process_exiting, _title_hold frozen stats, real gameplay clear)
    def _played():
        s = GameState()
        s.push_event({"type": "game_started"})
        s.push_event({"type": "context", "context": "in_game"})
        s.push_event({"type": "narration", "text": "The final conversation."})
        s.push_event({"type": "game_state", "stats": {"evidence": 15}})
        return s

    s1 = _played()
    s1.push_event({"type": "progress_change", "game_terminal": True})
    s1.push_event({"type": "ending", "basis": "inferred"})
    s1.push_event({"type": "left_to_title"})
    s1.push_event({"type": "game_started"})
    s1.push_event({"type": "screen_content", "main_menu": True})
    s1.push_event({"type": "game_state", "stats": {"evidence": 0}})
    assert s1.get_state()['status'] != 'ended'
    assert s1.get_game_state()['stats'] == {'evidence': 15}
    assert s1.get_game_state()['progress_frozen'] is True
    # Bare in_game context does not clear _title_hold, narration does
    s1.push_event({"type": "context", "context": "in_game"})
    s1.push_event({"type": "game_state", "stats": {"evidence": 1}})
    assert s1._title_hold is True and s1.get_game_state()["stats"] == {"evidence": 15}
    s1.push_event({"type": "narration", "text": "A new story."})
    s1.push_event({"type": "game_state", "stats": {"evidence": 2}})
    assert s1._title_hold is False and s1.get_game_state()["stats"] == {"evidence": 2}
    s1.push_event({"type": "process_exiting", "reason": "quit"})
    s1.push_event({"type": "game_started"})
    assert s1.get_state()["status"] == "ended" and s1.end_reason == "quit"
    s1._durability.close()

    # update_config & _infer_endings_locked precedence (operator policy > adapter_declared > default True)
    s_cfg = _played()
    try:
        assert s_cfg._infer_endings_locked({"adapter_declared": True}) is False
        assert s_cfg._infer_endings_locked({"adapter_declared": False}) is True
        assert s_cfg._infer_endings_locked({}) is True
        cfg_res = s_cfg.update_config({"auto_advance": True, "auto_advance_delay": 0.25, "infer_endings": False})
        assert cfg_res == {"auto_advance": True, "auto_advance_delay": 0.25, "infer_endings": False}
        s_cfg.push_event({"type": "ending", "basis": "inferred", "adapter_declared": False})
        s_cfg.push_event({"type": "left_to_title"})
        assert not [e for e in s_cfg.transcript if e.get("type") == "ending"]
        assert [e for e in s_cfg.transcript if e.get("type") == "left_to_title"]
        assert s_cfg.update_config({"infer_endings": True})["infer_endings"] is True
        assert s_cfg._infer_endings_locked({"adapter_declared": True}) is True
        assert s_cfg.update_config({"infer_endings": None})["infer_endings"] is None
        assert s_cfg._infer_endings_locked({"adapter_declared": True}) is False
        with s_cfg._lock:
            s_cfg._slot_phase = bridge_mod.SlotLifecycle.CLOSED
        assert s_cfg.update_config({"auto_advance": False}) is None
    finally:
        s_cfg._durability.close()

    assert format_event({"type": "ending", "basis": "adapter", "label": "Good ending"}, colour=False) == "[Ending reached: Good ending.]"
    assert format_event({"type": "left_to_title"}, colour=False) == "[Returned to the title.]"
    assert format_event({"type": "process_exiting", "reason": "quit"}, colour=False) == "[Game closing (quit).]"


def test_st7_load_recovery_external_load_and_reset_gaps(
    tmp_path: Path
) -> None:
    # 3b. Load recovery scope & external native load across two observers + reset gap accounting
    mgr_lr, cl_lr, shim_lr, _, _, mem_cls = _inmem_bridge_client(tmp_path, "load-rec")
    gs_lr = mgr_lr.get(cl_lr.credential.binding.slot_id)
    assert gs_lr is not None
    try:
        cl2_lr = mem_cls(cl_lr.bridge_url, credential=cl_lr.credential)
        for idx_o in range(3):
            shim_lr("POST", "event", {"type": "narration", "text": f"old-{idx_o}"})
        for c in (cl_lr, cl2_lr):
            assert len([e for e in c.poll() if e.get("type") == "narration"]) == 3
        cl2_lr._hold_events([{"type": "narration", "text": "abandoned", "_seq": 3}])
        shim_lr("POST", "event", {"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
        shim_lr(
            "POST",
            "event",
            {
                "type": "load_ready",
                "restore_id": "restore-1",
                "screen_content": {"screens": ["choice"], "texts": ["Restored"], "main_menu": False, "buttons": []},
                "game_state": {"stats": {"trust": 3}},
                "pending_request": None,
            },
        )
        shim_lr("POST", "event", {"type": "narration", "text": "after-load"})
        for idx_c, c in enumerate((cl_lr, cl2_lr)):
            evs = c.poll()
            notices = [e for e in evs if e.get("event_gap")]
            assert len(notices) == idx_c and all("1 unread line(s)" in e["text"] for e in notices)
            clean_evs = [e for e in evs if not e.get("event_gap")]
            assert [e["text"] for e in clean_evs if e.get("type") == "narration"] == ["after-load"]
            story = build_wait_data(clean_evs)["story"]
            assert story[0]["source"] == "timeline_boundary" and "Game loaded" in story[0]["text"]
    finally:
        gs_lr._durability.close()

    # Reset gap accounting: caught-up client vs unread discarded row
    for caught_up in (True, False):
        gs_rg = GameState()
        cl_rg = BridgeClient("http://127.0.0.1:1")
        cl_rg._get = lambda p, params=None, g=gs_rg, **_kw: (200, json.loads(json.dumps(g.get_state(since=int((params or {}).get("since", 0))), default=str))) if p == "/state" else (404, None)
        cl_rg._refresh_dynamic_slot = lambda: None
        gs_rg.push_event({"type": "context", "context": "in_game"})
        gs_rg.push_event({"type": "dialogue", "who": "A", "what": "hello"})
        cl_rg.poll(timeout=0.1, one_shot=True)
        if caught_up:
            for _ in range(4):
                gs_rg.push_event({"type": "game_state", "interactions": [], "choices": []})
                gs_rg.push_event({"type": "screen_content", "texts": ["hello"]})
            cl_rg.poll(timeout=0.1, one_shot=True)
        else:
            gs_rg.push_event({"type": "dialogue", "who": "A", "what": "never read"})
        gs_rg.reset()
        gs_rg.push_event({"type": "context", "context": "main_menu"})
        evs_rg = cl_rg.poll(timeout=0.1, one_shot=True) + cl_rg.poll(timeout=0.1, one_shot=True)
        has_gap = any("transcript gap" in (e.get("text") or "") for e in evs_rg if e.get("type") == "narration")
        assert has_gap is (not caught_up)
        gs_rg._durability.close()


def test_st8_generation_shim_schema_transport_health_generation_transiti() -> None:
    from vnflight.shim_schema import transport_health

    # 1. shim_schema.transport_health generation_transition_failed
    th = transport_health({"state": "suspended", "reason": "generation_transition_failed"})
    assert th["recovery"] == "restart" and "generation publication failed" in th["message"].lower()


def test_st8_scoped_reset_routes_and_journal_receipt_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.bridge import GenerationTransitionError, TransactionJournalError
    from vnflight.credentials import Credential, CredentialBinding, CredentialRole
    from vnflight.reservations import ReservationError

    mgr, client, shim_call, _, _, mem_cls = _inmem_bridge_client(tmp_path, "fence-routes")
    slot_id = client.credential.binding.slot_id
    admin_client = mem_cls(
        client.bridge_url,
        credential=Credential(CredentialRole.ADMIN, CredentialBinding(client.bridge_url, mgr.bridge_launch_id), mgr.admin_token),
    )
    gs = mgr.get(slot_id)
    assert gs is not None
    try:
        assert shim_call("POST", "/reset", {"origin": "client"})[0] == 403
        assert client._request("POST", client.bridge_url + "/reset", {"_shim_instance": "x"})[0] == 403
        assert client._request("POST", client.bridge_url + f"/{slot_id}/reset", {"_shim_instance": "x"})[0] == 403
        assert admin_client._request("POST", admin_client.bridge_url + "/reset", {"origin": "client", "request_id": "r-bad", "issued_against": {"bad": {}}})[0] == 400
        assert client._request("POST", client.bridge_url + "/visual-history", {"automatic": "not-bool"})[0] == 400

        with monkeypatch.context() as mp:
            mp.setattr(gs, "reset", lambda **_kw: (_ for _ in ()).throw(GenerationTransitionError("boom")))
            assert client._request("POST", client.bridge_url + f"/{slot_id}/reset", {"origin": "client", "request_id": "req-gte", "issued_against": gs.reset_scope()})[0] in (409, 503)

        with monkeypatch.context() as mp:
            mp.setattr(gs, "_commit_generation_fence", lambda: (_ for _ in ()).throw(OSError("disk glitch")))
            _, b_pend = admin_client._request("POST", admin_client.bridge_url + "/reset", {"origin": "client", "request_id": "req-pend", "issued_against": {str(slot_id): gs.reset_scope()}})
            assert b_pend["slots"][0].get("pending") is True
        gs._generation_fence = None

        scope0 = gs.reset_scope()
        c_ok, b_ok = admin_client._request("POST", admin_client.bridge_url + "/reset", {"origin": "client", "request_id": "req-1", "issued_against": {str(slot_id): scope0}})
        assert c_ok == 200 and b_ok["slots"][0]["outcome"] == "reset"
        c_dup, b_dup = admin_client._request("POST", admin_client.bridge_url + "/reset", {"origin": "client", "request_id": "req-1", "issued_against": {str(slot_id): scope0}})
        assert c_dup == 200 and b_dup["slots"][0]["outcome"] == "already_applied"

        wrong_scope = dict(scope0, reset_generation=99)
        assert gs._commit_reset(None, request_id="req-1", issued_against=scope0, receipt={}) is True
        with pytest.raises(ReservationError) as exc_id:
            gs._commit_reset(None, request_id="req-1", issued_against=wrong_scope)
        assert exc_id.value.code == "reset_identity_mismatch"

        c_sc, b_sc = client._request("POST", client.bridge_url + f"/{slot_id}/reset", {"origin": "client", "request_id": "req-2", "issued_against": scope0})
        assert c_sc == 409 and b_sc.get("outcome") == "scope_changed"
        _, b_ms = admin_client._request("POST", admin_client.bridge_url + "/reset", {"origin": "client", "request_id": "req-3", "issued_against": {str(slot_id): scope0}})
        assert b_ms["slots"][0]["outcome"] == "scope_changed" and b_ms["slots"][0]["reason"] == "reset_scope_changed"

        reloaded = GameState(storage_dir=mgr._storage_dir)
        reloaded._transaction_log_path = gs._transaction_log_path
        reloaded._load_transaction_journal()
        assert "req-1" in reloaded._client_reset_receipts
        reloaded._durability.close()

        bad_j_dir = tmp_path / "bad_reset_j"
        bad_j_dir.mkdir()
        bad_gs = GameState(storage_dir=str(bad_j_dir))
        bad_gs.configure_identity(9, "bad-j", 0)
        assert bad_gs._persist_transaction_meta()
        Path(bad_gs._transaction_log_path).write_text(
            Path(bad_gs._transaction_log_path).read_text(encoding="utf-8")
            + json.dumps({"journal_type": "act_transaction_meta", "instance_id": bad_gs.instance_id, "reset_generation": 1, "reset_request_id": ""}) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(TransactionJournalError):
            bad_gs._read_transaction_journal_locked()
        bad_gs._durability.close()
    finally:
        gs._durability.close()


def test_st8_active_and_faulted_generation_fence_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.bridge import GenerationTransitionError, SlotLifecycle
    from vnflight.credentials import Credential, CredentialBinding, CredentialRole
    from vnflight.reservations import ReservationError

    mgr, client, shim_call, _, _, mem_cls = _inmem_bridge_client(tmp_path, "fence-faults")
    slot_id = client.credential.binding.slot_id
    admin_client = mem_cls(
        client.bridge_url,
        credential=Credential(CredentialRole.ADMIN, CredentialBinding(client.bridge_url, mgr.bridge_launch_id), mgr.admin_token),
    )
    gs = mgr.get(slot_id)
    assert gs is not None
    try:
        gs.submit_command({"name": "save", "nonce": "sv-fence", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "args": {"slot": "1-1"}})
        src_env = {"_shim_instance": gs._shim_transport.instance, "_source_id": gs._shim_transport.instance, "_source_seq": 77, "_source_lane": "story"}
        with monkeypatch.context() as mp:
            mp.setattr(gs, "_persist_transaction_meta", lambda **_kw: False)
            assert gs.reset(source=src_env) is False
        assert gs._generation_fence is not None and gs._maybe_rewrite_transaction_journal() is False
        with pytest.raises(Busy):
            gs.acknowledge_action_events("any", 1)
        with pytest.raises(Busy):
            gs.push_event({"type": "narration", "text": "blocked"})
        assert gs._request_kind_locked("/reset", dict(src_env)) == "replay"
        ok_rep, _, _ = gs.submit_command_with_ack({"name": "save", "nonce": "sv-fence", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "args": {"slot": "1-1"}})
        assert ok_rep is True

        gs._generation_fence.changes = None
        gs._generation_fence.durable = True
        with pytest.raises(GenerationTransitionError):
            gs._write_generation_fence()
        assert gs._generation_fence.state == "faulted" and gs.lifecycle == SlotLifecycle.FAULTED
        assert gs._write_generation_fence() is False
        tr_rep = gs.transport_status()
        assert tr_rep["reason"] == "generation_transition_failed"
        assert gs.retry_transport(tr_rep["suspension_id"])["error"] == "transport_requires_restart"
        with pytest.raises(ReservationError):
            gs._admit_request_locked("/command", {"name": "save"})
        assert client._request("POST", client.bridge_url + f"/{slot_id}/command", {"name": "save", "nonce": "f1"})[0] in (409, 503)
        assert shim_call("POST", "/reset", {"_shim_instance": gs._shim_transport.instance, "_source_id": gs._shim_transport.instance, "_source_seq": 99, "_source_lane": "story"})[0] in (409, 503)
        assert admin_client._request("POST", admin_client.bridge_url + "/reset", {"origin": "client", "request_id": "req-fault", "issued_against": {str(slot_id): gs.reset_scope()}})[0] in (409, 503)
        assert mgr._free_with_status_guarded(slot_id) == (False, "generation_transition_failed")
    finally:
        gs._durability.close()


def test_st8_generation_bridgehandler_setup_closed_socket_headerconnecti(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.bridge import (
        BridgeHandler,
        GenerationTransitionError,
        SlotLifecycle,
        ThreadedHTTPServer,
        TransactionJournalError,
        _HeaderConnectionEvicted,
    )

    # 4. BridgeHandler.setup closed socket -> _HeaderConnectionEvicted & ThreadedHTTPServer.handle_error / _retry_journals
    fake_handler = BridgeHandler.__new__(BridgeHandler)
    class _DeadSock:
        def settimeout(self, _t):
            raise OSError("closed")
        def fileno(self):
            return -1
    fake_handler.request = _DeadSock()
    with pytest.raises(_HeaderConnectionEvicted):
        fake_handler.setup()

    srv = ThreadedHTTPServer.__new__(ThreadedHTTPServer)
    try:
        raise _HeaderConnectionEvicted()
    except _HeaderConnectionEvicted:
        srv.handle_error(None, ("127.0.0.1", 0))  # suppressed cleanly
    delegated: list[int] = []
    with monkeypatch.context() as mp:
        mp.setattr("http.server.HTTPServer.handle_error", lambda *_a: delegated.append(1))
        try:
            raise RuntimeError("other")
        except RuntimeError:
            srv.handle_error(None, ("127.0.0.1", 0))
    assert delegated == [1]

    shut_scheduled: list[Any] = []
    closed_waits = iter([False, True])
    srv._closed = NS(wait=lambda _t: next(closed_waits), is_set=lambda: False)
    srv.slots = NS(
        slots={},
        _lock=threading.Lock(),
        retry_terminal_frees=lambda: True,
        is_empty=lambda: True,
    )
    with monkeypatch.context() as mp:
        mp.setattr(bridge_http, "_schedule_shutdown", lambda s: shut_scheduled.append(s))
        srv._retry_journals()
    assert shut_scheduled == [srv]

    # Busy archive verification during _prune_transaction_archives returns early without blocking
    pr_dir = tmp_path / "busy_prune"
    pr_dir.mkdir()
    mgr_pr = SlotManager(storage_dir=str(pr_dir), load_archives=False)
    sl_pr = mgr_pr.assign("pr-1")
    mgr_pr.get(sl_pr).submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "n1", "reset_generation": 0})
    assert mgr_pr.free(sl_pr)
    rest_pr = SlotManager(storage_dir=str(pr_dir))
    rest_pr._MAX_TRANSACTION_ARCHIVES = 0
    with monkeypatch.context() as mp:
        mp.setattr(rest_pr, "get_transaction_archive", lambda *_a, **_kw: (_ for _ in ()).throw(Busy()))
        rest_pr._prune_transaction_archives()
    assert sl_pr in rest_pr.transaction_archives


def test_st_superseded_load_outcomes_across_queued_begun_and_applied_states(
    monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from host_spec_helpers import load_readiness_client as load_client, load_readiness_frame as frame, load_readiness_reader as load_reader
    from host_spec_helpers import begin_bridge_load as begin, bridge_load_command as load_command
    from vnflight import client as client_mod
    from vnflight.action_outcome import action_verdict, transport_timeout_before_submission
    from vnflight.shim_schema import reason_category

    queued = {"command_nonce": "load", "restore_id": None, "dispatch_started": False, "applied": False, "superseded": True, "superseded_by": "rollback"}
    begun = {"command_nonce": "load", "restore_id": "restore", "boundary_seq": 11, "ready": False, "applied": False, "superseded": True, "superseded_by": "rollback"}
    applied = dict(begun, applied=True)

    def invalidated(rec: dict[str, Any]) -> dict[str, Any]:
        return {"instance_id": "bridge", "reset_generation": 3, "restoration": None, "restoration_invalidations": [dict(rec)]}

    def check_refused(res: dict[str, Any]) -> None:
        assert reason_category(res["reason"]) == "not_dispatched" and res["delivery"] == "not_sent" and res["execution_applied"] is False
        assert res["retry_safe"] is True and not res.get("mutation_may_have_applied") and (action_verdict(res).kind, action_verdict(res).exit_code) == ("refused", 1)

    def check_unconfirmed(res: dict[str, Any]) -> None:
        assert res["reason"] == "load_superseded" and res["mutation_may_have_applied"] is True and res["retry_safe"] is False
        assert "delivery" not in res and "execution_applied" not in res and (action_verdict(res).kind, action_verdict(res).exit_code) == ("unconfirmed", 3)

    def check_applied(res: dict[str, Any]) -> None:
        assert res["ok"] is True and res["success"] is True and res["applied"] is True and res["confirmed"] is True and res["left_before_ready"] == "rollback"
        assert res["presentation_ready"] is False and not res.get("outcome_unconfirmed") and action_verdict(res).exit_code == 0

    for rec, checker in ((queued, check_refused), (begun, check_unconfirmed), (applied, check_applied)):
        c1 = load_client()
        load_reader(monkeypatch, c1, [invalidated(rec)])
        checker(c1._wait_load_ready("load", 0.2))
        if rec is queued:
            assert c1._pending_load is None
        c2 = load_client()
        c2._pending_load = None
        load_reader(monkeypatch, c2, [invalidated(rec)])
        monkeypatch.setattr(c2, "_send_command", lambda *_a, **_k: pytest.fail("Load re-executed"))
        checker(c2.command("load", _nonce="load", _deadline=simulated_host_time.monotonic() + 0.2))

    c_mix = load_client()
    st_mix = invalidated(queued)
    st_mix["restoration_invalidations"].append(dict(begun))
    load_reader(monkeypatch, c_mix, [st_mix])
    check_unconfirmed(c_mix._wait_load_ready("load", 0.2))

    for mode in ("erased", "rollback"):
        c_m = load_client()
        if mode == "erased":
            load_reader(monkeypatch, c_m, [frame(applied=False)])
            pend_m = c_m._wait_load_ready("load", 0.02)
            assert pend_m["ok"] is False and pend_m["success"] is False and pend_m["confirmed"] is False
            load_reader(monkeypatch, c_m, [{"instance_id": "bridge", "reset_generation": 3, "restoration": None}])
        else:
            c_m._pending_load = {"nonce": "load", "instance_id": "bridge", "start_seq": 10}
            load_reader(monkeypatch, c_m, [{"instance_id": "bridge", "reset_generation": 3, "restoration": None, "transcript": [{"type": "game_resumed", "reason": "rollback", "_seq": 15}]}])
        check_unconfirmed(c_m._wait_load_ready("load", 0.2))

    gs_d = GameState()
    gs_q = GameState()
    gs_b = GameState()
    try:
        assert gs_d.submit_command_with_ack(load_command(gs_d, "load"))[0] and gs_d.consume_command()["nonce"] == "load"
        gs_d.push_event({"type": "game_resumed", "reason": "rollback"})
        assert not any(r.get("command_nonce") == "load" and r.get("dispatch_started") is False for r in gs_d.get_state()["restoration_invalidations"])

        cmd_q = load_command(gs_q)
        assert gs_q.submit_command_with_ack(cmd_q)[0]
        gs_q.push_event({"type": "game_resumed", "reason": "rollback"})
        ok_q, msg_q, ack_q = gs_q.submit_command_with_ack(cmd_q)
        assert not ok_q and not gs_q.pending_commands
        check_refused(dict(ack_q, ok=False, success=False, error=msg_q))

        cmd_b = load_command(gs_b)
        assert gs_b.submit_command_with_ack(cmd_b)[0] and gs_b.consume_command()["nonce"] == "load-1"
        begin(gs_b)
        begin(gs_b, "native-load", None)
        ok_b, msg_b, ack_b = gs_b.submit_command_with_ack(cmd_b)
        assert not ok_b
        check_unconfirmed(dict(ack_b, ok=False, success=False, error=msg_b))
    finally:
        gs_d._durability.close()
        gs_q._durability.close()
        gs_b._durability.close()

    for wrap in (
        lambda: client_mod._save_preflight_refusal(transport_timeout_before_submission(), "nonce1"),
        lambda: client_mod._command_observation_unavailable(transport_timeout_before_submission(), "nonce1"),
    ):
        r_w = wrap()
        assert "delivery" not in r_w and "execution_applied" not in r_w and r_w["mutation_may_have_applied"] is True and action_verdict(r_w).kind == "unconfirmed"
    assert client_mod._save_preflight_refusal(transport_timeout_before_submission(), "nonce1")["acceptance_unknown"] is True
    r_fresh = client_mod._save_preflight_refusal(transport_timeout_before_submission(), None)
    assert r_fresh["accepted"] is False and r_fresh["acceptance_unknown"] is False and r_fresh["mutation_may_have_applied"] is False
    assert r_fresh["delivery"] == "not_sent" and r_fresh["execution_applied"] is False and action_verdict(r_fresh).kind == "refused"
    from vnflight.lifecycle import title_waiting
    assert title_waiting({"status": "running", "screen": {"main_menu": True}}) is True
    assert title_waiting({"status": "running", "screen": {"title_showing": False, "main_menu": True}}) is False
    assert title_waiting({"status": "running", "screen": {}}) is False


def test_st_reset_chdir_gamestate_push_failinglog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any) -> None:
    from vnflight import handlers
    from vnflight.client import BridgeClient

    with monkeypatch.context() as mp:
        mp.chdir(tmp_path)
        st_log = GameState()
        try:
            st_log.push_event({"type": "dialogue", "text": "written-line"})
            real_f, log_p = st_log._log_file, st_log._log_path
            assert real_f is not None and log_p

            class _FailingLog:
                def write(self, _ln: str) -> None:
                    raise OSError("disk busy")

            st_log._log_file = _FailingLog()
            st_log.push_event({"type": "dialogue", "text": "requeued-line"})
            assert any("requeued-line" in ln for ln in st_log._log_buffer)
            st_log._log_file = real_f
            assert st_log.reset()
            texts = [json.loads(ln).get("text") for ln in Path(log_p).read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert "written-line" in texts and "requeued-line" in texts
        finally:
            st_log._durability.close()
            if st_log._log_file is not None:
                st_log._log_file.close()

    game_ld = GameState(storage_dir=str(tmp_path / "ld_rec"))
    try:
        reader = BridgeClient()
        reader._get = lambda path, params=None, **_kw: (
            200,
            {"events": []} if path == "/transcript" else (
                dict(game_ld.get_state(), transcript=[r for r in game_ld.get_state()["transcript"] if r["_seq"] > int((params or {}).get("since", 0))])
                if path == "/state"
                else {"pending": game_ld.pending_request} if path == "/pending" else {"status": "running"}
            ),
        )
        reader._post = lambda *_a, **_kw: pytest.fail("unexpected post")
        cmd = {"name": "load", "nonce": "n", "instance_id": game_ld.instance_id, "reset_generation": game_ld.reset_generation, "args": {"slot": "slot-1"}}
        assert game_ld.submit_command_with_ack(cmd)[0] and game_ld.consume_command()
        game_ld.push_event({"type": "game_resumed", "reason": "load", "restore_id": "r", "command_nonce": "n", "slot": "slot-1"})
        game_ld.push_event({"type": "load_ready", "restore_id": "r", "command_nonce": "n", "pending_request": None, "game_state": {}, "screen_content": {}})
        reader.poll(timeout=0)
        ctx = handlers.HandlerContext(client=reader)
        ctx.overlay.terminal_presentation_receipts.add((10, "journal"))
        cur0 = reader.cursor
        game_ld.push_event({"type": "narration", "text": "A later chapter"})
        game_ld.set_pending_request({"type": "choice_request", "id": "next", "choices": ["One", "Two"]})
        lookup = {"command_nonce": "n", "_transport_deadline": simulated_host_time.monotonic() + 1}
        r1 = handlers.handle_tool(ctx, "load", lookup)
        assert not r1.get("confirmed") and r1["reason"] == "load_confirmation_pending" and reader.cursor == cur0
        game_ld.push_event({"type": "command_result", "command": "load", "success": True, "nonce": "n", "restore_id": "r", "slot": "slot-1"})
        r2 = handlers.handle_tool(ctx, "load", lookup)
        assert r2["confirmed"] and not r2.get("story") and reader.cursor == cur0 and ctx.overlay.terminal_presentation_receipts == {(10, "journal")}
        game_ld._recent_command_nonces.clear()
        ok_dup, _, ack_dup = game_ld.submit_command_with_ack(dict(cmd, reset_generation=game_ld.reset_generation))
        assert not ok_dup and ack_dup["reason"] == "load_already_applied" and ack_dup.get("execution_applied") is not False
    finally:
        game_ld._durability.close()


def test_st_reset_handle_recover_reason_execution() -> None:
    from vnflight import handlers
    from vnflight.action_outcome import action_outcome
    def _tr_ctx(code: int, body: Any):
        rep = {"state": "suspended", "suspension_id": "s1", "retryable": True}
        return NS(client=NS(_get=lambda *_a, **_k: (200, rep), _post=lambda *_a, **_k: (code, body)))

    r_chg = handlers.handle_recover_transport(_tr_ctx(409, {"success": False, "error": "transport_suspension_changed", "error_reason": "transport_recovery_refused"}), {"retry": True})
    assert r_chg["reason"] == "transport_suspension_changed" and r_chg["execution_applied"] is False and r_chg["delivery"] == "not_sent" and action_outcome(r_chg) == "refused"
    restart = {"state": "suspended", "suspension_id": "s1", "retryable": False}
    r_rst = handlers.handle_recover_transport(_tr_ctx(409, {"success": False, "error": "transport_requires_restart", "transport": restart}), {"retry": True})
    assert r_rst["reason"] == "transport_requires_restart" and r_rst["transport"] == restart and "relaunch" in r_rst["error"]
    r_out = handlers.handle_recover_transport(_tr_ctx(0, None), {"retry": True})
    assert r_out["reason"] == "bridge_unavailable" and "transport" not in r_out


def test_st5_shim_payload_error_validates_input_controls_list_and_binding_support() -> None:
    from vnflight.shim_schema import shim_payload_error

    valid_key = {
        "id": "input:key1",
        "label": "Escape",
        "screen": "map",
        "layer": "screens",
        "kind": "key",
        "operations": ["act"],
        "availability": "operable",
        "routing": "proven",
        "screen_sensitive": True,
    }
    assert shim_payload_error({"type": "game_state", "input_controls": []}) is None
    assert shim_payload_error({"type": "game_state", "input_controls": [valid_key]}) is None
    assert shim_payload_error({"type": "game_state", "input_controls": "not-a-list"}) == "input_controls must be a list."

    for support in ("snapshot", "identity_only"):
        assert (
            shim_payload_error(
                {
                    "type": "game_state",
                    "interactions": [
                        {
                            "id": "hud:map",
                            "display_label": "Map",
                            "screen": "hud",
                            "source": "button",
                            "type": "nav",
                            "binding_support": support,
                            "binding_revision": 1,
                        }
                    ],
                }
            )
            is None
        )
    assert (
        shim_payload_error(
            {
                "type": "game_state",
                "interactions": [{"id": "hud:map", "binding_support": "unsupported"}],
            }
        )
        == "interactions.binding_support must be snapshot or identity_only."
    )

    valid_counts = {
        "matched_executions": 0,
        "unverified_executions": 1,
        "binding_changed_refusals": 0,
        "binding_unproven_refusals": 2,
    }
    assert shim_payload_error({"type": "game_state", "binding_counts": valid_counts}) is None
    err_counts = "binding_counts must contain nonnegative integer binding outcome counts."
    for bad_counts in (
        "not-a-dict",
        {"unknown_key": 0},
        {"matched_executions": True},
        {"matched_executions": -1},
    ):
        assert shim_payload_error({"type": "game_state", "binding_counts": bad_counts}) == err_counts

def test_st5_sourced_restart_reset_carries_tail_story_while_client_reset_clears(
    tmp_path: Path,
) -> None:
    from vnflight.client import transcript_gap

    def _make_gs(sub: str) -> GameState:
        d = tmp_path / sub
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        gm = GameState(storage_dir=str(d))
        gm.transcript.extend([
            {"type": "narration", "text": "Old story.", "_seq": 1},
            {"type": "choice_request", "id": "r1", "_seq": 2},
            {"type": "narration", "text": "After the choice.", "_seq": 3},
            {"type": "context", "context": "in_game", "_seq": 4},
            {"type": "narration", "text": "Line one.", "_seq": 5},
            {"type": "dialogue", "speaker": "A", "text": "Line two.", "_seq": 6},
            {"type": "context", "context": "in_game", "_seq": 7},
        ])
        gm.event_counter = 7
        return gm

    for carry in (False, True):
        gm = _make_gs(f"carry_{carry}")
        try:
            assert gm.reset(source={"_shim_instance": "old", "carry_story": True} if carry else None)
            kept = [(r["_seq"], r.get("text")) for r in gm.transcript]
            if carry:
                assert kept == [(3, "After the choice."), (5, "Line one."), (6, "Line two.")]
                assert gm.transcript_floor == 3
                assert transcript_gap(2, gm.transcript_floor, gm.transcript_floor_reason) is None
                assert gm._generation_first_seq == (gm.reset_generation, 3)
            else:
                assert kept == [] and gm.transcript_floor == 8
                assert transcript_gap(3, gm.transcript_floor, gm.transcript_floor_reason) == (4, 7)
        finally:
            gm._durability.close(5)

@pytest.mark.parametrize("failure", ["flush", "archive", "reset"])
def test_st_failed_teardown_keeps_live_input_deliverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import copy
    import os
    from vnflight.bridge import SlotManager

    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    sid = manager.assign("fixture", game_pid=os.getpid())
    game = manager.get(sid)
    try:
        game.set_pending_request(dict(type="input_request", id="name", prompt="Name?"))
        ok, message = game.submit_action(
            dict(
                type="input",
                request_id="name",
                text="Mira",
                instance_id=game.instance_id,
                reset_generation=game.reset_generation,
            )
        )
        assert ok, message
        nonce = game.pending_action["input_nonce"]
        before = copy.deepcopy(game.get_input_result("name"))
        with monkeypatch.context() as patch:
            if failure in ("flush", "reset"):
                patch.setattr(game, "_flush_transaction_events", lambda: False)
            elif failure == "archive":
                game._act_transactions["prior"] = dict(action_nonce="prior", transaction_state="settled")
                patch.setattr(manager, "_persist_transaction_archive", lambda *_a, **_kw: False)
            if failure == "reset":
                assert not game.reset()
            else:
                assert manager.free_with_status(sid) == (False, "persistence_failed")
        assert manager.get(sid) is game and game._slot_phase == "open"
        assert game.get_input_result("name") == before
        game.push_event(
            dict(type="input_resolved", request_id="name", success=True, value="Mira", input_nonce=nonce, resolved_by="agent")
        )
        assert game.get_input_result("name")["status"] == "resolved" and game.pending_request is None
    finally:
        game._durability.close()
        game._close_log()


@pytest.mark.parametrize("value", [[], {}, None, 1])
def test_st_transport_state_shape_is_refused_without_mutation(value: Any) -> None:
    game = GameState()
    try:
        with pytest.raises(ValueError, match="transport state"):
            game.transport_status({"state": value})
        assert game.transport_status()["state"] == "healthy"
    finally:
        game._durability.close()
        game._close_log()


@pytest.mark.parametrize("fields", [{"suspension_id": [1]}, {"suspension_id": {}}, {"retryable": "no"}])
def test_st_transport_recovery_fields_have_usable_types(fields: dict[str, Any]) -> None:
    game = GameState()
    try:
        with pytest.raises(ValueError):
            game.transport_status(dict(state="suspended", **dict({"suspension_id": "one"}, **fields)))
        assert game.transport_status()["state"] == "healthy"
    finally:
        game._durability.close()
        game._close_log()


def test_later_compaction_incident_is_visible_without_flooding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import vnflight.bridge as module

    game = GameState(storage_dir=str(tmp_path))
    try:
        game.configure_identity(1, "owned", 1)
        assert game._persist_transaction_meta()
        now, messages = [100.0], []
        monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(module, "diagnostic", lambda message, **kw: messages.append(message))
        for _ in range(10):
            game._log_refused_journal_compaction("first incident")
        assert len(messages) == 1
        now[0] += 61
        game._log_refused_journal_compaction("still unreadable")
        assert len(messages) == 2
        game._MAX_TRANSACTION_JOURNAL_BYTES = 1
        game._maybe_rewrite_transaction_journal()
        game._log_refused_journal_compaction("new incident")
        assert len(messages) == 3
    finally:
        game._durability.close(5)
        game._close_log()


def test_load_retry_while_its_generation_is_pending_is_uncertain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.bridge import TransactionJournalError
    from vnflight.reservations import Busy

    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, "owned", 1)
    event = {"type": "game_resumed", "reason": "load", "restore_id": "load-once"}
    try:
        with monkeypatch.context() as patch:
            patch.setattr(game, "_persist_transaction_meta", lambda **kwargs: False)
            with pytest.raises(TransactionJournalError):
                game.push_event(event)
            with pytest.raises(Busy) as replay:
                game.push_event(event)
            assert not replay.value.not_applied
    finally:
        game.retry_journal()
        game._durability.barrier(5)
        game._durability.close(5)
        game._close_log()


def test_direct_load_retry_keeps_cancelled_command_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.reservations import Busy

    game = GameState(storage_dir=str(tmp_path))
    try:
        game.configure_identity(1, "owned", 1)
        assert game.submit_command({"name": "advance", "nonce": "queued"})[0]
        with monkeypatch.context() as patch:
            def busy():
                raise Busy()

            patch.setattr(game, "_flush_log", busy)
            with pytest.raises(Busy):
                game.push_event({"type": "game_resumed", "reason": "load", "restore_id": "owned-load"})
        assert game.reset_generation == 1
        game.retry_journal()
        game._durability.barrier(5)
        assert game._generation_fence is None
        receipts = [e for e in game.transcript if e.get("nonce") == "queued" and e.get("type") == "command_result"]
        assert len(receipts) == 1 and receipts[0]["success"] is False
    finally:
        game._durability.close(5)
        game._close_log()


def test_automatic_retry_cannot_publish_a_direct_load_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, "owned", 1)
    entered, release, duplicate = threading.Event(), threading.Event(), threading.Event()
    original = game._push_event_serialized
    errors: list[BaseException] = []

    def held_completion(event, **kwargs):
        if entered.is_set():
            duplicate.set()
        else:
            entered.set()
            assert release.wait(5)
        return original(event, **kwargs)

    monkeypatch.setattr(game, "_push_event_serialized", held_completion)

    def do_load():
        try:
            game.push_event({"type": "game_resumed", "reason": "load", "restore_id": "single-load"})
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=do_load)
    thread.start()
    try:
        assert entered.wait(3)
        game.retry_journal()
        assert not duplicate.wait(0.2)
    finally:
        release.set()
        thread.join(5)
        game._durability.barrier(5)
        game._durability.close(5)
        game._close_log()
    assert not thread.is_alive() and not errors
    assert game.reset_generation == 1 and game._generation_fence is None
    assert sum(e.get("restore_id") == "single-load" for e in game.transcript) == 1


@pytest.mark.parametrize("operation", ["reset", "load", "batched_load"])
def test_failed_generation_write_fences_load_and_batched_load_then_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from vnflight.bridge import SlotManager, TransactionJournalError
    from vnflight.jsonl_store import JsonlStore
    from vnflight.reservations import Busy

    manager = SlotManager(storage_dir=str(tmp_path))
    game = manager.get(manager.assign("owned_fixture"))
    assert game.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "live", "reset_generation": 0})[0]
    path = Path(game._transaction_log_path)
    sync = JsonlStore.sync
    failed: list[dict[str, Any]] = []
    outage = True
    event = {"type": "game_resumed", "reason": "load", "restore_id": "restore-1"}

    def fail_after_write(stream):
        stream.flush()
        last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        if outage and last.get("journal_type") == "act_transaction_meta":
            failed.append(last)
            raise OSError("owned fsync failure after a complete generation write")
        sync(stream)

    def _recovered():
        rec = GameState()
        rec._transaction_log_path = str(path)
        rec._load_transaction_journal()
        return rec

    monkeypatch.setattr(JsonlStore, "sync", fail_after_write)
    try:
        if operation == "reset":
            assert not game.reset()
        elif operation == "load":
            with pytest.raises(TransactionJournalError):
                game.push_event(event)
        else:
            with game._durability.batch():
                game.push_event(event)
            with pytest.raises(Busy):
                game._durability.barrier(0.1)
        assert failed
        with pytest.raises(Busy):
            game.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "too-early", "reset_generation": game.reset_generation})
        assert game.consume_command() is None
        assert not game._maybe_rewrite_transaction_journal()
        assert game.transport_status()["reason"] == "generation_commit_pending"
        game._persist_transaction_snapshot(dict(game._act_transactions["live"]))
        assert game._generation_fence is not None
        original_record = game._generation_fence.record.copy()
        outage = False
        game.retry_journal()
        game._durability.barrier(5)
        assert game._generation_fence is None
        assert game.reset_generation == _recovered().reset_generation == 1
        rows = [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()]
        metas = [row for row in rows if row.get("journal_type") == "act_transaction_meta" and row.get("reset_generation") == 1]
        assert len(metas) == 2 and metas[0] == metas[1]
        assert metas[0]["timestamp"] == original_record["timestamp"]
        if operation != "reset":
            game.push_event({"type": "load_ready", "restore_id": "restore-1", "command_nonce": None, "pending_request": None, "game_state": {}, "screen_content": {}})
            count = game.event_counter
            game.push_event(event)
            assert game.event_counter == count
        assert game.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "next", "reset_generation": 1})[0]
        game._durability.barrier(5)
        assert _recovered().get_action_transaction("next")["transaction_state"] == "accepted"
        monkeypatch.setattr(game, "_MAX_TRANSACTION_JOURNAL_BYTES", 1)
        assert game._maybe_rewrite_transaction_journal()
        assert _recovered().get_action_transaction("next")["transaction_state"] == "accepted"
    finally:
        outage = False
        game._durability.close(5)
        game._close_log()


def _st_make_retained_journal(tmp_path: Path):
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, "owned-maint", 1234)
    path = Path(state._transaction_log_path)
    event = {"type": "narration", "text": "Unacked story line.", "_seq": 1}
    assert state._persist_transaction_snapshot(
        {"action_nonce": "retained", "action_id": 1, "revision": 1, "transaction_state": "settled", "drain_index": 0}
    )
    assert state._persist_transaction_event("retained", event)
    return state, path, event


def test_unacknowledged_history_compacts_off_caller_thread_without_losing_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from vnflight.durability import write_behind

    state, path, event = _st_make_retained_journal(tmp_path)
    state._load_transaction_journal()
    record = dict(state._act_transactions["retained"])
    for revision in range(2, 35):
        record["revision"] = revision
        assert state._persist_transaction_snapshot(record)
    before = path.stat().st_size
    monkeypatch.setattr(state, "_MAX_TRANSACTION_JOURNAL_BYTES", 1024)
    caller_thread = threading.get_ident()
    observed_threads: list[int] = []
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
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        snapshots = [row for row in rows if row["journal_type"] == "act_transaction"]
        assert len(snapshots) == 1 and snapshots[0]["record"]["revision"] == 34
        for _ in range(20):
            state.retry_journal()
        state._durability.barrier()
        assert len(observed_threads) == 1
    finally:
        state._durability.close()
        state._close_log()


def test_optional_compaction_failure_does_not_block_later_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight.durability import write_behind

    state, path, _ = _st_make_retained_journal(tmp_path)
    original = path.read_bytes()

    @write_behind(required=False)
    def broken(_owner):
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
        state._close_log()


def test_reader_refusing_replacement_skips_compaction_without_pausing_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    import vnflight.jsonl_store as jsonl_store
    from host_spec_helpers import Clock

    state, path, _ = _st_make_retained_journal(tmp_path)
    clock = Clock()
    monkeypatch.setattr(jsonl_store, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.advance))
    original = path.read_bytes()
    monkeypatch.setattr(state, "_MAX_TRANSACTION_JOURNAL_BYTES", 10)
    attempts: list[Any] = []

    def held(_source, target):
        attempts.append(target)
        error = PermissionError(13, "The process cannot access the file")
        error.winerror = 32
        raise error

    monkeypatch.setattr(jsonl_store.os, "replace", held)
    try:
        assert state._maybe_rewrite_transaction_journal.__wrapped__(state) is False
        assert len(attempts) > 1
        assert path.read_bytes() == original
        assert state._journal_attempt["ok"]
        with state._lock:
            assert state._transport_status_locked()["state"] == "healthy"
    finally:
        state._durability.close()
        state._close_log()


def test_admin_reset_rejects_noncanonical_slot_keys_before_mutating_any_slot(tmp_path):
    from vnflight.credentials import Credential, CredentialBinding, CredentialRole
    mgr, client, _, _, _, mem = _inmem_bridge_client(tmp_path)
    slot = client.credential.binding.slot_id
    admin = mem(client.bridge_url, credential=Credential(CredentialRole.ADMIN,
        CredentialBinding(client.bridge_url, mgr.bridge_launch_id), mgr.admin_token))
    game = mgr.get(slot)
    try:
        stale = game.reset_scope()
        assert game.reset()
        game.push_event(dict(type="narration", text="Must survive"))
        live = game.reset_scope()
        alias = "0" + str(slot)
        for i, (targets, status) in enumerate([
            ({str(slot): stale}, 409), ({alias: stale}, 400), ({str(slot): live, alias: stale}, 400),
        ]):
            code, _ = admin._request("POST", client.bridge_url + "/reset", dict(
                origin="client", request_id=f"scope-{i}", issued_against=targets))
            assert code == status
            assert game.reset_scope() == live
            assert game.transcript[-1]["text"] == "Must survive"
    finally:
        game._durability.close()


@pytest.mark.parametrize("warm", [False, True])
def test_eviction_does_not_change_late_action_confirmation(tmp_path, warm):
    mgr, client, shim, _, _, _ = _inmem_bridge_client(tmp_path)
    game = mgr.get(client.credential.binding.slot_id)
    game._MAX_ACT_TRANSACTIONS = 1

    def dispatch(nonce):
        body = dict(name="act", nonce=nonce, reset_generation=game.reset_generation,
                    args=dict(index=1, decision=game.get_state()["decision"]))
        assert client._post("/command", body)[0] == 200
        assert shim("GET", "/command")[1]["command"]["nonce"] == nonce

    try:
        assert shim("POST", "/request", dict(type="choice_request", id="old", choices=["A", "B"]))[0] == 200
        dispatch("first")
        assert shim("POST", "/event", dict(type="game_resumed", reason="rollback"))[0] == 200
        assert shim("GET", "/command")[1]["command"] is None
        assert game.get_action_transaction("first")["outcome_unconfirmed"]
        assert shim("POST", "/request", dict(type="choice_request", id="new", choices=["C", "D"]))[0] == 200
        for nonce in ["second", "third"]:
            dispatch(nonce)
            assert shim("POST", "/event", dict(type="command_result", command="act", nonce=nonce,
                success=False, error="refused", execution_pending=False, execution_applied=False))[0] == 200
        assert "first" not in game._act_transactions
        if warm:
            assert game.get_action_transaction("first")["outcome_unconfirmed"]
        assert shim("POST", "/event", dict(type="command_result", command="act", nonce="first",
            success=True, execution_pending=False, execution_applied=True, resolved_as="choice"))[0] == 200
        assert game.transcript[-1]["success"]
        tx = game.get_action_transaction("first")
        assert tx["transaction_state"] == "settled" and tx["late_outcome_confirmed"]
        assert not tx.get("outcome_unconfirmed")
    finally:
        game._durability.close()
