"""The presented table's boundary: its type and persisted form, the one
publication entry point, and the reader act resolves against.

docs/DESIGN_TREE_SECTIONS.md states the rules; these tests call the module
directly, without a bridge.
"""
import threading
from types import SimpleNamespace as NS

import pytest

from vnflight import presented_table as pt
from vnflight.presented_table import PresentedTable


def _ctx(**client):
    return NS(client=NS(**client), _presentation_lane_epoch=0,
              _presentation_owner_lock=threading.Lock())


def _table(**extra):
    value = dict(request_id="r1", choices=["Yes"], snapshot={"s": 1},
                 decision={"target_occurrences": {"a": 1, "b": 2}},
                 interactions=[{"id": "a"}], controls=[{"number": 1, "id": "a", "label": "A"}])
    value.update(extra)
    return value


# --- The type and its persisted form ------------------------------------------

def test_persisted_form_round_trips_and_omits_unrecorded_fields():
    value = _table()
    table = PresentedTable.from_dict(value)
    assert table and table.as_dict() == value
    assert "closed_sections" not in table.as_dict() and "delivered" not in table.as_dict()
    recorded = _table(closed_sections=[], delivered=["a"])
    assert PresentedTable.from_dict(recorded).as_dict() == recorded


@pytest.mark.parametrize("value", [None, {}, ["not", "a", "table"]])
def test_no_record_is_an_empty_table(value):
    table = PresentedTable.from_dict(value)
    assert not table and table.controls is None and table.delivers({"id": "a"}) is None


def test_fence_narrows_the_decision_to_delivered_targets():
    table = PresentedTable.from_dict(_table(delivered=["a"]))
    assert table.fence()["target_occurrences"] == {"a": 1}
    # Nothing recorded: the whole decision fences.
    assert PresentedTable.from_dict(_table()).fence() == _table()["decision"]


def test_snapshot_restores_verified_and_drops_the_table_unverified():
    client = NS(presented_decision=_table(), last_shown_decision={"d": 1},
                last_rendered_epoch=("i", 2), instance_id="i", _instance_reset_generation=2)
    saved = pt.shown_decision_snapshot(client)
    assert saved == {"presented_decision": _table(), "last_shown_decision": {"d": 1},
                     "rendered_epoch": ["i", 2]}
    restored = NS(instance_id="i", _instance_reset_generation=2)
    pt.restore_shown_decision(restored, saved, verified=False)
    assert restored.presented_decision is None and restored.last_shown_decision == {"d": 1}
    assert restored.last_rendered_epoch == ("i", 2) and restored._presented_action_serial == 0
    pt.restore_shown_decision(restored, saved)
    assert restored.presented_decision == _table()
    with pytest.raises(ValueError):
        pt.restore_shown_decision(restored, dict(saved, presented_decision=["bad"]))


# --- Publication ---------------------------------------------------------------

def test_reply_kinds():
    applied = {"ok": True, "success": True, "execution_applied": True}
    assert pt.reply_kind("sections", {}) == "sections"
    assert pt.reply_kind("info", {}) == "info"
    # A composite command's applied action: the wait that follows shows the screen.
    assert pt.reply_kind("load", applied, screen_deferred=True) == "deferred"
    assert pt.reply_kind("load", applied) == "screen"
    assert pt.reply_kind("load", {"ok": False, "reason": "x", "execution_applied": False},
                         screen_deferred=True) == "screen"


def test_deferred_and_info_publish_nothing():
    ctx = _ctx(presented_decision=_table())
    reply = {"ok": True, "pending": "1: Yes", "buttons": "--- MAP ---", "controls": [1],
             "wait": {"buttons": "x", "story": "s"}, "story": "line"}
    shown = pt.publish(ctx, reply, kind="deferred")
    assert shown == {"ok": True, "wait": {"story": "s"}, "story": "line"}
    assert pt.publish(ctx, reply, kind="info") is reply
    assert ctx.client.presented_decision == _table()


def test_a_sections_reply_without_a_table_clears_table_and_binding():
    ctx = _ctx(presented_decision=_table(), last_request_id="r1", last_choices=["Yes"],
               last_actionable_snapshot={"s": 1}, last_shown_decision={"kept": True})
    reply = {"buttons": "--- LIST ---", "_sections_table": None}
    assert pt.publish(ctx, reply, kind="sections", epoch=0) is reply
    assert "_sections_table" not in reply
    assert ctx.client.presented_decision is None
    assert (ctx.client.last_request_id, ctx.client.last_choices, ctx.client.last_actionable_snapshot) == (
        None, None, None)
    # The decision last shown fences label acts; a sections reply leaves it.
    assert ctx.client.last_shown_decision == {"kept": True}


