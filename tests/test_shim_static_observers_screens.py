"""Static shim contract checks: load/lifecycle observers, screen trees, and action transforms."""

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
    _after_load_observer_env, _nvl_occurrence_env,
)


def test_nvl_interaction_flush_keeps_add_receipt_until_done():
    """A watcher inside do_display must not replay its temporary NVL row."""
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    clear_on_done = [False]
    append_after_clear = [False]
    clear_events = []

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return None

        def do_done(self, who, what, multiple=None):
            store.nvl_list.append((who, what))
            if clear_on_done[0]:
                ns["_vnf_flush_nvl_entries"]("pre-clear")
                ns["_vnf_reset_nvl_capture_state"]()
                store.nvl_list[:] = []
                clear_events.append("nvl_clear")
                if append_after_clear[0]:
                    store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        nvl_list=[], NVLCharacter=FakeNVLCharacter)
    added = [0]
    tracked_entries = []
    pending_done = []
    done_in_progress = []
    page_fp = [()]
    tracker_fp = [()]
    done_depth = [0]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=added,
        _vnf_nvl_entries_since_watch=tracked_entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=done_in_progress,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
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
        "_vnf_reset_nvl_capture_state",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_nvl_done_tracker_depth": done_depth,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_done_in_progress_entries": done_in_progress,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns[
                "_vnf_claim_nvl_callback_event"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()
    ns["_vnf_install_nvl_done_tracker"]()
    character = FakeNVLCharacter()

    character.do_add(None, "Tracked")
    callback_event = {
        "type": "narration", "text": "Tracked", "mode": "nvl",
    }
    pushed.append(callback_event)
    occurrence_ns["_vnf_note_nvl_callback_event"](callback_event)

    # Ren'Py's do_display temporarily appends the row and runs an interaction;
    # periodic callbacks can therefore flush before do_done persists it.
    store.nvl_list.append((None, "Tracked"))
    store.nvl_list.append((None, "Direct during display"))
    ns["_vnf_flush_nvl_entries"]("during-display")
    assert pending_done == [(id(character), None, "Tracked", True)]
    ns["_vnf_flush_nvl_entries"]("during-display-again")
    ns["_vnf_flush_nvl_entries"]("during-display-third")
    assert [event["text"] for event in pushed] == [
        "Tracked", "Direct during display",
    ]
    del store.nvl_list[0]

    character.do_done(None, "Tracked")
    ns["_vnf_flush_nvl_entries"]("after-done")

    assert [event["text"] for event in pushed] == [
        "Tracked", "Direct during display",
    ]
    assert store.nvl_list == [
        (None, "Direct during display"), (None, "Tracked"),
    ]
    assert pending_done == []
    assert tracked_entries == []
    assert occurrences == []

    # Repeat the same line while an identical persistent row remains. Entering
    # do_done proves which copy was temporary even though their keys match.
    character.do_add(None, "Tracked")
    repeated_callback = {
        "type": "narration", "text": "Tracked", "mode": "nvl",
    }
    pushed.append(repeated_callback)
    occurrence_ns["_vnf_note_nvl_callback_event"](repeated_callback)
    store.nvl_list.append((None, "Tracked"))
    ns["_vnf_flush_nvl_entries"]("repeat-during-display")
    ns["_vnf_flush_nvl_entries"]("repeat-during-display-again")
    store.nvl_list.pop()
    character.do_done(None, "Tracked")
    ns["_vnf_flush_nvl_entries"]("repeat-after-done")

    assert [event["text"] for event in pushed] == [
        "Tracked", "Direct during display", "Tracked",
    ]
    assert store.nvl_list == [
        (None, "Direct during display"),
        (None, "Tracked"),
        (None, "Tracked"),
    ]
    assert pending_done == []
    assert tracked_entries == []
    assert occurrences == []

    # A clear-on-say character nests the clear hook's pre-flush inside do_done.
    # A custom outer method then writes identical direct text on the new page;
    # ownership of the cleared occurrence must not consume that second row.
    clear_on_done[0] = True
    append_after_clear[0] = True
    character.do_add(None, "Clear line")
    clear_callback = {
        "type": "narration", "text": "Clear line", "mode": "nvl",
    }
    pushed.append(clear_callback)
    occurrence_ns["_vnf_note_nvl_callback_event"](clear_callback)
    store.nvl_list.append((None, "Clear line"))
    ns["_vnf_flush_nvl_entries"]("clear-during-display")
    ns["_vnf_flush_nvl_entries"]("clear-during-display-again")
    store.nvl_list.pop()
    character.do_done(None, "Clear line")
    ns["_vnf_flush_nvl_entries"]("after-clear")

    assert [event["text"] for event in pushed] == [
        "Tracked", "Direct during display", "Tracked",
        "Clear line", "Clear line",
    ]
    assert clear_events == ["nvl_clear"]
    assert store.nvl_list == [(None, "Clear line")]
    assert pending_done == []
    assert done_in_progress == []
    assert tracked_entries == []
    assert occurrences == []


def test_nvl_direct_append_at_window_limit_keeps_retained_prefix():
    ns = load_shim_functions("_vnf_nvl_delta_start")

    assert ns["_vnf_nvl_delta_start"](
        ((None, "A"), (None, "B"), (None, "C")),
        ((None, "A"), (None, "B"), (None, "C"), (None, "D")),
        delivered=3,
        window_limit=3,
        added=0,
    ) == 3


@pytest.mark.parametrize(
    ("engine_version", "events_after_add", "persistent_rows"),
    [
        ((6, 99, 12, 4), 0, 1),
        ((6, 99, 13), 1, 2),
        ((7, 5, 2), 1, 2),
    ],
)
def test_nvl_do_add_persistence_is_engine_era_aware(
        engine_version, events_after_add, persistent_rows):
    """Pre-6.99.13 owns its add row; later matching adds are custom."""
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            store.nvl_list.append((who, what))

        def do_done(self, who, what, multiple=None):
            if engine_version >= (6, 99, 13):
                store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        nvl_list=[], NVLCharacter=FakeNVLCharacter)
    added = [0]
    tracked_entries = []
    pending_done = []
    done_in_progress = []
    page_fp = [()]
    tracker_fp = [()]
    done_depth = [0]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=added,
        _vnf_nvl_entries_since_watch=tracked_entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=done_in_progress,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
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
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_renpy_version": engine_version,
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_nvl_done_tracker_depth": done_depth,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_done_in_progress_entries": done_in_progress,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns[
                "_vnf_claim_nvl_callback_event"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()
    ns["_vnf_install_nvl_done_tracker"]()
    character = FakeNVLCharacter()

    character.do_add(None, "Six-era row")
    # A pre-flip persisted say waits for callback ownership. The same append
    # on modern engines is a custom extra and publishes immediately.
    assert len(pushed) == events_after_add
    callback_event = {
        "type": "narration", "text": "Six-era row", "mode": "nvl",
    }
    pushed.append(callback_event)
    occurrence_ns["_vnf_note_nvl_callback_event"](callback_event)
    ns["_vnf_flush_nvl_entries"]("6x-during-display")
    character.do_done(None, "Six-era row")
    ns["_vnf_flush_nvl_entries"]("6x-after-done")

    assert [event["text"] for event in pushed] == [
        "Six-era row",
    ] * (events_after_add + 1)
    assert store.nvl_list == [
        (None, "Six-era row"),
    ] * persistent_rows
    assert pending_done == []
    assert done_in_progress == []
    assert tracked_entries == []
    assert occurrences == []


@pytest.mark.parametrize('batch_size', [1, 257])
def test_nvl_capped_do_add_eviction_does_not_replay_retained_tail(batch_size):
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            while len(store.nvl_list) + 1 > 3:
                store.nvl_list.pop(0)

        def do_done(self, who, what, multiple=None):
            store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        nvl_list=[(None, "A"), (None, "B"), (None, "C")],
        NVLCharacter=FakeNVLCharacter,
    )
    added = [0]
    tracked_entries = []
    pending_done = []
    done_in_progress = []
    page_fp = [None]
    tracker_fp = [None]
    done_depth = [0]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=added,
        _vnf_nvl_entries_since_watch=tracked_entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=done_in_progress,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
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
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=3)),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_watch_last_len": [3],
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_nvl_done_tracker_depth": done_depth,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_done_in_progress_entries": done_in_progress,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns[
                "_vnf_claim_nvl_callback_event"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    initial_fp = ns["_vnf_nvl_fingerprint"](store.nvl_list)
    page_fp[0] = initial_fp
    tracker_fp[0] = initial_fp
    ns["_vnf_install_nvl_add_tracker"]()
    ns["_vnf_install_nvl_done_tracker"]()

    character = FakeNVLCharacter()
    lines = ["D"] if batch_size == 1 else ["Line " + str(i) for i in range(batch_size)]
    for text in lines:
        character.do_add(None, text)
        callback_event = {"type": "narration", "text": text, "mode": "nvl"}
        pushed.append(callback_event)
        occurrence_ns["_vnf_note_nvl_callback_event"](callback_event)
        character.do_done(None, text)
    ns["_vnf_flush_nvl_entries"]("watch")

    assert [event["text"] for event in pushed] == lines
    assert store.nvl_list == [(None, text) for text in (["A", "B", "C"] + lines)[-3:]]
    assert occurrences == []
    assert tracked_entries == []


def test_nvl_done_falls_back_when_add_override_bypasses_tracker():
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return None

        def do_done(self, who, what, multiple=None):
            store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        nvl_list=[], NVLCharacter=FakeNVLCharacter)
    added = [0]
    tracked_entries = []
    pending_done = []
    done_in_progress = []
    page_fp = [()]
    tracker_fp = [()]
    done_depth = [0]
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=added,
        _vnf_nvl_entries_since_watch=tracked_entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=done_in_progress,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_filter_pending_nvl_display_entries",
        "_vnf_filter_in_progress_nvl_done_entries",
        "_vnf_capture_untracked_nvl_delta",
        "_vnf_publish_and_queue_nvl_entry",
        "_vnf_merge_nvl_method_delta",
        "_vnf_claim_recorded_nvl_add",
        "_vnf_deactivate_recorded_nvl_display",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_nvl_done_tracker_depth": done_depth,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_done_in_progress_entries": done_in_progress,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns[
                "_vnf_claim_nvl_callback_event"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()
    ns["_vnf_install_nvl_done_tracker"]()

    # A mod replaces do_add without delegating after installation, while the
    # inherited do_done tracker remains active. With no callback, the done
    # method must preserve the row through the fallback path.
    FakeNVLCharacter.do_add = lambda self, *args, **kwargs: None
    character = FakeNVLCharacter()
    character.do_add(None, "Fallback row")
    character.do_done(None, "Fallback row")
    ns["_vnf_flush_nvl_entries"]("watch")

    assert [event["text"] for event in pushed] == ["Fallback row"]
    assert tracked_entries == []
    assert pending_done == []
    assert occurrences == []


def test_nvl_exact_batch_keeps_callback_ownership_beyond_128_rows():
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    tracked_entries = []
    for index in range(129):
        text = "Row %d" % index
        event = {"type": "narration", "text": text, "mode": "nvl"}
        pushed.append(event)
        occurrence_ns["_vnf_note_nvl_callback_event"](event)
        tracked_entries.append([None, text])

    store = types.SimpleNamespace(nvl_list=[(None, "Row 128")])
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=1)),
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_watch_first_fp": [None],
            "_vnf_nvl_added_since_watch": [129],
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )

    ns["_vnf_flush_nvl_entries"]("large-batch")

    assert len(pushed) == 129
    assert occurrences == []
    assert tracked_entries == []


