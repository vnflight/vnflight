"""Canonical pure-shim specification for pointer reachability, control label provenance, adapter transform containment, and fail-closed safety edges."""
from __future__ import annotations

from pathlib import Path
import threading
from types import SimpleNamespace as NS
import zipfile

from hypothesis import given, settings, strategies as st
import pytest

from native_focus_model import Render, install_layout
from screen_snapshot_helpers import Return as SnapReturn, snapshot_pipeline
from shim_spec_helpers import (
    Container,
    Container as InputContainer,
    Drag,
    NativeScreen,
    ShowIf,
    Text,
    input_environment,
    modal_engine,
    native_screen_roots,
    prepare_ext_link,
    save_system,
    scrape,
    shim,
)
from shim_spec_helpers import exec_shim_nodes, load_shim_functions, shim_nodes


class Function:
    pass


class ImageButton:
    def __init__(self, alt=None, filename: str = "map/town.png"):
        self.style = NS(alt=alt)
        self.state_children = {"idle_": NS(filename=filename)}
        self.children, self.child = [], None
        self.action = Function()
        self.focusable = True

    def is_sensitive(self) -> bool:
        return True


def _transform_graph_reachable(widget, transform_type, root, render) -> bool:
    ns = load_shim_functions(
        "_vnf_pointer_snapshot", "_vnf_pointer_target_verdict",
        "_vnf_pointer_target_reachable", "_vnf_displayable_children", "_vnf_is_displayable",
        namespace={
            "renpy": NS(display=NS(behavior=NS(), layout=NS(), transform=NS(Transform=transform_type))),
            "_vnf_input_type": lambda value: "Button" if value is widget else None,
            "_vnf_is_sequence": lambda value: isinstance(value, (list, tuple)),
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_VNF_NATIVE_DICT_TYPE": dict, "_VNF_NATIVE_LIST_TYPE": list,
        },
    )
    install_layout(ns, render)
    snapshot = ([("screens", "owned", root, object(), True, False)], set())
    return ns["_vnf_pointer_target_reachable"](widget, snapshot)


@pytest.mark.parametrize("kind", ["Button", "Bar"])
@pytest.mark.parametrize("module", ["motion", "transform"])
@pytest.mark.parametrize("clipped", [False, True])
@pytest.mark.parametrize("events,hidden,reachable", [(True, False, True), (False, False, False), (True, True, False)])
def test_sor_transform_event_cut_blocks_direct_controls_but_keeps_visual_children(
    kind: str, module: str, clipped: bool, events: bool, hidden: bool, reachable: bool
) -> None:
    class Transform:
        pass

    class ATLTransform(Transform):
        pass

    class Viewport:
        pass

    widget = type(kind, (), {})()
    transform = ATLTransform()
    transform.child, transform.state, transform.hide_request = widget, NS(events=events), hidden
    viewport = Viewport()
    viewport.children = [transform]
    render = Render(viewport, children=[] if clipped else [Render(transform, children=[Render(widget, focus=True)])])
    ns = load_shim_functions(
        "_vnf_pointer_snapshot", "_vnf_pointer_target_verdict",
        "_vnf_pointer_target_reachable", "_vnf_displayable_children", "_vnf_is_displayable",
        namespace={
            "renpy": NS(display=NS(behavior=NS(), layout=NS(Viewport=Viewport), **{module: NS(Transform=Transform)})),
            "_vnf_input_type": lambda value: kind if value is widget else None,
            "_vnf_is_sequence": lambda value: isinstance(value, (list, tuple)),
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_VNF_NATIVE_DICT_TYPE": dict, "_VNF_NATIVE_LIST_TYPE": list,
        },
    )
    install_layout(ns, render)
    snapshot = ([("screens", "owned", viewport, object(), True, False)], set())
    assert ns["_vnf_pointer_target_reachable"](widget, snapshot) is reachable
    assert ns["_vnf_displayable_children"](transform) == (widget,)


@pytest.mark.parametrize("module,engine", [("motion", "741"), ("transform", "852")])
@pytest.mark.parametrize("events,hidden", [(True, False), (False, False), (True, True)])
@pytest.mark.parametrize("pass_focuses", [False, True])
@pytest.mark.parametrize("kind", ["Button", "Bar"])
def test_sor_shared_child_renders_pass_focuses_and_blocked_transform_modal_cuts(
    module: str, engine: str, events: bool, hidden: bool, pass_focuses: bool, kind: str
) -> None:
    class Transform:
        pass

    class Window:
        pass

    for live_first in (False, True):
        w_sh = NS()
        blk, lv = Transform(), Transform()
        blk.child, blk.state, blk.hide_request = w_sh, NS(events=False), False
        lv.child, lv.state, lv.hide_request = w_sh, NS(events=True), False
        shared = Render(w_sh, focus=True)
        branches = [(blk, Render(blk, children=[shared])), (lv, Render(lv, children=[shared]))]
        if live_first:
            branches.reverse()
        rt_sh = NS(children=[b[0] for b in branches])
        assert _transform_graph_reachable(w_sh, Transform, rt_sh, Render(rt_sh, children=[b[1] for b in branches]))

    w_pf, tr_pf = NS(), Transform()
    tr_pf.child, tr_pf.state, tr_pf.hide_request = w_pf, NS(events=events), False
    rnd_pf = Render(tr_pf)
    rnd_pf.pass_focuses = [Render(w_pf, focus=True)]
    assert _transform_graph_reachable(w_pf, Transform, tr_pf, rnd_pf) is events

    class FocusRender(Render):
        def take_focuses(self, rows, clip=None):
            super().take_focuses(rows, clip)
            for ch in self.pass_focuses:
                ch.take_focuses(rows, clip)

        def focus_at_point(self, x, y, screen):
            for ch in reversed(self.pass_focuses):
                res = ch.focus_at_point(x, y, screen)
                if res is not None:
                    return res
            return super().focus_at_point(x, y, screen)

    widget = type(kind, (), {})()
    frame, transform = Window(), Transform()
    frame.style = NS(modal=True)
    transform.child, transform.children = frame, [frame]
    transform.state, transform.hide_request = NS(events=events), hidden
    cut = FocusRender(frame, modal=True if engine == "741" else "window", engine=engine)
    overlay = FocusRender(transform, children=[] if pass_focuses else [cut], engine=engine)
    if pass_focuses:
        overlay.pass_focuses = [cut]
    root_widget = NS(children=[widget, transform])
    root = FocusRender(root_widget, children=[FocusRender(widget, focus=True, engine=engine), overlay], engine=engine)
    ns = load_shim_functions(
        "_vnf_pointer_snapshot", "_vnf_pointer_target_verdict",
        "_vnf_pointer_target_reachable", "_vnf_displayable_children", "_vnf_is_displayable",
        namespace={
            "renpy": NS(config=NS(screen_width=800, screen_height=600),
                        display=NS(behavior=NS(), layout=NS(Window=Window), **{module: NS(Transform=Transform)})),
            "_vnf_input_type": lambda value: kind if value is widget else None,
            "_vnf_is_sequence": lambda value: isinstance(value, (list, tuple)),
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_VNF_NATIVE_DICT_TYPE": dict, "_VNF_NATIVE_LIST_TYPE": list,
        },
    )
    install_layout(ns, root)
    snap = ([("screens", "owned", root_widget, object(), True, False)], set())
    assert ns["renpy"].display.focus.focus_list == []
    assert ns["_vnf_pointer_target_verdict"](widget, snap) == "covered"
    assert ns["_vnf_pointer_target_reachable"](widget, snap) is False


def test_sor_delayed_button_cancellation_failure_and_final_receipt_cache_monotonicity() -> None:
    evs_c, unb_c = [], []
    ns_c = load_shim_functions("_vnf_cancel_button_observation", namespace={
        "_vnf_unblock_mouse": lambda: unb_c.append(True), "_vnf_client": NS(push_event=evs_c.append),
    })
    rt_c = ns_c["_vnf_runtime"]
    rt_c._vnf_button_observation_start = 1
    rt_c._vnf_button_observation_target = (object(), object(), "Button", "panel", None, "owned", None)
    rt_c._vnf_button_observation_focus_applied = True
    ns_c["_vnf_cancel_button_observation"]("timeline reset")
    ns_c["_vnf_cancel_button_observation"]("timeline reset")
    assert len(evs_c) == 1 and evs_c[0]["nonce"] == "owned" and evs_c[0]["reason"] == "button_observation_cancelled"
    assert evs_c[0]["success"] is False and evs_c[0]["execution_pending"] is False and unb_c == [True]
    assert rt_c._vnf_button_observation_target is None and rt_c._vnf_button_observation_start is None
    assert rt_c._vnf_button_observation_focus_applied is False and rt_c._vnf_native_action_queue is None

    evs_f = []
    ns_f = load_shim_functions("_vnf_execute_button_observation", namespace={
        "vnf_player": NS(enabled=True), "_vnf_time_module": NS(time=lambda: 10),
        "_vnf_show_button_outline": lambda *_a: (_ for _ in ()).throw(RuntimeError("outline failed")),
        "_vnf_unblock_mouse": lambda: None, "_vnf_client": NS(push_event=evs_f.append),
    })
    rt_f = ns_f["_vnf_runtime"]
    rt_f._vnf_button_observation_start = 1
    rt_f._vnf_button_observation_target = (object(), object(), "Button", "panel", None, "owned", None)
    rt_f._vnf_button_observation_focus_applied = False
    ns_f["_vnf_execute_button_observation"]()
    assert len(evs_f) == 1 and evs_f[0]["nonce"] == "owned" and evs_f[0]["success"] is False and evs_f[0]["execution_pending"] is False
    assert rt_f._vnf_native_action_queue is None

    ns_p = load_shim_functions("_prepare_event", "_vnf_remember_command_result", namespace={
        "_vnf_command_result_cache": {}, "_vnf_command_result_order": [],
    })
    cl_p = NS(_outbox_condition=threading.Condition(), _dedup_event=lambda ev: ev)
    pend = {"type": "command_result", "command": "act", "nonce": "choice", "success": True, "execution_pending": True}
    ns_p["_prepare_event"](cl_p, pend)
    ns_p["_prepare_event"](cl_p, dict(pend, execution_pending=False))
    ns_p["_prepare_event"](cl_p, pend)
    assert ns_p["_vnf_command_result_cache"]["choice"]["execution_pending"] is False


@pytest.mark.parametrize("alt,tooltip,expected", [("Town", "Other", "Town"), (None, None, "[Image: map/town.png]"), (None, "Town", "Town")])
@pytest.mark.parametrize("visible", [True, False])
def test_sor_imagebutton_label_provenance_locator_and_decorative_filter(
    alt: str | None, tooltip: str | None, expected: str, visible: bool
) -> None:
    ns = shim()
    ns["renpy"].substitutions = NS(substitute=lambda text, **_kw: (text, False))
    ns["vnf_player"].infer_control_labels = True
    btn = ImageButton(alt)
    btn._get_tooltip = lambda: tooltip
    root = NativeScreen(ShowIf(visible, btn))
    ns["renpy"].exports.get_screen = lambda _tag: root
    ns["_vnf_get_showing_screens"] = lambda: [("map", root)]
    native_screen_roots(ns, lambda: [("map", root)])
    rows = scrape(ns, root)["buttons"]
    found = []
    ns["_vnf_collect_button_actions"](root, found, "map")
    assert [r["label"] for r in rows] == ([expected] if visible else [])
    assert [r[2] for r in found] == ([expected] if visible else [])
    if visible:
        assert rows[0]["_image"] == "map/town.png" and rows[0]["has_image"]
        assert rows[0]["_label_source"] == ("author" if alt or tooltip else "image")
        loc = ns["_vnf_button_locator"](btn, "map")
        assert ns["_vnf_live_button_action"](btn.action, "renamed", loc) is btn.action
        root.children[0].condition = False
        assert ns["_vnf_live_button_action"](btn.action, "map", loc) is None


@pytest.mark.parametrize("actions,kept", [([], False), (["NullAction"], False), (["NullAction", "NullAction"], False), (["Hide"], True), (["NullAction", "Function"], True)])
@pytest.mark.parametrize("label_source", ["image", "alt", "text", "action_value", "action_hint"])
def test_sor_emitter_filter_builder_and_duplicate_text_widget_identity(
    actions: list[str], kept: bool, label_source: str
) -> None:
    ns = shim()
    ns["vnf_player"].infer_control_labels = True
    ns.update({
        "_vnf_alias_providers": [], "_VNF_STANDARD_CHOICE_KEYS": set(), "_VNF_QUOTE_MAP": {},
        "_VNF_SCREEN_CATEGORIES": {}, "_VNF_NAV_ACTIONS": set(), "_VNF_QUICK_FILE_ACTIONS": set(), "_VNF_FILE_SLOT_SCREENS": set(),
    })
    ns = load_shim_functions(
        "_vnf_transform_drop_null_unlabelled", "_vnf_build_action_list", "_vnf_build_interactions",
        "_vnf_categorize_action", "_vnf_normalize_quotes", "_vnf_apply_screen_transforms",
        "_vnf_transform_drop_duplicate_texts", namespace=ns,
    )
    btn = ImageButton()
    btn.action = [type(nm, (), {})() for nm in actions] or None
    exp = "[Image: map/town.png]"
    if label_source == "alt":
        btn.style.alt = exp
    elif label_source == "text":
        btn.style.child = Text(exp)
    elif label_source == "action_value":
        btn.action = type("Function", (), {"value": exp})()
    elif label_source == "action_hint":
        ns["_vnf_button_label"].__globals__["_vnf_action_label_hint"] = lambda _a: exp
    rows = scrape(ns, Container(btn))["buttons"]
    assert rows[0]["_label_source"] == label_source
    scrs = ns["_vnf_transform_drop_null_unlabelled"]([{"_tag": "hud", "buttons": rows}])
    res, _ = ns["_vnf_build_action_list"]([], scrs[0]["buttons"], [])
    inters = ns["_vnf_build_interactions"](res, set_global=False)
    assert bool(inters) == (kept or label_source != "image")
    if inters:
        assert inters[0]["display_label"] == exp and res[0]["_label_source"] == label_source

    if actions == ["NullAction"] and label_source == "image":
        b_rel = ImageButton()
        b_rel.action = type("NullAction", (), {})()
        r_rel = scrape(ns, Container(b_rel))["buttons"]
        ns["_vnf_screen_transforms"] = [
            (9, lambda sc: (sc[0]["buttons"][0].update(original_label=sc[0]["buttons"][0]["label"], label="Health: full", _label_source="adapter"), sc)[1]),
            (10, ns["_vnf_transform_drop_null_unlabelled"]),
        ]
        out_rel = ns["_vnf_apply_screen_transforms"]([{"_tag": "hud", "buttons": r_rel}])
        assert out_rel[0]["buttons"][0]["label"] == "Health: full" and out_rel[0]["buttons"][0]["_label_source"] == "adapter"

        shared = Text("Shared")
        dt = scrape(ns, Container(Container(Text("STR"), Text("DEX")), Container(Text("5"), Text("5")), shared, Container(shared)))
        dt["_tag"] = "stats"
        scr_d, = ns["_vnf_transform_drop_duplicate_texts"]([dt])
        assert scr_d["texts"] == ["STR", "DEX", "5", "5", "Shared"] and scr_d["_text_paths"][-1] == (2,)
        scr_r, = ns["_vnf_transform_drop_duplicate_texts"]([{"texts": ["A", "A", "B"], "_text_ids": [1, 2], "_text_paths": [(0,), (1,), (2,)]}])
        assert scr_r["texts"] == ["A", "B"] and scr_r["_text_paths"] == [(0,), (2,)]


