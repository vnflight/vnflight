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
    ns = load_shim_functions("_vnf_playback_status", namespace=dict(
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

    presentation_fields = {"annotation", "category", "_category", "is_selected", "tooltip", "group_description"}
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


def test_bridge_outbox_sends_prior_events_before_sync_boundary():
    import threading
    import time
    import types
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
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    sent = []
    def record_post(path, data, timeout=2.0):
        sent.append((path, data["value"], data["_source_seq"]))
        return {"ok": True}

    client._post = record_post

    client._queue_post("/event", {"value": "story"})
    client._queue_post("/request", {"value": "choice"}, wait=True)

    assert sent == [
        ("/event", "story", 1),
        ("/request", "choice", 2),
    ]


def test_bridge_outbox_preserves_a_concurrent_burst_before_request_boundary():
    """A loaded producer burst remains one contiguous source chronology."""
    import threading
    import time
    import types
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
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    sent = []
    sent_lock = threading.Lock()

    def slow_post(path, data, timeout=2.0):
        # Make queue pressure visible while keeping completion deterministic.
        time.sleep(0.001)
        with sent_lock:
            sent.append((path, data["_source_seq"]))
        return {"ok": True}

    client._post = slow_post
    producers = []
    for producer in range(8):
        thread = threading.Thread(target=lambda owner=producer: [
            client._queue_post("/event", {"value": (owner, index)})
            for index in range(25)
        ])
        producers.append(thread)
        thread.start()
    for thread in producers:
        thread.join()

    client._queue_post("/request", {"value": "choice"}, wait=True)

    assert [source_seq for _path, source_seq in sent] == list(range(1, 202))
    assert sent[-1] == ("/request", 201)


def test_screenshot_lane_cannot_block_story_request_barrier():
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": __import__("time"),
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    screenshot_started = threading.Event()
    release_screenshot = threading.Event()
    sent = []

    def post(path, data, timeout=2.0):
        if data.get("type") == "screenshot":
            screenshot_started.set()
            release_screenshot.wait(2.0)
        sent.append((path, data.get("type"), data["_source_id"]))
        return {"ok": True}

    client._post = post
    client._queue_post("/event", {"type": "screenshot", "image": "large"})
    assert screenshot_started.wait(1.0)

    result = client._queue_post(
        "/request", {"type": "choice_request"}, wait=True)

    assert result == {"ok": True}
    assert sent == [("/request", "choice_request", client._source_id)]
    release_screenshot.set()


def test_screenshot_lane_coalesces_waiting_frames_to_latest():
    import threading
    import time
    import types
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
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    first_started = threading.Event()
    release_first = threading.Event()
    sent = []

    def post(path, data, timeout=2.0):
        if data.get("image") == "A":
            first_started.set()
            release_first.wait(2.0)
        sent.append(data.get("image"))
        return {"ok": True}

    client._post = post
    client._queue_post("/event", {"type": "screenshot", "image": "A"})
    assert first_started.wait(1.0)
    client._queue_post("/event", {"type": "screenshot", "image": "B"})
    client._queue_post("/event", {"type": "screenshot", "image": "C"})
    release_first.set()
    deadline = time.time() + 1.0
    while len(sent) < 2 and time.time() < deadline:
        time.sleep(0.01)

    assert sent == ["A", "C"]


def test_repeated_bridge_failures_attempt_async_backlog_and_retain_barrier():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    logs = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": logs.append,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    recovered, attempted = threading.Event(), threading.Event()
    accepted = []
    def post(path, data, timeout=2.0):
        if path == '/transport':
            return {'ok': True}
        attempted.set()
        if not recovered.is_set():
            return None
        accepted.append((path, data.get('value')))
        return {'ok': True}
    client._post = post
    client._delivery_retry_delay = .01
    client._queue_post("/event", {"type": "game_state", "value": 0})
    assert attempted.wait(1)
    for index in range(1, 20):
        client._queue_post("/event", {"type": "game_state", "value": index})
    barrier_result = []
    barrier = threading.Thread(target=lambda: barrier_result.append(
        client._queue_post(
            "/request", {"type": "choice_request"}, wait=True)))
    barrier.start()
    try:
        barrier.join(.05)
        assert barrier.is_alive()  # An unacknowledged source row cannot be skipped.
        assert not accepted
        recovered.set()
        with client._outbox_condition:
            client._outbox_condition.notify_all()
        barrier.join(2.0)
        assert not barrier.is_alive()
        assert barrier_result == [{'ok': True}]
        assert accepted == [('/event', i) for i in range(20)] + [('/request', None)]
    finally:
        client._closed = True
        with client._outbox_condition:
            client._outbox_condition.notify_all()
        barrier.join(2)
    with client._outbox_condition:
        assert not client._outbox
        assert type(client._outbox) is namespace["_VNF_NATIVE_LIST_TYPE"]


def test_bridge_failure_fast_drain_does_not_shorten_barrier_timeout():
    import threading
    import time
    import types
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
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    observed_timeouts = []

    def record_failure(path, _data, timeout=2.0):
        if path == '/transport':
            return {'ok': True}
        observed_timeouts.append((path, timeout))
        return None if len(observed_timeouts) == 1 else {'ok': True}

    client._post = record_failure
    client._outbox_failure_streak = 1
    client._delivery_retry_delay = .01

    # Replaceable snapshots may fast-drain; story lines are now retained
    # barriers and must keep their full delivery budget.
    client._queue_post("/event", {"type": "game_state"}, timeout=2.0)
    client._queue_post(
        "/request", {"type": "choice_request"}, timeout=2.0, wait=True,
    )

    try:
        assert observed_timeouts[0] == ('/event', .25)
        assert 1.9 <= next(timeout for path, timeout in observed_timeouts if path == '/request') <= 2.0
    finally:
        client._closed = True
        with client._outbox_condition:
            client._outbox_condition.notify_all()


def test_bridge_barrier_expires_in_queue_without_late_submission():
    import threading
    import time
    import types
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
        "_vnf_log": lambda _message: None,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    first_started = threading.Event()
    release_first = threading.Event()
    sent = []

    def blocked_post(path, data, timeout=2.0):
        sent.append((path, data.get("type")))
        if data.get("type") == "narration":
            first_started.set()
            release_first.wait(1.0)
        return {"ok": True}

    client._post = blocked_post
    client._queue_post("/event", {"type": "narration"})
    assert first_started.wait(1.0)

    started = time.time()
    result = client._queue_post(
        "/inventory", {"type": "inventory"}, timeout=0.05, wait=True,
    )
    elapsed = time.time() - started
    with client._outbox_condition:
        assert not any(
            item["path"] == "/inventory" for item in client._outbox
        )
    release_first.set()
    assert client._queue_post(
        "/reset", {"type": "probe"}, timeout=1.0, wait=True,
    ) == {"ok": True}

    assert result is None
    assert elapsed < 0.5
    assert sent == [("/event", "narration"), ("/reset", "probe")]


def test_menu_teardown_cancels_current_replacement_request_id():
    from test_autoskip_handover import pipeline

    p = pipeline()
    p.ns["vnf_player"].auto_skip_single_choice = False
    cancelled = []
    p.ns["_vnf_client"].cancel_request_retry = cancelled.append
    # The visibility filter updates the same mutable handle retained by the
    # wrapper. Its separate contract tests verify the complete rebase.
    visibility = function_node(parse_shim_python(), "_vnf_periodic_vis_check")
    assert any(isinstance(node, ast.Assign)
               and any(ast.unparse(target) == "pending['wrapper_req'][0]"
                       for target in node.targets)
               and isinstance(node.value, ast.Name) and node.value.id == "_new_rid"
               for node in ast.walk(visibility))

    def native(items):
        context = p.ns["_vnf_current_menu_context"][0]
        p.bridge.pending_request = None
        p.ns["_vnf_cmd_resync"]("resync", {})
        replacement = context["req_id"]
        assert replacement == "request-2"
        context["wrapper_req"][0] = replacement
        cancelled[:] = []  # Observe teardown, not resync admission.
        return 0

    assert p.run(native) == 0
    assert "request-2" in cancelled and "request-1" not in cancelled
    endings = [event for event in p.events
               if event["type"] in ("choice_resolved", "choice_withdrawn")]
    assert [(event["type"], event["request_id"]) for event in endings] == [
        ("choice_resolved", "request-2")]


def test_resolution_expired_behind_request_is_retried_in_order():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    elapsed = [100.0]
    logs = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_elapsed_time": lambda: elapsed[0],
        "_vnf_log": logs.append,
        "_vnf_event_hooks": [],
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    sent = []
    request_entered = threading.Event()
    release_request = threading.Event()
    resolution_completed = threading.Event()
    caller_done = threading.Event()
    caller_errors = []

    def held_request(path, data, timeout=2.0):
        if data.get("type") == "input_request":
            request_entered.set()
            assert release_request.wait(5), "Request release was not signalled"
        sent.append((path, data.get("type"), data.get("request_id")))
        if data.get("type") == "input_resolved":
            resolution_completed.set()
        return {"ok": True}

    client._post = held_request
    original_queue_post = client._queue_post

    def short_deadline(path, data, timeout=2.0, wait=False, **kwargs):
        return original_queue_post(
            path, data, timeout=0.05, wait=wait, **kwargs)

    client._queue_post = short_deadline
    caller = None
    try:
        request_id = client.push_request(
            "input_request", prompt="Name", default="")
        assert request_entered.wait(2), logs

        def resolve():
            try:
                client.push_event_sync({
                    "type": "input_resolved", "request_id": request_id,
                })
            except BaseException as error:
                caller_errors.append(error)
            finally:
                caller_done.set()

        # Engine-thread publication is deliberately nonblocking. A background
        # caller exercises the synchronous deadline without blocking the engine.
        caller = threading.Thread(target=resolve)
        caller.start()
        assert caller_done.wait(2), logs
        assert not caller_errors
        with client._outbox_condition:
            retained = list(client._critical_event_items.values())
            resolution = next(item for item in retained
                              if item['data'].get('type') == 'input_resolved')
            assert resolution['wait'] is True and not resolution['started']
            assert resolution in client._outbox and not resolution['done'].is_set()
            assert sent == []
            elapsed[0] = resolution['deadline'] + 1.0
            assert namespace['_vnf_clock']() > resolution['deadline']

        # A caller's expired wait cannot discard its retained lifecycle event.
        release_request.set()
        assert resolution_completed.wait(2), logs
        with client._outbox_condition:
            assert client._outbox_condition.wait_for(
                lambda: not client._critical_event_items, timeout=2), logs
            assert client._critical_event_items == {}
        assert sent == [
            ("/request", "input_request", None),
            ("/event", "input_resolved", request_id),
        ]
    finally:
        release_request.set()
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        workers = [client._outbox_worker_thread, client._screenshot_worker_thread]
        if caller is not None:
            workers.append(caller)
        for worker in workers:
            worker.join(2)
            assert not worker.is_alive()


@pytest.mark.parametrize(
    "delivery_mode", ["not_accepted", "accepted"])
def test_critical_event_retries_in_place_before_later_story_output(
    delivery_mode,
):
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    restarts = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_pending_command_box": [{"name": "set"}],
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(
                restart_interaction=lambda: restarts.append(True))),
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    state = GameState()
    attempts = []
    narration_published = threading.Event()

    def publish(path, event, _timeout=2.0):
        attempts.append(dict(event))
        if len(attempts) == 1:
            if delivery_mode != "not_accepted":
                state.push_event(dict(event))
            return None
        sequence = state.push_event(dict(event))
        if event["type"] == "narration":
            narration_published.set()
        return {"ok": True, "event_counter": sequence}

    try:
        client._post = publish
        client.push_event_sync({
            "type": "command_result",
            "command": "set",
            "nonce": "set-1",
            "success": True,
        })
        client.push_event({"type": "narration", "text": "After set."})

        # A host clock correction must not shorten the delivery budget.
        deadline = time.monotonic() + 3.0
        while ((client._critical_event_items or len(attempts) < 3
                or not narration_published.is_set())
               and time.monotonic() < deadline):
            time.sleep(0.01)

        assert [event["type"] for event in attempts] == [
            "command_result", "command_result", "narration",
        ]
        assert attempts[0]["_source_id"] == attempts[1]["_source_id"]
        assert attempts[0]["_source_seq"] == attempts[1]["_source_seq"]
        assert [event["type"] for event in state.transcript] == [
            "command_result", "narration",
        ]
        assert client._critical_event_items == {}
        assert restarts == [True]
    finally:
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        workers = (client._outbox_worker_thread, client._screenshot_worker_thread)
        for worker in workers:
            worker.join(2)
        assert all(not worker.is_alive() for worker in workers)


def test_successful_critical_event_does_not_restart_without_pending_command():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    restarts = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_pending_command_box": [None],
        "_vnf_is_renpy6": False,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(
                restart_interaction=lambda: restarts.append(True))),
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    following_observation = threading.Event()
    def publish(_path, event, timeout=2.0):
        if event.get('type') == 'game_state':
            following_observation.set()
        return {"ok": True}
    client._post = publish

    client.push_event_sync({
        "type": "command_result",
        "command": "set",
        "nonce": "set-1",
        "success": True,
    })

    client.push_event({'type': 'game_state', 'interactions': []})
    # Map retirement happens before the worker's restart check. The following
    # ordered item proves it has passed that check before the negative assertion.
    assert following_observation.wait(2.0)
    assert client._critical_event_items == {}
    assert restarts == []


