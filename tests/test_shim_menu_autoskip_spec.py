"""Canonical pure-shim specification for menu row discovery, per-menu setup isolation, and autoskip overlay/mouse ownership."""
from __future__ import annotations

import types
from types import SimpleNamespace as NS

from hypothesis import example, given, settings, strategies as st
import pytest

from shim_spec_helpers import (
    Button,
    ChoiceReturn,
    Container,
    Return,
    arm,
    draw,
    handover_pipeline,
    menu_engine,
    modal_engine,
    mouse_pipeline,
)
from shim_spec_helpers import install_fixture_menu_owner, load_shim_functions


def _autoskip_overlay_pipeline(monkeypatch: pytest.MonkeyPatch, legacy_engine: bool = False):
    ns, mouse, contexts = mouse_pipeline(monkeypatch)
    env = {"now": 8.0, "modal": False, "guard": False, "nonmodal": False, "unavailable": False}
    ended, transformed = [], []
    ns["vnf_player"].scrape_visible_list = None
    ns["vnf_player"].debug = False
    ns["_vnf_time_monotonic"] = lambda: env["now"]
    ns["_VNF_VISIBLE_SCRAPE_SKIP"] = set()

    class ScreenDisplayable:
        def __init__(self, name: str):
            self.child = object()
            self.tag, self.layer, self.phase = name, "screens", 1
            self.modal = name == "modal"
            self.scope = {}
            self.screen = NS() if legacy_engine else NS(sensitive=True)

    ns["renpy"].config.layers = ["screens"]
    ns["renpy"].config.top_layers = []
    ns["renpy"].display.screen = NS(ScreenDisplayable=ScreenDisplayable, OLD=4, HIDE=3)
    ns["renpy"].python = NS(py_eval=lambda expression, **_kw: expression)
    ns["_vnf_is_renpy6"] = legacy_engine
    screens = {nm: ScreenDisplayable(nm) for nm in ("modal", "guard", "nonmodal")}

    def scene_lists():
        if env["unavailable"]:
            raise RuntimeError("screen observation unavailable")
        return NS(layers={"screens": [NS(tag=nm, displayable=scr) for nm, scr in screens.items() if env[nm]]})

    def get_screen(name: str, layer=None):
        if env["unavailable"]:
            raise RuntimeError("screen lookup unavailable")
        return screens.get(name) if env.get(name) else None

    ns["renpy"].exports.scene_lists = scene_lists
    ns["renpy"].exports.get_screen = get_screen
    ns["renpy"].exports.end_interaction = ended.append
    ns["_vnf_walk_screen"] = lambda screen, data, **_walk: None
    ns = load_shim_functions(
        "_vnf_refresh_transform_pause_reasons",
        "_vnf_get_showing_screens",
        "_vnf_apply_screen_transforms",
        "_vnf_has_modal_overlay",
        namespace=ns,
    )

    def guard_transform(rows):
        transformed.append([row["_tag"] for row in rows])
        if any(row["_tag"] == "guard" for row in rows):
            ns["_vnf_autoskip"].pause_reasons.append("owned test guard")
        return rows

    ns["_vnf_screen_transforms"] = [(50, guard_transform)]
    ns = load_shim_functions("_vnf_periodic_auto_resolve", namespace=ns)
    return ns, mouse, contexts, env, ended, transformed


@pytest.mark.parametrize("legacy_engine", [False, True])
@pytest.mark.parametrize("blocker", ["modal", "guard"])
def test_sma_live_overlay_releases_only_autoskip_mouse_claim_and_resumes_once(
    monkeypatch: pytest.MonkeyPatch, legacy_engine: bool, blocker: str
) -> None:
    ns, mouse, _, env, ended, transformed = _autoskip_overlay_pipeline(monkeypatch, legacy_engine)
    arm(ns)
    ns["_vnf_periodic_auto_resolve"]()
    assert all(mouse.blocked.values())
    state = ns["_vnf_autoskip"]
    owner, choices, deadline = state.resolve_owner, state.resolve_choices, state.resolve_after
    ns["_vnf_block_mouse"]()
    env[blocker] = True
    env["now"] = 12.0
    for _ in range(3):
        ns["_vnf_periodic_auto_resolve"]()
        assert not ended and not state.highlighted
        assert (state.resolve_owner, state.resolve_after) == (owner, deadline)
        assert state.resolve_choices is choices and state.resolve_value == "continue"
        assert mouse.blocked == {0: False, 1: True, 2: True}
    assert transformed
    if blocker == "guard":
        assert state.pause_reasons == ["owned test guard"]
    env[blocker] = False
    ns["_vnf_periodic_auto_resolve"]()
    ns["_vnf_periodic_auto_resolve"]()
    assert ended == ["continue"] and not state.pause_reasons and state.resolve_value is None
    assert mouse.blocked == {0: False, 1: True, 2: True}
    ns["_vnf_unblock_mouse"]()
    assert mouse.blocked == {0: False, 1: True, 2: True}
    ns["_vnf_release_mouse_claim"]("external_request")
    assert not any(mouse.blocked.values())


def test_sma_autoskip_discovery_failures_and_partial_explicit_lookups_hold_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns0, _, _, env0, _, _ = _autoskip_overlay_pipeline(monkeypatch)
    env0["guard"] = True
    assert ns0["_vnf_refresh_transform_pause_reasons"]()
    env0["guard"] = False
    assert not ns0["_vnf_refresh_transform_pause_reasons"]() and ns0["_vnf_autoskip"].pause_reasons == []

    for explicit_list in (False, True):
        for known_guard in (False, True):
            with monkeypatch.context() as mp:
                ns, mouse, _, env, ended, _ = _autoskip_overlay_pipeline(mp)
                if explicit_list:
                    ns["vnf_player"].scrape_visible_list = ["guard"]
                arm(ns)
                env.update(now=12.0, guard=known_guard)
                if known_guard:
                    ns["_vnf_periodic_auto_resolve"]()
                    assert ns["_vnf_autoskip"].pause_reasons == ["owned test guard"]
                ns["_vnf_block_mouse"]()
                env["unavailable"] = True
                for _ in range(2):
                    ns["_vnf_periodic_auto_resolve"]()
                    assert ended == [] and ns["_vnf_autoskip"].resolve_value == "continue" and ns["_vnf_autoskip"].resolve_after == 10.0
                    assert mouse.blocked == {0: False, 1: True, 2: True}
                    assert ns["_vnf_autoskip"].pause_reasons == (["owned test guard"] if known_guard else [])
                env.update(unavailable=False, guard=False)
                ns["_vnf_periodic_auto_resolve"]()
                ns["_vnf_periodic_auto_resolve"]()
                assert ended == ["continue"] and ns["_vnf_autoskip"].pause_reasons == []

    with monkeypatch.context() as mp:
        ns_m, _, _, env_m, ended_m, _ = _autoskip_overlay_pipeline(mp)
        ns_m["vnf_player"].scrape_visible_list = []
        arm(ns_m)
        env_m.update(now=12.0, modal=True)
        orig_sl = ns_m["renpy"].exports.scene_lists
        obs = []
        ns_m["renpy"].exports.scene_lists = lambda: (obs.append(True), (_ for _ in ()).throw(RuntimeError("modal unavailable")) if len(obs) == 2 else orig_sl())[1]
        ns_m["_vnf_periodic_auto_resolve"]()
        assert len(obs) == 2 and not ended_m and ns_m["_vnf_autoskip"].resolve_value == "continue"
        ns_m["renpy"].exports.scene_lists = orig_sl
        ns_m["_vnf_periodic_auto_resolve"]()
        assert not ended_m
        env_m["modal"] = False
        ns_m["_vnf_periodic_auto_resolve"]()
        assert ended_m == ["continue"]

    with monkeypatch.context() as mp:
        ns_p, _, _, env_p, ended_p, _ = _autoskip_overlay_pipeline(mp)
        ns_p["vnf_player"].scrape_visible_list = ["nonmodal", "guard"]
        env_p.update(now=12.0, nonmodal=True, guard=True)
        arm(ns_p)
        ns_p["_vnf_periodic_auto_resolve"]()
        orig_gs = ns_p["renpy"].exports.get_screen
        ns_p["renpy"].exports.get_screen = lambda nm: (_ for _ in ()).throw(RuntimeError("lookup failed")) if nm == "guard" else orig_gs(nm)
        ns_p["_vnf_periodic_auto_resolve"]()
        assert not ended_p and ns_p["_vnf_autoskip"].pause_reasons == ["owned test guard"]
        ns_p["renpy"].exports.get_screen = orig_gs
        env_p.update(nonmodal=False, guard=False)
        ns_p["_vnf_periodic_auto_resolve"]()
        assert ended_p == ["continue"]


def test_sma_nonmodal_dispatch_blocker_precheck_and_transform_owner_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for deadline in (0, 10.0):
        with monkeypatch.context() as mp:
            ns, _, _, env, ended, transformed = _autoskip_overlay_pipeline(mp)
            arm(ns)
            ns["_vnf_autoskip"].resolve_after = deadline
            env.update(now=12.0, nonmodal=True)
            ns["_vnf_periodic_auto_resolve"]()
            assert ended == ["continue"] and transformed == [["nonmodal"]]
        for blocker in ("modal", "guard"):
            with monkeypatch.context() as mp:
                ns_b, mouse_b, _, env_b, ended_b, _ = _autoskip_overlay_pipeline(mp)
                arm(ns_b)
                ns_b["_vnf_autoskip"].resolve_after = deadline
                env_b[blocker] = True
                env_b["now"] = 12.0
                ns_b["_vnf_periodic_auto_resolve"]()
                assert not ended_b and not any(mouse_b.blocked.values()) and not ns_b["_vnf_autoskip"].highlighted
                assert ns_b["_vnf_autoskip"].resolve_after == deadline and ns_b["_vnf_autoskip"].resolve_value == "continue"

    for change in ("disable", "owner", "depth", "replace"):
        with monkeypatch.context() as mp:
            ns_c, mouse_c, ctxs_c, env_c, ended_c, _ = _autoskip_overlay_pipeline(mp)
            arm(ns_c)
            ns_c["_vnf_periodic_auto_resolve"]()
            ns_c["_vnf_block_mouse"]()
            env_c.update(now=12.0, nonmodal=True)

            def _inv(rows, ch=change, n=ns_c, cx=ctxs_c):
                if ch == "disable":
                    n["vnf_player"].enabled = False
                elif ch == "depth":
                    cx.append(object())
                else:
                    n["_vnf_runtime"].active_menu_serial = 2
                    if ch == "replace":
                        n["_vnf_autoskip"].clear_resolve()
                        arm(n)
                return rows

            ns_c["_vnf_screen_transforms"][:] = [(50, _inv)]
            ns_c["_vnf_periodic_auto_resolve"]()
            assert not ended_c and mouse_c.blocked == {0: False, 1: True, 2: True}
            if change in ("disable", "owner"):
                assert ns_c["_vnf_autoskip"].resolve_value is None
            else:
                assert ns_c["_vnf_autoskip"].resolve_value == "continue"
                assert ns_c["_vnf_autoskip"].resolve_owner == (2 if change == "replace" else 1)


