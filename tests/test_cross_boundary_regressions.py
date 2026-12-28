"""Cross-boundary regressions, pinned end to end."""
from vnflight import act_settle_handlers as _act_settle_handlers
import os
import json
import threading
from collections import deque
from types import SimpleNamespace

import pytest

from vnflight import format as fmt
from vnflight import handlers
from vnflight.client import BridgeClient
from vnflight.bridge import GameState
from test_shim_static import load_shim_functions


def test_save_slot_rebuilds_engine_location_and_restores_original(tmp_path):
    config = SimpleNamespace(savedir=str(tmp_path))
    location = SimpleNamespace(directory=config.savedir)
    metadata = []
    lifecycle = []
    def start_scanner():
        assert lifecycle[-1] == "quit"
        lifecycle.append("init")
        location.directory = config.savedir
    engine = SimpleNamespace(
        config=config,
        savelocation=SimpleNamespace(init=start_scanner, quit=lambda: lifecycle.append("quit")),
        loadsave=SimpleNamespace(init=lambda: metadata.append(location.directory)),
    )
    ns = load_shim_functions("_vnf_apply_save_slot", "_vnf_rebuild_save_location", namespace={
        "renpy": engine, "os": os, "_vnf_original_savedir": None,
        "_vnf_reload_persistent": lambda: None,
        "_vnf_text": str, "_vnf_log": lambda message: None,
    })
    for slot in ("alice", "bob", ""):
        ns["_vnf_apply_save_slot"](slot)
        expected = tmp_path / "vnflight" / slot if slot else tmp_path
        assert location.directory == str(expected)
        assert metadata[-1] == str(expected)


def test_button_numbers_include_pending_choices():
    buttons = [{"label": label, "index": i, "category": "actions"}
               for i, label in enumerate(("Examine desk", "Open drawer", "Read note"), 1)]
    pending = {"type": "choice", "choices": [
        {"index": 1, "label": "Go left"}, {"index": 2, "label": "Go right"}]}
    rendered = {"_data": {"buttons": buttons, "pending": pending}}
    assert handlers._button_label_for_rendered_index(rendered, 3) == "Examine desk"
    assert handlers._button_label_for_rendered_index(rendered, 4) == "Open drawer"
    assert handlers._button_label_for_rendered_index(rendered, 5) == "Read note"


@pytest.mark.parametrize("target", ["Yes", "confirm:Yes"])
def test_duplicate_screen_labels_refuse_or_preserve_explicit_identity(target):
    from test_handlers import MockClient
    client = MockClient()
    interactions = [{"id": screen + ":Yes", "display_label": "Yes", "type": "nav",
                     "source": "button", "screen": screen, "index": index}
                    for index, screen in enumerate(("menu", "confirm"), 1)]
    client._state = {"status": "running", "game_state": {"interactions": interactions}}
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, {})
    result = handlers.handle_act(ctx, {"target": target, "wait": False})
    actions = [call for call in client.action_calls if call[0] == "act"]
    if target == "Yes":
        assert result.get("_ambiguous_act_target") and not actions
    else:
        assert result.get("ok")
        assert actions == [("act", "confirm:Yes")]


@pytest.mark.parametrize("code", [401, 403, 404])
def test_http_rejection_is_not_unknown_acceptance(monkeypatch, code):
    client = BridgeClient("http://localhost:1")
    monkeypatch.setattr(client, "_get", lambda *a, **kw: (200, {"reset_generation": 0}))
    monkeypatch.setattr(client, "_post", lambda *a, **kw: (code, {"error": "refused"}))
    result = client.act_transaction("Look")
    assert result["transaction_state"] == "failed"
    assert result["error"] == "refused"
    assert not result.get("pending")


@pytest.mark.parametrize("number,label", [(3, "Examine desk"), (4, "Open drawer"), (5, "Read note")])
def test_act_uses_button_number_after_two_live_choices(number, label):
    from test_handlers import MockClient
    client = MockClient()
    client._pending = {"type": "choice_request", "id": "menu", "choices": ["Go left", "Go right"]}
    client._state = {
        "status": "waiting_for_input", "pending_request": client._pending,
        "game_state": {"screen_buttons": [
            {"label": text, "index": index, "category": "actions", "actions": ["Function"]}
            for index, text in enumerate(("Examine desk", "Open drawer", "Read note"), 1)]},
    }
    ctx = handlers.HandlerContext(client)
    shown = handlers.handle_state(ctx, {"brief": False})
    assert label in str(shown.get("buttons") or shown.get("pending"))
    result = handlers.handle_act(ctx, {"target": str(number), "wait": False})
    assert result["ok"]
    assert [call for call in client.action_calls if call[0] == "act"] == [("act", label)]


def test_reset_preserves_monotonic_event_sequence():
    state = GameState()
    state.push_event({"type": "narration", "text": "Before"})
    before = state.event_counter
    state.reset()
    state.push_event({"type": "narration", "text": "After"})
    assert state.event_counter > before


