"""Regression checks for readers, receipt ownership and lifecycle transitions."""
import copy
import json
import os
import secrets
import threading
import time
from pathlib import Path

import pytest

import credential_helpers
from credential_helpers import provision
from in_memory_bridge_transport import InMemoryBridgeTransport
from test_handlers import MockClient, _scraped_button_state
from test_operator_session_retention import URL as DEAD_URL, dead_bridge_identity, record as op_record, seed as op_seed
from vnflight import format as vnflight_format
from vnflight import handlers, launch_isolation, save_scan, session_runtime
from vnflight.bridge import SlotManager
from vnflight.cleanup_obligations import CleanupObligations
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialBinding, CredentialError, write_private_document
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.lib import _acquire_launch_lockfile, _release_launch_lockfile
from vnflight.presented_table import without_screen
from vnflight.result_json import friendly_json_result
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


@pytest.fixture
def running_bridge(tmp_path, monkeypatch):
    transport = InMemoryBridgeTransport(tmp_path / "bridge", load_archives=False).install(monkeypatch)
    try:
        yield transport
    finally:
        transport.close()


def shim_request(client: BridgeClient, method: str, url: str, payload: dict | None = None):
    return credential_helpers.shim_request(client, method, url, payload)


def _push_shim_event(client: BridgeClient, payload: dict, *, seq: int | None = None):
    if seq is None:
        client.fixture_source_sequence += 1
        seq = client.fixture_source_sequence
    body = dict(
        payload,
        _shim_instance=client.fixture_shim_instance,
        _source_lane="story",
        _source_seq=seq,
    )
    code, resp = shim_request(client, "POST", client._url("/event"), body)
    assert code == 200, (code, resp)
    return resp


