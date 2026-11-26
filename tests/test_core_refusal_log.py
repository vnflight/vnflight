"""Core refusal evidence: captured at the refusal, written off the action path.

Core's pre-submission refusals never
reach the shim, so core keeps its own evidence locally, without sending
another game command.
"""
import json
import threading
import time

import pytest

from test_act_observation_receipts_http import make_hub
from test_input_retirement_http import bridge  # noqa: F401  (fixture)
from vnflight import handlers, refusal_log


def wait_for(path, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            with refusal_log._refusal_log_lock:
                if not refusal_log._refusal_log_state["writing"]:
                    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        time.sleep(0.02)
    raise AssertionError("no refusal evidence written")


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    return tmp_path / "data"


def test_pre_submission_refusal_is_recorded_with_both_tables(bridge, data_dir, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "raw")
    client, game, rows, ctx = make_hub(bridge, "owned-core-refusal-log")
    handlers.handle_tool(ctx, "state", {})
    plus = dict(id="plus", source="button", type="button", display_label="+1", label="+1",
                screen="notify", enabled=True)
    game.push_event(dict(type="game_state", interactions=rows + [plus], screen_buttons=rows,
                         screen_texts=["Gold: 5"]))
    result = handlers.handle_tool(ctx, "act", dict(target="1", wait=False))
    assert result.get("reason") == "stale_numbered_surface"
    # Evidence is per call (inside the lane), never shared scratch.
    assert not hasattr(ctx, "_act_preread")
    assert handlers._ACT_REFUSAL_CAPTURE.get() is None
    path = refusal_log.refusal_log_path(client)
    assert path is not None and str(path).startswith(str(getattr(
        getattr(client, "session_runtime", None), "data_dir", None) or data_dir))
    entries = wait_for(path)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["trigger"] == "refused" and entry["tool"] == "act" and entry["target"] == "1"
    assert [row["label"] for row in entry["shown_controls"]] == ["Tavern", "Market"]
    assert entry["shown_decision"]["surface"] != entry["current_decision"]["surface"]
    assert entry["diag_id"].startswith("core-")


def test_successful_act_writes_nothing(bridge, data_dir):
    client, game, rows, ctx = make_hub(bridge, "owned-core-refusal-quiet")
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", dict(target="1", wait=False))
    assert not result.get("error")
    time.sleep(0.2)
    path = refusal_log.refusal_log_path(client)
    assert path is None or not path.exists()


def test_one_writer_bounded_queue_and_dropped_writes(tmp_path, monkeypatch):
    path = tmp_path / "log" / "core.log"
    started, release, threads = threading.Event(), threading.Event(), []
    real_thread = threading.Thread

    def counting_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    calls = []

    def stalled(target, text):
        calls.append(text)
        if len(calls) == 1:
            started.set()
            release.wait(5)
            raise OSError("disk stalled then failed")
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(text)

    monkeypatch.setattr(refusal_log.threading, "Thread", counting_thread)
    monkeypatch.setattr(refusal_log, "_refusal_log_append", stalled)
    monkeypatch.setattr(refusal_log, "refusal_log_path", lambda client: path)
    refused = {"transaction_state": "rejected", "error": "Did not act.", "reason": "x"}
    assert refusal_log.record_refusal(None, "act", {"target": "1"}, None, refused)
    assert started.wait(2)
    for _ in range(40):
        refusal_log.record_refusal(None, "act", {"target": "1"}, None, refused)
    assert len(threads) == 1  # requests during the stalled write join it
    release.set()
    threads[0].join(5)
    lines = path.read_text(encoding="utf-8").splitlines()
    # The first entry's write failed and was dropped; of the 40 queued
    # during the stall, 32 were kept and 8 counted as dropped.
    assert lines[0] == '{"dropped_entries": 8}'
    assert sum(1 for line in lines if line.startswith('{"action_nonce"')) == 32
    assert refusal_log._refusal_log_state["writing"] is False


def test_oversized_records_are_capped_and_a_missing_file_is_not_rotated(tmp_path):
    # Game-authored tables and errors are unbounded.
    huge = {"diag_id": "core-1", "t": 1.0, "trigger": "refused", "error": "x" * 200000,
            "shown_controls": [{"label": "y" * 1000}] * 300, "attempts": ["z" * 5000] * 50}
    line = refusal_log._refusal_log_line(huge)
    assert len(line) <= refusal_log._REFUSAL_LOG_RECORD_BYTES
    record = json.loads(line)
    assert record["truncated"] is True and record["original_bytes"] > len(line)
    path = tmp_path / "fresh" / "core.log"
    refusal_log._refusal_log_append(path, line + "\n")  # no file yet: nothing to rotate
    assert path.exists() and not path.with_name(path.name + ".1").exists()
    near_cap = "y" * (refusal_log._REFUSAL_LOG_RECORD_BYTES - 1) + "\n"
    for _ in range(40):  # ~2.5 MiB of capped records: rotates, never overflows
        refusal_log._refusal_log_append(path, near_cap)
    assert path.stat().st_size <= refusal_log._REFUSAL_LOG_LIMIT_BYTES
    assert path.with_name(path.name + ".1").stat().st_size <= refusal_log._REFUSAL_LOG_LIMIT_BYTES


def test_queue_is_bounded_by_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(refusal_log, "refusal_log_path", lambda client: tmp_path / "q.log")
    monkeypatch.setattr(refusal_log.threading, "Thread", lambda *a, **k: type(
        "Idle", (), {"start": lambda self: None})())
    monkeypatch.setitem(refusal_log._refusal_log_state, "writing", False)
    monkeypatch.setitem(refusal_log._refusal_log_state, "queued_bytes", 0)
    monkeypatch.setitem(refusal_log._refusal_log_state, "overflow", 0)
    monkeypatch.setattr(refusal_log, "_refusal_log_pending", __import__("collections").deque())
    refused = {"transaction_state": "rejected", "error": "e" * 60000, "reason": "x"}
    for _ in range(20):
        refusal_log.record_refusal(None, "act", {}, None, refused)
    assert refusal_log._refusal_log_state["queued_bytes"] <= refusal_log._REFUSAL_LOG_QUEUE_BYTES
    assert refusal_log._refusal_log_state["overflow"] > 0


def test_client_decision_refusal_records_the_failed_check(bridge, data_dir, monkeypatch):
    # "Did not act: the decision changed" on an identical screen left no
    # clue; the refusal record now names the check that failed.
    from vnflight import client as client_module
    client, game, rows, ctx = make_hub(bridge, "owned-core-refusal-change")
    handlers.handle_tool(ctx, "state", {})
    monkeypatch.setattr(client_module, "decision_change", lambda *a, **kw: "target_occurrence 3 -> 7")
    result = handlers.handle_tool(ctx, "act", dict(target="Tavern", wait=False, auto_retry=False))
    assert result.get("reason") == "timeline_superseded"
    assert "target_occurrence" not in handlers.render_tool_result_text(result)
    entry = wait_for(refusal_log.refusal_log_path(client))[0]
    assert entry["stale_details"] == {"change": "target_occurrence 3 -> 7"}
