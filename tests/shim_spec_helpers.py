"""Shared pure-shim fixture builders for canonical shim specification suites.

This tracked helper module isolates canonical shim specifications from active
or development-only ``test_*.py`` modules so retiring older test files cannot
break public ``git archive`` exports.
"""
from __future__ import annotations

import ast
import copy
import json
import os
from pathlib import Path
import shutil
import sys
import textwrap
import threading
import time
import traceback
from types import MethodType, ModuleType, SimpleNamespace as NS
import types
from typing import Any
import uuid
import zipfile

import pytest

from engine_inventory import sdk_fact
from engine_visible_text import engine as visible_text_engine
from native_input_submission_helpers import FIXTURES as INPUT_FIXTURES, SDK as INPUT_SDK, execute_sdk
from native_screen_context import install_native_screen_context
from sdk_action_bindings import install as install_sdk_actions
from shim_loader import (
    SHIM,
    _builtin_table,
    exec_shim_nodes,
    function_node,
    install_fixture_menu_owner,
    iter_python_blocks,
    load_shim_functions,
    parse_shim_python,
    shim_nodes,
)
from vnflight.bridge import GameState
from vnflight.format import build_state_data, format_state_text

FIXTURES_DIR = Path(__file__).parent / "fixtures"
WAIT_SDK = json.loads((INPUT_FIXTURES / "engine_input_wait_ownership.json").read_text(encoding="utf-8"))
LOAD_FAILURE_FACTS = json.loads((FIXTURES_DIR / "load_failure_settlement_sdk.json").read_text(encoding="utf-8"))
HOVER_RECORDS = json.loads((FIXTURES_DIR / "engine_target_hover.json").read_text(encoding="utf-8"))
TIMER_RECORDS = json.loads((FIXTURES_DIR / "engine_native_action_timer.json").read_text(encoding="utf-8"))
FOCUS_CAPTURE_RECORDS = json.loads((FIXTURES_DIR / "engine_capture_focus.json").read_text(encoding="utf-8"))
EXTERNAL_ACTION_RECORDS = json.loads((FIXTURES_DIR / "engine_external_actions.json").read_text(encoding="utf-8"))
AUTHOR_ENGINES = json.loads((FIXTURES_DIR / "engine_author_text.json").read_text(encoding="utf-8"))
TIMED_ENGINES = ("6.99.4", "7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2")


class Container:
    def __init__(self, *children):
        self.children = list(children)
        self.child = children[-1] if children else None


class Text:
    def __init__(self, text):
        self.text = [text]


class Button(Container):
    def __init__(self, label, action=None, sensitive=True):
        super().__init__(Text(label))
        self.action, self.sensitive = action, sensitive
        self.style = NS(child=None, alt=None, activate_sound=None)

    def is_sensitive(self):
        return self.sensitive


class ShowIf(Container):
    def __init__(self, condition, *children):
        super().__init__(*children)
        self.condition, self.show_child = condition, True


class Return:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value

    def __eq__(self, other):
        return type(self) is type(other) and self.__dict__ == other.__dict__


class ChoiceReturn(Return):
    def get_sensitive(self):
        return True


class NativeScreen(Container):
    """Native ScreenDisplayable-shaped root retaining widget paths."""

    def __init__(self, *children, modal=False, transient=False):
        super().__init__(*children)
        self.layer, self.tag = "screens", None
        self.modal, self.transient, self.phase = modal, transient, 1
        self.screen, self.scope = NS(sensitive=True), {}
        self.copied_from = None


def shim():
    return load_shim_functions(
        "_vnf_walk_screen",
        "_vnf_button_subtree",
        "_vnf_button_label",
        "_vnf_collect_button_actions",
        "_vnf_menu_rendered_buttons",
        "_vnf_actable_scraped_choice_labels",
        "_vnf_action_transform_dedup_choice_button",
        "_vnf_normalize_focus_label",
        namespace=dict(
            vnf_player=NS(debug=False),
            _vnf_substitute=lambda value: value,
            _vnf_action_label_hint=lambda action: "",
            renpy=NS(
                store=NS(Return=Return),
                ui=NS(ChoiceReturn=ChoiceReturn),
                text=NS(extras=NS(filter_text_tags=lambda text, **_kw: text)),
                exports=NS(
                    is_sensitive=lambda action: True,
                    get_screen=lambda name: None,
                    play=lambda sound: None,
                    in_fixed_rollback=lambda: False,
                ),
            ),
        ),
    )


def plain_text_shim(version, *names):
    return load_shim_functions("_vnf_plain_text", *names, namespace=dict(renpy=visible_text_engine(version)))


def scrape(ns, tree):
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    ns["_vnf_walk_screen"](tree, data)
    return data


def native_screen_roots(ns, pairs):
    """Install ordered scene_lists discovery on ScreenDisplayable roots."""
    ns["_vnf_screen_input_snapshot"].__globals__["_vnf_is_renpy6"] = False
    renpy = ns["renpy"]
    if not hasattr(renpy, "config"):
        renpy.config = NS()
    renpy.config.layers, renpy.config.top_layers = ["screens"], []
    renpy.python = NS(py_eval=lambda expression, **_kwargs: expression)
    if not hasattr(renpy, "display"):
        renpy.display = NS()
    renpy.display.screen = NS(ScreenDisplayable=NativeScreen, OLD=4, HIDE=3)
    install_native_screen_context(ns)

    def scene_lists():
        entries = []
        for tag, root in pairs():
            assert isinstance(root, NativeScreen)
            root.tag = tag
            entries.append(NS(tag=tag, displayable=root, zorder=0))
        return NS(layers={"screens": entries})

    renpy.exports.scene_lists = scene_lists


class EngineSignal(BaseException):
    pass


def handover_pipeline():
    env = dict(now=10.0, modal=False, unknown=False, guard=False)
    events, ends, cancelled, highlights, walks = [], [], [], [], []
    screens = {}
    bridge = GameState()
    bridge.push_event(dict(type="context", context="in_game"))
    context = NS(current=("owned.rpy", 20))
    contexts = [context]
    ns = shim()
    player = NS(
        enabled=True,
        auto_skip_single_choice=True,
        auto_skip_predicate=None,
        allow_user_override=True,
        action_timeout=120.0,
        pacing="off",
        reading_cps=40,
        post_action_delay=2,
        bridge_url="http://127.0.0.1:9",
        shim_token="owned",
        choice_highlight_delay=0,
        auto_skip_event_filter=None,
        auto_skip_callback=None,
        scrape_visible_list=None,
        scrape_screens_delay=0,
        debug=False,
        pre_menu_callback=None,
        filter_hidden_choices=False,
        pre_resolve_enabled=False,
    )
    ns["vnf_player"] = player
    ns["renpy"].game = NS(context=lambda: contexts[-1], contexts=contexts)
    ns["renpy"].config = NS(
        narrator_menu=False,
        screen_width=800,
        screen_height=600,
        layers=["screens"],
        top_layers=[],
    )
    ns["renpy"].store = NS(_last_say_what="Owned narration.")
    ns["renpy"].display = NS(
        focus=NS(old_max_default=0),
        screen=NS(
            ScreenDisplayable=Container,
            OLD=4,
            HIDE=3,
            get_screen_variant=lambda name: NS(tag=name, layer="screens"),
        ),
    )
    install_native_screen_context(ns)
    ns["renpy"].context = lambda: contexts[-1]
    ns["renpy"].run = lambda action: action()
    ns["renpy"].exports.end_interaction = ends.append
    ns["renpy"].exports.get_screen = lambda tag, layer=None: screens.get(tag)

    def discovery():
        if env["unknown"]:
            raise RuntimeError("owned unavailable discovery")
        shown = list(screens.items())
        if env["modal"]:
            blocker = Container()
            blocker.modal = True
            shown.append(("owned_modal", blocker))
        entries = []
        for tag, scr in shown:
            scr.tag, scr.layer = tag, "screens"
            if not hasattr(scr, "screen"):
                scr.screen = NS()
            if not hasattr(scr, "modal"):
                scr.modal = False
            entries.append(NS(tag=tag, displayable=scr, zorder=0))
        return NS(layers={"screens": entries})

    ns["renpy"].exports.scene_lists = discovery

    def push(event, return_item=False):
        event = dict(event, _source_id="owned-source", _source_seq=len(events) + 1)
        events.append(event)
        bridge.push_event(event)
        return event if return_item else None

    def request(kind, **kwargs):
        rid = "request-%d" % (sum(e["type"] == "choice_request" for e in events) + 1)
        event = dict(type=kind, id=rid, **kwargs)
        events.append(event)
        bridge.set_pending_request(event)
        return rid

    ns.update(
        _vnf_client=NS(
            slot_id="owned",
            _cfg=player,
            push_event=push,
            push_event_sync=push,
            push_request=request,
            cancel_request_retry=cancelled.append,
            _get=lambda path: {"pending": bridge.pending_request},
        ),
        last_say_text="Owned narration.",
        _vnf_time_monotonic=lambda: env["now"],
        _vnf_elapsed_time=lambda: env["now"],
        _vnf_time=NS(time=lambda: env["now"], sleep=lambda seconds: None),
        _vnf_move_mouse=lambda *a: None,
        _vnf_highlight_choice=lambda *a, **kw: highlights.append(a),
        _vnf_unblock_mouse=lambda: None,
        _vnf_block_mouse=lambda: None,
        _vnf_flush_pending_menu_caption=lambda: None,
        _vnf_scrape_visible_screens=lambda: None,
        _vnf_attach_pending_menu_caption=lambda choices: None,
        _vnf_commit_pending_menu_caption=lambda: None,
        _vnf_menu_augmenters=[],
        _vnf_menu_hooks=[],
        _vnf_raw_menu_items=[None],
        _vnf_action_transforms=[],
        _vnf_screen_transforms=[],
        _vnf_alias_providers=[],
        _vnf_button_categories={},
        _vnf_modal_overlay_screens=set(),
        _vnf_mod_command_names=lambda: [],
        _vnf_publish_inventory_stats=lambda *a: None,
        _vnf_get_inventory_stats=lambda: ([], {}),
        _VNF_VISIBLE_SCRAPE_SKIP={"choice"},
        _VNF_SCREEN_CATEGORIES={},
        _VNF_NAV_ACTIONS=set(),
        _VNF_QUICK_FILE_ACTIONS=set(),
        _VNF_FILE_SLOT_SCREENS=set(),
        _vnf_normalize_quotes=lambda text: text,
        _vnf_is_renpy6=True,
        _VNF_STANDARD_CHOICE_KEYS=frozenset({"label", "disabled", "caption", "index"}),
        _vnf_tb_module=traceback,
        _VNF_CONTROL_EXCEPTIONS=(EngineSignal,),
    )
    ns = load_shim_functions(
        "_vnf_make_menu_wrapper",
        "_vnf_push_game_state",
        "_vnf_current_autoskip_text",
        "_vnf_is_autoskip_loop",
        "_vnf_auto_skip_predicate_allows",
        "_vnf_get_showing_screens",
        "_vnf_has_modal_overlay",
        "_vnf_apply_screen_transforms",
        "_vnf_periodic_auto_resolve",
        "_vnf_choice_return_value",
        "_vnf_restore_raw_menu_captions",
        "_vnf_build_action_list",
        "_vnf_build_interactions",
        "_vnf_categorize_action",
        "_vnf_fact_moves_story", "_vnf_action_is_playback_control", "_vnf_story_reads_on", "_vnf_button_is_playback_control",
        "_vnf_apply_action_transforms",
        "_vnf_action_transform_modal_filter",
        "_vnf_action_transform_dedup_choice_button",
        "_vnf_action_transform_unavailable_roll_forward",
        "_vnf_visible_modal_overlay_tags",
        "_vnf_set_active_choice_request",
        "_vnf_clear_active_request",
        "_vnf_report_menu_outcome_for_pending_choice",
        "_vnf_cmd_resync",
        "_vnf_finish_observation",
        namespace=ns,
    )

    def bind_poll_scheduler():
        ns["_vnf_arm_request_poll"].__globals__["_vnf_start_poll_worker"] = (
            lambda kind: {"wake": threading.Event()}
        )

    bind_poll_scheduler()
    exec(
        compile(
            ast.Module(body=shim_nodes(classes=("_VNFRequestState",)), type_ignores=[]),
            "<real request state>",
            "exec",
        ),
        ns,
    )
    ns["_vnf_request"] = ns["_VNFRequestState"]()
    ns["_vnf_preresolve"] = NS(steps=[], final_target=None, final_value_map=None, reset=lambda: None)
    ns["_vnf_runtime"].rewind_hold = None
    ns["_vnf_runtime"]._vnf_old_max_default = None

    def transform(rows):
        walks.append(env["now"])
        if env["guard"]:
            ns["_vnf_autoskip"].pause_reasons.append("owned transform: manual is allowed")
        return rows

    ns["_vnf_screen_transforms"][:] = [(50, transform)]
    ns["_vnf_action_transforms"][:] = [
        (10, ns["_vnf_action_transform_modal_filter"]),
        (20, ns["_vnf_action_transform_dedup_choice_button"]),
        (25, ns["_vnf_action_transform_unavailable_roll_forward"]),
    ]
    action = ChoiceReturn(0)
    action.label, action.location = "Continue", context.current

    def render(extra=None):
        if "nvl" not in screens:
            screens["nvl"] = Container(Button("Continue", action))
        screens["nvl"].modal = False
        if extra:
            screens["extra"] = Container(Button("Other", extra))
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        for tag, screen in screens.items():
            one = dict(texts=[], choices=[], value_map={}, buttons=[])
            ns["_vnf_walk_screen"](screen, one)
            for row in one["buttons"]:
                row["screen"] = tag
            data["buttons"].extend(one["buttons"])
        ns["_vnf_push_game_state"](
            data,
            [],
            ["owned_modal"] if env["modal"] else [],
            inventory_stats=([], {}, env["now"]),
        )
        return build_state_data(bridge.get_state())

    def run(native, raw=False):
        bind_poll_scheduler()
        return ns["_vnf_make_menu_wrapper"](native)([("Continue", 0 if raw else action)])

    return NS(
        ns=ns,
        env=env,
        events=events,
        ends=ends,
        screens=screens,
        contexts=contexts,
        render=render,
        run=run,
        action=action,
        bridge=bridge,
        walks=walks,
        highlights=highlights,
    )


class MouseEvents:
    def __init__(self, initial):
        self.blocked = dict(enumerate(initial))
        self.fail = False

    def get_blocked(self, event):
        if self.fail:
            raise RuntimeError("pygame unavailable")
        return self.blocked[event]

    def set_blocked(self, event):
        if self.fail:
            raise RuntimeError("pygame unavailable")
        self.blocked[event] = True

    def set_allowed(self, event):
        if self.fail:
            raise RuntimeError("pygame unavailable")
        self.blocked[event] = False


def mouse_pipeline(monkeypatch, initial=(False, False, False)):
    events = MouseEvents(initial)
    monkeypatch.setitem(
        sys.modules,
        "pygame_sdl2",
        NS(event=events, MOUSEMOTION=0, MOUSEBUTTONDOWN=1, MOUSEBUTTONUP=2),
    )
    player = NS(
        enabled=True,
        auto_skip_single_choice=True,
        lock_input_during_observation=True,
        choice_highlight_delay=3.0,
        scrape_visible_list=None,
        scrape_screens_delay=0.0,
    )
    contexts = [object()]
    ns = load_shim_functions(
        "_vnf_periodic_auto_resolve",
        "_vnf_apply_visual_highlight",
        "_vnf_observe_legacy_menu",
        "_vnf_choice_return_value",
        "_vnf_block_mouse",
        "_vnf_unblock_mouse",
        namespace={
            "vnf_player": player,
            "_vnf_time_monotonic": lambda: 8.0,
            "_vnf_request": NS(),
            "_vnf_move_mouse": lambda *a: None,
            "_vnf_time": NS(time=lambda: 0),
            "renpy": NS(
                game=NS(contexts=contexts, context=lambda: contexts[-1]),
                text=NS(extras=NS(filter_text_tags=lambda text, **_kw: text)),
                display=NS(focus=NS(change_focus=lambda *a, **_kw: None)),
                config=NS(screen_width=800, screen_height=600),
                exports=NS(end_interaction=lambda value: None),
            ),
        },
    )
    ns["_vnf_hidden_menu_indices"] = lambda menu: []
    ns["_vnf_runtime"].active_menu_serial = 1
    ns["_vnf_highlight_choice"] = (
        lambda index, **kw: ns["_vnf_apply_visual_highlight"](
            NS(widget=object(), x=0, y=0, w=10, h=10), "Continue", **kw
        )
    )
    return ns, events, contexts


def arm(ns):
    state = ns["_vnf_autoskip"]
    state.resolve_owner = ns["_vnf_runtime"].active_menu_serial
    state.resolve_depth = len(ns["renpy"].game.contexts)
    state.resolve_context = ns["renpy"].game.context()
    state.resolve_timeline = ns["_vnf_runtime"].timeline_serial
    state.resolve_value = "continue"
    state.resolve_choices = [{"label": "Continue", "index": 1}]
    state.resolve_after = 10.0
    items = (("Continue", "continue"),)
    location = ("owned-autoskip.rpy", 100)
    state.resolve_native_input = (
        state.resolve_owner,
        state.resolve_timeline,
        state.resolve_context,
        state.resolve_depth,
        (),
        None,
    )
    state.resolve_menu = dict(
        native_input=state.resolve_native_input,
        value_map={1: "continue"},
        choices=state.resolve_choices,
        frame=dict(
            items=items,
            location=location,
            legacy_rendered=False,
            sdk_renderer=True,
            resolved_by=None,
            index=None,
        ),
    )
    ns["_vnf_observe_legacy_menu"](items, location=location)
    assert state.resolve_menu["frame"]["legacy_rendered"]


class ScreenDisplayable(Container):
    def __init__(self, tag, layer, modal, label, action):
        super().__init__(Button(label, action))
        self.tag, self.layer, self.modal = tag, layer, modal
        self.screen, self.scope = NS(sensitive=True), {}
        self.copied_from = None
        self.phase, self.transient = 1, False


class _ScreenFunction:
    def __init__(self, label, calls):
        self.label, self.calls = label, calls

    def __call__(self):
        self.calls.append(self.label)


