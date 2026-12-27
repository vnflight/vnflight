"""Tests for vnflight.format — wait, caption, overlay, and event formatting."""

import pytest
from vnflight.format import (
    _build_pending,
    _pending_from_choice_interactions,
    _get_latest_interactions,
    _get_latest_screen_buttons,
    build_wait_data,
    build_state_data,
    format_event,
    format_categorized_buttons,
    format_interactions,
    format_pending_text,
    format_state_text,
    format_wait_text,
)


@pytest.mark.parametrize("main_menu", [True, False])
def test_main_menu_page_text_is_visible_without_gameplay_hud_replay(main_menu):
    raw = {"status": "running", "context": {"context": "main_menu" if main_menu else "game"},
           "screen": {"main_menu": main_menu, "screens": ["menu"] if main_menu else ["hud"],
                      "texts": ["Music", "Composer"], "buttons": [{"label": "About", "actions": ["ShowMenu"]}]}}
    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)
    assert ("Composer" in rendered.get("text", "")) is main_menu


def test_caption_keeps_the_shims_display_text():
    """The shim owns markup conversion; the formatter receives display text."""
    from vnflight.format import format_pending_text

    text = format_pending_text({
        "type": "choice",
        "choices": [
            {"label": "The tribe of Old Págos survived {brace.",
             "index": None, "caption": True, "disabled": False},
            {"label": "(continue)", "index": 1, "caption": False,
             "disabled": False},
        ],
    })

    # The raw '{{' has already become a literal brace at shim intake.
    assert "  | The tribe of Old Págos survived {brace." in text
    assert "{color" not in text and "{/b}" not in text
    assert "  1: (continue)" in text


def test_wait_omits_a_caption_that_repeats_the_narration():
    """The same paragraph arrived as narration AND as the menu's caption;
    the agent read every epilogue paragraph twice."""
    from vnflight.format import format_wait_text

    paragraph = ("The tribe of Old Págos lost many lives to the plague, but "
                 "the supplies brought to them by their friends from Gale "
                 "Rocks helped them overcome the harsh winter.")

    def pending():
        return {
            "type": "choice_request",
            "id": "epilogue",
            "choices": ["(continue)"],
            "full_items": [
                {"label": paragraph, "is_caption": True, "is_disabled": False},
                {"label": "(continue)", "is_caption": False,
                 "is_disabled": False},
            ],
        }

    data = build_wait_data(
        [{"type": "narration", "text": paragraph}], pending=pending())
    out = format_wait_text(data)

    assert paragraph in out["text"]
    assert "  | The tribe" not in out["pending"]
    assert "  1: (continue)" in out["pending"]

    # A caption that is NOT in the story stays: it is the only place the
    # prompt appears.
    other = build_wait_data(
        [{"type": "narration", "text": "Something else entirely."}],
        pending=pending())
    rendered = format_wait_text(other)["pending"]
    assert "  | The tribe of Old Págos lost many lives" in rendered
    assert "{color" not in rendered


def test_caption_with_escaped_brace_is_not_an_echo_of_the_narration():
    """The echo key was taken from the stripped caption, so
    "{{b}Hello" -> "{b}Hello" was stripped AGAIN to "Hello" and the caption
    vanished after narration "Hello"."""
    from vnflight.format import format_wait_text

    pending = {
        "type": "choice_request",
        "id": "m",
        "choices": ["Go"],
        "full_items": [
            {"label": "{b}Hello", "is_caption": True, "is_disabled": False},
            {"label": "Go", "is_caption": False, "is_disabled": False},
        ],
    }
    data = build_wait_data([{"type": "narration", "text": "Hello"}],
                           pending=pending)
    rendered = format_wait_text(data)["pending"]
    assert "  | {b}Hello" in rendered

    # Real tags were removed by the shim; the genuine display echo is dropped.
    pending["full_items"][0]["label"] = "Hello"
    data = build_wait_data([{"type": "narration", "text": "Hello"}],
                           pending=pending)
    assert "  | " not in format_wait_text(data)["pending"]


def test_game_state_choice_fallback_preserves_menu_caption():
    pending = _pending_from_choice_interactions([
        {
            "id": "The board keeps cycling.",
            "display_label": "The board keeps cycling.",
            "type": "choice",
            "source": "choice",
            "disabled": True,
            "caption": True,
            "index": None,
        },
        {
            "id": "wait",
            "display_label": "Wait.",
            "type": "choice",
            "source": "choice",
            "disabled": False,
            "caption": False,
            "index": 1,
        },
    ])

    built = _build_pending(pending)

    assert built["choices"][0] == {
        "label": "The board keeps cycling.",
        "disabled": False,
        "index": None,
        "caption": True,
    }
    assert built["choices"][1]["index"] == 1


class FakeScreenSession:
    def __init__(self, screen=None, transcript=None):
        self.screen = screen
        self.transcript = transcript or []

    def _get(self, path, timeout=2.0):
        if path == "/screen":
            return 200, {"screen": self.screen}
        return 404, {}

    def get_transcript(self, last_n=30):
        return self.transcript[-last_n:]


def test_wait_format_preserves_player_visible_percent_literals():
    data = build_wait_data([
        {"type": "narration", "text": "Signal clarity 99.2%%."},
    ])
    data["_screen_texts"] = ["ARIA: 100%%"]

    rendered = format_wait_text(data)

    assert "99.2%%." in rendered["text"]
    assert rendered["screen_text"] == "ARIA: 100%%"


def test_player_origin_uses_user_role_name():
    event = {
        "type": "dialogue",
        "character": "Dr. Chen",
        "text": "You clicked through.",
        "user_initiated": True,
    }

    rendered = format_wait_text(build_wait_data([event]))

    assert rendered["text"] == "[user] [Dr. Chen] You clicked through."
    assert "[human]" not in rendered["text"]


def test_wait_text_keeps_pending_binding_metadata_for_numeric_followup():
    pending = {
        "type": "choice_request",
        "id": "successor-menu",
        "choices": ["Continue", "Wait"],
    }
    snapshot = {"request_id": "successor-menu", "choices": ["Continue", "Wait"]}
    data = build_wait_data([], pending=pending)
    data["_presentation"] = {"snapshot": snapshot, "decision": {"request_id": "successor-menu"}}

    rendered = format_wait_text(data)

    assert rendered["_pending_raw"] == pending
    assert rendered["_presentation"] == data["_presentation"]


