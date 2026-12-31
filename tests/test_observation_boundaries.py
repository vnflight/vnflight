"""Public recovery and lifecycle boundaries exercised over loopback."""
from vnflight import lifecycle_handlers

import asyncio
import json
import os
import secrets
import subprocess
import time
from types import SimpleNamespace as NS
import pytest
from credential_helpers import provision, shim_request
from test_session_runtime import running_bridge  # noqa: F401
from vnflight.action_outcome import mcp_tool_failed
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
from vnflight.client import BridgeClient, _BridgeHTTPConnection
from vnflight.credentials import (
    Credential,
    CredentialBinding,
    CredentialError,
    new_session,
    write_private_document,
)
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.launch_execution import remove_private_storage
from vnflight.overlay_presentation import _reset_timeline_context
from vnflight.presented_table import table_record


def _push_shim_event(client: BridgeClient, payload: dict, *, seq: int | None = None):
    if seq is None:
        client.fixture_source_sequence += 1
        seq = client.fixture_source_sequence
    body = dict(
        payload,
        _shim_instance=client.fixture_shim_instance,
        _source_lane="story",
        _source_seq=seq,
        _source_id=client.fixture_shim_instance,
    )
    code, resp = shim_request(client, "POST", client._url("/event"), body)
    assert code == 200
    return resp


def _publish_menu(
    client: BridgeClient,
    request_id: str,
    choices: list[str],
    *,
    buttons: list[dict] | None = None,
    button_categories: dict | None = None,
    timeline_serial: int = 1,
):
    full_items = [
        {"label": label, "index": idx, "disabled": False, "caption": False}
        for idx, label in enumerate(choices, 1)
    ]
    interactions = [
        {
            "id": str(idx),
            "display_label": label,
            "type": "choice",
            "disabled": False,
            "caption": False,
            "aliases": [],
            "source": "choice",
            "screen": "choice",
            "index": idx,
            "choice_index": idx,
        }
        for idx, label in enumerate(choices, 1)
    ]
    wire_buttons = []
    for offset, btn in enumerate(buttons or (), len(choices) + 1):
        bid = btn.get("id") or f"{btn.get('screen', 'hud')}:{btn['label']}"
        cat = btn.get("category", "other")
        interactions.append(
            {
                "id": bid,
                "display_label": btn["label"],
                "type": btn.get("type", "other"),
                "disabled": False,
                "caption": False,
                "aliases": [],
                "source": "button",
                "screen": btn.get("screen", "hud"),
                "index": offset,
                "category": cat,
                "binding_revision": btn.get("binding_revision", 1),
                "binding_support": "snapshot",
            }
        )
        wire_buttons.append(
            {
                "id": bid,
                "label": btn["label"],
                "screen": btn.get("screen", "hud"),
                "actions": btn.get("actions", ["ShowMenu"]),
                "is_selected": False,
                "is_disabled": False,
                "index": offset,
                "category": cat,
                "_category": cat,
            }
        )
    client.fixture_source_sequence += 1
    req_body = {
        "type": "choice_request",
        "id": request_id,
        "logical_request_id": request_id,
        "choices": choices,
        "full_items": full_items,
        "interactions": interactions,
        "timeline_serial": timeline_serial,
        "_shim_instance": client.fixture_shim_instance,
        "_source_lane": "story",
        "_source_seq": client.fixture_source_sequence,
        "_source_id": client.fixture_shim_instance,
    }
    if button_categories:
        req_body["button_categories"] = button_categories
    code, resp = shim_request(client, "POST", client._url("/request"), req_body)
    assert code == 200
    gs_event = {
        "type": "game_state",
        "context": "gameplay",
        "timeline_serial": timeline_serial,
        "interaction_serial": 1,
        "see_visuals": False,
        "interactions": interactions,
        "screen_buttons": wire_buttons,
    }
    if button_categories:
        gs_event["button_categories"] = button_categories
    _push_shim_event(client, gs_event)


