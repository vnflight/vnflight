"""Lifecycle, display and input checks with native shim fixtures."""
import ast
import os
import subprocess
import threading
import time
from types import SimpleNamespace as NS

import pytest

from python_runtime_helpers import python_script_command, sdk_python
from sdk_action_bindings import install
from test_hidden_text import shim as hidden_text_shim
from test_input_control_transforms import environment as input_ctrl_env
from test_input_discovery import Drag, publish as publish_input_controls
from test_layout_names import HBox, ImageButton, Text as LayoutText
from test_modal_reachability import ScreenDisplayable, engine as modal_engine
from test_native_input_prompt import fixture as native_input_fixture
from test_shim_static import exec_shim_nodes, function_node, load_shim_functions, parse_shim_python, shim_nodes
from test_target_hover_activation import setup as hover_setup
from test_timed_choices import decision_timer
from test_transport_recovery import shim_client
from test_visible_action_scrape import Return


@pytest.mark.parametrize("renamed", [True, False])
def test_clickable_drag_retains_adapter_label_and_description(renamed):
    def rename_drag(rows):
        for row in rows:
            if row["kind"] == "drag":
                row["label"] = "Tarot"
                row["description"] = "Major Arcana Card"
        return rows

    ns, _ = input_ctrl_env(rename_drag) if renamed else input_ctrl_env()
    exec_shim_nodes(shim_nodes("_vnf_drag_click_row"), ns)
    ns["renpy"].display.dragdrop = NS(Drag=Drag)
    ns["renpy"].game = NS(context=lambda: "ctx-1")
    ns["_vnf_runtime"].timeline_serial = 1
    ns["_vnf_runtime"].drag_actions = []
    ns["_vnf_drag_methods_native"] = lambda w: True
    ns["_vnf_click_root_target"] = lambda w, owner: w
    ns["_vnf_binding_instance_dict"] = vars
    ns["_vnf_capture_action_binding"] = lambda act: ("matched", ())
    ns["_vnf_displayable_source_location"] = lambda w: None
    ns["basestring"] = str

    drag = Drag("card_4931")
    drag.child = LayoutText("The Moon hidden")
    drag.child.start, drag.child.end = 0, 8
    drag.clicked = Return("pick_tarot")
    _, rows = publish_input_controls(ns, HBox(LayoutText("Tarot"), drag))
    assert len(rows) == 1
    if renamed:
        assert rows[0]["label"] == "Tarot" and rows[0]["description"] == "Major Arcana Card"

    drag_actions = ns["_vnf_runtime"].drag_actions
    assert len(drag_actions) == 1
    click_row = drag_actions[0]
    assert click_row["label"] == ("Tarot" if renamed else "The Moon")
    if renamed:
        assert click_row["description"] == "Major Arcana Card"

    class CardBack:
        @property
        def text(self):
            pytest.fail("unrendered child was queried")

    drag.child = CardBack()
    ns["_vnf_runtime"].drag_actions = []
    publish_input_controls(ns, HBox(drag))
    assert ns["_vnf_runtime"].drag_actions[0]["label"] == ("Tarot" if renamed else "card_4931")


def test_init_label_can_publish_before_late_imports():
    sent = []
    ns = load_shim_functions(
        "_vnf_on_label", "_vnf_progress_node_event", "_vnf_publish_adapter_ending",
        namespace=dict(_vnf_time_module=time, vnf_player=NS(enabled=True),
                       _VNF_MAX_LABEL_HISTORY=50, _vnf_label_history=(),
                       _vnf_progress_graph={"setup": {}}, _vnf_current_progress_node=None,
                       _vnf_client=NS(push_event=sent.append)))
    ns.pop("_vnf_time", None)
    ns.pop("_vnf_in_replay", None)
    ns["_vnf_on_label"]("setup", "call")
    assert ns["_vnf_label_history"][0][0] == "setup"
    assert ns["_vnf_visited_progress_nodes"] == ("setup",)
    assert sent[0]["to"] == "setup"


