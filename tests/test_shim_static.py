"""Static contract checks for the Ren'Py shim (input, schema, outbox, rewind & shared helpers)."""


from __future__ import annotations

import ast
import copy
import gc
import json
import pickle
import re
import textwrap
import types
from functools import lru_cache
from pathlib import Path

import pytest

from vnflight.bridge import GameState
from vnflight.shim_schema import (
    ACTIONABLE_ITEM_FIELDS,
    ACTIONABLE_REQUEST_FIELDS,
    ACTIONABLE_REQUEST_TARGET_FIELDS,
    SHIM_CHOICE_REQUEST_PAYLOAD_FIELDS,
    SHIM_GAME_STATE_BUTTON_FIELDS,
    SHIM_INTERACTION_FIELDS,
    SHIM_REQUEST_BUTTON_FIELDS,
    SHIM_REQUEST_CHOICE_FIELDS,
    SHIM_PROTOCOL_VERSION,
)


from shim_loader import (
    ROOT,
    SHIM,
    SHOWN_INPUT_HELPERS,
    _EXECUTOR_DELIVERY_HELPERS,
    _PYTHON_BLOCK_RE,
    _SAVE_STORE_HELPERS,
    _builtin_table,
    _cached_builtin_table,
    _clone_cached_module,
    _custom_node_code,
    _decoded_source,
    _fixture_source_index,
    _function_referenced_names,
    _indent_width,
    _indexed_function,
    _parse_rpy_source,
    _selected_templates,
    _shim_source,
    _single_function_code,
    _support_prelude_code,
    _whole_tree,
    exec_shim_nodes,
    function_node,
    install_fixture_menu_owner,
    iter_python_blocks,
    load_shim_functions,
    parse_rpy_python,
    parse_shim_python,
    shim_nodes,
    shown_input_helpers,
)


@pytest.mark.parametrize("completion", ["external", "override", "native", "cancel", "error", "nonstring"])
def test_input_outcome_requires_native_return_and_preserves_actual_value(completion):
    events, cleared = [], []
    request = types.SimpleNamespace(request_id=None, input_delivery={}, poll_scope=None)
    class Cancel(Exception):
        pass
    def activate(request_id, scope=None):
        request.request_id = request_id
        request.poll_scope = scope
    def clear():
        cleared.append(True)
        request.request_id = None
        request.poll_scope = None
    def original(prompt, **kwargs):
        draw(prompt)
        if completion != "native":
            request.input_delivery.update(input_nonce="delivery-one", text="Alex",
                                          accepted=True, submitted=True, submitted_value="Alex")
        assert not events
        if completion == "cancel":
            raise Cancel()
        if completion == "error":
            raise ValueError("input failed")
        return {"external": "Alex", "override": "Sam", "native": "Jo",
                "nonstring": False}[completion]
    ns = load_shim_functions("_vnf_input_wrapper", namespace={
        "vnf_player": types.SimpleNamespace(enabled=True, debug=False),
        "_vnf_original_input": original, "_vnf_is_legacy": False,
        "_vnf_request": request, "_VNF_CONTROL_EXCEPTIONS": (Cancel,),
        "_vnf_set_active_input_request": activate,
        "_vnf_clear_active_request": clear,
        "_vnf_transform_input_prompt": lambda prompt, default, screen: prompt,
        "_vnf_stringify": str, "_vnf_text": str, "_vnf_log": lambda msg: None,
        "_vnf_time": types.SimpleNamespace(time=lambda: 12),
        "renpy": types.SimpleNamespace(text=types.SimpleNamespace(
            extras=types.SimpleNamespace(filter_text_tags=lambda text, **kwargs: text))),
        "_vnf_client": types.SimpleNamespace(push_request=lambda *args, **kw: "input-one",
            cancel_request_retry=lambda req: None, push_event_sync=events.append),
    })
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    if completion in ("cancel", "error"):
        with pytest.raises(Cancel if completion == "cancel" else ValueError):
            ns["_vnf_input_wrapper"]("Name?", default="Default")
        assert events[0]["success"] is False
        assert "value" not in events[0]
    else:
        value = ns["_vnf_input_wrapper"]("Name?", default="Default")
        assert events[0]["success"] is (completion != "nonstring")
        assert events[0]["value"] == value
        assert events[0]["resolved_by"] == ("external" if completion == "external" else "user")
        if completion == "nonstring":
            assert value is False
            assert events[0]["reason"] == "cancelled"
    assert len(events) == 1 and cleared == [True]
    assert events[0]["request_id"] == "input-one"
    assert events[0].get("input_nonce") == (None if completion == "native" else "delivery-one")


def test_input_repeated_delivery_cannot_restart_or_replace_observation():
    request = types.SimpleNamespace(input_delivery={})
    ns = load_shim_functions("_vnf_accept_input_action", namespace={"_vnf_request": request})
    claim = ns["_vnf_accept_input_action"]
    assert claim({"input_nonce": "once", "text": "Alex"}) is True
    snapshot = dict(request.input_delivery)
    assert claim({"input_nonce": "once", "text": "Alex"}) is False
    assert claim({"input_nonce": "different", "text": "Sam"}) is False
    assert request.input_delivery == snapshot


def test_navigation_entry_does_not_deduplicate_later_native_failure_in_outbox():
    key = load_shim_functions("_critical_event_key")["_critical_event_key"]
    entry = dict(type="command_result", command="act", nonce="prefs",
                 success=True, execution_pending=False, navigation_entered=True)
    failed = dict(type="command_result", command="act", nonce="prefs",
                  success=False, execution_pending=False, error="late failure")
    assert key(None, entry) != key(None, failed)
    assert key(None, entry) is not None and key(None, failed) is not None


def test_input_native_resolution_exception_emits_correlated_cancellation():
    from test_legacy_input_event import fixture
    ns, request, widget, events, calls, _, _ = fixture(synthetic=False)
    error = RuntimeError("native input failed")
    def fail(value):
        raise error
    ns['renpy'].exports.end_interaction = fail
    request.obs_target = 'Alex'
    with pytest.raises(RuntimeError) as raised:
        ns["_vnf_finish_observation"]()
    assert raised.value is error
    assert widget.content == 'Alex' and calls == []
    assert events == [dict(type="input_resolved", request_id="name", logical_request_id="name", input_nonce="once",
                           success=False, timestamp=1, reason="native input failed")]
    assert request.input_delivery["outcome_reported"] is True
    assert request.input_delivery["submitted"] is False


@pytest.mark.parametrize("surface", ["ready", "stale", "same_context", "wrong_screen", "not_menu"])
@pytest.mark.parametrize("late_failure", [False, True])
def test_native_show_menu_entry_is_proven_inside_call_and_survives_nested_action(surface, late_failure):
    events = []
    origin, child = object(), object()
    context = [origin]
    stack = [origin]
    class ShowMenu:
        screen = "preferences"
    class JumpOut(Exception):
        pass
    action = ShowMenu()
    ns = {}
    def run(current):
        if current is not action:
            # A nested toggle may run before the parent ShowMenu returns.
            assert any(entry["nonce"] == "prefs" for entry in ns["_vnf_native_menu_entries"])
            return
        assert events == []  # Scheduling itself is never proof.
        context[0] = origin if surface == "same_context" else child
        stack[:] = [origin] if surface == "same_context" else [origin, child]
        ns["_vnf_observe_native_menu_entry"]()
        ns["_vnf_observe_native_menu_entry"]()
        entry_events = [event for event in events if event.get("navigation_entered")]
        assert len(entry_events) == (1 if surface == "ready" else 0)
        if entry_events:
            assert entry_events[0]['binding_validation'] == 'unverified'
            assert entry_events[0]['binding_counts']['unverified_executions'] == 1
        ns["_vnf_native_action_queue"] = object()
        ns["_vnf_pending_click_action"] = ns["_vnf_native_action_queue"]
        ns["_vnf_pending_click"] = {"nonce": "toggle", "interaction_owner": ns['_vnf_context_token']()}
        ns["_vnf_execute_native_action_once"]()
        assert len(ns["_vnf_native_menu_entries"]) == 1
        if late_failure:
            raise ValueError("late menu failure")
    ns.update(load_shim_functions("_vnf_execute_native_action_once", namespace={
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_focus_snapshot_is_current": lambda: surface != "stale",
        "_vnf_native_action_queue": action,
        "_vnf_pending_click": {"nonce": "prefs", "navigation_nonce": "prefs"},
        "_vnf_shim_resolved_flag": [False], "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str,
        "_vnf_time": types.SimpleNamespace(time=lambda: 1),
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
        "renpy": types.SimpleNamespace(run=run, has_screen=lambda name: True,
            context=lambda: types.SimpleNamespace(_menu=context[0] is child and surface != "not_menu"),
            game=types.SimpleNamespace(context=lambda: context[0], contexts=stack, JumpOutException=JumpOut),
            store=types.SimpleNamespace(ShowMenu=ShowMenu),
            exports=types.SimpleNamespace(get_screen=lambda name:
                None if name == '_exception' or surface == "wrong_screen" else object())),
    }))
    # RuntimeProxy and functions must share the dictionary mutated by run().
    runtime_ns = ns["_vnf_execute_native_action_once"].__globals__
    ns = runtime_ns
    # This test isolates navigation-entry attribution; visibility has its own
    # real-tree/real-executor contract tests in test_visible_action_scrape.
    from native_screen_context import install_isolated_screen_gate
    install_isolated_screen_gate(ns)
    if late_failure:
        with pytest.raises(ValueError, match="late menu failure"):
            ns["_vnf_execute_native_action_once"]()
        assert events[-1]["nonce"] == "prefs" and events[-1]["success"] is False
        assert not any(event["type"] == "navigation_completed" for event in events)
    else:
        ns["_vnf_execute_native_action_once"]()
        if surface != "ready":
            assert events[-1] == {"type": "navigation_completed", "nonce": "prefs"}
    completions = [e for e in events if e.get("nonce") == "prefs" and e.get("execution_pending") is False]
    assert len(completions) == (2 if surface == "ready" and late_failure else 1)
    if surface == "ready":
        assert completions[0]["navigation_entered"] and completions[0]["success"]
        assert not any(e["type"] == "navigation_completed" for e in events)
    assert ns["_vnf_native_menu_entries"] == []
    # The entry observer, nested action and outer completion do not recount the parent.
    assert ns['_vnf_runtime'].action_binding_counts['unverified_executions'] == 2


@pytest.mark.parametrize("rendered,child_menu", [(False, True), (True, False), (True, True)])
def test_custom_native_action_enters_rendered_game_menu_before_call_returns(rendered, child_menu):
    events = []
    origin, child = object(), object()
    context = [origin]
    stack = [origin]
    action = object()  # A game's Function/custom action may open the menu.
    ns = {}
    def run(current):
        assert current is action
        ns["_vnf_observe_native_menu_entry"]()
        assert not events  # The action has begun, but no child context exists yet.
        context[0] = child
        stack[:] = [origin, child]
        ns["_vnf_observe_native_menu_entry"]()
        ns["_vnf_observe_native_menu_entry"]()
        assert len([event for event in events if event.get("navigation_entered")]) == int(rendered)
        # The native call does not return until the game menu closes.
        context[0] = origin
        stack[:] = [origin]
    ns.update(load_shim_functions("_vnf_execute_native_action_once", namespace={
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_focus_snapshot_is_current": lambda: rendered,
        "_vnf_get_showing_screens": lambda: [("menu", object())] if rendered else [],
        "_vnf_native_action_queue": action,
        "_vnf_pending_click": {"nonce": "archive", "navigation_nonce": "archive"},
        "_vnf_shim_resolved_flag": [False], "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str,
        "_vnf_time": types.SimpleNamespace(time=lambda: 1),
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
        "renpy": types.SimpleNamespace(run=run,
            exports=types.SimpleNamespace(get_screen=lambda name: None),
            context=lambda: types.SimpleNamespace(_menu=context[0] is child and child_menu),
            game=types.SimpleNamespace(context=lambda: context[0], contexts=stack, JumpOutException=type("JumpOut", (Exception,), {})),
            store=types.SimpleNamespace(ShowMenu=type("ShowMenu", (), {}))),
    }))
    ns = ns["_vnf_execute_native_action_once"].__globals__
    from native_screen_context import install_isolated_screen_gate
    install_isolated_screen_gate(ns)
    ns["_vnf_execute_native_action_once"]()
    assert [event["nonce"] for event in events if event.get("navigation_entered")] == (["archive"] if rendered else [])
    assert len([e for e in events if e.get("execution_pending") is False]) == 1
    if not rendered:
        assert events[-1] == {"type": "navigation_completed", "nonce": "archive"}
    else:
        assert not any(e["type"] == "navigation_completed" for e in events)
    assert ns["_vnf_native_menu_entries"] == []