def test_nvl_no_tracker_replay_retires_evicted_ownership():
    """Conservative page replay cannot leave legacy markers for later rows."""
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    original_rows = [(None, "A")]
    store = types.SimpleNamespace(nvl_list=original_rows)
    last_len = [1]
    page_fp = [None]
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=1)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": [0],
            "_vnf_nvl_entries_since_watch": [],
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    redisplay_a = {"type": "narration", "text": "A", "mode": "nvl"}
    occurrence_ns["_vnf_note_nvl_callback_event"](redisplay_a)
    store.nvl_list = [(None, "B")]
    ns["_vnf_flush_nvl_entries"]("no-tracker-b")
    store.nvl_list = [(None, "A")]
    ns["_vnf_flush_nvl_entries"]("no-tracker-a")

    assert [event["text"] for event in pushed] == ["B", "A"]
    assert occurrences == []


def test_nvl_fallback_preserves_missed_and_repeated_occurrences():
    ns, pushed, _occurrences = _nvl_occurrence_env()
    callback_event = {
        "type": "narration", "text": "Again.", "mode": "nvl",
    }
    ns["_vnf_note_nvl_callback_event"](callback_event)

    ns["_vnf_publish_nvl_entry"]((None, "Again."), "pre-clear")
    ns["_vnf_publish_nvl_entry"]((None, "Again."), "pre-clear")
    ns["_vnf_publish_nvl_entry"]((None, "Missed."), "pre-clear")

    assert [event["text"] for event in pushed] == ["Again.", "Missed."]


def test_nvl_stale_occurrence_does_not_block_a_later_match():
    ns, pushed, occurrences = _nvl_occurrence_env()
    occurrences[:] = [
        ("STALE>", "An abandoned timeline.", None),
        ("ARIA>", "The current line.", None),
    ]

    ns["_vnf_publish_nvl_entry"](
        ("ARIA>", "The current line."), "pre-clear")
    ns["_vnf_publish_nvl_entry"](
        ("STALE>", "An abandoned timeline."), "pre-clear")

    assert [event["text"] for event in pushed] == ["An abandoned timeline."]
    assert occurrences == []


def test_nvl_narration_does_not_claim_same_text_from_named_speaker():
    ns, pushed, occurrences = _nvl_occurrence_env()
    occurrences[:] = [("ARIA>", "Again.", None)]

    ns["_vnf_publish_nvl_entry"]((None, "Again."), "watch")
    ns["_vnf_publish_nvl_entry"](("ARIA>", "Again."), "watch")

    assert pushed == [{
        "story_id": pushed[0]["story_id"],
        "type": "narration",
        "text": "Again.",
        "mode": "nvl",
    }]
    assert occurrences == []


def test_nvl_rendered_speaker_claims_matching_callback_occurrence():
    ns, pushed, occurrences = _nvl_occurrence_env()
    occurrences[:] = [("ARIA>", "Legacy row.", "aria_nvl")]
    ns["_vnf_character_display_name_state"] = lambda who: (str(who), False)

    ns["_vnf_publish_nvl_entry"](("ARIA>", "Legacy row."), "watch")

    assert pushed == []
    assert occurrences == []


def test_nvl_rendered_speaker_without_matching_callback_stays_visible():
    ns, pushed, occurrences = _nvl_occurrence_env()
    occurrences[:] = [("OTHER>", "Legacy row.", "other_nvl")]
    ns["_vnf_character_display_name_state"] = lambda who: (str(who), False)

    ns["_vnf_publish_nvl_entry"](("ARIA>", "Legacy row."), "watch")

    assert pushed == [{
        "story_id": pushed[0]["story_id"],
        "type": "dialogue",
        "character": "ARIA>",
        "text": "Legacy row.",
        "mode": "nvl",
    }]
    assert occurrences == [("OTHER>", "Legacy row.", "other_nvl")]


def test_nvl_occurrence_ledger_preserves_large_unflushed_batch():
    ns, pushed, occurrences = _nvl_occurrence_env()
    for index in range(130):
        ns["_vnf_note_nvl_callback_event"]({
            "type": "narration",
            "text": "Row %d" % index,
            "mode": "nvl",
        })

    assert len(occurrences) == 130

    for index in range(130):
        ns["_vnf_publish_nvl_entry"](
            (None, "Row %d" % index), "pre-clear")

    assert pushed == []
    assert occurrences == []


def test_nvl_watcher_reconciles_each_row_instead_of_using_global_say_flag():
    watcher = function_node(parse_shim_python(), "_vnf_periodic_nvl_watch")
    watcher_source = ast.unparse(watcher)

    assert "_vnf_flush_nvl_entries('watch')" in watcher_source
    assert "if _vnf_last_what is not None" not in watcher_source