@pytest.mark.parametrize("failure", ["connect", "expired"])
def test_unsent_attempt_is_not_replayed_by_wait(running_bridge, monkeypatch, failure):
    client = provision(running_bridge, "owned")
    _publish_menu(client, "req-1", ["Open the Pod Bay Doors", "Abort"])
    ctx = HandlerContext(client=client)
    state_out = handle_tool(ctx, "state", {})
    assert not state_out.get("error")
    real_connect = _BridgeHTTPConnection.connect
    fail_post = [True]

    def flaky_connect(self):
        if fail_post[0]:
            raise TimeoutError("simulated TCP SYN connect timeout before any HTTP byte sent")
        return real_connect(self)

    real_request = client._request

    def intercept_request(method, url, *args, **kwargs):
        if method == "POST" and url.endswith("/command") and fail_post[0]:
            if failure == "expired":
                kwargs["deadline"] = time.monotonic() - 1
            monkeypatch.setattr(_BridgeHTTPConnection, "connect", flaky_connect)
            try:
                return real_request(method, url, *args, **kwargs)
            finally:
                monkeypatch.setattr(_BridgeHTTPConnection, "connect", real_connect)
        return real_request(method, url, *args, **kwargs)

    monkeypatch.setattr(client, "_request", intercept_request)
    act_out = handle_tool(ctx, "act", {"target": "1", "wait": False, "result_timeout": 0.4})
    slot = running_bridge.slots.get(client.credential.binding.slot_id)
    assert slot.pending_commands == [] and slot._act_transactions == {}
    assert act_out["action_outcome"] == "refused" and "cancelled" not in str(act_out.get("error"))
    fail_post[0] = False
    handle_tool(ctx, "wait", {"timeout": 0.15})
    assert slot.pending_commands == [] and slot._act_transactions == {}


def test_retired_act_confirmation_survives_a_staged_reset(running_bridge, monkeypatch):
    client = provision(running_bridge, "owned")
    _publish_menu(client, "req-1", ["Strike", "Defend"])
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    s1_instance = client.fixture_shim_instance
    code, adm = client._post(
        "/command",
        {
            "name": "act",
            "nonce": "N1",
            "reset_generation": 0,
            "args": {"index": 1, "label": "Strike", "id": "1"},
        },
    )
    assert code == 200
    p_code, _ = shim_request(client, "GET", client._url("/command"))
    assert p_code == 200
    _push_shim_event(
        client,
        {
            "type": "command_result",
            "command": "act",
            "nonce": "N1",
            "success": True,
            "execution_pending": True,
            "resolved_as": "choice",
            "label": "Strike",
            "index": 1,
            "timeline_serial": 1,
        },
    )
    s2_instance = secrets.token_hex(16)
    code, assigned = shim_request(
        client,
        "POST",
        client.bridge_url + "/slots/assign",
        {
            "game_id": "owned",
            "game_pid": client.fixture_game_pid,
            "launch_id": client.credential.binding.game_launch_id,
            "shim_instance": s2_instance,
            "replaces": s1_instance,
            "shim_protocol_version": SHIM_PROTOCOL_VERSION,
        },
    )
    assert code == 200
    slot = running_bridge.slots.get(client.credential.binding.slot_id)
    real_persist = slot._persist_transaction_meta
    fail_once = [True]

    def flaky_persist(*a, **kw):
        if fail_once[0]:
            return False
        return real_persist(*a, **kw)

    monkeypatch.setattr(slot, "_persist_transaction_meta", flaky_persist)
    code, reset_resp = shim_request(
        client,
        "POST",
        client._url("/reset"),
        {"_shim_instance": s2_instance, "_source_lane": "story", "_source_seq": 1},
    )
    assert code == 503 and slot._generation_fence is not None
    fail_once[0] = False
    receipt = {
        "type": "command_result",
        "command": "act",
        "nonce": "N1",
        "success": True,
        "execution_pending": False,
        "resolved_as": "choice",
        "label": "Strike",
        "index": 1,
        "_shim_instance": s1_instance,
        "_source_lane": "story",
        "_source_seq": 99,
    }
    code, ack = shim_request(client, "POST", client._url("/event"), receipt)
    assert code in (200, 503)
    if code == 503:
        assert ack.get("retryable") or ack.get("error_class") == "retry"

    r_code, r_resp = shim_request(
        client,
        "POST",
        client._url("/reset"),
        {"_shim_instance": s2_instance, "_source_lane": "story", "_source_seq": 1},
    )
    assert r_code == 200
    if code == 503:
        code, ack = shim_request(client, "POST", client._url("/event"), receipt)
        assert code == 200
    tx_code, tx_env = client._get("/transaction", params={"nonce": "N1"})
    assert tx_code == 200
    tx = tx_env.get("transaction", tx_env)
    assert not tx.get("outcome_unconfirmed") and tx.get("transaction_state") == "settled"


