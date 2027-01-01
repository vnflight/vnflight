"""Shim behaviour fixes: menus, saves, input fields, keys, pacing and adapter registration."""
import inspect

from test_autoskip_handover import pipeline


def test_finishing_a_menu_does_not_run_equality_on_the_unselected_option():
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    calls = []

    class OtherAnswer:
        def __eq__(self, value):
            calls.append((value, inspect.currentframe().f_back.f_code.co_name))
            return False

        __hash__ = object.__hash__

    def pick(items):
        return "left"

    ns["_vnf_sdk_display_menu"] = pick
    assert ns["_vnf_make_menu_wrapper"](pick)([("Left", "left"), ("Right", OtherAnswer())]) == "left"
    assert not calls, calls
    resolved = [e for e in p.events if e.get("type") == "user_choice"]
    assert resolved and resolved[-1]["label"] == "Left"


def test_a_game_object_return_value_still_names_its_row_by_identity():
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    calls = []

    class Answer:
        def __eq__(self, value):
            calls.append(value)
            return True  # A game equality that would claim every row.

        __hash__ = object.__hash__

    left, right = Answer(), Answer()
    ns["_vnf_sdk_display_menu"] = lambda items: right
    assert ns["_vnf_make_menu_wrapper"](lambda items: right)([("Left", left), ("Right", right)]) is right
    assert not calls, calls
    resolved = [e for e in p.events if e.get("type") == "user_choice"]
    assert resolved and resolved[-1]["label"] == "Right"


def test_plain_return_values_compare_by_value_and_others_by_identity():
    p = pipeline()
    same = p.ns["_vnf_same_return_value"]
    assert same(1, 1) and same(u"a", "a") and same((1, u"x"), (1, "x")) and same(None, None)
    assert not same(1, 2)

    class Text(str):
        def __eq__(self, other):
            raise AssertionError("game equality ran")

        __hash__ = str.__hash__

    assert not same(Text("a"), "a") and not same("a", Text("a"))
    value = Text("a")
    assert same(value, value)


def test_every_shim_os_open_writes_in_binary_mode():
    """Windows opens an os.open descriptor in text mode unless O_BINARY is set."""
    import re
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    calls = [m.start() for m in re.finditer(r"_vnf_os(?:_module)?\.open\(", source)]
    assert calls
    for start in calls:
        depth, end = 0, start
        for end in range(source.index("(", start), len(source)):
            depth += {"(": 1, ")": -1}.get(source[end], 0)
            if depth == 0:
                break
        assert 'getattr(_vnf_os' in source[start:end] and '"O_BINARY", 0)' in source[start:end], source[start:end]


PY2_VALUE_FIELDS = '''
from __future__ import unicode_literals, print_function
import json, sys, types
payload = json.load(open(sys.argv[1], 'rb'))
class Base(object):
    __slots__ = (b"a",)
class CustomValue(Base):
    __slots__ = ("b", "__dict__")
value = CustomValue()
value.a, value.b, value.c = 1, 2, 3
env = dict(_vnf_bi_type=type, _vnf_bi_all=all, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
           _VNF_NATIVE_OBJECT_TYPE=object, _vnf_types=types, unset=object(),
           _vnf_text=lambda text: text if isinstance(text, unicode) else text.decode("utf-8"))
exec(compile(payload["source"], "<shim>", "exec"), env)
fields = env["value_fields"](value)
print(json.dumps(sorted((key, item) for key, item in fields.items())))
'''