def modal_engine():
    p = handover_pipeline()
    ns = p.ns
    layers = {"screens": [], "overlay": [], "top": []}
    ns["renpy"].config.layers = ["screens", "overlay"]
    ns["renpy"].config.top_layers = ["top"]
    ns["renpy"].display.screen = NS(
        ScreenDisplayable=ScreenDisplayable,
        OLD=4,
        HIDE=3,
        get_screen_variant=lambda name: NS(tag=name, layer="screens"),
    )
    install_native_screen_context(ns)
    ns["renpy"].display.focus.focus_list = []
    ns["renpy"].python = NS(py_eval=lambda expression, **_kw: expression)
    ns["renpy"].exports.scene_lists = lambda: NS(layers=layers)

    def get_screen(tag, layer="screens"):
        layer = layer or "screens"
        return next((r.displayable for r in layers[layer] if r.tag == tag), None)

    ns["renpy"].exports.get_screen = get_screen
    ns["renpy"].exports.has_screen = lambda name: name == "choice"
    ns["renpy"].exports.current_interact_type = lambda: "misc"
    ns["renpy"].restart_interaction = lambda: None
    ns["renpy"].context = lambda: p.contexts[-1]
    ns["renpy"].game.JumpOutException = type("JumpOutException", (Exception,), {})
    ns["renpy"].run = lambda action: action()
    ns["_vnf_is_renpy6"] = False
    ns["vnf_player"].observation_delay_clicks = False
    ns["_vnf_move_mouse"] = lambda *args: None
    ns["_vnf_visual_observe_screens"] = lambda per_screen: None
    exec_shim_nodes(
        shim_nodes(
            "_vnf_resolve_act_interaction",
            "_vnf_cmd_act",
            "_vnf_act_decision_is_current",
            "_vnf_execute_native_action_once",
            "_vnf_begin_native_menu_entry",
            "_vnf_observe_native_menu_entry",
        ),
        ns,
    )
    ns["_vnf_start_poll_worker"] = lambda _kind: {"wake": threading.Event()}
    ns["_vnf_poll_worker"] = lambda *args: None
    ns["_vnf_raw_poll_get"] = lambda *_a, **_kw: None
    calls = []

    def add(tag, layer="screens", modal=False, label=None, zorder=0):
        screen = ScreenDisplayable(
            tag, layer, modal, label or tag, _ScreenFunction(label or tag, calls)
        )
        layers[layer].append(NS(tag=tag, displayable=screen, zorder=zorder))
        return screen

    def publish(rename=None):
        per, buttons, modals = [], [], []
        for tag, root in ns["_vnf_get_showing_screens"]():
            data = dict(_tag=tag, texts=[], choices=[], value_map={}, buttons=[], modal=root.modal)
            ns["_vnf_walk_screen"](root, data)
            for row in data["buttons"]:
                row["screen"] = tag
                row["_native_locator"] = ns["_vnf_button_locator"](
                    row["_displayable"], tag, root, row.get("_path")
                )
                if rename:
                    row["screen"] = rename
            per.append(data)
            buttons.extend(data["buttons"])
            if root.modal:
                modals.append(tag)
        ns["_vnf_push_game_state"](
            dict(texts=[], choices=[], value_map={}, buttons=buttons),
            per,
            modals,
            inventory_stats=([], {}, p.env["now"]),
        )
        return format_state_text(build_state_data(p.bridge.get_state()), fmt="json")

    def act(iid):
        ns["_vnf_cmd_act"]("act", dict(id=iid, nonce="owned-act"))
        ns["_vnf_execute_native_action_once"]()

    return NS(p=p, ns=ns, layers=layers, add=add, publish=publish, act=act, calls=calls)


def modal_controls(output):
    return [(r["label"], r["id"]) for r in output["controls"]]


def install_scraper(e):
    """Install production scrape helpers on a modal_engine fixture."""
    ns = e.ns
    names = (
        "_vnf_scrape_visible_screens",
        "_vnf_panel_text_tags",
        "_vnf_scrape_emit_texts",
        "_vnf_scrape_text_pairs",
        "_vnf_modal_delta_texts",
        "_vnf_prompt_body_due_tags",
        "_vnf_emit_prompt_story",
        "_vnf_prompt_showing",
        "_vnf_prompt_drawn_action",
        "_vnf_prompt_context",
        "_vnf_forget_prompt_showings",
        "_vnf_current_interaction",
        "_vnf_screen_awaits_return",
        "_vnf_overlay_instance_generation",
    )
    tree = parse_shim_python()
    exec(
        compile(
            ast.Module(body=[function_node(tree, name) for name in names], type_ignores=[]),
            "<actual scraper>",
            "exec",
        ),
        ns,
    )
    ns.update(
        _vnf_focus_snapshot_is_current=lambda: True,
        _vnf_begin_restore_capture=lambda: False,
        _vnf_begin_back_capture=lambda: False,
        _vnf_record_restore_screen=lambda *a: None,
        _vnf_refresh_screen_inputs=lambda s, **_kwargs: False,
        _vnf_is_generic_game_menu_showing=lambda: False,
        _vnf_menu_screens=set(),
        _vnf_exception=NS(
            consume_detected=lambda seen: False, screen_closed=False, error_notified=False
        ),
        _vnf_error_screen_visible=[False],
        _vnf_screen_section_depths={},
        _vnf_overlay_screens=set(),
        _vnf_passive_overlay_screens=set(),
        _vnf_overlay_instance_state={},
        _vnf_retained_overlay_screens=set(),
        _vnf_screen_display_names={},
        _vnf_filled_input_screen=[None],
        _vnf_screen_input_widget=[None],
        _vnf_capture_inventory_stats=lambda: ([], {}),
        _vnf_last_scrape_text_pairs=[],
        _vnf_prompt_bodies_shown=[],
        _vnf_request_screenshot=lambda *a: None,
    )
    ns["vnf_player"].__dict__.update(
        adaptive_scrape=False,
        auto_advance=False,
        auto_advance_delay=0.3,
        scrape_screens=True,
        screenshot_enabled=False,
        screenshot_on="both",
    )
    ns["renpy"].store.main_menu = False
    runtime = ns["_vnf_runtime"]
    runtime._vnf_last_shim_action_time = None
    runtime._vnf_last_scrape_time = None
    runtime._vnf_last_visible_scrape_hash = None
    runtime._vnf_consecutive_unchanged_scrapes = 0
    runtime._vnf_last_scraped_screens = frozenset()
    runtime._vnf_synthetic_input_req = None
    runtime._vnf_orphan_skip_next = False
    runtime._vnf_overlay_active_instance_tags = frozenset()
    runtime._vnf_overlay_instance_serial = 0
    return lambda: ns["_vnf_scrape_visible_screens"](force=True)


def menu_engine(labels=("North", "Locked (disabled)", "South", "West")):
    e = modal_engine()
    e.scrape = install_scraper(e)
    exec_shim_nodes(shim_nodes("_vnf_disabled_choice_is_rendered", "_vnf_unwrap_choice_value"), e.ns)
    e.ns["_vnf_start_poll_worker"] = lambda _kind: {"wake": threading.Event()}
    e.ns["_vnf_poll_worker"] = lambda *args: None
    e.ns["_vnf_raw_poll_get"] = lambda *_a, **_kw: None
    e.ns["vnf_player"].auto_skip_single_choice = False
    actions = [ChoiceReturn(value) for value in (11, 22, 33, 44)[: len(labels)]]
    for action, label in zip(actions, labels):
        action.label, action.location = label, e.p.contexts[-1].current
        if label.startswith("Locked"):
            action.get_sensitive = lambda: False
    e.ns["renpy"].exports.is_sensitive = lambda action: getattr(action, "get_sensitive", lambda: True)()
    e.items = list(zip(labels, actions))

    def begin(index):
        e.ns["_vnf_request"].obs_target = index
        return 0

    e.ns["_vnf_begin_observation"] = begin
    return e


def draw(e, order=None):
    root = e.add("owned_choice", modal=True)
    items = e.items if order is None else [e.items[i] for i in order]
    root.children = [Button(label, action, sensitive=action.get_sensitive()) for label, action in items]
    root.child = root.children[-1]
    return root


def click_trace_pipeline():
    events, calls, cache = [], [], {}
    context = [object()]
    menu = [False]
    screens = {}

    class ShowMenu:
        screen = "preferences"

    def run(action):
        calls.append(action)
        return action()

    ns = load_shim_functions(
        "_vnf_execute_native_action_once",
        "_vnf_queue_native_command",
        "_vnf_collect_button_actions",
        "_vnf_finish_native_command",
        "_vnf_cmd_advance",
        "_vnf_cmd_rewind",
        "_vnf_cmd_replay",
        "_vnf_start_callback",
        namespace={
            "vnf_player": NS(enabled=True, auto_advance=False),
            "_vnf_time": NS(time=lambda: 1),
            "_vnf_shim_resolved_flag": [False],
            "_vnf_client": NS(push_event=events.append, push_event_sync=events.append),
            "_vnf_remember_command_result": lambda nonce, event: cache.update({nonce: event}),
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_vnf_button_label": lambda *_args, **_kwargs: "Control",
            "_vnf_get_showing_screens": lambda: [("menu", object())] if menu[0] else [],
            "_vnf_story_advance_block_reason": lambda: None,
            "_vnf_is_load_success_exception": lambda exc: False,
            "_vnf_commit_pending_menu_caption": lambda: None,
            "_vnf_reset_nvl_capture_state": lambda: None,
            "_vnf_reset_overlay_instance_generations": lambda: None,
            "_vnf_nvl_prepublished_callbacks": [],
            "_vnf_label_history": [],
            "Return": lambda value: lambda: value,
            "Rollback": lambda force=False: lambda: None,
            "RollForward": lambda: lambda: None,
            "renpy": NS(
                run=run,
                end_interaction=lambda value: None,
                context=lambda: NS(_menu=menu[0]),
                game=NS(
                    context=lambda: context[0],
                    JumpOutException=type("JumpOutException", (Exception,), {}),
                ),
                store=NS(main_menu=False, ShowMenu=ShowMenu),
                config=NS(name="fixture", version="1", rollback_enabled=True),
                exports=NS(
                    get_screen=screens.get,
                    can_rollback=lambda: True,
                    play=lambda sound: None,
                    is_sensitive=lambda action: True,
                    roll_forward_info=lambda: True,
                ),
            ),
        },
    )
    native_screen_roots(ns, lambda: list(screens.items()))
    return ns, events, calls, cache, context, menu, screens


def rewind_pipeline():
    ns, events, calls, cache, contexts, *_ = click_trace_pipeline()
    ctx = NS(rollback=True)
    contexts[0] = ctx
    ns["renpy"].game.contexts[:] = [ctx]
    ns["renpy"].exports.current_interact_type = lambda: "say"
    ns["_vnf_runtime"].say_owner = dict(context=ctx, interactive=True, shown=True, shown_serial=1)
    ns["renpy"].config.rollback_enabled = True
    ns["renpy"].store._rollback = True
    ns["renpy"].exports.can_rollback = lambda: True

    def rollback(force):
        assert force is False

        def execute():
            raise type("RollbackException", (BaseException,), {})()

        return execute

    ns["Rollback"] = rollback
    ns["RollForward"] = lambda: lambda: False
    return ns, events, calls, cache, ctx


def wait_model(version):
    ns, receipts, calls, _, contexts, _, _ = click_trace_pipeline()
    exec_shim_nodes(
        shim_nodes(
            "_vnf_current_pause",
            "_vnf_pause_wrapper",
            "_vnf_wrap_display_say",
            "_vnf_presented_say",
            "_vnf_story_advance_block_reason",
            "_vnf_wrap_dismiss_interact",
        ),
        ns,
    )
    context = contexts[0] = NS(current="owned-pause", label_name="story")
    runtime, renpy = ns["_vnf_runtime"], ns["renpy"]

    def record(event):
        if event.get("type") == "command_result":
            receipts.append(event)

    ns["_vnf_client"].push_event = ns["_vnf_client"].push_event_sync = record
    runtime.pause_scopes, runtime.say_owner, runtime.say_serial = [], None, 0
    runtime.native_dismiss_scope, runtime.native_dismiss_binding = None, None
    renpy.store._dismiss_pause = True
    renpy.config.skipping, renpy.config.nw_voice = None, False
    kind, clock = ["pause"], [0.0]
    renpy.exports.current_interact_type = lambda: kind[0]
    renpy.game.interface = NS(
        trans_pause=False, timeout=lambda *args: None, frame_time=0.0, restart_interaction=False
    )
    renpy.display = NS(
        core=NS(TIMEEVENT=10), behavior=NS(run=lambda action, *a, **k: action(*a, **k))
    )
    player = ns["vnf_player"]
    player.fast_forward, player.allow_user_override, player.pause_timeout = False, True, None
    ns["_vnf_flow_command_refusal"] = lambda *args: None
    ns["_vnf_interaction_owner"] = lambda: dict.fromkeys(
        (
            "error_screen",
            "main_menu",
            "game_menu",
            "menu_screen",
            "modal",
            "request",
            "menu",
            "held",
            "choice_screen",
            "input_screen",
            "called_screen",
            "overlay",
        ),
        False,
    )
    ns["_vnf_observe_rollback_resume"] = lambda: None
    sdk = dict(
        renpy=renpy,
        Any=Any,
        Action=type("Action", (), {}),
        DictEquality=type("DictEquality", (), {}),
        get_time=lambda: clock[0],
        run=renpy.display.behavior.run,
    )
    execute_sdk(WAIT_SDK[version]["EndInteraction"], sdk)
    renpy.display.core.EndInteraction = ns["_vnf_EndInteraction"] = sdk["EndInteraction"]
    ns["_VNF_CONTROL_EXCEPTIONS"] = (sdk["EndInteraction"],)
    execute_sdk(INPUT_SDK[version]["engine"]["end_interaction"], sdk)
    renpy.end_interaction = sdk["end_interaction"]
    execute_sdk(WAIT_SDK[version]["Return"], sdk)
    ns["Return"] = sdk["Return"]
    execute_sdk(WAIT_SDK[version]["drawn_since"], sdk)
    renpy.game.interface.drawn_since = sdk["drawn_since"].__get__(renpy.game.interface)
    execute_sdk(WAIT_SDK[version]["timer_event"], sdk)
    timer_event = sdk["event"]
    execute_sdk(WAIT_SDK[version]["pause_event"], sdk)
    pause_event = sdk["event"]
    event = NS(type=10, modal=False)

    def timer():
        return NS(
            modal=False,
            state=NS(started=False, next_event=None),
            delay=0.01,
            repeat=False,
            function=ns["_vnf_execute_native_action_once"],
            args=(),
            kwargs={},
        )

    def interact(body, interaction_kind="pause"):
        before = kind[0]
        kind[0] = interaction_kind

        def native(interface, **_kwargs):
            try:
                return body()
            except sdk["EndInteraction"] as exc:
                return exc.value

        try:
            return ns["_vnf_wrap_dismiss_interact"](native)(renpy.game.interface)
        finally:
            kind[0] = before

    def expire(delay):
        assert ns["_vnf_cmd_advance"]("advance", dict(nonce="owned-wait")) is None
        queued = timer()
        assert timer_event(queued, event, 0, 0, delay - 0.001) is None
        clock[0], renpy.game.interface.frame_time = delay + 0.002, delay
        assert timer_event(queued, event, 0, 0, clock[0]) is None
        pause = NS(delay=delay, result=False, modal=False, self_voicing=False, voice=False)
        return pause_event(pause, event, 0, 0, clock[0])

    def execute_timer():
        queued = timer()
        assert timer_event(queued, event, 0, 0, 0) is None
        return timer_event(queued, event, 0, 0, 0.01)

    return NS(
        ns=ns,
        receipts=receipts,
        calls=calls,
        contexts=contexts,
        context=context,
        runtime=runtime,
        renpy=renpy,
        kind=kind,
        interact=interact,
        expire=expire,
        execute_timer=execute_timer,
    )


def _executor(run, name, events):
    class JumpOut(Exception):
        pass

    class EndInteraction(Exception):
        pass

    action = object()
    context = NS(rollback=True)
    ns = load_shim_functions(
        "_vnf_execute_native_action_once",
        "_vnf_finish_native_command",
        "_vnf_story_advance_block_reason",
        "_vnf_queue_native_command",
        namespace=dict(
            vnf_player=NS(enabled=True),
            _vnf_time=time,
            _vnf_has_modal_overlay=lambda: False,
            _vnf_request=NS(request_id=None),
            _vnf_current_menu_context=[None],
            _vnf_autoskip=NS(pause_reasons=[]),
            _vnf_runtime=NS(
                _vnf_native_action_queue=None,
                _vnf_active_call_screen_name=None,
                native_command_pending=None,
                _vnf_back_pending=None,
                _vnf_pending_click_action=None,
                _vnf_native_menu_entries=[],
                _vnf_pending_click=None,
                say_owner=dict(context=context, interactive=True, shown=True, shown_serial=1),
                _vnf_last_shim_action_time=None,
            ),
            _vnf_shim_resolved_flag=[False],
            _vnf_EndInteraction=EndInteraction,
            _VNF_CONTROL_EXCEPTIONS=(JumpOut,),
            _VNF_LOAD_SUCCESS_EXCEPTIONS=(JumpOut,),
            _vnf_is_load_success_exception=lambda e: False,
            _vnf_client=NS(push_event_sync=events.append, push_event=events.append),
            _vnf_remember_command_result=lambda *a: None,
            _register_periodic=lambda *a: None,
            renpy=NS(
                game=NS(JumpOutException=JumpOut, context=lambda: context),
                config=NS(rollback_enabled=True, layers=["screens"], top_layers=[]),
                exports=NS(
                    scene_lists=lambda: NS(layers={"screens": []}),
                    can_rollback=lambda: True,
                    current_interact_type=lambda: "say",
                ),
                store=NS(main_menu=False, _last_say_what="Story text"),
                display=NS(behavior=NS(run=run)),
            ),
        ),
    )
    kind = "rollback" if name in ("rewind", "rollback", "backward", "story_back") else name
    assert ns["_vnf_queue_native_command"](name, {"nonce": "n-1"}, action, kind=kind) is None
    assert ns["_vnf_runtime"]._vnf_native_action_queue is action
    return ns


class _Input:
    """Input.update_text content/changed contract, as in Ren'Py 7.5.2 and 8.5.2."""

    def __init__(self, allow=None, exclude="{}", length=None, value=None, changed=None):
        self.content = ""
        self.caret_pos = 0
        self.editable = True
        self.allow, self.exclude, self.length = allow, exclude, length
        self.value = value
        self.changed = changed
        self.action = None

    def update_text(self, new_content, editable, check_size=False):
        old = self.content
        self.editable = editable
        if new_content != old:
            self.content = new_content
            if self.changed:
                self.changed(new_content)


_WIDTHS = dict(M=14, W=50, m=10, a=6, x=6, i=1, l=1, A=8, b=6, c=6, d=6, e=6)


class _WidthInput:
    """Input.update_text pixel-width refusal contract across supported SDKs."""

    def __init__(self, pixel_width, length=None, content=""):
        self.content, self.caret_pos, self.old_caret_pos = content, len(content), len(content)
        self.editable, self.pixel_width, self.length = True, pixel_width, length
        self.allow, self.exclude, self.changes = None, "{}", []

    def update_text(self, new_content, editable, check_size=False):
        if check_size and sum(_WIDTHS[c] for c in new_content) > self.pixel_width:
            self.caret_pos = self.old_caret_pos
            return
        if new_content != self.content:
            self.content = new_content
            self.changes.append(new_content)


def back_readiness_env():
    events, cache, clock = [], {}, [0.0]
    context = object()
    focus = types.SimpleNamespace(focus_list=[])
    screens = {}
    accepted = [True]

    def post(event, **_kw):
        if not accepted[0]:
            return None
        events.append(dict(event))
        return object()

    ns = load_shim_functions(
        "_vnf_queue_back_action",
        "_vnf_publish_back_result",
        "_vnf_back_watchdog",
        "_vnf_begin_back_capture",
        "_vnf_finish_back_capture",
        namespace={
            "_vnf_native_action_queue": None,
            "_vnf_client": types.SimpleNamespace(push_event=post),
            "_vnf_remember_command_result": lambda nonce, event: cache.update({nonce: event}),
            "_vnf_time": types.SimpleNamespace(time=lambda: clock[0]),
            "_vnf_elapsed_time": lambda: clock[0],
            "renpy": types.SimpleNamespace(
                game=types.SimpleNamespace(context=lambda: context),
                display=types.SimpleNamespace(focus=focus),
                store=types.SimpleNamespace(main_menu=False),
                exports=types.SimpleNamespace(get_screen=screens.get),
            ),
            "_vnf_deferred_choice": [None],
            "_vnf_request": types.SimpleNamespace(request_id=None),
            "_vnf_is_generic_game_menu_showing": lambda **_kw: False,
            "_vnf_detect_context": lambda **_kw: {"context": "in_game"},
        },
    )
    return ns, events, cache, clock, focus, screens, accepted


def back_trace_pipeline():
    ns, events, cache, clock, focus, screens, accepted = back_readiness_env()
    calls = []
    ns.update(
        vnf_player=types.SimpleNamespace(enabled=True),
        _vnf_shim_resolved_flag=[False],
        _vnf_restore=None,
        _vnf_restored_story_origin=None,
    )
    ns["_vnf_client"].push_event_sync = events.append
    ns["_vnf_client"].has_pending_critical_events = lambda: False
    ns["renpy"].game.JumpOutException = type("JumpOutException", (Exception,), {})
    ns["renpy"].run = lambda action: (calls.append(action), action())[1]
    functions = load_shim_functions(
        "_vnf_execute_native_action_once",
        "_vnf_restore_event",
        "_vnf_record_restore_screen",
        "_vnf_execute_pending_command",
        namespace=ns,
    )
    ns.update(functions)
    for name in tuple(ns):
        fn = ns[name]
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith("_vnf_"):
            ns[name] = types.FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)
    return ns, events, cache, clock, focus, screens, accepted, calls