@pytest.mark.parametrize("status", [403, 409])
def test_terminal_critical_event_rejection_suspends_without_unblocking(status):
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    restarts = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_pending_command_box": [{"name": "set"}],
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(
                restart_interaction=lambda: restarts.append(True))),
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    suspended = threading.Event()
    def reject(path, *_args, **_kwargs):
        if path == "/transport":
            suspended.set()
        return {"_vnf_delivery_rejected": True, "status": status}
    client._post = reject

    try:
        client.push_event_sync({
            "type": "command_result", "command": "set",
            "nonce": "set-rejected", "success": True,
        })
        # The first rejected attempt releases the synchronous caller before
        # the worker publishes its suspension. Wait for that publication,
        # not for a scheduler-dependent immediate read of the shared field.
        assert suspended.wait(5), "rejected receipt never published its suspension"
        assert client._critical_event_items
        assert client._transport_suspension["retryable"] is False
        assert restarts == []
    finally:
        client._closed = True
        with client._outbox_condition:
            client._outbox_condition.notify_all()
        client._outbox_worker_thread.join(5)
        assert not client._outbox_worker_thread.is_alive()


def test_critical_event_acceptance_unknown_is_retained_deterministically():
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
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    state = GameState()
    first_started = threading.Event()
    release_first = threading.Event()
    attempts = []

    def publish(_path, event, _timeout=2.0):
        attempts.append(dict(event))
        if len(attempts) == 1:
            state.push_event(dict(event))
            first_started.set()
            release_first.wait(2.0)
            return None
        sequence = state.push_event(dict(event))
        return {"ok": True, "event_counter": sequence}

    client._post = publish
    event = {
        "type": "command_result",
        "command": "advance",
        "nonce": "advance-1",
        "success": True,
    }
    result = []

    def submit():
        result.append(client._queue_post(
            "/event", event, timeout=0.01, wait=True))

    submitter = threading.Thread(target=submit)
    submitter.start()
    assert first_started.wait(1.0)
    submitter.join(1.0)
    assert not submitter.is_alive()
    assert result[0][0] is client.POST_ACCEPTANCE_UNKNOWN

    release_first.set()
    deadline = time.time() + 2.0
    while client._critical_event_items and time.time() < deadline:
        time.sleep(0.01)

    assert len(attempts) == 2
    assert attempts[0]["_source_seq"] == attempts[1]["_source_seq"]
    assert len(state.transcript) == 1
    assert client._critical_event_items == {}


