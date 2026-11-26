"""Adapter presentation changes cannot manufacture a native choice binding."""
import pytest

from test_modal_reachability import engine
from vnflight.format import build_state_data, format_state_text
from vnflight.shim_schema import shim_payload_error


def choice_surface(transform):
    e = engine()
    choices = [
        dict(index=1, label="Pay the toll"),
        dict(index=None, label="Bribe the guard", disabled=True),
        dict(index=2, label="Turn back"),
        dict(index=3, label="Attack"),
    ]
    actions, context = e.ns["_vnf_build_action_list"](choices, [], [])
    e.ns["_vnf_action_transforms"][:] = [(50, transform)]
    transformed = e.ns["_vnf_apply_action_transforms"](actions, context)
    rows = e.ns["_vnf_build_interactions"](transformed)
    return e, rows


@pytest.mark.parametrize("change", ["reenable", "insert", "append"])
def test_unmapped_adapter_choice_is_not_numbered_and_live_act_refuses(change):
    target = "Bribe the guard" if change == "reenable" else "Look around"
    def transform(rows, context):
        if change == "reenable":
            rows[1]["disabled"] = False
        else:
            row = dict(label=target, source="choice", actions=[], index=2)
            rows.insert(0 if change == "insert" else len(rows), row)
        return rows
    e, rows = choice_surface(transform)
    bad = next(row for row in rows if row["display_label"] == target)
    assert bad["disabled"] is True and bad["index"] is None
    assert bad["choice_index"] is None
    assert shim_payload_error(dict(type="game_state", interactions=rows)) is None

    # The canonical surface is used by the package, not just a raw shim list.
    e.p.bridge.set_pending_request(dict(type="choice_request", id="owned-menu",
                                       choices=["Pay the toll", "Turn back", "Attack"]))
    e.p.bridge.push_event(dict(type="game_state", interactions=rows))
    rendered = format_state_text(build_state_data(e.p.bridge.get_state()), fmt="json")
    assert not any(row.get("number") and row["label"] == target
                   for row in rendered["controls"])
    before = len(e.p.events)
    e.ns["_vnf_cmd_act"]("act", dict(id=bad["id"], nonce="bad-adapter-row"))
    receipt = e.p.events[-1]
    assert len(e.p.events) == before + 1
    assert receipt["type"] == "command_result" and receipt["success"] is False
    assert "disabled" in receipt["error"]
    assert not e.p.ends and not e.calls


@pytest.mark.parametrize("binding", [None, False, True, 0, -1, "2", 2.0, []])
def test_invalid_choice_binding_cannot_borrow_a_presentation_index(binding):
    def transform(rows, context):
        rows[1].update(disabled=False, choice_value_index=binding, index=2)
        return rows
    e, rows = choice_surface(transform)
    row = next(row for row in rows if row["display_label"] == "Bribe the guard")
    assert row["disabled"] and row["index"] is None and row["choice_index"] is None


def test_reordering_and_relabelling_keep_the_original_value_map_keys():
    def transform(rows, context):
        rows = [rows[3], rows[0], rows[2]]
        for row in rows:
            row["label"] = "Translated " + row["label"]
        return rows
    e, rows = choice_surface(transform)
    values = {1: "pay", 2: "turn_back", 3: "attack"}
    assert [row["index"] for row in rows] == [1, 2, 3]
    assert [values[row["choice_index"]] for row in rows] == ["attack", "pay", "turn_back"]
    assert not any(row["disabled"] for row in rows)