def test_late_samples_cannot_replace_live_progress_and_context(running_bridge):
    client = provision(running_bridge, "owned")
    _push_shim_event(
        client,
        {
            "type": "game_state",
            "context": "gameplay",
            "timeline_serial": 1,
            "interaction_serial": 1,
            "see_visuals": False,
            "stats": {"hp": 5},
            "interactions": [],
            "buttons": [],
        },
        seq=9,
    )
    _push_shim_event(client, {"type": "context", "context": "gameplay"}, seq=10)
    _push_shim_event(client, {"type": "stats_update", "stats": {"hp": 12}}, seq=11)
    _push_shim_event(
        client,
        {"type": "inventory_update", "inventory": [{"name": "Silver Key", "quantity": 1}]},
        seq=12,
    )
    _push_shim_event(client, {"type": "context", "context": "main_menu"}, seq=2)
    _push_shim_event(client, {"type": "stats_update", "stats": {"hp": 99}}, seq=3)
    _push_shim_event(client, {"type": "inventory_update", "inventory": []}, seq=4)
    _push_shim_event(client, dict(type="screen_content", screens=["new"]), seq=13)
    _push_shim_event(client, dict(type="screen_content", screens=["old"]), seq=5)
    state = client.state()
    assert state["screen"]["screens"] == ["new"]
    live_context = state["context"]["context"]
    live_inv = (state.get("inventory") or {}).get("current")
    live_hp = ((state.get("game_state") or {}).get("stats") or {}).get("hp")
    assert (
        live_context == "gameplay"
        and live_hp == 12
        and (live_inv == [{"name": "Silver Key", "quantity": 1}])
    )


def test_preadmission_transport_pause_refuses_without_execution(running_bridge):
    client = provision(running_bridge, "owned")
    _publish_menu(client, "req-1", ["Continue", "Wait"])
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    code, tr = shim_request(
        client,
        "POST",
        client._url("/transport"),
        {
            "_shim_instance": client.fixture_shim_instance,
            "report_seq": 1,
            "state": "retrying",
            "reason": "transient_busy",
            "retryable": True,
        },
    )
    assert code == 200
    out = handle_tool(ctx, "act", {"target": "1", "wait": False, "auto_retry": False})
    assert out.get("action_outcome") == "refused"


def test_followup_failure_keeps_settled_act_acknowledged():
    settled_act_result = {
        "ok": True,
        "action_outcome": "applied",
        "transaction_state": "settled",
        "delivery": "sent",
        "transaction": {
            "action_nonce": "act-settled-1",
            "transaction_state": "settled",
            "delivery": "sent",
        },
        "wait": {"error": "Connection failed during follow-up screen read", "_state_unavailable": True},
    }
    failed = mcp_tool_failed("act", settled_act_result)
    assert failed is False