def test_state_text_keeps_pending_binding_metadata_for_numeric_followup():
    pending = {
        "type": "choice_request",
        "id": "successor-menu",
        "choices": ["Continue", "Wait"],
    }
    snapshot = {"request_id": "successor-menu", "choices": ["Continue", "Wait"]}
    data = build_state_data({"pending_request": pending})
    data["_presentation"] = {"snapshot": snapshot, "decision": {"request_id": "successor-menu"}}

    for verbose in (False, True):
        rendered = format_state_text(data, verbose=verbose)
        assert rendered["_pending_raw"] == pending
        assert rendered["_presentation"] == data["_presentation"]


def test_wait_data_preserves_overlay_occurrence_ids_on_story_rows():
    data = build_wait_data([{
        "type": "screen_text",
        "texts": ["SAME ROW", "SAME ROW"],
        "overlay_delivery_ids": [41, 42],
        "passive_overlay_snapshot": True,
    }])

    assert [item["overlay_delivery_id"] for item in data["story"]] == [41, 42]


def test_wait_text_preserves_equal_overlay_rows_with_distinct_ids():
    data = build_wait_data([{
        "type": "screen_text",
        "texts": ["SAME ROW", "SAME ROW"],
        "overlay_delivery_ids": [41, 42],
        "passive_overlay_snapshot": True,
    }])

    rendered = format_wait_text(data)

    assert rendered["text"].splitlines() == ["SAME ROW", "SAME ROW"]
    assert [
        section["delivery_ids"]
        for section in rendered["_story_render_sections"]
    ] == [[41], [42]]


def test_wait_text_keeps_equal_overlay_and_narration_in_either_order():
    overlay = {
        "type": "screen_text",
        "texts": ["SAME"],
        "overlay_delivery_ids": [41],
        "passive_overlay_snapshot": True,
    }
    narration = {"type": "narration", "text": "SAME"}

    for events in ([overlay, narration], [narration, overlay]):
        rendered = format_wait_text(build_wait_data(events))
        assert rendered["text"].splitlines() == ["SAME", "SAME"]


def test_wait_text_preserves_equal_source_occurrences_in_order():
    events = [
        {"type": "narration", "text": "SAME", "_source_seq": 11},
        {"type": "narration", "text": "SAME", "_source_seq": 12},
    ]

    rendered = format_wait_text(build_wait_data(events))

    assert rendered["text"].splitlines() == ["SAME", "SAME"]
    assert rendered["_story_render_sections"] == [
        {
            "channel": "text",
            "_story_progress": True,
            "text": "SAME",
            "occurrence_ids": ["source:11"],
        },
        {
            "channel": "text",
            "_story_progress": True,
            "text": "SAME",
            "occurrence_ids": ["source:12"],
        },
    ]


def test_wait_text_keeps_bridge_sequence_in_private_render_plan():
    rendered = format_wait_text(build_wait_data([{
        "type": "narration",
        "text": "Sequenced story.",
        "_source_seq": 11,
        "_seq": 47,
    }]))

    assert rendered["_story_render_sections"] == [{
        "channel": "text",
        "_story_progress": True,
        "text": "Sequenced story.",
        "occurrence_ids": ["source:11"],
        "_bridge_seq": 47,
    }]


def test_only_game_narration_counts_as_progress_in_the_private_render_plan():
    events = [dict(type='narration', text=source, source=source, _source_id='shim', _source_seq=i)
              for i, source in enumerate(('adapter', 'vnflight', 'text_overlay'), start=1)]
    plan = format_wait_text(build_wait_data(events))['_story_render_sections']
    assert [row['text'] for row in plan] == ['adapter', 'vnflight', 'text_overlay']
    assert [bool(row.get('_story_progress')) for row in plan] == [False, False, True]


def test_wait_text_deduplicates_replayed_source_occurrence():
    event = {"type": "narration", "text": "ONCE", "_source_seq": 11}

    rendered = format_wait_text(build_wait_data([event, dict(event)]))

    assert rendered["text"] == "ONCE"
    assert len(rendered["_story_render_sections"]) == 1


def test_wait_text_distinguishes_source_processes_with_reused_sequence():
    events = [
        {
            "type": "narration", "text": "BEFORE",
            "_source_id": "old", "_source_seq": 1,
        },
        {
            "type": "narration", "text": "AFTER",
            "_source_id": "new", "_source_seq": 1,
        },
    ]

    rendered = format_wait_text(build_wait_data(events))

    assert rendered["text"].splitlines() == ["BEFORE", "AFTER"]
    assert [
        section["occurrence_ids"][0]
        for section in rendered["_story_render_sections"]
    ] == ["source:old:1", "source:new:1"]


def test_wait_json_does_not_expose_source_occurrence_metadata():
    data = build_wait_data([{
        "type": "narration", "text": "PUBLIC", "_source_seq": 11,
    }])

    rendered = format_wait_text(data, fmt="json")

    assert rendered["story"] == [{"type": "narration", "text": "PUBLIC"}]


def test_wait_text_keeps_stats_in_status_without_raw_event_prefix():
    data = build_wait_data([
        {
            "type": "stats_update",
            "changed": {"pc_food": 2, "appearance": 3},
            "previous": {"pc_food": 0, "appearance": 2},
        },
    ])

    rendered = format_wait_text(data)

    assert data["status"]["stats"]
    assert "pc_food" in rendered["status"]
    assert "appearance" in rendered["status"]
    assert "[stats]" not in "\n".join(str(v) for v in rendered.values())


def test_wait_text_coalesces_repeated_stats_to_final_value_and_net_delta():
    data = build_wait_data([
        {
            "type": "stats_update",
            "changed": {"aria_integrity": 100},
            "previous": {"aria_integrity": 65},
        },
        {
            "type": "stats_update",
            "changed": {"aria_integrity": 90},
            "previous": {"aria_integrity": 100},
        },
    ])

    rendered = format_wait_text(data)

    assert rendered["status"] == (
        "(stats updated: aria_integrity: 90 (+25))"
    )
    assert len(data["status"]["stats"]) == 1


def test_wait_text_renders_stat_removal_without_previous_snapshot():
    data = build_wait_data([{
        "type": "stats_update",
        "stats": {},
        "changed": {
            "aux_power_minutes": None,
            "marcus_location": None,
        },
        "removed": ["aux_power_minutes", "marcus_location"],
    }])

    rendered = format_wait_text(data)

    # Absences are not events: removed stats leave the text (JSON keeps them).
    assert not rendered.get("status")