def test_free_writes_nothing_after_seal_or_without_actions(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path))

    # 1. Non-act run: should leave no unindexed, unsealed transactions_*.jsonl orphan after free.
    slot_empty = manager.assign("non_act_session")
    game_empty = manager.get(slot_empty)
    empty_journal = Path(game_empty._transaction_log_path)
    assert manager.free(slot_empty) is True

    # 2. Act run: terminal `act_transaction_seal` row must remain the final row of the journal.
    slot_act = manager.assign("act_session")
    game_act = manager.get(slot_act)
    assert game_act.submit_command_with_ack(
        {"name": "act", "args": {"index": 1}, "nonce": "act-1", "reset_generation": 0}
    )[0]
    act_journal = Path(game_act._transaction_log_path)
    assert manager.free(slot_act) is True
    rows = [json.loads(line) for line in act_journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    last_row_type = rows[-1].get("journal_type") if rows else None

    assert not empty_journal.exists() and last_row_type == 'act_transaction_seal'


def test_only_the_originating_reset_can_resume_a_fence(running_bridge, monkeypatch):
    client = provision(running_bridge, "reset-owner")
    slot = running_bridge.slots.get(client.credential.binding.slot_id)
    _push_shim_event(client, {"type": "narration", "text": "Before crash"})
    _push_shim_event(client, {"type": "anomaly", "kind": "renpy_exception", "description": "ZeroDivisionError: boom"})
    assert (client.state().get("anomaly") or {}).get("kind") == "renpy_exception"

    # Shim S1 posts /reset with carry_story=True while disk persistence transiently fails -> 503 fence:
    real_persist = slot._persist_transaction_meta
    fail_once = [True]

    def flaky_persist(*a, **kw):
        if fail_once[0]:
            return False
        return real_persist(*a, **kw)

    monkeypatch.setattr(slot, "_persist_transaction_meta", flaky_persist)
    s_code, _ = shim_request(
        client,
        "POST",
        client._url("/reset"),
        {
            "carry_story": True,
            "_shim_instance": client.fixture_shim_instance,
            "_source_lane": "story",
            "_source_seq": 99,
        },
    )
    assert s_code == 503 and slot._generation_fence is not None

    from vnflight.reservations import Busy
    with pytest.raises(Busy) as refused:
        slot.reset(source={"_shim_instance": "new-game", "_source_lane": "story", "_source_seq": 1})
    assert refused.value.not_applied
    original = slot._generation_fence.source
    fail_once[0] = False
    assert slot.reset(source=original)
    assert slot.anomaly_flag is None
    assert any(e.get("text") == "Before crash" for e in slot.transcript)


@pytest.mark.parametrize("interrupt", [False, True])
def test_late_action_correction_after_shim_replacement(running_bridge, interrupt):
    client = provision(running_bridge, "retired-receipt")
    s1 = client.fixture_shim_instance
    code, adm = client._post(
        "/command",
        {
            "name": "act",
            "nonce": "menu-action",
            "reset_generation": 0,
            "args": {"index": 1, "label": "Open Log", "id": "hud:Log"},
        },
    )
    assert code == 200, adm
    p_code, _ = shim_request(client, "GET", client._url("/command"))
    assert p_code == 200
    _push_shim_event(
        client,
        {
            "type": "command_result",
            "command": "act",
            "nonce": "menu-action",
            "success": True,
            "execution_pending": True,
            "resolved_as": "button",
            "label": "Open Log",
        },
    )

    # Shim reloads S1 -> S2:
    s2 = secrets.token_hex(16)
    a_code, _ = shim_request(
        client,
        "POST",
        client.bridge_url + "/slots/assign",
        {
            "game_id": "retired-receipt",
            "game_pid": client.fixture_game_pid,
            "launch_id": client.credential.binding.game_launch_id,
            "shim_instance": s2,
            "replaces": s1,
            "shim_protocol_version": SHIM_PROTOCOL_VERSION,
        },
    )
    assert a_code == 200

    # S1 delivers first post-replacement receipt (navigation_entered=True -> settled):
    r1_code, _ = shim_request(
        client,
        "POST",
        client._url("/event"),
        {
            "type": "command_result",
            "command": "act",
            "nonce": "menu-action",
            "success": True,
            "execution_pending": False,
            "resolved_as": "button",
            "navigation_entered": True,
            "label": "Open Log",
            "_shim_instance": s1,
            "_source_lane": "story",
            "_source_seq": 50,
        },
    )
    assert r1_code == 200
    first_drain = client._wait_action_transaction(
        "menu-action", timeout=1, on_events=lambda events: interrupt)
    assert any(e.get("navigation_entered") for e in first_drain.events)

    # S1 delivers late failure-correction receipt (`_source_seq=51`):
    r2_code, _ = shim_request(
        client,
        "POST",
        client._url("/event"),
        {
            "type": "command_result",
            "command": "act",
            "nonce": "menu-action",
            "success": False,
            "execution_pending": False,
            "resolved_as": "button",
            "error": "Screen callback failed after enter",
            "_shim_instance": s1,
            "_source_lane": "story",
            "_source_seq": 51,
        },
    )
    assert r2_code == 200
    second_drain = client._wait_action_transaction("menu-action", timeout=0.2)
    correction_events = [e for e in second_drain.events if e.get("success") is False]

    assert second_drain.transaction["transaction_state"] == "failed"
    assert second_drain.transaction["error"] == "Screen callback failed after enter"
    # An acknowledged receipt may have been compacted into its verdict.
    if interrupt:
        assert len(correction_events) == 1
        assert not any(e.get("navigation_entered") for e in second_drain.events)


def test_private_input_preflight_can_follow_a_completed_field():
    client = BridgeClient()
    state = {
        "instance_id": "game",
        "reset_generation": 1,
        "pending_request": {"type": "input_request", "id": "req-1", "prompt": "First Name?"},
    }
    results = {
        "req-1": {
            "instance_id": "game",
            "reset_generation": 1,
            "current_instance_id": "game",
            "current_reset_generation": 1,
            "request_id": "req-1",
            "status": "available",
        },
        "req-2": {
            "instance_id": "game",
            "reset_generation": 1,
            "current_instance_id": "game",
            "current_reset_generation": 1,
            "request_id": "req-2",
            "status": "available",
        },
    }

    def get(path, params=None, timeout=3):
        if path == "/state":
            return 200, copy.deepcopy(state)
        if path == "/input-result":
            return 200, copy.deepcopy(results[params["request_id"]])
        return 404, {}

    def post(path, body, timeout=3):
        results[body["request_id"]].update(
            status="pending",
            input_nonce="nonce-" + body["request_id"],
            submitted_text=body["text"],
        )
        return 200, {"ok": True, "accepted": True, "confirmed": False, "success": False}

    client._get = get
    client._post = post
    ctx = HandlerContext(client=client)

    first = handle_tool(ctx, "input_text", {"text": "Alice", "wait": False, "timeout": 0.05})
    assert first.get("input_pending") is True and client._pending_input is not None

    # Field 1 completes natively on the bridge and field 2 becomes active:
    results["req-1"].update(status="resolved", success=True, value="Alice", resolved_by="external")
    state["pending_request"] = {"type": "input_request", "id": "req-2", "prompt": "Last Name?"}

    second = handle_tool(ctx, "input_text", {"text": "Smith", "wait": False, "timeout": 0.2})
    assert second.get("input_pending") and results["req-2"]["submitted_text"] == "Smith"


def test_deferred_requests_age_from_observation_and_acted_prompts_stay_consumed(running_bridge, monkeypatch):
    client = provision(running_bridge, "prompt-cache")
    _push_shim_event(client, {"type": "context", "context": "gameplay"})
    code, _ = shim_request(
        client,
        "POST",
        client._url("/request"),
        {
            "type": "choice_request",
            "id": "req-fresh",
            "logical_request_id": "req-fresh",
            "choices": ["North", "South"],
            "_shim_instance": client.fixture_shim_instance,
            "_source_lane": "story",
            "_source_seq": 5,
        },
    )
    assert code == 200

    # Fetch through /pending on a wait that has to defer the decision.
    # A cached decision returned directly is intentionally consumed.
    client.cursor = 100
    client._last_poll_pending_at = running_bridge.clock.monotonic() - 5
    with monkeypatch.context() as patch:
        class SecondPoll(Exception):
            pass

        def poll(**kwargs):
            if client._last_poll_pending is not None:
                assert client._fresh_unacted_cached_pending()["id"] == "req-fresh"
                raise SecondPoll
            return []

        patch.setattr(client, "poll", poll)
        with pytest.raises(SecondPoll):
            client.wait(timeout=3, min_wait=4)

    # Now mark req-fresh as already acted on and simulate a failed `/events` read in `client.wait()` (`story_unread()`):
    client._remember_pending({"type": "choice_request", "id": "req-fresh", "choices": ["North", "South"]})
    client._acted_request_id = "req-fresh"
    monkeypatch.setattr(client, "_get", lambda *a, **kw: (503, {"error": "busy", "reason": "reservation_busy"}))
    failed_wait = client.wait(timeout=0.05)
    err_text = (failed_wait.transaction or {}).get("error") or ""

    assert '503' in err_text and 'decision' not in err_text.lower()


def test_story_drain_passes_automatic_choices_and_stops_on_compact_game_controls():
    auto_rendered = vnflight_format.format_state_text(
        vnflight_format.build_state_data(
            {
                "status": "running",
                "context": {"context": "in_game"},
                "pending_request": {
                    "type": "choice_request",
                    "id": "auto-1",
                    "choices": ["Continue"],
                    "_auto_advancing": True,
                },
                "game_state": {"context": "gameplay", "choices": ["Continue"], "screen_buttons": []},
            }
        )
    )
    data = vnflight_format.build_state_data(_scraped_button_state({
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {
            "context": "gameplay",
            "button_categories": {"map": {"header": 'MAP (act "<place>")', "compact": True}},
            "screen_buttons": [
                {"id": "map:FoggyLake", "label": "Foggy Lake", "screen": "map_hud",
                 "_category": "map", "actions": ["Jump"]},
            ],
        },
    }))
    compact_rendered = dict(vnflight_format.format_state_text(data), _data=data)
    assert handlers._rendered_game_controls(compact_rendered) is True
    stops_on_auto = handlers._story_tail_has_boundary(auto_rendered)
    stops_on_compact = handlers._story_tail_has_boundary(compact_rendered)

    assert not stops_on_auto and stops_on_compact
    from test_button_passage import AFM
    reading = dict(data, playback_status=AFM)
    sidebar = dict(compact_rendered, _data=reading)
    assert not handlers._story_tail_has_boundary(sidebar)
    assert not handlers._rendered_game_controls(sidebar)
    reading["_live_prompt_screens"] = ["map_hud"]
    assert handlers._story_tail_has_boundary(sidebar)
    # A new, non-automatic menu supersedes a stale request-less flag.
    raw = dict(type="choice_request", id="next", choices=["A", "B"])
    next_menu = dict(pending=True, _sole_option_auto_advancing=True, _data={"_pending_raw": raw})
    assert not handlers._pending_auto_advancing(next_menu)


def test_unnumbered_digit_tab_refusal_names_only_the_usable_selector():
    client = MockClient()
    buttons = [
        {"id": "1", "label": "1", "screen": "shop", "_category": "navigation", "actions": ["SetField"]},
        {"id": "3", "label": "3", "screen": "shop", "_category": "navigation", "actions": ["SetField"]},
        {"id": "shop:Buy", "label": "Buy", "screen": "shop", "_category": "other", "actions": ["Return"]},
        {"id": "shop:Leave", "label": "Leave", "screen": "shop", "_category": "other", "actions": ["Return"]},
    ]
    client._state = _scraped_button_state({"status": "running", "game_state": {"screen_buttons": buttons}})
    client._game_state = client._state["game_state"]
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})

    refusal = handle_tool(ctx, "act", {"target": "3", "wait": False})
    msg = refusal.get("error") or ""
    assert refusal.get("reason") == "ambiguous_digit_target"
    assert 'by="label"' in msg or '--by label' in msg
    assert '--by number' not in msg and 'by="number"' not in msg and 'no direct form' not in msg