@settings(max_examples=90, deadline=None)
@example(["disable", "other_on"])
@example(["other_on", "other_off"])
@given(
    st.lists(
        st.sampled_from([
            "arm", "time", "tick", "modal_on", "modal_off", "guard_on", "guard_off",
            "nonmodal_on", "nonmodal_off", "depth_on", "depth_off", "owner_change",
            "disable", "enable", "other_on", "other_off",
            "observation_lost", "observation_recovered",
        ]),
        min_size=1,
        max_size=45,
    )
)
def test_sma_generated_autoskip_transitions_match_declarative_menu_model(operations: list[str]) -> None:
    with pytest.MonkeyPatch.context() as patch:
        ns, mouse, contexts, env, ended, _ = _autoskip_overlay_pipeline(patch)
        now, owner, pending, highlighted, other = 8.0, 1, None, False, False
        native_contexts = [contexts[0], object()]
        enabled, modal, guard, depth = True, False, False, 1
        expected: list[str] = []
        for op in operations:
            if op == "arm":
                ns["_vnf_autoskip"].clear_resolve()
                arm(ns)
                ns["_vnf_autoskip"].resolve_depth = depth
                ns["_vnf_autoskip"].resolve_after = now + 2
                pending, highlighted = (owner, depth, now + 2), False
            elif op == "time":
                now += 3
                env["now"] = now
            elif op in ("modal_on", "modal_off", "guard_on", "guard_off", "nonmodal_on", "nonmodal_off"):
                fld, sw = op.split("_")
                env[fld] = sw == "on"
                modal, guard = env["modal"], env["guard"]
            elif op in ("depth_on", "depth_off"):
                depth = 2 if op == "depth_on" else 1
                contexts[:] = native_contexts[:depth]
            elif op == "owner_change":
                owner += 1
                ns["_vnf_runtime"].active_menu_serial = owner
            elif op in ("disable", "enable"):
                enabled = op == "enable"
                ns["vnf_player"].enabled = enabled
            elif op in ("observation_lost", "observation_recovered"):
                env["unavailable"] = op == "observation_lost"
            elif op == "other_on":
                other = other or enabled
                ns["_vnf_block_mouse"]()
            elif op == "other_off":
                other = False
                ns["_vnf_release_mouse_claim"]("external_request")
            else:
                if not enabled or (pending is not None and pending[0] != owner):
                    pending, highlighted = None, False
                elif pending is not None:
                    if pending[1] != depth or modal or guard or env["unavailable"]:
                        highlighted = False
                    elif now >= pending[2]:
                        expected.append("continue")
                        pending, highlighted = None, False
                    else:
                        highlighted = True
                ns["_vnf_periodic_auto_resolve"]()
            assert ended == expected
            assert bool(ns["_vnf_autoskip"].resolve_value is not None) == (pending is not None)
            assert ns["_vnf_autoskip"].highlighted == highlighted
            assert mouse.blocked == {0: highlighted, 1: highlighted or other, 2: highlighted or other}
            if pending is not None:
                assert (ns["_vnf_autoskip"].resolve_owner, ns["_vnf_autoskip"].resolve_depth, ns["_vnf_autoskip"].resolve_after) == pending


def test_sma_shared_menu_row_walk_single_pass_control_exits_sections_and_modals() -> None:
    class NativeJump(Exception):
        pass

    for claim in (False, True):
        p = handover_pipeline()
        seen = []

        def _hide(rows, _ctx):
            for r in rows:
                if r["source"] == "choice":
                    r["hidden"] = True
            return rows

        def _native(_items, p_ref=p, cl=claim, s_ref=seen):
            p_ref.render()
            mn = p_ref.ns["_vnf_autoskip"].resolve_menu
            if cl:
                p_ref.ns["_vnf_action_transforms"].append((30, _hide))
            bef = len(p_ref.walks)
            rdy = p_ref.ns["_vnf_autoskip_ready"](mn["choices"], mn["value_map"], mn["native_input"], mn)
            s_ref.append((rdy, len(p_ref.walks) - bef, "transform_choice_setup" in p_ref.ns["_vnf_autoskip"].pause_reasons))
            return 0

        p.run(_native)
        assert seen == [(not claim, 1, claim)]

    p_nf = handover_pipeline()
    p_nf.ns["_vnf_action_transforms"].append((30, lambda _r, _c: []))
    assert p_nf.ns["_vnf_autoskip_transform_claims"]([], {1: 0}, None, None) is False

    p_jmp = handover_pipeline()
    p_jmp.ns["vnf_player"].auto_skip_single_choice = False
    p_jmp.ns["_VNF_CONTROL_EXCEPTIONS"] = tuple(p_jmp.ns["_VNF_CONTROL_EXCEPTIONS"]) + (NativeJump,)
    orig_w = p_jmp.ns["_vnf_walk_screen"]
    p_jmp.ns["_vnf_walk_screen"] = lambda rt, dt, *a, **kw: (_ for _ in ()).throw(NativeJump("owned jump")) if dt.get("_tag") == "trap" else orig_w(rt, dt, *a, **kw)
    p_jmp.screens["trap"] = Container()
    with pytest.raises(NativeJump):
        p_jmp.run(lambda _it: 0)

    p_lazy = handover_pipeline()
    p_lazy.ns["_VNF_CONTROL_EXCEPTIONS"] += (NativeJump,)
    with pytest.raises(NativeJump):
        p_lazy.ns["_vnf_walk_action_screens"]([("owned", NS(child=None, update=lambda: (_ for _ in ()).throw(NativeJump("lazy jump"))))], input_snapshot=([], []))

    p_sec = handover_pipeline()
    p_sec.ns["vnf_player"].auto_skip_single_choice = False
    p_sec.screens["extra"] = Container(Button("First", Return(1)), Button("Second", Return(2)))
    p_sec.ns["_vnf_screen_section_depths"]["extra"] = 0
    secs: list[list[int]] = []
    p_sec.ns["_vnf_screen_transforms"].append((60, lambda scrs: (secs.extend([b.get("_section") for b in s["buttons"]] for s in scrs if s["_tag"] == "extra"), scrs)[1]))
    p_sec.run(lambda _it: 0)
    assert secs and all(s == [0, 1] for s in secs)

    p_mod = handover_pipeline()
    p_mod.ns["vnf_player"].auto_skip_single_choice = False
    p_mod.screens["extra"] = Container(Button("Other", Return(1)))
    orig_snap = p_mod.ns["_vnf_screen_input_snapshot"]
    p_mod.ns["_vnf_screen_input_snapshot"] = lambda: (lambda recs, reach: ([r[:5] + ((True,) if r[1] == "extra" else (r[5],)) for r in recs], reach))(*orig_snap())
    ctxs: list[list[str]] = []
    p_mod.ns["_vnf_action_transforms"].append((5, lambda rows, ctx: (ctxs.append(list(ctx["modal_screens"])), rows)[1]))
    p_mod.run(lambda _it: 0)
    assert p_mod.screens["extra"].modal is False and ctxs and all(c == ["extra"] for c in ctxs)


def test_sma_per_menu_record_setup_isolation_across_nested_and_suspended_menus() -> None:
    p = handover_pipeline()
    p.ns["vnf_player"].auto_skip_single_choice = False
    runtime = p.ns["_vnf_runtime"]

    def _run_two(native, tag: str):
        def _setup(rows, _ctx):
            for r in rows:
                if r.get("source") == "choice" and r.get("choice_value_index") == 1:
                    r["pre_set"] = [("owner", tag)]
                    r["pre_resolve_steps"] = [{"type": "wait", "duration": 0, "owner": tag}]
            return rows

        p.ns["_vnf_action_transforms"].append((30, _setup))
        try:
            items = [("Left " + tag, ChoiceReturn("l-" + tag)), ("Right " + tag, ChoiceReturn("r-" + tag))]
            return p.ns["_vnf_make_menu_wrapper"](native)(items)
        finally:
            p.ns["_vnf_action_transforms"].remove((30, _setup))

    def _parent(_items):
        rec = p.ns["_vnf_current_menu_context"][0]
        p_sets = runtime._vnf_choice_pre_sets
        assert rec["choice_pre_sets"] is p_sets and p_sets[1] == [("owner", "parent")]
        p.contexts.append(NS(current=("owned.rpy", 30)))

        def _child(_c_items):
            c_rec = p.ns["_vnf_current_menu_context"][0]
            assert c_rec is not rec and runtime._vnf_choice_pre_sets is c_rec["choice_pre_sets"]
            assert runtime._vnf_choice_pre_sets[1] == [("owner", "child")]
            runtime._vnf_choice_pre_resolve_steps.pop(1, None)
            return "l-child"

        _run_two(_child, "child")
        p.contexts.pop()
        assert rec["choice_pre_sets"] is p_sets and rec["choice_pre_sets"][1] == [("owner", "parent")]
        assert rec["choice_pre_resolve_steps"][1][0]["owner"] == "parent"
        p.ns["_vnf_resume_parent_menu"]()
        assert p.ns["_vnf_current_menu_context"][0] is rec and runtime._vnf_choice_pre_sets is p_sets
        assert runtime._vnf_choice_pre_resolve_steps is rec["choice_pre_resolve_steps"]
        return "l-parent"

    assert _run_two(_parent, "parent") == "l-parent"
    assert len([e for e in p.events if e["type"] == "choice_request"]) == 3

    rt_s = NS(timeline_serial=3, active_menu_serial=7, suspended_menus=[], _vnf_current_interactions=["live rows"], _vnf_choice_pre_sets={1: "live"}, _vnf_choice_pre_resolve_steps={1: ["live"]}, _vnf_pipeline_shared={"k": 1}, _vnf_last_visible_scrape_hash=None)
    mn_s = {"native_input": (6, 3, object(), 1), "req_id": "r", "choices": [], "value_map": {}}
    ns_s = load_shim_functions("_vnf_suspend_foreign_menu", namespace={"_vnf_runtime": rt_s, "_vnf_current_menu_context": [mn_s], "_vnf_autoskip": NS(clear_resolve=lambda: None), "_vnf_shim_resolved_flag": [False], "_vnf_menu_is_current": lambda _m: False, "_vnf_report_pending_choice": lambda *_a: None, "_vnf_client": NS(push_event=lambda _e: None), "_vnf_clear_active_request": lambda *_a: None, "_vnf_deferred_choice": [None], "_vnf_pending_vis_check": [None]})
    assert ns_s["_vnf_suspend_foreign_menu"]() is True
    (outer_s, _), = rt_s.suspended_menus
    assert outer_s["menu"] is mn_s and "choice_pre_sets" not in outer_s and mn_s["choice_pre_sets"] == {1: "live"}