def test_wait_text_suppresses_progress_surface_teardown_diagnostics():
    data = build_wait_data([
        {
            "type": "stats_update",
            "stats": {
                "_suppress_brief": True,
                "aria_integrity": 72,
            },
            "changed": {
                "signal_strength": None,
                "marcus_location": None,
            },
            "removed": ["signal_strength", "marcus_location"],
        },
    ])

    assert "status" not in data
    assert "status" not in format_wait_text(data)

    semantic = build_wait_data([{
        "type": "stats_update",
        "stats": {
            "_suppress_brief": True,
            "evidence_count": 17,
        },
        "changed": {"evidence_count": 17},
        "removed": [],
    }])
    assert format_wait_text(semantic)["status"] == (
        "(stats updated: evidence_count: 17)")


def test_wait_text_distinguishes_null_stat_from_removed_stat():
    data = build_wait_data([{
        "type": "stats_update",
        "stats": {"optional_reading": None},
        "changed": {"optional_reading": None},
        "removed": [],
    }])

    assert format_wait_text(data)["status"] == (
        "(stats updated: optional_reading: None)"
    )


def test_wait_text_preserves_legacy_previous_only_removal_shape():
    data = build_wait_data([{
        "type": "stats_update",
        "changed": {"aux_power_minutes": None},
        "previous": {"aux_power_minutes": 5},
    }])

    assert not format_wait_text(data).get("status")


def test_wait_text_readded_stat_supersedes_removal_in_same_wait():
    data = build_wait_data([
        {
            "type": "stats_update",
            "stats": {},
            "changed": {"aux_power_minutes": None},
            "removed": ["aux_power_minutes"],
        },
        {
            "type": "stats_update",
            "stats": {"aux_power_minutes": 5},
            "changed": {"aux_power_minutes": 5},
            "removed": [],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "(stats updated: aux_power_minutes: 5)"
    )


def test_wait_text_skips_post_terminal_store_reset_updates():
    # The bridge tags stats/inventory scrapes taken after the run ended at the
    # main menu: Ren'Py reset its store, so every stat "changed" back to its
    # default.  Rendering those deltas reads as an unearned end-of-run reset.
    data = build_wait_data([
        {
            "type": "stats_update",
            "changed": {"evidence": 0},
            "previous": {"evidence": 14},
            "post_terminal": True,
        },
        {"type": "inventory_update", "items": [], "post_terminal": True},
    ])

    assert "status" not in data

    live = build_wait_data([
        {
            "type": "stats_update",
            "changed": {"evidence": 0},
            "previous": {"evidence": 14},
        },
    ])
    assert live["status"]["stats"]


def test_format_event_hides_stats_update_unless_verbose():
    event = {
        "type": "stats_update",
        "stats": {"pc_food": 2},
        "changed": {"pc_food": 2},
        "previous": {"pc_food": 0},
    }

    assert format_event(event, colour=False, verbose=False) is None
    assert "[stats]" in format_event(event, colour=False, verbose=True)


def test_wait_text_reads_live_shim_inventory_update_shape():
    data = build_wait_data([{
        "type": "inventory_update",
        "inventory": [
            {"name": "prediction verified", "type": "evidence"},
            "sealed drive",
        ],
    }])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] prediction verified, sealed drive"
    )


def test_wait_text_prefers_incremental_inventory_changes_to_full_snapshot():
    data = build_wait_data([{
        "type": "inventory_update",
        "inventory": [
            {"name": "old evidence"},
            {"name": "new evidence"},
        ],
        "changed": [{"name": "new evidence"}],
        "removed": [{"name": "spent drive"}],
    }])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] new evidence (+1), spent drive (removed, -1)"
    )


def test_wait_text_renders_same_name_quantity_change_as_one_update():
    data = build_wait_data([{
        "type": "inventory_update",
        "inventory": [{"name": "coolant", "quantity": 2}],
        "changed": [{"name": "coolant", "quantity": 2}],
        "removed": [{"name": "coolant", "quantity": 1}],
    }])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] coolant x2 (+1)"
    )


def test_wait_text_omits_inventory_status_for_reordered_snapshot():
    data = build_wait_data([{
        "type": "inventory_update",
        "inventory": [{"name": "second"}, {"name": "first"}],
        "changed": [],
        "removed": [],
    }])

    assert "status" not in data


def test_wait_text_keeps_multiple_inventory_deltas_in_one_batch():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [{"name": "first"}],
            "changed": [{"name": "first"}],
            "removed": [],
        },
        {
            "type": "inventory_update",
            "inventory": [{"name": "first"}, {"name": "second"}],
            "changed": [{"name": "second"}],
            "removed": [],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] first (+1), second (+1)"
    )


def test_wait_text_nets_item_replaced_within_one_batch():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [{"name": "prediction pending"}],
            "changed": [{"name": "prediction pending"}],
            "removed": [],
        },
        {
            "type": "inventory_update",
            "inventory": [{"name": "prediction verified"}],
            "changed": [{"name": "prediction verified"}],
            "removed": [{"name": "prediction pending"}],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] prediction verified (+1)"
    )


def test_wait_text_keeps_unmatched_inventory_removal():
    data = build_wait_data([{
        "type": "inventory_update",
        "inventory": [],
        "changed": [],
        "removed": [{"name": "spent drive"}],
    }])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] spent drive (removed, -1)"
    )


def test_wait_text_remove_then_readd_renders_present_item_once():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [],
            "changed": [],
            "removed": [{"name": "drive"}],
        },
        {
            "type": "inventory_update",
            "inventory": [{"name": "drive"}],
            "changed": [{"name": "drive"}],
            "removed": [],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] drive (updated)"
    )


def test_wait_text_legacy_snapshot_then_removal_keeps_removal_visible():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [{"name": "existing"}],
        },
        {
            "type": "inventory_update",
            "inventory": [],
            "changed": [],
            "removed": [{"name": "existing"}],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] existing (removed, -1)"
    )


def test_wait_text_uses_latest_legacy_inventory_snapshot_in_one_batch():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [{"name": "stale"}],
        },
        {
            "type": "inventory_update",
            "inventory": [{"name": "current"}],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] current"
    )


def test_wait_text_empty_legacy_snapshot_clears_earlier_snapshot():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [{"name": "last item"}],
        },
        {
            "type": "inventory_update",
            "inventory": [],
        },
    ])

    assert "status" not in data