@pytest.mark.parametrize("renpy_major", [6, 7, 8])
def test_visible_screen_discovery_exposes_menu_tag_on_supported_engines(renpy_major):
    class Screen:
        pass
    menu = Screen()
    menu.tag, menu.layer, menu.modal, menu.phase = 'menu', 'screens', True, 1
    menu.scope, menu.screen = {}, types.SimpleNamespace(sensitive=True)
    scene_lists = types.SimpleNamespace(layers={"screens": [
        types.SimpleNamespace(tag="menu", displayable=menu)]})
    ns = load_shim_functions("_vnf_get_showing_screens", namespace={
        "_vnf_active_call_screen_name": None,
        "_VNF_VISIBLE_SCRAPE_SKIP": set(),
        "_vnf_is_renpy6": renpy_major == 6,
        "renpy": types.SimpleNamespace(
            config=types.SimpleNamespace(layers=['screens'], top_layers=[]),
            display=types.SimpleNamespace(screen=types.SimpleNamespace(ScreenDisplayable=Screen, OLD=4, HIDE=3)),
            python=types.SimpleNamespace(py_eval=lambda expression, **kw: expression),
            exports=types.SimpleNamespace(
            scene_lists=lambda: scene_lists)),
    })
    assert ns["_vnf_get_showing_screens"]() == [("menu", menu)]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("arguments", [{}, {"tag": None}, {"tag": "background"}])
def test_scene_wrapper_forwards_engine_arguments(enabled, arguments):
    calls, events = [], []
    result = object()

    def scene(*args, **kwargs):
        calls.append((args, kwargs))
        return result

    ns = load_shim_functions("_vnf_scene_wrapper", "_vnf_request_screenshot", namespace={
        "vnf_player": types.SimpleNamespace(enabled=enabled, screenshot_enabled=False,
                                             screenshot_on="both"),
        "_vnf_runtime": types.SimpleNamespace(_vnf_screenshot_pending=None),
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
        "_vnf_log": lambda message: None,
        "_vnf_text": str,
        "_vnf_original_scene": scene,
    })
    assert ns["_vnf_scene_wrapper"]("master", **arguments) is result
    assert calls == [(("master",), arguments)]
    assert events == ([{"type": "scene", "layer": "master"}] if enabled else [])
    assert ns["_vnf_runtime"]._vnf_screenshot_pending is None


@pytest.mark.parametrize("key_name", ["content_hash", "_empty_hash"])
@pytest.mark.parametrize("snapshot_available", [False, True])
def test_playback_changes_invalidate_unchanged_screen_snapshot(key_name, snapshot_available):
    function = next(node for node in ast.walk(parse_shim_python())
                    if isinstance(node, ast.FunctionDef)
                    and node.name == "_vnf_scrape_visible_screens")
    assignments = {node.targets[0].id: node.value for node in ast.walk(function)
                   if isinstance(node, ast.Assign) and len(node.targets) == 1
                   and isinstance(node.targets[0], ast.Name)}
    player = types.SimpleNamespace(enabled=True, auto_advance=True, auto_advance_delay=0.3,
                                   dialogue_advance_mode="auto", allow_user_override=True)
    prefs = types.SimpleNamespace(afm_enable=True)
    ns = load_shim_functions("_vnf_playback_status", "_vnf_video_playing", namespace=dict(
              vnf_player=player, _vnf_text=str,
              renpy=types.SimpleNamespace(game=types.SimpleNamespace(preferences=prefs)),
              _vnf_runtime=types.SimpleNamespace(_vnf_auto_advance_active=True,
                  preference_claims={"afm_enable": {"auto_advance": (20, True)}}),
              all_data={"texts": [], "choices": []}, categorized_texts={}, _scrape_interactions=[], _action_surface={},
              btn_sigs=(), _inventory_sig=(), _stats_sig=(), _visual_sig=None, _timer_id=None, _at_mm=False,
              _snapshot_available=snapshot_available,
              _overlay_active=False, modal_screens=[], scraped_screens=[], _title_flag=False,
              _vnf_autoskip=types.SimpleNamespace(resolve_value=None, ready=False,
                                                  resolve_owner=None, resolve_timeline=None)))
    def key():
        ns["_input_sig"] = eval(compile(ast.Expression(assignments["_input_sig"]),
                                      "<shim>", "eval"), ns)
        ns["_playback_now"] = eval(compile(ast.Expression(assignments["_playback_now"]),
                                         "<shim>", "eval"), ns)
        ns["_playback_sig"] = eval(compile(ast.Expression(assignments["_playback_sig"]),
                                         "<shim>", "eval"), ns)
        ns["content_key"] = eval(compile(ast.Expression(assignments["content_key"]),
                                        "<shim>", "eval"), ns)
        return eval(compile(ast.Expression(assignments[key_name]), "<shim>", "eval"), ns)
    original = key()
    original_content = ns["content_key"]
    assert key() == original
    ns["_timer_id"] = "replacement"
    assert key() != original and ns["content_key"] == original_content
    ns["_timer_id"] = None
    prefs.afm_enable = False
    assert key() != original
    assert ns["content_key"] == original_content
    assert ns["_vnf_playback_status"]()["pause_reason"] == "native_afm_disabled"
    prefs.afm_enable = True
    assert key() == original
    player.auto_advance = False
    disabled = key()
    assert disabled != original
    assert ns["content_key"] == original_content

    # Informational input changes also refresh metadata without changing the
    # structural screen key (and hence without screen_content/story replay).
    before_inputs = key()
    ns["all_data"]["input_controls"] = [{"kind": "bar", "value": 10}]
    assert key() != before_inputs
    assert ns["content_key"] == original_content
    player.auto_advance_delay = 0.7
    assert key() != disabled
    assert ns["content_key"] == original_content

    # A complete frame and an unavailable scan are different observations,
    # even when their text and playback metadata are identical.
    before_availability = key()
    ns["_snapshot_available"] = not snapshot_available
    assert key() != before_availability
    assert ns["content_key"] != original_content


# The Ren'Py SDKs are read-only reference trees kept out of git (and so out
# of git worktrees); they only live at this fixed absolute location. Prefer
# a same-name sibling of ROOT (a normal checkout) so the tests still work if
# the SDKs are ever vendored in-repo, but fall back to the absolute path so
# these tests pass from an isolated worktree too.
@pytest.mark.parametrize("changed_surface", [False, True])
@pytest.mark.parametrize("missing_poller", [False, True])
def test_ui_act_defers_then_refreshes_targets_without_replaying_old_action(changed_surface, missing_poller):
    events, executed = [], []
    focus = types.SimpleNamespace(focus_list=[object()])
    old = {"id": "nvl:answer", "index": 1, "display_label": "Answer"}
    command = {"name": "act", "args": {"index": 1}, "nonce": "action-once"}
    module = parse_shim_python()
    sys_alias = next(alias.asname or alias.name for node in module.body
                     if isinstance(node, ast.Import) for alias in node.names if alias.name == "sys")
    client = types.SimpleNamespace(
        has_pending_critical_events=lambda: False,
        push_event=lambda event: events.append(dict(event)),
        push_event_sync=lambda event: events.append(dict(event)),
    )
    ns = load_shim_functions(
        "_vnf_mark_focus_snapshot_stale", "_vnf_focus_snapshot_is_current",
        "_vnf_signature_value", "_vnf_prepare_ui_command", "_vnf_execute_pending_command",
        "_vnf_missing_poller_observation_pump", "_vnf_error_screen_action_pump",
        "_vnf_execute_native_action_once", "_vnf_poller_timers_live",
        namespace={
            sys_alias: types.SimpleNamespace(), "renpy": types.SimpleNamespace(
                display=types.SimpleNamespace(focus=focus)),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_poller_timer_tick": [100.0], "_VNF_POLLER_TIMER_STALE_S": 0.6,
            "_vnf_pending_command_box": [command], "_vnf_current_interactions": [dict(old)],
            "_vnf_client": client, "_vnf_command_result_cache": {},
            "_vnf_command_causal_boundaries": {}, "_VNF_CONTROL_EXCEPTIONS": (),
            "_vnf_log": lambda _: None, "_vnf_remember_command_result": lambda *args: None,
            "_vnf_is_renpy6": False, "_vnf_error_screen_visible": [False],
            "_vnf_native_action_queue": None, "_vnf_pending_click": None,
            "_vnf_time": types.SimpleNamespace(time=lambda: 100.0),
            "_vnf_shim_resolved_flag": [False],
        })
    ns["renpy"].exports = types.SimpleNamespace(
        get_screen=lambda name: None if missing_poller else object())
    ns["renpy"].run = lambda action: action()
    ns["raw_action"] = lambda: executed.append("old")
    def scrape(*, force=False):
        assert ns["_vnf_focus_snapshot_is_current"]()
        ns["_vnf_current_interactions"] = [dict(old, display_label="New answer")] if changed_surface else [dict(old)]
        ns["raw_action"] = lambda: executed.append("new")
        ns["_vnf_error_screen_visible"][0] = missing_poller
    ns["_vnf_scrape_visible_screens"] = scrape
    def handle(*args):
        if missing_poller:
            ns["_vnf_native_action_queue"] = ns["raw_action"]
        else:
            ns["raw_action"]()
    ns["_vnf_command_handlers"] = {"act": handle}
    ns["_vnf_command_capabilities"] = {"act": ("remote", None)}
    ns["_vnf_mark_focus_snapshot_stale"]()
    ns["_vnf_execute_pending_command"]()
    ns["_vnf_missing_poller_observation_pump"]()
    assert ns["_vnf_pending_command_box"][0] is command
    assert events == [] and executed == []
    focus.focus_list = list(focus.focus_list)
    for _ in range(2):
        if missing_poller:
            ns["_vnf_missing_poller_observation_pump"]()
            ns["_vnf_error_screen_action_pump"]()
        else:
            ns["_vnf_execute_pending_command"]()
    assert ns["_vnf_pending_command_box"][0] is None
    assert executed == ([] if changed_surface else ["new"])
    if changed_surface:
        assert events[0]["nonce"] == "action-once"
        assert events[0]["success"] is False and events[0]["error_code"] == "stale_surface"
        assert events[0]["reason"] == "stale_surface"
    # Forced dispatch capture must refresh refs even when content is identical.
    scraper = function_node(module, "_vnf_scrape_visible_screens")
    guards = [node.test for node in ast.walk(scraper) if isinstance(node, ast.If)
              and any(isinstance(child, ast.Attribute)
                      and child.attr == "_vnf_consecutive_unchanged_scrapes"
                      for child in ast.walk(node.test))
              and any(isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                      and isinstance(statement.value.func, ast.Name)
                      and statement.value.func.id == "_vnf_push_game_state"
                      for statement in node.body)]
    assert len(guards) == 1
    for repeats in (1, 2):
        for forced in (False, True):
            actual = eval(compile(ast.Expression(guards[0]), "<actual stable scrape guard>", "eval"), {
                "_vnf_runtime": types.SimpleNamespace(_vnf_consecutive_unchanged_scrapes=repeats),
                "force": forced, "_snapshot_changed": False, "_new_showing": set(),
                "_old_bindings": {}, "_new_bindings": {}})
            assert actual == (repeats == 1 or forced)


