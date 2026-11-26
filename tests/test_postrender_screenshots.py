"""Trigger/render model and exact SDK Interface methods; graphics are controlled."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st
from test_shim_static import load_shim_functions, parse_shim_python, function_node

SDK = json.loads((Path(__file__).parent / "fixtures/engine_postrender_capture.json").read_text())


def environment():
    frames = []
    iface = NS(started=True, surftree="old", fullscreen_video=False,
               frame_times=[], first_frame=True, after_first_frame=lambda: None)
    context = object()
    renpy = NS(game=NS(interface=iface, context=lambda: context), display=NS(interface=iface),
               get_screen=lambda name: None, redraw=lambda root, delay: None)
    player = NS(enabled=True, screenshot_enabled=True, screenshot_on="both", debug=False)
    runtime = NS(_vnf_screenshot_pending=None, _vnf_screenshot_capture_active=False,
                 key_event_frame=None, timeline_serial=1)
    ns = load_shim_functions("_vnf_request_screenshot", "_vnf_screenshot_after_draw",
        "_vnf_wrap_screenshot_draw", "_vnf_screenshot_interact_callback", namespace=dict(
        renpy=renpy, vnf_player=player, _vnf_runtime=runtime, _VNF_NATIVE_DICT_TYPE=dict,
        _vnf_visual_live_screens=lambda: [],  # No screens shown (engine scene lists).
        _vnf_capture_screenshot=lambda: frames.append(iface.surftree)))
    return ns, iface, frames


@pytest.mark.parametrize("version", SDK)
def test_actual_sdk_draw_publishes_new_surface_before_capture_and_finish_does_not_draw(version):
    ns, iface, frames = environment()
    renderer_frames = []
    renpy = ns["renpy"]
    renpy.config = NS(screen_width=640, screen_height=360, performance_window=5)
    renpy.emscripten = False
    renpy.display = NS(interface=iface, render=NS(render_screen=lambda root, *a: root, mark_sweep=lambda: None),
        draw=NS(draw_screen=lambda root, *a: renderer_frames.append(root)),
        screen=NS(per_frame=lambda: None), focus=NS(take_focuses=lambda: None))
    engine = dict(renpy=renpy, time=NS(time=lambda: 10))
    exec(compile(SDK[version]["draw_screen"], SDK[version]["path"], "exec"), engine)
    wrapped = ns["_vnf_wrap_screenshot_draw"](engine["draw_screen"])
    ns["_vnf_screenshot_interact_callback"]()
    assert not frames
    assert wrapped(iface, "blue", False, True) is None
    assert renderer_frames == frames == ["blue"]
    assert ns['_vnf_runtime'].key_event_frame == ('blue', renpy.game.context(), 1)
    ns["_vnf_request_screenshot"]("scene_change")
    wrapped(iface, "brown", fullscreen_video=False, draw=True)
    assert frames == ["blue", "brown"]
    assert ns['_vnf_runtime'].key_event_frame == ('brown', renpy.game.context(), 1)
    ns["_vnf_request_screenshot"]("scene_change")
    wrapped(iface, "not_drawn", False, False)
    assert frames == ["blue", "brown"]
    assert ns['_vnf_runtime'].key_event_frame == ('brown', renpy.game.context(), 1)
    checks = []
    iface.check_background_screenshot = lambda: checks.append(True)
    exec(compile(SDK[version]["finish_pending"], SDK[version]["path"], "exec"), engine)
    engine["finish_pending"](iface)
    assert checks == [True] and frames == ["blue", "brown"]


@pytest.mark.parametrize("failure", [ValueError("draw"), KeyboardInterrupt("control")])
def test_failed_native_draw_preserves_exception_and_never_captures(failure):
    ns, iface, frames = environment()
    ns["_vnf_request_screenshot"]("interaction")
    def fail(*a, **kw):
        raise failure
    with pytest.raises(type(failure)) as caught:
        ns["_vnf_wrap_screenshot_draw"](fail)(iface, "new", False, True)
    assert caught.value is failure and not frames
    assert ns['_vnf_runtime'].key_event_frame is None


@pytest.mark.parametrize("disabled", ["enabled", "screenshot_enabled", "none", None])
def test_disabled_policy_clears_intent_and_preserves_exact_native_vector(disabled):
    ns, iface, frames = environment()
    ns["_vnf_request_screenshot"]("interaction")
    if disabled in ("enabled", "screenshot_enabled"):
        setattr(ns["vnf_player"], disabled, False)
    else:
        ns["vnf_player"].screenshot_on = disabled
    calls = []
    sentinel = object()
    def original(*a, **kw):
        calls.append((a, kw))
        return sentinel
    assert ns["_vnf_wrap_screenshot_draw"](original)(iface, "root", fullscreen_video=False, draw=True) is sentinel
    assert calls == [((iface, "root"), dict(fullscreen_video=False, draw=True))]
    assert not frames and ns["_vnf_runtime"]._vnf_screenshot_pending is None
    assert ns['_vnf_runtime'].key_event_frame == (None if disabled == 'enabled' else
                                                 ('root', ns['renpy'].game.context(), 1))


def test_render_authority_is_interface_scoped_and_invalidated_on_interaction():
    ns, iface, frames = environment()
    wrapped = ns['_vnf_wrap_screenshot_draw'](lambda *a, **kw: None)
    wrapped(iface, root_widget='first', draw=True)
    assert ns['_vnf_runtime'].key_event_frame == ('first', ns['renpy'].game.context(), 1)
    wrapped(NS(), root_widget='foreign', draw=True)
    assert ns['_vnf_runtime'].key_event_frame[0] == 'first'
    ns['_vnf_screenshot_interact_callback']()
    assert ns['_vnf_runtime'].key_event_frame is None
    wrapped(iface, 'skipped', False, False)
    assert ns['_vnf_runtime'].key_event_frame is None
    ns['_vnf_runtime'].timeline_serial = 2
    wrapped(iface, 'current', False, True)
    assert ns['_vnf_runtime'].key_event_frame == ('current', ns['renpy'].game.context(), 2)


def test_capture_callback_new_intent_survives_and_nested_draw_does_not_recurse():
    ns, iface, frames = environment()
    wrapped = ns["_vnf_wrap_screenshot_draw"](lambda *a, **kw: None)
    def capture():
        frames.append(iface.surftree)
        ns["_vnf_request_screenshot"]("interaction")
        wrapped(iface, "root", False, True)
    ns["_vnf_capture_screenshot"] = capture
    ns["_vnf_request_screenshot"]("scene_change")
    wrapped(iface, "root", False, True)
    assert frames == ["old"] and ns["_vnf_runtime"]._vnf_screenshot_pending
    assert not ns["_vnf_runtime"]._vnf_screenshot_capture_active
    ns["_vnf_capture_screenshot"] = lambda: frames.append("next")
    wrapped(iface, "root", False, True)
    assert frames == ["old", "next"] and ns["_vnf_runtime"]._vnf_screenshot_pending is None


@pytest.mark.parametrize("trigger", ["show", "scene"])
@pytest.mark.parametrize("fails", [False, True])
def test_scene_requests_follow_successful_native_mutation(trigger, fails):
    calls = []
    sentinel = object()
    def original(*a, **kw):
        calls.append("native")
        if fails:
            raise ValueError("native mutation failed")
        return sentinel
    ns = load_shim_functions("_vnf_" + trigger + "_wrapper", namespace=dict(
        vnf_player=NS(enabled=True), _vnf_client=NS(push_event=lambda e: None),
        _vnf_log=lambda *a: None, _vnf_text=str,
        _vnf_request_screenshot=lambda reason: calls.append(reason),
        **{"_vnf_original_" + trigger: original}))
    fn = ns["_vnf_" + trigger + "_wrapper"]
    if fails:
        with pytest.raises(ValueError): fn("owned")
        assert calls == ["native"]
    else:
        assert fn("owned") is sentinel
        assert calls == ["native", "scene_change"]


@settings(max_examples=70, deadline=None)
@given(steps=st.lists(st.sampled_from(["interaction", "scene_change", "draw", "failed", "skipped", "none", "both", "interaction_only", "scene_only", "disable", "enable"]), min_size=1, max_size=35))
def test_generated_trigger_render_contract(steps):
    ns, iface, frames = environment()
    pending = set()
    expected = []
    mode, enabled = "both", True
    def draw(interface, root, video, draw):
        interface.surftree = root
    wrapped = ns["_vnf_wrap_screenshot_draw"](draw)
    for index, step in enumerate(steps):
        if step in ("interaction", "scene_change"):
            if not enabled or mode == "none": pending.clear()
            elif mode in (step, "both"): pending.add(step)
            ns["_vnf_request_screenshot"](step)
        elif step in ("none", "both", "interaction_only", "scene_only"):
            mode = {"interaction_only":"interaction", "scene_only":"scene_change"}.get(step,step)
            ns["vnf_player"].screenshot_on = mode
        elif step in ("disable", "enable"):
            enabled = step == "enable"
            ns["vnf_player"].enabled = enabled
        elif step == "draw":
            if pending and enabled and mode != "none" and (mode == "both" or mode in pending): expected.append(index)
            pending.clear()
            wrapped(iface, index, False, True)
        elif step == "skipped":
            wrapped(iface, index, False, False)
        else:
            def fail(*a, **kw): raise ValueError("draw")
            with pytest.raises(ValueError): ns["_vnf_wrap_screenshot_draw"](fail)(iface, index, False, True)
        assert frames == expected


def test_pending_is_timeline_owned_and_capture_guard_operation_owned():
    ns = load_shim_functions("_vnf_state_lifetimes")
    rows = ns["_vnf_state_lifetimes"]()["runtime"]
    assert rows["_vnf_screenshot_pending"] == ("timeline", None)
    assert rows["_vnf_screenshot_capture_active"][0] == "operation"


def test_real_registration_reuses_original_across_reload():
    ns, iface, frames = environment()
    calls = []
    class Interface:
        def draw_screen(self, *args, **kwargs):
            calls.append((args, kwargs))
            return "original-return"
    ns["renpy"].display = NS(core=NS(Interface=Interface), interface=iface)
    ns["renpy"].store = NS()
    ns["_vnf_sys_mod"] = NS(_vnf_patch_originals={})
    ns = load_shim_functions("_vnf_save_original", namespace=ns)
    module = parse_shim_python()
    assignments = [n for n in module.body if isinstance(n, ast.Assign) and (
        any(isinstance(t, ast.Name) and t.id == "_vnf_original_draw_screen" for t in n.targets)
        or any(isinstance(t, ast.Attribute) and t.attr == "draw_screen" for t in n.targets))]
    assert len(assignments) == 2
    original = Interface.draw_screen
    for _ in range(2):
        exec(compile(ast.Module(body=assignments, type_ignores=[]), "real-draw-registration", "exec"), ns)
        assert ns["_vnf_original_draw_screen"] is original
        ns["_vnf_request_screenshot"]("interaction")
        assert Interface.draw_screen(iface, "root", False, True) == "original-return"
    assert len(calls) == len(frames) == 2


@pytest.mark.parametrize("failure", [ValueError("capture"), KeyboardInterrupt("control")])
def test_capture_failure_releases_guard_and_preserves_new_callback_request(failure):
    ns, iface, frames = environment()
    def capture():
        ns["_vnf_request_screenshot"]("interaction")
        raise failure
    ns["_vnf_capture_screenshot"] = capture
    ns["_vnf_request_screenshot"]("scene_change")
    with pytest.raises(type(failure)):
        ns["_vnf_screenshot_after_draw"](iface)
    assert not ns["_vnf_runtime"]._vnf_screenshot_capture_active
    assert ns["_vnf_runtime"]._vnf_screenshot_pending == {"interaction": True}


@pytest.mark.parametrize("key,value", [("screenshot_on", "none"), ("screenshot_enabled", False)])
def test_config_off_clears_pending_without_waiting_for_another_frame(key, value):
    ns, iface, frames = environment()
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_validate_setting"] = lambda name, value, **kw: value
    ns["_vnf_pref_sync_auto_advance"] = lambda: None
    ns = load_shim_functions("_vnf_set_config_key", namespace=ns)
    ns["_vnf_set_config_key"](key, value)
    assert ns["_vnf_runtime"]._vnf_screenshot_pending is None
    assert not frames