def test_load_receipt_lookup_preserves_unread_story_and_overlay(running_bridge):
    import threading

    client = provision(running_bridge, "owned")
    _publish_menu(client, "req-init", ["Start"])
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    load_result_box = []

    def run_load():
        load_result_box.append(handle_tool(ctx, "load", {"slot": "1-quick"}))

    t = threading.Thread(target=run_load, daemon=True)
    t.start()
    load_nonce = None
    for _ in range(100):
        code, polled = shim_request(client, "GET", client._url("/command"))
        cmd = (polled or {}).get("command")
        if cmd and cmd.get("name") == "load":
            load_nonce = cmd["nonce"]
            break
        time.sleep(0.02)
    assert load_nonce is not None
    _push_shim_event(
        client,
        {
            "type": "game_resumed",
            "reason": "load",
            "restore_id": "restore-1",
            "command_nonce": load_nonce,
            "slot": "1-quick",
            "timeline_serial": 2,
        },
    )
    _push_shim_event(
        client,
        {
            "type": "command_result",
            "command": "load",
            "nonce": load_nonce,
            "success": True,
            "execution_pending": False,
            "restore_id": "restore-1",
            "slot": "1-quick",
        },
    )
    restored_gs = {
        "context": "gameplay",
        "timeline_serial": 2,
        "interaction_serial": 1,
        "see_visuals": False,
        "interactions": [],
        "buttons": [],
    }
    _push_shim_event(
        client,
        {
            "type": "load_ready",
            "restore_id": "restore-1",
            "command_nonce": load_nonce,
            "slot": "1-quick",
            "timeline_serial": 2,
            "context": {"context": "in_game"},
            "pending_request": None,
            "game_state": restored_gs,
            "screen_content": {"screens": [], "texts": [], "buttons": []},
        },
    )
    t.join(timeout=5.0)
    assert load_result_box and load_result_box[0].get("action_outcome") == "applied"
    ctx.overlay.terminal_presentation_receipts.add((10, "journal"))
    _push_shim_event(client, {"type": "narration", "text": "Ten turns later: a secret ambush!"})
    _publish_menu(client, "req-turn-10", ["Fight", "Flee"], timeline_serial=2)
    cursor_before_lookup = client.cursor
    lookup = handle_tool(
        ctx,
        "load",
        {"slot": "1-quick", "command_nonce": load_nonce, "_transport_deadline": time.monotonic() + 3.0},
    )
    assert (
        client.cursor == cursor_before_lookup
        and (10, "journal") in ctx.overlay.terminal_presentation_receipts
        and ("Ten turns later" not in (lookup.get("story") or lookup.get("text") or ""))
    )


@pytest.mark.parametrize("target", ["Open the heavy", "open the heavy iron door", "hud:Travel"])
def test_auto_retry_rebinds_only_the_resolved_row(running_bridge, target):
    client = provision(running_bridge, "owned")
    _publish_menu(
        client,
        "req-1",
        ["Open the heavy iron door", "Step back"],
        buttons=[{"id": "hud:Travel", "label": "Travel Map", "screen": "hud", "category": "other"}],
    )
    ctx = HandlerContext(client=client)
    ctx.act_auto_retry = True
    ctx.act_auto_retry_limit = 1
    handle_tool(ctx, "state", {})
    orig_act = client.act_transaction
    calls = []

    def scripted_act(target_info, **kwargs):
        calls.append((target_info, kwargs))
        if len(calls) == 1:
            return {
                "ok": False,
                "success": False,
                "action_outcome": "refused",
                "reason": "stale_surface",
                "delivery": "sent",
                "execution_applied": False,
                "click_executed": False,
                "retry_safe": True,
                "action_nonce": "attempt-1",
                "transaction": {
                    "action_nonce": "attempt-1",
                    "transaction_state": "failed",
                    "reason": "stale_surface",
                    "delivery": "sent",
                    "execution_applied": False,
                    "click_executed": False,
                    "retry_safe": True,
                },
            }
        return {
            "ok": True,
            "success": True,
            "action_outcome": "applied",
            "action_nonce": "attempt-2",
            "transaction_state": "settled",
            "delivery": "sent",
            "transaction": {
                "action_nonce": "attempt-2",
                "transaction_state": "settled",
                "delivery": "sent",
            },
        }

    client.act_transaction = scripted_act
    try:
        out = handle_tool(ctx, "act", {"target": target, "wait": False})
    finally:
        client.act_transaction = orig_act
    assert len(calls) == 2 and out.get("action_outcome") == "applied"