@pytest.mark.parametrize("poller_ticking", [False, True])
def test_pump_takes_over_when_a_present_poller_has_silenced_timers(poller_ticking):
    """Ren'Py 7 drops modal TIMEEVENTs for timers under a modal screen; its
    `_exception` screen (modal, zorder 1090) sits above the poller (999).
    The poller screen is present but inert, so the pump must scrape and
    dispatch the pending act; it still yields to a poller that is ticking."""
    now = [100.0]
    scrapes, executed = [], []
    ns = load_shim_functions(
        "_vnf_missing_poller_observation_pump", "_vnf_poller_timers_live",
        "_vnf_poller_scrape_tick", "_vnf_execute_native_action_once",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True), "_vnf_is_renpy6": False,
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_vnf_poller_timer_tick": [0.0], "_VNF_POLLER_TIMER_STALE_S": 0.6,
            "_vnf_pending_command_box": [None], "_vnf_pending_click": None,
            "_vnf_native_action_queue": None, "_vnf_shim_resolved_flag": [False],
            "_vnf_scrape_visible_screens": lambda: scrapes.append(now[0]),
            "_vnf_execute_pending_command": lambda: executed.append("act"),
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(get_screen=lambda name: object()),
                run=lambda action: action()),
        })
    if poller_ticking:
        ns["_vnf_poller_scrape_tick"]()  # the poller's own timer fired
        assert scrapes == [100.0] and ns["_vnf_poller_timer_tick"] == [100.0]
        now[0] += 0.2
    ns["_vnf_missing_poller_observation_pump"]()
    assert len(scrapes) == 1
    ns["_vnf_pending_command_box"][0] = {"name": "act", "args": {"index": 1}}
    ns["_vnf_missing_poller_observation_pump"]()
    assert executed == ([] if poller_ticking else ["act"])
    # A poller that stops ticking (modal screen above it) hands over.
    now[0] += 1.0
    ns["_vnf_missing_poller_observation_pump"]()
    assert executed[-1] == "act"
    # No poller screen at all keeps the original behaviour.
    ns["renpy"].exports.get_screen = lambda name: None
    assert ns["_vnf_poller_timers_live"]() is False


def test_missing_poller_native_return_propagates_once_from_event_loop():
    class EndInteraction(Exception):
        pass
    values = []
    def end(value):
        values.append(value)
        raise EndInteraction()
    ns = load_shim_functions(
        "_vnf_missing_poller_observation_pump", "_vnf_execute_native_action_once",
        "_vnf_poller_timers_live",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True), "_vnf_is_renpy6": False,
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_vnf_poller_timer_tick": [0.0], "_VNF_POLLER_TIMER_STALE_S": 0.6,
            "_vnf_pending_command_box": [None], "_vnf_pending_click": None,
            "_vnf_native_action_queue": lambda: "ignore",
            "_vnf_scrape_visible_screens": lambda: None,
            "_vnf_shim_resolved_flag": [False],
            "_vnf_time": types.SimpleNamespace(time=lambda: 1.0),
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(get_screen=lambda name: None),
                run=lambda action: action(), end_interaction=end),
        })
    with pytest.raises(EndInteraction):
        ns["_vnf_missing_poller_observation_pump"]()
    assert ns["_vnf_native_action_queue"] is None
    ns["_vnf_missing_poller_observation_pump"]()
    assert values == ["ignore"]


@pytest.mark.parametrize("fails", [False, True])
def test_native_navigation_completion_follows_execution(fails):
    events = []
    class JumpOut(Exception):
        pass
    def run(action):
        assert not events
        if fails:
            raise ValueError("execution failed")
    ns = load_shim_functions("_vnf_execute_native_action_once", namespace={
        "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str,
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_native_action_queue": object(),
        "_vnf_pending_click": {"navigation_nonce": "page", "nonce": "page"},
        "_vnf_shim_resolved_flag": [False],
        "_vnf_time": types.SimpleNamespace(time=lambda: 1.0),
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
        "renpy": types.SimpleNamespace(run=run,
            game=types.SimpleNamespace(JumpOutException=JumpOut)),
    })
    from native_screen_context import install_isolated_screen_gate
    install_isolated_screen_gate(ns)
    if fails:
        with pytest.raises(ValueError, match="execution failed"):
            ns["_vnf_execute_native_action_once"]()
        assert events == [{"type": "command_result", "command": "act", "nonce": "page",
                           "success": False, "execution_pending": False, "error": "execution failed",
                           "reason": "native_exception", "click_executed": True,
                           "binding_validation": "unverified", "binding_counts": {
                               "matched_executions": 0, "unverified_executions": 1,
                               "binding_changed_refusals": 0, "binding_unproven_refusals": 0}}]
    else:
        ns["_vnf_execute_native_action_once"]()
        assert events[-1] == {"type": "navigation_completed", "nonce": "page"}
        assert events[0]["success"] is True and events[0]["execution_pending"] is False
        ns["_vnf_execute_native_action_once"]()
        assert len(events) == 2


def test_shim_protocol_version_matches_python_contract():
    source = SHIM.read_text(encoding="utf-8")
    match = re.search(
        r"^\s*_VNFLIGHT_SHIM_PROTOCOL_VERSION\s*=\s*(\d+)\s*$",
        source,
        re.MULTILINE,
    )
    assert match, "vnflight.rpy must declare its wire protocol version"
    assert int(match.group(1)) == SHIM_PROTOCOL_VERSION
    assert '"shim_protocol_version": _VNFLIGHT_SHIM_PROTOCOL_VERSION' in source
    assert 'headers["X-VNFlight-Shim-Protocol"]' in source
    assert "retry_window=(8.0 if vnf_player._launch_id else 0.0)" in source
    assert '_vnf_os_module.environ.get("VNFLIGHT_LAUNCH_ID")' in source
    assert "if _vnf_slot_assigned:" in source
    assert "self._cfg.enabled = False" in source


def test_replaced_native_action_cannot_confirm_original_click():
    events, executed = [], []
    original, replacement = object(), object()
    ns = load_shim_functions("_vnf_execute_native_action_once", namespace={
        "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str,
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_native_action_queue": replacement,
        "_vnf_pending_click_action": original,
        "_vnf_pending_click": {"navigation_nonce": "old", "nonce": "old"},
        "_vnf_shim_resolved_flag": [False],
        "_vnf_time": types.SimpleNamespace(time=lambda: 1.0),
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
        "renpy": types.SimpleNamespace(run=lambda act: executed.append(act),
            game=types.SimpleNamespace(JumpOutException=type("Jump", (Exception,), {}))),
    })
    ns["_vnf_execute_native_action_once"]()
    assert executed == [replacement]
    assert len(events) == 1 and events[0]["nonce"] == "old"
    assert events[0]["success"] is False and "replaced" in events[0]["error"]


