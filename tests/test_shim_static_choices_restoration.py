"""Static shim contract checks: choice merging, back navigation, overlays, and restoration."""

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
from test_shim_static import (
    _FakeCharacter, _FakeMenuNode, _FakeSayNode, _PendingChoiceClient,
    _PendingChoicePreresolve, _PendingChoiceRequest, _after_load_observer_env,
    _capture_restore_test_frame, _character_callback_env, _dedup_only_client,
    _load_choice_merge_fns, _load_choice_return_value, _load_pending_choice_fns,
    _nvl_occurrence_env, _overlay_registry_functions, _restore_test_env, _run_cmd_back,
)


def test_nvl_flush_defers_during_legacy_add_upgrade():
    """A reentrant watcher cannot publish legacy ownership mid-upgrade."""
    ns = load_shim_functions(
        "_vnf_flush_nvl_entries",
        namespace={
            "_vnf_sys_mod": types.SimpleNamespace(
                _vnf_nvl_add_merge_suppressed=[1]),
        },
    )

    ns["_vnf_flush_nvl_entries"]("watch")


def test_nvl_direct_delta_defers_during_legacy_add_upgrade():
    """Nested add pre-capture cannot publish old ownership mid-upgrade."""
    ns = load_shim_functions(
        "_vnf_capture_untracked_nvl_delta",
        namespace={
            "_vnf_sys_mod": types.SimpleNamespace(
                _vnf_nvl_add_merge_suppressed=[1]),
        },
    )

    ns["_vnf_capture_untracked_nvl_delta"]("pre-add", True)


@pytest.mark.parametrize(
    ("legacy_recorded", "nested_recorded", "expected_current_rows"),
    [(False, False, 1), (True, False, 2), (True, True, 3)],
)
def test_nvl_boundary_flush_rescues_backlog_during_legacy_upgrade(
        legacy_recorded, nested_recorded, expected_current_rows):
    """A clear/hide boundary drains prior rows but not the old tracker's row."""
    published = []
    target = ("ARIA>", "Current line.")
    entries = [(None, "Backlog one."), (None, "Backlog two."), target]
    current_records = []
    if nested_recorded:
        entries.append(target)
        current_records.append((321, target[0], target[1], 0))
    if legacy_recorded:
        entries.append(target)
    counter = [len(entries)]
    active_record = [
        123, target[0], target[1], False, True, 1, 0, 0, False, 3,
    ]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_add_merge_suppressed=[1],
        _vnf_nvl_capture_reset_epoch=[0],
        _vnf_nvl_current_adds_during_legacy=current_records,
        _vnf_nvl_active_legacy_adds=[active_record],
    )
    store = types.SimpleNamespace(nvl_list=list(entries))
    ns = load_shim_functions(
        "_vnf_nvl_delta_start",
        "_vnf_prepare_legacy_boundary_entries",
        "_vnf_merge_forced_boundary_page_entries",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store,
                config=types.SimpleNamespace(nvl_list_length=None),
            ),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_entries_since_watch": entries,
            "_vnf_nvl_done_in_progress_entries": [],
            "_vnf_nvl_callback_occurrences": [],
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_watch_first_fp": [None],
            "_vnf_nvl_tracker_page_fp": [tuple(store.nvl_list)],
            "_vnf_nvl_added_since_watch": counter,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_strip_active_nvl_display_entries": (
                lambda rows: tuple(rows or ())),
            "_vnf_note_nvl_prepublished_callback": lambda *args: None,
            "_vnf_publish_forced_boundary_entry": (
                lambda entry, source, candidates:
                    published.append((entry, source)) or True),
            "_vnf_reconcile_equal_nvl_tail": lambda rows: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source:
                    published.append((entry, source)) or True),
        },
    )

    ns["_vnf_flush_nvl_entries"]("pre-clear", True)

    assert [entry for entry, _source in published] == [
        (None, "Backlog one."),
        (None, "Backlog two."),
    ] + [target] * expected_current_rows
    assert all(source == "pre-clear" for _entry, source in published)
    assert entries == []
    assert counter == [0]
    assert active_record[8] is legacy_recorded


@pytest.mark.parametrize(
    ("previous", "current", "window_limit", "expected_direct"),
    [
        (
            [(None, "A"), (None, "B")],
            [(None, "A"), (None, "C")],
            None,
            [(None, "C")],
        ),
        (
            [(None, "A"), (None, "A")],
            [(None, "A"), (None, "C")],
            2,
            [(None, "A"), (None, "C")],
        ),
    ],
)
def test_nvl_forced_boundary_uses_shared_page_delta_policy(
        previous, current, window_limit, expected_direct):
    """Off-cap replacements keep prefixes; capped ambiguity replays safely."""
    target = ("ARIA>", "Deferred exact row.")
    active_record = [
        123, target[0], target[1], False, True, 0, 0, 0, True, 0,
    ]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_capture_reset_epoch=[0],
        _vnf_nvl_current_adds_during_legacy=[],
        _vnf_nvl_active_legacy_adds=[active_record],
    )
    ns = load_shim_functions(
        "_vnf_nvl_delta_start",
        "_vnf_merge_forced_boundary_page_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(nvl_list=list(current)),
                config=types.SimpleNamespace(nvl_list_length=window_limit),
            ),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_tracker_page_fp": [tuple(previous)],
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_strip_active_nvl_display_entries": (
                lambda rows: tuple(rows or ())),
        },
    )

    result = ns["_vnf_merge_forced_boundary_page_entries"]([target])

    assert result == [target] + expected_direct


def test_nvl_forced_boundary_strips_temporary_display_occurrence():
    """An active do_display row is already owned by the exact add stream."""
    target = ("ARIA>", "Temporary current line.")
    pending_done = [(123, target[0], target[1], True)]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_capture_reset_epoch=[0],
        _vnf_nvl_current_adds_during_legacy=[],
        _vnf_nvl_active_legacy_adds=[
            [123, target[0], target[1], False, True, 0, 0, 0, True, 0],
        ],
    )
    ns = load_shim_functions(
        "_vnf_strip_active_nvl_display_entries",
        "_vnf_nvl_delta_start",
        "_vnf_merge_forced_boundary_page_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(nvl_list=[target]),
                config=types.SimpleNamespace(nvl_list_length=None),
            ),
            "_vnf_renpy_version": (7, 5, 2),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_nvl_entry_event": lambda entry: {
                "type": "dialogue", "character": entry[0],
                "text": entry[1], "mode": "nvl",
            },
            "_vnf_nvl_event_key": lambda event: (
                event.get("character"), event["text"]),
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
        },
    )

    result = ns["_vnf_merge_forced_boundary_page_entries"]([target])

    assert result == [target]
    assert pending_done == [(123, target[0], target[1], True)]


@pytest.mark.parametrize("published", [False, True])
def test_nvl_forced_boundary_marks_only_an_emitted_exact_occurrence(published):
    """Callback-first suppression must not leave reverse ownership behind."""
    entry = ("ARIA>", "One occurrence.")
    candidate = (entry, ("nested", 42), 3)
    notes = []
    candidates = [candidate]
    ns = load_shim_functions(
        "_vnf_publish_forced_boundary_entry",
        namespace={
            "_vnf_publish_nvl_entry": lambda value, source: published,
            "_vnf_note_nvl_prepublished_callback": (
                lambda *args: notes.append(args)),
        },
    )

    assert ns["_vnf_publish_forced_boundary_entry"](
        entry, "pre-clear", candidates) is published
    assert notes == ([(entry, ("nested", 42), 3)] if published else [])
    assert candidates == ([] if published else [candidate])


@pytest.mark.parametrize(
    ("engine_version", "stock_persists", "direct_row",
     "fresh_after_boundary"),
    [
        ((6, 99, 12, 4), True, (None, "Direct boundary row."), False),
        ((6, 99, 12, 4), True, ("ARIA>", "Current line."), False),
        ((6, 99, 13), False, ("ARIA>", "Current line."), False),
        ((7, 5, 2), False, ("ARIA>", "Current line."), False),
        ((7, 5, 2), False, (None, "Direct boundary row."), True),
    ],
)
def test_nvl_clear_boundary_does_not_resurrect_flushed_legacy_add(
        engine_version, stock_persists, direct_row, fresh_after_boundary):
    """A mid-wrapper clear publishes backlog/current once, before abandoning."""
    published = []
    flush_holder = [None]
    reset_holder = [None]
    claim_holder = [None]

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            if stock_persists:
                store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        NVLCharacter=FakeNVLCharacter,
        nvl_list=[(None, "Backlog one."), (None, "Backlog two.")],
    )
    native_list_type = type(json.loads("[]"))
    entries = native_list_type(store.nvl_list)
    counter = native_list_type((2,))
    pending_done = native_list_type()
    callback_occurrences = native_list_type()
    prepublished_callbacks = native_list_type()
    tracker_fp = [tuple(store.nvl_list)]
    original = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        counter[0] += 1
        entries.append((args[0], args[1]))
        pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = 4
    old_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        result = old_tracker(self, *args, **kwargs)
        store.nvl_list.append(direct_row)
        flush_holder[0]("pre-clear", True)
        if fresh_after_boundary:
            callback_event = {
                "type": "dialogue", "character": "ARIA>",
                "text": "Current line.", "mode": "nvl",
            }
            assert claim_holder[0](callback_event, "ARIA>") is True
            # A second boundary in the same cooperative wrapper must not
            # recreate ownership for the occurrence drained above.
            flush_holder[0]("pre-hide", True)
        reset_holder[0]()
        store.nvl_list[:] = []
        if fresh_after_boundary:
            old_tracker(self, *args, **kwargs)
        return result

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=native_list_type(),
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_capture_reset_epoch=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_nvl_delta_start",
        "_vnf_note_nvl_prepublished_callback",
        "_vnf_claim_nvl_prepublished_callback_event",
        "_vnf_prepare_legacy_boundary_entries",
        "_vnf_merge_forced_boundary_page_entries",
        "_vnf_publish_forced_boundary_entry",
        "_vnf_flush_nvl_entries",
        "_vnf_reset_nvl_capture_state",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store,
                config=types.SimpleNamespace(nvl_list_length=None),
            ),
            "_vnf_renpy_version": engine_version,
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_VNF_NATIVE_LIST_TYPE": native_list_type,
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_strip_active_nvl_display_entries": (
                lambda rows: tuple(rows or ())),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
            "_vnf_nvl_entries_since_watch": entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_done_in_progress_entries": (
                sys_state._vnf_nvl_done_in_progress_entries),
            "_vnf_nvl_callback_occurrences": callback_occurrences,
            "_vnf_nvl_prepublished_callbacks": prepublished_callbacks,
            "_vnf_nvl_entry_event": lambda entry: {
                "type": "dialogue" if entry[0] else "narration",
                "character": entry[0],
                "text": entry[1],
                "mode": "nvl",
            },
            "_vnf_nvl_event_key": lambda event: (
                event.get("character"), event["text"]),
            "_vnf_stringify": lambda value: (
                None if value is None else str(value)),
            "basestring": str,
            "_vnf_nvl_watch_last_len": [2],
            "_vnf_nvl_watch_first_fp": [tuple(store.nvl_list)],
            "_vnf_nvl_added_since_watch": counter,
            "_vnf_reconcile_equal_nvl_tail": lambda rows: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source:
                    published.append((entry, source)) or True),
        },
    )
    flush_holder[0] = ns["_vnf_flush_nvl_entries"]
    reset_holder[0] = ns["_vnf_reset_nvl_capture_state"]
    claim_holder[0] = ns["_vnf_claim_nvl_prepublished_callback_event"]

    ns["_vnf_install_nvl_add_tracker"]()
    character = FakeNVLCharacter()
    character.do_add("ARIA>", "Current line.")

    assert [entry for entry, _source in published] == [
        (None, "Backlog one."),
        (None, "Backlog two."),
        ("ARIA>", "Current line."),
        direct_row,
    ]
    callback_event = {
        "type": "dialogue", "character": "ARIA>",
        "text": "Current line.", "mode": "nvl",
    }
    assert ns["_vnf_claim_nvl_prepublished_callback_event"](
        callback_event, "ARIA>") is (not fresh_after_boundary)
    assert ns["_vnf_claim_nvl_prepublished_callback_event"](
        callback_event, "ARIA>") is False
    expected_fresh = [("ARIA>", "Current line.")] if fresh_after_boundary else []
    assert entries == expected_fresh
    assert pending_done == ([
        (id(character), "ARIA>", "Current line.", False),
    ] if fresh_after_boundary else [])
    assert counter == [1 if fresh_after_boundary else 0]
    assert sys_state._vnf_nvl_capture_reset_epoch == [1]
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