def test_disabled_nvl_watcher_baselines_pending_state():
    baselines = []
    ns = load_shim_functions(
        "_vnf_periodic_nvl_watch",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=False),
            "_vnf_baseline_nvl_capture_state": lambda: baselines.append(True),
        },
    )

    ns["_vnf_periodic_nvl_watch"]()

    assert baselines == [True]


@pytest.mark.parametrize('kind', ['clear', 'hide'])
def test_nvl_hide_flushes_rows_before_publishing_the_lifecycle_event(kind):
    lifecycle, occurrences = [], ['old row']
    def reset():
        occurrences[:] = []
    def publish(event):
        assert not occurrences
        lifecycle.append(event['type'])
    ns = load_shim_functions('_vnf_nvl_' + kind + '_wrapper',
        '_vnf_observe_nvl_boundary', namespace={
            'vnf_player': types.SimpleNamespace(enabled=True),
            '_vnf_observe_rollback_resume': lambda: lifecycle.append('rollback'),
            '_vnf_flush_nvl_entries': lambda source, force: lifecycle.append((source, force)),
            '_vnf_reset_nvl_capture_state': reset,
            '_vnf_nvl_callback_occurrences': occurrences,
            '_vnf_client': types.SimpleNamespace(push_event=publish),
            '_vnf_log': lambda message: None,
            '_vnf_original_nvl_' + kind: lambda: lifecycle.append('native')})
    ns['_vnf_nvl_' + kind + '_wrapper']()
    assert lifecycle == ['rollback', ('pre-' + kind, True), 'nvl_' + kind, 'native']


def test_nvl_clear_observes_rollback_before_forced_page_flush():
    lifecycle = []
    ns = load_shim_functions(
        "_vnf_nvl_clear_wrapper", "_vnf_observe_nvl_boundary",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_observe_rollback_resume": (
                lambda: lifecycle.append("rollback-baseline")),
            "_vnf_flush_nvl_entries": (
                lambda source, force: lifecycle.append((source, force))),
            "_vnf_reset_nvl_capture_state": (
                lambda: lifecycle.append("reset")),
            "_vnf_client": types.SimpleNamespace(
                push_event=lambda event: lifecycle.append(event["type"])),
            "_vnf_log": lambda _message: None,
            "_vnf_original_nvl_clear": (
                lambda: lifecycle.append("original")),
        },
    )

    ns["_vnf_nvl_clear_wrapper"]()

    assert lifecycle == [
        "rollback-baseline",
        ("pre-clear", True),
        "reset",
        "nvl_clear",
        "original",
    ]


def test_nvl_capture_resets_on_discontinuous_timelines():
    tree = parse_shim_python()
    after_load = ast.unparse(function_node(tree, "_vnf_after_load_callback"))
    finish_rollback = ast.unparse(function_node(
        tree, "_vnf_finish_rollback_resume"))
    rollback_edge_observer = ast.unparse(function_node(
        tree, "_vnf_observe_rollback_resume"))
    rollback_interact_callback = ast.unparse(function_node(
        tree, "_vnf_rollback_resume_interact_callback"))

    assert "_vnf_baseline_nvl_capture_state()" in after_load
    assert "_vnf_baseline_nvl_capture_state()" in finish_rollback
    assert "_vnf_finish_rollback_resume()" in rollback_edge_observer
    assert "_vnf_engine_entry(_vnf_observe_rollback_resume)" in rollback_interact_callback

    start_source = ast.unparse(function_node(tree, "_vnf_start_callback"))
    assert "_vnf_reset_nvl_capture_state()" in start_source


@pytest.mark.parametrize(
    ("configured_name", "expected_name"),
    [
        ("Café Étoilé", "Café Étoilé"),
        (type("Unprintable", (), {
            "__str__": lambda self: (_ for _ in ()).throw(
                UnicodeEncodeError("ascii", "x", 0, 1, "test")),
        })(), "Unknown"),
    ],
)
def test_start_callback_survives_unicode_and_unprintable_titles(
    configured_name,
    expected_name,
):
    pushed = []
    logs = []
    prepublished = [("stale",)]
    renpy = types.SimpleNamespace(
        config=types.SimpleNamespace(name=configured_name),
        substitutions=types.SimpleNamespace(
            substitute=lambda value: (value, False)),
    )
    label_history = [("ending_fail1", 1.0)]
    ns = load_shim_functions(
        "_vnf_start_callback",
        namespace={
            "renpy": renpy,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_commit_pending_menu_caption": lambda: None,
            "_vnf_reset_nvl_capture_state": lambda: None,
            "_vnf_nvl_prepublished_callbacks": prepublished,
            "_vnf_label_history": label_history,
            "_vnf_reset_overlay_instance_generations": lambda: None,
            "_vnf_client": types.SimpleNamespace(
                push_event_sync=lambda event: pushed.append(event)),
            "_vnf_log": logs.append,
        },
    )

    ns["_vnf_start_callback"]()

    assert pushed == [{
        "type": "game_started",
        "game_name": expected_name,
        "version": "",
    }]
    assert logs == ["Game started: " + expected_name]
    assert prepublished == []
    # A new run has visited no labels (a frozen footer seen in a Roadwarden run).
    assert ns["_vnf_label_history"] == ()


def test_renpy6_rollback_wrapper_marks_successful_restart():
    class RestartContext(BaseException):
        pass

    pending = [False]
    game = types.SimpleNamespace(after_rollback=False, RestartContext=RestartContext)

    def successful_rollback():
        game.after_rollback = True
        raise RestartContext()

    ns = load_shim_functions(
        "_vnf_rollback_wrapper",
        namespace={
            "_vnf_original_rollback": successful_rollback,
            "_vnf_rollback_pending": pending,
            "_vnf_sys_mod": types.SimpleNamespace(
                _vnf_rollback_pending=pending, modules={}),
            "_vnf_is_renpy6": True,
            "renpy": types.SimpleNamespace(game=game),
        },
    )

    with pytest.raises(RestartContext):
        ns["_vnf_rollback_wrapper"]()

    assert pending == [True]

    source = SHIM.read_text(encoding="utf-8")
    assert "_vnf_rollback_pending = [False]" not in source
    assert "_VNF_NATIVE_LIST_TYPE((False,))" in source
    assert "_vnf_sys_mod._vnf_rollback_pending[0] = True" in source
    assert "_vnf_sys_mod._vnf_rollback_pending[0] = False" in source


def test_renpy6_rollback_wrapper_ignores_refused_rollback():
    pending = [False]
    ns = load_shim_functions(
        "_vnf_rollback_wrapper",
        namespace={
            "_vnf_original_rollback": lambda: None,
            "_vnf_rollback_pending": pending,
            "_vnf_is_renpy6": True,
            "renpy": types.SimpleNamespace(
                game=types.SimpleNamespace(after_rollback=False)),
        },
    )

    assert ns["_vnf_rollback_wrapper"]() is None
    assert pending == [False]


def test_renpy6_rollback_keymap_patch_replaces_previous_shim_wrapper():
    previous_wrapper = lambda: None
    previous_wrapper._vnf_owned_rollback_wrapper = True
    keymap = types.SimpleNamespace(keymap={"rollback": previous_wrapper})
    renpy = types.SimpleNamespace(
        config=types.SimpleNamespace(underlay=[keymap]))
    ns = load_shim_functions(
        "_vnf_rollback_wrapper",
        "_vnf_patch_renpy6_rollback_keymaps",
        namespace={
            "_vnf_original_rollback": lambda: None,
            "_vnf_previous_rollback_wrapper": previous_wrapper,
            "_vnf_rollback_pending": [False],
            "_vnf_is_renpy6": True,
            "renpy": renpy,
        },
    )

    ns["_vnf_patch_renpy6_rollback_keymaps"]()

    assert keymap.keymap["rollback"] is ns["_vnf_rollback_wrapper"]