def test_sma_visibility_renumbering_rebases_menu_setup_and_orders_screen_buttons() -> None:
    labels = ["Left", "Secret", "Right"]
    values = {"Left": "l", "Secret": "s", "Right": "r"}

    def _run_vis(
        btn_idx: int | None, btn_type: str, hidden: set[str], restore: bool,
        with_setup: bool = False, positive_unrendered: bool = False,
    ):
        pushed = []
        rendered = [] if positive_unrendered else [lbl for lbl in labels if lbl not in hidden]
        ns = load_shim_functions("_vnf_periodic_vis_check", namespace={
            "vnf_player": types.SimpleNamespace(enabled=True, vis_check_filter=None, debug=False),
            "_vnf_get_showing_screens": lambda: [("choice", object())],
            "_vnf_collect_button_actions": lambda _s, out, _n: out.extend([(None, ChoiceReturn(values[lbl]), lbl, "choice") for lbl in rendered]),
            "_vnf_normalize_quotes": lambda s: s,
            "_vnf_client": types.SimpleNamespace(cancel_request_retry=lambda _r: None, push_request=lambda _k, **kw: pushed.append(kw) or "req-2", push_event=lambda _e: None),
            "_vnf_current_menu_context": [None], "_vnf_deferred_choice": [None], "_vnf_pending_vis_check": [None],
            "_vnf_request": types.SimpleNamespace(request_id=None), "_vnf_set_active_choice_request": lambda *_a, **_k: None,
        })
        rt = ns["_vnf_runtime"]
        c_rows = [{"id": str(i + 1), "display_label": lbl, "type": "choice", "source": "choice", "index": i + 1, "choice_index": i + 1} for i, lbl in enumerate(labels)]
        rt._vnf_current_interactions = [] if with_setup else [dict(r) for r in c_rows] + ([{"id": "choice:Leave", "display_label": "Leave", "type": btn_type, "source": "button", "screen": "choice", "index": btn_idx}] if btn_idx is not None else [])
        rt._vnf_interaction_aliases, rt._vnf_interaction_raw_refs = {}, {}
        req_kw = {"choices": list(labels)} if with_setup else {"choices": list(labels), "interactions": [dict(r) for r in c_rows]}
        pend = {"wrapper_req": ["req-1"], "req_id": "req-1", "choices": [{"label": lbl, "index": i + 1} for i, lbl in enumerate(labels)], "value_map": {1: "l", 2: "s", 3: "r"}, "choice_labels": list(labels), "req_kwargs": req_kw}
        if restore or positive_unrendered:
            pend.update(positive_only=True, visibility_restore=restore)
            ns["_vnf_hidden_menu_indices"] = lambda _p: {i + 1 for i, lbl in enumerate(labels) if lbl in hidden}
        mn = dict(pend, native_input=(rt.active_menu_serial, rt.timeline_serial, ns["renpy"].game.context(), len(ns["renpy"].game.contexts)))
        mn["scope"] = ns["_VNFRequestScope"]("choice_request")
        mn["scope"].request_id = "req-1"
        ns["_vnf_bind_menu_setup"](mn, {3: [("at", "right")]} if with_setup else {}, {3: [{"type": "wait"}]} if with_setup else {})
        ns["_vnf_current_menu_context"][0] = mn
        ns["_vnf_pending_vis_check"][0] = pend
        ns["_vnf_periodic_vis_check"]()
        assert pushed
        return pushed[-1], rt, mn

    req_st, rt_st, mn_st = _run_vis(None, "choice", {"Secret"}, False, with_setup=True)
    assert req_st["choices"] == ["Left", "Right"]
    assert mn_st["choice_pre_sets"] == {2: [("at", "right")]} and mn_st["choice_pre_sets"] is rt_st._vnf_choice_pre_sets
    assert [c["label"] for c in _run_vis(None, "choice", {"Secret"}, False, positive_unrendered=True)[0]["choices"]] == ["Left", "Right"]
    assert [c["label"] for c in _run_vis(None, "choice", set(), True, positive_unrendered=True)[0]["choices"]] == ["Left", "Secret", "Right"]

    for b_idx, b_tp, hid, rst, order in (
        (4, "choice", {"Secret"}, False, ["Left", "Right", "Leave"]),
        (3, "choice", set(), True, ["Left", "Secret", "Right", "Leave"]),
        (3, "other", set(), True, ["Left", "Secret", "Right", "Leave"]),
    ):
        req, rt_b, _ = _run_vis(b_idx, b_tp, hid, rst)
        rows = req["interactions"]
        assert [r["display_label"] for r in rows] == order and [r["index"] for r in rows] == list(range(1, len(order) + 1))
        assert req["choices"] == [{"id": str(i + 1), "label": lbl} for i, lbl in enumerate(labels) if lbl not in hid]
        assert rows[-1].get("choice_index") is None and [b["index"] for b in req["screen_buttons"]] == [rows[-1]["index"]]
        assert [r["index"] for r in rt_b._vnf_current_interactions] == [r["index"] for r in rows]


def test_sma_pre_activation_menu_planning_autoskip_claims_chosen_and_substitutions() -> None:
    for st_m in ("drawn", "not_drawn", "publication", "new_menu"):
        e = modal_engine()
        install_fixture_menu_owner(e.ns)
        cur = e.ns["_vnf_current_menu_context"][0]
        cur["value_map"] = {1: "shut"}
        seen_v: list[tuple[str, int]] = []
        e.ns["_vnf_menu_pointer_verdict"] = lambda val, _sn, key, s=seen_v: (s.append((val, key)), "disabled")[1]
        e.ns["_vnf_request"].value_map = None
        mn = cur
        if st_m != "not_drawn":
            e.ns["_vnf_note_menu_interaction"]()
        if st_m in ("publication", "new_menu"):
            mn = {"native_input": cur["native_input"], "value_map": {1: "shut"}}
            if st_m == "new_menu":
                e.ns["_vnf_current_menu_context"][0] = mn
        rows = e.ns["_vnf_action_transform_modal_filter"]([{"source": "choice", "label": "Locked door", "choice_value_index": 1, "index": 1}], {"_choice_menu": mn})
        if st_m == "drawn":
            assert seen_v == [("shut", 1)] and rows[0]["disabled"] and rows[0]["index"] is None and rows[0]["reason"] == "choice_disabled"
        else:
            assert seen_v == [] and not rows[0].get("disabled") and rows[0]["index"] == 1

    e_s = modal_engine()
    install_fixture_menu_owner(e_s.ns)
    mn_s = e_s.ns["_vnf_current_menu_context"][0]
    mn_s["value_map"] = {1: "shut"}
    e_s.ns["_vnf_note_menu_interaction"]()
    assert e_s.ns["_vnf_menu_listing_map"](mn_s) == {1: "shut"}
    e_s.ns["_vnf_runtime"].active_menu_serial = (e_s.ns["_vnf_runtime"].active_menu_serial or 0) + 1
    assert e_s.ns["_vnf_menu_listing_map"](mn_s) == {}

    for clm in (None, "pre_set", "pre_resolve_steps", "hidden"):
        p_c = handover_pipeline()

        def _clm_row(acts, _ctx, c=clm):
            for r in acts:
                if r["source"] == "choice" and c == "hidden":
                    r["hidden"] = True
                elif r["source"] == "choice" and c == "pre_set":
                    r["pre_set"] = [("owned_flag", 1)]
                elif r["source"] == "choice" and c == "pre_resolve_steps":
                    r["pre_resolve_steps"] = [{"type": "wait", "duration": 0}]
            return acts

        p_c.ns["_vnf_action_transforms"].append((30, _clm_row))
        obs_c = []
        p_c.run(lambda _it, pr=p_c, ob=obs_c: (ob.append((pr.ns["_vnf_autoskip"].resolve_menu is not None, any(ev["type"] == "choice_request" for ev in pr.events))), 0)[1])
        assert obs_c[0] == ((True, False) if clm is None else (False, False) if clm == "hidden" else (False, True))

    pers = NS(_chosen=None)
    end_c: list[str] = []
    ns_lv = load_shim_functions("_vnf_run_menu_choice", namespace={
        "renpy": NS(game=NS(persistent=pers), exports=NS(end_interaction=end_c.append)),
        "_vnf_request": NS(choice_attempt={}, action_nonce=None),
        "_vnf_external_action_urls": lambda _a: [], "_vnf_choice_setup_apply": lambda *_a: None,
        "_vnf_finish_choice_attempt": lambda *_a, **_k: None, "_vnf_record_menu_completion": lambda *_a, **_k: None,
    })
    ns_lv["_vnf_run_menu_choice"]("north", plan={"kind": "legacy_value", "verdict": "clipped", "error": None, "widget": None, "action": None, "owner": None, "frame": {"items": (("Go west", "west"), ("Go north", "north")), "location": ("game.rpy", 7)}, "pre_sets": (), "ordinal": 1, "index": 2, "value": "north", "label": "Go north"})
    assert end_c == ["north"] and pers._chosen == {(("game.rpy", 7), "Go north"): True}

    for en_sub in (True, False):
        cfg = NS(new_substitutions=en_sub)
        ns_sb = load_shim_functions("_vnf_substitute", namespace={"renpy": NS(config=cfg, substitutions=NS(substitute=lambda s, scope=None, force=False, translate=True, c=cfg: (s, False) if (not c.new_substitutions and not force) else (s.replace("[name]", "Ada"), True)))})
        assert ns_sb["_vnf_substitute"]("Hello [name]") == ("Hello Ada" if en_sub else "Hello [name]")