def test_nvl_character_callback_claims_boundary_published_row_before_push():
    callback = function_node(parse_shim_python(), "_vnf_character_callback")
    source = ast.unparse(callback)

    claim = "_vnf_claim_nvl_prepublished_callback_event(ev, who)"
    assert source.index(claim) < source.index("_vnf_publish_story_event(ev, _fast_parent)")
    assert source.index(claim) < source.index(
        "_vnf_note_nvl_callback_event(ev, who)")


def test_character_callback_observes_rollback_before_reading_story():
    callback = function_node(parse_shim_python(), "_vnf_character_callback")
    source = ast.unparse(callback)

    assert source.index("_vnf_engine_entry(_vnf_observe_rollback_resume)") < source.index(
        "_vnf_get_last_say()")


def test_nvl_add_tracker_does_not_stack_across_foreign_outer_wrapper():
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=type(json.loads("[]"))((0,)),
        _vnf_nvl_entries_since_watch=type(json.loads("[]"))())
    renpy = types.SimpleNamespace(
        store=types.SimpleNamespace(NVLCharacter=FakeNVLCharacter))
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": renpy,
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()
    tracker = FakeNVLCharacter.do_add

    def foreign_wrapper(self, *args, **kwargs):
        return tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_add = foreign_wrapper
    ns["_vnf_install_nvl_add_tracker"]()
    FakeNVLCharacter().do_add("ARIA>", "Line")

    assert FakeNVLCharacter.do_add is foreign_wrapper
    assert sys_state._vnf_nvl_added_since_watch == [1]
    assert sys_state._vnf_nvl_entries_since_watch == [("ARIA>", "Line")]


def test_nvl_add_tracker_retires_boundary_marker_inside_suppressed_chain():
    """A nested add is a fresh occurrence even while an outer add is active."""
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    native_list_type = type(json.loads("[]"))
    prepublished = native_list_type((
        (("nested", 1), 0, "ARIA>", "Same line.", None),
    ))
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=native_list_type((0,)),
        _vnf_nvl_entries_since_watch=native_list_type(),
        _vnf_nvl_add_merge_suppressed=native_list_type((1,)),
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(NVLCharacter=FakeNVLCharacter)),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_prepublished_callbacks": prepublished,
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()

    FakeNVLCharacter().do_add("ARIA>", "Same line.")

    assert prepublished == []
    assert sys_state._vnf_nvl_entries_since_watch == [
        ("ARIA>", "Same line."),
    ]
    assert sys_state._vnf_nvl_add_merge_suppressed == [1]


def test_nvl_add_tracker_does_not_stack_on_delegating_subclass():
    class BaseNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=type(json.loads("[]"))((0,)),
        _vnf_nvl_entries_since_watch=type(json.loads("[]"))())
    store = types.SimpleNamespace(NVLCharacter=BaseNVLCharacter)
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(store=store),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()
    tracked_base = BaseNVLCharacter.do_add

    class DerivedNVLCharacter(BaseNVLCharacter):
        def do_add(self, *args, **kwargs):
            return tracked_base(self, *args, **kwargs)

    store.NVLCharacter = DerivedNVLCharacter
    ns["_vnf_install_nvl_add_tracker"]()
    DerivedNVLCharacter().do_add("ARIA>", "Line")

    assert DerivedNVLCharacter.do_add is not tracked_base
    assert sys_state._vnf_nvl_added_since_watch == [1]
    assert sys_state._vnf_nvl_entries_since_watch == [("ARIA>", "Line")]


def test_nvl_watcher_partial_callback_tail_never_drops_changed_row():
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    original_rows = [(None, "A"), (None, "B"), (None, "C")]
    last_len = [3]
    page_fp = [None]
    store = types.SimpleNamespace(nvl_list=original_rows)
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=3)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": [2],
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)
    appended = {"type": "narration", "text": "E", "mode": "nvl"}
    pushed.append(appended)
    occurrence_ns["_vnf_note_nvl_callback_event"](appended)

    store.nvl_list = [(None, "B"), (None, "D"), (None, "E")]
    ns["_vnf_flush_nvl_entries"]("watch")

    # D's callback was missed, so it must be visible through the fallback.
    assert {event["text"] for event in pushed} == {"D", "E"}
    assert occurrences == []
    assert last_len == [3]


def test_nvl_watcher_equal_bounded_roll_consumes_all_callback_markers():
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    rows = [("ARIA>", "Again."), ("ARIA>", "Again.")]
    last_len = [2]
    page_fp = [None]
    store = types.SimpleNamespace(nvl_list=rows)
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=2)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": [2],
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](rows)
    callback_event = {
        "type": "dialogue", "character": "ARIA>",
        "text": "Again.", "mode": "nvl",
    }
    pushed.append(callback_event)
    occurrence_ns["_vnf_note_nvl_callback_event"](
        callback_event, "aria_nvl")
    pushed.append(callback_event.copy())
    occurrence_ns["_vnf_note_nvl_callback_event"](
        callback_event, "aria_nvl")

    # At a bounded window, another identical occurrence rolls the page into
    # the same semantic snapshot. The callback is the occurrence signal.
    store.nvl_list = [("ARIA>", "Again."), ("ARIA>", "Again.")]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert pushed == [callback_event, callback_event]
    assert occurrences == []
    assert last_len == [2]


def test_menu_caption_is_not_attributed_to_the_previous_speaker():
    """The live Echoes canteen repro: Marcus spoke last, the caption is
    Elara's interior prompt, and Ren'Py narrates it with a stale
    _last_say_who still pointing at him."""
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who="marcus",
        last_say_what="You have that look. The one from the review board.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
        return_state=True,
    )

    callback("begin", False, what="Should I tell him?")

    assert pushed == []
    ev = state.pending_menu_caption[0]
    assert ev["type"] == "narration"
    assert "character" not in ev
    assert ev["text"] == "Should I tell him?"
    assert ev["menu_caption"] is True


def test_menu_caption_moves_atomically_into_the_next_choice_request_items():
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who="marcus",
        last_say_what="You have that look.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
        return_state=True,
    )
    callback("begin", False, what="Should I tell him?")
    choices = [
        {"index": 1, "label": "Tell him", "caption": False,
         "disabled": False},
        {"index": 2, "label": "Yes", "caption": False,
         "disabled": False},
    ]

    # Even if publication is delayed until after another poll/command, there
    # is no standalone caption event to overtake or be consumed separately.
    assert pushed == []
    state.attach_pending_menu_caption(choices)

    assert choices[0] == {
        "index": None,
        "label": "Should I tell him?",
        "caption": True,
        "disabled": False,
    }
    assert state.pending_menu_caption[0]["text"] == "Should I tell him?"
    state.commit_pending_menu_caption()
    assert state.pending_menu_caption == [None]
    state.attach_pending_menu_caption(choices)
    assert [item["label"] for item in choices] == [
        "Should I tell him?", "Tell him", "Yes",
    ]


def test_menu_caption_handoff_dedups_an_inline_renpy_caption():
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who=None,
        last_say_what="",
        return_state=True,
    )
    callback("begin", False, what="Which route?")
    choices = [
        {"index": None, "label": "Which route?", "caption": True,
         "disabled": False},
        {"index": 1, "label": "North", "caption": False,
         "disabled": False},
    ]

    state.attach_pending_menu_caption(choices)

    assert pushed == []
    assert [item["label"] for item in choices] == ["Which route?", "North"]
    assert state.pending_menu_caption[0]["text"] == "Which route?"
    state.commit_pending_menu_caption()
    assert state.pending_menu_caption == [None]


def test_attached_menu_caption_survives_until_exception_fallback_flush():
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who=None,
        last_say_what="",
        return_state=True,
    )
    callback("begin", False, what="Continue?")
    choices = [
        {"index": 1, "label": "Yes", "caption": False,
         "disabled": False},
    ]

    state.attach_pending_menu_caption(choices)
    # Simulate a transform/control-flow exception before push_request.
    state.flush_pending_menu_caption()

    assert [event["text"] for event in pushed] == ["Continue?"]
    assert choices[0]["label"] == "Continue?"


def test_staged_menu_caption_flushes_once_without_a_choice_request():
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who=None,
        last_say_what="",
        return_state=True,
    )
    callback("begin", False, what="Continue?")

    state.flush_pending_menu_caption()
    state.flush_pending_menu_caption()

    assert [event["text"] for event in pushed] == ["Continue?"]
    assert pushed[0]["menu_caption"] is True


def test_menu_wrapper_attaches_caption_before_request_publication():
    wrapper = ast.unparse(
        function_node(parse_shim_python(), "_wrapper_inner")
    )

    assert wrapper.index("_vnf_attach_pending_menu_caption(choices)") < (
        wrapper.index("_full_items = _VNF_NATIVE_LIST_TYPE()")
    ) < wrapper.index("request_scope.publish(")
    assert wrapper.index("request_scope.publish(") < wrapper.index(
        "_vnf_commit_pending_menu_caption()")


def test_menu_caption_handoff_uses_nonrollback_native_state():
    source = SHIM.read_text(encoding="utf-8")

    assert "_vnf_sys_mod._vnf_pending_menu_caption = _VNF_NATIVE_LIST_TYPE" in source
    assert "_vnf_commit_pending_menu_caption()" in ast.unparse(
        function_node(parse_shim_python(), "_vnf_after_load_callback"))
    assert "_vnf_commit_pending_menu_caption()" in ast.unparse(
        function_node(parse_shim_python(), "_vnf_finish_rollback_resume"))


def test_renpy7_narrator_menu_restores_engine_joined_captions_from_ast():
    """Old callbacks omit what and narrator_menu removes captions from items."""
    evaluated = []
    renpy = types.SimpleNamespace(
        config=types.SimpleNamespace(narrator_menu=True),
        python=types.SimpleNamespace(
            py_eval=lambda expression: evaluated.append(expression)),
    )
    ns = load_shim_functions(
        "_vnf_restore_raw_menu_captions",
        namespace={
            "renpy": renpy,
            "basestring": str,
            "_vnf_is_mapping": lambda value: hasattr(value, "get"),
        },
    )
    choices = [{
        "index": 1, "label": "Tell him", "caption": False,
        "disabled": False,
    }]
    raw = [
        {"label": "Should I tell him?", "condition": "visible",
         "is_caption": True},
        {"label": "Hidden prompt", "condition": "hidden",
         "is_caption": True},
        {"label": "Tell him", "condition": "visible",
         "is_caption": False},
    ]

    result = ns["_vnf_restore_raw_menu_captions"](
        choices, raw, lambda value: value)

    assert [item["label"] for item in result] == [
        "Should I tell him?\nHidden prompt", "Tell him",
    ]
    assert result[0]["caption"] is True
    assert evaluated == []
    assert '"is_caption": is_caption' in SHIM.read_text(encoding="utf-8")


