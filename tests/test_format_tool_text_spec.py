"""Executable specification for tool-text rendering, CLI/MCP wording, and JSON projection.

Split from ``tests/test_format_presentation_spec.py`` (move-only Wave T1).
"""
from __future__ import annotations
import pytest
from vnflight import lifecycle_handlers
import argparse
import contextlib
from vnflight import format as F, presented_table, tool_text as tt
import io
import re
from hypothesis import given, settings, strategies as st
from vnflight.action_outcome import action_outcome
from vnflight.durability import storage_error_text

pytestmark = pytest.mark.usefixtures("simulated_host_time")


from argparse import Namespace
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
import pytest
from vnflight import cli, client as client_mod, format as fmt_mod, handlers, mcp
from vnflight.bridge import GameState
from vnflight.cli import build_parser
from vnflight.client import BridgeClient
from vnflight.format import build_wait_data, format_event, format_wait_text, set_text_interface
from vnflight.handlers import (
    _STORY_RENDER_SECTIONS_KEY,
    HandlerContext,
    _carry_delivery_gaps,
    _merge_newer_render,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState
from vnflight.presentation import story_section
from vnflight.session_runtime import open_session
from vnflight.shim_schema import shim_payload_error
from inmem_bridge_helpers import _inmem_bridge_client


def test_fp13_mcp_text_action_nonce() -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        pend_act = {"ok": True, "success": True, "action_nonce": "owned-nonce", "action_id": 1, "transaction_state": "accepted", "resolved_as": "choice", "label": "Go", "index": 1}
        for fmt_a in ("text", "quiet", "json"):
            shown_a = mcp._mcp_result_text("act", {"format": fmt_a, "wait": False}, pend_act, fmt_a)
            if fmt_a == "json":
                assert json.loads(shown_a)["action_nonce"] == "owned-nonce"
            else:
                assert 'wait(action_nonce="owned-nonce")' in shown_a and "Selected " not in shown_a

        for kind, verb in (("choice", "Selected"), ("button", "Clicked")):
            sh_v = render_tool_result_text({"transaction": {"transaction_state": "settled", "resolved_as": kind, "label": "Owned row", "index": 91, "success": True}})
            assert f"{verb} Owned row" in sh_v and "91" not in sh_v
            for st_un in ("accepted", "failed", "rejected"):
                sh_un = render_tool_result_text({"transaction_state": st_un, "resolved_as": kind, "label": "Owned row", "index": 3})
                assert "Selected " not in sh_un and "Clicked " not in sh_un

        sh_url = render_tool_result_text({"transaction_state": "settled", "success": True, "resolved_as": "button", "label": "External documentation", "click_executed": False, "external_link_returned": True, "opened": False, "urls": ["https://example.invalid/"]})
        assert "External URL (not opened)" in sh_url and "Clicked " not in sh_url

        sh_dig = handlers._with_act_receipt_number({"transaction_state": "settled", "resolved_as": "button", "label": "7", "success": True}, "7", "act")
        assert 'presented_number' not in sh_dig
        assert 'Clicked 7' in render_tool_result_text(sh_dig)
        assert 'Clicked 7:' not in render_tool_result_text(sh_dig)

        rows_sp = [{"type": "narration", "text": t, "_bridge_seq": s, "_occurrence_id": str(s)} for s, t in ((10, "Before the click"), (12, "After the click"))]
        res_sp: dict[str, Any] = {"transaction": {"transaction_state": "settled", "resolved_as": "button", "label": "Go", "success": True, "accepted_event_seq": 11}, "text": "Before the click\nAfter the click", _STORY_RENDER_SECTIONS_KEY: [story_section(r) for r in rows_sp]}
        sh_sp = render_tool_result_text(res_sp)
        assert sh_sp.index("Before the click") < sh_sp.index("Clicked Go") < sh_sp.index("After the click")
        assert sh_sp.count("Before the click") == sh_sp.count("After the click") == 1
    finally:
        set_text_interface(prev_iface)


def test_fp13_sparse_menu_index_alpha_beta(tmp_path: Path) -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        # Sparse menu (index=9 Alpha, index=21 Beta) verified presented number including replay
        for fmt_sm in ("text", "quiet", "json"):
            for tgt in ("2", "Beta"):
                mgr_sm, cl_sm, shim_sm, _, _, _ = _inmem_bridge_client(tmp_path, f"sparse-{fmt_sm}-{tgt}")
                gs_sm = mgr_sm.get(cl_sm.credential.binding.slot_id)
                assert gs_sm is not None
                try:
                    gs_sm._ACTION_SETTLE_GRACE = 0.0
                    gs_sm._CHOICE_ATTRIBUTED_SETTLE_GRACE = 0.0
                    gs_sm._ATTRIBUTED_SETTLE_GRACE = 0.0
                    choices_sm = [{"index": 9, "label": "Alpha"}, {"index": 21, "label": "Beta"}]
                    inter_sm = [{"id": f"choice-{idx}", "source": "choice", "type": "choice", "index": idx, "display_label": lbl, "screen": "choice"} for idx, lbl in ((9, "Alpha"), (21, "Beta"))]
                    shim_sm("POST", "event", {"type": "context", "context": "in_game", "timeline_serial": 1})
                    gs_sm.set_pending_request({"type": "choice_request", "id": "menu-1", "choices": choices_sm, "timeline_serial": 1})
                    shim_sm("POST", "event", {"type": "game_state", "choice_request_id": "menu-1", "choices": choices_sm, "screen_buttons": [], "interaction_owner": "owned-context", "interactions": inter_sm, "timeline_serial": 1})
                    orig_post = cl_sm._post

                    def _auto_shim_post(path, body, sh=shim_sm, op=orig_post, gs=gs_sm, **kw):
                        code, rep = op(path, body, **kw)
                        if path == "/command" and code == 200 and (body or {}).get("name") == "act":
                            cmd = gs.consume_command()
                            if cmd is not None:
                                sh("POST", "event", {"type": "command_result", "command": "act", "nonce": cmd["nonce"], "success": True, "resolved_as": "choice", "interaction_type": "choice", "label": "Beta", "index": 21, "request_id": "menu-1", "execution_pending": True, "timeline_serial": 1})
                                sh("POST", "event", {"type": "command_result", "command": "act", "nonce": cmd["nonce"], "success": True, "resolved_as": "choice", "interaction_type": "choice", "label": "Beta", "index": 21, "request_id": "menu-1", "execution_pending": False, "timeline_serial": 1})
                                sh("POST", "event", {"type": "choice_resolved", "request_id": "menu-1", "timeline_serial": 1})
                                gs.set_pending_request({"type": "choice_request", "id": "menu-2", "choices": choices_sm, "timeline_serial": 1})
                                sh("POST", "event", {"type": "game_state", "choice_request_id": "menu-2", "choices": choices_sm, "screen_buttons": [], "interaction_owner": "owned-context-2", "interactions": inter_sm, "timeline_serial": 1})
                        return code, rep

                    cl_sm._post = _auto_shim_post
                    ctx_sm = HandlerContext(cl_sm, output_format=fmt_sm)
                    handlers.handle_state(ctx_sm, {"format": fmt_sm, "brief": False})
                    assert [(r["number"], r["label"]) for r in cl_sm.presented_decision["controls"]] == [(1, "Alpha"), (2, "Beta")]
                    r_act = handlers.handle_act(ctx_sm, {"target": tgt, "timeout": 3, "format": fmt_sm})
                    assert r_act.get("transaction_state") == "settled"
                    exp_s = "Selected 2: Beta" if tgt == "2" else "Selected Beta"
                    assert exp_s in render_tool_result_text(r_act) and "Selected 21" not in render_tool_result_text(r_act)
                    sh_mcp = mcp._mcp_result_text("act", {"target": tgt, "format": fmt_sm}, r_act, fmt_sm)
                    if fmt_sm == "json":
                        assert json.loads(sh_mcp).get("presented_number") == (2 if tgt == "2" else None)
                    else:
                        assert exp_s in sh_mcp and "Selected 21" not in sh_mcp
                    rep_sm = handlers.handle_act(ctx_sm, {"target": tgt, "action_nonce": r_act["action_nonce"], "wait": False, "format": fmt_sm})
                    assert rep_sm["deduplicated"] is True and exp_s in render_tool_result_text(rep_sm)
                finally:
                    gs_sm._durability.close()

        # 5b. CLI help exit codes, screen-only cmd_choices, correlated cmd_inspect, read-only lost reply (inspect/progress/set), cmd_history story vs diag
        help_txt = build_parser().format_help()
        assert '3 outcome unconfirmed' in help_txt
        assert 'Never repeat an unconfirmed operation with a new identity.' in help_txt
        assert 'launch' in help_txt
    finally:
        set_text_interface(prev_iface)


def test_fp13_text_interface_inmem_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        for as_json in (False, True):
            for has_ch in (False, True):
                inter_ch = [{"type": "choice", "display_label": "Analyze the signal", "screen": "custom_terminal", "actions": ["Return"]}] if has_ch else []
                scr_ch = {"screens": ["custom_terminal"], "interactions": inter_ch, "buttons": [], "modal_screens": ["custom_terminal"]}
                sess_ch = NS(
                    pending=lambda: None,
                    state=lambda s=scr_ch: {"status": "running", "context": {"context": "in_game"}, "game_state": dict(s, screen_buttons=[])},
                    _get=lambda p, s=scr_ch, **_kw: (200, {"screen": s}),
                    get_transcript=lambda **_kw: [],
                    is_up=lambda: True,
                )
                with monkeypatch.context() as mp:
                    mp.setattr(cli, "_make_session", lambda *_a, sc=sess_ch: sc)
                    mp.setattr(cli, "_save_session", lambda *_a: None)
                    assert cli.cmd_choices(Namespace(json=as_json, quiet=False), object()) == 0
                out_ch = capsys.readouterr().out
                if as_json:
                    doc_ch = json.loads(out_ch)
                    assert ([c["label"] for c in doc_ch["controls"]] == ["Analyze the signal"]) if has_ch else (doc_ch["controls"] == [])
                else:
                    assert ("Analyze the signal" in out_ch) if has_ch else ("No choices or items available" in out_ch)

        for succ_i in (True, False):
            rec_i: dict[str, Any] = {"type": "command_result", "command": "inspect", "nonce": "current", "success": succ_i, "screens": ["echo_terminal_choice"]}
            if not succ_i:
                rec_i["error"] = "Inspection unavailable"
            calls_i: list[Any] = []
            saved_i: list[Any] = []
            sess_i = NS(command=lambda n, r=rec_i, **kw: (calls_i.append((n, kw)), r)[1])
            with monkeypatch.context() as mp:
                mp.setattr(cli, "_make_session", lambda *_a, si=sess_i: si)
                mp.setattr(cli, "_save_session", lambda *a: saved_i.append(a[0]))
                mp.setattr(cli.time, "monotonic", lambda: 100.0)
                assert cli.cmd_inspect(Namespace(json=True), object()) == (0 if succ_i else 1)
            doc_i = json.loads(capsys.readouterr().out)
            assert doc_i["success"] is succ_i and calls_i == [("inspect", {"_deadline": 105.0})] and saved_i == [sess_i]

        # Read-only lost reply on inspect/progress (using virtual clock so 5s deadline completes in 0ms!) & set KEY
        v_clk = [200.0]
        fake_t = NS(monotonic=lambda: v_clk[0], time=lambda: v_clk[0], sleep=lambda s: v_clk.__setitem__(0, v_clk[0] + max(0.01, float(s))), strftime=lambda *_a: "00:00:00")
        mgr_ro, cl_ro, _, _, _, _ = _inmem_bridge_client(tmp_path, "ro-lost")
        gs_ro = mgr_ro.get(cl_ro.credential.binding.slot_id)
        try:
            gs_ro.push_event({"type": "context", "context": "in_game"})
            from clock_helpers import install_clock

            with monkeypatch.context() as mp:
                install_clock(mp, fake_t, (cli, client_mod))
                mp.setattr(cli, "_make_session", lambda *_a: cl_ro)
                mp.setattr(cli, "_save_session", lambda *_a: None)
                for verb_ro in ("inspect", "progress"):
                    for jm in (True, False):
                        rc_ro = getattr(cli, f"cmd_{verb_ro}")(Namespace(json=jm, graph=False, verify=False, focus=False, quiet=False), object())
                        out_ro = capsys.readouterr().out
                        assert rc_ro == 1
                        if jm:
                            doc_ro = json.loads(out_ro)
                            assert doc_ro['reason'] in ('query_unavailable', 'transport_timeout_before_submission')
                            assert doc_ro.get('mutation_may_have_applied') is not True
                        else:
                            assert "Did not mutate the game" in out_ro or "Retry" in out_ro or "read-only" in out_ro
                        assert "do not submit a fresh retry" not in out_ro.lower()
                        assert verb_ro not in dict(getattr(cl_ro, "_command_receipt_watches", {})).values()
        finally:
            gs_ro._durability.close()

        seen_set: list[Any] = []
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_make_session", lambda *_a: object())
            mp.setattr(cli, "_cli_context", lambda *_a, **_kw: object())
            mp.setattr(cli, "_save_session", lambda *_a: None)
            mp.setattr(cli, "handle_tool", lambda _c, _n, p: (seen_set.append(p), {"ok": False, "success": False, "acceptance_unknown": True, "mutation_may_have_applied": True, "command_nonce": "n1"})[1])
            rc_s = cli.cmd_set(Namespace(json=True, quiet=False, verbose=False, key="auto_skip_single_choice", value=None, profile=None, debug_json=True), object())
        out_s = json.loads(capsys.readouterr().out)
        assert rc_s == 1
        assert out_s['mutation_may_have_applied'] is False
        assert out_s['read_only'] is True
        assert '_transport_deadline' in seen_set[0]

        evs_h = [{"type": "narration", "text": "Line one.", "_seq": 1}, {"type": "narration", "text": "Line two.", "_seq": 2}, *[{"type": "command_result", "command": "set", "nonce": f"n{i}", "success": True, "_seq": 3 + i} for i in range(3)]]
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_make_session", lambda *_a: NS(transcript=lambda *_a, **_kw: list(evs_h)))
            mp.setattr(cli, "_save_session", lambda *_a: None)
            assert cli.cmd_history(Namespace(json=True, quiet=False, verbose=False, last=2, first=None, all=False), object()) == 0
            assert [e.get("text") for e in json.loads(capsys.readouterr().out)["events"]] == ["Line one.", "Line two."]
            mp.setattr(cli, "_diag_events_enabled", lambda _a: True)
            assert cli.cmd_history(Namespace(json=True, quiet=False, verbose=False, last=None, first=None, all=True), object()) == 0
            assert json.loads(capsys.readouterr().out)["diag_events"][2]["type"] == "command_result"
    finally:
        set_text_interface(prev_iface)


def test_fp13_control_notices_external_timeout_choices_filtere() -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        # 5c. Control notices (external_timeout / choices_filtered) & load_ready nested frame schema validation
        for fmt_cn in ("text", "brief", "full", "json"):
            for kind_cn in ("external_timeout", "choices_filtered"):
                ev_cn = {"type": kind_cn, "request_id": "owned", "_seq": 7}
                d_cn = build_wait_data([ev_cn])
                r_cn = format_wait_text(d_cn, fmt_cn)
                exp_cn = format_event(ev_cn, colour=False, quiet=True)
                assert exp_cn and r_cn["control_notice"] == exp_cn and exp_cn in render_tool_result_text(r_cn)
                _merge_newer_render(r_cn, {}, keep_story=False)
                assert exp_cn in render_tool_result_text(r_cn)
                _carry_delivery_gaps(r_cn, format_wait_text(d_cn, fmt_cn))
                assert len(r_cn["control_notices"]) == 1

        bad_rows = {"screen_buttons": [{"id": 5, "label": "x", "operations": ["fly"]}]}
        assert shim_payload_error({"type": "screen_content", **bad_rows})
        for nested in ("game_state", "screen_content"):
            frames = {"game_state": {"type": "game_state"}, "screen_content": {"type": "screen_content"}}
            frames[nested] = dict(frames[nested], **bad_rows)
            assert shim_payload_error({"type": "load_ready", "restore_id": "owned", "pending_request": None, **frames})
        assert shim_payload_error({"type": "load_ready", "restore_id": "owned", "pending_request": None, "game_state": {"type": "game_state"}, "screen_content": {"type": "screen_content", "texts": []}}) is None
    finally:
        set_text_interface(prev_iface)


def test_fp13_exact_boundary_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from vnflight.jsonl_store import JsonlStore

    # 1. cli.cmd_choices L2656: each of pending / buttons / closed_sections alone prevents "No choices or items available."
    for vis_field, vis_val in (
        ("pending", "--- CHOICE REQUIRED ---\n  1: Go"),
        ("buttons", "--- NAVIGATION ---\n  1: Save"),
        ("closed_sections", [{"section": "navigation", "count": 2}]),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_make_session", lambda *_a: NS(last_http_status=200, is_up=lambda: True))
            mp.setattr(cli, "_save_session", lambda *_a: None)
            mp.setattr(cli, "handle_tool", lambda *_a, fv=vis_field, vv=vis_val: {fv: vv, "controls": [{"number": 1, "label": "Save"}]})
            assert cli.cmd_choices(Namespace(json=False, quiet=False), object()) == 0
        out_c = capsys.readouterr().out
        assert "No choices or items available" not in out_c

    # 2. cli.cmd_progress L3511: _transport_deadline == monotonic() + 5.0
    seen_prog: list[dict[str, Any]] = []
    with monkeypatch.context() as mp:
        mp.setattr(cli.time, "monotonic", lambda: 200.0)
        mp.setattr(cli, "_make_session", lambda *_a: object())
        mp.setattr(cli, "_cli_context", lambda *_a, **_k: object())
        mp.setattr(cli, "_save_session", lambda *_a: None)
        mp.setattr(cli, "handle_tool", lambda _ctx, _name, p: (seen_prog.append(dict(p)), {"ok": True, "success": True, "phase": "ch1"})[1])
        assert cli.cmd_progress(Namespace(json=True, graph=False, verify=False, focus=False, quiet=False), object()) == 0
    capsys.readouterr()
    assert seen_prog == [{"_transport_deadline": 205.0}]

    # 3. handlers._run_readonly_command L15199 & L15201
    ctx_ro = HandlerContext(NS())
    with monkeypatch.context() as mp:
        mp.setattr(lifecycle_handlers, "_run_transport_bounded_command", lambda *_a, **_k: None)
        assert handlers._run_readonly_command(ctx_ro, "progress", {}) is None
        mp.setattr(lifecycle_handlers, "_run_transport_bounded_command", lambda *_a, **_k: {"ok": True, "success": True, "phase": "act1"})
        r_ok = handlers._run_readonly_command(ctx_ro, "progress", {})
        assert r_ok == {"ok": True, "success": True, "phase": "act1", "read_only": True}
        mp.setattr(lifecycle_handlers, "_run_transport_bounded_command", lambda *_a, **_k: {"ok": False, "success": False, "outcome_unconfirmed": True, "reason": "timeout"})
        r_unc = handlers._run_readonly_command(ctx_ro, "progress", {})
        assert r_unc["reason"] == "query_unavailable" and r_unc["read_only"] is True and r_unc["mutation_may_have_applied"] is False

    # 4. lib.ClientState.save L629 (parents=True, exist_ok=True) & _cleanup_stages L718 (non-matching entry alongside dead stage)
    deep_dir = tmp_path / "deep" / "nested" / "client_state_dir"
    cs_deep = ClientState(str(deep_dir))
    cs_deep.set_cursor("http://127.0.0.1:9500", 1)
    cs_deep.save()
    cs_deep.set_cursor("http://127.0.0.1:9500", 2)
    cs_deep.save()
    assert ClientState(str(deep_dir)).get_cursor("http://127.0.0.1:9500") == 2

    unrelated_f = deep_dir / "keep_me.txt"
    unrelated_f.write_text("unrelated", encoding="utf-8")
    dead_stage = Path(cs_deep.path + ".tmp-99999-1")
    dead_stage.write_bytes(b"stale")
    with monkeypatch.context() as mp:
        mp.setattr(JsonlStore, "cleanup_stages", lambda _p: None)
        mp.setattr("vnflight.client_state.pid_state", lambda _pid: "dead")
        cs_deep._cleanup_stages(Path(cs_deep.path))
    assert unrelated_f.read_text(encoding="utf-8") == "unrelated" and not dead_stage.exists()


def test_fp14_format_event_quiet_captions_and_handler_edge_branches() -> None:
    from vnflight.format import format_event

    assert format_event({"type": "request_resolved", "by": "agent"}, colour=False, quiet=True) is None
    assert format_event({"type": "command_result", "command": "save", "success": True}, colour=False, quiet=True) is None
    rendered_ev = format_event(
        {
            "type": "choice_request",
            "choices": [{"label": "First line\nSecond line"}],
            "full_items": [
                {"label": "Choose wisely", "is_caption": True},
                {"label": "First line\nSecond line", "enabled": True},
            ],
        },
        colour=False,
    )
    assert "| Choose wisely" in rendered_ev

    # handlers._digit_target_refusal with unnumbered conflicting row alongside numbered row
    ref_d = handlers._digit_target_refusal(
        "1",
        [{"number": 1, "label": "First"}, {"number": None, "label": "1", "id": "btn_one"}],
        tool="act",
    )
    assert ref_d is not None and ref_d["reason"] == "ambiguous_digit_target" and "label '1'" in ref_d["error"]

    # handlers._undelivered_story_count with sequenced prefetched event
    cl_u = NS(
        cursor=0,
        _prefetched_events=[{"type": "narration", "text": "Prefetched row", "_seq": 4}],
        _delivered_action_event_ownership=set(),
        _delivered_action_events=set(),
        _action_delivery_reset_generation=0,
    )
    ctx_u = handlers.HandlerContext(cl_u)
    assert handlers._undelivered_story_count(ctx_u, state={"transcript": [], "reset_generation": 0}) == 1

    # render_tool_result_text nonce_guidance
    txt_ng = handlers.render_tool_result_text(
        {"ok": False, "success": False, "error": "Timed out", "pending": True, "outcome_unconfirmed": True, "command_nonce": "sv-1", "nonce_guidance": "Inspect saves before retrying."},
    )
    assert "Inspect saves before retrying." in txt_ng

    # handle_screenshot bridge_unavailable
    cl_ss = NS(
        screenshot=lambda **_kw: None,
        last_screenshot_failure={"reason": "bridge_unavailable"},
    )
    res_ss = handlers.handle_screenshot(handlers.HandlerContext(cl_ss), {"marks": False})
    assert res_ss.get("reason") == "bridge_unavailable" or res_ss.get("ok") is False

    # _recover_advance_menu_race passing explicit format to handle_state
    cl_adv = NS(
        cursor=0,
        _fresh_cached_pending=lambda: None,
        get_full_state=lambda **_kw: {
            "status": "waiting_for_input",
            "pending_request": {"type": "choice_request", "id": "m1", "choices": ["Stay"], "_seq": 1},
            "transcript": [],
            "reset_generation": 0,
        },
        _prefetched_events=[],
    )
    rec_adv = handlers._recover_advance_menu_race(
        handlers.HandlerContext(cl_adv),
        {"ok": False, "success": False, "reason": "choice_active", "error": "Menu active"},
        {"format": "brief"},
        command_name="advance",
    )
    assert isinstance(rec_adv, dict)


def _stat_observation_events(states: list[Any], absent: str = "<absent>") -> list[dict[str, Any]]:
    return [
        {
            "type": "stats_update",
            "previous": {} if old == absent else {"count": old},
            "changed": {"count": None if new == absent else new},
            "stats": {} if new == absent else {"count": new},
            "removed": ["count"] if new == absent else [],
        }
        for old, new in zip(states, states[1:])
    ]


@settings(max_examples=80, deadline=None)
@given(st.lists(st.one_of(st.integers(-1000, 1000), st.booleans(), st.none(), st.sampled_from(["<absent>", "ready"])), min_size=2, max_size=12))
def test_fp_stat_coalescing_endpoint_oracle_with_continuous_numeric_domain(states: list[Any]) -> None:
    absent = "<absent>"
    final = states[-1]
    expected: dict[str, Any] = {"stat": "count", "value": None if final == absent else final}
    if final == absent:
        expected["delta"] = "removed"
    elif all(type(v) is int for v in states):
        expected["delta"] = final - states[0]
    assert F.format_wait_text(F.build_wait_data(_stat_observation_events(states, absent)), fmt="json")["status"]["stats"] == [expected]


def test_fp_stat_domains_anomalies_unnumbered_bindings_and_overlay_envelope_scrub(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult
    from vnflight.handlers import strip_internal_result_fields

    for old, new in ((False, True), (True, False), (True, 3), (3, False), (False, 2.5), (2.5, True)):
        d_b = F.build_wait_data([{"type": "stats_update", "changed": {"flag": new}, "previous": {"flag": old}}])
        assert F.format_wait_text(d_b)["status"] == f"(stats updated: flag: {new})"
        assert F.format_wait_text(d_b, fmt="json")["status"]["stats"] == [{"stat": "flag", "value": new}]

    for seq_st, exp_st in (
        (["<absent>", 5, 7, 9], {"stat": "count", "value": 9}),
        ([1, 5, 7, 9], {"stat": "count", "value": 9, "delta": 8}),
        ([1.5, 2.5, 4.0], {"stat": "count", "value": 4.0, "delta": 2.5}),
        ([1, True, 7, 9], {"stat": "count", "value": 9}),
        ([1, None, 7, 9], {"stat": "count", "value": 9}),
        (["<absent>", 7, "<absent>"], {"stat": "count", "value": None, "delta": "removed"}),
    ):
        d_s = F.build_wait_data(_stat_observation_events(seq_st))
        assert F.format_wait_text(d_s, fmt="json")["status"]["stats"] == [exp_st]
        if exp_st.get("delta") == "removed":
            assert "status" not in F.format_wait_text(d_s)

    for details in (None, [], "unstructured", 0, {"message": "nested"}):
        for top_msg in (False, True):
            ev_a: dict[str, Any] = {"type": "anomaly", "kind": "probe", "details": details}
            if top_msg:
                ev_a["message"] = "top level"
            msg_a = "top level" if top_msg else ("nested" if isinstance(details, dict) else "")
            d_a = F.build_wait_data([ev_a])
            assert d_a["status"]["anomalies"] == ["probe: " + msg_a]
            for f_a in ("text", "json"):
                assert msg_a in F.format_wait_text(d_a, fmt=f_a, anomalies="all")["anomaly_note"]

    base_rows = [{"display_label": "Caption", "caption": True}, {"display_label": "Enabled A"}, {"display_label": "Disabled", "is_disabled": True}, {"display_label": "Enabled B"}]
    for mode in ({}, {"quiet": True}, {"verbose": True}):
        for colour in (False, True):
            for cat in ("choices", "items"):
                r_in = [dict(r, source="choice", type="choice", category=cat) for r in base_rows]
                orig_r = copy.deepcopy(r_in)
                t_in = re.sub(r"\x1b\[[0-9;]*m", "", F.format_interactions(r_in, colour=colour, **mode))
                assert "None:" not in t_in and "| Caption" in t_in and "- Disabled" in t_in
                assert re.findall(r"^\s*(\d+): (Enabled [AB])", t_in, re.M) == [("1", "Enabled A"), ("2", "Enabled B")] and r_in == orig_r

    d_ov = F.build_wait_data([
        {"type": "dialogue", "who": "Guide", "text": "PUBLIC", "overlay_delivery_id": 41},
        {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 42},
        {"type": "screen_text", "texts": ["PUBLIC"], "overlay_delivery_ids": [43], "passive_overlay_snapshot": True},
    ])
    pub_ov = strip_internal_result_fields(F.format_wait_text(d_ov, fmt="json"))
    assert all(it["text"] == "PUBLIC" and "overlay_delivery_id" not in it and "passive_overlay_snapshot" not in it for it in pub_ov["story"])
    assert [s["delivery_ids"] for s in F.format_wait_text(d_ov)["_story_render_sections"]] == [[41], [42], [43]]

    game_val = {"story": [{"overlay_delivery_id": 5, "passive_overlay_snapshot": True, "chapter": "one", "_private": "hidden"}]}
    row_ov = {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 41, "passive_overlay_snapshot": True, "_private": "hidden"}
    env_res = {"story": [row_ov], "wait": {"story": [row_ov], "wait": {"story": [row_ov]}}, "inventory": [game_val], "status": {"progress": game_val}}
    pub_env = strip_internal_result_fields(env_res)
    assert pub_env["wait"]["wait"]["story"] == [{"type": "narration", "text": "PUBLIC"}]
    assert pub_env["inventory"][0]["story"][0]["overlay_delivery_id"] == 5 and "_private" not in pub_env["inventory"][0]["story"][0]

    mc_ov = MockClient()
    mc_ov._wait_result = MockWaitResult(events=[{"type": "stats_update", "changed": {"progress": {"story": [{"overlay_delivery_id": 5, "passive_overlay_snapshot": True, "chapter": "one"}]}}}, {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 41, "passive_overlay_snapshot": True}])
    res_w = handlers.handle_tool(handlers.HandlerContext(mc_ov, output_format="json"), "wait", {"format": "json", "timeout": 0})
    assert json.loads(mcp._mcp_result_text("wait", {"format": "json"}, res_w, "json"))["story"] == [{"type": "narration", "text": "PUBLIC"}]
    assert cli._emit_cli_result(argparse.Namespace(json=True, quiet=False), res_w) == 0
    assert json.loads(capsys.readouterr().out)["stat_changes"]["stats"][0]["value"]["story"][0]["overlay_delivery_id"] == 5


def test_fp_friendly_json_status_stop_meta_drag_evidence_and_input_accepted_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult
    from unittest.mock import patch
    from vnflight.result_json import friendly_json_result

    prev_iface = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        summary = "Day 3 | Owned Glade | HP 3/4"

        def _sum_ctx():
            mc = MockClient()
            mc._game_state = {"stats": {"_summary": summary, "hp": 3}}
            mc._state = {"status": "waiting_for_input", "screen": {"buttons": [{"label": "Owned map", "screen": "hud"}]}}
            mc._wait_result = MockWaitResult(events=[{"type": "narration", "text": "Owned line."}])
            return handlers.HandlerContext(client=mc)

        for tool_nm, prm in (("state", {}), ("state", {"brief": False}), ("wait", {"timeout": 1})):
            fn = handlers.handle_state if tool_nm == "state" else handlers.handle_wait
            pub = json.loads(mcp._mcp_result_text(tool_nm, dict(prm, format="json"), fn(_sum_ctx(), dict(prm, format="json")), "text"))
            assert pub["status"] == summary
            if tool_nm == "wait":
                assert pub["wait"] == {"ended_by": "decision", "timed_out": False} and "ended_by" not in pub

        act_f = {"ok": True, "success": True, "transaction_state": "settled", "story": [], "_footer": "  " + summary, "wait": {"story": []}}
        pub_a = json.loads(mcp._mcp_result_text("act", {"format": "json"}, copy.deepcopy(act_f), "text"))
        assert pub_a["status"] == summary and "brief" not in pub_a and "_footer" not in pub_a and pub_a["wait"]["issued"] is True
        assert friendly_json_result("state", {"status": "left_to_title", "stats": {"owned_hp": 3}}) == {"stats": {"owned_hp": 3}}
        assert "status" not in json.loads(mcp._mcp_result_text("act", {"format": "json"}, {"surface_current": False, "story": [], "_footer": "  " + summary}, "text"))
        deltas = {"stats": [{"stat": "hp", "value": 3, "delta": -1}]}
        assert friendly_json_result("wait", {"status": deltas, "story": []}, status_line=summary)["stat_changes"] == deltas
        closed_j = friendly_json_result("state", F.format_state_text({"stream_closed": True, "process": "exited"}, fmt="json"))
        assert closed_j["stream_closed"] is True and closed_j["process"] == "exited" and "status" not in closed_j
        assert F.format_state_text({"stream_closed": True}, fmt="json")["process"] == "unconfirmed"
        ended_j = friendly_json_result("state", F.format_state_text({"reservation_ended": True}, fmt="json"))
        assert ended_j["reservation_ended"] is True and ended_j["stream_closed"] is True and "status" not in ended_j
        assert "brief" not in friendly_json_result("back_all", {"ok": True, "success": True, "closed": 1, "brief": "status: unknown"})

        mc_run = MockClient()
        mc_run._state = {"status": "running"}
        pub_run = json.loads(mcp._mcp_result_text("state", {"format": "json"}, handlers.handle_state(handlers.HandlerContext(mc_run), {"format": "json"}), "text"))
        assert pub_run["game_status"] == "running" and "status" not in pub_run

        applied = {"ok": True, "success": True, "transaction_state": "settled", "retry_safe": False, "execution_applied": True}
        for t_hide in ("act", "adjust", "input_text", "back", "load"):
            assert "execution_applied" not in friendly_json_result(t_hide, dict(applied))
        drag_j = json.loads(mcp._mcp_result_text("drag", {"format": "json"}, dict(applied, operation="drag", drag_phase="completed"), "text"))
        assert drag_j["execution_applied"] is True and drag_j["retry_safe"] is False

        def _in_res(**chg):
            base = {"request_id": "REQ-1", "input_nonce": "in1", "status": "resolved", "success": True, "value": "Bartholome", "resolved_by": "external", "submitted_text": "Bartholomew the Great", "ok": True, "confirmed": True, "reason": "input_resolved", "_input_outcome_replayed": False, "wait": {"story": [{"type": "dialogue", "who": "Guide", "what": "Welcome."}]}}
            base.update(chg)
            return handlers._with_input_guidance(base)

        assert 'The game accepted: "Bartholome"' in mcp._mcp_result_text("input_text", {"format": "text"}, _in_res(), "text")
        assert "The game accepted" not in mcp._mcp_result_text("input_text", {"format": "text"}, _in_res(value="Bartholomew the Great"), "text")
        assert "Bartholome" not in mcp._mcp_result_text("input_text", {"format": "text"}, _in_res(masked=True), "text")
        bare_in = _in_res(value="Owned", submitted_text="Owned", wait={"story": []})
        assert "Submitted." in mcp._mcp_result_text("input_text", {"format": "text"}, copy.deepcopy(bare_in), "text")
        assert "status" not in json.loads(mcp._mcp_result_text("input_text", {"format": "json"}, bare_in, "text"))
        for non_ag in (_in_res(resolved_by="user", ok=False, success=False, reason="input_resolved_by_user"), _in_res(screen_open=True)):
            assert not handlers._input_resolved_by_agent(non_ag)
            assert "Submitted." not in mcp._mcp_result_text("input_text", {"format": "text"}, copy.deepcopy(non_ag), "text")

        assert handlers._merge_status_output(deltas, "waiting") == deltas and handlers._merge_status_output("waiting", deltas) == deltas
        assert handlers._consumed_status(None) is None and handlers._consumed_status({"_data": {"status": deltas}, "status": ""}) is None
        act_m = {"ok": True, "success": True, "transaction_state": "settled", "story": [{"type": "narration", "text": "Line."}], "status": copy.deepcopy(deltas), "_data": {"status": copy.deepcopy(deltas)}}
        handlers._merge_newer_render(act_m, {"status": "waiting", "_data": {"status": "waiting"}, "controls": []}, keep_story=True)
        assert act_m["status"] == deltas
        for rdy in (False, True):
            mc_rs = MockClient()
            mc_rs._state = {"status": "running", "screen": {"buttons": [{"label": "Map", "screen": "hud"}]}}
            assert "Map" in handlers.handle_state(handlers.HandlerContext(mc_rs), {})["buttons"]
            from vnflight import read_handlers as _read_handlers
            orig_b = _read_handlers._build_decision_state_data
            with patch.object(_read_handlers, "_build_decision_state_data", lambda raw, _r=rdy: dict(orig_b(raw), _restoration={"restore_id": "r1", "ready": _r})):
                assert ("restoration" in handlers.handle_state(handlers.HandlerContext(mc_rs), {"format": "json"})) is (not rdy)
    finally:
        F.set_text_interface(prev_iface)


def test_fp_input_back_projections_post_load_baselines_and_selector_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult, _script_button_states
    from vnflight.act_settle import CALL_BUDGET_SECONDS
    from vnflight.action_outcome import finalize_action_result
    from vnflight.result_json import friendly_json_result, handler_format

    prev_iface = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        nav = [dict({"label": lbl, "type": "nav", "category": "navigation", "source": "button", "screen": "quick_menu", "id": "quick_menu:" + lbl, "actions": ["Function"]}, **({"disabled": True} if lbl == "Pause" else {})) for lbl in ("Pause", "Options", "Log")]
        cap_txt = "The lantern gutters while the ferryman waits."
        pend = {"id": "c1", "type": "choice_request", "choices": [{"label": "Pay the toll.", "id": "pay"}, {"label": "Swim across.", "id": "swim"}], "full_items": [{"label": cap_txt, "is_caption": True}, {"label": "Pay the toll."}, {"label": "Swim across."}], "interactions": nav}
        in_rec = {"instance_id": "i1", "submitted_text": "Wren", "masked": False, "value": "Wren", "resolved_by": "external", "current_instance_id": "i1", "auto_confirm_skipped": "input_progressed"}

        mc_in = MockClient()
        mc_in._wait_result = MockWaitResult(events=[], pending=pend)
        mc_in._input_result = dict({"ok": True, "success": True, "confirmed": True}, **in_rec)
        res_ij = handlers.handle_input_text(handlers.HandlerContext(mc_in), {"text": "Wren", "format": handler_format("json")})
        pub_ij = json.loads(mcp._mcp_result_text("input_text", {"text": "Wren", "format": "json"}, res_ij, "text"))
        assert not (set(in_rec) & set(pub_ij)) and pub_ij["pending"]["prompt"] == cap_txt
        assert cli._cli_json_data(argparse.Namespace(json=True, debug_json=False), "input_text", res_ij, {}) == pub_ij
        dbg_ij = json.loads(mcp._mcp_result_text("input_text", {"text": "Wren", "format": "debug"}, handlers.handle_input_text(handlers.HandlerContext(mc_in), {"text": "Wren", "format": handler_format("debug")}), "text"))
        assert set(in_rec) <= set(dbg_ij)

        dedup_p = friendly_json_result("act", {"story": [{"type": "narration", "text": cap_txt}], "pending": {"type": "choice", "id": "c1", "choices": [{"label": cap_txt, "caption": True, "disabled": False, "index": None}, {"label": "Pay the toll.", "disabled": False, "index": 1}]}, "action_outcome": "applied"})
        assert "prompt" not in dedup_p["pending"] and dedup_p["pending"]["choices"] == [{"label": "Pay the toll.", "number": 1}]
        auto_p = friendly_json_result("wait", {"pending": {"type": "choice", "id": "c1", "auto_advancing": True, "choices": [{"label": "Onward.", "disabled": False, "index": 1}]}})
        assert auto_p["pending"]["choices"] == [{"label": "Onward."}]

        mc_bk = MockClient()
        mc_bk.cursor = None
        mc_bk._command_results["back"] = {"ok": True, "success": True, "command": "back", "nonce": "n1", "click_executed": True, "presentation_ready": True, "pending_request": pend, "game_state": {"interactions": nav}, "screen_content": {"texts": ["Panel"], "buttons": [], "screens": ["say"]}, "context": {}, "instance_id": "i1", "reset_generation": 0}
        pub_bk = json.loads(mcp._mcp_result_text("back", {"format": "json"}, handlers.handle_back(handlers.HandlerContext(mc_bk), {"format": "json"}), "text"))
        assert not ({"pending_request", "game_state", "screen_content", "command_nonce"} & set(pub_bk)) and pub_bk["action_outcome"] == "applied"
        assert [r["label"] for r in pub_bk["pending"]["actions"]] == ["Pause", "Options", "Log"]
        assert F._screen_return_button_row({"type": "choice", "source": "button"})["category"] == "other"
        assert F._screen_return_button_row({"type": "nav", "source": "button"}).get("category") is None
        assert friendly_json_result("back", {"action_outcome": "unconfirmed", "command_nonce": "n1", "nonce_guidance": "Recover same call."})["command_nonce"] == "n1"

        ev_inv = [{"type": "game_resumed", "reason": "load", "_seq": 1}, {"type": "inventory_update", "changed": None, "baseline": True, "inventory": ["Cup", "Lamp"], "_seq": 2}, {"type": "dialogue", "character": "A", "text": "Take it.", "_seq": 3}, {"type": "inventory_update", "changed": ["Coin"], "removed": [], "inventory": ["Cup", "Lamp", "Coin"], "_seq": 4}]
        assert "[inventory updated] Coin (+1)" in tt.render_tool_text("wait", F.format_wait_text(F.build_wait_data(ev_inv)))
        d_inv_sup = F.build_wait_data(ev_inv)
        handlers._suppress_title_return_store_resets(d_inv_sup, {"inventory": ["Cup", "Lamp", "Coin"]}, events=ev_inv)
        assert d_inv_sup["status"]["inventory"] == ["Coin (+1)"] and not d_inv_sup["status"].get("inventory_current")
        assert friendly_json_result("wait", handlers.strip_internal_result_fields(F.format_wait_text(F.build_wait_data(ev_inv), fmt="json")))["stat_changes"]["inventory"] == ["Coin (+1)"]
        d_bs = F.build_wait_data([{"type": "stats_update", "baseline": True, "stats": {"owned_ev": 8}}])
        assert "status" not in d_bs and "stat_changes" not in friendly_json_result("wait", dict(d_bs))
        for base_k in ("baseline", "baseline_unchanged"):
            d_bi = F.format_wait_text(F.build_wait_data([{"type": "inventory_update", base_k: True, "inventory": [{"name": "Owned note"}]}]), fmt="json")
            assert friendly_json_result("wait", dict(d_bi))["inventory"] == ["Owned note"]
        assert F._is_restored_inventory({"type": "inventory_update", "inventory": [{"name": "Owned note"}]}) is False

        mc_pn = MockClient()
        scr_pn = {"_seq": 3, "overlay_active": True, "texts": ["LEDGER", "Entry two"], "buttons": [{"label": "Close"}, {"label": "Next page"}]}
        mc_pn._wait_result = MockWaitResult(events=[], screen=scr_pn)
        mc_pn._screen = scr_pn
        _script_button_states(mc_pn, {"status": "waiting_for_input", "screen": scr_pn, "game_state": {}})
        w_pn = json.loads(mcp._mcp_result_text("wait", {"format": "json"}, handlers.handle_tool(handlers.HandlerContext(mc_pn, output_format="json"), "wait", {"timeout": 0, "format": "json"}), "json"))
        assert w_pn["screen_text"] == ["LEDGER", "Entry two"] and "action_outcome" not in w_pn

        seen_d: dict[str, Any] = {}
        with monkeypatch.context() as mp:
            for nm in ("act", "adjust", "drag", "save", "load"):
                mp.setitem(handlers._HANDLERS, nm, lambda _c, p, _n=nm: (seen_d.__setitem__(_n, p), {"ok": True})[1])
            mp.setattr(handlers, "run_public_tool", lambda c, _n, p, h: h(c, p))
            mp.setattr(presented_table, "publish_binding", lambda *_a, **_k: None)
            ctx_d = NS(output_format="text", _presentation_lane_epoch=0, client=NS())
            for nm, prm in (("act", {"target": 3}), ("adjust", {"target": 2, "value": 5}), ("drag", {"source": 4, "target": 5}), ("save", {"slot": 3}), ("load", {"slot": 3})):
                handlers._dispatch_tool(ctx_d, nm, dict(prm, timeout=None) if nm in ("adjust", "drag") else prm)
        assert seen_d["act"]["target"] == "3" and seen_d["drag"]["source"] == "4" and seen_d["act"]["result_timeout"] == CALL_BUDGET_SECONDS - 10.0 and "result_timeout" not in seen_d["drag"]
        assert 'transcript(after="c9")' in tt.render_tool_text("transcript", finalize_action_result({"text": "a", "first_cursor": "c1", "last_cursor": "c9", "has_more_before": False, "has_more_after": False}))
        for ro_nm in ("state", "games", "saves", "transcript"):
            assert "action_outcome" not in friendly_json_result(ro_nm, finalize_action_result({"ok": True, "success": True, "text": "x"}))
    finally:
        F.set_text_interface(prev_iface)


def test_fp_save_load_wording_author_descriptions_title_resets_and_closing_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inmem_bridge_helpers import _inmem_bridge_client
    from host_spec_helpers import MockClient
    from vnflight import save_scan
    from vnflight.action_outcome import finalize_action_result

    prev_iface = F._TEXT_INTERFACE[0]
    try:
        F.set_text_interface("mcp")
        mc_sv = MockClient()
        mc_sv.command = lambda _cmd, **kw: {"ok": True, "success": True, "slot": kw.get("slot")}
        named_sv = handlers.handle_save(handlers.HandlerContext(mc_sv), {"name": "Act 2"})
        assert 'load(name="Act 2")' in tt.render_tool_text("save", finalize_action_result(named_sv))
        slotted_sv = handlers.handle_save(handlers.HandlerContext(mc_sv), {"slot": "7", "name": "Act 2"})
        assert 'load(slot="7")' in tt.render_tool_text("save", finalize_action_result(slotted_sv))
        note_mcp, = F.anomaly_display_lines([{"kind": "game_exception", "message": "Ren'Py exception: boom"}], "errors")
        assert "Read state() and use act()" in note_mcp and "Neither back() nor rewind() dismisses" in note_mcp

        mc_desc = MockClient()
        mc_desc._state = {"status": "waiting_for_input", "pending_request": {"id": "r1", "type": "choice_request", "choices": ["[Proceed.]", "Turn back.", "Wait."], "full_items": [{"label": "[Proceed.]", "description": "• [Proceed.]"}, {"label": "Turn back.", "description": "You hesitate"}, {"label": "Wait."}]}}
        pub_desc = json.loads(mcp._mcp_result_text("state", {"format": "json"}, handlers.handle_state(handlers.HandlerContext(mc_desc), {"format": "json"}), "text"))
        assert {r["label"]: r.get("description") for r in pub_desc["controls"]} == {"[Proceed.]": None, "Turn back.": "You hesitate", "Wait.": None}
        mc_brf = MockClient()
        mc_brf._state = {"status": "running", "game_state": {"stats": {"_summary": "HP 3/4"}}}
        assert "status: running" not in handlers.render_tool_result_text(handlers.handle_state(handlers.HandlerContext(mc_brf), {}))
        assert "status: running" in handlers.render_tool_result_text(handlers.handle_state(handlers.HandlerContext(mc_brf), {"brief": False}))

        F.set_text_interface("cli")
        assert 'load --name "Act 2"' in tt.render_tool_text("save", finalize_action_result(named_sv))
        note_cli = "\n".join(F.anomaly_display_lines([{"kind": "game_exception", "message": "Ren'Py exception: TypeError: wait() takes 0 arguments"}], "errors"))
        buf_cli = io.StringIO()
        with contextlib.redirect_stdout(buf_cli):
            cli._emit_cli_result(argparse.Namespace(json=False, quiet=False), {"success": True, "text": "Line.", "anomaly_note": note_cli})
            cli._emit_cli_result(argparse.Namespace(json=False, quiet=False), {"ok": True, "success": True, "slot": "1-1"}, tool="save")
        cli_out = buf_cli.getvalue()
        assert "the CLI `state` command" in cli_out.split("arguments", 1)[1] and "Saved" in cli_out

        evs_raise = [{"type": "stats_update", "changed": {"trust": 4, "gold": 7}, "previous": {"trust": 3, "gold": 5}, "stats": {"trust": 4, "gold": 7}, "_seq": 1}, {"type": "stats_update", "changed": {"trust": 5}, "previous": {"trust": 4}, "stats": {"trust": 5, "gold": 7}, "_seq": 2}]
        d_raise = F.build_wait_data(evs_raise)
        handlers._suppress_title_return_store_resets(d_raise, {"stats": {"trust": 5, "gold": 7}}, events=evs_raise)
        assert {e["stat"]: (e.get("value"), e.get("delta")) for e in d_raise["status"]["stats"]} == {"trust": (5, 2), "gold": (7, 2)}
        evs_rst = [{"type": "stats_update", "changed": {"trust": 5}, "previous": {"trust": 3}, "stats": {"trust": 5, "gold": 7}, "_seq": 1}, {"type": "stats_update", "changed": {"trust": 0, "gold": 0}, "previous": {"trust": 5, "gold": 7}, "stats": {"trust": 0, "gold": 0}, "_seq": 2}]
        d_rst = F.build_wait_data(evs_rst)
        handlers._suppress_title_return_store_resets(d_rst, {"stats": {"trust": 5, "gold": 7}}, events=evs_rst)
        assert {e["stat"]: (e.get("value"), e.get("delta")) for e in d_rst["status"]["stats"]} == {"trust": (5, 2)}

        src_late = "src-a"
        late_txt = F._late_delivery_item([
            {"type": "dialogue", "who": "Ann", "what": "Third", "_seq": 11, "_source_id": src_late, "_source_seq": 3, "late_delivery": "connection"},
            {"type": "dialogue", "who": "Ann", "what": "First", "_seq": 12, "_source_id": src_late, "_source_seq": 1, "late_delivery": "connection"},
            {"type": "dialogue", "who": "Ann", "what": "Second", "_seq": 13, "_source_id": src_late, "_source_seq": 2, "late_delivery": "connection"},
        ])["text"]
        assert late_txt.index("First") < late_txt.index("Second") < late_txt.index("Third")

        u_txt = F.format_wait_text(F.build_wait_data([{"type": "narration", "text": "Which way?", "_seq": 1}, {"type": "user_choice", "label": "Go left", "_seq": 2}, {"type": "narration", "text": "You go left.", "_seq": 3}, {"type": "request_resolved", "by": "user", "value": "Open door", "_seq": 4}]))["text"]
        assert u_txt.index("Which way?") < u_txt.index("[user chose] Go left") < u_txt.index("You go left.") < u_txt.index("[user chose] Open door")

        mgr_m, cl_m, _, _, _, _ = _inmem_bridge_client(tmp_path, "title-closing")
        gs_m = mgr_m.get(cl_m.credential.binding.slot_id)
        assert gs_m is not None
        try:
            ctx_m = handlers.HandlerContext(cl_m)
            gs_m.push_event({"type": "context", "context": "main_menu"})
            gs_m.push_event({"type": "screen_content", "screens": ["splash"], "main_menu": True, "texts": ["Loading 60%"]})
            gs_m.push_event({"type": "game_state", "interactions": [], "screen_buttons": [], "snapshot_texts": ["Themes of loss.", "Loading 60%"]})
            t_mm = handlers.render_tool_result_text(handlers.handle_state(ctx_m, {}))
            assert "Themes of loss." in t_mm and "Loading 60%" in t_mm
            gs_m.push_event({"type": "screen_content", "screens": ["say"], "main_menu": False, "texts": ["Delta line"]})
            gs_m.push_event({"type": "game_state", "interactions": [], "screen_buttons": [], "snapshot_texts": ["Hidden full line", "Delta line"]})
            assert "Hidden full line" not in handlers.render_tool_result_text(handlers.handle_state(ctx_m, {}))
            handlers.handle_wait(ctx_m, {"timeout": 0.2})
            gs_m.push_event({"type": "narration", "text": "Farewell, traveller."})
            gs_m.push_event({"type": "process_exiting", "reason": "quit"})
            assert "final lines are not read yet" in handlers.render_tool_result_text(handlers.handle_state(ctx_m, {}))
            assert "Farewell, traveller." in handlers.render_tool_result_text(handlers.handle_wait(ctx_m, {"timeout": 0.2}))
            assert "session is over" in handlers.render_tool_result_text(handlers.handle_state(ctx_m, {}))
        finally:
            gs_m._durability.close()

        scan_dir = tmp_path / "scan_inc"
        scan_dir.mkdir()
        (scan_dir / "1-1.save").write_bytes(b"clean")
        locked = scan_dir / "locked"
        locked.mkdir()
        s_args = argparse.Namespace(path=str(scan_dir), recursive=True, json=False, quiet=False)
        assert cli.cmd_save_scan(s_args, object()) == 0
        orig_sc = save_scan.os.scandir
        with monkeypatch.context() as mp:
            mp.setattr(save_scan.os, "scandir", lambda fld: (_ for _ in ()).throw(PermissionError(13, "Denied", str(fld))) if save_scan.Path(fld) == locked else orig_sc(fld))
            assert cli.cmd_save_scan(s_args, object()) == 1
    finally:
        F.set_text_interface(prev_iface)


def test_fp_cli_guidance_drained_notes_and_tool_flow_selectors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import copy
    from host_spec_helpers import FakeClientState, _stub_handle_tool, _wait_args
    from host_spec_helpers import MockClient

    prev_if = F._TEXT_INTERFACE[0]
    try:
        F.set_text_interface("cli")
        res_np = cli._cli_result_guidance({"ok": False, "success": False, "action_nonce": "n-38", "execution_applied": False, "reason": "nonce_payload_mismatch", "error": f"Mismatch. Use {F.tool_ref('wait', action_nonce='n-38')} to read."})
        assert "wait(" not in res_np["error"] and "Use the CLI `wait --action-nonce n-38` command to read" in res_np["error"]
        assert cli._cli_result_guidance({"ok": False, "reason": "native_exception", "error": "TypeError: state() takes 0 arguments"})["error"] == "TypeError: state() takes 0 arguments"
        assert F.tool_ref("transcript") == "the CLI `history` command"

        drained = {"command_result_note": "Late receipt: save 1-1 confirmed.", "control_notice": "Skip mode was turned off."}
        _stub_handle_tool(monkeypatch, dict(drained, ok=True, success=True, label="Stay", transaction_state="applied"))
        assert cli.cmd_act(_wait_args(target="Stay", wait=False, timeout=None, action_nonce=None, by="auto"), FakeClientState()) == 0
        out_a = capsys.readouterr().out
        assert "Late receipt: save 1-1 confirmed." in out_a and "Skip mode was turned off." in out_a

        _stub_handle_tool(monkeypatch, {"ok": True, "success": True, "label": "Stay", "transaction_state": "applied", "_data": {"internal": 1}})
        assert cli.cmd_act(_wait_args(target="Stay", wait=False, timeout=None, action_nonce=None, by="auto", json=True), FakeClientState()) == 0
        d_aj = json.loads(capsys.readouterr().out)
        assert d_aj["action_outcome"] == "applied" and "success" not in d_aj and "_data" not in d_aj

        _stub_handle_tool(monkeypatch, dict(drained, ok=False, success=False, execution_applied=False, reason="nothing_to_close", error="Nothing to close."))
        assert cli.cmd_back_all(_wait_args(wait=False), FakeClientState()) == 1
        out_ba = capsys.readouterr().out
        assert "Did not close overlays: Nothing to close." in out_ba and "Late receipt: save 1-1 confirmed." in out_ba

        _stub_handle_tool(monkeypatch, {"ok": False, "success": False, "execution_applied": False, "reason": "unread_story", "error": f"Call {F.tool_ref('wait')} before choosing."})
        assert cli.cmd_act(_wait_args(target="Stay", wait=False, timeout=None, action_nonce=None, by="auto"), FakeClientState()) == 1
        assert cli.cmd_advance(_wait_args(wait=False, timeout=None), FakeClientState()) == 1
        out_ref = capsys.readouterr().out
        assert "wait()" not in out_ref and out_ref.count("Call the CLI `wait` command before choosing.") == 2

        for via_c in (False, True):
            mc_u = MockClient()
            r_u = handlers.handle_tool(handlers.HandlerContext(mc_u), "command" if via_c else "save", {"name": "save", "args": {"slot_name": "important"}} if via_c else {"slot_name": "important"})
            assert r_u["reason"] == "invalid_save_arguments" and r_u["mutation_may_have_applied"] is False and not mc_u.calls
        ctx_gm = handlers.HandlerContext(MockClient())
        ctx_gm.hooks.run_cli = lambda *_a, **_kw: {"ok": True, "output": json.dumps({"games": [{"id": "owned", "title": "Owned game"}]})}
        assert handlers.handle_tool(ctx_gm, "games", {})["games"] == [{"id": "owned", "title": "Owned game"}]

        for cmd_s in ("save", "load"):
            for sl_s in ("3", "007", "true", "1.2", "null"):
                c_st = _stub_handle_tool(monkeypatch, {"success": True})
                assert cli.cmd_cmd(cli.build_parser().parse_args(["cmd", cmd_s, f"slot={sl_s}"]), FakeClientState()) == 0
                assert c_st[0][1]["args"] == {"slot": sl_s}
            assert cli._parse_cmd_args(["count=3"], command=cmd_s) == {"count": 3}

        evs_tr = [{"type": "narration", "text": "One", "_seq": 1}, {"type": "narration", "text": "Two", "_seq": 2}]
        mc_tr = MockClient()
        mc_tr.transcript = lambda last=20, **_kw: copy.deepcopy(evs_tr if last == 0 else evs_tr[-last:])
        cur_tr = handlers.handle_transcript(handlers.HandlerContext(mc_tr), {})
        for dir_t in ("before", "after"):
            c_val = cur_tr["first_cursor" if dir_t == "before" else "last_cursor"]
            res_t = handlers.handle_transcript(handlers.HandlerContext(mc_tr), {dir_t: c_val})
            assert "empty transcript" not in res_t["text"] and res_t["first_cursor"] == res_t["last_cursor"] == c_val
            assert res_t["has_more_before"] is (dir_t == "after") and res_t["has_more_after"] is (dir_t == "before")

        ov_ev = {"type": "screen_content", "screens": ["terminal"], "overlay_screens": ["terminal"], "passive_overlay_snapshot": True, "interactions": [{"type": "button", "label": "CLOSE", "id": "close"}]}
        evs_h = [dict(ov_ev, _seq=1, texts=["One"], overlay_texts=["One"], passive_overlay_delta=["One"]), dict(ov_ev, _seq=2, texts=["One", "Two"], overlay_texts=["One", "Two"], passive_overlay_delta=["Two"]), {"type": "narration", "text": "Repeated story.", "_seq": 3}, {"type": "narration", "text": "Repeated story.", "_seq": 4}]
        mc_h = MockClient()
        mc_h.transcript = lambda last=20, **_kw: copy.deepcopy(evs_h if last == 0 else evs_h[-last:])
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_make_session", lambda *_a: mc_h)
            assert cli.cmd_history(_wait_args(all=True, first=None, last=None), FakeClientState()) == 0
        txt_h = capsys.readouterr().out
        assert txt_h.count("One") == txt_h.count("Two") == 1 and "CLOSE" not in txt_h and txt_h.count("Repeated story.") == 2
        assert "reserved" in handlers.handle_command(handlers.HandlerContext(MockClient()), {"name": "get_stats", "args": {"self": 1}})["error"]
        for bad_nm in ([], {}, None, "", 3):
            assert handlers.handle_tool(handlers.HandlerContext(MockClient()), "command", {"name": bad_nm, "args": {}})["reason"] == "invalid_arguments"
    finally:
        F.set_text_interface(prev_if)


def test_fp_cancelled_admission_and_non_applied_verdict_fallbacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import inspect
    from host_spec_helpers import SAMPLES
    from vnflight.action_outcome import finalize_action_result, transport_timeout_before_submission

    prev_if = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        for t_nm in sorted(tt.STORY_TEXT_TOOLS | tt.ACTION_TEXT_TOOLS):
            for rsn in ("cancelled_call_settling", "cancelled_state_refresh_required"):
                ref = {"ok": False, "success": False, "execution_applied": False, "reason": rsn, "requested_tool": t_nm, "requested_tool_was_run": False, "not_applied": True, "retry_safe": True, "message": "A cancelled call interrupted observation. Read its recovered result, then call state() before sending a new action."}
                t_out = mcp._mcp_result_text(t_nm, {}, ref, "text")
                assert t_out.startswith("A cancelled call interrupted observation.") and "(no new events)" not in t_out and "Action outcome" not in t_out
                assert json.loads(mcp._mcp_result_text(t_nm, {}, ref, "json"))["reason"] == rsn

        shapes = [
            {"ok": False, "success": False, "reason": "transport_timeout_before_submission"},
            {"success": False, "reason": "nothing_to_close", "execution_applied": False, "type": "command_result"},
            {"success": False, "outcome_unconfirmed": True},
            {"ok": False, "success": False},
            {"ok": True, "accepted": True, "transaction_state": "accepted", "execution_pending": True},
            transport_timeout_before_submission(),
        ]
        for t_nm in sorted(set(SAMPLES) | {"owned_unknown_tool"}):
            for shp in shapes:
                fin = finalize_action_result(shp)
                assert action_outcome(fin) != "applied"
                tx_s = tt.render_tool_text(t_nm, fin)
                b_s = tx_s.split("\n\n", 1)[1] if tx_s.startswith("Action outcome:") else tx_s
                assert b_s.strip() not in ("(no new events)", "")

        assert tt.verdict_fallback({"ok": True, "accepted": True, "transaction_state": "accepted", "execution_pending": True, "message": "Queued."}) == "Accepted; completion is still pending.\nQueued."
        assert tt.verdict_fallback({"success": True, "slot": "1"}) is None and tt.verdict_fallback({"success": False, "reason": "owned_reason"}) == "owned_reason"
        assert cli._emit_cli_result(argparse.Namespace(json=False, quiet=False, verbose=False), {"success": False, "reason": "owned_reason"}) == 1
        assert capsys.readouterr().out.strip() == "owned_reason"

        cl_b = BridgeClient("http://127.0.0.1:9")
        exp_to = handlers._transport_timeout_before_submission()
        assert exp_to == transport_timeout_before_submission() == cl_b._command("owned_command", _deadline=handlers.time.monotonic() - 1) == cl_b.set_config({"auto_advance": True}, deadline=handlers.time.monotonic() - 1)
        assert tt.render_tool_text("back", finalize_action_result(exp_to)).startswith("Did not mutate the game")
        assert "Enabled capabilities: observe, play." in tt.render_tool_text("act", finalize_action_result({"error": "tool_not_enabled", "tool": "act", "capabilities": ["observe", "play"]}))
        assert 'render_tool_text("stop", receipt)' in inspect.getsource(cli.cmd_stop)
        for rnd_b in ({"stream_closed": True}, {"_data": {"_closure_pending": True}}, {"_data": {"status": "ended"}}):
            assert handlers._story_tail_has_boundary(rnd_b) is True
    finally:
        F.set_text_interface(prev_if)


def test_fp_progress_renderers_per_call_mcp_formats_and_shim_refusal_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ast as _ast
    import asyncio
    import types
    from credential_helpers import scripted_credential
    from host_spec_helpers import _capture_tool_arguments
    from host_spec_helpers import SAMPLES, is_json
    from shim_spec_helpers import parse_shim_python
    from vnflight.action_outcome import finalize_action_result
    from vnflight.shim_schema import reason_category

    prev_if = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        for nm_a, res_a in (
            ("progress", {"success": True, "read_only": True, "interpreted": {"completion": None, "path": [1, 2], "stats": {1: 2}}}),
            ("progress", {"success": True, "read_only": True, "interpreted": {"choices": ["a"], "nodes": ["a"], "threads": {"a": "x"}}}),
            ("progress", {"success": True, "read_only": True, "interpreted": {"completion": "50%", "phase": 3, "ending": 7}}),
            ("set_format", {"ok": True, "format": "text", "anomalies": "errors", "story_window_seconds": "20"}),
            ("stop", {"ok": True, "slot_id": 1, "warnings": "one string"}),
        ):
            assert not is_json(tt.render_tool_text(nm_a, finalize_action_result(res_a)))
        for v_p in (0.5, 50, "50%"):
            assert "50%" in tt.render_tool_text("progress", {"success": True, "completion": v_p})

        with monkeypatch.context() as mp:
            mp.setattr(mcp, "render_tool_text", lambda *_a: (_ for _ in ()).throw(TypeError("bad shape")))
            fb_txt = mcp._mcp_result_text("progress", {}, {"success": True, "read_only": True, "phase": "x"}, "text")
            assert fb_txt.startswith("Text rendering failed (TypeError); the result follows as JSON.\n")

        for r_nm in sorted(tt.TOOL_TEXT_RENDERERS):
            st_d = {"text": "Owned story line.", "pending": "1: Owned choice"}
            tx_r = tt.render_tool_text(r_nm, finalize_action_result(dict(SAMPLES[r_nm][0], **{k: v for k, v in st_d.items() if k not in SAMPLES[r_nm][0]})))
            assert all(tx_r.count(ln) == 1 or ln.strip() in ("", "-") for ln in tx_r.splitlines() if ln.strip())

        with monkeypatch.context() as mp:
            mp.setenv("VNFLIGHT_GAME_TEXT_GUARD", "1")
            rnd_g = "A: Hello.\n[user chose] Go north\n--- CHOICE ---\n1: Stay"
            assert tt.render_tool_text("transcript", {"text": rnd_g, "first_cursor": "a", "last_cursor": "b"}).split("\nEntries recorded after these: ")[0] == rnd_g

        def _sync_c(coro):
            try:
                coro.send(None)
            except StopIteration as st:
                return st.value
            finally:
                coro.close()

        def _open_sess(*, bridge_url=None, **_kw):
            u = bridge_url or "http://127.0.0.1:8385"
            cr = scripted_credential(u, 1)
            rt = types.SimpleNamespace(path=tmp_path / "s.json", binding=cr.binding, document={"active_reservation": "f", "reservations": {"f": {"slot_id": 1, "game_id": "f", "status": "claimed"}}}, credentials=types.SimpleNamespace(launcher=None))
            rt.client = lambda *_a, **_k: (lambda c: (setattr(c, "_request_once", lambda *_x, **_y: (200, {})), c)[1])(BridgeClient(u, slot="1", credential=cr))
            return rt

        with monkeypatch.context() as mp:
            mp.setattr(asyncio, "run", _sync_c)
            mp.setattr(mcp, "open_session", _open_sess)
            assert json.loads(_capture_tool_arguments(mp, mcp, "command", {"name": "x", "format": "json"}, return_capture=True)["result"].content[0].text)["error"] == "tool_not_enabled"
            assert json.loads(_capture_tool_arguments(mp, mcp, "act", {"target": "1", "timeout": 1, "format": "json"}, return_capture=True)["result"].content[0].text)["reason"] == "invalid_argument"
            assert not is_json(_capture_tool_arguments(mp, mcp, "act", {"target": "1", "timeout": 1}, return_capture=True)["result"].content[0].text)

        built_ref = {kw.value.value for call in _ast.walk(parse_shim_python()) if isinstance(call, _ast.Call) and isinstance(call.func, _ast.Name) and call.func.id == "_vnf_refusal" for kw in call.keywords if kw.arg == "reason" and isinstance(kw.value, _ast.Constant)}
        assert "request_publication_refused" in built_ref and not {r for r in built_ref - {"stale_surface"} if reason_category(r) != "refused"}
    finally:
        F.set_text_interface(prev_if)


def test_fp_recovery_resume_ids_and_load_identity_guards(
    simulated_host_time: Any,
) -> None:
    from vnflight.action_outcome import RESUME_PARAMETERS, action_verdict
    from vnflight.client import _CommandSubmission
    from vnflight.tool_text import resume_guidance

    pins = {"instance_id": "game", "reset_generation": 0, "command_replay_epoch": 0, "event_counter": 0}
    prev_if = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        c_pl = BridgeClient()
        c_pl._get = lambda *_a, **_kw: (200, {})
        c_pl._pending_load = {"nonce": "pending-load", "args": {"slot": "1-2"}}
        c_pl._send_command = lambda *_a, **_kw: pytest.fail("must not send")
        r_pl = c_pl.command("load", slot="1-3", _deadline=simulated_host_time.monotonic() + 5)

        c_ip = BridgeClient()
        c_ip._get = lambda *_a, **_kw: (200, dict(pins))
        c_ip._pending_input = {"body": {"request_id": "prompt-7", "text": "Ada"}}
        r_ip = c_ip.input_text("Bea", timeout=1)

        c_im = BridgeClient()
        c_im._get = lambda p, **_kw: (200, {"request_id": "prompt-9", "status": "pending", "submitted_text": "Ada"}) if p == "/input-result" else (200, dict(pins, pending_request={"type": "input_request", "id": "prompt-9"}))
        c_im._post_continuation = lambda *_a, **_kw: pytest.fail("must not send")
        r_im = c_im.input_text("Bea", timeout=1)

        for nm_g, res_g, k_g, v_g in (("load", r_pl, "command_nonce", "pending-load"), ("input_text", r_ip, "request_id", "prompt-7"), ("input_text", r_im, "request_id", "prompt-9")):
            assert action_verdict(res_g).kind == "refused" and res_g["delivery"] == "not_sent" and res_g["resume_with"] == {k_g: v_g}
            for fmt_g in ("text", "quiet", "json", "debug"):
                t_g = mcp._mcp_result_text(nm_g, {"format": fmt_g}, dict(res_g), "text")
                assert v_g in t_g and "failed" not in t_g.lower() and "✗" not in t_g
        assert "command_nonce" not in r_pl and 'A load of slot "1-2" is still being observed.' in r_pl["error"]

        c_rs = BridgeClient()
        c_rs._get = lambda *_a, **_kw: (200, dict(pins, restoration={"restore_id": "r1", "ready": False, "slot": "auto-3", "command_nonce": "earlier"}))
        r_rs = c_rs.command("load", slot="x", _deadline=simulated_host_time.monotonic() + 5)
        assert action_verdict(r_rs).kind == "refused" and r_rs["resume_with"] == {"command_nonce": "earlier"} and 'slot "auto-3"' in r_rs["error"]

        c_bz = BridgeClient()
        c_bz._get = lambda *_a, **_kw: (200, dict(pins))
        c_bz._send_command = lambda *_a, **_kw: _CommandSubmission(False, "busy", response={"error": "reservation_busy", "retryable": True})
        r_bz = c_bz.command("advance", _deadline=simulated_host_time.monotonic() + 5)
        assert action_verdict(r_bz).kind == "refused" and r_bz["resume_with"] == {"command_nonce": r_bz["command_nonce"], "same_call": True}
        for tl_no in ("saves", "progress", "back_all"):
            assert "n1" not in mcp._mcp_result_text(tl_no, {"format": "text"}, dict(r_bz, resume_with={"command_nonce": "n1"}), "text")

        for k_rp, tls_rp in RESUME_PARAMETERS.items():
            assert set(tls_rp) - {"command"} == {t["name"] for t in mcp._TOOLS if k_rp in ((t.get("parameters") or {}).get("properties") or {})}

        for cd_m, rsn_m in ((0, "command_identity_unavailable"), (200, "command_replay_protocol_mismatch")):
            c_m = BridgeClient()
            c_m._get = lambda *_a, c=cd_m, **_kw: (c, {"instance_id": "game"})
            res_cm = c_m.command("advance", _deadline=simulated_host_time.monotonic() + 5)
            assert res_cm["reason"] == rsn_m and res_cm["mutation_may_have_applied"] is False
        seen_to: list[float] = []
        c_dl = BridgeClient()
        c_dl._get = lambda *_a, timeout=2.0, **_kw: (seen_to.append(timeout), (200, {"instance_id": "game"}))[1]
        c_dl._command("advance", _deadline=simulated_host_time.monotonic() + 0.25)
        assert seen_to == [pytest.approx(0.25)]

        c_lw = BridgeClient()
        seen_lw: list[str] = []
        c_lw._wait_load_ready = lambda n, _t: (seen_lw.append(n), {})[1]
        c_lw._wait_command_result("load", timeout=1, command_nonce="sent-load")
        assert seen_lw == ["sent-load"] and c_lw._wait_command_result("load", timeout=1)["reason"] == "load_identity_required"
        c_ln = BridgeClient()
        c_ln._get = lambda *_a, **_kw: (200, dict(pins))
        c_ln._send_command = lambda *_a, **_kw: _CommandSubmission(True, "queued", response={})
        c_ln._wait_command_result = lambda *_a, **_kw: {"success": True, "confirmation": "bridge_reset", "slot": "1-3"}
        assert c_ln.command("load", slot="3", _deadline=simulated_host_time.monotonic() + 5)["slot"] == "1-3"
        F.set_text_interface("cli")
        assert resume_guidance("load", r_pl) == 'Resume with the CLI `cmd "load" --command-nonce pending-load` command.'
        assert "`input`" in resume_guidance("input_text", r_ip) and "prompt-7" in resume_guidance("input_text", r_ip)
    finally:
        F.set_text_interface(prev_if)


def test_fp_bridge_queue_rejections_launch_limits_and_back_all_outcomes(
    simulated_host_time: Any,
) -> None:
    from host_spec_helpers import run_sequence
    from host_spec_helpers import back_ready_dispatch as back_dispatch
    from host_spec_helpers import MockClient
    from vnflight.action_outcome import action_not_executed, finalize_action_result
    from vnflight.bridge import SlotLifecycle
    from vnflight.durability import storage_error_text

    prev_if = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        gs_q = GameState()
        try:
            for idx_q in range(gs_q._MAX_PENDING_COMMANDS):
                assert gs_q.submit_command({"name": "advance", "nonce": f"n{idx_q}"})[0]
            ok_q, _, ack_q = gs_q.submit_command_with_ack({"name": "advance", "nonce": "overflow"})
            assert not ok_q and ack_q["reason"] == "queue_full" and ack_q["retry_safe"] is True
            gs_q.pending_commands.clear()
            assert gs_q.submit_command({"name": "set", "nonce": "reused", "args": {"key": "k", "value": 1}})[0]
            assert gs_q.submit_command_with_ack({"name": "set", "nonce": "reused", "args": {"key": "k", "value": 2}})[2]["reason"] == "command_retry_payload_mismatch"
            gs_q.restoration = {"restore_id": "r", "ready": False}
            assert gs_q.submit_command_with_ack({"name": "advance", "nonce": "a"})[2]["reason"] == "load_presentation_pending"
            gs_q.restoration = None
            gs_q.pending_commands.clear()
            gs_q.push_event(back_dispatch(gs_q, "back"))
            gs_q.push_event({"type": "game_resumed", "reason": "rollback"})
            assert gs_q.submit_command_with_ack({"name": "back", "nonce": "back"})[2]["reason"] == "back_timeline_superseded"
            gs_q._slot_phase = SlotLifecycle.CLOSED
            assert gs_q.submit_command_with_ack({"name": "advance", "nonce": "late"})[2]["reason"] == "slot_closed"
        finally:
            gs_q._durability.close()

        # A whole-second clock: deadline - now is then exactly the budget, so the
        # boundary value below does not depend on how long the machine has been up.
        simulated_host_time.now = 1000.0
        ctx_l = handlers.HandlerContext(MockClient())
        ctx_l.client.is_up = lambda timeout=1.0: False
        calls_l: list[Any] = []
        ctx_l.hooks.run_cli = lambda *a, **kw: (calls_l.append((a, kw)), {"ok": True, "output": "{}"})[1]
        assert handlers.handle_launch(ctx_l, {"game_id": "g", "_transport_deadline": simulated_host_time.monotonic() + 30})["reason"] == "launch_startup_reserve_exceeds_budget"
        lim_l = handlers.launch_timeout_limit(mcp._MCP_TOOL_MUTATION_BUDGET_S)
        raw_lim_l = (
            mcp._MCP_TOOL_MUTATION_BUDGET_S
            - handlers._LAUNCH_PARENT_HEADROOM_S
            - handlers._LAUNCH_STARTUP_RESERVE_S
        )
        assert f"about {lim_l:g} seconds" in next(t for t in mcp._TOOLS if t["name"] == "launch")["parameters"]["properties"]["timeout"]["description"]
        assert handlers.handle_launch(ctx_l, {"game_id": "g", "timeout": raw_lim_l + 1, "_transport_deadline": simulated_host_time.monotonic() + mcp._MCP_TOOL_MUTATION_BUDGET_S})["reason"] == "launch_timeout_exceeds_transport_window"
        ok_lim = handlers.handle_launch(ctx_l, {"game_id": "g", "timeout": lim_l, "_transport_deadline": simulated_host_time.monotonic() + mcp._MCP_TOOL_MUTATION_BUDGET_S})
        assert ok_lim.get("reason") != "launch_timeout_exceeds_transport_window" and calls_l
        handlers.handle_launch(ctx_l, {"game_id": "g", "timeout": 5, "_transport_deadline": simulated_host_time.monotonic() + mcp._MCP_TOOL_MUTATION_BUDGET_S})
        assert calls_l[-1][1]["timeout"] == pytest.approx(5 + handlers._launch_startup_reserve(ctx_l) + 5.0)
        from vnflight import client as client_mod
        rej_ns = client_mod._bridge_rejection({"delivery": "not_sent", "reason": "slot_closed", "accepted": False, "retry_safe": False, "extra": 1}, "Closed.", "n1")
        assert rej_ns["execution_applied"] is False and "extra" not in rej_ns and rej_ns["accepted"] is False and rej_ns["retry_safe"] is False and rej_ns["reason"] == "slot_closed"
        rej_def = client_mod._bridge_rejection({"delivery": "not_sent"}, "Rejected.", "n2")
        assert rej_def["execution_applied"] is False and "retry_safe" not in rej_def and rej_def["reason"] == "command_rejected"
        rej_oth = client_mod._bridge_rejection({"reason": "command_retry_payload_mismatch", "outcome_unconfirmed": True}, "Mismatch.", "n3")
        assert "execution_applied" not in rej_oth and rej_oth["outcome_unconfirmed"] is True and rej_oth["ok"] is False
        ctx_l.hooks.run_cli = lambda *_a, **_kw: {"ok": False, "reason": "cli_timeout", "error": "timed out"}
        ctx_l.client.session_runtime = argparse.Namespace(path="C:/owned/session.json")
        r_lu = handlers.handle_launch(ctx_l, {"game_id": "owned-demo"})
        assert r_lu["reason"] == "launch_acceptance_unknown" and 'stop(game="owned-demo")' in r_lu["error"] and "session file" not in r_lu["error"]

        st_ref = {"type": "command_result", "command": "back", "ok": False, "success": False, "reason": "precheck_failed", "execution_applied": False, "error": "Back did not run."}
        r_ba1 = finalize_action_result(run_sequence([{"success": True}, {"success": True}, dict(st_ref)])[0])
        assert r_ba1["closed"] == 2 and r_ba1["action_outcome"] == "applied" and r_ba1["stopped_by"] == "refusal"
        assert finalize_action_result(run_sequence([dict(st_ref)])[0])["action_outcome"] == "refused"
        assert finalize_action_result(run_sequence([{"ok": False, "error": "Closed."}])[0])["action_outcome"] == "failed"
        assert action_not_executed({"ok": False, "success": False, "reason": "queue_expired_before_dispatch"}) and not hasattr(BridgeClient, "set_auto_advance")
        assert F._timeline_boundary_text({"type": "game_resumed", "reason": "load"}) == "[Game loaded: the story above is from before the load and stays in transcript(); what follows is the loaded save.]"
        assert not F.format_state_text({"playback_status": {"auto_advance_requested": False, "mode": None, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": True}, "text": "A line."}, footer_only=True).get("pacing_guidance")
        for werr, errno_v in ((39, 22), (112, 28)):
            err_d = OSError(errno_v, "No space")
            err_d.winerror = werr
            assert storage_error_text(err_d).startswith("disk full: ")
    finally:
        F.set_text_interface(prev_if)


def test_fp_advertised_launch_timeout_survives_dispatch_delay_and_float_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host_spec_helpers import MockClient

    budget = mcp._MCP_TOOL_MUTATION_BUDGET_S
    limit = int(handlers.launch_timeout_limit(budget))
    assert float(limit) == handlers.launch_timeout_limit(budget)
    # 800.1 + 295.0 crosses 1024 (2**10), losing 1 bit of mantissa precision
    # so (start + budget) - start < budget in IEEE-754 float64.
    rounding_start = 800.1
    assert (rounding_start + budget) - rounding_start < budget

    for probe_delay, pre_dispatch_delay in ((0.0, 0.0), (1.0, 0.35)):
        now = [rounding_start]
        deadline = now[0] + budget
        now[0] += pre_dispatch_delay
        monkeypatch.setattr(handlers.time, "monotonic", lambda: now[0])
        ctx = handlers.HandlerContext(MockClient())
        calls: list[Any] = []

        def slow_probe(timeout: float = 1.0, _d: float = probe_delay, _n: list[float] = now) -> bool:
            _n[0] += _d
            return False

        ctx.client.is_up = slow_probe
        ctx.hooks.run_cli = lambda *a, **kw: (calls.append((a, kw)), {"ok": True, "output": "{}"})[1]
        reply = handlers.handle_launch(
            ctx,
            {"game_id": "g", "timeout": limit, "_transport_deadline": deadline},
        )
        assert reply.get("reason") != "launch_timeout_exceeds_transport_window", reply
        assert len(calls) == 1 and ("--timeout", str(float(limit))) == tuple(
            calls[0][0][calls[0][0].index("--timeout") :][:2]
        )


def test_fp_connected_read_timeout_act_state_unavailable_pacing_and_resume_json(
    monkeypatch: pytest.MonkeyPatch,
    simulated_host_time: Any,
) -> None:
    import urllib.error
    from vnflight import client as client_mod
    from vnflight.result_json import friendly_json_result

    prev_if = F._TEXT_INTERFACE[0]
    F.set_text_interface("mcp")
    try:
        def _connected_timeout(req: Any, **_kw: Any) -> Any:
            req._vnflight_connected = True
            raise urllib.error.URLError(TimeoutError("read timed out"))

        cl_rt = BridgeClient("http://127.0.0.1:9")
        cl_rt._mark_down()
        with monkeypatch.context() as mp:
            mp.setattr(client_mod, "bridge_urlopen", _connected_timeout)
            code_rt, fail_rt = cl_rt._request_once("GET", "http://127.0.0.1:9/state", timeout=0.5)
        assert code_rt == 0 and fail_rt["reason"] == "request_timeout" and "request_not_sent" not in fail_rt

        cl_su = BridgeClient("http://127.0.0.1:9")
        cl_su._get = lambda *_a, **_kw: (503, None)
        res_su = cl_su.act_transaction(1)
        assert res_su["reason"] == "state_unavailable" and res_su["execution_applied"] is False

        st_pace = F.format_state_text({"playback_status": {"auto_advance_requested": False, "mode": None, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": True}, "text": "A line."}, footer_only=False)
        assert st_pace["pacing_guidance"] == "Auto-advance is off; call advance() to continue."
        assert "resume_with" not in friendly_json_result("saves", {"ok": False, "reason": "busy", "resume_with": {"command_nonce": "n1"}})
    finally:
        F.set_text_interface(prev_if)


def _fp_invoke_mcp_act(
    monkeypatch: pytest.MonkeyPatch, priv: Path, reply_body: dict[str, Any]
) -> Any:
    from credential_helpers import scripted_credential
    import mcp.server as mcp_server_mod
    import mcp.server.stdio as mcp_stdio_mod

    captured: dict[str, Any] = {}

    def _opened(*, bridge_url: str | None = None, **_kw: Any) -> Any:
        url = bridge_url or "http://127.0.0.1:8385"
        cred = scripted_credential(url, 1)
        rt = NS(
            path=priv / "agent-session.json",
            binding=cred.binding,
            document={"active_reservation": "fx", "reservations": {"fx": {"slot_id": 1, "game_id": "fx", "status": "claimed"}}},
            credentials=NS(launcher=None),
        )

        def _client(role: str = "slot", selector: Any = None) -> Any:
            cl = mcp.BridgeClient(url, slot="1", credential=cred)
            cl.credential = cred
            cl.session_runtime = rt
            cl._get = lambda *_a, **_k: (200, {"see_visuals": False})
            cl.attach_to_running_slot = lambda **_k: True
            return cl

        rt.client = _client
        return rt

    class _Srv:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def list_tools(self) -> Any:
            return lambda fn: fn

        def call_tool(self) -> Any:
            def _reg(fn: Any) -> Any:
                captured["call"] = fn
                return fn

            return _reg

        def create_initialization_options(self) -> dict[str, Any]:
            return {}

        async def run(self, *_a: Any) -> None:
            await captured["call"]("set_format", {"format": "debug"})
            captured["res"] = await captured["call"]("act", {"target": "Owned"})

    class _Stdio:
        async def __aenter__(self) -> tuple[Any, Any]:
            return None, None

        async def __aexit__(self, *_a: Any) -> bool:
            return False

    def _fake_handle_tool(_ctx: Any, _name: str, _args: dict[str, Any], *, admission_check: Any = None) -> dict[str, Any]:
        if admission_check is not None:
            ref = admission_check()
            if ref is not None:
                return ref
        return copy.deepcopy(reply_body)

    with monkeypatch.context() as mp:
        mp.setattr(mcp, "open_session", _opened)
        mp.setattr(mcp, "handle_tool", _fake_handle_tool)
        mp.setattr(mcp_server_mod, "Server", _Srv)
        mp.setattr(mcp_stdio_mod, "stdio_server", _Stdio)
        mcp.run_server(bridge_url="http://127.0.0.1:8385", capabilities="play")
    return captured["res"]


def test_fp_mcp_followup_observation_failure_preserves_acknowledged_action_and_unproven_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    priv = tmp_path / "mcp_priv"
    priv.mkdir(mode=0o700)
    if os.name != "nt":
        os.chmod(priv, 0o700)

    for tx_state in ("applied", "accepted"):
        for fail_wait in (
            {"ok": False, "_state_unavailable": True, "error": "Bridge state could not be read."},
            {"ok": False, "_state_unavailable": True, "reason": "reservation_pending", "http_status": 409},
        ):
            env = _fp_invoke_mcp_act(
                monkeypatch,
                priv,
                {
                    "ok": True,
                    "success": True,
                    "action_nonce": "owned-action",
                    "transaction": {"action_nonce": "owned-action", "transaction_state": tx_state},
                    "wait": fail_wait,
                },
            )
            parsed = json.loads(env.content[0].text)
            assert env.isError is False and parsed["action_nonce"] == "owned-action"
            assert parsed["action_outcome"] == ("pending" if tx_state == "accepted" else "applied")
            assert parsed["wait"]["ok"] is False

    for unprov in (
        {"wait": {"_state_unavailable": True, "error": "No action evidence."}},
        {"transaction": {"transaction_state": "applied"}, "_state_unavailable": True},
        {"transaction": {"transaction_state": "accepted"}, "_tool_error": True},
        {"outcome_unconfirmed": True, "wait": {"_state_unavailable": True}},
        {"transaction": {"transaction_state": "read_unavailable", "http_status": 503}},
    ):
        env_err = _fp_invoke_mcp_act(monkeypatch, priv, unprov)
        assert env_err.isError is True
        pub_err = json.loads(env_err.content[0].text)
        for k, val in unprov.items():
            if not k.startswith("_"):
                exp_v = {ik: iv for ik, iv in val.items() if not ik.startswith("_")} if isinstance(val, dict) else val
                assert pub_err[k] == exp_v


def _fp_run_in_memory_read(
    raw_st: dict[str, Any], reader: str = "state", verbose: bool = False, fmt: str | None = None
) -> dict[str, Any]:
    st_cp = copy.deepcopy(raw_st)
    cl = BridgeClient("http://127.0.0.1:9")
    cl._get = lambda path, *_a, **_k: (  # type: ignore[method-assign]
        200,
        {"screen": copy.deepcopy(st_cp.get("screen") or {})} if path == "/screen" else copy.deepcopy(st_cp),
    )
    cl._post = lambda *_a, **_k: (200, {"ok": True})  # type: ignore[method-assign]
    cl.state = lambda **_k: copy.deepcopy(st_cp)  # type: ignore[method-assign]
    cl.pending = lambda **_k: copy.deepcopy(st_cp.get("pending_request"))  # type: ignore[method-assign]
    cl.game_state = lambda **_k: copy.deepcopy(st_cp.get("game_state"))  # type: ignore[method-assign]
    cl.screen = lambda **_k: copy.deepcopy(st_cp.get("screen") or {})  # type: ignore[method-assign]
    cl.wait = lambda **_k: NS(  # type: ignore[method-assign]
        timed_out=False,
        pending=copy.deepcopy(st_cp.get("pending_request")),
        events=[],
        state=copy.deepcopy(st_cp),
        error=None,
        ended_by="pending",
        transaction=None,
    )
    cl.poll = lambda **_k: []  # type: ignore[method-assign]
    args: dict[str, Any] = {"timeout": 0, "verbose": verbose} if reader == "wait" else {"brief": not verbose}
    if fmt:
        args["format"] = fmt
    fn = handlers.handle_wait if reader == "wait" else handlers.handle_state
    return fn(handlers.HandlerContext(cl), args)


def test_fp_unavailable_choice_dedup_annotations_and_menu_button_numbering() -> None:
    from vnflight.result_json import friendly_json_result, recorded_ended_by, recorded_game_status, recorded_status_line

    _run_read = _fp_run_in_memory_read

    bare = "I'm too weak to push such a huge gate. (Required vitality: 3)"
    hint = bare + " (disabled)"
    choices = [{"label": "I return to the tunnel.", "id": "1"}, {"label": "I go back to Sodal.", "id": "2"}]
    full_items = [
        {"label": "It's made of sheets held by thick bars.", "is_caption": True, "is_disabled": False},
        {"label": choices[0]["label"], "is_disabled": False, "is_caption": False},
        {"label": choices[1]["label"], "is_disabled": False, "is_caption": False},
        {"label": hint, "is_disabled": True, "is_caption": False},
    ]
    itrs = [
        {"source": "choice", "type": "choice", "id": "1", "index": 1, "display_label": choices[0]["label"], "screen": "", "disabled": False, "caption": False},
        {"source": "choice", "type": "choice", "id": "2", "index": 2, "display_label": choices[1]["label"], "screen": "", "disabled": False, "caption": False},
        {"source": "choice", "type": "choice", "id": hint, "index": None, "display_label": hint, "screen": "", "disabled": True, "caption": False},
        {"category": "choices", "index": None, "type": "info", "screen": "nvl", "disabled": True, "action_names": ["none"], "display_label": bare, "source": "button", "caption": False, "id": "nvl:" + bare},
        {"source": "button", "type": "nav", "category": "navigation", "id": "hud:char", "index": 3, "display_label": "Character", "screen": "hud", "action_names": ["ShowMenu"]},
    ]
    btns = [
        {"category": "choices", "index": None, "_category": "choices", "is_disabled": True, "actions": ["none"], "id": "nvl:" + bare, "label": bare, "screen": "nvl"},
        {"id": "hud:char", "label": "Character", "index": 3, "screen": "hud", "actions": ["ShowMenu"], "_category": "navigation", "category": "navigation"},
    ]
    raw_gate = {
        "status": "waiting_for_input",
        "pending_request": {"type": "choice_request", "id": "menu", "choices": choices, "full_items": full_items},
        "game_state": {"choices": choices, "full_items": full_items, "interactions": itrs, "screen_buttons": btns},
        "screen": {},
    }
    for rdr, vb in (("state", False), ("state", True), ("wait", False)):
        txt = handlers.render_tool_result_text(_run_read(raw_gate, rdr, vb))
        assert txt.count("--- CHOICE REQUIRED ---") == 1 and txt.count(bare) == 1 and "Unavailable:" in txt
        assert "1: I return to the tunnel." in txt and "2: I go back to Sodal." in txt
    for rdr in ("state", "wait"):
        ren = _run_read(raw_gate, rdr, fmt="json")
        fr = friendly_json_result(rdr, handlers.strip_internal_result_fields(ren), ended_by=recorded_ended_by(ren), status_line=recorded_status_line(ren), game_status=recorded_game_status(ren))
        assert bare not in json.dumps(fr.get("pending", {}).get("actions", [])) and bare not in json.dumps(fr.get("buttons", {}))
        assert any(c.get("disabled") for c in fr["pending"]["choices"])

    raw_other = copy.deepcopy(raw_gate)
    other_lbl = "A rusty lever. (Required strength: 4)"
    for row in raw_other["game_state"]["interactions"]:
        if row.get("screen") == "nvl":
            row["display_label"], row["id"] = other_lbl, "nvl:" + other_lbl
    assert other_lbl in handlers.render_tool_result_text(_run_read(raw_other))
    assert "  - Locked door  (needs key) \u2014 A heavy oak door" in F.format_pending_text(
        {"type": "choice", "choices": [{"label": "Open the hatch", "index": 1}, {"label": "Locked door", "disabled": True, "annotation": "needs key", "description": "A heavy oak door"}]}
    )
    assert "  - Locked door  (needs key)" in F.format_event(
        {"type": "choice_request", "choices": ["Open the hatch"], "full_items": [{"label": "Open the hatch"}, {"label": "Locked door", "is_disabled": True, "annotation": "needs key"}]}, colour=False
    )

    hud_itrs = [
        {"source": "choice", "type": "choice", "id": "choice:1", "index": 1, "display_label": "Go left"},
        {"source": "choice", "type": "choice", "id": "choice:2", "index": 2, "display_label": "Go right"},
        {"source": "button", "type": "other", "id": "hud:journal", "index": 3, "display_label": "Journal", "screen": "hud", "action_names": ["Return"]},
        {"source": "button", "type": "choice", "id": "hud:bag", "index": 4, "display_label": "Bag", "screen": "hud", "action_names": ["Return"]},
        {"source": "button", "type": "other", "category": "other", "id": "hud:inv", "index": 5, "display_label": "Inventory", "screen": "hud", "action_names": ["Function"]},
    ]
    hud_btns = [{"id": i["id"], "label": i["display_label"], "index": i["index"], "screen": "hud", "actions": i["action_names"], **({"category": i["category"], "_category": i["category"]} if i.get("category") else {})} for i in hud_itrs[2:]]
    raw_hud = {"status": "waiting_for_input", "pending_request": {"type": "choice_request", "id": "menu", "choices": ["Go left", "Go right"]}, "game_state": {"choices": ["Go left", "Go right"], "interactions": hud_itrs, "screen_buttons": hud_btns}, "screen": {}}
    exp_nums = [("1", "Go left"), ("2", "Go right"), ("3", "Journal"), ("4", "Bag"), ("5", "Inventory")]
    assert re.findall(r"^\s*(\d+): (.+)$", handlers.render_tool_result_text(_run_read(raw_hud)), re.M) == exp_nums
    ev_hud = dict(raw_hud["pending_request"], type="choice_request", interactions=hud_itrs)
    for sb in (hud_btns, [{"label": b["label"], "actions": b["actions"], "action_strs": [], "screen": b["screen"]} for b in hud_btns], None):
        if sb is None:
            ev_hud.pop("screen_buttons", None)
        else:
            ev_hud["screen_buttons"] = sb
        assert re.findall(r"^\s*(\d+): (.+)$", F.format_event(ev_hud, colour=False, verbose=False), re.M) == exp_nums


def test_fp_modal_panel_story_echo_button_summaries_and_poll_dedup() -> None:
    from vnflight import handlers
    from vnflight.result_json import friendly_json_result, recorded_ended_by, recorded_game_status, recorded_status_line

    def _wrender(evs: list[dict[str, Any]], pend: dict[str, Any] | None = None, extra: dict[str, Any] | None = None) -> str:
        dt = F.build_wait_data(evs, pend)
        dt.update(extra or {})
        out = F.format_wait_text(dt)
        out["_data"] = dt
        return handlers.render_tool_result_text(out)

    shop_menu = {"type": "choice_request", "id": "m", "choices": ["Buy", "Leave"]}
    rows = ["STOCK", "A bundle of dry wood.", "A coil of hemp rope."]
    for owners in (["shop"] * 3, None):
        ext = {"_screen_texts": list(rows), **({"_screen_text_owners": owners} if owners else {})}
        assert "\n".join(rows) in _wrender(
            [{"type": "narration", "text": "The shelves are almost empty.", "_seq": 1}, {"type": "narration", "text": "A bundle of dry wood.", "_seq": 2}],
            shop_menu,
            ext,
        )
    echo_txt = _wrender([{"type": "narration", "text": "Door opens.", "_seq": 1}], extra={"_screen_texts": ["Door opens.", "Journal heading"], "_screen_text_owners": ["popup", "journal"]})
    assert echo_txt.count("Door opens.") == 1 and "Journal heading" in echo_txt
    st_mod = F.build_state_data({"status": "waiting_for_input", "pending_request": None, "game_state": {"modal_screens": ["shop"], "awaited_screens": ["shop"], "modal_texts_by_screen": {"shop": ["STOCK", "A bundle of dry wood."]}}})
    assert st_mod["_screen_texts"] == ["STOCK", "A bundle of dry wood."] and st_mod["_screen_text_owners"] == ["shop", "shop"]

    assert _wrender([{"type": "narration", "text": "The trader spreads the goods.", "_seq": 1}, {"type": "screen_text", "texts": ["A bundle of dry wood.", "A coil of hemp rope.", "A bundle of dry wood."], "screens": ["shop"], "_seq": 2}], shop_menu).count("A bundle of dry wood.") == 2
    ln_echo = "The door at the end of the hall creaks open."
    assert _wrender([{"type": "narration", "text": ln_echo, "_seq": 1}, {"type": "narration", "text": "You hold your breath.", "_seq": 2}, {"type": "narration", "text": ln_echo, "_seq": 3}], shop_menu).count(ln_echo) == 1

    s_btns = [
        {"id": "shop:sword", "label": "Buy", "description": "Sword 10g", "index": 1, "screen": "shop", "actions": ["Function"], "category": "shop", "_category": "shop"},
        {"id": "shop:shield", "label": "Buy", "description": "Shield 20g", "index": 2, "screen": "shop", "actions": ["Function"], "category": "shop", "_category": "shop"},
        {"id": "shop:gold", "label": "Gold: 50", "screen": "shop", "actions": ["NullAction"], "is_disabled": True, "category": "info", "_category": "info"},
    ]
    s_itrs = [{"source": "button", "type": "other", "id": b["id"], "index": b.get("index"), "display_label": b["label"], "description": b.get("description"), "screen": "shop", "action_names": b["actions"], "category": b["category"], "disabled": bool(b.get("is_disabled"))} for b in s_btns]
    s_raw = {"status": "waiting_for_input", "pending_request": None, "game_state": {"interactions": s_itrs, "screen_buttons": s_btns}, "screen": {}}
    st_ren = F.format_state_text(F.build_state_data(s_raw), fmt="json")
    wt_dt = F.build_wait_data([], None)
    handlers._merge_decision_data(wt_dt, F.build_state_data(s_raw))
    wt_ren = F.format_wait_text(wt_dt, fmt="json")
    st_fr = friendly_json_result("state", handlers.strip_internal_result_fields(st_ren), ended_by=recorded_ended_by(st_ren), status_line=recorded_status_line(st_ren), game_status=recorded_game_status(st_ren))
    wt_fr = friendly_json_result("wait", handlers.strip_internal_result_fields(wt_ren), ended_by=recorded_ended_by(wt_ren), status_line=recorded_status_line(wt_ren), game_status=recorded_game_status(wt_ren))
    assert st_fr.get("buttons") == wt_fr.get("buttons") and st_fr["buttons"]["shop"] == ["Buy \u2014 Sword 10g", "Buy \u2014 Shield 20g"]
    assert all("(disabled)" not in r for r in st_fr["buttons"].get("info", []))

    assert all(r.get("label") != "__aborted__" for r in (F.build_wait_data([{"type": "request_resolved", "value": "__aborted__", "by": "agent", "_seq": 1}]).get("status") or {}).get("resolved", []))
    inv_txt = F.format_pending_text(F._build_pending({"type": "choice_request", "id": "m", "choices": ["\u200b\u200d", "Go"]}))
    assert "1: [unlabelled choice]" in inv_txt and "2: Go" in inv_txt
    typed_in = F._build_pending({"type": "input_request", "id": "i", "prompt": "Name?", "default": "", "value": "Typed"})
    assert typed_in["default"] == "" and "default" not in F.format_pending_text(typed_in)
    assert "(default: 0)" in F.format_pending_text(F._build_pending({"type": "input_request", "id": "i", "prompt": "How many?", "default": 0}))

    poll_txt = F.format_events([{"type": "notification", "text": "+1 Gold"}, {"type": "notification", "text": "+1 Gold"}, {"type": "user_choice", "label": "Again"}, {"type": "user_choice", "label": "Again"}], colour=False, verbose=False)
    assert poll_txt.count("+1 Gold") == 2 and poll_txt.count("Again") == 2
    dup_rows = [{"type": "stats_update", "stats": {"gold": 5}}, {"type": "stats_update", "stats": {"gold": 5}}, {"type": "screen_text", "texts": ["Drip."]}, {"type": "screen_text", "texts": ["Drip."]}]
    col_txt = F.format_events(dup_rows, colour=False, verbose=False)
    for single_ln in (F.format_event(r, colour=False, verbose=False) for r in dup_rows[::2]):
        if single_ln:
            assert col_txt.count(single_ln) == 1

    fi_w = [{"label": "Leave", "is_disabled": False, "is_caption": False}, {"label": "Rest here (disabled)", "is_disabled": True, "is_caption": False}]
    for out_w in (
        handlers.render_tool_result_text(F.format_state_text(F.build_state_data({"status": "waiting_for_input", "pending_request": {"type": "choice_request", "id": "m", "choices": [{"label": "Leave", "id": "1"}], "full_items": fi_w}, "game_state": {"choices": [{"label": "Leave", "id": "1"}], "full_items": fi_w, "interactions": [], "screen_buttons": []}}))),
        F.format_event({"type": "choice_request", "choices": ["Leave"], "full_items": fi_w}, colour=False),
    ):
        assert "Unavailable:" in out_w and "- Rest here (disabled)" in out_w and "(disabled) (disabled)" not in out_w


def test_fp_empty_request_row_isolation_and_typed_input_whitespace_escaping() -> None:
    def _empty_req_raw(state_seq: int, owner: str | None = None) -> dict[str, Any]:
        old = {"id": "c1", "label": "Owned taken option", "display_label": "Owned taken option", "source": "choice", "type": "choice", "index": 1}
        return {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": "req-new",
                "_seq": 20,
                "choices": [],
                "full_items": [{"label": "Owned prompt.", "is_caption": True, "is_disabled": False}],
                "interactions": [],
            },
            "game_state": {
                "_seq": state_seq,
                "choices": ["Owned taken option"],
                "full_items": [{"label": "Owned taken option", "is_caption": False, "is_disabled": False}],
                "interactions": [old],
                "screen_buttons": [],
                "choice_request_id": owner,
            },
        }

    for own in (None, "req-old"):
        dt = F.build_state_data(_empty_req_raw(10, own))
        rows = dt["pending"]["choices"]
        assert [r["label"] for r in rows] == ["Owned prompt."] and rows[0].get("caption")
        for fmt in ("text", "json"):
            ren = F.format_state_text(dt, fmt=fmt)
            pub = {k: v for k, v in ren.items() if not k.startswith("_")}
            assert "Owned taken option" not in str(pub) and "CHOICE REQUIRED" not in str(ren)
    assert [r["label"] for r in F.build_state_data(_empty_req_raw(30))["pending"]["choices"]] == ["Owned taken option"]

    assert F.format_event({"type": "input_resolved", "value": "A  B\nC\tD", "resolved_by": "external", "success": True}, colour=False, verbose=False) == '[you entered] "A  B\\nC\\tD"'
    clean_ln = F.format_event({"type": "input_resolved", "value": "A\x1b[31m B\x9b2J\r\nC", "resolved_by": "external", "success": True}, colour=False, verbose=False)
    assert "\x1b" not in clean_ln and "\x9b" not in clean_ln and "\n" not in clean_ln and clean_ln == '[you entered] "A B\\nC"'
    assert F.format_event({"type": "input_resolved", "value": "secret", "resolved_by": "external", "success": True, "masked": True}, colour=False, verbose=False) == "[you entered a hidden value]"

def _fp_stub_mcp_open_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from credential_helpers import scripted_credential
    from vnflight import mcp

    def _opened(*, bridge_url: str | None = None, **_kw: Any) -> Any:
        url = bridge_url or "http://127.0.0.1:8385"
        rt = NS(
            path=tmp_path / "agent-session.json",
            binding=scripted_credential(url).binding,
            document={"active_reservation": "fixture", "reservations": {"fixture": {"slot_id": 1, "game_id": "fixture", "status": "claimed"}}},
            credentials=NS(launcher=None),
        )

        def _cl(role: str = "slot", selector: Any = None) -> Any:
            sel = str(selector or "1")
            cred = scripted_credential(url, int(sel))
            res = mcp.BridgeClient(url, slot=sel, credential=cred)
            res._get = lambda *_a, **_k: (200, {})  # type: ignore[method-assign]
            res._post = lambda *_a, **_k: (200, {"ok": True})  # type: ignore[method-assign]
            res.credential = cred
            res.session_runtime = rt
            return res

        rt.client = _cl
        return rt

    monkeypatch.setattr(mcp, "open_session", _opened)


def test_fp_covered_stub_mcp_open_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from host_spec_helpers import _capture_tool_arguments
    from vnflight import handlers, mcp

    _fp_stub_mcp_open_session(monkeypatch, tmp_path)

    for ov in (False, True):
        btns = [{"label": n, "screen": "navigation", "actions": ["Return"], "id": "nav:" + n} for n in ("Return", "Save", "Load")]
        raw_cov = {
            "status": "running",
            "context": {"context": "game_menu", "current_screen": "save"},
            "pending_request": {"type": "input_request", "id": "input-one", "prompt": "Your name?"},
            "game_state": {
                "screen_buttons": btns,
                "context": "game_menu",
                "interactions": [dict(b, display_label=b["label"], type="button", source="button") for b in btns],
            },
            "screen": {"buttons": btns, "context": "game_menu", "modal_screens": ["save"] if ov else []},
        }
        dt_cov = F.build_state_data(raw_cov)
        assert dt_cov["pending"]["covered"]
        st_txt = F.format_state_text(dt_cov)
        wt_txt = F.format_wait_text({k: dt_cov[k] for k in ("pending", "buttons", "_overlay_active", "_button_categories") if k in dt_cov})
        vb_txt = F.format_state_text(dt_cov, verbose=True)
        for res_c in (st_txt, wt_txt, vb_txt):
            assert [(r["number"], r["label"]) for r in res_c["controls"]] == [(1, "Return"), (2, "Save"), (3, "Load")]
            assert "Return" in res_c["buttons"] and "visible controls or the CLI `back` command" in res_c["pending"]

    schema_tools = sorted(
        {t["name"] for t in mcp._TOOLS + mcp._DEBUG_TOOLS if "format" in t["parameters"].get("properties", {}) and t["name"] != "set_format"}
        | {"act", "input_text", "back", "back_all", "advance", "rewind", "replay", "load", "auto_skip"}
    )
    for tname in schema_tools:
        seen_fmt: list[tuple[str, str, Any]] = []
        _capture_tool_arguments(
            monkeypatch,
            mcp,
            tname,
            {},
            capabilities="all",
            before_calls=[("set_format", {"format": "json"})],
            on_dispatch=lambda c, nm, a, _s=seen_fmt: (_s.append((nm, c.output_format, a.get("format"))), {"ok": True})[1],
        )
        assert seen_fmt == [(tname, "json", "json")]


def test_fp_covered_read_menu_pending_request() -> None:
    import copy
    from host_spec_helpers import MockClient, MockWaitResult
    from host_spec_helpers import numbered_menu_state as menu_state, read_numbered_menu as read_menu
    from vnflight import handlers, mcp
    from vnflight.presentation_lane import _flush_public_presentation_rows

    for ovr in (None, "text"):
        ctx_m, _ = read_menu(menu_state(), False, "state")
        ctx_m.output_format = "json"
        cl_m = ctx_m.client
        nxt = copy.deepcopy(menu_state())
        nxt["pending_request"] = {"type": "choice_request", "id": "next", "choices": ["Open door", "Wait"]}
        nxt["game_state"]["choices"] = ["Open door", "Wait"]
        for row, lbl in zip(nxt["game_state"]["interactions"], ["Open door", "Wait"]):
            row["display_label"] = lbl
        cl_m._act_result = {"ok": True, "success": True, "resolved_as": "choice", "label": "Go left"}
        orig_act = cl_m.act

        def _act_fn(tgt: Any, _nonce: Any = None, _cl: Any = cl_m, _o: Any = orig_act, _nx: Any = nxt) -> Any:
            r = _o(tgt, _nonce)
            _cl._state, _cl._pending, _cl._game_state = _nx, _nx["pending_request"], _nx["game_state"]
            _cl._wait_result = MockWaitResult(pending=_cl._pending, events=[{"type": "dialogue", "who": "Ada", "what": "The door creaks."}])
            return r

        cl_m.act = _act_fn
        prms: dict[str, Any] = {"target": "1", "result_timeout": 3, **({"format": ovr} if ovr else {})}
        out_m = handlers.handle_tool(ctx_m, "act", prms)
        if ovr is None:
            assert [r["label"] for r in out_m["controls"]] == ["Open door", "Wait", "Sword", "Talk to Ada"]
        else:
            assert isinstance(out_m.get("pending"), str)

    for p_fl in ({}, {"format": "json"}):
        ctx_fl = handlers.HandlerContext(MockClient(), output_format="json")
        ctx_fl.overlay.pending_deliveries = [{"id": "row-9", "text": "Reactor: CRITICAL", "occurrence_ids": ["row-9"], "_bridge_seq": 40}]
        res_fl = {"screen_text": ["PRIOR ROW"]}
        _flush_public_presentation_rows(ctx_fl, res_fl, p_fl)
        assert res_fl["screen_text"] == ["PRIOR ROW", "Reactor: CRITICAL"]


def test_fp_session_format_static_guard_transcript_failures_and_connect_session_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import ast as py_ast
    from host_spec_helpers import _capture_tool_arguments
    from vnflight import cli, handlers, mcp
    from vnflight.presentation_lane import _presentation_call_busy_result

    _fp_stub_mcp_open_session(monkeypatch, tmp_path)

    offenders: list[str] = []
    for pth in (Path(__file__).resolve().parents[1] / "src").rglob("*.py"):
        for node in py_ast.walk(py_ast.parse(pth.read_text(encoding="utf-8"))):
            if (
                isinstance(node, py_ast.Call)
                and isinstance(node.func, py_ast.Attribute)
                and node.func.attr == "get"
                and len(node.args) == 2
                and all(isinstance(arg, py_ast.Constant) for arg in node.args)
                and [arg.value for arg in node.args] == ["format", "text"]
            ):
                offenders.append(f"{pth.name}:{node.lineno}")
    assert offenders == []

    for code in (0, 403, 410, 500):
        for prm in ({}, {"before": "still-valid"}):
            cl_tr = BridgeClient("http://127.0.0.1:9")
            cl_tr._get = lambda *_a, _c=code, **_k: (_c, {})  # type: ignore[method-assign]
            cl_tr._post = lambda *_a, _c=code, **_k: (_c, {})  # type: ignore[method-assign]
            res_tr = handlers.handle_transcript(handlers.HandlerContext(cl_tr), prm)
            assert res_tr["error"] == "transcript_unavailable" and res_tr["http_status"] == code and "same cursor" in res_tr["message"]

    unb = mcp.unbound_game_error("wait", None, {"state", "wait"})
    assert unb["error"] in mcp._mcp_result_text("wait", {}, unb, "text")
    ctx_b = handlers.HandlerContext(NS(), available_tools=frozenset({"wait", "state"}))
    ctx_b._presentation_call_started_at = ctx_b._presentation_call_watchdog_at = handlers.time.monotonic()
    err_b = _presentation_call_busy_result(ctx_b)["error"]
    assert "Ask the operator" in err_b and "call stop" not in err_b

    conn_res = _capture_tool_arguments(
        monkeypatch, mcp, "bridge_connect", {"url": "http://127.0.0.1:10"},
        capabilities="all", before_calls=[("set_format", {"format": "json"})],
    )
    assert conn_res.isError is True and json.loads(conn_res.content[0].text)["reason"] == "session_file_required"

    out_cli: list[Any] = []
    cl_hist = NS(transcript=lambda **_k: None, transcript_error={"error": "transcript_unavailable", "http_status": 500})
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: cl_hist)
        mp.setattr(cli, "_emit_cli_result", lambda _args, res: out_cli.append(res) or 1)
        assert cli.cmd_history(NS(json=True), None) == 1 and out_cli == [cl_hist.transcript_error]
    assert F._get_latest_screen_buttons(NS(get_transcript=lambda **_k: None)) is None


def test_fp_progress_snapshot_pipeline_push_say() -> None:
    from screen_snapshot_helpers import snapshot_pipeline
    from vnflight.bridge import GameState

    pipe = snapshot_pipeline()
    try:
        pipe.p.bridge.push_event({"type": "context", "context": "in_game"})
        pipe.say("Owned story begins.")
        vals: list[Any] = [[{"name": "Sword"}], {"health": 20}]
        pipe.ns["_vnf_capture_inventory_stats"] = lambda: tuple(vals)
        pipe.scrape("owned", "Baseline")
        base = F.build_state_data(pipe.reader.state())
        assert base["inventory"] == ["Sword"] and base["stats"] == {"health": 20}
        pipe.p.bridge.push_event({"type": "stats_update", "stats": {"health": 20}})
        vals[:] = [None, None]
        pipe.scrape("owned", "Observation failed")
        fld = F.build_state_data(pipe.reader.state())
        assert fld["inventory"] == ["Sword"] and fld["stats"] == {"health": 20}
        vals[:] = [[], {}]
        pipe.scrape("owned", "Valid empty sample")
        emp = F.build_state_data(pipe.reader.state())
        assert not emp.get("inventory") and not emp.get("stats")
    finally:
        pipe.p.bridge._durability.close()

    for bnd in ("rollback", "game_started", "reset"):
        gm = GameState()
        try:
            gm.push_event({"type": "narration", "text": "Old story"})
            gm.push_event({"type": "game_state", "inventory": [{"name": "Old sword"}], "stats": {"health": 99}})
            gm.push_event({"type": "stats_update", "stats": {"health": 99}})
            if bnd == "reset":
                gm.reset()
            elif bnd == "rollback":
                gm.push_event({"type": "game_resumed", "reason": "rollback"})
            else:
                gm.push_event({"type": "game_started"})
            gm.push_event({"type": "context", "context": "in_game"})
            gm.push_event({"type": "narration", "text": "New story"})
            gm.push_event({"type": "game_state", "interactions": []})
            r0 = F.build_state_data(gm.get_state())
            assert not r0.get("inventory") and not r0.get("stats")
            gm.push_event({"type": "game_state", "stats": {"health": 10}})
            r1 = F.build_state_data(gm.get_state())
            assert r1["stats"] == {"health": 10} and not r1.get("inventory")
        finally:
            gm._durability.close()


def test_fp_progress_gamestate_push_build_data() -> None:
    from vnflight.bridge import GameState

    for src in ("request", "periodic"):
        gm_s = GameState()
        try:
            gm_s.push_event({"type": "narration", "text": "Current story"})
            smp = {"stats": {"health": 20}, "inventory": [{"name": "Sword"}]}
            if src == "request":
                gm_s.set_pending_request(dict(smp, type="choice_request", id="menu", choices=["Continue"]))
            else:
                gm_s.push_event({"type": "stats_update", "stats": smp["stats"]})
                gm_s.push_event({"type": "inventory_update", "inventory": smp["inventory"]})
            gm_s.push_event({"type": "game_state", "interactions": []})
            rs = F.build_state_data(gm_s.get_state())
            assert rs["stats"] == smp["stats"] and rs["inventory"] == ["Sword"]
        finally:
            gm_s._durability.close()

    gm_e = GameState()
    try:
        gm_e.push_event({"type": "narration", "text": "First run"})
        gm_e.push_event({"type": "game_state", "stats": {"health": 99}})
        gm_e.push_event({"type": "game_started"})
        gm_e.push_event({"type": "context", "context": "in_game"})
        gm_e.push_event({"type": "narration", "text": "Second run"})
        gm_e.push_event({"type": "game_state", "interactions": []})
        gm_e.push_event({"type": "progress_change", "game_terminal": True})
        st_e = gm_e.get_state()["game_state"]
        assert st_e.get("stats") is None and not st_e.get("progress_frozen")
        gm_e.push_event({"type": "game_started"})
        gm_e.push_event({"type": "screen_content", "screens": ["main_menu"], "main_menu": True})
        gm_e.push_event({"type": "game_state", "interactions": []})
        st_e2 = gm_e.get_state()["game_state"]
        assert st_e2.get("stats") is None and not st_e2.get("progress_frozen")
    finally:
        gm_e._durability.close()