def test_sma_transform_withheld_choices_vs_engine_insensitive_choices_across_scrapes() -> None:
    def _disable(lbl: str):
        return lambda rows, _ctx: ([r.__setitem__("disabled", True) for r in rows if r["source"] == "choice" and r["label"] == lbl], rows)[1]

    def _hide(lbl: str):
        return lambda rows, _ctx: ([r.__setitem__("hidden", True) for r in rows if r["source"] == "choice" and r["label"] == lbl], rows)[1]

    def _scraped(eng):
        return [(r["label"], bool(r.get("is_disabled"))) for r in eng.p.bridge.get_state()["game_state"]["full_items"]]

    e1 = menu_engine(("Path one", "Path two"))
    e1.ns["_vnf_action_transforms"].append((40, _disable("Path two")))

    def _nat1(_it):
        draw(e1)
        for _ in range(2):
            e1.scrape()
            assert _scraped(e1) == [("Path one", False), ("Path two", True)]
        return 11

    assert e1.ns["_vnf_make_menu_wrapper"](_nat1)(e1.items) == 11

    e2 = menu_engine(("Path one", "Path two"))
    e2.items[1][1].sensitive = False

    def _nat2(_it):
        draw(e2, [0])
        e2.scrape()
        assert _scraped(e2) == [("Path one", False)]
        return 11

    assert e2.ns["_vnf_make_menu_wrapper"](_nat2)(e2.items) == 11

    for withhold in (_disable, _hide):
        e3 = menu_engine(("Path one", "Path two"))
        e3.ns["_vnf_action_transforms"].append((40, withhold("Path two")))

        def _nat3(_it, eng=e3):
            assert eng.ns["_vnf_request"].value_map == {1: 11}
            draw(eng)
            eng.scrape()
            assert eng.ns["_vnf_request"].value_map == {1: 11}
            assert eng.ns["_vnf_current_menu_context"][0]["value_map"] == {1: 11}
            return 11

        assert e3.ns["_vnf_make_menu_wrapper"](_nat3)(e3.items) == 11


def test_sma_withheld_handover_pipeline_run_render() -> None:
    for mode in ("drop", "disabled"):
        p_as = handover_pipeline()

        def _tf(rows, _ctx, m=mode):
            if m == "drop":
                return [r for r in rows if r.get("source") != "choice"]
            for r in rows:
                if r.get("source") == "choice":
                    r.update(disabled=True, index=None)
            return rows

        p_as.ns["_vnf_action_transforms"].append((30, _tf))

        def _nat_as(_items, pipe=p_as):
            pipe.render()
            pipe.env["now"] = 12
            pipe.ns["_vnf_periodic_auto_resolve"]()
            assert pipe.ends == []
            return 0

        p_as.run(_nat_as)

    def _run_menu(override: bool, withheld: str | None, make_items):
        p = handover_pipeline()
        p.ns["vnf_player"].auto_skip_predicate = lambda _lbl: False
        p.ns["vnf_player"].allow_user_override = override

        def _wh(rows, _ctx):
            for r in rows:
                if r["source"] == "choice" and not r.get("caption") and withheld:
                    r[withheld] = True
            return rows

        p.ns["_vnf_action_transforms"].append((35, _wh))
        nat_calls = []

        def _run(items):
            nat_calls.append(items)
            return 0

        p.ns["_vnf_original_display_menu"] = p.ns["_vnf_sdk_display_menu"] = _run
        p.ns["_vnf_make_menu_wrapper"](_run)(make_items(p))
        return p, nat_calls

    for withheld in (None, "hidden", "_suppress_pending_choice"):
        p_c, nat_c = _run_menu(True, withheld, lambda p: [("Owned caption.", None), ("Owned container", p.action)])
        reqs = [e for e in p_c.events if e["type"] == "choice_request"]
        assert len(nat_c) == 1
        if withheld is None:
            assert len(reqs) == 1 and [c["label"] for c in reqs[0]["choices"]] == ["Owned container"]
        else:
            assert reqs == [] and [e["text"] for e in p_c.events if e["type"] == "narration"] == ["Owned caption."]

    p_d, nat_d = _run_menu(True, "disabled", lambda p: [("Owned caption.", None), ("Owned locked", p.action)])
    assert len([e for e in p_d.events if e["type"] == "choice_request"]) == 1 and len(nat_d) == 1
    is_opt = p_d.ns["_vnf_menu_row_is_option"]
    base_row = {"source": "choice"}
    assert is_opt(base_row) and is_opt(dict(base_row, disabled=True)) and not is_opt(dict(base_row, source="button"))
    assert all(not is_opt(dict(base_row, **{fld: True})) for fld in ("hidden", "caption", "_suppress_pending_choice"))


def test_sma_withheld_run_menu_type_handover() -> None:
    def _run_menu(override: bool, withheld: str | None, make_items):
        p = handover_pipeline()
        p.ns["vnf_player"].auto_skip_predicate = lambda _lbl: False
        p.ns["vnf_player"].allow_user_override = override

        def _wh(rows, _ctx):
            for r in rows:
                if r["source"] == "choice" and not r.get("caption") and withheld:
                    r[withheld] = True
            return rows

        p.ns["_vnf_action_transforms"].append((35, _wh))
        nat_calls = []

        def _run(items):
            nat_calls.append(items)
            return 0

        p.ns["_vnf_original_display_menu"] = p.ns["_vnf_sdk_display_menu"] = _run
        p.ns["_vnf_make_menu_wrapper"](_run)(make_items(p))
        return p, nat_calls

    for ovr, exp_pub in ((True, 0), (False, 1)):
        p_m, nat_m = _run_menu(ovr, "hidden", lambda p: [("Owned first", p.action), ("Owned second", p.action)])
        assert len([e for e in p_m.events if e["type"] == "choice_request"]) == exp_pub and len(nat_m) == 1

    for wh_late in ("hidden", "_suppress_pending_choice"):
        p_l = handover_pipeline()
        st_l = {"withhold": False}
        p_l.ns["_vnf_action_transforms"].append(
            (35, lambda rows, _c, wf=wh_late, st=st_l: [r.__setitem__(wf, True) or r if (r["source"] == "choice" and not r.get("caption") and st["withhold"]) else r for r in rows])
        )
        handed = []

        def _nat_late(_items, pipe=p_l, st=st_l, ho=handed):
            st["withhold"] = True
            pipe.render()
            for now_t in (100, 102):
                pipe.env["now"] = now_t
                pipe.ns["_vnf_periodic_auto_resolve"]()
            ho.append(pipe.ns["_vnf_autoskip"].handover is None)
            return 0

        p_l.ns["_vnf_original_display_menu"] = p_l.ns["_vnf_sdk_display_menu"] = _nat_late
        p_l.ns["_vnf_make_menu_wrapper"](_nat_late)([("Owned caption.", None), ("Continue", p_l.action)])
        assert handed == [True] and [e for e in p_l.events if e["type"] == "choice_request"] == []
        assert [e["text"] for e in p_l.events if e["type"] == "narration"] == ["Owned caption."]

def test_sma_settler_shimreasonflow_walk_owner_join() -> None:
    import ast as py_ast
    from pathlib import Path
    from shim_spec_helpers import SHIM_TRAMPOLINES, ShimReasonFlow
    from shim_spec_helpers import SHIM, iter_python_blocks, parse_shim_python
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES, reason_category

    settlers = {"_vnf_fail_pre_resolve": None, "_vnf_report_pending_choice": 0, "report_execution": 0}
    marker = "# not refused:"

    def _scan_rows(tr: Any, lns: list[str]) -> list[Any]:
        flw = ShimReasonFlow(tr)
        out = []
        for nd in py_ast.walk(tr):
            if not isinstance(nd, py_ast.Call):
                continue
            nm = getattr(nd.func, "id", None)
            if nm in settlers:
                c_nm, c_args = nm, nd.args
            elif nm in SHIM_TRAMPOLINES and nd.args and getattr(nd.args[0], "id", None) in settlers:
                c_nm, c_args = nd.args[0].id, nd.args[1:]
            else:
                continue
            pos = settlers[c_nm]
            sc = c_args[pos] if pos is not None and len(c_args) > pos else None
            if isinstance(sc, py_ast.Constant) and sc.value is True:
                continue
            kws = {kw.arg: kw.value for kw in nd.keywords}
            ow = getattr(flw.owner(nd), "name", None)
            if ow in settlers and getattr(kws.get("refused"), "id", None) == "refused":
                continue
            out.append(NS(name=c_nm, call=nd, success=sc, keywords=kws, text="\n".join(lns[nd.lineno - 2 : nd.end_lineno]), owner=ow, flow=flw))
        return out

    merged_lns = "\n\n".join(f"# from {Path(str(SHIM)).name}:{ln}\n{blk}" for ln, blk in iter_python_blocks(SHIM.read_text(encoding="utf-8")) if blk).splitlines()
    rows = _scan_rows(parse_shim_python(), merged_lns)
    assert {r.name for r in rows} == set(settlers) and len(rows) > 60 and any(r.call.func.id in SHIM_TRAMPOLINES for r in rows)
    for r in rows:
        rsn_nd = r.keywords.get("reason")
        assert rsn_nd is not None and (r.success is None or isinstance(r.success, py_ast.Constant))
        vals = r.flow.resolve(rsn_nd, r.flow.owner(r.call)) - {None}
        assert vals and vals <= set(ACTION_REASON_CATEGORIES)
        ref_nd = r.keywords.get("refused")
        if isinstance(ref_nd, py_ast.Constant) and ref_nd.value is True:
            assert all(reason_category(v) == "refused" for v in vals) and marker not in r.text
        else:
            assert ref_nd is None and marker in r.text