def test_joined_raw_menu_caption_dedups_the_rendered_screen_payload():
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
    client._queue_post = lambda *_args, **_kwargs: {"ok": True}
    client.push_request(
        "choice_request",
        choices=["Tell him"],
        full_items=[
            {"label": "Caption A\nCaption B", "is_caption": True},
            {"label": "Tell him", "is_caption": False},
        ],
    )

    scraped = client._dedup_event({
        "type": "screen_content",
        "texts": ["Caption A\nCaption B", "Tell him"],
    })

    assert scraped["texts"] == ["Tell him"]


def test_character_say_before_a_menu_keeps_its_speaker():
    """A genuine say is a Say node at execution time — untouched."""
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="marcus",
        last_say_what="Protocol says he has a point.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
    )

    callback("begin", True, what="Protocol says he has a point.")

    assert len(pushed) == 1
    ev = pushed[0]
    assert ev["type"] == "dialogue"
    assert ev["character"] == "Dr. Chen"
    assert ev["text"] == "Protocol says he has a point."
    assert "menu_caption" not in ev


def test_adv_callback_preserves_existing_outer_whitespace_contract():
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who=None,
        last_say_what="  Deliberate spacing.  ",
    )

    callback("begin", True, what="  Deliberate spacing.  ")

    assert pushed[0]["text"] == "  Deliberate spacing.  "


def test_adv_callback_preserves_whitespace_only_event_contract():
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who=None,
        last_say_what="   ",
    )

    callback("begin", True, what="   ")

    assert pushed[0]["text"] == "   "


def test_nvl_menu_caption_is_narration_too():
    """`nvl menu:` is the same ast.Menu path; only the mode differs."""
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who="marcus",
        last_say_what="You have that look.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
        mode="nvl",
        return_state=True,
    )

    callback("begin", False, what="How much do I tell him?")

    assert pushed == []
    ev = state.pending_menu_caption[0]
    assert ev["type"] == "narration"
    assert "character" not in ev
    assert ev["mode"] == "nvl"
    assert ev["text"] == "How much do I tell him?"
    assert ev["menu_caption"] is True


def test_interacting_say_under_a_menu_node_keeps_its_speaker():
    """Renamed from test_menu_redisplay_of_the_preceding_say_keeps_its_
    speaker (2026-08-15): its premise was wrong.  Neither engine re-says
    the preceding line under the Menu node -- ast.Menu.execute() narrates
    only its caption items -- so the case it named cannot occur.  What
    the assertion really pins is the interact discriminator: Menu.execute
    says ONLY with interact=False, so a say that arrives with
    interact=True while a Menu node is current did not come from the
    menu and must keep its speaker."""
    callback, pushed = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who="marcus",
        last_say_what="Protocol says he has a point.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
    )

    callback("begin", True, what="Protocol says he has a point.")

    assert len(pushed) == 1
    assert pushed[0]["type"] == "dialogue"
    assert pushed[0]["character"] == "Dr. Chen"


def test_menu_caption_repeating_the_previous_line_is_still_narration():
    """A recorded case.  The first cut of this guard escaped
    when the caption text EQUALLED the previous say's, on the theory that
    Ren'Py was re-displaying that say.  A caption is free to repeat the
    line before it -- "Should I tell him?" said aloud, then posed again
    as the choice prompt -- and the equality escape published the prompt
    as the previous speaker's dialogue, where the dedup could even
    swallow it whole.  Menu context plus interact=False plus the callback
    carrying its own `what` is authoritative; text equality is not."""
    callback, pushed, state = _character_callback_env(
        node=_FakeMenuNode(),
        last_say_who="marcus",
        last_say_what="Should I tell him?",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
        return_state=True,
    )

    callback("begin", False, what="Should I tell him?")

    assert pushed == []
    ev = state.pending_menu_caption[0]
    assert ev["type"] == "narration"
    assert "character" not in ev
    assert ev["text"] == "Should I tell him?"
    assert ev["menu_caption"] is True


def test_say_captioned_menu_emits_exactly_one_attributed_line():
    """`menu:` with a `chen "..."` say menuitem, end to end.

    parser.parse_menu() compiles that line into its OWN ast.Say node
    (finish_say(..., interact=False)) placed before the Menu node, so it
    executes under a Say node and keeps its speaker.  The Menu node that
    follows adds no narration of its own; the only say it can raise is
    config.choice_empty_window's EMPTY one, whose blank `what` makes the
    shim fall back to _last_say_what -- the line just published.  Exactly
    one correctly attributed line: no duplicate, no loss."""
    callback, pushed, state = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="marcus",
        last_say_what="Protocol says he has a point.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
        return_state=True,
    )

    # 1. The say menuitem, executing as its own non-interacting Say node.
    callback("begin", False, what="Protocol says he has a point.")

    assert len(pushed) == 1
    assert pushed[0]["type"] == "dialogue"
    assert pushed[0]["character"] == "Dr. Chen"
    assert "menu_caption" not in pushed[0]

    # 2. The Menu node, raising config.choice_empty_window's empty say.
    state.node = _FakeMenuNode()
    callback("begin", False, what="")

    assert len(pushed) == 1


def test_textless_menu_say_on_renpy_7_keeps_the_previous_speaker():
    """Ren'Py 7.x/6.x never pass `what` to character callbacks (7.5.2
    character.py: c("begin", interact=interact, type=type, **cb_args)),
    so a menu caption there arrives with no text of its own and `what`
    falls back to _last_say_what -- the PREVIOUS line.  Narrating that
    would change the dedup key and emit a phantom narration duplicate;
    keeping the speaker lets the dedup drop it."""
    callback, pushed, state = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="marcus",
        last_say_what="You have that look.",
        characters={"marcus": _FakeCharacter("Dr. Chen")},
        return_state=True,
    )

    callback("begin", True, what="You have that look.")
    assert len(pushed) == 1

    state.node = _FakeMenuNode()
    callback("begin", False)          # no `what` kwarg at all

    assert len(pushed) == 1


def test_auto_advance_never_fires_inside_a_menu_interaction():
    """2026-08-18 Echoes wait-door 5/5 repro.

    The periodic auto-advance dismisser guards menus by request id and by
    renpy.get_screen("choice") -- but NVL menus (and any custom menu
    screen) never show "choice", and during the wrapper's pacing window
    the request id is still None.  A menu opened directly from another
    menu's arm, with no say line in between to reset the stale-say timer,
    was therefore dismissed instantly with end_interaction(True): True ==
    1 picked the FIRST item, and the resolution carried no shim flag, so
    the wrapper logged it as a user choice.  The wrapper's context
    marker (_vnf_current_menu_context) is set before the interaction
    starts and cleared in its finally, so it is the one guard that covers
    every menu shape for the whole window -- pin that it sits between the
    choice-screen check and the stale-say dismissal.
    """
    source = SHIM.read_text(encoding="utf-8")

    start = source.index("    def _vnf_periodic_auto_advance():")
    end = source.index("\n    # Do NOT enable auto-advance during init", start)
    fn = source[start:end]

    owner_pos = fn.index("_vnf_interaction_owner()")
    dismiss_pos = fn.index("renpy.exports.end_interaction(True)")
    assert owner_pos < dismiss_pos
    owner = function_node(parse_shim_python(), "_vnf_interaction_owner")
    assert any(isinstance(node, ast.Name) and node.id == "_vnf_current_menu_context"
               for node in ast.walk(owner))


def test_auto_advance_refreshes_custom_overlay_guard_before_dismissal():
    """A just-opened call-screen must beat a stale say-line timer."""
    source = SHIM.read_text(encoding="utf-8")
    start = source.index("    def _vnf_periodic_auto_advance():")
    end = source.index("\n    # Do NOT enable auto-advance during init", start)
    fn = source[start:end]

    delay_pos = fn.index("if now - _started < _adv_delay:")
    refresh_pos = fn.index("if _vnf_refresh_transform_pause_reasons():")
    dismiss_pos = fn.index("renpy.exports.end_interaction(True)")
    assert delay_pos < refresh_pos < dismiss_pos


def test_disabled_return_buttons_stay_scraped_and_stale_drop_sees_them():
    """DISABLED-INTERACTION CONTRACT (2026-08-18): never actable, still
    listed.  Two shim-side halves, pinned together:

    1. The scraper used to bail (`return`) on an insensitive Return-class
       button, dropping the widget from the scrape entirely; it must fall
       through (`continue`) so the button record keeps it visible with
       is_disabled True, while skipping the actable choice/value_map
       registration.
    2. The stale-drop must treat a disabled augmenter entry as rendered
       when ANY scraped button flagged is_disabled matches its label —
       actable ChoiceReturn labels alone can never contain a disabled
       widget (value-disabled menu items render with action None), which
       is exactly how Echoes' greyed one-shots were stale-dropped out of
       every game_state.
    """
    source = SHIM.read_text(encoding="utf-8")

    # Half 1: inside the Return-action branch, the disabled arm continues
    # (falls through to the button record) instead of returning.
    ret_branch = source.index('if fact["kind"] == "returning":')
    branch = source[ret_branch:ret_branch + 1200]
    disabled_arm = branch.index("if _btn_disabled:")
    is_return_set = branch.index("is_return = True")
    arm = branch[disabled_arm:is_return_set]
    assert "continue" in arm
    # No bare `return` STATEMENT in the arm (the prose mentions the old
    # one) — a return here is the regression that hid the widget.
    assert not re.search(r"^\s*return\s*$", arm, re.M)

    # Half 2: disabled ChoiceReturns never enter the actable scraped
    # labels, but their widget identity still retains the canonical disabled
    # row when a screen transform changes its rendered text.
    ns = _load_choice_merge_fns()
    labels = ns["_vnf_actable_scraped_choice_labels"]
    rendered = ns["_vnf_disabled_choice_is_rendered"]

    class ChoiceReturn:
        def __init__(self, value):
            self.value = value

    canonical = {
        "label": "Pay the toll. (too expensive)",
        "index": None,
        "caption": False,
        "disabled": True,
        "_choice_value": 7,
    }
    button = {
        "label": "Pay the toll.",
        "actions": ["ChoiceReturn"],
        "is_disabled": True,
        "_action_obj": ChoiceReturn(7),
    }
    scraped = labels([button], [])
    assert scraped == []
    assert rendered(canonical, [button]) is True

    # A different disabled return value is not allowed to keep a stale row.
    button["_action_obj"] = ChoiceReturn(8)
    assert rendered(canonical, [button]) is False

    # Match the enabled identity hardening: None is not an identity and must
    # never retain an unrelated disabled row.
    canonical["_choice_value"] = None
    button["_action_obj"] = ChoiceReturn(None)
    assert rendered(canonical, [button]) is False