def test_unavailable_status_still_allows_reading_a_save_receipt(running_bridge, monkeypatch):
    client = provision(running_bridge, "owned")
    _publish_menu(client, "req-1", ["Continue"])
    slot = running_bridge.slots.get(client.credential.binding.slot_id)
    code, sub = client._post(
        "/command",
        {
            "name": "save",
            "nonce": "save-1",
            "instance_id": slot.instance_id,
            "reset_generation": slot.reset_generation,
            "command_replay_epoch": 0,
            "args": {"name": "checkpoint", "name_derived": True, "slot": "named-checkpoint"},
        },
    )
    assert code == 200
    _push_shim_event(
        client,
        {
            "type": "command_result",
            "command": "save",
            "nonce": "save-1",
            "success": True,
            "execution_pending": False,
            "slot": "1-named_checkpoint",
        },
    )
    client.poll(timeout=0)
    real_get = client._get

    def overloaded_status(path, *a, **kw):
        if path == "/status":
            return (503, {"error": "Busy", "reason": "credential_overloaded"})
        return real_get(path, *a, **kw)

    monkeypatch.setattr(client, "_get", overloaded_status)
    ctx = HandlerContext(client=client)
    observed = handle_tool(ctx, "save", {"name": "checkpoint", "command_nonce": "save-1"})
    assert observed.get("reason") != "save_protocol_unverified" and observed.get("success") is True


def test_new_instance_adopts_its_own_visual_setting(running_bridge):
    client = provision(running_bridge, "owned")
    client.instance_id = "previous-instance-id"
    client._instance_reset_generation = 0
    _push_shim_event(
        client,
        {
            "type": "game_state",
            "context": "gameplay",
            "timeline_serial": 1,
            "interaction_serial": 1,
            "see_visuals": True,
            "interactions": [],
            "buttons": [],
        },
    )
    state = client.state()
    assert state.get("see_visuals") is True
    assert client.see_visuals is True


def test_reset_timeline_clears_the_abandoned_number_table(running_bridge):
    client = provision(running_bridge, "owned")
    _publish_menu(client, "req-old-timeline", ["Choice A", "Choice B"])
    ctx = HandlerContext(client=client)
    handle_tool(ctx, "state", {})
    assert table_record(client) is not None
    _reset_timeline_context(ctx)
    assert table_record(client) is None and client.presented_decision is None


def test_section_read_with_a_live_choice_menu(running_bridge):
    client = provision(running_bridge, "owned")
    _publish_menu(
        client,
        "req-menu-with-sections",
        ["Ask about the ruins", "Leave"],
        buttons=[
            {"id": "hud:Map", "label": " Foggy Lake", "screen": "hud", "category": "map"},
            {
                "id": "hud:Save",
                "label": "Quick Save",
                "screen": "quick_menu",
                "category": "navigation",
                "type": "nav",
            },
        ],
        button_categories={"map": {"header": "MAP", "compact": False, "collapse": "closed"}},
    )
    ctx = HandlerContext(client=client)
    quiet_state = handle_tool(ctx, "state", {"format": "quiet"})
    sec_out = handle_tool(ctx, "sections", {"show": "MAP"})
    # Actions printed inside the pending decision are never foldable.
    assert sec_out.get("reason") == "no_sections"
    assert "--- MAP ---" in quiet_state["pending"] and "3: Foggy Lake" in quiet_state["pending"]
    assert "--- NAVIGATION ---" in quiet_state["pending"]
    from vnflight.presented_table import _formatted_pending_labels

    assert _formatted_pending_labels(quiet_state) == ["ask about the ruins", "leave"]


@pytest.mark.skipif(os.name != "nt", reason="NTFS junction reparse-point test on Windows")
def test_refuse_private_tree_with_a_nested_junction_before_removing_any_file(tmp_path):
    outside = tmp_path / "external_player_saves"
    outside.mkdir()
    (outside / "slot1.save").write_text("player save", encoding="utf-8")
    container = tmp_path / "private_container"
    project = container / "project"
    saves = container / "saves"
    project.mkdir(parents=True)
    saves.mkdir(parents=True)
    (container / ".vnflight-storage.json").write_text(
        json.dumps(
            {
                "container": str(container.resolve()),
                "storage_roots": {"project": str(project.resolve()), "saves": str(saves.resolve())},
            }
        ),
        encoding="utf-8",
    )
    junction = project / "linked_saves"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True
    )
    with pytest.raises(CredentialError, match="link"):
        remove_private_storage(container, project_only=False)
    assert (container / ".vnflight-storage.json").is_file()
    assert (outside / "slot1.save").read_text(encoding="utf-8") == "player save"