def test_sma_settler_run_rel_reason_execution() -> None:
    from vnflight import handlers
    from vnflight.action_outcome import action_verdict
    def _run_pr(steps: list[dict[str, Any]], *, dlv: bool = False, idx: int = 0, menu: Any = None, blk: Any = None, hid: set[int] = set(), **extra: Any) -> dict[str, Any]:
        pub: list[Any] = []
        pr = NS(steps=steps, delivered=dlv, step_idx=idx, button_only=False, in_flight=False, final_target=1, final_value_map={1: "b"}, step_start=None, step_focus=False)
        pr.reset = lambda: steps.clear()
        req = NS(action_nonce="n1", choice_attempt=None, obs_start=None, obs_target=None, received_action=None, focus_applied=False, scroll_correction=False, state=None, obs_deadline=None)
        stbs = dict(_VNF_NATIVE_DICT_TYPE=dict, _vnf_preresolve=pr, _vnf_request=req, _VNFRequestState=NS(POLLING="polling"), _vnf_engine_entry=lambda fn, *a, **k: fn(*a, **k), _vnf_release_choice_scroll=lambda: None, _vnf_unblock_mouse=lambda: None, _vnf_runtime=NS(action_binding_counts={}, active_menu_serial=1, timeline_serial=1), _vnf_finish_choice_attempt=lambda _at, _ok, err, resolution=None: err, _vnf_publish_command_result=lambda _n, ev, deliver=None: pub.append(ev), _vnf_client=NS(push_event=None), vnf_player=NS(enabled=True, scrape_visible_list=()), _vnf_current_menu_context=[menu if menu is not None else {}], _vnf_hidden_menu_indices=lambda _m: set(hid), _vnf_clock=lambda: 0.0, _vnf_log=lambda *_a: None, _vnf_collect_reachable_buttons=lambda: [], _vnf_match_step_button=lambda _s, rws: rws[0] if rws else None, _vnf_complete_pre_resolve_sequence=lambda: pub.append("completed"), _VNF_CONTROL_EXCEPTIONS=(KeyboardInterrupt,), **extra)
        if blk is not None:
            stbs["_vnf_autoskip_request_blocker"] = blk
        ns_p = load_shim_functions("_vnf_execute_pre_resolve_steps", "_vnf_fail_pre_resolve", "_vnf_report_pending_choice", "_vnf_receipt", namespace=dict(stbs))
        ns_p.update(stbs)
        ns_p["_vnf_execute_pre_resolve_steps"]()
        return pub[0]
    def _rel(rcp: dict[str, Any]) -> bool:
        cl = NS(_unconfirmed_act_mark=("n1", "req-1", "req-0"), _acted_request_id="req-1")
        handlers._release_unrun_act_mark(NS(client=cl), dict(rcp, delivery="sent", transaction_state="failed", action_nonce="n1"))
        return cl._acted_request_id == "req-0"

    r_hid = _run_pr([{"type": "click_button", "label": "Open map"}], hid={1}, blk=lambda: None)
    assert r_hid["reason"] == "choice_hidden" and r_hid["execution_applied"] is False and _rel(r_hid)
    r_mis = _run_pr([{"type": "click_button", "label": "Open map"}], blk=lambda: None)
    assert r_mis["reason"] == "control_unavailable" and "required button 'Open map' not found" in r_mis["error"] and _rel(r_mis)
    ctx_o = object()
    for mn_c, md_c, rsn_c in (({"autoskip_owner": (2, 1, None, 1)}, None, "menu_not_current"), (None, "inventory", "custom_modal")):
        r_bl = _run_pr([{"type": "click_button", "label": "Open map"}], menu=mn_c or {"autoskip_owner": (1, 1, ctx_o, 1)}, renpy=NS(game=NS(context=lambda: ctx_o, contexts=[ctx_o])), _vnf_get_showing_screens=lambda *_a, **_k: [], _vnf_has_modal_overlay=lambda strict=False, _m=md_c: _m)
        assert r_bl["reason"] == rsn_c and _rel(r_bl)
    r_dlv = _run_pr([{"type": "click_button", "label": "Open map"}, {"type": "click_button", "label": "Pick herb"}], dlv=True, idx=1, blk=lambda: None)
    assert r_dlv["execution_applied"] is True and r_dlv["mutation_may_have_applied"] is True and not _rel(r_dlv)
    r_exc = _run_pr([{"type": "mystery"}], blk=lambda: None)
    assert r_exc["reason"] == "choice_not_selected" and action_verdict(dict(r_exc, delivery="sent", transaction_state="failed")).kind == "failed" and not _rel(r_exc)


def test_sma_persistent_handover_pipeline_exec_shim() -> None:
    from shim_spec_helpers import exec_shim_nodes, parse_shim_python

    for corrupt in (False, True):
        for cln_fault in (False, True):
            p = handover_pipeline()
            try:
                ns = p.ns
                exec_shim_nodes([n for n in parse_shim_python().body if getattr(n, "name", None) == "_VNFPreResolveState"], ns)
                ns["_vnf_preresolve"] = ns["_VNFPreResolveState"]()
                ns["vnf_player"].auto_skip_single_choice = False
                cls_p: list[Any] = []
                ns["renpy"].run = cls_p.append

                def _nat(_items: Any, _p: Any = p, _ns: Any = ns, _cr: bool = corrupt, _cf: bool = cln_fault) -> None:
                    _p.render()
                    req = _ns["_vnf_request"]
                    req.action_nonce, req.obs_target = "fault-budget", 1
                    req.choice_attempt = {"missing_verdicts": True}
                    if _cr:
                        req.choice_attempt["setup"] = {"state": "pending"}
                    orig_cl = _ns["_vnf_release_choice_scroll"]
                    if _cf:
                        _ns["_vnf_release_choice_scroll"] = lambda: (_ for _ in ()).throw(RuntimeError("cleanup fault"))
                        _ns["_vnf_preresolve"].steps = [{"type": "wait", "duration": 100}]
                    for _ in range(5):
                        _ns["_vnf_finish_observation"]()
                    assert req.action_nonce is None and not _ns["_vnf_preresolve"].steps
                    if _cf:
                        _ns["_vnf_release_choice_scroll"] = orig_cl

                p.run(_nat)
                rcps = [r for r in p.events if r.get("nonce") == "fault-budget"]
                assert not cls_p and not p.ends and len(rcps) == 1 and rcps[0]["reason"] == "observation_preparation_failed"
                assert rcps[0]["outcome_unconfirmed"] is corrupt and rcps[0]["retry_safe"] is not corrupt
            finally:
                p.bridge._durability.close()


def test_sma_persistent_modal_engine_vnf_sdk() -> None:
    for unwind in (False, True):
        e = modal_engine()
        try:
            ns_e = e.ns
            ns_e["vnf_player"].auto_skip_single_choice = False
            ns_e["renpy"].exports.has_screen = lambda *_a: False
            left, right = type(e.p.action)(1), type(e.p.action)(2)
            cls_d: list[Any] = []

            def _cust(items: Any, _e: Any = e, _ns: Any = ns_e, _l: Any = left, _uw: bool = unwind, _c: list[Any] = cls_d, **kw: Any) -> Any:
                _c.append(kw)
                rt = _e.add("custom", label="Take the left path")
                rt.child.action = Return(0)
                mn = _ns["_vnf_current_menu_context"][0]
                pln = _ns["_vnf_plan_choice"](mn, 1)
                assert pln["error"]
                with pytest.raises(ValueError):
                    _ns["_vnf_run_menu_choice"](1, plan=pln)
                assert _e.p.ends == [] and items[rt.child.action()][1] is _l
                if _uw:
                    raise RuntimeError("native renderer unwind")
                return _l.value

            disp = ns_e["_vnf_make_menu_wrapper"](_cust)

            def _sdk_nvl(items: Any, _ns: Any = ns_e, _d: Any = disp) -> Any:
                mn = _ns["_vnf_current_menu_context"][0]
                nat = mn["native_input"]
                assert mn["frame"]["sdk_renderer"] is True
                try:
                    return _d(items, screen="nvl")
                finally:
                    assert mn["frame"]["sdk_renderer"] is True and mn["native_input"] is nat

            ns_e["_vnf_sdk_nvl_menu"] = ns_e["_vnf_original_nvl_menu"] = _sdk_nvl
            wrapped = ns_e["_vnf_make_menu_wrapper"](_sdk_nvl, is_nvl_menu=True)
            if unwind:
                with pytest.raises(RuntimeError, match="native renderer unwind"):
                    wrapped([("Take the left path", left), ("Take the right path", right)])
            else:
                assert wrapped([("Take the left path", left), ("Take the right path", right)]) == 1
            assert cls_d == [{"screen": "nvl"}]
        finally:
            e.p.bridge._durability.close()


@pytest.mark.parametrize("override", [True, False])
@pytest.mark.parametrize("withheld", [None, "hidden", "_suppress_pending_choice"])
def test_sma_predicate_blocked_single_option_publication_and_fail_closed_guards(
    override: bool,
    withheld: str | None,
) -> None:
    from shim_spec_helpers import handover_pipeline as pipeline

    p = pipeline()
    try:
        calls: list[str] = []
        native_runs: list[Any] = []
        p.ns["vnf_player"].auto_skip_predicate = lambda label: calls.append(label) and False
        p.ns["vnf_player"].allow_user_override = override

        def _withhold(rows: list[dict[str, Any]], _ctx: Any) -> list[dict[str, Any]]:
            for row in rows:
                if row["source"] == "choice" and withheld:
                    row[withheld] = True
            return rows

        p.ns["_vnf_action_transforms"].append((35, _withhold))
        run_native = lambda items: (native_runs.append(items), 0)[1]
        p.ns["_vnf_original_display_menu"] = p.ns["_vnf_sdk_display_menu"] = run_native
        p.ns["_vnf_make_menu_wrapper"](run_native)([("Continue", p.action)])
        requests = [ev for ev in p.events if ev["type"] == "choice_request"]
        passes_through = override and withheld is not None
        assert len(requests) == (0 if passes_through else 1)
        if requests and withheld is None:
            assert [c["label"] for c in requests[0]["choices"]] == ["Continue"]
        assert len(native_runs) == 1 and calls == ["Continue"]
    finally:
        p.bridge._durability.close()


def test_sma_menu_pipeline_vnf_log_walk() -> None:
    from shim_spec_helpers import handover_pipeline as pipeline

    p_walk = pipeline()
    try:
        p_walk.ns["vnf_player"].auto_skip_single_choice = False
        logged: list[str] = []
        w_globals = p_walk.ns["_vnf_make_menu_wrapper"].__globals__
        w_globals["_vnf_log"] = logged.append
        w_globals["_vnf_walk_action_screens"] = lambda *_a, **_k: (_ for _ in ()).throw(ValueError("owned walk failure"))
        p_walk.run(lambda _items: 0)
        assert any("Action screen walk failed" in ln and "owned walk failure" in ln for ln in logged)
        assert [e["type"] for e in p_walk.events].count("choice_request") == 1
    finally:
        p_walk.bridge._durability.close()

    p_claim = pipeline()
    try:
        p_claim.ns["_vnf_action_transforms"].append((30, lambda rows, _ctx: rows))
        claims_fn = p_claim.ns["_vnf_autoskip_transform_claims"]
        failures: list[Any] = []
        claims_fn.__globals__["_vnf_menu_action_rows"] = lambda *_a, **_k: (_ for _ in ()).throw(ValueError("owned pipeline failure"))
        claims_fn.__globals__["_vnf_note_adapter_failure"] = lambda *a: failures.append(a)
        p_claim.ns["_vnf_autoskip"].pause_reasons[:] = []
        assert claims_fn([], {1: 0}, None, []) is True
        assert p_claim.ns["_vnf_autoskip"].pause_reasons == ["transform_choice_setup"]
        assert failures and failures[0][0] == "auto_skip_claim_check" and failures[0][2] == "ValueError"
    finally:
        p_claim.bridge._durability.close()