def test_pref_stash_survives_a_killed_session():
    """2026-08-18 live-reported fade loss: turbo/fast-forward mutate
    renpy.game.preferences, which PERSIST — a killed session left
    transitions=0/text_cps=0 for every later user session. The stash
    keeps the pre-mutation values in persistent data; init reconciles."""
    logged = []
    persistent = types.SimpleNamespace(_vnf_stashed_prefs=None)
    prefs = types.SimpleNamespace(text_cps=45, transitions=2, afm_enable=False)
    ns = load_shim_functions('_vnf_stash_pref', '_vnf_unstash_pref', '_vnf_reconcile_stashed_prefs', namespace={
        "renpy": types.SimpleNamespace(game=types.SimpleNamespace(persistent=persistent, preferences=prefs)),
        "_vnf_log": logged.append,
    })

    # Turbo applies: stash, then mutate. First writer wins per key.
    ns["_vnf_stash_pref"]("transitions", 2)
    ns["_vnf_stash_pref"]("text_cps", 45)
    ns["_vnf_stash_pref"]("text_cps", 0)      # later writer must NOT win
    prefs.transitions = 0
    prefs.text_cps = 0
    # Session killed here -- in-memory restore never runs. Next init:
    ns["_vnf_reconcile_stashed_prefs"]()
    assert prefs.transitions == 2
    assert prefs.text_cps == 45
    assert persistent._vnf_stashed_prefs is None

    # Clean cycle: stash + restore + unstash leaves nothing behind.
    ns["_vnf_stash_pref"]("transitions", 2)
    prefs.transitions = 0
    prefs.transitions = 2
    ns["_vnf_unstash_pref"]("transitions")
    assert persistent._vnf_stashed_prefs is None

    # Values alone carry no provenance. Both are valid player preferences,
    # so an empty stash must leave them exactly as the player selected them.
    prefs.transitions = 0
    prefs.text_cps = 0
    ns["_vnf_reconcile_stashed_prefs"]()
    assert prefs.transitions == 0
    assert prefs.text_cps == 0


def test_back_refuses_to_resolve_a_live_choice_menu():
    """`back` must never send a naked Return() into a live menu.

    Ren'Py resolves the MENU with a queued Return — it PICKS an option
    (resolved_by=shim) and runs that arm's side effects. One live run
    (2026-08-19) tripled its storage inventory this way: three back calls,
    three re-executions of the collection arm, 10 minutes each, duplicated
    items persisting to the finale (bridge/logs 102243, seqs 1868-1949).
    Same family as the wait-door auto-advance menu guard.
    """
    src = SHIM.read_text(encoding="utf-8")
    start = src.index("def _vnf_cmd_back")
    end = src.index("def _vnf_cmd_inspect", start)
    body = src[start:end]
    # Only Ren'Py's game-menu wrapper has a generic Return contract. Unknown
    # custom call screens must fail closed before the live-choice and generic
    # fallback paths.
    assert "_vnf_interaction_owner()" in body
    assert "if _generic_game_menu:" in body
    assert "elif _called_screen and not _covered_overlay:" in body
    assert 'not in (None, "choice", "nvl")' in body
    assert "A custom modal is active" in body
    assert 'elif owner["menu"]:' in body
    assert "a choice is on screen, and going back here" in body
    # Return is confined to the proven game-menu wrapper.
    assert "Return()" in body
    custom_guard_pos = body.index("A custom modal is active")
    called_guard_pos = body.index("elif _called_screen and not _covered_overlay:")
    registered_overlay_pos = body.index("elif _back_target:")
    choice_guard_pos = body.index('elif owner["menu"]:')
    return_positions = [
        index for index in range(len(body))
        if body.startswith("_vnf_queue_back_action(Return()", index)
    ]
    assert len(return_positions) == 1
    assert called_guard_pos < registered_overlay_pos
    assert return_positions[0] < custom_guard_pos < choice_guard_pos


def test_back_on_a_called_screen_names_it_and_points_at_rewind():
    """In a recorded session, back() refused 4/4 times on this game's `call screen`
    consoles (byte-identical error, no screen name, no next step).  The
    refusal itself is correct -- see the class comment above -- but the
    message must now name the screen and point at rewind() as the tool
    that DOES roll back through it."""
    events = _run_cmd_back(called_screen="observatory_hud")

    assert len(events) == 1
    result = events[0]
    assert result["success"] is False
    assert "observatory_hud" in result["error"]
    assert "act() on its visible Close or Release control" in result["error"]
    assert "rewind()" in result["error"]
    assert "moves the story backward" in result["error"]


@pytest.mark.parametrize("tag", ["equipment_screen", "evidence_screen"])
def test_back_hides_registered_panel_without_resolving_underlying_call(tag):
    caller = types.SimpleNamespace(transient=True)
    panel = types.SimpleNamespace(transient=False)
    # Enumeration order must not pick the called map as the Hide target.
    events = _run_cmd_back(
        called_screen="observatory_map", modal=tag,
        screens=[(tag, panel), ("observatory_map", caller)],
        registered=[tag, "observatory_map"])
    assert events[0]["queued"][0] == "Hide"
    assert events[0]["target"] == tag
    assert "success" not in events[0]
    assert _run_cmd_back(called_screen="observatory_map")[0]["success"] is False


@pytest.mark.parametrize("transient,registered,passive", [
    (True, True, False), (False, False, False), (False, True, True),
])
def test_back_does_not_hide_unproven_panel_over_called_screen(
        transient, registered, passive):
    events = _run_cmd_back(
        called_screen="observatory_map", modal="panel",
        screens=[("panel", types.SimpleNamespace(transient=transient))],
        registered=["panel"] if registered else [],
        passive=["panel"] if passive else [])
    assert events[0]["success"] is False


def test_back_panel_then_called_map_with_real_screen_probes():
    from test_visible_action_scrape import NativeScreen, native_screen_roots
    events = []
    screens = {
        "observatory_map": NativeScreen(transient=True, modal=False),
        "equipment_screen": NativeScreen(transient=False, modal=True),
    }
    ns = load_shim_functions(
        "_vnf_cmd_back", "_vnf_has_modal_overlay",
        "_vnf_has_transient_custom_screen", "_vnf_is_generic_game_menu_showing",
        namespace={
            "_vnf_native_action_queue": None,
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_get_showing_screens": lambda: list(screens.items()),
            "_vnf_overlay_screens": set(screens),
            "_vnf_passive_overlay_screens": set(),
            "_vnf_current_menu_context": [None],
            "_vnf_game_allows_rewind": lambda: True,
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(main_menu=False),
                context=lambda: types.SimpleNamespace(_menu=False),
                exports=types.SimpleNamespace(
                    get_screen=lambda tag, layer=None: screens.get(tag),
                    current_interact_type=lambda: "screen")),
            "Return": lambda: ("Return",),
            "Hide": lambda tag, _layer=None: ("Hide", tag),
        })
    native_screen_roots(ns, lambda: list(screens.items()))
    ns["_vnf_queue_back_action"] = lambda action, args, **kw: ns.update(_vnf_native_action_queue=action)
    ns["_vnf_cmd_back"]("back", {"overlays_only": True})
    assert ns["_vnf_native_action_queue"] == ("Hide", "equipment_screen")
    assert events == []
    del screens["equipment_screen"]
    ns["_vnf_native_action_queue"] = None
    ns["_vnf_cmd_back"]("back", {"overlays_only": True})
    assert ns["_vnf_native_action_queue"] is None
    assert events[-1]["success"] is False
    assert "observatory_map" in events[-1]["error"]


def test_back_on_a_custom_modal_names_it_and_points_at_rewind():
    events = _run_cmd_back(modal="custom_confirm_screen")

    assert len(events) == 1
    result = events[0]
    assert result["success"] is False
    # The literal phrase existing tests pin must survive verbatim.
    assert "A custom modal is active" in result["error"]
    assert "custom_confirm_screen" in result["error"]
    assert "rewind()" in result["error"]
    assert "moves the story backward" in result["error"]


@pytest.mark.parametrize("modal,called", [("custom_confirm_screen", None), (None, "observatory_map")])
def test_back_refusals_do_not_offer_rewind_when_the_game_disables_it(modal, called):
    # Roadwarden disables rollback, yet back's refusals said to
    # call rewind().
    events = _run_cmd_back(modal=modal, called_screen=called, rewind=False)
    error = events[0]["error"]
    assert "rewind()" not in error and "this game disables rewind" in error


def test_called_screen_requires_engine_screen_interaction_before_refining_name():
    node = function_node(parse_shim_python(), '_vnf_has_transient_custom_screen')
    body = ast.unparse(node)
    assert body.index("current_interact_type() != 'screen'") < body.index("getattr(screen, 'transient', False)")


def test_generic_game_menu_requires_renpy_menu_context():
    src = SHIM.read_text(encoding="utf-8")
    start = src.index("def _vnf_is_generic_game_menu_showing")
    end = src.index("def _vnf_has_modal_overlay", start)
    body = src[start:end]

    # A custom ``call screen`` may legally declare ``tag menu``. Only the
    # dedicated game-menu context gives that tag Ren'Py's generic Return
    # contract; outside it, transient ownership must fail closed.
    assert 'getattr(renpy.context(), "_menu", False)' in body
    assert 'renpy.exports.current_interact_type() == "screen"' in body
    assert '_tag == "menu"' in body

    context = types.SimpleNamespace(_menu=False)
    interact_type = ["screen"]
    screen = types.SimpleNamespace(transient=True)
    screens = [("menu", screen)]
    renpy = types.SimpleNamespace(
        store=types.SimpleNamespace(main_menu=False),
        context=lambda: context,
        exports=types.SimpleNamespace(
            get_screen=lambda _tag: None,
            current_interact_type=lambda: interact_type[0],
        ),
    )
    ns = load_shim_functions(
        "_vnf_is_generic_game_menu_showing",
        "_vnf_has_transient_custom_screen",
        namespace={
            "renpy": renpy,
            "_vnf_get_showing_screens": lambda: screens,
        },
    )

    assert not ns["_vnf_is_generic_game_menu_showing"]()
    assert ns["_vnf_has_transient_custom_screen"]() == "menu"

    context._menu = True
    interact_type[0] = "misc"
    assert ns["_vnf_is_generic_game_menu_showing"]()
    assert ns["_vnf_has_transient_custom_screen"]() is None

    renpy.store.main_menu = True
    assert not ns["_vnf_is_generic_game_menu_showing"]()
    assert ns["_vnf_is_generic_game_menu_showing"](allow_main_menu=True)
    renpy.exports.get_screen = lambda tag: screen if tag == "main_menu" else None
    assert not ns["_vnf_is_generic_game_menu_showing"](allow_main_menu=True)
    renpy.exports.get_screen = lambda tag: None
    interact_type[0] = "screen"
    assert not ns["_vnf_is_generic_game_menu_showing"](allow_main_menu=True)
    renpy.store.main_menu = False

    interact_type[0] = "screen"
    assert not ns["_vnf_is_generic_game_menu_showing"]()
    assert ns["_vnf_has_transient_custom_screen"]() == "menu"

    for reserved_tag in ("choice", "nvl"):
        screens[:] = [(reserved_tag, screen)]
        assert ns["_vnf_has_transient_custom_screen"]() == reserved_tag

    interact_type[0] = "menu"
    for builtin_tag in ("choice", "nvl"):
        screens[:] = [(builtin_tag, screen)]
        assert ns["_vnf_has_transient_custom_screen"]() is None