def load_pipeline():
    ns, events, cache, clock, focus, screens, accepted, calls = back_trace_pipeline()
    ns["vnf_player"].auto_advance = False
    ns["vnf_player"].scrape_screens = True
    ns["_vnf_disable_auto_advance"] = lambda: None

    class Loaded(Exception):
        pass

    def native_load(slot):
        calls.append(("load", slot))
        ns["renpy"].game.log = object()
        raise Loaded()

    ns["renpy"].game.log = object()
    ns["renpy"].exports.load = native_load
    ns["renpy"].loadsave = types.SimpleNamespace(list_slots=lambda: ["1-checkpoint"])
    ns["renpy"].config = types.SimpleNamespace(
        name="Probe", version="1", layers=["master"], top_layers=[]
    )
    scene_lists = types.SimpleNamespace(
        layers={"master": []}, get_displayable_by_tag=lambda layer, tag: None
    )
    context = types.SimpleNamespace(scene_lists=scene_lists, current="saved", return_stack=[])
    ns["renpy"].game.context = lambda: context
    ns["renpy"].game.contexts = [context]
    ns.update(
        _vnf_uuid_module=types.SimpleNamespace(uuid4=lambda: "restore-1"),
        _vnf_is_load_success_exception=lambda exc: isinstance(exc, Loaded),
        _vnf_clear_active_request=lambda: None,
        _vnf_autoskip=ns["_VNFAutoSkipState"](),
        _vnf_pending_vis_check=[None],
        _vnf_is_renpy6=False,
        _vnf_mouse=types.SimpleNamespace(sync=lambda: None),
        _vnf_commit_pending_menu_caption=lambda: None,
        _vnf_baseline_nvl_capture_state=lambda: None,
        _vnf_reset_overlay_instance_generations=lambda: None,
        _vnf_current_menu_context=[None],
        _vnf_last_scrape_text_pairs=[],
        _vnf_prompt_bodies_shown=[],
        _vnf_rollback_resume_seen=[False],
        _vnf_get_inventory_stats=lambda: ({}, {}),
        _vnf_label_history=[],
        _vnf_reset_nvl_capture_state=lambda: None,
        _vnf_nvl_prepublished_callbacks=[],
    )
    ns["_vnf_client"].reset_bridge = lambda **_kw: None
    ns.update(
        load_shim_functions(
            "_vnf_cmd_load",
            "_vnf_new_restore",
            "_vnf_after_load_callback",
            "_vnf_restore_request",
            "_vnf_begin_restore_capture",
            "_vnf_finish_restore_capture",
            "_vnf_start_callback",
            namespace=ns,
        )
    )
    for name, fn in tuple(ns.items()):
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith("_vnf_"):
            ns[name] = types.FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)

    def begin(native=False):
        if not native:
            with pytest.raises(Loaded):
                ns["_vnf_cmd_load"]("load", dict(slot="checkpoint", nonce="load-1"))
        ns["_vnf_after_load_callback"]()

    return ns, events, clock, focus, accepted, calls, begin


def sdk_load(version, *, fails=True, delivery_fails=False):
    ns, events, *_ = load_pipeline()
    renpy = ns["renpy"]
    stores = {"store": NS()}
    renpy.python = NS(clean_stores=lambda: None, store_dicts=stores)
    renpy.translation = NS(init_translation=lambda: None)
    renpy.display.screen = NS(before_restart=lambda: None)
    renpy.session = {}
    renpy.config.load_failed_label = "load_failure"
    transitions = []
    renpy.exports.call_stack_depth = lambda: 0
    renpy.exports.pop_call = lambda: None
    renpy.game.contexts[0].goto_label = lambda label: transitions.append(label)

    class RestartTopContext(Exception):
        pass

    class RestartContext(Exception):
        pass

    class UnfreezeException(BaseException):
        def __init__(self, log, roots, label):
            self.log, self.roots, self.label = log, roots, label

        def perform_unfreeze(self):
            return self.log.unfreeze_core(self.roots, self.label)

    renpy.game.RestartTopContext = RestartTopContext
    renpy.game.RestartContext = RestartContext
    ns["_VNF_CONTROL_EXCEPTIONS"] = (RestartTopContext, RestartContext)
    ns["_vnf_is_load_success_exception"] = lambda exc: isinstance(
        exc, (RestartContext, RestartTopContext, UnfreezeException)
    )
    env = dict(
        renpy=renpy,
        UnfreezeException=UnfreezeException,
        deleted=object(),
        store_dicts=stores,
        clean_stores=renpy.python.clean_stores,
    )
    name = "python.py" if version == "7.4.11" else "rollback.py"
    exec(compile(sdk_fact(version, name + ":unfreeze"), version + ":unfreeze", "exec"), env)
    for fn, source in LOAD_FAILURE_FACTS[version]["excerpts"].items():
        exec(compile(source, version + ":" + fn, "exec"), env)

    class Log:
        def __init__(self):
            self.log = [NS(rollback=lambda: transitions.append("fallback rollback"))]

        def can_rollback(self, *args):
            return not fails

        def rollback(self, *args, **_kwargs):
            if fails:
                return self.load_failed()
            raise RestartContext("restored")

        rollback_core = rollback

    Log.load_failed = ns["_vnf_wrap_load_failed"](env["load_failed"])
    Log.unfreeze = ns["_vnf_wrap_load_unfreeze"](env["unfreeze"])
    if "unfreeze_core" in env:
        Log.unfreeze_core = env["unfreeze_core"]
    log = Log()
    calls = []

    def load(slot):
        calls.append(slot)
        log.unfreeze({}, label="_after_load")

    renpy.exports.load = load
    cache = {}
    ns["_vnf_remember_command_result"] = lambda nonce, row: cache.update({nonce: dict(row)})
    if delivery_fails:

        def send(event):
            events.append(event)
            raise OSError("offline")

        ns["_vnf_client"].push_event_sync = send
    return ns, events, cache, log, calls, transitions, RestartTopContext, UnfreezeException


class IgnoreEvent(Exception):
    pass


class SayBehavior:
    text = afm_length = allow_dismiss = None
    dismiss = ["dismiss"]

    def is_focused(self):
        return self.context.scene_lists.focused is self

    def event(self, event, x, y, st):
        assert event.mod == 0
        assert self.context.scene_lists.focused is self
        self.calls.append((event, x, y))
        if self.veto:
            raise IgnoreEvent()
        return True


def dismiss_environment():
    context = NS(scene_lists=NS(focused=None))
    widget = SayBehavior()
    widget.context, widget.calls, widget.veto = context, [], False
    entry = NS(widget=widget, arg=None)
    focus = NS(
        global_focus=entry,
        focus_list=[entry],
        get_grab=lambda: None,
        get_focused=lambda: context.scene_lists.focused,
        argument="old",
    )
    root = NS(children=[], pass_focuses=[], modal=False, focus_at_point=lambda *args: None)
    scope = dict(context=context, kind="misc", native_pause=None)
    runtime = NS(
        native_dismiss_scope=scope,
        timeline_serial=1,
        key_event_frame=(widget, context, 1),
        key_route_functions=(),
        key_route_prelude=(None, None, None, None, None, ()),
        native_dismiss_type=SayBehavior,
        native_dismiss_binding=None,
        native_dismiss_types={},
    )
    renpy = NS(
        game=NS(context=lambda: context, preferences=NS(desktop_rollback_side="disable")),
        config=NS(skipping=None, screen_width=800, screen_height=600, rollback_side_size=0.2),
        store=NS(main_menu=False, _dismiss_pause=True),
        mobile=False,
        display=NS(
            focus=focus,
            render=NS(screen_render=root),
            core=NS(IgnoreEvent=IgnoreEvent),
            emulator=NS(emulator=None),
            interface=NS(touch=False),
            behavior=NS(
                pygame=NS(
                    MOUSEBUTTONUP=6,
                    event=NS(Event=lambda kind, **kw: NS(type=kind, **kw)),
                ),
                event_cache={},
                map_event=lambda *args: True,
            ),
        ),
    )
    ns = load_shim_functions(
        "_vnf_native_dismiss_rows",
        "_vnf_run_native_dismiss",
        "_vnf_native_dismiss_target",
        "_vnf_title_showing",
        "_vnf_native_dismiss_current",
        "_vnf_native_dismiss_route",
        "_vnf_drag_pointer_tree",
        "_vnf_key_maps_native",
        "_vnf_drag_route_passive",
        "_vnf_drag_passive",
        "_vnf_drag_methods_native",
        "_vnf_drag_single_child",
        "_vnf_drag_nonmodal_style",
        "_vnf_slider_methods_native",
        "_vnf_slider_number",
        namespace={
            "renpy": renpy,
            "_vnf_runtime": runtime,
            "_vnf_request": NS(request_id=None),
            "_vnf_presented_say": lambda: None,
            "_vnf_current_pause": lambda: None,
            "_vnf_menu_is_current": lambda: False,
            "_vnf_key_frame_pending": lambda: False,
            "_vnf_screen_input_snapshot": lambda: ([], []),
            "_vnf_capture_action_binding": lambda action: ("opaque", action),
            "_VNF_CONTROL_EXCEPTIONS": (),
        },
    )
    ns["_vnf_screen_input_snapshot"] = lambda: ([], [])
    runtime.native_dismiss_event = ns["_vnf_key_function"](SayBehavior.event)
    runtime.native_dismiss_focused = ns["_vnf_key_function"](SayBehavior.is_focused)
    return NS(
        ns=ns,
        widget=widget,
        runtime=runtime,
        scope=scope,
        context=context,
        focus=focus,
        root=root,
        renpy=renpy,
        rows=ns["_vnf_native_dismiss_rows"],
    )


def preference_session(prefs=None, persistent=None):
    prefs = prefs or NS(text_cps=30, afm_time=15, afm_enable=False, transitions=2)
    persistent = persistent or NS(_vnf_stashed_prefs=None)
    player = NS(
        enabled=True,
        auto_advance_delay=2.0,
        post_action_delay=0.5,
        fast_forward=False,
        auto_advance=False,
        turbo=False,
        reading_cps=40,
        text_cps=0,
        dialogue_advance_mode="auto",
        allow_user_override=True,
        move_host_pointer=False,
        post_reveal_hold=0.0,
        choice_delay_offset_no_scroll=0,
        choice_delay_speed_no_scroll=0,
        click_delay_offset=0,
        click_delay_speed=0,
        pre_resolve_step_delay=0,
        scrape_screens_delay=0,
        auto_advance_on_start=False,
    )
    names = [
        "_vnf_apply_text_cps_preference",
        "_vnf_effective_dialogue_advance_mode",
        "_vnf_refresh_dialogue_advance_preferences",
        "_vnf_set_config_key",
        "_vnf_stash_pref",
        "_vnf_unstash_pref",
        "_vnf_reconcile_stashed_prefs",
        "_vnf_compute_afm_time",
        "_vnf_enable_auto_advance",
        "_vnf_disable_auto_advance",
        "_vnf_enable_fast_forward",
        "_vnf_disable_fast_forward",
        "_vnf_apply_turbo",
        "_vnf_restore_turbo",
        "_vnf_sync_turbo",
        "_vnf_install_turbo_pause_patch",
        "_vnf_remove_turbo_pause_patch",
        "_vnf_playback_status", "_vnf_video_playing",
        "_vnf_native_afm_plays",
    ]
    names += [
        n.name
        for n in parse_shim_python().body
        if getattr(n, "name", "").startswith("_vnf_pref_")
    ]
    ns = load_shim_functions(
        *names,
        namespace={
            "renpy": NS(
                game=NS(preferences=prefs, persistent=persistent),
                config=NS(allow_skipping=True, auto_forward_time=None),
                exports=NS(pause=lambda **_kw: None),
                pause=None,
                restart_interaction=lambda: None,
            ),
            "vnf_player": player,
            "_vnf_runtime": NS(
                preference_claims={}, _vnf_auto_advance_active=False, say_owner=None
            ),
            "_vnf_fast_forward_saved_box": [None],
            "_vnf_turbo_saved_box": [None],
            "_vnf_turbo_pause_patch": [None],
            "_VNF_TURBO_MAX_PAUSE": 0.2,
            "_vnf_afm_intentionally_off": [False],
            "_vnf_log": lambda *a: None,
            "_vnf_text": str,
        },
    )
    return ns, prefs, persistent


def hover_setup(version="7.5.2"):
    e = modal_engine()
    ns = e.ns
    sdk = install_sdk_actions(ns, version)
    scope = {}
    exec(HOVER_RECORDS[version]["run"]["source"], scope)
    ns["renpy"].run = scope["run"]
    exec(HOVER_RECORDS[version]["run_unhovered"]["source"], scope)
    ns["renpy"].display.behavior.run = scope["run"]
    ns["renpy"].display.behavior.run_unhovered = scope["run_unhovered"]

    class EndInteraction(Exception):
        pass

    ns["_vnf_EndInteraction"] = EndInteraction
    ns["renpy"].display.core = NS(EndInteraction=EndInteraction)
    end_env = dict(renpy=ns["renpy"])
    exec(HOVER_RECORDS[version]["end_interaction"]["source"], end_env)
    ns["renpy"].end_interaction = end_env["end_interaction"]
    ns["_vnf_client"]._closed = False
    owner = e.add("owned", label="Sword")
    poller = NS(scope={}, copied_from=None)
    ns["renpy"].display.screen._current_screen = poller
    sdk.renpy.current_screen = ns["renpy"].current_screen
    owner.scope["selection"] = "Potion"
    effects = []

    def use():
        effects.append(("use", ns["renpy"].current_screen().scope["selection"]))

    owner.child.action = sdk.Function(use)
    owner.child.hovered = sdk.SetScreenVariable("selection", "Sword")
    previous = NS(
        hovered=lambda: effects.append("wrong-hover"),
        unfocus=lambda **_kw: effects.append("wrong-unfocus"),
    )
    focus = ns["renpy"].display.focus
    focus.get_focused = lambda: previous
    focus.change_focus = lambda *a, **_kw: pytest.fail("No engine focus transition permitted")
    focus.set_focused = lambda *a, **_kw: pytest.fail("No tooltip/TTS focus setter permitted")
    ns["_vnf_move_mouse"] = lambda *a: pytest.fail("No mouse warp permitted")

    def queue(nonce="target-hover"):
        iid = next(iid for label, iid in modal_controls(e.publish()) if label == "Sword")
        ns["_vnf_cmd_act"]("act", dict(id=iid, nonce=nonce))
        assert ns["_vnf_runtime"]._vnf_native_action_queue is not None

    def ending():
        return [
            row
            for row in e.p.events
            if row.get("nonce") == "target-hover" and row.get("execution_pending") is False
        ]

    def frame():
        ns["renpy"].display.focus.focus_list = []
        ns["_vnf_focus_snapshot_is_current"] = lambda: True

    return NS(
        e=e,
        ns=ns,
        sdk=sdk,
        owner=owner,
        poller=poller,
        effects=effects,
        previous=previous,
        queue=queue,
        ending=ending,
        frame=frame,
        end=EndInteraction,
    )


def timer_class(version, p):
    class Null:
        def __init__(self, **_kwargs):
            pass

        def render(self, *args):
            return None

    engine = NS(
        python=NS(AlwaysRollback=object, RevertableObject=object),
        display=NS(layout=NS(Null=Null), core=NS(TIMEEVENT=1)),
        config=NS(modal_blocks_timer=False),
        game=NS(interface=NS(timeout=lambda delay: None)),
    )
    env = dict(renpy=engine, run=p.ns["renpy"].run)
    for row in TIMER_RECORDS[version]["definitions"]:
        exec(compile(row["source"], TIMER_RECORDS[version]["path"], "exec"), env)
    return env["Timer"]


def native_timer(version, *, repeat=False, delay=3.0):
    code = sdk_fact(version, "display/behavior.py:timer_classes")
    timeouts, fired = [], []

    class Base:
        def __init__(self, **_kwargs):
            pass

        def render(self, *args):
            return None

    renpy = NS(
        python=NS(RevertableObject=Base, AlwaysRollback=Base),
        display=NS(layout=NS(Null=Base), core=NS(TIMEEVENT=7)),
        config=NS(modal_blocks_timer=False),
        game=NS(interface=NS(timeout=timeouts.append)),
    )
    env = dict(renpy=renpy, run=lambda action, *args, **kwargs: action(*args, **kwargs))
    exec(compile(ast.parse(code), version + " Timer", "exec"), env)
    renpy.run = env["run"]
    timer = env["Timer"](delay, action=lambda: fired.append("native action"), repeat=repeat)
    event = NS(type=7, modal=False)
    clock = {}
    step = load_shim_functions("_vnf_timer_clock")["_vnf_timer_clock"]

    def tick(st, held):
        if step(timer.state, timer.delay, st, held, clock):
            return None
        return timer.event(event, 0, 0, st)

    return NS(
        timer=timer,
        tick=tick,
        clock=clock,
        timeouts=timeouts,
        fired=fired,
        renpy=renpy,
        types=env,
        event=event,
        step=step,
    )


def timer_route(engine):
    p = native_timer(engine)
    timer_type = type(p.timer)
    p.renpy.display.behavior = NS(Timer=timer_type)
    p.renpy.display.screen = NS()
    p.renpy.text = NS(text=NS())
    for namespace, names in ((p.renpy.display, ("im", "image")),):
        for name in names:
            setattr(namespace, name, NS())
    for namespace, names in (
        (p.renpy.display.im, ("Image", "Tile")),
        (p.renpy.display.image, ("ImageReference",)),
        (p.renpy.display.layout, ("LiveTile",)),
    ):
        for name in names:
            setattr(namespace, name, type(name, (), {}))
    runtime = NS()
    registry = NS(_vnf_patch_originals={})
    ns = load_shim_functions(
        "_vnf_capture_key_route_types",
        "_vnf_save_original",
        "_vnf_drag_pointer_tree",
        "_vnf_wrap_timer_init",
        namespace={"renpy": p.renpy, "_vnf_runtime": runtime, "_vnf_sys_mod": registry},
    )
    ns["_vnf_drag_passive"] = lambda _node: False
    source = SHIM.read_text(encoding="utf-8")
    early = source.index("    _vnf_runtime.key_route_types = _vnf_capture_key_route_types()")
    start = source.index("    _vnf_timer_type = renpy.display.behavior.Timer")
    end = source.index("    _vnf_runtime._vnf_auto_advance_say_time = None", start)
    assert early < start
    install_code = compile(textwrap.dedent(source[start:end]), str(SHIM), "exec")

    def capture():
        runtime.key_route_types = ns["_vnf_capture_key_route_types"]()

    def install():
        exec(install_code, ns)

    capture()
    return NS(
        p=p,
        ns=ns,
        runtime=runtime,
        registry=registry,
        cls=timer_type,
        native=timer_type.event,
        capture=capture,
        install=install,
        kind=lambda: ns["_vnf_key_route_type"](p.timer),
        pointer=lambda: ns["_vnf_drag_pointer_tree"](p.timer, object(), ()),
        key=lambda: ns["_vnf_key_route_facts"](p.timer, st=10),
    )