@pytest.mark.parametrize("reserve", [True, False, "local"])
def test_switching_session_file_checks_and_retires_a_private_bridge(
    running_bridge, tmp_path, monkeypatch, reserve
):
    import hashlib
    import sys
    import types
    from vnflight import mcp as vnf_mcp

    url = "http://127.0.0.1:" + str(running_bridge.server_port)
    binding = CredentialBinding(url, running_bridge.bridge_launch_id)
    admin = BridgeClient(url, credential=Credential("admin", binding, running_bridge.slots.admin_token))
    code, minted = admin._request("POST", url + "/launchers", {}, timeout=5.0)
    assert code == 201
    doc1 = new_session(binding, "agent")
    doc1["launcher_token"] = minted["launcher_token"]
    session1 = tmp_path / "s1" / "agent.session.json"
    write_private_document(session1, doc1)
    captured = {}
    spawned_private = []
    real_create_private = vnf_mcp.create_private_runtime

    def spy_create_private(port):
        rt, owner, proc, rec = real_create_private(port)
        if reserve:
            refresh = rt.refresh

            def slow_launch():
                doc = refresh()
                doc["reservations"]["prior"] = dict(status="expired", slot_id=1,
                                                     process={"pid": 42}, game_id="fixture")
                return doc

            monkeypatch.setattr(rt, "refresh", slow_launch)
        if reserve is not True:
            spawned_private.append((rt, proc, rec))
            return rt, owner, proc, rec
        priv_launcher = BridgeClient(rt.binding.bridge_url, credential=rt.credentials.launcher)
        c_code, c_res = priv_launcher._request(
            "POST",
            rt.binding.bridge_url + "/reservations",
            {
                "game_id": "owned-private-game",
                "game_launch_id": secrets.token_hex(12),
                "slot_token": secrets.token_urlsafe(24),
                "shim_token_hash": hashlib.sha256(b"priv-shim").hexdigest(),
            },
            timeout=5.0,
        )
        assert c_code == 201
        spawned_private.append((rt, proc, rec))
        return (rt, owner, proc, rec)

    monkeypatch.setattr(vnf_mcp, "create_private_runtime", spy_create_private)

    class FakeServer:
        def __init__(self, name, version=None):
            self.name = name

        def list_tools(self):
            return lambda fn: fn

        def call_tool(self):

            def decorate(fn):
                captured["call_tool"] = fn
                return fn

            return decorate

        def create_initialization_options(self):
            return {}

        async def run(self, read_stream, write_stream, options):
            await captured["call_tool"]("set_format", {"format": "debug"})
            started_raw = await captured["call_tool"]("bridge_connect", {"start": True})
            captured["started"] = json.loads(started_raw.content[0].text)
            with monkeypatch.context() as patch:
                patch.setattr(vnf_mcp, "stop_owned_games", lambda *_: pytest.fail("stopped on switch"))
                runtime, process, _ = spawned_private[0]
                # Private startup provisions its own envelope without
                # replacing the server process's original environment.
                real_transition = vnf_mcp.run_presentation_transition
                def reconnect(ctx, *args, **kwargs):
                    held = {"type": "narration", "text": "Still unread.", "_seq": 5}
                    ctx.client._prefetched_events = [held]
                    result = real_transition(ctx, *args, **kwargs)
                    assert ctx.client._prefetched_events == [held]
                    return result

                patch.setattr(vnf_mcp, "run_presentation_transition", reconnect)
                same = await captured["call_tool"]("bridge_connect", {"session_file": str(runtime.path)})
                payload = json.loads(same.content[0].text)
                assert payload["ok"] and payload["bridge_up"] and process.poll() is None, payload
                assert "_binding_preserved" not in payload
                patch.setattr(vnf_mcp, "run_presentation_transition", real_transition)
                rebound_raw = await captured["call_tool"]("bridge_connect", {"session_file": str(session1)})
            captured["rebound"] = json.loads(rebound_raw.content[0].text)

    class FakeStdio:
        async def __aenter__(self):
            return (object(), object())

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_run_sync(fn, *, abandon_on_cancel=False):
        return fn()

    fake_anyio = types.ModuleType("anyio")
    fake_anyio.run = lambda fn: asyncio.run(fn())
    fake_anyio.to_thread = NS(run_sync=fake_run_sync)
    fake_server_mod = types.ModuleType("mcp.server")
    fake_server_mod.Server = FakeServer
    fake_stdio_mod = types.ModuleType("mcp.server.stdio")
    fake_stdio_mod.stdio_server = lambda: FakeStdio()
    fake_types_mod = types.ModuleType("mcp.types")
    fake_types_mod.ImageContent = lambda **kw: NS(**kw)
    fake_types_mod.TextContent = lambda **kw: NS(**kw)
    fake_types_mod.Tool = lambda **kw: NS(**kw)
    fake_types_mod.CallToolResult = lambda **kw: NS(**kw)
    monkeypatch.setitem(sys.modules, "anyio", fake_anyio)
    monkeypatch.setitem(sys.modules, "mcp.server", fake_server_mod)
    monkeypatch.setitem(sys.modules, "mcp.server.stdio", fake_stdio_mod)
    monkeypatch.setitem(sys.modules, "mcp.types", fake_types_mod)
    monkeypatch.setenv("VNFLIGHT_SESSION_ENVELOPE", str(session1))
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    try:
        vnf_mcp.run_server(bridge_url=url, session_file=str(session1), capabilities="all")
        assert captured["started"].get("ok") is True
        assert len(spawned_private) == 1
        priv_proc = spawned_private[0][1]
        # The reply describes the new bridge. Observe the old child's exit
        # before cleanup can kill it, even when the OS defers reaping.
        if not reserve and captured["rebound"].get("ok"):
            priv_proc.wait(timeout=5)
        priv_still_alive = priv_proc.poll() is None
        payload = captured["rebound"]
    finally:
        for rt, proc, rec in spawned_private:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)
    if reserve:
        assert payload.get("reason") == "bridge_has_reservations" and priv_still_alive
        assert "switch" in payload["error"]
        assert len(payload["reservations"]) == 1
        if reserve is True:
            assert payload["reservations"][0]["game_id"] == "owned-private-game"
    else:
        assert payload.get("ok") and not priv_still_alive, payload