def test_new_modal_blocks_label_act_on_second_read(running_bridge, monkeypatch):
    client = provision(running_bridge, "modal-turn")
    slot = running_bridge.slots.get(client.credential.binding.slot_id)
    slot.push_event({"type": "context", "context": "in_game"})
    slot.set_pending_request({"type": "choice_request", "id": "question", "choices": ["Ask", "Leave"], "timeline_serial": 1})
    base_interactions = [
        {"id": "choice:1", "index": 1, "choice_index": 1, "source": "choice", "type": "choice", "screen": "choice", "display_label": "Ask"},
        {"id": "choice:2", "index": 2, "choice_index": 2, "source": "choice", "type": "choice", "screen": "choice", "display_label": "Leave"},
    ]
    slot.push_event(
        {
            "type": "game_state",
            "choices": ["Ask", "Leave"],
            "screens": ["choice"],
            "modal_screens": [],
            "screen_buttons": [],
            "interactions": base_interactions,
        }
    )
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})

    real_state = client.state
    reads = [0]

    def racing_state(*a, **kw):
        reads[0] += 1
        snap = real_state(*a, **kw)
        if reads[0] == 1:
            modal_interactions = base_interactions + [
                {
                    "id": "confirm_panel:Cancel",
                    "index": 3,
                    "source": "button",
                    "type": "other",
                    "screen": "confirm_panel",
                    "display_label": "Cancel",
                }
            ]
            slot.push_event(
                {
                    "type": "screen_content",
                    "screens": ["choice", "confirm_panel"],
                    "texts": ["Confirm action?"],
                    "buttons": [{"id": "confirm_panel:Cancel", "label": "Cancel", "screen": "confirm_panel", "actions": ["Hide"]}],
                }
            )
            slot.push_event(
                {
                    "type": "game_state",
                    "choices": ["Ask", "Leave"],
                    "screens": ["choice", "confirm_panel"],
                    "modal_overlay_screens": ["confirm_panel"],
                    "choices_covered": True,
                    "screen_buttons": [{"id": "confirm_panel:Cancel", "label": "Cancel", "screen": "confirm_panel", "actions": ["Hide"]}],
                    "interactions": modal_interactions,
                }
            )
        return snap

    monkeypatch.setattr(client, "state", racing_state)
    monkeypatch.setattr(
        client,
        "act_transaction",
        lambda target, **kw: {"ok": True, "success": True, "action_outcome": "applied", "action_nonce": "dispatched-covered-choice"},
    )
    out = handle_tool(ctx, "act", {"target": "Leave", "wait": False})
    assert out.get("reason") == "target_hidden_by_panel"