def focus_setup(version="7.5.2", factory=hover_setup):
    p = factory(version)
    exec_shim_nodes(shim_nodes("_vnf_is_load_success_exception"), p.ns)
    p.owner.child.hovered = None
    p.ns["renpy"].config.screen_width = 800
    p.ns["renpy"].config.screen_height = 600
    api = ModuleType("owned_sdk_focus")
    api.__dict__.update(vars(p.ns["renpy"].display.focus))
    api.__dict__.update(renpy=p.ns["renpy"], focus_storage={}, argument=object())
    actions = dict(renpy=p.sdk.renpy, Action=p.sdk.Action, DictEquality=p.sdk.DictEquality)
    for row in FOCUS_CAPTURE_RECORDS[version]:
        target = actions if row["name"] in ("CaptureFocus", "ToggleFocus") else api.__dict__
        exec(compile(row["source"], row["path"], "exec"), target)
    p.ns["renpy"].display.focus = api
    for name in ("capture_focus", "clear_capture_focus", "get_focus_rect"):
        setattr(p.sdk.renpy, name, getattr(api, name))
    p.capture, p.toggle = actions["CaptureFocus"], actions["ToggleFocus"]
    p.ns["renpy"].store.CaptureFocus = p.capture
    p.ns["renpy"].store.ToggleFocus = p.toggle
    p.ns["_vnf_runtime"].action_binding_types = p.ns["_vnf_capture_sdk_action_types"]()
    p.scene = p.ns["renpy"].exports.scene_lists()
    p.ns["renpy"].game.context().scene_lists = p.scene
    p.scene.focused = p.previous
    p.argument = api.argument
    p.focus = api
    p.rect = (100, 150, 160, 40)
    p.entry = api.Focus(p.owner.child, object(), *p.rect, p.owner)
    api.focus_list = [p.entry]
    p.ns["_vnf_focus_snapshot_is_current"] = lambda: True
    p.execute = p.ns["_vnf_execute_native_action_once"]
    return p


def prepare_ext_link(monkeypatch, version="8.5.2", factory=None):
    p = focus_setup(**({"factory": factory} if factory else {}))
    p.opened = []
    p.original_browser = {}
    for name in ("open", "open_new", "open_new_tab"):
        p.original_browser[name] = lambda url, *a, **kw: p.opened.append(url)
        monkeypatch.setattr("webbrowser." + name, p.original_browser[name])
    native = dict(Action=p.sdk.Action, DictEquality=p.sdk.DictEquality, renpy=p.ns["renpy"])
    exec(
        compile(
            EXTERNAL_ACTION_RECORDS[version]["source"],
            EXTERNAL_ACTION_RECORDS[version]["path"],
            "exec",
        ),
        native,
    )
    p.open_url = native["OpenURL"]
    p.ns["renpy"].store.OpenURL = p.open_url
    p.ns["_vnf_runtime"].action_binding_types = p.ns["_vnf_capture_sdk_action_types"]()
    p.ns["renpy"].exports.open_url = lambda url: p.opened.append(url)
    p.ns["_vnf_sys_mod"] = NS(_vnf_patch_originals={})
    exec_shim_nodes(
        shim_nodes("_vnf_save_original", "_vnf_guard_hook", classes=("_VNFExceptionState",)),
        p.ns,
    )
    p.ns["_vnf_exception"] = p.ns["_VNFExceptionState"]()
    p.ns["_vnf_install_external_url_guards"]()
    p.ns["vnf_player"].external_links = "return"

    def queue():
        public = p.e.publish()
        assert "Sword" in public.get("buttons", {}).get("navigation", []) or any(
            row["label"] == "Sword" for row in public["controls"]
        )
        target = next(
            row for row in public["_decision_interactions"] if row["display_label"] == "Sword"
        )
        p.ns["_vnf_cmd_act"]("act", dict(id=target["id"], nonce="target-hover"))
        assert p.ns["_vnf_runtime"]._vnf_native_action_queue is not None

    p.queue = queue
    return p


class Bar:
    def __init__(self, value=None):
        self.value = value
        self.adjustment = Adjustment()


class Adjustment:
    def __init__(self):
        self._value, self._range, self._step = 10, 100, 1

    def change(self, value):
        raise AssertionError("discovery called change")


class Keymap:
    def __init__(self):
        self.keymap = {"i": lambda: pytest.fail("key action called")}


class Drag:
    def __init__(self, name="Gem"):
        self.drag_name, self.draggable, self.droppable = name, True, False


class FieldValue:
    def __init__(self, owner):
        self.object, self.field = owner, "text_cps"

    def get_adjustment(self):
        raise AssertionError("discovery called provider")


def input_environment():
    ns = shim()
    ns["_vnf_drag_initialize"] = lambda: False
    ns["_vnf_drag_facts"] = lambda widget, owner: (None, "drag_engine_version_unproven")
    ns["_vnf_runtime"].input_discovery_types = {
        id(cls): (cls, cls.__name__) for cls in (Bar, Adjustment, Keymap, Drag, FieldValue)
    }
    ns["renpy"].store._preferences = object()
    ns["renpy"].store.persistent = object()
    return ns


def save_system(tmp_path, engine="7.5.2", *, prior=True, count=2, failure=None):
    renpy = NS(
        version="owned SDK fixture",
        config=NS(developer=True, save=True),
        emscripten=False,
        exports=NS(fsdecode=os.fsdecode),
        savetoken=NS(sign_data=lambda data: b"fixture"),
        util=NS(expose_file=lambda path: None),
    )
    lock = threading.RLock()
    injected = []
    native_os = NS(path=os.path, unlink=os.unlink, rename=os.rename)
    writer_env = dict(os=native_os, shutil=shutil, zipfile=zipfile, renpy=renpy)
    for name in ("safe_rename", "SaveRecord"):
        exec(compile(sdk_fact(engine, "loadsave.py:" + name), "SDK " + engine, "exec"), writer_env)

    def method(class_name):
        env = dict(disk_lock=lock, renpy=renpy, pause_syncfs_count=0)
        source = (
            sdk_fact(engine, "savelocation.py:sync_support")
            + "\n"
            + sdk_fact(engine, "savelocation.py:" + class_name + ".save")
        )
        exec(compile(source, "SDK " + engine, "exec"), env)
        return env["save"]

    class FileLocation:
        save = method("FileLocation")

        def __init__(self, root):
            self.root = root

        def filename(self, slot):
            return str(self.root / (slot + ".save"))

        def sync(self):
            pass

        def scan(self):
            pass

    class MultiLocation:
        save = method("MultiLocation")

        def active_locations(self):
            return entries

        def newest(self, slot):
            def modified(entry):
                if isinstance(entry, FileLocation):
                    path = Path(entry.filename(slot))
                    return path.stat().st_mtime if path.exists() else None
                return entry.mtime(slot)

            copies = [(modified(entry), entry) for entry in self.active_locations()]
            return max(
                (row for row in copies if row[0] is not None),
                key=lambda row: row[0],
                default=(None, None),
            )[1]

        def scan(self):
            if failure == "final_scan":
                injected.append("final_scan")
                raise OSError("final scan failed")

    entries = []
    old = {}
    for index in range(count):
        root = tmp_path / ("location-" + str(index))
        root.mkdir()
        entry = FileLocation(root)
        entries.append(entry)
        if prior:
            old[Path(entry.filename("named-checkpoint"))] = (
                "player-before-" + str(index)
            ).encode()
    for path, data in old.items():
        path.write_bytes(data)
    location = MultiLocation()
    record_box, calls = [], []

    def save(slot, extra_info):
        calls.append(slot)
        if failure == "serialization":
            injected.append("serialization")
            raise ValueError("cannot pickle game value")
        if failure == "declined":
            injected.append("declined")
            return
        record = writer_env["SaveRecord"](
            b"", extra_info, b'{"_save_name":"owned"}', b"owned frozen state"
        )
        record_box.append(record)
        location.save(slot, record)
        location.scan()

    renpy.loadsave = NS(location=location, save=save)
    renpy.savelocation = NS(disk_lock=lock, FileLocation=FileLocation)

    def rename(source, destination):
        assert Path(destination).name.startswith(".v"), "Native unsafe rename touched the real save"
        if failure == "native_rename" or (
            failure == "second_write" and Path(destination).parent == entries[-1].root
        ):
            injected.append(failure)
            raise OSError("injected native rename failure")
        return os.rename(source, destination)

    native_os.rename = rename
    ns = load_shim_functions(
        "_vnf_verified_save",
        "_vnf_replace_save_file",
        namespace={"renpy": renpy, "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_text": str},
    )
    replace = ns["_vnf_replace_save_file"]

    def promotion(source, destination):
        if failure == "promotion":
            injected.append("promotion")
            raise OSError("injected atomic replacement failure")
        if failure == "rollback" and Path(destination).parent == entries[-1].root:
            injected.append("rollback")
            raise OSError("second destination unavailable")
        if failure == "rollback" and Path(source).read_bytes() == old.get(Path(destination)):
            injected.append("rollback")
            raise OSError("restoration temporarily locked")
        return replace(source, destination)

    ns["_vnf_replace_save_file"] = promotion

    def run(overwrite=True):
        original_attributes = dict(vars(location))
        result = ns["_vnf_verified_save"]("named-checkpoint", "Owned checkpoint", overwrite)
        assert vars(location) == original_attributes
        assert all("write_file" not in vars(record) for record in record_box)
        acquired = []

        def probe():
            ok = lock.acquire(timeout=1)
            acquired.append(ok)
            if ok:
                lock.release()

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(2)
        assert acquired == [True]
        return result

    return NS(
        run=run,
        ns=ns,
        old=old,
        entries=entries,
        location=location,
        records=record_box,
        calls=calls,
        injected=injected,
    )


def save_listing(slots, metadata, *, sdk="8.5.2"):
    reads, events = [], []

    def cached(slot):
        def get_json():
            reads.append(slot)
            value = metadata.get(slot)
            if isinstance(value, Exception):
                raise value
            return value

        return NS(get_json=get_json)

    native = dict(location=NS(list=lambda: list(slots)), get_cache=cached, accessed_slots=set())
    for name in ("list_slots", "slot_json"):
        exec(compile(sdk_fact(sdk, "loadsave.py:" + name), "SDK " + sdk, "exec"), native)
    ns = load_shim_functions(
        "_vnf_cmd_saves",
        namespace=dict(
            renpy=NS(loadsave=NS(**{name: native[name] for name in ("list_slots", "slot_json")})),
            basestring=str,
            _VNF_NATIVE_DICT_TYPE=dict,
            _VNF_CONTROL_EXCEPTIONS=(),
            _vnf_text=str,
            _vnf_receipt=lambda **kw: kw,
            _vnf_client=NS(push_event=events.append),
        ),
    )

    def run(**args):
        ns["_vnf_cmd_saves"]("saves", args)
        return events[-1]

    return run, reads


def visual_capture_model():
    now, captures, redraws = [0.0], [], []
    screen = NS(slow=False)
    visible = {"owned": screen}
    runtime = NS(timeline_serial=1, visual_candidate=None, visual_view=None)
    ns = load_shim_functions(
        "_vnf_register_visual_screen",
        "_vnf_visual_observe_screens",
        "_vnf_visual_selected_after_draw",
        namespace=dict(
            _vnf_runtime=runtime,
            vnf_player=NS(see_visuals=True, screenshot_enabled=True, screenshot_on="both"),
            _vnf_visual_screens={},
            _vnf_modal_overlay_screens=set(),
            _vnf_adapter_registration=lambda f: f,
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_uuid_module=uuid,
            _vnf_clock=lambda: now[0],
            _vnf_signature_value=repr,
            basestring=str,
            renpy=NS(get_screen=visible.get, redraw=lambda *a: redraws.append(a)),
            _vnf_slow_text_ids=lambda s: [1] if s.slow else [],
            _vnf_request_screenshot=lambda trigger: None,
            _vnf_capture_screenshot=lambda **kw: captures.append(kw) or True,
        ),
    )
    ns["_vnf_clock"] = lambda: now[0]
    ns["_vnf_slow_text_ids"] = lambda s: [1] if s.slow else []
    return ns, runtime, now, captures, visible, redraws


def visual_capture_observe(ns, text="Owned panel", **extra):
    ns["_vnf_visual_observe_screens"](
        [dict(_tag="owned", texts=[text] if text else [], buttons=[], **extra)]
    )


def visual_capture_draw(ns):
    return ns["_vnf_visual_selected_after_draw"](None)


def postrender_screenshot_environment():
    frames = []
    iface = NS(
        started=True,
        surftree="old",
        fullscreen_video=False,
        frame_times=[],
        first_frame=True,
        after_first_frame=lambda: None,
    )
    context = object()
    renpy = NS(
        game=NS(interface=iface, context=lambda: context),
        display=NS(interface=iface),
        get_screen=lambda name: None,
        redraw=lambda root, delay: None,
    )
    player = NS(enabled=True, screenshot_enabled=True, screenshot_on="both", debug=False)
    runtime = NS(
        _vnf_screenshot_pending=None,
        _vnf_screenshot_capture_active=False,
        key_event_frame=None,
        timeline_serial=1,
    )
    ns = load_shim_functions(
        "_vnf_request_screenshot",
        "_vnf_screenshot_after_draw",
        "_vnf_wrap_screenshot_draw",
        "_vnf_screenshot_interact_callback",
        namespace=dict(
            renpy=renpy,
            vnf_player=player,
            _vnf_runtime=runtime,
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_visual_live_screens=lambda: [],
            _vnf_capture_screenshot=lambda: frames.append(iface.surftree),
        ),
    )
    return ns, iface, frames


_ADAPTER_CONTAINERS = (
    "_vnf_screen_transforms",
    "_vnf_input_control_transforms",
    "_vnf_action_transforms",
    "_vnf_menu_augmenters",
    "_vnf_alias_providers",
    "_vnf_progress_checkers",
    "_vnf_progress_graph",
    "_vnf_screen_display_names",
    "_vnf_timer_descriptions",
    "_vnf_timer_exempt_screens",
    "_vnf_text_follows_rules",
    "_vnf_overlay_screens",
    "_vnf_passive_overlay_screens",
    "_vnf_retained_overlay_screens",
    "_vnf_modal_overlay_screens",
    "_vnf_menu_screens",
    "_vnf_button_categories",
    "_vnf_info_blocks",
    "_vnf_screen_section_depths",
    "_vnf_anomaly_callbacks",
    "_vnf_event_hooks",
    "_vnf_menu_hooks",
    "_vnf_command_handlers",
    "_vnf_command_causal_boundaries",
    "_vnf_command_capabilities",
    "_vnf_config_defaults",
)


def adapter_registration_fixture(*extra_names):
    logs = []
    ns = load_shim_functions(
        "_vnf_add_command_handler",
        *extra_names,
        namespace={
            "_vnf_runtime": NS(
                adapter_settings={},
                label_callbacks=[],
                _vnf_progress_interpreter=None,
                adapter_hook_failures={},
            ),
            "_vnf_log": logs.append,
            "_vnf_dump_log_ring": lambda reason: None,
            "vnf_player": NS(start_labels=("start",)),
            "_vnf_config_defaults": {},
            "_VNF_CONTROL_EXCEPTIONS": (),
            "_VNF_BUILTIN_INFO_BLOCKS": ("STATUS", "STATS", "INVENTORY"),
            "_VNF_TEXT_FOLLOWS_MAX_SECONDS": 5.0,
        },
    )
    lists = {
        "_vnf_screen_transforms",
        "_vnf_input_control_transforms",
        "_vnf_action_transforms",
        "_vnf_menu_augmenters",
        "_vnf_alias_providers",
        "_vnf_progress_checkers",
        "_vnf_anomaly_callbacks",
        "_vnf_event_hooks",
        "_vnf_menu_hooks",
        "_vnf_text_follows_rules",
    }
    sets = {
        "_vnf_overlay_screens",
        "_vnf_passive_overlay_screens",
        "_vnf_retained_overlay_screens",
        "_vnf_modal_overlay_screens",
        "_vnf_menu_screens",
    }
    for name in _ADAPTER_CONTAINERS:
        ns[name] = [] if name in lists else set() if name in sets else {}
    ns["renpy"].config = NS(label_callbacks=[])
    return ns, logs


def author_environment(e):
    renpy = e.ns["renpy"]
    renpy.substitutions = NS(
        substitute=lambda text, scope=None, **_kw: (
            text.replace("[text]", (scope or {}).get("text", "")),
            False,
        )
    )
    renpy.display.tts = NS(TTSDone=type("TTSDone", (str,), {}))
    renpy.minstore = NS(__=lambda text: text)
    renpy.display.behavior.alt = lambda action: getattr(action, "alt", None)
    return renpy


def install_native_tts(widget, renpy, version, text):
    native = dict(renpy=renpy, alt=renpy.display.behavior.alt)
    exec(AUTHOR_ENGINES[version]["common"], native)
    exec(AUTHOR_ENGINES[version]["button"], native)
    widget._tts_common = MethodType(native["_tts_common"], widget)
    widget._tts_all = MethodType(native["_tts_all"], widget)
    widget.visit = lambda: [NS(_tts=lambda *a, **_kw: text)]
    widget.style.prefix = "idle_"
    widget.is_selected = lambda: False
    return native


class Event(NS):
    pass


def advance_keyboard(p, keymap=None):
    """Equip wait_model with a drawn event root and SDK keymap matching."""
    renpy, runtime = p.renpy, p.runtime
    pygame = NS(
        KEYDOWN=2,
        KEYUP=3,
        MOUSEBUTTONUP=6,
        K_SPACE=32,
        K_RETURN=13,
        KMOD_SHIFT=1,
        KMOD_CTRL=64,
        KMOD_ALT=256,
        KMOD_META=1024,
        event=NS(Event=lambda kind, **fields: Event(type=kind, **fields)),
    )
    renpy.game.preferences = NS(using_afm_enable=False, afm_enable=False, afm_after_click=False)
    renpy.config.screen_width, renpy.config.screen_height = 1280, 720
    p.contexts[0].scene_lists = NS(focused=None)
    renpy.display.focus = NS(argument=None)
    renpy.config.keymap = keymap or dict(
        dismiss=["K_RETURN", "K_SPACE", "mouseup_1"],
        button_select=["K_RETURN", "mouseup_1"],
    )

    def entry(ev, key):
        parts, mods = key.split("_"), set()
        while len(parts) > 1 and parts[0] in (
            "shift",
            "ctrl",
            "alt",
            "meta",
            "repeat",
            "keyup",
            "keydown",
        ):
            mods.add(parts.pop(0))
        if parts[0] in ("pad", "joy"):
            return False
        if parts[0] == "mouseup":
            return ev.type == pygame.MOUSEBUTTONUP and ev.button == int(parts[1])
        if (
            ev.type != (pygame.KEYUP if "keyup" in mods else pygame.KEYDOWN)
            or ev.key != getattr(pygame, "_".join(parts), None)
            or bool(getattr(ev, "repeat", False)) != ("repeat" in mods)
        ):
            return False
        return all(
            bool(ev.mod & getattr(pygame, "KMOD_" + flag.upper())) == (flag in mods)
            for flag in ("shift", "ctrl", "alt", "meta")
        )

    def map_event(ev, name):
        if ev.type == renpy.display.core.EVENTNAME:
            return name in ev.eventnames and not ev.up
        return any(entry(ev, key) for key in renpy.config.keymap.get(name, ()))

    renpy.display.core.EVENTNAME = 99
    renpy.config.pad_bindings = {"pad_a_press": ["dismiss", "button_select"]}
    renpy.config.map_pad_event = None

    class LocalIgnoreEvent(Exception):
        pass

    class SlowText:
        def __init__(self, slow):
            self.slow = slow

    renpy.display.core.IgnoreEvent = LocalIgnoreEvent
    renpy.display.behavior.pygame = pygame
    renpy.display.behavior.map_event = map_event
    renpy.text = NS(text=NS(Text=SlowText))
    p.ns.setdefault(
        "_vnf_key_sequence",
        lambda value: tuple(value) if isinstance(value, (list, tuple)) else None,
    )
    p.ns.setdefault("_vnf_binding_instance_dict", lambda value: getattr(value, "__dict__", None))
    p.ns.setdefault(
        "_vnf_guidance", lambda template, *args: template.replace("<", "").replace(">", "")
    )
    runtime.key_route_types = {1: "live engine"}
    return NS(IgnoreEvent=LocalIgnoreEvent, Text=SlowText, pygame=pygame)