def test_unassigned_client_keeps_story_queued_without_retry():
    node = next(n for n in parse_shim_python().body if isinstance(n, ast.ClassDef) and n.name == "VNFBridgeClient")
    ns = {
        "os": os,
        "threading": threading,
        "time": time,
        "uuid": __import__("uuid"),
        "dict": type("RevertableDict", (dict,), {}),
        "_vnf_log": lambda msg: None,
    }
    exec_shim_nodes([node], ns)
    VNFBridgeClient = ns["VNFBridgeClient"]
    VNFBridgeClient.DELIVERY_HEALTH_RETRY_SECONDS = 0.04

    successor = VNFBridgeClient(NS(enabled=True))
    try:
        attempted = threading.Event()
        def post(path, row, timeout=2):
            if path == "/event":
                attempted.set()
            return {"ok": True}
        successor._post = post
        successor._delivery_retry_delay = 0.005
        # Simulate an early init -989 adapter or adopted restart narration queued before init 999 assign_slot():
        successor.push_event({"type": "narration", "text": "Carried across utter_restart"})
        assert not attempted.wait(.08)
        with successor._outbox_condition:
            successor.slot_id = 1
            successor._outbox_condition.notify_all()
        assert attempted.wait(2)
        health = successor._delivery_health_snapshot()
        streak = successor._outbox_failure_streak
    finally:
        for c in (successor,):
            c._closed = True
            for cond in (c._outbox_condition, c._screenshot_outbox_condition):
                with cond:
                    cond.notify_all()
            c._outbox_worker_thread.join(1)
            c._screenshot_worker_thread.join(1)

    assert streak == 0 and health.get('state') == 'healthy'


def test_background_event_skips_adapter_hooks(shim_client):
    hook_threads = []
    shim_client._post = lambda path, data, timeout=2: {"ok": True}
    ns = shim_client.push_event.__func__.__globals__
    ns["_vnf_event_hooks"] = [(50, lambda ev: None)]
    ns["_vnf_fire_event_hooks"] = lambda ev: hook_threads.append(threading.current_thread())

    bg = threading.Thread(target=lambda: shim_client.push_event({"type": "narration", "text": "bg line"}))
    bg.start()
    bg.join(timeout=2.0)

    assert not bg.is_alive() and not hook_threads


def test_empty_action_value_falls_through_to_useful_label():
    e = modal_engine()
    sdk = install(e.ns, "8.5.2")
    e.ns["vnf_player"].infer_control_labels = True
    e.ns["renpy"].display.behavior.ImageButton = ImageButton
    e.ns["_vnf_button_idle_image"] = lambda d: getattr(d, "_idle_image", None)

    root = e.add("search_bar", label="unused")
    clear_btn = ImageButton(action=sdk.SetVariable("query", ""))
    clear_btn._idle_image = NS(filename="clear.png")
    clear_btn.style = NS(child=None, alt=None, activate_sound=None)
    clear_btn.is_sensitive = lambda: True
    root.children = [clear_btn]
    root.child = clear_btn

    data = {"texts": [], "choices": [], "value_map": {}, "buttons": []}
    e.ns["_vnf_walk_screen"](root, data)
    label = data["buttons"][0]["label"]
    assert label != '[]'