def test_sma_menu_load_shim_functions_import() -> None:
    from sdk_action_bindings import install
    class _Uncomparable:
        def __eq__(self, _other: object) -> bool:
            raise TypeError("owned comparison")

        __hash__ = object.__hash__

    pushed_vis: list[Any] = []
    sdk_choice: list[Any] = []
    ns_vis = load_shim_functions(
        "_vnf_periodic_vis_check",
        namespace={
            "vnf_player": NS(enabled=True, vis_check_filter=None, debug=False),
            "_vnf_tb_module": __import__("traceback"),
            "_vnf_get_showing_screens": lambda: [("choice", object())],
            "_vnf_collect_button_actions": lambda _s, out, _n: out.extend([(None, part, lbl, "choice") for part, lbl in sdk_choice]),
            "_vnf_normalize_quotes": lambda s: s,
            "_vnf_client": NS(
                cancel_request_retry=lambda _r: None,
                push_request=lambda _k, **kw: pushed_vis.append(kw) or "req-2",
                push_event=lambda _e: None,
            ),
            "_vnf_current_menu_context": [None], "_vnf_deferred_choice": [None],
            "_vnf_pending_vis_check": [None], "_vnf_request": NS(request_id=None),
            "_vnf_set_active_choice_request": lambda *_a, **_k: None,
        },
    )
    sdk_852 = install(ns_vis, "8.5.2")
    odd = _Uncomparable()
    sdk_choice[:] = [(sdk_852.ChoiceReturn("A", odd), "A"), (sdk_852.ChoiceReturn("B", "b"), "B")]
    rt_vis = ns_vis["_vnf_runtime"]
    rt_vis._vnf_current_interactions = [
        {"id": "c1", "display_label": "A", "source": "choice", "choice_index": 1, "index": 1},
        {"id": "c2", "display_label": "B", "source": "choice", "choice_index": 2, "index": 2},
        {"id": "c3", "display_label": "C", "source": "choice", "choice_index": 3, "index": 3},
    ]
    rt_vis._vnf_interaction_aliases, rt_vis._vnf_interaction_raw_refs = {}, {}
    rt_vis._vnf_choice_pre_sets, rt_vis._vnf_choice_pre_resolve_steps = {}, {}
    choices_vis = [{"label": "A", "index": 1}, {"label": "B", "index": 2}, {"label": "C", "index": 3}]
    ns_vis["_vnf_pending_vis_check"][0] = {
        "wrapper_req": ["req-1"], "req_id": "req-1", "choices": choices_vis,
        "value_map": {1: odd, 2: "b", 3: "c"}, "choice_labels": ["A", "B", "C"],
        "req_kwargs": {"choices": ["A", "B", "C"]},
    }
    menu_vis = dict(ns_vis["_vnf_pending_vis_check"][0])
    menu_vis["native_input"] = (rt_vis.active_menu_serial, rt_vis.timeline_serial, ns_vis["renpy"].game.context(), len(ns_vis["renpy"].game.contexts))
    menu_vis["scope"] = ns_vis["_VNFRequestScope"]("choice_request")
    menu_vis["scope"].request_id = "req-1"
    ns_vis["_vnf_current_menu_context"][0] = menu_vis
    ns_vis["_vnf_periodic_vis_check"]()
    assert len(pushed_vis) == 1 and [r["display_label"] for r in rt_vis._vnf_current_interactions] == ["A", "B"]


def test_sma_menu_republication_choice_return_subclass_and_late_init_wrappers() -> None:
    cur_rows = [
        {"id": "c", "source": "choice", "type": "choice", "display_label": "Pick", "index": 1},
        {"id": "link:new", "source": "input", "type": "hyperlink", "display_label": "Read"},
    ]
    rt_rep = NS(_vnf_current_interactions=cur_rows)
    ns_rep = load_shim_functions("_vnf_menu_republication", namespace={"_vnf_runtime": rt_rep})
    orig_rep = {"choices": [{"index": 1, "label": "Pick"}], "interactions": [{"id": "old"}], "screen_buttons": [{"id": "old"}]}
    res_rep = ns_rep["_vnf_menu_republication"](orig_rep)
    assert [r["id"] for r in res_rep["interactions"]] == ["c", "link:new"] and [r["id"] for r in res_rep["screen_buttons"]] == ["link:new"]
    rt_rep._vnf_current_interactions = []
    assert ns_rep["_vnf_menu_republication"](orig_rep)["screen_buttons"] == []

    class _ChoiceReturn:
        def __init__(self, v: Any) -> None:
            self.value = v

    class _TimedChoice(_ChoiceReturn):
        pass

    tok_val = object()
    for choice_exp in (None, 42, object()):
        unwrap = load_shim_functions("_vnf_choice_return_value", namespace={"renpy": NS(ui=NS(ChoiceReturn=_ChoiceReturn, Choice=choice_exp))})["_vnf_choice_return_value"]
        assert unwrap(_TimedChoice(tok_val)) is tok_val

    sdk_fn, game_fn = (lambda *_a, **_k: "sdk"), (lambda *_a, **_k: "game")
    made: list[tuple[Any, Any]] = []

    class _Public:
        def __init__(self, cb: Any, nm: Any, fb: Any) -> None:
            self.callback, self.name, self.fallback = cb, nm, fb

    early_p, sdk_wrap = _Public(None, "renpy.display_menu", sdk_fn), _Public(sdk_fn, "renpy.display_menu", sdk_fn)
    ns_late = load_shim_functions(
        "_vnf_install_display_menu_wrappers",
        namespace={
            "_vnf_original_display_menu": sdk_fn, "_vnf_early_display_menu": early_p, "_VNFPublicCallable": _Public,
            "_vnf_display_menu_wrapper": sdk_wrap, "_VNF_NATIVE_DICT_TYPE": dict,
            "_vnf_make_menu_wrapper": lambda orig, is_nvl_menu=False, public_name=None: (made.append((orig, public_name)), _Public(orig, public_name, orig))[1],
        },
    )
    exp_mod, pkg_mod, same_mod, unt_mod = NS(display_menu=game_fn), NS(display_menu=game_fn), NS(display_menu=game_fn), NS(display_menu=early_p)
    ns_late["_vnf_install_display_menu_wrappers"]((exp_mod, pkg_mod))
    ns_late["_vnf_install_display_menu_wrappers"]((same_mod, same_mod))
    ns_late["_vnf_install_display_menu_wrappers"]((unt_mod,))
    assert exp_mod.display_menu is pkg_mod.display_menu and exp_mod.display_menu.fallback is game_fn
    assert same_mod.display_menu.fallback is game_fn and unt_mod.display_menu is sdk_wrap and len(made) == 2


# ---- Caption-only choice non-autoskip and request-poll boundary mailbox recovery ----

def _sma_caption_transform(rows, _context):
    for row in rows:
        if row["source"] == "choice":
            row["caption"] = True
    return rows


def test_sma_caption_only_choice_is_not_auto_skipped_at_menu_entry() -> None:
    from shim_spec_helpers import handover_pipeline

    p = handover_pipeline()
    try:
        p.ns["_vnf_action_transforms"].append((50, _sma_caption_transform))
        observed = []

        def native(_items):
            observed.append((
                p.ns["_vnf_autoskip"].resolve_menu is not None,
                any(event["type"] == "choice_request" for event in p.events),
            ))
            return 0

        p.run(native)
        assert observed == [(False, False)]
    finally:
        p.bridge._durability.close()


@pytest.mark.parametrize("enabled", [True, False])
def test_sma_caption_only_choice_is_not_auto_taken_on_delayed_refresh(enabled: bool) -> None:
    from shim_spec_helpers import handover_pipeline

    p = handover_pipeline()
    try:
        p.ns["vnf_player"].auto_skip_single_choice = enabled
        p.ns["_vnf_action_transforms"].append((50, _sma_caption_transform))
        observed: dict[str, Any] = {}

        def native(_items):
            p.render()
            p.env["now"] = 100
            p.ns["_vnf_periodic_auto_resolve"]()
            observed.update(ends=list(p.ends), pending=p.bridge.pending_request)
            return 0

        p.run(native)
        assert observed["ends"] == []
        assert observed["pending"] is None
    finally:
        p.bridge._durability.close()


def _sma_poll_boundary(ns):
    saved = ns["_vnf_capture_request_poll_boundary"]()
    ns["_vnf_runtime"].timeline_serial += 1
    ns["_vnf_runtime"].command_poll_epoch = object()
    ns["_vnf_current_menu_context"][0] = None
    return saved


def test_sma_reissued_resync_keeps_live_scope_through_disable_enable() -> None:
    from shim_spec_helpers import install_shim_resync_fixture, legacy_poll_fixture

    ns, activate, clock, _events, *_rest = legacy_poll_fixture()
    scope, old = activate("old")
    ctx = install_shim_resync_fixture(ns)
    ns["_vnf_cmd_resync"]("resync", {"nonce": "reissue"})
    assert ctx["req_id"] == scope.request_id == "new"
    assert ns["_vnf_live_request_poll_scope"]() is scope
    ns["_vnf_set_config_key"]("enabled", False)
    ns["_vnf_set_config_key"]("enabled", True)
    current = ns["_vnf_runtime"].request_poll_owner
    assert ns["_vnf_request_poll_current"](current)
    assert not ns["_vnf_publish_polled_action"](old, {"index": 2}, clock[0])
    assert ns["_vnf_publish_polled_action"](current, {"index": 1}, clock[0])
    ns["_vnf_collect_request_poll"]()
    assert ns["_vnf_request"].received_action["index"] == 1