@pytest.mark.parametrize('counted', [0, 1, 2])
@pytest.mark.parametrize('periodic_first', [False, True])
def test_renpy6_periodic_and_story_observers_consume_each_count_once(counted, periodic_first):
    lifecycle = []
    flushes = []
    pending = [True]
    after_rollback = types.SimpleNamespace(after_rollback=True)
    ns = load_shim_functions(
        "_vnf_periodic_nvl_watch",
        "_vnf_observe_rollback_resume",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_is_renpy6": True,
            "_vnf_sys_mod": types.SimpleNamespace(
                _vnf_rollback_pending=pending),
            "_vnf_finish_rollback_resume": (
                lambda: lifecycle.append("game_resumed")),
            "_vnf_rollback_resume_seen": [False],
            "_vnf_baseline_nvl_capture_state": lambda: None,
            "_vnf_flush_nvl_entries": flushes.append,
            "renpy": types.SimpleNamespace(game=after_rollback),
        },
    )

    ns['_vnf_runtime'].rollback_serial = counted
    ns['_vnf_runtime'].rollback_observed_serial = 0
    calls = ['_vnf_periodic_nvl_watch', '_vnf_observe_rollback_resume']
    for name in (calls if periodic_first else reversed(calls)):
        ns[name]()

    assert lifecycle == ["game_resumed"] * counted
    assert flushes == ["watch"]
    assert ns['_vnf_runtime'].rollback_observed_serial == counted
    if counted:
        assert pending == [False]


def test_renpy6_story_entry_observer_consumes_each_native_count_once():
    lifecycle = []
    pending = [True]
    after_rollback = types.SimpleNamespace(after_rollback=True)
    ns = load_shim_functions(
        "_vnf_observe_rollback_resume",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_is_renpy6": True,
            "_vnf_sys_mod": types.SimpleNamespace(
                _vnf_rollback_pending=pending),
            "_vnf_finish_rollback_resume": (
                lambda: lifecycle.append("game_resumed")),
            "_vnf_rollback_resume_seen": [False],
            "renpy": types.SimpleNamespace(game=after_rollback),
        },
    )

    ns['_vnf_runtime'].rollback_serial = 1
    ns["_vnf_observe_rollback_resume"]()
    ns["_vnf_observe_rollback_resume"]()

    assert lifecycle == ["game_resumed"]
    assert pending == [False]
    assert ns['_vnf_runtime'].rollback_observed_serial == 1

    after_rollback.after_rollback = False
    ns["_vnf_observe_rollback_resume"]()
    assert lifecycle == ["game_resumed"]
    assert ns['_vnf_runtime'].rollback_observed_serial == 1

    pending[0] = True
    after_rollback.after_rollback = True
    ns['_vnf_runtime'].rollback_serial += 1
    ns["_vnf_observe_rollback_resume"]()
    ns["_vnf_observe_rollback_resume"]()
    assert lifecycle == ["game_resumed", "game_resumed"]
    assert ns['_vnf_runtime'].rollback_observed_serial == 2


def test_after_load_resume_suppresses_spurious_rollback_observation():
    """A load's own after_rollback flag must not add a second game_resumed."""
    lifecycle = []
    after_rollback = types.SimpleNamespace(after_rollback=True)
    ns = _after_load_observer_env(
        lifecycle, renpy6=False, latch_pending=False,
        after_rollback=after_rollback)

    ns["_vnf_after_load_callback"]()
    # The restored statement re-executes with the rollback flag still set.
    ns["_vnf_observe_rollback_resume"]()
    ns["_vnf_observe_rollback_resume"]()

    assert lifecycle == ["game_resumed:load"]
    assert getattr(ns['_vnf_runtime'], 'rollback_observed_serial', 0) == 0


    # A post-load flag transition is not a boundary; a later counted native
    # rollback is still observed exactly once.
    after_rollback.after_rollback = False
    ns["_vnf_observe_rollback_resume"]()
    assert lifecycle == ["game_resumed:load"]
    after_rollback.after_rollback = True
    ns['_vnf_runtime'].rollback_serial = 1
    ns["_vnf_observe_rollback_resume"]()
    ns["_vnf_observe_rollback_resume"]()
    assert lifecycle == ["game_resumed:load", "game_resumed:rollback"]
    assert ns['_vnf_runtime'].rollback_observed_serial == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_after_load_reengages_only_configured_auto_advance(enabled):
    lifecycle = []
    ns = _after_load_observer_env(
        lifecycle, renpy6=False, latch_pending=False,
        after_rollback=types.SimpleNamespace(after_rollback=True))
    ns["vnf_player"].auto_advance = enabled
    calls = []
    ns["_vnf_enable_auto_advance"] = lambda: calls.append("enabled")
    ns["_vnf_disable_auto_advance"] = lambda: calls.append("disabled")
    ns["_vnf_after_load_callback"]()
    assert calls == (["enabled"] if enabled else ["disabled"])
    assert lifecycle == ["game_resumed:load"]


def test_after_load_resume_consumes_renpy6_rollback_latch():
    """On Ren'Py 6 the load's internal rollback latch is retired by the load."""
    lifecycle = []
    after_rollback = types.SimpleNamespace(after_rollback=True)
    ns = _after_load_observer_env(
        lifecycle, renpy6=True, latch_pending=True,
        after_rollback=after_rollback)

    ns["_vnf_after_load_callback"]()
    ns["_vnf_observe_rollback_resume"]()

    assert lifecycle == ["game_resumed:load"]
    assert ns["_vnf_sys_mod"]._vnf_rollback_pending == [False]
    assert ns["_vnf_rollback_resume_seen"] == [True]


def test_modern_watcher_baselines_rollback_before_flushing_restored_rows():
    restored_rows = [
        ("SYSTEM", "Completion header."),
        ("ARIA>", "Completion detail."),
        ("ARIA>", "Final completion line."),
    ]
    published = []
    lifecycle = []
    renpy = types.SimpleNamespace(
        game=types.SimpleNamespace(after_rollback=True, context=lambda: renpy.store),
        store=types.SimpleNamespace(nvl_list=restored_rows),
        text=types.SimpleNamespace(extras=types.SimpleNamespace(
            filter_text_tags=lambda value, allow: value)),
    )
    ns = load_shim_functions(
        "_vnf_nvl_speaker_key",
        "_vnf_nvl_event_key",
        "_vnf_note_nvl_callback_event",
        "_vnf_claim_nvl_callback_event",
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        "_vnf_baseline_nvl_capture_state",
        "_vnf_finish_rollback_resume",
        "_vnf_observe_rollback_resume",
        "_vnf_periodic_nvl_watch",
        namespace={
            "renpy": renpy,
            "vnf_player": types.SimpleNamespace(enabled=True, auto_advance=False),
            "_vnf_is_renpy6": False,
            "_vnf_sys_mod": types.SimpleNamespace(_vnf_rollback_pending=[False]),
            "_vnf_rollback_resume_seen": [False],
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_watch_first_fp": [None],
            "_vnf_nvl_tracker_page_fp": [None],
            "_vnf_nvl_added_since_watch": [0],
            "_vnf_nvl_callback_occurrences": [],
            "_vnf_nvl_prepublished_callbacks": [],
            "_vnf_nvl_entries_since_watch": [],
            "_vnf_nvl_recorded_adds_pending_done": [],
            "_vnf_stringify": lambda value: str(value),
            "basestring": str,
            "_vnf_nvl_event_key": lambda event: (
                event.get("character"), event.get("text", "")),
            "_vnf_nvl_entry_event": lambda entry: {
                "type": "dialogue" if entry[0] else "narration",
                "character": entry[0],
                "text": entry[1],
                "mode": "nvl",
            },
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": lambda entry, source: None,
            "_vnf_mouse": types.SimpleNamespace(sync=lambda: None),
            "_vnf_commit_pending_menu_caption": lambda: None,
            "_vnf_reset_overlay_instance_generations": lambda: None,
            "_vnf_client": types.SimpleNamespace(
                push_event_sync=lambda event: lifecycle.append(event)),
            "_vnf_time": types.SimpleNamespace(time=lambda: 123.0),
        },
    )

    ns['_vnf_runtime'].rollback_serial = 1
    ns["_vnf_periodic_nvl_watch"]()

    assert published == []
    assert [event["type"] for event in lifecycle] == ["game_resumed"]

    ns["_vnf_periodic_nvl_watch"]()
    assert published == []
    assert len(lifecycle) == 1

    current_row = ("ARIA>", "Current restored interaction.")
    restored_rows.append(current_row)
    ns["_vnf_nvl_entries_since_watch"].append(current_row)
    ns["_vnf_periodic_nvl_watch"]()
    assert ns["_vnf_nvl_entries_since_watch"] == [current_row]

    current_event = {
        "type": "dialogue", "character": "ARIA>",
        "text": "Current restored interaction.", "mode": "nvl",
    }
    published.append((current_row, "callback"))
    ns["_vnf_note_nvl_callback_event"](current_event, "ARIA>")

    def publish_unowned(entry, source):
        event = {
            "type": "dialogue", "character": entry[0],
            "text": entry[1], "mode": "nvl",
        }
        if not ns["_vnf_claim_nvl_callback_event"](event):
            published.append((entry, source))

    ns["_vnf_publish_nvl_entry"] = publish_unowned

    renpy.game.after_rollback = False
    fresh_row = ("ARIA>", "Fresh after rollback.")
    restored_rows.append(fresh_row)
    ns["_vnf_nvl_entries_since_watch"].append(fresh_row)
    ns["_vnf_periodic_nvl_watch"]()

    assert published == [
        (("ARIA>", "Current restored interaction."), "callback"),
        (("ARIA>", "Fresh after rollback."), "watch"),
    ]


