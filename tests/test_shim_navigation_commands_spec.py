"""Canonical pure-shim specification for preference ledger claims, back/quit/rewind/skip commands, poller timers, and render-pending settlement."""
from __future__ import annotations

import json
from pathlib import Path
import re
import textwrap
import threading
from types import SimpleNamespace as NS

import pytest

from screen_snapshot_helpers import snapshot_pipeline
from shim_spec_helpers import (
    NativeScreen,
    TIMED_ENGINES,
    TIMER_RECORDS,
    WAIT_SDK,
    _executor,
    dismiss_environment,
    modal_engine,
    native_screen_roots,
    preference_session,
    sdk_load,
    timer_class,
    timer_route,
    wait_model,
)
from shim_spec_helpers import SHIM, exec_shim_nodes, function_node, load_shim_functions, parse_shim_python, shim_nodes

PAUSE_ENGINES = json.loads((Path(__file__).parent / "fixtures/engine_pause_event.json").read_text(encoding="utf-8"))


def test_snc_preference_ledger_player_edits_survive_temporary_features_and_restarts() -> None:
    for refresh_first in (False, True):
        for kill in (False, True):
            ns, prefs, persistent = preference_session()
            ns["_vnf_pref_claim"]("text_speed", "text_cps", 45, 10)
            prefs.text_cps = 60
            if refresh_first:
                ns["_vnf_pref_claim"]("text_speed", "text_cps", 45, 10)
                assert prefs.text_cps == 60
            ns["_vnf_enable_fast_forward"]()
            assert prefs.text_cps == 0
            if kill:
                ns, _, _ = preference_session(prefs, persistent)
                ns["_vnf_reconcile_stashed_prefs"]()
            else:
                ns["_vnf_disable_fast_forward"]()
                assert prefs.text_cps == 60
                ns["_vnf_pref_restore_all"]()
            assert prefs.text_cps == 60 and not persistent._vnf_stashed_prefs

    for refresh in (False, True):
        for finish in ("release", "disable", "quit", "kill"):
            upd_e: list[Any] = []
            ns_e, prefs_e, pers_e = preference_session()
            ns_e["renpy"].persistent = NS(update=upd_e.append)
            ns_e["_vnf_set_config_key"]("allow_user_override", False)
            ns_e["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
            prefs_e.text_cps = 60
            if refresh:
                ns_e["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
                assert prefs_e.text_cps == 0
            if finish == "release":
                ns_e["_vnf_pref_release"]("turbo")
                ns_e["_vnf_pref_restore_all"]()
            elif finish == "disable":
                ns_e["_vnf_set_config_key"]("enabled", False, remote=False)
            elif finish == "quit":
                ns_e["_vnf_pref_shutdown"]()
                assert upd_e == [True]
            else:
                ns_e, _, _ = preference_session(prefs_e, pers_e)
                ns_e["_vnf_reconcile_stashed_prefs"]()
            assert prefs_e.text_cps == 30 and not pers_e._vnf_stashed_prefs

            ns_o, prefs_o, pers_o = preference_session()
            ns_o["renpy"].persistent = NS(update=lambda *_a: None)
            ns_o["_vnf_pref_claim"]("text_speed", "text_cps", 45, 10)
            ns_o["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
            prefs_o.text_cps = 60
            if refresh:
                ns_o["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
                assert prefs_o.text_cps == 60
            if finish == "release":
                ns_o["_vnf_pref_release"]("turbo")
                assert prefs_o.text_cps == 60
                ns_o["_vnf_pref_claim"]("text_speed", "text_cps", 45, 10)
                assert prefs_o.text_cps == 60
                ns_o["_vnf_pref_release"]("text_speed")
            elif finish == "disable":
                ns_o["_vnf_set_config_key"]("enabled", False, remote=False)
            elif finish == "quit":
                ns_o["_vnf_pref_shutdown"]()
            rst_o, _, _ = preference_session(prefs_o, pers_o)
            rst_o["_vnf_reconcile_stashed_prefs"]()
            assert prefs_o.text_cps == 60 and not pers_o._vnf_stashed_prefs and not pers_o._vnf_applied_prefs


def test_snc_preference_session_vnf_config() -> None:
    ns1, pr1, _ = preference_session()
    ns1["_vnf_set_config_key"]("allow_user_override", False)
    ns1["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
    pr1.text_cps = 60
    ns1["_vnf_set_config_key"]("allow_user_override", True)
    assert pr1.text_cps == 0
    ns1["_vnf_pref_restore_all"]()
    assert pr1.text_cps == 30

    ns2, pr2, _ = preference_session()
    ns2["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
    pr2.text_cps = 60
    ns2["_vnf_set_config_key"]("allow_user_override", False)
    assert pr2.text_cps == 0
    pr2.text_cps = 75
    ns2["_vnf_pref_restore_all"]()
    assert pr2.text_cps == 60

    for restart in (False, True):
        ns3, pr3, ps3 = preference_session()
        ns3["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
        pr3.text_cps = 60
        ns3["_vnf_pref_claim"]("turbo", "text_cps", 0, 40)
        pr3.text_cps = 0
        if restart:
            ns3, _, _ = preference_session(pr3, ps3)
        ns3["_vnf_pref_restore_all"]()
        assert pr3.text_cps == 0

        ns4, pr4, ps4 = preference_session()
        ns4["_vnf_pref_claim"]("text_speed", "text_cps", 45, 10)
        pr4.text_cps = 60
        ns4["_vnf_pref_claim"]("text_speed", "text_cps", 45, 10)
        assert pr4.text_cps == 60
        ns4["_vnf_pref_claim"]("text_speed", "text_cps", 75, 10)
        assert pr4.text_cps == 75
        if restart:
            ns4, _, _ = preference_session(pr4, ps4)
            ns4["_vnf_reconcile_stashed_prefs"]()
        else:
            ns4["_vnf_pref_release"]("text_speed")
        assert pr4.text_cps == 60

    ns5, pr5, _ = preference_session()
    ns5["_vnf_set_config_key"]("fast_forward", True)
    assert pr5.text_cps == 0 and pr5.afm_time == 1
    ns5["_vnf_set_config_key"]("enabled", False, remote=False)
    assert ns5["vnf_player"].fast_forward is True and pr5.text_cps == 30 and pr5.afm_time == 15
    ns5["_vnf_set_config_key"]("enabled", True, remote=False)
    assert pr5.text_cps == 0 and pr5.afm_time == 1
    ns5["_vnf_set_config_key"]("enabled", False, remote=False)
    assert pr5.text_cps == 30 and pr5.afm_time == 15


def test_snc_preference_executor_kind_load_shim() -> None:
    for ret_val in (True, None):
        evs_r, res_r = [], []
        ns_r = _executor(lambda _a, rv=ret_val: rv, "replay", evs_r)
        ns_r["_vnf_runtime"].native_command_pending["kind"] = "rollforward"
        ns_r["renpy"].end_interaction = lambda _v: None
        ns_r["_vnf_execute_native_action_once"]()
        ns_r["renpy"].game.after_rollback = ret_val is not None
        ns_r["renpy"].game.log = NS(rolled_forward=False)
        def _fin_rb(r: list[bool] = res_r) -> None:
            r.append(True)
            assert len(r) == 1
        ns_r.update(_vnf_is_renpy6=False, _vnf_rollback_resume_seen=[False], _vnf_sys_mod=NS(_vnf_rollback_pending=[False]), _vnf_finish_rollback_resume=_fin_rb)
        ns_r = load_shim_functions("_vnf_observe_rollback_resume", namespace=ns_r)
        ns_r["_vnf_observe_rollback_resume"]()
        ns_r["_vnf_observe_rollback_resume"]()
        assert res_r == [] and not ns_r["_vnf_runtime"].rollforward_resume_pending
        ns_r["renpy"].game.after_rollback = False
        ns_r["_vnf_observe_rollback_resume"]()
        ns_r["renpy"].game.after_rollback = True
        ns_r["_vnf_runtime"].rollback_serial = 1
        ns_r["_vnf_observe_rollback_resume"]()
        ns_r["_vnf_observe_rollback_resume"]()
        assert res_r == [True] and ns_r["_vnf_runtime"].rollback_observed_serial >= 1


def test_snc_load_failure_label_timeline_reset_drag_release_jump_and_preresolve_caveats() -> None:
    for ver in ("7.4.11", "8.2.3", "8.5.2"):
        for lbl in ("load_failure", None):
            ns, evs, _, log, _, transitions, restart, delayed = sdk_load(ver)
            ns["renpy"].config.load_failed_label = lbl
            resets = []
            ns["_vnf_baseline_nvl_capture_state"] = lambda r=resets: r.append("nvl")
            clr = ns["_vnf_clear_active_request"]
            ns["_vnf_clear_active_request"] = lambda *a, r=resets, c=clr, **k: (r.append("request"), c(*a, **k))[1]
            ser = ns["_vnf_runtime"].timeline_serial
            raised = None
            try:
                log.unfreeze({}, label="_after_load")
            except BaseException as err:
                raised = err
            if isinstance(raised, delayed):
                try:
                    raised.perform_unfreeze()
                except BaseException as err:
                    raised = err
            resumed = [ev for ev in evs if ev.get("type") == "game_resumed"]
            if lbl is None:
                assert not isinstance(raised, restart) and resumed == [] and resets == []
            else:
                assert isinstance(raised, restart) and transitions[-1] == "load_failure" and len(resumed) == 1
                assert resumed[0]["reason"] == "load" and "command_nonce" not in resumed[0]
                assert ns["_vnf_runtime"].timeline_serial == ser + 1 and "nvl" in resets and "request" in resets

    for rsn, rel in (("drag_control_flow", True), ("drag_callback_exception", True), ("drag_native_exception", False)):
        pushed = []
        op = {"terminal": False, "released": rel, "input_started": True, "pressed": True, "moved": True, "nonce": "drag-nonce", "client": NS(push_event=pushed.append), "source_control_id": "input:source", "target_control_id": "input:target"}
        ns_d = load_shim_functions("_vnf_drag_finish", namespace={"_vnf_runtime": NS(drag_operation=op, drag_render_pending=None), "_vnf_drag_readback": lambda _o: {}, "_vnf_drag_cleanup": lambda _o, _r: "released", "_vnf_receipt": lambda **f: f, "_vnf_remember_command_result": lambda *_a: None})
        ns_d["_vnf_remember_command_result"] = lambda *_a: None
        ns_d["_vnf_drag_finish"](op, rsn, retained=False)
        rcpt, = pushed
        assert rcpt["success"] is False and rcpt["gesture_completed"] is False and rcpt["retry_safe"] is False and rcpt["reason"] == rsn
        assert ("drop was delivered and the game moved elsewhere" in rcpt["error"]) is (rsn == "drag_control_flow")
        assert ("drag stopped" in rcpt["error"]) is (rsn != "drag_control_flow")

    for ran in ("nothing", "choice_setup", "button_setup"):
        pushed_p = []
        req_p = NS(choice_attempt={"setup_applied": True} if ran == "choice_setup" else {}, action_nonce="act-nonce", obs_start=1.0, obs_target=1)
        pre_p = NS(steps=[{"type": "click_button"}, {"type": "wait"}], delivered=ran != "nothing", reset=lambda: None)
        ns_p = load_shim_functions("_vnf_fail_pre_resolve", "_vnf_report_pending_choice", "_vnf_finish_choice_attempt", namespace={
            "_vnf_request": req_p, "_vnf_preresolve": pre_p, "_VNFRequestState": NS(POLLING="polling"),
            "_vnf_engine_entry": lambda fn, *a: fn(*a), "_vnf_release_choice_scroll": lambda: None,
            "_vnf_unblock_mouse": lambda: None, "_vnf_text": lambda v: f"{v}", "_vnf_receipt": lambda **f: f,
            "_vnf_client": NS(push_event=pushed_p.append),
        })
        ns_p["_vnf_fail_pre_resolve"]("required button not found")
        rcpt_p, = pushed_p
        assert rcpt_p["success"] is False and rcpt_p["nonce"] == "act-nonce"
        if ran == "nothing":
            assert "mutation_may_have_applied" not in rcpt_p and "retry_safe" not in rcpt_p and "may have" not in rcpt_p["error"]
        else:
            assert rcpt_p["mutation_may_have_applied"] is True and rcpt_p["retry_safe"] is False
            assert rcpt_p["execution_applied"] is True and rcpt_p["outcome_unconfirmed"] is True
            assert (rcpt_p["error"].count("Earlier setup-button actions may have run") + rcpt_p["error"].count("Earlier setup steps already ran")) == 1
            if ran == "button_setup":
                assert "not found. Earlier setup steps already ran" in rcpt_p["error"]


def _back_engine(real_queue: bool = False):
    e = modal_engine()
    exec_shim_nodes(shim_nodes("_vnf_cmd_back", "_vnf_queue_back_action"), e.ns)
    e.ns["Hide"] = lambda tag, _layer=None: ("Hide", tag, _layer)
    e.ns["Return"] = lambda: ("Return",)
    e.ns["_vnf_game_allows_rewind"] = lambda: True
    queued: list[dict] = []
    if not real_queue:
        e.ns["_vnf_queue_back_action"] = lambda action, _args, **kw: queued.append(dict(kw, action=action))
        e.ns["_vnf_overlay_screens"].add("journal")
    return e, queued


def test_snc_back_overlay_layers_modals_called_screens_delayed_click_and_page_one_slots() -> None:
    e1, q1 = _back_engine()
    e1.add("journal")
    e1.add("popup", modal=True)
    evs1 = []
    e1.ns["_vnf_client"].push_event = evs1.append
    e1.ns["_vnf_cmd_back"]("back", {"nonce": "b1"})
    assert q1 == [] and evs1[-1]["success"] is False and evs1[-1]["reason"] == "custom_modal"

    e2, q2 = _back_engine()
    e2.add("popup", modal=True)
    j2 = e2.add("journal")
    e2.ns["_vnf_cmd_back"]("back", {"nonce": "b2"})
    assert [q["target"] for q in q2] == ["journal"] and e2.ns["renpy"].exports.get_screen("journal", layer=q2[0]["layer"]) is j2

    e3, _ = _back_engine(real_queue=True)
    e3.ns["_vnf_overlay_screens"].add("journal")
    j3 = e3.add("journal", layer="overlay")
    hides3 = []
    e3.ns["Hide"] = lambda tag, _layer=None: hides3.append((tag, _layer)) or ("Hide", tag, _layer)
    e3.ns["_vnf_command_phase"] = lambda _p: None
    e3.ns["_vnf_owe_command_result"] = lambda _n: None
    e3.ns["_vnf_native_pending"] = lambda *_a: False
    e3.ns["_vnf_runtime"]._vnf_back_pending = None
    e3.ns["_vnf_cmd_back"]("back", {"nonce": "b3"})
    assert hides3 == [("journal", "overlay")] and e3.ns["_vnf_runtime"]._vnf_back_pending["target_owner"] is j3

    e4, q4 = _back_engine()
    e4.add("journal", layer="overlay")
    hid4 = []
    e4.ns["Hide"] = type("Hide", (), {"__init__": lambda _s, _sc, transition=None: (_ for _ in ()).throw(AssertionError("no layer"))})
    e4.ns["Function"] = lambda fn, *a, **kw: (lambda: fn(*a, **kw))
    e4.ns["renpy"].exports.hide_screen = lambda tag, layer=None: hid4.append((tag, layer))
    e4.ns["renpy"].exports.restart_interaction = lambda: hid4.append("restart")
    e4.ns["_vnf_cmd_back"]("back", {"nonce": "b4"})
    for act in q4[0]["action"]:
        act()
    assert hid4 == [("journal", "overlay"), "restart"]

    for cover in (False, True):
        ec, _ = _back_engine(real_queue=True)
        ec.ns["_vnf_overlay_screens"].add("journal")
        ec.add("journal", modal=True)
        calls_c, res_c = [], []
        ec.ns["_vnf_publish_back_result"] = lambda *a, **kw: res_c.append(dict(kw, args=a))
        ec.ns["Hide"] = lambda tag, _layer=None, eng=ec, cl=calls_c: (lambda: (cl.append((tag, _layer)), eng.layers[_layer].__setitem__(slice(None), [r for r in eng.layers[_layer] if r.tag != tag]), None)[-1])
        ec.ns["_vnf_command_phase"] = lambda _p: None
        ec.ns["_vnf_owe_command_result"] = lambda _n: None
        ec.ns["_vnf_native_pending"] = lambda *_a: False
        ec.ns["_vnf_runtime"]._vnf_back_pending = None
        ec.ns["_vnf_cmd_back"]("back", {"nonce": "owned-back"})
        if cover:
            ec.add("journal", layer="overlay", modal=True)
        ec.ns["_vnf_execute_native_action_once"]()
        assert (calls_c == [] and res_c[-1].get("reason") == "interaction_not_current") if cover else (calls_c == [("journal", "screens")])

    for called_top in (False, True):
        q_cs = []
        scrs_cs = {t: NativeScreen(transient=(t == "probe_map"), modal=(t == "probe_panel")) for t in (["probe_panel", "probe_map"] if called_top else ["probe_map", "probe_panel"])}
        ns_cs = load_shim_functions("_vnf_cmd_back", "_vnf_has_modal_overlay", "_vnf_has_transient_custom_screen", "_vnf_is_generic_game_menu_showing", namespace={
            "_vnf_native_action_queue": None, "_vnf_client": NS(push_event=lambda _e: None),
            "_vnf_get_showing_screens": lambda sc=scrs_cs: list(reversed(list(sc.items()))),
            "_vnf_overlay_screens": set(scrs_cs), "_vnf_passive_overlay_screens": set(), "_vnf_current_menu_context": [None],
            "_vnf_game_allows_rewind": lambda: True,
            "renpy": NS(store=NS(main_menu=False), context=lambda: NS(_menu=False), exports=NS(get_screen=lambda t, layer=None, sc=scrs_cs: sc.get(t), current_interact_type=lambda: "screen")),
            "Return": lambda: ("Return",), "Hide": lambda t, _layer=None: ("Hide", t),
        })
        native_screen_roots(ns_cs, lambda sc=scrs_cs: list(sc.items()))
        ns_cs["_vnf_queue_back_action"] = lambda act, _a, q=q_cs, **kw: q.append(dict(kw, action=act))
        ns_cs["_vnf_cmd_back"]("back", {"nonce": "called-above"})
        assert [q["action"] for q in q_cs] == [("Hide", "probe_panel")]


def test_snc_delayed_click_context_popup_reshow_and_page_one_slot_prefixes() -> None:
    ns_dc = load_shim_functions("_vnf_execute_button_observation", "_vnf_queue_native_click", namespace={
        "vnf_player": NS(enabled=True), "_vnf_clock": lambda: 10, "_vnf_show_button_outline": lambda *_a: True,
        "_vnf_unblock_mouse": lambda: None, "_vnf_button_observation_delay": lambda _l: 0,
        "_vnf_native_pending": lambda *_a: False, "_vnf_command_phase": lambda _p: None,
        "_vnf_context_token": lambda: "1:later", "_vnf_client": NS(push_event=lambda _e: None),
        "renpy": NS(restart_interaction=lambda: None),
    })
    ns_dc["_vnf_button_observation_delay"] = lambda _l: 0
    rt_dc = ns_dc["_vnf_runtime"]
    rt_dc._vnf_button_observation_start = 1
    rt_dc._vnf_button_observation_target = (object(), object(), "Button", "panel", None, "owned", ("locator",), "1:admitted")
    rt_dc._vnf_button_observation_focus_applied = True
    ns_dc["_vnf_execute_button_observation"]()
    assert rt_dc._vnf_pending_click["interaction_owner"] == "1:admitted"

    e_adm = modal_engine()
    e_adm.ns["vnf_player"].observation_delay_clicks = True
    e_adm.ns["vnf_player"].allow_user_override = True
    e_adm.ns["_vnf_show_button_outline"] = lambda *_a: True
    e_adm.ns["_vnf_button_observation_delay"] = lambda _l: 1.0
    e_adm.add("panel", label="Open")
    e_adm.publish()
    tok_adm = e_adm.ns["_vnf_context_token"]()
    e_adm.ns["_vnf_cmd_act"]("act", {"id": "panel:Open", "nonce": "delayed"})
    assert e_adm.ns["_vnf_runtime"]._vnf_button_observation_target[7] == tok_adm

    fp = snapshot_pipeline()
    assert [ev["texts"] for ev in fp.scrape("probe_notice", text="Probe notice line", modal=True)["wire"] if ev.get("type") == "screen_text"] == [["Probe notice line"]]
    assert [ev["texts"] for ev in fp.scrape("probe_notice", text="Probe notice line", modal=True)["wire"] if ev.get("type") == "screen_text"] == []
    fp.scrape()
    assert [ev["texts"] for ev in fp.scrape("probe_notice", text="Probe notice line", modal=True)["wire"] if ev.get("type") == "screen_text"] == [["Probe notice line"]]

    ns_sl = load_shim_functions("_vnf_page_one_slot", "_vnf_bare_number_slot", namespace={"renpy": NS(store=NS()), "_vnf_text": lambda v, *_a: f"{v}"})
    for sl, exp_sl in (("probeslot", "1-probeslot"), ("autoprobe", "1-autoprobe"), ("quickprobe", "1-quickprobe"), ("auto-3", "auto-3"), ("quick-1", "quick-1"), ("_vnf_dbg_probe", "_vnf_dbg_probe")):
        assert ns_sl["_vnf_page_one_slot"](sl) == exp_sl


def test_snc_rewind_hold_over_paced_pauses_expired_advance_and_held_command_reserves() -> None:
    def _paced(ver: str, src: str):
        e = modal_engine()
        exec_shim_nodes(shim_nodes("_vnf_pause_has_decision", "_vnf_wrap_paced_pause_event"), e.ns)
        renpy = e.ns["renpy"]
        timeouts = []
        renpy.game.interface = NS(timeout=timeouts.append, drawn_since=lambda _t: True, force_redraw=False)
        renpy.display.core = NS(TIMEEVENT=999)
        nat = {"renpy": renpy}
        exec(PAUSE_ENGINES[ver]["source"], nat)
        wid = NS(delay=5, result=True, modal=False, self_voicing=False, voice=False)
        e.ns["_vnf_runtime"].pause_scopes = [{"context": renpy.game.context(), "source": src, "paced_behavior": wid}]
        return e, e.ns["_vnf_wrap_paced_pause_event"](nat["event"]), wid, timeouts

    for ver in PAUSE_ENGINES:
        for src in ("shim_limit", "external_instant"):
            e_p, wr_p, wd_p, to_p = _paced(ver, src)
            e_p.ns["_vnf_runtime"].rewind_hold = {"context": e_p.ns["renpy"].game.context(), "claimed": True}
            assert wr_p(wd_p, NS(type=999, modal=False), 0, 0, 6) is None and to_p == [0.05]
            assert e_p.ns["_vnf_playback_status"]()["pause_reason"] == "held_for_advance"
            e_p.ns["_vnf_runtime"].rewind_hold = None
            assert wr_p(wd_p, NS(type=999, modal=False), 0, 0, 6) is True

        e_ff, wr_ff, wd_ff, to_ff = _paced(ver, "fast_forward")
        e_ff.ns["_vnf_runtime"].rewind_hold = {"context": e_ff.ns["renpy"].game.context(), "claimed": True}
        assert wr_ff(wd_ff, NS(type=999, modal=False), 0, 0, 6) is None and to_ff == [0.05]
        e_ot, wr_ot, wd_ot, to_ot = _paced(ver, "shim_limit")
        e_ot.ns["_vnf_runtime"].rewind_hold = {"context": object(), "claimed": False}
        assert wr_ot(wd_ot, NS(type=999, modal=False), 0, 0, 6) is True and to_ot == []

    for ver_w in WAIT_SDK:
        pw = wait_model(ver_w)
        pw.ns["_vnf_original_pause"] = lambda d, p=pw: p.interact(lambda: p.expire(d))
        assert pw.ns["_vnf_pause_wrapper"](0.5) is False and len(pw.receipts) == 1
        assert pw.receipts[0]["success"] is False and pw.receipts[0]["reason"] == "advance_pause_ended" and pw.receipts[0]["execution_applied"] is False

    for nm_s, rt_kw in (("back", {"_vnf_back_pending": {"nonce": "held-1", "phase": "executed"}}), ("resync", {"resync_read": {"nonces": ["other", "held-1"]}})):
        pub_s = []
        stubs = {"_vnf_runtime": NS(command_poll_epoch=object(), native_command_pending=None, **rt_kw), "_vnf_command_result_cache": {}, "_vnf_receipt": lambda **f: f, "_vnf_publish_command_result": lambda _n, ev, p=pub_s: p.append(ev)}
        ns_s = load_shim_functions("_vnf_reject_stale_polled_command", namespace=dict(stubs))
        ns_s.update(stubs)
        assert ns_s["_vnf_reject_stale_polled_command"]({"name": nm_s, "nonce": "held-1", "_vnf_poll_epoch": object()}) is True and pub_s == []
        assert ns_s["_vnf_reject_stale_polled_command"]({"name": nm_s, "nonce": "new-1", "_vnf_poll_epoch": object()}) is True
        assert [ev["reason"] for ev in pub_s] == ["timeline_superseded"]


def _poller_cmd_timer(ns_t):
    src = SHIM.read_text(encoding="utf-8")
    scr = src.split("screen vnf_command_poller():", 1)[1]
    blk = scr[scr.index("    if (_vnf_pending_command_box[0] is not None"):].split("    if _vnf_runtime._vnf_native_action_queue", 1)[0]
    lns = [f"{m.group(1)}selected = ({idx}, {m.group(2)}, {m.group(3)}, {bool(m.group(4))})" if (m := re.match(r"(\s*)timer ([.\d]+) action (.+?)( repeat True)?$", ln)) else ln for idx, ln in enumerate(textwrap.dedent(blk).splitlines())]
    ns_t["selected"] = None
    exec("\n".join(lns), ns_t)
    return ns_t["selected"]


def test_snc_poller_executor_and_passive_route_timers() -> None:
    src = SHIM.read_text(encoding="utf-8")
    scr = src.split("screen vnf_command_poller():", 1)[1]

    def _exec_timer(pending_click, native_cmd=None):
        blk = scr[scr.index("    if _vnf_runtime._vnf_native_action_queue"):].split("    if vnf_player.enabled:", 1)[0]
        lns = [f"{m.group(1)}selected = ({m.group(2)}, {bool(m.group(4))})" if (m := re.match(r"(\s*)timer ([.\d]+) action (.+?)( repeat True)?$", ln)) else ln for ln in textwrap.dedent(blk).splitlines()]
        ns_t = {"selected": None, "_vnf_runtime": NS(_vnf_native_action_queue=object(), _vnf_pending_click=pending_click, native_command_pending=native_cmd)}
        exec("\n".join(lns), ns_t)
        return ns_t["selected"]

    assert _exec_timer({"nonce": "n"}) == (0.01, False)
    assert _exec_timer({"nonce": "n", "native_frame_deadline": 12.0}) == (0.05, True)
    assert _exec_timer({"nonce": "n", "_target_activation": {}}) == (0.05, True)
    assert _exec_timer(None, {"frame_deadline": 3.0}) == (0.05, True)

    for eng in TIMED_ENGINES:
        for fn_key in ("_vnf_execute_native_action_once", "_vnf_retry_pending_command"):
            q = timer_route(eng)
            cb = lambda: pytest.fail("route proof ran callback")
            FnCls = type("Function", (), {"__init__": lambda self, f: setattr(self, "callable", f) or setattr(self, "args", ()) or setattr(self, "kwargs", {}) or setattr(self, "update_screens", False), "__call__": lambda self: pytest.fail("dispatched")})
            q.ns[fn_key] = cb
            q.runtime.drag_function_type = FnCls
            q.runtime.drag_function_call = q.ns["_vnf_key_function"](FnCls.__call__)
            q.p.timer.function = FnCls(cb)
            q.install()
            assert q.pointer() is True
            if fn_key == "_vnf_execute_native_action_once":
                q.p.timer.function = FnCls(lambda: None)
                assert q.pointer() is False
                rst_fn = FnCls(cb)
                rst_fn.update_screens = True
                q.p.timer.function, q.p.timer.state.started, q.p.timer.state.next_event = rst_fn, True, 9
                assert q.pointer() is False

    rt_cb = lambda: None
    assert load_shim_functions("_vnf_internal_timer", namespace={"_vnf_retry_pending_command": rt_cb, "_vnf_exempt_timer": lambda _t: False})["_vnf_internal_timer"](NS(function=NS(callable=rt_cb))) is True


def test_snc_poller_command_retry_holds_and_sdk_timer_progression() -> None:
    def _disp(focus_box, **rt_flds):
        evs, rsts, sc = [], [], object()
        rt = NS(agent_action_depth=0, agent_action_scope=None, native_dismiss_scope=sc, _vnf_back_pending=None, native_command_pending=None, pending_command_held=None, _vnf_current_interactions=None)
        for k, v in rt_flds.items():
            setattr(rt, k, sc if v == "scope" else v)
        bx = [{"name": "act", "nonce": "act-1", "args": {"target": "Pick me"}}]
        ns = load_shim_functions("_vnf_execute_pending_command", "_vnf_retry_pending_command", "_vnf_prepare_ui_command", namespace={
            "_vnf_runtime": rt, "_vnf_pending_command_box": bx, "vnf_player": NS(enabled=True),
            "_vnf_client": NS(has_pending_critical_events=lambda: False, push_event_sync=evs.append),
            "_vnf_reject_stale_polled_command": lambda _c: False, "_vnf_command_result_cache": {"act-1": {"type": "command_result", "nonce": "act-1", "ran": True}},
            "_vnf_log": lambda *_a: None, "_VNF_BUILTIN_COMMANDS": {}, "_VNF_CONTROL_EXCEPTIONS": (), "_VNF_NATIVE_DICT_TYPE": dict,
            "_vnf_is_renpy6": False, "_vnf_focus_snapshot_is_current": lambda: focus_box[0], "_vnf_key_frame_pending": lambda: False,
            "_vnf_scrape_visible_screens": lambda force=False: None, "_vnf_signature_value": lambda v: v, "_vnf_time_monotonic": lambda: 0.0,
            "renpy": NS(exports=NS(restart_interaction=lambda: rsts.append("restart")), display=NS(interface=NS(restart_interaction=False))),
        })
        ns["_vnf_is_mapping"] = lambda v: isinstance(v, dict)
        exec_shim_nodes([function_node(parse_shim_python(), "_vnf_observation_timer_action")], ns)
        ns["Function"] = lambda c: NS(callable=c, update_screens=True)
        return ns, rt, bx, evs, rsts

    for hold in ("agent_action", "back", "frame"):
        fc = [hold != "frame"]
        flds = {"agent_action_depth": 1, "agent_action_scope": "scope"} if hold == "agent_action" else {"_vnf_back_pending": {"nonce": "back-1"}} if hold == "back" else {}
        ns_h, rt_h, bx_h, ev_h, rs_h = _disp(fc, **flds)
        assert _poller_cmd_timer(ns_h)[1::2] == (0.01, False)
        ns_h["_vnf_execute_pending_command"]()
        _, dl, act_o, rep = _poller_cmd_timer(ns_h)
        assert bx_h[0] is not None and ev_h == [] and (dl, rep) == (0.05, True) and act_o.callable is ns_h["_vnf_retry_pending_command"]
        if hold == "agent_action":
            ns_h["_vnf_retry_pending_command"]()
            assert bx_h[0] is not None and ev_h == []
            rt_h.agent_action_depth, rt_h._vnf_back_pending = 0, {"nonce": "back-1"}
            ns_h["_vnf_retry_pending_command"]()
            assert bx_h[0] is not None and ev_h == []
            rt_h._vnf_back_pending = None
            ns_h["_vnf_retry_pending_command"]()
            assert bx_h[0] is None and [e.get("ran") for e in ev_h] == [True] and rs_h == ["restart"]

    for ver_t in list(TIMER_RECORDS):
        fc_t = [False]
        ns_t, rt_t, bx_t, ev_t, _ = _disp(fc_t, _vnf_back_pending={"nonce": "back-1"})
        Timer = timer_class(ver_t, NS(ns={"renpy": NS(run=lambda a, *_a, **_k: a.callable())}))
        _, dl1, ac1, rp1 = _poller_cmd_timer(ns_t)
        one_s = Timer(dl1, action=ac1, repeat=rp1)
        ev_o = NS(type=1, modal=False)
        one_s.event(ev_o, 0, 0, 0)
        one_s.event(ev_o, 0, 0, 0.02)
        rt_t._vnf_back_pending = None
        rep_s = Timer(dl1, action=ac1, repeat=rp1, replaces=one_s)
        for st_v in (0.5, 1.0, 1.5):
            rep_s.event(ev_o, 0, 0, st_v)
        assert bx_t[0] is not None and ev_t == []
        _, dl2, ac2, rp2 = _poller_cmd_timer(ns_t)
        ret_t = Timer(dl2, action=ac2, repeat=rp2)
        for st_v in (2.0, 2.06, 2.12):
            ret_t.event(ev_o, 0, 0, st_v)
        assert bx_t[0] is not None and ret_t.state.next_event is not None
        fc_t[0] = True
        ret_t.event(ev_o, 0, 0, 2.18)
        assert bx_t[0] is None and [e.get("ran") for e in ev_t] == [True]


def test_snc_quit_truthfulness_and_click_outside_stale_refusal() -> None:
    def _run_quit(legacy: bool, outcome: str, before_start: bool = False):
        Quit = type("Quit", (Exception,), {})
        Restart = type("Restart", (BaseException,), {})
        evs = []
        ns_q = {}

        def _lbl(_l):
            if outcome == "cancel":
                ns_q["_vnf_finish_quit"](False, "quit_cancelled")
            elif outcome == "decline":
                raise Restart()
            elif outcome == "error":
                raise ValueError("quit failed")

        def _nat(save=False):
            if not legacy and outcome == "error":
                raise ValueError("quit failed")
            if not legacy and outcome == "decline":
                raise Restart()
            if outcome in ("return", "cancel"):
                return None
            raise Quit()

        ns_q.update(load_shim_functions("_vnf_cmd_quit", "_vnf_finish_quit", namespace={
            "_vnf_is_renpy6": legacy, "_VNF_CONTROL_EXCEPTIONS": (Restart,), "_vnf_runtime": NS(),
            "_vnf_client": NS(push_event_sync=evs.append),
            "renpy": NS(quit=_nat, has_label=lambda _l: (_ for _ in ()).throw(ValueError("lookup")) if before_start else True, call_in_new_context=_lbl, game=NS(QuitException=Quit)),
        }))
        ns_q["_vnf_receipt"] = lambda **f: f
        try:
            ns_q["_vnf_cmd_quit"]("quit", {"nonce": "quit-one"})
        except Restart:
            pass
        return evs[-1], ns_q

    for leg in (True, False):
        for out_q, rsn_q in (("decline", "quit_declined"), ("error", "quit_failed"), ("return", "quit_declined")):
            fin_q, _ = _run_quit(leg, out_q)
            assert fin_q["success"] is False and fin_q["reason"] == rsn_q and fin_q["outcome_unconfirmed"] is True and fin_q["retry_safe"] is False
    fin_b, _ = _run_quit(True, "error", before_start=True)
    assert fin_b["reason"] == "quit_failed" and "outcome_unconfirmed" not in fin_b
    fin_c, ns_qc = _run_quit(True, "cancel")
    assert fin_c["reason"] == "quit_cancelled" and fin_c["outcome_unconfirmed"] is True and ns_qc["_vnf_runtime"].quit_started is False

    p_d = dismiss_environment()
    p_d.renpy.display.behavior.map_event = lambda _ev, _nm: False
    assert p_d.rows() == []
    p_d.renpy.display.behavior.map_event = lambda ev, nm: nm == "dismiss" and ev.button == 1
    row_d, = p_d.rows()
    assert row_d["label"] == "Continue (click outside)"
    p_d.widget.veto = True
    assert row_d["_action_obj"]() is None
    p_d.widget.veto = False
    p_d.renpy.display.behavior.map_event = lambda _ev, _nm: False
    assert row_d["_action_obj"]() is p_d.ns["_VNF_NATIVE_DISMISS_STALE"]

    cons = dismiss_environment()
    r_c, = cons.rows()
    pe = modal_engine()
    pe.ns["_vnf_runtime"].native_dismiss_binding = cons.runtime.native_dismiss_binding
    pe.ns["_vnf_native_dismiss_current"] = cons.ns["_vnf_native_dismiss_current"]
    pe.ns["_VNF_NATIVE_DISMISS_STALE"] = cons.ns["_VNF_NATIVE_DISMISS_STALE"]
    cons.ns["_vnf_run_native_dismiss"] = lambda _loc: cons.ns["_VNF_NATIVE_DISMISS_STALE"]
    acts_c, _ = pe.ns["_vnf_build_action_list"]([], [r_c], [])
    pub_c, = pe.ns["_vnf_build_interactions"](acts_c)
    pe.act(pub_c["id"])
    rcpt_c, = [ev for ev in pe.p.events if ev.get("nonce") == "owned-act" and ev.get("execution_pending") is False]
    assert rcpt_c["success"] is False and rcpt_c["reason"] == "interaction_not_current" and rcpt_c["execution_applied"] is False


def test_snc_superseded_click_and_drag_renders_and_queued_skip_toggle() -> None:
    pub_cr = []
    cl_cr = NS(_closed=False, push_event=lambda *_a, **_k: "taken")
    rt_cr = NS(_vnf_native_action_queue=None, click_render_pending={"nonce": "click-1", "client": cl_cr}, target_hover_claim=None, suspended_target_hovers=[], _vnf_native_menu_entries=[], _vnf_pending_click=None, _vnf_pending_click_action=None, native_command_pending=None, _vnf_back_pending=None)
    ns_cr = load_shim_functions("_vnf_cancel_unexecuted_native_actions", "_vnf_abandon_click_render", namespace={"_vnf_runtime": rt_cr, "_vnf_client": cl_cr, "vnf_player": NS(enabled=True), "_vnf_receipt": lambda **f: f, "_vnf_publish_command_result": lambda _n, r, *_a, **_k: (pub_cr.append(dict(r)), "taken")[1], "_VNF_NATIVE_LIST_TYPE": list, "_VNF_NATIVE_DICT_TYPE": dict})
    ns_cr["_vnf_publish_command_result"] = lambda _n, r, *_a, **_k: (pub_cr.append(dict(r)), "taken")[1]
    ns_cr["_vnf_cancel_unexecuted_native_actions"]("load")
    assert (
        pub_cr[0]["reason"] == "click_render_unconfirmed"
        and pub_cr[0]["observation_reason"] == "timeline_superseded"
        and pub_cr[0]["success"] is False
        and pub_cr[0]["execution_pending"] is False
        and pub_cr[0]["retry_safe"] is False
        and pub_cr[0]["click_render_pending"] is False
        and rt_cr.click_render_pending is None
    )

    for en_dr in (True, False):
        pub_dr = []
        rt_dr = NS(drag_operation=None, drag_render_pending={"nonce": "drag-1", "client": cl_cr, "moved": True, "cleanup_status": "clean", "render_floor": 3, "deadline": 99}, drag_frame_serial=3, command_result_lock=threading.RLock())
        ns_dr = load_shim_functions("_vnf_drag_retire", namespace={"_vnf_runtime": rt_dr, "_vnf_client": cl_cr, "vnf_player": NS(enabled=en_dr), "_vnf_receipt": lambda **f: f, "_vnf_publish_command_result": lambda _n, r, *_a, **_k: (pub_dr.append(dict(r)), "taken")[1], "_vnf_drag_readback": lambda _o: {"readback_status": "unavailable"}})
        ns_dr["_vnf_publish_command_result"] = lambda _n, r, *_a, **_k: (pub_dr.append(dict(r)), "taken")[1]
        ns_dr["_vnf_drag_retire"]("drag_load", retained=False)
        assert (
            (pub_dr[0]["reason"] == "drag_render_unconfirmed" and pub_dr[0]["observation_reason"] == "timeline_superseded" and pub_dr[0]["success"] is False)
            if en_dr
            else pub_dr == []
        ) and rt_dr.drag_render_pending is None

    for init_sk, chg_sk, exp_calls, exp_sk in (("slow", True, [], False), (None, False, [None], True)):
        evs_sk, calls_sk = [], []
        ns_sk = load_shim_functions("_vnf_cmd_skip_toggle", "_vnf_skip_refusal", "_vnf_finish_native_command", "_vnf_execute_native_action_once", "_vnf_queue_native_command", namespace={"vnf_player": NS(enabled=True), "_vnf_client": NS(push_event=evs_sk.append, push_event_sync=evs_sk.append), "_vnf_remember_command_result": lambda *_a: None, "_vnf_receipt": lambda **kw: kw, "_vnf_publish_command_result": lambda _n, ev, *_a: evs_sk.append(ev)})
        ns_sk["_vnf_screen_command_refusal"] = lambda _k: None
        rp_sk = ns_sk["renpy"]
        rp_sk.config = NS(skipping=init_sk, allow_skipping=True)
        rp_sk.store = NS(_skipping=True, main_menu=False, _preferences=NS(skip_unseen=False))
        rp_sk.context = rp_sk.game.context
        rp_sk.game.JumpOutException = type("JumpOutException", (Exception,), {})
        rp_sk.run = lambda a: a()
        ns_sk["Skip"] = type("Skip", (), {"get_sensitive": lambda _s: True, "__call__": lambda _s, rp=rp_sk, cl=calls_sk: (cl.append(rp.config.skipping), setattr(rp.config, "skipping", None if rp.config.skipping else "slow"))[1]})
        ns_sk["_vnf_cmd_skip_toggle"]("skip_toggle", {"nonce": "sk1"})
        if chg_sk:
            rp_sk.config.skipping = None
        ns_sk["_vnf_execute_native_action_once"]()
        last_sk = [e for e in evs_sk if e.get("nonce") == "sk1"][-1]
        assert calls_sk == exp_calls and last_sk["success"] is True and last_sk["skipping"] is exp_sk


def test_snc_native_auto_forward_slider_zero_time_holds_and_disabled_afm_stays_off() -> None:
    from vnflight import handlers as h

    for afm_time, should_hold in ((0, True), (10, False)):
        ns, prefs, _ = preference_session()
        ns["vnf_player"].auto_advance = False
        prefs.using_afm_enable = False
        prefs.afm_enable = True
        prefs.afm_time = afm_time
        status = ns["_vnf_playback_status"]()
        assert status["native_afm_enabled"] is (not should_hold)
        assert status["line_awaits_click"] is False
        line = {"success": True, "text": "Owned line.", "playback_status": dict(status, line_awaits_click=True)}
        assert h._story_tail_has_boundary(line) is should_hold
        h._mark_story_only_act_result_continues(line)
        assert bool(line.get("story_continues")) is (not should_hold)
        assert bool(line.get("warning")) is (not should_hold)

    ns_off, prefs_off, _ = preference_session()
    prefs_off.afm_enable, prefs_off.afm_time = False, 10
    assert ns_off["_vnf_playback_status"]()["native_afm_enabled"] is False
    assert ns_off["_vnf_native_afm_plays"]() is False

def test_snc_quit_load_shim_functions_vnf() -> None:
    from shim_spec_helpers import click_trace_pipeline, run_guard_choice_back_scenario
    from shim_spec_helpers import _run_cmd_back

    for leg in (False, True):
        for hk in ("missing", "return", "decline", "error"):
            q_exc, r_exc = type("Quit", (Exception,), {}), type("Restart", (BaseException,), {})
            evs_q, cls_q = [], []

            def _gh(lbl: str, _c: list[str] = cls_q, _h: str = hk, _re: Any = r_exc) -> None:
                _c.append(lbl)
                if _h == "decline":
                    raise _re()
                if _h == "error":
                    raise ValueError("game quit failed")

            ns_q = load_shim_functions("_vnf_cmd_quit", "_vnf_finish_quit", namespace={"_vnf_is_renpy6": leg, "_VNF_CONTROL_EXCEPTIONS": (r_exc,), "_vnf_runtime": NS(), "_vnf_client": NS(push_event_sync=evs_q.append), "renpy": NS(quit=lambda save=False, _c=cls_q, _qe=q_exc: (_c.append("native"), (_ for _ in ()).throw(_qe())), has_label=lambda _l, _h=hk: _h != "missing", call_in_new_context=_gh, game=NS(QuitException=q_exc))})
            ns_q["_vnf_receipt"] = lambda **kw: kw
            try:
                ns_q["_vnf_cmd_quit"]("quit", {"nonce": "quit-one"})
            except q_exc:
                ns_q["_vnf_finish_quit"](True, "process_exiting")
            except r_exc:
                pass
            fail_q = leg and hk in ("decline", "error")
            assert cls_q == (["quit"] if fail_q else ["quit", "native"] if leg and hk != "missing" else ["native"])
            assert len(evs_q) == 2 and evs_q[-1]["success"] is not fail_q and ns_q["_vnf_runtime"].quit_nonce is None

    (res_bk,) = _run_cmd_back()
    assert res_bk["success"] is False and res_bk["nothing_to_close"] and "queued" not in res_bk
    for mn, ttl, itr, exp_b in ((False, False, "say", False), (False, False, "pause", False), (True, False, "misc", True), (True, True, "misc", False), (True, False, None, False), (True, False, "say", False), (True, False, "menu", False), (True, False, "pause", False), (True, False, "input", False), (True, False, "screen", False)):
        evs_b: list[Any] = []
        ns_b = load_shim_functions("_vnf_is_generic_game_menu_showing", "_vnf_cmd_back", namespace={"renpy": NS(store=NS(main_menu=ttl), context=lambda _m=mn: NS(_menu=_m), exports=NS(current_interact_type=lambda _i=itr: _i, get_screen=lambda nm, _t=ttl: object() if _t and nm == "main_menu" else None)), "_vnf_native_action_queue": None, "_vnf_queue_back_action": lambda act, _a, _e=evs_b, **kw: _e.append(dict(queued=act, **kw)), "_vnf_client": NS(push_event=evs_b.append), "_vnf_overlay_screens": set(), "_vnf_passive_overlay_screens": set(), "_vnf_has_modal_overlay": lambda _i=itr: "choice" if _i == "menu" else None, "_vnf_has_transient_custom_screen": lambda _i=itr: "custom_panel" if _i == "screen" else None, "_vnf_current_menu_context": [{} if itr == "menu" else None], "_vnf_game_allows_rewind": lambda: True, "_vnf_text": lambda v, default="": str(v), "Return": lambda: "Return", "Hide": lambda *_a: "Hide", "_vnf_get_showing_screens": lambda: [("custom_panel", object())]})
        ns_b["_vnf_menu_is_current"] = lambda menu=None: menu is not None
        assert ns_b["_vnf_is_generic_game_menu_showing"](allow_main_menu=True, require_menu_tag=False) is exp_b
        ns_b["_vnf_cmd_back"]("back", {})
        assert (evs_b[0]["queued"] == "Return") if exp_b else ("queued" not in evs_b[0] and evs_b[0]["success"] is False)

    for eng_g in ("6.99", "7.5", "8.5"):
        bk_txt = run_guard_choice_back_scenario(eng_g)
        assert "a choice is on screen, and going back here would answer it" in bk_txt
        bka_txt = run_guard_choice_back_scenario(eng_g, back_args={"nonce": "b1", "overlays_only": True})
        assert "back" not in bka_txt.lower() and bka_txt.startswith("refused: Stopped: a choice is on screen")

    for alias in ("rewind", "rollback", "backward", "story_back"):
        ns_rw, evs_rw, cls_rw, *_ = click_trace_pipeline()
        assert ns_rw["_vnf_cmd_rewind"](alias, {"nonce": "rewind"}) is None
        ns_rw["_vnf_execute_native_action_once"]()
        assert len(cls_rw) == 1 and evs_rw[-1]["command"] == alias and evs_rw[-1]["success"] is False and "Nothing was rolled back" in evs_rw[-1]["error"]

    for cmd_d in ("advance", "rewind", "replay"):
        ns_d, evs_d, cls_d, *_ = click_trace_pipeline()
        tgt_d = (None, lambda: None, "Buy", "shop", None, "delayed")
        ns_d["_vnf_runtime"]._vnf_button_observation_target = tgt_d
        assert ns_d["_vnf_cmd_" + cmd_d](cmd_d, {"nonce": "later"})["success"] is False and ns_d["_vnf_runtime"]._vnf_button_observation_target is tgt_d and cls_d == evs_d == []


def test_snc_quit_click_trace_pipeline_vnf(monkeypatch: pytest.MonkeyPatch) -> None:
    import ast as py_ast
    import time as py_time
    from shim_spec_helpers import click_trace_pipeline, run_guard_choice_back_scenario

    ns_co, evs_co, cls_co, *_ = click_trace_pipeline()
    ns_co["_vnf_unblock_mouse"] = lambda: None
    ns_co["_vnf_runtime"]._vnf_button_observation_target = (None, lambda: None, "Buy", "shop", None, "delayed")
    ns_co["_vnf_cancel_button_observation"]("load")
    ns_co["_vnf_cancel_button_observation"]("start")
    assert len(evs_co) == 1 and evs_co[0]["nonce"] == "delayed" and evs_co[0]["success"] is False and not ns_co["_vnf_native_pending"]() and cls_co == []

    nodes = list(py_ast.walk(parse_shim_python()))
    assert not any(isinstance(n, py_ast.Name) and n.id == "_vnf_pending_click" for n in nodes) and any(isinstance(n, py_ast.Attribute) and n.attr == "_vnf_pending_click" for n in nodes)
    for k_cfg, v_cfg in (("bridge_url", "http://example.invalid"), ("shim_token", "other"), ("_launch_id", "other"), ("auto_skip_predicate", "not-a-function"), ("debug_logs", "C:/elsewhere"), ("mod_private_path", "C:/elsewhere")):
        plr_c = NS(**{k_cfg: None})
        ns_c = load_shim_functions("_vnf_set_config_key", namespace={"vnf_player": plr_c})
        with pytest.raises(KeyError):
            ns_c["_vnf_set_config_key"](k_cfg, v_cfg)
        assert getattr(plr_c, k_cfg) is None

    cls_lp, wrn_lp = [], []
    with monkeypatch.context() as mp:
        mp.setattr(py_time, "time", lambda: 5.0)
        ns_lp = load_shim_functions("_vnf_patched_check_infinite_loop", namespace={"vnf_player": NS(enabled=True), "_vnf_cil_orig": lambda: cls_lp.append("engine"), "_vnf_loop_check_count": [0], "_vnf_loop_last_interact": [1.0], "_vnf_loop_warned": [False], "renpy": NS(write_log=wrn_lp.append)})
        for _ in range(5):
            ns_lp["_vnf_patched_check_infinite_loop"]()
    assert cls_lp == ["engine"] * 5 and wrn_lp == []
    cls_dg: list[Any] = []
    assert load_shim_functions("_vnf_diag_run_context", namespace={"vnf_player": NS(enabled=False, debug=True), "_vnf_orig_run_context": lambda top: cls_dg.append(top) or 42})["_vnf_diag_run_context"](False) == 42 and cls_dg == [False]


def test_snc_advance_pacing_focus_mouse_modifier_pad_dismiss_and_click_root_evidence() -> None:
    from shim_spec_helpers import (
        Event,
         _WidthInput,
        advance_keyboard,
        advance_pause,
        click_helpers,
        faulting_input_attempt,
        modal_engine,
        wait_model,
    )

    def _say_root(p: Any, sdk: Any) -> tuple[Any, list[int]]:
        rp, presses = p.renpy, []

        class _Root:
            def event(self, ev: Any, _x: int, _y: int, _st: float) -> bool:
                presses.append(ev.key)
                pf = rp.game.preferences
                if rp.config.skipping:
                    rp.config.skipping = None
                    raise sdk.IgnoreEvent()
                if pf.using_afm_enable and pf.afm_enable and not pf.afm_after_click:
                    pf.afm_enable = False
                    raise sdk.IgnoreEvent()
                return True

        return _Root(), presses

    for ver in WAIT_SDK:
        p1 = wait_model(ver)
        sdk1 = advance_keyboard(p1)
        p1.renpy.game.preferences = NS(using_afm_enable=True, afm_enable=True, afm_after_click=False)
        rt1, prs1 = _say_root(p1, sdk1)
        assert advance_pause(p1, rt1) is True and prs1 == [32] and p1.renpy.game.preferences.afm_enable is True and [r["success"] for r in p1.receipts] == [True]

        p2 = wait_model(ver)
        sdk2 = advance_keyboard(p2)
        p2.renpy.config.skipping = "slow"
        rt2, _ = _say_root(p2, sdk2)
        assert advance_pause(p2, rt2) is True and p2.renpy.config.skipping == "slow" and [r["success"] for r in p2.receipts] == [True]

        p3 = wait_model(ver)
        sdk3 = advance_keyboard(p3)
        p3.renpy.game.preferences = NS(using_afm_enable=True, afm_enable=True, afm_after_click=False)
        assert advance_pause(p3, type("R", (), {"event": lambda *_a, _s=sdk3: (_ for _ in ()).throw(_s.IgnoreEvent())})()) is None and p3.receipts[0]["reason"] == "dismissal_taken_by_game"

        p4 = wait_model(ver)
        advance_keyboard(p4, {"dismiss": ["K_RETURN", "mouseup_1"], "button_select": ["K_RETURN", "mouseup_1"]})
        hov = object()
        p4.contexts[0].scene_lists = sc4 = NS(focused=hov)
        fa4 = p4.renpy.display.focus = NS(argument="hover-arg")
        seen4: list[Any] = []
        assert advance_pause(p4, type("R", (), {"event": lambda _self, ev, *_a, _s=seen4, _sc=sc4, _fa=fa4, _h=hov: (_s.append((ev.key, _sc.focused, _fa.argument)), "clicked" if _sc.focused is _h else None)[1]})()) is True
        assert seen4 == [(13, None, None)] and sc4.focused is hov and fa4.argument == "hover-arg"

        p5 = wait_model(ver)
        sdk5 = advance_keyboard(p5, {"dismiss": ["mouseup_1"], "button_select": ["mouseup_1"]})
        assert advance_pause(p5, type("MG", (), {"event": lambda *_a, _s=sdk5: (_ for _ in ()).throw(_s.IgnoreEvent())})()) is None and p5.receipts[0]["success"] is False and p5.receipts[0]["reason"] == "dismissal_taken_by_game"

        p6 = wait_model(ver)
        advance_keyboard(p6, {"dismiss": [], "button_select": ["mouseup_1"]})
        assert advance_pause(p6, type("NB", (), {"event": lambda *_a: pytest.fail("unbound")})()) is None and p6.receipts[0]["success"] is False and p6.receipts[0]["reason"] == "dismiss_unbound"

        p7 = wait_model(ver)
        sdk7 = advance_keyboard(p7, {"dismiss": ["shift_K_RETURN"], "button_select": ["mouseup_1"]})
        seen7: list[Any] = []
        assert advance_pause(p7, type("C", (), {"event": lambda _sf, ev, *_a, _sn=seen7, _s=sdk7: (_sn.append(ev), (_ for _ in ()).throw(_s.IgnoreEvent()))})()) is None and p7.receipts[0]["success"] is False
        assert (seen7[0].type, seen7[0].key, seen7[0].mod & sdk7.pygame.KMOD_SHIFT) == (sdk7.pygame.KEYDOWN, 13, 1)

        p8 = wait_model(ver)
        sdk8 = advance_keyboard(p8, {"dismiss": ["pad_a_press"], "button_select": ["mouseup_1"]})
        hov8 = object()
        p8.contexts[0].scene_lists.focused = hov8
        seen8: list[Any] = []
        foc8: list[Any] = []
        assert advance_pause(p8, type("P", (), {"event": lambda _sf, ev, x, y, _st, _sn=seen8, _fc=foc8, _p=p8, _s=sdk8: (_sn.append((ev.eventnames, ev.controller, ev.up, x, y)), _fc.append(_p.contexts[0].scene_lists.focused), (_ for _ in ()).throw(_s.IgnoreEvent()))})()) is None
        assert seen8 == [(["pad_a_press", "dismiss", "button_select"], "pad_a_press", False, -1, -1)] and foc8 == [None] and p8.contexts[0].scene_lists.focused is hov8
        assert p8.receipts[0]["success"] is False and p8.receipts[0]["reason"] == "dismissal_taken_by_game"

        for bad_dm in (["pad_x_press"], ["joy_dismiss"], ["osctrl_K_x"]):
            p9 = wait_model(ver)
            sdk9 = advance_keyboard(p9, {"dismiss": bad_dm, "button_select": ["mouseup_1"]})
            p9.renpy.config.pad_bindings = {}
            assert advance_pause(p9, type("U", (), {"event": lambda *_a, _s=sdk9: (_ for _ in ()).throw(_s.IgnoreEvent())})()) is None and p9.receipts[0]["success"] is False and p9.receipts[0]["reason"] == "dismiss_unsupported"


def test_snc_click_through_root_press_release_evidence_and_partial_input_faults() -> None:
    from shim_spec_helpers import (
        Event,
        _WidthInput,
        click_helpers,
        faulting_input_attempt,
        modal_engine,
    )

    ns_ck = click_helpers()[0]
    ig_exc = type("IgnoreEvent", (Exception,), {})
    pg_ck = NS(MOUSEBUTTONDOWN=5, MOUSEBUTTONUP=6, event=NS(Event=lambda k, **f: Event(type=k, **f)))
    ns_ck["renpy"] = NS(game=NS(context=lambda: NS(scene_lists=NS(focused=None))), display=NS(behavior=NS(pygame=pg_ck), focus=NS(argument=None), core=NS(IgnoreEvent=ig_exc)))
    foc = NS(x=0, y=0, w=10, h=10, arg=None)
    thr = ns_ck["_vnf_click_through_root"]
    assert thr(object(), (type("Tk", (), {"event": lambda *_a: (_ for _ in ()).throw(ig_exc())})(), foc)) == (True, True, None)
    assert thr(object(), (type("Dc", (), {"event": lambda *_a: None})(), foc)) == (False, False, None)
    assert thr(object(), (type("Dn", (), {"event": lambda _sf, ev, *_a: (_ for _ in ()).throw(ig_exc()) if ev.type == 5 else None})(), foc)) == (True, False, None)

    for res_tup, exp_ok, exp_rsn in (((False, False, None), False, "click_not_taken"), ((False, True, None), True, None), ((True, False, None), False, "click_outcome_unconfirmed")):
        e_cl = modal_engine()
        try:
            rt_w = e_cl.add("owned_shop", label="Sell")
            e_cl.ns["renpy"].display.behavior = NS(Button=type(rt_w.child), pygame=None)
            e_cl.ns["_vnf_button_event_overridden"] = lambda w, _t=rt_w.child: w is _t
            e_cl.ns["_vnf_click_root_target"] = lambda _w, _ow: ("root", "focus")
            e_cl.ns["_vnf_click_through_root"] = lambda _w, _tg, _r=res_tup: _r
            e_cl.publish()
            e_cl.act("owned_shop:Sell")
            fin = [r for r in e_cl.p.events if r.get("nonce") == "owned-act" and "success" in r][-1]
            assert fin["success"] is exp_ok and (exp_rsn is None or fin["reason"] == exp_rsn)
        finally:
            e_cl.p.bridge._durability.close()

    w_in = _WidthInput(200)
    dlv_in = {"accepted": True, "input_nonce": "n-1", "text": "Max", "submitted": False}
    ns_in = load_shim_functions("_vnf_show_input_text", "_vnf_constrain_input_text", namespace={"_vnf_find_input_widget": lambda: w_in, "_vnf_synthetic_input_req": None, "_vnf_request": NS(input_delivery=dlv_in), "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS()))})
    ns_in["_vnf_input_observation_current"] = lambda: True
    assert ns_in["_vnf_show_input_text"]("Ma") is True
    evs_fi, _, sc_fi = faulting_input_attempt(dlv_in)[:3]
    assert [e for e in evs_fi if e["type"] == "input_resolved"][0]["reason"].find("partly typed") >= 0 and sc_fi.request_id is None
    assert "partly typed" in [e for e in faulting_input_attempt({"accepted": True, "input_nonce": "n-1", "text": "Secret", "submitted": False, "callback_in_flight": False, "callback_ran": True})[0] if e["type"] == "input_resolved"][0]["reason"]


def test_snc_replay_at_restored_menu_rollback_serials_and_advance_menu_recheck() -> None:
    from shim_spec_helpers import (
        advance_called_screen_refusal,
        modal_engine,
        nvl_environment,
        rewind_pipeline,
    )

    def _replay_at(rec_v: int, *, pre_sets: Any = None, pre_res: Any = None, pol: Any = None, cur: bool = True) -> tuple[list[Any], list[Any]]:
        ns, evs, cls, _, ctx = rewind_pipeline()
        load_shim_functions("_vnf_guidance", "_vnf_text", namespace=ns)
        ns["renpy"].exports.roll_forward_info = lambda: rec_v
        rt = ns["_vnf_runtime"]
        rt.active_menu_serial, rt.timeline_serial = 7, 3
        rt._vnf_choice_pre_sets, rt._vnf_choice_pre_resolve_steps = dict(pre_sets or {}), dict(pre_res or {})
        rows = [{"index": 1, "label": "Ask about the road"}, {"index": 2, "label": "Leave"}]
        if pol is not None:
            rows[0]["_choice_policy"] = pol
        ns["_vnf_current_menu_context"] = [{"native_input": (7, 3 if cur else 2, ctx, 1, (), None), "choices": rows, "value_map": {1: 0, 2: 1}, "pre_sets": {}}]
        ns["_vnf_cmd_replay"]("replay", {"nonce": "forward"})
        ns["_vnf_execute_native_action_once"]()
        return evs, cls

    ev_ok, cl_ok = _replay_at(1)
    assert len(cl_ok) == 1 and ev_ok[-1]["success"] is True
    for kw_s in ({"pre_sets": {1: [("at", "friendly")]}}, {"pre_res": {1: [{"label": "Friendly"}]}}, {"pol": {"source": "adapter_promoted", "pre_sets": (("at", "friendly"),)}}):
        ev_rf, cl_rf = _replay_at(0, **kw_s)
        assert cl_rf == [] and ev_rf[-1]["reason"] == "replay_skips_choice_setup"
    ev_un, cl_un = _replay_at(5)
    assert cl_un == [] and ev_un[-1]["reason"] == "replay_choice_unavailable"
    ev_nc, cl_nc = _replay_at(5, pre_sets={1: [("at", "friendly")]}, cur=False)
    assert len(cl_nc) == 1 and ev_nc[-1]["success"] is True

    ns_rc, evs_rc, cls_rc, _, ctx_rc = rewind_pipeline()
    load_shim_functions("_vnf_guidance", "_vnf_text", namespace=ns_rc)
    ns_rc["renpy"].exports.roll_forward_info = lambda: 0
    rt_rc = ns_rc["_vnf_runtime"]
    rt_rc.active_menu_serial, rt_rc.timeline_serial = 7, 3
    rt_rc._vnf_choice_pre_sets, rt_rc._vnf_choice_pre_resolve_steps = {}, {}
    ns_rc["_vnf_current_menu_context"] = [None]
    ns_rc["_vnf_cmd_replay"]("replay", {"nonce": "forward"})
    rt_rc._vnf_choice_pre_sets = {1: [("at", "friendly")]}
    ns_rc["_vnf_current_menu_context"][0] = {"native_input": (7, 3, ctx_rc, 1, (), None), "choices": [{"index": 1, "label": "Ask"}], "value_map": {1: 0}, "pre_sets": {}}
    ns_rc["_vnf_execute_native_action_once"]()
    assert cls_rc == [] and evs_rc[-1]["reason"] == "replay_skips_choice_setup"

    for pre_fw, ref_fw in (({1: [("at", "friendly")]}, True), ({}, False)):
        e_fw = modal_engine()
        try:
            rt_btn = e_fw.add("quick_menu", label="Forward")
            rf_cls = type("RollForward", (), {"__call__": lambda _sf, _c=e_fw.calls: (_c.append("rolled forward"), 0)[1]})
            e_fw.ns["renpy"].store.RollForward = rf_cls
            e_fw.ns["renpy"].end_interaction = lambda v, _c=e_fw.calls: _c.append(("ended", v))
            rt_btn.child.action = rf_cls()
            exec_shim_nodes(shim_nodes(*(nm for nm in ("_vnf_guidance", "_vnf_text", "_vnf_replay_refusal", "_vnf_menu_is_current", "_vnf_is_sequence") if nm not in e_fw.ns)), e_fw.ns)
            e_fw.ns["renpy"].exports.roll_forward_info = lambda: 0
            rt_f = e_fw.ns["_vnf_runtime"]
            rt_f.active_menu_serial, rt_f.timeline_serial = 7, 3
            rt_f._vnf_choice_pre_sets, rt_f._vnf_choice_pre_resolve_steps = dict(pre_fw), {}
            e_fw.ns["_vnf_current_menu_context"] = [{"native_input": (7, 3, e_fw.p.contexts[-1], 1, (), None), "choices": [{"index": 1, "label": "Ask"}], "value_map": {1: 0}, "pre_sets": {}}]
            e_fw.publish()
            e_fw.act("quick_menu:Forward")
            fin_fw = [r for r in e_fw.p.events if r.get("nonce") == "owned-act" and "success" in r][-1]
            assert (e_fw.calls == [] and fin_fw["reason"] == "replay_skips_choice_setup") if ref_fw else (e_fw.calls == ["rolled forward", ("ended", 0)] and fin_fw["success"] is True)
        finally:
            e_fw.p.bridge._durability.close()


def test_snc_rollback_serial_counting_nvl_unwind_rollforward_and_advance_menu_recheck() -> None:
    from shim_spec_helpers import advance_called_screen_refusal, nvl_environment

    for abn in (False, True):
        for r_nm in ("RestartContext", "RestartTopContext"):
            for qd in (False, True):
                rst_e = type(r_nm, (BaseException,), {})
                gm_rb = NS(after_rollback=False, **{r_nm: rst_e})
                bnds: list[str] = []
                ns_rb = load_shim_functions("_vnf_rollback_wrapper", "_vnf_observe_rollback_resume", namespace={"renpy": NS(game=gm_rb), "vnf_player": NS(enabled=True), "_vnf_original_rollback": lambda _g=gm_rb, _r=rst_e, **kw: (setattr(_g, "after_rollback", kw["abnormal"]), (_ for _ in ()).throw(_r())), "_vnf_is_renpy6": False, "_vnf_sys_mod": NS(modules={}, _vnf_rollback_pending=[False]), "_vnf_rollback_resume_seen": [False], "_vnf_finish_rollback_resume": lambda _b=bnds: _b.append("rollback")})
                for _ in range(2):
                    with pytest.raises(rst_e):
                        ns_rb["_vnf_rollback_wrapper"](abnormal=abn)
                    if not qd:
                        ns_rb["_vnf_observe_rollback_resume"]()
                        gm_rb.after_rollback = False
                ns_rb["_vnf_observe_rollback_resume"]()
                assert bnds == ["rollback", "rollback"] and ns_rb["_vnf_runtime"].rollback_serial == 2

    for r_nm in ("RestartContext", "RestartTopContext"):
        for ent_ab in (False, True):
            ns_nv, psh_nv, st_nv, ch_nv, _ = nvl_environment()
            rst_nv = type(r_nm, (BaseException,), {})
            setattr(ns_nv["renpy"].game, r_nm, rst_nv)
            ns_nv["_vnf_sys_mod"].modules = {}
            ns_nv.update(load_shim_functions("_vnf_rollback_wrapper", namespace=dict(ns_nv, _vnf_original_rollback=lambda _st=st_nv, _ns=ns_nv, _r=rst_nv, **kw: (setattr(_st, "nvl_list", [("Old", "one")]), setattr(_ns["renpy"].game, "after_rollback", kw["abnormal"]), (_ for _ in ()).throw(_r())), _vnf_is_renpy6=False)))
            st_nv.NVLCharacter.do_display = lambda _sf, w, wt, _st=st_nv, _ns=ns_nv: (_st.nvl_list.append((w, wt)), setattr(_ns["renpy"].game, "after_rollback", False), _ns["_vnf_flush_nvl_entries"]("disp"), _ns["_vnf_rollback_wrapper"](abnormal=False))
            ns_nv["_vnf_install_nvl_display_tracker"]()
            ch_nv.do_add(None, "Current line")
            ns_nv["renpy"].game.after_rollback = ent_ab
            with pytest.raises(rst_nv):
                ch_nv.do_display(None, "Current line")
            ns_nv["_vnf_flush_nvl_entries"]("after")
            assert [r["text"] for r in psh_nv] == ["Current line"]

    for fwd in (False, True):
        res_f: list[bool] = []
        ns_f = load_shim_functions("_vnf_observe_rollback_resume", namespace={"vnf_player": NS(enabled=True), "_vnf_is_renpy6": False, "renpy": NS(game=NS(after_rollback=True, log=NS(rolled_forward=False))), "_vnf_runtime": NS(rollforward_resume_pending=fwd, rollback_serial=0 if fwd else 1, rollback_observed_serial=0), "_vnf_sys_mod": NS(_vnf_rollback_pending=[False]), "_vnf_rollback_resume_seen": [False], "_vnf_finish_rollback_resume": lambda _r=res_f: _r.append(True)})
        ns_f["_vnf_observe_rollback_resume"]()
        assert res_f == ([] if fwd else [True])

    ran_ar, res_ar, cch_ar = [], [], {}
    ns_ar = load_shim_functions("_vnf_execute_native_action_once", "_vnf_queue_native_command", namespace={"vnf_player": NS(enabled=True), "_vnf_story_advance_block_reason": lambda: {"success": False, "reason": "choice_active", "error": "A choice request is active; use act()."}, "_vnf_client": NS(push_event_sync=res_ar.append), "_vnf_remember_command_result": lambda n, e: cch_ar.update({n: e}), "renpy": NS(run=ran_ar.append)})
    ns_ar["_vnf_presented_say"] = lambda: {"shown_serial": 1}
    ns_ar["_vnf_queue_native_command"]("advance", {"nonce": "adv-race"}, object(), kind="advance")
    ns_ar["_vnf_execute_native_action_once"]()
    assert ran_ar == [] and res_ar[0]["reason"] == "choice_active" and cch_ar["adv-race"] == res_ar[0]

    use_w = "A call_screen interaction is active; <use act()> on a visible control."
    wait_w = "A called screen is waiting with no control to use yet; <wait()> if it may go on by itself, or <use rewind()>."
    for rws_c, exp_w in (([{"screen": "_timed_choice", "type": "other", "disabled": False}], use_w), ([{"screen": "hud", "type": "choice", "disabled": False}], use_w), ([], wait_w), ([{"screen": "quick_menu", "type": "nav", "disabled": False}], wait_w), ([{"screen": "_focus_list", "type": "other", "disabled": False, "action_names": ["Rollback"]}], wait_w), ([{"screen": "_focus_list", "type": "choice", "disabled": False, "action_names": ["Return"]}], use_w)):
        assert advance_called_screen_refusal(rws_c)["error"] == exp_w


def test_snc_cancelled_cancel_action_executed_object() -> None:
    import ast as py_ast
    from shim_spec_helpers import (
        IgnoreEvent,
        SayBehavior,
        hover_setup,
        shim_ast_calls,
        shim_ast_owner,
        shim_ast_parents,
    )
    from vnflight.action_outcome import action_not_executed, action_verdict
    from vnflight.shim_schema import reason_category
    def _cancel(pending: Any = None, click: Any = None, back: Any = None) -> tuple[list[Any], list[Any]]:
        pub, bks = [], []
        rt = NS(_vnf_native_action_queue=object(), click_render_pending=None, target_hover_claim=None, suspended_target_hovers=[], _vnf_native_menu_entries=[], _vnf_pending_click=click, _vnf_pending_click_action=None, native_command_pending=pending, _vnf_back_pending=back, action_binding_counts={}, timeline_serial=1)
        stbs = {"_VNF_NATIVE_DICT_TYPE": dict, "_VNF_NATIVE_LIST_TYPE": list, "_vnf_runtime": rt, "_vnf_client": NS(push_event=None), "renpy": NS(config=NS(skipping=None)), "_vnf_publish_command_result": lambda _n, ev, deliver=None: pub.append(ev), "_vnf_publish_back_result": lambda _ok, err=None, **kw: bks.append(dict(kw, error=err)), "_vnf_command_causal_boundaries": {}}
        ns_c = load_shim_functions("_vnf_cancel_unexecuted_native_actions", "_vnf_finish_native_command", "_vnf_receipt", "_vnf_refusal", namespace=dict(stbs))
        ns_c.update(stbs)
        ns_c["_vnf_cancel_unexecuted_native_actions"]("a rollback")
        return pub, bks

    for knd, nm in (("rollback", "rewind"), ("rollforward", "replay"), ("advance", "advance"), ("skip", "skip_toggle"), ("located_click", "start")):
        (rcp,), _ = _cancel({"name": nm, "nonce": "n1", "kind": knd, "phase": "queued", "action": object(), "label": "x", "screen": "s"})
        assert rcp["reason"] == "timeline_superseded" and action_not_executed(dict(rcp, delivery="sent", transaction_state="failed"))
    assert _cancel({"name": "rewind", "nonce": "n1", "kind": "rollback", "phase": "executing", "action": object()})[0] == []
    (rcp_lh,), _ = _cancel({"name": "start", "nonce": "n1", "kind": "located_click", "phase": "queued", "action": object(), "label": "x", "screen": "s"}, click={"nonce": None, "label": "x", "screen": "s", "_target_activation": {"hover_owned": True}})
    assert rcp_lh["mutation_may_have_applied"] is True and action_verdict(dict(rcp_lh, delivery="sent", transaction_state="failed")).kind == "unconfirmed"
    (rcp_ah,), _ = _cancel(click={"nonce": "a1", "label": "x", "screen": "s", "_target_activation": {"hover_owned": True}})
    assert rcp_ah["target_hovered"] is True and rcp_ah["retry_safe"] is False
    _, bks_c = _cancel(back={"phase": "queued", "nonce": "b1"})
    assert bks_c == [{"reason": "timeline_superseded", "error": "Queued back was cancelled by a rollback."}]

    tree = parse_shim_python()
    parents = shim_ast_parents(tree)
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Call) and isinstance(node.func, py_ast.Attribute) and node.func.attr in ("push_event", "push_event_sync") and node.args:
            ev = node.args[0]
            if isinstance(ev, py_ast.Call) and getattr(ev.func, "id", None) == "_vnf_receipt":
                cmd_kw = {kw.arg: kw.value for kw in ev.keywords if kw.arg}.get("command")
                ow = shim_ast_owner(node, parents) or ""
                assert not (isinstance(cmd_kw, py_ast.Constant) and cmd_kw.value == "act" and not ow.startswith(("_vnf_cmd_", "_vnf_queue_")))

    for fn_n, rsn_n in (("_vnf_execute_native_action_once", "replaced_before_execution"), ("_vnf_execute_button_observation", "button_observation_failed"), ("_vnf_finish_observation", "observation_preparation_failed"), ("_vnf_prepare_pre_resolve_steps", "native_setup_interrupted"), ("_vnf_abandon_click_render", "click_render_unconfirmed")):
        fn_nd = function_node(tree, fn_n)
        assert shim_ast_calls(fn_nd, "_vnf_publish_command_result") and repr(rsn_n) in py_ast.unparse(fn_nd)

    for chg_h, rsn_h in (("disabled", None), ("binding", "binding_changed")):
        p_h = hover_setup()
        try:
            orig_a = p_h.owner.child.action
            p_h.owner.child.hovered = lambda _p=p_h, _c=chg_h, _o=orig_a: (_p.effects.append("hover"), setattr(_p.owner.child, "sensitive", False) if _c == "disabled" else setattr(_o, "callable", lambda: None), None)[-1]
            p_h.queue()
            p_h.ns["_vnf_execute_native_action_once"]()
            p_h.frame()
            p_h.ns["_vnf_execute_native_action_once"]()
            (rcp_h,) = p_h.ending()
            assert rcp_h["target_hovered"] is True and rcp_h["mutation_may_have_applied"] is True and (rsn_h is None or rcp_h["reason"] == rsn_h) and reason_category(rcp_h["reason"]) == "refused"
        finally:
            p_h.e.p.bridge._durability.close()


def test_snc_cancelled_hover_setup_queue_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    from shim_spec_helpers import (
        IgnoreEvent,
        SayBehavior,
        hover_setup,
        shim_ast_calls,
        shim_ast_owner,
        shim_ast_parents,
    )

    p_nh = hover_setup()
    try:
        p_nh.owner.child.hovered = None
        p_nh.queue()
        p_nh.owner.child.sensitive = False
        p_nh.frame()
        p_nh.ns["_vnf_execute_native_action_once"]()
        (rcp_nh,) = p_nh.ending()
        assert rcp_nh["execution_applied"] is False and "mutation_may_have_applied" not in rcp_nh
    finally:
        p_nh.e.p.bridge._durability.close()

    holder: dict[str, Any] = {}
    with monkeypatch.context() as mp:
        mp.setattr(SayBehavior, "event", lambda self, ev, x, y, _st, _h=holder: (self.calls.append((ev, x, y)), (_ for _ in ()).throw(IgnoreEvent()) if (_h["pf"].using_afm_enable and _h["pf"].afm_enable and not _h["pf"].afm_after_click and (setattr(_h["pf"], "afm_enable", False) or True)) else True)[1])
        p_dm = dismiss_environment()
        holder["pf"] = pf_dm = p_dm.renpy.game.preferences
        pf_dm.using_afm_enable = pf_dm.afm_enable = True
        pf_dm.afm_after_click = False
        (row_dm,) = p_dm.rows()
        assert row_dm["_action_obj"]() is True and len(p_dm.widget.calls) == 1 and pf_dm.afm_enable is True


def test_snc_static_variable_reasons_live_refusals_and_named_failure_receipts() -> None:
    import ast as py_ast
    from shim_spec_helpers import shim_ast_owner, shim_ast_parents
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES, reason_category, reasons_in

    code_re = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)+$")
    rsn_re = re.compile(r"(^|_)(reason|error|refusal)s?$")
    not_rcp = {"_vnf_require_shim_api", "_vnf_pause_dismiss_reason", "frame_wait_reason"}
    ref_srcs = ("_vnf_slider_live", "_vnf_slider_facts", "_vnf_key_consumer", "_vnf_key_scan_prepare", "_vnf_binding_policy_refusal")

    def _consts(nd: Any) -> Any:
        if isinstance(nd, py_ast.Constant) and isinstance(nd.value, str) and code_re.match(nd.value):
            yield nd.value
        elif isinstance(nd, py_ast.IfExp):
            yield from _consts(nd.body)
            yield from _consts(nd.orelse)
        elif isinstance(nd, py_ast.BoolOp):
            for v in nd.values:
                yield from _consts(v)

    def _fn_rets(fn: Any, pos: set[int] | None = None) -> Any:
        for nd in py_ast.walk(fn):
            if isinstance(nd, py_ast.Return) and nd.value is not None:
                if isinstance(nd.value, py_ast.Tuple):
                    for idx, el in enumerate(nd.value.elts):
                        if pos is None or idx in pos:
                            yield from _consts(el)
                elif pos is None:
                    yield from _consts(nd.value)

    tree = parse_shim_python()
    parents = shim_ast_parents(tree)
    funcs = {n.name: n for n in py_ast.walk(tree) if isinstance(n, py_ast.FunctionDef)}
    unpacked: dict[str, set[int]] = {}
    for nd in py_ast.walk(tree):
        if isinstance(nd, py_ast.Assign) and isinstance(nd.value, py_ast.Call) and isinstance(nd.value.func, py_ast.Name):
            for tgt in nd.targets:
                if isinstance(tgt, py_ast.Tuple):
                    for idx, el in enumerate(tgt.elts):
                        if isinstance(el, py_ast.Name) and rsn_re.search(el.id):
                            unpacked.setdefault(nd.value.func.id, set()).add(idx)
    found: dict[str, int] = {}

    def _note(vals: Any, nd: Any, src: str | None) -> None:
        if src not in not_rcp and shim_ast_owner(nd, parents) not in not_rcp:
            for v in vals:
                found.setdefault(v, nd.lineno)

    for nd in py_ast.walk(tree):
        if isinstance(nd, py_ast.Assign):
            for tgt in nd.targets:
                if isinstance(tgt, py_ast.Name) and rsn_re.search(tgt.id):
                    _note(_consts(nd.value), nd, None)
                elif isinstance(tgt, py_ast.Subscript) and isinstance(tgt.slice, py_ast.Constant) and tgt.slice.value in ("error", "reason"):
                    _note(_consts(nd.value), nd, None)
                elif isinstance(tgt, py_ast.Tuple) and isinstance(nd.value, py_ast.Tuple):
                    for el, vl in zip(tgt.elts, nd.value.elts):
                        if isinstance(el, py_ast.Name) and rsn_re.search(el.id):
                            _note(_consts(vl), nd, None)
        elif isinstance(nd, py_ast.Call) and isinstance(nd.func, py_ast.Attribute) and nd.func.attr == "append" and isinstance(nd.func.value, py_ast.Name) and rsn_re.search(nd.func.value.id) and nd.args:
            _note(_consts(nd.args[0]), nd, None)
    for nm, fn in funcs.items():
        if nm in unpacked:
            _note(_fn_rets(fn, unpacked[nm]), fn, nm)
        elif rsn_re.search(nm) or nm in ref_srcs:
            _note(_fn_rets(fn), fn, nm)

    assert not {r: ln for r, ln in found.items() if r not in ACTION_REASON_CATEGORIES}
    for exp_r in ("binding_changed", "hyperlink_frame_timeout", "target_activation_frame_timeout", "unknown_key_routing", "slider_scope_changed", "drag_grab_lost"):
        assert exp_r in found

    live_vals: set[str] = set()
    for nm in ("_vnf_live_button_action", "_vnf_live_alternate_action", "_vnf_live_key_action", "_vnf_live_drag_click"):
        for nd in py_ast.walk(funcs[nm]):
            if isinstance(nd, py_ast.Call) and isinstance(nd.func, py_ast.Attribute) and nd.func.attr == "append" and getattr(nd.func.value, "id", None) == "refusal":
                live_vals.update(_consts(nd.args[0]))
            if isinstance(nd, py_ast.Assign) and any(getattr(t, "id", None) == "reason" for t in nd.targets):
                live_vals.update(_consts(nd.value))
    for nm in ref_srcs:
        live_vals.update(_fn_rets(funcs[nm], {1, 2} if nm not in ("_vnf_binding_policy_refusal", "_vnf_key_scan_prepare") else None))
    live_vals.discard("drag_click")
    assert live_vals and not (live_vals - reasons_in("refused"))

    offenders = []
    for nd in py_ast.walk(tree):
        if isinstance(nd, py_ast.Call) and isinstance(nd.func, py_ast.Name):
            kws = {kw.arg: kw.value for kw in nd.keywords}
            succ = kws.get("success")
            fld = (isinstance(succ, py_ast.Constant) and succ.value is False) or (nd.func.id in ("_vnf_finish_native_command", "report_execution") and nd.args and isinstance(nd.args[0], py_ast.Constant) and nd.args[0].value is False)
            if fld and "reason" not in kws and nd.func.id != "_vnf_refusal" and None not in kws:
                offenders.append((nd.lineno, shim_ast_owner(nd, parents), nd.func.id))
    assert offenders == []
    fn_bk = funcs["_vnf_publish_back_result"]
    nms_bk = [a.arg for a in fn_bk.args.args]
    assert reason_category(fn_bk.args.defaults[nms_bk.index("reason") - len(nms_bk)].value) == "failed"


def test_snc_back_result_phases_abandoned_click_render_start_checks_and_owner_veto() -> None:
    from vnflight.action_outcome import action_verdict

    def _run_back_res(state_in: dict[str, Any] | None, **kw: Any) -> list[dict[str, Any]]:
        pub: list[dict[str, Any]] = []
        rt = NS(_vnf_back_pending=state_in, _vnf_native_action_queue=None, action_binding_counts={})
        stbs = {
            "_vnf_runtime": rt,
            "_VNF_NATIVE_DICT_TYPE": dict,
            "_vnf_client": NS(_queue_post=lambda *_a, **_k: "item"),
            "_vnf_publish_command_result": lambda _n, ev, deliver=None, retried=False: (pub.append(ev), deliver(ev) if deliver else "item")[1],
        }
        ns_br = load_shim_functions("_vnf_publish_back_result", "_vnf_receipt", namespace=dict(stbs))
        ns_br.update(stbs)
        ns_br["_vnf_publish_back_result"](False, "x", **kw)
        return pub

    assert _run_back_res(None) == []
    pre_ev = {"type": "command_result", "command": "back", "reason": "kept_final"}
    assert _run_back_res({"nonce": "b0", "instance_id": "i", "reset_generation": 1, "phase": "queued", "action": object(), "final_event": pre_ev}) == [pre_ev]
    (q_ev,) = _run_back_res({"nonce": "b1", "instance_id": "i", "reset_generation": 1, "phase": "queued", "action": object()}, reason="replaced_before_execution")
    assert q_ev["reason"] == "replaced_before_execution" and q_ev["execution_applied"] is False and action_verdict(dict(q_ev, delivery="sent", transaction_state="failed")).kind == "refused"
    (d_ev,) = _run_back_res({"nonce": "b2", "instance_id": "i", "reset_generation": 1, "phase": "executed", "action": object()})
    assert d_ev["execution_applied"] is True
    (x_ev,) = _run_back_res({"nonce": "b3", "instance_id": "i", "reset_generation": 1, "phase": "executing", "action": object()})
    assert x_ev["reason"] == "back_not_completed" and x_ev["outcome_unconfirmed"] is True and x_ev["retry_safe"] is False and "execution_applied" not in x_ev

    pub_ab: list[Any] = []
    cl_ab = NS(_closed=False, push_event=lambda _ev, return_item=False: "item")
    rt_ab = NS(click_render_pending={"nonce": "a1", "client": cl_ab, "render_loss_reason": "scope_lost"}, action_binding_counts={})
    stbs_ab = {"_vnf_runtime": rt_ab, "_vnf_client": cl_ab, "vnf_player": NS(enabled=True), "_VNF_NATIVE_DICT_TYPE": dict, "_vnf_publish_command_result": lambda n, ev, deliver=None, retried=False: (pub_ab.append((n, retried, deliver(ev))), "item")[1]}
    ns_ab = load_shim_functions("_vnf_abandon_click_render", "_vnf_receipt", namespace=dict(stbs_ab))
    ns_ab.update(stbs_ab)
    ns_ab["_vnf_abandon_click_render"]("scope_lost")
    assert pub_ab == [("a1", True, "item")] and rt_ab.click_render_pending is None

    for mm_s, hl_s, rsn_s in ((False, True, "not_at_main_menu"), (True, False, "start_label_unavailable")):
        psh_s: list[Any] = []
        stbs_s = {"renpy": NS(store=NS(main_menu=mm_s), game=NS(contexts=[NS(info=None)]), exports=NS(has_label=lambda _l, _h=hl_s: _h)), "_vnf_runtime": NS(action_binding_counts={}), "_VNF_NATIVE_DICT_TYPE": dict, "_vnf_flow_command_refusal": lambda *_a: None, "_vnf_log": lambda *_a: None, "_vnf_text": str, "_vnf_client": NS(push_event=psh_s.append)}
        ns_s = load_shim_functions("_vnf_cmd_start", "_vnf_receipt", "_vnf_refusal", namespace=dict(stbs_s))
        ns_s.update(stbs_s)
        ns_s["_vnf_cmd_start"]("start", {"label": "missing"})
        assert psh_s[0]["reason"] == rsn_s and psh_s[0]["execution_applied"] is False

    pub_pc: list[Any] = []
    stbs_pc = {"_VNF_NATIVE_DICT_TYPE": dict, "_vnf_request": NS(action_nonce="n1", choice_attempt=None), "_vnf_runtime": NS(action_binding_counts={}), "_vnf_finish_choice_attempt": lambda _at, _ok, err, resolution=None: err, "_vnf_publish_command_result": lambda _n, ev, deliver=None: pub_pc.append(ev), "_vnf_client": NS(push_event=None)}
    ns_pc = load_shim_functions("_vnf_report_pending_choice", "_vnf_receipt", namespace=dict(stbs_pc))
    ns_pc.update(stbs_pc)
    ns_pc["_vnf_report_pending_choice"](False, "The choice request ended.")
    ns_pc["_vnf_request"].action_nonce = "n2"
    ns_pc["_vnf_report_pending_choice"](True, None)
    assert pub_pc[0]["reason"] == "choice_not_selected" and "reason" not in pub_pc[1]

    for has_ms, exp_conf in ((False, True), (True, False)):
        ns_io = load_shim_functions("_vnf_interaction_owner", namespace={"renpy": NS(store=NS(main_menu=False), exports=NS(get_screen=lambda nm, _m=has_ms: object() if _m and nm == "preferences" else None)), "_VNF_NATIVE_DICT_TYPE": dict, "_vnf_suspend_foreign_menu": lambda: None, "_vnf_has_modal_overlay": lambda: None, "_vnf_has_transient_custom_screen": lambda: None, "_vnf_current_menu_context": [None], "_vnf_autoskip": NS(pause_reasons=set()), "_vnf_request": NS(request_id=None, is_input=False), "_vnf_title_showing": lambda: False, "_vnf_is_generic_game_menu_showing": lambda **_k: True, "_vnf_get_showing_screens": lambda: [], "_vnf_screen_input_snapshot": lambda: ([],), "_vnf_overlay_screens": set(), "_vnf_passive_overlay_screens": set()})
        ow_io = ns_io["_vnf_interaction_owner"]()
        assert ow_io["confirmation_screen"] is exp_conf and bool(ow_io.get("ambiguous_menu")) is exp_conf

    ctx_av = object()
    p_tok, s_tok = {"id": "p1"}, {"shown_serial": 3}
    for kind_o, cur_p, cur_s, exp_r in (("pause", p_tok, None, None), ("pause", {"id": "p2"}, None, "advance_pause_ended"), ("say", None, s_tok, None), ("say", None, {"shown_serial": 3}, "advance_dialogue_changed")):
        res_av: list[Any] = []
        act_av = lambda: True
        pend_av = {"name": "advance", "nonce": "adv-1", "kind": "advance", "phase": "queued", "action": act_av, "advance_context": ctx_av, "advance_timeline": 1, "pause_owner": p_tok if kind_o == "pause" else None, "say_owner": s_tok if kind_o == "say" else None, "say_shown_serial": 3}
        stbs_av = {"vnf_player": NS(enabled=True), "_vnf_runtime": NS(_vnf_native_action_queue=act_av, native_command_pending=pend_av, timeline_serial=1, _vnf_back_pending=None, _vnf_pending_click=None, _vnf_pending_click_action=None, action_binding_counts={}), "renpy": NS(game=NS(context=lambda: ctx_av, JumpOutException=type("J", (BaseException,), {})), display=NS(focus=NS(focus_list=[])), end_interaction=lambda _v: None), "_vnf_story_advance_block_reason": lambda: None, "_vnf_current_pause": lambda _cp=cur_p: _cp, "_vnf_presented_say": lambda _cs=cur_s: _cs, "_vnf_deliver_advance": lambda _a, **_k: ("ok", True), "_vnf_release_rewind_hold": lambda *_a: None, "_vnf_note_shim_advance": lambda *_a: None, "_vnf_finish_native_command": lambda ok=False, err=None, **kw: res_av.append(dict(kw, success=ok, error=err)), "_vnf_EndInteraction": type("E", (BaseException,), {}), "_VNF_CONTROL_EXCEPTIONS": (), "_VNF_NATIVE_LIST_TYPE": list, "_VNF_NATIVE_DICT_TYPE": dict, "_vnf_shim_resolved_flag": [False], "_vnf_current_menu_context": [None], "_vnf_clock": lambda: 1.0}
        ns_av = load_shim_functions("_vnf_execute_native_action_once", "_vnf_refusal", namespace=dict(stbs_av))
        ns_av.update(stbs_av)
        ns_av["_vnf_execute_native_action_once"]()
        assert (res_av[0]["success"] is True) if exp_r is None else (res_av[0]["reason"] == exp_r)


def _make_shim_bridge_client() -> Any:
    import os
    import time
    import uuid

    node, = shim_nodes(classes=("VNFBridgeClient",))
    ns: dict[str, Any] = {
        "os": os,
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "dict": type("RevertableDict", (dict,), {}),
        "_vnf_log": lambda _msg: None,
    }
    exec_shim_nodes([node], ns)
    cl = ns["VNFBridgeClient"](NS(enabled=True))
    cl.slot_id = 1
    cl._delivery_retry_delay = 0.001
    cl._delivery_status_interval = 0.01
    return cl


def _close_shim_bridge_client(cl: Any) -> None:
    cl._closed = True
    for cond in (cl._outbox_condition, cl._screenshot_outbox_condition):
        with cond:
            cond.notify_all()
    cl._outbox_worker_thread.join(2)
    cl._screenshot_worker_thread.join(2)
    assert not cl._outbox_worker_thread.is_alive()


@pytest.fixture
def shim_client() -> Any:
    cl = _make_shim_bridge_client()
    yield cl
    _close_shim_bridge_client(cl)


def test_snc_outbox_request_freeze_encoding_containment_wakeup_and_motion_gate(
    shim_client: Any,
) -> None:
    rows_fr, posted_fr = [{"label": "Continue", "index": 1}], []
    orig_queue_post = shim_client._queue_post
    shim_client._queue_post = lambda path, data, **_kw: posted_fr.append((path, data))
    assert shim_client.push_request("choice_request", req_id="frozen", choices=rows_fr, extra={"flags": {"a", "b"}}) == "frozen"
    rows_fr[0]["label"] = "Changed after enqueue"
    assert posted_fr[0][0] == "/request" and posted_fr[0][1]["choices"][0]["label"] == "Continue"
    assert isinstance(posted_fr[0][1]["extra"]["flags"], str)
    shim_client._queue_post = orig_queue_post

    cyc: list[Any] = []
    cyc.append(cyc)
    sent_enc: list[tuple[str, dict[str, Any]]] = []
    good_done = threading.Event()
    shim_client._post = lambda path, row, timeout=2, **_kw: (
        sent_enc.append((path, dict(row))),
        good_done.set() if row.get("id") == "good" else None,
        {"ok": True},
    )[2]
    assert shim_client.push_request("input_request", req_id="bad", prompt=cyc) is None
    assert shim_client.push_request("input_request", req_id="good", prompt="Name?") == "good"
    assert good_done.wait(2.0)
    assert not any(p == "/request" and r.get("id") == "bad" for p, r in sent_enc)
    assert any(p == "/event" and r.get("reason") == "unserializable_payload" for p, r in sent_enc)
    assert shim_client._transport_suspension is None

    for vis, mot, adm in ((False, False, False), (False, True, False), (True, False, False), (True, True, True)):
        shim_client._cfg.see_visuals, shim_client._cfg.visual_motion = vis, mot
        before_s = shim_client._screenshot_source_serial
        shim_client._queue_screenshot("/event", {"visual": {"motion": {"frame": 1}}})
        assert shim_client._screenshot_source_serial == before_s + int(adm)

    shim_client._closed = True
    for cv_old in (shim_client._outbox_condition, shim_client._screenshot_outbox_condition):
        with cv_old:
            cv_old.notify_all()
    shim_client._outbox_worker_thread.join(2)
    shim_client._screenshot_worker_thread.join(2)
    shim_client._closed = False
    drag_w, out_w, deliv = threading.Event(), threading.Event(), threading.Event()

    class _WakeCond(threading.Condition):
        def wait(self, timeout: float | None = None) -> bool:
            (drag_w if threading.current_thread().name == "test-drag" else out_w).set()
            return super().wait(timeout)

    shim_client._outbox_condition = cv_new = _WakeCond()
    competing = threading.Thread(
        target=lambda: (cv_new.acquire(), [cv_new.wait() for _ in iter(lambda: shim_client._closed, True)], cv_new.release()),
        name="test-drag",
    )
    competing.start()
    assert drag_w.wait(1)
    shim_client._post = lambda *_a, **_kw: deliv.set() or {"ok": True}
    shim_client._outbox_worker_thread = threading.Thread(target=shim_client._outbox_worker, name="test-outbox")
    shim_client._outbox_worker_thread.start()
    try:
        assert out_w.wait(1)
        shim_client._queue_post("/event", {"type": "command_result", "nonce": "wake-both"})
        assert deliv.wait(1)
    finally:
        shim_client._closed = True
        with cv_new:
            cv_new.notify_all()
        competing.join(2)


def _retire_shim_runtime(cl: Any, items: list[Any]) -> Any:
    cl._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else None
    cl._closed = True
    with cl._outbox_condition:
        cl._outbox_condition.notify_all()
    cl._outbox_worker_thread.join(2)
    cl._closed = False
    cl._engine_thread = None
    for item in items:
        if isinstance(item, dict):
            row = dict(item)
            cl._queue_post(row.pop("path", "/event"), row)
        else:
            cl._queue_post("/event", {"type": "narration", "text": item})
    cl._closed = True
    return cl


def _spawn_successor_shim_runtime(old: Any, story_budget: int | None = None) -> tuple[Any, list[dict[str, Any]]]:
    ns = type(old).__init__.__globals__
    cls: Any = type(old)
    if story_budget is not None:
        policies = dict(cls.DELIVERY_POLICIES, story=dict(cls.DELIVERY_POLICIES["story"], budget=story_budget))
        cls = type("Budgeted", (cls,), {"DELIVERY_POLICIES": policies})
    ns["_vnf_old_client"] = old
    cfg = NS(enabled=False)
    try:
        new_cl = cls(cfg)
    finally:
        ns.pop("_vnf_old_client", None)
    sent: list[dict[str, Any]] = []
    new_cl.slot_id = old.slot_id
    new_cl._delivery_retry_delay = 0.001
    new_cl._delivery_status_interval = 0.01
    new_cl._post = lambda path, row, timeout=2: ({"ok": True} if path == "/transport" else (sent.append(dict(row)) or {"ok": True}))
    cfg.enabled = True
    return new_cl, sent


def test_snc_restart_ending_handover_and_progress_story_budget(
    shim_client: Any,
) -> None:
    def _drain_started(new_cl: Any, sent_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        done_ev = threading.Event()
        orig_post = new_cl._post
        new_cl._post = lambda path, row, timeout=2: (
            orig_post(path, row, timeout=timeout),
            done_ev.set() if row.get("type") == "game_started" else None,
            {"ok": True},
        )[2]
        new_cl._queue_post("/event", {"type": "game_started"})
        assert done_ev.wait(2.0)
        return [r for r in sent_rows if r["type"] != "game_started"]

    c1 = _make_shim_bridge_client()
    try:
        old1 = _retire_shim_runtime(c1, ["last line", {"type": "ending", "basis": "adapter", "node": "owned_end", "label": "Owned End"}, {"type": "left_to_title"}])
        end_seq = next(it["data"]["_source_seq"] for it in old1._outbox if it["data"]["type"] == "ending")
        new1, sent1 = _spawn_successor_shim_runtime(old1)
        try:
            rows1 = _drain_started(new1, sent1)
        finally:
            _close_shim_bridge_client(new1)
        assert [(r["type"], r.get("text"), r.get("reason"), r.get("count")) for r in rows1] == [
            ("narration", "last line", None, None), ("ending", None, None, None), ("delivery_gap", None, "runtime_restart", 1)
        ]
        assert (rows1[1]["_source_id"], rows1[1]["_source_seq"], rows1[1]["node"]) == (old1._source_id, end_seq, "owned_end") and "late_delivery" not in rows1[1]
    finally:
        _close_shim_bridge_client(c1)

    for old_items, budget, exp_rows in (
        ([{"type": "ending", "basis": "adapter", "node": "owned_end"}, "epilogue line"], 1, [("ending", None, None), ("narration", "epilogue line", None)]),
        ([{"type": "game_started"}, {"type": "mod_loaded"}, {"type": "game_resumed", "reason": "load", "restore_id": "owned-restore"}], None, []),
        ([{"type": "progress_change", "to": "owned_node", "restored": True}], None, []),
        ([{"type": "game_resumed", "reason": "load", "restore_id": "owned-restore"}, {"type": "progress_change", "to": "owned_node"}, "owned line"], None, [("delivery_gap", None, 1)]),
    ):
        cn = _make_shim_bridge_client()
        try:
            old_n = _retire_shim_runtime(cn, list(old_items))
            new_n, sent_n = _spawn_successor_shim_runtime(old_n, story_budget=budget)
            try:
                got_n = _drain_started(new_n, sent_n)
            finally:
                _close_shim_bridge_client(new_n)
            assert [(r["type"], r.get("text"), r.get("count")) for r in got_n] == exp_rows
        finally:
            _close_shim_bridge_client(cn)

    shim_client._closed = True
    with shim_client._outbox_condition:
        shim_client._outbox_condition.notify_all()
    shim_client._outbox_worker_thread.join(2)
    shim_client._closed, shim_client._engine_thread = False, None
    shim_client._outbox.clear()
    shim_client._story_event_items.clear()
    shim_client._republish_events.clear()
    shim_client._story_event_limit = 1
    shim_client._queue_post("/event", {"type": "narration", "text": "owned line"})
    shim_client._queue_post("/event", {"type": "progress_change", "to": "owned_node"})
    assert [(it["data"]["type"], it["delivery_policy"]) for it in shim_client._outbox] == [("narration", "story"), ("progress_change", "observation")]
    prog = shim_client._outbox[-1]
    with shim_client._outbox_condition:
        shim_client._retain_republish(prog["data"], sample=prog["sample"])
    assert [r[2]["to"] for r in shim_client._republish_events] == ["owned_node"]
    shim_client._queue_post("/event", {"type": "user_choice", "label": "Owned pick"})
    assert shim_client._outbox[-1]["data"]["type"] == "delivery_gap"

    shim_client._outbox.clear()
    shim_client._story_event_items.clear()
    shim_client._republish_events.clear()
    shim_client._queue_post("/event", {"type": "progress_change", "to": "owned_node", "restored": True})
    rest_it = shim_client._outbox[-1]
    assert rest_it["delivery_policy"] == "observation" and not shim_client._story_event_items
    shim_client._queue_post("/event", {"type": "progress_change", "to": "owned_next"})
    assert shim_client._outbox[-1]["delivery_policy"] == "story"
    with shim_client._outbox_condition:
        shim_client._retain_republish(rest_it["data"], sample=rest_it["sample"])
    assert shim_client._republish_events == []


def test_snc_load_transfer_watchdog_and_start_jump_reset_ordering() -> None:
    import types
    from shim_spec_helpers import LOAD_TRACE_APPLIED as APPLIED, LOAD_TRACE_RESUME as RESUME, load_pipeline

    ns_ld, events_ld, clock_ld, _, _, _, _ = load_pipeline()
    ns_ld.update(load_shim_functions("_vnf_load_transfer_watchdog", namespace=ns_ld))
    for nm, fn in tuple(ns_ld.items()):
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith("_vnf_"):
            ns_ld[nm] = types.FunctionType(fn.__code__, ns_ld, fn.__name__, fn.__defaults__, fn.__closure__)
    ns_ld["_vnf_clock"] = lambda: clock_ld[0]
    after_blk = NS(block=[NS(name="owned-after-load-1"), NS(name="owned-after-load-callbacks")])
    ns_ld["renpy"].game.script = NS(lookup=lambda lbl: {"_after_load": after_blk}[lbl])
    base_ctx, prompt_ctx = NS(current="owned-after-load-callbacks"), NS(current="owned-prompt")
    with pytest.raises(Exception):
        ns_ld["_vnf_cmd_load"]("load", {"slot": "checkpoint", "nonce": "load-1"})
    ns_ld["renpy"].game.contexts = [base_ctx, prompt_ctx]
    clock_ld[0] += 6.0
    ns_ld["_vnf_load_transfer_watchdog"]()
    assert APPLIED not in events_ld
    ns_ld["renpy"].game.contexts = [base_ctx]
    ns_ld["_vnf_load_transfer_watchdog"]()
    assert APPLIED not in events_ld
    base_ctx.current = "owned-saved-statement"
    ns_ld["_vnf_load_transfer_watchdog"]()
    assert events_ld[:2] == [APPLIED, dict(RESUME, timestamp=6.0)]

    class _JumpStart(Exception):
        pass

    def _start_env(run_fn: Any) -> tuple[Any, list[Any], list[Any], dict[str, Any]]:
        resets: list[Any] = []
        evts: list[Any] = []
        cache: dict[str, Any] = {}
        ns_st = load_shim_functions(
            "_vnf_cmd_start",
            namespace={
                "vnf_player": NS(start_labels=("start",)),
                "renpy": NS(store=NS(main_menu=True, Start=lambda l: l), exports=NS(has_label=lambda _l: True), run=run_fn, game=NS(JumpOutException=_JumpStart)),
                "_VNF_CONTROL_EXCEPTIONS": (_JumpStart,),
                "_vnf_client": NS(reset_bridge=lambda **kw: resets.append(kw) or evts.append("reset"), push_event_sync=evts.append),
                "_vnf_remember_command_result": lambda nonce, row: cache.update({nonce: dict(row)}),
            },
        )
        return ns_st, resets, evts, cache

    ns_f, r_f, e_f, c_f = _start_env(lambda _a: (_ for _ in ()).throw(ValueError("owned start failure")))
    ns_f["_vnf_cmd_start"]("start", {"nonce": "owned-start"})
    assert r_f == [] and e_f == [c_f["owned-start"]]

    ns_r, r_r, e_r, _ = _start_env(lambda _a: None)
    ns_r["_vnf_cmd_start"]("start", {"nonce": "owned-start"})
    assert r_r == [] and e_r[0]["reason"] == "start_not_completed"

    ns_j, r_j, e_j, c_j = _start_env(lambda _a: (_ for _ in ()).throw(_JumpStart("start")))
    with pytest.raises(_JumpStart):
        ns_j["_vnf_cmd_start"]("start", {"nonce": "owned-start"})
    assert r_j == [{"cause_nonce": "owned-start"}] and e_j == ["reset", c_j["owned-start"]] and e_j[1]["success"] is True


def test_snc_native_advance_key_and_mouse_dismissal() -> None:
    class _Ev(NS):
        pass

    def _kb(p: Any, keymap: dict[str, list[str]] | None = None) -> Any:
        rp, rt = p.renpy, p.runtime
        pg = NS(KEYDOWN=2, KEYUP=3, MOUSEBUTTONUP=6, K_SPACE=32, K_RETURN=13, KMOD_SHIFT=1, KMOD_CTRL=64, KMOD_ALT=256, KMOD_META=1024, event=NS(Event=lambda k, **f: _Ev(type=k, **f)))
        rp.game.preferences = NS(using_afm_enable=False, afm_enable=False, afm_after_click=False)
        rp.config.screen_width, rp.config.screen_height = 1280, 720
        p.contexts[0].scene_lists, rp.display.focus = NS(focused=None), NS(argument=None)
        rp.config.keymap = keymap or {"dismiss": ["K_RETURN", "K_SPACE", "mouseup_1"], "button_select": ["K_RETURN", "mouseup_1"]}
        rp.display.core.EVENTNAME = 99
        rp.config.pad_bindings, rp.config.map_pad_event = {"pad_a_press": ["dismiss", "button_select"]}, None

        def _match(ev: Any, key: str) -> bool:
            parts, mods = key.split("_"), set()
            while len(parts) > 1 and parts[0] in ("shift", "ctrl", "alt", "meta", "repeat", "keyup", "keydown"):
                mods.add(parts.pop(0))
            if parts[0] in ("pad", "joy"):
                return False
            if parts[0] == "mouseup":
                return ev.type == pg.MOUSEBUTTONUP and ev.button == int(parts[1])
            if ev.type != (pg.KEYUP if "keyup" in mods else pg.KEYDOWN) or ev.key != getattr(pg, "_".join(parts), None) or bool(getattr(ev, "repeat", False)) != ("repeat" in mods):
                return False
            return all(bool(ev.mod & getattr(pg, "KMOD_" + fl.upper())) == (fl in mods) for fl in ("shift", "ctrl", "alt", "meta"))

        rp.display.behavior.map_event = lambda ev, nm: (nm in ev.eventnames and not ev.up) if ev.type == 99 else any(_match(ev, k) for k in rp.config.keymap.get(nm, ()))
        ign = type("IgnoreEvent", (Exception,), {})
        txt_cls = type("Text", (), {"__init__": lambda self, slow: setattr(self, "slow", slow)})
        rp.display.core.IgnoreEvent, rp.display.behavior.pygame, rp.text = ign, pg, NS(text=NS(Text=txt_cls))
        p.ns.setdefault("_vnf_key_sequence", lambda v: tuple(v) if isinstance(v, (list, tuple)) else None)
        p.ns.setdefault("_vnf_binding_instance_dict", lambda v: getattr(v, "__dict__", None))
        p.ns.setdefault("_vnf_guidance", lambda t, *_a: t.replace("<", "").replace(">", ""))
        rt.key_route_types = {1: "live engine"}
        return NS(IgnoreEvent=ign, Text=txt_cls, pygame=pg)

    def _adv(p: Any, root: Any) -> Any:
        def _body() -> Any:
            p.runtime.key_event_frame = (root, p.contexts[0], p.runtime.timeline_serial)
            assert p.ns["_vnf_cmd_advance"]("advance", {"nonce": "owned-advance"}) is None
            return p.execute_timer()
        p.ns["_vnf_original_pause"] = lambda _d: p.interact(_body)
        return p.ns["_vnf_pause_wrapper"](0.5)

    class _RootBox:
        def __init__(self, handler: Any, children: list[Any] | None = None) -> None:
            self._handler = handler
            if children is not None:
                self.children = children

        def event(self, ev: Any, x: int, y: int, st: float) -> Any:
            return self._handler(ev, x, y, st)

    for ver in WAIT_SDK:
        p1 = wait_model(ver); sdk1 = _kb(p1); prs1: list[Any] = []
        assert _adv(p1, _RootBox(lambda ev, x, y, st: (prs1.append((ev.type, ev.key, x, y, st)), (_ for _ in ()).throw(sdk1.IgnoreEvent()))[1])) is None
        assert prs1 == [(2, 32, -1, -1, 0)] and p1.receipts[0]["reason"] == "dismissal_taken_by_game"

        p2 = wait_model(ver); _kb(p2); jmp = type("Jump", (Exception,), {})
        p2.ns["_VNF_CONTROL_EXCEPTIONS"] = p2.ns["_VNF_CONTROL_EXCEPTIONS"] + (jmp,)
        with pytest.raises(jmp):
            _adv(p2, _RootBox(lambda *_a: (_ for _ in ()).throw(jmp("caught"))))
        assert [r["success"] for r in p2.receipts] == [True]

        p3 = wait_model(ver); _kb(p3)
        assert _adv(p3, _RootBox(lambda *_a: "from-binding")) == "from-binding"
        p4 = wait_model(ver); _kb(p4)
        assert _adv(p4, _RootBox(lambda *_a: None)) is True and [r["success"] for r in p4.receipts] == [True]

        p5 = wait_model(ver); sdk5 = _kb(p5); tx5 = sdk5.Text(slow=True); prs5: list[int] = []
        def _slow_ev(ev: Any, *_a: Any, _tx: Any = tx5, _pr: list[int] = prs5, _ig: Any = sdk5.IgnoreEvent) -> None:
            _pr.append(ev.key)
            if _tx.slow:
                _tx.slow = False
                raise _ig()
        assert _adv(p5, _RootBox(_slow_ev, children=[tx5])) is True and prs5 == [32, 32]

        p6 = wait_model(ver); _kb(p6, {"dismiss": ["mouseup_1"], "button_select": ["mouseup_1"]}); seen6: list[Any] = []
        assert _adv(p6, _RootBox(lambda ev, x, y, _st, _p=p6, _s=seen6: _s.append((ev.type, ev.button, ev.pos, (x, y), _p.contexts[0].scene_lists.focused)) and None)) is True
        assert seen6 == [(6, 1, (640, 360), (640, 360), None)]


def test_snc_button_event_override_and_click_through_root_focus() -> None:
    import types

    class _Btn:
        def event(self, ev: Any, x: int, y: int, st: float) -> Any:
            return None

    class _Plain(_Btn):
        pass

    class _Confirm(_Btn):
        def event(self, ev: Any, x: int, y: int, st: float) -> Any:
            return "own"

    ns = load_shim_functions(
        "_vnf_button_event_overridden", "_vnf_click_through_root", "_vnf_root_event",
        "_vnf_key_function", "_vnf_key_same_function", "_vnf_key_class_attr",
        "_vnf_binding_instance_dict", namespace={"_VNF_NATIVE_DICT_TYPE": dict},
    )
    ns["_vnf_types"] = types
    ns["_vnf_runtime"] = NS(native_button_event=ns["_vnf_key_function"](_Btn.event))
    ns["renpy"] = NS(display=NS(behavior=NS(Button=_Btn)))
    over = ns["_vnf_button_event_overridden"]
    assert not over(_Btn()) and not over(_Plain()) and over(_Confirm()) and not over(object())
    inst = _Plain()
    inst.event = lambda *_a: None  # type: ignore[method-assign]
    assert over(inst)

    ign = type("IgnoreEvent", (Exception,), {})
    scene, focus_api = NS(focused="previous"), NS(argument="previous-arg")
    ctx_obj = NS(scene_lists=scene)
    pg = NS(MOUSEBUTTONDOWN=5, MOUSEBUTTONUP=6, event=NS(Event=lambda k, **f: NS(type=k, **f)))
    ns["renpy"] = NS(game=NS(context=lambda: ctx_obj), display=NS(behavior=NS(pygame=pg), focus=focus_api, core=NS(IgnoreEvent=ign)))
    widget, seen = object(), []

    class _Root:
        def event(self, ev: Any, x: int, y: int, _st: float) -> str:
            seen.append((ev.type, ev.pos, (x, y), scene.focused is widget, focus_api.argument))
            if ev.type == pg.MOUSEBUTTONDOWN:
                raise ign()
            return "clicked"

    assert ns["_vnf_click_through_root"](widget, (_Root(), NS(x=100, y=40, w=60, h=20, arg="arg"))) == (True, True, "clicked")
    assert seen == [(5, (130, 50), (130, 50), True, "arg"), (6, (130, 50), (130, 50), True, "arg")]
    assert scene.focused == "previous" and focus_api.argument == "previous-arg"


_REASON_LIST_BUILDERS = ("list", "_VNF_NATIVE_LIST_TYPE")
_REASON_TRAMPOLINES = ("_vnf_engine_entry", "report_guarded")
_REASON_DICT_BUILDERS = ("dict", "_VNF_NATIVE_DICT_TYPE", "_vnf_refusal", "_vnf_receipt")
_REASON_NOT_RECEIPT_OWNERS = frozenset({
    "_vnf_promote_choice", "_vnf_require_shim_api", "_vnf_diag_note_receipt", "_vnf_note_adapter_failure",
    "_vnf_record_launch_registration", "_delivery_health_snapshot", "_story_gap_payload",
    "notify_process_exiting", "assign_slot", "_vnf_apply_initial_save_slot", "_post",
    "_vnf_action_transform_modal_filter",
})
_REASON_NOT_RECEIPT_CALLS = frozenset({
    "_vnf_count_binding_outcome", "_vnf_diag_record", "_record_registration",
    "_vnf_record_launch_registration", "_vnf_report_input_delivery", "report_synthetic_input",
})
_REASON_LIFECYCLE_EVENTS = frozenset({"input_resolved", "choice_withdrawn", "input_blocked"})
_REASON_PINNED_SOURCES = frozenset({("_vnf_key_consumer_checked", "scan['results'][key][1]")})
_REASON_STAMPED_LATER = frozenset({
    "report_execution", "_vnf_report_pending_choice", "_vnf_publish_back_result",
    "_vnf_drag_finish", "report_choice", "_vnf_cmd_inventory_modify",
    "_vnf_cmd_stats_modify", "_vnf_modify_receipt",
})
_REASON_NOT_RECEIPTS = frozenset({"_finish_step", "_vnf_apply_inventory_changes", "_vnf_apply_stats_changes", "_vnf_report_input_delivery"})


def _ast_parents(tree: Any) -> dict[Any, Any]:
    import ast

    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _ast_owner_name(node: Any, parents: dict[Any, Any]) -> str | None:
    import ast

    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef):
            return node.name
    return None


class _ReceiptReasonFlow:
    """Interprocedural static resolver tracing shim receipt reason expressions back to literals."""

    def __init__(self, tree: Any) -> None:
        import ast

        self._ast = ast
        self.tree = tree
        self.parents = _ast_parents(tree)
        self.functions: dict[str, list[Any]] = {}
        self.calls: dict[str, list[Any]] = {}
        self.attributes: dict[str, list[Any]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                self.functions.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.calls.setdefault(node.func.id, []).append(node)
                if node.func.id in _REASON_TRAMPOLINES and node.args and isinstance(node.args[0], ast.Name):
                    self.calls.setdefault(node.args[0].id, []).append(node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and getattr(target.value, "id", None) == "_vnf_runtime":
                        self.attributes.setdefault(target.attr, []).append(node)
        self.unresolved: set[tuple[str, str]] = set()

    def owner(self, node: Any) -> Any:
        ast = self._ast
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, (ast.FunctionDef, ast.Lambda)):
                return node
        return None

    def local(self, ident: str, scope: Any) -> bool:
        ast = self._ast
        if scope is None:
            return False
        if ident in [arg.arg for arg in scope.args.args + scope.args.kwonlyargs]:
            return True
        return any(
            isinstance(node, ast.Assign) and any(getattr(t, "id", None) == ident for t in node.targets)
            for node in self.own_nodes(scope)
        )

    def miss(self, scope: Any, text: str) -> set[Any]:
        self.unresolved.add((getattr(scope, "name", "<lambda>"), text))
        return set()

    @staticmethod
    def own_nodes(function: Any) -> Any:
        import ast

        work = list(function.body) if isinstance(function.body, list) else [function.body]
        while work:
            node = work.pop()
            yield node
            if not isinstance(node, (ast.FunctionDef, ast.Lambda, ast.ClassDef)):
                work.extend(ast.iter_child_nodes(node))

    def resolve(self, expr: Any, scope: Any, seen: frozenset[Any] = frozenset(), key: Any = None) -> set[Any]:
        ast = self._ast
        if isinstance(expr, ast.IfExp):
            return self.resolve(expr.body, scope, seen, key) | self.resolve(expr.orelse, scope, seen, key)
        if isinstance(expr, ast.BoolOp):
            out: set[Any] = set()
            for val in expr.values:
                out |= self.resolve(val, scope, seen, key)
            return out
        if isinstance(expr, ast.Constant):
            if expr.value is None:
                return set() if key is not None else {None}
            if key is None and isinstance(expr.value, str):
                return {expr.value}
        elif isinstance(expr, ast.Name):
            return self.name(expr.id, scope, seen, key)
        elif isinstance(expr, ast.Attribute) and getattr(expr.value, "id", None) == "_vnf_runtime" and key is None:
            vals: set[Any] = set()
            for node in self.attributes.get(expr.attr, ()):
                vals |= self.resolve(node.value, self.owner(node), seen)
            if vals:
                return vals
        elif isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant) and key is None:
            return self.resolve(expr.value, scope, seen, expr.slice.value)
        elif isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            name = expr.func.id
            if key is not None and (name in _REASON_LIST_BUILDERS or (isinstance(key, int) and name in _REASON_DICT_BUILDERS)):
                return set()
            if isinstance(key, str) and name in _REASON_DICT_BUILDERS:
                for kw in expr.keywords:
                    if kw.arg == key:
                        return self.resolve(kw.value, scope, seen)
                vals_s: set[Any] = set()
                for kw in expr.keywords:
                    if kw.arg is None:
                        vals_s |= self.resolve(kw.value, scope, seen, key)
                return vals_s
            if name in self.functions:
                marker = ("return", name, key)
                return set() if marker in seen else self.returns(name, None, seen | {marker}, key)
        elif isinstance(expr, ast.List) and isinstance(key, str):
            return set()
        elif isinstance(expr, (ast.List, ast.Tuple)) and isinstance(key, int):
            return self.resolve(expr.elts[key], scope, seen) if key < len(expr.elts) else set()
        elif isinstance(expr, ast.Dict) and isinstance(key, str):
            for k_node, v_node in zip(expr.keys, expr.values):
                if isinstance(k_node, ast.Constant) and k_node.value == key:
                    return self.resolve(v_node, scope, seen)
            return set()
        return self.miss(scope, ast.unparse(expr) + ("" if key is None else f"[{key!r}]"))

    def returns(self, name: str, index: int | None, seen: frozenset[Any], key: Any = None) -> set[Any]:
        ast = self._ast
        vals: set[Any] = set()
        for fn in self.functions.get(name, ()):
            for node in self.own_nodes(fn):
                if isinstance(node, ast.Return) and node.value is not None:
                    if index is None:
                        vals |= self.resolve(node.value, fn, seen, key)
                    elif not (isinstance(node.value, ast.Constant) and node.value.value is None):
                        vals |= self.unpack(node.value, index, fn, seen, key)
        return vals

    def unpack(self, value: Any, index: int, scope: Any, seen: frozenset[Any], key: Any) -> set[Any]:
        ast = self._ast
        if isinstance(value, ast.IfExp):
            return self.unpack(value.body, index, scope, seen, key) | self.unpack(value.orelse, index, scope, seen, key)
        if isinstance(value, ast.Tuple):
            return self.resolve(value.elts[index], scope, seen, key)
        if isinstance(value, ast.Name) and key is None:
            return self.name(value.id, scope, seen, index)
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in self.functions:
            return self.returns(value.func.id, index, seen, key)
        return self.miss(scope, f"{ast.unparse(value)}[{index}]")

    def name(self, ident: str, scope: Any, seen: frozenset[Any], key: Any) -> set[Any]:
        ast = self._ast
        while scope is not None:
            marker = (id(scope), ident, key)
            if marker in seen:
                return set()
            seen = seen | {marker}
            assigned, vals = False, set()
            for node in self.own_nodes(scope):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == ident:
                            assigned = True
                            vals |= self.resolve(node.value, scope, seen, key)
                        elif isinstance(target, ast.Tuple):
                            for idx, elt in enumerate(target.elts):
                                if isinstance(elt, ast.Name) and elt.id == ident:
                                    assigned = True
                                    vals |= self.unpack(node.value, idx, scope, seen, key)
                        elif (
                            isinstance(target, ast.Subscript)
                            and getattr(target.value, "id", None) == ident
                            and isinstance(key, str)
                            and getattr(target.slice, "value", None) == key
                        ):
                            vals |= self.resolve(node.value, scope, seen)
                elif isinstance(node, (ast.AugAssign, ast.For, ast.With, ast.ExceptHandler)):
                    tgts = [getattr(node, "target", None), getattr(node, "name", None)]
                    if ident in [getattr(t, "id", t) for t in tgts]:
                        assigned = True
                        self.miss(scope, ident)
                elif isinstance(node, ast.Call) and key is not None:
                    m = node.func
                    if isinstance(m, ast.Attribute) and getattr(m.value, "id", None) == ident:
                        if isinstance(key, int) and m.attr in ("append", "insert") and node.args:
                            vals |= self.resolve(node.args[-1], scope, seen)
                        elif m.attr in ("update", "setdefault", "extend", "__setitem__") and (
                            key in [kw.arg for kw in node.keywords]
                            or (node.args and not isinstance(node.args[0], ast.Constant))
                            or any(getattr(arg, "value", None) == key for arg in node.args)
                        ):
                            self.miss(scope, ast.unparse(node))
                    passed = [(pos, None) for pos, arg in enumerate(node.args) if getattr(arg, "id", None) == ident]
                    passed += [(None, kw.arg) for kw in node.keywords if kw.arg is not None and getattr(kw.value, "id", None) == ident]
                    for pos, kw_name in passed:
                        vals |= self.filled(node, pos, kw_name, scope, seen, key)
            if isinstance(scope, ast.FunctionDef):
                names = [arg.arg for arg in scope.args.args]
                if ident in names:
                    if key is not None:
                        return vals
                    return vals | self.param(scope, names.index(ident), ident, seen)
                if ident in [arg.arg for arg in scope.args.kwonlyargs] or ident in (
                    getattr(scope.args.kwarg, "arg", None),
                    getattr(scope.args.vararg, "arg", None),
                ):
                    return vals | self.miss(scope, ident)
            if assigned:
                return vals
            scope = self.owner(scope)
        return self.miss(None, ident)

    def filled(self, call: Any, position: int | None, keyword: str | None, scope: Any, seen: frozenset[Any], key: Any) -> set[Any]:
        name = getattr(call.func, "id", None)
        if name not in self.functions:
            return set() if isinstance(key, int) else self.miss(scope, self._ast.unparse(call))
        vals: set[Any] = set()
        for fn in self.functions[name]:
            names = [arg.arg for arg in fn.args.args]
            param = keyword if keyword is not None else (names[position] if position is not None and position < len(names) else None)
            if param in names:
                vals |= self.name(param, fn, seen, key)
        return vals

    def param(self, function: Any, index: int, ident: str, seen: frozenset[Any]) -> set[Any]:
        ast = self._ast
        names = [arg.arg for arg in function.args.args]
        defaults = function.args.defaults
        first_def = len(names) - len(defaults)
        default = defaults[index - first_def] if index >= first_def else None
        vals: set[Any] = set()
        for node in ast.walk(self.tree):
            parent = self.parents.get(node)
            if (
                isinstance(node, ast.Name)
                and node.id == function.name
                and isinstance(node.ctx, ast.Load)
                and isinstance(parent, ast.Call)
                and node is not parent.func
                and not (getattr(parent.func, "id", None) in _REASON_TRAMPOLINES and parent.args[0] is node)
                and not self.local(node.id, self.owner(node))
            ):
                self.miss(self.owner(node), function.name + " passed as a value")
        for call in self.calls.get(function.name, ()):
            if getattr(call.func, "id", None) != function.name:
                tramp = call
                call = ast.Call(func=call.args[0], args=call.args[1:], keywords=call.keywords)
                self.parents[call] = tramp
            suc = next((kw.value for kw in call.keywords if kw.arg == "success"), None)
            if suc is None and "success" in names and len(call.args) > names.index("success"):
                suc = call.args[names.index("success")]
            if isinstance(suc, ast.Constant) and suc.value is True:
                continue
            passed = next((kw.value for kw in call.keywords if kw.arg == ident), None)
            if passed is None and len(call.args) > index:
                passed = call.args[index]
            if passed is not None:
                vals |= self.resolve(passed, self.owner(call), seen)
            elif any(kw.arg is None for kw in call.keywords) or any(isinstance(a, ast.Starred) for a in call.args):
                self.miss(self.owner(call), function.name + "(**spread)")
            else:
                vals |= self.resolve(default, function, seen) if default is not None else {None}
        return vals


def _is_lifecycle_reason_event(node: Any, flow: _ReceiptReasonFlow) -> bool:
    import ast

    def _typed(call: Any) -> bool:
        if not (isinstance(call, ast.Call) and getattr(call.func, "id", None) == "dict"):
            return False
        kind = next((kw.value for kw in call.keywords if kw.arg == "type"), None)
        kinds = [kind.body, kind.orelse] if isinstance(kind, ast.IfExp) else [kind]
        return kind is not None and all(getattr(k, "value", None) in _REASON_LIFECYCLE_EVENTS for k in kinds)

    if _typed(node):
        return True
    scope = flow.owner(node)
    if getattr(scope, "name", None) == "_vnf_report_input_delivery":
        return True
    target = (
        node.func.value
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        else (node.targets[0].value if isinstance(node, ast.Assign) else None)
    )
    if isinstance(target, ast.Name) and scope is not None:
        sources = [
            n.value
            for n in flow.own_nodes(scope)
            if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == target.id for t in n.targets)
        ]
        return bool(sources) and all(_typed(src) for src in sources)
    return False


def _iter_receipt_reason_sites(flow: _ReceiptReasonFlow) -> Any:
    import ast

    for node in ast.walk(flow.tree):
        expr = None
        if isinstance(node, ast.Call):
            if getattr(node.func, "id", None) in _REASON_NOT_RECEIPT_CALLS:
                continue
            expr = next((kw.value for kw in node.keywords if kw.arg == "reason"), None)
            if (
                expr is None
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setdefault"
                and len(node.args) == 2
                and getattr(node.args[0], "value", None) == "reason"
            ):
                expr = node.args[1]
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Subscript) and getattr(t.slice, "value", None) == "reason" for t in node.targets):
                expr = node.value
        elif isinstance(node, ast.Dict):
            expr = next((v for k, v in zip(node.keys, node.values) if getattr(k, "value", None) == "reason"), None)
        if expr is None or getattr(flow.owner(node), "name", None) in _REASON_NOT_RECEIPT_OWNERS:
            continue
        if _is_lifecycle_reason_event(node, flow):
            continue
        yield node, expr


def test_snc_receipt_reason_category() -> None:
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES, reason_category

    for r_ref in ("engine_owned_key", "key_not_effective", "key_frame_unavailable", "unsupported_key_syntax"):
        assert reason_category(r_ref) == "refused"
    for r_fail in ("drag_load", "drag_rollback", "drag_start", "drag_release_not_taken", "drag_observer_failed"):
        assert reason_category(r_fail) == "failed"
    for r_unc in ("load_superseded", "load_resume_point_missing", "settings_partly_applied"):
        assert reason_category(r_unc) == "unconfirmed"


def test_snc_receipt_parse_shim_python_receiptreasonflow() -> None:
    import ast
    from shim_spec_helpers import parse_shim_python
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES, reason_category

    tree = parse_shim_python()
    flow = _ReceiptReasonFlow(tree)
    values: dict[Any, Any] = {}
    for node, expr in _iter_receipt_reason_sites(flow):
        for val in flow.resolve(expr, flow.owner(node)):
            values.setdefault(val, (getattr(flow.owner(node), "name", None), ast.unparse(expr)[:60]))
    outside = {v: site for v, site in values.items() if v is not None and v not in ACTION_REASON_CATEGORIES}
    assert not outside, outside
    assert flow.unresolved - _REASON_PINNED_SOURCES == set(), sorted(flow.unresolved - _REASON_PINNED_SOURCES)
    assert _REASON_PINNED_SOURCES <= flow.unresolved

    checked = next(f for f in flow.functions["_vnf_key_consumer_checked"])
    stored = [n for n in ast.walk(checked) if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Subscript) and "results" in ast.unparse(n.targets[0])]
    assert [ast.unparse(n.value) for n in stored] == ["result"]
    cached = flow.name("result", checked, frozenset(), 1)
    assert cached and cached - {None} <= set(ACTION_REASON_CATEGORIES)

    reset_fn = next(f for f in flow.functions["_vnf_reset_timeline_state"])
    (retire_call,) = [n for n in ast.walk(reset_fn) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_vnf_drag_retire"]
    assert flow.resolve(retire_call.args[0], reset_fn) == {"drag_load", "drag_rollback", "drag_start"}

    for expected_reason in (
        "binding_changed", "engine_owned_key", "replay_choice_unavailable", "drag_engine_version_unproven",
        "drag_grab_lost", "drag_load", "load_superseded", "back_not_completed",
        "target_activation_frame_timeout", "drag_observer_failed", "settings_partly_applied",
        "drag_release_not_taken", "choice_not_selected", "command_failed",
    ):
        assert expected_reason in values, expected_reason

    syn = _ReceiptReasonFlow(ast.parse(
        "def f(x):\n    r = g(x)\n    return dict(success=False, reason=r)\n"
        "def h(e):\n    return dict(success=False, reason=text(e))\n"
        "def k(**fields):\n    return dict(success=False, reason=fields['reason'])\n"
        "def g(x):\n    return x\nf(z)\n"
    ))
    for sn, se in _iter_receipt_reason_sites(syn):
        syn.resolve(se, syn.owner(sn))
    assert {txt for _, txt in syn.unresolved} == {"z", "text(e)", "fields"}

    parents = _ast_parents(tree)
    offenders = []
    for node in ast.walk(tree):
        flds = (
            {kw.arg: kw.value for kw in node.keywords}
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in _REASON_DICT_BUILDERS
            else {getattr(k, "value", k): v for k, v in zip(node.keys, node.values)}
            if isinstance(node, ast.Dict)
            else None
        )
        if not flds or "success" not in flds or "reason" in flds or None in flds:
            continue
        if isinstance(flds["success"], ast.Constant) and flds["success"].value is True:
            continue
        if flds.get("type") is not None and getattr(flds["type"], "value", None) in _REASON_LIFECYCLE_EVENTS:
            continue
        own = _ast_owner_name(node, parents)
        if own not in _REASON_STAMPED_LATER | _REASON_NOT_RECEIPTS:
            offenders.append((own, ast.unparse(node)[:80]))
    assert offenders == []

    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "report_execution":
            suc = call.args[0] if call.args else None
            if not (isinstance(suc, ast.Constant) and suc.value is True):
                assert any(kw.arg == "reason" for kw in call.keywords)


def test_snc_receipt_read_text_index() -> None:
    src_txt = SHIM.read_text(encoding="utf-8")
    st_idx = src_txt.index("                if _vnf_is_mapping(_handler_result):\n")
    blk = src_txt[st_idx:st_idx + 400]
    assert 'if _handler_result.get("success") is False and not _handler_result.get("reason"):' in blk
    assert '_handler_result["reason"] = "command_failed"' in blk


def test_snc_partial_env_vnf_cmd_success() -> None:
    from vnflight.action_outcome import action_verdict
    def _set_env(fail_key: str | None) -> tuple[Any, list[Any], Any]:
        evts: list[Any] = []
        pl = NS(auto_advance=False, reading_cps=30.0, skip_unseen=False)
        def _sk(k: str, v: Any) -> tuple[Any, Any]:
            if k == fail_key:
                raise ValueError("bad value")
            old = getattr(pl, k); setattr(pl, k, v); return old, v
        stubs = {
            "vnf_player": pl, "_vnf_validate_setting": lambda _k, v: v, "_vnf_set_config_key": _sk,
            "_vnf_setting_schema": lambda: {"auto_advance": ("bool",), "reading_cps": ("float",), "skip_unseen": ("bool",)},
            "_vnf_log": lambda *_a: None, "_VNF_CONTROL_EXCEPTIONS": (), "_VNF_NATIVE_DICT_TYPE": dict,
            "_vnf_runtime": NS(action_binding_counts={}, adapter_settings={}), "_vnf_client": NS(push_event=evts.append),
        }
        ns = load_shim_functions("_vnf_cmd_set", "_vnf_receipt", "_vnf_refusal", namespace=dict(stubs))
        ns.update(stubs)
        return ns, evts, pl

    ns_p, ev_p, pl_p = _set_env("reading_cps")
    ns_p["_vnf_cmd_set"]("set", {"nonce": "n1", "changes": {"auto_advance": True, "reading_cps": 60.0, "skip_unseen": True}})
    rcpt_p = ev_p[0]
    assert rcpt_p["success"] is False and rcpt_p["reason"] == "settings_partly_applied"
    assert [r["key"] for r in rcpt_p["applied"]] == ["auto_advance", "skip_unseen"]
    assert rcpt_p["failed"] == ["reading_cps"] and rcpt_p["errors"] == ["reading_cps: bad value"]
    assert "Applied: auto_advance, skip_unseen" in rcpt_p["error"] and "reading_cps" in rcpt_p["error"]
    assert rcpt_p["mutation_may_have_applied"] is True and rcpt_p["retry_safe"] is False
    assert pl_p.auto_advance is True and pl_p.skip_unseen is True
    assert action_verdict(dict(rcpt_p, delivery="sent", transaction_state="failed")).kind == "unconfirmed"

    retired_reasons: dict[str, tuple[Any, Any]] = {}
    st_rt = {
        "_vnf_runtime": NS(quit_nonce=None, drag_deferred_cleanup=["x"], _vnf_synthetic_input_req=None, story_interactions={}),
        "_vnf_drag_retire": lambda rsn, retained=False, current_reason=None: retired_reasons.setdefault(current_reason or rsn, (rsn, retained)),
        "_vnf_cancel_button_observation": lambda _r: None,
        "_vnf_clear_active_request": lambda: None,
        "_vnf_autoskip": NS(clear_resolve=lambda: None, resolved_flag=True),
        "_vnf_client": NS(drop_republish=lambda: None, _visual_last_story_id="s1"),
        "renpy": NS(game=NS(log=NS(log=[]))),
    }
    for tl_rsn in ("load", "rollback", "start"):
        st_rt["_vnf_drag_retire"] = lambda rsn, retained=False, _k=tl_rsn: retired_reasons.__setitem__(_k, (rsn, retained))
        ns_tl = load_shim_functions("_vnf_reset_timeline_state", namespace=dict(st_rt))
        ns_tl.update(st_rt)
        ns_tl["_vnf_reset_timeline_state"](tl_rsn)
    assert retired_reasons == {"load": ("drag_load", False), "rollback": ("drag_rollback", False), "start": ("drag_start", False)}

    ns_ok, ev_ok, _ = _set_env(None)
    ns_ok["_vnf_cmd_set"]("set", {"changes": {"auto_advance": True}})
    assert ev_ok[0]["success"] is True and ev_ok[0]["errors"] is None and "reason" not in ev_ok[0]

    pushed_d: list[Any] = []
    op_d: dict[str, Any] = {"terminal": False, "released": False, "dispatching": False, "pressed": True, "input_started": True, "moved": True, "source_control_id": "a", "target_control_id": "b", "nonce": "d1", "client": NS(push_event=lambda ev, **_k: pushed_d.append(ev))}
    st_d = {"_vnf_drag_readback": lambda _o: {"readback_status": "unavailable"}, "_vnf_drag_cleanup": lambda _o, _r: "not_needed", "_vnf_remember_command_result": lambda *_a: None, "_vnf_runtime": NS(action_binding_counts={}, drag_operation=op_d, drag_render_pending=None), "_VNF_NATIVE_DICT_TYPE": dict}
    ns_d = load_shim_functions("_vnf_drag_finish", "_vnf_receipt", namespace=dict(st_d))
    ns_d.update(st_d)
    ns_d["_vnf_drag_finish"](op_d, None)
    assert pushed_d[0]["success"] is False and pushed_d[0]["reason"] == "drag_release_not_taken"


def test_snc_partial_load_shim_functions_reason() -> None:
    ns_sc = load_shim_functions("_vnf_cmd_screenshot", namespace={"_vnf_validate_setting": lambda _k, v: v, "_vnf_log": lambda *_a: None, "_vnf_capture_screenshot": lambda **_k: None})
    ns_sc.update(_vnf_validate_setting=lambda _k, v: v, _vnf_log=lambda *_a: None, _vnf_capture_screenshot=lambda **_k: None)
    assert ns_sc["_vnf_cmd_screenshot"]("screenshot", {})["reason"] == "observation_unavailable"

    ns_dt = load_shim_functions("_vnf_cmd_dump_tree", "_vnf_refusal", namespace={"renpy": NS(get_screen=lambda _t: None)})
    assert ns_dt["_vnf_cmd_dump_tree"]("dump_tree", {})["reason"] == "invalid_arguments"
    assert ns_dt["_vnf_cmd_dump_tree"]("dump_tree", {"screen": "nope"})["reason"] == "operation_unavailable"

    for cmd_m, adp_m in (("_vnf_cmd_inventory_modify", "_vnf_apply_inventory_changes"), ("_vnf_cmd_stats_modify", "_vnf_apply_stats_changes")):
        ev_m: list[Any] = []
        st_m = {"_vnf_log": lambda *_a: None, "_vnf_runtime": NS(action_binding_counts={}), "_VNF_NATIVE_DICT_TYPE": dict, "_vnf_client": NS(push_event=ev_m.append), adp_m: lambda _c: {"success": False, "message": "no"}}
        ns_m = load_shim_functions(cmd_m, "_vnf_receipt", namespace=dict(st_m))
        ns_m.update(st_m)
        ns_m[cmd_m]("x", {"changes": {"gold": 1}})
        assert ev_m[-1]["reason"] == "command_failed" and ev_m[-1]["message"] == "no"


def test_snc_builtin_commands_preresolve_lock_load_unfreeze_and_queued_native_guards() -> None:
    import ast
    from native_screen_context import install_isolated_screen_gate
    from shim_spec_helpers import queued_act
    from vnflight.bridge import GameState

    mod_tree = parse_shim_python()
    assigns = [n for n in mod_tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("_VNF_BUILTIN_COMMANDS", "_VNF_BUILTIN_COMMAND_NAMES") for t in n.targets)]
    reg = {n.args[0].value for n in ast.walk(mod_tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_vnf_add_command_handler" and n.args and isinstance(n.args[0], ast.Constant)}
    assert {"saves", "resync", "progress", "dump_tree", "debug_crash"} <= reg
    ns_b = load_shim_functions("_vnf_mod_command_names", namespace={"_vnf_command_handlers": dict.fromkeys(reg | {"owned_adapter_scan"}, object()), "_vnf_command_refusal": lambda _n: None})
    exec(compile(ast.Module(body=assigns, type_ignores=[]), "<builtin>", "exec"), ns_b)
    assert ns_b["_vnf_mod_command_names"]() == ["owned_adapter_scan"]

    req_pr = NS(action_nonce="old", obs_target=None, value_map={1: "old", 2: "new"})
    pre_pr = NS(steps=["already-started"], final_target=1, final_value_map=req_pr.value_map, button_only=False, reset=lambda: None)
    ns_pr = load_shim_functions("_vnf_cmd_act", "_vnf_complete_pre_resolve_sequence", namespace={"_vnf_request": req_pr, "_vnf_preresolve": pre_pr, "_vnf_begin_observation": lambda t, resume=False: setattr(req_pr, "obs_target", t), "_vnf_highlight_choice": lambda _t: None, "_vnf_resolve_act_interaction": lambda _a: pytest.fail("Resolved during execution")})
    assert ns_pr["_vnf_cmd_act"]("act", {"index": 2, "nonce": "new"})["reason"] == "action_in_flight"
    ns_pr["_vnf_runtime"]._vnf_choice_pre_resolve_steps = {1: ["already-started"], 2: ["other"]}
    ns_pr["_vnf_complete_pre_resolve_sequence"]()
    assert req_pr.obs_target == 1 and req_pr.action_nonce == "old" and ns_pr["_vnf_runtime"]._vnf_choice_pre_resolve_steps == {2: ["other"]}

    for cls_avail in (True, False):
        unfreeze = type("UnfreezeException", (BaseException,), {})
        jmp_out = type("JumpOut", (Exception,), {})
        gs = GameState()
        try:
            queued_act(gs); gs.consume_command()
            gs.push_event({"type": "command_result", "command": "act", "nonce": "one", "success": True, "execution_pending": True})
            ns_uf = load_shim_functions("_vnf_execute_native_action_once", "_vnf_is_load_success_exception", namespace={"_VNF_LOAD_SUCCESS_EXCEPTIONS": (unfreeze,) if cls_avail else (), "vnf_player": NS(enabled=True), "_vnf_native_action_queue": object(), "_vnf_pending_click": {"nonce": "one"}, "_vnf_shim_resolved_flag": [False], "_vnf_time": NS(time=lambda: 1.0), "_vnf_client": NS(push_event=gs.push_event), "renpy": NS(run=lambda _a: (_ for _ in ()).throw(unfreeze()), game=NS(JumpOutException=jmp_out))})
            install_isolated_screen_gate(ns_uf)
            with pytest.raises(unfreeze):
                ns_uf["_vnf_execute_native_action_once"]()
            assert gs.get_action_transaction("one")["transaction_state"] == "applied"
            gs.push_event({"type": "game_resumed", "reason": "load", "restore_id": "native-load"})
            assert gs.get_action_transaction("one")["transaction_state"] == "settled"
        finally:
            gs._durability.close()

    seen_c: list[Any] = []
    cl_c = NS(has_pending_critical_events=lambda: False)
    ns_c = load_shim_functions("_vnf_execute_pending_command", "_vnf_remember_command_result", namespace={"vnf_player": NS(enabled=True), "_vnf_client": cl_c, "_vnf_pending_command_box": [{"name": "act", "nonce": "new", "args": {}}], "_vnf_prepare_ui_command": lambda _c: True, "_vnf_command_result_cache": {}, "_vnf_command_result_order": [], "_vnf_command_causal_boundaries": {}})
    cl_c.push_event = cl_c.push_event_sync = lambda ev: seen_c.append((ev["nonce"], dict(ns_c["_vnf_command_result_cache"])))
    ns_c["_vnf_command_handlers"] = {"act": lambda _n, _a: (cl_c.push_event({"type": "command_result", "command": "act", "nonce": "old", "success": False}), {"success": True, "execution_pending": True})[1]}
    ns_c["_vnf_command_capabilities"] = {"act": ("remote", None)}
    ns_c["_vnf_execute_pending_command"]()
    assert seen_c[0][0] == "old" and seen_c[0][1]["old"]["nonce"] == "old" and "new" not in seen_c[0][1] and ns_c["_vnf_command_result_cache"]["new"]["nonce"] == "new"

    for sl, rep in (("auto-1", False), ("quick-1", False), ("1-1", True)):
        assert load_shim_functions("_vnf_cmd_save", namespace={"renpy": NS(store=NS(main_menu=False, _in_replay=rep), config=NS(save=True))})["_vnf_cmd_save"]("save", {"slot": sl})["success"] is False

    ev_q, cache_q, rt_q = [], {}, NS(native_command_pending=None, _vnf_native_action_queue=None)
    ns_q = load_shim_functions("_vnf_queue_native_command", "_vnf_finish_native_command", namespace={"_vnf_runtime": rt_q, "_vnf_pending_click": None, "_vnf_client": NS(push_event_sync=ev_q.append), "_vnf_remember_command_result": lambda n, e: cache_q.update({n: e})})
    act_q = object()
    assert ns_q["_vnf_queue_native_command"]("rewind", {"nonce": "rw"}, act_q) is None and ev_q == []
    assert ns_q["_vnf_queue_native_command"]("advance", {"nonce": "other"}, object())["success"] is False
    ns_q["_vnf_finish_native_command"](True)
    assert len(ev_q) == 1 and cache_q["rw"]["success"]

    jmp_sup, act_sup, ev_sup = type("JumpOut", (Exception,), {}), object(), []
    ns_sup = load_shim_functions("_vnf_execute_native_action_once", "_vnf_finish_native_command", namespace={"vnf_player": NS(enabled=True), "_vnf_time": __import__("time"), "_vnf_native_action_queue": act_sup, "native_command_pending": {"action": act_sup, "name": "advance", "nonce": "advance-1"}, "_vnf_shim_resolved_flag": [False], "_vnf_client": NS(push_event_sync=ev_sup.append), "_vnf_remember_command_result": lambda *_a: None, "renpy": NS(game=NS(JumpOutException=jmp_sup), store=NS(main_menu=False), run=lambda _a: (_ for _ in ()).throw(jmp_sup("unsafe")))})
    ns_sup["_vnf_execute_native_action_once"]()
    assert ns_sup["native_command_pending"] is None and ev_sup[0]["nonce"] == "advance-1" and ev_sup[0]["success"] is False


def test_snc_isolated_persistent_reload_containers_and_early_defaults() -> None:
    iso1, pl1 = NS(_preferences=NS(volume=1), ending_seen=False), NS(_preferences=NS(volume=0), ending_seen=True)
    mod1 = NS(backup={"ending_seen": True}, persistent_mtime=99, init=lambda: iso1)
    eng1 = NS(persistent=mod1, game=NS(persistent=pl1, preferences=pl1._preferences, context=lambda: NS(init_phase=False)), store=NS(persistent=pl1))
    mod1.update = lambda: (
        None if (mod1.backup == {} and mod1.persistent_mtime == 0 and eng1.game.persistent is pl1 and not pl1.ending_seen)
        else (_ for _ in ()).throw(AssertionError("backup or ending_seen leaked"))
    )
    load_shim_functions("_vnf_reload_persistent", "_vnf_persistent_default_nodes", namespace={"renpy": eng1})["_vnf_reload_persistent"]()
    assert eng1.store.persistent is pl1 and eng1.game.preferences is pl1._preferences and pl1._preferences.volume == 1

    for saved_vals in (False, True):
        iso2 = NS(_preferences=NS())
        if saved_vals:
            iso2._style_preferences, iso2._voice_mute, iso2._character_volume = {"font": "large"}, {"narrator"}, {"narrator": 0.25}
            iso2._gui_preference, iso2._achievements = {"font_size": 16}, {"agent-achievement"}
        pl2 = NS(
            _preferences=NS(), _style_preferences={"font": "player-font"}, _voice_mute={"player-tag"}, _character_volume={"player-tag": 0},
            _gui_preference={"font_size": 40}, _gui_preference_default={"font_size": 20},
            _achievements={"player-achievement"}, _achievement_progress={"player-achievement": 5},
            _future_engine_container={"private-player-value": 10}, game_progress={"finished": True},
        )
        eng2 = NS(persistent=NS(backup={}, persistent_mtime=0, init=lambda _i=iso2: _i, update=lambda: None), game=NS(persistent=pl2, preferences=pl2._preferences, context=lambda: NS(init_phase=False)))
        load_shim_functions("_vnf_reload_persistent", "_vnf_persistent_default_nodes", namespace={"renpy": eng2})["_vnf_reload_persistent"]()
        assert pl2._style_preferences == ({"font": "large"} if saved_vals else {}) and pl2._voice_mute == ({"narrator"} if saved_vals else set())
        assert pl2._gui_preference == ({"font_size": 16} if saved_vals else {}) and pl2._achievements == ({"agent-achievement"} if saved_vals else set())
        assert pl2._gui_preference_default == {} and pl2._achievement_progress == {} and pl2._future_engine_container == {} and not getattr(pl2, "game_progress", None)

    for rt_reg in (False, True):
        for fld in ("progress", "_game_settings"):
            def_cls = type("Default", (), {"store": "store.persistent", "varname": fld, "code": NS(bytecode="default-progress")})
            act_p = NS(_preferences=NS()); setattr(act_p, fld, {"player": True})
            eng3 = NS(
                persistent=NS(backup={}, persistent_mtime=99, init=lambda: NS(_preferences=NS()), update=lambda: None),
                ast=NS(Default=def_cls, default_statements=[def_cls()] if rt_reg else []),
                python=NS(py_eval_bytecode=lambda _c: {"default": True}),
                game=NS(persistent=act_p, preferences=act_p._preferences, context=lambda: NS(init_phase=False), script=NS(initcode=[] if rt_reg else [(0, def_cls())])),
                store=NS(),
            )
            load_shim_functions("_vnf_reload_persistent", "_vnf_persistent_default_nodes", namespace={"renpy": eng3})["_vnf_reload_persistent"]()
            assert getattr(act_p, fld) == {"default": True}

    class _DefNode:
        store = "store.persistent"
        def __init__(self, nm: str, val: Any = None, nxt: Any = None) -> None:
            self.varname, self.code, self.next = nm, NS(bytecode=val), nxt

    init_cls = type("Init", (), {"__init__": lambda self, blk: setattr(self, "block", blk)})
    sec, fst = _DefNode("_second_settings"), _DefNode("_first_settings")
    fst.next = sec
    eng4 = NS(ast=NS(Default=_DefNode, Init=init_cls), game=NS(script=NS(initcode=[(0, init_cls([fst, sec]))])))
    assert [n.varname for n in load_shim_functions("_vnf_persistent_default_nodes", namespace={"renpy": eng4})["_vnf_persistent_default_nodes"]()] == ["_first_settings", "_second_settings"]

    pers_early = NS()
    eng5 = NS(ast=NS(Default=_DefNode), python=NS(py_eval_bytecode=lambda v: v), game=NS(script=NS(initcode=[(-1100, _DefNode("first", 1, _DefNode("second", 2)))])))
    load_shim_functions("_vnf_reapply_early_persistent_defaults", "_vnf_persistent_default_nodes", namespace={"renpy": eng5, "_vnf_log": lambda *_a: None, "_vnf_text": str})["_vnf_reapply_early_persistent_defaults"](pers_early, -990)
    assert (pers_early.first, pers_early.second) == (1, 2)


# ---- Key descriptor routing, input fault budgets, character typing, and refusal constructor invariants ----

class _SncKeyButton:
    def __init__(self, *children, keysym=None):
        self.children = list(children)
        self.offsets = [(0, 0)] * len(children)
        self.start_times = [None] * len(children)
        self.first = False
        self.layer_name = None
        self.layers = None
        self.style = NS(order_reverse=False, modal=False, key_events=False)
        self.action = None
        self.keymap = {}
        self.keysym, self.alternate_keysym = keysym, None
        self.longpress_start = None
        self.locked = False

    def event(self, *_args):
        raise AssertionError("prediction called event")


def _snc_sdk_keymap(p) -> None:
    p.renpy.config.keymap.update(
        dismiss=["mouseup_1", "K_RETURN", "K_SPACE", "K_KP_ENTER"],
        button_select=["mouseup_1", "K_RETURN", "K_KP_ENTER"],
        game_menu=["K_ESCAPE", "mouseup_3"],
        skip=["K_LCTRL", "K_RCTRL"],
        stop_skipping=[],
    )
    p.pg.K_LCTRL, p.pg.K_RCTRL = 0x400000E0, 0x400000E4
    p.runtime.key_route_prelude = p.runtime.key_route_prelude[:5] + (frozenset(p.renpy.config.keymap),)


@pytest.mark.parametrize("version", ("6.99.12", "7.5.2", "8.5.2"))
@pytest.mark.parametrize(
    "binding,code,unicode",
    [
        ("K_RETURN", 13, "\r"),
        ("K_SPACE", 32, " "),
        ("K_ESCAPE", 27, "\x1b"),
        ("K_KP_ENTER", 0x40000058, ""),
        ("K_F1", 0x4000003A, ""),
        ("K_UP", 0x40000052, ""),
        ("dismiss", 13, "\r"),
        ("game_menu", 27, "\x1b"),
    ],
)
def test_snc_named_keys_and_keymap_names_are_proven_key_controls(
    version: str, binding: str, code: int, unicode: str
) -> None:
    from shim_spec_helpers import key_descriptor_setup

    p = key_descriptor_setup(version)
    _snc_sdk_keymap(p)
    event = p.event(binding)
    assert vars(event) == dict(type=p.pg.KEYDOWN, key=code, unicode=unicode, mod=0, scancode=0, repeat=0)
    assert p.match(event, binding) is True
    key = p.key(binding)
    owner = p.frame(key)
    assert p.consumer(binding) == ((key, owner), None)


@pytest.mark.parametrize("name", ["skip", "stop_skipping"])
def test_snc_skip_keys_stay_engine_owned(name: str) -> None:
    from shim_spec_helpers import key_descriptor_setup

    p = key_descriptor_setup()
    _snc_sdk_keymap(p)
    p.renpy.config.keymap[name] = ["K_RETURN"]
    p.frame(p.key("K_RETURN"))
    assert p.consumer("K_RETURN") == (None, "engine_owned_key")
    p.frame(p.key("K_LCTRL"))
    assert p.consumer("K_LCTRL") == (None, "unsupported_key_syntax")


def test_snc_keymap_name_without_plain_key_stays_informational() -> None:
    from shim_spec_helpers import key_descriptor_setup

    p = key_descriptor_setup()
    p.renpy.config.keymap["dismiss"] = ["mouseup_1", "shift_K_RETURN", "pad_a_press"]
    p.frame(p.key("dismiss"))
    assert p.event("dismiss") is None
    assert p.consumer("dismiss") == (None, "unsupported_key_syntax")


@pytest.mark.parametrize("version", ("6.99.12", "7.5.2", "8.5.2"))
def test_snc_text_and_buttons_above_key_take_enter_only_as_engine_does(version: str) -> None:
    from shim_spec_helpers import KeyRouteText, key_descriptor_setup

    p = key_descriptor_setup(version)
    _snc_sdk_keymap(p)
    for cls, alias in ((KeyRouteText, "Text"), (_SncKeyButton, "Button")):
        p.runtime.key_route_types[id(cls)] = (cls, alias, p.ns["_vnf_key_function"](cls.event))
    focused = []
    p.renpy.display.focus.get_focused = lambda: focused[0] if focused else None
    key = p.key("K_RETURN")
    text = KeyRouteText()
    text.slow = False
    quick = _SncKeyButton(KeyRouteText())
    quick.children[0].slow = False
    owner = p.frame(key, text, quick)
    assert p.consumer("K_RETURN") == ((key, owner), None)
    text.slow = True
    assert p.consumer("K_RETURN") == (None, "unknown_key_routing")
    text.slow = False
    focused.append(quick)
    assert p.consumer("K_RETURN") == (None, "unknown_key_routing")
    focused.clear()
    quick.keysym = "K_RETURN"
    assert p.consumer("K_RETURN") == (None, "unknown_key_routing")
    assert p.consumer("K_SPACE") == (None, "key_not_effective")


def test_snc_advance_on_called_screen_without_usable_control_states_guidance() -> None:
    from shim_spec_helpers import advance_called_screen_refusal

    for rows in ([], [dict(screen="quick_menu", type="nav", disabled=False)], [dict(screen="door", disabled=True)]):
        refusal = advance_called_screen_refusal(rows)
        assert refusal["reason"] == "call_screen_active"
        assert refusal["error"] == (
            "A called screen is waiting with no control to use yet; "
            "<wait()> if it may go on by itself, or <use rewind()>."
        )
    refusal = advance_called_screen_refusal([dict(screen="door", disabled=False)])
    assert refusal["error"] == "A call_screen interaction is active; <use act()> on a visible control."


@pytest.mark.parametrize("synthetic", [False, True])
def test_snc_input_preparation_fault_budget_fails_attempt_without_leaking_text(synthetic: bool) -> None:
    from shim_spec_helpers import faulting_input_attempt

    delivery = dict(accepted=True, input_nonce="n-1", text="Secret", submitted=False)
    events, request, scope, runtime, cancelled, restarts, cleared = faulting_input_attempt(delivery, synthetic)
    resolved = [e for e in events if e["type"] == "input_resolved"]
    assert len(resolved) == 1 and resolved[0]["success"] is False
    assert resolved[0]["input_nonce"] == "n-1" and "Secret" not in repr(resolved[0])
    assert request.received_action is None and request.state == "polling"
    assert cancelled == ["input-1"] and restarts and cleared
    if synthetic:
        assert runtime._vnf_synthetic_input_req is None
    else:
        assert scope.request_id is None and scope.input_delivery == {}


@pytest.mark.parametrize("written", ["callback_in_flight", "submit_started", "submitted"])
def test_snc_input_preparation_fault_never_reports_written_text_as_unapplied(written: str) -> None:
    from shim_spec_helpers import faulting_input_attempt

    delivery = {"accepted": True, "input_nonce": "n-1", written: True}
    events, _request, scope, _runtime, cancelled, _restarts, _cleared = faulting_input_attempt(delivery)
    assert events == [] and cancelled == [] and scope.request_id == "input-1"


def _snc_native_typing(widget, text: str) -> tuple[str, list[str]]:
    for char in text:
        if widget.length and len(widget.content) + 1 > widget.length:
            continue
        widget.update_text(widget.content + char, True, check_size=True)
    return widget.content, widget.changes


def _snc_shim_typing(widget, ticks: list[str]) -> tuple[str, list[str]]:
    ns = load_shim_functions(
        "_vnf_show_input_text",
        "_vnf_constrain_input_text",
        namespace={
            "_vnf_find_input_widget": lambda: widget,
            "_vnf_synthetic_input_req": None,
            "_vnf_request": NS(input_delivery={"accepted": True}),
            "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS())),
        },
    )
    ns["_vnf_input_observation_current"] = lambda: True
    for text in ticks:
        assert ns["_vnf_show_input_text"](text) is True
    return widget.content, widget.changes


@pytest.mark.parametrize("progressive", [False, True])
def test_snc_width_limited_typing_matches_native_changed_calls(progressive: bool) -> None:
    from shim_spec_helpers import _WidthInput

    target = "Maximiliailia"
    native = _snc_native_typing(_WidthInput(45), target)
    ticks = ([target[:n] for n in range(1, len(target) + 1)] + [target] * 5) if progressive else [target] * 6
    assert _snc_shim_typing(_WidthInput(45), ticks) == native
    assert len(native[1]) < len(target) and "" not in native[1]


def test_snc_rejected_wide_glyph_does_not_consume_length() -> None:
    from shim_spec_helpers import _WidthInput

    native = _snc_native_typing(_WidthInput(40, length=5), "WAbcde")
    assert native[0] == "Abcde"
    assert _snc_shim_typing(_WidthInput(40, length=5), ["WAbcde"]) == native


def test_snc_typing_keeps_default_prefix_and_replaces_other_content() -> None:
    from shim_spec_helpers import _WidthInput

    assert _snc_shim_typing(_WidthInput(200, content="Ma"), ["Max"])[1] == ["Max"]
    assert _snc_shim_typing(_WidthInput(200, content="Old"), ["Ab"])[1] == ["Ab"]
    assert _snc_shim_typing(_WidthInput(20, content="Old"), ["AWb"])[1] == ["", "A", "Ab"]


@pytest.mark.parametrize("menu_changes", [False, True])
def test_snc_resync_reads_pending_off_game_thread(menu_changes: bool) -> None:
    import threading
    from shim_spec_helpers import install_shim_resync_fixture, legacy_poll_fixture

    ns, activate, _clock, _events, *_rest = legacy_poll_fixture()
    activate("old")
    ctx = install_shim_resync_fixture(ns)
    entered, release, reads = threading.Event(), threading.Event(), []

    def slow_get(_path):
        reads.append(threading.current_thread() is threading.main_thread())
        entered.set()
        release.wait(5)
        return {"pending": None}

    ns["_vnf_client"]._get = slow_get
    pushed = []
    ns["_vnf_client"].push_event = lambda event, *_a, **_k: pushed.append(event)
    ns["_vnf_cmd_resync"]("resync", {"nonce": "slow"})
    ns["_vnf_cmd_resync"]("resync", {"nonce": "slow-retry"})
    assert entered.wait(5) and reads == [False]
    assert not [e for e in pushed if e.get("command") == "resync"]
    ns["_vnf_finish_resync_read"]()
    if menu_changes:
        ns["_vnf_runtime"].timeline_serial += 1
    release.set()
    read = ns["_vnf_runtime"].resync_read
    assert read["done"].wait(5)
    ns["_vnf_finish_resync_read"]()
    receipts = [e for e in pushed if e.get("command") == "resync"]
    assert [e["nonce"] for e in receipts] == ["slow", "slow-retry"]
    if menu_changes:
        assert all(e["success"] is False and e["reason"] == "menu_changed" for e in receipts)
        assert ctx["req_id"] == "old"
    else:
        assert all(e["success"] is True and e["new_request_id"] == "new" for e in receipts)
    assert ns["_vnf_runtime"].resync_read is None


def _snc_load_with_stubs(*names: str, **stubs):
    ns = load_shim_functions(*names, namespace=dict(stubs))
    ns.update(stubs)
    return ns


def _snc_pending_choice_reporter(attempt=None):
    published = []
    request = NS(action_nonce="n1", choice_attempt=attempt)
    ns = _snc_load_with_stubs(
        "_vnf_report_pending_choice",
        _VNF_NATIVE_DICT_TYPE=dict,
        _vnf_request=request,
        _vnf_runtime=NS(action_binding_counts={}),
        _vnf_finish_choice_attempt=lambda _attempt, _success, error, resolution=None: error,
        _vnf_receipt=lambda command, **fields: dict(fields, type="command_result", command=command),
        _vnf_publish_command_result=lambda _nonce, event, deliver=None: published.append(event),
        _vnf_client=NS(push_event=None),
    )
    return ns["_vnf_report_pending_choice"], published


@pytest.mark.parametrize("reason", ["menu_not_current", "choice_viewport_unavailable", "timeline_superseded"])
def test_snc_deferred_choice_refusal_marks_nothing_ran(reason: str) -> None:
    from vnflight.action_outcome import action_not_executed, action_verdict

    report, published = _snc_pending_choice_reporter()
    assert report(False, "Nothing was selected.", reason=reason, refused=True)
    (receipt,) = published
    assert receipt["reason"] == reason and receipt["execution_applied"] is False
    host_view = dict(receipt, delivery="sent", transaction_state="failed")
    assert action_not_executed(host_view)
    assert action_verdict(host_view).kind == "refused"


def test_snc_deferred_choice_failure_without_refusal_mode_is_unchanged() -> None:
    report, published = _snc_pending_choice_reporter()
    report(False, "The menu ended before the requested choice was selected.")
    assert "execution_applied" not in published[0]


@pytest.mark.parametrize(
    "attempt,details,reason",
    [
        (dict(setup_applied=True), None, "setup_applied_choice_unreachable"),
        (None, dict(execution_applied=True, outcome_unconfirmed=True), "control_unavailable"),
        (dict(setup=dict(writes=[("x", True, 1, 2)], restored_cleanly=False)), None, "control_unavailable"),
        (dict(setup=dict(writes=[("x", True, 1, 2)], state="pending")), None, "control_unavailable"),
    ],
)
def test_snc_deferred_choice_refusal_keeps_setup_that_ran(attempt, details, reason: str) -> None:
    report, published = _snc_pending_choice_reporter(attempt)
    report(False, "x", reason="control_unavailable", details=details, refused=True)
    (receipt,) = published
    assert receipt["reason"] == reason
    assert receipt.get("execution_applied") is not False


def test_snc_cleanly_restored_setup_remains_refusal() -> None:
    attempt = dict(setup=dict(writes=[("x", True, 1, 2)], restored_cleanly=True))
    report, published = _snc_pending_choice_reporter(attempt)
    report(False, "x", reason="control_unavailable", refused=True)
    assert published[0]["execution_applied"] is False


def test_snc_fail_pre_resolve_passes_refusal_mode_only_when_no_step_ran() -> None:
    calls = []
    request = NS(choice_attempt={})
    for delivered, applied in ((False, None), (True, True)):
        preresolve = NS(steps=[{}], delivered=delivered, reset=lambda: None)
        ns = _snc_load_with_stubs(
            "_vnf_fail_pre_resolve",
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_preresolve=preresolve,
            _vnf_request=request,
            _VNFRequestState=NS(POLLING="polling"),
            _vnf_engine_entry=lambda _f: None,
            _vnf_release_choice_scroll=None,
            _vnf_unblock_mouse=None,
            _vnf_text=str,
            _vnf_report_pending_choice=lambda *_a, **k: calls.append(k),
        )
        ns["_vnf_fail_pre_resolve"]("viewport gone", reason="choice_viewport_unavailable", refused=True)
        assert calls[-1]["refused"] is True
        assert (calls[-1]["details"] or {}).get("execution_applied") is applied


_SNC_REFUSAL_MODES = ("_vnf_report_pending_choice", "_vnf_fail_pre_resolve", "report_execution")
_SNC_NOT_RECEIPTS = {"_vnf_count_binding_outcome"}
_SNC_REFUSAL_SOURCES = (
    "_vnf_rewind_refusal_reason",
    "_vnf_replay_refusal",
    "_vnf_skip_refusal",
    "_vnf_screen_command_refusal",
)


def _snc_story_event_type(node) -> bool:
    import ast as py_ast

    if isinstance(node, py_ast.IfExp):
        return _snc_story_event_type(node.body) and _snc_story_event_type(node.orelse)
    return isinstance(node, py_ast.Constant) and node.value != "command_result"


def test_snc_story_event_type_includes_conditional_literals() -> None:
    import ast as py_ast

    expr = py_ast.parse('f(type="choice_withdrawn" if a else "input_resolved")').body[0].value
    assert _snc_story_event_type(expr.keywords[0].value)
    mixed = py_ast.parse('f(type="choice_withdrawn" if a else "command_result")').body[0].value
    assert not _snc_story_event_type(mixed.keywords[0].value)


def test_snc_every_refused_reason_receipt_is_built_by_constructor() -> None:
    import ast as py_ast
    from shim_spec_helpers import shim_ast_owner, shim_ast_parents
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    tree = parse_shim_python()
    parents = shim_ast_parents(tree)
    offenders = []
    for node in py_ast.walk(tree):
        if not (isinstance(node, py_ast.Call) and isinstance(node.func, py_ast.Name)):
            continue
        name = node.func.id
        if name == "_vnf_refusal" or name in _SNC_NOT_RECEIPTS:
            continue
        values = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        reason = values.get("reason")
        if not (isinstance(reason, py_ast.Constant) and reason.value in refused_set):
            continue
        if _snc_story_event_type(values.get("type")):
            continue
        if name in _SNC_REFUSAL_MODES:
            mode = values.get("refused")
            if isinstance(mode, py_ast.Constant) and mode.value is True:
                continue
        if "execution_applied" in values:
            continue
        if name == "_vnf_receipt" and shim_ast_owner(node, parents) == "_vnf_cancel_unexecuted_native_actions":
            continue
        if name == "_vnf_publish_back_result":
            continue
        offenders.append((node.lineno, shim_ast_owner(node, parents), name, reason.value))
    assert offenders == []


def test_snc_no_hand_made_refusal_helpers_remain() -> None:
    import ast as py_ast

    tree = parse_shim_python()
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.FunctionDef) and node.name in ("refused", "blocked"):
            assert "execution_applied=False" in py_ast.unparse(node), node.lineno


def test_snc_refusal_modes_name_literal_reasons() -> None:
    import ast as py_ast
    from shim_spec_helpers import shim_ast_calls, shim_ast_parents
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    tree = parse_shim_python()
    parents = shim_ast_parents(tree)

    def _enclosing(node):
        while not isinstance(node, py_ast.FunctionDef):
            node = parents[node]
        return node

    for name in _SNC_REFUSAL_MODES:
        for call in shim_ast_calls(tree, name):
            values = {kw.arg: kw.value for kw in call.keywords if kw.arg}
            mode = values.get("refused")
            if isinstance(mode, py_ast.Constant) and mode.value is True:
                reason = values.get("reason")
                if isinstance(reason, py_ast.Subscript):
                    assert py_ast.unparse(reason) in ('refusal["reason"]', "refusal['reason']", "blocker[1]")
                    continue
                if isinstance(reason, py_ast.Name):
                    fn = _enclosing(call)
                    bound = [
                        n.value
                        for n in py_ast.walk(fn)
                        if isinstance(n, py_ast.Assign) and any(getattr(t, "id", None) == reason.id for t in n.targets)
                    ]
                    assert bound and all(
                        py_ast.unparse(val) == "refusal[0] if refusal else 'control_unavailable'" for val in bound
                    ), py_ast.unparse(call)
                    continue
                assert isinstance(reason, py_ast.Constant) and reason.value in refused_set, py_ast.dump(call)


@pytest.mark.parametrize("name", _SNC_REFUSAL_SOURCES)
def test_snc_rewind_replay_skip_refusal_sources_use_constructor(name: str) -> None:
    import ast as py_ast
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    fn = function_node(parse_shim_python(), name)
    forwarded = {
        target.id
        for node in py_ast.walk(fn)
        if isinstance(node, py_ast.Assign)
        for target in node.targets
        if isinstance(target, py_ast.Name)
        and any(
            isinstance(call, py_ast.Call)
            and isinstance(call.func, py_ast.Name)
            and call.func.id in _SNC_REFUSAL_SOURCES
            for call in py_ast.walk(node.value)
        )
    }
    reasons = []
    for node in py_ast.walk(fn):
        if not isinstance(node, py_ast.Return) or node.value is None:
            continue
        val = node.value
        if isinstance(val, py_ast.Constant) and val.value is None:
            continue
        if isinstance(val, py_ast.Name) and val.id in forwarded:
            continue
        assert isinstance(val, py_ast.Call) and isinstance(val.func, py_ast.Name), py_ast.unparse(node)
        if val.func.id in _SNC_REFUSAL_SOURCES:
            continue
        assert val.func.id == "_vnf_refusal", py_ast.unparse(node)
        reasons.extend(kw.value.value for kw in val.keywords if kw.arg == "reason")
    assert reasons and set(reasons) <= refused_set, set(reasons) - refused_set


def test_snc_no_refusal_tuple_with_table_reason_remains() -> None:
    import ast as py_ast
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    for node in py_ast.walk(parse_shim_python()):
        if (
            isinstance(node, py_ast.Return)
            and isinstance(node.value, py_ast.Tuple)
            and node.value.elts
            and isinstance(node.value.elts[0], py_ast.Constant)
        ):
            assert node.value.elts[0].value not in refused_set, py_ast.unparse(node)


def _snc_assert_refusal(result: dict[str, Any]) -> dict[str, Any]:
    from vnflight.shim_schema import reasons_in

    assert result["success"] is False and result["execution_applied"] is False
    assert result["reason"] in reasons_in("refused")
    return result


def test_snc_rewind_refusal_reaches_receipt_as_refusal() -> None:
    pushed = []
    ns = _snc_load_with_stubs(
        "_vnf_cmd_rewind",
        _vnf_client=NS(push_event=pushed.append),
        _vnf_receipt=lambda command, **fields: dict(fields, command=command),
        _vnf_rewind_refusal_reason=lambda: dict(
            success=False, reason="no_checkpoint_yet", error="No checkpoint.", execution_applied=False
        ),
    )
    ns["_vnf_cmd_rewind"]("rewind", {})
    assert _snc_assert_refusal(pushed[0])["reason"] == "no_checkpoint_yet"


def test_snc_skip_toggle_refusal_keeps_skip_fields() -> None:
    ns = _snc_load_with_stubs(
        "_vnf_cmd_skip_toggle",
        Skip=lambda: NS(get_sensitive=lambda: False),
        renpy=NS(config=NS(skipping=None, allow_skipping=False)),
        _vnf_skip_refusal=lambda _action: dict(
            success=False, reason="skipping_disabled_by_game", error="x", execution_applied=False
        ),
    )
    result = _snc_assert_refusal(ns["_vnf_cmd_skip_toggle"]("skip_toggle", {}))
    assert result["sensitive"] is False and result["skipping"] is False


def test_snc_adjust_refusals_say_nothing_ran() -> None:
    ns = load_shim_functions(
        "_vnf_cmd_adjust",
        namespace=dict(_vnf_native_pending=lambda *_kinds: True, _vnf_preresolve=NS(steps=None)),
    )
    ns["_vnf_native_pending"] = lambda *_kinds: True
    result = _snc_assert_refusal(ns["_vnf_cmd_adjust"]({"value": 3}))
    assert result["reason"] == "action_in_flight" and result["operation"] == "adjust"


def test_snc_advance_block_reason_says_nothing_ran() -> None:
    ns = load_shim_functions("_vnf_story_advance_block_reason", namespace=dict(vnf_player=NS(enabled=False)))
    assert _snc_assert_refusal(ns["_vnf_story_advance_block_reason"]())["reason"] == "vnflight_disabled"


def test_snc_timed_observed_refusal_says_nothing_ran() -> None:
    ns = _snc_load_with_stubs(
        "_vnf_cmd_timed_observed",
        _vnf_timed_scope=lambda: None,
        vnf_player=NS(timed_choices="auto", timer_start="shown"),
    )
    assert _snc_assert_refusal(ns["_vnf_cmd_timed_observed"]("timed_observed", {}))["reason"] == "timed_decision_changed"


@pytest.mark.parametrize(
    "args,reason",
    [
        ({"name": 5}, "invalid_save_arguments"),
        ({"name": None}, "invalid_save_arguments"),
        ({"slot": " "}, "invalid_save_arguments"),
    ],
)
def test_snc_save_argument_refusals_say_nothing_ran(args: dict[str, Any], reason: str) -> None:
    ns = load_shim_functions("_vnf_cmd_save")
    assert _snc_assert_refusal(ns["_vnf_cmd_save"]("save", args))["reason"] == reason


def test_snc_load_argument_refusal_says_nothing_ran() -> None:
    ns = load_shim_functions("_vnf_cmd_load")
    assert _snc_assert_refusal(ns["_vnf_cmd_load"]("load", {"slot": ""}))["reason"] == "invalid_load_arguments"


def test_snc_back_nothing_to_close_says_nothing_ran() -> None:
    pushed = []
    owner = dict(
        error_screen=False,
        confirmation_screen=False,
        overlay=None,
        modal=None,
        called_screen=None,
        game_menu=False,
        menu=False,
    )
    ns = _snc_load_with_stubs(
        "_vnf_cmd_back",
        _vnf_interaction_owner=lambda: owner,
        _vnf_client=NS(push_event=pushed.append),
        _vnf_receipt=lambda command, **fields: dict(fields, command=command),
    )
    ns["_vnf_cmd_back"]("back", {})
    result = _snc_assert_refusal(pushed[0])
    assert result["reason"] == "nothing_to_close" and result["nothing_to_close"] is True


def test_snc_stale_polled_command_refusal_says_nothing_ran() -> None:
    published = []
    ns = _snc_load_with_stubs(
        "_vnf_reject_stale_polled_command",
        _vnf_runtime=NS(command_poll_epoch=object(), native_command_pending=None),
        _vnf_command_result_cache={},
        _vnf_receipt=lambda **fields: fields,
        _vnf_publish_command_result=lambda _nonce, event: published.append(event),
    )
    assert ns["_vnf_reject_stale_polled_command"](dict(name="act", nonce="n", _vnf_poll_epoch=object()))
    assert _snc_assert_refusal(published[0])["reason"] == "timeline_superseded"


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_snc_icon_label_uses_its_alt_text(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    plain = plain_text_shim(version)["_vnf_plain_text"]
    assert plain("{image=map_icon}{alt}Map{/alt}", allow=set()) == "Map"
    assert plain("{image=coin}{alt}coins{/alt} Buy bread", allow=set()) == "coins Buy bread"
    assert plain("{image=map_icon}{alt} {/alt}", allow=set()) == "<map_icon>"
    assert plain("{image=icon} Eileen", allow=set()) == "<icon> Eileen"
    assert plain("{{image=x}{alt}Map{/alt} y", allow=set()) == "{image=x} y"
    assert plain("Got {image=coin}{alt}coins{/alt}", allow=set(), dialogue=True) == "Got <coin>"


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_snc_icon_name_plate_keeps_its_alt_speaker(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    ns = plain_text_shim(version, "_vnf_alt_speaker_name")
    assert ns["_vnf_plain_text"]("{image=side_eileen_icon.png}{alt}Eileen{/alt}", allow=set()) == "Eileen"
    assert ns["_vnf_alt_speaker_name"]("{image=side_eileen_icon.png}{alt}Eileen{/alt}") == "Eileen"


def _snc_wrapped_dispatch(handler_body):
    from shim_spec_helpers import shim_command_dispatcher

    sent = []
    ns, runtime, client = shim_command_dispatcher(lambda event: sent.append(("sync", dict(event))))
    ns["_VNF_BUILTIN_COMMAND_NAMES"] = frozenset(["probe"])
    client.push_event = lambda event, **kw: (sent.append(("push", dict(event), kw)), "item")[1]
    ns["_vnf_add_command_handler"](
        "probe", lambda _name, _args: handler_body(ns["_vnf_client"]), capability="remote", causal_boundary=True
    )
    return ns, runtime, sent


def test_snc_handler_push_binds_caches_and_delivers_ordered() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    def body(client):
        client.push_event(dict(type="command_result", command="probe", success=True))
        client.push_event(dict(type="story", text="x"))

    ns, runtime, sent = _snc_wrapped_dispatch(body)
    run_dispatched_shim_command(ns, runtime, "probe", "p1")
    (kind, receipt), (story_kind, story, _kw) = sent
    assert kind == "sync" and receipt["nonce"] == "p1" and receipt["causal_boundary"] is True
    assert runtime.command_result_cache["p1"]["success"] is True
    assert story_kind == "push" and "nonce" not in story
    assert len(sent) == 2


def test_snc_handler_push_with_return_item_keeps_outbox_item() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    items = []
    ns, runtime, sent = _snc_wrapped_dispatch(
        lambda client: items.append(
            client.push_event(dict(type="command_result", command="probe", success=True), return_item=True)
        )
    )
    run_dispatched_shim_command(ns, runtime, "probe", "p2")
    assert items == ["item"]
    ((kind, receipt, kw),) = sent
    assert kind == "push" and kw == {"return_item": True} and receipt["nonce"] == "p2"
    assert runtime.command_result_cache["p2"]["nonce"] == "p2"


def test_snc_handler_sync_push_takes_same_path() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    ns, runtime, sent = _snc_wrapped_dispatch(
        lambda client: client.push_event_sync(dict(type="command_result", command="probe", success=True))
    )
    run_dispatched_shim_command(ns, runtime, "probe", "p3")
    ((kind, receipt),) = sent
    assert kind == "sync" and receipt["nonce"] == "p3" and "p3" in runtime.command_result_cache


def test_snc_dispatcher_push_wrapper_is_one_function() -> None:
    import ast as py_ast

    source = py_ast.unparse(parse_shim_python())
    assert "_push_event_with_command_nonce" not in source
    assert "_push_event_sync_with_command_nonce" not in source


def test_snc_cancelled_button_observation_carries_binding_validation() -> None:
    published = []
    request = NS(binding_nonce="b1", binding_validation="matched")
    runtime = NS(
        _vnf_button_observation_target=(None,) * 5 + ("b1",),
        _vnf_button_observation_start=1.0,
        _vnf_button_observation_focus_applied=True,
        action_binding_counts={"matched_executions": 1},
    )
    ns = _snc_load_with_stubs(
        "_vnf_cancel_button_observation",
        "_vnf_receipt",
        _VNF_NATIVE_DICT_TYPE=dict,
        _vnf_runtime=runtime,
        _vnf_request=request,
        _vnf_unblock_mouse=lambda: None,
        _vnf_client=NS(push_event=None),
        _vnf_publish_command_result=lambda nonce, event, deliver=None: published.append((nonce, event)),
    )
    ns["_vnf_cancel_button_observation"]("test")
    ((nonce, receipt),) = published
    assert nonce == "b1" and receipt["nonce"] == "b1"
    assert receipt["binding_validation"] == "matched"
    assert receipt["reason"] == "button_observation_cancelled"


def test_snc_only_publication_helper_calls_push_request_transport() -> None:
    import ast as py_ast

    tree = parse_shim_python()
    callers = []
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.FunctionDef) and node.name != "push_request":
            for call in py_ast.walk(node):
                if (
                    isinstance(call, py_ast.Call)
                    and isinstance(call.func, py_ast.Attribute)
                    and isinstance(call.func.value, py_ast.Name)
                    and call.func.value.id == "_vnf_client"
                    and call.func.attr == "push_request"
                ):
                    callers.append(node.name)
    assert callers == ["_vnf_publish_request"]


@pytest.mark.parametrize("mode", ["missing", "raises", "unknown"])
def test_snc_choice_setup_failure_keeps_menu_and_steps(mode: str) -> None:
    events, observed = [], []

    class _Pre:
        def reset(self):
            self.steps = []
            self.step_idx = 0
            self.step_start = None
            self.step_focus = False
            self.final_target = None
            self.final_value_map = None
            self.button_only = False

    pre = _Pre()
    pre.reset()
    step = {"type": "unknown" if mode == "unknown" else "click_button", "label": "Setup", "delay": 0}
    pre.steps = [dict(step)]
    pre.final_target = 2
    pre.final_value_map = {2: "choice"}
    request = NS(action_nonce="setup-act", request_id="menu", obs_start=1.0, obs_target=2)

    def _run_fail(_action):
        raise ValueError("Setup exploded")

    ns = load_shim_functions(
        "_vnf_execute_pre_resolve_steps",
        "_vnf_match_step_button",
        "_vnf_complete_pre_resolve_sequence",
        namespace={
            "vnf_player": NS(enabled=True, pre_resolve_step_delay=0),
            "_vnf_preresolve": pre,
            "_vnf_request": request,
            "_VNFRequestState": NS(POLLING="polling"),
            "_vnf_client": NS(push_event=events.append),
            "_vnf_get_showing_screens": lambda: [("choice", object())],
            "_vnf_collect_button_actions": lambda _scr, out, _name: out.extend(
                [] if mode == "missing" else [(None, object(), "Setup", "choice")]
            ),
            "_vnf_highlight_button": lambda *_a: True,
            "_vnf_unblock_mouse": lambda: None,
            "_vnf_begin_observation": observed.append,
            "renpy": NS(run=_run_fail),
        },
    )
    ns["_vnf_runtime"]._vnf_choice_pre_resolve_steps = {2: [step]}
    for _ in range(3):
        ns["_vnf_execute_pre_resolve_steps"]()
    assert not observed and request.request_id == "menu"
    assert ns["_vnf_runtime"]._vnf_choice_pre_resolve_steps == {2: [step]}
    assert len(events) == 1 and events[0]["success"] is False and events[0]["nonce"] == "setup-act"

# ---- Shim settings domains, runtime lifetimes, wire encoding, outbox republishing, and restart handover ----

@pytest.mark.parametrize("key", ["poll_interval", "command_poll_interval"])
@pytest.mark.parametrize("value", [-1, 0, "nan", "inf", "-inf", "nonsense", 61])
def test_snc_poll_settings_refuse_before_mutation(key: str, value: Any) -> None:
    player = NS(**{key: 0.25})
    ns = load_shim_functions("_vnf_set_config_key", namespace=dict(vnf_player=player))
    with pytest.raises((ValueError, TypeError)):
        ns["_vnf_set_config_key"](key, value)
    assert getattr(player, key) == 0.25
    setattr(player, key, value)
    assert ns["_vnf_poll_interval"](key) == 0.25


def test_snc_remote_disable_is_refused_but_local_setting_remains_supported() -> None:
    ns = load_shim_functions("_vnf_validate_setting")
    with pytest.raises(ValueError, match="local-only"):
        ns["_vnf_validate_setting"]("enabled", False)
    assert ns["_vnf_validate_setting"]("enabled", False, remote=False) is False


def test_snc_mod_setting_requires_declared_domain() -> None:
    ns = load_shim_functions(
        "_vnf_register_setting", "_vnf_set_config_key", namespace=dict(vnf_player=NS(mod_toggle=True))
    )
    with pytest.raises(KeyError):
        ns["_vnf_set_config_key"]("mod_toggle", False)
    ns["_vnf_register_setting"]("mod_toggle", "bool")
    assert ns["_vnf_set_config_key"]("mod_toggle", "false") == (True, False)
    with pytest.raises(ValueError):
        ns["_vnf_set_config_key"]("mod_toggle", "perhaps")
    assert ns["_vnf_register_setting"]("poll_interval", "float", 0, 100) is False


@pytest.mark.parametrize(
    "key,value,expected",
    [("reading_cps", 0, 0.0), ("screenshot_size", None, None), ("dialogue_advance_mode", "AFM", "afm")],
)
def test_snc_documented_setting_values_remain_valid(key: str, value: Any, expected: Any) -> None:
    ns = load_shim_functions("_vnf_validate_setting")
    assert ns["_vnf_validate_setting"](key, value) == expected


def test_snc_adapter_domains_and_defaults_are_registered_together() -> None:
    ns = load_shim_functions(
        "_vnf_register_setting", namespace=dict(vnf_player=NS(echoes_of_tomorrow_toggle=True))
    )
    ns["_vnf_register_setting"]("echoes_of_tomorrow_toggle", "bool", namespace="echoes_of_tomorrow")
    assert ns["_vnf_config_defaults"]["echoes_of_tomorrow_toggle"] is True
    assert ns["_vnf_register_setting"]("mod_rate", "float", "1", "10") is False
    assert ns["_vnf_register_setting"]("mod_mode", "enum", choices="yes") is False


def test_snc_invalid_profile_and_private_queries_do_not_mutate_or_leak() -> None:
    events = []
    player = NS(reading_cps=30.0, poll_interval=0.25, debug_logs="/private/path", private_new="secret")
    ns = load_shim_functions(
        "_vnf_cmd_set",
        "_vnf_set_config_key",
        namespace=dict(vnf_player=player, _vnf_log=lambda *_a: None, _vnf_client=NS(push_event=events.append)),
    )
    ns["_vnf_cmd_set"]("set", dict(changes={"reading_cps": 60, "poll_interval": -1}))
    assert player.reading_cps == 30 and player.poll_interval == 0.25
    assert events[-1]["success"] is False and events[-1]["applied"] == []
    for key in ("debug_logs", "private_new", "unknown"):
        ns["_vnf_cmd_set"]("set", dict(key=key))
        assert events[-1]["success"] is False and "value" not in events[-1]


def test_snc_timeline_reset_forgets_observations_but_keeps_receipt_owners() -> None:
    runtime = NS(
        _vnf_last_inventory=["Sword"],
        _vnf_last_stats={"gold": 30},
        _vnf_restore={"command_nonce": "load"},
        _vnf_back_pending={"nonce": "back"},
        command_result_cache={"done": {"success": True}},
        _vnf_synthetic_input_req="old",
    )
    calls = []
    ns = load_shim_functions(
        "_vnf_reset_timeline_state",
        namespace=dict(
            _vnf_runtime=runtime,
            _vnf_clear_active_request=lambda: calls.append("request"),
            _vnf_mouse=NS(sync=lambda: None),
            _vnf_commit_pending_menu_caption=lambda: None,
            _vnf_baseline_nvl_capture_state=lambda: None,
            _vnf_reset_overlay_instance_generations=lambda: None,
            _vnf_last_scrape_text_pairs=[],
            _vnf_prompt_bodies_shown=[],
        ),
    )
    ns["_vnf_screen_input_widget"][0] = object()
    ns["_vnf_autoskip"].resolve_value = 0
    ns["_vnf_reset_timeline_state"]("load")
    assert runtime._vnf_last_inventory is None and runtime._vnf_last_stats is None
    assert runtime._vnf_synthetic_input_req is None
    assert ns["_vnf_screen_input_widget"][0] is None and ns["_vnf_autoskip"].resolve_value is None
    assert runtime._vnf_restore == {"command_nonce": "load"}
    assert runtime._vnf_back_pending == {"nonce": "back"}
    assert runtime.command_result_cache == {"done": {"success": True}} and calls == ["request"]


def test_snc_all_runtime_writes_have_declared_lifetimes() -> None:
    import ast as py_ast
    from runtime_lifetime_guard import runtime_attribute_writes

    tree = parse_shim_python()
    attrs = runtime_attribute_writes(tree)
    rows = load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()
    assert attrs == set(rows["runtime"])

    def init_nodes(node):
        if isinstance(node, (py_ast.FunctionDef, py_ast.ClassDef, py_ast.AsyncFunctionDef)):
            return
        yield node
        for child in py_ast.iter_child_nodes(node):
            yield from init_nodes(child)

    boxes = {
        n.targets[0].id
        for n in init_nodes(tree)
        if isinstance(n, py_ast.Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], py_ast.Name)
        and isinstance(n.value, py_ast.List)
        and len(n.value.elts) == 1
    }
    assert boxes == set(), "Shim boxes must not use RenPy rollback-tracked lists"
    native_boxes = {
        py_ast.unparse(n.targets[0])
        for n in init_nodes(tree)
        if isinstance(n, py_ast.Assign)
        and isinstance(n.value, py_ast.Call)
        and isinstance(n.value.func, py_ast.Name)
        and n.value.func.id == "_VNF_NATIVE_LIST_TYPE"
        and n.value.args
        and isinstance(n.value.args[0], (py_ast.Tuple, py_ast.List))
        and len(n.value.args[0].elts) == 1
    }
    assert native_boxes == set(rows["native_boxes"]) | set(rows["boxes"])
    collections = {
        n.targets[0].id
        for n in tree.body
        if isinstance(n, py_ast.Assign)
        and isinstance(n.targets[0], py_ast.Name)
        and (
            isinstance(n.value, (py_ast.List, py_ast.Dict, py_ast.Set))
            or isinstance(n.value, py_ast.Call)
            and isinstance(n.value.func, py_ast.Name)
            and n.value.func.id in ("list", "dict", "set", "_VNF_NATIVE_LIST_TYPE", "_VNF_NATIVE_DICT_TYPE", "_VNF_NATIVE_SET_TYPE")
        )
    }
    assert collections - native_boxes == set(rows["collections"])


def test_snc_reload_quit_does_not_end_reservation() -> None:
    events = []

    class _Restart(BaseException):
        pass

    client = NS(_closed=False, notify_game_ended=lambda **kw: events.append(kw))
    original = lambda: None
    ns = load_shim_functions(
        "_vnf_quit_callback",
        namespace=dict(
            _vnf_pref_shutdown=lambda: None,
            _vnf_sys_mod=NS(exc_info=lambda: (_Restart, _Restart(), None)),
            renpy=NS(game=NS(UtterRestartException=_Restart), savelocation=NS(init=object())),
            _vnf_client=client,
            vnf_player=NS(enabled=True),
            _vnf_request=NS(request_id="active"),
            _vnf_runtime=NS(_vnf_engine_save_location_init=original),
            _vnf_command_poll_gen=[object()],
        ),
    )
    ns["_vnf_quit_callback"]()
    assert not events and client._closed
    assert ns["renpy"].savelocation.init is original and ns["_vnf_request"].request_id is None


def test_snc_after_timeline_change_inventory_is_baseline_not_removal() -> None:
    events = []
    runtime = NS(_vnf_last_inventory=None, _vnf_last_stats=None)
    ns = load_shim_functions(
        "_vnf_publish_inventory_stats",
        "_vnf_inventory_delta",
        "_vnf_stats_delta",
        namespace=dict(
            _vnf_runtime=runtime,
            _vnf_client=NS(push_event=events.append),
            _vnf_time=NS(time=lambda: 1),
            vnf_player=NS(debug=False),
        ),
    )
    ns["_vnf_publish_inventory_stats"]([], {"gold": 3})
    assert events == [
        dict(type="inventory_update", inventory=[], baseline=True),
        dict(type="stats_update", stats={"gold": 3}, baseline=True, _ts=1),
    ]
    ns["_vnf_publish_inventory_stats"]([], {"gold": 3})
    assert len(events) == 2
    ns["_vnf_publish_inventory_stats"]([], {"gold": 4})
    assert events[-1]["changed"] == {"gold": 4} and not events[-1].get("baseline")


@pytest.mark.parametrize("worker_name", ["_vnf_poll_worker", "_vnf_command_poll_worker"])
def test_snc_reload_wakes_pollers_even_with_sixty_second_interval(worker_name: str) -> None:
    import threading

    sleeping, shutdown = threading.Event(), threading.Event()
    intervals, failures = [], []

    def _wait(seconds):
        intervals.append(seconds)
        sleeping.set()
        shutdown.wait(seconds)

    signal = NS(is_set=shutdown.is_set, wait=_wait)
    ns = load_shim_functions(
        worker_name,
        namespace=dict(
            _vnf_runtime=NS(poll_shutdown=signal, command_poll_epoch=object()),
            _vnf_request=NS(external_mode=False, request_id="menu"),
            _VNFRequestState=NS(POLLING="polling"),
            _vnf_client=NS(slot_id=1, _closed=False, _cfg=NS(bridge_url="http://127.0.0.1:9", shim_token="owned")),
            _vnf_command_poll_stop=False,
            _vnf_command_poll_gen=[object()],
            _vnf_pending_command_box=[None],
            vnf_player=NS(enabled=False, poll_interval=60.0, command_poll_interval=60.0),
        ),
    )

    def _run():
        try:
            ns[worker_name]()
        except BaseException as exc:
            failures.append(exc)
            sleeping.set()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    try:
        assert sleeping.wait(5)
    finally:
        shutdown.set()
        thread.join(5)
    assert not failures and intervals and not thread.is_alive()


def test_snc_suspended_context_stack_is_not_rollback_tracked() -> None:
    import ast as py_ast

    tree = parse_shim_python()
    initializer = next(
        n
        for n in tree.body
        if isinstance(n, py_ast.Assign)
        and any(
            isinstance(t, py_ast.Attribute)
            and isinstance(t.value, py_ast.Name)
            and t.value.id == "_vnf_runtime"
            and t.attr == "suspended_menus"
            for t in n.targets
        )
    )
    assert isinstance(initializer.value, py_ast.Call)
    assert isinstance(initializer.value.func, py_ast.Name) and initializer.value.func.id == "_VNF_NATIVE_LIST_TYPE"


def test_snc_runtime_global_containers_use_native_constructors() -> None:
    import ast as py_ast

    tree = parse_shim_python()

    def initializers(node):
        if isinstance(node, (py_ast.FunctionDef, py_ast.ClassDef, py_ast.AsyncFunctionDef)):
            return
        if isinstance(node, py_ast.Assign):
            yield node
        for child in py_ast.iter_child_nodes(node):
            yield from initializers(child)

    bad = []
    for node in initializers(tree):
        names = [t.id for t in node.targets if isinstance(t, py_ast.Name) and t.id.startswith("_vnf_")]
        if not names:
            continue
        val = node.value
        if isinstance(val, (py_ast.List, py_ast.Dict, py_ast.Set)) or (
            isinstance(val, py_ast.Call) and isinstance(val.func, py_ast.Name) and val.func.id in ("list", "dict", "set")
        ):
            bad.extend(names)
    assert not bad, "Runtime globals must not use store-tracked containers: " + repr(bad)
    story = load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()["story"]
    assert story == {"_vnf_label_history": (), "_vnf_visited_progress_nodes": ()}


@pytest.mark.parametrize("nested,refused", [(True, True), (False, False)])
def test_snc_start_refuses_context_called_from_title(nested: bool, refused: bool) -> None:
    receipts = []

    class _JumpOutException(Exception):
        pass

    class _Start(object):
        def __init__(self, label):
            self.label = label

        def __call__(self):
            raise _JumpOutException("start")

    renpy = NS(
        store=NS(Start=_Start, main_menu=True),
        exports=NS(has_label=lambda _label: True),
        context=lambda: NS(_main_menu=True),
        game=NS(
            JumpOutException=_JumpOutException,
            contexts=[NS(info=NS(_main_menu=False)), NS(info=NS(_main_menu=True))]
            + ([NS(info=NS(_main_menu=True))] if nested else []),
        ),
    )
    renpy.run = lambda action: action()
    ns = load_shim_functions(
        "_vnf_cmd_start",
        namespace=dict(
            renpy=renpy,
            vnf_player=NS(start_labels=("start",)),
            _vnf_flow_command_refusal=lambda *_a: None,
            _vnf_client=NS(
                reset_bridge=lambda **_k: receipts.append("reset"),
                push_event=receipts.append,
                push_event_sync=receipts.append,
            ),
            _vnf_receipt=lambda **kw: dict(type="command_result", **kw),
            _vnf_log=lambda *_a: None,
            _vnf_text=str,
        ),
    )
    try:
        ns["_vnf_cmd_start"]("start", {"nonce": "n1"})
    except Exception:
        pass
    reasons = [r.get("reason") for r in receipts if isinstance(r, dict)]
    assert ("title_context_nested" in reasons) == refused
    assert ("reset" in receipts) == (not refused)


@pytest.mark.parametrize(
    "value",
    [
        r"\ud800",
        r"\\ud800",
        r"\ud800\udc00",
        "\U0001f600",
        {"nested": ["\U0001f600", "stroke \u0111", r"\ud800"]},
        {"screen": [dict(id=i, label="Button %d" % i, flags=[1, 2, 3]) for i in range(1000)]},
    ],
)
def test_snc_wire_fast_path_preserves_native_json_bytes(value: Any) -> None:
    import json

    ns = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")
    assert ns["_vnf_encode_wire"](value) == json.dumps(value, ensure_ascii=True, allow_nan=False).encode("utf-8")


@pytest.mark.parametrize("value", ["\ud800", "\udc00", "\ud800!\udc00", "\ud800\ud800", {"\ud800": "key"}, ["safe", "\udcff"]])
def test_snc_wire_fast_path_never_returns_invalid_unicode(value: Any) -> None:
    import json

    ns = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")
    decoded = json.loads(ns["_vnf_encode_wire"](value))
    text = json.dumps(decoded, ensure_ascii=False)
    text.encode("utf-8")
    assert "\ufffd" in text


def test_snc_wire_refuses_invalid_utf8_bytes() -> None:
    ns = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")
    with pytest.raises((ValueError, UnicodeError)):
        ns["_vnf_encode_wire"](b"\xff")


def test_snc_wire_unicode_guard_matches_utf16_scalar_rule() -> None:
    import itertools
    import json

    encode = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")["_vnf_encode_wire"]
    alphabet = ["a", "\\", '"', "\n", "\ud800", "\udc00", "\ud83d", "\ude00", "\U0001f600", r"\ud800"]
    for parts in itertools.product(alphabet, repeat=3):
        val = "".join(parts)
        expected = val.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        assert json.loads(encode({"text": val})) == {"text": expected}


@pytest.mark.parametrize("key", [float("nan"), float("inf"), -float("inf")])
def test_snc_nonfinite_keys_use_same_text_policy_as_values(key: float) -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        event = client._prepare_event(dict(type="game_state", stats={key: key}))
        assert event["type"] == "game_state" and event["stats"] == {str(key): str(key)}


def test_snc_nonfinite_key_conversion_cannot_silently_overwrite_entry() -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        event = client._prepare_event(dict(type="game_state", stats={float("nan"): "first", "nan": "second"}))
        assert event["type"] == "delivery_gap" and event["reason"] == "unserializable_payload"


def test_snc_shim_configuration_repr_does_not_disclose_capability(tmp_path: Path) -> None:
    from shim_spec_helpers import _launch_file_namespace

    ns, _ = _launch_file_namespace(tmp_path)
    config = ns["VNFPlayerConfig"]()
    config.shim_token = "private-peer-capability"
    assert "private-peer-capability" not in repr(config) and "<private>" in repr(config)


@pytest.mark.parametrize("game_id", ["friendly-alias", "\u0111\u00e0l\u1ea1t-\u6771\u4eac"])
def test_snc_game_identity_handoff_round_trips_without_host_code_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, game_id: str
) -> None:
    from shim_spec_helpers import _launch_file_namespace
    from vnflight.credentials import build_child_env

    env = build_child_env(
        {}, kind="game", shim_token="peer", game_launch_id="launch", game_id=game_id, bridge_url="http://127.0.0.1:8385"
    )
    assert env["VNFLIGHT_GAME_ID"].isascii()
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    ns, _ = _launch_file_namespace(tmp_path)
    assert ns["VNFPlayerConfig"]().game_id == game_id


@pytest.mark.parametrize("kind", ["tuple_key", "cycle"])
def test_snc_invalid_mod_receipt_becomes_failed_receipt_without_wedging_delivery(kind: str) -> None:
    import json
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    bad: Any = {(1, 2): "invalid"} if kind == "tuple_key" else []
    if kind == "cycle":
        bad.append(bad)
    with shim_outbox_client() as client:
        sent, remembered = [], []
        ns = client._prepare_event.__func__.__globals__
        ns["_vnf_remember_command_result"] = lambda _nonce, ev: remembered.append(dict(ev))

        def _post(path, data, timeout=2, **_kw):
            json.dumps(data, allow_nan=False)
            if path == "/event":
                sent.append(dict(data))
            return {"seq": len(sent)}

        client._post = _post
        client.push_event(dict(type="command_result", command="mod", nonce="same", success=True, value=bad))
        client.push_event(dict(type="narration", text="After the mod"))
        wait_shim_outbox(lambda: len(sent) == 2)
        assert sent[0]["reason"] == "unserializable_payload"
        assert sent[0]["nonce"] == "same" and sent[0]["success"] is False and sent[0]["execution_applied"] is True
        assert sent[1]["text"] == "After the mod" and remembered[0]["success"] is False
        assert not client.has_pending_critical_events()


@pytest.mark.parametrize("path", ["pending_choice", "button_observation"])
def test_snc_late_failure_replaces_cached_pending_receipt_through_real_producer(path: str) -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        ns = load_shim_functions("_vnf_report_pending_choice", "_vnf_cancel_button_observation")
        cache = ns["_vnf_command_result_cache"]
        ns["_vnf_remember_command_result"](
            "n", dict(type="command_result", command="act", nonce="n", success=True, execution_pending=True)
        )
        client._prepare_event.__func__.__globals__["_vnf_remember_command_result"] = ns["_vnf_remember_command_result"]
        client._post = lambda *_a, **_kw: {"seq": 1}
        ns["_vnf_client"] = client
        ns["_vnf_unblock_mouse"] = lambda: None
        if path == "pending_choice":
            ns["_vnf_request"].action_nonce = "n"
            ns["_vnf_report_pending_choice"](False, "Gone", reason="menu_not_current")
        else:
            ns["_vnf_runtime"]._vnf_button_observation_target = (None, None, None, None, None, "n")
            ns["_vnf_cancel_button_observation"]("a changed screen")
        assert cache["n"]["execution_pending"] is False and cache["n"]["success"] is False


def test_snc_game_chaining_label_dispatcher_runs_game_and_observers_once() -> None:
    config = NS(label_callback=None)
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        "_vnf_reassert_label_callbacks",
        namespace={"renpy": NS(config=config), "vnf_player": NS(enabled=True)},
    )
    seen, game = [], []
    ns["_vnf_register_label_callback"](lambda *a: seen.append(a))
    original = config.label_callback
    config.label_callback = lambda *args: (original(*args), game.append(args))
    ns["_vnf_reassert_label_callbacks"]()
    config.label_callback("chapter", False)
    assert seen == game == [("chapter", False)] and ns["_vnf_runtime"].label_dispatch_stack == ()


@pytest.mark.parametrize("inner_label", ["inner", "outer"])
def test_snc_game_label_callback_can_enter_nested_context(inner_label: str) -> None:
    contexts, seen, native = [object()], [], []
    config = NS(label_callback=None)
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        "_vnf_reassert_label_callbacks",
        namespace={"renpy": NS(config=config, game=NS(context=lambda: contexts[-1])), "vnf_player": NS(enabled=True)},
    )
    ns["_vnf_register_label_callback"](lambda label, _abnormal: seen.append((label, len(contexts))))
    original = config.label_callback

    def _chain(label, abnormal):
        native.append((label, len(contexts)))
        original(label, abnormal)
        if len(contexts) == 1:
            contexts.append(object())
            try:
                config.label_callback(inner_label, abnormal)
            finally:
                contexts.pop()

    config.label_callback = _chain
    ns["_vnf_reassert_label_callbacks"]()
    config.label_callback("outer", False)
    assert native == seen == [("outer", 1), (inner_label, 2)]
    assert ns["_vnf_runtime"].label_dispatch_stack == ()


@pytest.mark.parametrize("value", [{"sword"}, object(), float("nan"), float("inf")])
@pytest.mark.parametrize("event_type", ["game_state", "command_result"])
def test_snc_textual_mod_values_keep_observation_and_success(value: Any, event_type: str) -> None:
    import json
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        original = dict(type=event_type, success=True, command="mod", nonce="receipt", extra=value)
        event = client._prepare_event(original)
        assert event["type"] == event_type and event["success"] is True and event["extra"] == str(value)
        json.dumps(event, allow_nan=False)
        ns = client._prepare_event.__func__.__globals__
        assert json.loads(ns["_vnf_encode_wire"](original))["extra"] == str(value)


@pytest.mark.parametrize("forward", ["default", "keyword"])
@pytest.mark.parametrize("abnormal", [False, True])
def test_snc_label_chain_normalizes_default_and_keyword_arguments(forward: str, abnormal: bool) -> None:
    config, seen = NS(label_callback=None), []
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        "_vnf_reassert_label_callbacks",
        namespace={"renpy": NS(config=config), "vnf_player": NS(enabled=True)},
    )
    ns["_vnf_register_label_callback"](lambda name, ab: seen.append((name, ab)))
    old = config.label_callback
    config.label_callback = lambda name, abnormal=False: old(name) if forward == "default" else old(name, abnormal=abnormal)
    ns["_vnf_reassert_label_callbacks"]()
    config.label_callback("chapter", abnormal)
    assert seen == [("chapter", abnormal)]