def test_wait_text_composes_legacy_snapshot_then_incremental_delta():
    data = build_wait_data([
        {
            "type": "inventory_update",
            "inventory": [{"name": "existing"}],
        },
        {
            "type": "inventory_update",
            "inventory": [{"name": "existing"}, {"name": "added"}],
            "changed": [{"name": "added"}],
            "removed": [],
        },
    ])

    assert format_wait_text(data)["status"] == (
        "[inventory updated] existing, added (+1)"
    )


def test_state_drops_stale_main_menu_pending():
    raw = {
        "status": "running",
        "context": {"context": "main_menu"},
        "pending_request": {
            "type": "choice_request",
            "id": "old-ending-continue",
            "choices": ["(continue)"],
        },
        "game_state": {
            "stats": {"_summary": "Day 0/40 | dusk"},
            "inventory": ["sealed evidence drive"],
            "screen_buttons": [
                {
                    "label": "Continue",
                    "screen": "menu",
                    "actions": ["LoadMostRecent"],
                },
                {
                    "label": "New Game",
                    "screen": "menu",
                    "actions": ["Start"],
                },
            ],
            "interactions": [
                {
                    "id": "menu:Continue",
                    "display_label": "Continue",
                    "screen": "menu",
                    "action_names": ["LoadMostRecent"],
                },
                {
                    "id": "menu:New Game",
                    "display_label": "New Game",
                    "screen": "menu",
                    "action_names": ["Start"],
                },
            ],
        },
        "screen": {
            "screens": ["menu"],
            "buttons": [
                {
                    "label": "Continue",
                    "screen": "menu",
                    "actions": ["LoadMostRecent"],
                },
                {
                    "label": "New Game",
                    "screen": "menu",
                    "actions": ["Start"],
                },
            ],
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)

    assert "pending" not in data
    assert "pending" not in rendered
    assert "Continue" in rendered["buttons"]
    assert "New Game" in rendered["buttons"]
    assert "stats" not in data
    assert "inventory" not in data
    assert "_stats_summary" not in data
    assert "_footer" not in rendered


def test_state_hides_run_data_before_gameplay_on_auxiliary_menu():
    raw = {
        "status": "running",
        "context": {"context": "game_menu"},
        "gameplay_seen": False,
        "game_state": {
            "stats": {"_summary": "Location: Lab", "location": "Lab"},
            "inventory": ["sealed evidence drive"],
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)

    assert "stats" not in data
    assert "inventory" not in data
    assert "_stats_summary" not in data
    assert "_footer" not in rendered


def test_state_keeps_run_data_on_auxiliary_menu_after_gameplay():
    raw = {
        "status": "running",
        "context": {"context": "game_menu"},
        "gameplay_seen": True,
        "game_state": {
            "stats": {"_summary": "Location: Lab", "location": "Lab"},
            "inventory": ["sealed evidence drive"],
        },
    }

    data = build_state_data(raw)

    assert data["stats"] == {"location": "Lab"}
    assert data["inventory"] == ["sealed evidence drive"]


def test_state_footer_omits_null_stats():
    raw = {
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {
            "stats": {
                "_summary": "Location: Lab",
                "location": "Lab",
                "marcus_location": None,
            },
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)

    assert data["stats"] == {"location": "Lab"}
    assert "None" not in rendered["_footer"]


def test_brief_state_can_suppress_raw_stats_without_hiding_inspection_data():
    raw = {
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {
            "stats": {
                "_suppress_brief": True,
                "marcus_location": "lab",
                "aux_power_minutes": 40,
            },
            "inventory": ["sealed evidence drive"],
        },
    }

    data = build_state_data(raw)

    assert data["stats"] == {
        "marcus_location": "lab",
        "aux_power_minutes": 40,
    }
    assert data["inventory"] == ["sealed evidence drive"]
    assert format_state_text(data, verbose=False) == {"controls": []}
    # The stats stay in the data for info(); no state render lists them.
    assert "marcus_location" not in str(format_state_text(data, verbose=True))


def test_state_uses_fresh_main_menu_screen_over_stale_game_state():
    raw = {
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": False,
        "config": {
            "auto_advance": True,
            "auto_advance_delay": 0.3,
            "infer_endings": None,
        },
        "game_state": {
            "stats": {"_summary": "Evidence: 0", "evidence_count": 0},
            "screen_buttons": [],
        },
        "screen": {
            "main_menu": True,
            "screens": ["menu"],
            "buttons": [
                {"label": "Start", "screen": "menu", "actions": ["Start"]},
                {"label": "Load", "screen": "menu", "actions": ["ShowMenu"]},
                {"label": "Quit", "screen": "menu", "actions": ["Quit"]},
            ],
        },
    }

    data = build_state_data(raw)
    verbose = format_state_text(data, verbose=True)
    brief = format_state_text(data, verbose=False)

    assert data["_effective_status"] == "screen_actions"
    assert "stats" not in data
    assert "Start" in verbose["buttons"]
    assert "Load" in verbose["buttons"]
    assert "playing" not in str(verbose)
    assert "Config:" not in verbose.get("_footer", "")
    assert "Start" in brief["buttons"]
    assert "brief" not in brief


def test_verbose_state_omits_config_footer_at_defaults():
    """Default bridge config is boilerplate; it must not print a line."""
    data = build_state_data({
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": True,
        "config": {
            "auto_advance": True,
            "auto_advance_delay": 0.3,
            "infer_endings": None,
        },
        "game_state": {"stats": {"_summary": "Evidence: 0"}},
    })

    verbose = format_state_text(data, verbose=True)

    assert "Config:" not in verbose.get("_footer", "")


def test_no_state_render_lists_the_bridge_config():
    """A changed bridge setting is read with set_format()/set_profile, not
    from a Config: line in replies."""
    data = build_state_data({
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": True,
        "config": {
            "auto_advance": False,
            "auto_advance_delay": 1.5,
            "game_specific_knob": "on",
        },
        "game_state": {"stats": {"_summary": "Evidence: 0"}},
    })

    for verbose in (False, True):
        rendered = format_state_text(data, verbose=verbose)
        assert "Config:" not in str(rendered) and "game_specific_knob" not in str(rendered)
    assert "config" not in format_state_text(data, fmt="json")
    assert format_state_text(data, verbose=True)["_footer"] == "  Evidence: 0"


def test_config_footer_suppressed_with_details():
    data = build_state_data({
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": True,
        "config": {"auto_advance": False},
        "game_state": {"stats": {"_summary": "Evidence: 0"}},
    })

    rendered = format_state_text(data, verbose=True, include_details=False)

    assert "Config:" not in rendered.get("_footer", "")


def test_brief_state_fallback_uses_effective_status():
    rendered = format_state_text(
        {"status": "running", "_effective_status": "menu"},
        verbose=False,
    )

    assert rendered["brief"] == "status: menu"


def test_pre_game_state_reports_starting_until_first_screen_arrives():
    raw = {
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": False,
        "config": {
            "auto_advance": True,
            "auto_advance_delay": 0.3,
            "infer_endings": None,
        },
        "game_state": {"screen_buttons": []},
        "transcript": [
            {"type": "context", "context": "in_game", "_seq": 1},
        ],
    }

    data = build_state_data(raw)
    verbose = format_state_text(data, verbose=True)
    brief = format_state_text(data, verbose=False)

    assert data["_effective_status"] == "starting"
    assert verbose["status"] == "starting"
    assert brief["brief"] == "status: starting"


@pytest.mark.parametrize("event, line", [
    ({"type": "process_exiting", "reason": "quit"}, "[Game closing (quit).]"),
    ({"type": "process_gone", "reason": "process_exit_unreported"},
     "[Game process gone (process_exit_unreported).]"),
    ({"type": "left_to_title"}, "[Returned to the title.]"),
    ({"type": "left_to_title", "caused_by": "agent"}, "[Returned to the title (your Main Menu action).]"),
    ({"type": "ending", "basis": "adapter", "label": "Good ending"}, "[Ending reached: Good ending.]"),
    ({"type": "reservation_ended", "process": "unconfirmed"}, "[Reservation ended; game exit unconfirmed.]"),
])
def test_lifecycle_and_ending_rows_render_one_line_each(event, line):
    assert format_event(event, colour=False) == line


def test_gameplay_confirmed_has_no_line_for_agents():
    assert format_event({"type": "gameplay_confirmed"}, verbose=False, colour=False) is None


def test_rollback_boundary_is_visible_without_verbose_output():
    event = {"type": "game_resumed", "reason": "rollback"}
    expected = '[Game rolled back: the following scene resumes an earlier point in the story.]'
    assert format_event(event, verbose=False, colour=False) == expected
    assert format_event(event, verbose=True, colour=False) == expected


def test_input_request_preserves_prompt_text_from_shim_or_mod():
    event = {"type": "input_request", "prompt": "Which place are you asking about?"}

    assert format_event(event, colour=False) == (
        "--- INPUT REQUIRED: Which place are you asking about? ---"
    )


def test_pending_numbered_choice_count_excludes_disabled_either_naming():
    # The count must exclude disabled/caption under BOTH key families so a
    # synthesized raw pending (is_disabled) can't be miscounted as enabled.
    from vnflight.format import pending_numbered_choice_count
    # Structured shape.
    assert pending_numbered_choice_count({
        "choices": [
            {"label": "A", "index": 1},
            {"label": "B (locked)", "index": None, "disabled": True},
            {"label": "prompt", "index": None, "caption": True},
            {"label": "C", "index": 2},
        ],
    }) == 2
    # Raw/synthesized shape with is_disabled / is_caption keys.
    assert pending_numbered_choice_count({
        "choices": [
            {"label": "A", "is_disabled": False},
            {"label": "B", "is_disabled": True},
            {"label": "prompt", "is_caption": True},
            {"label": "C"},
        ],
    }) == 2


def test_suppressed_pending_choice_is_not_rendered_or_numbered():
    from vnflight.format import pending_numbered_choice_count

    raw = {
        "type": "choice_request",
        "choices": [
            {
                "label": "(quintus1 preset)",
                "_suppress_pending_choice": True,
            },
        ],
        "full_items": [
            {
                "label": "(quintus1 preset)",
                "_suppress_pending_choice": True,
            },
        ],
        "interactions": [
            {
                "type": "button",
                "label": "Ask about the town.",
                "display_label": "Ask about the town.",
                "category": "topics",
            },
        ],
    }

    pending = _build_pending(raw)
    rendered = format_pending_text(pending)

    assert pending["choices"] == []
    assert pending_numbered_choice_count(pending) == 0
    assert "(quintus1 preset)" not in rendered
    assert "1: Ask about the town." in rendered


def test_build_pending_choice_id_aligns_past_disabled_row():
    # A disabled row before an enabled choice must not shift augmenter ids
    # onto the wrong option (synthesized pending: choices == full_items).
    from vnflight.format import _build_pending
    raw = {
        "type": "choice_request",
        "choices": [
            {"label": "Pay the toll", "is_disabled": True, "id": "toll"},
            {"label": "Sneak past", "id": "sneak"},
        ],
        "full_items": [
            {"label": "Pay the toll", "is_disabled": True},
            {"label": "Sneak past", "is_disabled": False},
        ],
    }
    pending = _build_pending(raw)
    enabled = [c for c in pending["choices"] if c.get("index") is not None]
    assert len(enabled) == 1
    # The id must follow the enabled choice "Sneak past", not the disabled row.
    assert enabled[0]["label"] == "Sneak past"
    assert enabled[0].get("id") == "sneak"


def test_caption_only_pending_is_not_actionable():
    # A caption carries disabled=False but is prompt text, not a choice.
    # The actionability predicates must treat it as non-actionable,
    # consistent with format_pending_text's has_enabled.
    from vnflight.format import _has_actionable_wait_pending
    caption_only = {
        "type": "choice",
        "choices": [
            {"label": "What do you do?", "index": None, "caption": True},
            {"label": "Locked (need key)", "index": None, "disabled": True},
        ],
    }
    assert _has_actionable_wait_pending(caption_only) is False
    with_enabled = {
        "type": "choice",
        "choices": [
            {"label": "What do you do?", "index": None, "caption": True},
            {"label": "Fight", "index": 1},
        ],
    }
    assert _has_actionable_wait_pending(with_enabled) is True


def test_button_matching_disabled_choice_label_is_kept():
    # The choice/button dedup must only shadow buttons that match a
    # *numbered* (enabled) choice — a button sharing a disabled choice's
    # label is still a real action and must survive.
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "choices": ["Go north"],
            "full_items": [
                {"label": "Go north", "is_disabled": False},
                {"label": "Force the door", "is_disabled": True},
            ],
        },
        "game_state": {
            "type": "game_state",
            "choices": ["Go north"],
            "screen_buttons": [
                {"label": "Force the door", "screen": "nvl",
                 "actions": ["Jump"], "_category": "topics"},
            ],
        },
        "screen": {"button_categories": {"topics": {"header": "TOPICS"}}},
    }
    data = build_state_data(raw)
    btn_labels = [b.get("label") for b in data.get("buttons", [])]
    assert "Force the door" in btn_labels  # not dropped by the dedup


def test_build_wait_data_preserves_pending_input_prompt():
    data = build_wait_data([], {
        "type": "input_request",
        "prompt": "Which place are you asking about?",
    })

    assert data["pending"]["prompt"] == "Which place are you asking about?"


def test_wait_text_drops_screen_text_duplicate_of_input_prompt():
    prompt = "Which place are you asking about?"
    data = build_wait_data([
        {"type": "screen_text", "texts": [prompt]},
    ], {
        "type": "input_request",
        "prompt": prompt,
    })
    rendered = format_wait_text(data)

    assert "text" not in rendered
    assert "screen_text" not in rendered
    assert rendered["pending"].count(prompt) == 1


def test_wait_json_drops_only_the_screen_echo_from_story():
    prompt = "Where now?"
    data = build_wait_data([
        {"type": "screen_text", "texts": [prompt]},
        {"type": "narration", "text": prompt},
    ], {"type": "input_request", "prompt": prompt})
    rendered = format_wait_text(data, fmt="json")
    assert rendered["pending"]["prompt"] == prompt
    assert [row["text"] for row in rendered["story"]] == [prompt]
    assert rendered["story"][0].get("source") != "screen_text"


def test_state_text_drops_screen_text_duplicate_of_input_prompt():
    prompt = "Which place are you asking about?"
    rendered = format_state_text({
        "pending": {
            "type": "input",
            "prompt": prompt,
        },
        "_screen_texts": [prompt],
    })

    assert "text" not in rendered
    assert rendered["pending"].count(prompt) == 1


def test_build_wait_data_keeps_spoken_question_before_choice():
    pending = {
        "type": "choice_request",
        "id": "menu",
        "choices": ["Go inside"],
    }
    data = build_wait_data([
        {"type": "dialogue", "character": "Alex", "text": "What do you do?"},
        pending,
    ], pending=pending)

    assert data["story"] == [{"type": "dialogue", "character": "Alex",
                              "text": "What do you do?"}]
    assert data["pending"]["choices"][0]["label"] == "Go inside"


def test_build_wait_data_keeps_both_dialogue_and_prompt_like_story():
    pending = {
        "type": "choice_request",
        "id": "drink",
        "choices": ["Surprise me"],
    }
    data = build_wait_data([
        {
            "type": "dialogue",
            "character": "Rosemary",
            "text": "Charming? I suppose so.",
        },
        {
            "type": "dialogue",
            "character": "Rosemary",
            "text": "Rosemary waits for your order.",
        },
        pending,
    ], pending=pending)

    assert data["story"] == [{
        "type": "dialogue",
        "character": "Rosemary",
        "text": "Charming? I suppose so.",
    }, {
        "type": "dialogue",
        "character": "Rosemary",
        "text": "Rosemary waits for your order.",
    }]
    assert data["pending"]["choices"][0]["label"] == "Surprise me"


def test_build_wait_data_keeps_dialogue_containing_menu_prompt():
    pending = {
        "type": "choice_request",
        "id": "marcus",
        "choices": ["Here. All of it."],
    }
    data = build_wait_data([
        {
            "type": "dialogue",
            "character": "Dr. Chen",
            "text": "Marcus is waiting. What do I do?",
        },
        pending,
    ], pending=pending)

    assert data["story"][0]["text"] == "Marcus is waiting. What do I do?"
    assert data["pending"]["choices"][0]["label"] == "Here. All of it."


def test_event_format_preserves_screen_content_percent_literals():
    rendered = format_event({
        "type": "screen_content",
        "texts": ["Signal: 80%%"],
        "screens": ["observatory_hud"],
    }, colour=False)

    assert "Signal: 80%%" in rendered


def test_format_event_labels_disabled_only_choices_as_blocked():
    rendered = format_event({
        "type": "choice_request",
        "choices": [],
        "full_items": [
            {"label": "We ride forward. (disabled)", "is_disabled": True},
        ],
    }, colour=False)

    # No header for a menu with nothing selectable (owner decision).
    assert "NO AVAILABLE CHOICES" not in rendered and "CHOICE REQUIRED" not in rendered
    assert "Use act(number)" not in rendered
    assert "No enabled choices" in rendered
    assert "- We ride forward." in rendered


def test_format_event_empty_interactions_suppress_stale_promoted_buttons():
    rendered = format_event({
        "type": "choice_request",
        "choices": ["Live choice."],
        "interactions": [],
        "promoted_buttons": [
            {"label": "[spell]", "annotation": "stale class toggle"},
        ],
    }, colour=False)

    assert 'act "[spell]"' not in rendered
    assert "Live choice." in rendered


def test_format_pending_text_labels_disabled_only_choices_as_blocked():
    rendered = format_pending_text({
        "type": "choice",
        "id": "blocked",
        "choices": [
            {"label": "We ride forward.", "disabled": True, "index": None},
        ],
    })

    # No header for a menu with nothing selectable (owner decision).
    assert "NO AVAILABLE CHOICES" not in rendered and "CHOICE REQUIRED" not in rendered
    assert "Use act(number)" not in rendered
    assert "No enabled choices" in rendered


def test_build_wait_data_keeps_an_enabled_disabled_suffix_choice_selectable():
    # Label wording is game text. A row is disabled only when the
    # shim or an adapter (Roadwarden's hint augmenter) says so.
    data = build_wait_data([], {
        "type": "choice_request",
        "id": "suffix",
        "choices": [
            "[knowledge] Pick the mushroom at noon. (disabled)",
        ],
        "full_items": [
            {
                "label": "[knowledge] Pick the mushroom at noon. (disabled)",
                "is_disabled": False,
            },
        ],
    })

    choice = data["pending"]["choices"][0]
    assert choice["disabled"] is False
    assert choice["index"] == 1
    pending = format_wait_text(data)["pending"]
    assert "Pick the mushroom at noon." in pending


def test_latest_screen_buttons_prefers_live_screen_over_stale_transcript():
    live = {
        "type": "screen_content",
        "buttons": [{"label": "Drink the potion", "screen": "menu"}],
    }
    stale = {
        "type": "screen_content",
        "buttons": [{"label": "Inventory", "screen": "quick_menu"}],
    }

    result = _get_latest_screen_buttons(FakeScreenSession(live, [stale]))

    assert result["buttons"][0]["label"] == "Drink the potion"


@pytest.mark.parametrize("live_available", [False, True])
@pytest.mark.parametrize("screens", [[], ["nvl", "hud"]])
def test_latest_screen_without_buttons_retires_old_modal(live_available, screens):
    old = {"type": "screen_content", "screens": ["audit"],
           "modal_screens": ["audit"], "buttons": [{"label": "Read file"}]}
    current = {"type": "screen_content", "screens": screens, "texts": []}
    session = FakeScreenSession(current if live_available else None, [old, current])
    assert _get_latest_screen_buttons(session) == current


def test_latest_screen_ignores_lightweight_say_progress():
    modal = {"type": "screen_content", "screens": ["audit"],
             "buttons": [{"label": "Read file"}]}
    partial = {"type": "screen_content", "_lightweight": True,
               "texts": ["Still typing"], "screens": ["say"]}
    assert _get_latest_screen_buttons(FakeScreenSession(None, [modal, partial])) == modal


@pytest.mark.parametrize("live_available", [False, True])
def test_latest_interactions_do_not_revive_closed_modal(live_available):
    old = {"type": "screen_content", "screens": ["audit"],
           "interactions": [{"kind": "choice", "label": "Old audit choice", "index": 0}]}
    current = {"type": "screen_content", "screens": ["nvl", "hud"], "texts": []}
    pending = {"interactions": [{"kind": "choice", "label": "Leave lab", "index": 0}]}
    session = FakeScreenSession(current if live_available else None, [old, current])
    assert _get_latest_interactions(session, pending=pending) == pending["interactions"]
    assert _get_latest_interactions(session) == []


def test_latest_interactions_prefers_live_overlay_interactions():
    live = {
        "type": "screen_content",
        "buttons": [{"label": "Drink the potion", "screen": "menu"}],
        "interactions": [
            {
                "source": "button",
                "type": "nav",
                "display_label": "Drink the potion",
                "action_names": ["SetField"],
            },
        ],
    }
    pending = {
        "type": "choice_request",
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "I approach Robin.",
            },
        ],
    }

    result = _get_latest_interactions(
        FakeScreenSession(live),
        pending,
        overlay_active=True,
    )

    assert result[0]["display_label"] == "Drink the potion"
    assert result[0]["type"] == "items"