@pytest.mark.parametrize("failure", ["transport", "missing_slot"])
def test_initial_slot_assignment_failure_disables_shim(failure):
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )

    class Response:
        def read(self):
            return json.dumps({
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            }).encode("utf-8")

    class Request:
        def __init__(self, url, data=None, headers=None):
            self.url = url
            self.data = data
            self.headers = headers
            self.method = None

    def urlopen(request, timeout=0):
        if failure == "transport":
            raise OSError("bridge unavailable")
        return Response()

    namespace = {
        "_VNF_HAS_URLLIB": True,
        "_VNFLIGHT_SHIM_PROTOCOL_VERSION": SHIM_PROTOCOL_VERSION,
        "_vnf_is_legacy": False,
        "_vnf_tb_module": types.SimpleNamespace(print_exc=lambda: None),
        "_vnf_urllib_parse": types.SimpleNamespace(urlencode=lambda value: ""),
        "_vnf_urllib_request": types.SimpleNamespace(Request=Request, urlopen=urlopen),
        "_vnf_log": lambda value: None,
        "json": json,
        "os": __import__("os"),
        "threading": threading,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    config = types.SimpleNamespace(
        enabled=True,
        bridge_url="http://127.0.0.1:8385",
        shim_token="token",
        debug=False,
    )
    client = namespace["VNFBridgeClient"](config)

    assert client.assign_slot(disable_on_failure=True) is False
    assert config.enabled is False
    assert client.slot_id is None


def test_recovery_slot_assignment_failure_remains_retryable():
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )

    class Request:
        def __init__(self, url, data=None, headers=None):
            self.url = url
            self.data = data
            self.headers = headers
            self.method = None

    receipts = []
    namespace = {
        "_VNF_HAS_URLLIB": True,
        "_VNFLIGHT_SHIM_PROTOCOL_VERSION": SHIM_PROTOCOL_VERSION,
        "_vnf_is_legacy": False,
        "_vnf_tb_module": types.SimpleNamespace(print_exc=lambda: None),
        "_vnf_urllib_parse": types.SimpleNamespace(urlencode=lambda value: ""),
        "_vnf_urllib_request": types.SimpleNamespace(
            Request=Request,
            urlopen=lambda request, timeout=0: (_ for _ in ()).throw(
                OSError("replacement bridge still starting")
            ),
        ),
        "_vnf_record_launch_registration": lambda *a, **k: receipts.append((a, k)),
        "_vnf_log": lambda value: None,
        "json": json,
        "os": __import__("os"),
        "threading": threading,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    config = types.SimpleNamespace(
        enabled=True,
        bridge_url="http://127.0.0.1:8385",
        shim_token="token",
        debug=False,
        _launch_file={"launch_id": "retryable-launch"},
    )
    client = namespace["VNFBridgeClient"](config)

    assert client.assign_slot() is False
    assert config.enabled is True
    assert receipts == []


@pytest.mark.parametrize("failure", ["malformed", "protocol", "http_409",
    "http_409_null", "http_409_list", "http_409_string"])
@pytest.mark.parametrize("disable_on_failure", [False, True])
def test_terminal_slot_assignment_respects_disable_mode(
    failure, disable_on_failure,
):
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )

    class Response:
        def read(self):
            if failure == "malformed":
                return b"not-json"
            return json.dumps({
                "slot_id": 7, "shim_protocol_version": 999,
            }).encode("utf-8")

    class HTTPError(Exception):
        code = 409

        def read(self):
            invalid = {"http_409_null": b"null", "http_409_list": b"[]",
                       "http_409_string": b'"Not Found"'}
            if failure in invalid:
                return invalid[failure]
            return b'{"error":"reservation conflict","error_class":"reject","error_reason":"reservation_payload_conflict","repairable":false}'

    class Request:
        def __init__(self, url, data=None, headers=None):
            self.url = url
            self.data = data
            self.headers = headers
            self.method = None

    def urlopen(request, timeout=0):
        if failure.startswith("http_409"):
            raise HTTPError()
        return Response()

    receipts = []
    namespace = {
        "_VNF_HAS_URLLIB": True,
        "_VNFLIGHT_SHIM_PROTOCOL_VERSION": SHIM_PROTOCOL_VERSION,
        "_vnf_is_legacy": False,
        "_vnf_tb_module": types.SimpleNamespace(print_exc=lambda: None),
        "_vnf_urllib_parse": types.SimpleNamespace(urlencode=lambda value: ""),
        "_vnf_urllib_request": types.SimpleNamespace(Request=Request, urlopen=urlopen),
        "_vnf_record_launch_registration": lambda *a, **k: receipts.append((a, k)),
        "_vnf_log": lambda value: None,
        "json": json,
        "os": __import__("os"),
        "threading": threading,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    config = types.SimpleNamespace(
        enabled=True,
        bridge_url="http://127.0.0.1:8385",
        shim_token="token",
        debug=False,
        _launch_file={"launch_id": "candidate-launch"},
    )
    client = namespace["VNFBridgeClient"](config)

    assert client.assign_slot(disable_on_failure=disable_on_failure) is False
    assert config.enabled is (not disable_on_failure)
    if failure in ("http_409_null", "http_409_list", "http_409_string") and not disable_on_failure:
        # An unclassified reply is not a definitive reservation rejection.
        assert receipts == []
    else:
        assert receipts[-1][0][0]["launch_id"] == "candidate-launch"
        assert receipts[-1][0][1] == "failed"


@pytest.mark.parametrize("transient_failure", ["transport", "reserved"])
def test_initial_slot_assignment_retries_transient_failure_with_same_identity(
    transient_failure,
):
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )

    class Response:
        def read(self):
            return json.dumps({
                "slot_id": 7,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            }).encode("utf-8")

    class Request:
        def __init__(self, url, data=None, headers=None):
            self.url = url
            self.data = data
            self.headers = headers
            self.method = None

    class ReservationPending(Exception):
        code = 409

        def read(self):
            return b'{"error":"handoff pending","status":"reserved","error_class":"retry","error_reason":"reservation_not_claimed","repairable":true}'

    calls = []

    def urlopen(request, timeout=0):
        calls.append((request.data, request.headers, timeout))
        if len(calls) == 1:
            if transient_failure == "reserved":
                raise ReservationPending()
            raise OSError("bridge still starting")
        return Response()

    receipts = []
    namespace = {
        "_VNF_HAS_URLLIB": True,
        "_VNFLIGHT_SHIM_PROTOCOL_VERSION": SHIM_PROTOCOL_VERSION,
        "_vnf_is_legacy": False,
        "_vnf_tb_module": types.SimpleNamespace(print_exc=lambda: None),
        "_vnf_urllib_parse": types.SimpleNamespace(urlencode=lambda value: ""),
        "_vnf_urllib_request": types.SimpleNamespace(Request=Request, urlopen=urlopen),
        "_vnf_record_launch_registration": lambda *a, **k: receipts.append((a, k)),
        "_vnf_log": lambda value: None,
        "json": json,
        "os": __import__("os"),
        "threading": threading,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    config = types.SimpleNamespace(
        enabled=True, bridge_url="http://127.0.0.1:8385",
        shim_token="stable-token", debug=False,
        _launch_file={"launch_id": "launch-1"},
    )

    client = namespace["VNFBridgeClient"](config)
    assert client.assign_slot(disable_on_failure=True, retry_window=1.0) is True
    assert client.slot_id == 7
    assert config.enabled is True
    assert len(calls) == 2
    assert calls[0][0] == calls[1][0]
    assert calls[0][1]["X-VNFlight-Shim-Token"] == "stable-token"
    assignment = json.loads(calls[0][0].decode("utf-8"))
    assert assignment["registration_retry_mode"] == "finite"
    assert assignment["registration_retry_until"] > 0
    assert receipts[-1][0][1] == "assigned"


def test_direct_launch_assignment_sends_environment_launch_id():
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )

    class Response:
        def read(self):
            return json.dumps({
                "slot_id": 7,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            }).encode("utf-8")

    class Request:
        def __init__(self, url, data=None, headers=None):
            self.url = url
            self.data = data
            self.headers = headers
            self.method = None

    class RevertableDict(dict):
        """Mirror Ren'Py's store-level replacement for the dict name."""

    requests = []

    def urlopen(request, timeout=0):
        requests.append(request)
        return Response()

    namespace = {
        "_VNF_HAS_URLLIB": True,
        "_VNFLIGHT_SHIM_PROTOCOL_VERSION": SHIM_PROTOCOL_VERSION,
        "_vnf_is_legacy": False,
        "_vnf_tb_module": types.SimpleNamespace(print_exc=lambda: None),
        "_vnf_urllib_parse": types.SimpleNamespace(urlencode=lambda value: ""),
        "_vnf_urllib_request": types.SimpleNamespace(Request=Request, urlopen=urlopen),
        "_vnf_log": lambda value: None,
        "json": json,
        "dict": RevertableDict,
        "os": __import__("os"),
        "threading": threading,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    config = types.SimpleNamespace(
        enabled=True,
        bridge_url="http://127.0.0.1:8385",
        shim_token="token",
        debug=False,
        _launch_file=None,
        _launch_id="direct-launch-id",
    )

    assert namespace["VNFBridgeClient"](config).assign_slot() is True
    assignment = json.loads(requests[0].data.decode("utf-8"))
    assert assignment["launch_id"] == "direct-launch-id"
    assert assignment["registration_retry_mode"] == "single"
    assert "registration_retry_until" not in assignment


def test_transactional_command_nonce_cache_prevents_double_execution():
    source = SHIM.read_text(encoding="utf-8")

    assert "_vnf_command_result_cache = _vnf_runtime.command_result_cache" in source
    assert "_vnf_publish_command_result(_cmd_nonce" in source
    assert "Replaying cached command result for nonce" in source
    assert "_vnf_client.push_event_sync(dict(_cached_result))" in source


def test_shim_routes_text_conversion_through_unicode_safe_helpers():
    """Bare str(value) is unsafe for non-ASCII unicode on Ren'Py 6/7."""
    module = parse_shim_python()
    bare_calls: list[tuple[str, str]] = []
    unsafe_callbacks: list[tuple[str, str]] = []
    unsafe_exception_formats: list[tuple[str, str]] = []
    allowed_protocol_calls = [
        ("_vnf_stringify", "str(value)"),
        ("VNFBridgeClient/__init__", "str(_vnf_uuid_module.uuid4())"),
        ("VNFBridgeClient/__init__", "str(_vnf_uuid_module.uuid4())"),
        ("VNFBridgeClient/_url", "str(self.slot_id)"),
        ("VNFBridgeClient/_auth_headers",
         "str(_VNFLIGHT_SHIM_PROTOCOL_VERSION)"),
        ("VNFBridgeClient/_suspend_delivery", "str(_vnf_uuid_module.uuid4())"),
    ]

    class BareStrVisitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []
            self.exception_names: list[str] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            name = node.name if isinstance(node.name, str) else None
            if name is not None:
                self.exception_names.append(name)
            for statement in node.body:
                self.visit(statement)
            if name is not None:
                self.exception_names.pop()

        def _contains_raw_exception(self, node: ast.AST) -> bool:
            # Reading a caught exception's class name does not convert the
            # exception value. Keep the exception narrow: arbitrary attributes,
            # type(exc) itself, and conversions still require _vnf_text.
            if (isinstance(node, ast.Attribute) and node.attr == "__name__"
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id in ("type", "_vnf_bi_type")
                    and len(node.value.args) == 1 and not node.value.keywords
                    and isinstance(node.value.args[0], ast.Name)
                    and node.value.args[0].id in self.exception_names):
                return False
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_vnf_text"
            ):
                return False
            if (
                isinstance(node, ast.Name)
                and node.id in self.exception_names
            ):
                return True
            return any(
                self._contains_raw_exception(child)
                for child in ast.iter_child_nodes(node)
            )

        def visit_Call(self, node: ast.Call) -> None:
            path = "/".join(self.scope)
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "str"
            ):
                bare_calls.append((path, ast.unparse(node)))
            for keyword in node.keywords:
                if (
                    keyword.arg == "default"
                    and isinstance(keyword.value, ast.Name)
                    and keyword.value.id == "str"
                ):
                    unsafe_callbacks.append((path, ast.unparse(node)))
            if (
                self.exception_names
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "format"
                and any(
                    self._contains_raw_exception(value)
                    for value in (
                        list(node.args)
                        + [keyword.value for keyword in node.keywords]
                    )
                )
            ):
                unsafe_exception_formats.append((path, ast.unparse(node)))
            self.generic_visit(node)

        def visit_BinOp(self, node: ast.BinOp) -> None:
            if (
                self.exception_names
                and isinstance(node.op, ast.Mod)
                and self._contains_raw_exception(node.right)
            ):
                unsafe_exception_formats.append(
                    ("/".join(self.scope), ast.unparse(node))
                )
            self.generic_visit(node)

    BareStrVisitor().visit(module)
    assert bare_calls == allowed_protocol_calls, (
        "Use _vnf_text for store, event, UI, and diagnostic conversions. "
        "Only fixed-shape ASCII transport identifiers may use bare str(); "
        f"actual calls: {bare_calls}"
    )
    assert unsafe_callbacks == [], (
        "JSON/event fallback callbacks must use _vnf_text, not bare str(): "
        f"{unsafe_callbacks}"
    )
    assert unsafe_exception_formats == [], (
        "Exception diagnostics must route exception values through _vnf_text "
        "before interpolation: "
        f"{unsafe_exception_formats}"
    )

    # Exercise the complete formatter audit against safe and unsafe mutations;
    # no function-name allowlist may hide an actual raw exception conversion.
    for expression, unsafe in (
            ("exc", True), ("str(exc)", True), ("exc.args", True),
            ("type(exc)", True), ("type(exc).__name__ + str(exc)", True),
            ("type(exc).__name__", False), ("_vnf_text(exc)", False)):
        for formatting in ("'{}'.format(%s)", "'%%s' %% (%s,)"):
            unsafe_exception_formats.clear()
            diagnostic = formatting % expression
            probe = ast.parse("try:\n    pass\nexcept Exception as exc:\n    " + diagnostic)
            BareStrVisitor().visit(probe)
            assert bool(unsafe_exception_formats) is unsafe, diagnostic


def test_metadata_error_diagnostic_never_formats_the_exception_value():
    touched, logs = [], []
    class HostileException(Exception):
        def __str__(self):
            touched.append('str')
            raise UnicodeError('exception was formatted')
        __repr__ = __str__
        __unicode__ = __str__
        def __format__(self, spec):
            return self.__str__()
    class Action:
        @property
        def value(self):
            raise HostileException('\u0110inh')
    ns = load_shim_functions('_vnf_action_metadata_detail', namespace={
        '_VNF_CONTROL_EXCEPTIONS': (), '_vnf_time_monotonic': lambda: 10,
        '_vnf_action_metadata_log_after': [0], '_vnf_log': logs.append})
    assert ns['_vnf_action_metadata_detail'](Action(), 'value') is None
    assert logs == ['Skipping action metadata Action.value (HostileException)']
    assert touched == []