def test_replacement_timer_has_no_running_deadline_while_held(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    q = decision_timer("7.5.2")
    q.render(0)
    q.tick(0)
    q.tick(1)
    # Release step-1 timer ("Let the time run out"):
    (row,) = q.ns["_vnf_timed_rows"]()
    row["_action_obj"]()
    q.tick(1.5)
    assert q.ns["_vnf_timed_metadata"]()["released"] is True

    # Step 2 replaces the timer displayable in-place; Ren'Py renders it before draw_screen
    # refreshes key_event_frame, then draw_screen updates key_event_frame and 0.5s elapses
    # before `_vnf_timed_metadata()` scrapes the newly re-held countdown:
    new_timer = q.p.types["Timer"](3.0, action=lambda: "step2 timeout")
    wrapped_render = q.ns["_vnf_wrap_timer_render"](type(new_timer).render)
    # Render before key_event_frame contains id(new_timer):
    wrapped_render(new_timer, 800, 600, 2.0, 2.0)
    # Now draw_screen refreshes key_event_frame to the newly drawn screen tree:
    q.runtime.key_event_frame = (new_timer, q.context, q.runtime.timeline_serial)
    now[0] += 0.5

    meta = q.ns["_vnf_timed_metadata"]()
    assert meta["held"] is True
    assert 'running_until' not in meta and meta['remaining'] == 3


def test_narrow_python2_progressive_typing_keeps_whole_characters(tmp_path):
    py2 = sdk_python("7.5.2")
    tree = parse_shim_python()
    needed = (
        "_vnf_is_surrogate_pair",
        "_vnf_input_characters",
        "_vnf_constrain_input_text",
        "_vnf_type_input_text",
    )
    extracted = "\n\n".join(ast.unparse(function_node(tree, name)) for name in needed if any(isinstance(n, ast.FunctionDef) and n.name == name for n in tree.body))
    probe = tmp_path / "py2_surrogate_probe.py"
    probe.write_text(
        "# coding: utf-8\n"
        "import sys\n"
        "_vnf_is_py2 = True\n"
        "_vnf_text = lambda v: v if isinstance(v, unicode) else unicode(v, 'utf-8', 'replace')\n"
        "_vnf_bi_len = len\n"
        "_vnf_bi_ord = ord\n"
        "_vnf_bi_isinstance = isinstance\n"
        "_vnf_bi_getattr = getattr\n"
        "_VNF_TEXT_TYPES = (str, unicode)\n"
        "_vnf_is_mapping = lambda v: isinstance(v, dict)\n"
        "_vnf_input_text_fits_width = lambda widget, s: True\n"
        "_vnf_input_mask_current = lambda widget, delivery: True\n"
        "_vnf_input_widget_current = lambda widget, delivery: True\n"
        "_vnf_input_callbacks_current = lambda widget, delivery: True\n"
        "_vnf_input_text_applied = lambda widget, delivery, text: False\n"
        "_vnf_input_covering_modal = lambda: False\n"
        "_vnf_input_callback = lambda delivery, fn, *a, **kw: fn(*a, **kw)\n"
        "_vnf_note_input_write = lambda delivery, widget, offered, previous: None\n"
        "class _Exports(object):\n"
        "    restart_interaction = staticmethod(lambda: None)\n"
        "class renpy(object):\n"
        "    exports = _Exports\n"
        + extracted
        + """
class Widget(object):
    def __init__(self):
        self.content = u"Player"
        self.allow = None
        self.exclude = u"{}"
        self.length = None
        self.pixel_width = None
        self.caret_pos = 6
        self.editable = True
    def update_text(self, new_text, editable, check_size=True):
        self.content = new_text

w = Widget()
delivery = {"widget": w, "value": None, "typed": None}
target = u"Hi\\U0001f642!"
# Frame 1 of progressive typing slices at chars_to_show = 3 (splitting \\ud83d and \\ude42):
_vnf_type_input_text(target[:3], w, delivery, target)
assert w.content == u'Hi'
# Final frame types full target:
_vnf_type_input_text(target, w, delivery, target)

w_digits = Widget()
w_digits.allow = u"0123456789"
empty_res = _vnf_constrain_input_text(u"abc", w_digits)

if w.content != target or not isinstance(empty_res, unicode):
    sys.stdout.write("content=%r empty_type=%s\\n" % (w.content, type(empty_res).__name__))
    sys.exit(2)
""",
        encoding="utf-8",
    )
    proc = subprocess.run(python_script_command(py2, probe), cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)


def test_wrapped_screen_is_visible_but_name_alone_cannot_prove_menu():
    e = modal_engine()
    ns = e.ns
    exec_shim_nodes(shim_nodes("_vnf_get_showing_screens"), ns)

    class NativeTransform:
        def __init__(self, child):
            self.child = child

    choice_scr = e.add("choice", modal=True, label="Raw Choice")
    choice_scr.scope["items"] = [NS(caption="Option 1", action=Return("1"), chosen=False)]
    wrapped = NativeTransform(choice_scr)
    # Replace layer root with Transform(choice_scr), while get_screen('choice') still returns ScreenDisplayable:
    ns["renpy"].exports.scene_lists().layers["screens"] = [NS(tag="choice", displayable=wrapped)]
    ns["renpy"].exports.get_screen = lambda name, *a, **kw: choice_scr if name == "choice" else None
    ns["_vnf_current_menu_context"] = [{"screen": "choice", "layer": "screens"}]

    blocker = ns["_vnf_has_modal_overlay"](require_menu_owner=True)
    showing = [tag for tag, _ in ns["_vnf_get_showing_screens"](explicit_list=["choice"])]
    assert blocker == "<unproven menu owner>" and showing == ['choice']


def test_opaque_color_replaces_zero_alpha():
    h_ns = hidden_text_shim("8.5.2")
    h_ns["renpy"].easy = NS(color=lambda c: (255, 0, 0, 255))
    plain = h_ns["_vnf_plain_text"]
    # An opaque color replaces the current alpha in the SDK text style.
    visible = plain("{alpha=0}{color=#ff0000}Hidden spoiler{/color}{/alpha}", allow=set())

    assert visible == "Hidden spoiler"


def test_link_refusal_still_cleans_up_hover():
    s = hover_setup("8.5.2")
    unhovered_ran = []

    class HoveredWithCleanup:
        def __call__(self):
            return None

        def unhovered(self):
            unhovered_ran.append("cleaned")

    class OpenURL:
        def __init__(self, url):
            self.url = url

        def __call__(self):
            return None

    owner = s.e.ns["renpy"].exports.get_screen("owned")
    ctx_obj = s.e.ns["renpy"].game.context()
    rt = s.e.ns["_vnf_runtime"]
    s.e.ns["_vnf_external_action_urls"] = lambda act: ["https://example.com"] if isinstance(act, OpenURL) else []
    stage = {
        "hover_owned": True,
        "context": ctx_obj,
        "node": getattr(ctx_obj, "current", None),
        "epoch": rt.command_poll_epoch,
        "timeline": rt.timeline_serial,
        "owner": owner,
        "widget": owner.child,
        "hovered": HoveredWithCleanup(),
        "unhovered": OpenURL("https://example.com"),
        "screen": "owned",
        "masked": False,
    }
    s.e.ns["_vnf_release_target_hover"](stage)

    assert unhovered_ran == ['cleaned']


@pytest.mark.parametrize("lookup", ["hero name", "hero"])
def test_multi_word_input_screen_publishes_one_request(lookup):
    p = native_input_fixture()

    def native_multiword(prompt, **kwargs):
        p.draw(prompt, "Enter your hero's name:", observe=False)
        owner = p.r.exports.get_screen("input")
        owner.screen_name = ("hero", "name")
        p.r.exports.get_screen = lambda name, *a, **kw: owner if name == lookup else None
        wrapped = p.ns["_vnf_wrap_screenshot_draw"](lambda *a, **kw: "native draw")
        wrapped(p.interface, object(), False, True)
        return "Arthur"

    p.ns["_vnf_original_input"] = native_multiword
    p.ns["_vnf_input_wrapper"]("Enter your hero's name:", screen="hero name")

    requests = [r for r in p.published if r.get("type") == "input_request"]
    assert len(requests) == 1


def test_persistent_dump_survives_reinstallation():
    persistent = NS(dumps=lambda value: ("dumped", value))
    ns = load_shim_functions("_vnf_save_original", namespace=dict(
        renpy=NS(persistent=persistent), _vnf_sys_mod=NS(_vnf_patch_originals={}),
        vnf_player=NS(enabled=True), _vnf_pref_persistent_snapshot=lambda value: value + "!"))
    # Reinstall the actual init block in the same store as on developer reload.
    nodes = parse_shim_python().body
    wrapper = next(i for i, node in enumerate(nodes)
                   if getattr(node, "name", "") == "_vnf_persistent_dumps_wrapper")
    public = next(node for node in nodes if getattr(node, "name", "") == "_VNFPublicCallable")
    for _ in range(2):
        exec_shim_nodes([public] + nodes[wrapper - 1:wrapper + 2], ns)
    assert persistent.dumps("state") == ("dumped", "state!")


def test_silenced_poller_pumps_timed_observation():
    executed = []
    pump_ns = load_shim_functions(
        "_vnf_missing_poller_observation_pump",
        "_vnf_poller_timers_live",
        "_vnf_execute_native_action_once",
        namespace={
            "vnf_player": NS(enabled=True),
            "_vnf_is_renpy6": False,
            "_vnf_focus_snapshot_is_current": lambda: True,
            "_vnf_poller_timer_tick": [0.0],
            "_VNF_POLLER_TIMER_STALE_S": 0.6,
            "_vnf_pending_command_box": [{"name": "timed_observed", "nonce": "to-1", "args": {"timer_id": "t1"}}],
            "_vnf_pending_click": None,
            "_vnf_native_action_queue": None,
            "_vnf_shim_resolved_flag": [False],
            "_vnf_scrape_visible_screens": lambda: None,
            "_vnf_execute_pending_command": lambda: executed.append("pumped"),
            "_vnf_time": NS(time=lambda: 100.0),
            "_vnf_elapsed_time": lambda: 100.0,
            "renpy": NS(
                exports=NS(get_screen=lambda name: object()),
                run=lambda action: action(),
            ),
        },
    )
    pump_ns["_vnf_missing_poller_observation_pump"]()

    assert executed == ['pumped']
