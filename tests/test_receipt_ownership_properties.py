"""Occurrence and order contracts across the reader's three delivery paths."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import example, given, strategies as st

from vnflight import cli, client
from vnflight.client import BridgeClient


def restart(reader, extra=()):
    """Cross the actual CLI checkpoint boundary, including JSON conversion."""
    slots = {}
    storage = SimpleNamespace(set_delivered_action_events=slots.__setitem__,
                              get_delivered_action_events=slots.__getitem__)
    cli._persist_delivered_ledger(reader, storage, "slot")
    assert "slot" in slots, "No ownership checkpoint written"
    payload = slots["slot"] = json.loads(json.dumps(slots["slot"]))
    assert all(seq != 0 for _, _, seq in payload["ownership"])
    payload["ownership"][:0] = extra
    fresh = BridgeClient()
    cli._restore_delivered_ledger(fresh, storage, "slot")
    return fresh


def drain(reader, rows, *, generation=1, action=2, cursor=0, **kwargs):
    """Offer the same page until acknowledged, as with a lost acknowledgement."""
    nonce = f"n-{action}"

    def get(path, *, params, **_):
        assert path == "/transaction" and params["action_nonce"] == nonce
        if "ack" in params:
            return 200, {}
        page = rows() if callable(rows) else rows
        return 200, dict(transaction=dict(
            action_id=action, action_nonce=nonce, transaction_state="settled",
            reset_generation=generation, delivery_cursor=cursor,
            delivery_end=cursor + len(page), events=page))

    reader._get = get
    return reader._wait_action_transaction(nonce, **kwargs).events


positions = st.one_of(st.none(), st.booleans(), st.integers(-1, 4), st.just("0"))


@given(st.lists(positions, min_size=1, max_size=12), st.integers(1, 4))
@example([0, 0, 1, 1, None, None], 2)
@example([50, 50, 51, 51], 1)
@example([None, 0, False, -1, "0", True, 1], 2)
def test_command_positions_across_restarts(sequence, action):
    reader = BridgeClient()
    owned = set()
    for pos in sequence:
        row = dict(type="command_result", command="act", action_id=action, success=True)
        if pos is not None:
            row["_source_seq"] = pos
        positioned = type(pos) is int and pos >= 0
        expected = [] if positioned and pos in owned else [row]
        assert drain(reader, [row], action=action, timeout=0) == expected
        if positioned:
            owned.add(pos)
        reader = restart(reader)
        # A live row at the corresponding positive sequence is still distinct.
        live = dict(row, _seq=len(owned) + 1)
        if expected and positioned:
            assert reader.claim_undelivered_action_events([live], reset_generation=1) == [live]


class DrainClock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds


@given(cursor=st.integers(0, 6), correction=st.sampled_from(["append", "replace", "repeat"]))
@example(cursor=0, correction="append")
@example(cursor=3, correction="replace")
@example(cursor=3, correction="repeat")
def test_only_new_unpositioned_receipts_extend_one_drain(cursor, correction):
    clock = DrainClock()
    reader = BridgeClient()
    receipt = dict(type="command_result", action_id=2, command="act", success=True)
    changed = dict(receipt, success=False)
    final = {"append": [receipt, changed], "replace": [changed],
             "repeat": [receipt, receipt]}[correction]

    def rows():
        return [receipt] if clock.now < .2 else final

    with patch.object(client, "time", clock):
        delivered = drain(reader, rows, cursor=cursor, timeout=3, min_wait=.5)
    assert delivered == ([receipt, changed] if correction == "replace" else final)
    assert .5 <= clock.now < 3
    assert not reader._delivered_action_events
    assert drain(reader, [receipt], cursor=cursor, timeout=0) == [receipt]


@given(generation=st.integers(1, 4), action=st.integers(1, 3), seq=st.integers(1, 6))
@example(generation=1, action=1, seq=1)
def test_current_and_retired_timelines(generation, action, seq):
    reader = BridgeClient()
    first = dict(type="narration", text="Echo", action_id=action, _seq=seq)
    second = dict(first, _seq=seq + 1)
    reader.claim_undelivered_action_events([first])
    reader._observe_action_delivery_generation(generation)
    assert drain(reader, [first, second], generation=generation, action=action, timeout=0) == [second]
    reader = restart(reader, extra=[[generation, action, 0], ["bad"], [generation, 0, seq]])
    assert reader._delivered_action_events == {(action, seq), (action, seq + 1)}
    assert reader._action_delivery_generation() == generation
    assert not reader.claim_undelivered_action_events([first, second])
    reader._observe_action_delivery_generation(generation + 1)
    assert not reader._delivered_action_events
    assert not drain(reader, [first], generation=generation, action=action, timeout=0)
    assert reader.claim_undelivered_action_events([first]) == [first]
    reader._observe_action_delivery_generation(generation)
    assert reader._action_delivery_generation() == generation + 1
    assert not reader.claim_undelivered_action_events([first])
    assert reader._action_event_was_delivered((action, seq), generation)
    assert not reader._action_event_was_delivered((action, seq + 1), generation)


@given(st.lists(st.integers(0, 3), min_size=1, max_size=10), st.booleans())
@example([1, 2, 3, 0], False)
@example([1, 2, 3, 0], True)
@example([0, 2, 3], True)
def test_prefetched_actions_stop_at_the_first_foreign_owner(owners, automatic):
    reader = BridgeClient()
    rows = [dict(type="dialogue", action_id=a, _seq=i, text="Echo") for i, a in enumerate(owners, 1)]
    reader._hold_events(rows)
    reader.claim_undelivered_action_events(rows)
    fence = next((i for i, a in enumerate(owners) if a > 2 or (a == 1 and not automatic)), len(rows))
    expected = [r for r in rows[:fence] if automatic or r["action_id"] == 2]
    assert reader._claim_prefetched_action_events(2, include_unowned=automatic) == expected
    assert reader._take_held_events() == [r for r in rows if r not in expected]
    assert reader.claim_undelivered_action_events(rows) == [r for r in rows if not r["action_id"]]


@given(st.lists(st.sampled_from(["dialogue", "command_result", "choice_request", "unknown"]),
                min_size=1, max_size=8), st.integers(1, 9))
@example(["dialogue", "choice_request"], 3)
@example(["command_result", "dialogue", "choice_request"], 3)
def test_visible_prefix_is_atomic(kinds, before):
    reader = BridgeClient()
    rows = [dict(type=kind, action_id=2, _seq=i) for i, kind in enumerate(kinds, 1)]
    reader._hold_events(rows)
    prior = rows[:before - 1]
    blocked = any(r["type"] in ("choice_request", "unknown") for r in prior)
    expected = [] if blocked else [r for r in prior if r["type"] == "dialogue"]
    assert reader.claim_prefetched_visible_prefix(before) == (expected, blocked)
    assert reader._take_held_events() == [r for r in rows if r not in expected]
    assert reader.claim_undelivered_action_events(rows) == [r for r in rows if r not in expected]


@given(limit=st.integers(1, 5), size=st.integers(1, 8))
@example(limit=2, size=3)
def test_retention_and_reset(limit, size):
    reader = BridgeClient()
    reader._MAX_DELIVERED_ACTION_EVENTS = limit
    keys = [(1, n) for n in range(1, size + 1)]
    reader._record_delivered_action_events(keys, reset_generation=1)
    reader._record_delivered_action_events([(2, 1)], reset_generation=2)
    kept = keys[-(limit - 1):] if limit > 1 else []
    assert reader._delivered_action_events == {*kept, (2, 1)}
    assert reader._action_event_was_delivered((2, 1), 2)
    assert not reader._action_event_was_delivered((2, 1), 1)
    reader.reset_action_event_delivery()
    assert not reader._action_event_was_delivered((2, 1), 2)


@given(cut=st.integers(0, 4), through=st.integers(1, 5))
@example(cut=1, through=3)
def test_detached_story_restored_before_new_rows_respects_source_interval(cut, through):
    reader = BridgeClient()
    rows = [dict(type="narration", _source_id="peer", _source_seq=i, _seq=i, text="Repeated")
            for i in range(1, 6)]
    other = dict(rows[0], _seq=6, _source_id="other")
    reader._hold_events(rows[:cut])
    held = reader._take_held_events()
    reader._hold_events([other, *rows[cut:]], chronological=True)
    reader._restore_held_events(held)
    assert reader._claim_prefetched_action_events(
        2, source_id="peer", source_after=cut, source_through=through) == rows[cut:through]
    assert reader._take_held_events() == rows[:cut] + rows[max(cut, through):] + [other]


@given(action=st.integers(1, 3), seq=st.integers(1, 5))
@example(action=1, seq=1)
def test_held_and_receipt_copies_share_the_live_key(action, seq):
    reader = BridgeClient()
    first = dict(type="dialogue", action_id=action, _seq=seq, text="Echo")
    second = dict(first, _seq=seq + 1)
    reader._hold_events([first])
    assert drain(reader, [first, second], action=action, timeout=0) == [first, second]
    assert not reader._take_held_events()
    assert not drain(reader, [first, second], action=action, timeout=0)