def _transforms_ns():
    logs: list[str] = []
    ns = load_shim_functions(
        "_vnf_apply_action_transforms", "_vnf_build_interactions",
        "_vnf_categorize_action", "_vnf_normalize_quotes",
        namespace={
            "_vnf_action_transforms": [], "_vnf_alias_providers": [], "_vnf_log": logs.append,
            "_VNF_QUOTE_MAP": {}, "_VNF_SCREEN_CATEGORIES": {}, "_VNF_NAV_ACTIONS": set(),
            "_VNF_QUICK_FILE_ACTIONS": set(), "_VNF_FILE_SLOT_SCREENS": set(), "vnf_player": NS(debug=False),
        },
    )
    return ns, logs


@settings(max_examples=35, deadline=None)
@given(
    bad_rows=st.one_of(st.none(), st.integers(), st.text(), st.just([None]), st.just([{}]), st.just([{"source": "button", "aliases": 5}])),
    bad_acts=st.one_of(st.none(), st.text(), st.integers(), st.lists(st.dictionaries(st.text(max_size=3), st.integers()), min_size=1, max_size=3)),
)
def test_sor_action_transform_and_alias_provider_containment_preserves_identity(bad_rows, bad_acts) -> None:
    ns, logs = _transforms_ns()
    widget, locator = object(), {"native": object()}
    rows = [{"source": "button", "label": "Town", "aliases": ["Go"], "_displayable": widget, "_native_locator": locator}]
    ns["_vnf_action_transforms"] = [(0, lambda cand, _ctx: (cand[0].__setitem__("label", "Wrong"), cand[0]["aliases"].append("Wrong"), bad_rows)[2])]
    res = ns["_vnf_apply_action_transforms"](rows, {})
    assert res == rows and res[0]["label"] == "Town" and res[0]["aliases"] == ["Go"]
    assert res[0]["_displayable"] is widget and res[0]["_native_locator"] is locator and logs

    ns2, logs2 = _transforms_ns()
    rows2 = [{"source": "button", "screen": "map", "label": "Town", "actions": ["Function"]}]
    ns2["_vnf_action_transforms"] = [(0, lambda cand, _ctx: (cand[0].__setitem__("actions", bad_acts), cand)[1])]
    obs2 = ns2["_vnf_apply_action_transforms"](rows2, {})
    built2 = ns2["_vnf_build_interactions"](obs2, set_global=False)
    assert built2[0]["display_label"] == "Town" and built2[0]["action_names"] == ["Function"] and logs2


def test_alias_provider_keeps_menu_order_and_drops_only_omitted_rows():
    ns, _ = _transforms_ns()

    def aliases(rows):
        rows[0]["aliases"].append("First")
        return [rows[2], rows[0]]

    ns["_vnf_alias_providers"] = [(0, aliases)]
    actions = [dict(source="choice", label="Stay", choice_value_index=i) for i in (1, 2, 3)]
    result = ns["_vnf_build_interactions"](actions, set_global=False)
    assert [(row["choice_index"], row["aliases"]) for row in result] == [(1, ["First"]), (3, [])]


def test_sor_alias_provider_malformations_control_exceptions_and_screen_normalization() -> None:
    for malf in ("none", "missing_id", "bad_aliases", "exception"):
        ns, logs = _transforms_ns()

        def _prov(rows, m=malf):
            rows[0]["display_label"] = "Wrong"
            rows[0]["aliases"].append("Wrong")
            if m == "none":
                return None
            if m == "missing_id":
                rows[0].pop("id")
            elif m == "bad_aliases":
                rows[0]["aliases"] = 7
            else:
                raise ValueError("bad adapter")
            return rows

        ns["_vnf_alias_providers"] = [(0, _prov)]
        res = ns["_vnf_build_interactions"]([{"source": "button", "screen": "map", "label": "Town"}], set_global=False)
        assert len(res) == 1 and res[0]["display_label"] == "Town" and res[0]["id"] == "map:Town" and res[0]["aliases"] == [] and logs

    ns_ok, _ = _transforms_ns()
    ns_ok["_vnf_action_transforms"] = [(0, lambda rows, _c: (rows[0].__setitem__("label", "Renamed"), rows)[1])]
    assert ns_ok["_vnf_apply_action_transforms"]([{"source": "button", "label": "Town"}], {})[0]["label"] == "Renamed"
    ns_ok["_vnf_action_transforms"] = [(0, lambda _r, _c: [])]
    assert ns_ok["_vnf_apply_action_transforms"]([{"source": "button", "label": "Town"}], {}) == []
    ns_ok["_vnf_alias_providers"] = [(0, lambda _r: [])]
    assert ns_ok["_vnf_build_interactions"]([{"source": "button", "label": "Town"}], set_global=False) == []

    class Control(Exception):
        pass

    for pipe in ("action", "alias"):
        ns_ce, _ = _transforms_ns()
        ns_ce["_VNF_CONTROL_EXCEPTIONS"] = (Control,)
        with pytest.raises(Control):
            if pipe == "action":
                ns_ce["_vnf_action_transforms"] = [(0, lambda *_a: (_ for _ in ()).throw(Control()))]
                ns_ce["_vnf_apply_action_transforms"]([], {})
            else:
                ns_ce["_vnf_alias_providers"] = [(0, lambda *_a: (_ for _ in ()).throw(Control()))]
                ns_ce["_vnf_build_interactions"]([], set_global=False)

    for scr_val in (None, 42, [], {}):
        ns_sn, logs_sn = _transforms_ns()
        ns_sn["_vnf_action_transforms"] = [(0, lambda _r, _c, sv=scr_val: [{"source": "button", "screen": sv, "label": "Town", "actions": ["Function"]}])]
        res_sn = ns_sn["_vnf_build_interactions"](ns_sn["_vnf_apply_action_transforms"]([], {}), set_global=False)
        assert res_sn[0]["display_label"] == "Town" and isinstance(res_sn[0]["screen"], str) and not logs_sn


def test_sor_fail_closed_save_zip_pause_sensitivity_url_drag_and_key_route_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_ws = zipfile.ZipFile.writestr
    for idx_v, ver in enumerate(("6.99.4", "7.5.2", "8.5.2")):
        sub_dir = tmp_path / f"sv_{idx_v}"
        sub_dir.mkdir()
        fix = save_system(sub_dir, ver)
        changed = []
        with monkeypatch.context() as mp:
            mp.setattr(zipfile.ZipFile, "writestr", lambda arch, nm, dt, *a, _c=changed, **kw: (_c.append(arch.filename) if nm == "log" else None, orig_ws(arch, nm, b"wrong game state" if nm == "log" else dt, *a, **kw))[1])
            res_sv = fix.run()
        assert changed and isinstance(res_sv, dict) and res_sv["reason"] == "save_failed_after_game_code"
        assert res_sv["save_files_unchanged"] is True and res_sv["retry_safe"] is False
        assert all(p.read_bytes() == bef and list(p.parent.iterdir()) == [p] for p, bef in fix.old.items())

    for sens in (False, True):
        e_p = modal_engine()
        exec_shim_nodes(shim_nodes("_vnf_pause_has_decision"), e_p.ns)
        scr_p = e_p.add("owned_decision", label="Travel")
        scr_p.screen.sensitive = sens
        assert e_p.ns["_vnf_pause_has_decision"]() is sens and not e_p.calls

        ns_d = input_environment()
        ns_d["_vnf_runtime"].drag_actions = []
        rt_d = InputContainer(Drag())
        ns_d["_vnf_drag_initialize"] = lambda: True
        ns_d["_vnf_drag_facts"] = lambda *_a: ({"roles": ("drag_source",)}, None)
        insp = []
        ns_d["_vnf_drag_live"] = lambda loc: (insp.append(loc), None)
        snap_d = ([("screens", "owned_board", rt_d, object(), sens, False)], {id(rt_d)})
        dt_d = {"texts": [], "choices": [], "value_map": {}, "buttons": [], "_discover_inputs": True}
        ns_d["_vnf_walk_screen"](rt_d, dt_d)
        row_d, = ns_d["_vnf_publish_input_controls"](dt_d, rt_d, snap_d)
        assert row_d["screen_sensitive"] is sens and bool(insp) is sens and bool(ns_d["_vnf_runtime"].drag_actions) is sens
        assert (row_d["operations"], row_d.get("availability")) == ((["drag_source"], "operable") if sens else ([], "discovery_only"))

    with monkeypatch.context() as mp:
        p_u = prepare_ext_link(mp)
        p_u.owner.child.action = p_u.open_url(123)
        p_u.owner.child.hovered = p_u.sdk.Function(lambda: p_u.effects.append("hover"))
        p_u.queue()
        p_u.execute()
        rcpts_u = p_u.ending()
        assert len(rcpts_u) == 1 and rcpts_u[0]["success"] is False and rcpts_u[0]["reason"] == "invalid_external_url"
        assert p_u.effects == p_u.opened == [] and p_u.ns["_vnf_runtime"]._vnf_native_action_queue is None

    for cur_k in (False, True):
        k_dir = tmp_path / f"key_{cur_k}"
        k_dir.mkdir()
        with monkeypatch.context() as mp:
            mp.chdir(k_dir)
            f_k = snapshot_pipeline()
            scans_k = []
            f_k.ns["_vnf_publish_input_controls"] = lambda _dt, rt, _sn, sc, fk=f_k, sk=scans_k: (sk.append(sc), fk.ns["_vnf_runtime"].key_actions.append({"label": "Key i", "screen": "owned", "actions": ["KeyBinding"], "action_strs": ["KeyBinding i"], "_category": "keys", "category": "keys", "_interaction_type": "key", "_displayable": rt, "_action_obj": SnapReturn("key-result")}), [{"id": "input:key", "label": "Key i", "screen": "owned", "layer": "screens", "kind": "key", "routing": "proven", "screen_sensitive": True, "availability": "operable", "operations": ["act"]}])[2]
            f_k.ns["_vnf_key_scan_current"] = lambda sc, sk=scans_k, ck=cur_k: sk and sc is sk[0] and ck
            st_k = next(ev for ev in f_k.scrape("owned")["wire"] if ev["type"] == "game_state")
            pub_k, = st_k["input_controls"]
            assert bool(f_k.ns["_vnf_runtime"].key_actions) is cur_k
            assert (pub_k["operations"], pub_k["routing"]) == ((["act"], "proven") if cur_k else ([], "unverified"))


def test_sor_safe_launch_id_validation_and_direct_launch_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import time
    from shim_spec_helpers import _launch_file_namespace, _set_launch_env, _write_launch_json
    from vnflight.lib import LAUNCH_FILE_NAME

    for lid, is_safe in (
        ("0123abcdef", True),
        ("first-launch_2", True),
        (["x"], False),
        ({"a": 1}, False),
        ("../escape", False),
        ("a b", False),
        ("", False),
        ("x" * 129, False),
        ("caf\u00e9", False),
    ):
        sub = tmp_path / f"lid_{abs(hash(repr(lid)))}"
        sub.mkdir(exist_ok=True)
        ns, _ = _launch_file_namespace(sub)
        chk = ns["_vnf_safe_launch_id"]
        assert (chk(lid) == lid) if is_safe else (chk(lid) is None)
        (sub / LAUNCH_FILE_NAME).write_text(
            json.dumps({"launch_id": lid, "written_at": time.time(), "bridge_url": "http://127.0.0.1:8385"}),
            encoding="utf-8",
        )
        data = ns["_vnf_read_launch_file"](str(sub))
        assert (data is not None) == (is_safe or lid == "")
        recorded = ns["_vnf_record_launch_registration"]({"launch_id": lid}, "failed", gamedir=str(sub))
        rcpts = sorted(p.name for p in sub.iterdir() if p.name.startswith("vnflight_registration_"))
        assert rcpts == ([f"vnflight_registration_{lid}.json"] if is_safe else []) and bool(recorded) == is_safe

    for fid in ("another-launch", "direct-launch", None):
        sub_d = tmp_path / f"direct_{fid}"
        sub_d.mkdir()
        with monkeypatch.context() as mp:
            _set_launch_env(mp, "http://127.0.0.1:7777", "env-token", "env-slot")
            mp.setenv("VNFLIGHT_LAUNCH_ID", "direct-launch")
            mp.setenv("VNFLIGHT_STRICT_ACTION_BINDINGS", "1")
            lf_path = _write_launch_json(
                sub_d,
                {
                    "bridge_url": "http://127.0.0.1:8888",
                    "shim_token": "wrong-token",
                    "save_slot": "wrong-slot",
                    "launch_id": fid,
                    "written_at": time.time(),
                },
            )
            before_b = lf_path.read_bytes()
            ns_d, _ = _launch_file_namespace(sub_d)
            ns_d["_vnf_read_launch_file"] = lambda: pytest.fail("Direct launches must not read shared launch file")
            cfg = ns_d["VNFPlayerConfig"]()
            assert (cfg._launch_id, cfg.bridge_url, cfg.shim_token, cfg.save_slot) == (
                "direct-launch",
                "http://127.0.0.1:7777",
                "env-token",
                "env-slot",
            )
            assert cfg.strict_action_bindings and cfg._launch_file is None and lf_path.read_bytes() == before_b


def test_sor_visual_view_disabled_capture_suppression_and_toggle_republish() -> None:
    from screen_snapshot_helpers import Button as SnapButton, Container as SnapContainer
    from shim_spec_helpers import visual_capture_model, visual_capture_observe

    for setting, val in (("screenshot_enabled", False), ("screenshot_on", "none")):
        ns_v, rt_v, *_ = visual_capture_model()
        ns_v["_vnf_register_visual_screen"]("owned", kind="panel")
        setattr(ns_v["vnf_player"], setting, val)
        visual_capture_observe(ns_v)
        assert rt_v.visual_view is None and rt_v.visual_candidate is None
        setattr(ns_v["vnf_player"], setting, True if setting == "screenshot_enabled" else "both")
        visual_capture_observe(ns_v)
        assert rt_v.visual_view is not None

    fx = snapshot_pipeline()
    root = SnapContainer(SnapButton("Owned exit", SnapReturn("owned")))
    root.modal = False
    fx.p.screens["owned"] = root

    def _scrape_once() -> None:
        fx.ns["_vnf_runtime"]._vnf_last_scrape_time = None
        fx.ns["_vnf_scrape_visible_screens"]()

    for _ in range(4):
        _scrape_once()
    pub_cnt = len(fx.wire)
    _scrape_once()
    assert len(fx.wire) == pub_cnt
    fx.ns["vnf_player"].see_visuals = True
    _scrape_once()
    states = [e for e in fx.wire[pub_cnt:] if e.get("type") == "game_state"]
    assert states and states[-1]["see_visuals"] is True


def test_sor_numeric_save_slot_pagination_and_reserved_command_adapter_refusal() -> None:
    from shim_spec_helpers import adapter_registration_fixture, save_listing

    expected = ["1-01", "1-1", "1-2", "1-10", "2-1", "quick-2", "quick-10"]
    for sdk_ver in ("6.99.4", "7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2"):
        run_ls, reads = save_listing(["2-1", "1-10", "1-2", "1-01", "1-1", "quick-10", "quick-2"], {}, sdk=sdk_ver)
        first = run_ls(limit=3)
        assert [r["slot"] for r in first["saves"]] == expected[:3] and reads == expected[:3]
        second = run_ls(offset=3)
        assert [r["slot"] for r in second["saves"]] == expected[3:] and reads == expected

    ns_ad, logs_ad = adapter_registration_fixture()
    ns_ad["_vnf_reserved_commands"] = frozenset(["set_save_slot"])
    orig_hdl = object()
    ns_ad["_vnf_command_handlers"]["set_save_slot"] = orig_hdl
    ad_ns: dict[str, Any] = {}
    exec(compile("def override(name, args): return None\n", "C:/private/owned/vnf_test_adapter.rpy", "exec"), ad_ns)
    assert ns_ad["_vnf_add_command_handler"]("set_save_slot", ad_ns["override"]) is False
    assert ns_ad["_vnf_command_handlers"]["set_save_slot"] is orig_hdl
    diag, = ns_ad["_vnf_runtime"].adapter_hook_failures.values()
    assert diag["callback"] == "override" and "set_save_slot" in diag["reason"]
    assert "vnf_test_adapter.rpy:1" in diag["reason"] and "C:/private" not in diag["reason"] and len(logs_ad) == 1