@pytest.mark.parametrize(
    "evidence,expected",
    [
        ({"success": True}, True),
        ({"success": True, "execution_pending": True}, None),
        ({"success": True, "execution_pending": True, "execution_applied": False}, False),
        ({"success": False, "execution_applied": True}, True),
    ],
)
def test_snc_unencodable_receipt_preserves_execution_evidence(evidence: dict[str, Any], expected: Any) -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        receipt = dict(type="command_result", command="mod", nonce="deferred", value={(1, 2): "invalid"}, **evidence)
        encoded = client._prepare_event(receipt)
        assert encoded["reason"] == "unserializable_payload" and encoded["execution_applied"] is expected
        assert encoded["success"] is False and encoded["nonce"] == "deferred"


def test_snc_nonfinite_custom_text_is_validated_before_preparation() -> None:
    import json
    from shim_spec_helpers import shim_outbox_client

    class _BadFloat(float):
        def __format__(self, _spec):
            return "\ud800"

    with shim_outbox_client() as client:
        text_ns = load_shim_functions("_vnf_text", "_vnf_stringify")
        ns = client._prepare_event.__func__.__globals__
        ns["_vnf_text"] = text_ns["_vnf_text"]
        event = client._prepare_event(
            dict(type="command_result", command="mod", nonce="n", success=True, value=_BadFloat("nan"))
        )
        assert event["success"] is True and "reason" not in event
        assert json.loads(ns["_vnf_encode_wire"](event))["value"] == "\ufffd"