def test_latest_interactions_prefers_live_mixed_overlay_interactions():
    live = {
        "type": "screen_content",
        "overlay_active": True,
        "interactions": [
            {
                "source": "button",
                "type": "choice",
                "display_label": "“Forget it.”",
                "index": 1,
            },
            {
                "source": "button",
                "category": "shop",
                "type": "other",
                "display_label": "[Sell: Bronze Rod]",
                "index": 10,
            },
        ],
    }
    pending = {
        "type": "choice_request",
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "“Forget it.”",
                "index": 1,
            },
            {
                "source": "button",
                "category": "shop",
                "type": "other",
                "display_label": "[Sell: Bronze Rod]",
                "index": 11,
            },
            {
                "source": "button",
                "type": "other",
                "display_label": "You sold the iron scraps.\n+7",
                "index": 2,
            },
        ],
    }

    result = _get_latest_interactions(
        FakeScreenSession(live),
        pending,
        overlay_active=False,
    )

    assert [i["display_label"] for i in result] == [
        "“Forget it.”",
        "[Sell: Bronze Rod]",
    ]
    assert result[1]["index"] == 10


def test_latest_interactions_prefers_live_choices_when_pending_is_stale():
    live = {
        "type": "screen_content",
        "interactions": [
            {
                "source": "button",
                "type": "choice",
                "display_label": "I approach Robin.",
                "disabled": False,
            },
            {
                "source": "button",
                "type": "choice",
                "display_label": "[cost] I go downstairs, to the alchemy set.",
                "disabled": False,
            },
        ],
    }
    pending = {
        "type": "choice_request",
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "I approach Robin.",
                "disabled": False,
            },
            {
                "source": "choice",
                "type": "choice",
                "display_label": "I’m too exhausted to brew potions.",
                "disabled": True,
            },
        ],
    }

    result = _get_latest_interactions(
        FakeScreenSession(live),
        pending,
        overlay_active=False,
    )

    labels = [i["display_label"] for i in result]
    assert "[cost] I go downstairs, to the alchemy set." in labels