def test_screen_scrape_carries_explicit_main_menu_provenance():
    src = SHIM.read_text(encoding="utf-8")
    start = src.index("def _vnf_scrape_visible_screens")
    body = src[start:]

    # Rule D2: main_menu is the main-menu context (the store-reset window the
    # bridge relies on); rule D1 "the title is showing" is title_showing.
    assert "_title_flag = _vnf_title_showing()" in body
    assert "main_menu=bool(_at_mm), title_showing=bool(_title_flag)," in body
    assert 'main_menu=ev.get("main_menu", False)' in body


def test_orphan_choice_resync_does_not_bypass_deferred_pacing():
    source = SHIM.read_text(encoding="utf-8")
    start = source.index("        # --- Orphan choice detection ---")
    end = source.index("        if vnf_player.debug:", start)
    orphan_block = source[start:end]

    assert (
        "and _vnf_request.request_id is None\n"
        "                    and _vnf_deferred_choice[0] is None\n"
        "                    and _vnf_current_menu_context[0] is not None"
        in orphan_block
    )


def test_modern_overlay_self_heals_missing_command_poller_screen():
    module = parse_shim_python()
    overlay = function_node(module, "_vnf_overlay")
    shown = set()
    calls = []

    def show_screen(name):
        calls.append(name)
        shown.add(name)

    namespace = {
        "renpy": types.SimpleNamespace(
            get_screen=lambda name: name if name in shown else None,
            exports=types.SimpleNamespace(show_screen=show_screen),
        ),
        "vnf_player": types.SimpleNamespace(enabled=False, debug=False),
    }
    exec(
        compile(ast.Module(body=[overlay], type_ignores=[]), SHIM, "exec"),
        namespace,
    )
    run_overlay = namespace["_vnf_overlay"]

    run_overlay()
    assert calls == []

    namespace["vnf_player"].enabled = True
    shown.add("vnf_command_poller")
    run_overlay()
    assert calls == []

    shown.remove("vnf_command_poller")
    run_overlay()
    run_overlay()
    assert calls == ["vnf_command_poller"]

    shown.remove("vnf_command_poller")
    run_overlay()
    assert calls == ["vnf_command_poller", "vnf_command_poller"]

    registrations = []
    for node in ast.walk(module):
        if not isinstance(node, ast.If):
            continue
        if not (
            isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and isinstance(node.test.operand, ast.Name)
            and node.test.operand.id == "_vnf_is_renpy6"
        ):
            continue
        for child in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            if not isinstance(child, ast.Call) or not child.args:
                continue
            if not (
                isinstance(child.func, ast.Name)
                and child.func.id == "_vnf_register_engine_callback"
                and len(child.args) == 2
                and isinstance(child.args[0], ast.Constant)
                and child.args[0].value == "overlay_functions"
                and isinstance(child.args[1], ast.Name)
                and child.args[1].id == "_vnf_overlay"
            ):
                continue
            registrations.append(child)
    assert len(registrations) == 1


def test_host_pointer_motion_can_be_disabled_for_unattended_runs():
    src = SHIM.read_text(encoding="utf-8")

    assert "self.move_host_pointer = True" in src
    tracker_start = src.index("def is_user_active(self):")
    tracker_end = src.index("_vnf_mouse = _VNFMouseTracker()", tracker_start)
    assert "if not vnf_player.move_host_pointer:" in src[
        tracker_start:tracker_end]

    wrapper_start = src.index("def _vnf_move_mouse")
    wrapper_end = src.index("_vnf_native_action_queue", wrapper_start)
    wrapper = src[wrapper_start:wrapper_end]
    assert "if not vnf_player.move_host_pointer:" in wrapper
    assert "if _vnf_is_renpy6:" in wrapper
    assert "return _vnf_orig_set_mouse_pos" in wrapper
    assert "return _vnf_set_mouse_pos" in wrapper

    # Every shim-owned park calls the guarded helper directly. This matters on
    # Ren'Py 6, where replacing renpy.exports.set_mouse_pos is intentionally
    # skipped for compatibility.
    callers = {node.name for node in ast.walk(parse_shim_python())
               if isinstance(node, ast.FunctionDef)
               and any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                       and call.func.id == '_vnf_move_mouse' for call in ast.walk(node))}
    assert callers == {'_vnf_prepare_observation', '_vnf_decide_auto_resolve'}
    # Ordinary-button feedback is now passive. It must not reintroduce the
    # removed pointer move even when other menu observation paths still move.
    for name in ('_vnf_show_button_outline', '_vnf_execute_button_observation',
                 '_vnf_apply_visual_highlight', '_vnf_observation_ready'):
        assert '_vnf_move_mouse' not in ast.unparse(function_node(parse_shim_python(), name))


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('enabled', [False, True])
def test_host_pointer_gate_prevents_native_motion_and_tracking(legacy, enabled):
    calls = []
    ns = load_shim_functions('_vnf_move_mouse', namespace={
        'vnf_player': types.SimpleNamespace(enabled=enabled, move_host_pointer=False),
        '_vnf_is_renpy6': legacy,
        '_vnf_mouse': types.SimpleNamespace(parked=lambda *args: calls.append(('parked', args))),
    })
    ns['_vnf_orig_set_mouse_pos'] = lambda *args, **kw: calls.append(('native', args, kw))
    ns['_vnf_set_mouse_pos'] = lambda *args, **kw: calls.append(('wrapped', args, kw))
    ns['_vnf_move_mouse'](12, 34)
    assert calls == []
    # A positive control prevents an inert or broken helper satisfying the
    # disabled assertion, and retains the legacy routing/duration contract.
    ns['vnf_player'].move_host_pointer = True
    ns['_vnf_move_mouse'](12, 34)
    assert calls == ([('parked', (12, 34)),
                      ('native', (12, 34), {'duration': .001} if enabled else {})]
                     if legacy else [('wrapped', (12, 34), {})])


def test_mouse_drift_baseline_resets_after_timeline_recovery():
    src = SHIM.read_text(encoding="utf-8")

    assert "def sync(self):" in src
    assert src.count("_vnf_mouse.sync()") >= 4

    tracker = src[src.index("def is_user_active(self):"):]
    tracker = tracker.split("_vnf_mouse = _VNFMouseTracker()", 1)[0]
    assert "_vnf_exception.exception_flag" in tracker
    assert 'getattr(renpy.game, "after_rollback", False)' in tracker
    assert "self.sync()" in tracker

    observe = src[src.index('def _vnf_observe_exception'):src.index('def _vnf_exception_handler')]
    assert '_vnf_mouse.sync()' in observe
    calls = []
    ns = load_shim_functions('_vnf_exception_handler', '_vnf_call_exception_handler', namespace={
        '_vnf_observe_exception': lambda *args: calls.append('sync'),
        '_vnf_original_exception_handler': lambda *args: calls.append('original')})
    ns['_vnf_exception_handler']()
    assert calls == ['sync', 'original']

    after_load = src[src.index("def _vnf_after_load_callback"):]
    assert "_vnf_mouse.sync()" in after_load.split(
        "if hasattr(renpy.config, \"after_load_callbacks\")", 1)[0]

    rollback = src[src.index("def _vnf_finish_rollback_resume"):]
    rollback = rollback.split(
        "def _vnf_rollback_resume_interact_callback", 1)[0]
    assert "_vnf_mouse.sync()" in rollback


def test_exception_detection_edge_is_consumed_after_recovery():
    tree = parse_shim_python()
    state_class = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and node.name == "_VNFExceptionState"
    )
    namespace = {"_VNF_NATIVE_OBJECT_TYPE": object}
    exec(compile(ast.Module(body=[state_class], type_ignores=[]),
                 str(SHIM), "exec"), namespace)
    state = namespace["_VNFExceptionState"]()

    state.exception_flag = True
    assert state.consume_detected(False)
    assert not state.screen_closed
    assert not state.exception_flag
    state.error_notified = True
    assert not state.consume_detected(False)
    assert not state.error_notified
    assert not state.screen_closed

    assert state.consume_detected(True)
    assert not state.exception_flag
    assert not state.screen_closed
    assert not state.consume_detected(False)
    assert state.screen_closed
    assert not state.consume_detected(False)
    assert not state.screen_closed


def test_overlay_registration_defaults_to_layered_presentation():
    """Every existing mod registration must keep its current behavior."""
    ns = _overlay_registry_functions()

    ns["_vnf_register_overlay_screen"]("journal")
    ns["_vnf_register_overlay_screen"](
        "echo_terminal_live", blocking=False, retain_generation=True)

    assert ns["_vnf_overlay_screens"] == {"journal", "echo_terminal_live"}
    assert ns["_vnf_passive_overlay_screens"] == {"echo_terminal_live"}
    assert ns["_vnf_retained_overlay_screens"] == {"echo_terminal_live"}
    # The new registry stays empty: no declaration, no modal presentation.
    assert ns["_vnf_modal_overlay_screens"] == set()


def test_modal_registration_declares_presentation_and_implies_blocking():
    ns = _overlay_registry_functions()

    ns["_vnf_register_overlay_screen"]("evidence_screen", modal=True)

    assert ns["_vnf_modal_overlay_screens"] == {"evidence_screen"}
    assert ns["_vnf_overlay_screens"] == {"evidence_screen"}
    # A modal panel owns input by definition; it can never be passive.
    assert ns["_vnf_passive_overlay_screens"] == set()


def test_modal_and_non_blocking_together_resolve_to_blocking():
    """A contradictory registration must not leave a passive modal."""
    ns = _overlay_registry_functions()

    ns["_vnf_register_overlay_screen"](
        "evidence_screen", blocking=False, modal=True)

    assert ns["_vnf_passive_overlay_screens"] == set()
    assert ns["_vnf_modal_overlay_screens"] == {"evidence_screen"}


def test_re_registering_without_modal_restores_layered_presentation():
    ns = _overlay_registry_functions()

    ns["_vnf_register_overlay_screen"]("evidence_screen", modal=True)
    ns["_vnf_register_overlay_screen"]("evidence_screen")

    assert ns["_vnf_modal_overlay_screens"] == set()


def test_set_overlay_presentation_toggles_modal_without_re_registering():
    ns = _overlay_registry_functions()

    ns["_vnf_register_overlay_screen"](
        "echo_terminal_live", blocking=False, retain_generation=True)
    ns["_vnf_set_overlay_presentation"]("evidence_screen", "modal")

    assert ns["_vnf_modal_overlay_screens"] == {"evidence_screen"}
    assert "evidence_screen" in ns["_vnf_overlay_screens"]
    # Retention is a separate contract and must survive a mode change.
    ns["_vnf_set_overlay_presentation"]("echo_terminal_live", "layered")
    assert ns["_vnf_retained_overlay_screens"] == {"echo_terminal_live"}
    assert ns["_vnf_passive_overlay_screens"] == {"echo_terminal_live"}

    ns["_vnf_set_overlay_presentation"]("evidence_screen", "layered")
    assert ns["_vnf_modal_overlay_screens"] == set()


def test_set_overlay_presentation_rejects_an_unknown_mode():
    """A typo must not silently leave the old presentation contract."""
    ns = _overlay_registry_functions()

    assert ns["_vnf_set_overlay_presentation"]("evidence_screen", "blocking") is False