def _snc_failing_builtin_dispatch(kinds: dict[str, str]):
    from shim_spec_helpers import shim_command_dispatcher

    sent = []
    ns, runtime, _client = shim_command_dispatcher(lambda event, **_kw: sent.append(dict(event)))
    ns["_VNF_BUILTIN_COMMANDS"] = dict(kinds)
    ns["_VNF_BUILTIN_COMMAND_NAMES"] = frozenset(kinds)
    ns["_vnf_guidance"] = lambda template, *args: template.format(*args)

    def _handler(_name, _args):
        raise ValueError("broken")

    for name in kinds:
        ns["_vnf_add_command_handler"](name, _handler, capability="remote", builtin=True)
    return ns, runtime, sent


@pytest.mark.parametrize("kind", ["read", "checks"])
def test_snc_builtin_exception_before_declared_change_did_not_run(kind: str) -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    ns, runtime, sent = _snc_failing_builtin_dispatch({"probe": kind})
    run_dispatched_shim_command(ns, runtime, "probe", "n1")
    (receipt,) = sent
    assert receipt["reason"] == "precheck_failed" and receipt["execution_applied"] is False


def test_snc_builtin_that_changes_without_declaring_may_have_applied() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    ns, runtime, sent = _snc_failing_builtin_dispatch({"probe": "changes"})
    run_dispatched_shim_command(ns, runtime, "probe", "n1")
    (receipt,) = sent
    assert receipt["reason"] == "command_failed"
    assert receipt["mutation_may_have_applied"] is True and receipt["retry_safe"] is False