def advance_pause(p, root):
    def body():
        p.runtime.key_event_frame = (root, p.contexts[0], p.runtime.timeline_serial)
        assert p.ns["_vnf_cmd_advance"]("advance", dict(nonce="owned-advance")) is None
        return p.execute_timer()

    p.ns["_vnf_original_pause"] = lambda delay: p.interact(body)
    return p.ns["_vnf_pause_wrapper"](0.5)


def click_helpers():
    class BaseButton:
        def event(self, ev, x, y, st):
            return None

    class PlainButton(BaseButton):
        pass

    class ConfirmButton(BaseButton):
        def event(self, ev, x, y, st):
            return "own"

    ns = load_shim_functions(
        "_vnf_button_event_overridden",
        "_vnf_click_through_root",
        "_vnf_root_event",
        "_vnf_key_function",
        "_vnf_key_same_function",
        "_vnf_key_class_attr",
        "_vnf_binding_instance_dict",
        namespace=dict(_VNF_NATIVE_DICT_TYPE=dict),
    )
    ns["_vnf_types"] = types
    ns["_vnf_runtime"] = NS(native_button_event=ns["_vnf_key_function"](BaseButton.event))
    return ns, BaseButton, PlainButton, ConfirmButton


def nvl_environment():
    ns, pushed, _occurrences = _nvl_occurrence_env()

    class Jump(BaseException):
        pass

    class Character:
        def do_add(self, who, what, **_kw):
            pass

        def do_display(self, who, what, **kw):
            store.nvl_list.append((who, what))
            ns["_vnf_flush_nvl_entries"]("display")
            if kw.get("nested"):
                kw["nested"]()
            if kw.get("interrupted"):
                raise Jump()
            if store.nvl_list:
                store.nvl_list.pop()

        def do_done(self, who, what, **_kw):
            store.nvl_list.append((who, what))

    store = NS(NVLCharacter=Character, nvl_list=[])
    ns["renpy"].store = store
    ns["renpy"].game = NS(log=object(), after_rollback=False)
    ns["renpy"].config = NS(nvl_list_length=None)
    ns.update(
        vnf_player=NS(enabled=True),
        _vnf_renpy_version=(7, 5, 2),
        _vnf_sys_mod=NS(),
        _VNF_NATIVE_LIST_TYPE=list,
        _vnf_nvl_watch_last_len=[0],
        _vnf_nvl_watch_first_fp=[()],
        _vnf_nvl_tracker_page_fp=[()],
        _vnf_nvl_done_tracker_depth=[0],
        _vnf_nvl_added_since_watch=[0],
        _vnf_nvl_entries_since_watch=[],
        _vnf_nvl_recorded_adds_pending_done=[],
        _vnf_nvl_done_in_progress_entries=[],
        _vnf_nvl_capture_reset_epoch=[0],
    )
    for name, value in list(ns.items()):
        if name.startswith("_vnf_nvl_") and isinstance(value, list):
            setattr(ns["_vnf_sys_mod"], name, value)
    names = (
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
        "_vnf_install_nvl_display_tracker",
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_filter_pending_nvl_display_entries",
        "_vnf_filter_in_progress_nvl_done_entries",
        "_vnf_strip_active_nvl_display_entries",
        "_vnf_capture_untracked_nvl_delta",
        "_vnf_publish_and_queue_nvl_entry",
        "_vnf_merge_nvl_method_delta",
        "_vnf_claim_recorded_nvl_add",
        "_vnf_deactivate_recorded_nvl_display",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
    )
    ns.update(load_shim_functions(*names, namespace=ns))
    for name in names:
        ns[name].__globals__.update(ns)
    for kind in ("add", "done", "display"):
        ns["_vnf_install_nvl_" + kind + "_tracker"]()
    return ns, pushed, store, Character(), Jump


def advance_called_screen_refusal(rows):
    owner = dict.fromkeys(
        (
            "error_screen",
            "main_menu",
            "game_menu",
            "menu_screen",
            "modal",
            "menu",
            "held",
            "choice_screen",
            "input_screen",
            "overlay",
        ),
        False,
    )
    owner.update(called_screen="door", request=None)
    ns = load_shim_functions("_vnf_story_advance_block_reason")
    ns.update(
        vnf_player=NS(enabled=True),
        _vnf_flow_command_refusal=lambda *a: None,
        _vnf_interaction_owner=lambda: owner,
        _vnf_refusal=lambda **kw: kw,
        _vnf_guidance=lambda s: s,
    )
    ns["_vnf_runtime"]._vnf_current_interactions = rows
    return ns["_vnf_story_advance_block_reason"]()
# ---------------------------------------------------------------------------
# Prompt showings, reason-flow static analysis, scroll/input & guard helpers
# ---------------------------------------------------------------------------

NVL_ADJ_SDK = json.loads((FIXTURES_DIR / "engine_nvl_adjustments.json").read_text(encoding="utf-8"))


def prompt_pipeline(awaited):
    from screen_snapshot_helpers import snapshot_pipeline

    s = snapshot_pipeline()
    s.ns["_vnf_called_screen_owner"] = lambda: awaited
    return s


def screen_text_rows(result):
    return [e for e in result["wire"] if e["type"] == "screen_text"]


def called_prompt_binding(s, tag):
    binding = [object()]
    s.ns["_vnf_called_screen_owner"] = lambda binding_=False, **kw: (
        binding[0] if (binding_ or kw.get("binding")) else tag
    )
    return binding


def prompt_due_tags(prompt_tags, rows, shown, showing=None, action=(0, True)):
    ns = load_shim_functions("_vnf_prompt_body_due_tags")
    serial, drawn = action
    return ns["_vnf_prompt_body_due_tags"](
        prompt_tags,
        rows,
        shown,
        showing=(lambda _tag: None) if showing is None else (lambda _tag: showing[0]),
        drawn=serial if drawn else serial - 1,
        context=(None, None),
    )


def prompt_interact(s):
    s.p.contexts[-1].interacting = True
    load_shim_functions("_vnf_note_interaction_start", namespace=s.ns)["_vnf_note_interaction_start"]()


def prompt_published(s):
    return s.p.bridge.get_state()["game_state"]


def prompt_frame(serial, texts, rows=(), settles=None, **kw):
    frame = dict(serial=serial, texts=texts, rows=list(rows), settles=settles)
    frame.update(kw)
    return frame


def run_prompt_shape(frames):
    from vnflight.action_surface import is_interaction_successor

    ns = load_shim_functions("_vnf_prompt_body_due_tags", "_vnf_modal_delta_texts")
    due_tags, delta = ns["_vnf_prompt_body_due_tags"], ns["_vnf_modal_delta_texts"]
    objects = {}

    def obj(name):
        return objects.setdefault(name, object())

    shown, prev, initial, out = [], set(), None, []
    for frame in frames:
        if frame.get("reset"):
            shown[:], prev = [], set()
        texts = frame["texts"]
        per_screen = [{"_tag": tag, "texts": list(lines)} for tag, lines in texts.items()]
        awaited = frame.get("awaited", list(texts))
        showing = frame.get("showing", {})
        ctx = frame.get("ctx", "main")
        due = due_tags(
            awaited,
            per_screen,
            shown,
            showing=lambda tag: obj(showing.get(tag, tag)),
            drawn=frame.get("drawn", 0),
            context=(obj(ctx), [obj(n) for n in frame.get("stack", [ctx])]),
            menu=frame.get("menu", False),
        )
        sources = [row["_tag"] for row in per_screen for _ in row["texts"]]
        flat = [text for row in per_screen for text in row["texts"]]
        rows = delta(flat, sources, prev, due) if due else []
        prev = set(zip(sources, flat))
        controls = frame.get("controls", [(tag, True) for tag in awaited])
        state = {
            "interaction_serial": frame["serial"],
            "interactions": [
                {
                    "screen": row[0],
                    "source": "button",
                    "disabled": not row[1],
                    "type": row[2] if len(row) > 2 else "other",
                }
                for row in controls
            ],
        }
        if awaited:
            state["awaited_screens"] = awaited
        settles = is_interaction_successor(initial, state) if initial is not None else None
        out.append((rows, settles))
        if frame.get("act"):
            initial = frame["serial"]
    return out


def faulting_input_attempt(delivery, synthetic=False):
    events, cancelled, restarts, cleared = [], [], [], []
    scope = NS(
        request_id="input-1",
        logical_id="logical-1",
        input_default="Ada",
        input_prompt_attempted=True,
        input_delivery=delivery,
    )
    request = NS(
        is_input=True,
        request_id="input-1",
        action_nonce=None,
        obs_start=1.0,
        obs_target="typed",
        received_action=dict(text="Secret"),
        state="resolving",
        input_delivery=delivery,
        poll_scope=scope,
        preparation_failures=(None, 0),
    )
    runtime = NS(_vnf_synthetic_input_req="input-1" if synthetic else None)

    def entry(fn, *args, **kwargs):
        if fn.__name__ == "_vnf_checked_observation_preparation":
            return None
        return fn(*args, **kwargs)

    ns = load_shim_functions(
        "_vnf_finish_observation",
        "_vnf_retire_faulted_input",
        "_vnf_report_input_delivery",
        "_vnf_reoffer_native_input",
        namespace={
            "_vnf_request": request,
            "_vnf_runtime": runtime,
            "_vnf_engine_entry": entry,
            "_VNFRequestState": NS(POLLING="polling"),
            "_vnf_capture_input_privacy": lambda _delivery, scope=None, widget=None: None,
            "_vnf_client": NS(push_event_sync=events.append, cancel_request_retry=cancelled.append),
            "_vnf_clear_active_request": lambda: cleared.append(True),
            "renpy": NS(exports=NS(restart_interaction=lambda: restarts.append(True))),
            "_vnf_time": time,
        },
    )
    ns["_vnf_engine_entry"] = entry
    for _ in range(5):
        ns["_vnf_finish_observation"]()
    return events, request, scope, runtime, cancelled, restarts, cleared


def shim_ast_parents(tree):
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def shim_ast_owner(node, parents):
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef):
            return node.name
    return None


def shim_ast_calls(tree, name):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    ]


SHIM_TRAMPOLINES = ("_vnf_engine_entry", "report_guarded")
_SHIM_LIST_BUILDERS = ("list", "_VNF_NATIVE_LIST_TYPE")
_SHIM_DICT_BUILDERS = ("dict", "_VNF_NATIVE_DICT_TYPE", "_vnf_refusal", "_vnf_receipt")


class ShimReasonFlow:
    def __init__(self, tree):
        self.tree = tree
        self.parents = shim_ast_parents(tree)
        self.functions, self.calls, self.attributes = {}, {}, {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                self.functions.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.calls.setdefault(node.func.id, []).append(node)
                if node.func.id in SHIM_TRAMPOLINES and node.args and isinstance(node.args[0], ast.Name):
                    self.calls.setdefault(node.args[0].id, []).append(node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and getattr(target.value, "id", None) == "_vnf_runtime":
                        self.attributes.setdefault(target.attr, []).append(node)
        self.unresolved = set()

    def owner(self, node):
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, (ast.FunctionDef, ast.Lambda)):
                return node
        return None

    def local(self, ident, scope):
        if scope is None:
            return False
        args = scope.args
        if ident in [arg.arg for arg in args.args + args.kwonlyargs]:
            return True
        return any(
            isinstance(node, ast.Assign) and any(getattr(t, "id", None) == ident for t in node.targets)
            for node in self.own_nodes(scope)
        )

    def miss(self, scope, text):
        self.unresolved.add((getattr(scope, "name", "<lambda>"), text))
        return set()

    @staticmethod
    def own_nodes(function):
        work = list(function.body) if isinstance(function.body, list) else [function.body]
        while work:
            node = work.pop()
            yield node
            if not isinstance(node, (ast.FunctionDef, ast.Lambda, ast.ClassDef)):
                work.extend(ast.iter_child_nodes(node))

    def resolve(self, expr, scope, seen=frozenset(), key=None):
        if isinstance(expr, ast.IfExp):
            return self.resolve(expr.body, scope, seen, key) | self.resolve(expr.orelse, scope, seen, key)
        if isinstance(expr, ast.BoolOp):
            values = set()
            for value in expr.values:
                values |= self.resolve(value, scope, seen, key)
            return values
        if isinstance(expr, ast.Constant):
            if expr.value is None:
                return set() if key is not None else {None}
            if key is None and isinstance(expr.value, str):
                return {expr.value}
        elif isinstance(expr, ast.Name):
            return self.name(expr.id, scope, seen, key)
        elif isinstance(expr, ast.Attribute) and getattr(expr.value, "id", None) == "_vnf_runtime" and key is None:
            values = set()
            for node in self.attributes.get(expr.attr, ()):
                values |= self.resolve(node.value, self.owner(node), seen)
            if values:
                return values
        elif isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant) and key is None:
            return self.resolve(expr.value, scope, seen, expr.slice.value)
        elif isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            name = expr.func.id
            if key is not None and (name in _SHIM_LIST_BUILDERS or (isinstance(key, int) and name in _SHIM_DICT_BUILDERS)):
                return set()
            if isinstance(key, str) and name in _SHIM_DICT_BUILDERS:
                for kw in expr.keywords:
                    if kw.arg == key:
                        return self.resolve(kw.value, scope, seen)
                spread = [kw.value for kw in expr.keywords if kw.arg is None]
                values = set()
                for value in spread:
                    values |= self.resolve(value, scope, seen, key)
                return values
            if name in self.functions:
                marker = ("return", name, key)
                return set() if marker in seen else self.returns(name, None, seen | {marker}, key)
        elif isinstance(expr, ast.List) and isinstance(key, str):
            return set()
        elif isinstance(expr, (ast.List, ast.Tuple)) and isinstance(key, int):
            return self.resolve(expr.elts[key], scope, seen) if key < len(expr.elts) else set()
        elif isinstance(expr, ast.Dict) and isinstance(key, str):
            for name, value in zip(expr.keys, expr.values):
                if isinstance(name, ast.Constant) and name.value == key:
                    return self.resolve(value, scope, seen)
            return set()
        return self.miss(scope, ast.unparse(expr) + ("" if key is None else "[{!r}]".format(key)))

    def returns(self, name, index, seen, key=None):
        values = set()
        for function in self.functions.get(name, ()):
            for node in self.own_nodes(function):
                if isinstance(node, ast.Return) and node.value is not None:
                    if index is None:
                        values |= self.resolve(node.value, function, seen, key)
                    elif not (isinstance(node.value, ast.Constant) and node.value.value is None):
                        values |= self.unpack(node.value, index, function, seen, key)
        return values

    def unpack(self, value, index, scope, seen, key):
        if isinstance(value, ast.IfExp):
            return self.unpack(value.body, index, scope, seen, key) | self.unpack(value.orelse, index, scope, seen, key)
        if isinstance(value, ast.Tuple):
            return self.resolve(value.elts[index], scope, seen, key)
        if isinstance(value, ast.Name) and key is None:
            return self.name(value.id, scope, seen, index)
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in self.functions:
            return self.returns(value.func.id, index, seen, key)
        return self.miss(scope, ast.unparse(value) + "[{}]".format(index))

    def name(self, ident, scope, seen, key):
        while scope is not None:
            marker = (id(scope), ident, key)
            if marker in seen:
                return set()
            seen = seen | {marker}
            assigned, values = False, set()
            for node in self.own_nodes(scope):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == ident:
                            assigned = True
                            values |= self.resolve(node.value, scope, seen, key)
                        elif isinstance(target, ast.Tuple):
                            for index, element in enumerate(target.elts):
                                if isinstance(element, ast.Name) and element.id == ident:
                                    assigned = True
                                    values |= self.unpack(node.value, index, scope, seen, key)
                        elif (
                            isinstance(target, ast.Subscript)
                            and getattr(target.value, "id", None) == ident
                            and isinstance(key, str)
                            and getattr(target.slice, "value", None) == key
                        ):
                            values |= self.resolve(node.value, scope, seen)
                elif isinstance(node, (ast.AugAssign, ast.For, ast.With, ast.ExceptHandler)):
                    targets = [getattr(node, "target", None), getattr(node, "name", None)]
                    if ident in [getattr(target, "id", target) for target in targets]:
                        assigned = True
                        self.miss(scope, ident)
                elif isinstance(node, ast.Call) and key is not None:
                    method = node.func
                    if isinstance(method, ast.Attribute) and getattr(method.value, "id", None) == ident:
                        if isinstance(key, int) and method.attr in ("append", "insert") and node.args:
                            values |= self.resolve(node.args[-1], scope, seen)
                        elif method.attr in ("update", "setdefault", "extend", "__setitem__") and (
                            key in [kw.arg for kw in node.keywords]
                            or (node.args and not isinstance(node.args[0], ast.Constant))
                            or any(getattr(arg, "value", None) == key for arg in node.args)
                        ):
                            self.miss(scope, ast.unparse(node))
                    passed = [(pos, None) for pos, arg in enumerate(node.args) if getattr(arg, "id", None) == ident]
                    passed += [(None, kw.arg) for kw in node.keywords if kw.arg is not None and getattr(kw.value, "id", None) == ident]
                    for pos, kw_name in passed:
                        values |= self.filled(node, pos, kw_name, scope, seen, key)
            if isinstance(scope, ast.FunctionDef):
                names = [arg.arg for arg in scope.args.args]
                if ident in names:
                    if key is not None:
                        return values
                    return values | self.param(scope, names.index(ident), ident, seen)
                if ident in [arg.arg for arg in scope.args.kwonlyargs] or ident in (
                    getattr(scope.args.kwarg, "arg", None),
                    getattr(scope.args.vararg, "arg", None),
                ):
                    return values | self.miss(scope, ident)
            if assigned:
                return values
            scope = self.owner(scope)
        return self.miss(None, ident)

    def filled(self, call, position, keyword, scope, seen, key):
        name = getattr(call.func, "id", None)
        if name not in self.functions:
            if isinstance(key, int):
                return set()
            return self.miss(scope, ast.unparse(call))
        values = set()
        for function in self.functions[name]:
            names = [arg.arg for arg in function.args.args]
            param = keyword if keyword is not None else (names[position] if position < len(names) else None)
            if param in names:
                values |= self.name(param, function, seen, key)
        return values

    def param(self, function, index, ident, seen):
        names = [arg.arg for arg in function.args.args]
        defaults = function.args.defaults
        first_default = len(names) - len(defaults)
        default = defaults[index - first_default] if index >= first_default else None
        values = set()
        for node in ast.walk(self.tree):
            parent = self.parents.get(node)
            if (
                isinstance(node, ast.Name)
                and node.id == function.name
                and isinstance(node.ctx, ast.Load)
                and isinstance(parent, ast.Call)
                and node is not parent.func
                and not (getattr(parent.func, "id", None) in SHIM_TRAMPOLINES and parent.args[0] is node)
                and not self.local(node.id, self.owner(node))
            ):
                self.miss(self.owner(node), function.name + " passed as a value")
        for call in self.calls.get(function.name, ()):
            if getattr(call.func, "id", None) != function.name:
                trampoline = call
                call = ast.Call(func=call.args[0], args=call.args[1:], keywords=call.keywords)
                self.parents[call] = trampoline
            success = next((kw.value for kw in call.keywords if kw.arg == "success"), None)
            if success is None and "success" in names and len(call.args) > names.index("success"):
                success = call.args[names.index("success")]
            if isinstance(success, ast.Constant) and success.value is True:
                continue
            passed = next((kw.value for kw in call.keywords if kw.arg == ident), None)
            if passed is None and len(call.args) > index:
                passed = call.args[index]
            if passed is not None:
                values |= self.resolve(passed, self.owner(call), seen)
            elif any(kw.arg is None for kw in call.keywords) or any(isinstance(a, ast.Starred) for a in call.args):
                self.miss(self.owner(call), function.name + "(**spread)")
            else:
                values |= self.resolve(default, function, seen) if default is not None else {None}
        return values