def test_critical_retry_uses_fresh_timeout_after_caller_budget_expires():
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    now = [100.0]
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "_vnf_elapsed_time": lambda: now[0],
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    critical_timeouts = []
    narration_started = threading.Event()
    release_narration = threading.Event()

    def publish(path, event, timeout=2.0):
        if path == "/event" and event.get("type") == "narration":
            narration_started.set()
            assert release_narration.wait(5.0)
        elif path == "/event" and event.get("type") == "command_result":
            critical_timeouts.append(timeout)
            if len(critical_timeouts) == 1:
                # The failed first attempt consumes the remaining caller budget.
                now[0] = 102.25
                return None
        return {"ok": True}

    client._post = publish
    # The engine thread only queues. A background caller still owns a bounded
    # synchronous budget, which must not shorten later retained retries.
    caller = threading.Thread(target=client.push_event_sync, args=({
        "type": "command_result",
        "command": "advance",
        "nonce": "advance-1",
        "success": True,
    },))
    try:
        client.push_event({"type": "narration", "text": "Before."})
        assert narration_started.wait(5.0)
        caller.start()
        with client._outbox_condition:
            assert client._outbox_condition.wait_for(
                lambda: bool(client._critical_event_items), timeout=5.0)
            item = next(iter(client._critical_event_items.values()))
            assert item["wait"] and not item["started"]
            assert item["deadline"] == 102.0
            # Advance only after the synchronous receipt is actually queued.
            now[0] = 101.75
        release_narration.set()
        caller.join(5.0)
        assert not caller.is_alive()

        with client._outbox_condition:
            assert client._outbox_condition.wait_for(
                lambda: not client._critical_event_items, timeout=5.0)

        # Transport-health POSTs are not receipt delivery attempts.
        assert critical_timeouts == pytest.approx([0.25, 2.0])
        assert now[0] > item["deadline"]
        assert client._critical_event_items == {}
    finally:
        client._closed = True
        release_narration.set()
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        for worker in (caller, client._outbox_worker_thread, client._screenshot_worker_thread):
            if worker.ident is not None:
                worker.join(5.0)
                assert not worker.is_alive()


def test_shim_forwards_nonce_to_all_command_results():
    source = SHIM.read_text(encoding="utf-8")

    assert 'and cmd_name in ("set", "get_defaults")' not in source
    # One push wrapper routes a handler's own receipt through the one
    # receipt path.
    assert "def _command_push(fallback)" in source
    assert '_event.get("type") == "command_result"' in source
    assert '_event.get("command") == cmd_name' in source
    assert "return _vnf_publish_command_result(_cmd_nonce, _event, deliver)" in source
    assert "_vnf_publish_command_result(_cmd_nonce, _handler_result)" in source
    assert source.count("_vnf_publish_command_result(_cmd_nonce, _event)") >= 2
    assert "finally:" in source
    assert "_vnf_client.push_event = _old_push_event" in source
    assert "_vnf_client.push_event_sync = _old_push_event_sync" in source


def test_critical_outbox_state_is_native_and_pauses_command_consumption():
    source = SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()

    assert "self._outbox = _VNF_NATIVE_LIST_TYPE()" in source
    assert "self._critical_event_items = _VNF_NATIVE_DICT_TYPE()" in source
    assert "item = _VNF_NATIVE_DICT_TYPE({" in source
    assert "result = _VNF_NATIVE_LIST_TYPE((None,))" in source
    assert "self._delivery_attempt_limit = 4" in source
    assert 'resume_pending_command = (policy["blocks_commands"]' in source
    assert "and not self._critical_event_items)" in source
    poller_screen = source[
        source.index("screen vnf_command_poller():"):
        source.index("screen vnf_player_debug():")
    ]
    assert "not _vnf_client.has_pending_critical_events()" in poller_screen
    for function_name in (
        "_vnf_command_poll_worker",
        "_vnf_periodic_check_pending_command",
        "_vnf_interact_execute_command",
        "_vnf_6x_poll_and_execute",
    ):
        function_source = ast.unparse(function_node(module, function_name))
        assert "has_pending_critical_events" in function_source


def test_pending_command_is_not_executed_across_critical_barrier():
    pending = {"name": "set", "args": {}, "nonce": "set-2"}
    calls = []
    client = types.SimpleNamespace(
        has_pending_critical_events=lambda: True,
    )
    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [pending],
        "_vnf_client": client,
        "_vnf_command_handlers": {
            "set": lambda _name, _args: calls.append(True),
        },
        "_vnf_command_result_cache": {},
        "_vnf_command_causal_boundaries": {},
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": lambda _nonce, _event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()

    assert ns["_vnf_pending_command_box"][0] is pending
    assert calls == []