def test_nvl_resume_baselines_restored_rows_before_watching():
    restored_rows = [(None, "Already shown.")]
    published = []
    last_len = [0]
    first_fp = [None]
    occurrences = [(None, "Abandoned callback marker.", None)]
    prepublished = [("abandoned inverse marker",)]
    renpy = types.SimpleNamespace(
        store=types.SimpleNamespace(nvl_list=restored_rows))
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        "_vnf_baseline_nvl_capture_state",
        namespace={
            "renpy": renpy,
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": first_fp,
            "_vnf_nvl_added_since_watch": [4],
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_prepublished_callbacks": prepublished,
            "_vnf_nvl_event_key": lambda event: (None, event.get("text", "")),
            "_vnf_nvl_entry_event": lambda entry: None,
            "_vnf_claim_nvl_callback_event": lambda event: False,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source: published.append((entry, source))),
        },
    )

    ns["_vnf_baseline_nvl_capture_state"]()
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == []
    assert occurrences == []
    assert prepublished == []
    assert ns["_vnf_nvl_added_since_watch"] == [0]

    restored_rows.append((None, "New after resume."))
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [((None, "New after resume."), "watch")]


def test_modern_visible_scrape_observes_rollback_before_screen_push():
    calls = []
    ns = load_shim_functions(
        "_vnf_visible_scrape_interact_callback",
        namespace={
            "_vnf_client": types.SimpleNamespace(_restoring_load=True),
            "_vnf_observe_rollback_resume": (
                lambda: calls.append("resume")),
            "_vnf_scrape_visible_screens": (
                lambda: calls.append("screen")),
            "vnf_player": types.SimpleNamespace(enabled=True, debug=False),
        },
    )

    ns["_vnf_visible_scrape_interact_callback"]()

    assert calls == ["resume", "screen"]


    # Pre-render callback must not retire restored presentation ownership.
    assert ns["_vnf_client"]._restoring_load is True


def test_nvl_watcher_does_not_replay_reconstructed_equivalent_page():
    original_rows = [
        ("SYSTEM", "Retained header."),
        ("ARIA>", "Already shown."),
    ]
    published = []
    last_len = [2]
    first_fp = [None]
    occurrences = []
    store = types.SimpleNamespace(nvl_list=original_rows)
    renpy = types.SimpleNamespace(store=store)
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        "_vnf_reset_nvl_capture_state",
        namespace={
            "renpy": renpy,
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": first_fp,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": lambda entry: None,
            "_vnf_claim_nvl_callback_event": lambda event: False,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source: published.append((entry, source))),
        },
    )
    first_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    # A fresh tuple and list represent the same retained NVL page.
    store.nvl_list = [
        ("SYSTEM", "Retained header."),
        ("ARIA>", "Already shown."),
    ]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == []
    assert last_len == [2]

    # Ren'Py's NVL extend replaces a row in place. The unchanged prefix must
    # not replay; only the replacement row is offered to the fallback path.
    store.nvl_list = [
        ("SYSTEM", "Retained header."),
        ("ARIA>", "A new page."),
    ]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [(("ARIA>", "A new page."), "watch")]

    # An explicitly observed clear is the generation signal that makes an
    # exactly identical fresh page distinguishable from reconstruction.
    published[:] = []
    ns["_vnf_reset_nvl_capture_state"]()
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [
        (("SYSTEM", "Retained header."), "watch"),
        (("ARIA>", "A new page."), "watch"),
    ]


def test_nvl_watcher_extend_preserves_prefix_and_claims_replacement():
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    original_rows = [
        (None, "Retained narration."),
        ("ARIA>", "The signal is weak."),
    ]
    last_len = [2]
    page_fp = [None]
    store = types.SimpleNamespace(nvl_list=original_rows)
    watcher_ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": [1],
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )
    page_fp[0] = watcher_ns["_vnf_nvl_fingerprint"](original_rows)
    callback_event = {
        "type": "dialogue",
        "character": "ARIA>",
        "text": "The signal is weakening.",
        "mode": "nvl",
    }
    occurrence_ns["_vnf_note_nvl_callback_event"](
        callback_event, "aria_nvl")

    # Ren'Py's NVL extend replaces only the last row in nvl_list.
    store.nvl_list = [
        (None, "Retained narration."),
        ("ARIA>", "The signal is weakening."),
    ]
    watcher_ns["_vnf_flush_nvl_entries"]("watch")

    assert pushed == []
    assert occurrences == []
    assert last_len == [2]


def test_nvl_watcher_extend_and_append_between_ticks_loses_neither_row():
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    original_rows = [
        (None, "Retained narration."),
        ("ARIA>", "The signal is weak."),
    ]
    last_len = [2]
    page_fp = [None]
    store = types.SimpleNamespace(nvl_list=original_rows)
    watcher_ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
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
    page_fp[0] = watcher_ns["_vnf_nvl_fingerprint"](original_rows)
    replacement = {
        "type": "dialogue", "character": "ARIA>",
        "text": "The signal is weakening.", "mode": "nvl",
    }
    appended = {
        "type": "narration", "text": "Static fills the room.", "mode": "nvl",
    }
    occurrence_ns["_vnf_note_nvl_callback_event"](replacement, "aria_nvl")
    occurrence_ns["_vnf_note_nvl_callback_event"](appended, None)

    store.nvl_list = [
        (None, "Retained narration."),
        ("ARIA>", "The signal is weakening."),
        (None, "Static fills the room."),
    ]
    watcher_ns["_vnf_flush_nvl_entries"]("watch")

    assert pushed == []
    assert occurrences == []
    assert last_len == [3]


def test_nvl_watcher_bounded_window_publishes_only_new_tail():
    published = []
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
            "_vnf_nvl_added_since_watch": [1],
            "_vnf_nvl_callback_occurrences": [],
            "_vnf_nvl_entry_event": lambda entry: None,
            "_vnf_nvl_event_key": lambda event: (None, event.get("text", "")),
            "_vnf_claim_nvl_callback_event": lambda event: False,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source: published.append((entry, source))),
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    store.nvl_list = [(None, "B"), (None, "C"), (None, "D")]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [((None, "D"), "watch")]
    assert last_len == [3]


def test_nvl_watcher_bounded_window_prefers_longer_overlap_with_repeats():
    published = []
    original_rows = [(None, "A"), (None, "A"), (None, "B")]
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
            "_vnf_nvl_added_since_watch": [1],
            "_vnf_nvl_callback_occurrences": [],
            "_vnf_nvl_entry_event": lambda entry: None,
            "_vnf_nvl_event_key": lambda event: (None, event.get("text", "")),
            "_vnf_claim_nvl_callback_event": lambda event: False,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source: published.append((entry, source))),
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    store.nvl_list = [(None, "A"), (None, "B"), (None, "C")]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [((None, "C"), "watch")]
    assert last_len == [3]