def test_visible_modal_tags_report_screen_order_and_only_shown_panels():
    ns = _overlay_registry_functions()
    per_screen = [
        {"_tag": "observatory_map"},
        {"_tag": "echo_terminal_live"},
        {"_tag": "evidence_screen"},
        {"_tag": "evidence_screen"},
    ]

    tags = ns["_vnf_visible_modal_overlay_tags"](
        per_screen, set(["evidence_screen", "star_map_screen"]))

    # star_map_screen is registered modal but is NOT on screen: an agent must
    # never be told a panel it cannot see owns the surface.
    assert tags == ["evidence_screen"]


def test_visible_modal_tags_are_empty_without_declarations():
    ns = _overlay_registry_functions()

    assert ns["_vnf_visible_modal_overlay_tags"](
        [{"_tag": "journal"}, {"_tag": "nvl"}], set()) == []
    assert ns["_vnf_visible_modal_overlay_tags"](None, set()) == []


def test_modal_overlay_presentation_helpers_are_py2_compatible():
    """These run on Ren'Py 6/7 (Python 2): no f-strings, no walrus."""
    module = parse_shim_python()
    for name in ("_vnf_register_overlay_screen",
                 "_vnf_set_overlay_presentation",
                 "_vnf_visible_modal_overlay_tags"):
        node = function_node(module, name)
        assert not [n for n in ast.walk(node) if isinstance(n, ast.JoinedStr)]
        assert not [
            n for n in ast.walk(node)
            if isinstance(n, getattr(ast, "NamedExpr", ()))
        ]


def test_modal_overlay_screens_reach_both_actionable_payloads():
    """Wiring check: the additive field rides screen_content AND game_state.

    game_state is the canonical actionable surface, so the act/settle
    projections need the modal tags there to see the panel open and close as a
    real surface change; screen_content is what the format layer reads to
    decide the panel is the primary surface.
    """
    source = SHIM.read_text(encoding="utf-8")

    assert "_vnf_modal_overlay_screens = _VNF_NATIVE_SET_TYPE()" in source
    assert 'ev["modal_overlay_screens"] = _ov_modal' in source
    assert '_gs["modal_overlay_screens"] = _gs_modal_overlays' in source
    assert source.count("_vnf_visible_modal_overlay_tags(") == 3


def test_modal_overlay_field_needs_no_protocol_bump():
    """The field is additive at the event level, which nothing validates.

    The shim schema pins ITEM shapes (interactions, buttons, choices) and the
    choice-request payload.  Screen-level event keys such as overlay_screens
    and overlay_retained_screens appear in no frozenset and are read with
    .get(), so a new sibling key cannot break an older bridge.
    """
    screen_level_keys = {
        "overlay_screens", "overlay_texts", "overlay_texts_by_screen",
        "overlay_retained_screens", "overlay_generations",
        "modal_overlay_screens",
    }
    validated = (
        SHIM_INTERACTION_FIELDS
        | SHIM_GAME_STATE_BUTTON_FIELDS
        | SHIM_REQUEST_BUTTON_FIELDS
        | SHIM_REQUEST_CHOICE_FIELDS
        | SHIM_CHOICE_REQUEST_PAYLOAD_FIELDS
        | ACTIONABLE_ITEM_FIELDS
    )
    assert not screen_level_keys & validated
    assert SHIM_PROTOCOL_VERSION >= 1