def test_shim_container_predicates_accept_native_and_revertable_values():
    module = parse_shim_python()
    wanted_assignments = {"_VNF_NATIVE_DICT_TYPE", "_VNF_NATIVE_LIST_TYPE", "_VNF_NATIVE_OBJECT_TYPE"}
    wanted_functions = {"_vnf_is_mapping", "_vnf_is_list", "_vnf_is_sequence"}
    nodes = []
    for node in module.body:
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id in wanted_assignments
                for target in node.targets
            )
        ) or (
            isinstance(node, ast.FunctionDef) and node.name in wanted_functions
        ):
            nodes.append(node)

    class RevertableDict(dict):
        pass

    class RevertableList(list):
        pass

    namespace = {
        "_vnf_json_module": json,
        "dict": RevertableDict,
        "list": RevertableList,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), SHIM, "exec"), namespace)

    assert namespace["_vnf_is_mapping"](json.loads('{"item": 1}'))
    assert namespace["_vnf_is_mapping"](RevertableDict(item=1))
    assert namespace["_vnf_is_list"](json.loads('[1]'))
    assert namespace["_vnf_is_list"](RevertableList([1]))
    assert namespace["_vnf_is_sequence"]((1, 2))


def test_progress_nodes_can_defer_label_visit_until_passive_check():
    module = parse_shim_python()
    wanted = {
        "_vnf_resolve_graph_state",
        "_vnf_on_label",
        "_vnf_periodic_progress_check", "_vnf_check_progress_nodes",
        "_vnf_in_replay",
    }
    nodes = [
        node for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    reached = [False]
    events = []
    namespace = {
        "renpy": types.SimpleNamespace(store=types.SimpleNamespace(_in_replay=None)),
        "_vnf_progress_graph": {
            "ending_aurora": {
                "check": lambda: reached[0],
                "next": [],
                "terminal": True,
                "game_terminal": True,
                "thread": "main",
                "label": "Ending: Aurora",
                "label_trigger": False,
            },
            "ordinary_label": {
                "next": [],
                "terminal": False,
                "game_terminal": False,
                "thread": "main",
                "label": "Ordinary",
            },
        },
        "_vnf_label_history": [("ending_aurora", 1.0)],
        "_vnf_current_progress_node": None,
        "_vnf_progress_emitted": set(),
        "_VNF_MAX_LABEL_HISTORY": 500,
        "_vnf_time": types.SimpleNamespace(time=lambda: 2.0),
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
        "_vnf_log": lambda _message: None,
        "vnf_player": types.SimpleNamespace(enabled=True),
    }
    exec_shim_nodes(nodes, namespace)

    before_title = namespace["_vnf_resolve_graph_state"]()
    assert "ending_aurora" not in before_title["nodes"]["visited"]
    assert before_title["game_terminal"] is False

    namespace["_vnf_on_label"]("ending_aurora")
    assert events == []
    assert namespace["_vnf_current_progress_node"] is None

    reached[0] = True
    at_title = namespace["_vnf_resolve_graph_state"]()
    assert at_title["nodes"]["terminal"] == ["ending_aurora"]
    assert at_title["game_terminal"] is True
    def progress():
        return [event for event in events if event["type"] == "progress_change"]

    def endings():
        return [event for event in events if event["type"] == "ending"]

    namespace["_vnf_periodic_progress_check"]()
    assert [event["to"] for event in progress()] == ["ending_aurora"]
    assert progress()[0]["game_terminal"] is True
    # Entering the game_terminal node publishes one adapter ending.
    assert [(e["basis"], e["node"]) for e in endings()] == [("adapter", "ending_aurora")]
    namespace["_vnf_periodic_progress_check"]()
    assert len(events) == 2
    reached[0] = False
    namespace["_vnf_periodic_progress_check"]()
    reached[0] = True
    namespace["_vnf_periodic_progress_check"]()
    assert [event["to"] for event in progress()] == [
        "ending_aurora", "ending_aurora",
    ]
    assert len(endings()) == 2

    namespace["_vnf_on_label"]("ordinary_label")
    assert events[-1]["to"] == "ordinary_label"


def test_generic_inventory_changes_require_adapter_and_leave_game_data_untouched():
    inventory = {}
    renpy = types.SimpleNamespace(
        store=types.SimpleNamespace(inventory=inventory),
    )
    namespace = load_shim_functions(
        "_vnf_apply_inventory_changes",
        namespace={"renpy": renpy, "basestring": str},
    )

    result = namespace["_vnf_apply_inventory_changes"]([
        None,
        {"action": "add", "item": 7},
    ])

    assert result["success"] is False and result["execution_applied"] is False
    assert "adapter" in result["error"]
    assert inventory == {}


def test_inventory_capture_keeps_non_ascii_and_unprintable_items_isolated():
    class Unprintable:
        def __str__(self):
            raise UnicodeEncodeError("ascii", "x", 0, 1, "test")

    store = types.SimpleNamespace(inventory=[
        types.SimpleNamespace(
            name="Đèn lồng",
            quantity=2,
            description="Kỷ niệm",
        ),
        Unprintable(),
    ])
    ns = load_shim_functions(
        "_vnf_get_inventory_stats",
        namespace={
            "renpy": types.SimpleNamespace(store=store),
            "vnf_player": types.SimpleNamespace(debug=False),
            "_vnf_log": lambda _message: None,
            "_vnf_tb_module": types.SimpleNamespace(format_exc=lambda: ""),
        },
    )

    inventory, stats = ns["_vnf_get_inventory_stats"]()

    assert inventory == [
        {"name": "Đèn lồng", "quantity": 2,
         "description": "Kỷ niệm"},
        {"name": ""},
    ]
    assert stats == {}


def assigned_dict_fields(fn: ast.FunctionDef, name: str) -> set[str]:
    """Collect literal fields assigned to one dict variable in a function."""
    fields: set[str] = set()
    for node in ast.walk(fn):
        if (isinstance(node, ast.For) and isinstance(node.target, ast.Name)
                and isinstance(node.iter, (ast.Tuple, ast.List))
                and all(isinstance(key, ast.Constant) and isinstance(key.value, str)
                        for key in node.iter.elts)):
            # Metadata copies use a literal field allowlist rather than eight
            # duplicate assignments. Read that actual list, not the schema
            # constant this guard is meant to check independently.
            for child in ast.walk(node):
                if not isinstance(child, ast.Assign):
                    continue
                for target in child.targets:
                    if (isinstance(target, ast.Subscript)
                            and isinstance(target.value, ast.Name) and target.value.id == name
                            and isinstance(target.slice, ast.Name)
                            and target.slice.id == node.target.id):
                        fields.update(key.value for key in node.iter.elts)
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                if isinstance(node.value, ast.Dict):
                    fields.update(
                        key.value for key in node.value.keys
                        if isinstance(key, ast.Constant)
                        and isinstance(key.value, str)
                    )
                elif (
                    isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id in ("dict", "_VNF_NATIVE_DICT_TYPE")
                ):
                    fields.update(
                        keyword.arg for keyword in node.value.keywords
                        if keyword.arg is not None
                    )
            elif (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == name
                and isinstance(target.slice, ast.Constant)
                and isinstance(target.slice.value, str)
            ):
                fields.add(target.slice.value)
    return fields


def appended_dict_field_sets(
    fn: ast.FunctionDef,
    name: str,
) -> list[frozenset[str]]:
    """Return literal dict schemas appended to one list variable."""
    out: list[frozenset[str]] = []
    for node in ast.walk(fn):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
        ):
            continue
        assert len(node.args) == 1
        assert isinstance(node.args[0], ast.Dict)
        item = node.args[0]
        keys = {
            key.value for key in item.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        assert len(keys) == len(item.keys)
        out.append(frozenset(keys))
    return out


def menu_choice_request_projection(module):
    """The actual request producer after canonical interaction IDs are minted."""
    wrapper = function_node(module, "_wrapper_inner")
    matches = [node for node in ast.walk(wrapper)
               if isinstance(node, ast.If) and isinstance(node.test, ast.Name)
               and node.test.id == "_menu_interactions"
               and any(isinstance(child, ast.Name) and child.id == "_choices_for_event"
                       for child in ast.walk(node))]
    assert len(matches) == 1
    return matches[0]


def test_actionable_schema_matches_shim_emitters():
    """Keep bridge projections tied to the dicts built by vnflight.rpy."""
    module = parse_shim_python()

    interaction_fields = assigned_dict_fields(
        function_node(module, "_vnf_build_interactions"), "interaction",
    )
    interaction_fields |= assigned_dict_fields(
        function_node(module, "_vnf_bind_interaction_revisions"), "row",
    )
    # Both are popped into shim-side tables before the row is published.
    assert interaction_fields - {"_raw_ref", "_decision_point"} == SHIM_INTERACTION_FIELDS

    game_state_button_fields = assigned_dict_fields(
        function_node(module, "_vnf_prepare_action_surface"), "_eb",
    )
    assert game_state_button_fields == SHIM_GAME_STATE_BUTTON_FIELDS
    from vnflight.shim_schema import INPUT_OPERATION_FIELDS
    assert INPUT_OPERATION_FIELDS <= assigned_dict_fields(
        function_node(module, "_vnf_prepare_action_surface"), "_gb")
    assert INPUT_OPERATION_FIELDS <= assigned_dict_fields(
        function_node(module, "_vnf_build_action_list"), "_bact")
    # The screen projection now copies the canonical action instead of
    # rebuilding it from a field list. Exercise that copy so an omitted
    # operation field (or adapter metadata) still fails this contract.
    project = load_shim_functions("_vnf_surface_screen_buttons")["_vnf_surface_screen_buttons"]
    operation = dict((field, "fixture-" + field)
                     for field in INPUT_OPERATION_FIELDS | {"_interaction_type", "original_label"})
    operation["source"] = "button"
    projected = project({"actions": [operation], "interactions": []})[0]
    assert all(projected[field] == value for field, value in operation.items())

    menu_wrapper = function_node(module, "_wrapper_inner")
    assert assigned_dict_fields(menu_wrapper, "_btn_dict") == (
        SHIM_REQUEST_BUTTON_FIELDS
    )
    projection = menu_choice_request_projection(module)
    request_rows = [node.args[0] for node in ast.walk(projection)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "_vnf_wire_row"]
    assert len(request_rows) == 1 and isinstance(request_rows[0], ast.Dict)
    assert {key.value for key in request_rows[0].keys} == SHIM_REQUEST_CHOICE_FIELDS
    assert any(isinstance(node, ast.Name) and node.id == "choice_labels"
               for statement in projection.orelse for node in ast.walk(statement))
    assert assigned_dict_fields(menu_wrapper, "_req_kwargs") == (
        SHIM_CHOICE_REQUEST_PAYLOAD_FIELDS
    )

    presentation_fields = {"annotation", "category", "_category", "is_selected", "tooltip", "group_description",
                           "playback_control"}
    emitted_actionable = (
        SHIM_INTERACTION_FIELDS
        | SHIM_GAME_STATE_BUTTON_FIELDS
        | SHIM_REQUEST_BUTTON_FIELDS
        | SHIM_REQUEST_CHOICE_FIELDS
    ) - presentation_fields
    assert emitted_actionable <= ACTIONABLE_ITEM_FIELDS
    assert GameState._ACTIONABLE_ITEM_FIELDS == ACTIONABLE_ITEM_FIELDS
    assert GameState._ACTIONABLE_REQUEST_FIELDS == ACTIONABLE_REQUEST_FIELDS
    assert GameState._ACTIONABLE_REQUEST_TARGET_FIELDS == (
        ACTIONABLE_REQUEST_TARGET_FIELDS
    )


# Every save command first keeps an isolated launch's store private, and
# compares ownership with the shared-store tag.




def test_fixture_injects_real_playback_mode_dependency_when_absent():
    ns = exec_shim_nodes([], namespace={
        "vnf_player": types.SimpleNamespace(dialogue_advance_mode="auto", allow_user_override=True),
        "_vnf_text": str,
    })
    assert ns["_vnf_effective_dialogue_advance_mode"]() == "afm"
    ns["vnf_player"].allow_user_override = False
    assert ns["_vnf_effective_dialogue_advance_mode"]() == "external"


def test_fixture_preserves_explicit_playback_mode_stub():
    stub = lambda: "test-owned-mode"
    ns = exec_shim_nodes([], namespace={"_vnf_effective_dialogue_advance_mode": stub})
    assert ns["_vnf_effective_dialogue_advance_mode"] is stub
    assert ns["_vnf_effective_dialogue_advance_mode"]() == "test-owned-mode"


def test_fixture_explicit_playback_mode_extraction_uses_real_function():
    stub = lambda: "test-owned-mode"
    ns = load_shim_functions("_vnf_effective_dialogue_advance_mode", namespace={
        "_vnf_effective_dialogue_advance_mode": stub,
        "vnf_player": types.SimpleNamespace(dialogue_advance_mode="text"),
        "_vnf_text": str,
    })
    assert ns["_vnf_effective_dialogue_advance_mode"] is not stub
    assert ns["_vnf_effective_dialogue_advance_mode"]() == "text"


# Small shown-input request helpers. A loaded function that calls one of
# them gets it (and the helpers it calls) loaded too.






def test_text_fallback_decodes_python2_non_ascii_bytes():
    class FormatFailure:
        def __format__(self, _spec):
            raise UnicodeEncodeError("ascii", "\u0110", 0, 1, "non-ascii")

    ns = load_shim_functions(
        "_vnf_stringify", "_vnf_text",
        namespace={
            "basestring": (str, bytes),
            "str": lambda _value: b"\xff",
        },
    )

    assert ns["_vnf_text"](FormatFailure()) == "\ufffd"


def global_names(fn: ast.FunctionDef) -> set[str]:
    out: set[str] = set()
    for node in fn.body:
        if isinstance(node, ast.Global):
            out.update(node.names)
    return out


def test_shim_renpy_version_parser_handles_build_suffixes():
    source = SHIM.read_text(encoding="utf-8")
    assert "def _vnf_parse_renpy_version" in source
    assert "tuple(int(x) for x in _vnf_version_part.split('.'))" not in source


def test_renpy6_filter_text_tags_preserves_non_ascii_unicode():
    class Py2UnicodeLike(str):
        def __str__(self):
            raise UnicodeEncodeError("ascii", "Đ", 0, 1, "non-ascii")

    ns = load_shim_functions(
        "_vnf_filter_text_tags",
        namespace={
            "renpy": types.SimpleNamespace(text=types.SimpleNamespace(textsupport=types.SimpleNamespace(
                TAG=1, PARAGRAPH=2,
                tokenize=lambda value: [(0, "Tôi "), (1, "i"), (0, "ở đây"),
                                        (1, "/i"), (0, " — Đinh")]))),
            "basestring": str,
        },
    )

    value = Py2UnicodeLike("Tôi {i}ở đây{/i} — Đinh")
    assert ns["_vnf_filter_text_tags"](value, allow=set()) == "Tôi ở đây — Đinh"


def test_menu_and_input_text_paths_use_unicode_safe_conversion():
    source = SHIM.read_text(encoding="utf-8")

    assert "filter_text_tags(str(lbl)" not in source
    assert "_image_tag_re.findall(str(label))" not in source
    assert "filter_text_tags(str(prompt)" not in source
    assert "_vnf_player_visible_text(lbl)" in source
    assert "_vnf_stringify(label) or \"\"" in source
    assert 'u"".join(_vnf_text(part) for part in text)' in source


def test_shim_has_action_label_fallback_for_image_buttons():
    source = SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()

    function_node(module, "_vnf_action_label_hint")
    assert '"ShowMenu"' in source
    assert '"Jump"' in source
    assert '"Start Game"' in source
    assert "label = _vnf_action_label_hint(action)" in source
    assert 'getattr(func, "__name__", "") == "_returns"' in source
    assert '"_page"' in source


def test_focus_choice_action_dedup_uses_normalized_label_key():
    renpy = types.SimpleNamespace(
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(
                filter_text_tags=lambda value, allow=None: re.sub(
                    r"\{[^}]*\}", "", value
                )
            )
        )
    )
    ns = load_shim_functions(
        "_vnf_plain_text",
        "_vnf_normalize_focus_label",
        "_vnf_action_transform_dedup_choice_button",
        namespace={"renpy": renpy},
    )
    transform = ns["_vnf_action_transform_dedup_choice_button"]
    actions = [
        {
            "source": "choice",
            "label": "{i}\u2022 [[Give up.]{/i}",
            "screen": "",
            "actions": [],
        },
        {
            "source": "button",
            "label": "[Give up.]",
            "screen": "_focus_list",
            "actions": ["ChoiceReturn"],
        },
        {
            "source": "button",
            "label": "[Give up.]",
            "screen": "journal",
            "actions": ["Jump"],
        },
    ]

    actions[0]['label'] = ns['_vnf_plain_text'](actions[0]['label'], allow=set()).replace('[[', '[')
    result = transform(
        actions,
        {"has_choices": True, "choice_labels": [actions[0]['label']]},
    )

    assert result == [actions[0], actions[2]]


