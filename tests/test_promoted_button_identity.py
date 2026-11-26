"""Same-label buttons keep their own ids when a transform promotes one.

game_state once re-assigned button ids by
(screen, label) first-come-first-served, walking unpromoted rows before
promoted ones, so a promoted row listed first handed its id to its
unpromoted sibling and a number or id act clicked the other control.
"""
import pytest

from test_modal_reachability import engine


@pytest.mark.parametrize("promoted", [0, 1])
def test_each_published_button_keeps_its_interaction_id(promoted):
    e = engine()
    def promote(rows, context):
        rows[promoted]["promoted"] = True
        rows[promoted]["marker"] = "promoted"
        return rows
    e.ns["_vnf_action_transforms"][:] = [(50, promote)]
    button = lambda: dict(label="Open", screen="hud", actions=["Jump"], is_disabled=False)
    surface = e.ns["_vnf_prepare_action_surface"](dict(buttons=[button(), button()]), [], False)
    by_id = {row["id"]: row for row in surface["interactions"]}
    assert len(by_id) == 2
    assert [row["id"] for row in surface["promoted"]] == [
        row["id"] for row in surface["interactions"] if row.get("promoted")]
    for row in surface["buttons"] + surface["promoted"]:
        assert row["index"] == by_id[row["id"]]["index"]