def test_sor_prompt_showings_bodyless_options_ticking_clocks_and_screenshot_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ast as py_ast
    import base64
    import json
    import sys
    import zlib
    from frame_helpers import frame_namespace
    from shim_spec_helpers import (
        called_prompt_binding,
        prompt_due_tags,
        prompt_interact,
        prompt_pipeline,
        screen_text_rows,
    )
    from shim_spec_helpers import function_node, parse_shim_python

    shown, call = [], [object()]
    row = {"_tag": "owned_q", "texts": []}
    assert prompt_due_tags(["owned_q"], [row], shown, call) == set() and [(e[0], e[1]) for e in shown] == [("owned_q", call[0])]
    call[0] = object()
    assert prompt_due_tags(["owned_q"], [row], shown, call) == set() and [(e[0], e[1]) for e in shown] == [("owned_q", call[0])]
    row["texts"] = ["Owned question?"]
    assert prompt_due_tags(["owned_q"], [row], shown, call) == {"owned_q"} and prompt_due_tags(["owned_q"], [row], shown, call) == set()
    row["texts"] = []
    assert prompt_due_tags(["owned_q"], [row], shown, call) == set()
    row["texts"] = ["Owned question?"]
    assert prompt_due_tags(["owned_q"], [row], shown, call) == set()
    assert prompt_due_tags([], [{"_tag": "owned_q", "texts": []}], shown, call) == set() and shown == []

    for modal in (False, True):
        s_rep = prompt_pipeline("owned_repeat")
        try:
            bind_rep = called_prompt_binding(s_rep, "owned_repeat")
            prompt_interact(s_rep)
            r_f = s_rep.scrape("owned_repeat", text="", modal=modal, button=True)
            sh_1 = s_rep.p.bridge.get_state()["game_state"].get("interaction_serial")
            assert type(sh_1) is int and s_rep.p.bridge.get_state()["game_state"]["awaited_screens"] == ["owned_repeat"]
            bind_rep[0] = object()
            prompt_interact(s_rep)
            r_s = s_rep.scrape("owned_repeat", text="", modal=modal, button=True)
            assert s_rep.p.bridge.get_state()["game_state"].get("interaction_serial") not in (None, sh_1)
            assert not screen_text_rows(r_f) and not screen_text_rows(r_s)
        finally:
            s_rep.p.bridge._durability.close()

    s_unc = prompt_pipeline("owned_repeat")
    try:
        bind_unc = called_prompt_binding(s_unc, "owned_repeat")
        s_unc.scrape("owned_repeat", text="", button=True)
        scr_fn = s_unc.ns["_vnf_scrape_visible_screens"]
        scr_fn(force=False)
        scr_fn(force=False)
        pub_n = len([e for e in s_unc.wire if e["type"] == "game_state"])
        scr_fn(force=False)
        assert len([e for e in s_unc.wire if e["type"] == "game_state"]) == pub_n
        bef_s = s_unc.p.bridge.get_state()["game_state"].get("interaction_serial")
        bind_unc[0] = object()
        prompt_interact(s_unc)
        scr_fn(force=False)
        sts = [e for e in s_unc.wire if e["type"] == "game_state"]
        assert len(sts) == pub_n + 1 and sts[-1]["interaction_serial"] not in (None, bef_s)
    finally:
        s_unc.p.bridge._durability.close()

    mod_ast = parse_shim_python()
    assert len([n for n in py_ast.walk(function_node(mod_ast, "_vnf_scrape_visible_screens")) if isinstance(n, py_ast.Call) and getattr(n.func, "id", None) == "_vnf_emit_prompt_story"]) == 3
    for fn_nm in ("_vnf_emit_prompt_story", "_vnf_prompt_body_due_tags", "_vnf_frame_dims", "_vnf_frame_png", "_vnf_legacy_screenshot_bytes"):
        assert not [n for n in py_ast.walk(function_node(mod_ast, fn_nm)) if isinstance(n, py_ast.JoinedStr)]
    assert load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()["collections"]["_vnf_prompt_bodies_shown"] == "timeline"


def test_sor_ticking_prompt_clocks_reentry_and_screenshot_bounding_box() -> None:
    import base64
    import json
    import zlib
    from frame_helpers import frame_namespace
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    for modal in (False, True):
        s_tk = prompt_pipeline("owned_prompt")
        try:
            f_tk = s_tk.scrape("owned_prompt", text="Which road? 9", modal=modal, button=True)
            assert [r["texts"] for r in screen_text_rows(f_tk)] == [["Which road? 9"]]
            for left in range(8, 3, -1):
                tk = s_tk.scrape("owned_prompt", text=f"Which road? {left}", modal=modal, button=True)
                assert not screen_text_rows(tk) and not tk["wait"].get("story")
            gs_tk = s_tk.p.bridge.get_state()["game_state"]
            assert gs_tk["modal_texts_by_screen"] == {"owned_prompt": ["Which road? 4"]}
            assert gs_tk["modal_screens" if modal else "awaited_screens"] == ["owned_prompt"]
        finally:
            s_tk.p.bridge._durability.close()

    s_re = prompt_pipeline("owned_prompt")
    try:
        s_re.scrape("owned_prompt", text="Owned question.", modal=True, button=True)
        s_re.ns["_vnf_called_screen_owner"] = lambda: None
        s_re.scrape("owned_hud", text="Owned HUD.", button=True)
        s_re.ns["_vnf_called_screen_owner"] = lambda: "owned_prompt"
        assert [r["texts"] for r in screen_text_rows(s_re.scrape("owned_prompt", text="Owned question.", modal=True, button=True))] == [["Owned question."]]
    finally:
        s_re.p.bridge._durability.close()

    dims_fn = load_shim_functions("_vnf_frame_dims")["_vnf_frame_dims"]
    assert [dims_fn((800, 600), (640, 360)), dims_fn((1920, 1080), (640, 360)), dims_fn((1080, 1920), (640, 360)), dims_fn((1280, 800), (640, 360)), dims_fn((1280, 720), None), dims_fn((2880, 1620), None)] == [(480, 360), (640, 360), (202, 360), (576, 360), (1280, 720), (2880, 1620)]
    ns_fr, _, cls_fr = frame_namespace((640, 640))
    ns_fr["_vnf_frame_png"]((640, 640))
    assert cls_fr[1] == ("scale", (640, 360))
    for nat, bx in (((3840, 2160), None), ((3840, 2160), (8192, 8192)), ((7680, 4320), None), ((8192, 8192), (8192, 8192))):
        w, h = dims_fn(nat, bx)
        raw_z = zlib.compress(b"\0" * ((w * 4 + 1) * h), 0)
        assert abs(float(w) / h - float(nat[0]) / nat[1]) < 0.01 and len(json.dumps({"type": "screenshot", "image": base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * 57 + raw_z).decode("ascii"), "capture_id": "c" * 64})) < 32 * 1024 * 1024