def test_a_superseded_lane_publishes_nothing():
    ctx = _ctx(presented_decision=_table())
    ctx._presentation_lane_epoch = 1
    pt.publish(ctx, {"_sections_table": None}, kind="sections", epoch=0)
    assert ctx.client.presented_decision == _table()


def test_act_and_read_publish_nothing_inside_an_act_composition():
    ctx = _ctx(presented_decision=_table(), last_request_id="r1")
    token = pt._COMPOSING_ACT_RESPONSE.set(1)
    try:
        reply = {"pending": "1: No", "_pending_raw": {"id": "r2", "choices": ["No"]}}
        pt.publish(ctx, reply, kind="act")
        pt.publish(ctx, reply, kind="read")
    finally:
        pt._COMPOSING_ACT_RESPONSE.reset(token)
    assert ctx.client.presented_decision == _table() and ctx.client.last_request_id == "r1"


def test_retract_restores_the_entry_fence():
    client = NS(presented_decision=_table(), last_shown_decision={"new": 1},
                last_request_id="r", last_choices=[], last_actionable_snapshot={})
    pt.retract_published(client, {"old": 1})
    assert client.presented_decision is None and client.last_shown_decision == {"old": 1}
    assert (client.last_request_id, client.last_choices, client.last_actionable_snapshot) == (None, None, None)


def test_set_binding_keeps_fields_not_given():
    client = NS(last_request_id="r", last_choices=["a"], last_actionable_snapshot={"s": 1})
    pt.set_binding(client, "r2", snapshot=None)
    assert (client.last_request_id, client.last_choices, client.last_actionable_snapshot) == ("r2", ["a"], None)
    pt.clear_binding(client, pt.AWAITING_SUCCESSOR)
    assert client.last_request_id == pt.AWAITING_SUCCESSOR and client.last_choices is None


# --- The reader -----------------------------------------------------------------

def test_reader_prefers_a_frozen_retry_table():
    client = NS(presented_decision=_table())
    assert pt.read_table(client).request_id == "r1"
    assert pt.read_table(client, frozen=_table(request_id="r9")).request_id == "r9"
    assert not pt.read_table(NS())


def test_closed_entries_by_number_and_abbreviated_row():
    closed = [{"cat": "list", "section": "LIST", "members": [
        {"number": 7, "id": None, "label": "Alpha"}, {"number": 8, "id": "b", "label": "Beta"}]}]
    table = PresentedTable.from_dict(_table(closed_sections=closed))
    assert table.closed_entry(number=7)["section"] == "LIST"
    assert table.closed_entry(number=1) is None
    assert table.closed_entry(row={"id": "b"})["section"] == "LIST"
    refusal = pt.closed_section_refusal(table.closed_entry(number=7), "7")
    assert refusal["reason"] == "section_closed" and '"LIST"' in refusal["error"]


def test_shown_fence_falls_back_to_the_last_whole_reply():
    assert pt.shown_fence(NS(presented_decision=None, last_shown_decision={"d": 1})) == {"d": 1}
    client = NS(presented_decision=_table(delivered=["b"]), last_shown_decision={"d": 1})
    assert pt.shown_fence(client)["target_occurrences"] == {"b": 2}


def test_delivered_targets_answer_was_it_shown():
    from vnflight.decision import decision_target_key
    row = {"id": "x", "source": "button", "type": "button"}
    table = PresentedTable.from_dict(_table(delivered=[decision_target_key(row)]))
    assert table.delivers(row) is True
    assert table.delivers(dict(row, id="y")) is False


# --- Row identity ---------------------------------------------------------------

def test_same_row_by_id_else_label_within_section():
    assert pt.same_row({"id": "a", "label": "X"}, {"id": "a", "label": "Y"})
    assert not pt.same_row({"id": "a"}, {"id": None})
    assert pt.same_row({"label": "Go", "_cat": "map"}, {"display_label": "Go", "_cat": "map"})
    assert not pt.same_row({"label": "Go", "_cat": "map"}, {"label": "Go", "_cat": "list"})


def test_a_printed_row_matches_only_within_its_scope():
    choice = {"source": "choice", "display_label": "Yes", "id": "c1"}
    assert pt.printed_as(choice, {"source": "choice", "label": "Yes", "_scope": ("pending", "choice")})
    assert not pt.printed_as(choice, {"label": "Yes", "_scope": ("buttons", "map")})
    assert pt.is_shown_row({"id": "a"}, [{"id": "a"}])
    assert not pt.is_shown_row({"id": "a"}, [{"id": "b"}])