def test_shim_save_load_emit_matching_command_results_without_fake_quick_aliases():
    source = SHIM.read_text(encoding="utf-8")

    assert '_vnf_add_command_handler("quicksave", _vnf_cmd_save)' not in source
    assert '_vnf_add_command_handler("quickload", _vnf_cmd_load)' not in source
    save = function_node(parse_shim_python(), "_vnf_cmd_save")
    receipts = [node for node in ast.walk(save)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_vnf_receipt"]
    fields = [{kw.arg: ast.unparse(kw.value) for kw in call.keywords}
              for call in receipts]
    assert fields and all(row["command"] == "cmd_name" for row in fields)
    successes = [row for row in fields if row.get("success") == "True"]
    assert len(successes) == 1
    assert successes[0]["slot"] == "slot"


def test_shim_load_resets_only_after_load_success_signal():
    source = SHIM.read_text(encoding="utf-8")
    start = source.index("    def _vnf_cmd_load(")
    end = source.index("\n    def _vnf_cmd_rollback(", start)
    load_source = source[start:end]

    call_pos = load_source.index("            _load_fn(slot)")
    control_pos = load_source.index("        except BaseException as _load_e:")
    success_pos = load_source.index(
        "            if _vnf_is_load_success_exception(_load_e):")
    failure_pos = load_source.index(
        "            if not isinstance(_load_e, Exception):")
    reset_call = load_source.index("                _observe_load_transfer(_load_e)")
    assert call_pos < control_pos < success_pos < reset_call < failure_pos
    # The bookkeeping helper lives in a separate frame to preserve Python 2's
    # native traceback. Its definition is not an early reset invocation.
    load = function_node(parse_shim_python(), "_vnf_cmd_load")
    native_try = next(node for node in ast.walk(load) if isinstance(node, ast.Try)
                      and any(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                              and isinstance(stmt.value.func, ast.Name)
                              and stmt.value.func.id == "_load_fn" for stmt in node.body))
    declined = "\n".join(ast.unparse(node) for node in native_try.orelse)
    assert "_observe_load_transfer" not in declined
    assert "_vnf_reset_after_load_transfer" not in declined
    assert "_vnf_after_load_callback()" not in declined
    assert "success=False" in declined


def test_native_load_and_rollback_emit_resume_events():
    module = parse_shim_python()
    after_load = function_node(module, "_vnf_after_load_callback")
    observe_rollback = function_node(module, "_vnf_observe_rollback_resume")
    rollback = function_node(module, "_vnf_rollback_resume_interact_callback")
    finish_rollback = function_node(module, "_vnf_finish_rollback_resume")

    after_load_source = ast.unparse(after_load)
    observe_rollback_source = ast.unparse(observe_rollback)
    rollback_source = ast.unparse(rollback)
    finish_source = ast.unparse(finish_rollback)
    assert "game_resumed" in after_load_source and "load" in after_load_source
    assert "_vnf_engine_entry(_vnf_observe_rollback_resume)" in rollback_source
    assert "_vnf_finish_rollback_resume()" in observe_rollback_source
    assert "game_resumed" in finish_source and "rollback" in finish_source


class _FakeRewindExports:
    def __init__(self, can_rollback_value):
        self._can_rollback_value = can_rollback_value

    def can_rollback(self):
        return self._can_rollback_value


class _FakeRewindGame:
    def __init__(self, context_rollback):
        self._context = types.SimpleNamespace(rollback=context_rollback)

    def context(self):
        return self._context


class _FakeRewindRenpy:
    """Stubs only the can_rollback() signals _vnf_cmd_rewind consults.

    ``rollback_enabled``/``context_rollback`` mirror the two SDK eras
    exercised by real games: 7.5.2's ``can_rollback()`` only checks
    ``config.rollback_enabled`` + the rollback log, while 8.x additionally
    checks ``store._rollback`` and ``context().rollback`` first.
    """

    def __init__(
        self,
        can_rollback_value,
        rollback_enabled=True,
        store_rollback=True,
        context_rollback=True,
    ):
        self.exports = _FakeRewindExports(can_rollback_value)
        self.config = types.SimpleNamespace(rollback_enabled=rollback_enabled,
                                            layers=['screens'], top_layers=[])
        self.exports.scene_lists = lambda: types.SimpleNamespace(layers={'screens': []})
        self.store = types.SimpleNamespace(_rollback=store_rollback)
        self.game = _FakeRewindGame(context_rollback)


class _FakeRollbackAction:
    """Stand-in for the common00 ``Rollback`` screen action."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class _RewindRecordingClient:
    def __init__(self):
        self.events = []

    def push_event(self, event):
        self.events.append(event)


def _load_rewind_namespace(fake_renpy, is_legacy):
    client = _RewindRecordingClient()
    namespace = {
        "_vnf_is_legacy": is_legacy,
        "renpy": fake_renpy,
        "_vnf_client": client,
        "_vnf_text": lambda value: str(value),
        "Rollback": _FakeRollbackAction,
        "_vnf_native_action_queue": None,
    }
    ns = load_shim_functions(
        "_vnf_cmd_rewind", "_vnf_rewind_refusal_reason",
        namespace=namespace,
    )
    return ns, client


def test_rewind_queues_rollback_when_checkpoint_available_on_renpy75():
    fake_renpy = _FakeRewindRenpy(can_rollback_value=True, rollback_enabled=True)
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=True)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert client.events == []  # No completion before the queued native call.
    assert isinstance(ns["_vnf_native_action_queue"], _FakeRollbackAction)


def test_rewind_refusal_names_game_disabled_reason():
    # e.g. an adapter game's options.rpy sets config.rollback_enabled = False
    # game-wide; can_rollback() is False from the very first interaction,
    # not just after a specific choice.
    fake_renpy = _FakeRewindRenpy(can_rollback_value=False, rollback_enabled=False)
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=True)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert len(client.events) == 1
    event = client.events[0]
    assert event["success"] is False
    assert event["reason"] == "rollback_disabled_by_game"
    assert event["error"] == "Rewind is disabled by the game. Use load() on a save to go back, or continue."
    assert ns["_vnf_native_action_queue"] is None


def test_rewind_refusal_names_context_blocked_reason_on_renpy8():
    # A called screen / nested interaction (renpy.game.context().rollback
    # False) only gates can_rollback() on the 8.x export -- not on 7.x/6.x.
    fake_renpy = _FakeRewindRenpy(
        can_rollback_value=False,
        rollback_enabled=True,
        store_rollback=True,
        context_rollback=False,
    )
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=False)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert len(client.events) == 1
    event = client.events[0]
    assert event["success"] is False
    assert event["reason"] == "context_blocks_rollback"
    assert "called screen" in event["error"]


def test_rewind_refusal_names_no_checkpoint_reason_on_legacy():
    # rollback is enabled and no game-side gate applies -- can_rollback()
    # is False only because the rollback log has no checkpoint yet.
    fake_renpy = _FakeRewindRenpy(can_rollback_value=False, rollback_enabled=True)
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=True)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert len(client.events) == 1
    event = client.events[0]
    assert event["success"] is False
    assert event["reason"] == "no_checkpoint_yet"


def test_shim_load_preserves_state_on_failure_and_resets_on_success():
    class LoadSucceeded(Exception):
        pass

    class FakeClient:
        def __init__(self):
            self.events = []
            self.reset_count = 0

        def push_event_sync(self, event):
            self.events.append(event)

        def reset_bridge(self, **kw):
            self.reset_count += 1

    class FakeAutoskip:
        def __init__(self):
            self.reset_count = 0

        def reset(self):
            self.reset_count += 1

    client = FakeClient()
    autoskip = FakeAutoskip()
    active_clear_count = [0]
    deferred_choice = ["pending-choice"]
    pending_vis_check = ["pending-visibility"]
    load_behavior = [RuntimeError("corrupt save")]

    def fake_load(_slot):
        raise load_behavior[0]

    namespace = load_shim_functions(
        "_vnf_cmd_load", "_vnf_new_restore",
        namespace={
            "uuid": __import__("uuid"),
            "_VNF_CONTROL_EXCEPTIONS": (LoadSucceeded,),
            "_vnf_is_load_success_exception": (
                lambda exc: isinstance(exc, LoadSucceeded)),
            "_vnf_autoskip": autoskip,
            "_vnf_clear_active_request": lambda: active_clear_count.__setitem__(
                0, active_clear_count[0] + 1),
            "_vnf_client": client,
            "_vnf_deferred_choice": deferred_choice,
            "_vnf_log": lambda _message: None,
            "_vnf_pending_vis_check": pending_vis_check,
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(_in_replay=False),
                exports=types.SimpleNamespace(load=fake_load),
                loadsave=types.SimpleNamespace(list_slots=lambda: ["1-1"]),
            ),
        },
    )
    cmd_load = namespace["_vnf_cmd_load"]

    cmd_load("load", {"slot": "1"})

    assert active_clear_count == [0]
    assert autoskip.reset_count == 0
    assert client.reset_count == 0
    assert deferred_choice == ["pending-choice"]
    assert pending_vis_check == ["pending-visibility"]
    assert client.events[-1]["success"] is False
    assert client.events[-1]["error"] == "corrupt save"

    load_behavior[0] = LoadSucceeded()
    with pytest.raises(LoadSucceeded):
        cmd_load("load", {"slot": "1"})

    assert active_clear_count == [1]
    assert autoskip.reset_count == 1
    assert client.reset_count == 1
    assert deferred_choice == [None]
    assert pending_vis_check == [None]
    # The transfer resets stale presentation, but only after_load can certify
    # application. No success is emitted from the exception alone.
    assert len(client.events) == 1 and client.events[0]["success"] is False
    attempt = namespace["_vnf_runtime"]._vnf_load_attempt
    assert attempt["receipt"]["execution_pending"] is True
    assert attempt["receipt"]["slot"] == "1-1"
    assert attempt["restore"] is namespace["_vnf_runtime"]._vnf_restore


def test_shim_transform_pipelines_log_failures_and_preserve_control_flow():
    source = SHIM.read_text(encoding="utf-8")

    for fn_name, log_text in (
        ("_vnf_apply_screen_transforms", "Screen transform error in"),
        ("_vnf_apply_action_transforms", "Action transform error in"),
    ):
        start = source.index("    def {}(".format(fn_name))
        end = source.index("\n    def ", start + 8)
        fn_source = source[start:end]
        assert "except _VNF_CONTROL_EXCEPTIONS:\n                raise" in fn_source
        if fn_name == "_vnf_apply_action_transforms":
            assert "if vnf_player.debug:" in fn_source
        assert log_text in fn_source
        assert "_vnf_tb_module.format_exc()" in fn_source


def test_shim_profiles_support_text_dialogue_advance_mode():
    source = SHIM.read_text(encoding="utf-8")

    assert 'self.dialogue_advance_mode = "auto"' in source
    assert "self.text_cps = 0" in source
    assert "self.post_reveal_hold = 0.0" in source
    assert "def _vnf_effective_dialogue_advance_mode" in source
    assert "def _vnf_apply_text_cps_preference" in source
    assert '_vnf_pref_claim("text_speed", "text_cps", int(vnf_player.text_cps), 10, reassert=explicit)' in source
    assert "renpy.game.preferences.text_cps =" not in source
    assert 'elif key == "fast_forward":' in source
    assert "_reveal_time + vnf_player.post_reveal_hold" in source
    assert "_read_time + vnf_player.auto_advance_delay" in source


def test_save_slot_redirect_has_logger_before_init_call():
    source = SHIM.read_text(encoding="utf-8")
    log_pos = source.index("def _vnf_log(msg):")
    apply_pos = source.index("def _vnf_apply_save_slot(slot_name):")
    init_call_pos = source.index("_vnf_apply_save_slot(vnf_player.save_slot)")

    assert log_pos < apply_pos < init_call_pos


def test_act_command_handler_keeps_observation_metadata_in_runtime():
    module = parse_shim_python()
    fn = function_node(module, "_vnf_cmd_act")
    button = function_node(module, "_vnf_cmd_act_button")  # The act's button click.

    names = {
        "_vnf_button_observation_start",
        "_vnf_button_observation_focus_applied",
    }
    assert not (names & (global_names(fn) | global_names(button)))
    assert names <= {node.attr for node in ast.walk(button) if isinstance(node, ast.Attribute)
                     and isinstance(node.value, ast.Name) and node.value.id == "_vnf_runtime"}


def test_button_observation_queues_native_action_and_pending_click():
    module = parse_shim_python()
    fn = function_node(module, "_vnf_execute_button_observation")

    assert "_vnf_pending_click" not in assigned_names(fn)
    calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "_vnf_queue_native_click"]
    assert len(calls) == 1  # An observation fault refuses; it must not execute a fallback.
    writer = function_node(module, "_vnf_queue_native_click")
    assert "_vnf_pending_click" not in global_names(writer)
    assert "_vnf_pending_click" not in assigned_names(writer)
    assert {node.attr for node in ast.walk(writer) if isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)} == {
                "_vnf_native_action_queue", "_vnf_pending_click_action", "_vnf_pending_click"}


def test_nvl_scroll_tracks_rebuilt_adjustment_with_same_geometry():
    """A Ren'Py interaction restart must not strand choice observation."""
    class Adjustment:
        def __init__(self, value):
            self.range = 600
            self.page = 300
            self.value = value

        def change(self, value):
            self.value = value

    old_adjustment = Adjustment(120)
    live_adjustment = Adjustment(600)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=old_adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=None,
    )
    now = [12.0]
    ns = load_shim_functions(
        "_vnf_nvl_auto_scroll_tick",
        "_vnf_nvl_scroll_in_progress",
        namespace={
            "vnf_player": types.SimpleNamespace(
                nvl_auto_scroll=True,
                nvl_auto_scroll_delay=0.0,
                nvl_auto_scroll_speed=100.0,
                reading_cps=0.0,
            ),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: live_adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(
                    restart_interaction=lambda: None,
                ),
            ),
        },
    )

    ns["_vnf_nvl_auto_scroll_tick"]()

    assert scroll.adj is live_adjustment
    assert scroll.done_time == 12.0
    now[0] = 14.1
    assert ns["_vnf_nvl_scroll_in_progress"]() is False