@pytest.mark.parametrize("detached", [False, True])
def test_stop_clears_slot_bound_submissions(monkeypatch, detached):
    from vnflight import handlers

    client = BridgeClient("http://127.0.0.1:1")
    client.credential = NS(binding=NS(game_launch_id="prior"))
    client.slot_prefix = "/1"
    client.instance_id = "old-instance"
    client._uncertain_command_submissions["old"] = dict(
        name="save", nonce="old", args=dict(slot="old-slot")
    )
    client._pending_load = dict(nonce="prior-load", instance_id="old-instance")
    ctx = handlers.HandlerContext(client=client)
    monkeypatch.setattr(lifecycle_handlers, "_bridge_args", lambda *a: [])
    monkeypatch.setattr(
        lifecycle_handlers,
        "_run_cli",
        lambda *a, **kw: dict(
            ok=True,
            output=json.dumps(
                dict(success=True, game_launch_id="prior", slot_id=1, cleanup_unconfirmed=not detached)
            ),
        ),
    )
    assert handlers.handle_stop(ctx, dict(game="fixture"))["success"]
    if not detached:
        assert client.slot_prefix == "/1" and "old" in client._uncertain_command_submissions
        return
    assert client.slot_prefix == "" and client._pending_load is None
    client._observe_instance(dict(instance_id="new-instance", reset_generation=1))
    assert not client._uncertain_command_submissions


def test_direct_credential_switch_cannot_replay_an_old_save(running_bridge):
    client = provision(running_bridge, "owned")
    replacement = provision(running_bridge, "next")
    client._uncertain_command_submissions["old"] = dict(
        name="save", nonce="old", args=dict(slot="old-slot")
    )
    client.bind_credential(client.credential)
    assert "old" in client._uncertain_command_submissions
    client.bind_credential(replacement.credential)
    assert not client._uncertain_command_submissions