def test_snc_every_builtin_registration_has_one_declared_kind() -> None:
    import ast as py_ast
    from shim_loader import _builtin_table

    table = _builtin_table()
    assert set(table.values()) == {"read", "checks", "changes"}
    registered = {
        node.args[0].value
        for node in py_ast.walk(parse_shim_python())
        if isinstance(node, py_ast.Call)
        and isinstance(node.func, py_ast.Name)
        and node.func.id == "_vnf_add_command_handler"
        and any(k.arg == "builtin" for k in node.keywords)
    }
    assert registered == set(table)
    for name in (
        "start",
        "auto_advance_on",
        "auto_advance_off",
        "fast_forward_on",
        "fast_forward_off",
        "inventory_modify",
        "stats_modify",
        "set",
        "resync",
    ):
        assert table[name] == "changes", name
    for name in ("act", "save", "load", "back", "advance", "rewind", "replay"):
        assert table[name] == "checks", name


def test_snc_builtin_names_reserved_at_init_minus_990_and_refuse_mod() -> None:
    from shim_loader import SHIM
    from shim_spec_helpers import adapter_registration_fixture

    priority, found = None, {}
    for line in SHIM.read_text(encoding="utf-8").splitlines():
        header = re.match(r"^init (-?\d+) python:", line)
        if header:
            priority = int(header.group(1))
        for name in ("_VNF_BUILTIN_COMMANDS", "_VNF_BUILTIN_COMMAND_NAMES", "_vnf_reserved_commands"):
            if re.match(rf"\s+{name} = ", line):
                found.setdefault(name, []).append(priority)
    assert found == {name: [-990] for name in found} and len(found) == 3
    ns, logs = adapter_registration_fixture()
    ns["_vnf_reserved_commands"] = frozenset(["act"])
    core = lambda _name, _args: None
    assert ns["_vnf_add_command_handler"]("act", lambda _name, _args: None) is False
    assert "act" not in ns["_vnf_command_handlers"] and len(logs) == 1
    assert ns["_vnf_add_command_handler"]("act", core, builtin=True) is True and ns["_vnf_command_handlers"]["act"] is core