def test_nvl_scroll_rebuilt_before_bottom_clears_prior_settle_time():
    class Adjustment:
        def __init__(self, value):
            self.range = 600
            self.page = 300
            self.value = value

        def change(self, value):
            self.value = value

    old_adjustment = Adjustment(600)
    live_adjustment = Adjustment(120)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=old_adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=11.0,
    )
    ns = load_shim_functions(
        "_vnf_nvl_auto_scroll_tick",
        namespace={
            "vnf_player": types.SimpleNamespace(
                nvl_auto_scroll=True,
                nvl_auto_scroll_delay=10.0,
                nvl_auto_scroll_speed=100.0,
                reading_cps=0.0,
            ),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: live_adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: 12.0),
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(
                    restart_interaction=lambda: None,
                ),
            ),
        },
    )

    ns["_vnf_nvl_auto_scroll_tick"]()

    assert scroll.adj is live_adjustment
    assert scroll.done_time is None


def test_nvl_scroll_bottom_observed_outside_tick_starts_grace_period():
    adjustment = types.SimpleNamespace(range=600, page=300, value=600)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=None,
    )
    now = [12.0]
    ns = load_shim_functions(
        "_vnf_nvl_scroll_in_progress",
        namespace={
            "vnf_player": types.SimpleNamespace(nvl_auto_scroll=True),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
        },
    )

    assert ns["_vnf_nvl_scroll_in_progress"]() is True
    assert scroll.done_time == 12.0
    now[0] = 14.1
    assert ns["_vnf_nvl_scroll_in_progress"]() is False


def test_nvl_scroll_gate_rebuild_before_bottom_restarts_settle_time():
    old_adjustment = types.SimpleNamespace(range=600, page=300, value=600)
    live_adjustment = types.SimpleNamespace(range=600, page=300, value=120)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=old_adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=9.0,
    )
    now = [12.0]
    ns = load_shim_functions(
        "_vnf_nvl_scroll_in_progress",
        namespace={
            "vnf_player": types.SimpleNamespace(nvl_auto_scroll=True),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: live_adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
        },
    )

    assert ns["_vnf_nvl_scroll_in_progress"]() is True
    assert scroll.done_time is None
    live_adjustment.value = 600
    assert ns["_vnf_nvl_scroll_in_progress"]() is True
    assert scroll.done_time == 12.0