def test_nvl_watcher_repeated_multiappend_does_not_skip_new_row():
    published = []
    original_rows = [(None, "A"), (None, "B"), (None, "A")]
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
            # Model a callback-missing engine: both new rows must come from
            # the fallback even though their values appeared on the old page.
            "_vnf_nvl_callback_occurrences": [],
            "_vnf_nvl_entry_event": lambda entry: None,
            "_vnf_nvl_event_key": lambda event: (None, event.get("text", "")),
            "_vnf_claim_nvl_callback_event": lambda event: False,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source: published.append((entry, source))),
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    # Two appends evict A then B. The surviving old tail A is the one-row
    # exact overlap; the following B is a new occurrence despite its value.
    store.nvl_list = [(None, "A"), (None, "B"), (None, "C")]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [((None, "B"), "watch"), ((None, "C"), "watch")]
    assert last_len == [3]


def test_nvl_watcher_bounded_roll_with_extend_uses_add_provenance():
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
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)
    extended = {"type": "narration", "text": "D", "mode": "nvl"}
    appended = {"type": "narration", "text": "E", "mode": "nvl"}
    pushed.extend([extended, appended])
    occurrence_ns["_vnf_note_nvl_callback_event"](extended)
    occurrence_ns["_vnf_note_nvl_callback_event"](appended)

    # At the cap, A is evicted, C is extended to D, then E is appended.
    store.nvl_list = [(None, "B"), (None, "D"), (None, "E")]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert pushed == [extended, appended]
    assert occurrences == []
    assert last_len == [3]


def test_nvl_watcher_full_capped_turnover_never_drops_repeated_prefix():
    published = []
    original_rows = [(None, "A"), (None, "B"), (None, "A")]
    last_len = [3]
    page_fp = [None]
    additions = [3]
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
            "_vnf_nvl_added_since_watch": additions,
            "_vnf_nvl_callback_occurrences": [],
            "_vnf_nvl_entry_event": lambda entry: None,
            "_vnf_claim_nvl_callback_event": lambda event: False,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": (
                lambda entry, source: published.append((entry, source))),
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    store.nvl_list = [(None, "A"), (None, "C"), (None, "D")]
    ns["_vnf_flush_nvl_entries"]("watch")

    assert published == [
        ((None, "A"), "watch"),
        ((None, "C"), "watch"),
        ((None, "D"), "watch"),
    ]
    assert additions == [0]


def test_nvl_add_tracker_is_idempotent_and_uses_native_counter():
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    sys_state = types.SimpleNamespace()
    native_list_type = type(json.loads("[]"))
    sys_state._vnf_nvl_added_since_watch = native_list_type((0,))
    sys_state._vnf_nvl_entries_since_watch = native_list_type()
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
    first_wrapper = FakeNVLCharacter.do_add
    ns["_vnf_install_nvl_add_tracker"]()
    assert FakeNVLCharacter.do_add is first_wrapper

    result = FakeNVLCharacter().do_add("ARIA>", "Line", multiple=2)

    assert result == ("ARIA>", "Line", 2)
    assert sys_state._vnf_nvl_added_since_watch == [1]
    assert sys_state._vnf_nvl_entries_since_watch == [("ARIA>", "Line")]


def test_nvl_add_observes_rollback_before_capturing_restored_page():
    """The first rebuilt do_add must baseline rollback before fallback scan."""
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    native_list_type = type(json.loads("[]"))
    store = types.SimpleNamespace(
        NVLCharacter=FakeNVLCharacter,
        nvl_list=[(None, "Restored page row")],
    )
    tracker_page = [None]
    captured = []
    calls = []
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=native_list_type((0,)),
        _vnf_nvl_entries_since_watch=native_list_type(),
    )

    def observe_rollback():
        calls.append("rollback")
        tracker_page[0] = tuple(store.nvl_list)

    def capture_restored_page(source, publish):
        calls.append((source, publish))
        if tracker_page[0] != tuple(store.nvl_list):
            captured.extend(store.nvl_list)

    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(store=store),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": tracker_page,
            "_vnf_nvl_prepublished_callbacks": native_list_type(),
            "_vnf_observe_rollback_resume": observe_rollback,
            "_vnf_capture_untracked_nvl_delta": capture_restored_page,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    FakeNVLCharacter().do_add(None, "Rebuilt current row")

    assert calls[:2] == ["rollback", ("pre-add", True)]
    assert captured == []
    assert sys_state._vnf_nvl_entries_since_watch == [
        (None, "Rebuilt current row"),
    ]


def test_nvl_add_tracker_does_not_accumulate_while_disabled():
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    native_list_type = type(json.loads("[]"))
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=native_list_type((0,)),
        _vnf_nvl_entries_since_watch=native_list_type())
    player = types.SimpleNamespace(enabled=False)
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(NVLCharacter=FakeNVLCharacter)),
            "_vnf_sys_mod": sys_state,
            "vnf_player": player,
        },
    )
    ns["_vnf_install_nvl_add_tracker"]()

    for index in range(256):
        FakeNVLCharacter().do_add(None, "Line %d" % index)

    assert sys_state._vnf_nvl_added_since_watch == [0]
    assert sys_state._vnf_nvl_entries_since_watch == []

    player.enabled = True
    FakeNVLCharacter().do_add(None, "Connected.")
    assert sys_state._vnf_nvl_added_since_watch == [1]
    assert sys_state._vnf_nvl_entries_since_watch == [(None, "Connected.")]


def test_nvl_done_tracker_rewraps_replacements_without_double_merging():
    calls = []
    merges = []
    captures = []

    class FakeNVLCharacter:
        def do_done(self, who, what, multiple=None):
            calls.append("base")

    store = types.SimpleNamespace(
        NVLCharacter=FakeNVLCharacter, nvl_list=[])
    sys_state = types.SimpleNamespace()
    depth = [0]
    ns = load_shim_functions(
        "_vnf_install_nvl_done_tracker",
        namespace={
            "renpy": types.SimpleNamespace(store=store),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_done_tracker_depth": depth,
            "_vnf_nvl_done_in_progress_entries": [],
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_capture_untracked_nvl_delta": (
                lambda source, publish: captures.append(source)),
            "_vnf_nvl_fingerprint": lambda page: tuple(page or ()),
            "_vnf_claim_recorded_nvl_add": lambda character, args: True,
            "_vnf_deactivate_recorded_nvl_display": (
                lambda character, args: None),
            "_vnf_merge_nvl_method_delta": (
                lambda *args: merges.append(args)),
        },
    )
    ns["_vnf_install_nvl_done_tracker"]()
    first_tracker = FakeNVLCharacter.do_done

    def foreign_delegate(self, *args, **kwargs):
        calls.append("delegate")
        return first_tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_done = foreign_delegate
    ns["_vnf_install_nvl_done_tracker"]()
    FakeNVLCharacter().do_done(None, "Delegated")

    assert calls == ["delegate", "base"]
    assert captures == ["pre-done"]
    assert len(merges) == 1
    assert depth == [0]

    calls[:] = []
    captures[:] = []
    merges[:] = []

    def foreign_replacement(self, *args, **kwargs):
        calls.append("replacement")

    FakeNVLCharacter.do_done = foreign_replacement
    ns["_vnf_install_nvl_done_tracker"]()
    assert FakeNVLCharacter.do_done is not foreign_replacement
    FakeNVLCharacter().do_done(None, "Replaced")

    assert calls == ["replacement"]
    assert captures == ["pre-done"]
    assert len(merges) == 1
    assert depth == [0]


def test_nvl_reinit_drops_unpaired_native_entry_queue_and_baselines_page():
    native_list_type = type(json.loads("[]"))
    pending = native_list_type(((None, "Already callback-owned."),))
    sys_state = types.SimpleNamespace(
        _vnf_nvl_entries_since_watch=pending)
    ns = load_shim_functions(
        "_vnf_prepare_nvl_entry_queue",
        namespace={
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": native_list_type,
        },
    )

    queue, reloaded = ns["_vnf_prepare_nvl_entry_queue"]()

    assert reloaded is True
    assert queue is pending
    assert queue == []
    source = SHIM.read_text(encoding="utf-8")
    assert "if _vnf_nvl_tracker_reloaded:" in source
    assert "_vnf_baseline_nvl_capture_state()" in source