def test_load_handler_treats_renpy8_unfreeze_as_a_successful_load():
    """Ren'Py 8's renpy.load() raises rollback.UnfreezeException, a
    BaseException outside CONTROL_EXCEPTIONS; the handler caught only
    _VNF_CONTROL_EXCEPTIONS, so every 8.x load went unconfirmed and skipped
    the after-load reset."""
    src = (Path(__file__).resolve().parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    assert "_VNF_LOAD_SUCCESS_EXCEPTIONS = tuple(" in src
    assert 'getattr(getattr(renpy, "rollback", None), "UnfreezeException", None)' in src
    assert 'getattr(renpy.game, "RestartTopContext", None)' in src
    assert 'getattr(renpy.game, "RestartContext", None)' in src
    # Check the handler that actually receives the native transfer. Debug
    # checkpoint staging can propagate control flow before the load begins.
    command = function_node(parse_shim_python(), "_vnf_cmd_load")
    transfer, = (node for node in ast.walk(command) if isinstance(node, ast.Try)
                 and any(ast.unparse(stmt) == "_load_fn(slot)" for stmt in node.body))
    first = transfer.handlers[0]
    assert ast.unparse(first.type) == "BaseException" and first.name == "_load_e"
    assert "_vnf_is_load_success_exception(_load_e)" in ast.unparse(first)
    # The name check backs the isinstance tuple when the module path is
    # not resolvable at shim init.
    assert 'type(exc).__name__ in ("UnfreezeException", "RestartTopContext", "RestartContext")' in src


def test_shim_treats_quick_menu_file_actions_as_navigation():
    src = (Path(__file__).resolve().parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    assert '"FileLoad", "FileSave", "FileTakeScreenshot",' in src
    start = src.index("def _vnf_categorize_action(a):")
    body = src[start:src.index("def _vnf_build_interactions(", start)]
    assert "_VNF_QUICK_FILE_ACTIONS" in body
    assert "screen not in _VNF_FILE_SLOT_SCREENS" in body


@pytest.mark.parametrize("old_substitutions", [False, True])
def test_legacy_say_capture_matches_displayed_percent_text(old_substitutions):
    callback, events, state = _character_callback_env(
        _FakeSayNode(), None, "Signal %(level)s%%; literal %%%%.", return_state=True)
    engine = callback.__globals__["renpy"]
    engine.config = types.SimpleNamespace(old_substitutions=old_substitutions)
    engine.exports = types.SimpleNamespace(tag_quoting_dict={"level": 80})
    callback("begin", True)
    expected = "Signal 80%; literal %%." if old_substitutions else state.last_say_what
    assert [event["text"] for event in events] == [expected]
    # The native menu redisplay passes already-rendered text, not a new Say.
    state.node = _FakeMenuNode()
    callback("begin", False, what=expected)
    assert len(events) == 1


def test_idle_context_observer_catches_throttled_title_return_after_render():
    now, rendered, events = [100.0], [True], []
    engine = types.SimpleNamespace(
        store=types.SimpleNamespace(main_menu=False),
        exports=types.SimpleNamespace(
            get_screen=lambda name: object() if name == "main_menu" else None,
            can_rollback=lambda: False),
        loadsave=types.SimpleNamespace(list_slots=lambda: []))
    # Start from an observed title, then enter and leave gameplay without
    # dialogue. An empty bootstrap sample alone is not gameplay.
    runtime = types.SimpleNamespace(_vnf_last_context="main_menu",
        _vnf_last_context_time=0.0, _vnf_gameplay_seen=False)
    ns = load_shim_functions("_vnf_detect_context", "_vnf_context_interact_callback",
                             "_vnf_classify_title_return", namespace={
        "renpy": engine, "_vnf_runtime": runtime,
        "vnf_player": types.SimpleNamespace(enabled=True, debug=False, auto_advance_on_start=False),
        "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
        "_vnf_elapsed_time": lambda: now[0],
        "_vnf_focus_snapshot_is_current": lambda: rendered[0],
        "_vnf_is_generic_game_menu_showing": lambda: False,
        "_vnf_get_inventory_stats": lambda: ([], {}),
        "_vnf_log": lambda *args: None,
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
    })
    tick = ns["_vnf_context_interact_callback"]
    tick()
    assert events[-1]["context"] == "in_game"
    assert runtime._vnf_gameplay_seen
    now[0] += 0.1
    engine.store.main_menu = True
    tick()  # Throttled interaction entry would previously lose the return.
    assert len(events) == 1
    now[0] += 0.6
    tick()  # No new interaction: timer retry must still detect the menu.
    # No story was observed, so the return is a bare left_to_title fact.
    assert [event["type"] for event in events] == ["context", "context", "left_to_title"]
    assert "caused_by" not in events[-1]
    assert events[-2]["context"] == "main_menu"
    tick()
    assert len(events) == 3
    # A new _start_store resets menu=False before its destination is drawn.
    engine.store.main_menu = False
    rendered[0] = False
    now[0] += 1
    tick()
    assert len(events) == 3
    engine.store.main_menu = True
    rendered[0] = True
    tick()
    assert len(events) == 3


def test_load_invalidates_context_even_when_restoring_same_scene():
    ns = _after_load_observer_env([], renpy6=False, latch_pending=False,
        after_rollback=types.SimpleNamespace(after_rollback=True))
    runtime = ns["_vnf_runtime"]
    runtime._vnf_last_context = "in_game"
    runtime._vnf_last_context_time = 123.0
    runtime._vnf_gameplay_seen = False
    ns["_vnf_after_load_callback"]()
    assert runtime._vnf_last_context is None
    assert runtime._vnf_last_context_time is None
    assert runtime._vnf_gameplay_seen is True


@pytest.mark.parametrize("panel", ["save", "load", "preferences", "about", "help"])
def test_title_submenu_is_reported_as_returnable_game_menu(panel):
    # Template title pages carry the shared "menu" tag, so get_screen("menu")
    # returns the page itself: it replaced the title screen.
    page = types.SimpleNamespace(screen_name=(panel,))
    engine = types.SimpleNamespace(
        store=types.SimpleNamespace(main_menu=True),
        exports=types.SimpleNamespace(get_screen=lambda name: page if name in ("menu", panel) else None),
        loadsave=types.SimpleNamespace(list_slots=lambda: []))
    ns = load_shim_functions("_vnf_detect_context", namespace={
        "renpy": engine, "vnf_player": types.SimpleNamespace(enabled=True, debug=False),
        "_vnf_is_generic_game_menu_showing": lambda: False,
        "_vnf_time": types.SimpleNamespace(time=lambda: 0),
    })
    result = ns["_vnf_detect_context"](snapshot_only=True)
    assert result["context"] == "game_menu" and result["current_screen"] == panel
    assert "return" in result["available_commands"]


@pytest.mark.parametrize("menu_tag", ["main_menu", "menu"])
@pytest.mark.parametrize("story_type", ["narration", "choice_request", "input_request"])
def test_short_story_between_context_samples_still_returns_to_title(menu_tag, story_type):
    now, events = [100.0], []
    engine = types.SimpleNamespace(
        store=types.SimpleNamespace(main_menu=True),
        exports=types.SimpleNamespace(get_screen=lambda name: object() if name == menu_tag else None),
        loadsave=types.SimpleNamespace(list_slots=lambda: []))
    runtime = types.SimpleNamespace(_vnf_last_context=None,
        _vnf_last_context_time=0.0, _vnf_gameplay_seen=False,
        _vnf_auto_advance_active=True)
    ns = load_shim_functions("_vnf_detect_context", "_vnf_note_gameplay_event", "push_request", "_wait_for_delivery",
                             "_vnf_classify_title_return", namespace={
        "time": types.SimpleNamespace(time=lambda: now[0]),
        "renpy": engine, "_vnf_runtime": runtime,
        "vnf_player": types.SimpleNamespace(enabled=True, debug=False, auto_advance_on_start=True),
        "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
        "_vnf_log": lambda *args: None,
        "_vnf_client": types.SimpleNamespace(push_event=events.append),
    })
    observe, evidence = ns["_vnf_detect_context"], ns["_vnf_note_gameplay_event"]
    observe()
    assert events[-1]["context"] == "main_menu"
    # An ambiguous startup callback cannot establish a played run.
    engine.store.main_menu = False
    evidence({"type": "game_started"})
    assert runtime._vnf_gameplay_seen is False
    if story_type == "narration":
        evidence({"type": "narration", "text": "A very short story."})
    else:
        # Exercise production /request publication, which bypasses event hooks.
        sent = []
        client = types.SimpleNamespace(_queue_post=lambda *args, **kwargs: sent.append(args))
        client._engine_thread = ns['_vnf_threading_module'].current_thread()
        client._wait_for_delivery = types.MethodType(ns['_wait_for_delivery'], client)
        request_id = ns["push_request"](client, story_type, req_id="short-story")
        assert request_id == "short-story"
        assert sent[0][0] == "/request"
        assert sent[0][1]["type"] == story_type
    engine.store.main_menu = True
    now[0] += 0.1
    observe()
    # A say line is ending evidence (inferred ending, then the left_to_title
    # fact); a shown menu or input request alone only marks gameplay. A choice
    # counts when it is made (a design decision).
    expected = ["context", "context", "left_to_title"]
    if story_type == "narration":
        expected.insert(2, "ending")
        assert events[2]["basis"] == "inferred"
    assert [event["type"] for event in events] == expected
    now[0] += 1
    observe()
    assert len(events) == len(expected)


def test_restore_ready_is_one_complete_same_frame_retained_envelope():
    ns, runtime, ctx, queued = _restore_test_env()
    state = ns["_vnf_new_restore"]("load-once")
    state["begun"] = True
    ns["_vnf_restore_request"]({"type": "choice_request", "id": "restored-menu", "choices": ["Stay"]})
    assert ns["_vnf_begin_restore_capture"]()
    screen = {"type": "screen_content", "texts": ["Restored screen"], "buttons": [{"label": "Help"}]}
    game = {"type": "game_state", "screen_buttons": [{"label": "Help", "id": "help"}]}
    assert ns["_vnf_restore_event"](screen)["restored_snapshot"]
    ns["_vnf_finish_restore_capture"]()
    assert queued == []  # A screen alone is not a ready actionable surface.
    ns["_vnf_restore_event"](game)
    ns["_vnf_finish_restore_capture"]()
    assert queued == [{"type": "load_ready", "restore_id": state["restore_id"],
                       "command_nonce": "load-once", "screen_content": screen,
                       "game_state": game, "pending_request": state["pending_request"]}]
    assert state["ready"] and state.get("capture") is None
    assert not ns["_vnf_begin_restore_capture"]()
    ns["_vnf_finish_restore_capture"]()
    assert len(queued) == 1


def test_restore_ready_retries_full_outbox_without_claiming_readiness():
    ns, runtime, ctx, queued = _restore_test_env()
    ns["_vnf_request"].request_id = None
    state = ns["_vnf_new_restore"]()
    state["begun"] = True
    ns["_vnf_client"]._queue_post = lambda *args, **kwargs: None
    ns["_vnf_begin_restore_capture"]()
    ns["_vnf_restore_event"]({"type": "game_state", "screen_buttons": []})
    ns["_vnf_finish_restore_capture"]()
    assert not state["ready"]
    ns["_vnf_client"]._queue_post = lambda path, event, **kw: queued.append(event) or object()
    ns["_vnf_begin_restore_capture"]()
    ns["_vnf_restore_event"]({"type": "game_state", "screen_buttons": []})
    ns["_vnf_finish_restore_capture"]()
    assert state["ready"]
    assert queued[0]["screen_content"]["texts"] == []
    assert queued[0]["pending_request"] is None
    assert "command_nonce" not in queued[0]


def test_restored_story_provenance_preserves_fresh_after_load_and_repeat():
    ns, runtime, ctx, queued = _restore_test_env()
    runtime._vnf_restored_story_origin = (ctx, "saved_say", 0)
    fresh = {"type": "narration", "text": "After-load hook says something new."}
    assert "restored_snapshot" not in ns["_vnf_restore_event"](fresh)
    # Rendering the custom after_load label does not consume checkpoint origin.
    ns["_vnf_begin_restore_capture"]()
    assert runtime._vnf_restored_story_origin is not None
    ctx.return_stack = []
    ctx.current = "saved_say"
    restored = {"type": "narration", "text": "The saved line."}
    assert ns["_vnf_restore_event"](restored)["restored_snapshot"]
    assert "restored_snapshot" not in ns["_vnf_restore_event"](restored)


def test_restore_origin_is_discarded_when_hook_jumps_elsewhere():
    ns, runtime, ctx, queued = _restore_test_env()
    runtime._vnf_restored_story_origin = (ctx, "saved_say", 0)
    ctx.return_stack = []
    ctx.current = "different_say"
    assert "restored_snapshot" not in ns["_vnf_restore_event"]({"type": "dialogue", "text": "Fresh"})
    ctx.current = "saved_say"
    assert "restored_snapshot" not in ns["_vnf_restore_event"]({"type": "dialogue", "text": "Same later"})


@pytest.mark.parametrize("command_nonce", [None, "load-once"])
def test_after_load_correlates_command_or_native_restore_and_supersedes(command_nonce):
    ns = _after_load_observer_env([], renpy6=False, latch_pending=False,
        after_rollback=types.SimpleNamespace(after_rollback=True))
    events = []
    ns["_vnf_client"].push_event_sync = events.append
    runtime = ns["_vnf_runtime"]
    ns["renpy"].game.log = object()
    pending = None
    if command_nonce:
        attempt = ns["_vnf_begin_load_attempt"](command_nonce, "1-owned")
        pending = ns["_vnf_new_restore"](command_nonce)
        attempt.update(log=ns["renpy"].game.log, calling=False, transferred=True, restore=pending)
        assert not pending["begun"] and not events
    ctx = types.SimpleNamespace(current="_after_load", return_stack=["saved-choice"])
    ns["renpy"].game.context = lambda: ctx
    ns["_vnf_after_load_callback"]()
    assert [event["type"] for event in events] == (
        ["command_result", "game_resumed"] if command_nonce else ["game_resumed"])
    event = events[-1]
    assert event["reason"] == "load" and event["restore_id"]
    if command_nonce:
        assert event["command_nonce"] == command_nonce
        assert event["restore_id"] == pending["restore_id"]
        assert events[0]["success"] and events[0]["execution_pending"] is False
        assert events[0]["nonce"] == command_nonce and runtime._vnf_load_attempt is None
    else:
        assert "command_nonce" not in event
    assert runtime._vnf_restored_story_origin == (ctx, "saved-choice", 0)
    assert not runtime._vnf_restore["ready"]
    first_id = event["restore_id"]
    ns["renpy"].game.log = object()
    ns["_vnf_after_load_callback"]()  # A subsequent native UI load.
    assert events[-1]["restore_id"] != first_id
    assert "command_nonce" not in events[-1]


def test_load_applied_receipt_retry_does_not_reexecute_while_render_pending():
    receipt = {"type": "command_result", "command": "load", "success": True,
               "nonce": "load-once", "restore_id": "restoration", "presentation_ready": False}
    emitted, executions = [], []
    ns = load_shim_functions("_vnf_execute_pending_command", namespace={
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [{"name": "load", "nonce": "load-once", "args": {"slot": "1-1"}}],
        "_vnf_client": types.SimpleNamespace(has_pending_critical_events=lambda: False,
            push_event_sync=emitted.append),
        "_vnf_command_result_cache": {"load-once": receipt},
        "_vnf_command_handlers": {"load": lambda *args: executions.append(args)},
    })
    ns["_vnf_execute_pending_command"]()
    assert emitted == [receipt]
    assert executions == []


def test_restore_ready_and_resume_have_distinct_retained_occurrences():
    ns = load_shim_functions("_critical_event_key")
    key = ns["_critical_event_key"]
    applied = {"type": "command_result", "command": "load", "nonce": "load-once"}
    resume = {"type": "game_resumed", "reason": "load", "restore_id": "restore-once"}
    ready = {"type": "load_ready", "restore_id": "restore-once"}
    assert len({key(None, e) for e in (applied, resume, ready)}) == 3
    assert key(None, ready) == key(None, dict(ready))


def test_ready_screen_snapshot_is_full_even_when_normal_delivery_is_filtered():
    ns, runtime, ctx, queued = _restore_test_env()
    ns["_vnf_request"].request_id = None
    state = ns["_vnf_new_restore"]()
    state["begun"] = True
    ns["_vnf_begin_restore_capture"]()
    ns["_vnf_record_restore_screen"]({"type": "screen_content", "texts": ["delta"], "buttons": []},
                                     ["retained", "delta"])
    ns["_vnf_restore_event"]({"type": "screen_content", "texts": [], "buttons": []})
    ns["_vnf_restore_event"]({"type": "game_state", "screen_buttons": []})
    ns["_vnf_finish_restore_capture"]()
    assert queued[0]["screen_content"]["texts"] == ["retained", "delta"]


def test_paced_restored_menu_waits_for_activation_and_binds_persistent_client(monkeypatch):
    """Mystic Cafe: the first frame preceded activation and erased the menu id.

    Keep a real persistent HandlerContext across the epoch transition. A fresh
    CLI client or unrelated numbered buttons can hide the stale epoch failure.
    """
    import time
    from vnflight.client import BridgeClient
    from vnflight import handlers

    ns, runtime, _, queued = _restore_test_env()
    restore = ns["_vnf_new_restore"]("paced-load")
    restore["begun"] = True
    request = {"type": "choice_request", "id": "restored-menu", "choices": ["Stay", "Leave"]}
    interactions = [
        {"id": str(i), "display_label": label, "type": "choice", "source": "choice",
         "index": i, "choice_index": i}
        for i, label in enumerate(request["choices"], 1)]
    ns["_vnf_request"].request_id = None
    ns["_vnf_deferred_choice"][0] = (time.monotonic() + 1, lambda: None)
    ns["_vnf_restore_request"](request)
    _capture_restore_test_frame(ns, interactions)
    assert queued == [] and not restore["ready"]
    assert restore.get("capture") is None

    # The pacing callback activates the published request. Only its new full
    # frame can now prove the restored menu's identity.
    ns["_vnf_deferred_choice"][0] = None
    ns["_vnf_request"].request_id = request["id"]
    _capture_restore_test_frame(ns, interactions)
    assert len(queued) == 1 and queued[0]["pending_request"] == request
    assert not ns["_vnf_begin_restore_capture"]()

    bridge = GameState()
    bridge.reset_generation = 2
    client = BridgeClient("http://127.0.0.1:1")
    client.instance_id = bridge.instance_id
    client._instance_reset_generation = 2
    client.last_rendered_epoch = (bridge.instance_id, 2)
    client._pending_load = {"nonce": "paced-load", "instance_id": bridge.instance_id,
                            "args": {"slot": "checkpoint"}}
    context = handlers.HandlerContext(client)
    bridge.push_event({"type": "command_result", "command": "load", "success": True,
                       "nonce": "paced-load", "restore_id": restore["restore_id"]})
    bridge.push_event({"type": "game_resumed", "reason": "load",
                       "command_nonce": "paced-load", "restore_id": restore["restore_id"]})
    bridge.set_pending_request(request)
    bridge.push_event(queued[0])
    monkeypatch.setattr(client, "_get", lambda *args, **kwargs: (200, bridge.get_state()))
    monkeypatch.setattr(client, "screen", lambda **kwargs: bridge.get_screen())
    loaded = handlers.handle_load(context, {"slot": "checkpoint", "command_nonce": "paced-load",
                                           "_transport_deadline": time.monotonic() + 30})
    assert loaded["presentation_ready"] and "Leave" in loaded["pending"]
    assert client.last_rendered_epoch == (bridge.instance_id, 3)
    assert client.last_request_id == "restored-menu"
    submissions = []
    def act(target, **kwargs):
        submissions.append((target, kwargs))
        return {"ok": True, "success": True, "transaction_state": "settled", "resolved_as": "choice"}
    monkeypatch.setattr(client, "act_transaction", act)
    result = handlers.handle_act(context, {"target": "2", "wait": False})
    assert not result.get("_stale_numeric_act"), result
    assert len(submissions) == 1


@pytest.mark.parametrize("visible_old_menu", [False, True])
def test_cancelled_restored_request_can_yield_to_no_request_frame(visible_old_menu):
    ns, runtime, _, queued = _restore_test_env()
    restore = ns["_vnf_new_restore"]()
    restore["begun"] = True
    ns["_vnf_restore_request"]({"type": "choice_request", "id": "old", "choices": ["Old"]})
    ns["_vnf_request"].request_id = None
    if visible_old_menu:
        _capture_restore_test_frame(ns, [{"type": "choice", "source": "choice", "display_label": "Old"}])
        assert queued == [] and not restore["ready"]
    # Cancellation has removed the old menu. A legitimate custom Return
    # screen has button-sourced choices and needs no choice_request identity.
    _capture_restore_test_frame(ns, [{"type": "choice", "source": "button", "display_label": "Continue"}])
    assert restore["ready"] and queued[0]["pending_request"] is None


def test_restore_request_replacement_requires_matching_activation():
    ns, runtime, _, queued = _restore_test_env()
    restore = ns["_vnf_new_restore"]()
    restore["begun"] = True
    ns["_vnf_restore_request"]({"type": "choice_request", "id": "old", "choices": ["Old"]})
    ns["_vnf_request"].request_id = "new"
    interactions = [{"type": "choice", "source": "choice", "display_label": "New"}]
    _capture_restore_test_frame(ns, interactions)
    assert queued == [] and not restore["ready"]
    ns["_vnf_restore_request"]({"type": "choice_request", "id": "new", "choices": ["New"]})
    _capture_restore_test_frame(ns, interactions)
    assert queued[0]["pending_request"]["id"] == "new"


def test_clearing_a_request_fails_its_pending_choice_act_with_the_nonce():
    request, client = _PendingChoiceRequest(), _PendingChoiceClient()
    ns = _load_pending_choice_fns(request, client)

    ns["_vnf_clear_active_request"]("The menu was left before this act executed.")

    assert client.events == [dict(
        type="command_result", command="act", nonce="n1", success=False,
        error="The menu was left before this act executed.", execution_pending=False,
        reason="choice_not_selected")]
    assert request.action_nonce is None and request.resets == 1


def test_clearing_a_request_without_a_pending_act_reports_nothing():
    request, client = _PendingChoiceRequest(nonce=None), _PendingChoiceClient()
    ns = _load_pending_choice_fns(request, client)

    ns["_vnf_clear_active_request"]()

    assert client.events == []


def test_menu_returning_the_agents_target_settles_the_act_as_success():
    request, client = _PendingChoiceRequest(target=2), _PendingChoiceClient()
    flag = [True]
    ns = _load_pending_choice_fns(request, client, shim_flag=flag)

    ns["_vnf_report_menu_outcome_for_pending_choice"]({1: "left", 2: "right"}, "right")

    assert [(e["nonce"], e["success"], e["execution_pending"]) for e in client.events] == [
        ("n1", True, False)]
    assert flag == [True]
    # The later clear must not report the same act a second time.
    ns["_vnf_clear_active_request"]()
    assert len(client.events) == 1


def test_menu_resolved_by_another_input_fails_the_act_and_is_not_credited_to_the_shim():
    request, client = _PendingChoiceRequest(target=2), _PendingChoiceClient()
    flag = [True]
    ns = _load_pending_choice_fns(request, client, shim_flag=flag)

    ns["_vnf_report_menu_outcome_for_pending_choice"]({1: "left", 2: "right"}, "left")

    assert [(e["nonce"], e["success"]) for e in client.events] == [("n1", False)]
    assert "another input" in client.events[0]["error"]
    assert flag == [False]


def test_an_equal_return_value_does_not_prove_the_agents_choice():
    # A Python menu may give distinct choices one
    # value; another input's pick then cannot be credited as the agent's.
    request, client = _PendingChoiceRequest(target=1), _PendingChoiceClient()
    flag = [True]
    ns = _load_pending_choice_fns(request, client, shim_flag=flag)

    ns["_vnf_report_menu_outcome_for_pending_choice"]({1: "go", 2: "go", 3: "stay"}, "go")

    assert [(e["nonce"], e["success"]) for e in client.events] == [("n1", False)]
    assert "unknown" in client.events[0]["error"]
    assert flag == [False]


def test_pre_resolve_target_counts_when_the_observation_target_was_handed_off():
    request, client = _PendingChoiceRequest(target=None), _PendingChoiceClient()
    preresolve = _PendingChoicePreresolve()
    preresolve.final_target = 1
    ns = _load_pending_choice_fns(request, client, preresolve=preresolve)

    ns["_vnf_report_menu_outcome_for_pending_choice"]({1: "left", 2: "right"}, "left")

    assert [(e["nonce"], e["success"]) for e in client.events] == [("n1", True)]


@pytest.mark.parametrize("control_flow", [False, True])
def test_menu_wrapper_settles_pending_choice_on_return_and_on_control_flow(control_flow):
    from test_autoskip_handover import EngineSignal, pipeline

    p = pipeline()
    p.ns["vnf_player"].auto_skip_single_choice = False
    signal = EngineSignal()

    def native(items):
        request = p.ns["_vnf_request"]
        request.action_nonce, request.obs_target = "owned-act", 1
        p.ns["_vnf_shim_resolved_flag"][0] = True
        if control_flow:
            raise signal
        return 0

    if control_flow:
        with pytest.raises(EngineSignal) as caught:
            p.run(native)
        assert caught.value is signal
    else:
        assert p.run(native) == 0
    receipts = [event for event in p.events if event.get("nonce") == "owned-act"]
    assert [(event["success"], event["execution_pending"]) for event in receipts] == [
        (not control_flow, False)]
    if control_flow:
        assert receipts[0]["error"] == "The menu ended before the requested choice was selected."
    assert p.ns["_vnf_request"].request_id is None
    assert p.ns["_vnf_request"].action_nonce is None


def test_menu_outcome_uses_the_renumbered_map_the_agent_target_indexes():
    """The hidden-choice filter re-arms the request with a renumbered map;
    the wrapper's original map would name another choice at that index."""
    original = {1: "A", 2: "B", 3: "C"}          # B is hidden from the agent
    renumbered = {1: "A", 2: "C"}                # the agent saw C as 2
    request, client = _PendingChoiceRequest(target=2, value_map=renumbered), _PendingChoiceClient()
    ns = _load_pending_choice_fns(request, client)

    ns["_vnf_report_menu_outcome_for_pending_choice"](original, "C")

    assert [(e["nonce"], e["success"]) for e in client.events] == [("n1", True)]

    request, client = _PendingChoiceRequest(target=2, value_map=renumbered), _PendingChoiceClient()
    ns = _load_pending_choice_fns(request, client)
    ns["_vnf_report_menu_outcome_for_pending_choice"](original, "B")
    assert [(e["nonce"], e["success"]) for e in client.events] == [("n1", False)]


def test_clear_still_resets_the_request_when_reporting_fails():
    class _FailingClient(_PendingChoiceClient):
        def push_event(self, event):
            raise RuntimeError("outbox unavailable")

    request = _PendingChoiceRequest()
    ns = _load_pending_choice_fns(request, _FailingClient())

    ns["_vnf_clear_active_request"]()

    assert request.resets == 1 and request.action_nonce is None


def test_menu_value_unwraps_one_choice_return_like_display_menu():
    import enum

    class Color(enum.Enum):
        RED = "red"

    ns, ChoiceReturn = _load_choice_return_value()
    unwrap = ns["_vnf_choice_return_value"]

    assert unwrap(ChoiceReturn("Red", Color.RED)) is Color.RED
    assert unwrap(Color.RED) is Color.RED            # not its payload "red"
    assert unwrap("plain") == "plain"
    assert ns["_vnf_unwrap_choice_value"](ChoiceReturn("Red", Color.RED)) is Color.RED


def test_menu_value_unwraps_renpy_choice_like_renpy_8():
    class Choice:                      # renpy.ui.Choice (Ren'Py 8 only)
        def __init__(self, value):
            self.value = value

    class GameChoice:                  # a game's own class, not Ren'Py's
        def __init__(self, value):
            self.value = value
    GameChoice.__name__ = "Choice"

    fake_renpy = types.SimpleNamespace(ui=types.SimpleNamespace(Choice=Choice))
    unwrap = load_shim_functions(
        "_vnf_choice_return_value", namespace={"renpy": fake_renpy},
    )["_vnf_choice_return_value"]
    own = GameChoice("kept")

    assert unwrap(Choice("east")) == "east"
    assert unwrap(own) is own
    # Ren'Py 6/7 have no renpy.ui.Choice: values pass through unchanged.
    legacy = load_shim_functions(
        "_vnf_choice_return_value",
        namespace={"renpy": types.SimpleNamespace(ui=types.SimpleNamespace())},
    )["_vnf_choice_return_value"]
    assert legacy(own) is own


def test_value_map_and_highlight_use_single_level_unwrap():
    src = SHIM.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "raw_value = _vnf_choice_return_value(value)" in src
    assert 'while hasattr(raw_value, "value")' not in src
    assert 'while v is not None and hasattr(v, "value")' not in src


def test_newer_act_settles_the_pending_act_it_replaces():
    src = SHIM.read_text(encoding="utf-8").replace("\r\n", "\n")
    report = src.index('"A newer act replaced this act before it executed."')
    assign = src.index("_vnf_request.action_nonce = _new_nonce")
    assert report < assign
    assert "if _old_nonce and _old_nonce != _new_nonce:" in src


def test_menu_value_lookup_failure_never_escapes_the_menu():
    """Any exception from the renpy.ui lookup falls back to the name match."""
    lookups = []
    class RaisingUi:
        def __getattr__(self, name):
            lookups.append(name)
            raise RuntimeError("lookup exploded")

    class ChoiceReturn:
        def __init__(self, value):
            self.value = value

    ns = load_shim_functions(
        "_vnf_choice_return_value",
        namespace={"renpy": types.SimpleNamespace(ui=types.SimpleNamespace())},
    )
    # Bootstrap the fixture's SDK action census normally; the failure belongs
    # at the value-unwrapping boundary under test, not unrelated initialization.
    ns['renpy'].ui = RaisingUi()
    unwrap = ns["_vnf_choice_return_value"]

    assert unwrap(ChoiceReturn("go")) == "go"
    assert unwrap("plain") == "plain"
    assert lookups == ['Choice', 'ChoiceReturn', 'Choice', 'ChoiceReturn']


def test_shim_has_no_backslash_line_continuations():
    """Ren'Py 6.99.12's script lexer reads a backslash-continued python line
    as a new line and refuses the whole shim ("indentation mismatch"), so the
    game never registers. Wrap long conditions in parentheses instead."""
    offenders = [number for number, line in enumerate(SHIM.read_text(encoding="utf-8").splitlines(), 1)
                 if line.rstrip().endswith("\\") and not line.lstrip().startswith("#")]
    assert offenders == []