def test_json_hides_withheld_status_and_automatic_numbers_and_distinguishes_pending():
    stripped = without_screen(
        {"story": "Queued line", "_stats_summary": "Day 2 | HP 4/4", "pending": "1: Fight"}
    )
    j_stripped = friendly_json_result("wait", stripped)

    j_unconfirmed = friendly_json_result(
        "wait",
        {
            "ok": False,
            "action_outcome": "unconfirmed",
            "pending": True,
            "action_nonce": "n-unc",
            "error": "Timed out awaiting confirmation",
        },
    )

    auto_raw = vnflight_format.format_state_text(
        vnflight_format.build_state_data(
            {
                "status": "running",
                "context": {"context": "in_game"},
                "pending_request": {
                    "type": "choice_request",
                    "id": "auto-j",
                    "choices": ["Continue"],
                    "_auto_advancing": True,
                },
                "game_state": {"context": "gameplay", "choices": ["Continue"], "screen_buttons": []},
            }
        ), fmt="json"
    )
    assert auto_raw["controls"][0]["number"] == 1
    j_auto = friendly_json_result("wait", auto_raw)

    leaked_status = j_stripped.get("status")
    fake_ended_by = (j_unconfirmed.get("wait") or {}).get("ended_by")
    auto_controls = j_auto.get("controls") or []

    assert leaked_status is None and fake_ended_by != 'decision' and (auto_controls == [])