_NVL_SCROLL_NAMES = {
    "_vnf_clock", "_vnf_is_viewport", "_vnf_choice_viewports", "_vnf_rebase_nvl_scroll",
    "_vnf_choice_scroll_live", "_vnf_choice_scroll_failed", "_vnf_choice_scroll_guard",
    "_vnf_choice_scroll_scope_current", "_vnf_choice_viewport_route", "_vnf_choice_viewport_route_matches",
    "_vnf_release_choice_scroll", "_vnf_choice_scroll_active", "_vnf_change_choice_scroll",
    "_VNFScrollState", "_vnf_find_nvl_viewport_adj", "_vnf_nvl_auto_scroll_tick",
    "_vnf_nvl_auto_scroll_tick_checked", "_vnf_engine_entry", "_vnf_nvl_scroll_in_progress",
    "_vnf_set_config_key", "_vnf_live_request_poll_scope", "_vnf_find_choice_scrollbar",
}
_NVL_OBSERVATION_NAMES = {
    "_VNFRequestState", "_VNFPreResolveState", "_vnf_begin_observation",
    "_vnf_observation_max_duration", "_vnf_observation_ready",
    "_vnf_find_choice_scrollbar", "_vnf_prescroll_to_choice", "_vnf_ensure_choice_visible",
    "_vnf_execute_observation", "_vnf_finish_observation", "_vnf_checked_observation_preparation",
    "_vnf_prepare_observation", "_vnf_fail_pre_resolve",
    "_vnf_clear_active_request", "_vnf_set_active_choice_request", "_vnf_set_active_input_request",
    "_vnf_menu_is_current", "_vnf_suspend_foreign_menu",
    "_vnf_menu_pointer_verdict", "_vnf_menu_pointer_targets",
    "_vnf_plan_choice", "_vnf_menu_entry_action", "_vnf_label_words", "_vnf_text_names_label", "_vnf_label_named_by", "_vnf_choice_action_parts", "_vnf_choice_action_facts",
    "_vnf_prepare_menu_choice", "_vnf_run_menu_choice", "_vnf_pointer_snapshot",
    "_vnf_choice_setup_apply", "_vnf_finish_choice_attempt",
    "_vnf_resolve_promoted_choice", "_vnf_resolve_widget_choice",
    "_vnf_resolve_captured_choice", "_vnf_resolve_legacy_choice",
    "_vnf_record_menu_completion", "_vnf_choice_action_kinds",
    "_vnf_observe_legacy_menu", "_vnf_choice_return_value",
    "_vnf_action_is_sensitive", "_vnf_button_is_sensitive",
    "_vnf_external_action_urls", "_vnf_binding_type_name", "_VNFExternalLinkReturned",
    "_vnf_is_sequence", "_vnf_is_list", "_vnf_is_displayable", "_vnf_displayable_children",
    "_vnf_masked_form", "_vnf_visual_input_masked",
    "_vnf_collect_button_actions", "_vnf_is_action_widget", "_vnf_pointer_target_verdict",
    "_vnf_input_type", "_vnf_slider_number", "_vnf_complete_click", "_vnf_release_mouse_claim",
    "_vnf_same_return_value", "_vnf_is_plain_value",
}


def nvl_choice_scroll_pipeline(version="7.5.2"):
    from native_focus_model import Render

    engine = dict(
        renpy=NS(
            object=NS(Object=object),
            display=NS(render=NS(redraw=lambda *a: None, invalidate=lambda *a: None)),
            exports=NS(restart_interaction=lambda: None),
        ),
        adj_registered={},
    )
    exec(compile(NVL_ADJ_SDK[version]["Adjustment"], NVL_ADJ_SDK[version]["path"], "exec"), engine)
    adjustment = engine["Adjustment"]
    clock = [100.0]
    vp = type("Viewport", (), {})()
    vp.yadjustment = adjustment(range=1000.0, value=1000, page=500.0)
    focus = NS(screen=NS(screen_name=("nvl",)), widget=vp)
    restarts = []
    player = NS(
        enabled=True, nvl_auto_scroll=True, nvl_auto_scroll_delay=4, nvl_auto_scroll_speed=20, reading_cps=35
    )
    ns = dict(
        _VNF_NATIVE_OBJECT_TYPE=object,
        vnf_player=player,
        _vnf_time=NS(time=lambda: clock[0]),
        _vnf_time_monotonic=lambda: clock[0],
        _vnf_elapsed_time=lambda: clock[0],
        _vnf_validate_setting=lambda _key, value, **_kw: value,
        _vnf_runtime=NS(),
        _vnf_request=NS(poll_scope=None, request_id=None, scroll_claim=None),
        _VNF_CONTROL_EXCEPTIONS=(),
        _vnf_text=str,
        _vnf_button_label=lambda button, *_args: "".join(button.children[0].text),
        _vnf_log=lambda *args: None,
        renpy=NS(
            display=NS(focus=NS(focus_list=[focus]), viewport=NS(Viewport=type(vp))),
            exports=NS(restart_interaction=lambda: restarts.append(clock[0])),
        ),
    )
    mod = parse_shim_python()
    exec_shim_nodes(
        [n for n in mod.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in (_NVL_SCROLL_NAMES | _NVL_OBSERVATION_NAMES)],
        ns,
    )
    ns["_vnf_scroll"] = ns["_VNFScrollState"]()
    context = [object()]
    ns["renpy"].game = NS(context=lambda: context[0], contexts=context)
    ns["renpy"].store = NS()
    screen = ns["renpy"].display.focus.focus_list[0].screen
    screen.widgets = {"owned_nvl_viewport": vp}
    ns["renpy"].display.focus.focus_list[0].x = None
    bar = type("Bar", (), {})()
    bar.adjustment = vp.yadjustment
    ns["renpy"].display.focus.focus_list += [NS(screen=screen, widget=bar, x=0, y=0, w=20, h=500)]
    ns["renpy"].display.focus.get_focused = lambda: None
    ns["renpy"].display.focus.old_max_default = 0
    ns["renpy"].config = NS(screen_width=1280, screen_height=720)
    ns["renpy"].display.render = NS(screen_render=Render())
    ns["_vnf_screen_input_snapshot"] = lambda: ([], set())
    ns["_vnf_focus_snapshot_is_current"] = lambda: True
    ns["_VNF_NATIVE_DICT_TYPE"], ns["_VNF_NATIVE_LIST_TYPE"], ns["_VNF_NATIVE_SET_TYPE"] = dict, list, set
    ns["_vnf_request"] = req = ns["_VNFRequestState"]()
    req.request_id = "owned-menu"
    req.value_map = {5: "selected-native-value"}
    ns["_vnf_runtime"] = NS(
        timeline_serial=1, active_menu_serial=1, _vnf_old_max_default=None, choice_outline_widget=None,
        action_binding_types={}, _vnf_choice_pre_resolve_steps={}, _vnf_choice_pre_sets={}, request_poll_owner=None,
    )
    ns["_vnf_preresolve"] = ns["_VNFPreResolveState"]()
    items = (("Selected choice", "selected-native-value"),)
    location = ("owned-nvl.rpy", 100)
    ns["_vnf_current_menu_context"] = [
        dict(
            req_id="owned-menu",
            value_map=dict(req.value_map),
            layout="custom",
            native_input=(1, 1, context[0], 1, (), None),
            frame=dict(items=items, location=location, legacy_rendered=False, sdk_renderer=True, resolved_by=None, index=None),
        )
    ]
    ns["_vnf_observe_legacy_menu"](items, location=location)
    ns["_vnf_shim_resolved_flag"] = [False]
    ns["_VNF_CONTROL_EXCEPTIONS"] = (type("Jump", (Exception,), {}),)
    ns["_vnf_EndInteraction"] = type("End", (Exception,), {})
    ns["_vnf_log"] = lambda *a: None
    ns["_vnf_choice_content_box"] = lambda _adj, _target: (600, 100)
    ns["_vnf_text"] = str
    ns["_vnf_receipt"] = lambda **kw: kw
    ns["_vnf_unblock_mouse"] = lambda: None
    ns["_vnf_move_mouse"] = lambda *a: None
    ns["_vnf_stop_request_acquisition"] = lambda: None
    ns["_vnf_retire_request_poll"] = lambda: None
    ns["_vnf_arm_request_poll"] = lambda: None
    ns["_vnf_request_poll_current"] = lambda _owner: False
    ns["_vnf_block_mouse"] = lambda: None
    ns["_vnf_report_pending_choice"] = lambda *a, **kw: None
    ns["_vnf_autoskip_request_blocker"] = lambda: None
    ns["_vnf_has_modal_overlay"] = lambda *a: None
    ns["_vnf_hidden_menu_indices"] = lambda *a: set()
    ns["_vnf_highlight_choice"] = lambda *a: None
    ns["_vnf_unwrap_choice_value"] = lambda value: value
    results, events = [], []
    ns["renpy"].exports.end_interaction = results.append
    ns["_vnf_client"] = NS(push_event=events.append, cancel_request_retry=lambda *a: None)
    vars(ns["vnf_player"]).update(
        debug=False, action_timeout=90, pre_resolve_enabled=False, allow_user_override=True,
        choice_delay_speed_scroll=0, choice_delay_offset_scroll=0.3,
        choice_delay_speed_no_scroll=0, choice_delay_offset_no_scroll=0.3,
    )
    ns["_vnf_nvl_auto_scroll_tick"]()
    ns["_vnf_nvl_scroll_in_progress"]()
    clock[0] += 80
    return NS(
        ns=ns, vp=vp, Adjustment=adjustment, clock=clock, context=context,
        screen=screen, bar=bar, results=results, events=events, restarts=restarts,
    )


def arm_nvl_choice(p):
    p.ns["_vnf_begin_observation"](5)
    p.ns["_vnf_request"].focus_applied = True


def scroll_nvl_choice(p):
    assert p.ns["_vnf_prescroll_to_choice"](5, 11, [])


def composite_source(button, location):
    button._location = None
    button._main = button.children[0]
    button._composite_parts = [button._main]
    button._main._location = location
    return button


def binding_revision_surface():
    e = modal_engine()
    sdk = install_sdk_actions(e.ns)
    effects = []

    def use(item):
        effects.append(item)

    root = e.add("inventory", label="Use")
    root.child.action = sdk.Function(use, "Potion")
    composite_source(root.child, ("owned-revision.rpy", 10))
    e.publish()
    return e, sdk, root, use, effects


class _LegacyNativeScreen(NS):
    def __init__(self, **fields):
        fields.setdefault("screen", NS())
        super().__init__(**fields)


def legacy_input_fixture(changed=False, synthetic=True):
    events, calls, store = [], [], {}
    widget = _Input(length=4, changed=(lambda value: store.update(name=value)) if changed else None)
    request = NS(
        request_id="name",
        is_input=True,
        action_nonce=None,
        value_map=None,
        poll_token=object(),
        input_delivery={"accepted": True, "submitted": False, "input_nonce": "once", "text": "Alexandra"},
    )

    class End(Exception):
        def __init__(self, value):
            self.value = value
            super().__init__(value)

    def end(value):
        calls.append(value)
        raise End(value)

    def clear():
        request.request_id = None
        request.is_input = False

    screen = _LegacyNativeScreen(modal=False, child=widget)
    ns = load_shim_functions(
        "_vnf_6x_input_event",
        "_vnf_finish_observation",
        "_vnf_constrain_input_text",
        "_vnf_show_input_text",
        "_vnf_find_input_widget",
        namespace={
            "_vnf_request": request,
            "_vnf_synthetic_input_req": "name" if synthetic else None,
            "vnf_player": NS(enabled=True),
            "_vnf_clear_active_request": clear,
            "_vnf_original_6x_input_event": lambda *args: calls.append("ordinary"),
            "_VNFRequestState": NS(RESOLVING="resolving"),
            "_vnf_has_modal_overlay": lambda *args: None,
            "_vnf_move_mouse": lambda *args: None,
            "_vnf_unblock_mouse": lambda: None,
            "_vnf_shim_resolved_flag": [False],
            "_vnf_EndInteraction": End,
            "_VNF_CONTROL_EXCEPTIONS": (),
            "_vnf_time": NS(time=lambda: 1),
            "_vnf_client": NS(push_event_sync=events.append, push_event=events.append),
            "_vnf_screen_input_tag": ["name_input"],
            "_vnf_filled_input_screen": [None],
            "_vnf_screen_input_key": [("input",)],
            "renpy": NS(
                display=NS(core=NS(IgnoreEvent=IgnoreEvent)),
                exports=NS(
                    end_interaction=end,
                    restart_interaction=lambda: None,
                    current_interact_type=lambda: "pause",
                    get_screen=lambda _tag, layer=None: screen,
                ),
            ),
        },
    )
    ns["renpy"].display.screen = getattr(ns["renpy"].display, "screen", NS(ScreenDisplayable=_LegacyNativeScreen))
    install_native_screen_context(ns, version="6.99.12")
    ns["_vnf_screen_input_context"][0] = ns["renpy"].game.context()
    ns["_vnf_screen_input_owner"][0] = screen
    return ns, request, widget, events, calls, store, End


def legacy_poll_fixture(kind="choice"):
    clock, events, released, starts = [100.0], [], [], []
    context = NS(current=object())
    config = NS(
        enabled=True, allow_user_override=False, action_timeout=2.0, shim_token="owned",
        bridge_url="http://127.0.0.1:9", poll_interval=0.01, command_poll_interval=0.01,
        fast_forward=False, turbo=False, debug=False,
    )
    critical = [False]
    client = NS(
        slot_id=1, _cfg=config, _closed=False, command_poll_timeout=2.0,
        has_pending_critical_events=lambda: critical[0],
        cancel_request_retry=lambda _req: None, push_event=events.append,
    )
    runtime = NS(
        active_menu_serial=1, timeline_serial=0, command_poll_epoch=object(),
        _vnf_old_max_default=None, _vnf_active_choices=None, _vnf_synthetic_input_req=None,
    )
    ns = load_shim_functions(
        "_vnf_set_active_choice_request", "_vnf_set_active_input_request",
        "_vnf_clear_active_request", "_vnf_periodic_action_poll", "_vnf_accept_input_action",
        "_vnf_begin_observation", "_vnf_poll_worker", "_vnf_command_poll_worker",
        "_vnf_6x_input_event",
        namespace=dict(
            vnf_player=config, _vnf_runtime=runtime, _vnf_client=client,
            _vnf_time_monotonic=lambda: clock[0], _vnf_time=NS(time=lambda: clock[0]),
            _vnf_is_renpy6=True, _vnf_block_mouse=lambda: None,
            _vnf_unblock_mouse=lambda: released.append(clock[0]),
            _vnf_preresolve=NS(reset=lambda: None), _vnf_current_menu_context=[None],
            renpy=NS(
                game=NS(context=lambda: context),
                display=NS(focus=NS(old_max_default=0)),
                exports=NS(restart_interaction=lambda: None),
            ),
        ),
    )
    exec(compile(ast.Module(body=shim_nodes(classes=("_VNFRequestState",)), type_ignores=[]), "<req-state>", "exec"), ns)
    ns["_vnf_request"] = ns["_VNFRequestState"]()
    ns["_vnf_start_poll_worker"] = lambda wkind: starts.append(wkind) or {"wake": threading.Event()}
    ns["_vnf_raw_poll_get"] = lambda *_a, **_kw: None
    ns["_vnf_report_pending_choice"] = lambda *args, **kw: None

    def activate(request_id, scope=None):
        if scope is None:
            scope = ns["_VNFRequestScope"]("input_request" if kind == "input" else "choice_request")
            scope.request_id = request_id
        if kind == "input":
            ns["_vnf_set_active_input_request"](request_id, scope=scope)
        else:
            ns["_vnf_current_menu_context"][0] = dict(
                req_id=request_id,
                scope=scope,
                native_input=(runtime.active_menu_serial, runtime.timeline_serial, context, 1),
            )
            ns["_vnf_set_active_choice_request"](
                request_id, {1: False, 2: 0}, choices=["First", "Second"], external_mode=True, scope=scope
            )
        return scope, runtime.request_poll_owner

    return ns, activate, clock, events, released, starts, critical, context


def request_mode_fixture(monkeypatch, kind="choice"):
    ns, activate, clock, events, _released, starts, _critical, context = legacy_poll_fixture(kind)
    mouse = MouseEvents((False, False, False))
    monkeypatch.setitem(
        sys.modules, "pygame_sdl2", NS(event=mouse, MOUSEMOTION=0, MOUSEBUTTONDOWN=1, MOUSEBUTTONUP=2)
    )
    exec_shim_nodes(shim_nodes("_vnf_set_config_key", "_vnf_block_mouse", "_vnf_unblock_mouse"), ns)
    ns["_vnf_start_poll_worker"] = lambda wkind: starts.append(wkind) or {"wake": threading.Event()}
    ns["_vnf_raw_poll_get"] = lambda *_a, **_kw: None
    ns["_vnf_validate_setting"] = lambda _key, value, **_kw: value
    for name in ("_vnf_refresh_dialogue_advance_preferences", "_vnf_restore_turbo", "_vnf_disable_fast_forward", "_vnf_pref_restore_all"):
        ns[name] = lambda: None
    scope, owner = activate("menu")
    return ns, activate, scope, owner, clock, events, mouse, context


def run_guard_choice_back_scenario(engine, back_args=None):
    class _GuardScreen(NS):
        pass

    screen = _GuardScreen(modal=False, tag="choice", layer="screens", phase=1, scope={}, screen=NS(sensitive=True))
    if engine != "6.99":
        screen.transient = True
    by_tag = {"choice": screen}
    story_context = NS(label_name="day1", current="x")
    renpy = NS(
        config=NS(layers=["screens"], top_layers=[]),
        display=NS(screen=NS(ScreenDisplayable=_GuardScreen, OLD=4, HIDE=3)),
        python=NS(py_eval=lambda expr, **_kw: expr),
        store=NS(main_menu=False, _last_say_what="Hello there."),
        exports=NS(
            get_screen=lambda tag, layer=None: by_tag.get(tag),
            current_interact_type=lambda: "menu",
            scene_lists=lambda: NS(layers={"screens": [NS(tag="choice", displayable=screen)]}),
            end_interaction=lambda _v: None,
            restart_interaction=lambda: None,
        ),
        context=lambda: NS(_menu=False),
        game=NS(context=lambda: story_context, contexts=[story_context]),
    )
    runtime = NS(
        timeline_serial=0, active_menu_serial=1, _vnf_active_call_screen_name=None,
        pause_scopes=[], native_command_pending=None, _vnf_native_action_queue=None,
        _vnf_auto_advance_active=True, _vnf_auto_advance_last_what="Hello there.",
        _vnf_auto_advance_say_time=0.0, _vnf_last_shim_action_time=None,
        _vnf_current_interactions=[dict(screen="map", disabled=False)],
        say_owner=dict(serial=1, context=story_context, text="Hello there.", interactive=True, shown=True, shown_serial=1, started=0),
    )
    events, back_actions = [], []
    ns = dict(
        _vnf_is_renpy6=engine == "6.99",
        renpy=renpy,
        vnf_player=NS(enabled=True, debug=False, auto_advance=True, auto_advance_delay=0, reading_cps=0, text_cps=0, post_reveal_hold=0),
        _vnf_runtime=runtime,
        _vnf_request=NS(request_id="r1", is_input=False),
        _vnf_current_menu_context=[dict(req_id="r1", native_input=(1, 0, story_context, 1, (), None))],
        _vnf_autoskip=NS(pause_reasons=[], resolve_native_input=None),
        _vnf_overlay_screens=set(),
        _vnf_passive_overlay_screens=set(),
        _VNF_VISIBLE_SCRAPE_SKIP={"say", "choice", "ctc", "notify", "skip_indicator", "_", "quick_menu", "text_input"},
        _vnf_tb_module=traceback,
        _VNF_NATIVE_DICT_TYPE=dict,
        Return=Return,
        Hide=lambda tag, _layer=None: ("Hide", tag),
        _vnf_client=NS(push_event=events.append),
        _vnf_receipt=lambda **kw: dict(type="command_result", **kw),
        _vnf_text=str,
        _vnf_queue_back_action=lambda action, _args, **kw: back_actions.append((repr(action), kw)),
        _vnf_effective_dialogue_advance_mode=lambda: "external",
        _vnf_pref_sync_auto_advance=lambda: None,
        _vnf_refresh_transform_pause_reasons=lambda: False,
        _vnf_auto_advanced_flag=[False],
        _vnf_EndInteraction=Exception,
        _VNF_CONTROL_EXCEPTIONS=(),
        _vnf_time=time,
        _vnf_time_module=time,
    )
    names = [
        "_vnf_story_advance_block_reason", "_vnf_has_transient_custom_screen",
        "_vnf_has_modal_overlay", "_vnf_is_generic_game_menu_showing",
        "_vnf_get_showing_screens", "_vnf_cmd_back", "_vnf_periodic_auto_advance",
        "_vnf_game_allows_rewind", "_vnf_title_showing", "_vnf_interaction_owner",
    ]
    f = load_shim_functions(*names, namespace=ns)
    f["_vnf_queue_back_action"] = ns["_vnf_queue_back_action"]
    f["_vnf_cmd_back"]("back", back_args or {"nonce": "b1"})
    if back_actions:
        return "queued %s %s" % back_actions[0]
    ev = events[-1]
    return "refused%s: %s" % (" [nothing_to_close]" if ev.get("nothing_to_close") else "", ev.get("error"))