def test_choice_observation_has_progress_lease_and_hard_deadline():
    now = [15.0]
    finished = []
    events = []
    request = types.SimpleNamespace(
        obs_start=1.0,
        obs_target=1,
        obs_deadline=20.0,
        obs_last_progress=1.0,
        external_mode=False,
        is_input=False,
        focus_applied=True,
        scroll_correction=True,
        choice_scrolled=False,
        choice_len=1,
    )
    ns = load_shim_functions(
        "_vnf_execute_observation",
        namespace={
            "vnf_player": types.SimpleNamespace(
                enabled=True,
                choice_delay_speed_scroll=0.0,
                choice_delay_offset_scroll=0.0,
                choice_delay_speed_no_scroll=0.0,
                choice_delay_offset_no_scroll=0.0,
            ),
            "_vnf_request": request,
            "_vnf_nvl_scroll_in_progress": lambda: True,
            "_vnf_finish_observation": lambda: finished.append(True),
            "_vnf_highlight_choice": lambda _target: True,
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_log": lambda _message: None,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
            "time": types.SimpleNamespace(time=lambda: now[0]),
            "renpy": types.SimpleNamespace(),
            "_vnf_EndInteraction": type("EndInteraction", (Exception,), {}),
            "_VNF_CONTROL_EXCEPTIONS": (),
        },
    )

    ns["_vnf_current_menu_context"][0] = {}
    install_fixture_menu_owner(ns)
    ns["_vnf_execute_observation"]()
    assert finished == []
    assert events[-1]["type"] == "observation_progress"
    assert events[-1]["phase"] == "nvl_scroll"

    now[0] = 20.0
    ns["_vnf_execute_observation"]()
    assert finished == [True]


def test_choice_observation_deadline_stays_inside_bridge_idle_budget():
    request = types.SimpleNamespace()
    ns = load_shim_functions(
        "_vnf_begin_observation",
        namespace={
            "vnf_player": types.SimpleNamespace(action_timeout=900.0),
            "_vnf_request": request,
            "_VNFRequestState": types.SimpleNamespace(OBSERVING="observing"),
            "_vnf_time": types.SimpleNamespace(time=lambda: 100.0),
            "_vnf_elapsed_time": lambda: 100.0,
        },
    )

    duration = ns["_vnf_begin_observation"](3)

    assert duration == 90.0
    assert request.obs_deadline == 190.0
    assert request.obs_target == 3
    assert request.state == "observing"

    vnf_player = ns["vnf_player"]
    vnf_player.action_timeout = object()
    assert ns["_vnf_begin_observation"](4) == 90.0


def test_act_button_observation_skips_main_menu_context():
    source = SHIM.read_text(encoding="utf-8")
    assert 'not getattr(renpy.store, "main_menu", False)' in source
    assert 'matched_screen not in ("menu", "main_menu")' in source


def test_direct_choice_observation_delay_is_numeric_for_cli_consumers():
    source = SHIM.read_text(encoding="utf-8")
    start = source.index("def _vnf_cmd_act")
    end = source.index("def _vnf_cmd_screenshot", start)
    body = source[start:end]

    assert 'type="observation_started"' in body
    assert "delay=0.0" in body
    assert "delay=None" not in body


def _exact_button_shim_interactions():
    """A reconstructed recorded surface: a KIT button alongside a story
    choice whose label happens to contain the substring "kit"."""
    return [
        {"id": "1", "source": "choice", "index": 1,
         "display_label": (
             "The signal analysis toolkit - pull the waveform apart "
             "layer by layer.")},
        {"id": "2", "source": "choice", "index": 2,
         "display_label": (
             "The spacetime equations - if this is temporal, there "
             "must be a mechanism.")},
        {"id": "3", "source": "choice", "index": 3,
         "display_label": "ARIA's source logs - whatever this is, it "
                           "came through our hardware."},
        {"id": "hud:KIT", "source": "button", "index": 4,
         "display_label": "KIT"},
    ]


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


@pytest.mark.parametrize("target", ["KIT", "LOG", "The"])
def test_act_resolver_short_absent_control_does_not_select_story(target):
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions()[:3])
    assert ns["_vnf_resolve_act_interaction"]({"label": target}) == (None, None)


def test_act_resolver_exact_button_wins_over_fuzzy_toolkit_choice():
    """act(target="KIT") must resolve to the exact KIT button, never
    the story choice that merely contains "kit" as a substring."""
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions())

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"label": "KIT"})

    assert ambiguous is None
    assert matched is not None
    assert matched["id"] == "hud:KIT"


def test_act_resolver_exact_story_choice_label_still_resolves():
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions())

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({
        "label": "ARIA's source logs - whatever this is, it came "
                 "through our hardware.",
    })

    assert ambiguous is None
    assert matched is not None
    assert matched["id"] == "3"


def test_act_resolver_fuzzy_match_refuses_when_ambiguous():
    """Without an exact hit, a fuzzy target must land on exactly one
    interaction or refuse -- never guess among several."""
    interactions = [
        {"id": "map:HABITAT", "source": "button", "index": 1,
         "display_label": "HABITAT"},
        {"id": "map:HABITAT_LOG", "source": "button", "index": 2,
         "display_label": "HABITAT LOG"},
    ]
    ns = _load_resolve_act_interaction(interactions)

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"label": "habi"})

    assert matched is None
    assert ambiguous is not None
    assert {itr["id"] for itr in ambiguous} == {
        "map:HABITAT", "map:HABITAT_LOG",
    }


def test_act_resolver_exact_match_ties_across_categories_refuse():
    """A target that exactly matches BOTH a story choice and a button must
    refuse instead of silently preferring one category."""
    interactions = [
        {"id": "1", "source": "choice", "index": 1,
         "display_label": "Close the hatch."},
        {"id": "hud:close", "source": "button", "index": 2,
         "display_label": "Close the hatch."},
    ]
    ns = _load_resolve_act_interaction(interactions)

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({
        "label": "Close the hatch.",
    })

    assert matched is None
    assert ambiguous is not None
    assert {itr["source"] for itr in ambiguous} == {"choice", "button"}


def test_act_resolver_numeric_index_is_unambiguous():
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions())

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"index": 4})

    assert ambiguous is None
    assert matched is not None
    assert matched["id"] == "hud:KIT"


def test_act_command_pushes_candidate_list_on_ambiguous_target():
    """The command handler surfaces every candidate and never queues a
    click when the resolver comes back ambiguous."""
    events = []
    interactions = [
        {"id": "map:HABITAT", "source": "button", "index": 1,
         "display_label": "HABITAT"},
        {"id": "map:HABITAT_LOG", "source": "button", "index": 2,
         "display_label": "HABITAT LOG"},
    ]
    ns = load_shim_functions(
        "_vnf_cmd_act", "_vnf_resolve_act_interaction", "_vnf_act_candidate_desc",
        namespace={
            "_vnf_current_interactions": interactions,
            "_vnf_interaction_aliases": {},
            "_vnf_normalize_quotes": lambda s: s,
            "_vnf_text": lambda v, default=u"": v,
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_native_action_queue": None,
            "_vnf_pending_click": None,
            "_vnf_button_observation_start": None,
            "_vnf_button_observation_target": None,
            "_vnf_button_observation_focus_applied": None,
        },
    )

    ns["_vnf_cmd_act"]("act", {"label": "habi"})

    assert len(events) == 1
    result = events[0]
    assert result["success"] is False
    assert "matches more than one thing" in result["error"]
    assert "HABITAT" in result["error"]
    assert "HABITAT LOG" in result["error"]
    # Fail closed: nothing was queued to click.
    assert ns["_vnf_native_action_queue"] is None
    assert ns["_vnf_pending_click"] is None


def test_interaction_builder_uniquifies_duplicate_ids():
    ns = load_shim_functions("_vnf_build_interactions", namespace={
        "_vnf_normalize_quotes": lambda text: text})
    actions = [dict(source="button", label="Use", screen="inventory",
                    type="button", index=i) for i in (1, 2)]
    rows = ns["_vnf_build_interactions"](actions, set_global=False)
    assert [row["id"] for row in rows] == ["inventory:Use", "inventory:Use#2"]