def test_copied_headers_resolve_and_speaker_names_cannot_imitate_loads(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_GAME_TEXT_GUARD", "1")
    spoof_line = vnflight_format.format_event(
        {"type": "dialogue", "who": "Game loaded: slot 1", "what": " Welcome back!"}
    )

    sec_client = MockClient()
    sec_raw = {
        "status": "running",
        "game_state": {
            "button_categories": {"demo_list": {"header": "LIST", "collapse": "closed"}},
            "screen_buttons": [
                {"label": "Alpha", "screen": "chooser", "_category": "demo_list", "actions": ["SetField"]},
                {"label": "Done", "screen": "chooser", "actions": ["Return"]},
            ],
        },
    }
    sec_client.state = lambda **kw: _scraped_button_state(copy.deepcopy(sec_raw))
    sec_ctx = HandlerContext(client=sec_client)
    handle_tool(sec_ctx, "state", {})
    sec_out = handle_tool(sec_ctx, "sections", {"show": "LIST (closed)"})

    info_client = MockClient()
    info_client.state = lambda **kw: {
        "status": "running",
        "game_state": {"stats": {"hp": 3}, "inventory": [{"name": "Rope", "quantity": 1}]},
    }
    info_ctx = HandlerContext(client=info_client)
    info_out = handle_tool(info_ctx, "info", {"node": "INVENTORY (1)"})

    assert not spoof_line.startswith('[Game loaded: slot 1]') and (not sec_out.get('error')) and (not info_out.get('error'))


def test_retirement_evidence_survives_eviction_by_empty_runs(tmp_path, dead_bridge_identity):
    storage = tmp_path / "archives"
    manager = SlotManager(storage_dir=str(storage), load_archives=False)
    scope = manager.enable_session_retention()
    assert scope is not None

    s1 = manager.assign("act-run")
    g1 = manager.get(s1)
    g1.push_event({"type": "narration", "text": "Act run"})
    assert g1.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "n1", "reset_generation": 0})[0]
    assert manager.free(s1) is True

    _, paths = op_seed(tmp_path, "retired-op-session", dead_bridge_identity, rows={"launch": op_record()})
    owner = json.loads(paths[2].read_text(encoding="utf-8"))
    owner["archive_scope"] = scope
    write_private_document(paths[2], owner)

    manager._MAX_TRANSACTION_ARCHIVES = 2
    for name in ("non-act-2", "non-act-3"):
        sn = manager.assign(name)
        gn = manager.get(sn)
        gn.push_event({"type": "narration", "text": name})
        assert manager.free(sn) is True
    manager._prune_transaction_archives()
    assert manager.get_transaction_archive(1) is None

    pruned = session_runtime.prune_operator_sessions(tmp_path, CredentialBinding(DEAD_URL, "current-live"))
    assert pruned == ['retired-op-session']