# ---------------------------------------------------------------------------
# Decoupled shim helpers formerly imported from active test_*.py suites
# ---------------------------------------------------------------------------

LOAD_TRACE_RESUME = {
    "type": "game_resumed",
    "reason": "load",
    "timestamp": 0.0,
    "restore_id": "restore-1",
    "command_nonce": "load-1",
}
LOAD_TRACE_APPLIED = {
    "type": "command_result",
    "command": "load",
    "nonce": "load-1",
    "success": True,
    "slot": "1-checkpoint",
    "restore_id": "restore-1",
    "presentation_ready": False,
    "execution_pending": False,
}


def queued_act(state, nonce="one"):
    command = {
        "name": "act",
        "args": {"index": 1},
        "nonce": nonce,
        "reset_generation": state.reset_generation,
    }
    ok, message, _ack = state.submit_command_with_ack(command)
    assert ok, message
    return command


def sdk_fixture(engine):
    """Exact-class SDK fixture row for an engine: Curry up to 7.4, Partial from 7.5."""
    return "6.99.12" if engine < "7.5" else "7.5.2" if engine.startswith("7") else "8.5.2"


def decision_timer(engine, mode="hold", kind="menu"):
    p = native_timer(engine)
    context = object()
    p.renpy.game.context = lambda: context
    runtime = NS(
        timeline_serial=1,
        timer_clocks=None,
        rewind_interact_scope={"kind": kind, "context": context},
    )
    player = NS(enabled=True, timed_choices=mode)
    events, faults = [], []
    ns = load_shim_functions(
        "_vnf_wrap_timer_event",
        "_vnf_wrap_timer_render",
        "_vnf_autoskip_ready",
        namespace={
            "renpy": p.renpy,
            "_vnf_runtime": runtime,
            "vnf_player": player,
            "_vnf_uuid_module": uuid,
            "_vnf_client": NS(push_event=events.append),
            "_vnf_log": faults.append,
        },
    )
    owners = {
        "menu": kind == "menu",
        "called_screen": kind == "screen",
        "input_screen": kind == "input",
        "request": None,
        "confirmation_screen": False,
    }
    ns["_vnf_interaction_owner"] = lambda: owners
    ns["_vnf_timer_descriptions"] = {}
    runtime.key_event_frame = (p.timer, context, runtime.timeline_serial)
    event = ns["_vnf_wrap_timer_event"](type(p.timer).event)
    render = ns["_vnf_wrap_timer_render"](type(p.timer).render)
    return NS(
        p=p,
        ns=ns,
        runtime=runtime,
        player=player,
        context=context,
        owners=owners,
        events=events,
        faults=faults,
        render=lambda st: render(p.timer, 800, 600, st, st),
        tick=lambda st: event(p.timer, p.event, 0, 0, st),
    )


def alternate_scenario():
    e = modal_engine()
    scrape_fn = install_scraper(e)
    root = e.add("panel", label="Item")

    class _AltReturn:
        def __init__(self, value):
            self.value = value

        def __call__(self):
            e.calls.append(self.value)
            return self.value

    e.ns["_vnf_runtime"].action_binding_types[(False, id(_AltReturn))] = (_AltReturn, "Return")
    root.child.alternate = _AltReturn("inspect")
    e.ns["renpy"].exports.play = lambda sound: e.calls.append(("sound", sound)) if sound else None
    e.ns["renpy"].end_interaction = e.p.ends.append

    def publish():
        scrape_fn()
        return format_state_text(build_state_data(e.p.bridge.get_state()), fmt="json")["controls"]

    return e, root, _AltReturn, publish


def _nvl_occurrence_env():
    pushed: list[dict] = []
    occurrences: list[tuple[str | None, str, str | None]] = []
    renpy = types.SimpleNamespace(
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(filter_text_tags=lambda value, allow=None: value)
        ),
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
            "_vnf_stringify": lambda value: None if value is None else str(value),
            "_vnf_character_display_name_state": lambda who: (
                ("ARIA>", True)
                if who == "aria_nvl"
                else (getattr(who, "name", None), True)
                if who is not None
                else (None, True)
            ),
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_client": types.SimpleNamespace(push_event=pushed.append),
        },
    )
    return ns, pushed, occurrences


class _FakeMenuNode:
    """Stand-in for renpy.ast.Menu."""


class _FakeSayNode:
    """Stand-in for renpy.ast.Say."""


class _FakeCharacter:
    def __init__(self, name, kind=None):
        self.name = name
        self.mode = kind or "adv"
        self.display_args = {"type": "nvl" if kind == "nvl" else "say"}


def _character_callback_env(
    node,
    last_say_who,
    last_say_what,
    characters=None,
    mode="adv",
    string_types=str,
    return_state=False,
    prepublished=None,
    engine_version=(7, 5, 2),
    note_nvl_callback=None,
):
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
            script=types.SimpleNamespace(lookup=lambda _name: state.node),
            preferences=types.SimpleNamespace(afm_enable=False),
        ),
        store=store,
        python=types.SimpleNamespace(py_eval=lambda expr: characters[expr]),
        substitutions=types.SimpleNamespace(substitute=lambda raw: (raw, True)),
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(filter_text_tags=lambda value, allow=None: value)
        ),
    )
    namespace = {
        "renpy": renpy,
        "_vnf_renpy_version": engine_version,
        "basestring": string_types,
        "vnf_player": types.SimpleNamespace(enabled=True, dialogue_dedup=True),
        "_vnf_get_last_say": lambda: (state.last_say_who, state.last_say_what),
        "_vnf_resolve_display_name_expr": lambda value: value,
        "_vnf_substitute": lambda value: value,
        "_vnf_log": lambda *a, **kw: None,
        "_vnf_client": types.SimpleNamespace(push_event=pushed.append),
        "_vnf_time": time,
        "_vnf_mouse": types.SimpleNamespace(is_user_active=lambda: False),
        "_vnf_last_shim_action_time": time.time(),
        "_vnf_auto_advanced_flag": [False],
        "_vnf_last_dialogue_push": [None, None, 0.0],
        "_vnf_pending_menu_caption": pending_menu_caption,
        "_vnf_last_scrape_text_pairs": [],
        "_vnf_prompt_bodies_shown": [],
        "_vnf_last_visible_scrape_hash": None,
        "last_say_text": None,
        "_vnf_note_nvl_callback_event": (
            note_nvl_callback
            or (lambda event, speaker_source=None: state.nvl_occurrences.append((event.copy(), speaker_source)))
        ),
        "_vnf_nvl_prepublished_callbacks": prepublished if prepublished is not None else [],
        "_vnf_nvl_event_key": lambda event: (event.get("character"), event["text"]),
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
    state.attach_pending_menu_caption = ns["_vnf_attach_pending_menu_caption"]
    state.commit_pending_menu_caption = ns["_vnf_commit_pending_menu_caption"]
    state.flush_pending_menu_caption = ns["_vnf_flush_pending_menu_caption"]
    if return_state:
        return ns["_vnf_character_callback"], pushed, state
    return ns["_vnf_character_callback"], pushed


def _launch_file_namespace(gamedir):
    import shim_loader
    import traceback as tb_mod

    shim_path = shim_loader.SHIM
    source = shim_path.read_text(encoding="utf-8")
    start = source.index("    _VNF_LAUNCH_FILE_NAME")
    end = source.index("    # Inventory/Stats Capture", start)
    sliced = textwrap.dedent(source[start:end])

    class _RevertableDict(dict):
        pass

    class _RevertableList(list):
        pass

    namespace = {
        "_vnf_os_module": os,
        "_vnf_json_module": json,
        "_vnf_time_module": time,
        "_vnf_tb_module": tb_mod,
        "basestring": str,
        "dict": _RevertableDict,
        "list": _RevertableList,
        "renpy": types.SimpleNamespace(config=types.SimpleNamespace(gamedir=str(gamedir))),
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
    path = gamedir / "vnflight_launch.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _set_launch_env(monkeypatch, bridge, token, save):
    monkeypatch.setenv("VNFLIGHT_ENABLED", "1")
    monkeypatch.setenv("VNFLIGHT_BRIDGE_URL", bridge)
    monkeypatch.setenv("VNFLIGHT_SHIM_TOKEN", token)
    monkeypatch.setenv("VNFLIGHT_SAVE_SLOT", save)


def _run_cmd_back(
    *,
    called_screen=None,
    modal=None,
    generic_game_menu=False,
    screens=(),
    registered=(),
    passive=(),
    panel_lookup=None,
    rewind=True,
):
    events = []
    ns = load_shim_functions(
        "_vnf_cmd_back",
        namespace={
            "_vnf_native_action_queue": None,
            "_vnf_queue_back_action": lambda action, _args, **kw: events.append(dict(queued=action, **kw)),
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_get_showing_screens": lambda: screens,
            "_vnf_overlay_screens": set(registered),
            "_vnf_passive_overlay_screens": set(passive),
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(get_screen=panel_lookup or dict(screens).get)
            ),
            "_vnf_has_modal_overlay": lambda: modal,
            "_vnf_has_transient_custom_screen": lambda: called_screen,
            "_vnf_is_generic_game_menu_showing": lambda **_kwargs: generic_game_menu,
            "_vnf_current_menu_context": [None],
            "_vnf_game_allows_rewind": lambda: rewind,
            "_vnf_text": lambda v, default="": str(v),
            "Return": lambda *a, **k: ("Return", a, k),
            "Hide": lambda *a, **k: ("Hide", a, k),
        },
    )
    ns["_vnf_cmd_back"]("back", {})
    return events

# ---- Additional pure shim spec helpers (visual capture, key routing, pause prompts, command dispatch) ----

def visual_capture_draw(ns):
    return ns["_vnf_visual_selected_after_draw"](None)


def postrender_environment():
    frames = []
    iface = types.SimpleNamespace(
        started=True,
        surftree="old",
        fullscreen_video=False,
        frame_times=[],
        first_frame=True,
        after_first_frame=lambda: None,
    )
    context = object()
    renpy = types.SimpleNamespace(
        game=types.SimpleNamespace(interface=iface, context=lambda: context),
        display=types.SimpleNamespace(interface=iface),
        get_screen=lambda name: None,
        redraw=lambda root, delay: None,
    )
    player = types.SimpleNamespace(enabled=True, screenshot_enabled=True, screenshot_on="both", debug=False)
    runtime = types.SimpleNamespace(
        _vnf_screenshot_pending=None,
        _vnf_screenshot_capture_active=False,
        key_event_frame=None,
        timeline_serial=1,
    )
    ns = load_shim_functions(
        "_vnf_request_screenshot",
        "_vnf_screenshot_after_draw",
        "_vnf_wrap_screenshot_draw",
        "_vnf_screenshot_interact_callback",
        namespace=dict(
            renpy=renpy,
            vnf_player=player,
            _vnf_runtime=runtime,
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_visual_live_screens=lambda: [],
            _vnf_capture_screenshot=lambda: frames.append(iface.surftree),
        ),
    )
    return ns, iface, frames


def visual_settling_transform(ns, alpha=0):
    node = types.SimpleNamespace(state=types.SimpleNamespace(alpha=alpha), slow=False, children=[])
    ns["_vnf_is_displayable"] = lambda n, kind: kind == "Transform" and hasattr(n, "state")
    ns["_vnf_displayable_children"] = lambda n: getattr(n, "children", [])
    return node


def visual_settling_scene():
    ns, iface, _ = postrender_environment()
    now, captures, screens = [0.0], [], {}
    ns["vnf_player"].see_visuals = True
    ns["_vnf_clock"] = lambda: now[0]
    ns["_vnf_client"] = types.SimpleNamespace(_visual_last_context=(1, 1))
    ns["renpy"].get_screen = screens.get
    ns["_vnf_visual_live_screens"] = lambda: list(screens.items())
    ns["_vnf_capture_screenshot"] = lambda **kw: captures.append(kw) or True
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"])]
    return ns, iface, now, captures, screens


class OwnedLiveScreen:
    """Synthetic stand-in for the engine's ScreenDisplayable."""

    def __init__(self, *children, phase=1):
        self.children, self.phase = list(children), phase


def visual_live_scene():
    ns, iface, _ = postrender_environment()
    now, captures, shown = [0.0], [], []
    renpy = ns["renpy"]
    renpy.config = types.SimpleNamespace(layers=["master", "screens"], top_layers=["overlay"])
    renpy.display.screen = types.SimpleNamespace(ScreenDisplayable=OwnedLiveScreen, OLD=0, HIDE=2)
    renpy.exports = types.SimpleNamespace(
        scene_lists=lambda: types.SimpleNamespace(
            layers={
                "master": [],
                "overlay": [],
                "screens": [types.SimpleNamespace(tag=tag, displayable=root) for tag, root in shown],
            }
        )
    )
    real = load_shim_functions("_vnf_visual_live_screens")["_vnf_visual_live_screens"]
    ns["_vnf_visual_live_screens"] = types.FunctionType(real.__code__, ns)
    ns["vnf_player"].see_visuals = True
    ns["_vnf_clock"] = lambda: now[0]
    ns["_vnf_client"] = types.SimpleNamespace(_visual_last_context=(1, 1))
    ns["_vnf_visual_screens"] = {}
    ns["_VNF_VISIBLE_SCRAPE_SKIP"] = {"say", "choice", "quick_menu"}
    ns["_vnf_slow_text_ids"] = lambda root: []
    ns["_vnf_runtime"].key_event_frame = (object(), None, 1)
    visual_settling_transform(ns)
    ns["_vnf_capture_screenshot"] = lambda **kw: captures.append((now[0], kw)) or True
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_screenshot_after_draw"](iface)
    assert [kw for _, kw in captures] == [dict(triggers=["scene_change"])]
    return ns, iface, now, captures, shown


def visual_screenshot_outbox(mb=1):
    tree = parse_shim_python()
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VNFBridgeClient")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_queue_screenshot")
    native = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_vnf_native_str")
    ns = exec_shim_nodes([native, method], dict(_vnf_event=threading.Event))
    client = types.SimpleNamespace(
        _screenshot_outbox_condition=threading.Condition(),
        _screenshot_source_serial=0,
        _source_id="shim",
        _screenshot_source_id="captures",
        _screenshot_outbox=[],
        _cfg=types.SimpleNamespace(screenshot_outbox_mb=mb),
    )
    return client, lambda data: ns["_queue_screenshot"](client, "/event", data)


def visual_outbox_images(client):
    return [item["data"]["image"][:16] for item in client._screenshot_outbox]


class KeyRouteMultiBox:
    def __init__(self, *children, reverse=False, layer=False):
        self.children = list(children)
        self.offsets = [(0, 0)] * len(children)
        self.start_times = [None] * len(children)
        self.first = False
        self.layer_name = None
        self.layers = {"screens": self} if layer else None
        self.style = types.SimpleNamespace(order_reverse=reverse)

    def event(self, *args):
        raise AssertionError("prediction called event")


class KeyRouteScreenDisplayable:
    def __init__(self, child, modal=False, sensitive=True):
        self.child, self.modal = child, modal
        self.screen = types.SimpleNamespace(sensitive=sensitive)
        self.phase = 1

    def event(self, *args):
        raise AssertionError("prediction called screen")


class KeyRouteKeymap:
    def __init__(self, capture=True):
        self.keymap = {"i": object()}
        self.capture = capture

    def event(self, *args):
        raise AssertionError("prediction dispatched")


class KeyRouteTimer:
    def __init__(self, next_event, started=True):
        class TimerState:
            pass

        self.state = TimerState()
        self.state.next_event, self.state.started = next_event, started

    def event(self, *args):
        raise AssertionError("prediction ran timer")


class KeyRouteText:
    def __init__(self, callback=None, embedded=()):
        self.slow_done, self.displayable_offsets = callback, embedded

    def event(self, *args):
        raise AssertionError("prediction ran text")


KEY_MATCHER_VERSIONS = ("6.99.12", "7.5.2", "8.5.2")
_KEY_MATCHER_FIXTURES = json.loads((FIXTURES_DIR / "engine_key_matchers.json").read_text(encoding="utf-8"))["engines"]


def key_descriptor_setup(version="8.5.2"):
    def no_effect(*args, **kwargs):
        raise AssertionError("prediction must not run an event/prelude callback")

    pg = types.SimpleNamespace(
        KEYDOWN=2,
        KEYUP=3,
        MOUSEBUTTONDOWN=4,
        MOUSEBUTTONUP=5,
        KMOD_ALT=0x300,
        KMOD_META=0xC00,
        KMOD_CTRL=0xC0,
        KMOD_SHIFT=3,
        KMOD_CAPS=0x2000,
        KMOD_NUM=0x1000,
    )
    for char in "abcdefghijklmnopqrstuvwxyz0123456789":
        setattr(pg, "K_" + char, ord(char))
    pg.K_SEMICOLON = ord(";")
    for name, code in (
        ("RETURN", 13),
        ("SPACE", 32),
        ("ESCAPE", 27),
        ("TAB", 9),
        ("COLON", 58),
        ("KP_ENTER", 0x40000058),
        ("F1", 0x4000003A),
        ("UP", 0x40000052),
        ("LSHIFT", 0x400000E1),
        ("CAPSLOCK", 0x40000039),
    ):
        setattr(pg, "K_" + name, code)
    pg.constants = pg
    pg.event = types.SimpleNamespace(Event=lambda typ, **fields: types.SimpleNamespace(type=typ, **fields), post=no_effect)
    behavior = types.SimpleNamespace(pygame=pg, event_cache={}, skipping=no_effect)
    context = object()
    renpy = types.SimpleNamespace(
        config=types.SimpleNamespace(keymap={"game_menu": ["K_q"]}, default_keymap={}, key_aliases={}, developer=False),
        macintosh=False,
        game=types.SimpleNamespace(context=lambda: context),
        display=types.SimpleNamespace(
            behavior=behavior,
            interface=types.SimpleNamespace(event_time=100, restart_interaction=False, touch=False),
            screen=types.SimpleNamespace(OLD=4, HIDE=3),
            emulator=types.SimpleNamespace(emulator=no_effect),
            controller=types.SimpleNamespace(event=no_effect),
            focus=types.SimpleNamespace(mouse_handler=no_effect, get_focused=lambda: None),
        ),
    )
    compiled = {"renpy": renpy, "pygame": pg}
    exec(_KEY_MATCHER_FIXTURES[version]["compile_event"], compiled)
    behavior.compile_event = compiled["compile_event"]
    ns = load_shim_functions("_vnf_key_consumer_checked", namespace={"renpy": renpy})
    ns["vnf_player"] = types.SimpleNamespace(enabled=True)
    runtime = ns["_vnf_runtime"]
    runtime.key_route_types = {
        id(cls): (cls, alias, ns["_vnf_key_function"](cls.event))
        for cls, alias in (
            (KeyRouteMultiBox, "MultiBox"),
            (KeyRouteScreenDisplayable, "ScreenDisplayable"),
            (KeyRouteKeymap, "Keymap"),
            (KeyRouteTimer, "Timer"),
        )
    }
    runtime.key_matchers = {}
    runtime.timeline_serial = 4
    runtime.key_route_functions = ()
    runtime.key_route_prelude = (
        no_effect,
        no_effect,
        no_effect,
        no_effect,
        (None, None),
        frozenset(renpy.config.keymap),
    )

    def frame(*widgets):
        owner = KeyRouteScreenDisplayable(KeyRouteMultiBox(*widgets))
        root = KeyRouteMultiBox(owner, layer=True)
        root.start_times = [90]
        runtime.key_event_frame = root, context, 4
        return owner

    def key(binding):
        widget = KeyRouteKeymap()
        widget.keymap = {binding: object()}
        return widget

    return types.SimpleNamespace(
        ns=ns,
        pg=pg,
        renpy=renpy,
        runtime=runtime,
        frame=frame,
        key=key,
        event=ns["_vnf_key_event"],
        match=ns["_vnf_key_match"],
        consumer=ns["_vnf_key_consumer"],
    )