def assigned_names(fn: ast.FunctionDef) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(fn):
        for target in getattr(node, "targets", []):
            if isinstance(target, ast.Name):
                out.add(target.id)
    return out


def test_shim_python_blocks_parse():
    blocks = iter_python_blocks(SHIM.read_text(encoding="utf-8"))
    assert len(blocks) >= 4
    parse_shim_python()


def test_bridge_mutations_share_one_source_ordered_outbox():
    module = parse_shim_python()
    post_async = function_node(module, "_post_async")
    queue_post = function_node(module, "_queue_post")
    outbox_worker = function_node(module, "_outbox_worker")
    push_request = function_node(module, "push_request")

    assert "threading.Thread" not in ast.unparse(post_async)
    assert "_queue_post" in ast.unparse(post_async)
    assert "_source_id" in ast.unparse(queue_post)
    assert "_source_seq" in ast.unparse(queue_post)
    assert "_source_ts" in ast.unparse(queue_post)
    assert "done.wait(remaining)" in ast.unparse(queue_post)
    assert "self._post" in ast.unparse(outbox_worker)
    assert "_queue_post" in ast.unparse(push_request)


def _dedup_only_client(namespace):
    """Pure dedup fixtures need neither network activity nor retained threads."""
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=False))
    client._closed = True
    for name in ('_outbox_condition', '_screenshot_outbox_condition'):
        condition = getattr(client, name)
        with condition:
            condition.notify_all()
    for name in ('_outbox_worker_thread', '_screenshot_worker_thread'):
        worker = getattr(client, name)
        worker.join(1)
        assert not worker.is_alive()
    return client


def test_choice_request_caption_is_registered_for_screen_text_dedup():
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda *args: None,
    }
    exec_shim_nodes([client_node], namespace)
    client = _dedup_only_client(namespace)
    client._scene_texts = set()
    sent = []
    client._queue_post = lambda path, event, **kwargs: sent.append(
        (path, event.copy())
    ) or {"ok": True}

    client.push_request(
        "choice_request",
        choices=["Tell him", "Yes"],
        full_items=[
            {"label": "Should I tell him?", "is_caption": True,
             "is_disabled": False},
            {"label": "Tell him", "is_caption": False,
             "is_disabled": False},
            {"label": "Yes", "is_caption": False,
             "is_disabled": False},
        ],
    )
    scraped = client._dedup_event({
        "type": "screen_content",
        "texts": [
            "Should I tell him?", "Tell him", "No",
            "No further warnings are available.", "unrelated",
        ],
    })

    assert sent[0][0] == "/request"
    assert scraped["texts"] == [
        "Tell him", "No", "No further warnings are available.", "unrelated",
    ]

    client._dedup_event({
        "type": "choice_resolved", "request_id": sent[0][1]["id"],
    })
    after_resolution = client._dedup_event({
        "type": "screen_content", "texts": ["Should I tell him?"],
    })
    assert after_resolution["texts"] == ["Should I tell him?"]


@pytest.mark.parametrize("boundary", ["game_started", "game_resumed", "mod_loaded"])
def test_timeline_boundary_retires_request_caption_dedup(boundary):
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"), "threading": threading,
        "time": time, "uuid": uuid, "_vnf_log": lambda *args: None,
    }
    exec_shim_nodes([client_node], namespace)
    client = _dedup_only_client(namespace)
    client._request_caption_texts = {"Old prompt"}

    client._dedup_event({"type": boundary})
    scraped = client._dedup_event({
        "type": "screen_content", "texts": ["Old prompt"],
    })

    assert scraped["texts"] == ["Old prompt"]


def test_choice_request_dedup_uses_python2_safe_string_predicate():
    source = ast.unparse(
        function_node(parse_shim_python(), "_dedup_event")
    )

    assert "isinstance(c, basestring)" in source
    assert "isinstance(c, str)" not in source


def _load_resolve_act_interaction(interactions, aliases=None):
    return load_shim_functions(
        "_vnf_resolve_act_interaction",
        namespace={
            "_vnf_current_interactions": interactions,
            "_vnf_interaction_aliases": aliases or {},
            "_vnf_normalize_quotes": lambda s: s,
            "_vnf_text": lambda v, default=u"": v,
        },
    )


# ---------------------------------------------------------------------------
# Launch-file handshake (executable slice)
#
# steam:// launches don't inherit the vnflight launcher's env, so the shim
# reads game/vnflight_launch.json as an env-overriding source.  These tests
# exec the reader + VNFPlayerConfig slice out of the shim and drive it with
# real files.
# ---------------------------------------------------------------------------


def _launch_file_namespace(gamedir):
    """Exec the launch-file reader + VNFPlayerConfig slice from the shim."""
    import json as json_mod
    import os as os_mod
    import shim_loader
    import time as time_mod
    import traceback
    import types

    shim_path = shim_loader.SHIM
    source = shim_path.read_text(encoding="utf-8")
    # Intentionally brittle anchors: if the config block moves, fail loudly
    # instead of silently testing nothing.
    start = source.index("    _VNF_LAUNCH_FILE_NAME")
    end = source.index("    # Inventory/Stats Capture", start)
    sliced = textwrap.dedent(source[start:end])

    # Mirror Ren'Py store semantics: the names `dict` and `list` are
    # rebound to Revertable subclasses in shim code, while json.loads
    # returns PLAIN containers — so isinstance(json.loads(...), dict)
    # is always False there.  Caught live on a commercial game
    # (Ren'Py 8.0.3): the launch file was ignored as "not a JSON object".
    class _RevertableDict(dict):
        pass

    class _RevertableList(list):
        pass

    namespace = {
        "_vnf_os_module": os_mod,
        "_vnf_json_module": json_mod,
        "_vnf_time_module": time_mod,
        "_vnf_tb_module": traceback,
        "basestring": str,
        "dict": _RevertableDict,
        "list": _RevertableList,
        "renpy": types.SimpleNamespace(
            config=types.SimpleNamespace(gamedir=str(gamedir))
        ),
    }
    helpers = load_shim_functions()
    namespace["_vnf_stringify"] = helpers["_vnf_stringify"]
    namespace["_vnf_text"] = helpers["_vnf_text"]
    namespace["_vnf_native_str"] = helpers["_vnf_native_str"]
    namespace["_VNF_NATIVE_OBJECT_TYPE"] = object
    namespace["_VNF_NATIVE_LIST_TYPE"] = list
    namespace["_vnf_runtime"] = types.SimpleNamespace()
    exec(compile(sliced, str(shim_path), "exec"), namespace)
    return namespace, sliced


def _write_launch_json(gamedir, payload):
    import json as json_mod

    path = gamedir / "vnflight_launch.json"
    path.write_text(json_mod.dumps(payload), encoding="utf-8")
    return path