def test_latest_interactions_keeps_pending_when_live_choices_are_subset():
    live = {
        "type": "screen_content",
        "interactions": [
            {
                "source": "button",
                "type": "choice",
                "display_label": "[chance] I take my axe.",
                "disabled": False,
            },
            {
                "source": "button",
                "type": "choice",
                "display_label": "I grab my crossbow.",
                "disabled": False,
            },
        ],
    }
    pending = {
        "type": "choice_request",
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "[chance] I take my axe.",
                "disabled": False,
            },
            {
                "source": "choice",
                "type": "choice",
                "display_label": "Getting through them should be easy enough.",
                "disabled": False,
            },
            {
                "source": "choice",
                "type": "choice",
                "display_label": "I grab my crossbow.",
                "disabled": False,
            },
        ],
    }

    result = _get_latest_interactions(
        FakeScreenSession(live),
        pending,
        overlay_active=False,
    )

    labels = [i["display_label"] for i in result]
    assert "Getting through them should be easy enough." in labels


def test_latest_interactions_refreshes_live_nav_with_pending_choices():
    live = {
        "type": "screen_content",
        "interactions": [
            {
                "source": "button",
                "type": "nav",
                "display_label": "Inventory",
                "disabled": False,
            },
            {
                "source": "button",
                "type": "nav",
                "display_label": "Sleep",
                "disabled": False,
            },
        ],
    }
    pending = {
        "type": "choice_request",
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "I keep watch.",
                "disabled": False,
            },
            {
                "source": "button",
                "type": "nav",
                "display_label": "Settings",
                "disabled": False,
            },
        ],
    }

    result = _get_latest_interactions(
        FakeScreenSession(live),
        pending,
        overlay_active=False,
    )

    labels = [i["display_label"] for i in result]
    assert "I keep watch." in labels
    assert "Sleep" in labels
    assert "Settings" not in labels