def test_input_value_fields_read_slots_under_python2(tmp_path):
    """Ren'Py 6.99.12-7.5.2 compile store code with unicode literals."""
    import ast
    import json
    import os
    import subprocess
    from pathlib import Path

    import pytest
    from python_runtime_helpers import python_script_command
    from test_shim_static import function_node, parse_shim_python

    executable = Path(os.environ.get("VNFLIGHT_PYTHON2", Path(__file__).resolve().parents[2]
                                     / "renpy-7.5.2-sdk/lib/py2-windows-x86_64/python.exe"))
    if not executable.is_file():
        pytest.skip("Set VNFLIGHT_PYTHON2 to run the actual Python 2 check")
    module = parse_shim_python()
    source = "\n\n".join(ast.unparse(function_node(module, name))
                         for name in ("_vnf_binding_instance_dict", "value_fields"))
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"source": source}), encoding="utf-8")
    runner = tmp_path / "probe.py"
    runner.write_text(PY2_VALUE_FIELDS, encoding="utf-8")
    result = subprocess.run(python_script_command(executable, runner, payload), cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    fields = json.loads(result.stdout.strip().splitlines()[-1])
    assert fields == [["c", 3], ["slot Base.a", 1], ["slot CustomValue.b", 2]], fields


def test_renpy_6994_screen_keys_route_through_its_joystick_prelude():
    """6.99.4 core.py filters events with renpy.display.joystick.event; it has no controller module."""
    from test_key_descriptors import setup

    p = setup("6.99.12")
    display = p.renpy.display
    joystick = display.controller
    del display.controller
    key = p.key("7")
    owner = p.frame(key)
    assert p.consumer("7") == (None, "unknown_key_prelude")  # No event prelude at all.
    display.joystick = joystick
    assert p.ns["_vnf_key_event_prelude"]() is joystick
    assert p.consumer("7") == ((key, owner), None)
    # The same route guard still applies to the joystick filter.
    p.runtime.key_route_functions = ((joystick, "event", p.ns["_vnf_key_function"](joystick.event)),)
    joystick.event = lambda ev: ev
    assert p.consumer("7") == (None, "unknown_key_prelude")


def test_explicit_auto_advance_takes_back_a_zero_auto_forward_speed():
    """A slider-only game turns auto-forward off with afm_time 0."""
    from types import SimpleNamespace as NS

    from test_shim_static import load_shim_functions

    prefs = NS(afm_enable=False, afm_time=15, afm_after_click=False)
    game = NS(preferences=prefs, persistent=NS(_vnf_stashed_prefs=None, _vnf_applied_prefs=None))
    ns = load_shim_functions(
        "_vnf_pref_player_changed", "_vnf_pref_apply", "_vnf_pref_claim", "_vnf_pref_release",
        "_vnf_pref_sync_auto_advance", "_vnf_stash_pref", "_vnf_unstash_pref",
        "_vnf_playback_status", "_vnf_video_playing", "_vnf_native_afm_plays",
        namespace=dict(
            renpy=NS(game=game, restart_interaction=lambda: None, config=NS(afm_characters=250)),
            _vnf_runtime=NS(preference_claims={}, rewind_hold=None, _vnf_auto_advance_active=True),
            vnf_player=NS(enabled=True, auto_advance=True, allow_user_override=True),
            _VNF_NATIVE_DICT_TYPE=dict, _vnf_effective_dialogue_advance_mode=lambda: "afm",
            _vnf_compute_afm_time=lambda: 6, _vnf_log=lambda *a: None,
            _vnf_current_pause=lambda: None,
            _vnf_dialogue_links_waiting=lambda pacing=True: False, _vnf_engine_entry=lambda fn, *a, **k: fn(*a, **k)))
    sync = ns["_vnf_pref_sync_auto_advance"]
    sync(explicit=True)
    assert (prefs.afm_enable, prefs.afm_time) == (True, 6)
    prefs.afm_time = 0  # The player drags the bar to "off".
    sync()
    assert prefs.afm_time == 0  # Periodic sync keeps the player's edit ...
    assert ns["_vnf_playback_status"]()["pause_reason"] == "native_afm_disabled"  # ... and says so.
    sync(explicit=True)
    assert (prefs.afm_enable, prefs.afm_time) == (True, 6)
    assert ns["_vnf_playback_status"]()["pause_reason"] is None


def test_a_queued_stop_skip_stops_skipping_that_reached_an_unseen_menu():
    from types import SimpleNamespace as NS

    from test_shim_static import load_shim_functions

    events, ran, restarts = [], [], []
    sensitive = [True]
    action = NS(get_sensitive=lambda: sensitive[0])
    ns = load_shim_functions('_vnf_cmd_skip_toggle', '_vnf_skip_refusal',
        '_vnf_execute_native_action_once', '_vnf_queue_native_command', namespace={
            'vnf_player': NS(enabled=True),
            '_vnf_client': NS(push_event=events.append, push_event_sync=events.append),
            '_vnf_remember_command_result': lambda *args: None,
            'Skip': lambda: action})
    renpy = ns['renpy']
    renpy.run = ran.append
    renpy.config = NS(skipping='slow', allow_skipping=True, layers=[], top_layers=[])
    renpy.exports = NS(restart_interaction=lambda: restarts.append(True), scene_lists=lambda: NS(layers={}))
    renpy.context = lambda: NS(_menu=False)
    ns['_vnf_interaction_owner'] = lambda: dict.fromkeys(('error_screen', 'main_menu', 'game_menu',
        'menu_screen', 'modal', 'menu', 'held', 'choice_screen', 'input_screen', 'called_screen',
        'overlay', 'request'), False)
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    ns['_vnf_screen_command_refusal'] = lambda kind: None
    ns['_vnf_current_pause'] = lambda: None
    assert ns['_vnf_cmd_skip_toggle']('skip_toggle', {'nonce': 'owned-stop'}) is None
    assert ns['_vnf_runtime'].native_command_pending['skip_target'] is False
    sensitive[0] = False  # Skip after choices carried skipping into an unseen menu.
    ns['_vnf_execute_native_action_once']()
    receipts = [event for event in events if event.get('nonce') == 'owned-stop']
    assert len(receipts) == 1 and receipts[0]['success'] is True, events
    assert receipts[0].get('stopped_skipping') is True and receipts[0]['skipping'] is False
    assert renpy.config.skipping is None and restarts and ran == []


def test_a_failed_action_transform_build_publishes_the_untransformed_menu():
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False

    def hide_right(rows, context):
        for row in rows:
            if row.get("label") == "Right":
                row["hidden"] = True
        return rows

    def failing_build(actions, set_global=True):
        raise TypeError("owned build failure")

    ns["_vnf_action_transforms"][:] = [(30, hide_right)]
    ns["_vnf_build_interactions"] = failing_build
    published = []

    def pick(items):
        published.extend(e for e in p.events if e.get("type") == "choice_request")
        return "left"

    ns["_vnf_sdk_display_menu"] = pick
    assert ns["_vnf_make_menu_wrapper"](pick)([("Left", "left"), ("Right", "right")]) == "left"
    assert published, p.events
    assert published[-1]["choices"] == ["Left", "Right"], published[-1]


def test_transform_rows_need_text_labels():
    from test_shim_static import load_shim_functions

    ns = load_shim_functions("_vnf_valid_transform_rows", namespace={"basestring": str})
    assert ns["_vnf_valid_transform_rows"]([dict(source="button", label="Map")])
    assert not ns["_vnf_valid_transform_rows"]([dict(source="button", label=None)])
    assert not ns["_vnf_valid_transform_rows"]([dict(source="choice", label="Go", display_label=3)])


def test_sibling_info_blocks_need_distinct_displayed_names():
    from test_shim_info_blocks import registry

    ns, logs = registry()
    register = ns["_vnf_register_info_block"]
    assert register("guide", "Equipment", keys=["_guide"], collapse="closed") is True
    # The info tool matches folded headers and their short names.
    assert not register("porter", " equipment ", keys=["_porter"])
    assert not register("porter", "Equipment (porter)", keys=["_porter"])
    assert "porter" not in ns["_vnf_info_blocks"] and logs
    # Other parents, distinct names and re-registration stay allowed.
    assert register("porter", "Equipment", parent="STATS", keys=["_porter"]) is True
    assert register("porter2", "Porter equipment", keys=["_porter2"]) is True
    assert register("guide", "Equipment", keys=["_guide"]) is True


def test_shim_numbers_stay_inside_the_bridge_schema():
    from test_shim_static import load_shim_functions

    ns = load_shim_functions("_vnf_wire_number", "_vnf_drag_return_value")
    assert ns["_vnf_wire_number"](5) and ns["_vnf_wire_number"](-2.5)
    assert not ns["_vnf_wire_number"](1e300) and not ns["_vnf_wire_number"](-10 ** 301)
    assert ns["_vnf_slider_number"](1e300)  # A requested value is still clamped natively.
    assert ns["_vnf_drag_return_value"](7) == {"type": "int", "value": 7}
    assert ns["_vnf_drag_return_value"](10 ** 301) == {"type": "opaque"}
    assert ns["_vnf_drag_return_value"](1e300) == {"type": "opaque"}


def test_opaque_save_store_folds_byte_string_names():
    from types import SimpleNamespace as NS

    from test_shim_static import load_shim_functions

    ns = load_shim_functions("_vnf_save_name_collision", namespace={
        "_vnf_file_save_locations": lambda location: None, "renpy": NS()})
    collision = ns["_vnf_save_name_collision"]
    assert collision("camp", [b"CAMP", "other"], object()) == "CAMP"  # Text for the message.
    assert collision("camp", [b"other"], object()) is None


def test_a_list_literal_prompt_is_verified_like_a_plain_one():
    from types import SimpleNamespace as NS

    from test_shim_static import load_shim_functions

    class Text(object):
        pass

    class RevertableList(list):
        pass

    def text(parameter):
        node = Text()
        node.text_parameter, node.text, node.tokenized, node.mask = parameter, ["Your name?"], False, None
        return node

    renpy = NS(display=NS(layout=NS(), behavior=NS(), screen=NS(ScreenDisplayable=type("Screen", (), {}))),
               text=NS(text=NS(Text=Text)), revertable=NS(RevertableList=RevertableList))
    ns = load_shim_functions("_vnf_native_prompt_text", namespace={"renpy": renpy})
    ns["_vnf_plain_text"] = lambda text, allow, tokens: text
    ns["_vnf_rendered_text_tokens"] = lambda node: None
    read = ns["_vnf_native_prompt_text"]
    assert read(text(["Your name?"]), "Your name?") == "Your name?"
    assert read(text(RevertableList(["Your name?"])), "Your name?") == "Your name?"


def test_a_fast_skip_gap_survives_a_full_observation_lane_in_story_order():
    import ast
    import os
    import threading
    import time
    import uuid
    from types import SimpleNamespace as NS

    from test_shim_static import exec_shim_nodes, parse_shim_python

    node = next(n for n in parse_shim_python().body
                if isinstance(n, ast.ClassDef) and n.name == "VNFBridgeClient")
    logs = []
    ns = {"os": os, "threading": threading, "time": time, "uuid": uuid,
          "dict": type("RevertableDict", (dict,), {}),
          "_vnf_log": logs.append, "_vnf_runtime": NS(timeline_serial=7)}
    exec_shim_nodes([node], ns)
    client = ns["VNFBridgeClient"](NS(enabled=True))
    client.slot_id = 1
    gate, sent = threading.Event(), []

    def post(path, data, timeout=2, **kwargs):
        gate.wait(10)
        sent.append(dict(data))
        return {"seq": len(sent)}

    client._post = post
    try:
        client._queue_post("/event", {"type": "screen_content", "texts": ["x"], "timeline_serial": 7})
        time.sleep(0.3)  # In flight against a stalled bridge.
        for i in range(64):
            client._queue_post("/event", {"type": "owned_sample_%d" % i, "timeline_serial": 7})
        for _ in range(5):
            client.note_fast_skipped_line()
        client._queue_post("/event", {"type": "narration", "text": "After skip.", "timeline_serial": 7})
        assert client._fast_skipped_lines == 0  # The full lane did not drop the note.
        gate.set()
        deadline = time.time() + 5
        while time.time() < deadline and client._outbox:
            time.sleep(0.05)
        client._queue_post("/event", {"type": "narration", "text": "Later.", "timeline_serial": 7})
        while time.time() < deadline and not any(d.get("text") == "Later." for d in sent):
            time.sleep(0.05)
        order = [(d["type"], d.get("count", d.get("text"))) for d in sent
                 if d.get("type") in ("delivery_gap", "narration")]
        # The note sits before the line that ended the skip run.
        assert order == [("delivery_gap", 5), ("narration", "After skip."), ("narration", "Later.")]
    finally:
        gate.set()
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()


def test_scraped_button_lists_every_action_after_its_return():
    from test_visible_action_scrape import Button, Container, Return, scrape, shim

    class Notify:
        def __init__(self, message): self.message = message
        def __call__(self): return None

    ns = shim()
    data = scrape(ns, Container(Button("Go", [Return(1), Notify("Saved"), Return(2)])))
    # The engine runs the whole list and returns the last return's value.
    assert data["choices"] == ["Go"] and data["value_map"] == {1: 2}
    assert [b.get("actions") for b in data["buttons"]] == [["Return", "Notify", "Return"]]
