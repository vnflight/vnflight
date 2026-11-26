"""Bounded presentation regressions from the 2026-10-04 reconciliation."""

import copy
import json
import os
import re
import sys
from argparse import Namespace

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from vnflight.format import build_wait_data, format_interactions, format_wait_text


@pytest.mark.parametrize("old,new", [
    (False, True), (True, False), (True, 3), (3, False),
    (False, 2.5), (2.5, True),
])
def test_boolean_stat_transitions_have_no_arithmetic_delta(old, new):
    data = build_wait_data([{
        "type": "stats_update", "changed": {"flag": new}, "previous": {"flag": old},
    }])
    assert format_wait_text(data)["status"] == f"(stats updated: flag: {new})"
    assert format_wait_text(data, fmt="json")["status"]["stats"] == [
        {"stat": "flag", "value": new},
    ]


_ABSENT = "<absent>"


def _stat_events(states):
    """Encode complete successive observations, including absent/null values."""
    events = []
    for old, new in zip(states, states[1:]):
        events.append({
            "type": "stats_update",
            "previous": {} if old == _ABSENT else {"count": old},
            "changed": {"count": None if new == _ABSENT else new},
            "stats": {} if new == _ABSENT else {"count": new},
            "removed": ["count"] if new == _ABSENT else [],
        })
    return events


@pytest.mark.parametrize("states,expected", [
    ([_ABSENT, 5, 7, 9], {"stat": "count", "value": 9}),
    ([1, 5, 7, 9], {"stat": "count", "value": 9, "delta": 8}),
    ([1.5, 2.5, 4.0], {"stat": "count", "value": 4.0, "delta": 2.5}),
    ([1, True, 7, 9], {"stat": "count", "value": 9}),
    ([1, "ready", 7, 9], {"stat": "count", "value": 9}),
    ([1, None, 7, 9], {"stat": "count", "value": 9}),
    ([1, _ABSENT, 7, 9], {"stat": "count", "value": 9}),
    ([_ABSENT, 7, _ABSENT], {"stat": "count", "value": None, "delta": "removed"}),
])
def test_stat_delta_requires_an_unbroken_original_numeric_baseline(states, expected):
    data = build_wait_data(_stat_events(states))
    assert format_wait_text(data, fmt="json")["status"]["stats"] == [expected]
    if expected.get("delta") == "removed":
        # A stat the game stops publishing is no text event (owner decision);
        # JSON keeps the removal.
        assert "status" not in format_wait_text(data)
        return
    text = format_wait_text(data)["status"]
    assert text.count("count:") == 1
    if "delta" not in expected:
        assert text == f"(stats updated: count: {expected['value']})"


@settings(max_examples=100, deadline=None)
@given(st.lists(st.one_of(st.integers(-1000, 1000), st.booleans(), st.none(),
                         st.sampled_from([_ABSENT, "ready"])), min_size=2, max_size=12))
def test_stat_coalescing_matches_endpoint_model_with_continuous_numeric_domain(states):
    # Independent oracle: inspect the whole observation sequence, not pairwise
    # deltas or the formatter's accumulator. A broken domain cannot restart a
    # delta midway through the wait; final deletion is still visible.
    final = states[-1]
    expected = {"stat": "count", "value": None if final == _ABSENT else final}
    if final == _ABSENT:
        expected["delta"] = "removed"
    elif all(type(value) is int for value in states):
        expected["delta"] = final - states[0]
    data = build_wait_data(_stat_events(states))
    assert format_wait_text(data, fmt="json")["status"]["stats"] == [expected]


@pytest.mark.parametrize("details", [None, [], "unstructured", 0, {"message": "nested"}])
@pytest.mark.parametrize("top_message", [False, True])
def test_anomaly_details_shapes_render_without_losing_top_level_message(details, top_message):
    event = {"type": "anomaly", "kind": "probe", "details": details}
    if top_message:
        event["message"] = "top level"
    message = "top level" if top_message else ("nested" if isinstance(details, dict) else "")
    data = build_wait_data([event])
    assert data["status"]["anomalies"] == ["probe: " + message]
    for fmt in ("text", "json"):
        rendered = format_wait_text(data, fmt=fmt, anomalies="all")
        assert "probe" in rendered["anomaly_note"]
        assert message in rendered["anomaly_note"]


@pytest.mark.parametrize("mode", [{}, {"quiet": True}, {"verbose": True}])
@pytest.mark.parametrize("colour", [False, True])
@pytest.mark.parametrize("category", ["choices", "items"])
def test_unnumbered_interactions_preserve_enabled_bindings(mode, colour, category):
    rows = [
        {"display_label": "Caption", "caption": True},
        {"display_label": "Enabled A"},
        {"display_label": "Disabled", "is_disabled": True},
        {"display_label": "Enabled B"},
    ]
    rows = [dict(row, source="choice", type="choice", category=category) for row in rows]
    original = copy.deepcopy(rows)
    text = format_interactions(rows, colour=colour, **mode)
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    assert "None:" not in text
    assert "| Caption" in text
    assert "- Disabled" in text
    assert re.findall(r"^\s*(\d+): (Enabled [AB])", text, re.M) == [
        ("1", "Enabled A"), ("2", "Enabled B"),
    ]
    assert rows == original


