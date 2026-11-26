from vnflight.presentation import (
    merge_sections,
    merge_sections_by_bridge_sequence,
    normalize_sections,
    render_sections,
)


def _join(left: str, right: str) -> str:
    return left + "\n" + right


def test_authoritative_late_observation_returns_to_bridge_position():
    base = [
        {"channel": "text", "text": "A", "_bridge_seq": 10,
         "occurrence_ids": ["bridge:10"]},
        {"channel": "text", "text": "C", "_bridge_seq": 30,
         "occurrence_ids": ["bridge:30"]},
    ]
    addition = [
        {"channel": "screen_text", "text": "B", "_bridge_seq": 20,
         "delivery_ids": [7]},
    ]

    merged = merge_sections_by_bridge_sequence(
        base, addition, join_story_text=_join)

    assert render_sections(merged) == "A\n\nB\n\nC"


def test_replayed_occurrence_is_not_rendered_twice():
    occurrence = {
        "channel": "text",
        "text": "only once",
        "_bridge_seq": 4,
        "occurrence_ids": ["bridge:4"],
    }
    merged = merge_sections(
        [[occurrence], [dict(occurrence)]], join_story_text=_join)

    assert render_sections(merged) == "only once"


def test_malformed_provenance_degrades_to_unowned_text():
    assert normalize_sections([{
        "channel": "text",
        "text": "valid text",
        "delivery_ids": [1, 2],
        "occurrence_ids": 3,
        "_bridge_seq": True,
    }]) == [{"channel": "text", "text": "valid text"}]


def test_receipt_boundary_splits_a_folded_extend_without_losing_either_part():
    from vnflight.presentation import append_story_part, story_section, split_sections_at_sequence
    rows = []
    append_story_part(rows, dict(type='narration', text='Before', _story_id='parent',
                               _occurrence_id='one', _bridge_seq=1))
    append_story_part(rows, dict(type='narration', text='Before and after', _story_id='child',
                               _extends='parent', _append_text=' and after',
                               _occurrence_id='two', _bridge_seq=3))
    assert len(rows) == 1
    before, after = split_sections_at_sequence([story_section(rows[0])], 2)
    assert [row['text'] for row in before] == ['Before']
    assert [row['text'] for row in after] == ['[continued] and after']