def test_snc_read_only_command_runs_beside_pending_back_and_others_wait() -> None:
    from shim_spec_helpers import run_dispatched_shim_command, shim_command_dispatcher

    sent = []
    ns, runtime, _client = shim_command_dispatcher(lambda event, **_kw: sent.append(dict(event)))
    kinds = {"saves": "read", "advance": "checks"}
    ns["_VNF_BUILTIN_COMMANDS"], ns["_VNF_BUILTIN_COMMAND_NAMES"] = kinds, frozenset(kinds)
    for name in kinds:
        ns["_vnf_add_command_handler"](name, lambda _n, _a: {"success": True}, capability="remote", builtin=True)
    runtime._vnf_back_pending = dict(nonce="back-1")
    run_dispatched_shim_command(ns, runtime, "saves", "r1")
    assert [e["nonce"] for e in sent] == ["r1"]
    assert ns["_vnf_buffer_polled_command"](dict(name="advance", nonce="a1", args={}), runtime.command_poll_epoch)
    ns["_vnf_execute_pending_command"]()
    assert [e["nonce"] for e in sent] == ["r1"] and ns["_vnf_pending_command_box"][0] is not None


def test_snc_cached_refusal_is_not_replaced_by_later_pending_receipt() -> None:
    import threading

    cache: dict[str, Any] = {}
    ns = load_shim_functions(
        "_vnf_remember_command_result",
        "_vnf_is_mapping",
        namespace=dict(
            _vnf_runtime=NS(command_result_lock=threading.RLock()),
            _vnf_command_result_cache=cache,
            _vnf_command_result_order=[],
            _VNF_NATIVE_DICT_TYPE=dict,
        ),
    )
    ns["_vnf_remember_command_result"](
        "n1", dict(type="command_result", nonce="n1", success=False, reason="stale_surface", execution_applied=False)
    )
    ns["_vnf_remember_command_result"](
        "n1", dict(type="command_result", nonce="n1", success=True, execution_pending=True)
    )
    assert cache["n1"]["reason"] == "stale_surface"


