"""A decorated screen menu (annotations, selected marker) still proves its numbered binding.

Echoes' station map renders "1: HABITAT  (Canteen & quarters)". Comparing that
text with the bare label failed the proof, so the previous menu's binding stayed
and every numbered act was refused as "the displayed decision changed".
"""
import pytest

from vnflight import handlers, presented_table
from vnflight.format import choice_line_suffix


MAP = [
    dict(label="HABITAT", annotation="Canteen & quarters"),
    dict(label="STORAGE", annotation="Requisitions"),
    dict(label="LAB (current)", annotation="ARIA station", is_selected=True),
    dict(label="COMMS", tooltip="Antenna array"),
]


def rendered_map(choices=MAP, shown=None):
    interactions = [dict(id="map:" + row["label"], source="button", type="choice",
                         screen="station_map", display_label=row["label"], index=index,
                         action_strs=["Return value={}".format(index)])
                    for index, row in enumerate(choices, 1)]
    snapshot = dict(screen=dict(interactions=interactions))
    raw = dict(id="", choices=[dict(row, id="map:" + row["label"]) for row in choices])
    if shown is None:
        shown = ["  {}: {}{}".format(index, row["label"], choice_line_suffix(row, index))
                 for index, row in enumerate(choices, 1)]
    return {"pending": "--- CHOICE REQUIRED ---\n" + "\n".join(shown),
            "_data": {"_pending_raw": raw,
                      "_presentation": dict(snapshot=snapshot, decision={"request_id": None})}}


def test_decorated_lines_prove_the_screen_binding():
    rendered = rendered_map()
    assert "(Canteen & quarters)" in rendered["pending"] and "(selected)" in rendered["pending"]
    binding = presented_table.screen_choice_binding(rendered)
    assert binding is not None
    request_id, choices, snapshot = binding
    assert request_id is None and [row["label"] for row in choices] == [row["label"] for row in MAP]


@pytest.mark.parametrize("change", ["label", "order", "missing"])
def test_a_different_shown_list_still_refuses(change):
    shown = ["  {}: {}{}".format(index, row["label"], choice_line_suffix(row, index))
             for index, row in enumerate(MAP, 1)]
    if change == "label":
        shown[0] = shown[0].replace("HABITAT", "HANGAR")
    elif change == "order":
        shown[0], shown[1] = shown[1], shown[0]
    else:
        shown = shown[:-1]
    assert presented_table.screen_choice_binding(rendered_map(shown=shown)) is None


ATTITUDES = [
    dict(index=1, label="I was hoping you'd tell me.", annotation="friendly"),
    dict(index=2, label="Leave.", is_selected=True),
    dict(index=3, label="Ask about the bridge.", disabled=True),
]


def rendered_named(request_id, choices=ATTITUDES):
    shown = ["  {}: {}{}".format(row["index"], row["label"], choice_line_suffix(row, row["index"]))
             for row in choices if not row.get("disabled")]
    raw = dict(id=request_id, type="choice", choices=[dict(row) for row in choices])
    return {"pending": "--- CHOICE REQUIRED ---\n" + "\n".join(shown),
            "_data": {"_pending_raw": raw, "pending": raw}}


def test_displayed_labels_match_the_decorated_named_menu():
    rendered = rendered_named("r1")
    assert (handlers._displayed_pending_labels(rendered["_data"]["_pending_raw"])
            == handlers._formatted_pending_labels(rendered))


def test_consumed_decorated_menu_is_not_bound_again():
    from types import SimpleNamespace
    client = SimpleNamespace(last_request_id="r1", last_choices=None, last_actionable_snapshot=None,
                             _acted_request_id=None, state=lambda: {})
    ctx = SimpleNamespace(client=client)
    rendered = rendered_named("r1")
    handlers._bind_returned_pending(ctx, rendered, acted_request_id="r1")
    assert "pending" not in rendered and rendered.get("_stale_pending_suppressed") is True
    assert client.last_request_id != "r1"