def test_selected_state_survives_real_action_and_interaction_builders():
    ns = load_shim_functions(
        "_vnf_build_action_list", "_vnf_build_interactions", "_vnf_categorize_action",
        namespace={"_vnf_alias_providers": [], "_vnf_pipeline_shared": {}, "_VNF_SCREEN_CATEGORIES": {},
                   "_VNF_NAV_ACTIONS": frozenset(), "_VNF_QUICK_FILE_ACTIONS": frozenset(), "_VNF_FILE_SLOT_SCREENS": frozenset(), "_vnf_normalize_quotes": lambda x: x},
    )
    for selected in (False, True):
        actions, _ = ns["_vnf_build_action_list"]([], [{
            "label": "Mute All", "screen": "menu", "actions": ["Preference"],
            "is_selected": selected,
        }], [])
        interactions = ns["_vnf_build_interactions"](actions, set_global=False)
        assert actions[0]["is_selected"] is selected
        assert interactions[0]["is_selected"] is selected
        assert not interactions[0]["disabled"]
        menus, _ = ns["_vnf_build_action_list"]([], [{
            "label": "About", "screen": "menu", "actions": ["ShowMenu"],
            "is_selected": selected,
            "_action_obj": type("ShowMenu", (), {"get_selected": lambda self: selected})(),
        }], [])
        assert menus[0]["disabled"] is selected


def test_stock_menu_return_is_navigation_but_valued_return_stays_choice():
    ns = load_shim_functions("_vnf_categorize_action", namespace={
        "_VNF_SCREEN_CATEGORIES": {}, "_VNF_NAV_ACTIONS": frozenset(), "_VNF_QUICK_FILE_ACTIONS": frozenset(), "_VNF_FILE_SLOT_SCREENS": frozenset(),
    })
    action = {"source": "button", "screen": "menu", "actions": ["Return"],
              "action_strs": ["Return"]}
    assert ns["_vnf_categorize_action"](action) == "nav"
    assert ns["_vnf_categorize_action"](dict(action, action_strs=["Return value=yes"])) == "choice"
    assert ns["_vnf_categorize_action"](dict(action, screen="star_map_screen")) == "choice"


def test_focus_toggle_selection_is_sampled_and_changes_scrape_signature():
    scrape = function_node(parse_shim_python(), "_vnf_scrape_visible_screens")
    sample = next(node for node in ast.walk(scrape) if isinstance(node, ast.Assign)
                  and "_focus_selected" in assigned_names(node))
    signature = next(node for node in ast.walk(scrape) if isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "btn_sigs" for t in node.targets))
    code = compile(ast.fix_missing_locations(ast.Module(body=[sample, signature], type_ignores=[])),
                   "<focus-selection>", "exec")
    results = []
    for selected in (False, True):
        ns = load_shim_functions("_vnf_button_is_selected", "_vnf_selection_drawn", "_vnf_style_selection_differs", "_vnf_selection_values_differ", "_vnf_prefix_image_name", "_vnf_prefix_resolution", "_vnf_drawn_selected_prefix", "_vnf_atl_handler_maps", "_vnf_engine_role_state", "_vnf_selection_atl_maps", "_vnf_atl_draws_selection", "_vnf_surface_screen_buttons", namespace={
            "_w": types.SimpleNamespace(action=["Preference"], is_selected=lambda: selected)})
        ns["_surface_buttons"] = ns["_vnf_surface_screen_buttons"]({
            "actions": [{"source": "button", "label": "Mute All", "actions": ["Preference"],
                         "is_selected": selected}], "interactions": []})
        exec(code, ns)
        assert ns["_focus_selected"] is selected
        results.append(ns["btn_sigs"])
    assert results[0] != results[1]
    assert '"is_selected": _focus_selected' in SHIM.read_text(encoding="utf-8")


def test_wait_after_action_hint_flows_to_button_act_result():
    source = SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_build_action_list")
    function_node(parse_shim_python(), "_vnf_build_interactions")
    function_node(parse_shim_python(), "_vnf_execute_pending_command")

    assert '"_wait_after_action"' in source
    assert 'interaction["wait_after_action"] = bool(a["_wait_after_action"])' in source
    assert 'wait_after_action=_itr_matched.get("wait_after_action")' in source


def test_story_navigation_commands_are_distinct_from_overlay_back():
    source = SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()
    function_node(module, "_vnf_execute_pending_command")
    function_node(module, "_vnf_story_advance_block_reason")
    function_node(module, "_vnf_cmd_advance")
    function_node(module, "_vnf_cmd_rewind")
    function_node(module, "_vnf_cmd_replay")
    function_node(module, "_vnf_cmd_back")

    for alias, handler in (
        ("advance", "advance"), ("step", "advance"), ("next", "advance"),
        ("rewind", "rewind"), ("backward", "rewind"), ("story_back", "rewind"),
        ("replay", "replay"), ("forward", "replay"), ("story_forward", "replay"),
        ("back", "back"),
    ):
        assert (
            '_vnf_add_command_handler("{}", _vnf_cmd_{}, causal_boundary=True, capability="remote", builtin=True)'.format(
                alias, handler)
            in source
        )
    assert "_block_reason = _vnf_story_advance_block_reason()" in source
    assert 'u"A choice request is active; <use act()>."' in source
    assert 'u"An input request is active; <use input_text()>."' in source
    assert '_vnf_queue_native_command(cmd_name, cmd_args, Return(True), kind="advance")' in source
    rewind = function_node(parse_shim_python(), '_vnf_cmd_rewind')
    queued = [node for node in ast.walk(rewind) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Name) and node.func.id == '_vnf_queue_native_command']
    assert len(queued) == 1
    assert any(kw.arg == 'kind' and isinstance(kw.value, ast.Constant)
               and kw.value.value == 'rollback' for kw in queued[0].keywords)
    # The queued action: a plain rewind's unforced Rollback, or the rollback to a choice.
    assert isinstance(queued[0].args[2], ast.Name) and queued[0].args[2].id == 'action'
    constructors = [node for node in ast.walk(rewind) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == 'Rollback']
    assert len(constructors) == 1 and [(kw.arg, kw.value.value) for kw in constructors[0].keywords] == [('force', False)]
    assert '_vnf_queue_native_command(cmd_name, cmd_args, RollForward(), kind="rollforward")' in source


def test_manual_advance_refuses_during_pre_request_menu_window():
    ns = load_shim_functions(
        "_vnf_story_advance_block_reason",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True),
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(main_menu=False),
                exports=types.SimpleNamespace(get_screen=lambda _name: None),
            ),
            "_vnf_has_modal_overlay": lambda: False,
            "_vnf_request": types.SimpleNamespace(
                request_id=None, is_input=False),
            "_vnf_current_menu_context": [object()],
        },
    )

    install_fixture_menu_owner(ns)
    assert ns["_vnf_story_advance_block_reason"]() == dict(success=False, execution_applied=False,
        reason="choice_active", error="A choice/menu interaction is active; use act().")


def test_unavailable_roll_forward_is_not_exposed_as_an_action():
    renpy = types.SimpleNamespace(exports=types.SimpleNamespace(
        roll_forward_info=lambda: None))
    ns = load_shim_functions(
        "_vnf_action_transform_unavailable_roll_forward",
        namespace={"renpy": renpy},
    )
    actions = [
        {"label": "Forward", "actions": ["RollForward"]},
        {"label": "Preferences", "actions": ["ShowMenu"]},
    ]

    assert ns["_vnf_action_transform_unavailable_roll_forward"](
        actions, {}) == [actions[1]]

    renpy.exports.roll_forward_info = lambda: ("checkpoint",)
    assert ns["_vnf_action_transform_unavailable_roll_forward"](
        actions, {}) == actions