def test_nvl_pre_queue_tracker_upgrade_is_treated_as_reinit():
    native_list_type = type(json.loads("[]"))
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=native_list_type((3,)),
        _vnf_nvl_tracker_class=object,
        _vnf_nvl_tracker_wrapper=lambda *args: None)
    ns = load_shim_functions(
        "_vnf_prepare_nvl_entry_queue",
        namespace={
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": native_list_type,
        },
    )

    queue, reloaded = ns["_vnf_prepare_nvl_entry_queue"]()

    assert reloaded is True
    assert queue == []
    assert sys_state._vnf_nvl_entries_since_watch is queue


def test_nvl_tracker_upgrade_normalizes_delegating_v1_counter():
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    original = FakeNVLCharacter.do_add

    def v1_tracker(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        counter[0] += 1
        return result

    v1_tracker._vnf_owned_nvl_add_tracker = True
    v1_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        return v1_tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=v1_tracker)
    player = types.SimpleNamespace(enabled=True)
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(NVLCharacter=FakeNVLCharacter)),
            "_vnf_sys_mod": sys_state,
            "vnf_player": player,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    FakeNVLCharacter().do_add("ARIA>", "One exact occurrence.")

    assert counter == [1]
    assert entries == [("ARIA>", "One exact occurrence.")]

    player.enabled = False
    FakeNVLCharacter().do_add("ARIA>", "Not tracked.")
    assert counter == [1]
    assert entries == [("ARIA>", "One exact occurrence.")]


def test_nvl_tracker_upgrade_normalizes_delegating_v2_exact_queue():
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    pending_done = native_list_type()
    original = FakeNVLCharacter.do_add

    def v2_tracker(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        counter[0] += 1
        entries.append((args[0], args[1]))
        return result

    v2_tracker._vnf_owned_nvl_add_tracker = True
    v2_tracker._vnf_nvl_tracker_version = 2
    v2_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        return v2_tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=v2_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(NVLCharacter=FakeNVLCharacter)),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    character = FakeNVLCharacter()
    character.do_add("ARIA>", "One v3 occurrence.")

    assert counter == [1]
    assert entries == [("ARIA>", "One v3 occurrence.")]
    assert pending_done == [
        (id(character), "ARIA>", "One v3 occurrence.", False),
    ]


@pytest.mark.parametrize("installed_version", [3, 4, 6])
def test_nvl_add_tracker_upgrades_committed_wrappers_on_reload(
        installed_version):
    """Shift+R must replace wrappers carrying older persistence boundaries."""
    calls = []

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            calls.append("base")

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    pending_done = native_list_type()
    original = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        calls.append("old")
        result = original(self, *args, **kwargs)
        counter[0] += 1
        entries.append((args[0], args[1]))
        pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = installed_version
    old_tracker._vnf_original_nvl_add = original
    FakeNVLCharacter.do_add = old_tracker
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(
                    NVLCharacter=FakeNVLCharacter, nvl_list=[])),
            "_vnf_renpy_version": (6, 99, 12, 4),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    character = FakeNVLCharacter()
    character.do_add("ARIA>", "Upgraded occurrence.")

    assert calls == ["base"]
    assert FakeNVLCharacter.do_add is not old_tracker
    assert FakeNVLCharacter.do_add._vnf_nvl_tracker_version == 8
    assert counter == [1]
    assert entries == [("ARIA>", "Upgraded occurrence.")]
    assert pending_done == [
        (id(character), "ARIA>", "Upgraded occurrence.", False),
    ]


@pytest.mark.parametrize(
    ("installed_version", "engine_version", "events_after_add"),
    [
        (3, (6, 99, 12, 4), 0),
        (4, (6, 99, 13), 1),
    ],
)
def test_nvl_add_tracker_upgrade_neutralizes_nested_old_merge(
        installed_version, engine_version, events_after_add):
    """A foreign outer wrapper may delegate through an installed old tracker."""
    occurrence_ns, pushed, _occurrences = _nvl_occurrence_env()
    calls = []
    merge_holder = [None]

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            calls.append("base")
            store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        NVLCharacter=FakeNVLCharacter, nvl_list=[])
    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    pending_done = native_list_type()
    tracker_fp = [()]
    original = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        calls.append("old")
        before = tracker_fp[0]
        result = original(self, *args, **kwargs)
        tracked = ((args[0], args[1]) if installed_version == 4 else None)
        merge_holder[0](
            before, tuple(store.nvl_list), tracked, "post-add", True)
        counter[0] += 1
        entries.append((args[0], args[1]))
        pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = installed_version
    old_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        calls.append("foreign")
        return old_tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_nvl_fingerprint",
        "_vnf_publish_and_queue_nvl_entry",
        "_vnf_merge_nvl_method_delta",
        namespace={
            "renpy": types.SimpleNamespace(store=store),
            "_vnf_renpy_version": engine_version,
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": native_list_type,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_entries_since_watch": entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    merge_holder[0] = ns["_vnf_merge_nvl_method_delta"]

    ns["_vnf_install_nvl_add_tracker"]()
    character = FakeNVLCharacter()
    character.do_add("ARIA>", "Nested upgraded occurrence.")

    assert calls == ["foreign", "old", "base"]
    assert FakeNVLCharacter.do_add._vnf_nvl_tracker_version == 8
    assert len(pushed) == events_after_add
    assert counter == [1]
    assert entries == [
        ("ARIA>", "Nested upgraded occurrence."),
    ] * (events_after_add + 1)
    assert pending_done == [
        (id(character), "ARIA>", "Nested upgraded occurrence.", False),
    ]
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


def test_nvl_add_tracker_upgrade_preserves_reentrant_current_calls():
    """Legacy cleanup must not erase a nested call through the new tracker."""
    calls = []
    nested_character = [None]

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            calls.append(("base", who))
            if who == "outer":
                nested_character[0].do_add("inner", "Nested occurrence.")

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    pending_done = native_list_type()
    original = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        calls.append(("old", args[0]))
        result = original(self, *args, **kwargs)
        counter[0] += 1
        entries.append((args[0], args[1]))
        pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = 4
    old_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        calls.append(("foreign", args[0]))
        return old_tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(
                    NVLCharacter=FakeNVLCharacter, nvl_list=[])),
            "_vnf_renpy_version": (6, 99, 12, 4),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    outer_character = FakeNVLCharacter()
    nested_character[0] = FakeNVLCharacter()
    outer_character.do_add("outer", "Outer occurrence.")

    assert calls == [
        ("foreign", "outer"),
        ("old", "outer"),
        ("base", "outer"),
        ("foreign", "inner"),
        ("old", "inner"),
        ("base", "inner"),
    ]
    assert counter == [2]
    assert entries == [
        ("inner", "Nested occurrence."),
        ("outer", "Outer occurrence."),
    ]
    assert pending_done == [
        (id(nested_character[0]), "inner", "Nested occurrence.", False),
        (id(outer_character), "outer", "Outer occurrence.", False),
    ]
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


def test_nvl_add_tracker_upgrade_cleans_legacy_effects_after_raise():
    """A foreign wrapper raising after delegation must leave no old receipt."""

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return (who, what, multiple)

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    pending_done = native_list_type()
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
        old_tracker(self, *args, **kwargs)
        raise ValueError("foreign wrapper failed after delegation")

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(
                    NVLCharacter=FakeNVLCharacter, nvl_list=[])),
            "_vnf_renpy_version": (6, 99, 12, 4),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    with pytest.raises(ValueError, match="failed after delegation"):
        FakeNVLCharacter().do_add("ARIA>", "Failed occurrence.")

    assert counter == [0]
    assert entries == []
    assert pending_done == []
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


def test_nvl_add_tracker_upgrade_survives_queue_drain_during_delegate():
    """Queue positions may change before the old wrapper records its call."""
    character_holder = [None]

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            entries[:] = []
            pending_done[:] = []
            counter[0] = 0

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((7,))
    entries = native_list_type((("old", "Already delivered."),))
    pending_done = native_list_type(((123, "old", "Pending."),))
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
        return old_tracker(self, *args, **kwargs)

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(
                    NVLCharacter=FakeNVLCharacter, nvl_list=[])),
            "_vnf_renpy_version": (6, 99, 12, 4),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    character_holder[0] = FakeNVLCharacter()
    character_holder[0].do_add("ARIA>", "After the drain.")

    assert counter == [1]
    assert entries == [("ARIA>", "After the drain.")]
    assert pending_done == [
        (id(character_holder[0]), "ARIA>", "After the drain.", False),
    ]
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