def test_snc_resync_with_unreadable_pending_refuses_and_leaves_request() -> None:
    from shim_spec_helpers import run_dispatched_shim_command, shim_resync_dispatch_namespace
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES

    assert ACTION_REASON_CATEGORIES["pending_request_unreadable"] == "refused"
    pushed, published = [], []
    ns, runtime, _release = shim_resync_dispatch_namespace(lambda event, **_kw: pushed.append(dict(event)), False)
    ns["_vnf_client"]._get = lambda _path: None
    ns["_vnf_menu_request_scope"] = lambda _c: NS(
        publication_refused=False, publish=lambda **kw: published.append(kw) or "req-2"
    )
    ns["_vnf_deferred_choice"][0] = deferred = object()
    run_dispatched_shim_command(ns, runtime, "resync", "n1")
    (receipt,) = pushed
    assert receipt["reason"] == "pending_request_unreadable" and receipt["execution_applied"] is False
    assert published == [] and ns["_vnf_deferred_choice"][0] is deferred


def test_snc_turbo_apply_failure_reaches_caller() -> None:
    ns = load_shim_functions(
        "_vnf_set_config_key",
        namespace=dict(
            vnf_player=NS(turbo=False),
            _vnf_validate_setting=lambda _key, value, remote=True: value,
            _vnf_apply_turbo=lambda: (_ for _ in ()).throw(RuntimeError("preference write failed")),
            _vnf_restore_turbo=lambda: None,
            _vnf_runtime=NS(),
        ),
    )
    with pytest.raises(RuntimeError):
        ns["_vnf_set_config_key"]("turbo", True)