_DISPATCH_HELPER_NAMES = (
    "_vnf_is_mapping",
    "_vnf_add_command_handler",
    "_vnf_command_refusal",
    "_vnf_flow_command_refusal",
    "_vnf_receipt",
    "_vnf_remember_command_result",
    "_vnf_buffer_polled_command",
    "_vnf_reject_stale_polled_command",
    "_vnf_execute_pending_command",
)


def shim_command_dispatcher(publish, *extra, **namespace):
    runtime = types.ModuleType("shim_dispatch_runtime")
    runtime.command_result_cache, runtime.command_result_order = {}, []
    runtime.command_result_lock = threading.RLock()
    runtime.command_poll_epoch = object()
    runtime.native_command_pending = runtime._vnf_back_pending = None
    runtime._vnf_native_action_queue = None
    runtime.resync_read = None
    runtime.timeline_serial = 1
    client = types.SimpleNamespace(
        push_event_sync=publish,
        push_event=lambda event, **kw: publish(event),
        has_pending_critical_events=lambda: False,
    )
    base = dict(
        _VNF_NATIVE_DICT_TYPE=dict,
        _VNF_NATIVE_LIST_TYPE=list,
        _vnf_runtime=runtime,
        _vnf_pending_command_box=[None],
        _vnf_command_result_cache=runtime.command_result_cache,
        _vnf_command_result_order=runtime.command_result_order,
        _vnf_client=client,
        vnf_player=types.SimpleNamespace(enabled=True, allow_user_override=True),
        _vnf_command_handlers={},
        _vnf_command_capabilities={},
        _vnf_command_causal_boundaries={},
        _vnf_flow_rules={},
        _vnf_log=lambda *args: None,
        _vnf_text=lambda value, *args: str(value),
        _VNF_CONTROL_EXCEPTIONS=(),
    )
    base.update(namespace)
    ns = load_shim_functions(*(_DISPATCH_HELPER_NAMES + extra), namespace=base)
    ns["_vnf_remember_command_result"] = load_shim_functions(
        "_vnf_remember_command_result", namespace=ns
    )["_vnf_remember_command_result"]
    return ns, runtime, client


def run_dispatched_shim_command(ns, runtime, name, nonce, args=None):
    command = dict(name=name, nonce=nonce, args=dict(args or {}))
    assert ns["_vnf_buffer_polled_command"](command, runtime.command_poll_epoch)
    ns["_vnf_execute_pending_command"]()


def install_shim_resync_fixture(ns):
    ctx = ns["_vnf_current_menu_context"][0]
    ctx.update(
        value_map={1: False, 2: 0},
        choices=["First", "Second"],
        req_kwargs=dict(choices=["First", "Second"]),
    )
    ns["_vnf_client"]._get = lambda path: {"pending": None}
    ns["_vnf_client"].push_request = lambda kind, **kw: "new"
    ns["_vnf_observe_rollback_resume"] = lambda: None
    ns["_vnf_pending_vis_check"] = [None]
    ns["_vnf_deferred_choice"] = [None]
    ns["_vnf_log"] = lambda *args: None
    names = ("_vnf_publish_request", "_vnf_cmd_resync", "_vnf_finish_resync_read", "_vnf_set_config_key")
    exec(
        compile(
            ast.Module(body=[function_node(parse_shim_python(), name) for name in names], type_ignores=[]),
            "<resync-recovery>",
            "exec",
        ),
        ns,
    )
    ns["_vnf_validate_setting"] = lambda key, value, **kwargs: value
    for name in (
        "_vnf_restore_turbo",
        "_vnf_disable_fast_forward",
        "_vnf_pref_restore_all",
        "_vnf_refresh_dialogue_advance_preferences",
    ):
        ns[name] = lambda: None
    return ctx


PAUSE_HUD = ("Owned gold 12", True)


class PauseJump:
    def __init__(self, label):
        self.label = label

    def __call__(self):
        raise RuntimeError("owned jump")


class PauseCall(PauseJump):
    pass


def pause_owned_jumps(label):
    raise RuntimeError("owned ui.jumps")


def pause_owned_call(label, *args):
    raise RuntimeError("owned renpy.call")


class PauseCurry:
    def __init__(self, callable_, *args):
        self.callable, self.args, self.kwargs = callable_, args, {}


class PauseFunction(PauseCurry):
    pass


def pause_prompt_pipeline(*, with_jumps=False, with_functions=False):
    s = prompt_pipeline(None)
    s.called = [None]
    s.ns["_vnf_called_screen_owner"] = lambda **kw: s.called[0]
    s.ns["renpy"].game.interface = type("Interface", (), {"trans_pause": False})()
    s.p.contexts[-1].info = types.SimpleNamespace()
    if with_jumps or with_functions:
        binding_types = s.ns["_vnf_runtime"].action_binding_types
        for cls, name in ((PauseJump, "Jump"), (PauseCall, "Call"), (PauseCurry, "Curry")):
            binding_types[(False, id(cls))] = (cls, name)
        binding_types[("control_flow",)] = [(pause_owned_jumps, "jump")]
        if with_functions:
            binding_types[(False, id(PauseFunction))] = (PauseFunction, "Function")
            binding_types[("control_flow",)] = [(pause_owned_jumps, "jump"), (pause_owned_call, "call")]
            s.ns["_vnf_runtime"].pause_scopes = []
    return s


def pause_prompt_start(s, kind, called=None, with_transition=False):
    s.called[0] = called
    s.ns["renpy"].exports.current_interact_type = lambda: kind
    s.ns["renpy"].game.interface.trans_pause = with_transition
    prompt_interact(s)


def pause_prompt_show(s, **screens):
    for tag in list(s.p.screens):
        if tag not in screens:
            del s.p.screens[tag]
    for tag, (text, button) in screens.items():
        if tag not in s.p.screens:
            s.p.screens[tag] = Container(
                Text(text),
                *([Button("Owned " + tag, Return(tag))] if button else []),
            )
        else:
            s.p.screens[tag].children[0].text = [text]


def pause_prompt_scrape(s):
    post = len(s.wire)
    s.ns["_vnf_scrape_visible_screens"](force=True)
    rows = [r["texts"] for r in screen_text_rows(dict(wire=s.wire[post:]))]
    return rows, prompt_published(s)

# ---- Zero-sleep shim outbox client, resync dispatch fixture, and interaction guard matrix helpers ----

import contextlib
import os
import threading
import traceback
import types
import uuid

_REAL_OS_YIELD = time.sleep


@contextlib.contextmanager
def shim_outbox_client():
    """Real VNFBridgeClient outbox/screenshot worker with zero sockets and zero positive sleeps."""
    (node,) = shim_nodes(classes=("VNFBridgeClient",))
    zero_sleep_time = types.SimpleNamespace(
        time=time.time,
        monotonic=time.monotonic,
        sleep=lambda _sec: _REAL_OS_YIELD(0),
    )
    ns = {
        "os": os,
        "threading": threading,
        "time": zero_sleep_time,
        "uuid": uuid,
        "dict": type("RevertableDict", (dict,), {}),
        "_vnf_log": lambda _message: None,
    }
    exec_shim_nodes([node], ns)
    client = ns["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    client._delivery_retry_delay = 0.0
    client._delivery_status_interval = 0.01
    client._post = lambda *_a, **_k: {"ok": True}
    try:
        yield client
    finally:
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        client._outbox_worker_thread.join(2)
        client._screenshot_worker_thread.join(2)
        assert not client._outbox_worker_thread.is_alive()


def wait_shim_outbox(predicate) -> None:
    deadline = time.monotonic() + 2.0
    while not predicate() and time.monotonic() < deadline:
        _REAL_OS_YIELD(0)
    assert predicate()


def shim_resync_dispatch_namespace(publish, slow_read: bool):
    ctx = dict(req_id="req-1", value_map={0: 1}, choices=["A"], req_kwargs={})
    request = types.SimpleNamespace(request_id="req-1", value_map={0: 1}, state="observing")
    release = threading.Event()

    def get(_path):
        if slow_read:
            release.wait(5)
        return {"pending": {"id": "req-1"}}

    ns, runtime, client = shim_command_dispatcher(
        publish,
        "_vnf_cmd_resync",
        "_vnf_finish_resync_read",
        _vnf_pending_vis_check=[None],
        _vnf_current_menu_context=[ctx],
        _vnf_thread=threading.Thread,
        _vnf_event=threading.Event,
        _vnf_deferred_choice=[None],
        _vnf_request=request,
        _VNF_BUILTIN_COMMAND_NAMES=frozenset(["resync"]),
        _VNFRequestState=types.SimpleNamespace(POLLING="polling"),
    )
    client._get = get
    ns.update(
        _vnf_menu_is_current=lambda _c=None: True,
        _vnf_menu_request_scope=lambda _c: types.SimpleNamespace(publication_refused=False),
        _vnf_set_active_choice_request=lambda *_a, **_k: None,
    )
    ns["_vnf_add_command_handler"]("resync", ns["_vnf_cmd_resync"], capability="remote")
    return ns, runtime, release


def guard_matrix_scr(transient: bool = False, modal: bool = False):
    return types.SimpleNamespace(transient=transient, modal=modal)


GUARD_MATRIX_SAY = ("say", guard_matrix_scr(True))


class _GuardReturn(object):
    def __init__(self, value=None):
        self.value = value

    def __repr__(self):
        return "Return(%r)" % (self.value,)


class _GuardHide(object):
    def __init__(self, tag, _layer=None):
        self.tag = tag

    def __repr__(self):
        return "Hide(%r)" % (self.tag,)


class _GuardEndInteraction(Exception):
    pass


def run_interaction_guard_scenario(_name: str, sc: dict, engine: str, back_args=None) -> dict:
    class _ScreenDisp(types.SimpleNamespace):
        pass

    showing = []
    for tag, original in sc.get("screens", []):
        screen = _ScreenDisp(
            modal=original.modal,
            tag=tag,
            layer="screens",
            phase=1,
            scope={},
            screen=types.SimpleNamespace(sensitive=True),
        )
        if engine != "6.99":
            screen.transient = original.transient
        showing.append((tag, screen))
    by_tag = dict(showing)
    for t in sc.get("extra_get", ()):
        by_tag.setdefault(t, guard_matrix_scr())

    def get_screen(tag, layer=None):
        return by_tag.get(tag)

    class _SL(object):
        def __init__(self):
            self.layers = {"screens": [types.SimpleNamespace(tag=tag, displayable=screen) for tag, screen in showing]}

    what = sc.get("what", "Hello there.")
    renpy = types.SimpleNamespace(
        config=types.SimpleNamespace(layers=["screens"], top_layers=[]),
        display=types.SimpleNamespace(screen=types.SimpleNamespace(ScreenDisplayable=_ScreenDisp, OLD=4, HIDE=3)),
        python=types.SimpleNamespace(py_eval=lambda expression, **_kwargs: expression),
        store=types.SimpleNamespace(main_menu=sc.get("main_menu", False), _last_say_what=what),
        exports=types.SimpleNamespace(
            get_screen=get_screen,
            current_interact_type=lambda: sc.get("itype", "say"),
            scene_lists=lambda: _SL(),
            end_interaction=None,
            restart_interaction=lambda: None,
        ),
        context=lambda: types.SimpleNamespace(_menu=sc.get("menu_ctx", False)),
        game=types.SimpleNamespace(),
    )
    story_context = types.SimpleNamespace(label_name="day1", current="x")
    renpy.game.context = lambda: story_context
    renpy.game.contexts = [story_context]
    ended = []
    renpy.exports.end_interaction = ended.append
    runtime = types.SimpleNamespace(
        timeline_serial=0,
        active_menu_serial=1,
        _vnf_active_call_screen_name=None,
        pause_scopes=(
            [dict(context=story_context, source="bare", hard=False, dismiss_pause=True, resolved_delay=None)]
            if sc.get("in_pause")
            else []
        ),
        native_command_pending=None,
        _vnf_native_action_queue=None,
        _vnf_auto_advance_active=True,
        _vnf_auto_advance_last_what=what if what else "__pause__",
        _vnf_auto_advance_say_time=0.0,
        _vnf_last_shim_action_time=None,
        _vnf_current_interactions=[dict(screen="map", disabled=False)],
    )
    runtime.say_owner = dict(
        serial=1, context=story_context, text=what, interactive=True, shown=True, shown_serial=1, started=0
    )
    events, back_actions = [], []
    req = sc.get("request")
    ns = dict(
        _vnf_is_renpy6=engine == "6.99",
        renpy=renpy,
        vnf_player=types.SimpleNamespace(
            enabled=True, debug=False, auto_advance=True, auto_advance_delay=0, reading_cps=0, text_cps=0, post_reveal_hold=0
        ),
        _vnf_runtime=runtime,
        _vnf_request=types.SimpleNamespace(request_id=("r1" if req else None), is_input=(req == "input")),
        _vnf_current_menu_context=[
            dict(req_id="r1", native_input=(1, 0, story_context, 1, (), None)) if sc.get("menu") else None
        ],
        _vnf_autoskip=types.SimpleNamespace(pause_reasons=(["hold"] if sc.get("held") else []), resolve_native_input=None),
        _vnf_overlay_screens=set(sc.get("overlays", ())),
        _vnf_passive_overlay_screens=set(sc.get("passive", ())),
        _VNF_VISIBLE_SCRAPE_SKIP={"say", "choice", "ctc", "notify", "skip_indicator", "_", "quick_menu", "text_input"},
        _vnf_tb_module=traceback,
        _VNF_NATIVE_DICT_TYPE=dict,
        Return=_GuardReturn,
        Hide=_GuardHide,
        _vnf_client=types.SimpleNamespace(push_event=events.append),
        _vnf_receipt=lambda **kw: dict(type="command_result", **kw),
        _vnf_text=str,
        _vnf_queue_back_action=lambda action, _args, **kw: back_actions.append((repr(action), kw)),
        _vnf_effective_dialogue_advance_mode=lambda: "external",
        _vnf_pref_sync_auto_advance=lambda: None,
        _vnf_refresh_transform_pause_reasons=lambda: False,
        _vnf_auto_advanced_flag=[False],
        _vnf_EndInteraction=_GuardEndInteraction,
        _VNF_CONTROL_EXCEPTIONS=(),
        _vnf_time=time,
        _vnf_time_module=time,
    )
    names = [
        "_vnf_story_advance_block_reason",
        "_vnf_has_transient_custom_screen",
        "_vnf_has_modal_overlay",
        "_vnf_is_generic_game_menu_showing",
        "_vnf_get_showing_screens",
        "_vnf_cmd_back",
        "_vnf_periodic_auto_advance",
        "_vnf_game_allows_rewind",
        "_vnf_title_showing",
        "_vnf_interaction_owner",
    ]
    if sc.get("legacy_menu"):
        runtime.rewind_interact_scope = dict(legacy_menu=True)
    f = load_shim_functions(*names, namespace=ns)
    for k in (
        "_vnf_pref_sync_auto_advance",
        "_vnf_refresh_transform_pause_reasons",
        "_vnf_effective_dialogue_advance_mode",
        "_vnf_queue_back_action",
    ):
        f[k] = ns[k]
    out = {}
    out["advance"] = (f["_vnf_story_advance_block_reason"]() or {}).get("error")
    f["_vnf_cmd_back"]("back", back_args or {"nonce": "b1"})
    if back_actions:
        out["back"] = "queued %s %s" % back_actions[0]
    else:
        ev = events[-1]
        out["back"] = "refused%s: %s" % (" [nothing_to_close]" if ev.get("nothing_to_close") else "", ev.get("error"))
    f["_vnf_periodic_auto_advance"]()
    out["auto"] = "fired end_interaction(%r)" % ended[0] if ended else "held"
    return out


SAVES = "/saves/"


class FileLocation:
    """Stub for renpy.savelocation.FileLocation when the verified writer is stubbed."""

    def save(self, slot, record):
        raise AssertionError("the verified writer is stubbed in this fixture")

    def scan(self):
        pass

    def filename(self, slot):
        return SAVES + slot + ".save"


def files_os(files):
    """Stub os module over a slot dict where a save file holds its slot text."""
    import errno
    import posixpath

    def slot_of(path):
        return path[len(SAVES) : -len(".save")] if path.startswith(SAVES) and path.endswith(".save") else None

    def stat(path):
        if slot_of(path) not in files:
            raise OSError(errno.ENOENT, "No such file", path)
        return types.SimpleNamespace(st_size=len(files[slot_of(path)]), st_mtime=files[slot_of(path)])

    def listdir(directory):
        if directory.rstrip("/") + "/" != SAVES:
            raise OSError(errno.ENOENT, "No such directory", directory)
        return [slot + ".save" for slot in files]

    return types.SimpleNamespace(
        name="posix",
        stat=stat,
        listdir=listdir,
        path=types.SimpleNamespace(
            exists=lambda path: slot_of(path) in files,
            samefile=lambda a, b: a == b,
            abspath=posixpath.abspath,
            basename=posixpath.basename,
            dirname=posixpath.dirname,
            isdir=lambda path: path.rstrip("/") + "/" == SAVES,
        ),
    )


def rotation_failure(slots):
    """Simulate an OSError midway through quick-save cycle_saves rotation."""
    calls = []
    files = {slot: "save in " + slot for slot in slots}

    def broken_cycle(prefix, count):
        calls.append("cycle")
        files.pop("quick-3", None)
        raise OSError("rename quick-2 -> quick-3 denied")

    def verified(*args, **kwargs):
        calls.append("save")

    ns = load_shim_functions(
        "_vnf_quick_save_write",
        namespace={
            "renpy": types.SimpleNamespace(
                config=types.SimpleNamespace(quicksave_slots=3),
                version_tuple=(8, 5, 2),
                savelocation=types.SimpleNamespace(disk_lock=object(), FileLocation=FileLocation),
                loadsave=types.SimpleNamespace(
                    location=FileLocation(),
                    cycle_saves=broken_cycle,
                    slot_json=lambda slot: {"_save_name": "Player checkpoint"},
                ),
            ),
            "_vnf_text": str,
            "_vnf_os": files_os(files),
            "_vnf_save_backend_refusal": lambda: None,
            "_vnf_unescape_save_name": lambda value: value,
            "_vnf_verified_save": verified,
        },
    )
    ns["renpy"].loadsave.location.json = ns["renpy"].loadsave.slot_json
    result, _fields = ns["_vnf_quick_save_write"]("quick-1", "", slots, ("quick-", 3))
    return calls, result