def test_auto_advance_on_uses_enable_helper_once():
    source = SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_cmd_auto_advance_on")

    assert (
        source.count(
            '_vnf_add_command_handler("auto_advance_on", '
            '_vnf_cmd_auto_advance_on, causal_boundary=True, capability="remote", builtin=True)')
        == 1
    )
    assert "_vnf_enable_auto_advance()" in source


def test_command_results_declare_gameplay_causal_boundaries():
    source = SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()
    function_node(module, "_vnf_add_command_handler")
    function_node(module, "_vnf_execute_pending_command")

    assert "_vnf_command_causal_boundaries = _VNF_NATIVE_DICT_TYPE()" in source
    assert '"causal_boundary"' in source
    assert "_vnf_command_causal_boundaries.get(" in source
    assert "cmd_name, False)" in source
    registrations = {
        n.args[0].value: {kw.arg: kw.value for kw in n.keywords}
        for n in ast.walk(module) if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name) and n.func.id == "_vnf_add_command_handler"
    }
    for command in (
        "auto_advance_on", "fast_forward_on", "inventory_modify",
        "stats_modify",
    ):
        assert registrations[command]["causal_boundary"].value is True
    for command in (
        "save", "screenshot", "inspect", "get_stats",
        "auto_advance_off", "fast_forward_off", "skip_toggle",
    ):
        assert "causal_boundary" not in registrations[command]
    function_node(module, "_vnf_cmd_skip_toggle")
    skip_source = source[
        source.index("    def _vnf_cmd_skip_toggle"):
        source.index("    def _vnf_cmd_auto_advance_on")
    ]
    assert 'kind="skip"' in skip_source


def test_command_failure_with_unprintable_exception_still_emits_result():
    class UnprintableError(Exception):
        def __str__(self):
            raise UnicodeEncodeError("ascii", "\u0110", 0, 1, "non-ascii")

    class RecordingClient:
        def __init__(self):
            self.events = []
            self.methods = []

        def push_event(self, event):
            self.methods.append("async")
            self.events.append(dict(event))

        def push_event_sync(self, event):
            self.methods.append("sync")
            self.events.append(dict(event))

        def has_pending_critical_events(self):
            return False

    def fail(_name, _args):
        raise UnprintableError()

    client = RecordingClient()
    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [{
            "name": "explode", "args": {}, "nonce": "nonce-1",
        }],
        "_vnf_command_handlers": {"explode": fail},
        "_vnf_command_result_cache": {},
        "_vnf_command_causal_boundaries": {},
        "_vnf_client": client,
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": lambda _nonce, _event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()

    admission, terminal = client.events
    assert admission == {
        "type": "command_result", "command": "explode", "nonce": "nonce-1",
        "success": True, "execution_pending": True, "status": "started",
        "retry_safe": False, "causal_boundary": False,
    }
    assert terminal == {
        "type": "command_result",
        "command": "explode",
        "success": False,
        "error": "unknown command failure",
        "nonce": "nonce-1",
        "execution_pending": False,
        "reason": "adapter_command_failed",
        "outcome_unconfirmed": True,
        "mutation_may_have_applied": True,
        "retry_safe": False,
        "causal_boundary": False,
    }
    assert client.methods == ["sync", "sync"]


def test_nonce_command_handler_async_result_is_promoted_to_sync_delivery():
    class RecordingClient:
        def __init__(self):
            self.events = []
            self.methods = []

        def push_event(self, event):
            self.methods.append("async")
            self.events.append(dict(event))

        def push_event_sync(self, event):
            self.methods.append("sync")
            self.events.append(dict(event))

        def has_pending_critical_events(self):
            return False

    client = RecordingClient()

    def succeed(name, _args):
        client.push_event({
            "type": "command_result",
            "command": name,
            "success": True,
        })

    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [{
            "name": "set", "args": {}, "nonce": "nonce-1",
        }],
        "_vnf_command_handlers": {"set": succeed},
        "_vnf_command_result_cache": {},
        "_vnf_command_causal_boundaries": {},
        "_vnf_client": client,
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": lambda _nonce, _event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()

    assert client.methods == ["sync"]
    assert client.events == [{
        "type": "command_result",
        "command": "set",
        "success": True,
        "causal_boundary": False,
        "nonce": "nonce-1",
    }]


class _OutboxDrained(BaseException):
    """Raised where the ordered worker would idle: its outbox is empty."""


def drain_outbox_synchronously(client):
    """Run the client's ordered worker on this thread until it would idle.

    The fixture never starts the worker thread, so delivery does not depend on
    thread scheduling (a 2 s wait for the background worker once timed out
    on a loaded machine). A retry wait with an empty outbox also stops the
    drain, leaving the retained item visible to the caller's assertions.
    """
    condition = client._outbox_condition
    wait = condition.wait

    def wait_unless_idle(timeout=None):
        if not client._outbox:
            raise _OutboxDrained()
        return wait(timeout)
    condition.wait = wait_unless_idle
    try:
        client._outbox_worker()
    except _OutboxDrained:
        pass
    finally:
        condition.wait = wait


@pytest.mark.parametrize("first_receipt", ["pending", "delivered"])
def test_cached_command_replay_does_not_duplicate_bridge_receipt(first_receipt):
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    client_namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
    }
    exec_shim_nodes([client_node], client_namespace)
    # Delivery is driven below on this thread; no worker thread runs.
    client_namespace["_vnf_thread"] = lambda *a, **kw: types.SimpleNamespace(
        daemon=True, start=lambda: None)
    client = client_namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    state = GameState()

    def publish(_path, event, _timeout=2.0):
        sequence = state.push_event(dict(event))
        return {"ok": True, "event_counter": sequence}

    client._post = publish
    handler_calls = []

    def succeed(name, _args):
        handler_calls.append(name)
        client.push_event({
            "type": "command_result",
            "command": name,
            "success": True,
        })

    cache = {}

    def remember(nonce, event):
        cache[nonce] = dict(event)

    command = {"name": "set", "args": {}, "nonce": "nonce-1"}
    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [dict(command)],
        "_vnf_command_handlers": {"set": succeed},
        "_vnf_command_result_cache": cache,
        "_vnf_command_causal_boundaries": {},
        "_vnf_client": client,
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": remember,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()
    if first_receipt == "delivered":
        drain_outbox_synchronously(client)
        assert not client._critical_event_items and len(state.transcript) == 1
    ns["_vnf_pending_command_box"][0] = dict(command)
    # Pending: the retained receipt is a barrier and the command waits.
    # Delivered: the cached receipt replays instead of re-running the handler.
    ns["_vnf_execute_pending_command"]()
    assert (ns["_vnf_pending_command_box"][0] is not None) is (first_receipt == "pending")

    drain_outbox_synchronously(client)
    assert not client._critical_event_items
    assert handler_calls == ["set"]
    assert len(state.transcript) == 1
    assert state.transcript[0]["type"] == "command_result"
    assert state.transcript[0]["nonce"] == "nonce-1"


def test_full_restart_diag_does_not_filter_native_arguments():
    fn = function_node(parse_shim_python(), "_vnf_diag_full_restart")
    assert fn.args.vararg.arg == "args" and fn.args.kwarg.arg == "kwargs"
    calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name)
             and node.func.id == "_vnf_orig_full_restart"]
    assert len(calls) == 1
    assert isinstance(calls[0].args[0], ast.Starred)
    assert calls[0].keywords[0].arg is None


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