def test_snc_numbered_slots_pass_numbers_to_games_slot_naming() -> None:
    calls = []
    store = NS(_m1_00action_file__slotname=lambda name, page=None: calls.append((name, page)) or f"{page}-{name}")
    ns = load_shim_functions(
        "_vnf_page_one_slot",
        "_vnf_bare_number_slot",
        namespace=dict(renpy=NS(store=store), _vnf_text=lambda value, *_a: f"{value}"),
    )
    assert ns["_vnf_page_one_slot"]("03") == "1-3" and ns["_vnf_page_one_slot"]("02-05") == "2-5"
    assert calls == [(3, 1), (5, 2)]
    del store._m1_00action_file__slotname
    assert ns["_vnf_page_one_slot"]("007") == "1-7" and ns["_vnf_page_one_slot"]("chapter") == "1-chapter"


@pytest.mark.parametrize("game_hook", [False, True])
def test_snc_interrupted_load_after_before_load_code_is_unconfirmed(game_hook: bool) -> None:
    from shim_spec_helpers import load_pipeline

    ns, events, *_ = load_pipeline()

    class _Jump(Exception):
        pass

    ns["renpy"].exports.load = lambda _slot: (_ for _ in ()).throw(_Jump())
    ns["_VNF_CONTROL_EXCEPTIONS"] = (_Jump,)
    labels = {"_before_load"} | ({"before_load"} if game_hook else set())
    ns["renpy"].exports.has_label = labels.__contains__
    ns["renpy"].config.before_load_callbacks = []
    with pytest.raises(_Jump):
        ns["_vnf_cmd_load"]("load", dict(slot="checkpoint", nonce="load-1"))
    receipt = [ev for ev in events if ev.get("command") == "load"][-1]
    assert receipt["success"] is False and receipt["reason"] == "load_interrupted"
    assert bool(receipt.get("mutation_may_have_applied")) is game_hook
    assert bool(receipt.get("outcome_unconfirmed")) is game_hook


def test_snc_load_refuses_hidden_engine_slots_and_event_hooks_read_copy() -> None:
    from shim_spec_helpers import load_pipeline

    ns_ld, *_ = load_pipeline()
    ns_ld["_vnf_guidance"] = lambda template, *_args: template
    result = ns_ld["_vnf_cmd_load"]("load", dict(slot="_reload-1", nonce="load-1"))
    assert result["reason"] == "invalid_load_arguments" and result["execution_applied"] is False

    ns_hk = load_shim_functions(
        "_vnf_fire_event_hooks",
        namespace=dict(
            _VNF_NATIVE_DICT_TYPE=dict,
            _VNF_NATIVE_LIST_TYPE=list,
            _vnf_call_adapter_observer=lambda _kind, cb, *args: cb(*args),
        ),
    )
    ns_hk["_vnf_event_hooks"] = [lambda ev: (ev["rows"].append("injected"), ev["nested"].__setitem__("key", "changed"))]
    event = dict(type="game_state", rows=["a"], nested=dict(key="kept"))
    ns_hk["_vnf_fire_event_hooks"](event)
    assert event == dict(type="game_state", rows=["a"], nested=dict(key="kept"))


@pytest.mark.parametrize("kind", ["context", "stats_update", "inventory_update"])
def test_snc_failed_state_sample_is_republished(kind: str) -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, failed = [], []

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row["type"] == kind and not failed:
                failed.append(row)
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type=kind, context="in_game"))
        client._queue_post("/event", dict(type="narration", text="after"))
        wait_shim_outbox(lambda: any(r.get("text") == "after" for r in received))
        assert client.take_snapshot_retry() is True
        wait_shim_outbox(lambda: any(r["type"] == kind for r in received))
        resent = next(r for r in received if r["type"] == kind)
        assert resent["context"] == "in_game" and resent["_source_seq"] == failed[0]["_source_seq"]
        assert resent["late_delivery"] == "connection" and not client.take_snapshot_retry()


@pytest.mark.parametrize("kind", ["progress_change", "user_choice"])
def test_snc_failed_one_time_edge_retries_in_story_order(kind: str) -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, failed = [], []

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row["type"] == kind and not failed:
                failed.append(row)
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type=kind, label="Left"))
        client._queue_post("/event", dict(type="narration", text="after"))
        wait_shim_outbox(lambda: any(r.get("text") == "after" for r in received))
        assert [r["type"] for r in received] == [kind, "narration"]
        assert received[0]["_source_seq"] == failed[0]["_source_seq"] and not client.take_snapshot_retry()


def test_snc_timeline_boundary_and_reset_drop_held_samples() -> None:
    from shim_loader import SHIM
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    body = SHIM.read_text(encoding="utf-8").split("    def _vnf_reset_timeline_state(reason):", 1)[1].split("\n    def ", 1)[0]
    assert "drop_republish()" in body

    with shim_outbox_client() as client:
        client._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else {"_vnf_delivery_server_error": True, "status": 500}
        client._queue_post("/event", dict(type="context", context="old_timeline"))
        wait_shim_outbox(lambda: client._republish_events)
        client.drop_republish()
        sent = []
        client._post = lambda _path, row, timeout=2: sent.append(row) or {"ok": True}
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert not any(r.get("type") == "context" for r in sent)


def test_snc_newer_state_sample_supersedes_lost_one() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, first = [], threading.Event()

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row.get("context") == "old":
                first.set()
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type="context", context="old"))
        assert first.wait(2)
        client._queue_post("/event", dict(type="context", context="new"))
        wait_shim_outbox(lambda: any(r.get("context") == "new" for r in received))
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in received))
        assert [r["context"] for r in received if r["type"] == "context"] == ["new"]


def test_snc_full_outbox_keeps_dropped_context_for_republish() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        entered, release, received = threading.Event(), threading.Event(), []
        client._outbox_limit = 1
        client._engine_thread = threading.current_thread()

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            entered.set()
            assert release.wait(5)
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        try:
            client._queue_post("/event", dict(type="game_state", page=1))
            assert entered.wait(1)
            client._queue_post("/event", dict(type="game_state", page=2))
            assert client._queue_post("/event", dict(type="context", context="in_game"), return_item=True) is None
        finally:
            release.set()
        wait_shim_outbox(lambda: len(received) == 2)
        client._outbox_limit = 64
        assert client.take_snapshot_retry() is True
        wait_shim_outbox(lambda: any(r["type"] == "context" for r in received))


def _snc_late_failing_post(entered, release, sent):
    def _post(path, row, timeout=2):
        if path == "/transport":
            return {"ok": True}
        if row.get("sample") == "old" and not any(r.get("failed") for r in sent):
            entered.set()
            assert release.wait(5)
            sent.append(dict(row, failed=True))
            return {"_vnf_delivery_server_error": True, "status": 500}
        sent.append(dict(row))
        return {"ok": True}

    return _post


def test_snc_late_failure_before_timeline_boundary_is_not_resent() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        entered, release, sent = threading.Event(), threading.Event(), []
        client._post = _snc_late_failing_post(entered, release, sent)
        try:
            client._queue_post("/event", dict(type="context", context="first", sample="old"))
            assert entered.wait(2)
            client.drop_republish()
            client._queue_post("/event", dict(type="game_resumed", reason="load", timeline_serial=2))
        finally:
            release.set()
        wait_shim_outbox(lambda: any(r.get("type") == "game_resumed" for r in sent))
        assert client._republish_events == []
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert [r["context"] for r in sent if r["type"] == "context" and not r.get("failed")] == []


