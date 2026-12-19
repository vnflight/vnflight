"""Actual dialogue producers must distinguish redisplay from a new timeline."""

import ast
from types import SimpleNamespace as NS
import uuid

from hypothesis import given, settings, strategies as st
import pytest

from test_shim_static import (
    _character_callback_env, _FakeMenuNode, _FakeSayNode,
    function_node, parse_shim_python,
)


def dialogue_runtime(*, caption=False, engine_version=(7, 5, 2)):
    callback, events, state = _character_callback_env(
        node=_FakeMenuNode() if caption else _FakeSayNode(),
        last_say_who=None, last_say_what="Old store text",
        engine_version=engine_version, return_state=True,
    )
    ns = callback.__globals__
    tree = parse_shim_python()
    names = (
        "_vnf_wrap_display_say", "_vnf_reset_timeline_state", "_vnf_state_lifetimes",
        "_vnf_finish_rollback_resume", "_vnf_after_load_callback", "_vnf_new_restore",
        "_vnf_observe_rollback_resume", "_vnf_restore_raw_menu_captions",
        "_vnf_start_callback", "_vnf_rollback_landing", "_vnf_readable_line",
        "_vnf_story_entry_key",
    )
    # All producers and reset callbacks share the actual callback's globals.
    exec(compile(ast.Module(body=[function_node(tree, name) for name in names],
                            type_ignores=[]), "<owned dialogue lifecycle>", "exec"), ns)
    context = NS(current=("owned.rpy", 10), return_stack=[])
    ns["renpy"].game.context = lambda: context
    ns["renpy"].game.after_rollback = False
    ns["renpy"].game.log = NS(rolled_forward=False)
    ns["renpy"].config = NS(skipping=None, narrator_menu=caption)
    ns["_vnf_is_renpy6"] = engine_version[0] == 6
    ns["_vnf_sys_mod"] = NS(_vnf_rollback_pending=[False])
    ns["_vnf_rollback_resume_seen"] = [False]
    ns["_vnf_mouse"].sync = lambda: None
    # These unrelated preference/capture/I/O seams have no dedup authority.
    for name in ("_vnf_pref_sync_auto_advance", "_vnf_baseline_nvl_capture_state",
                 "_vnf_reset_nvl_capture_state", "_vnf_reset_overlay_instance_generations",
                 "_vnf_clear_active_request"):
        ns[name] = lambda: None
    ns["_vnf_runtime"]._vnf_restore = None
    ns["_vnf_runtime"]._vnf_restored_story_origin = None
    ns["_vnf_client"].push_event_sync = events.append
    ns["_vnf_get_inventory_stats"] = lambda: ([], {})
    ns["_vnf_uuid_module"] = uuid

    def engine(who, what, interact=True):
        kwargs = {"type": "say"}
        if engine_version[0] >= 8:
            kwargs["what"] = what
        callback("begin", interact, **kwargs)

    def transition(reason):
        if reason == "rollback":
            runtime = ns["_vnf_runtime"]
            runtime.rollback_serial = getattr(runtime, "rollback_serial", 0) + 1
            if engine_version[0] == 6:
                ns["_vnf_sys_mod"]._vnf_rollback_pending[0] = True
            else:
                ns["renpy"].game.after_rollback = True
            # The next display wrapper consumes this accepted native boundary.
        elif reason == "load":
            ns["_vnf_after_load_callback"]()
        elif reason == "start":
            ns["_vnf_start_callback"]()
        else:
            raise ValueError(reason)

    return NS(ns=ns, events=events, state=state, transition=transition,
              say=ns["_vnf_wrap_display_say"](engine))


def spoken(events):
    return [(event.get("character"), event["text"]) for event in events
            if event["type"] in ("dialogue", "narration")]


@pytest.mark.parametrize("engine_version", [(6, 99, 12), (7, 5, 2), (8, 5, 2)])
@pytest.mark.parametrize("boundary", ["rollback", "load", "start"])
def test_new_timeline_republishes_named_noninteractive_say(boundary, engine_version):
    runtime = dialogue_runtime(engine_version=engine_version)
    cache = runtime.ns["_vnf_last_dialogue_push"]
    runtime.say("Speaker", "Same line", interact=False)
    runtime.say("Speaker", "Same line", interact=False)
    assert spoken(runtime.events) == [("Speaker", "Same line")] * 2
    runtime.transition(boundary)
    runtime.say("Speaker", "Same line", interact=False)
    assert spoken(runtime.events) == [("Speaker", "Same line")] * 3
    assert runtime.ns["_vnf_runtime"].timeline_serial == 1
    assert runtime.ns["_vnf_last_dialogue_push"] is cache
    assert len(cache) == 3
    runtime.say("Speaker", "Same line", interact=False)
    assert spoken(runtime.events) == [("Speaker", "Same line")] * 4