def _set_launch_env(monkeypatch, bridge, token, save):
    monkeypatch.setenv("VNFLIGHT_ENABLED", "1")
    monkeypatch.setenv("VNFLIGHT_BRIDGE_URL", bridge)
    monkeypatch.setenv("VNFLIGHT_SHIM_TOKEN", token)
    monkeypatch.setenv("VNFLIGHT_SAVE_SLOT", save)


# ---------------------------------------------------------------------------
# Screenshot push throttle (executable slice)
#
# `_vnf_capture_screenshot` is the single choke point for every screenshot
# path (interaction callback, scene change, 6.x tick, manual command).  Under
# auto-advance + restart_interaction churn the callbacks fire ~20x/sec; the
# min-interval + content-dedup gates keep that from saturating the bridge.
# These tests exec the throttle slice out of the shim and drive it with a
# controllable clock + capture bytes.
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now


class _RecordingClient:
    def __init__(self):
        self.pushes = []

    def push_event(self, event):
        self.pushes.append(event)


def _screenshot_namespace(clock, client, player, capture):
    """Exec the throttle state + `_vnf_capture_screenshot` slice from the shim.

    *capture* is a zero-arg callable returning the raw bytes the fake
    ``renpy.exports.screenshot_to_bytes`` should hand back.
    """
    import base64 as base64_mod
    import hashlib as hashlib_mod
    import traceback
    import types

    source = SHIM.read_text(encoding="utf-8")
    # Brittle anchors: fail loudly if the throttle block moves.
    start = source.index("    _vnf_screenshot_last_push = _VNF_NATIVE_LIST_TYPE([None])")
    end = source.index("    _vnf_runtime._vnf_screenshot_pending = None", start)
    sliced = textwrap.dedent(source[start:end])

    def save_png(surface, buffer, compress):
        buffer.write(capture())

    exports = types.SimpleNamespace(
        screenshot_to_bytes=lambda size: pytest.fail("engine screenshot state"),
    )
    display = types.SimpleNamespace(
        draw=types.SimpleNamespace(screenshot=lambda tree: types.SimpleNamespace(get_size=lambda: (1280, 720))),
        scale=types.SimpleNamespace(smoothscale=lambda surface, size: surface),
        module=types.SimpleNamespace(save_png=save_png),
    )
    game = types.SimpleNamespace(interface=types.SimpleNamespace(started=True, surftree=object()))
    namespace = {
        "vnf_player": player,
        "_vnf_client": client,
        "_vnf_time": clock,
        "_vnf_clock": clock.time,
        "_vnf_hashlib": hashlib_mod,
        "_vnf_base64_module": base64_mod,
        "_vnf_tb_module": traceback,
        "renpy": types.SimpleNamespace(exports=exports, display=display, game=game),
        "_VNF_NATIVE_LIST_TYPE": list,
    }
    exec(compile(sliced, str(SHIM), "exec"), namespace)
    return namespace, sliced


def _screenshot_player():
    import types

    return types.SimpleNamespace(
        enabled=True,
        screenshot_enabled=True,
        screenshot_size=None,
        screenshot_min_interval=1.0,
        debug=False,
    )


# ---------------------------------------------------------------------------
# Turbo mode (executable slice)
#
# Turbo is the "render as fast as the engine allows" switch for agent-driven
# validation runs: instant text, no transitions, clamped scripted pauses.
# Everything it touches is saved on the way in, so these tests care mostly
# about the restore path and about the pause patch NOT stacking.
# ---------------------------------------------------------------------------


def _turbo_namespace(player=None, preferences=None, pause=None):
    """Exec the turbo block out of the shim against a fake Ren'Py."""
    import types

    source = SHIM.read_text(encoding="utf-8")
    # Brittle anchors: fail loudly if the turbo block moves.
    start = source.index("    # --- Turbo mode ---")
    end = source.index("    def _vnf_periodic_auto_advance():", start)
    sliced = textwrap.dedent(source[start:end])

    if player is None:
        player = types.SimpleNamespace(
            enabled=True, turbo=False, fast_forward=False, debug=False,
            auto_advance_delay=1, post_action_delay=2)
    if preferences is None:
        preferences = types.SimpleNamespace(text_cps=30, transitions=2)
    if pause is None:
        calls = []

        def pause(delay=None, **kwargs):
            calls.append(delay)
            return delay

        pause.calls = calls

    renpy = types.SimpleNamespace(
        exports=types.SimpleNamespace(pause=pause),
        pause=pause,
        config=types.SimpleNamespace(allow_skipping=True),
        game=types.SimpleNamespace(preferences=preferences,
                                   persistent=types.SimpleNamespace(_vnf_stashed_prefs=None)),
    )
    stash_calls = []
    namespace = {
        "vnf_player": player,
        "renpy": renpy,
        "_vnf_log": lambda _message: None,
        # Persistent-stash helpers live outside the turbo slice; the
        # capture list lets tests assert turbo stashes what it mutates.
        "_vnf_stash_pref": lambda name, value: stash_calls.append(
            ("stash", name, value)),
        "_vnf_unstash_pref": lambda name: stash_calls.append(
            ("unstash", name)),
        "_vnf_auto_advance_active": True,
        "_vnf_enable_auto_advance": lambda: None,
        "_vnf_effective_dialogue_advance_mode": lambda: "afm",
    }
    namespace = load_shim_functions(namespace=namespace)
    stash, unstash = namespace["_vnf_stash_pref"], namespace["_vnf_unstash_pref"]
    def record_stash(name, value):
        stash_calls.append(("stash", name, value))
        stash(name, value)
    def record_unstash(name):
        stash_calls.append(("unstash", name))
        unstash(name)
    namespace["_vnf_stash_pref"] = record_stash
    namespace["_vnf_unstash_pref"] = record_unstash
    namespace["_VNF_NATIVE_LIST_TYPE"] = list
    ff_start = source.index("    _vnf_fast_forward_saved_box = _VNF_NATIVE_LIST_TYPE([None])")
    ff_end = source.index("    # --- Turbo mode ---", ff_start)
    exec(compile(textwrap.dedent(source[ff_start:ff_end]),
                 str(SHIM), "exec"), namespace)
    exec(compile(sliced, str(SHIM), "exec"), namespace)
    namespace["_fake_renpy"] = renpy
    namespace["_fake_prefs"] = preferences
    namespace["_original_pause"] = pause
    namespace["_stash_calls"] = stash_calls
    return namespace, sliced


# ---------------------------------------------------------------------------
# Panel (overlay / modal) text freshness
#
# A registered blocking overlay — Echoes' KIT/LOG/MAP, an adapter game's
# inventory/journal — draws a snapshot of live state: item counts, rows that
# only exist while something is held.  The scrape's delta filter exists for
# the opposite kind of screen (NVL history, terminal scrollback), and it used
# to swallow a re-shown panel whose lines had been emitted once before, so the
# panel body read as whatever happened to be new on the screens underneath.
# ---------------------------------------------------------------------------


def _panel_text_helpers():
    return load_shim_functions(
        "_vnf_panel_text_tags",
        "_vnf_scrape_emit_texts",
        "_vnf_scrape_text_pairs",
        "_vnf_modal_delta_texts",
    )


def _kit_scrape(counts, conditional=None):
    """Texts + per-text screen tags for one KIT-open scrape.

    Mirrors the live shape: the map and HUD stay visible underneath the
    modal panel, so their text is in every scrape too.
    """
    texts = ["Select station section", "STATION STATUS", "EQUIPMENT"]
    sources = ["observatory_map", "observatory_hud", "equipment_screen"]
    for label, count in counts:
        texts.append("{} x{}".format(label, count))
        sources.append("equipment_screen")
    for label in (conditional or []):
        texts.append(label)
        sources.append("equipment_screen")
    return texts, sources


# ---------------------------------------------------------------------------
# Menu-caption attribution (executable slice)
#
# Ren'Py speaks a `menu:` caption through the NARRATOR from
# ast.Menu.execute(), a path that never updates store._last_say_who.  The
# stale value still names whoever spoke last, so without a guard the
# caption is published as that character's dialogue -- live Echoes runs
# rendered Elara's interior prompts as "[Dr. Chen] Should I tell him?".
# ---------------------------------------------------------------------------


class _FakeMenuNode:
    """Stand-in for renpy.ast.Menu."""


class _FakeSayNode:
    """Stand-in for renpy.ast.Say."""


class _FakeCharacter:
    def __init__(self, name, kind=None):
        self.name = name
        # Ren'Py's ADVCharacter copies properties from ``kind`` and does not
        # retain it.  Character(kind=nvl) exposes both mode and display type.
        self.mode = kind or "adv"
        self.display_args = {"type": "nvl" if kind == "nvl" else "say"}


def _character_callback_env(node, last_say_who, last_say_what,
                            characters=None, mode="adv", string_types=str,
                            return_state=False, prepublished=None,
                            engine_version=(7, 5, 2),
                            note_nvl_callback=None):
    """Load the character callback with a stubbed Ren'Py around it.

    `node` is the AST node Ren'Py is currently executing -- a Menu node
    while a caption is being narrated, a Say node for ordinary dialogue.

    `return_state` additionally hands back the mutable engine state
    (`.node`, `.last_say_who`, `.last_say_what`) so a test can drive a
    SEQUENCE of statements through one callback -- required to exercise
    the dedup, which only compares against the immediately preceding
    push.
    """
    import time as time_mod

    pushed: list[dict] = []
    characters = characters or {}
    pending_menu_caption = [None]

    state = types.SimpleNamespace(
        node=node,
        last_say_who=last_say_who,
        last_say_what=last_say_what,
        nvl_occurrences=[],
    )

    store = types.SimpleNamespace(
        _last_say_who=last_say_who,
        _last_say_what=last_say_what,
        _mode=mode,
    )

    renpy = types.SimpleNamespace(
        ast=types.SimpleNamespace(Menu=_FakeMenuNode, Say=_FakeSayNode),
        game=types.SimpleNamespace(
            context=lambda: types.SimpleNamespace(current=("script", 1)),
            script=types.SimpleNamespace(lookup=lambda name: state.node),
            preferences=types.SimpleNamespace(afm_enable=False),
        ),
        store=store,
        python=types.SimpleNamespace(
            py_eval=lambda expr: characters[expr]),
        substitutions=types.SimpleNamespace(
            substitute=lambda raw: (raw, True)),
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(
                filter_text_tags=lambda value, allow=None: value)),
    )

    namespace = {
        "renpy": renpy,
        "_vnf_renpy_version": engine_version,
        "basestring": string_types,
        "vnf_player": types.SimpleNamespace(
            enabled=True, dialogue_dedup=True),
        "_vnf_get_last_say": lambda: (state.last_say_who, state.last_say_what),
        "_vnf_resolve_display_name_expr": lambda value: value,
        "_vnf_substitute": lambda value: value,
        "_vnf_log": lambda *a, **kw: None,
        "_vnf_client": types.SimpleNamespace(
            push_event=pushed.append),
        "_vnf_time": time_mod,
        "_vnf_mouse": types.SimpleNamespace(
            is_user_active=lambda: False),
        "_vnf_last_shim_action_time": time_mod.time(),
        "_vnf_auto_advanced_flag": [False],
        "_vnf_last_dialogue_push": [None, None, 0.0],
        "_vnf_pending_menu_caption": pending_menu_caption,
        "_vnf_last_scrape_text_pairs": [],
        "_vnf_prompt_bodies_shown": [],
        "_vnf_last_visible_scrape_hash": None,
        "last_say_text": None,
        "_vnf_note_nvl_callback_event": (
            note_nvl_callback or (
                lambda event, speaker_source=None:
                    state.nvl_occurrences.append(
                        (event.copy(), speaker_source)))),
        "_vnf_nvl_prepublished_callbacks": (
            prepublished if prepublished is not None else []),
        "_vnf_nvl_event_key": lambda event: (
            event.get("character"), event["text"]),
    }
    ns = load_shim_functions(
        "_vnf_executing_menu_statement",
        "_vnf_clean_event_text",
        "_vnf_stringify",
        "_vnf_character_display_name_state",
        "_vnf_character_display_name",
        "_vnf_claim_nvl_prepublished_callback_event",
        "_vnf_stage_menu_caption",
        "_vnf_attach_pending_menu_caption",
        "_vnf_commit_pending_menu_caption",
        "_vnf_flush_pending_menu_caption",
        "_vnf_character_callback",
        namespace=namespace,
    )
    state.pending_menu_caption = pending_menu_caption
    state.attach_pending_menu_caption = ns[
        "_vnf_attach_pending_menu_caption"
    ]
    state.commit_pending_menu_caption = ns[
        "_vnf_commit_pending_menu_caption"
    ]
    state.flush_pending_menu_caption = ns[
        "_vnf_flush_pending_menu_caption"
    ]
    if return_state:
        return ns["_vnf_character_callback"], pushed, state
    return ns["_vnf_character_callback"], pushed


