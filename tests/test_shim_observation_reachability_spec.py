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
from test_shim_static import exec_shim_nodes, load_shim_functions, shim_nodes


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
            "renpy": NS(display=NS(behavior=NS(), layout=NS(Window=Window), **{module: NS(Transform=Transform)})),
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
    from test_shim_static import _launch_file_namespace, _set_launch_env, _write_launch_json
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
    from test_shim_static import function_node, parse_shim_python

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


def test_sor_markup_line_breaks_inline_images_inventory_failures_and_defaults() -> None:
    import ast as py_ast
    import copy
    import traceback
    import native_text_model
    from shim_spec_helpers import plain_text_shim
    from test_shim_static import SHIM, function_node, parse_shim_python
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


def test_sor_multiline_input_reload_saves_callbacks_observer_isolation_and_detached_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ast as py_ast
    import builtins
    import itertools
    import re
    from shim_spec_helpers import (
        Button,
        Return,
        arm_nvl_choice,
        binding_revision_surface,
        legacy_input_fixture,
        nvl_choice_scroll_pipeline,
        scroll_nvl_choice,
    )
    from test_shim_static import SHIM, parse_shim_python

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


def test_sor_scroll_observation_deadlines_masked_logs_detached_inputs_and_reserved_builtins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ast as py_ast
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
    from test_shim_static import parse_shim_python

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
    from test_shim_static import _FakeMenuNode, _FakeSayNode, _character_callback_env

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
    from test_shim_static import _FakeMenuNode, _FakeSayNode, _character_callback_env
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
    from test_shim_static import _FakeCharacter, _FakeMenuNode, _FakeSayNode, _character_callback_env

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
    g_r["_vnf_publish_story_event"] = lambda ev, _fp=None: (ev.update(story_id="s-1", append_text="Alt line"), psh_r.append(ev))
    g_r["_vnf_extend_delta"] = lambda _cw, _wn: " delta"
    rt_r._vnf_last_visible_scrape_hash = "keep-on-interact"
    cb_r("begin", True)
    assert psh_r[-1]["character"] == "AltHero" and rt_r.last_say_text == " delta" and rt_r.say_owner["visual_story"] == (4, "s-1") and rt_r._vnf_last_visible_scrape_hash == "keep-on-interact"
    g_r["_vnf_publish_story_event"] = lambda ev, _fp=None: (ev.update(story_id="s-2", append_text=""), psh_r.append(ev))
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
