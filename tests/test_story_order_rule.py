"""The rule for undelivered rows a later decision must not overtake is the
formatter's own: a row counts exactly when wait would render it."""

import pytest

from vnflight.delivery_ownership import row_shown_in_story_order
from vnflight.format import ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES, build_wait_data, format_wait_text

SAMPLES = [
    dict(type="narration", text="A line."),
    dict(type="dialogue", who="Ann", what="Hello."),
    dict(type="auto_skipped", label="Skip"),
    dict(type="screen_text", text="Sign: Inn"),
    dict(type="text_overlay", text="Overlay"),
    dict(type="notification", text="Bell sounds."),
    dict(type="stats_update", changed={"gold": 15}, previous={"gold": 10}, stats={"gold": 15}),
    dict(type="stats_update", baseline=True, stats={"gold": 15}),
    dict(type="stats_update", changed={"gold": 0}, previous={"gold": 5}, stats={"gold": 0}, post_terminal=True),
    dict(type="inventory_update", baseline=True, inventory=[{"name": "Key"}]),
    dict(type="inventory_update", inventory=["Key"], post_terminal=True),
    dict(type="delivery_gap", reason="fast_skip", count=3),
    dict(type="command_result", command="save", success=True, late_command_result=True),
    dict(type="command_result", command="act", success=True),
    dict(type="anomaly", text="odd", severity="error"),
    dict(type="user_choice", label="Go"),
    dict(type="choice_resolved", resolved_by="other", label="Go"),
    dict(type=ENDING_ROW_TYPE, basis="inferred"),
    dict(type="game_state"), dict(type="screenshot"), dict(type="mod_loaded"), dict(type="context"),
    dict(type="pause"), dict(type="nvl_clear"), dict(type="scene", name="bg"),
    dict(type="observation_started"), dict(type="game_started"),
] + [dict(type=kind) for kind in sorted(LIFECYCLE_ROW_TYPES)]


@pytest.mark.parametrize("row", SAMPLES, ids=lambda row: "{}-{}".format(row["type"], len(row)))
def test_a_row_counts_exactly_when_wait_renders_it(row):
    row = dict(row, _seq=7)
    rendered = format_wait_text(build_wait_data([dict(row)], None, False), fmt="text")
    data_only = {"controls", "lifecycle", "endings", "command_results", "delivery_gaps"}
    shown = any(value and not (key == "text" and value == "(no new events)")
                for key, value in rendered.items() if not key.startswith("_") and key not in data_only)
    assert row_shown_in_story_order(row) is shown


def test_rows_wait_tells_outside_build_wait_data_and_unknown_rows():
    assert row_shown_in_story_order(dict(type="screen_content", passive_overlay_delta=["A toast."]))
    assert not row_shown_in_story_order(dict(type="screen_content", texts=["Menu"]))
    assert not row_shown_in_story_order(dict(type="choice_request", id="x"))  # fenced by callers
    assert row_shown_in_story_order(dict(type="some_future_row", text="?"))
    assert row_shown_in_story_order(dict(type="delivery_gap", reason="fast_skip", count=3))
    assert not row_shown_in_story_order(dict(type="stats_update", baseline=True, stats={"gold": 15}))