@pytest.mark.parametrize("state", ["polling", "observing", "finished"])
def test_sma_same_id_resync_repairs_only_live_wait_and_preserves_deadline(state: str) -> None:
    from shim_spec_helpers import install_shim_resync_fixture, legacy_poll_fixture

    ns, activate, _clock, _events, *_rest = legacy_poll_fixture()
    scope, _old = activate("old")
    install_shim_resync_fixture(ns)
    ns["_vnf_client"]._get = lambda _path: {"pending": {"id": "old"}}
    deadline = ns["_vnf_request"].poll_deadline
    if state == "finished":
        scope.finished = True
    elif state == "observing":
        ns["_vnf_begin_observation"](1)
    ns["_vnf_runtime"].request_poll_owner = None
    ns["_vnf_cmd_resync"]("resync", {})
    current = ns["_vnf_runtime"].request_poll_owner
    assert (current is not None) is (state == "polling")
    if current is not None:
        assert ns["_vnf_request"].poll_deadline == deadline
        ns["_vnf_cmd_resync"]("resync", {})
        assert ns["_vnf_runtime"].request_poll_owner is current
        assert ns["_vnf_request"].poll_deadline == deadline


@pytest.mark.parametrize("collected", [False, True])
@pytest.mark.parametrize("arrival", [101.9, 102.1])
def test_sma_acquired_choice_mailbox_survives_only_same_live_boundary_once(
    collected: bool, arrival: float
) -> None:
    from shim_spec_helpers import legacy_poll_fixture

    ns, activate, clock, events, *_rest = legacy_poll_fixture()
    _scope, owner = activate("owned")
    action = dict(type="act", request_id="owned", index=1)
    clock[0] = arrival
    assert ns["_vnf_publish_polled_action"](owner, action, arrival)
    if collected:
        ns["_vnf_collect_request_poll"]()
    saved = _sma_poll_boundary(ns)
    clock[0] = 104
    ns["_vnf_rearm_request_poll_boundary"](saved)
    current = ns["_vnf_runtime"].request_poll_owner
    assert current is not owner and current["acquired"]
    assert not ns["_vnf_publish_polled_action"](owner, {"index": 2}, clock[0])
    assert not ns["_vnf_publish_polled_action"](current, {"index": 2}, clock[0])
    ns["_vnf_collect_request_poll"]()
    result = ns["_vnf_request"].received_action
    assert result["index"] == 1 and result["_vnf_request_token"] is current["token"]
    assert events == []
    ns["_vnf_request"].received_action = None
    ns["_vnf_collect_request_poll"]()
    ns["_vnf_rearm_request_poll_boundary"](saved)
    assert ns["_vnf_request"].received_action is None
    assert ns["_vnf_runtime"].request_poll_owner is current


@pytest.mark.parametrize("collected", [False, True])
def test_sma_input_boundary_refetches_same_lease_with_new_owner(collected: bool) -> None:
    from shim_spec_helpers import legacy_poll_fixture
    from vnflight.bridge import GameState

    ns, activate, clock, _events, *_rest = legacy_poll_fixture("input")
    _scope, owner = activate("owned")
    bridge = GameState()
    try:
        bridge.set_pending_request(dict(type="input_request", id="owned", prompt="Name?"))
        assert bridge.submit_action(
            dict(
                type="input",
                request_id="owned",
                text="Alex",
                instance_id=bridge.instance_id,
                reset_generation=bridge.reset_generation,
            )
        )[0]
        action = bridge.consume_action("owned")
        assert ns["_vnf_publish_polled_action"](owner, action, 101)
        if collected:
            ns["_vnf_collect_request_poll"]()
        saved = _sma_poll_boundary(ns)
        clock[0] = 101.5
        ns["_vnf_rearm_request_poll_boundary"](saved)
        current = ns["_vnf_runtime"].request_poll_owner
        assert current is not owner and not current["acquired"]
        accepted = []
        ns["_vnf_accept_input_action"] = lambda value: accepted.append(value) or True
        ns["_vnf_periodic_action_poll"]()
        assert accepted == [] and ns["_vnf_request"].received_action is None
        assert ns["_vnf_request"].poll_deadline == saved["deadline"]
        assert not ns["_vnf_publish_polled_action"](owner, action, clock[0])
        replay = bridge.consume_action("owned")
        assert replay == action
        assert ns["_vnf_publish_polled_action"](current, replay, clock[0])
        assert not ns["_vnf_publish_polled_action"](current, replay, clock[0])
        ns["_vnf_collect_request_poll"]()
        result = ns["_vnf_request"].received_action
        assert result["text"] == "Alex" and result["input_nonce"] == action["input_nonce"]
        assert result["_vnf_request_token"] is current["token"]
        assert bridge.get_input_result("owned")["status"] == "pending"
        ns["_vnf_periodic_action_poll"]()
        ns["_vnf_periodic_action_poll"]()
        assert len(accepted) == 1 and accepted[0]["input_nonce"] == action["input_nonce"]
        assert ns["_vnf_request"].received_action is None
    finally:
        bridge._durability.close()
        bridge._close_log()


@settings(max_examples=35, deadline=None)
@given(
    st.sampled_from([
        "finished",
        "new_scope",
        "new_request",
        "clear",
        "disable",
        "context",
        "location",
        "serial",
        "client",
        "binding",
    ]),
    st.booleans(),
)
def test_sma_retired_or_replaced_invocation_never_inherits_mailbox(change: str, received: bool) -> None:
    from shim_spec_helpers import legacy_poll_fixture

    ns, activate, clock, _events, *_, context = legacy_poll_fixture()
    scope, owner = activate("owned")
    if received:
        assert ns["_vnf_publish_polled_action"](owner, {"index": 1}, clock[0])
    saved = _sma_poll_boundary(ns)
    if change == "finished":
        scope.finished = True
    elif change == "new_scope":
        activate("owned")
    elif change == "new_request":
        activate("new")
    elif change == "clear":
        ns["_vnf_clear_active_request"]()
    elif change == "disable":
        ns["vnf_player"].enabled = False
    elif change == "context":
        scope.poll_context = object()
    elif change == "location":
        context.current = object()
    elif change == "serial":
        ns["_vnf_runtime"].active_menu_serial += 1
    elif change == "client":
        ns["_vnf_client"]._closed = True
    elif change == "binding":
        ns["_vnf_client"]._cfg.shim_token = "replacement"
    ns["_vnf_rearm_request_poll_boundary"](saved)
    assert not ns["_vnf_publish_polled_action"](owner, {"index": 2}, clock[0])
    ns["_vnf_collect_request_poll"]()
    assert ns["_vnf_request"].received_action is None

# ---- Auto-skip control-flow cleanup, rollback ordering, nested menu restoration, and vis-check reindexing ----

@pytest.mark.parametrize(
    "signal",
    [RuntimeError, type("RollbackException", (BaseException,), {}), type("UnfreezeException", (BaseException,), {})],
)
def test_sma_auto_skip_cleanup_catches_engine_control_flow(signal: Any) -> None:
    from shim_spec_helpers import handover_pipeline

    session = handover_pipeline()
    try:
        def _original(_items):
            assert session.ns["_vnf_autoskip"].resolve_value == 0
            raise signal()

        with pytest.raises(signal):
            session.run(_original)
        state = session.ns["_vnf_autoskip"]
        assert state.resolve_value is None and state.resolve_depth is None and state.handover is None
    finally:
        session.bridge._durability.close()


def test_sma_stale_auto_skip_cannot_end_later_menu() -> None:
    cleared = []
    state = NS(resolve_value=0, resolve_owner=3, clear_resolve=lambda: cleared.append(True))
    ns = load_shim_functions(
        "_vnf_periodic_auto_resolve",
        namespace=dict(vnf_player=NS(enabled=True), _vnf_autoskip=state, _vnf_runtime=NS(active_menu_serial=4)),
    )
    ns["_vnf_periodic_auto_resolve"]()
    assert cleared == [True]


@pytest.mark.parametrize("nvl", [False, True])
@pytest.mark.parametrize("single", [False, True])
def test_sma_rollback_is_observed_before_restored_menu_is_armed(nvl: bool, single: bool) -> None:
    import ast as py_ast
    import copy
    from shim_loader import exec_shim_nodes, parse_shim_python

    tree = parse_shim_python()
    factory = next(n for n in tree.body if isinstance(n, py_ast.FunctionDef) and n.name == "_vnf_make_menu_wrapper")
    wrapper = copy.deepcopy(next(n for n in factory.body if isinstance(n, py_ast.FunctionDef) and n.name == "_wrapper"))
    observer = next(n for n in tree.body if isinstance(n, py_ast.FunctionDef) and n.name == "_vnf_observe_rollback_resume")
    context = object()
    game = NS(after_rollback=True, context=lambda: context)
    resets = []

    def _reset():
        resets.append(True)
        ns["_vnf_reset_timeline_state"]("rollback")

    def _inner(*_args, **_kwargs):
        assert resets == [True] and ns["_vnf_autoskip"].resolved_flag is False
        if single:
            ns["_vnf_autoskip"].resolve_value = 0
            ns["_vnf_autoskip"].resolve_owner = ns["_vnf_runtime"].active_menu_serial
        else:
            ns["_vnf_current_menu_context"][0] = {"req_id": "restored"}
            ns["_vnf_deferred_choice"][0] = (100.0, lambda: None)
        ns["_vnf_observe_rollback_resume"]()
        assert resets == [True]
        if single:
            assert ns["_vnf_autoskip"].resolve_value == 0
        else:
            assert ns["_vnf_current_menu_context"][0]["req_id"] == "restored" and ns["_vnf_deferred_choice"][0] is not None

    ns = exec_shim_nodes(
        [wrapper, copy.deepcopy(observer)],
        namespace=dict(
            public_name="menu",
            is_nvl_menu=nvl,
            renpy=NS(game=game),
            vnf_player=NS(enabled=True),
            _vnf_is_renpy6=False,
            _vnf_sys_mod=NS(_vnf_rollback_pending=[False]),
            _vnf_rollback_resume_seen=[False],
            _vnf_finish_rollback_resume=_reset,
            _wrapper_inner=_inner,
            _vnf_clear_active_request=lambda *_a: None,
            _vnf_flush_pending_menu_caption=lambda: None,
            _vnf_note_choice_rollback_point=lambda *_a: None,
        ),
    )
    ns["_vnf_autoskip"].resolved_flag = True
    ns["_vnf_runtime"].rollback_serial = 1
    ns["_wrapper"]([])