def test_status_only_followup_is_visible_and_preserved():
    delta = {"status": "Trust: 1 -> 2"}
    assert handlers._meaningful_rendered_output(delta)
    assert handlers._visible_output_signature(delta) != handlers._visible_output_signature({})
    result = {"text": "Earlier dialogue"}
    handlers._merge_newer_render(result, delta, keep_story=True, adopt_state=False)
    assert result["status"] == delta["status"]


def test_rejected_json_followup_keeps_consumed_script_story_and_status_shape():
    row = {"type": "dialogue", "character": "Elara", "text": "What is it?"}
    followup = {"story": [row], "_data": {"story": [row]}, "status": {"trust": "+1"}}
    result = {"warning": "still settling"}
    handlers._merge_newer_render(result, followup, keep_story=True, adopt_state=False)
    public = handlers.strip_internal_result_fields(result)
    assert public["story"] == [row]
    assert public["status"] == {"trust": "+1"}


def queued_act(state, nonce="one"):
    command = {"name": "act", "args": {"index": 1}, "nonce": nonce,
               "reset_generation": state.reset_generation}
    ok, message, ack = state.submit_command_with_ack(command)
    assert ok, message
    return command


def test_resume_cancels_undispatched_act_and_reopens_admission():
    state = GameState()
    queued_act(state)
    state.push_event({"type": "game_resumed"})
    assert state.get_action_transaction("one")["transaction_state"] == "failed"
    queued_act(state, "two")


def test_native_failure_replaces_provisional_applied_receipt():
    state = GameState()
    queued_act(state)
    state.consume_command()
    state.push_event({"type": "command_result", "command": "act", "nonce": "one", "success": True})
    state.push_event({"type": "command_result", "command": "act", "nonce": "one", "success": False, "error": "modal blocked"})
    result = state.get_action_transaction("one")
    assert result["transaction_state"] == "failed"
    assert result["error"] == "modal blocked"
    queued_act(state, "two")


def test_crash_truncated_journal_repairs_only_the_incomplete_tail(tmp_path):
    state = GameState()
    path = tmp_path / "journal.jsonl"
    valid = json.dumps({"journal_type": "act_transaction_meta", "reset_generation": 4, "next_action_id": 9}) + "\n"
    path.write_bytes(valid.encode() + b'{"journal_type": "act_trans')
    state._transaction_log_path = str(path)
    state._load_transaction_journal()
    assert state.reset_generation == 4
    assert path.read_text() == valid


def test_json_wait_timeout_keeps_story(capsys):
    from vnflight import cli
    row = {"type": "narration", "text": "Do not lose this.", "_seq": 5}
    args = SimpleNamespace(json=True)
    cli._emit_cli_result(args, {"status": "timeout", "story": [row]})
    result = json.loads(capsys.readouterr().out)
    assert any(e.get("text") == row["text"] for e in result["story"])
    assert "_seq" not in result["story"][0]