def test_latest_interactions_marks_nullaction_buttons_disabled():
    live = {
        "type": "screen_content",
        "interactions": [
            {
                "source": "button",
                "type": "shop",
                "display_label": "Buy Marshbules: ? (too expensive)",
                "action_names": ["NullAction"],
                "disabled": False,
            },
        ],
    }

    result = _get_latest_interactions(FakeScreenSession(live))

    assert result[0]["disabled"] is True


def test_latest_interactions_treats_empty_live_interactions_as_authoritative():
    live = {
        "type": "screen_content",
        "interactions": [],
    }
    stale = {
        "type": "screen_content",
        "interactions": [
            {
                "source": "button",
                "type": "other",
                "display_label": "[spell]",
                "promoted": True,
            },
        ],
    }
    pending = {
        "type": "choice_request",
        "interactions": [
            {
                "source": "button",
                "type": "other",
                "display_label": "[spell]",
                "promoted": True,
            },
        ],
    }

    result = _get_latest_interactions(
        FakeScreenSession(live, [stale]),
        pending,
    )

    assert result == []


def test_categorized_buttons_mark_disabled_noncompact_items():
    text = format_categorized_buttons({
        "shop": [
            {
                "label": "Buy Marshbules: ? (too expensive)",
                "index": 3,
                "disabled": True,
            },
        ],
    })

    assert "-: Buy Marshbules: ? (too expensive) (disabled)" in text