def _nvl_occurrence_env():
    """Load the occurrence reconciler with Ren'Py-like name resolution."""
    pushed: list[dict] = []
    occurrences: list[tuple[str | None, str, str | None]] = []
    renpy = types.SimpleNamespace(
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(
                filter_text_tags=lambda value, allow=None: value)),
    )
    ns = load_shim_functions(
        "_vnf_nvl_speaker_key",
        "_vnf_nvl_event_key",
        "_vnf_note_nvl_callback_event",
        "_vnf_claim_nvl_callback_event",
        "_vnf_nvl_entry_event",
        "_vnf_publish_nvl_entry",
        namespace={
            "renpy": renpy,
            "basestring": str,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_clean_event_text": lambda value: str(value).strip(),
            "_vnf_stringify": lambda value: (
                None if value is None else str(value)),
            "_vnf_character_display_name_state": lambda who: (
                ("ARIA>", True) if who == "aria_nvl"
                else (getattr(who, "name", None), True)
                if who is not None else (None, True)),
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_client": types.SimpleNamespace(push_event=pushed.append),
        },
    )
    return ns, pushed, occurrences


def _after_load_observer_env(lifecycle, *, renpy6, latch_pending,
                             after_rollback):
    return load_shim_functions(
        "_vnf_after_load_callback", "_vnf_new_restore",
        "_vnf_observe_rollback_resume",
        namespace={
            "uuid": __import__("uuid"),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_runtime": types.SimpleNamespace(_vnf_restore=None, _vnf_restored_story_origin=None),
            "_vnf_is_renpy6": renpy6,
            "_vnf_mouse": types.SimpleNamespace(sync=lambda: None),
            "_vnf_clear_active_request": lambda: None,
            "_vnf_current_menu_context": [None],
            "_vnf_commit_pending_menu_caption": lambda: None,
            "_vnf_baseline_nvl_capture_state": lambda: None,
            "_vnf_reset_overlay_instance_generations": lambda: None,
            "_vnf_log": lambda *args, **kwargs: None,
            "_vnf_client": types.SimpleNamespace(
                push_event_sync=lambda event: lifecycle.append(
                    event["type"] + ":" + event["reason"]),
                push_event=lambda event: None),
            "_vnf_time": types.SimpleNamespace(time=lambda: 0.0),
            "_vnf_last_visible_scrape_hash": None,
            "_vnf_last_scrape_text_pairs": [],
            "_vnf_prompt_bodies_shown": [],
            "_vnf_get_inventory_stats": lambda: ({}, {}),
            "_vnf_finish_rollback_resume": (
                lambda: lifecycle.append("game_resumed:rollback")),
            "_vnf_rollback_resume_seen": [False],
            "_vnf_sys_mod": types.SimpleNamespace(
                _vnf_rollback_pending=[latch_pending]),
            "renpy": types.SimpleNamespace(game=after_rollback),
        },
    )


def _load_choice_merge_fns():
    source = SHIM.read_text(encoding="utf-8")
    start = source.index("    def _vnf_normalize_focus_label(label):")
    end = source.index("\n    def _vnf_push_game_state(", start)
    sliced = textwrap.dedent(source[start:end])
    # No renpy in the namespace: the normalizer's filter_text_tags call
    # raises NameError inside its try and the manual tag-strip fallback
    # runs — deterministic for the test.  Capture _vnf_log instead of
    # printing.
    logged = []
    choice_helpers = load_shim_functions('_vnf_choice_return_value', '_vnf_choice_action_parts')
    namespace = {
        "_vnf_log": logged.append,
        "_vnf_choice_return_value": choice_helpers['_vnf_choice_return_value'],
        "_vnf_choice_action_parts": choice_helpers['_vnf_choice_action_parts'],
        "_vnf_same_return_value": choice_helpers['_vnf_same_return_value'],
        "_vnf_is_mapping": lambda value: isinstance(value, dict),
        "_vnf_is_sequence": lambda value: isinstance(value, (list, tuple)),
    }
    exec(compile(sliced, str(SHIM), "exec"), namespace)
    namespace["_test_logged"] = logged
    return namespace


def _run_cmd_back(*, called_screen=None, modal=None, generic_game_menu=False,
                  screens=(), registered=(), passive=(), panel_lookup=None, rewind=True):
    """Execute the real ``_vnf_cmd_back`` with the branch-selecting probes
    stubbed, so the pushed ``command_result`` reflects the actual message
    text agents see -- not just a static substring check."""
    events = []
    ns = load_shim_functions(
        "_vnf_cmd_back",
        namespace={
            "_vnf_native_action_queue": None,
            "_vnf_queue_back_action": lambda action, args, **kw: events.append(dict(queued=action, **kw)),
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_get_showing_screens": lambda: screens,
            "_vnf_overlay_screens": set(registered),
            "_vnf_passive_overlay_screens": set(passive),
            "renpy": types.SimpleNamespace(exports=types.SimpleNamespace(
                get_screen=panel_lookup or dict(screens).get)),
            "_vnf_has_modal_overlay": lambda: modal,
            "_vnf_has_transient_custom_screen": lambda: called_screen,
            "_vnf_is_generic_game_menu_showing": lambda **kwargs: generic_game_menu,
            "_vnf_current_menu_context": [None],
            "_vnf_game_allows_rewind": lambda: rewind,
            "_vnf_text": lambda v, default=u"": str(v),
            "Return": lambda *a, **k: ("Return", a, k),
            "Hide": lambda *a, **k: ("Hide", a, k),
        },
    )
    ns["_vnf_cmd_back"]("back", {})
    return events


# ---------------------------------------------------------------------------
# Modal overlay PRESENTATION
#
# Blocking says "this screen owns input".  Modal says "the player sees this
# INSTEAD of the scene", which is a different question and needs its own
# declaration: an adapter game's journal is blocking but sits beside its dialogue,
# while Echoes' LOG/KIT/MAP paint a full-screen scrim over the observatory.
# The consumer needs the second fact to know whether to layer the panel's rows
# over the scene or present the panel as the whole surface.
# ---------------------------------------------------------------------------


def _overlay_registry_functions():
    return load_shim_functions(
        "_vnf_register_overlay_screen",
        "_vnf_set_overlay_presentation",
        "_vnf_visible_modal_overlay_tags",
        namespace={
            "_vnf_overlay_screens": set(),
            "_vnf_passive_overlay_screens": set(),
            "_vnf_retained_overlay_screens": set(),
            "_vnf_modal_overlay_screens": set(),
        },
    )


def _restore_test_env():
    ctx = types.SimpleNamespace(current="after_load_dialogue", return_stack=["saved_say"],
        scene_lists=types.SimpleNamespace(layers={}))
    runtime = types.SimpleNamespace(_vnf_restore=None, _vnf_restored_story_origin=None)
    queued = []
    client = types.SimpleNamespace(_queue_post=lambda path, event, **kw: queued.append(event) or object())
    ns = load_shim_functions("_vnf_new_restore", "_vnf_restore_event", "_vnf_restore_request",
        "_vnf_begin_restore_capture", "_vnf_record_restore_screen", "_vnf_finish_restore_capture", namespace={
            "_vnf_runtime": runtime, "uuid": __import__("uuid"),
            "vnf_player": types.SimpleNamespace(scrape_screens=True),
            "renpy": types.SimpleNamespace(store=types.SimpleNamespace(main_menu=False),
                                           config=types.SimpleNamespace(layers=[], top_layers=[]),
                                           game=types.SimpleNamespace(context=lambda: ctx)),
            "_vnf_request": types.SimpleNamespace(request_id="restored-menu"),
            "_vnf_deferred_choice": [None],
            "_vnf_client": client})
    return ns, runtime, ctx, queued


def _capture_restore_test_frame(ns, interactions):
    assert ns["_vnf_begin_restore_capture"]()
    ns["_vnf_record_restore_screen"](
        {"type": "screen_content", "texts": [], "buttons": []}, [])
    ns["_vnf_restore_event"]({"type": "game_state", "interactions": interactions})
    ns["_vnf_finish_restore_capture"]()


# --- A pending choice act is never dropped silently -------------------------
# The choice receipt carries execution_pending=True; the bridge keeps the act
# "accepted" until a final result arrives.  Every path that ends the menu must
# therefore settle the nonce, or the act waits for the lease expiry and is then
# blamed on the game.


class _PendingChoiceRequest:
    def __init__(self, nonce="n1", target=2, value_map=None):
        self.action_nonce = nonce
        self.obs_target = target
        self.value_map = value_map
        self.request_id = "req"
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.action_nonce = None
        self.obs_target = None


class _PendingChoiceClient:
    def __init__(self):
        self.events = []

    def push_event(self, event):
        self.events.append(event)

    def cancel_request_retry(self, _request_id):
        pass


class _PendingChoicePreresolve:
    final_target = None
    final_value_map = None

    def reset(self):
        pass


def _load_pending_choice_fns(request, client, preresolve=None, shim_flag=None):
    return load_shim_functions(
        "_vnf_report_pending_choice",
        "_vnf_report_menu_outcome_for_pending_choice",
        "_vnf_clear_active_request",
        namespace={
            "_vnf_request": request,
            "_vnf_client": client,
            "_vnf_preresolve": preresolve or _PendingChoicePreresolve(),
            "_vnf_shim_resolved_flag": shim_flag if shim_flag is not None else [True],
            "_vnf_unblock_mouse": lambda: None,
            "_vnf_runtime": types.SimpleNamespace(
                _vnf_active_choices=None, _vnf_old_max_default=None,
                _vnf_active_call_screen_name=None),
            "_vnf_log": lambda _message: None,
            "_vnf_text": lambda value, default=u"": str(value),
        },
    )


# --- Menu values are unwrapped exactly as Ren'Py returns them ----------------


def _load_choice_return_value():
    class ChoiceReturn:
        def __init__(self, label, value):
            self.label = label
            self.value = value

    fake_renpy = types.SimpleNamespace(ui=types.SimpleNamespace(ChoiceReturn=ChoiceReturn))
    ns = load_shim_functions(
        "_vnf_choice_return_value", "_vnf_unwrap_choice_value",
        namespace={"renpy": fake_renpy},
    )
    return ns, ChoiceReturn