def _sma_build_nested_menu_wrapper_env(exit_kind: str):
    import ast as py_ast
    import copy
    from shim_loader import exec_shim_nodes, parse_shim_python

    tree = parse_shim_python()
    factory = next(n for n in tree.body if isinstance(n, py_ast.FunctionDef) and n.name == "_vnf_make_menu_wrapper")
    wrapper = copy.deepcopy(next(n for n in factory.body if isinstance(n, py_ast.FunctionDef) and n.name == "_wrapper"))
    resync = next(n for n in tree.body if isinstance(n, py_ast.FunctionDef) and n.name == "_vnf_cmd_resync")
    outer_context, inner_context = object(), object()
    current_context = [inner_context]
    parent_rows = [
        dict(id="outer", index=1, choice_index=1, source="choice", display_label="Outer"),
        dict(id="outer-help", source="button", display_label="Help"),
    ]
    parent_sets, parent_steps = {1: [("class", "mage")]}, {1: ["outer-step"]}
    runtime = NS(
        _vnf_menu_wrapper_active=True, menu_context=outer_context, active_menu_serial=8, menu_records={},
        _vnf_current_interactions=parent_rows, _vnf_choice_pre_sets=parent_sets, _vnf_choice_pre_resolve_steps=parent_steps,
    )
    menu = dict(req_kwargs=dict(choices=["Outer"]), req_id="old", wrapper_req=["old"], value_map={1: "outer"}, choices=[{"label": "Outer"}])
    seen, receipts = [], []

    def _publish(*_a, **kwargs):
        assert runtime._vnf_current_interactions is parent_rows and runtime._vnf_choice_pre_sets is parent_sets
        assert runtime._vnf_choice_pre_resolve_steps is parent_steps
        seen.append(kwargs)
        return "fresh-outer"

    def _inner(*_a, **_k):
        assert ns["_vnf_shim_resolved_flag"][0] is False
        ns["_vnf_cmd_resync"]("resync", {"nonce": "child-resync"})
        assert receipts[-1]["success"] is False and receipts[-1]["error"] == "No active menu" and not seen
        runtime._vnf_current_interactions = [{"id": "inner", "index": 1}]
        runtime._vnf_choice_pre_sets = {1: [("class", "warrior")]}
        runtime._vnf_choice_pre_resolve_steps = {1: ["inner-step"]}
        if exit_kind == "timeline":
            runtime.timeline_serial += 1
        if exit_kind == "exception":
            raise RuntimeError("inner context exits exceptionally")
        return "inner-return"

    ns = exec_shim_nodes(
        [wrapper, copy.deepcopy(resync)],
        namespace=dict(
            _vnf_runtime=runtime, public_name="menu", is_nvl_menu=False,
            renpy=NS(game=NS(context=lambda: current_context[0])),
            vnf_player=NS(enabled=True, allow_user_override=False),
            _vnf_current_menu_context=[menu], _vnf_shim_resolved_flag=[True],
            _vnf_request=NS(request_id=None, value_map=None, poll_scope=None),
            _wrapper_inner=_inner, _vnf_clear_active_request=lambda *_a: None,
            _vnf_flush_pending_menu_caption=lambda: None, _vnf_note_choice_rollback_point=lambda *_a: None,
            _vnf_client=NS(push_request=_publish, push_event=receipts.append, _get=lambda _p: {"pending": {"id": "old"}}),
            _vnf_set_active_choice_request=lambda *_a, **_k: None,
        ),
    )
    return ns, runtime, menu, seen, parent_rows, outer_context, current_context


@pytest.mark.parametrize("exit_kind", ["normal", "exception", "timeline"])
def test_sma_nested_menu_restores_parent_only_when_its_context_resumes(exit_kind: str) -> None:
    ns, runtime, menu, seen, parent_rows, outer_context, current_context = _sma_build_nested_menu_wrapper_env(exit_kind)
    if exit_kind == "exception":
        with pytest.raises(RuntimeError, match="exits exceptionally"):
            ns["_wrapper"]([])
    else:
        assert ns["_wrapper"]([]) == "inner-return"
    ns["_vnf_resume_parent_menu"]()
    assert not seen
    current_context[0] = outer_context
    ns["_vnf_resume_parent_menu"]()
    ns["_vnf_resume_parent_menu"]()
    if exit_kind == "timeline":
        assert not seen
    else:
        assert menu["wrapper_req"] == ["fresh-outer"]
        assert seen == [dict(choices=["Outer"], interactions=parent_rows, screen_buttons=[dict(parent_rows[1], label="Help")])]
    assert runtime.menu_context is outer_context and runtime.active_menu_serial == 8


@pytest.mark.parametrize("labels", [("Go left", "Secret", "Go right"), ("Same", "Same", "Third")])
def test_sma_visibility_filter_preserves_and_reindexes_scraper_rows_without_mods(labels: tuple[str, ...]) -> None:
    from vnflight.format import PresentedSurface, build_wait_data

    pushed = []

    class ChoiceReturn:
        def __init__(self, val):
            self.value = val

    rows = [
        {"id": "c1", "display_label": labels[0], "source": "choice", "choice_index": 1, "index": 1},
        {"id": "c2", "display_label": labels[1], "source": "choice", "choice_index": 2, "index": 2},
        {"id": "c3", "display_label": labels[2], "source": "choice", "choice_index": 3, "index": 3},
    ]
    ns = load_shim_functions(
        "_vnf_periodic_vis_check",
        namespace=dict(
            vnf_player=NS(enabled=True, vis_check_filter=None, debug=False),
            _vnf_get_showing_screens=lambda: [("choice", object())],
            _vnf_collect_button_actions=lambda _scr, out, _nm: out.extend([
                (None, ChoiceReturn("l"), "Custom left caption", "choice"),
                (None, ChoiceReturn("r"), "Custom right caption", "choice"),
            ]),
            _vnf_normalize_quotes=lambda s: s,
            _vnf_client=NS(
                cancel_request_retry=lambda _r: None,
                push_request=lambda _kind, **kw: pushed.append(kw) or "req-2",
                push_event=lambda _e: None,
            ),
            _vnf_current_menu_context=[None],
            _vnf_deferred_choice=[None],
            _vnf_pending_vis_check=[None],
            _vnf_request=NS(request_id=None),
            _vnf_set_active_choice_request=lambda *_a, **_k: None,
        ),
    )
    rt = ns["_vnf_runtime"]
    rt._vnf_current_interactions = list(rows)
    rt._vnf_interaction_aliases = {"left": ["c1", "c2"], "hidden": ["c2"]}
    rt._vnf_interaction_raw_refs = {"c1": object(), "c2": object()}
    rt._vnf_choice_pre_sets = {2: [("at", "hidden")], 3: [("at", "right")]}
    rt._vnf_choice_pre_resolve_steps = {2: [{"type": "hidden"}], 3: [{"type": "wait"}]}
    choices = [{"label": label, "index": i + 1} for i, label in enumerate(labels)]
    ns["_vnf_pending_vis_check"][0] = dict(
        wrapper_req=["req-1"],
        req_id="req-1",
        choices=choices,
        value_map={1: "l", 2: "s", 3: "r"},
        choice_labels=["Go left", "Secret", "Go right"],
        req_kwargs=dict(choices=["Go left", "Secret", "Go right"]),
    )
    menu = dict(ns["_vnf_pending_vis_check"][0])
    menu["native_input"] = (rt.active_menu_serial, rt.timeline_serial, ns["renpy"].game.context(), len(ns["renpy"].game.contexts))
    menu["scope"] = ns["_VNFRequestScope"]("choice_request")
    menu["scope"].request_id = "req-1"
    ns["_vnf_current_menu_context"][0] = menu
    ns["_vnf_periodic_vis_check"]()
    assert [r["display_label"] for r in rt._vnf_current_interactions] == [labels[0], labels[2]]
    assert rt._vnf_interaction_aliases == {"left": ["c1"]} and set(rt._vnf_interaction_raw_refs) == {"c1"}
    assert [r["choice_index"] for r in rt._vnf_current_interactions] == [1, 2]
    assert pushed[-1]["interactions"] == rt._vnf_current_interactions
    surface = PresentedSurface(build_wait_data([], dict(type="choice_request", id="req-2", **pushed[-1])))
    assert [(r["index"], r["label"]) for r in surface.pending["choices"]] == [(1, labels[0]), (2, labels[2])]
    assert rt._vnf_choice_pre_sets == {2: [("at", "right")]} and rt._vnf_choice_pre_resolve_steps == {2: [{"type": "wait"}]}


@pytest.mark.parametrize("filtered", [False, True])
def test_sma_player_choice_during_auto_skip_delay_is_visible(filtered: bool) -> None:
    from shim_spec_helpers import handover_pipeline

    p = handover_pipeline()
    try:
        p.ns["vnf_player"].auto_skip_event_filter = (lambda _label: False) if filtered else None
        p.ns["_vnf_last_dialogue_push"][:] = ["Eileen", "What now?", 42.0]
        assert p.run(lambda _items: 0) == 0
        events = [e for e in p.events if e.get("type") == "user_choice"]
        assert len(events) == 1 and events[0]["label"] == "Continue"
        assert not [e for e in p.events if e.get("type") == "auto_skipped"]
        assert p.ns["_vnf_last_dialogue_push"] == [None, None, 0.0]
    finally:
        p.bridge._durability.close()


def test_sma_external_profile_and_filtered_autoskip_retain_loop_protection() -> None:
    from shim_spec_helpers import handover_pipeline

    p1 = handover_pipeline()
    try:
        p1.ns["vnf_player"].auto_skip_single_choice = False
        p1.ns["vnf_player"].dialogue_advance_mode = "external"
        assert p1.run(lambda _items: 0) == 0
        assert [e["resolved_by"] for e in p1.events if e.get("type") == "choice_resolved"] == ["user"]
    finally:
        p1.bridge._durability.close()

    p2 = handover_pipeline()
    try:
        p2.ns["vnf_player"].auto_skip_event_filter = lambda _label: False

        def _native(_items):
            p2.render()
            p2.env["now"] = 12
            p2.ns["_vnf_periodic_auto_resolve"]()
            assert p2.ends == [0]
            return p2.ends[-1]

        assert p2.run(_native) == 0
        assert not [e for e in p2.events if e.get("type") in {"user_choice", "auto_skipped"}]
        assert p2.ns["_vnf_autoskip"].last_label == "Continue"
    finally:
        p2.bridge._durability.close()


@pytest.mark.parametrize("autoskip", [False, True])
def test_sma_menu_result_matching_no_choice_is_not_human_pick(autoskip: bool) -> None:
    from shim_spec_helpers import handover_pipeline

    p = handover_pipeline()
    try:
        p.ns["vnf_player"].auto_skip_single_choice = autoskip
        assert p.run(lambda _items: "late") == "late"
        assert not [e for e in p.events if e.get("type") == "user_choice"]
        resolved = [e["resolved_by"] for e in p.events if e.get("type") == "choice_resolved"]
        assert resolved in ([], ["other"])
        if not autoskip:
            assert resolved == ["other"]
    finally:
        p.bridge._durability.close()