def test_snc_late_failure_never_replaces_newer_held_sample() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        entered, release, sent = threading.Event(), threading.Event(), []
        client._post = _snc_late_failing_post(entered, release, sent)
        client._engine_thread = threading.current_thread()
        try:
            client._queue_post("/event", dict(type="context", context="first", sample="old"))
            assert entered.wait(2)
            client._outbox_limit = 1
            client._queue_post("/event", dict(type="game_state", page=1))
            assert client._queue_post("/event", dict(type="context", context="second", sample="new"), return_item=True) is None
        finally:
            release.set()
        wait_shim_outbox(lambda: any(r.get("failed") for r in sent))
        wait_shim_outbox(lambda: any(r.get("type") == "game_state" for r in sent))
        client._outbox_limit = 64
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert [r["context"] for r in sent if r["type"] == "context" and not r.get("failed")] == ["second"]


@pytest.mark.parametrize("newer_edge", [False, True])
def test_snc_overflow_progress_keeps_sample_freshness_after_story_drains(newer_edge: bool) -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        with client._outbox_condition:
            client._story_event_limit = client._outbox_limit = 1
            client._queue_post("/event", dict(type="narration", text="First"))
            client._queue_post("/event", dict(type="game_state", interactions=[]))
            client._queue_post("/event", dict(type="progress_change", to="old"))
            revision, epoch, held = client._republish_events[0]
        wait_shim_outbox(lambda: not client._outbox and not client._story_event_items)

        with client._outbox_condition:
            client._story_event_limit = 2
            if newer_edge:
                client._queue_post("/event", dict(type="progress_change", to="new"))
            assert client.take_snapshot_retry()
            item, = client._outbox
            if newer_edge:
                assert item["data"]["to"] == "new" and item["delivery_policy"] == "story"
            else:
                assert item["data"]["_source_seq"] == held["_source_seq"]
                assert item["delivery_policy"] == "observation"
                assert item["sample"] == (revision, epoch)


def test_snc_held_sample_is_not_resent_over_newer_one() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        sent = []
        client._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else {"_vnf_delivery_server_error": True, "status": 500}
        client._queue_post("/event", dict(type="stats_update", value=1))
        wait_shim_outbox(lambda: client._republish_events)
        held = list(client._republish_events)
        client._post = lambda _path, row, timeout=2: sent.append(dict(row)) or {"ok": True}
        client._queue_post("/event", dict(type="stats_update", value=2))
        wait_shim_outbox(lambda: any(r.get("value") == 2 for r in sent))
        client._republish_events[:] = held
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert [r["value"] for r in sent if r["type"] == "stats_update"] == [2]


@pytest.mark.parametrize("change", ["timeline", "context"])
@pytest.mark.parametrize("kind", ["rollback", "rollforward", "skip"])
def test_snc_queued_history_command_refuses_after_interaction_changed(kind: str, change: str) -> None:
    events, ran = [], []
    ns = load_shim_functions(
        "_vnf_execute_native_action_once",
        "_vnf_queue_native_command",
        namespace={
            "vnf_player": NS(enabled=True),
            "_vnf_client": NS(push_event=events.append, push_event_sync=events.append),
            "_vnf_remember_command_result": lambda *_args: None,
        },
    )
    ns["renpy"].run = ran.append
    ns["renpy"].config = NS(skipping=None)
    ns["renpy"].context = lambda: NS(_menu=False)
    action = object()
    ns["_vnf_queue_native_command"]("rewind", {"nonce": "h1"}, action, kind=kind)
    assert ns["_vnf_runtime"]._vnf_native_action_queue is action
    if change == "timeline":
        ns["_vnf_runtime"].timeline_serial = (ns["_vnf_runtime"].timeline_serial or 0) + 1
    else:
        ns["renpy"].game.context = lambda _other=object(): _other
    ns["_vnf_execute_native_action_once"]()
    refusals = [ev for ev in events if ev.get("success") is False]
    assert len(refusals) == 1 and refusals[0]["reason"] == "interaction_not_current"
    assert refusals[0]["execution_applied"] is False and ran == [] and ns["_vnf_runtime"].native_command_pending is None


@pytest.mark.parametrize(
    "command,adapter",
    [("_vnf_cmd_inventory_modify", "_vnf_apply_inventory_changes"), ("_vnf_cmd_stats_modify", "_vnf_apply_stats_changes")],
)
def test_snc_writer_refusal_passes_through_and_failure_may_have_applied(command: str, adapter: str) -> None:
    events = []
    ns = load_shim_functions(
        command,
        "_vnf_receipt",
        "_vnf_refusal",
        namespace=dict(
            _vnf_log=lambda *_a: None,
            _vnf_runtime=NS(action_binding_counts={}),
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_client=NS(push_event=events.append),
        ),
    )
    ns[adapter] = lambda _changes: ns["_vnf_refusal"](reason="invalid_arguments", error="Unknown item.")
    ns[command]("x", {"changes": {"gold": 1}})
    assert events[-1]["reason"] == "invalid_arguments" and events[-1]["execution_applied"] is False
    assert events[-1]["message"] == "Unknown item." and "mutation_may_have_applied" not in events[-1]
    ns[adapter] = lambda _changes: {"success": False, "message": "half written"}
    ns[command]("x", {"changes": {"gold": 1}})
    assert events[-1]["reason"] == "command_failed" and events[-1]["mutation_may_have_applied"] is True
    default_res = load_shim_functions(adapter)[adapter]({"gold": 1})
    assert default_res["success"] is False and default_res["execution_applied"] is False and default_res["reason"] == "unsupported_operation"


def test_snc_lost_delta_is_resent_at_original_position_and_reset_epoch_drops_late_item() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, failed = [], []

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row["type"] == "inventory_update" and not failed:
                failed.append(dict(row))
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type="inventory_update", inventory=["Ring"], changed=["Ring"], removed=[]))
        client._queue_post("/event", dict(type="narration", text="later line"))
        wait_shim_outbox(lambda: any(r.get("text") == "later line" for r in received))
        assert client.take_snapshot_retry() is True
        wait_shim_outbox(lambda: any(r["type"] == "inventory_update" for r in received))
        resent = next(r for r in received if r["type"] == "inventory_update")
        later = next(r for r in received if r.get("text") == "later line")
        assert resent["late_delivery"] == "connection"
        assert (resent["_source_id"], resent["_source_seq"]) == (failed[0]["_source_id"], failed[0]["_source_seq"])
        assert resent["_source_seq"] < later["_source_seq"]

    with shim_outbox_client() as client2:
        client2._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else {"_vnf_delivery_server_error": True, "status": 500}
        client2._queue_post("/event", dict(type="stats_update", stats={"Evidence": 1}, changed={"Evidence": 1}))
        wait_shim_outbox(lambda: client2._republish_events)
        assert client2._republish_events[0][2]["late_delivery"] == "connection"
        client2.drop_republish()
        sent2 = []
        client2._post = lambda _path, row, timeout=2: sent2.append(dict(row)) or {"ok": True}
        client2.take_snapshot_retry()
        client2._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent2))
        assert not any(r["type"] == "stats_update" for r in sent2)


def _snc_prepare_retired_outbox(client, texts):
    client._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else None
    client._closed = True
    with client._outbox_condition:
        client._outbox_condition.notify_all()
    client._outbox_worker_thread.join(2)
    client._closed = False
    client._engine_thread = None
    for item in texts:
        if isinstance(item, dict):
            row = dict(item)
            client._queue_post(row.pop("path", "/event"), row)
        else:
            client._queue_post("/event", dict(type="narration", text=item))
    client._closed = True
    return client


def _snc_spawn_successor_outbox(old, story_budget=None):
    namespace = type(old).__init__.__globals__
    cls = type(old)
    if story_budget is not None:
        policies = dict(cls.DELIVERY_POLICIES, story=dict(cls.DELIVERY_POLICIES["story"], budget=story_budget))
        cls = type("Budgeted", (cls,), {"DELIVERY_POLICIES": policies})
    namespace["_vnf_old_client"] = old
    config = NS(enabled=False)
    try:
        new = cls(config)
    finally:
        namespace.pop("_vnf_old_client", None)
    sent: list[dict[str, Any]] = []
    new.slot_id = old.slot_id
    new._delivery_retry_delay = 0.0
    new._delivery_status_interval = 0.01
    new._post = lambda path, row, timeout=2: ({"ok": True} if path == "/transport" else (sent.append(dict(row)) or {"ok": True}))
    config.enabled = True
    return new, sent


def _snc_close_outbox_client(new) -> None:
    new._closed = True
    for condition in (new._outbox_condition, new._screenshot_outbox_condition):
        with condition:
            condition.notify_all()
    new._outbox_worker_thread.join(2)
    new._screenshot_worker_thread.join(2)


def test_snc_restart_hands_unsent_story_to_new_runtime() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox
    from vnflight.bridge import GameState

    with shim_outbox_client() as base_client:
        old = _snc_prepare_retired_outbox(base_client, ["said before restart", "and this"])
        new, sent = _snc_spawn_successor_outbox(old)
        try:
            new._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent))
            story = [r for r in sent if r["type"] != "game_started"]
            assert [r["text"] for r in story] == ["said before restart", "and this"]
            assert sent[-1]["type"] == "game_started"
            assert all(
                r["late_delivery"] == "restart" and r["_source_id"] == old._source_id and r["_shim_instance"] == new._source_id
                for r in story
            )
            assert sent[-1]["_source_seq"] > max(r["_source_seq"] for r in story)
            assert not old._outbox and not old._story_event_items
        finally:
            _snc_close_outbox_client(new)
        gs = GameState()
        try:
            gs.push_event(dict(type="narration", text="earlier", _source_id=old._source_id, _source_seq=1))
            for row in story + [sent[-1]]:
                gs.push_event(row)
            assert not any(e.get("late_delivery") for e in gs.transcript)
        finally:
            gs._durability.close()
            gs._close_log()


def test_snc_restart_over_handover_budget_sends_one_gap_and_stops_at_undeliverable_boundary() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox
    from vnflight.format import build_wait_data, format_wait_text

    with shim_outbox_client() as base1:
        old1 = _snc_prepare_retired_outbox(base1, ["a", "b", "c"])
        new1, sent1 = _snc_spawn_successor_outbox(old1, story_budget=0)
        try:
            new1._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent1))
            rows1 = [r for r in sent1 if r["type"] != "game_started"]
            assert [r["type"] for r in rows1] == ["delivery_gap"]
            gap = sent1[0]
            assert (gap["reason"], gap["count"], gap["_source_id"]) == ("runtime_restart", 3, old1._source_id)
            assert "late_delivery" not in gap
        finally:
            _snc_close_outbox_client(new1)
        note = format_wait_text(build_wait_data([gap]))["delivery_note"]
        assert note == "[vnflight: transcript gap; 3 story line(s) unavailable because the game restarted before they were delivered.]"

    with shim_outbox_client() as base2:
        old2 = _snc_prepare_retired_outbox(
            base2, ["before the load", dict(type="game_resumed", reason="load", restore_id="r1"), "after one", "after two"]
        )
        new2, sent2 = _snc_spawn_successor_outbox(old2)
        try:
            new2._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent2))
            rows2 = [r for r in sent2 if r["type"] != "game_started"]
        finally:
            _snc_close_outbox_client(new2)
        assert [(r["type"], r.get("text"), r.get("count"), r.get("reason")) for r in rows2] == [
            ("narration", "before the load", None, None),
            ("delivery_gap", None, 2, "runtime_restart"),
        ]
        assert rows2[1]["_source_seq"] > rows2[0]["_source_seq"]


def test_snc_restart_adopts_story_gap_that_was_mid_send() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as old:
        attempts = []
        old._post = lambda path, row, timeout=2: {"ok": True} if path == "/transport" else (attempts.append(dict(row)) or None)
        old._engine_thread = None
        old._story_event_limit = 1
        old._queue_post("/event", dict(type="narration", text="first"))
        old._queue_post("/event", dict(type="narration", text="lost one"))
        old._post = lambda path, row, timeout=2: (
            {"ok": True}
            if path == "/transport"
            else (attempts.append(dict(row)) or ({"ok": True} if row.get("type") == "narration" else None))
        )
        wait_shim_outbox(lambda: any(r.get("type") == "delivery_gap" for r in attempts))
        old._queue_post("/event", dict(type="narration", text="after gap"))
        old._closed = True
        with old._outbox_condition:
            old._outbox_condition.notify_all()
        old._outbox_worker_thread.join(2)
        new, sent = _snc_spawn_successor_outbox(old)
        try:
            new._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent))
            rows = [r for r in sent if r["type"] != "game_started"]
        finally:
            _snc_close_outbox_client(new)
        gap = next(r for r in attempts if r.get("type") == "delivery_gap")
        assert [(r["type"], r.get("text"), r.get("reason")) for r in rows] == [
            ("delivery_gap", None, "queue_full"),
            ("narration", "after gap", None),
        ]
        assert rows[0]["_source_seq"] == gap["_source_seq"]
# ---------------------------------------------------------------------------
# Module-level state boxes, load-failed reasons, save-name markup escaping,
# adapter runtime API guard, and native skip command admission
# ---------------------------------------------------------------------------


def test_snc_every_registered_state_box_has_a_module_level_assignment() -> None:
    import ast

    source = SHIM.read_text(encoding="utf-8")
    block = source[source.index('"boxes": {') : source.index('"native_boxes"')]
    names = re.findall(r'"(_vnf_[A-Za-z0-9_]+)": \(', block)
    assert names
    module = parse_shim_python()
    assigned = {
        target.id
        for node in ast.walk(module)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert [name for name in names if name not in assigned] == []


@pytest.mark.parametrize(
    "label,reason",
    [("load_failure", "load_failed_label"), (None, "load_resume_point_missing")],
)
def test_snc_load_failed_reason_follows_configured_load_failed_label(
    label: str | None, reason: str
) -> None:
    failed: list[str] = []
    log = object()
    overrides = {
        "renpy": NS(config=NS(load_failed_label=label)),
        "_vnf_runtime": NS(_vnf_load_attempt={"log": log}),
        "_vnf_fail_load_attempt": lambda attempt, reason="load_failed_label": failed.append(reason),
        "_vnf_guard_hook": lambda hook, original: hook,
    }
    ns = load_shim_functions("_vnf_wrap_load_failed", namespace=dict(overrides))
    ns.update(overrides)
    wrapped = ns["_vnf_wrap_load_failed"](lambda self: "native")
    assert wrapped(log) == "native"
    assert failed == [reason]


@pytest.mark.parametrize(
    "name",
    [
        "Day 3 [before boss]",
        "Ch.2 {pre-fight}",
        "Gold {b",
        "[[already]] {{doubled}}",
        "LLM Player Save",
        "",
        "Đà Lạt [đêm] {i}",
    ],
)
def test_snc_escaped_save_name_neutralizes_live_markup_and_round_trips(name: str) -> None:
    helpers = load_shim_functions(
        "_vnf_escape_save_name", "_vnf_unescape_save_name", namespace={"basestring": str}
    )
    escaped = helpers["_vnf_escape_save_name"](name)
    assert re.sub(r"\[\[|\{\{", "", escaped).count("[") == 0
    assert re.sub(r"\[\[|\{\{", "", escaped).count("{") == 0
    assert helpers["_vnf_unescape_save_name"](escaped) == name


def test_snc_save_and_saves_commands_escape_writes_and_unescape_reads() -> None:
    import ast

    module = parse_shim_python()
    save_source = ast.unparse(function_node(module, "_vnf_cmd_save"))
    assert "_vnf_verified_save(slot, _vnf_escape_save_name(_vnf_text(name)), overwrite)" in save_source
    assert save_source.count("_vnf_escape_save_name(_vnf_text(name))") >= 2
    for fn_name in ("_vnf_cmd_save", "_vnf_cmd_saves"):
        fn_source = ast.unparse(function_node(module, fn_name))
        reads = re.findall(r"[^\n]*['\"]_save_name['\"][^\n]*", fn_source)
        assert reads, fn_name
        for line in reads:
            assert "_vnf_unescape_save_name(" in line, line


@pytest.mark.parametrize(
    "required,enabled,allowed,reason",
    [
        (9, True, True, None),
        (8, True, True, None),
        (10, True, False, "shim_api_mismatch"),
        (9, False, False, "shim_disabled"),
        (10, False, False, "shim_api_mismatch"),
        (True, True, False, "invalid_requirement"),
        ("9", True, False, "invalid_requirement"),
        (-1, True, False, "invalid_requirement"),
        (None, True, False, "invalid_requirement"),
    ],
)
def test_snc_adapter_shim_api_guard_is_boolean_and_retains_one_diagnostic(
    required: object, enabled: bool, allowed: bool, reason: str | None
) -> None:
    logs: list[str] = []
    dumps: list[str] = []
    ns = load_shim_functions(
        "_vnf_require_shim_api",
        "_vnf_collect_inspect_data",
        namespace={
            "_vnf_shim_api": 9,
            "vnf_player": NS(enabled=enabled),
            "_vnf_log": logs.append,
            "_vnf_dump_log_ring": dumps.append,
            "_vnf_mod_command_names": lambda: [],
        },
    )
    ns["renpy"].config = NS(screen_width=1280, screen_height=720)
    check = ns["_vnf_require_shim_api"]
    assert check(required, "Owned adapter") is allowed
    assert check(required, "Owned adapter") is allowed
    rows = ns["_vnf_collect_inspect_data"]()["adapter_api_failures"]
    if allowed:
        assert rows == [] and logs == dumps == []
    else:
        assert len(rows) == len(logs) == 1
        assert len(dumps) == (0 if reason == "shim_disabled" else 1)
        expected_req = required if type(required) is int and required >= 0 else None
        assert rows[0] == dict(
            adapter="Owned adapter", required=expected_req, available=9, reason=reason
        )


def test_snc_adapter_shim_api_guard_contains_log_io_errors_and_precedes_late_init() -> None:
    def failed_log(_reason: str) -> None:
        raise OSError("owned full disk")

    ns = load_shim_functions(
        "_vnf_require_shim_api",
        namespace={
            "_vnf_shim_api": 9,
            "vnf_player": NS(enabled=True),
            "_vnf_dump_log_ring": failed_log,
        },
    )
    assert ns["_vnf_require_shim_api"](10, "Owned adapter") is False
    assert len(ns["_vnf_runtime"].adapter_api_failures) == 1

    source = SHIM.read_text(encoding="utf-8")
    assert source.index("def _vnf_require_shim_api") < source.index("init 999 python:")
    assert function_node(parse_shim_python(), "_vnf_require_shim_api")


@pytest.mark.parametrize("sensitive", [False, True])
def test_snc_skip_toggle_honors_native_sensitivity_and_reports_pending_menu_mode(
    sensitive: bool,
) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    action = NS(get_sensitive=lambda: sensitive)
    ns = load_shim_functions(
        "_vnf_cmd_skip_toggle",
        "_vnf_skip_refusal",
        namespace={
            "renpy": NS(
                config=NS(skipping=None, allow_skipping=False, layers=[], top_layers=[]),
                exports=NS(scene_lists=lambda: NS(layers={})),
            ),
            "Skip": lambda: action,
            "_vnf_queue_native_command": lambda *args, **kw: calls.append((args, kw)),
        },
    )
    result = ns["_vnf_cmd_skip_toggle"]("skip_toggle", {"nonce": "skip"})
    if sensitive:
        assert calls == [(("skip_toggle", {"nonce": "skip"}, action), {"kind": "skip"})]
    else:
        assert calls == [] and result["reason"] == "skipping_disabled_by_game"
    assert ns["renpy"].config.skipping is None

    events: list[dict[str, object]] = []
    pending = dict(name="skip_toggle", kind="skip", skip_target=True, nonce=None)
    finish_ns = load_shim_functions(
        "_vnf_finish_native_command",
        namespace={
            "_vnf_runtime": NS(native_command_pending=pending),
            "renpy": NS(config=NS(skipping=None)),
            "_vnf_receipt": lambda **kw: kw,
            "_vnf_client": NS(push_event_sync=events.append),
        },
    )
    finish_ns["_vnf_finish_native_command"](True)
    assert events[0]["success"] is True and events[0]["skipping_pending"] is True
    assert "skipping" not in events[0] and events[0]["causal_boundary"] is True


@pytest.mark.parametrize(
    "allow,store_skip,main,seen,unseen,reason",
    [
        (False, True, False, False, False, "skipping_disabled_by_game"),
        (True, False, False, False, False, "skipping_disabled_by_game"),
        (True, True, True, False, False, "skipping_main_menu"),
        (True, True, False, False, False, "skip_unseen_text"),
        (True, True, False, True, False, "skipping_unavailable"),
    ],
)
def test_snc_skip_refusal_reports_the_failed_native_predicate(
    allow: bool, store_skip: bool, main: bool, seen: bool, unseen: bool, reason: str
) -> None:
    renpy = NS(
        config=NS(allow_skipping=allow),
        store=NS(_skipping=store_skip, main_menu=main, _preferences=NS(skip_unseen=unseen)),
        game=NS(context=lambda: NS(seen_current=lambda _: seen)),
    )
    ns = load_shim_functions("_vnf_skip_refusal", namespace={"renpy": renpy})
    assert ns["_vnf_skip_refusal"](NS(get_sensitive=lambda: False))["reason"] == reason


def test_snc_quick_save_rotation_failure_reports_unconfirmed_or_refused_by_slot_occupancy() -> None:
    from shim_spec_helpers import rotation_failure
    from vnflight import format as fmt_mod
    from vnflight import tool_text
    from vnflight.action_outcome import finalize_action_result
    from vnflight.shim_schema import reason_category

    prev = fmt_mod._TEXT_INTERFACE[0]
    fmt_mod.set_text_interface("mcp")
    try:
        calls, res = rotation_failure(["quick-1", "quick-2", "quick-3"])
        assert calls == ["cycle"] and res["reason"] == "quick_save_rotation_failed"
        assert reason_category(res["reason"]) == "unconfirmed"
        assert res["retry_safe"] is False and res["mutation_may_have_applied"] is True
        assert "write_failure_reason" not in res and "quick_saves_rotated" not in res
        assert "did not run" in res["error"] and "already ran" not in res["error"]
        assert "may have moved" in res["error"] and "denied" in res["error"]
        assert res["dropped_slot"] == "quick-3" and res["dropped_name"] == "Player checkpoint"
        fin = finalize_action_result(dict(res, slot="quick-1", type="command_result", command="save"))
        assert fin["action_outcome"] == "unconfirmed"
        txt = tool_text.render_tool_text("save", fin)
        assert 'The oldest quick save "Player checkpoint" in slot "quick-3" may have been replaced.' in txt
        assert "deleted" not in txt

        empty_calls, empty_res = rotation_failure([])
        assert empty_calls == ["cycle"] and empty_res["reason"] == "quick_save_rotation_refused"
        assert empty_res["mutation_may_have_applied"] is False and "may have moved" not in empty_res["error"]
        assert "dropped_slot" not in empty_res
    finally:
        fmt_mod.set_text_interface(prev)


@pytest.mark.parametrize("engine", ["6.99", "7.5", "8.5"])
def test_back_refusal_at_choice_names_rewind_and_differs_from_overlays_only(engine: str) -> None:
    from shim_spec_helpers import guard_matrix_scr, run_interaction_guard_scenario

    choice_scenario = dict(screens=[("choice", guard_matrix_scr(True))], itype="menu", request="choice", menu=True)
    back = run_interaction_guard_scenario("choice_request", choice_scenario, engine)["back"]
    assert back == (
        "refused: Did not go back: a choice is on screen, and going back here would "
        "answer it rather than undo anything. Answer it with act(), or use rewind() "
        "to return to earlier story."
    )
    back_all = run_interaction_guard_scenario(
        "choice_request",
        choice_scenario,
        engine,
        back_args={"nonce": "b1", "overlays_only": True},
    )["back"]
    assert "back" not in back_all.lower()
    assert back_all.startswith("refused: Stopped: a choice is on screen, and closing it here would answer it")


def _snc_cancel_native_actions(pending=None, click=None, back=None):
    published, backs = [], []
    runtime = NS(
        _vnf_native_action_queue=object(),
        click_render_pending=None,
        target_hover_claim=None,
        suspended_target_hovers=[],
        _vnf_native_menu_entries=[],
        _vnf_pending_click=click,
        _vnf_pending_click_action=None,
        native_command_pending=pending,
        _vnf_back_pending=back,
        action_binding_counts={},
        timeline_serial=1,
    )
    stubs = dict(
        _VNF_NATIVE_DICT_TYPE=dict,
        _VNF_NATIVE_LIST_TYPE=list,
        _vnf_runtime=runtime,
        _vnf_client=NS(push_event=None),
        renpy=NS(config=NS(skipping=None)),
        _vnf_publish_command_result=lambda nonce, event, deliver=None: published.append(event),
        _vnf_publish_back_result=lambda success, error=None, **kw: backs.append(dict(kw, error=error)),
        _vnf_command_causal_boundaries={},
    )
    ns = load_shim_functions(
        "_vnf_cancel_unexecuted_native_actions",
        "_vnf_finish_native_command",
        "_vnf_receipt",
        "_vnf_refusal",
        namespace=dict(stubs),
    )
    ns.update(stubs)
    ns["_vnf_cancel_unexecuted_native_actions"]("a rollback")
    return published, backs


@pytest.mark.parametrize("hovered", [False, True])
def test_cancelled_adapter_step_names_reason_and_hover(hovered: bool) -> None:
    steps = []
    completion = NS(_finish_step=lambda pending, success, error, fields: steps.append(fields))
    pending = dict(name="adapter", nonce="n1", kind="adapter", phase="queued", action=object(), adapter_completion=completion)
    click = dict(nonce=None, label="x", screen="s", _target_activation=dict(hover_owned=True)) if hovered else None
    _snc_cancel_native_actions(pending, click=click)
    assert steps == [dict(reason="timeline_superseded", target_hovered=hovered, execution_applied=hovered)]


def test_cancelled_queued_act_without_hover_is_refusal() -> None:
    from vnflight.action_outcome import action_verdict

    (receipt,), _ = _snc_cancel_native_actions(click=dict(nonce="a1", label="x", screen="s"))
    assert receipt["execution_applied"] is False
    assert action_verdict(dict(receipt, delivery="sent", transaction_state="failed")).kind == "refused"


def test_replaced_queued_act_is_published_refusal() -> None:
    import ast as py_ast

    node = next(
        n for n in py_ast.walk(parse_shim_python())
        if isinstance(n, py_ast.FunctionDef) and n.name == "_vnf_execute_native_action_once"
    )
    text = py_ast.unparse(node)
    assert "_vnf_refusal(reason='replaced_before_execution', error=error)" in text
    assert "_vnf_refusal(reason='replaced_before_execution', error='Queued command was replaced" in text


@pytest.mark.parametrize(
    "function,reason",
    [
        ("_vnf_cmd_load", "save_slot_not_found"),
        ("_vnf_cmd_load", "load_error"),
        ("_vnf_cmd_save", "existing_saves_unverifiable"),
        ("_vnf_save_backend_refusal", "save_backend_unverifiable"),
        ("_vnf_quick_save_backend_refusal", "save_backend_unverifiable"),
    ],
)
def test_load_and_save_refusals_use_refusal_constructor(function: str, reason: str) -> None:
    import ast as py_ast
    from vnflight.shim_schema import reason_category

    node = next(
        n for n in py_ast.walk(parse_shim_python())
        if isinstance(n, py_ast.FunctionDef) and n.name == function
    )
    built = {
        kw.value.value
        for call in py_ast.walk(node)
        if isinstance(call, py_ast.Call) and isinstance(call.func, py_ast.Name) and call.func.id == "_vnf_refusal"
        for kw in call.keywords
        if kw.arg == "reason" and isinstance(kw.value, py_ast.Constant)
    }
    assert reason in built and reason_category(reason) == "refused"


@pytest.mark.parametrize("version", WAIT_SDK)
def test_mouse_only_dismiss_follows_reroute_and_modifier_passes_returns_true(version: str) -> None:
    from shim_spec_helpers import advance_keyboard, advance_pause

    mouse_only = {"dismiss": ["mouseup_1"], "button_select": ["mouseup_1"]}
    p = wait_model(version)
    advance_keyboard(p, mouse_only)

    class Jump(Exception):
        pass

    p.ns["_VNF_CONTROL_EXCEPTIONS"] = p.ns["_VNF_CONTROL_EXCEPTIONS"] + (Jump,)

    class RerouteRoot:
        def event(self, ev, x, y, st):
            raise Jump("caught")

    with pytest.raises(Jump):
        advance_pause(p, RerouteRoot())
    assert [r["success"] for r in p.receipts] == [True]

    p2 = wait_model(version)
    advance_keyboard(p2, {"dismiss": ["shift_K_RETURN"], "button_select": ["mouseup_1"]})

    class Passes:
        def event(self, ev, x, y, st):
            return None

    assert advance_pause(p2, Passes()) is True


def test_click_through_root_answering_branch_and_declined_release_unconfirmed_fields() -> None:
    from shim_spec_helpers import Event, click_helpers

    ns, *_ = click_helpers()

    class IgnoreEvent(Exception):
        pass

    scene, focus_api = NS(focused=None), NS(argument=None)
    context = NS(scene_lists=scene)
    pg = NS(MOUSEBUTTONDOWN=5, MOUSEBUTTONUP=6, event=NS(Event=lambda kind, **f: Event(type=kind, **f)))
    ns["renpy"] = NS(
        game=NS(context=lambda: context),
        display=NS(behavior=NS(pygame=pg), focus=focus_api, core=NS(IgnoreEvent=IgnoreEvent)),
    )
    focus = NS(x=0, y=0, w=10, h=10, arg=None)

    class Answering:
        def event(self, ev, x, y, st):
            if ev.type == pg.MOUSEBUTTONDOWN:
                raise IgnoreEvent()
            return "value"

    assert ns["_vnf_click_through_root"](object(), (Answering(), focus)) == (True, True, "value")

    e = modal_engine()
    root = e.add("owned_shop", label="Sell")
    widget = root.child
    e.ns["renpy"].display.behavior = NS(Button=type(widget), pygame=None)
    e.ns["_vnf_button_event_overridden"] = lambda w: w is widget
    e.ns["_vnf_click_root_target"] = lambda w, owner: ("root", "focus")
    e.ns["_vnf_click_through_root"] = lambda w, target: (True, False, None)
    receipts: list[dict] = []
    push = e.ns["_vnf_client"].push_event

    def record(event, *args, **kwargs):
        receipts.append(event)
        return push(event, *args, **kwargs)

    e.ns["_vnf_client"].push_event = record
    e.publish()
    e.act("owned_shop:Sell")
    final = [r for r in receipts if r.get("nonce") == "owned-act" and "success" in r][-1]
    assert final["success"] is False and final["reason"] == "click_outcome_unconfirmed"
    assert final["execution_applied"] is True and final["mutation_may_have_applied"] is True
    assert final["retry_safe"] is False and "nothing happened" not in final["error"]


def test_fault_after_partial_typing_reports_partial_outcome_and_redacts_text() -> None:
    from shim_spec_helpers import _WidthInput, faulting_input_attempt

    widget = _WidthInput(200)
    delivery = {"accepted": True, "input_nonce": "n-1", "text": "Max", "submitted": False}
    ns = load_shim_functions(
        "_vnf_show_input_text",
        "_vnf_constrain_input_text",
        namespace={
            "_vnf_find_input_widget": lambda: widget,
            "_vnf_synthetic_input_req": None,
            "_vnf_request": NS(input_delivery=delivery),
            "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS())),
        },
    )
    ns["_vnf_input_observation_current"] = lambda: True
    assert ns["_vnf_show_input_text"]("Ma") is True
    assert widget.content == "Ma" and widget.changes == ["Ma"]
    events, _request, scope = faulting_input_attempt(delivery)[:3]
    resolved, = [e for e in events if e["type"] == "input_resolved"]
    assert resolved["success"] is False
    assert "not entered" not in resolved["reason"] and "partly typed" in resolved["reason"]
    assert "Max" not in repr(resolved) and "Ma" not in resolved["reason"]
    assert scope.request_id is None