@pytest.mark.parametrize("installed_version", [1, 4])
@pytest.mark.parametrize(
    ("reset_timing", "expected_occurrences"),
    [("before", 1), ("after", 0)],
)
def test_nvl_add_tracker_upgrade_tracks_reset_generation(
        installed_version, reset_timing, expected_occurrences):
    """A nested timeline reset must not hide the old wrapper's new record."""
    reset_holder = [None]

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            if reset_timing == "before":
                reset_holder[0]()

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((1,))
    entries = native_list_type((("ARIA>", "Repeated line."),))
    pending_done = native_list_type()
    callback_occurrences = native_list_type()
    tracker_fp = [()]
    watch_last_len = [1]
    watch_first_fp = [("prior",)]
    original = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        counter[0] += 1
        if installed_version >= 2:
            entries.append((args[0], args[1]))
            pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = installed_version
    old_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        result = old_tracker(self, *args, **kwargs)
        if reset_timing == "after":
            reset_holder[0]()
        return result

    FakeNVLCharacter.do_add = foreign_outer
    character = FakeNVLCharacter()
    pending_done.append(
        (id(character), "ARIA>", "Repeated line.", False))
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_capture_reset_epoch=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_reset_nvl_capture_state",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(
                    NVLCharacter=FakeNVLCharacter, nvl_list=[])),
            "_vnf_renpy_version": (6, 99, 12, 4),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
            "_vnf_nvl_callback_occurrences": callback_occurrences,
            "_vnf_nvl_watch_last_len": watch_last_len,
            "_vnf_nvl_watch_first_fp": watch_first_fp,
            "_vnf_nvl_added_since_watch": counter,
            "_vnf_nvl_entries_since_watch": entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
        },
    )
    reset_holder[0] = ns["_vnf_reset_nvl_capture_state"]

    ns["_vnf_install_nvl_add_tracker"]()
    character.do_add("ARIA>", "Repeated line.")

    assert counter == [expected_occurrences]
    assert entries == [
        ("ARIA>", "Repeated line."),
    ] * expected_occurrences
    assert pending_done == ([
        (id(character), "ARIA>", "Repeated line.", False),
    ] if expected_occurrences else [])
    assert sys_state._vnf_nvl_capture_reset_epoch == [1]
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


def test_nvl_add_tracker_upgrade_does_not_assume_foreign_delegation():
    """A conditional foreign wrapper may return without calling the old one."""
    calls = []

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            calls.append("base")

    native_list_type = type(json.loads("[]"))
    counter = native_list_type((1,))
    entries = native_list_type((("ARIA>", "Repeated line."),))
    pending_done = native_list_type()
    original = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        calls.append("old")
        result = original(self, *args, **kwargs)
        counter[0] += 1
        entries.append((args[0], args[1]))
        pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = 4
    old_tracker._vnf_original_nvl_add = original

    def foreign_outer(self, *args, **kwargs):
        calls.append("foreign")
        return (args, kwargs)

    FakeNVLCharacter.do_add = foreign_outer
    character = FakeNVLCharacter()
    pending_done.append(
        (id(character), "ARIA>", "Repeated line.", False))
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        namespace={
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(
                    NVLCharacter=FakeNVLCharacter, nvl_list=[])),
            "_vnf_renpy_version": (7, 5, 2),
            "_vnf_sys_mod": sys_state,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": [()],
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_fingerprint": lambda rows: tuple(rows or ()),
            "_vnf_merge_nvl_method_delta": lambda *args: None,
        },
    )

    ns["_vnf_install_nvl_add_tracker"]()
    character.do_add("ARIA>", "Repeated line.")

    assert calls == ["foreign"]
    assert counter == [2]
    assert entries == [
        ("ARIA>", "Repeated line."),
        ("ARIA>", "Repeated line."),
    ]
    assert pending_done == [
        (id(character), "ARIA>", "Repeated line.", False),
    ]
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]


@pytest.mark.parametrize("reset_after_done", [False, True])
def test_nvl_add_tracker_upgrade_carries_nested_done_completion(
        reset_after_done):
    """A foreign wrapper completing do_done must not leave a stale receipt."""
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    merge_holder = [None]
    reset_holder = [None]

    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            return None

        def do_done(self, who, what, multiple=None):
            store.nvl_list.append((None, "Direct completion row."))
            store.nvl_list.append((who, what))

    store = types.SimpleNamespace(
        NVLCharacter=FakeNVLCharacter, nvl_list=[])
    native_list_type = type(json.loads("[]"))
    counter = native_list_type((0,))
    entries = native_list_type()
    pending_done = native_list_type()
    done_in_progress = native_list_type()
    tracker_fp = [()]
    original_add = FakeNVLCharacter.do_add

    def old_tracker(self, *args, **kwargs):
        before = tracker_fp[0]
        result = original_add(self, *args, **kwargs)
        merge_holder[0](
            before, tuple(store.nvl_list), (args[0], args[1]),
            "post-add", True)
        counter[0] += 1
        entries.append((args[0], args[1]))
        pending_done.append((id(self), args[0], args[1], False))
        return result

    old_tracker._vnf_owned_nvl_add_tracker = True
    old_tracker._vnf_nvl_tracker_version = 4
    old_tracker._vnf_original_nvl_add = original_add

    def foreign_outer(self, *args, **kwargs):
        result = old_tracker(self, *args, **kwargs)
        self.do_done(*args, **kwargs)
        if reset_after_done:
            store.nvl_list[:] = []
            reset_holder[0]()
        return result

    FakeNVLCharacter.do_add = foreign_outer
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=counter,
        _vnf_nvl_entries_since_watch=entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=done_in_progress,
        _vnf_nvl_add_merge_suppressed=[0],
        _vnf_nvl_tracker_class=FakeNVLCharacter,
        _vnf_nvl_tracker_wrapper=old_tracker,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
        "_vnf_nvl_fingerprint",
        "_vnf_publish_and_queue_nvl_entry",
        "_vnf_merge_nvl_method_delta",
        "_vnf_claim_recorded_nvl_add",
        "_vnf_deactivate_recorded_nvl_display",
        "_vnf_reset_nvl_capture_state",
        namespace={
            "renpy": types.SimpleNamespace(store=store),
            "_vnf_renpy_version": (7, 5, 2),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": native_list_type,
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_nvl_done_tracker_depth": [0],
            "_vnf_nvl_watch_first_fp": [None],
            "_vnf_nvl_watch_last_len": [0],
            "_vnf_nvl_added_since_watch": counter,
            "_vnf_nvl_done_in_progress_entries": done_in_progress,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_capture_untracked_nvl_delta": lambda *args: None,
            "_vnf_nvl_entries_since_watch": entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    merge_holder[0] = ns["_vnf_merge_nvl_method_delta"]
    reset_holder[0] = ns["_vnf_reset_nvl_capture_state"]

    ns["_vnf_install_nvl_add_tracker"]()
    ns["_vnf_install_nvl_done_tracker"]()
    character = FakeNVLCharacter()
    character.do_add("ARIA>", "Completed inside the wrapper.")

    assert [event["text"] for event in pushed] == [
        "Direct completion row.",
    ]
    assert len(occurrences) == (0 if reset_after_done else 1)
    assert store.nvl_list == ([] if reset_after_done else [
        (None, "Direct completion row."),
        ("ARIA>", "Completed inside the wrapper."),
    ])
    assert counter == [0 if reset_after_done else 1]
    assert entries == ([] if reset_after_done else [
        ("", "Direct completion row."),
        ("ARIA>", "Completed inside the wrapper."),
    ])
    assert pending_done == []
    assert sys_state._vnf_nvl_active_legacy_adds == []
    assert sys_state._vnf_nvl_add_merge_suppressed == [0]
