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


# ---- Awaited screens, interaction serials, and pause control-flow rules ----

def _sor_pf(serial: int, texts: dict[str, list[str]], rows=(), settles=None, **kw):
    from shim_spec_helpers import prompt_frame

    return prompt_frame(serial, texts, rows=rows, settles=settles, **kw)


_SOR_PROMPT_SHAPES = {
    "ticking text (called prompt with a clock)": [
        _sor_pf(1, {"q": ["Which road?", "clock 1"]}, ["Which road?", "clock 1"]),
        _sor_pf(1, {"q": ["Which road?", "clock 2"]}),
        _sor_pf(1, {"q": ["Which road?", "clock 3"]}, act=True),
        _sor_pf(2, {}, awaited=[], settles=False),
    ],
    "back-to-back calls of one screen": [
        _sor_pf(1, {"q": ["Alpha?"]}, ["Alpha?"], showing={"q": "call1"}, act=True),
        _sor_pf(2, {"q": ["Beta?"]}, ["Beta?"], showing={"q": "call2"}, drawn=1, settles=True),
    ],
    "call loop with the same words": [
        _sor_pf(1, {"shop": ["Buy bread?"]}, ["Buy bread?"], showing={"shop": "call1"}, act=True),
        _sor_pf(2, {"shop": ["Buy bread?"]}, showing={"shop": "call2"}, drawn=1, settles=True),
    ],
    "options only, called twice": [
        _sor_pf(1, {"pick": []}, showing={"pick": "call1"}, act=True),
        _sor_pf(2, {"pick": []}, showing={"pick": "call2"}, drawn=1, settles=True),
    ],
    "page turn": [
        _sor_pf(1, {"letter": ["Page one."]}, ["Page one."], act=True),
        _sor_pf(1, {"letter": ["Page one."]}),
        _sor_pf(1, {"letter": ["Page two."]}, ["Page two."], drawn=1, settles=False),
    ],
    "page turn with a ticking clock": [
        _sor_pf(1, {"letter": ["Page one.", "clock 1"]}, ["Page one.", "clock 1"]),
        _sor_pf(1, {"letter": ["Page one.", "clock 2"]}, act=True),
        _sor_pf(1, {"letter": ["Page one.", "clock 3"]}, settles=False),
        _sor_pf(1, {"letter": ["Page two.", "clock 3"]}, ["Page two."], drawn=1, settles=False),
        _sor_pf(1, {"letter": ["Page two.", "clock 4"]}, drawn=1, settles=False),
    ],
    "show + ui.interact loop, modal, with text": [
        _sor_pf(1, {"dial": ["Dial reads 0."]}, ["Dial reads 0."], act=True),
        _sor_pf(2, {"dial": ["Dial reads 1."]}, ["Dial reads 1."], drawn=1, settles=True),
    ],
    "show + ui.interact loop, modal, no text": [
        _sor_pf(1, {"dial": []}, act=True),
        _sor_pf(2, {"dial": []}, drawn=1, settles=True),
    ],
    "show + ui.interact loop, non-modal, with text": [
        _sor_pf(1, {"board": ["Press the plate."]}, ["Press the plate."], act=True),
        _sor_pf(2, {"board": ["Press the plate."]}, drawn=1, settles=True),
    ],
    "show + ui.interact loop, non-modal, no text": [
        _sor_pf(1, {"board": []}, act=True),
        _sor_pf(2, {"board": []}, drawn=1, settles=True),
    ],
    "game-menu round trip": [
        _sor_pf(1, {"q": ["East or west?"]}, ["East or west?"], act=True),
        _sor_pf(2, {"prefs": ["Preferences"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=1, settles=True),
        _sor_pf(1, {"q": ["East or west?"]}, drawn=1, act=True),
        _sor_pf(3, {}, awaited=[], drawn=2, settles=False),
    ],
    "rollback or load into a prompt": [
        _sor_pf(1, {"q": ["East or west?"]}, ["East or west?"]),
        _sor_pf(5, {"q": ["East or west?"]}, ["East or west?"], reset=True, showing={"q": "call2"}),
    ],
    "timers: a held timer and the next call": [
        _sor_pf(1, {"q": ["Jump now!"]}, ["Jump now!"], showing={"q": "call1"}),
        _sor_pf(2, {"q": ["Too late. Again?"]}, ["Too late. Again?"], showing={"q": "call2"}),
        _sor_pf(2, {"q": ["Too late. Again? 3"]}, showing={"q": "call2"}),
    ],
    "Confirm over a called shop": [
        _sor_pf(1, {"shop": ["Buy the sword?"]}, ["Buy the sword?"], act=True),
        _sor_pf(1, {"confirm": ["Are you sure?"], "shop": ["Buy the sword?"]}, ["Are you sure?"], showing={"confirm": "confirm1"}, drawn=1, settles=False),
        _sor_pf(1, {"shop": ["Buy the sword?"]}, drawn=2),
        _sor_pf(1, {"confirm": ["Are you sure?"], "shop": ["Buy the sword?"]}, ["Are you sure?"], showing={"confirm": "confirm2"}, drawn=3, act=True),
        _sor_pf(2, {}, awaited=[], drawn=4, settles=False),
    ],
    "renpy.call_screen from Python twice, same question": [
        _sor_pf(1, {"ask": ["Owned question?"]}, ["Owned question?"], showing={"ask": "call1"}, act=True),
        _sor_pf(2, {"ask": ["Owned question?"]}, showing={"ask": "call2"}, drawn=1, settles=True),
    ],
    "nested call (invoke_in_new_context)": [
        _sor_pf(1, {"outer": ["Outer?"]}, ["Outer?"], act=True),
        _sor_pf(2, {"inner": ["Inner?"]}, ["Inner?"], ctx="nested", stack=["main", "nested"], drawn=1, settles=True),
        _sor_pf(2, {"inner": ["Inner?"]}, ctx="nested", stack=["main", "nested"], drawn=1, act=True),
        _sor_pf(3, {"outer": ["Outer?"]}, ["Outer?"], showing={"outer": "call2"}, drawn=2, settles=True),
    ],
}


@pytest.mark.parametrize("shape", sorted(_SOR_PROMPT_SHAPES))
def test_sor_prompt_story_rows_and_settle_follow_table_rule(shape: str) -> None:
    from shim_spec_helpers import run_prompt_shape

    frames = _SOR_PROMPT_SHAPES[shape]
    got = run_prompt_shape(frames)
    want = [(frame["rows"], frame["settles"] if frame["settles"] is not None else got[i][1]) for i, frame in enumerate(frames)]
    assert got == want


def test_sor_settle_rule_needs_new_serial_that_awaits_screens() -> None:
    from vnflight.action_surface import is_interaction_successor

    rows = [{"screen": "q", "source": "button"}]
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, {"interaction_serial": 1, "awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, {"interaction_serial": 2, "interactions": rows})
    assert not is_interaction_successor(None, {"interaction_serial": 2, "awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, {"awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, None)


@pytest.mark.parametrize("modal", [False, True])
def test_sor_shown_screen_awaited_by_plain_interaction_shows_question(modal: bool) -> None:
    from shim_spec_helpers import prompt_interact, prompt_pipeline, prompt_published, screen_text_rows

    s = prompt_pipeline(None)
    try:
        s.ns["renpy"].exports.current_interact_type = lambda: "misc"
        prompt_interact(s)
        first = s.scrape("owned_board", text="Owned board: press the plate.", modal=modal, button=True)
        assert [r["texts"] for r in screen_text_rows(first)] == [["Owned board: press the plate."]]
        gs = prompt_published(s)
        assert gs["awaited_screens"] == ["owned_board"] and type(gs["interaction_serial"]) is int
        assert "Owned board: press the plate." in first["state"]["screen_text"]
        prompt_interact(s)
        again = s.scrape("owned_board", text="Owned board: press the plate.", modal=modal, button=True)
        assert not screen_text_rows(again)
        assert prompt_published(s)["interaction_serial"] == gs["interaction_serial"] + 1
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("kind", ["say", "with"])
def test_sor_shown_screen_during_line_or_transition_stays_passive(kind: str) -> None:
    from shim_spec_helpers import prompt_interact, prompt_pipeline, prompt_published, screen_text_rows

    s = prompt_pipeline(None)
    try:
        s.ns["renpy"].exports.current_interact_type = lambda: "misc" if kind == "with" else "say"
        s.ns["renpy"].game.interface = type("Interface", (), {"trans_pause": kind == "with"})()
        prompt_interact(s)
        result = s.scrape("owned_hud", text="Owned HUD text.", button=True)
        assert not screen_text_rows(result)
        assert "awaited_screens" not in prompt_published(s)
    finally:
        s.p.bridge._durability.close()


def test_sor_new_interaction_on_unchanged_content_is_published() -> None:
    from shim_spec_helpers import prompt_interact, prompt_pipeline

    s = prompt_pipeline(None)
    try:
        s.ns["renpy"].exports.current_interact_type = lambda: "misc"
        prompt_interact(s)
        s.scrape("owned_dial", text="", modal=True, button=True)
        scrape_fn = s.ns["_vnf_scrape_visible_screens"]
        scrape_fn(force=False)
        scrape_fn(force=False)
        states = [e for e in s.wire if e["type"] == "game_state"]
        before = states[-1]["interaction_serial"]
        scrape_fn(force=False)
        assert len([e for e in s.wire if e["type"] == "game_state"]) == len(states)
        prompt_interact(s)
        scrape_fn(force=False)
        after = [e for e in s.wire if e["type"] == "game_state"]
        assert len(after) == len(states) + 1 and after[-1]["interaction_serial"] == before + 1
    finally:
        s.p.bridge._durability.close()


def test_sor_page_turn_scraped_after_tick_is_story() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline("owned_letter")
    try:
        runtime = s.ns["_vnf_runtime"]
        restart = load_shim_functions("_vnf_note_interact_core", namespace=s.ns)["_vnf_note_interact_core"]
        runtime.drag_frame_serial, runtime.click_render_pending = 5, None
        s.ns["_vnf_native_pending"] = lambda *kinds: False
        restart()
        first = s.scrape("owned_letter", text="Owned page one. Clock 1", modal=True, button=True)
        assert [r["texts"] for r in screen_text_rows(first)] == [["Owned page one. Clock 1"]]
        load_shim_functions("_vnf_note_prompt_action", namespace=s.ns)["_vnf_note_prompt_action"]()
        tick = s.scrape("owned_letter", text="Owned page one. Clock 2", modal=True, button=True)
        assert not screen_text_rows(tick)
        runtime.drag_frame_serial = 6
        tick = s.scrape("owned_letter", text="Owned page one. Clock 3", modal=True, button=True)
        assert not screen_text_rows(tick)
        restart()
        runtime.drag_frame_serial = 7
        page = s.scrape("owned_letter", text="Owned page two. Clock 3", modal=True, button=True)
        assert [r["texts"] for r in screen_text_rows(page)] == [["Owned page two. Clock 3"]]
        later = s.scrape("owned_letter", text="Owned page two. Clock 4", modal=True, button=True)
        assert not screen_text_rows(later)
    finally:
        s.p.bridge._durability.close()


def test_sor_game_menu_round_trip_keeps_question_without_republication() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline(None)
    try:
        main = s.p.contexts[-1]
        s.ns["_vnf_called_screen_owner"] = lambda **kw: "owned_q" if s.p.contexts[-1] is main else "owned_prefs"
        first = s.scrape("owned_q", text="Owned q one: east or west?", button=True)
        assert [r["texts"] for r in screen_text_rows(first)] == [["Owned q one: east or west?"]]
        s.p.contexts.append(type(main)(current=("owned.rpy", 99)))
        s.scrape("owned_prefs", text="Owned preferences.", button=True)
        s.p.contexts.pop()
        back = s.scrape("owned_q", text="Owned q one: east or west?", button=True)
        assert not screen_text_rows(back)
        story = [r.get("text") for r in back["wait"].get("story") or ()]
        assert "Owned q one: east or west?" not in story
    finally:
        s.p.bridge._durability.close()


def test_sor_interaction_serial_belongs_to_its_context() -> None:
    ns = load_shim_functions("_vnf_note_interaction_start", "_vnf_current_interaction")
    contexts = [object()]
    ns["renpy"].game.context = lambda: contexts[-1]
    ns["renpy"].game.contexts = contexts
    ns["_vnf_note_interaction_start"]()
    outer = ns["_vnf_current_interaction"]()
    contexts.append(object())
    ns["_vnf_note_interaction_start"]()
    ns["_vnf_note_interaction_start"]()
    assert ns["_vnf_current_interaction"]() == outer + 2
    contexts.pop()
    assert ns["_vnf_current_interaction"]() == outer
    ns["_vnf_note_interaction_start"]()
    assert len(ns["_vnf_runtime"].context_interactions) == 1


def test_sor_start_interact_hook_is_registered_retired_and_owned() -> None:
    import ast as py_ast
    from shim_loader import SHIM, function_node, parse_shim_python

    source = SHIM.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert '_vnf_register_engine_callback("start_interact_callbacks",\n                                  _vnf_observer_hook(_vnf_note_interaction_start))' in source
    assert '_vnf_register_engine_callback("interact_callbacks",\n                                  _vnf_observer_hook(_vnf_note_interact_core), first=True)' in source
    retire = function_node(parse_shim_python(), "_vnf_retire_previous_runtime")
    assert "start_interact_callbacks" in [n.value for n in py_ast.walk(retire) if isinstance(n, py_ast.Constant)]
    rows = load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()["runtime"]
    for name in ("interaction_serial", "context_interactions", "published_interaction", "interact_core"):
        assert name in rows
    module = parse_shim_python()
    for name in (
        "_vnf_note_interaction_start",
        "_vnf_current_interaction",
        "_vnf_prompt_context",
        "_vnf_prompt_drawn_action",
        "_vnf_prompt_body_due_tags",
        "_vnf_forget_prompt_showings",
        "_vnf_note_interact_core",
        "_vnf_screen_awaits_return",
        "_vnf_prompt_screen_tags",
    ):
        assert not [n for n in py_ast.walk(function_node(module, name)) if isinstance(n, py_ast.JoinedStr)]


def test_sor_interaction_serial_and_awaited_screens_game_state_fields_validated() -> None:
    from vnflight.shim_schema import shim_payload_error

    base = dict(type="game_state", interactions=[])
    assert shim_payload_error(dict(base, interaction_serial=3, awaited_screens=["q"])) is None
    assert shim_payload_error(dict(base, interaction_serial="3"))
    assert shim_payload_error(dict(base, awaited_screens="q"))


@pytest.mark.parametrize("before", ["say", "choice"])
def test_sor_hud_sitting_through_story_is_not_awaited_by_pause(before: str) -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start
    from vnflight.action_surface import is_interaction_successor

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        initial = None
        if before == "say":
            pause_prompt_start(s, "say")
            pause_prompt_scrape(s)
        else:
            pause_prompt_show(s, hud=PAUSE_HUD, q=("Owned which way?", True))
            pause_prompt_start(s, "screen", called="q")
            rows, gs = pause_prompt_scrape(s)
            assert rows == [["Owned which way?"]] and gs["awaited_screens"] == ["q"]
            initial = gs["interaction_serial"]
            pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        if before == "choice":
            assert not is_interaction_successor(initial, gs)
    finally:
        s.p.bridge._durability.close()


def test_sor_shown_screen_answered_in_pause_loop_stays_awaited() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start
    from vnflight.action_surface import is_interaction_successor

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, note=("Owned a note.", True))
        pause_prompt_start(s, "screen", called="note")
        pause_prompt_scrape(s)
        pause_prompt_show(s, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned knock on the door?"]] and gs["awaited_screens"] == ["door"]
        serial = gs["interaction_serial"]
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and gs["awaited_screens"] == ["door"]
        assert is_interaction_successor(serial, gs)
    finally:
        s.p.bridge._durability.close()


def test_sor_show_with_dissolve_then_pause_loop_emits_question_once() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        pause_prompt_show(s, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause", with_transition=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned knock on the door?"]] and gs["awaited_screens"] == ["door"]
        pause_prompt_start(s, "pause")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def test_sor_show_then_say_then_ui_interact_emits_question_once() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, gate=("Owned open the gate?", True))
        pause_prompt_start(s, "say")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        pause_prompt_start(s, "misc")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned open the gate?"]] and gs["awaited_screens"] == ["gate"]
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def test_sor_call_loop_with_same_words_adds_no_second_row() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        binding = [object()]
        s.ns["_vnf_called_screen_owner"] = lambda binding_=False, **kw: binding[0] if kw.get("binding") else s.called[0]
        pause_prompt_show(s, shop=("Owned buy bread?", True))
        pause_prompt_start(s, "screen", called="shop")
        assert pause_prompt_scrape(s)[0] == [["Owned buy bread?"]]
        binding[0] = object()
        pause_prompt_start(s, "screen", called="shop")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def test_sor_scrape_between_interactions_awaits_no_shown_screen() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause")
        s.p.contexts[-1].interacting = False
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        s.p.contexts[-1].interacting = True
        _rows2, gs2 = pause_prompt_scrape(s)
        assert gs2["awaited_screens"] == ["door"]
    finally:
        s.p.bridge._durability.close()


def test_sor_same_showing_awaited_again_adds_no_second_row() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, map=("Owned press escape to leave.", True))
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[0] == [["Owned press escape to leave."]]
        s.p.contexts[-1].interacting = False
        assert pause_prompt_scrape(s)[0] == []
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def _sor_pause_restore(s, load: bool) -> None:
    import copy

    old = s.p.contexts[-1]
    info = copy.deepcopy(old.info) if load else old.info
    s.p.contexts[:] = [NS(current=old.current, interacting=False, info=info)]
    s.ns["_vnf_runtime"].prompt_told = None
    s.ns["_vnf_prompt_bodies_shown"][:] = []


@pytest.mark.parametrize("load", [False, True])
def test_sor_hud_stays_unawaited_after_rollback_or_load_onto_pause(load: bool) -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        _sor_pause_restore(s, load)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("load", [False, True])
def test_sor_screen_shown_for_pause_stays_awaited_after_rollback_or_load(load: bool) -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        pause_prompt_show(s, hud=PAUSE_HUD, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause")
        assert pause_prompt_scrape(s)[1]["awaited_screens"] == ["door"]
        _sor_pause_restore(s, load)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned knock on the door?"]] and gs["awaited_screens"] == ["door"]
    finally:
        s.p.bridge._durability.close()


def test_sor_hud_reshown_before_pause_is_not_awaited() -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start
    from vnflight.action_surface import is_interaction_successor

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD, q=("Owned which way?", True))
        pause_prompt_start(s, "screen", called="q")
        initial = pause_prompt_scrape(s)[1]["interaction_serial"]
        pause_prompt_show(s, hud=PAUSE_HUD)
        del s.p.screens["hud"]
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        assert not is_interaction_successor(initial, gs)
    finally:
        s.p.bridge._durability.close()


def test_sor_another_screen_under_same_tag_before_pause_is_awaited() -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        del s.p.screens["hud"]
        pause_prompt_show(s, hud=("Owned map: where to?", True))
        s.p.screens["hud"].screen_name = ("owned_map",)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned map: where to?"]] and gs["awaited_screens"] == ["hud"]
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("action_kind", ["jump", "call", "curry_jumps", "list_jump"])
@pytest.mark.parametrize("kind", ["pause", "misc"])
def test_sor_navigation_screen_whose_buttons_jump_is_awaited(kind: str, action_kind: str) -> None:
    from shim_spec_helpers import (
        Button,
        Container,
        PauseCall,
        PauseCurry,
        PauseJump,
        Text,
        pause_owned_jumps,
        pause_prompt_pipeline,
        pause_prompt_scrape,
        pause_prompt_start,
    )
    from vnflight.action_surface import is_interaction_successor

    action = {
        "jump": PauseJump("north"),
        "call": PauseCall("north"),
        "curry_jumps": PauseCurry(pause_owned_jumps, "north"),
        "list_jump": [PauseJump("north")],
    }[action_kind]
    s = pause_prompt_pipeline(with_jumps=True)
    try:
        s.ns["_vnf_runtime"].pause_scopes = [
            dict(context=s.p.contexts[-1], source="bare", hard=True, dismiss_pause=True, resolved_delay=None)
        ]
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["rooms"] = Container(Text("Owned you are in the yard. Where next?"), Button("Owned go north", action))
        pause_prompt_start(s, kind)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned you are in the yard. Where next?"]] and gs["awaited_screens"] == ["rooms"]
        serial = gs["interaction_serial"]
        assert not any(r.get("type") == "choice" for r in gs["interactions"])
        s.p.screens["rooms"] = Container(Text("Owned you are in the north hall. Where next?"), Button("Owned go north", action))
        pause_prompt_start(s, kind)
        rows2, gs2 = pause_prompt_scrape(s)
        assert rows2 == [["Owned you are in the north hall. Where next?"]] and gs2["awaited_screens"] == ["rooms"]
        assert is_interaction_successor(serial, gs2)
    finally:
        s.p.bridge._durability.close()


def test_sor_hud_whose_button_jumps_is_not_awaited_by_pause_after_line() -> None:
    from shim_spec_helpers import Button, Container, PauseJump, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        s.p.screens["hud"] = Container(Text("Owned gold 3"), Button("Owned map", PauseJump("map")))
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
    finally:
        s.p.bridge._durability.close()


def test_sor_jump_is_transferring_not_return_value() -> None:
    from shim_spec_helpers import PauseCall, PauseCurry, PauseJump, pause_owned_jumps, pause_prompt_pipeline

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        facts = s.ns["_vnf_choice_action_facts"]
        assert [f["kind"] for f in facts([PauseJump("a"), PauseCall("b"), PauseCurry(pause_owned_jumps, "c")])] == ["transferring"] * 3
        assert all(f["value"] is None for f in facts([PauseJump("a"), PauseCurry(pause_owned_jumps, "c")]))
    finally:
        s.p.bridge._durability.close()


def _sor_enter_pause(s, *, timed: bool = False, hard: bool = False) -> None:
    from shim_spec_helpers import pause_prompt_start

    s.ns["_vnf_runtime"].pause_scopes[:] = [
        dict(
            context=s.p.contexts[-1],
            source="script" if timed else "bare",
            hard=hard,
            dismiss_pause=True,
            resolved_delay=2.0 if timed else None,
        )
    ]
    pause_prompt_start(s, "pause")


def _sor_other_callback(*_args) -> None:
    return None


@pytest.mark.parametrize(
    "action_spec,kind,timer",
    [
        ("jump", "transferring", "jump"),
        ("call", "transferring", "call"),
        ("curry_jumps", "transferring", "jump"),
        ("fn_jumps", "transferring", "jump"),
        ("fn_call", "transferring", "call"),
        ("fn_other", "callback", "game_defined"),
        ("curry_other", "callback", "game_defined"),
    ],
)
def test_sor_control_flow_is_unified_for_choice_facts_and_timers(action_spec: str, kind: str, timer: str) -> None:
    from shim_spec_helpers import (
        PauseCall,
        PauseCurry,
        PauseFunction,
        PauseJump,
        pause_owned_call,
        pause_owned_jumps,
        pause_prompt_pipeline,
    )

    action = {
        "jump": PauseJump("a"),
        "call": PauseCall("a"),
        "curry_jumps": PauseCurry(pause_owned_jumps, "a"),
        "fn_jumps": PauseFunction(pause_owned_jumps, "a"),
        "fn_call": PauseFunction(pause_owned_call, "a"),
        "fn_other": PauseFunction(_sor_other_callback, "a"),
        "curry_other": PauseCurry(_sor_other_callback, "a"),
    }[action_spec]
    s = pause_prompt_pipeline(with_functions=True)
    try:
        s.ns["_vnf_timer_descriptions"] = {}
        facts = s.ns["_vnf_choice_action_facts"](action)
        assert [f["kind"] for f in facts] == [kind] and facts[0]["value"] is None
        assert s.ns["_vnf_timer_part_outcome"](action)["kind"] == timer
        assert s.ns["_vnf_action_ends_interaction"](action) is (kind == "transferring")
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("target_kind", ["jumps", "call"])
def test_sor_function_jump_room_screen_is_awaited_by_hard_pause_loop(target_kind: str) -> None:
    from shim_spec_helpers import (
        Button,
        Container,
        PauseFunction,
        Text,
        pause_owned_call,
        pause_owned_jumps,
        pause_prompt_pipeline,
        pause_prompt_scrape,
        pause_prompt_start,
    )

    action = PauseFunction(pause_owned_jumps if target_kind == "jumps" else pause_owned_call, "north")
    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["rooms"] = Container(Text("Owned you are in the yard. Where next?"), Button("Owned go north", action))
        _sor_enter_pause(s, hard=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned you are in the yard. Where next?"]] and gs["awaited_screens"] == ["rooms"]
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize(
    "pause_kind,action_key,awaited",
    [
        ("timed", "return", False),
        ("timed", "jump", False),
        ("timed", "call", False),
        ("timed_hard", "return", False),
        ("timed_hard", "jump", False),
        ("click", "return", True),
        ("click", "jump", False),
        ("click", "call", False),
        ("click", "fn_jumps", False),
        ("hard", "return", True),
        ("hard", "jump", True),
        ("hard", "call", True),
        ("hard", "curry_jumps", True),
        ("hard", "fn_jumps", True),
    ],
)
def test_sor_pause_awaited_kinds_by_pause_termination_mode(pause_kind: str, action_key: str, awaited: bool) -> None:
    from shim_spec_helpers import (
        Button,
        Container,
        PauseCall,
        PauseCurry,
        PauseFunction,
        PauseJump,
        Return,
        Text,
        pause_owned_jumps,
        pause_prompt_pipeline,
        pause_prompt_scrape,
        pause_prompt_start,
    )

    action = {
        "return": Return("x"),
        "jump": PauseJump("map"),
        "call": PauseCall("bag"),
        "curry_jumps": PauseCurry(pause_owned_jumps, "map"),
        "fn_jumps": PauseFunction(pause_owned_jumps, "map"),
    }[action_key]
    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["shown"] = Container(Text("Owned shown text"), Button("Owned control", action))
        _sor_enter_pause(s, timed=pause_kind.startswith("timed"), hard=pause_kind.endswith("hard"))
        rows, gs = pause_prompt_scrape(s)
        assert (gs.get("awaited_screens") == ["shown"]) is awaited, gs.get("awaited_screens")
        assert rows == ([["Owned shown text"]] if awaited else [])
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("action_key", ["jump", "call", "return"])
def test_sor_ui_interact_awaits_any_ending_control(action_key: str) -> None:
    from shim_spec_helpers import Button, Container, PauseCall, PauseJump, Return, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_start

    action = {"jump": PauseJump("map"), "call": PauseCall("bag"), "return": Return("x")}[action_key]
    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["shown"] = Container(Text("Owned shown text"), Button("Owned control", action))
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[1]["awaited_screens"] == ["shown"]
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("pause_kind", ["timed", "click"])
def test_sor_choice_never_settles_on_call_hud_shown_before_pause(pause_kind: str) -> None:
    from shim_spec_helpers import Button, Container, PauseCall, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_show(s, q=("Owned which way?", True))
        pause_prompt_start(s, "screen", called="q")
        pause_prompt_scrape(s)
        del s.p.screens["q"]
        s.p.screens["hud"] = Container(Text("Owned hud gold 3"), Button("Owned hud bag", PauseCall("bag")))
        _sor_enter_pause(s, timed=pause_kind == "timed")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        del s.p.screens["hud"]
        s.p.screens["hud"] = Container(Text("Owned hud gold 3"), Button("Owned hud bag", PauseCall("bag")))
        _sor_enter_pause(s)
        rows2, gs2 = pause_prompt_scrape(s)
        assert rows2 == [] and "awaited_screens" not in gs2
    finally:
        s.p.bridge._durability.close()


def _sor_enter_new_context(s) -> None:
    parent = s.p.contexts[-1]
    info = NS(**vars(parent.info))
    s.p.contexts.append(NS(current=parent.current, interacting=False, info=info))


def test_sor_new_context_does_not_read_parents_screen_record() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_show(s, cmap=("Owned ctx map: leave?", True))
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        del s.p.screens["cmap"]
        _sor_enter_new_context(s)
        pause_prompt_show(s, cmap=("Owned ctx map: leave?", True))
        _sor_enter_pause(s, hard=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned ctx map: leave?"]] and gs["awaited_screens"] == ["cmap"]
    finally:
        s.p.bridge._durability.close()


def test_sor_new_context_keeps_its_own_screen_record() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        _sor_enter_new_context(s)
        pause_prompt_show(s, hud=("Owned child hud", True))
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        _sor_enter_pause(s)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("timed,words", [(True, "wait for it to finish"), (False, "screen controls")])
def test_sor_hard_pause_refusal_names_what_ends_it(timed: bool, words: str) -> None:
    ns = load_shim_functions(
        "_vnf_flow_command_refusal",
        namespace={"renpy": NS(store=NS(_dismiss_pause=True)), "_vnf_runtime": NS()},
    )
    ns["_vnf_runtime"].pause_scopes = [
        dict(
            context=ns["renpy"].game.context(),
            source="script" if timed else "bare",
            hard=True,
            dismiss_pause=True,
            resolved_delay=2.0 if timed else None,
        )
    ]
    result = ns["_vnf_flow_command_refusal"]("advance", {})
    assert result["reason"] == "hard_pause" and words in result["error"]


def test_sor_sdk_choice_jump_room_is_awaited_by_hard_pause() -> None:
    from sdk_action_bindings import install
    from shim_spec_helpers import Button, Container, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        sdk = install(s.ns, "8.5.2")
        action = sdk.ChoiceJump("Go north", "north", "owned")
        sdk.renpy.exports = NS(in_fixed_rollback=lambda: False, roll_forward_info=lambda: None)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["rooms"] = Container(Text("Owned you are in the yard. Where next?"), Button("Owned go north", action))
        _sor_enter_pause(s, hard=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned you are in the yard. Where next?"]]
        assert gs["awaited_screens"] == ["rooms"]
    finally:
        s.p.bridge._durability.close()


# ---- Text markup, manual fast continuation, game-menu counters, and utter_restart ----

@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize(
    "source,expected",
    [
        ("I {s}love{/s} like you.", "I ~~love~~ like you."),
        ("Shown{alpha=0} hidden{/alpha} tail", "Shown tail"),
        ("A{alpha=0.5}half{alpha=*0}gone{/alpha}{/alpha}B", "AhalfB"),
        ("A{alpha=-1.0}gone{s}x{/s}{/alpha}{alpha=+0}kept{/alpha}", "Akept"),
        ("Literal {{s} and {{alpha=0} stay", "Literal {s} and {alpha=0} stay"),
    ],
)
def test_sor_strike_and_zero_alpha_render_as_drawn(version: str, source: str, expected: str) -> None:
    from shim_spec_helpers import plain_text_shim

    assert plain_text_shim(version)["_vnf_plain_text"](source, allow=set()) == expected


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_sor_inline_dialogue_image_is_named_not_a_gap(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    plain = plain_text_shim(version)["_vnf_plain_text"]
    assert plain("Got {image=gui/coin.png} 5 coins.", allow=set(), dialogue=True) == "Got <coin> 5 coins."
    assert plain("Got {{image=coin} 5", allow=set(), dialogue=True) == "Got {image=coin} 5"
    assert plain("{image=coin} Pay", allow=set()) == "<coin> Pay"


def _sor_say_sequence(lines, version: str = "8.5.2", kind: str = "adv"):
    from engine_visible_text import engine
    from shim_spec_helpers import _FakeCharacter, _FakeSayNode, _character_callback_env

    mode = "nvl" if kind == "nvl" else None
    characters = {"e": _FakeCharacter("Eileen", mode), "l": _FakeCharacter("Lucy", mode)}
    callback, pushed, state = _character_callback_env(
        _FakeSayNode(), None, None, characters=characters, return_state=True
    )
    ns = callback.__globals__
    native = engine(version)
    ns["renpy"].text, ns["renpy"].character = native.text, native.character
    ns["_vnf_runtime"].timeline_serial = 1
    ns["_vnf_runtime"].last_story = None
    for who, what in lines:
        state.last_say_who, state.last_say_what = who, what
        ns["renpy"].store._last_say_who, ns["renpy"].store._last_say_what = who, what
        if what == "nvl clear":
            continue
        if what == "show sprite":
            observed = load_shim_functions("_vnf_observe_visual", namespace=ns)
            observed["_vnf_observe_visual"]("show", ("sprite",), {})
            continue
        callback("begin", True, what=what, type="nvl" if kind == "nvl" else "say")
    return pushed


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_sor_manual_fast_continuation_publishes_only_appended_text(version: str) -> None:
    pushed = _sor_say_sequence([("e", "Hello.{nw}"), ("e", "Hello.{fast} And goodbye.")], version)
    assert [row["text"] for row in pushed] == ["Hello.", "Hello. And goodbye."]
    assert pushed[1]["extends"] == pushed[0]["story_id"]
    assert pushed[1]["append_text"] == " And goodbye."


@pytest.mark.parametrize(
    "lines",
    [
        [("e", "Hello."), ("e", "Hello. And goodbye.")],
        [("e", "Hello.{nw}"), ("l", "Hello.{fast} And goodbye.")],
        [("e", "Hello.{nw}"), ("e", "Bye.{fast} And goodbye.")],
        [("e", "Hello.{nw}"), ("e", "Hello.{{fast} literal")],
    ],
)
def test_sor_fast_without_proof_stays_separate_line(lines) -> None:
    pushed = _sor_say_sequence(lines)
    assert len(pushed) == 2 and "extends" not in pushed[1] and "append_text" not in pushed[1]


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("page_break", [False, True])
def test_sor_nvl_fast_continuation_keeps_both_page_entries(version: str, page_break: bool) -> None:
    lines = [("e", "Hello.{nw}")] + [(None, "nvl clear")] * page_break + [("e", "Hello.{fast} And goodbye.")]
    pushed = _sor_say_sequence(lines, version, kind="nvl")
    assert [row["text"] for row in pushed] == ["Hello.", "Hello. And goodbye."]
    assert "extends" not in pushed[1] and "append_text" not in pushed[1]


def test_identical_fast_says_repeat_unless_redrawing_a_sprite() -> None:
    repeated = _sor_say_sequence([("e", "Well?"), ("e", "Well?{fast}")])
    assert [row["text"] for row in repeated] == ["Well?", "Well?"]
    assert "extends" not in repeated[1]
    redraw = _sor_say_sequence([("e", "Well?{nw}"), (None, "show sprite"), ("e", "Well?{fast}")])
    assert [row["type"] for row in redraw] == ["dialogue", "show"]


def test_sor_manual_fast_continuation_renders_once() -> None:
    from vnflight.format import build_wait_data

    pushed = _sor_say_sequence([("e", "Hello.{nw}"), ("e", "Hello.{fast} And goodbye.")])
    rows = [dict(row, _seq=seq) for seq, row in enumerate(pushed, 1)]
    assert [row["text"] for row in build_wait_data(rows)["story"]] == ["Hello. And goodbye."]


@pytest.mark.parametrize("menu_context", [False, True])
def test_sor_game_menu_prompts_and_lines_are_not_ending_evidence(menu_context: bool) -> None:
    runtime = NS(_vnf_gameplay_seen=False, _vnf_story_observed=0, _vnf_last_context="in_game")
    ns = load_shim_functions(
        "_vnf_note_gameplay_event",
        "_vnf_note_story_choice",
        "_vnf_in_game_menu_context",
        "_vnf_in_replay",
        namespace={
            "_vnf_runtime": runtime,
            "renpy": NS(store=NS(main_menu=False, _in_replay=None), context=lambda: NS(_menu=menu_context)),
        },
    )
    ns["_vnf_in_engine_startup"] = lambda: False
    ns["_vnf_note_gameplay_event"](dict(type="choice_request", id="r"))
    ns["_vnf_note_gameplay_event"](dict(type="narration", text="Return to the title?"))
    ns["_vnf_note_story_choice"]()
    assert (runtime._vnf_gameplay_seen, runtime._vnf_story_observed) == ((False, 0) if menu_context else (True, 2))


def _sor_utter_restart(session: dict[str, Any], seen: bool = True, story: int = 2, agent: bool = False):
    pushed = []
    runtime = NS(
        _vnf_gameplay_seen=seen,
        _vnf_story_observed=story,
        _vnf_agent_title_return=agent,
        adapter_ending_events=False,
    )
    ns = load_shim_functions(
        "_vnf_note_utter_restart_return",
        "_vnf_publish_utter_restart_return",
        "_vnf_classify_title_return",
        namespace={
            "_vnf_runtime": runtime,
            "renpy": NS(session=session),
            "_vnf_client": NS(push_event=pushed.append),
            "_vnf_log": lambda *_a: None,
        },
    )
    ns["_vnf_note_utter_restart_return"]()
    runtime._vnf_gameplay_seen, runtime._vnf_story_observed = False, 0
    runtime._vnf_agent_title_return = False
    ns["_vnf_publish_utter_restart_return"]()
    return [row["type"] for row in pushed], pushed, runtime


def test_sor_utter_restart_after_story_is_inferred_ending_after_reset() -> None:
    types_out, pushed, runtime = _sor_utter_restart({})
    assert types_out == ["ending", "left_to_title"] and pushed[0]["basis"] == "inferred"
    assert runtime._vnf_gameplay_seen is False and runtime._vnf_story_observed == 0
    assert runtime.utter_restart_return is None


def test_sor_utter_restart_without_story_or_by_agent_only_leaves_to_title() -> None:
    assert _sor_utter_restart({}, story=0)[0] == ["left_to_title"]
    types_out, pushed, _ = _sor_utter_restart({}, agent=True)
    assert types_out == ["left_to_title"] and pushed[0]["caused_by"] == "agent"


@pytest.mark.parametrize(
    "session",
    [{"_reload": True}, {"_reload_slot": "_reload-1"}, {"_reload_screen": "preferences"}, {"_main_menu_screen": "load"}],
)
def test_sor_development_reload_is_not_return_to_title(session: dict[str, Any]) -> None:
    assert _sor_utter_restart(session)[0] == []


def test_sor_first_init_or_title_restart_publishes_nothing() -> None:
    assert _sor_utter_restart({}, seen=False)[0] == []

# ---- Title context nested dialogue, title-showing predicate, and main-menu context stamps ----

def _sor_make_title_context_shim(screens: dict[str, Any], main_menu: bool, menu_ctx: bool, events: list[Any]):
    import time as time_mod
    import traceback

    clock = [100.0]
    renpy = NS(
        store=NS(main_menu=main_menu, gui=None),
        exports=NS(get_screen=lambda name, layer=None: screens.get(name), current_interact_type=lambda: "say"),
        context=lambda: NS(_menu=menu_ctx),
        loadsave=NS(list_slots=lambda: []),
    )
    runtime = NS(
        _vnf_last_context="main_menu",
        _vnf_last_context_time=0.0,
        _vnf_last_save_permission=None,
        _vnf_gameplay_seen=False,
        _vnf_story_observed=0,
        _vnf_agent_title_return=False,
        adapter_ending_events=False,
        _vnf_auto_advance_active=False,
    )
    ns = load_shim_functions(
        "_vnf_detect_context",
        "_vnf_is_generic_game_menu_showing",
        namespace=dict(
            renpy=renpy,
            _vnf_runtime=runtime,
            vnf_player=NS(enabled=True, debug=True, auto_advance_on_start=True),
            _vnf_clock=lambda: clock[0],
            _vnf_in_replay=lambda: False,
            _vnf_in_engine_startup=lambda: False,
            _vnf_rewind_refusal_reason=lambda: ("x", "y"),
            _vnf_capture_inventory_stats=lambda: (None, None),
            _vnf_save_permission_prompt=lambda: None,
            _vnf_get_showing_screens=lambda: list(screens.items()),
            _vnf_client=NS(push_event=events.append),
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_time_module=time_mod,
            _vnf_log=lambda *_a: None,
            _vnf_enable_auto_advance=lambda: events.append("auto_advance_enabled"),
            _VNF_CONTROL_EXCEPTIONS=(),
            _vnf_tb_module=traceback,
        ),
    )
    return ns, renpy, runtime, clock


@pytest.mark.parametrize("engine", ["6.99", "7.5", "8.5"])
def test_sor_title_context_dialogue_allows_advance_and_auto_advance(engine: str) -> None:
    from shim_spec_helpers import GUARD_MATRIX_SAY, run_interaction_guard_scenario

    cases = {
        "plain_dialogue (control)": dict(screens=[GUARD_MATRIX_SAY], itype="say"),
        "before_main_menu say": dict(screens=[GUARD_MATRIX_SAY], itype="say", main_menu=True, menu_ctx=True),
        "title call_in_new_context say": dict(screens=[GUARD_MATRIX_SAY], itype="say", main_menu=True, menu_ctx=True),
    }
    for name, sc in cases.items():
        result = run_interaction_guard_scenario(name, sc, engine)
        assert result["advance"] is None and result["auto"].startswith("fired"), (name, result)


@pytest.mark.parametrize(
    "main_menu,screens,expected",
    [
        (True, {}, False),
        (True, {"main_menu": object()}, True),
        (True, {"menu": object()}, True),
        (False, {"main_menu": object()}, False),
    ],
)
def test_sor_title_showing_predicate_and_owner_main_menu(
    main_menu: bool, screens: dict[str, Any], expected: bool
) -> None:
    renpy = NS(store=NS(main_menu=main_menu), exports=NS(get_screen=lambda name, layer=None: screens.get(name)))
    ns = load_shim_functions("_vnf_title_showing", namespace=dict(renpy=renpy))
    assert ns["_vnf_title_showing"]() is expected
    renpy_empty = NS(store=NS(main_menu=True), exports=NS(get_screen=lambda _name, layer=None: None))
    ns_owner = load_shim_functions("_vnf_interaction_owner", namespace=dict(renpy=renpy_empty))
    ns_owner["renpy"] = renpy_empty
    assert ns_owner["_vnf_title_showing"]() is False


def test_sor_shim_classifies_leaving_gameplay_for_main_menu_context_once_and_clears_stale_attribution() -> None:
    events: list[Any] = []
    ns, _renpy, runtime, clock = _sor_make_title_context_shim({}, True, True, events)
    runtime._vnf_last_context = "in_game"
    runtime._vnf_gameplay_seen = True
    runtime._vnf_story_observed = 2
    ns["_vnf_detect_context"]()
    assert [e.get("type") for e in events if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")] == [
        "ending",
        "left_to_title",
    ]
    del events[:]
    ns["renpy"].exports.get_screen = lambda name, layer=None: NS(screen_name=("main_menu",)) if name == "main_menu" else None
    clock[0] += 1
    runtime._vnf_last_context_time = None
    ns["_vnf_detect_context"]()
    assert not [e for e in events if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")]

    events2: list[Any] = []
    ns2, _renpy2, rt2, _clock2 = _sor_make_title_context_shim({}, True, True, events2)
    rt2._vnf_last_context = "in_game"
    rt2._vnf_gameplay_seen = False
    rt2._vnf_agent_title_return = True
    ns2["_vnf_detect_context"]()
    assert rt2._vnf_agent_title_return is False
    assert not [e for e in events2 if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")]


@pytest.mark.parametrize("menu_screen,expected", [(False, False), (True, True)])
def test_sor_inherited_menu_flag_is_not_game_menu_without_menu_screen(menu_screen: bool, expected: bool) -> None:
    showing = [("game_menu_page", NS(tag="menu"))] if menu_screen else []
    renpy = NS(
        store=NS(main_menu=True),
        context=lambda: NS(_menu=True),
        exports=NS(get_screen=lambda _name, layer=None: None, current_interact_type=lambda: "misc"),
    )
    ns = load_shim_functions(
        "_vnf_is_generic_game_menu_showing",
        namespace=dict(renpy=renpy, _vnf_get_showing_screens=lambda: [("menu", s) for _t, s in showing]),
    )
    ns["renpy"] = renpy
    assert ns["_vnf_is_generic_game_menu_showing"](allow_main_menu=True, require_menu_tag=False) is expected


@pytest.mark.parametrize("title_drawn,rows", [(False, ["Continue (click outside)"]), (True, [])])
def test_sor_native_dismiss_row_follows_title_showing_and_shim_stamps_main_menu_fact(
    title_drawn: bool, rows: list[str]
) -> None:
    from shim_loader import SHIM
    from shim_spec_helpers import dismiss_environment

    p = dismiss_environment()
    p.renpy.store.main_menu = True
    screens = {"main_menu": object()} if title_drawn else {}
    p.renpy.exports = NS(get_screen=lambda name, layer=None: screens.get(name))
    found = p.ns["_vnf_native_dismiss_rows"]() or []
    assert [row.get("label") for row in found] == rows

    source = " ".join(SHIM.read_text(encoding="utf-8").split())
    assert source.count('event["main_menu_context"] = bool(getattr(renpy.store, "main_menu", False))') == 2
    assert 'if (event.get("type") in ("dialogue", "narration", "say") and "main_menu_context" not in event):' in source
# ---------------------------------------------------------------------------
# Visible text tags, alt speaker plates, virtual pointer, screen categories,
# early screen build stack restoration, and NVL head-trim delta retention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_sor_space_tag_separates_words_and_preserves_escaped_braces(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    ns = plain_text_shim(version)
    assert ns["_vnf_plain_text"]("Word{space=20}word", allow=[]) == "Word word"
    assert ns["_vnf_plain_text"]("Keep {{space=20} escaped", allow=[]) == "Keep {space=20} escaped"


@pytest.mark.parametrize("version", ["7.5.2", "8.2.3"])
@pytest.mark.parametrize(
    "who, expected",
    [
        ("{image=side_eileen_icon.png}{alt}Eileen{/alt}", ("dialogue", "Eileen")),
        ("Eileen", ("dialogue", "Eileen")),
    ],
)
def test_sor_icon_speaker_name_uses_alt_text_in_character_callback(
    version: str, who: str, expected: tuple[str, str]
) -> None:
    from shim_spec_helpers import _FakeSayNode, _character_callback_env, plain_text_shim

    plain = plain_text_shim(version)["_vnf_plain_text"]
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who=None,
        last_say_what=None,
        engine_version=tuple(int(part) for part in version.split(".")),
    )
    g = callback.__globals__
    g.update(
        _vnf_plain_text=plain,
        _vnf_text=str,
        _vnf_extend_delta=lambda *a, **k: None,
        _vnf_publish_story_event=lambda event, *parent: pushed.append(event),
        _vnf_take_shim_advance=lambda: True,
        _vnf_clock=lambda: 0.0,
        _vnf_engine_entry=lambda *a, **k: None,
        _vnf_extend_scope=lambda: None,
        _vnf_menu_redisplay_statement=lambda: False,
    )
    g["_vnf_runtime"] = type(
        "R",
        (),
        dict(
            drawing_empty_window=False,
            say_owner=None,
            _vnf_last_shim_action_time=None,
            display_say_payload=(who, "I'm right here."),
        ),
    )()
    callback("begin", True, type="say")
    assert (pushed[0]["type"], pushed[0].get("character")) == expected


@pytest.mark.parametrize("version", ["7.5.2", "8.2.3"])
def test_sor_nvl_entry_event_resolves_same_alt_speaker_name_as_callback(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    ns = plain_text_shim(version, "_vnf_nvl_entry_event")
    ns["_vnf_text"] = str
    row = ns["_vnf_nvl_entry_event"](
        ("{image=side_eileen_icon.png}{alt}Eileen{/alt}", "Hello there.", {})
    )
    assert (row["type"], row.get("character"), row["text"]) == (
        "dialogue",
        "Eileen",
        "Hello there.",
    )


def _sor_virtual_mouse_tracker(pointer: list[tuple[int, int]]):
    import ast
    from shim_spec_helpers import parse_shim_python

    node = next(
        n
        for n in parse_shim_python().body
        if isinstance(n, ast.ClassDef) and n.name == "_VNFMouseTracker"
    )
    ns = {
        "_VNF_NATIVE_OBJECT_TYPE": object,
        "vnf_player": NS(move_host_pointer=True),
        "_vnf_exception": NS(exception_flag=False),
        "renpy": NS(
            game=NS(after_rollback=False),
            display=NS(draw=NS(get_mouse_pos=lambda: pointer[0])),
        ),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<tracker>", "exec"), ns)
    return ns["_VNFMouseTracker"]()


def test_sor_virtual_mouse_tracker_treats_parked_scaled_pointer_and_first_read_as_idle() -> None:
    pointer = [(640, 360)]
    mouse = _sor_virtual_mouse_tracker(pointer)
    mouse.parked(640, 360)
    assert mouse.is_user_active() is False
    pointer[0] = (900, 500)
    assert mouse.is_user_active() is True

    initial_pointer = [(700, 500)]
    fresh_mouse = _sor_virtual_mouse_tracker(initial_pointer)
    assert fresh_mouse.is_user_active() is False
    assert (fresh_mouse.park_x, fresh_mouse.park_y) == (700, 500)


def _sor_real_screen_category_classifier():
    import ast
    from shim_spec_helpers import parse_shim_python

    ns = load_shim_functions("_vnf_categorize_action")
    constants = {
        "_VNF_SCREEN_CATEGORIES",
        "_VNF_NAV_ACTIONS",
        "_VNF_QUICK_FILE_ACTIONS",
        "_VNF_FILE_SLOT_SCREENS",
    }
    nodes = [
        node
        for node in parse_shim_python().body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in constants for target in node.targets)
    ]
    assert len(nodes) == len(constants)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<real-screen-categories>", "exec"), ns)
    return ns["_vnf_categorize_action"]


@pytest.mark.parametrize(
    "screen",
    [
        "doubleimage",
        "doubleimage2",
        "tutorialtooltips",
        "characterstatus",
        "shopscreen",
        "my_shopscreen_widget",
        "achievements",
        "notifyimage",
        "mundanejob",
    ],
)
def test_sor_game_specific_screen_names_do_not_reclassify_unrelated_controls(screen: str) -> None:
    from vnflight.format import _categorize_button

    categorize = _sor_real_screen_category_classifier()
    assert categorize(dict(source="button", screen=screen, actions=["SetField"])) == "other"
    assert categorize(dict(source="button", screen=screen, actions=["Return"])) == "choice"
    if screen not in ("shopscreen", "my_shopscreen_widget"):
        assert _categorize_button(
            dict(label="Unlock gallery", screen=screen, actions=["Return"])
        ) not in (None, "info")


def test_sor_generic_screen_categories_and_adapter_overrides_remain_available() -> None:
    categorize = _sor_real_screen_category_classifier()
    assert categorize(dict(source="button", screen="hud", actions=["NullAction"])) == "info"
    assert (
        categorize(
            dict(
                source="button",
                screen="custom",
                actions=["SetField"],
                _interaction_type="shop",
            )
        )
        == "shop"
    )


def _sor_early_screen_build_fixture(failure: BaseException, control_cls: type[BaseException]):
    ui = NS(stack=["transient"], at_stack=[], imagemap_stack=[])
    ns = load_shim_functions(
        "_vnf_build_screen_early",
        namespace=dict(
            _VNF_CONTROL_EXCEPTIONS=(control_cls,),
            _vnf_is_sequence=lambda value: isinstance(value, list),
        ),
    )
    ns["renpy"].ui = ui

    class Screen:
        child = None

        def update(self) -> None:
            ui.stack.extend(["fixed", "vbox"])
            ui.at_stack.append("at")
            raise failure

    return ns, ui, Screen()


def test_sor_early_screen_build_restores_ui_stacks_propagates_jumps_and_owns_root_update() -> None:
    from shim_spec_helpers import SHIM

    class ControlFlow(BaseException):
        pass

    ns, ui, screen = _sor_early_screen_build_fixture(
        NameError("name 'missing' is not defined"), ControlFlow
    )
    ns["_vnf_build_screen_early"](screen)
    assert ui.stack == ["transient"] and ui.at_stack == [] and ui.imagemap_stack == []

    ns_jump, _, jump_screen = _sor_early_screen_build_fixture(ControlFlow(), ControlFlow)
    with pytest.raises(ControlFlow):
        ns_jump["_vnf_build_screen_early"](jump_screen)

    source = SHIM.read_text(encoding="utf-8")
    assert source.count("root.update()") == 1 and "scr.update()" not in source


def test_sor_nvl_delta_start_retains_head_trim_suffix_and_replays_ambiguous_turnover() -> None:
    delta = load_shim_functions("_vnf_nvl_delta_start")["_vnf_nvl_delta_start"]

    previous = [("E", "line %d" % i) for i in range(1, 11)]
    assert delta(previous, previous[1:] + [("E", "line 11")], len(previous)) == 9

    turnover_prev = [("E", "a"), ("E", "b"), ("E", "Yes.")]
    assert delta(turnover_prev, [("E", "Yes."), ("E", "new")], len(turnover_prev)) == 0

    append_prev = [("E", "a"), ("E", "b")]
    assert delta(append_prev, append_prev + [("E", "c")], 2) == 2

    cap_prev = [("E", "line 1"), ("E", "line 2")]
    assert delta(cap_prev, cap_prev[1:], 2) == 1

    rep_prev = [("E", "A"), ("E", "C"), ("E", "C"), ("E", "C")]
    assert delta(rep_prev, [("E", "C")] * 4, 4) == 0


# ---- Visual page-sampling hints, transform fades, and room-hold screenshot settling ----


@pytest.mark.parametrize("hint", ["readiness", "sample_ready"])
def test_sor_visual_delayed_content_and_hint_veto_validation(hint: str) -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, rt, now, captures, visible, redraws = visual_capture_model()
    ready = [False]
    ns["_vnf_register_visual_screen"]("owned", kind="terminal", **{hint: lambda _row: ready[0]})
    visual_capture_observe(ns, "Owned sparse heading")
    for moment in (2, 10, 40):
        now[0] = moment
        visual_capture_observe(ns, "Owned sparse heading")
        assert not visual_capture_draw(ns)
    assert not redraws and not captures and rt.visual_candidate["sent"] == 0
    ready[0] = True
    visual_capture_observe(ns, "Owned populated content")
    assert redraws
    now[0] += 0.4
    visual_capture_observe(ns, "Owned populated content")
    visible["owned"].slow = True
    if hint == "sample_ready":
        assert not visual_capture_draw(ns)
        now[0] += 10
    assert visual_capture_draw(ns) and len(captures) == 1

    ns_v, rt_v, _, cap_v, _, _ = visual_capture_model()
    ns_v = load_shim_functions("_vnf_finish_visual_view", namespace=ns_v)
    iface_v = NS(surftree=object(), trans_pause=False)
    ns_v["renpy"].game = NS(interface=iface_v)
    ns_v["_vnf_register_visual_screen"]("owned", kind="terminal", readiness=lambda _r: False, sample_ready=lambda _r: True)
    visual_capture_observe(ns_v)
    ns_v["_vnf_visual_selected_after_draw"](iface_v)
    assert not ns_v["_vnf_finish_visual_view"]("owned") and not cap_v

    ns_b, rt_b, _, _, _, _ = visual_capture_model()
    ns_b["_vnf_register_visual_screen"]("owned", kind="terminal")
    visual_capture_observe(ns_b)
    ns_b["_vnf_register_visual_screen"]("owned", kind="terminal", sample_ready=lambda _r: "yes")
    with pytest.raises(ValueError):
        visual_capture_observe(ns_b)
    assert rt_b.visual_candidate is None


def test_sor_visual_sparse_short_page_closes_and_new_revision_gets_fresh_budget() -> None:
    from shim_spec_helpers import visual_capture_model, visual_capture_observe

    ns, rt, now, captures, _, _ = visual_capture_model()
    ns = load_shim_functions("_vnf_finish_visual_view", namespace=ns)
    interface = NS(surftree=object(), trans_pause=False)
    ns["renpy"].game = NS(interface=interface)
    ns["_vnf_capture_screenshot"] = lambda **kw: captures.append(kw) or True
    ns["_vnf_register_visual_screen"](
        "owned", kind="terminal", revision=lambda row: row["page"], sample_ready=lambda _row: False
    )
    visual_capture_observe(ns, "Owned brief page", page="one")
    now[0] = 40
    assert not ns["_vnf_visual_selected_after_draw"](interface)
    first_occ = rt.visual_view["occurrence"]
    assert ns["_vnf_finish_visual_view"]("owned") and not ns["_vnf_finish_visual_view"]("owned")
    visual_capture_observe(ns, "Owned next page", page="two")
    assert rt.visual_view["occurrence"] != first_occ
    assert not ns["_vnf_finish_visual_view"]("owned")
    interface.surftree = object()
    ns["_vnf_visual_selected_after_draw"](interface)
    assert ns["_vnf_finish_visual_view"]("owned") and len(captures) == 2
    assert captures[0]["view"]["occurrence"] != captures[1]["view"]["occurrence"]


def _sor_visual_transform(ns: dict[str, Any], alpha: float = 0.0) -> Any:
    node = NS(state=NS(alpha=alpha), slow=False, children=[])
    ns["_vnf_is_displayable"] = lambda n, kind: kind == "Transform" and hasattr(n, "state")
    ns["_vnf_displayable_children"] = lambda n: getattr(n, "children", [])
    return node


def _sor_visual_scene():
    from shim_spec_helpers import postrender_screenshot_environment

    ns, iface, _ = postrender_screenshot_environment()
    now, captures, screens = [0.0], [], {}
    ns["vnf_player"].see_visuals = True
    ns["_vnf_clock"] = lambda: now[0]
    ns["_vnf_client"] = NS(_visual_last_context=(1, 1))
    ns["renpy"].get_screen = screens.get
    ns["_vnf_visual_live_screens"] = lambda: list(screens.items())
    ns["_vnf_capture_screenshot"] = lambda **kw: captures.append(kw) or True
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"])]
    return ns, iface, now, captures, screens


def test_sor_visual_terminal_scraper_intervals_typewriter_fade_and_map_timing() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, _, now, captures, _, _ = visual_capture_model()
    ns["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    for idx in range(9):
        now[0] = idx * 0.5
        visual_capture_observe(ns, "Owned growing signal " + str(idx))
        visual_capture_draw(ns)
        now[0] += 0.2
        visual_capture_draw(ns)
    assert len(captures) == 1 and captures[0]["view"]["stage"] == "sample"
    now[0] = 4.5
    visual_capture_observe(ns, "Owned growing signal 8")
    assert not visual_capture_draw(ns)
    now[0] = 5.1
    assert visual_capture_draw(ns) and [c["view"]["stage"] for c in captures] == ["sample", "settled"]
    for idx in range(20):
        now[0] += 1
        visual_capture_observe(ns, "Further text " + str(idx))
        assert not visual_capture_draw(ns)

    ns_tw, _, now_tw, cap_tw, vis_tw, _ = visual_capture_model()
    ns_tw["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    vis_tw["owned"].slow = True
    visual_capture_observe(ns_tw)
    now_tw[0] = 2.1
    visual_capture_observe(ns_tw)
    assert visual_capture_draw(ns_tw)
    now_tw[0] = 5
    assert not visual_capture_draw(ns_tw)
    vis_tw["owned"].slow = False
    assert visual_capture_draw(ns_tw) and cap_tw[-1]["view"]["stage"] == "settled"

    ns_fd, _, now_fd, cap_fd, vis_fd, _ = visual_capture_model()
    node_fd = vis_fd["owned"] = _sor_visual_transform(ns_fd)
    ns_fd["_vnf_register_visual_screen"]("owned", readiness=lambda _r: True)
    visual_capture_observe(ns_fd)
    assert not visual_capture_draw(ns_fd)
    for idx in range(1, 11):
        now_fd[0] = idx / 10
        node_fd.state.alpha = idx / 10
        assert not visual_capture_draw(ns_fd)
    now_fd[0] = 1.4
    assert visual_capture_draw(ns_fd) and len(cap_fd) == 1

    ns_mp, _, now_mp, cap_mp, _, _ = visual_capture_model()
    ns_mp["_vnf_register_visual_screen"]("owned", kind="map")
    visual_capture_observe(ns_mp)
    assert not visual_capture_draw(ns_mp)
    now_mp[0] = 0.2
    assert visual_capture_draw(ns_mp) and len(cap_mp) == 1


def test_sor_visual_looping_transform_bounded_samples_and_empty_shell_suppression() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    for kind, stages, expected in (("terminal", 2, 2), ("map", 1, 1)):
        ns, rt, now, captures, visible, redraws = visual_capture_model()
        node = visible["owned"] = _sor_visual_transform(ns)
        ns["_vnf_register_visual_screen"]("owned", kind=kind, stages=stages)
        visual_capture_observe(ns)
        for idx in range(110):
            now[0] = idx / 10
            node.state.alpha = idx % 2
            visual_capture_draw(ns)
        count = len(redraws)
        assert len(captures) == expected and rt.visual_candidate["sent"] == stages
        assert all(c["view"]["stage"] == "sample" for c in captures)
        now[0] = 12
        visual_capture_draw(ns)
        assert len(redraws) == count

    ns_e, rt_e, now_e, cap_e, vis_e, _ = visual_capture_model()
    node_e = vis_e["owned"] = _sor_visual_transform(ns_e)
    ns_e["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    visual_capture_observe(ns_e, text="")
    for idx in range(110):
        now_e[0] = idx / 10
        node_e.state.alpha = idx % 2
        visual_capture_draw(ns_e)
    assert not cap_e and rt_e.visual_candidate["sent"] == 0


@pytest.mark.parametrize("end", ["unchanged", "timeline", "disabled", "loop"])
def test_sor_visual_scenery_faded_overlay_transparent_followup_and_timeline_bounds(end: str) -> None:
    if end == "unchanged":
        ns_f, iface_f, now_f, cap_f, scr_f = _sor_visual_scene()
        node_f = scr_f["owned_room"] = _sor_visual_transform(ns_f)
        for at, alpha in ((0.5, 0), (0.8, 0.3), (1.1, 0.6), (1.5, 1)):
            now_f[0] = at
            node_f.state.alpha = alpha
            ns_f["_vnf_request_screenshot"]("interaction")
            ns_f["_vnf_screenshot_after_draw"](iface_f)
            assert len([c for c in cap_f if c.get("triggers")]) == 1
        now_f[0] = 2.1
        ns_f["_vnf_screenshot_after_draw"](iface_f)
        assert cap_f[-1] == dict(triggers=["presentation_change"])
        for idx in range(3):
            now_f[0] += 1
            node_f.text = "Owned later dialogue " + str(idx)
            ns_f["_vnf_screenshot_after_draw"](iface_f)
        assert len([c for c in cap_f if c.get("triggers")]) == 2

        ns_t, iface_t, now_t, cap_t, scr_t = _sor_visual_scene()
        node_t = scr_t["owned_room"] = _sor_visual_transform(ns_t)
        ns_t["_vnf_capture_screenshot"] = lambda **_kw: None
        for at in (0.5, 1.1):
            now_t[0] = at
            ns_t["_vnf_screenshot_after_draw"](iface_t)
        assert ns_t["_vnf_runtime"].visual_scene_followup is not None
        node_t.state.alpha = 1
        now_t[0] = 2
        ns_t["_vnf_screenshot_after_draw"](iface_t)
        ns_t["_vnf_capture_screenshot"] = lambda **kw: cap_t.append(kw) or True
        now_t[0] = 2.6
        ns_t["_vnf_screenshot_after_draw"](iface_t)
        assert cap_t[-1] == dict(triggers=["presentation_change"]) and ns_t["_vnf_runtime"].visual_scene_followup is None

    ns, iface, now, captures, screens = _sor_visual_scene()
    if end != "unchanged":
        screens["owned_room"] = _sor_visual_transform(ns)
    if end == "timeline":
        ns["_vnf_runtime"].timeline_serial += 1
    if end == "disabled":
        ns["vnf_player"].screenshot_enabled = False
    for idx in range(1, 90):
        now[0] = idx / 10
        if end == "loop":
            screens["owned_room"].state.alpha = idx % 2
        ns["_vnf_screenshot_after_draw"](iface)
    expected = [dict(triggers=["scene_change"])] + ([dict(triggers=["presentation_change"])] if end == "loop" else [])
    assert captures == expected and ns["_vnf_runtime"].visual_scene_followup is None


class _SorOwnedTransition:
    pass


class _SorOwnedStillHold(_SorOwnedTransition):
    def __init__(self, new_widget: Any, old_widget: Any = None):
        self.new_widget, self.old_widget = new_widget, old_widget


def _sor_room_hold():
    ns, iface, now, captures, screens = _sor_visual_scene()
    captures[:] = []
    ns["renpy"].display.transition = NS(Transition=_SorOwnedTransition, NoTransition=_SorOwnedStillHold)
    ns["_vnf_displayable_children"] = lambda node: getattr(node, "children", [])
    ns["_vnf_slow_text_ids"] = lambda root: [1] if getattr(root, "slow", False) else []
    still = _SorOwnedStillHold(NS(children=[]), _SorOwnedTransition())
    root = NS(children=[still])
    ns["_vnf_runtime"].key_event_frame = (root, ns["renpy"].game.context(), 1)
    iface.trans_pause = True
    ns["_vnf_request_screenshot"]("scene_change")
    return ns, iface, now, captures, screens, still, root


@pytest.mark.parametrize("kind", ["fade", "nested_fade", "custom_hold", "stale_frame", "unknown", "oversize"])
def test_sor_visual_only_current_unblended_sdk_hold_can_capture_during_transition(kind: str) -> None:
    ns, iface, _now, captures, _screens, hold, root = _sor_room_hold()
    if kind == "fade":
        root.children = [_SorOwnedTransition()]
    elif kind == "nested_fade":
        hold.new_widget.children = [_SorOwnedTransition()]
    elif kind == "custom_hold":
        class CustomHold(_SorOwnedStillHold):
            pass
        root.children = [CustomHold(NS(children=[]))]
    elif kind == "stale_frame":
        ns["_vnf_runtime"].key_event_frame = (root, object(), 1)
    elif kind == "unknown":
        ns["renpy"].display.transition = NS()
    elif kind == "oversize":
        hold.new_widget.children = [NS(children=[]) for _ in range(520)]
    ns["_vnf_screenshot_after_draw"](iface)
    assert not any(c.get("triggers") for c in captures)
    assert ns["_vnf_runtime"]._vnf_screenshot_pending.get("scene_change")


def test_sor_visual_room_hold_nvl_terminal_readiness_and_scene_screen_modes() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, iface, now, captures, screens, _, root = _sor_room_hold()
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"])]
    iface.trans_pause = False
    now[0] = 0.4
    screens["nvl"] = NS(children=[], slow=False)
    ns["_vnf_screenshot_after_draw"](iface)
    now[0] = 1.0
    root.slow = True
    ns["_vnf_screenshot_after_draw"](iface)
    assert len(captures) == 1
    root.slow = False
    now[0] = 1.1
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"]), dict(triggers=["presentation_change"])]
    for idx in range(20):
        now[0] += 0.3
        screens["nvl"].text = "Owned changing text " + str(idx)
        ns["_vnf_screenshot_after_draw"](iface)
    assert len(captures) == 2

    ns_dis, iface_dis, _, cap_dis, _, _, _ = _sor_room_hold()
    ns_dis["vnf_player"].see_visuals = False
    ns_dis["_vnf_screenshot_after_draw"](iface_dis)
    assert not any(c.get("triggers") for c in cap_dis)

    for scraped in (False, True):
        ns_tr, iface_tr, _, cap_tr, scr_tr, _, _ = _sor_room_hold()
        ns_tr["_vnf_visual_screens"]["owned_terminal"] = ("terminal", 2, None, None, None)
        scr_tr["owned_terminal"] = NS(children=[])
        if scraped:
            ns_tr["_vnf_runtime"].visual_candidate = dict(ready=False)
        ns_tr["_vnf_screenshot_after_draw"](iface_tr)
        assert not any(c.get("triggers") for c in cap_tr) and ns_tr["_vnf_runtime"]._vnf_screenshot_pending.get("scene_change")

    ns_so, iface_so, _, cap_so, scr_so, _, _ = _sor_room_hold()
    ns_so["vnf_player"].visual_screens = False
    ns_so["_vnf_visual_screens"]["owned_terminal"] = ("terminal", 2, None, None, None)
    scr_so["owned_terminal"] = NS(children=[])
    ns_so["_vnf_runtime"].visual_candidate = dict(ready=False)
    ns_so["_vnf_screenshot_after_draw"](iface_so)
    assert cap_so == [dict(triggers=["scene_change"])] and ns_so["_vnf_runtime"].visual_scene_followup is None

    ns_sc, iface_sc, _, cap_sc, _ = _sor_visual_scene()
    ns_sc["vnf_player"].visual_scenes = False
    ns_sc["_vnf_client"]._visual_last_context = None
    cap_sc.clear()
    ns_sc["_vnf_request_screenshot"]("scene_change")
    ns_sc["_vnf_screenshot_after_draw"](iface_sc)
    assert cap_sc == [{}]
    ns_m, _, now_m, cap_m, _, _ = visual_capture_model()
    ns_m["vnf_player"].visual_scenes = False
    ns_m["_vnf_register_visual_screen"]("owned", kind="map")
    visual_capture_observe(ns_m)
    now_m[0] = 0.5
    visual_capture_draw(ns_m)
    assert [c["triggers"] for c in cap_m] == [["selected_view"]]


def test_duplicate_text_removal_keeps_parallel_metadata_arrays_aligned() -> None:
    from shim_spec_helpers import Container, Text, scrape, shim

    ns = load_shim_functions("_vnf_transform_drop_duplicate_texts", namespace=shim())
    shared = Text("Shared")
    tree = Container(
        Container(Text("STR"), Text("DEX")),
        shared,
        Container(shared),
        Container(Text("5"), Text("5")),
    )
    data = scrape(ns, tree)
    data["_tag"] = "stats"
    data["_text_sections"] = [f"sec-{idx}" for idx in range(len(data["texts"]))]
    orig_texts = list(data["texts"])
    orig_paths = list(data["_text_paths"])
    orig_sections = list(data["_text_sections"])
    orig_ids = list(data["_text_ids"])
    assert orig_texts == ["STR", "DEX", "Shared", "Shared", "5", "5"]

    screen, = ns["_vnf_transform_drop_duplicate_texts"]([data])
    kept = [0, 1, 2, 4, 5]
    assert screen["texts"] == [orig_texts[i] for i in kept]
    assert screen["_text_paths"] == [orig_paths[i] for i in kept]
    assert screen["_text_sections"] == [orig_sections[i] for i in kept]
    assert screen["_text_ids"] == [orig_ids[i] for i in kept]
    reshaped = dict(texts=["A", "A", "B"], _text_ids=[1, 2], _text_paths=[(0,), (1,), (2,)])
    screen_reshaped, = ns["_vnf_transform_drop_duplicate_texts"]([reshaped])
    assert screen_reshaped["texts"] == ["A", "B"] and screen_reshaped["_text_paths"] == [(0,), (2,)]


def test_inventory_stats_capture_is_value_copy_and_preserves_caller_unsupported_keys() -> None:
    inventory: list[dict[Any, Any]] = [{"name": "Sword"}]
    stats: dict[Any, Any] = {"skills": {"sword": 1}}
    ns = load_shim_functions(
        "_vnf_capture_inventory_stats",
        namespace={"_vnf_get_inventory_stats": lambda: (inventory, stats), "_VNF_CONTROL_EXCEPTIONS": ()},
    )
    before = ns["_vnf_capture_inventory_stats"]()
    inventory[0]["name"] = "Shield"
    stats["skills"]["sword"] = 2
    after = ns["_vnf_capture_inventory_stats"]()
    assert before == ([{"name": "Sword"}], {"skills": {"sword": 1}})
    assert after != before

    inv_unsup: list[dict[Any, Any]] = [{"name": "Sword", ("unsupported",): "ignored", "stats": {"damage": 4}}]
    stats_unsup: dict[Any, Any] = {"health": 12, ("unsupported",): 1, "skills": {"sword": 2, (1, 2): 3}}
    ns2 = load_shim_functions(
        "_vnf_capture_inventory_stats",
        namespace={"_vnf_get_inventory_stats": lambda: (inv_unsup, stats_unsup), "_VNF_CONTROL_EXCEPTIONS": ()},
    )
    result = ns2["_vnf_capture_inventory_stats"]()
    assert result == ([{"name": "Sword", "stats": {"damage": 4}}], {"health": 12, "skills": {"sword": 2}})
    assert ("unsupported",) in inv_unsup[0]
    stats_unsup["skills"]["sword"] = 99
    assert result[1]["skills"]["sword"] == 2


def test_label_callback_engine_control_flow_is_not_swallowed() -> None:
    class Jump(Exception):
        pass

    calls: list[Any] = []
    jump = Jump()

    def game(*_a: Any) -> None:
        raise jump

    config = NS(label_callback=game)
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        namespace={
            "renpy": NS(config=config),
            "vnf_player": NS(enabled=True),
            "_vnf_runtime": NS(),
            "_VNF_NATIVE_LIST_TYPE": list,
            "_VNF_CONTROL_EXCEPTIONS": (Jump,),
            "_vnf_text": str,
            "_vnf_log": calls.append,
        },
    )
    ns["_vnf_register_label_callback"](lambda *_a: calls.append("mod"))
    with pytest.raises(Jump) as raised:
        config.label_callback("start", False)
    assert raised.value is jump and calls == ["mod"]


@pytest.mark.parametrize("with_blocker", [False, True])
def test_blocker_and_failure_after_delivered_step_may_have_applied(with_blocker: bool) -> None:
    from vnflight import handlers
    from vnflight.action_outcome import action_verdict

    published: list[dict[str, Any]] = []
    steps = [{"type": "click_button", "label": "Open map"}, {"type": "click_button", "label": "Pick herb"}]
    preresolve = NS(
        steps=steps,
        delivered=True,
        step_idx=1,
        button_only=False,
        in_flight=False,
        final_target=1,
        final_value_map={1: "b"},
        step_start=None,
        step_focus=False,
    )
    preresolve.reset = lambda: steps.__delitem__(slice(None))
    request = NS(
        action_nonce="n1",
        choice_attempt=None,
        obs_start=None,
        obs_target=None,
        received_action=None,
        focus_applied=False,
        scroll_correction=False,
        state=None,
        obs_deadline=None,
    )
    stubs: dict[str, Any] = {
        "_VNF_NATIVE_DICT_TYPE": dict,
        "_vnf_preresolve": preresolve,
        "_vnf_request": request,
        "_VNFRequestState": NS(POLLING="polling"),
        "_vnf_engine_entry": lambda fn, *a, **k: fn(*a, **k),
        "_vnf_release_choice_scroll": lambda: None,
        "_vnf_unblock_mouse": lambda: None,
        "_vnf_runtime": NS(action_binding_counts={}, active_menu_serial=1, timeline_serial=1),
        "_vnf_finish_choice_attempt": lambda attempt, success, error, resolution=None: error,
        "_vnf_publish_command_result": lambda nonce, event, deliver=None: published.append(event),
        "_vnf_client": NS(push_event=None),
        "vnf_player": NS(enabled=True, scrape_visible_list=()),
        "_vnf_current_menu_context": [{}],
        "_vnf_hidden_menu_indices": lambda m: set(),
        "_vnf_clock": lambda: 0.0,
        "_vnf_log": lambda *a: None,
        "_vnf_collect_reachable_buttons": lambda: [],
        "_vnf_match_step_button": lambda step, rows: rows[0] if rows else None,
        "_vnf_complete_pre_resolve_sequence": lambda: published.append({"completed": True}),
        "_VNF_CONTROL_EXCEPTIONS": (KeyboardInterrupt,),
        "_vnf_autoskip_request_blocker": (lambda: ("The selected choice is hidden.", "choice_hidden")) if with_blocker else (lambda: None),
    }
    ns = load_shim_functions(
        "_vnf_execute_pre_resolve_steps",
        "_vnf_fail_pre_resolve",
        "_vnf_report_pending_choice",
        "_vnf_receipt",
        namespace=dict(stubs),
    )
    ns.update(stubs)
    ns["_vnf_execute_pre_resolve_steps"]()
    receipt = published[0]
    assert receipt["execution_applied"] is True and receipt["mutation_may_have_applied"] is True
    assert receipt["retry_safe"] is False
    host_row = dict(receipt, delivery="sent", transaction_state="failed")
    assert action_verdict(host_row).kind == "unconfirmed"
    client = NS(_unconfirmed_act_mark=("n1", "req-1", "req-0"), _acted_request_id="req-1")
    handlers._release_unrun_act_mark(NS(client=client), dict(host_row, action_nonce="n1"))
    assert client._acted_request_id == "req-1"
    if not with_blocker:
        assert "Earlier setup steps already ran" in receipt["error"]


@pytest.mark.parametrize("depth,same_scope", [(0, True), (1, False)])
def test_command_runs_when_no_action_executes_or_in_child_interaction(depth: int, same_scope: bool) -> None:
    scope = object()
    started: list[Any] = []
    runtime = NS(
        agent_action_depth=depth,
        native_dismiss_scope=scope,
        agent_action_scope=scope if same_scope else object(),
        _vnf_back_pending=None,
    )
    box: list[Any] = [{"name": "load", "nonce": "load-1", "args": {}}]
    ns = load_shim_functions(
        "_vnf_execute_pending_command",
        namespace={
            "_vnf_runtime": runtime,
            "_vnf_pending_command_box": box,
            "vnf_player": NS(enabled=True),
            "_vnf_client": NS(has_pending_critical_events=lambda: False),
        },
    )
    ns["_vnf_reject_stale_polled_command"] = lambda cmd: started.append(cmd) or True
    ns["_vnf_execute_pending_command"]()
    assert started and box[0] is None


@pytest.mark.parametrize("applied", [False, True])
def test_choice_refusal_reports_setup_wording_and_does_not_leak_to_second_attempt(applied: bool) -> None:
    events: list[dict[str, Any]] = []
    ns = load_shim_functions(
        "_vnf_fail_pre_resolve",
        namespace={
            "_vnf_request": NS(action_nonce="owned", choice_attempt={"setup_applied": applied}),
            "_vnf_preresolve": NS(steps=[], reset=lambda: None),
            "_vnf_unblock_mouse": lambda: None,
            "_VNFRequestState": NS(POLLING="polling"),
            "_vnf_client": NS(push_event=events.append),
        },
    )
    ns["_vnf_fail_pre_resolve"]("Covered by a popup", reason="control_unavailable")
    assert len(events) == 1 and events[0]["success"] is False
    assert events[0]["reason"] == ("setup_applied_choice_unreachable" if applied else "control_unavailable")
    assert ("setup-button actions may have run" in events[0]["error"]) == applied
    ns["_vnf_request"].action_nonce = "second"
    ns["_vnf_fail_pre_resolve"]("Covered by a popup", reason="control_unavailable")
    assert events[-1]["reason"] == "control_unavailable"
    assert "setup" not in events[-1]["error"].lower()


def test_main_menu_save_load_shape_key_screen_mismatch_and_called_controls() -> None:
    from shim_spec_helpers import (
        advance_called_screen_refusal,
        prompt_frame,
        prompt_interact,
        prompt_pipeline,
        prompt_published,
        run_prompt_shape,
        screen_text_rows,
    )

    s = prompt_pipeline(None)
    s.p.contexts[-1]._menu = True
    s.ns["renpy"].exports.current_interact_type = lambda: "misc"
    prompt_interact(s)
    page = s.scrape("menu", text="Load", button=True)
    assert not screen_text_rows(page)
    assert prompt_published(s)["awaited_screens"] == ["menu"]

    frames = [
        prompt_frame(1, {"q": ["East or west?"]}, ["East or west?"], act=True),
        prompt_frame(2, {"menu": ["Save", "Page 1"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=1, settles=True),
        prompt_frame(2, {"menu": ["Load", "Page 1"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=2),
        prompt_frame(1, {"q": ["East or west?"]}, drawn=2),
    ]
    got = run_prompt_shape(frames)
    want = [(fr["rows"], fr["settles"] if fr["settles"] is not None else got[i][1]) for i, fr in enumerate(frames)]
    assert got == want

    ns_tags = load_shim_functions("_vnf_prompt_screen_tags", "_vnf_screen_awaits_return")
    ns_tags["_vnf_called_screen_owner"] = lambda: None
    ns_tags["renpy"] = NS(
        exports=NS(current_interact_type=lambda: "misc"),
        game=NS(interface=NS(trans_pause=False), context=lambda: NS(interacting=True), contexts=[]),
        display=NS(behavior=NS(), focus=NS(focus_list=[])),
    )
    ns_tags["_vnf_choice_action_facts"] = lambda action: [{"kind": "returning" if action == "return" else "nonreturning"}]
    ns_tags["_vnf_runtime"].key_actions = [{"screen": "hud", "label": "Key K_ESCAPE", "_action_obj": "return"}]
    assert ns_tags["_vnf_prompt_screen_tags"]([{"_tag": "map", "buttons": []}], []) == []

    use_msg = "A call_screen interaction is active; <use act()> on a visible control."
    wait_msg = "A called screen is waiting with no control to use yet; <wait()> if it may go on by itself, or <use rewind()>."
    assert advance_called_screen_refusal([{"screen": "door", "type": "key", "disabled": False}])["error"] == use_msg
    assert advance_called_screen_refusal([{"screen": "door", "type": "info", "disabled": False, "caption": True}])["error"] == wait_msg
    assert (
        advance_called_screen_refusal(
            [
                {"screen": "_focus_list", "type": "other", "disabled": False, "action_names": ["Rollback"]},
                {"screen": "_focus_list", "type": "other", "disabled": False, "action_names": ["ToggleField"]},
            ]
        )["error"]
        == wait_msg
    )

    owner = dict.fromkeys(
        ("error_screen", "main_menu", "game_menu", "menu_screen", "modal", "menu", "held", "choice_screen", "input_screen", "overlay"),
        False,
    )
    owner.update(called_screen="screen", request=None)
    ns_fb = load_shim_functions("_vnf_story_advance_block_reason")
    ns_fb.update(
        vnf_player=NS(enabled=True),
        _vnf_flow_command_refusal=lambda *a: None,
        _vnf_interaction_owner=lambda: owner,
        _vnf_refusal=lambda **kw: kw,
        _vnf_guidance=lambda s: s,
    )
    ns_fb["_vnf_runtime"]._vnf_current_interactions = [{"screen": "door", "type": "choice", "disabled": False}]
    assert ns_fb["_vnf_story_advance_block_reason"]()["error"] == use_msg


def test_ui_transient_text_is_one_story_row_per_showing_and_filters_non_story_contexts() -> None:
    pushed: list[dict[str, Any]] = []
    context = NS(interacting=True, scene_lists=NS(layers={}))
    state = NS(kind="misc", called=None, menu=False, drawn=0)
    renpy = NS(
        game=NS(context=lambda: context, interface=NS(trans_pause=False)),
        exports=NS(current_interact_type=lambda: state.kind),
        config=NS(transient_layers=["transient"]),
    )

    def walk(d: Any, data: dict[str, Any]) -> None:
        data["texts"].extend(getattr(d, "texts", ()))

    ns = load_shim_functions(
        "_vnf_transient_text",
        "_vnf_observe_transient_text",
        "_vnf_prompt_body_due_tags",
        namespace={"renpy": renpy, "_vnf_runtime": NS(), "_VNF_NATIVE_LIST_TYPE": list},
    )
    ns.update(
        {
            "_vnf_called_screen_owner": lambda binding=False: state.called,
            "_vnf_walk_screen": walk,
            "_vnf_prompt_drawn_action": lambda: state.drawn,
            "_vnf_prompt_context": lambda: (context, [context]),
            "_vnf_in_game_menu_context": lambda: state.menu,
            "_vnf_client": NS(push_event=lambda event: pushed.append(event)),
        }
    )

    def show(*entries: tuple[Any, list[str]], layer: str = "transient") -> None:
        context.scene_lists.layers = {
            layer: [NS(tag=tag, displayable=NS(texts=list(texts))) for tag, texts in entries]
        }

    observe = ns["_vnf_observe_transient_text"]
    show((None, ["A question?"]), (None, []))
    observe()
    observe()
    assert pushed == [{"type": "screen_text", "texts": ["A question?"], "screens": ["_transient"]}]
    show((None, ["A question?"]))
    observe()
    assert len(pushed) == 2

    pushed.clear()
    show(("hud", ["Day 3"]))
    observe()
    show((None, ["Gold: 5"]), layer="overlay")
    observe()
    for kind in ("say", "menu", "input"):
        state.kind = kind
        show((None, ["Line"]))
        observe()
    state.kind, state.called = "misc", "map"
    observe()
    state.called, state.menu = None, True
    observe()
    assert pushed == []
    assert ns["_vnf_transient_text"]() is not None


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_one_sprite_change_suppresses_only_one_identical_fast_redraw(version):
    events = _sor_say_sequence([("e", "Hi."), (None, "show sprite"),
                                ("e", "Hi.{fast}"), ("e", "Hi.{fast}")], version)
    assert [row["text"] for row in events if row["type"] == "dialogue"] == ["Hi.", "Hi."]