@pytest.mark.skipif(os.name != "nt", reason="Windows mandatory byte-range lock & os.replace test")
def test_windows_lock_and_cleanup_writes_tolerate_transient_contention(tmp_path, monkeypatch):
    import msvcrt

    lock_path = tmp_path / "state.json.lock"
    fd_holder = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    msvcrt.locking(fd_holder, msvcrt.LK_NBLCK, 1)

    def release_soon():
        time.sleep(0.05)
        try:
            os.lseek(fd_holder, 0, os.SEEK_SET)
            msvcrt.locking(fd_holder, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd_holder)

    releaser = threading.Thread(target=release_soon, daemon=True)
    releaser.start()
    fd_acquired, lock_warn = _acquire_launch_lockfile(lock_path, 0.0, timeout=1.0)
    releaser.join(timeout=2.0)
    if fd_acquired is not None:
        _release_launch_lockfile(fd_acquired, lock_path)

    store = CleanupObligations(tmp_path / "cleanup_obligations.json")
    real_replace = os.replace
    attempts = [0]

    def transient_sharing_violation(src, dst):
        attempts[0] += 1
        if attempts[0] == 1 and Path(dst).name == "cleanup_obligations.json":
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", transient_sharing_violation)
    replace_ok = True
    try:
        store.retain("slot-1", "bridge-1", 1, 12345)
    except PermissionError:
        replace_ok = False

    assert fd_acquired is not None and replace_ok


def test_skip_unrelated_files_but_require_readable_installed_save_folder(tmp_path, monkeypatch):
    # 1. save_scan with an unreadable non-.save sibling (`locked.dat`):
    scan_dir = tmp_path / "saves_folder"
    scan_dir.mkdir()
    (scan_dir / "locked.dat").write_bytes(b"not a save")

    real_is_file = Path.is_file

    def guarded_is_file(self):
        if self.name == "locked.dat":
            raise PermissionError(13, "Access denied on non-save file")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    try:
        scan_out = save_scan.bounded_save_scan(scan_dir)
    finally:
        monkeypatch.setattr(Path, "is_file", real_is_file)
    scan_failed_on_non_save = scan_out.get("error") == "save_scan_failed"

    # 2. preflight_packaged_saves when `game/saves` hits PermissionError in Path.glob's scandir:
    install_dir = tmp_path / "commercial_install"
    (install_dir / "renpy").mkdir(parents=True)
    (install_dir / "renpy" / "__init__.py").write_text("version_tuple = (8, 5, 2, 0)\n", encoding="utf-8")
    local_saves = install_dir / "game" / "saves"
    local_saves.mkdir(parents=True)
    (local_saves / "1-1-LT1.save").write_bytes(b"unsigned player save")

    original = os.scandir
    def denied_scandir(path):
        if Path(path) == local_saves:
            raise PermissionError("Unable to read saves")
        return original(path)

    monkeypatch.setattr(os, "scandir", denied_scandir)
    with pytest.raises(CredentialError, match="Cannot verify installed saves"):
        launch_isolation.preflight_packaged_saves(install_dir)
    assert not scan_failed_on_non_save