def test_disabled_annotation_follows_single_disabled_marker():
    text = format_categorized_buttons({
        "shop": [{
            "label": "Locked",
            "annotation": "need key",
            "disabled": True,
        }],
    })

    assert "Locked (disabled) — need key" in text
    assert text.count("(disabled)") == 1


def test_interactions_use_explicit_category_over_generic_type():
    text = format_interactions(
        [
            {
                "category": "shop",
                "type": "other",
                "index": 12,
                "display_label": "[Sell: Bronze Rod]",
            },
        ],
        colour=False,
    )

    assert "--- SHOP ---" in text
    assert "--- OTHER ---" not in text


def test_format_interactions_uses_registered_category_headers():
    text = format_interactions(
        [
            {
                "category": "castle",
                "type": "other",
                "index": 12,
                "display_label": "Garden",
            },
            {
                "category": "options",
                "type": "other",
                "index": 13,
                "display_label": "Mood",
            },
        ],
        colour=False,
        extra_categories={
            "castle": {"header": "CASTLE", "compact": False},
            "options": {"header": "OPTIONS", "compact": False},
        },
    )

    assert "--- CASTLE ---" in text
    assert "--- OPTIONS ---" in text
    assert text.index("--- CASTLE ---") < text.index("--- OPTIONS ---")
    assert "--- OTHER ---" not in text


def test_format_interactions_classifies_choice_type_without_category():
    text = format_interactions(
        [
            {
                "index": 1,
                "type": "choice",
                "display_label": "Go",
                "disabled": False,
            },
        ],
        colour=False,
    )

    assert "--- CHOICE REQUIRED ---" in text
    assert "--- OTHER ---" not in text


def test_format_interactions_classifies_return_button_as_clickable_navigation():
    text = format_interactions(
        [
            {
                "source": "button",
                "type": "choice",
                "index": 11,
                "screen": "menu",
                "action_names": ["Return"],
                "display_label": "Return",
                "disabled": False,
            },
        ],
        colour=False,
    )

    assert "--- NAVIGATION ---" in text
    assert 'Use: act "<label>"' in text
    assert "--- CHOICE REQUIRED ---" not in text
    assert "Use: choose" not in text
    assert "Use: click" not in text


def test_format_interactions_keeps_choice_return_button_as_choice():
    text = format_interactions(
        [
            {
                "source": "button",
                "type": "choice",
                "index": 1,
                "screen": "nvl",
                "action_names": ["ChoiceReturn"],
                "display_label": "Take it.",
                "disabled": False,
            },
        ],
        colour=False,
    )

    assert "--- CHOICE REQUIRED ---" in text
    assert "Use: act <N>" in text


def test_format_interactions_marks_disabled_compact_navigation():
    text = format_interactions(
        [
            {
                "category": "navigation",
                "type": "nav",
                "index": None,
                "screen": "quick_menu",
                "action_names": ["NullAction"],
                "display_label": "Sleep",
                "disabled": True,
            },
            {
                "category": "navigation",
                "type": "nav",
                "index": 1,
                "screen": "quick_menu",
                "action_names": ["Show"],
                "display_label": "Map",
                "disabled": False,
            },
        ],
        colour=False,
    )

    assert "Sleep (disabled)" in text
    assert "Map" in text


def test_mundanejob_interactions_render_as_options():
    # The Roadwarden adapter categorizes its work screen.
    text = format_interactions(
        [
            {
                "screen": "mundanejob",
                "type": "other",
                "category": "rest_util",
                "index": 1,
                "display_label": "Close",
                "action_names": ["Hide"],
            },
            {
                "screen": "mundanejob",
                "type": "other",
                "category": "rest_util",
                "index": 2,
                "display_label": "Work for 2",
                "action_names": ["Hide", "Jump"],
            },
        ],
        colour=False,
    )

    assert "--- OPTIONS ---" in text
    assert "--- OTHER ---" not in text


def test_info_interaction_does_not_consume_visible_topic_number():
    interactions = [
        {
            "source": "button",
            "type": "info",
            "category": "info",
            "index": 1,
            "display_label": "A contextual hint.",
            "action_names": ["NullAction"],
        },
        {
            "source": "button",
            "type": "topic",
            "category": "topics",
            "index": 2,
            "display_label": "Ask about herbs.",
            "action_names": ["SetField", "Jump"],
        },
    ]

    text = format_interactions(interactions, colour=False)

    assert "  1: Ask about herbs." in text
    assert "  2: Ask about herbs." not in text
    assert text.index("--- TOPICS ---") < text.index("--- INFO ---")


def test_choice_request_interaction_numbers_continue_after_choices():
    event = {
        "type": "choice_request",
        "choices": ["Go north", "Go south"],
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "index": 1,
                "display_label": "Go north",
            },
            {
                "source": "choice",
                "type": "choice",
                "index": 2,
                "display_label": "Go south",
            },
            {
                "source": "button",
                "type": "topic",
                "category": "topics",
                "index": 3,
                "display_label": "Ask about herbs.",
                "action_names": ["SetField", "Jump"],
            },
        ],
    }

    text = format_event(event, colour=False)

    assert "  1: Go north" in text
    assert "  2: Go south" in text
    assert "  3: Ask about herbs." in text
    assert "  1: Ask about herbs." not in text