def test_numeric_retry_refuses_changed_menu(monkeypatch):
    client = SimpleNamespace(pending=lambda: None)
    ctx = handlers.HandlerContext(client)
    monkeypatch.setattr(_act_settle_handlers, "_run_resync_for_act_retry", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(_act_settle_handlers, "handle_state", lambda *a, **k: {"pending": "1. Different choice"})
    result = handlers._retry_failed_act_after_resync(
        ctx, {"ok": False, "error": "No active choice request"},
        target=1, act_target=1, pre_rendered={"pending": "1. Original choice"})
    assert result["ok"] is False
    assert "surface changed" in result["_resync_failed"]


def test_complete_journal_tail_gets_newline_before_append(tmp_path):
    state = GameState()
    path = tmp_path / "journal.jsonl"
    valid = json.dumps({"journal_type": "act_transaction_meta", "reset_generation": 4})
    path.write_text(valid, encoding="utf-8")
    state._transaction_log_path = str(path)
    state._load_transaction_journal()
    assert path.read_text() == valid + "\n"


def test_invalid_interior_journal_record_is_not_discarded(tmp_path):
    from vnflight.bridge import TransactionJournalError
    state = GameState()
    path = tmp_path / "journal.jsonl"
    content = b'{"broken":\n{}\n'
    path.write_bytes(content)
    state._transaction_log_path = str(path)
    with pytest.raises(TransactionJournalError):
        state._load_transaction_journal()
    assert path.read_bytes() == content


def test_journal_backlog_applies_backpressure_without_consuming_event(monkeypatch):
    from vnflight.bridge import TransactionJournalError
    state = GameState()
    state._MAX_TRANSACTION_EVENT_BACKLOG = 2
    state._transaction_event_backlog = [("one", "a"), ("one", "b")]
    monkeypatch.setattr(state, "_flush_transaction_events", lambda: False)
    before = state.event_counter
    with pytest.raises(TransactionJournalError):
        state.push_event({"type": "narration", "text": "Retry me"})
    assert state.event_counter == before
    assert len(state._transaction_event_backlog) == 2


def test_synthetic_terminal_log_rows_follow_their_trigger():
    state = GameState()
    state._flush_log = lambda: None
    state.push_event({"type": "narration", "text": "Goodbye"})
    state.push_event({"type": "context", "context": "main_menu"})
    rows = [json.loads(line) for line in state._log_buffer]
    sequences = [row["_seq"] for row in rows]
    assert sequences == sorted(sequences)
    assert len(sequences) == len(set(sequences))


def test_slot_journal_restore_does_not_hold_manager_lock(tmp_path, monkeypatch):
    from vnflight.bridge import SlotManager
    manager = SlotManager(storage_dir=str(tmp_path))
    configure = GameState.configure_identity
    observed = []
    def checking_configure(state, *args, **kwargs):
        acquired = manager._lock.acquire(blocking=False)
        observed.append(acquired)
        if acquired:
            manager._lock.release()
        return configure(state, *args, **kwargs)
    monkeypatch.setattr(GameState, "configure_identity", checking_configure)
    result = manager.assign_reserved("smoke", 123, "test-token")
    assert result["status"] == "assigned"
    assert observed == [True]


def test_archive_compaction_does_not_hold_manager_lock(tmp_path, monkeypatch):
    from vnflight.bridge import SlotManager
    manager = SlotManager(storage_dir=str(tmp_path))
    manager._MAX_TRANSACTION_ARCHIVES = 0
    slot = manager.assign("smoke", game_pid=123)
    queued_act(manager.get(slot))
    compact = manager._compact_transaction_archive_index
    observed = []
    def checking_compact():
        acquired = manager._lock.acquire(blocking=False)
        observed.append(acquired)
        if acquired:
            manager._lock.release()
        return compact()
    monkeypatch.setattr(manager, "_compact_transaction_archive_index", checking_compact)
    assert manager.free(slot)
    assert observed == [True]


def test_private_bridge_cleanup_does_not_treat_failed_listing_as_empty():
    from vnflight.mcp import stop_owned_games
    ctx = SimpleNamespace(client=SimpleNamespace(list_slots=lambda: None))
    assert "error" in stop_owned_games(ctx)


@pytest.mark.parametrize("invalid_payload", [True, False])
def test_shim_serialization_failure_is_distinct_from_truncated_reply(invalid_payload):
    import ast
    from test_shim_static import parse_shim_python, exec_shim_nodes
    node = next(n for n in parse_shim_python().body
                if isinstance(n, ast.ClassDef) and n.name == "VNFBridgeClient")
    sent = []
    def send(*args, **kwargs):
        sent.append(True)
        return SimpleNamespace(read=lambda: b'{"truncated":')
    ns = {
        "json": json, "_VNF_HAS_URLLIB": True, "_vnf_is_legacy": False,
        "_vnf_text": str, "_vnf_log": lambda message: None,
        "_vnf_urllib_request": SimpleNamespace(
            Request=lambda *a, **k: SimpleNamespace(), urlopen=send),
    }
    exec_shim_nodes([node], ns)
    cls = ns["VNFBridgeClient"]
    client = cls.__new__(cls)
    client._cfg = SimpleNamespace(enabled=True, debug=False)
    import threading
    client._lock = threading.RLock()
    client.slot_id = 7
    client._url = lambda path: "http://localhost" + path
    client._auth_headers = lambda: {}
    client._closed = False
    result = client._post("/event", {(1, 2): "bad key"} if invalid_payload else {"type": "narration"})
    if invalid_payload:
        assert result["_vnf_delivery_rejected"] is True
        assert not sent
    else:
        assert result is None  # Delivery may have happened; keep retry semantics.
        assert sent


@pytest.mark.parametrize("wait,timeout", [(False, 10), (True, 0)])
def test_full_critical_queue_does_not_wait_on_main_thread_or_past_deadline(wait, timeout):
    import ast
    import threading
    import time
    from test_shim_static import parse_shim_python, exec_shim_nodes
    node = next(n for n in parse_shim_python().body
                if isinstance(n, ast.ClassDef) and n.name == "VNFBridgeClient")
    ns = {"time": time, "threading": threading, "_vnf_log": lambda message: None}
    exec_shim_nodes([node], ns)
    cls = ns["VNFBridgeClient"]
    client = cls.__new__(cls)
    class NoWaitCondition:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def wait(self, timeout): raise AssertionError("must not block this producer")
        def notify_all(self): pass
    client._outbox_condition = NoWaitCondition()
    client._engine_thread = threading.current_thread()
    client._critical_event_limit = 1
    client._critical_event_items = {"held": object()}
    client._outbox = []
    client._lifecycle_gap_item = None
    client._story_gap_item = None
    client._source_event_serial = 0
    client._source_id = 'critical-capacity-fixture'
    result = client._queue_post("/event", {"type": "command_result", "command": "set",
                                         "nonce": "new", "success": True}, wait=wait, timeout=timeout)
    assert result is None
    assert len(client._critical_event_items) == 1
    assert len(client._outbox) == 1
    assert client._outbox[0]['data']['reason'] == 'critical_queue_full'