@pytest.mark.parametrize("boundary", ["rollback", "load", "start"])
def test_interactive_occurrences_and_raw_narrator_caption_recovery(boundary):
    runtime = dialogue_runtime()
    runtime.say("Speaker", "Again")
    runtime.say("Speaker", "Again")
    runtime.transition(boundary)
    runtime.say("Speaker", "Again")
    assert spoken(runtime.events) == [("Speaker", "Again")] * 3

    caption = dialogue_runtime(caption=True)
    caption.say(None, "Prompt", interact=False)
    caption.state.commit_pending_menu_caption()
    caption.transition(boundary)
    caption.say(None, "Prompt", interact=False)
    assert caption.state.pending_menu_caption[0]["text"] == "Prompt"
    choices = [dict(label="Continue", index=1)]
    caption.state.attach_pending_menu_caption(choices)
    assert choices[0]["caption"] and choices[0]["label"] == "Prompt"
    caption.state.commit_pending_menu_caption()
    # Repeated callback redisplay remains suppressed; raw menu reconstruction
    # independently recovers narrator captions on that established path.
    caption.say(None, "Prompt", interact=False)
    assert caption.state.pending_menu_caption[0] is None
    recovered = caption.ns["_vnf_restore_raw_menu_captions"](
        [dict(label="Continue", index=1)],
        [dict(label="Prompt", is_caption=True), dict(label="Continue", is_caption=False)],
        str,
    )
    assert recovered[0]["caption"] and recovered[0]["label"] == "Prompt"
    assert recovered[1] == dict(label="Continue", index=1)


@settings(max_examples=25, deadline=None)
@given(st.lists(st.one_of(
    st.sampled_from(["rollback", "load", "start"]),
    st.tuples(st.sampled_from(["A", "B"]), st.sampled_from(["One", "Two"]), st.booleans()),
), min_size=1, max_size=15))
def test_occurrences_follow_current_timeline_not_prior_equal_content(operations):
    runtime = dialogue_runtime()
    expected = []
    for operation in operations:
        if isinstance(operation, str):
            runtime.transition(operation)
            # Drive rollback observation even when another boundary follows.
            runtime.ns["_vnf_observe_rollback_resume"]()
            runtime.ns["renpy"].game.after_rollback = False
            runtime.ns["_vnf_observe_rollback_resume"]()
        else:
            who, text, interactive = operation
            expected.append((who, text))
            runtime.say(who, text, interact=interactive)
        assert spoken(runtime.events) == expected


def test_reset_preserves_fixed_shape_and_identity():
    runtime = dialogue_runtime()
    runtime.say("Speaker", "Line", interact=False)
    cache = runtime.ns["_vnf_last_dialogue_push"]
    runtime.ns["_vnf_reset_timeline_state"]("load")
    assert runtime.ns["_vnf_last_dialogue_push"] is cache
    assert cache == [None, None, 0.0]


@pytest.mark.parametrize('engine_version', [(6, 99, 12), (7, 5, 2), (8, 5, 2)])
@pytest.mark.parametrize('caption', [False, True])
@pytest.mark.parametrize('translated', [False, True])
def test_adjacent_say_is_a_caption_only_inside_menu_source(engine_version, caption, translated):
    runtime = dialogue_runtime(engine_version=engine_version)
    first, second, menu = _FakeSayNode(), _FakeSayNode(), _FakeMenuNode()
    caption_line = 3 if engine_version[0] == 6 else 4
    for node, line in ((first, 1), (second, caption_line if caption else 2), (menu, 3)):
        node.filename, node.linenumber = 'owned.rpy', line
    first.interact = second.interact = False
    first.next, second.next = second, menu
    if engine_version[0] == 6:
        class EndTranslate:
            pass
        runtime.ns['renpy'].ast.EndTranslate = EndTranslate
        second.next = EndTranslate()
        second.next.next = menu
    actual = second
    if translated:
        actual = _FakeSayNode()
        actual.filename, actual.linenumber = 'tl/owned/script.rpy', 100
        actual.interact, actual.next = False, menu
        if engine_version[0] >= 8:
            original = second
            original.after = menu
        else:
            original = NS(block=[second], after=second.next)
        runtime.ns['renpy'].game.script.translator = NS(default_translates={'owned-caption': original})
        runtime.ns['renpy'].game.context().translate_identifier = 'owned-caption'
    runtime.state.node = first
    runtime.say('Speaker', 'Echo', interact=False)
    runtime.state.node = actual
    runtime.say('Speaker', 'Echo', interact=False)
    assert spoken(runtime.events) == [('Speaker', 'Echo')] * (1 if caption else 2)