def test_sor_legacy_screenshot_bands_awaited_screens_transient_ui_text_and_slider_alt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from shim_spec_helpers import (
        AUTHOR_ENGINES,
        Return,
        author_environment,
        modal_engine,
        prompt_frame as PF,
        prompt_interact,
        prompt_pipeline,
        prompt_published,
        run_prompt_shape,
        screen_text_rows,
    )

    class _Surf:
        def get_size(self) -> tuple[int, int]:
            return (1280, 720)

        def convert_alpha(self) -> _Surf:
            return self

    for ver, arity, modern in (((6, 99, 12, 4), 2, False), ((7, 3, 5, 606), 2, False), ((7, 4, 4, 1439), 1, False), ((7, 4, 0, 1167), 1, False), ((7, 4, 5, 1648), 1, True), ((8, 5, 2), 1, True)):
        cls_s: list[Any] = []
        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "pygame_sdl2", NS(transform=NS(smoothscale=lambda surf, dm, _c=cls_s: (_c.append(("sdl", dm)), surf)[1])))
            iface = NS(started=True, surftree=object(), fullscreen_video=False)
            drw = (lambda st, fv, _c=cls_s: (_c.append(("read2", st, fv)), _Surf())[1]) if arity == 2 else (lambda st, _c=cls_s: (_c.append(("read1", st)), _Surf())[1])
            rp = NS(
                exports=NS(screenshot_to_bytes=lambda _sz: pytest.fail("engine screenshot state")) if modern else NS(),
                game=NS(interface=iface),
                display=NS(draw=NS(screenshot=drw), scale=NS(smoothscale=lambda surf, dm, _c=cls_s: (_c.append(("scale", dm)), surf)[1]), module=NS(save_png=lambda _s, strm, _lv: strm.write(b"png"))),
            )
            ns_p = load_shim_functions("_vnf_frame_png", "_vnf_legacy_screenshot_bytes", namespace={"renpy": rp, "_vnf_renpy_version": ver, "_vnf_validate_setting": lambda _k, v: v})
            assert ns_p["_vnf_frame_png"]((640, 360)) == b"png"
            assert cls_s[0] == (("read2", iface.surftree, False) if arity == 2 else ("read1", iface.surftree))
            assert cls_s[1] == (("scale", (640, 360)) if modern else ("sdl", (640, 360)))

    qk = [("quick_menu", True, "nav")]
    shapes = [
        [PF(1, {"knock": ["Knock?"]}, ["Knock?"], act=True), PF(2, {"knock": ["Knock?"]}, drawn=1, settles=True)],
        [PF(1, {"map": ["Esc."]}, ["Esc."], controls=[("map", True)] + qk, act=True), PF(2, {"map": ["Esc."]}, controls=[("map", True)] + qk, drawn=1, settles=True)],
        [PF(1, {"q": ["Way?"]}, ["Way?"], act=True), PF(2, {"card": ["Ch2"]}, ["Ch2"], controls=qk, drawn=1, settles=False), PF(2, {"card": ["Ch2"]}, controls=[("card", False)] + qk, drawn=1, settles=False), PF(3, {}, awaited=[], controls=qk, drawn=1, settles=False)],
        [PF(1, {"spot": ["Chest."]}, ["Chest."], controls=[("hud", True, "choice")], act=True), PF(2, {"spot": ["Chest."]}, controls=[("hud", True, "choice")], drawn=1, settles=True)],
        [PF(1, {"q": ["E/W?"]}, ["E/W?"], act=True), PF(2, {"menu": ["History"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=1, settles=True), PF(1, {"q": ["E/W?"]}, drawn=1)],
        [PF(1, {"menu": ["Start", "Load"]}, ctx="title", menu=True, act=True), PF(2, {"menu": ["Load", "Page 1"]}, ctx="title", menu=True, drawn=1, settles=True)],
    ]
    for frames in shapes:
        got = run_prompt_shape(frames)
        assert got == [(fr["rows"], fr["settles"] if fr["settles"] is not None else got[i][1]) for i, fr in enumerate(frames)]

    def _tags_fn(itype: str, tp: bool = False, keys: list[dict[str, Any]] = []) -> Any:
        ns_t = load_shim_functions("_vnf_prompt_screen_tags", "_vnf_screen_awaits_return")
        ns_t["_vnf_called_screen_owner"] = lambda: None
        ns_t["renpy"] = NS(exports=NS(current_interact_type=lambda: itype), game=NS(interface=NS(trans_pause=tp), context=lambda: NS(interacting=True), contexts=[]), display=NS(behavior=NS(), focus=NS(focus_list=[])))
        ns_t["_vnf_runtime"].key_actions = list(keys)
        ns_t["_vnf_choice_action_facts"] = lambda act: [{"kind": "returning" if act == "return" else "nonreturning"}]
        return ns_t["_vnf_prompt_screen_tags"]

    for it_t, tp_t, aw_t in (("misc", False, True), ("pause", False, True), ("pause", True, False), ("misc", True, False), ("say", False, False), ("menu", False, False), ("input", False, False)):
        assert _tags_fn(it_t, tp_t)([{"_tag": "knock", "buttons": [{"is_return": True}]}], []) == (["knock"] if aw_t else [])
    k_row = {"screen": "map", "label": "Key K_ESCAPE", "_action_obj": "return"}
    assert _tags_fn("misc", keys=[k_row])([{"_tag": "map", "buttons": []}], []) == ["map"]
    assert _tags_fn("misc", keys=[dict(k_row, _action_obj="notify")])([{"_tag": "map", "buttons": []}], []) == []
    assert _tags_fn("say", keys=[k_row])([{"_tag": "map", "buttons": []}], []) == []


def test_sor_game_menu_prompt_exclusion_transient_ui_text_and_slider_author_alt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shim_spec_helpers import (
        AUTHOR_ENGINES,
        Return,
        author_environment,
        modal_engine,
        prompt_interact,
        prompt_pipeline,
        prompt_published,
        screen_text_rows,
    )

    s_gm = prompt_pipeline(None)
    try:
        main_c = s_gm.p.contexts[-1]
        s_gm.ns["_vnf_called_screen_owner"] = lambda **_kw: "owned_q" if s_gm.p.contexts[-1] is main_c else None
        assert [r["texts"] for r in screen_text_rows(s_gm.scrape("owned_q", text="East or west?", button=True))] == [["East or west?"]]
        s_gm.p.contexts.append(NS(current=("owned.rpy", 99), _menu=True))
        assert not screen_text_rows(s_gm.scrape("menu", text="Past. History", modal=True, button=True)) and prompt_published(s_gm)["awaited_screens"] == ["menu"]
        s_gm.p.contexts.pop()
        assert not screen_text_rows(s_gm.scrape("owned_q", text="East or west?", button=True))
        s_gm.ns["renpy"].exports.current_interact_type = lambda: "misc"
        rt_k = s_gm.ns["_vnf_runtime"]
        s_gm.ns["_vnf_publish_input_controls"] = lambda *_a, **_k: (rt_k.key_actions.append({"label": "Key K_ESCAPE", "screen": "owned_map", "actions": ["KeyBinding"], "action_strs": ["KeyBinding K_ESCAPE"], "_category": "keys", "category": "keys", "_interaction_type": "key", "_action_obj": Return("escape")}), [])[1]
        s_gm.ns["_vnf_called_screen_owner"] = lambda **_kw: None
        prompt_interact(s_gm)
        assert [r["texts"] for r in screen_text_rows(s_gm.scrape("owned_map", text="Press escape."))] == [["Press escape."]] and prompt_published(s_gm)["awaited_screens"] == ["owned_map"]
    finally:
        s_gm.p.bridge._durability.close()

    pushed_tr: list[Any] = []
    ctx_tr = NS(interacting=True, scene_lists=NS(layers={}))
    st_tr = NS(kind="misc", called=None, menu=False, drawn=0)
    ns_tr = load_shim_functions("_vnf_transient_text", "_vnf_observe_transient_text", "_vnf_prompt_body_due_tags", namespace={"renpy": NS(game=NS(context=lambda: ctx_tr, interface=NS(trans_pause=False)), exports=NS(current_interact_type=lambda: st_tr.kind), config=NS(transient_layers=["transient"])), "_vnf_runtime": NS(), "_VNF_NATIVE_LIST_TYPE": list})
    ns_tr.update({"_vnf_called_screen_owner": lambda binding=False: st_tr.called, "_vnf_walk_screen": lambda d, dt: dt["texts"].extend(getattr(d, "texts", ())), "_vnf_prompt_drawn_action": lambda: st_tr.drawn, "_vnf_prompt_context": lambda: (ctx_tr, [ctx_tr]), "_vnf_in_game_menu_context": lambda: st_tr.menu, "_vnf_client": NS(push_event=pushed_tr.append)})
    ctx_tr.scene_lists.layers = {"transient": [NS(tag=None, displayable=NS(texts=["Page 1"]))]}
    ns_tr["_vnf_observe_transient_text"]()
    ns_tr["_vnf_observe_transient_text"]()
    ns_tr["_vnf_runtime"].transient_text_shown[0][1].texts[:] = ["Page 2"]
    ns_tr["_vnf_observe_transient_text"]()
    st_tr.drawn = 1
    ns_tr["_vnf_runtime"].transient_text_shown[0][1].texts[:] = ["Page 3"]
    ns_tr["_vnf_observe_transient_text"]()
    assert [e["texts"] for e in pushed_tr] == [["Page 1"], ["Page 3"]]

    for alt_v in (None, "Music volume"):
        eng = modal_engine()
        try:
            rp_a = author_environment(eng)
            nat_a: dict[str, Any] = {"renpy": rp_a}
            exec(AUTHOR_ENGINES["8.5.2"]["common"], nat_a)
            exec('def _tts_all(self, raw=False):\n    alt = self.value.alt if self.value is not None else ""\n    return self._tts_common(alt, raw=raw) + ("bar" if raw else renpy.minstore.__("bar"))\n', nat_a)
            bar_cls = type("Bar", (), {"_tts_all": nat_a["_tts_all"], "_tts_common": nat_a["_tts_common"]})
            with monkeypatch.context() as mp:
                mp.setattr(rp_a.display.behavior, "Bar", bar_cls, raising=False)
                mp.setattr(rp_a, "ui", NS(BarValue=type("BarValue", (), {"alt": "Bar"})), raising=False)
                w_b = bar_cls()
                w_b.style, w_b.value, w_b.visit, w_b.action = NS(alt=None), NS(alt=alt_v or "Bar"), (lambda: []), None
                assert eng.ns["_vnf_author_text"](w_b, None, "").get("description") == alt_v
        finally:
            eng.p.bridge._durability.close()


def test_sor_markup_load_shim_functions_vnf() -> None:
    import copy
    import traceback
    import native_text_model
    from shim_spec_helpers import plain_text_shim
    from vnflight.format import _story_echo_key, build_wait_data, format_pending_text

    ns_pt = load_shim_functions("_vnf_plain_text", namespace={"renpy": NS(text=NS(extras=native_text_model))})
    for raw_t, disp_t in (("Tired.{p}So tired.", "Tired.\nSo tired."), ("First{p=0.5}Second", "First\nSecond"), ("First{vspace=20}Second", "First\nSecond"), ("Literal {{p} then{p}next", "Literal {p} then\nnext"), ("{{vspace=5}{b}bold{/b}", "{vspace=5}bold")):
        assert ns_pt["_vnf_plain_text"](raw_t, allow=set()) == disp_t
    for raw_c, disp_c in (("Literal {{p} marker", "Literal {p} marker"), ("{{p}", "{p}"), ("{{b}bold{{/b}", "{b}bold{/b}"), ("First{p}Second", "First\nSecond")):
        cap = ns_pt["_vnf_plain_text"](raw_c, allow=set())
        assert cap == disp_c and "  | " + " ".join(disp_c.splitlines()) in format_pending_text({"type": "choice", "choices": [{"label": cap, "caption": True}, {"label": "Continue", "index": 1}]})
        assert _story_echo_key(disp_c) == " ".join(disp_c.split()).lower()
    for ver_i in ("6.99.12", "7.5.2", "8.5.2"):
        pl_i = plain_text_shim(ver_i)["_vnf_plain_text"]
        assert pl_i("{image=gui/d6.png} Climb the wall", allow=set()) == "<d6> Climb the wall"
        assert pl_i("Pay {image=coin}5", allow=set()) == "Pay <coin>5" and pl_i("{{image=coin} Pay", allow=set()) == "{image=coin} Pay"

    class _CleanErr(Exception):
        pass

    for prior in (False, True):
        for act_err in (None, ValueError, KeyboardInterrupt):
            scr_c = NS(_current_screen="original")
            scr_c.push_current_screen = lambda ow, _s=scr_c: setattr(_s, "_current_screen", ow)
            scr_c.pop_current_screen = lambda: (_ for _ in ()).throw(_CleanErr("native cleanup"))
            ns_rb = load_shim_functions("_vnf_run_button_action", namespace={"renpy": NS(display=NS(screen=scr_c), run=lambda a: a()), "_vnf_sys_mod": NS(exc_info=lambda _p=prior: (RuntimeError, RuntimeError("handled"), None) if _p else (None, None, None))})
            with pytest.raises(act_err or _CleanErr, match="native"):
                ns_rb["_vnf_run_button_action"](lambda _e=act_err: (_ for _ in ()).throw(_e("native action")) if _e else None, "button")
            assert scr_c._current_screen == "original"

    vals_inv: list[Any] = [[{"name": "Sword"}], {"health": 20, "nullable": 1}]
    evs_inv: list[Any] = []
    ns_inv = load_shim_functions(
        "_vnf_capture_inventory_stats", "_vnf_publish_inventory_stats", "_vnf_stats_delta", "_vnf_inventory_delta", "_vnf_periodic_inventory_update", "_vnf_cmd_get_stats",
        namespace={"_vnf_get_inventory_stats": lambda: (_ for _ in ()).throw(vals_inv[0]) if isinstance(vals_inv[0], Exception) else tuple(vals_inv), "_vnf_tb_module": traceback, "_vnf_client": NS(push_event=lambda ev: evs_inv.append(copy.deepcopy(ev))), "_vnf_last_inventory": None, "_vnf_last_stats": None, "vnf_player": NS(debug=False), "_vnf_time": NS(time=lambda: 1.0)},
    )
    ns_inv["_vnf_periodic_inventory_update"]()
    assert len(evs_inv) == 2 and all(e["baseline"] for e in evs_inv)
    prev_inv = copy.deepcopy(vals_inv)
    vals_inv[0] = ValueError("temporary adapter error")
    ns_inv["_vnf_periodic_inventory_update"]()
    assert len(evs_inv) == 2 and ns_inv["_vnf_cmd_get_stats"]("get_stats", {})["reason"] == "observation_unavailable"
    vals_inv[:] = prev_inv
    vals_inv[1]["health"] = 17
    ns_inv["_vnf_periodic_inventory_update"]()
    assert build_wait_data(evs_inv[2:])["status"]["stats"] == [{"stat": "health", "value": 17, "delta": -3}]
    vals_inv[:] = [[], {}]
    ns_inv["_vnf_periodic_inventory_update"]()
    assert evs_inv[-2]["removed"] == [{"name": "Sword"}] and set(evs_inv[-1]["removed"]) == {"health", "nullable"}

    inv_m = [{"name": "Sword", ("unsupported",): "ignored", "stats": {"damage": 4}}]
    sts_m = {"health": 12, ("unsupported",): 1, "skills": {"sword": 2, (1, 2): 3}}
    ns_cp = load_shim_functions("_vnf_capture_inventory_stats", namespace={"_vnf_get_inventory_stats": lambda: (inv_m, sts_m), "_VNF_CONTROL_EXCEPTIONS": ()})
    cap_res = ns_cp["_vnf_capture_inventory_stats"]()
    sts_m["skills"]["sword"] = 99
    assert cap_res == ([{"name": "Sword", "stats": {"damage": 4}}], {"health": 12, "skills": {"sword": 2}})


def test_sor_markup_snapshot_pipeline_vnf_capture() -> None:
    import ast as py_ast
    from shim_spec_helpers import SHIM, function_node, parse_shim_python

    pipe_un = snapshot_pipeline()
    try:
        pipe_un.ns["_vnf_capture_inventory_stats"] = lambda: (None, None)
        res_un = pipe_un.scrape("owned", "Visible story", button=True)
        sts_un = [e for e in res_un["wire"] if e["type"] == "game_state"]
        assert sts_un and all("inventory" not in e and "stats" not in e and "_stats_ts" not in e for e in sts_un) and res_un["state"]["controls"]
    finally:
        pipe_un.p.bridge._durability.close()

    evs_df: list[Any] = []
    plr_df = NS(scrape_screens=False, scrape_visible_list=None, screenshot_size=(640, 360), enabled=True, shim_token="never returned")
    ns_df = load_shim_functions("_vnf_snapshot_config_defaults", "_vnf_cmd_get_defaults", namespace={"vnf_player": plr_df, "_vnf_client": NS(push_event=evs_df.append)})
    plr_df.scrape_screens, plr_df.scrape_visible_list = True, ["navigation", "owned_panel"]
    src_txt = SHIM.read_text(encoding="utf-8")
    assert src_txt.index("init 999 python:") < src_txt.index("_vnf_config_defaults = _vnf_snapshot_config_defaults()")
    tree_df = parse_shim_python()
    exec_shim_nodes([n for n in tree_df.body if isinstance(n, py_ast.Assign) and isinstance(n.value, py_ast.Call) and getattr(n.value.func, "id", None) == "_vnf_snapshot_config_defaults"], ns_df)
    plr_df.scrape_screens, plr_df.screenshot_size = False, None
    plr_df.scrape_visible_list.append("later")
    ns_df["_vnf_cmd_get_defaults"]("get_defaults", {})
    assert evs_df[-1]["defaults"]["scrape_screens"] is True and evs_df[-1]["defaults"]["scrape_visible_list"] == ["navigation", "owned_panel"] and "shim_token" not in evs_df[-1]["defaults"]

    for rsn_tl in ("load", "rollback", "start"):
        ns_tl = load_shim_functions("_vnf_reset_timeline_state", namespace={"_vnf_label_history": (("garden", 1.0),), "_vnf_clear_active_request": lambda: None})
        ns_tl["_vnf_runtime"].last_say_text = "Old"
        ns_tl["_vnf_reset_timeline_state"](rsn_tl)
        assert ns_tl["_vnf_label_history"] == (("garden", 1.0),) and ns_tl["_vnf_runtime"].last_say_text is None
    assert not any(isinstance(n, py_ast.Name) and n.id == "_vnf_last_what" for n in py_ast.walk(tree_df))
    assert any(isinstance(n, py_ast.Attribute) and n.attr == "last_say_text" and isinstance(n.ctx, py_ast.Store) for n in py_ast.walk(function_node(tree_df, "_vnf_character_callback")))
    for pnl in ("save", "load", "preferences", "about", "help"):
        pg = NS(screen_name=(pnl,))
        ns_dc = load_shim_functions("_vnf_detect_context", namespace={"renpy": NS(store=NS(main_menu=True), exports=NS(get_screen=lambda nm, _p=pg, _n=pnl: _p if nm in ("menu", _n) else None, can_rollback=lambda: True), loadsave=NS(list_slots=lambda: [])), "vnf_player": NS(enabled=True, debug=False), "_vnf_time": NS(time=lambda: 0)})
        assert ns_dc["_vnf_detect_context"](snapshot_only=True)["available_commands"] == ["return", "save", "load", "quit"]


def test_sor_multiline_join_mlin_load_shim() -> None:
    from shim_spec_helpers import SHIM, parse_shim_python
    class _MlIn:
        def __init__(self, ln: int) -> None:
            self.content, self.caret_pos, self.old_caret_pos, self.editable, self.multiline, self.length = "", 0, 0, True, True, ln
            self.allow = self.exclude = None

        def update_text(self, nc: str, _ed: bool, check_size: bool = False) -> None:
            if nc != self.content:
                self.content = nc

    for tgt_s, ln_s in (("\na", 1), ("ab\nc", 2), ("a\nb", 3), ("ab\ncd", 1), ("a\n\nbc", 2), ("\n\n", 1)):
        exp_ml = "".join(ch for i, ch in enumerate(tgt_s) if ch == "\n" or sum(1 for c in tgt_s[:i] if c != "\n") + tgt_s[:i].count("\n") < ln_s)
        nat_c = ""
        for ch in tgt_s:
            if ch == "\n" or len(nat_c) + 1 <= ln_s:
                nat_c += ch
        for prog in (False, True):
            w_ml = _MlIn(ln_s)
            ns_ml = load_shim_functions("_vnf_show_input_text", "_vnf_constrain_input_text", namespace={"_vnf_find_input_widget": lambda _w=w_ml: _w, "_vnf_synthetic_input_req": None, "_vnf_request": NS(input_delivery={"accepted": True}), "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS()))})
            ns_ml["_vnf_input_observation_current"] = lambda: True
            for tk in ([tgt_s[:n] for n in range(1, len(tgt_s) + 1)] if prog else [tgt_s]):
                assert ns_ml["_vnf_show_input_text"](tk) is True
            assert w_ml.content == nat_c

    def _noted_reload(ver: tuple[int, ...], rsave: bool) -> Any:
        rt_r = NS(_vnf_gameplay_seen=True, _vnf_story_observed=2, _vnf_agent_title_return=False)
        ns_r = load_shim_functions("_vnf_note_utter_restart_return", namespace={"_vnf_runtime": rt_r, "renpy": NS(session={}, version_tuple=ver, can_load=lambda nm: rsave and nm == "_reload-1")})
        ns_r["_vnf_note_utter_restart_return"]()
        return rt_r.utter_restart_return

    for v_old in ((6, 99, 12, 4, 0), (7, 4, 11, 0)):
        assert _noted_reload(v_old, True) is None and _noted_reload(v_old, False) == (2, False)
    for v_new in ((7, 5, 2, 0), (8, 5, 2, 0)):
        assert _noted_reload(v_new, True) == (2, False)

    assert "init 999 python:\n\n    _vnf_reassert_label_callbacks()" in SHIM.read_text(encoding="utf-8")
    for g_fails in (False, True):
        cls_cb, lgs_cb = [], []
        cfg_cb = NS(label_callback=None)
        ns_cb = load_shim_functions("_vnf_register_label_callback", "_vnf_reassert_label_callbacks", namespace={"renpy": NS(config=cfg_cb), "vnf_player": NS(enabled=True), "_vnf_runtime": NS(), "_VNF_NATIVE_LIST_TYPE": list, "_vnf_log": lgs_cb.append, "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str})
        ns_cb["_vnf_register_label_callback"](lambda *_a: (cls_cb.append("shim"), (_ for _ in ()).throw(ValueError("shim failed"))))
        ns_cb["_vnf_register_label_callback"](lambda *_a: cls_cb.append("mod"))
        cfg_cb.label_callback = lambda *_a, _f=g_fails: (cls_cb.append("game"), (_ for _ in ()).throw(ValueError("game failed")) if _f else None)
        ns_cb["_vnf_reassert_label_callbacks"]()
        ns_cb["_vnf_reassert_label_callbacks"]()
        if g_fails:
            with pytest.raises(ValueError, match="game failed"):
                cfg_cb.label_callback("start", False)
        else:
            cfg_cb.label_callback("start", False)
        assert cls_cb == ["shim", "mod", "game"] and len(lgs_cb) == 1

    cls_sb: list[Any] = []
    quit_exc = type("Quit", (Exception,), {})
    ns_sb = load_shim_functions("_vnf_apply_initial_save_slot", namespace={"vnf_player": NS(enabled=True, save_slot="run1", _launch_file={"launch_id": "ours"}), "_vnf_apply_save_slot": lambda _s: (_ for _ in ()).throw(ValueError("collides with 'Run1'")), "_vnf_text": str, "_vnf_log": lambda t: cls_sb.append(("log", t)), "_vnf_record_launch_registration": lambda *a, **k: cls_sb.append(("receipt", a, k)), "renpy": NS(quit=lambda: (cls_sb.append("quit"), (_ for _ in ()).throw(quit_exc())))})
    with pytest.raises(quit_exc):
        ns_sb["_vnf_apply_initial_save_slot"]()
    assert cls_sb[0][0] == "receipt" and cls_sb[0][1][1] == "failed" and "Run1" in cls_sb[0][2]["reason"] and cls_sb[-1] == "quit"


def test_sor_multiline_load_shim_functions_throw() -> None:
    lgs_ee: list[Any] = []
    ns_ee = load_shim_functions("_vnf_engine_entry", namespace={"_vnf_time_module": NS(time=lambda: 1), "_vnf_log": lgs_ee.append, "_VNF_CONTROL_EXCEPTIONS": ()})
    fn1, fn2 = (lambda: (_ for _ in ()).throw(ValueError("obs"))), (lambda: (_ for _ in ()).throw(ValueError("obs")))
    for cb in (fn1, fn2, fn1, fn2):
        ns_ee["_vnf_engine_entry"](cb)
    assert len(lgs_ee) == 2

    for app_f in (False, True):
        evs_pr: list[Any] = []
        ns_pr = load_shim_functions("_vnf_fail_pre_resolve", namespace={"_vnf_request": NS(action_nonce="owned", choice_attempt={"setup_applied": app_f}), "_vnf_preresolve": NS(steps=[], reset=lambda: None), "_vnf_unblock_mouse": lambda: None, "_VNFRequestState": NS(POLLING="polling"), "_vnf_client": NS(push_event=evs_pr.append)})
        ns_pr["_vnf_fail_pre_resolve"]("Covered", reason="control_unavailable")
        assert evs_pr[0]["reason"] == ("setup_applied_choice_unreachable" if app_f else "control_unavailable")


def test_sor_scroll_nvl_choice_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins
    import itertools
    from shim_spec_helpers import (
        Button,
        Return,
        arm_nvl_choice,
        binding_revision_surface,
        legacy_input_fixture,
        nvl_choice_scroll_pipeline,
        request_mode_fixture,
        scroll_nvl_choice,
    )

    for fail_m in ("no_draw", "crop", "exception"):
        p_sc = nvl_choice_scroll_pipeline()
        arm_nvl_choice(p_sc)
        scroll_nvl_choice(p_sc)
        fls: list[Any] = []
        p_sc.ns["_vnf_report_pending_choice"] = lambda *a, **kw: fls.append((a, kw))
        if fail_m == "no_draw":
            p_sc.ns["_vnf_focus_snapshot_is_current"] = lambda: False
        elif fail_m == "exception":
            p_sc.ns["_vnf_screen_input_snapshot"] = lambda: (_ for _ in ()).throw(RuntimeError("bad focus"))
        else:
            tgt_b = Button("cropped", Return("selected-native-value"))
            p_sc.ns["_vnf_runtime"].action_binding_types = {(False, id(Return)): (Return, "Return")}
            p_sc.ns["renpy"].display.focus.focus_list.append(NS(widget=tgt_b))
            p_sc.ns["renpy"].display.render.screen_render = Render()
            p_sc.ns["_vnf_current_menu_context"][0]["native_input"] = (1, 1, p_sc.context[0], 1, (tgt_b.action,), None)
        p_sc.ns["_vnf_finish_observation"]()
        if fail_m != "exception":
            assert not fls and p_sc.ns["_vnf_request"].scroll_claim is not None
            p_sc.clock[0] = p_sc.ns["_vnf_request"].obs_deadline + 1
            p_sc.ns["_vnf_finish_observation"]()
        assert len(fls) == 1 and fls[0][1]["reason"] == "control_unavailable" and p_sc.ns["_vnf_request"].scroll_claim is None

    lgs_m, cls_m = [], []
    ns_m = load_shim_functions("_vnf_execute_pending_command", namespace={"vnf_player": NS(enabled=True), "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_pending_command_box": [{"name": "after_input_text", "args": {"text": "private-pin"}}], "_vnf_client": NS(has_pending_critical_events=lambda: False, push_event=lambda *_a: None), "_vnf_command_handlers": {"after_input_text": lambda *a: cls_m.append(a)}, "_vnf_command_result_cache": {}, "_vnf_command_causal_boundaries": {}, "_vnf_command_refusal": lambda _n: None, "_vnf_flow_command_refusal": lambda *_a: None, "_vnf_log": lgs_m.append})
    ns_m["_vnf_execute_pending_command"]()
    assert cls_m[0][1]["text"] == "private-pin" and "private-pin" not in repr(lgs_m) and "<masked>" in repr(lgs_m)

    real_imp = builtins.__import__
    ns_col = load_shim_functions("_vnf_save_name_collision", namespace={"renpy": NS(loadsave=NS(location=None), list_slots=lambda: ["1-A"])})
    with monkeypatch.context() as mp:
        mp.setattr(builtins, "__import__", lambda nm, *a, **k: (_ for _ in ()).throw(ImportError("SDK6")) if nm == "unicodedata" else real_imp(nm, *a, **k))
        assert ns_col["_vnf_save_name_collision"]("1-a", ["1-A"], object()) == "1-A"

    e_br, *_ = binding_revision_surface()
    try:
        for lbls in itertools.permutations(["X", "X", "X#2"]):
            rows_b = [{"source": "button", "label": lb, "screen": "inventory", "index": i + 1, "type": "button", "disabled": False} for i, lb in enumerate(lbls)]
            assert len({r["id"] for r in e_br.ns["_vnf_build_interactions"](rows_b, set_global=False)}) == 3
    finally:
        e_br.p.bridge._durability.close()


def test_sor_scroll_legacy_input_fixture_vnf(monkeypatch: pytest.MonkeyPatch) -> None:
    import ast as py_ast
    from shim_spec_helpers import (
        Button,
        Return,
        arm_nvl_choice,
        binding_revision_surface,
        legacy_input_fixture,
        nvl_choice_scroll_pipeline,
        request_mode_fixture,
        scroll_nvl_choice,
    )
    from shim_spec_helpers import parse_shim_python

    for pres in (False, True):
        ns_li, req_li, old_w, evs_li, cls_li, st_li, _ = legacy_input_fixture(changed=True)
        ow_li = ns_li["_vnf_screen_input_owner"][0]
        ns_li["_vnf_screen_input_widget"][0] = old_w
        ow_li.child = old_w if pres else type(old_w)(length=4, changed=lambda _v: pytest.fail("Retargeted"))
        ns_li["renpy"].display.screen.get_displayable = lambda *_a, _ow=ow_li, **_k: _ow.child
        req_li.obs_target = "Alexandra"
        ns_li["_vnf_finish_observation"]()
        assert st_li == ({"name": "Alex"} if pres else {}) and not cls_li and bool(evs_li and evs_li[0].get("success")) is pres

    for knd in ("choice", "input"):
        ns_rm, _, _, ow_rm, clk_rm, evs_rm, _, _ = request_mode_fixture(monkeypatch, knd)
        clk_rm[0] = 103
        assert ns_rm["_vnf_publish_polled_action"](ow_rm, {"index": 1, "text": "answer"}, 103)
        ns_rm["_vnf_collect_request_poll"]()
        assert ns_rm["_vnf_request"].received_action is not None and evs_rm == []

    for sc_v in (125, 250, 1000):
        assert load_shim_functions("_vnf_compute_afm_time", namespace={"renpy": NS(config=NS(afm_characters=sc_v)), "vnf_player": NS(reading_cps=25)})["_vnf_compute_afm_time"]() == sc_v // 25

    mod_b = parse_shim_python()
    ns_rs = load_shim_functions("_vnf_add_command_handler", "_vnf_command_refusal", namespace={"_vnf_command_handlers": {}, "_vnf_command_capabilities": {}, "_vnf_command_causal_boundaries": {}})
    exec_shim_nodes([n for n in mod_b.body if isinstance(n, py_ast.Assign) and any(isinstance(t, py_ast.Name) and t.id in ("_VNF_BUILTIN_COMMANDS", "_VNF_BUILTIN_COMMAND_NAMES", "_vnf_reserved_commands") for t in n.targets)], ns_rs)
    for b_nm in ("resync", "progress", "set_save_slot", "dump_tree", "debug_crash", "act", "save"):
        assert ns_rs["_vnf_add_command_handler"](b_nm, lambda *_a: "adapter") is False and b_nm not in ns_rs["_vnf_command_handlers"]
        core_fn = lambda *_a: "core"
        ns_rs["_vnf_cmd_" + b_nm] = core_fn
        reg_nd = next(n for n in mod_b.body if isinstance(n, py_ast.Expr) and isinstance(n.value, py_ast.Call) and isinstance(n.value.func, py_ast.Name) and n.value.func.id == "_vnf_add_command_handler" and n.value.args[0].value == b_nm)
        exec_shim_nodes([reg_nd], ns_rs)
        assert ns_rs["_vnf_command_handlers"][b_nm] is core_fn and ns_rs["_vnf_add_command_handler"](b_nm, lambda *_a: "replacement") is False
    assert "launch-only" in ns_rs["_vnf_command_refusal"]("set_save_slot") and "debug marker" in ns_rs["_vnf_command_refusal"]("debug_crash")


def test_sor_python_display_say_nesting_interpolation_and_empty_window_dedup() -> None:
    import re
    from shim_spec_helpers import _FakeMenuNode, _FakeSayNode, _character_callback_env

    for eng_v in ((6, 99, 12), (7, 5, 2), (8, 5, 2)):
        cb, pushed = _character_callback_env(node=_FakeSayNode(), last_say_who="stale", last_say_what="Previous line", engine_version=eng_v)
        ns = load_shim_functions("_vnf_wrap_display_say", namespace=cb.__globals__)
        say = ns["_vnf_wrap_display_say"](lambda _who, what, interact=True, _cb=cb, _v=eng_v: _cb("begin", interact, type="say", **({"what": what} if _v[0] >= 8 else {})))
        say("Eileen", "Welcome to the library.")
        say("Lucy", "Psst -- over here!")
        say(None, "The door closes.")
        say("Lucy", "")
        assert [(e.get("character"), e["text"]) for e in pushed] == [("Eileen", "Welcome to the library."), ("Lucy", "Psst -- over here!"), (None, "The door closes."), ("Lucy", "")]
        assert ns["_vnf_runtime"].display_say_payload is None

    cb_n, pushed_n = _character_callback_env(node=_FakeSayNode(), last_say_who="stale", last_say_what="Previous")
    ns_n = load_shim_functions("_vnf_wrap_display_say", namespace=cb_n.__globals__)
    njump = type("NativeJump", (BaseException,), {})
    say_ref: list[Any] = []

    def _eng_n(who: Any, what: str) -> str:
        cb_n("begin", True, type="say")
        if who == "Outer":
            say_ref[0]("Inner", "Nested line")
            assert ns_n["_vnf_runtime"].display_say_payload == (who, what)
            raise njump()
        return "engine-result"

    say_n = ns_n["_vnf_wrap_display_say"](_eng_n)
    say_ref.append(say_n)
    with pytest.raises(njump):
        say_n("Outer", "Outer line")
    assert ns_n["_vnf_runtime"].display_say_payload is None and [(e["character"], e["text"]) for e in pushed_n] == [("Outer", "Outer line"), ("Inner", "Nested line")] and say_n("Later", "Later line") == "engine-result"

    cb_i, pushed_i = _character_callback_env(node=_FakeSayNode(), last_say_who="stale", last_say_what="Previous")
    ns_i = load_shim_functions("_vnf_wrap_display_say", namespace=cb_i.__globals__)
    cb_i.__globals__["_vnf_substitute"] = lambda txt: txt.replace("[secret]", "REPLACED")
    ns_i["_vnf_wrap_display_say"](lambda *_a: cb_i("begin", True, type="say"))("[secret]", "Use [secret]")
    assert [(e["character"], e["text"]) for e in pushed_i] == [("[secret]", "Use [secret]")]

    ns_nvl = load_shim_functions("_vnf_nvl_entry_event", namespace={"renpy": NS(text=NS(extras=NS(filter_text_tags=lambda t, **_k: re.sub(r"\{[^}]*\}", "", t)))), "_vnf_text": str, "_vnf_character_display_name_state": lambda w: (w, True), "_vnf_time": NS(time=lambda: 1), "basestring": str, "_vnf_clean_event_text": lambda t: t.replace("[secret]", "REPLACED")})
    assert ns_nvl["_vnf_nvl_entry_event"]((None, "Use [secret]"))["text"] == "Use [secret]"

    for ver_e in ((6, 99, 12), (7, 5, 2), (8, 5, 2)):
        for dec in ("{i}{/i}", '""'):
            for hk in ("empty_window", "choice_empty_window"):
                cb_e, pushed_e, st_e = _character_callback_env(node=_FakeSayNode(), last_say_who="s", last_say_what="Morning", engine_version=ver_e, return_state=True)
                ns_e = load_shim_functions("_vnf_wrap_display_say", "_vnf_wrap_empty_window", "_vnf_install_empty_window_guards", namespace=cb_e.__globals__)
                ns_e["_vnf_sys_mod"] = NS(_vnf_patch_originals={})
                say_e = ns_e["_vnf_wrap_display_say"](lambda _w, wt, interact=True, _c=cb_e: _c("begin", interact, type="say", what=wt))
                cfg_e = ns_e["renpy"].config = NS()
                setattr(cfg_e, hk, lambda *_a, _s=say_e, _d=dec, **_k: _s(None, _d, interact=False))
                ns_e["_vnf_install_empty_window_guards"]()
                inst = getattr(cfg_e, hk)
                ns_e["_vnf_install_empty_window_guards"]()
                assert getattr(cfg_e, hk) is inst
                say_e("Sayori", "Morning")
                inst()
                st_e.node = _FakeMenuNode()
                say_e("Sayori", "Morning", interact=False)
                assert [(e.get("character"), e["text"]) for e in pushed_e] == [("Sayori", "Morning")] and ns_e["_vnf_runtime"].drawing_empty_window is False
                st_e.node = _FakeSayNode()
                say_e(None, '""')
                assert pushed_e[-1]["text"] == '""'

    ns_uw = load_shim_functions("_vnf_wrap_empty_window", namespace={"_vnf_runtime": NS(), "vnf_player": NS(enabled=True)})
    nexit = type("NativeExit", (BaseException,), {})
    wr_in = ns_uw["_vnf_wrap_empty_window"](lambda: (assert_true := ns_uw["_vnf_runtime"].drawing_empty_window) and (_ for _ in ()).throw(nexit()))
    assert ns_uw["_vnf_wrap_empty_window"](lambda: (pytest.raises(nexit, wr_in), ns_uw["_vnf_runtime"].drawing_empty_window and 42)[1])() == 42 and ns_uw["_vnf_runtime"].drawing_empty_window is False


def test_sor_public_state_progress_retention_and_empty_window_say_dedup() -> None:
    from shim_spec_helpers import _FakeMenuNode, _FakeSayNode, _character_callback_env
    from vnflight.format import build_state_data

    pipe_pr = snapshot_pipeline()
    try:
        pipe_pr.p.bridge.push_event({"type": "context", "context": "in_game"})
        pipe_pr.say("Owned story begins.")
        vals_pr: list[Any] = [[{"name": "Sword"}], {"health": 20}]
        pipe_pr.ns["_vnf_capture_inventory_stats"] = lambda: tuple(vals_pr)
        pipe_pr.scrape("owned", "Baseline")
        base_st = build_state_data(pipe_pr.reader.state())
        assert base_st["inventory"] == ["Sword"] and base_st["stats"] == {"health": 20}
        pipe_pr.p.bridge.push_event({"type": "stats_update", "stats": {"health": 20}})
        vals_pr[:] = [None, None]
        pipe_pr.scrape("owned", "Observation failed")
        fail_st = build_state_data(pipe_pr.reader.state())
        assert fail_st["inventory"] == ["Sword"] and fail_st["stats"] == {"health": 20}
        vals_pr[:] = [[], {}]
        pipe_pr.scrape("owned", "Valid empty sample")
        emp_st = build_state_data(pipe_pr.reader.state())
        assert not emp_st.get("inventory") and not emp_st.get("stats")
    finally:
        pipe_pr.p.bridge._durability.close()

    for ver_ew in ((6, 99, 12), (7, 5, 2), (8, 5, 2)):
        cb_ew, psh_ew, st_ew = _character_callback_env(node=_FakeSayNode(), last_say_who="s", last_say_what="Morning", engine_version=ver_ew, return_state=True)
        ns_ew = load_shim_functions("_vnf_wrap_display_say", namespace=cb_ew.__globals__)
        say_ew = ns_ew["_vnf_wrap_display_say"](lambda _w, wt, interact=True, _c=cb_ew: _c("begin", interact, type="say", what=wt))
        say_ew("Sayori", "Morning")
        say_ew(None, "", interact=False)
        st_ew.node = _FakeMenuNode()
        say_ew("Sayori", "Morning", interact=False)
        assert [(e.get("character"), e["text"]) for e in psh_ew] == [("Sayori", "Morning")]


def test_sor_character_callback_raw_fallback_nvl_and_user_initiated_branches() -> None:
    from shim_spec_helpers import _FakeCharacter, _FakeMenuNode, _FakeSayNode, _character_callback_env

    logs_cb: list[str] = []
    nvl_kind_char = NS(mode="adv", display_args=None, kind=NS(name="nvl_narrator"))
    alt_speaker = NS(name="{alt}AltHero{/alt}", display_args={"type": "say"}, kind=None)
    cb_r, psh_r, st_r = _character_callback_env(
        node=_FakeSayNode(), last_say_who="nvl_c", last_say_what="Fallback NVL",
        characters={"nvl_c": _FakeCharacter("NVLHero", kind="nvl"), "kind_c": nvl_kind_char, "plain_c": NS(display_args=None, kind=None)},
        return_state=True,
    )
    g_r = cb_r.__globals__
    g_r["_vnf_log"] = logs_cb.append
    ctx_live = NS(current=("script", 1))
    g_r["renpy"].game.context = lambda: ctx_live
    rt_r = g_r["_vnf_runtime"]
    rt_r.timeline_serial = 4
    rt_r.say_owner = {"context": ctx_live, "interactive": True, "shown": True, "shown_serial": 0}
    cb_r("begin", True)
    assert psh_r[-1]["mode"] == "nvl" and psh_r[-1]["text"] == "Fallback NVL" and any(l.startswith("[NVL] ") for l in logs_cb)
    assert rt_r.say_owner["pacing_text"] == "Fallback NVL" and "visual_story" not in rt_r.say_owner

    rt_r.say_owner = {"context": object(), "interactive": True, "shown": True, "shown_serial": 0}
    st_r.last_say_who, st_r.last_say_what = "kind_c", "Kind NVL"
    cb_r("begin", True, what="")
    assert psh_r[-1]["mode"] == "nvl" and "pacing_text" not in rt_r.say_owner

    g_r["renpy"].store._mode = "nvl"
    st_r.last_say_who, st_r.last_say_what = "plain_c", "Store mode NVL"
    cb_r("begin", True)
    assert psh_r[-1]["mode"] == "nvl"
    g_r["renpy"].store._mode = "adv"
    st_r.last_say_who, st_r.last_say_what = alt_speaker, "Alt line"
    g_r["_vnf_character_display_name"] = lambda _w: ""
    rt_r.say_owner = {"context": ctx_live, "interactive": True, "shown": True, "shown_serial": 0}
    g_r["_vnf_publish_story_event"] = lambda ev, _fp=None, **kw: (ev.update(story_id="s-1", append_text="Alt line"), psh_r.append(ev))
    g_r["_vnf_extend_delta"] = lambda _cw, _wn: " delta"
    rt_r._vnf_last_visible_scrape_hash = "keep-on-interact"
    cb_r("begin", True)
    assert psh_r[-1]["character"] == "AltHero" and rt_r.last_say_text == " delta" and rt_r.say_owner["visual_story"] == (4, "s-1") and rt_r._vnf_last_visible_scrape_hash == "keep-on-interact"
    g_r["_vnf_publish_story_event"] = lambda ev, _fp=None, **kw: (ev.update(story_id="s-2", append_text=""), psh_r.append(ev))
    rt_r.say_owner.pop("visual_story", None)
    cb_r("begin", False, what="Auto line")
    assert "visual_story" not in rt_r.say_owner and rt_r._vnf_last_visible_scrape_hash is None

    g_r["_vnf_extend_delta"] = lambda _cw, _wn: None
    st_r.node = _FakeMenuNode()
    st_r.last_say_who, st_r.last_say_what = "nvl_c", "Stale"
    cb_r("begin", False, type="say", what="Caption prompt")
    assert st_r.pending_menu_caption[0]["menu_caption"] is True and st_r.pending_menu_caption[0]["type"] == "narration"

    st_r.node = _FakeSayNode()
    g_r["_vnf_mouse"].is_user_active = lambda: True
    for clk_v, last_t, adv_f, afm_f, exp_u in ((12.0, 10.0, False, False, True), (11.0, 10.0, False, False, False), (12.0, None, False, False, False), (12.0, 10.0, True, False, False), (12.0, 10.0, False, True, False)):
        g_r["_vnf_clock"] = lambda _c=clk_v: _c
        rt_r._vnf_last_shim_action_time = last_t
        g_r["_vnf_take_shim_advance"] = lambda _a=adv_f: _a
        g_r["_vnf_native_afm_plays"] = lambda _af=afm_f: _af
        cb_r("begin", True, type="say", what=f"U-{clk_v}-{last_t}-{adv_f}-{afm_f}")
        assert bool(psh_r[-1].get("user_initiated")) is exp_u

    for ver_p, exp_n in (((6, 99, 12), 0), ((6, 99, 13), 1), ((), 1)):
        cb_p, psh_p, st_p = _character_callback_env(node=_FakeSayNode(), last_say_who=None, last_say_what="Pre", prepublished=[("boundary", 1, None, "Pre")], engine_version=ver_p, return_state=True)
        cb_p("begin", True, type="nvl", what="Pre")
        assert psh_p == [] and len(st_p.nvl_occurrences) == exp_n


def test_sor_names_setting_none_and_empty_transient_layer_return_none() -> None:
    validate = load_shim_functions("_vnf_validate_setting", "_vnf_setting_schema")["_vnf_validate_setting"]
    assert validate("scrape_visible_list", None) is None
    assert validate("scrape_visible_list", ("hud", "map")) == ["hud", "map"]

    layers: dict[str, list[Any]] = {"transient": [NS(tag="choice", displayable=object())]}
    ns_tr = load_shim_functions(
        "_vnf_transient_text",
        namespace={
            "_vnf_called_screen_owner": lambda: None,
            "renpy": NS(
                config=NS(transient_layers=("transient",)),
                exports=NS(current_interact_type=lambda: "misc"),
                game=NS(
                    interface=NS(trans_pause=False),
                    context=lambda: NS(interacting=True, scene_lists=NS(layers=layers)),
                ),
            ),
        },
    )
    assert ns_tr["_vnf_transient_text"]() is None
    layers["transient"] = []
    assert ns_tr["_vnf_transient_text"]() is None


def _prompt_pipeline(awaited: Any) -> Any:
    from screen_snapshot_helpers import snapshot_pipeline

    s = snapshot_pipeline()
    s.ns["_vnf_called_screen_owner"] = lambda **_kw: awaited
    return s


def _screen_text_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in result["wire"] if e["type"] == "screen_text"]


def test_sor_prompt_body_due_tags_called_screen_transcript_and_frame_dims() -> None:
    import ast
    from shim_spec_helpers import function_node, parse_shim_python
    prompt_pipeline, screen_text_rows = _prompt_pipeline, _screen_text_rows

    due_fn = load_shim_functions("_vnf_prompt_body_due_tags")["_vnf_prompt_body_due_tags"]

    def _due(tags: list[str], rows: list[dict[str, Any]], shown: list[Any], showing: list[Any], action: tuple[int, bool] = (0, True)) -> set[str]:
        serial, drawn = action
        return due_fn(tags, rows, shown, showing=lambda _t: showing[0], drawn=serial if drawn else serial - 1, context=(None, None))

    shown_q, call_q = [], [object()]
    row_q = {"_tag": "owned_q", "texts": ["Alpha?"]}
    assert _due(["owned_q"], [row_q], shown_q, call_q) == {"owned_q"}
    call_q[0], row_q["texts"] = object(), ["Beta?"]
    assert _due(["owned_q"], [row_q], shown_q, call_q) == {"owned_q"} and _due(["owned_q"], [row_q], shown_q, call_q) == set()

    shown_l, call_l = [], [object()]
    row_l = {"_tag": "owned_letter", "texts": ["Page one. 10:00"]}
    assert _due(["owned_letter"], [row_l], shown_l, call_l) == {"owned_letter"}
    row_l["texts"] = ["Page one. 10:01"]
    assert _due(["owned_letter"], [row_l], shown_l, call_l) == set()
    assert _due(["owned_letter"], [row_l], shown_l, call_l, action=(1, False)) == set()
    row_l["texts"] = ["Page two. 10:01"]
    assert _due(["owned_letter"], [row_l], shown_l, call_l, action=(1, True)) == {"owned_letter"}
    row_l["texts"] = ["Page two. 10:02"]
    assert _due(["owned_letter"], [row_l], shown_l, call_l, action=(1, True)) == set()
    assert _due(["owned_letter"], [row_l], shown_l, call_l, action=(2, True)) == set()
    row_l["texts"] = ["Page two. 10:04"]
    assert _due(["owned_letter"], [row_l], shown_l, call_l, action=(3, False)) == set()
    row_l["texts"] = ["Page three. 10:04"]
    assert _due(["owned_letter"], [row_l], shown_l, call_l, action=(3, True)) == {"owned_letter"}

    for modal in (False, True):
        sp = prompt_pipeline("owned_q")
        try:
            b_box = [object()]
            sp.ns["_vnf_called_screen_owner"] = lambda binding_=False, _b=b_box, **kw: _b[0] if (binding_ or kw.get("binding")) else "owned_q"
            r1 = sp.scrape("owned_q", text="Owned alpha?", modal=modal, button=True)
            assert [r["texts"] for r in screen_text_rows(r1)] == [["Owned alpha?"]]
            b_box[0] = object()
            r2 = sp.scrape("owned_q", text="Owned beta?", modal=modal, button=True)
            assert [r["texts"] for r in screen_text_rows(r2)] == [["Owned beta?"]] and r2["wait"]["story"][-1]["text"] == "Owned beta?"
            b_box[0] = object()
            assert not screen_text_rows(sp.scrape("owned_q", text="Owned beta?", modal=modal, button=True))
        finally:
            sp.p.bridge._durability.close()

    sp_pg = prompt_pipeline("owned_letter")
    try:
        b_pg = [object()]
        sp_pg.ns["_vnf_called_screen_owner"] = lambda binding_=False, **kw: b_pg[0] if (binding_ or kw.get("binding")) else "owned_letter"
        rt_pg = sp_pg.ns["_vnf_runtime"]
        rt_pg.drag_frame_serial, rt_pg.click_render_pending = 5, None
        sp_pg.ns["_vnf_native_pending"] = lambda *_k: False
        assert [r["texts"] for r in screen_text_rows(sp_pg.scrape("owned_letter", text="Owned page one.", modal=True, button=True))] == [["Owned page one."]]
        load_shim_functions("_vnf_note_prompt_action", namespace=sp_pg.ns)["_vnf_note_prompt_action"]()
        load_shim_functions("_vnf_note_interact_core", namespace=sp_pg.ns)["_vnf_note_interact_core"]()
        rt_pg.drag_frame_serial = 6
        assert [r["texts"] for r in screen_text_rows(sp_pg.scrape("owned_letter", text="Owned page two.", modal=True, button=True))] == [["Owned page two."]]
        assert not screen_text_rows(sp_pg.scrape("owned_letter", text="Owned page two!", modal=True, button=True))
    finally:
        sp_pg.p.bridge._durability.close()

    mod_tree = parse_shim_python()
    for fn_name in ("_vnf_run_agent_action", "_vnf_cmd_drag"):
        assert any(isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_vnf_note_prompt_action" for n in ast.walk(function_node(mod_tree, fn_name)))
    assert load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()["runtime"]["prompt_action"] == ("process", None)
    dims = load_shim_functions("_vnf_frame_dims")["_vnf_frame_dims"]
    assert dims((1280, 720), (1920, 1080)) == (1280, 720) and dims((1280, 720), (1920, 360)) == (640, 360)
    for py2_fn in ("_vnf_prompt_showing", "_vnf_note_prompt_action", "_vnf_prompt_drawn_action", "_vnf_prompt_body_due_tags", "_vnf_legacy_screenshot_bytes"):
        assert not [n for n in ast.walk(function_node(mod_tree, py2_fn)) if isinstance(n, ast.JoinedStr)]


def _build_direct_pause_harness() -> tuple[Any, ...]:
    from shim_spec_helpers import Button, Container, Return, Text

    class _Jump:
        def __init__(self, label: str) -> None:
            self.label = label

        def __call__(self) -> None:
            raise RuntimeError("owned jump")

    class _Call(_Jump):
        pass

    class _Curry:
        def __init__(self, callable_: Any, *args: Any) -> None:
            self.callable, self.args, self.kwargs = callable_, args, {}

    class _Fn(_Curry):
        pass

    def _owned_jumps(_label: str) -> None:
        raise RuntimeError("owned ui.jumps")

    def _owned_call(_label: str, *_args: Any) -> None:
        raise RuntimeError("owned renpy.call")

    def _start(s: Any, kind: str, called: str | None = None, with_transition: bool = False) -> None:
        s.called[0] = called
        s.ns["renpy"].exports.current_interact_type = lambda: kind
        s.ns["renpy"].game.interface.trans_pause = with_transition
        s.p.contexts[-1].interacting = True
        load_shim_functions("_vnf_note_interaction_start", namespace=s.ns)["_vnf_note_interaction_start"]()

    def _scrape(s: Any) -> tuple[list[Any], dict[str, Any]]:
        post = len(s.wire)
        s.ns["_vnf_scrape_visible_screens"](force=True)
        rows = [r["texts"] for r in _screen_text_rows({"wire": s.wire[post:]})]
        return rows, s.p.bridge.get_state()["game_state"]

    def _pause(s: Any, timed: bool = False, hard: bool = False) -> None:
        s.ns["_vnf_runtime"].pause_scopes[:] = [{
            "context": s.p.contexts[-1],
            "source": "script" if timed else "bare",
            "hard": hard,
            "dismiss_pause": True,
            "resolved_delay": 2.0 if timed else None,
        }]
        _start(s, "pause")

    class _SayBehavior:
        def __init__(self, dismiss: tuple[str, ...] = ("dismiss",), allow_dismiss: Any = None) -> None:
            self.dismiss, self.allow_dismiss = list(dismiss), allow_dismiss

    class _GameSayBehavior(_SayBehavior):
        pass

    class _DismissBehavior:
        def __init__(self, keysym: str = "dismiss", action: Any = None, modal: bool = True) -> None:
            self.keysym, self.modal = keysym, modal
            self.action = Return(True) if action is None else action

    class _GameKeymap(dict):  # type: ignore[type-arg]
        lookups: list[Any] = []
        def __getitem__(self, name: Any) -> Any:
            self.lookups.append(name)
            return super().__getitem__(name)
        def __contains__(self, name: Any) -> bool:
            self.lookups.append(name)
            return super().__contains__(name)

    def _pipe() -> Any:
        s = _prompt_pipeline(None)
        s.called = [None]
        s.ns["_vnf_called_screen_owner"] = lambda **_kw: s.called[0]
        s.ns["renpy"].game.interface = type("Interface", (), {"trans_pause": False})()
        s.p.contexts[-1].info = NS()
        reg = s.ns["_vnf_runtime"].action_binding_types
        for cls, nm in ((_Jump, "Jump"), (_Call, "Call"), (_Curry, "Curry"), (_Fn, "Function")):
            reg[(False, id(cls))] = (cls, nm)
        reg[("control_flow",)] = [(_owned_jumps, "jump"), (_owned_call, "call")]
        s.ns["_vnf_runtime"].pause_scopes = []
        cfg = s.ns["renpy"].config
        cfg.keymap = {"dismiss": ["mouseup_1", "K_RETURN"], "dismiss_hard_pause": []}
        cfg.default_keymap, cfg.pad_bindings, cfg.map_pad_event = {}, {"pad_a_press": ["dismiss", "button_select"]}, None
        return s

    def _drawn(s: Any, *widgets: Any) -> None:
        beh, cfg = s.ns["renpy"].display.behavior, s.ns["renpy"].config
        beh.SayBehavior, beh.DismissBehavior, beh.event_cache = _SayBehavior, _DismissBehavior, {}
        def _comp(key: Any, kd: Any) -> str:
            if isinstance(key, (list, tuple)):
                return "(False)" if not key else "(" + " or ".join(_comp(k, kd) for k in key) + ")"
            for attr in ("keymap", "default_keymap"):
                mp = getattr(cfg, attr, None) or {}
                if key in mp:
                    return _comp(mp[key], kd)
            return "(False)" if (key is None or key.split("_")[0] in ("pad", "joy")) else "(ev.type == 1025)"
        beh.compile_event = _comp
        s.ns["renpy"].display.focus.focus_list[:] = [NS(widget=w, arg=None, x=0, y=0, w=0, h=0, screen=None) for w in widgets]

    def _direct(s: Any, act: Any, *widgets: Any) -> tuple[Any, Any]:
        _start(s, "say"); _scrape(s)
        s.p.screens["door"] = Container(Text("Owned which door?"), Button("Owned open", act))
        _drawn(s, *widgets); _start(s, "pause")
        return _scrape(s)

    return (_SayBehavior, _GameSayBehavior, _DismissBehavior, _GameKeymap, _pipe, _drawn, _direct, _start, _scrape, _pause, _Call, _Jump, Return, Container, Text, Button)


def test_sor_direct_pause_click_dismissal_and_unproven_consumer_guards() -> None:
    (_SayBehavior, _GameSayBehavior, _DismissBehavior, _GameKeymap, _pipe, _drawn, _direct, r17_start, r17_scrape, r19_pause, Call, Jump, Return, Container, Text, Button) = _build_direct_pause_harness()

    for act in (Jump("next"), Call("next"), Return("x")):
        rows, gs = _direct(_pipe(), act)
        assert rows == [["Owned which door?"]] and gs["awaited_screens"] == ["door"]

    for w in (_SayBehavior(), _DismissBehavior(), _DismissBehavior("K_ESCAPE")):
        for act, exp_aw in ((Jump("next"), False), (Call("next"), False), (Return("x"), True)):
            rows, gs = _direct(_pipe(), act, w)
            assert (gs.get("awaited_screens") == ["door"]) is exp_aw and rows == ([["Owned which door?"]] if exp_aw else [])

    veto_fn = lambda: (_ for _ in ()).throw(AssertionError("never run"))
    for uw in (
        _SayBehavior(dismiss=("dismiss_hard_pause",)), _DismissBehavior("dismiss_hard_pause"),
        _SayBehavior(allow_dismiss=veto_fn), _GameSayBehavior(),
        _DismissBehavior(action=veto_fn, modal=False), _DismissBehavior(action=veto_fn),
        _DismissBehavior(action=Jump("elsewhere")), _SayBehavior(allow_dismiss=lambda: False),
        _DismissBehavior(action=lambda: None, modal=False),
    ):
        rows, gs = _direct(_pipe(), Jump("next"), uw)
        assert rows == [["Owned which door?"]] and gs["awaited_screens"] == ["door"]

    s_hud = _pipe()
    s_hud.p.screens["hud"] = Container(Text("Owned gold 3"), Button("Owned map", Jump("map")))
    r17_start(s_hud, "say"); r17_scrape(s_hud); _drawn(s_hud); r17_start(s_hud, "pause")
    assert r17_scrape(s_hud)[0] == [] and "awaited_screens" not in r17_scrape(s_hud)[1]

    for timed in (False, True):
        sp = _pipe(); r17_start(sp, "say"); r17_scrape(sp)
        sp.p.screens["door"] = Container(Text("Owned which door?"), Button("Owned open", Jump("map")))
        _drawn(sp); r19_pause(sp, timed=timed)
        assert "awaited_screens" not in r17_scrape(sp)[1]


def test_sor_direct_pause_keymap_pad_bindings_and_untrusted_mapping_storage() -> None:
    (_SayBehavior, _GameSayBehavior, _DismissBehavior, _GameKeymap, _pipe, _drawn, _direct, _st, _sc, _pa, _Call, Jump, Return, _Co, _Te, _Bu) = _build_direct_pause_harness()

    for dis, exp_aw in (([], True), (["mouseup_1"], False), (["K_RETURN"], False)):
        for kind in ("say", "dismiss"):
            sk = _pipe()
            sk.ns["renpy"].config.keymap, sk.ns["renpy"].config.pad_bindings = {"dismiss": dis}, {}
            wk = _SayBehavior() if kind == "say" else _DismissBehavior(action=Return(True), modal=False)
            assert (_direct(sk, Jump("next"), wk)[1].get("awaited_screens") == ["door"]) is exp_aw

    for pb, mp_ev, exp_aw in (({"pad_a_press": ["dismiss"]}, None, False), ({"pad_a_press": ["button_select"]}, None, True), ({"pad_a_press": ["dismiss"]}, lambda _n: [], True)):
        spad = _pipe()
        spad.ns["renpy"].config.keymap, spad.ns["renpy"].config.pad_bindings, spad.ns["renpy"].config.map_pad_event = {"dismiss": ["pad_a_press"]}, pb, mp_ev
        assert (_direct(spad, Jump("next"), _SayBehavior())[1].get("awaited_screens") == ["door"]) is exp_aw

    sh1, sh2 = _pipe(), _pipe()
    sh2.ns["renpy"].config.keymap["dismiss_hard_pause"] = ["mouseup_1"]
    assert _direct(sh1, Jump("next"), _SayBehavior(dismiss=("dismiss_hard_pause",)))[1]["awaited_screens"] == ["door"]
    assert "awaited_screens" not in _direct(sh2, Jump("next"), _SayBehavior(dismiss=("dismiss_hard_pause",)))[1]

    for storage in ("keymap", "pad_bindings"):
        sg = _pipe()
        if storage == "keymap":
            sg.ns["renpy"].config.keymap = _GameKeymap(dismiss=["mouseup_1"])
        else:
            sg.ns["renpy"].config.keymap, sg.ns["renpy"].config.pad_bindings = {"dismiss": ["pad_a_press"]}, _GameKeymap(pad_a_press=["dismiss"])
        _GameKeymap.lookups[:] = []
        _, st_g = _direct(sg, Jump("next"), _DismissBehavior(action=Return(True), modal=False))
        assert _GameKeymap.lookups == [] and st_g.get("awaited_screens") == ["door"]


def test_sor_curried_render_tick_vnf() -> None:
    from sdk_action_bindings import install
    from shim_spec_helpers import TIMED_ENGINES as ENGINES, decision_timer, sdk_fixture
    def _curried(engine: str, kind: str) -> tuple[Any, Any]:
        def _jump(_label: Any) -> None:
            raise AssertionError("never called")

        def _call(_label: Any, *_a: Any, **_k: Any) -> None:
            raise AssertionError("never called")

        def _jumps(_label: Any, _tr: Any = None) -> None:
            raise AssertionError("never called")

        q = decision_timer(engine, mode="auto")
        q.ns["renpy"].exports = NS(jump=_jump, call=_call)
        q.ns["renpy"].ui = NS(_jumps=_jumps, _returns=lambda v: v)
        sdk = install(q.ns, sdk_fixture(engine))
        curry = sdk.Partial if hasattr(sdk, "Partial") else sdk.Curry
        q.ns["_vnf_timer_descriptions"]["owned_timeout"] = "You hesitate too long"
        act = {
            "ui.jumps": lambda: curry(_jumps, "owned_timeout"),
            "renpy.partial(renpy.jump)": lambda: curry(_jump, "owned_timeout"),
            "Function(renpy.jump)": lambda: sdk.Function(_jump, "owned_timeout"),
            "Function(renpy.call)": lambda: sdk.Function(_call, "owned_timeout", 1),
        }[kind]()
        return q, act

    for eng in ("6.99.4", "7.4.11", "7.5.2", "8.5.2"):
        for kind in ("ui.jumps", "renpy.partial(renpy.jump)", "Function(renpy.jump)", "Function(renpy.call)"):
            q, act = _curried(eng, kind)
            q.p.timer.function = act
            q.render(0); q.tick(0); q.tick(10)
            tm = q.ns["_vnf_timed_metadata"]()
            assert not q.p.fired and not q.faults and tm["held"] and tm["mode"] == "auto"
            assert tm["outcomes"] == [{"kind": "call" if kind.endswith("call)") else "jump", "target": "owned_timeout", "description": "You hesitate too long"}]

    qc, _ = _curried("8.5.2", "ui.jumps")
    sdk_c = install(qc.ns, "8.5.2")
    for act_c in (
        sdk_c.Jump("t"), sdk_c.Return(1), sdk_c.Partial(qc.ns["renpy"].ui._jumps, "t"),
        sdk_c.Partial(qc.ns["renpy"].ui._returns, 1), sdk_c.Function(qc.ns["renpy"].exports.call, "t"),
        sdk_c.Function(lambda: None), sdk_c.SetVariable("owned", 1), sdk_c.Hide("x"), type("Jump", (), {"label": "t"})(),
    ):
        assert qc.ns["_vnf_timer_can_end_decision"](act_c) == (qc.ns["_vnf_timer_outcome"](act_c)["kind"] in ("jump", "call", "return"))


def test_sor_curried_decision_timer_type_exec() -> None:
    import ast
    from engine_inventory import sdk_fact
    from shim_spec_helpers import TIMED_ENGINES as ENGINES, decision_timer, sdk_fixture
    from vnflight.format import build_wait_data, format_wait_text

    for eng in ENGINES:
        for hidden in (False, True):
            qt = decision_timer(eng, kind="screen")
            cls_nodes = ast.parse(sdk_fact(eng, "display/transition.py:Transition,Dissolve")).body
            disp_cls = type("Displayable", (), {"__init__": lambda self, **_k: None})
            qt.p.renpy.display.core.Displayable = disp_cls
            qt.p.renpy.display.displayable = NS(Displayable=disp_cls)
            t_ns: dict[str, Any] = {"renpy": qt.p.renpy}
            exec(compile(ast.Module(body=cls_nodes, type_ignores=[]), eng, "exec"), t_ns)
            qt.p.renpy.display.transition = NS(Transition=t_ns["Transition"])
            qt.render(0); qt.tick(0); qt.tick(20)
            old_w, new_w = (NS(child=qt.p.timer), NS(children=[])) if hidden else (NS(children=[]), NS(child=qt.p.timer))
            tr = t_ns["Dissolve"](0.5, old_widget=old_w, new_widget=new_w)
            qt.runtime.key_event_frame = (NS(children=[tr]), qt.context, qt.runtime.timeline_serial)
            rows_t = qt.ns["_vnf_timed_rows"]()
            assert not qt.p.fired
            if hidden:
                assert rows_t == []
            else:
                assert rows_t[0]["label"] == "Let the time run out"
                rows_t[0]["_action_obj"](); qt.tick(21); qt.tick(24)
                assert qt.p.fired == ["native action"]

    for obs_start, needle in ((10.0, "after your answer arrived"), (None, "before an answer arrived")):
        qr = decision_timer("8.5.2", mode="real_time")
        qr.ns["_vnf_request"] = NS(obs_start=obs_start, received_action=None)
        qr.p.timer.function = lambda: "native timeout value"
        qr.render(0)
        assert qr.tick(3) == "native timeout value"
        assert qr.events[0]["type"] == "timed_choice_elapsed" and qr.events[0]["answer_pending"] is (obs_start is not None)
        notice_r = format_wait_text(build_wait_data(qr.events))["control_notice"]
        assert needle in notice_r and ("before an answer arrived" in notice_r) is (obs_start is None)


def test_sor_alternate_categories_open_url_aliases_countdown_dedup_and_walker_classifiers() -> None:
    import functools
    from shim_spec_helpers import alternate_scenario as alt_scenario
    from shim_spec_helpers import focus_setup
    from shim_spec_helpers import Button, Container, Return, scrape as vis_scrape, shim as vis_shim

    e_alt, root_alt, _, pub_alt = alt_scenario()
    try:
        pub_alt()
        seen_alt: list[Any] = []
        orig_alt = e_alt.ns["_vnf_alternate_rows"]
        e_alt.ns["_vnf_alternate_rows"] = lambda btns: ([b.update(category="navigation", _category="navigation") for b in btns], seen_alt.extend(orig_alt(btns)), seen_alt)[2]
        pub_alt()
        assert seen_alt and all(r["category"] == r["_category"] == "navigation" and r["_action_obj"] is root_alt.child.alternate for r in seen_alt)
    finally:
        e_alt.p.bridge._durability.close()

    for alias in ("renpy", "exports", "original"):
        def _opener(_u: Any) -> None:
            raise AssertionError("must not call")
        rp_u, saved_u = NS(exports=NS()), {}
        if alias == "original":
            saved_u["open_url"] = _opener
        else:
            setattr(rp_u if alias == "renpy" else rp_u.exports, "open_url", _opener)
        class Function:
            def __init__(self, cb: Any) -> None:
                self.callable, self.args, self.kwargs = cb, ("https://example.invalid",), {}
        fn_obj = Function(_opener)
        ns_u = load_shim_functions("_vnf_external_action_urls", namespace={"renpy": rp_u, "_vnf_sys_mod": NS(_vnf_patch_originals=saved_u), "basestring": str, "_vnf_text": str, "_vnf_is_sequence": lambda o: isinstance(o, (list, tuple))})
        ns_u["_vnf_binding_type_name"] = lambda cls: cls.__name__
        assert ns_u["_vnf_external_action_urls"](fn_obj) == ["https://example.invalid"]

    pf = focus_setup()
    try:
        rem, hld = [10.0], [False]
        pf.ns["_vnf_timed_metadata"] = lambda: {"id": "same", "held": hld[0], "remaining": rem[0]}
        d_cd = {"texts": ["Same screen"], "choices": [], "value_map": {}, "buttons": []}
        pf.ns["_vnf_push_game_state"](d_cd, [], [], inventory_stats=([], {}, 10.0), refinement=True)
        c0 = sum(e.get("type") == "game_state" for e in pf.e.p.events)
        rem[0] = 9.5; pf.ns["_vnf_push_game_state"](d_cd, [], [], inventory_stats=([], {}, 10.0), refinement=True)
        assert sum(e.get("type") == "game_state" for e in pf.e.p.events) == c0
        hld[0] = True; pf.ns["_vnf_push_game_state"](d_cd, [], [], inventory_stats=([], {}, 10.0), refinement=True)
        assert sum(e.get("type") == "game_state" for e in pf.e.p.events) == c0 + 1
    finally:
        pf.e.p.bridge._durability.close()

    ns_sens = load_shim_functions("_vnf_button_is_sensitive", "_vnf_engine_role_state")
    ns_sens["renpy"].display = NS(behavior=NS(is_sensitive=lambda _a: True, is_selected=lambda _a: False))
    for clk, exp_s in ((None, False), (lambda: None, True)):
        wb = NS(action=None, clicked=clk, sensitive=None, is_sensitive=lambda: True)
        assert ns_sens["_vnf_button_is_sensitive"](wb, clk) is exp_s and ns_sens["_vnf_engine_role_state"](wb)[1] is exp_s

    ns_w = vis_shim()
    assert [r for r in vis_scrape(ns_w, Container(Button("Plain label")))["buttons"] if r["label"] == "Plain label"][0]["is_disabled"] is True
    ret_fn = lambda v: v
    ns_w["_vnf_runtime"].action_binding_types[("ui_returns",)] = ret_fn
    ns_w["_vnf_runtime"].action_binding_types[(False, id(functools.partial))] = (functools.partial, "Partial")
    lookalike = type("ReturnsLookalike", (), {"value": "lookalike", "__call__": lambda self: None, "__str__": lambda self: "returns(lookalike)"})()
    scraped_r = vis_scrape(ns_w, Container(Button("Native", Return("native")), Button("Curried", functools.partial(ret_fn, "curried")), Button("Lookalike", lookalike)))
    assert scraped_r["choices"] == ["Native", "Curried"] and scraped_r["value_map"] == {1: "native", 2: "curried"}


# ---- Visual view anchors, screenshot outbox priority, and post-draw scene follow-ups ----

def _sor_open_and_capture_visual(ns, now, kind="panel", text="Owned gold: 10", **register):
    from shim_spec_helpers import visual_capture_draw, visual_capture_observe

    ns["_vnf_register_visual_screen"]("owned", kind=kind, **register)
    visual_capture_observe(ns, text)
    for i in range(1, 30):
        now[0] = i * 0.15
        visual_capture_draw(ns)


@pytest.mark.parametrize("kind", ["panel", "map"])
def test_sor_text_change_after_view_picture_keeps_waitable_anchor(kind: str) -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, rt, now, captures, _visible, _redraws = visual_capture_model()
    _sor_open_and_capture_visual(ns, now, kind=kind)
    assert len(captures) == 1
    anchor = rt.visual_view["anchor"]
    assert captures[0]["view"]["anchor"] == anchor
    visual_capture_observe(ns, "Owned gold: 9")
    ns["_vnf_visual_observe_screens"]([
        dict(_tag="owned", texts=["Owned gold: 9"], buttons=[]),
        dict(_tag="say", texts=["Owned later line"], buttons=[]),
    ])
    for i in range(30, 60):
        now[0] = i * 0.15
        visual_capture_draw(ns)
    assert len(captures) == 1
    assert rt.visual_view["anchor"] == anchor


def test_sor_text_change_before_last_stage_refines_captured_anchor() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, rt, now, captures, visible, _redraws = visual_capture_model()
    ns["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    visible["owned"].slow = True
    visual_capture_observe(ns, "Owned opening")
    now[0] = 2.1
    assert visual_capture_draw(ns)
    first = rt.visual_view["anchor"]
    visible["owned"].slow = False
    visual_capture_observe(ns, "Owned completed transmission")
    assert rt.visual_view["anchor"] != first
    now[0] = 4
    visual_capture_observe(ns, "Owned completed transmission")
    assert visual_capture_draw(ns)
    assert captures[-1]["view"]["anchor"] == rt.visual_view["anchor"]


def _sor_selected_view_environment(sent: int, stages: int = 1, withdrawn: bool = False):
    from shim_spec_helpers import visual_settling_scene

    ns, iface, _now, captures, screens = visual_settling_scene()
    rt = ns["_vnf_runtime"]
    rt.visual_scene_followup = None
    rt.visual_candidate = dict(
        key=(1, "owned", None),
        sent=sent,
        stages=stages,
        eligible_started=None,
        anchor="a" * 32,
        kind="map",
        occurrence="b" * 32,
        signature=None,
    )
    if withdrawn:
        rt.visual_candidate["withdrawn"] = True
    rt.visual_view = None if withdrawn else dict(anchor="a" * 32, occurrence="b" * 32, kind="map")
    screens["owned"] = NS(slow=False)
    del captures[:]
    return ns, iface, captures


@pytest.mark.parametrize("withdrawn", [False, True])
def test_sor_ordinary_refreshes_continue_after_selected_view_picture(withdrawn: bool) -> None:
    ns, iface, captures = _sor_selected_view_environment(sent=1, withdrawn=withdrawn)
    for _ in range(20):
        ns["_vnf_request_screenshot"]("interaction")
        ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [{}] * 20
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures[-1] == {} and ns["_vnf_runtime"]._vnf_screenshot_pending is None


def test_sor_selected_view_owns_frames_until_its_picture() -> None:
    ns, iface, captures = _sor_selected_view_environment(sent=0)
    ns["_vnf_request_screenshot"]("interaction")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == []


def _sor_outbox_kinds(client) -> list[str]:
    return ["visual" if "visual" in item["data"] else "stream" for item in client._screenshot_outbox]


def test_sor_full_outbox_drops_new_stream_frame_not_visual_one() -> None:
    from shim_spec_helpers import visual_screenshot_outbox

    client, queue = visual_screenshot_outbox()
    image = "v" * (300 * 1024)
    for _ in range(3):
        queue(dict(type="screenshot", image=image, visual={}))
    queue(dict(type="screenshot", image="s" * (300 * 1024)))
    assert _sor_outbox_kinds(client) == ["visual"] * 3
    assert [i["data"]["visual"]["sequence"] for i in client._screenshot_outbox] == [1, 2, 3]
    queue(dict(type="screenshot", image=image, visual={}))
    assert [i["data"]["visual"]["sequence"] for i in client._screenshot_outbox] == [2, 3, 4]


def test_sor_new_visual_frame_evicts_older_stream_frame_first() -> None:
    from shim_spec_helpers import visual_screenshot_outbox

    client, queue = visual_screenshot_outbox()
    image = "v" * (300 * 1024)
    queue(dict(type="screenshot", image=image, visual={}))
    queue(dict(type="screenshot", image="s" * (300 * 1024)))
    queue(dict(type="screenshot", image=image, visual={}))
    queue(dict(type="screenshot", image=image, visual={}))
    assert _sor_outbox_kinds(client) == ["visual"] * 3


def test_sor_stream_frame_that_fits_is_still_queued() -> None:
    from shim_spec_helpers import visual_outbox_images, visual_screenshot_outbox

    client, queue = visual_screenshot_outbox()
    queue(dict(type="screenshot", image="v" * 1024, visual={}))
    queue(dict(type="screenshot", image="stream"))
    assert visual_outbox_images(client)[-1] == "stream"


def _sor_followup_environment():
    from shim_spec_helpers import visual_settling_scene

    ns, iface, now, captures, screens = visual_settling_scene()
    redraws = []
    ns["renpy"].redraw = lambda root, delay: redraws.append(delay)
    ns["_vnf_runtime"].key_event_frame = (object(), None, 1)
    ns["_vnf_slow_text_ids"] = lambda node: []
    return ns, iface, now, captures, screens, redraws


def test_sor_still_screen_after_scene_capture_schedules_no_redraws() -> None:
    ns, iface, now, captures, _screens, redraws = _sor_followup_environment()
    for i in range(1, 90):
        now[0] = i / 10
        ns["_vnf_screenshot_after_draw"](iface)
    assert redraws == []
    assert captures == [dict(triggers=["scene_change"])]


def test_sor_moved_overlay_gets_its_settled_followup_frame() -> None:
    from shim_spec_helpers import visual_settling_transform

    ns, iface, now, captures, screens, redraws = _sor_followup_environment()
    node = screens["owned_room"] = visual_settling_transform(ns)
    now[0] = 0.3
    node.state.alpha = 1
    ns["_vnf_screenshot_after_draw"](iface)
    assert redraws
    for i in range(4, 12):
        now[0] = i / 10
        ns["_vnf_screenshot_after_draw"](iface)
    assert captures[-1] == dict(triggers=["presentation_change"])


def test_sor_scene_drawn_under_masked_input_is_captured_after_prompt() -> None:
    from shim_spec_helpers import visual_settling_scene

    ns, iface, now, captures, _screens = visual_settling_scene()
    del captures[:]
    masked = [True]
    ns["_vnf_visual_input_masked"] = lambda: masked[0]
    now[0] = 1
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_request_screenshot"]("interaction")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [{}]
    assert ns["_vnf_runtime"]._vnf_screenshot_pending == {"scene_change": True}
    for _ in range(5):
        now[0] += 0.1
        ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [{}]
    masked[0] = False
    now[0] = 2
    ns["_vnf_request_screenshot"]("interaction")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures[-1] == dict(triggers=["scene_change"])


def test_sor_live_screens_are_drawn_presentation_screens() -> None:
    from shim_spec_helpers import OwnedLiveScreen, visual_live_scene

    ns, _iface, _now, _captures, shown = visual_live_scene()
    ns["_vnf_visual_screens"]["owned_quiet"] = ("none", 1, None, None, None)
    wrapped = NS(child=OwnedLiveScreen())
    shown[:] = [
        ("say", OwnedLiveScreen()),
        ("quick_menu", OwnedLiveScreen()),
        ("_vnf_owned", OwnedLiveScreen()),
        ("owned_quiet", OwnedLiveScreen()),
        ("owned_hiding", OwnedLiveScreen(phase=0)),
        ("nvl", OwnedLiveScreen()),
        ("owned_room", wrapped),
    ]
    assert ns["_vnf_visual_live_screens"]() == [("nvl", shown[5][1]), ("owned_room", wrapped)]


def test_sor_overlay_shown_between_scrapes_is_captured_after_fade() -> None:
    from shim_spec_helpers import OwnedLiveScreen, visual_live_scene, visual_settling_transform

    ns, iface, now, captures, shown = visual_live_scene()
    shown.append(("owned_launcher", OwnedLiveScreen()))
    overlay = visual_settling_transform(ns)
    t = 0.0
    while t < 8.5:
        now[0] = t
        if t >= 0.5 and len(shown) == 1:
            shown.append(("owned_room", OwnedLiveScreen(overlay)))
        overlay.state.alpha = max(0.0, min(1.0, (t - 0.5) / 1.5))
        ns["_vnf_screenshot_after_draw"](iface)
        t = round(t + 1 / 60.0, 6)
    follow = [(at, kw) for at, kw in captures if kw.get("triggers") == ["presentation_change"]]
    assert len(follow) == 1 and follow[0][0] >= 2.5


def test_sor_change_first_seen_after_followup_window_is_not_followup() -> None:
    from shim_spec_helpers import visual_settling_scene, visual_settling_transform

    ns, iface, now, captures, screens = visual_settling_scene()
    redraws = []
    ns["renpy"].redraw = lambda root, delay: redraws.append(delay)
    ns["_vnf_runtime"].key_event_frame = (object(), None, 1)
    ns["_vnf_slow_text_ids"] = lambda node: ["typing"]
    now[0] = 0.2
    ns["_vnf_screenshot_after_draw"](iface)
    assert redraws == [] and ns["_vnf_runtime"].visual_scene_followup is not None
    now[0] = 60.0
    screens["owned_hud"] = visual_settling_transform(ns, alpha=1)
    ns["_vnf_request_screenshot"]("interaction")
    ns["_vnf_screenshot_after_draw"](iface)
    assert [c for c in captures if c.get("triggers")] == [dict(triggers=["scene_change"])]
    assert ns["_vnf_runtime"].visual_scene_followup is None


def test_sor_change_moving_at_window_end_still_gets_its_frame() -> None:
    from shim_spec_helpers import visual_settling_scene, visual_settling_transform

    ns, iface, now, captures, screens = visual_settling_scene()
    screens["owned_room"] = visual_settling_transform(ns)
    for i in range(1, 82):
        now[0] = i / 10
        screens["owned_room"].state.alpha = i % 2
        ns["_vnf_screenshot_after_draw"](iface)
    assert captures[-1] == dict(triggers=["presentation_change"])
    assert ns["_vnf_runtime"].visual_scene_followup is None


@pytest.mark.parametrize("size", [(640, 360), None])
def test_sor_frame_readback_leaves_current_screenshot_and_clear_flag(size) -> None:
    from frame_helpers import frame_namespace

    ns, iface, calls = frame_namespace(size)
    before = iface.screenshot, iface.screenshot_surface, iface.clear_screenshot
    data = ns["_vnf_frame_png"](size)
    assert data == (b"png:scaled" if size else b"png:frame")
    assert calls[0] == ("read", iface.surftree)
    assert calls[1:] == ([("scale", size)] if size else [])
    assert (iface.screenshot, iface.screenshot_surface, iface.clear_screenshot) == before


@pytest.mark.parametrize("started,tree", [(False, object()), (True, None)])
def test_sor_frame_readback_before_first_frame_is_quiet(started: bool, tree: Any) -> None:
    from frame_helpers import frame_namespace

    ns, iface, calls = frame_namespace((640, 360))
    iface.started, iface.surftree = started, tree
    assert ns["_vnf_frame_png"]((640, 360)) is None and not calls


def test_sor_non_modal_called_screen_text_is_story_and_state() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline("owned_prompt")
    try:
        result = s.scrape("owned_prompt", text="Owned prompt question.", button=True)
        rows = screen_text_rows(result)
        assert [r["texts"] for r in rows] == [["Owned prompt question."]]
        assert rows[0]["screens"] == ["owned_prompt"]
        gs = s.p.bridge.get_state()["game_state"]
        assert gs["awaited_screens"] == ["owned_prompt"]
        assert gs["modal_texts_by_screen"] == {"owned_prompt": ["Owned prompt question."]}
        assert "Owned prompt question." in result["state"]["screen_text"]
        story = [item.get("text") for item in result["wait"].get("story", [])]
        assert story.count("Owned prompt question.") == 1
        again = s.scrape("owned_prompt", text="Owned prompt question.", button=True)
        assert not screen_text_rows(again)
    finally:
        s.p.bridge._durability.close()


def test_sor_passive_shown_screen_text_stays_out_of_story_and_state() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline(None)
    try:
        result = s.scrape("owned_hud", text="Owned HUD text.", button=True)
        assert not screen_text_rows(result)
        gs = s.p.bridge.get_state()["game_state"]
        assert "awaited_screens" not in gs and gs["modal_texts_by_screen"] == {}
        assert "screen_text" not in result["state"]
    finally:
        s.p.bridge._durability.close()


def test_sor_modal_called_screen_is_reported_once() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline("owned_popup")
    try:
        result = s.scrape("owned_popup", text="Owned popup body.", modal=True, button=True)
        assert [r["texts"] for r in screen_text_rows(result)] == [["Owned popup body."]]
        gs = s.p.bridge.get_state()["game_state"]
        assert gs["awaited_screens"] == ["owned_popup"] and gs["modal_screens"] == ["owned_popup"]
    finally:
        s.p.bridge._durability.close()


def test_sor_live_screens_keep_hiding_screen_and_skip_replaced_and_old() -> None:
    from shim_spec_helpers import OwnedLiveScreen, visual_live_scene

    ns, _iface, _now, _captures, shown = visual_live_scene()
    fading, replaced, old = OwnedLiveScreen(phase=2), OwnedLiveScreen(phase=2), OwnedLiveScreen(phase=0)
    still_hidden = OwnedLiveScreen(phase=2)
    shown[:] = [
        ("hide$owned_banner", fading),
        ("replaced$owned_room", replaced),
        ("hide$say", OwnedLiveScreen(phase=2)),
        ("hide$owned_gone", old),
        ("owned_unprefixed", still_hidden),
    ]
    assert ns["_vnf_visual_live_screens"]() == [("hide$owned_banner", fading)]


def test_sor_followup_waits_for_on_hide_fade_out() -> None:
    from shim_spec_helpers import OwnedLiveScreen, visual_live_scene, visual_settling_transform

    ns, iface, now, captures, shown = visual_live_scene()
    banner = visual_settling_transform(ns)
    banner.state.alpha = 1.0
    shown.append(("owned_banner", OwnedLiveScreen(banner)))
    t = 0.0
    while t < 8.5:
        now[0] = t
        if 0.5 <= t < 2.0:
            shown[:] = [("hide$owned_banner", OwnedLiveScreen(banner, phase=2))]
            banner.state.alpha = max(0.0, 1.0 - (t - 0.5) / 1.5)
        elif t >= 2.0:
            shown[:] = []
        ns["_vnf_screenshot_after_draw"](iface)
        t = round(t + 1 / 60.0, 6)
    follow = [(at, kw) for at, kw in captures if kw.get("triggers") == ["presentation_change"]]
    assert len(follow) == 1 and follow[0][0] >= 2.5