def test_json_wait_hides_overlay_ledger_without_mutating_delivery_ownership():
    from vnflight.handlers import strip_internal_result_fields

    data = build_wait_data([
        {"type": "dialogue", "who": "Guide", "text": "PUBLIC", "overlay_delivery_id": 41},
        {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 42},
        {"type": "screen_text", "texts": ["PUBLIC"], "overlay_delivery_ids": [43],
         "passive_overlay_snapshot": True},
    ])
    original = copy.deepcopy(data)
    intermediate = format_wait_text(data, fmt="json")
    public = strip_internal_result_fields(intermediate)
    assert len(public["story"]) == 3
    for item in public["story"]:
        assert item["text"] == "PUBLIC"
        assert "overlay_delivery_id" not in item
        assert "passive_overlay_snapshot" not in item
        assert not any(key.startswith("_") for key in item)
    assert data == original
    assert [row["overlay_delivery_id"] for row in intermediate["story"]] == [41, 42, 43]
    assert [row["overlay_delivery_id"] for row in data["story"]] == [41, 42, 43]
    text = format_wait_text(data)
    assert [section["delivery_ids"] for section in text["_story_render_sections"]] == [[41], [42], [43]]


def test_public_wait_json_projection_keeps_followup_identity_for_mcp_and_cli(capsys):
    from vnflight import cli, handlers, mcp
    from test_handlers import MockClient, MockWaitResult

    client = MockClient()
    client._wait_result = MockWaitResult(events=[{
        "type": "narration", "text": "PUBLIC", "overlay_delivery_id": 41,
        "passive_overlay_snapshot": True,
    }])
    ctx = handlers.HandlerContext(client, output_format="json")
    result = handlers.handle_tool(ctx, "wait", {"format": "json", "timeout": 0})
    original = copy.deepcopy(result)
    public = json.loads(mcp._mcp_result_text("wait", {"format": "json"}, result, "json"))
    assert cli._emit_cli_result(Namespace(json=True, quiet=False), result) == 0
    cli_public = json.loads(capsys.readouterr().out)
    expected_story = [{"type": "narration", "text": "PUBLIC"}]
    assert public["story"] == cli_public["story"] == expected_story
    assert result == original
    assert result["story"][0]["overlay_delivery_id"] == 41
    assert result["_data"]["story"][0]["_occurrence_id"] == "overlay:41"

    # Exercise the consumer that needs those IDs after the initial render.
    # The same occurrence appears in a follow-up alongside an equal-text new
    # occurrence: suppress only ID 41's replay and keep both actual deliveries.
    followup = format_wait_text(build_wait_data([
        {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 41},
        {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 42},
    ]), fmt="json")
    handlers._merge_newer_render(result, followup, keep_story=True)
    assert [row["overlay_delivery_id"] for row in result["story"]] == [41, 42]
    merged_original = copy.deepcopy(result)
    public = json.loads(mcp._mcp_result_text("act", {"format": "debug"}, result, "debug"))
    assert public["story"] == expected_story * 2
    assert public["wait"]["story"] == expected_story * 2
    assert result == merged_original


def test_public_story_scrub_does_not_strip_similarly_named_stats():
    from vnflight.handlers import strip_internal_result_fields

    result = {"status": {"stats": {"overlay_delivery_id": 5, "passive_overlay_snapshot": True}}}
    assert strip_internal_result_fields(result) == result


@pytest.mark.parametrize("wrapper", [None, "wait", "inventory"])
def test_public_wait_preserves_nested_stat_story_fields(wrapper, capsys):
    from vnflight import cli, handlers, mcp
    from test_handlers import MockClient, MockWaitResult

    progress = {"story": [{"overlay_delivery_id": 5,
                           "passive_overlay_snapshot": True, "chapter": "one"}]}
    if wrapper is not None:
        progress = {wrapper: progress}
    client = MockClient()
    client._wait_result = MockWaitResult(events=[
        {"type": "stats_update", "changed": {"progress": progress}},
        {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 41},
    ])
    ctx = handlers.HandlerContext(client, output_format="json")
    result = handlers.handle_tool(ctx, "wait", {"format": "json", "timeout": 0})
    original = copy.deepcopy(result)
    public = json.loads(mcp._mcp_result_text("wait", {"format": "json"}, result, "json"))
    assert cli._emit_cli_result(Namespace(json=True, quiet=False), result) == 0
    cli_public = json.loads(capsys.readouterr().out)
    for projected in (public, cli_public):
        assert projected["stat_changes"]["stats"] == [{"stat": "progress", "value": progress}]
        assert projected["story"] == [{"type": "narration", "text": "PUBLIC"}]
    assert result == original


def test_story_scrub_follows_only_response_envelopes_and_keeps_private_key_policy():
    from vnflight.handlers import strip_internal_result_fields

    game_value = {"story": [{"overlay_delivery_id": 5, "passive_overlay_snapshot": True,
                             "chapter": "one", "_private": "hidden"}]}
    row = {"type": "narration", "text": "PUBLIC", "overlay_delivery_id": 41,
           "passive_overlay_snapshot": True, "_private": "hidden"}
    result = {"story": [row], "wait": {"story": [row], "wait": {"story": [row]}},
              "inventory": [game_value], "status": {"progress": game_value}}
    original = copy.deepcopy(result)
    public = strip_internal_result_fields(result)
    for envelope in (public, public["wait"], public["wait"]["wait"]):
        assert envelope["story"] == [{"type": "narration", "text": "PUBLIC"}]
    expected_game_value = {"story": [{"overlay_delivery_id": 5,
                                     "passive_overlay_snapshot": True, "chapter": "one"}]}
    assert public["inventory"] == [expected_game_value]
    assert public["status"]["progress"] == expected_game_value
    assert result == original
