"""Executable specification for cross-lane occurrence & receipt delivery ownership.

Contracts covered (consolidating ``test_delivery_ownership.py``,
``test_receipt_ownership_properties.py``, and ``test_story_order_rule.py``):

- D1 (Held prefetch queue): ``_hold_events`` appends observed rows without booking
  delivery; ``chronological=True`` stably orders by ``_event_seq`` without text dedup.
- D2 (Detach/restore): ``_take_held_events`` transfers pending rows; ``_restore_held_events``
  prepends them ahead of rows observed while detached.
- D3 (Selective retention & lifecycle clear): ``retain_held_events`` filters in place;
  ``_clear_held_events`` empties held rows without altering occurrence ownership.
- D4 (Action-scoped prefetch transfer): ``_claim_prefetched_action_events`` refuses
  non-positive ``action_id`` unless ``include_unowned=True``, stops at the first
  foreign action boundary (``> action_id``, or ``!= action_id`` when ``include_unowned``
  is False), drains predecessors + unowned rows when ``include_unowned=True``, and
  claims unattributed visible story inside a proven ``(source_after, source_through]``
  interval for matching ``_source_id``.
- D5 (Atomic visible-prefix rescue): ``claim_prefetched_visible_prefix(before_seq)``
  returns ``([], False)`` for invalid/non-positive ``before_seq``; inspects all held
  rows with ``0 < _seq < before_seq`` (even if unordered rows with ``_seq >= before_seq``
  sit ahead of them); steps over ``_PREFETCH_BOOKKEEPING_EVENT_TYPES``; atomically
  fences ``([], True)`` without consuming anything on malformed rows, ``_seq <= 0``,
  ``_DECISION_EVENT_TYPES``, unclassified types, or foreign ``action_id`` when
  ``action_scoped=True``; books only positive ``action_id`` keys in the ledger.
- D6 (Cross-lane occurrence ledger): ``claim_undelivered_action_events`` claims each
  positive ``(action_id, _seq)`` once per active generation while passing unattributed
  or non-positive coordinates through; queries for ``generation < current`` match any
  retained generation, while ``generation >= current`` requires exact generation match;
  historical pair-only ``_delivered_action_events`` seeds adopt the queried generation.
- D7 (Monotonic reset generation & bounded retention): ``_observe_action_delivery_generation``
  stamps ``None``-generation entries on first observation, ignores non-increasing or
  invalid generations, and retires entries ``< generation`` (and ``None``) on a strictly
  newer generation; ``_MAX_DELIVERED_ACTION_EVENTS`` evicts oldest ``(None->-1, gen, act, seq)``.
- D8 (CLI checkpoint & retired receipt positions): CLI persistence drops ``seq == 0``
  (unpositioned corrections) and malformed rows while preserving positive live ``_seq``
  and negative retired outbox positions ``-1 - _source_seq`` (so ``_source_seq == 0``
  survives CLI restarts); only new/changed unpositioned receipts extend ``min_wait``.
- D9 (Story-order equivalence & queue encapsulation): ``row_shown_in_story_order``
  matches ``format_wait_text(build_wait_data(...))`` and no transport/handler module
  mutates ``_prefetched_events`` directly outside ``ActionDeliveryOwnership``.
"""
from __future__ import annotations

import ast
import importlib
import inspect
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from vnflight import cli, client as client_module
from vnflight.client import BridgeClient
from vnflight.delivery_ownership import (
    ActionDeliveryOwnership,
    _DECISION_EVENT_TYPES,
    _PREFETCH_BOOKKEEPING_EVENT_TYPES,
    _VISIBLE_STORY_EVENT_TYPES,
    _event_seq,
    retired_receipt_delivery_key,
    row_shown_in_story_order,
)
from vnflight.format import ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES, build_wait_data, format_wait_text


class Ledger(ActionDeliveryOwnership):
    def __init__(self, max_events: int = 4096) -> None:
        self._delivered_action_events: set[tuple[int, int]] = set()
        self._delivered_action_event_ownership: set[tuple[int | None, int, int]] = set()
        self._action_delivery_reset_generation: int | None = None
        self._prefetched_events: list[dict] = []
        self._MAX_DELIVERED_ACTION_EVENTS = max_events


# ---------------------------------------------------------------------------
# Reference model for RuleBasedStateMachine (D1 - D8)
# ---------------------------------------------------------------------------


def _int_or_zero(value: object) -> int:
    try:
        return int(value or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


class ReferenceOwnershipModel:
    """Independent spec model for ActionDeliveryOwnership + CLI checkpoints."""

    def __init__(self, cap: int = 6) -> None:
        self.cap = cap
        self.held: list[dict] = []
        self.ownership: set[tuple[int | None, int, int]] = set()
        self.pairs: set[tuple[int, int]] = set()
        self.gen: int | None = None

    def _eff_gen(self, reset_generation: object = None) -> int | None:
        raw = self.gen if reset_generation is None else reset_generation
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _trim(self) -> None:
        overflow = len(self.ownership) - self.cap
        if overflow > 0:
            ordered = sorted(
                self.ownership,
                key=lambda item: (-1 if item[0] is None else item[0], item[1], item[2]),
            )
            for item in ordered[:overflow]:
                self.ownership.discard(item)
        self.pairs = {(a, s) for _g, a, s in self.ownership}

    def was_delivered(self, key: tuple[int, int], reset_generation: object = None) -> bool:
        g = self._eff_gen(reset_generation)
        if (g, key[0], key[1]) in self.ownership:
            return True
        if g is not None and self.gen is not None and g < self.gen:
            if any(a == key[0] and s == key[1] for _og, a, s in self.ownership):
                return True
        if key in self.pairs and not any(a == key[0] and s == key[1] for _og, a, s in self.ownership):
            owned_pairs = {(a, s) for _og, a, s in self.ownership}
            self.ownership.update((g, a, s) for a, s in self.pairs if (a, s) not in owned_pairs)
            self._trim()
            return True
        return False

    def record(self, keys: list[tuple[int, int]], reset_generation: object = None) -> None:
        g = self._eff_gen(reset_generation)
        for k in keys:
            self.pairs.add(k)
            self.ownership.add((g, k[0], k[1]))
        self._trim()

    def hold(self, events: list[dict], chronological: bool = False) -> None:
        self.held = list(self.held) + list(events)
        if chronological:
            self.held.sort(key=_event_seq)

    def claim_action(
        self,
        action_id: object,
        *,
        include_unowned: bool = False,
        source_id: str | None = None,
        source_after: int | None = None,
        source_through: int | None = None,
    ) -> list[dict]:
        owned = _int_or_zero(action_id)
        if owned <= 0 and not include_unowned:
            return []
        claimed, remaining = [], []
        fenced = False
        for ev in self.held:
            ea = _int_or_zero(ev.get("action_id", 0)) if isinstance(ev, dict) else 0
            in_interval = (
                ea == 0
                and bool(source_id)
                and type(source_after) is int
                and type(source_through) is int
                and isinstance(ev, dict)
                and ev.get("type") in _VISIBLE_STORY_EVENT_TYPES
                and ev.get("_source_id") == source_id
                and type(ev.get("_source_seq")) is int
                and source_after < ev["_source_seq"] <= source_through
            )
            is_pred = bool(include_unowned and 0 < ea < owned)
            is_foreign = bool(ea and ea != owned and not is_pred)
            if fenced or is_foreign:
                fenced = True
                remaining.append(ev)
            elif (include_unowned and ea == 0) or is_pred or ea == owned or in_interval:
                claimed.append(ev)
            else:
                remaining.append(ev)
        self.held = remaining
        return claimed

    def claim_visible_prefix(
        self,
        before_seq: object,
        *,
        ordinary_action_id: object = None,
        action_scoped: bool = False,
    ) -> tuple[list[dict], bool]:
        try:
            upper = int(before_seq or 0)
        except (TypeError, ValueError):
            return [], False
        if upper <= 0:
            return [], False
        allowed = _int_or_zero(ordinary_action_id)
        idxs: list[int] = []
        for idx, ev in enumerate(self.held):
            if not isinstance(ev, dict):
                return [], True
            try:
                seq = int(ev.get("_seq", 0) or 0)
                ea = int(ev.get("action_id", 0) or 0)
            except (TypeError, ValueError):
                return [], True
            if seq <= 0:
                return [], True
            if seq >= upper:
                continue
            et = ev.get("type")
            if et in _PREFETCH_BOOKKEEPING_EVENT_TYPES:
                continue
            if et in _DECISION_EVENT_TYPES or et not in _VISIBLE_STORY_EVENT_TYPES:
                return [], True
            if ea and action_scoped and ea != allowed:
                return [], True
            idxs.append(idx)
        claimed = [self.held[i] for i in idxs]
        idx_set = set(idxs)
        self.held = [ev for i, ev in enumerate(self.held) if i not in idx_set]
        keys = [(int(ev.get("action_id", 0) or 0), int(ev["_seq"])) for ev in claimed if int(ev.get("action_id", 0) or 0) > 0]
        self.record(keys)
        claimed.sort(key=_event_seq)
        return claimed, False

    def claim_undelivered(self, events: list[dict], reset_generation: object = None) -> list[dict]:
        claimed, keys = [], []
        for ev in events:
            if isinstance(ev, dict):
                k = (_int_or_zero(ev.get("action_id", 0)), _int_or_zero(ev.get("_seq", 0)))
            else:
                k = (0, 0)
            if k[0] > 0 and k[1] > 0:
                if self.was_delivered(k, reset_generation=reset_generation):
                    continue
                keys.append(k)
            claimed.append(ev)
        self.record(keys, reset_generation=reset_generation)
        return claimed

    def observe_generation(self, reset_generation: object) -> None:
        try:
            g = int(reset_generation)
        except (TypeError, ValueError):
            return
        if self.gen is None:
            self.ownership = {(g if og is None else og, a, s) for og, a, s in self.ownership}
            self.gen = g
            return
        if g <= self.gen:
            return
        self.gen = g
        self.ownership = {item for item in self.ownership if item[0] is not None and item[0] >= g}
        self.pairs = {(a, s) for _og, a, s in self.ownership}

    def reset(self) -> None:
        self.ownership.clear()
        self.pairs.clear()
        self.gen = None

    def cli_restart(self) -> None:
        kept = {(g, a, s) for g, a, s in self.ownership if a > 0 and s != 0}
        fresh = ReferenceOwnershipModel(cap=self.cap)
        if kept:
            fresh.ownership = kept
            fresh.pairs = {(a, s) for _g, a, s in kept}
            fresh.gen = self.gen
        self.ownership = fresh.ownership
        self.pairs = fresh.pairs
        self.gen = fresh.gen
        self.held = []


_EVENT_TYPES = [
    "narration", "dialogue", "auto_skipped", "screen_text",
    "command_result", "stats_update", "game_state",
    "choice_request", "input_request", "progress_change",
]

_EVENT_ST = st.fixed_dictionaries({
    "type": st.sampled_from(_EVENT_TYPES),
    "_seq": st.integers(0, 12),
    "action_id": st.integers(0, 4),
    "_source_id": st.sampled_from(["s1", "s2", ""]),
    "_source_seq": st.one_of(st.none(), st.integers(0, 6)),
    "text": st.sampled_from(["Alpha", "Beta"]),
})


class DeliveryOwnershipStateMachine(RuleBasedStateMachine):
    """Stateful model check across all ActionDeliveryOwnership + CLI transitions."""

    def __init__(self) -> None:
        super().__init__()
        self.sut = Ledger(max_events=6)
        self.ref = ReferenceOwnershipModel(cap=6)

    @initialize(cap=st.integers(2, 8))
    def init_cap(self, cap: int) -> None:
        self.sut = Ledger(max_events=cap)
        self.ref = ReferenceOwnershipModel(cap=cap)

    @rule(events=st.lists(_EVENT_ST, max_size=5), chronological=st.booleans())
    def hold(self, events: list[dict], chronological: bool) -> None:
        self.sut._hold_events([dict(e) for e in events], chronological=chronological)
        self.ref.hold([dict(e) for e in events], chronological=chronological)

    @rule(interleaved=st.lists(_EVENT_ST, max_size=3))
    def detach_and_restore(self, interleaved: list[dict]) -> None:
        taken_sut = self.sut._take_held_events()
        taken_ref = list(self.ref.held)
        self.ref.held = []
        assert taken_sut == taken_ref
        self.sut._hold_events([dict(e) for e in interleaved])
        self.ref.hold([dict(e) for e in interleaved])
        self.sut._restore_held_events(taken_sut)
        self.ref.held = taken_ref + self.ref.held

    @rule(min_seq=st.integers(1, 8))
    def retain_above(self, min_seq: int) -> None:
        pred = lambda e: _event_seq(e) >= min_seq
        self.sut.retain_held_events(pred)
        self.ref.held = [e for e in self.ref.held if pred(e)]

    @rule()
    def clear_held(self) -> None:
        self.sut._clear_held_events()
        self.ref.held = []

    @rule(
        action_id=st.one_of(st.integers(-1, 4), st.none(), st.just("bad")),
        include_unowned=st.booleans(),
        source_id=st.sampled_from([None, "", "s1"]),
        after=st.integers(0, 3),
        through=st.integers(1, 5),
    )
    def claim_prefetched_action(self, action_id, include_unowned, source_id, after, through) -> None:
        got = self.sut._claim_prefetched_action_events(
            action_id,
            include_unowned=include_unowned,
            source_id=source_id,
            source_after=after,
            source_through=through,
        )
        exp = self.ref.claim_action(
            action_id,
            include_unowned=include_unowned,
            source_id=source_id,
            source_after=after,
            source_through=through,
        )
        assert got == exp

    @rule(
        before_seq=st.one_of(st.integers(-1, 14), st.none(), st.just("bad")),
        ordinary_action_id=st.one_of(st.none(), st.integers(0, 3), st.just("bad")),
        action_scoped=st.booleans(),
    )
    def claim_visible_prefix(self, before_seq, ordinary_action_id, action_scoped) -> None:
        got = self.sut.claim_prefetched_visible_prefix(
            before_seq, ordinary_action_id=ordinary_action_id, action_scoped=action_scoped,
        )
        exp = self.ref.claim_visible_prefix(
            before_seq, ordinary_action_id=ordinary_action_id, action_scoped=action_scoped,
        )
        assert got == exp

    @rule(
        events=st.lists(_EVENT_ST, max_size=5),
        gen=st.one_of(st.none(), st.integers(1, 5), st.just("bad")),
    )
    def claim_undelivered(self, events: list[dict], gen) -> None:
        got = self.sut.claim_undelivered_action_events([dict(e) for e in events], reset_generation=gen)
        exp = self.ref.claim_undelivered([dict(e) for e in events], reset_generation=gen)
        assert got == exp

    @rule(gen=st.one_of(st.integers(1, 5), st.none(), st.just("bad")))
    def observe_generation(self, gen) -> None:
        self.sut._observe_action_delivery_generation(gen)
        self.ref.observe_generation(gen)

    @rule()
    def reset_delivery(self) -> None:
        self.sut.reset_action_event_delivery()
        self.ref.reset()

    @rule()
    def cli_checkpoint_roundtrip(self) -> None:
        slots: dict[str, dict] = {}
        store = SimpleNamespace(
            set_delivered_action_events=slots.__setitem__,
            get_delivered_action_events=slots.__getitem__,
        )
        cli._persist_delivered_ledger(self.sut, store, "slot")
        raw = json.loads(json.dumps(slots["slot"]))
        assert all(row[2] != 0 for row in raw["ownership"])
        raw["ownership"].extend([[1, 2, 0], ["malformed"], [1, 0, 5]])
        slots["slot"] = raw
        fresh = Ledger(max_events=self.ref.cap)
        cli._restore_delivered_ledger(fresh, store, "slot")
        self.sut = fresh
        self.ref.cli_restart()

    @invariant()
    def state_matches_reference(self) -> None:
        assert self.sut._prefetched_events == self.ref.held
        assert self.sut._action_delivery_generation() == self.ref.gen
        assert self.sut._delivered_action_event_ownership == self.ref.ownership
        assert self.sut._delivered_action_events == self.ref.pairs
        assert len(self.sut._delivered_action_event_ownership) <= self.ref.cap


# ---------------------------------------------------------------------------
# Targeted boundary & mutant-pinning contract tests (D1 - D9)
# ---------------------------------------------------------------------------


def test_d1_d4_event_seq_and_prefetched_action_boundaries():
    assert _event_seq(None) == 0
    assert _event_seq("not-a-dict") == 0
    assert _event_seq({"_seq": "bad"}) == 0
    assert _event_seq({"_seq": "7"}) == 7

    ledger = Ledger()
    unowned = {"type": "narration", "_seq": 1}
    owned_1 = {"type": "dialogue", "_seq": 2, "action_id": 1}
    owned_2 = {"type": "dialogue", "_seq": 3, "action_id": 2}
    owned_3 = {"type": "dialogue", "_seq": 4, "action_id": 3}
    malformed_owner = {"type": "narration", "_seq": 5, "action_id": "bad"}
    ledger._hold_events([unowned, owned_1, owned_2, owned_3, malformed_owner])

    # Non-positive or invalid action_id without include_unowned claims nothing.
    assert ledger._claim_prefetched_action_events(0) == []
    assert ledger._claim_prefetched_action_events(-1) == []
    assert ledger._claim_prefetched_action_events("bad") == []
    # With include_unowned=True and action_id=0, unowned rows before the first foreign owner claim.
    assert ledger._claim_prefetched_action_events(0, include_unowned=True) == [unowned]
    # Explicit action=2 is fenced by predecessor owned_1, while automatic wait drains predecessor.
    assert ledger._claim_prefetched_action_events(2, include_unowned=False) == []
    assert ledger._claim_prefetched_action_events(2, include_unowned=True) == [owned_1, owned_2]
    assert ledger._prefetched_events == [owned_3, malformed_owner]

    # Source-interval rules: only unattributed (action_id==0) visible story from matching source_id
    # with strict int bounds source_after < _source_seq <= source_through is claimed.
    src_ledger = Ledger()
    s_before = {"type": "narration", "_seq": 1, "_source_id": "s1", "_source_seq": 1}
    s_in_2 = {"type": "narration", "_seq": 2, "_source_id": "s1", "_source_seq": 2}
    s_in_3 = {"type": "dialogue", "_seq": 3, "_source_id": "s1", "_source_seq": 3}
    s_after = {"type": "narration", "_seq": 4, "_source_id": "s1", "_source_seq": 4}
    s_other_src = {"type": "narration", "_seq": 5, "_source_id": "s2", "_source_seq": 2}
    s_non_story = {"type": "command_result", "_seq": 6, "_source_id": "s1", "_source_seq": 2}
    s_bool_seq = {"type": "narration", "_seq": 7, "_source_id": "s1", "_source_seq": True}
    s_plain_unowned = {"type": "narration", "_seq": 8}
    src_ledger._hold_events([s_before, s_in_2, s_in_3, s_after, s_other_src, s_non_story, s_bool_seq, s_plain_unowned])
    # Bool bounds are rejected (type is int required).
    assert src_ledger._claim_prefetched_action_events(2, source_id="s1", source_after=True, source_through=3) == []
    assert src_ledger._claim_prefetched_action_events(2, source_id="s1", source_after=1, source_through=True) == []
    assert src_ledger._claim_prefetched_action_events(2, include_unowned=False) == []
    assert src_ledger._claim_prefetched_action_events(
        2, include_unowned=False, source_id="s1", source_after=1, source_through=3
    ) == [s_in_2, s_in_3]
    assert src_ledger._prefetched_events == [
        s_before, s_after, s_other_src, s_non_story, s_bool_seq, s_plain_unowned
    ]


def test_d5_visible_prefix_fences_malformed_unordered_and_scoped_rows():
    # Invalid and non-positive upper bounds return ([], False) without inspecting malformed rows.
    ledger = Ledger()
    row = {"type": "narration", "_seq": 1, "action_id": 0}
    ledger._hold_events(["malformed", row])
    assert ledger.claim_prefetched_visible_prefix("bad") == ([], False)
    assert ledger.claim_prefetched_visible_prefix(0) == ([], False)
    assert ledger.claim_prefetched_visible_prefix(-5) == ([], False)
    assert ledger._prefetched_events == ["malformed", row]

    # Decision row < before_seq atomically fences ([], True); row at _seq == before_seq is NOT claimed.
    dec_probe = Ledger()
    v1 = {"type": "narration", "_seq": 2}
    dec = {"type": "choice_request", "_seq": 4}
    dec_probe._hold_events([v1, dec])
    assert dec_probe.claim_prefetched_visible_prefix(6) == ([], True)
    assert dec_probe._prefetched_events == [v1, dec]

    eq_probe = Ledger()
    at_bound = {"type": "narration", "_seq": 6}
    below_bound = {"type": "narration", "_seq": 5}
    eq_probe._hold_events([below_bound, at_bound])
    assert eq_probe.claim_prefetched_visible_prefix(6) == ([below_bound], False)
    assert eq_probe._prefetched_events == [at_bound]

    # Malformed rows (non-dict, bad _seq, _seq <= 0) conservatively fence ([], True).
    for bad in ("raw", {"type": "narration", "_seq": "bad"}, {"type": "narration", "_seq": 0}, {"type": "narration", "_seq": -1}):
        probe = Ledger()
        probe._hold_events([bad, {"type": "narration", "_seq": 2}])
        assert probe.claim_prefetched_visible_prefix(10) == ([], True)
        assert len(probe._prefetched_events) == 2

    # Unsorted held rows: an early row with _seq >= before_seq must be skipped (continue, NOT break!)
    # so a following row with _seq < before_seq is still claimed; action_id=0 is never booked in ledger.
    unsorted = Ledger()
    later = {"type": "narration", "_seq": 9, "action_id": 1}
    bookkeeping = {"type": "command_result", "_seq": 2, "action_id": 1}
    earlier_unowned = {"type": "narration", "_seq": 3, "action_id": 0}
    earlier_owned = {"type": "dialogue", "_seq": 4, "action_id": 2}
    unsorted._hold_events([later, bookkeeping, earlier_unowned, earlier_owned])
    # Foreign action_id=2 fences when action_scoped=True for ordinary_action_id=1 (or None/invalid).
    assert unsorted.claim_prefetched_visible_prefix(6, ordinary_action_id=1, action_scoped=True) == ([], True)
    assert unsorted.claim_prefetched_visible_prefix(6, ordinary_action_id=None, action_scoped=True) == ([], True)
    assert unsorted.claim_prefetched_visible_prefix(6, ordinary_action_id="bad", action_scoped=True) == ([], True)
    # Matching ordinary_action_id=2 claims both visible rows < 6, leaves later + bookkeeping parked,
    # and books ONLY positive action_id=2 (never action_id=0).
    claimed, blocked = unsorted.claim_prefetched_visible_prefix(6, ordinary_action_id=2, action_scoped=True)
    assert (claimed, blocked) == ([earlier_unowned, earlier_owned], False)
    assert unsorted._prefetched_events == [later, bookkeeping]
    assert unsorted._delivered_action_events == {(2, 4)}


def test_d6_d7_generation_comparisons_legacy_pair_seed_and_eviction_order():
    # Legacy pair-only seeding on _delivered_action_events migrates to current generation
    # without overwriting pairs already present in _delivered_action_event_ownership.
    ledger = Ledger(max_events=3)
    ledger._observe_action_delivery_generation(2)
    ledger._record_delivered_action_events([(1, 10)], reset_generation=1)
    ledger._delivered_action_events.update({(1, 10), (2, 20), (3, 30)})
    assert ledger._action_event_was_delivered((2, 20)) is True
    # (1, 10) kept its original generation 1 rather than duplicating into generation 2,
    # while (2, 20) and (3, 30) adopted generation 2.
    assert (1, 1, 10) in ledger._delivered_action_event_ownership
    assert (2, 1, 10) not in ledger._delivered_action_event_ownership
    assert (2, 2, 20) in ledger._delivered_action_event_ownership

    # Generation < current matches BOTH action_id AND seq; partial coordinate matches are False.
    gcheck = Ledger()
    gcheck._observe_action_delivery_generation(2)
    gcheck._record_delivered_action_events([(5, 50)], reset_generation=3)
    assert gcheck._action_event_was_delivered((5, 50), reset_generation=2) is False
    assert gcheck._action_event_was_delivered((5, 50), reset_generation=1) is True
    assert gcheck._action_event_was_delivered((5, 99), reset_generation=1) is False
    assert gcheck._action_event_was_delivered((99, 50), reset_generation=1) is False
    assert gcheck._action_event_was_delivered((5, 50), reset_generation=3) is True

    # Legacy pair-seed migration checks BOTH action_id AND seq before skipping migration.
    pair_partial = Ledger()
    pair_partial._observe_action_delivery_generation(2)
    pair_partial._record_delivered_action_events([(5, 50)], reset_generation=2)
    pair_partial._delivered_action_events.add((5, 99))
    assert pair_partial._action_event_was_delivered((5, 99), reset_generation=2) is True

    # First _observe_action_delivery_generation stamps None entries without overwriting non-None ones.
    first_gen = Ledger()
    first_gen._delivered_action_event_ownership = {(None, 1, 10), (1, 2, 20)}
    first_gen._observe_action_delivery_generation(2)
    assert first_gen._delivered_action_event_ownership == {(2, 1, 10), (1, 2, 20)}

    # _observe_action_delivery_generation: equal generation is a strict no-op (does not prune gen 1),
    # whereas advancing to 3 drops None and < 3 while keeping >= 3.
    gcheck._record_delivered_action_events([(1, 11)], reset_generation=1)
    gcheck._delivered_action_event_ownership.add((None, 9, 99))
    gcheck._observe_action_delivery_generation("invalid")
    gcheck._observe_action_delivery_generation(2)
    assert (1, 1, 11) in gcheck._delivered_action_event_ownership
    gcheck._observe_action_delivery_generation(3)
    assert gcheck._delivered_action_event_ownership == {(3, 5, 50)}
    assert gcheck._delivered_action_events == {(5, 50)}

    # Eviction ordering: None-generation sorts before generation 0/1 (-1 key).
    trim = Ledger(max_events=2)
    trim._delivered_action_event_ownership = {(None, 9, 9), (0, 1, 1), (1, 1, 1)}
    trim._trim_action_event_delivery_ownership()
    assert trim._delivered_action_event_ownership == {(0, 1, 1), (1, 1, 1)}

    # claim_undelivered_action_events skips already-delivered rows (continue, NOT break!)
    # and still claims subsequent undelivered rows; non-positive coordinates pass through unbooked.
    passthrough = Ledger()
    d1 = {"action_id": 1, "_seq": 10, "text": "D1"}
    d2 = {"action_id": 1, "_seq": 11, "text": "D2"}
    passthrough._record_delivered_action_events([(1, 10)])
    assert passthrough.claim_undelivered_action_events([d1, d2]) == [d2]
    passthrough.reset_action_event_delivery()
    zero_act = {"action_id": 0, "_seq": 5, "text": "A"}
    zero_seq = {"action_id": 2, "_seq": 0, "text": "B"}
    bad_ev = "not-a-dict"
    assert passthrough.claim_undelivered_action_events([zero_act, zero_seq, bad_ev]) == [zero_act, zero_seq, bad_ev]
    assert passthrough.claim_undelivered_action_events([zero_act, zero_seq]) == [zero_act, zero_seq]
    assert passthrough._delivered_action_events == set()


# ---------------------------------------------------------------------------
# D8: BridgeClient._wait_action_transaction receipt positions & CLI restart
# ---------------------------------------------------------------------------


def _cli_restart_client(reader: BridgeClient, extra=()) -> BridgeClient:
    slots: dict[str, dict] = {}
    storage = SimpleNamespace(
        set_delivered_action_events=slots.__setitem__,
        get_delivered_action_events=slots.__getitem__,
    )
    cli._persist_delivered_ledger(reader, storage, "slot")
    payload = slots["slot"] = json.loads(json.dumps(slots["slot"]))
    assert all(seq != 0 for _, _, seq in payload["ownership"])
    payload["ownership"][:0] = extra
    fresh = BridgeClient()
    cli._restore_delivered_ledger(fresh, storage, "slot")
    return fresh


def _drain_transaction(reader: BridgeClient, rows, *, generation=1, action=2, cursor=0, **kwargs):
    nonce = f"n-{action}"

    def get(path, *, params, **_):
        assert path == "/transaction" and params["action_nonce"] == nonce
        if "ack" in params:
            return 200, {}
        page = rows() if callable(rows) else rows
        return 200, dict(transaction=dict(
            action_id=action,
            action_nonce=nonce,
            transaction_state="settled",
            reset_generation=generation,
            delivery_cursor=cursor,
            delivery_end=cursor + len(page),
            events=page,
        ))

    reader._get = get
    return reader._wait_action_transaction(nonce, **kwargs).events


@pytest.mark.parametrize("fail_first_ack", [False, True])
def test_zero_wait_drains_settled_act_and_publishes_successor_once(tmp_path, monkeypatch, fail_first_ack):
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight.handlers import HandlerContext, handle_tool

    manager, client, shim, *_ = _inmem_bridge_client(tmp_path)
    game = manager.get(client.credential.binding.slot_id)
    ctx = HandlerContext(client, output_format="json")
    try:
        monkeypatch.setattr(game, "_ACTION_SETTLE_GRACE", 0)
        assert shim("POST", "request", dict(type="choice_request", id="q1", choices=["Open", "Leave"]))[0] == 200
        handle_tool(ctx, "wait", {"timeout": 0.4})
        assert client.last_request_id == "q1"
        receipt = handle_tool(ctx, "act", dict(target="1", wait=False, action_nonce="act1"))
        assert receipt["transaction_state"] == "accepted"
        assert game.consume_command()["nonce"] == "act1"
        assert shim("POST", "event", dict(type="command_result", command="act", nonce="act1",
                                          success=True, execution_applied=True, resolved_as="choice"))[0] == 200
        assert shim("POST", "event", dict(type="narration", text="The door opens."))[0] == 200
        assert shim("POST", "request", dict(type="choice_request", id="q2", choices=["Enter", "Back"]))[0] == 200
        assert game.get_action_transaction("act1")["transaction_state"] == "settled"
        get = client._get
        reads = []

        def watch_receipt(path, params=None, **kwargs):
            if path == "/transaction":
                reads.append("ack" if "ack" in params else "lookup")
                if fail_first_ack and reads == ["lookup", "ack"]:
                    return 503, {}
            return get(path, params=params, **kwargs)

        monkeypatch.setattr(client, "_get", watch_receipt)
        first = handle_tool(ctx, "wait", {"timeout": 0})
        assert first["transaction_state"] == "settled"
        assert [row["text"] for row in first["story"]] == ["The door opens."]
        assert reads == ["lookup", "ack"]
        if fail_first_ack:
            assert "act1" in client._active_action_nonces
            assert not handle_tool(ctx, "wait", {"timeout": 0}).get("story")
            assert reads == ["lookup", "ack"] * 2
        assert client.cursor == 4 and client.last_request_id == "q2"
        assert not client._active_action_nonces
        assert not game.get_action_transaction("act1")["events"]
        for _ in range(2):
            assert not handle_tool(ctx, "wait", {"timeout": 0}).get("story")
    finally:
        game._durability.close()


class _DrainClock:
    now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now += seconds


@given(
    sequence=st.lists(
        st.one_of(st.none(), st.booleans(), st.integers(-1, 4), st.just("0")),
        min_size=1,
        max_size=12,
    ),
    action=st.integers(1, 4),
)
@example([0, 0, 1, 1, None, None], 2)
@example([50, 50, 51, 51], 1)
@example([None, 0, False, -1, "0", True, 1], 2)
def test_d8_command_positions_across_cli_restarts(sequence, action):
    reader = BridgeClient()
    owned: set[int] = set()
    for pos in sequence:
        row = dict(type="command_result", command="act", action_id=action, success=True)
        if pos is not None:
            row["_source_seq"] = pos
        positioned = type(pos) is int and pos >= 0
        expected = [] if positioned and pos in owned else [row]
        assert _drain_transaction(reader, [row], action=action, timeout=0) == expected
        if positioned:
            owned.add(pos)
        reader = _cli_restart_client(reader)
        live = dict(row, _seq=len(owned) + 1)
        if expected and positioned:
            assert reader.claim_undelivered_action_events([live], reset_generation=1) == [live]


@given(cursor=st.integers(0, 6), correction=st.sampled_from(["append", "replace", "repeat"]))
@example(cursor=0, correction="append")
@example(cursor=3, correction="replace")
@example(cursor=3, correction="repeat")
def test_d8_only_new_unpositioned_receipts_extend_one_drain(cursor, correction):
    clock = _DrainClock()
    reader = BridgeClient()
    receipt = dict(type="command_result", action_id=2, command="act", success=True)
    changed = dict(receipt, success=False)
    final = {"append": [receipt, changed], "replace": [changed], "repeat": [receipt, receipt]}[correction]

    def rows():
        return [receipt] if clock.now < 0.2 else final

    with patch.object(client_module, "time", clock):
        delivered = _drain_transaction(reader, rows, cursor=cursor, timeout=3, min_wait=0.5)
    assert delivered == ([receipt, changed] if correction == "replace" else final)
    assert 0.5 <= clock.now < 3
    assert not reader._delivered_action_events
    assert _drain_transaction(reader, [receipt], cursor=cursor, timeout=0) == [receipt]


def test_d8_held_and_receipt_copies_share_the_live_key():
    reader = BridgeClient()
    first = dict(type="dialogue", action_id=2, _seq=4, text="Echo")
    second = dict(first, _seq=5)
    reader._hold_events([first])
    assert _drain_transaction(reader, [first, second], action=2, timeout=0) == [first, second]
    assert not reader._take_held_events()
    assert not _drain_transaction(reader, [first, second], action=2, timeout=0)

    # Direct checks on retired_receipt_delivery_key and restore_delivered_ledger edge cases.
    assert retired_receipt_delivery_key(None) is None
    assert retired_receipt_delivery_key({"action_id": 0, "_source_seq": 0}) is None
    assert retired_receipt_delivery_key({"action_id": -1, "_source_seq": 0}) is None
    assert retired_receipt_delivery_key({"action_id": 2, "_source_seq": -1}) is None
    assert retired_receipt_delivery_key({"action_id": 2, "_source_seq": True}) is None
    assert retired_receipt_delivery_key({"action_id": 2, "_source_seq": "0"}) is None
    assert retired_receipt_delivery_key({"action_id": 2, "_source_seq": 0}) == (2, -1)
    assert retired_receipt_delivery_key({"action_id": 3, "_source_seq": 4}) == (3, -5)

    bare = ActionDeliveryOwnership()
    bare.restore_delivered_ledger("not-a-dict")
    bare.restore_delivered_ledger({"ownership": [[1, 0, 5], [1, 2, 0], ["bad"]], "reset_generation": 9})
    assert not hasattr(bare, "_action_delivery_reset_generation")
    bare.restore_delivered_ledger({"ownership": ["bad", [None, 2, -1], [2, 3, 7]], "reset_generation": "bad"})
    assert bare._delivered_action_events == {(2, -1), (3, 7)}
    assert bare.delivered_ledger_checkpoint() == {
        "reset_generation": None,
        "ownership": [[None, 2, -1], [2, 3, 7]],
    }
    bare.restore_delivered_ledger({"ownership": [[4, 3, 7]], "reset_generation": 4})
    assert bare._action_delivery_generation() == 4
    bare.restore_delivered_ledger({"ownership": [[4, 3, 7]], "reset_generation": None})
    assert bare._action_delivery_generation() == 4


# ---------------------------------------------------------------------------
# D9: Story-order equivalence & architectural encapsulation guards
# ---------------------------------------------------------------------------


_STORY_ORDER_SAMPLES = [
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


@pytest.mark.parametrize("row", _STORY_ORDER_SAMPLES, ids=lambda r: f"{r['type']}-{len(r)}")
def test_d9_row_shown_in_story_order_matches_wait_renderer(row):
    stamped = dict(row, _seq=7)
    rendered = format_wait_text(build_wait_data([dict(stamped)], None, False), fmt="text")
    data_only = {"controls", "lifecycle", "endings", "command_results", "delivery_gaps"}
    shown = any(
        value and not (key == "text" and value == "(no new events)")
        for key, value in rendered.items()
        if not key.startswith("_") and key not in data_only
    )
    assert row_shown_in_story_order(stamped) is shown


def test_d9_row_shown_in_story_order_special_channels():
    assert row_shown_in_story_order(dict(type="screen_content", passive_overlay_delta=["A toast."]))
    assert not row_shown_in_story_order(dict(type="screen_content", texts=["Menu"]))
    assert not row_shown_in_story_order(dict(type="choice_request", id="x"))
    assert row_shown_in_story_order(dict(type="some_future_row", text="?"))


def test_d9_subclass_override_duck_typed_restore_and_queue_encapsulation():
    class RefusingLedger(Ledger):
        def _action_event_was_delivered(self, key, reset_generation=None):
            return True

    assert RefusingLedger().claim_undelivered_action_events([{"action_id": 1, "_seq": 10}]) == []

    from vnflight.settle import restore_prefetched_events
    duck = SimpleNamespace(_prefetched_events=[{"_seq": 20}])
    restore_prefetched_events(duck, [{"_seq": 10}])
    assert duck._prefetched_events == [{"_seq": 10}, {"_seq": 20}]

    for module_name in ("client", "cli", "settle", "overlay_presentation"):
        tree = ast.parse(inspect.getsource(importlib.import_module("vnflight." + module_name)))
        writes = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and node.attr == "_prefetched_events"
            and isinstance(node.ctx, ast.Store)
        ]
        assert len(writes) == (1 if module_name == "client" else 0), module_name
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                target = node.func.value
                assert not (
                    isinstance(target, ast.Attribute)
                    and target.attr == "_prefetched_events"
                    and node.func.attr in {"append", "extend", "clear", "pop", "remove", "sort"}
                ), module_name


# ---------------------------------------------------------------------------
# D10: Strict tuple validation & install_delivered_ownership (MCP reader seam)
# ---------------------------------------------------------------------------


def test_d10_validate_ownership_tuples_and_install_delivered_ownership():
    from vnflight.delivery_ownership import validate_ownership_tuples

    valid = validate_ownership_tuples([[None, 1, 10], [2, 3, -1], (0, 4, 5)])
    assert valid == {(None, 1, 10), (2, 3, -1), (0, 4, 5)}
    assert validate_ownership_tuples([]) == set()

    bad_payloads = [
        None,
        {},
        "bad",
        [[1, 2]],
        [[1, 2, 3, 4]],
        ["abc"],
        [[True, 1, 2]],
        [["0", 1, 2]],
        [[0, True, 2]],
        [[0, 0, 2]],
        [[0, -1, 2]],
        [[0, 1, True]],
        [[0, 1, 0]],
        [[0, 1, "2"]],
    ]
    for payload in bad_payloads:
        with pytest.raises(ValueError, match="Invalid delivery checkpoint"):
            validate_ownership_tuples(payload)

    ledger = Ledger()
    ledger._MAX_DELIVERED_ACTION_EVENTS = 2
    source_set = {(0, 1, 1), (0, 2, 2), (1, 3, -1)}
    ledger.install_delivered_ownership(source_set)
    assert len(source_set) == 3
    assert ledger._delivered_action_event_ownership == {(0, 2, 2), (1, 3, -1)}
    assert ledger._delivered_action_events == {(2, 2), (3, -1)}


# ---------------------------------------------------------------------------
# D11: Extended Contracts (discarded receipt late saves, anomaly fences,
#      failed receipt verdicts, superseded waits, and malformed HTTP bodies)
# ---------------------------------------------------------------------------


def test_d11_discard_discarding_rendered_screen_act_receipt():
    from handler_fakes import Fake, ProbeClient, SlotProbeClient

    # 1. Discarding a rendered screen-only act receipt keeps a held late command_result correction.
    fake = Fake()
    for _ in range(20):
        fake.push(type="narration", text="old")
    client = SlotProbeClient(fake)
    client.cursor = 20
    client.instance_id = "inst-1"
    client._command_receipt_watches["save-nonce"] = "save"
    late = {
        "type": "command_result", "command": "save", "nonce": "save-nonce",
        "success": False, "ok": False, "error": "Save was NOT written: disk full",
        "_seq": 18, "late_command_result": True,
    }
    client._hold_events([late])
    client._track_action_nonce("btn-nonce", 7)
    receipt = {
        "action_nonce": "btn-nonce", "action_id": 7, "transaction_state": "settled",
        "reset_generation": 0,
        "events": [{"type": "screen_content", "_seq": 21, "action_id": 7, "texts": ["Inventory"]}],
    }
    fake.push(type="screen_content", action_id=7, texts=["Inventory"])
    fake.hooks["/transaction"] = lambda _m, _p, _d: (
        200, {"transaction": dict(receipt, events=list(receipt["events"]))}
    )
    discarded = client.discard_rendered_action_transaction("btn-nonce", action_id=7, timeout=1.0)
    assert [e.get("nonce") for e in discarded.events] == ["save-nonce"]

    # 2. Stream closure preserves undelivered story preceding a latched /status anomaly, without duplicating it.
    fake_cl = Fake()
    fake_cl.push(type="narration", text="L1")
    probe = ProbeClient(fake_cl)
    orig_handle = fake_cl.handle
    state_calls = [0]

    def handle_closure(method, url, data):
        out = orig_handle(method, url, data)
        if "/state" in url:
            state_calls[0] += 1
            if state_calls[0] == 1:
                fake_cl.push(type="dialogue", who="Mira", text="L2 last words")
                anom = fake_cl.push(type="anomaly", kind="renpy_exception", details={"message": "crash"})
                fake_cl.anomaly = dict(anom, _latched_at=1.0, _latched_seq=anom["_seq"])
                fake_cl.push(type="reservation_ended", process="unconfirmed")
                fake_cl.status = "ended"
        return out

    fake_cl.handle = handle_closure
    res_cl = probe.wait(timeout=1.5)
    assert [(e.get("type"), e.get("_seq")) for e in res_cl.events] == [
        ("narration", 1), ("dialogue", 2), ("anomaly", 3), ("reservation_ended", 4),
    ]


def test_d11_discard_fake_push_probeclient_seq():
    from handler_fakes import Fake, ProbeClient, SlotProbeClient

    fake_once = Fake()
    fake_once.push(type="narration", text="before")
    probe_once = ProbeClient(fake_once)
    probe_once.cursor = 1
    anom2 = fake_once.push(type="anomaly", kind="renpy_exception", details={"message": "boom"})
    fake_once.anomaly = dict(anom2, _latched_at=123.0, _latched_seq=anom2["_seq"])
    assert [(e.get("type"), e.get("_seq")) for e in probe_once.wait(timeout=1.0).events] == [("anomaly", 2)]

    # 3. Failed /transaction receipt preserves failed verdict even when /state returns 503 for story prefix.
    fake_fail = Fake()
    c_fail = SlotProbeClient(fake_fail)
    c_fail.cursor = 10
    c_fail.instance_id = "inst-1"
    c_fail._track_action_nonce("n1", 3)
    fail_tx = {
        "action_nonce": "n1", "action_id": 3, "transaction_state": "failed",
        "reason": "native_exception", "error": "The click raised an exception.",
        "pending": False, "reset_generation": 0,
        "events": [{"type": "anomaly", "kind": "renpy_exception", "_seq": 12, "action_id": 3}],
    }
    fake_fail.hooks["/transaction"] = lambda _m, _p, _d: (200, {"transaction": dict(fail_tx, events=list(fail_tx["events"]))})
    fake_fail.hooks["/state"] = lambda _m, _p, _d: (503, {"error": "Slot storage unavailable"})
    tx_out = c_fail.wait(timeout=0.2).transaction
    assert tx_out["transaction_state"] == "failed" and tx_out["reason"] == "native_exception"


def test_d11_superseded_superseded_wait_scoped_unscoped_bridge_connect():
    import threading
    from credential_helpers import scripted_credential
    from vnflight import presentation_lane as lane
    from vnflight.handlers import HandlerContext

    # 1. Superseded wait (scoped/unscoped, bridge_connect/launch) cannot move replacement binding (zero HTTP!).
    for scoped in (False, True):
        for recovery in ("bridge_connect", "launch"):
            stall = threading.Event()
            entered = threading.Event()
            answered = threading.Event()
            old_url = "http://127.0.0.1:9511"
            new_url = "http://127.0.0.1:9512"
            client = BridgeClient(old_url, credential=scripted_credential(old_url))
            orig_request_once = client._request_once

            def fake_request_once(method, url, body=None, timeout=5.0, **kwargs):
                if url.startswith(old_url):
                    entered.set()
                    stall.wait(3.0)
                    answered.set()
                    if "/transaction" in url:
                        return 200, {"transaction": {
                            "action_nonce": "old-act", "transaction_state": "settled", "action_id": 7,
                            "events": [{"type": "narration", "text": "old story", "_seq": 50, "action_id": 7}],
                        }}
                    return 200, {
                        "transcript": [{"type": "narration", "text": "old story", "_seq": 50}],
                        "instance_id": "old", "event_counter": 50, "status": "running",
                    }
                since = 0
                if "since=" in url:
                    since = int(url.split("since=")[1].split("&")[0])
                rows = [{"type": "narration", "text": f"new line {n}", "_seq": n} for n in (1, 2, 3) if n > since]
                return 200, {"transcript": rows, "instance_id": "new", "event_counter": 3, "status": "running"}

            client._request_once = fake_request_once
            ctx = HandlerContext(client)
            ctx._presentation_preempt_wait_seconds = 0.05
            results: list[dict] = []

            @lane.presentation_wait
            def observe(c, _params, _scoped=scoped):
                return {"ok": True, "events": c.client.wait(
                    timeout=3.0, on_events=lane._preemptible_on_events(c, None),
                    action_nonce="old-act" if _scoped else None,
                ).events}

            th = threading.Thread(target=lambda: results.append(lane.run_public_tool(ctx, "wait", {}, observe)))
            th.start()
            assert entered.wait(2.0)

            def rebind(_client=client, _new_url=new_url):
                _client.reset_binding()
                _client.bridge_url = _new_url
                _client.bind_credential(scripted_credential(_new_url))
                return {"ok": True}

            if recovery == "bridge_connect":
                reb = lane.run_presentation_transition(ctx, rebind, transition_name=recovery, preemptible=True)
            else:
                reb = lane.run_public_tool(ctx, recovery, {}, lambda *_: rebind())
            assert reb["presentation_lane_preempted"]
            stall.set()
            assert answered.wait(2.0)
            th.join(3.0)
            assert not th.is_alive()
            assert results[0]["presentation_lane_superseded"]
            assert client.cursor == 0 and not client._prefetched_events and client.instance_id is None
            assert client.last_http_status is None
            assert not client._action_ids_by_nonce and not client._accepted_act_commands
            assert [r["text"] for r in client.poll(one_shot=True)] == ["new line 1", "new line 2", "new line 3"]
            _ = orig_request_once


def test_d11_superseded_preempt_request_ends_poll_inside(simulated_host_time):
    import io
    import urllib.error
    from vnflight import presentation_lane as lane
    from vnflight.call_scope import _OBSERVATION_GUARD
    from vnflight.handlers import HandlerContext

    # 2. Preempt request ends a poll inside its retry loop without waiting out timeout.
    poll_calls = [0]
    p_client = BridgeClient("http://127.0.0.1:9")
    p_ctx = HandlerContext(p_client)

    def preempting_get(_path, params=None, timeout=5.0):
        poll_calls[0] += 1
        if poll_calls[0] == 2:
            p_ctx._presentation_lane_preempt.set()
        return 200, {"transcript": [], "status": "running"}

    p_client._get = preempting_get

    @lane.presentation_wait
    def poll_observe(c):
        return c.client.poll(timeout=5.0)

    tok = lane._ACTIVE_PRESENTATION_INVOCATION.set(id(p_ctx))
    try:
        assert poll_observe(p_ctx) == []
        assert poll_calls[0] == 2
    finally:
        lane._ACTIVE_PRESENTATION_INVOCATION.reset(tok)

    # 3. Superseded HTTP error body read cannot overwrite replacement transport status/error.
    e_client = BridgeClient("http://127.0.0.1:9501")
    superseded = [False]

    class OldErrorBody(io.BytesIO):
        def read(self, *args):
            superseded[0] = True
            e_client.bridge_url = "http://127.0.0.1:9502"
            e_client.last_http_status = 200
            e_client.last_http_error = None
            return super().read(*args)

    http_err = urllib.error.HTTPError(
        "http://127.0.0.1:9501/state", 403, "Forbidden", {},
        OldErrorBody(b'{"error":"old_slot_access_denied"}'),
    )
    g_tok = _OBSERVATION_GUARD.set((lambda: False, lambda: superseded[0]))
    try:
        with patch.object(client_module, "bridge_urlopen", side_effect=http_err):
            err_code, _ = e_client._request_once("GET", "http://127.0.0.1:9501/state")
    finally:
        _OBSERVATION_GUARD.reset(g_tok)
    assert err_code != 403 and e_client.last_http_status == 200 and e_client.last_http_error is None

    # 4. Cut-off JSON 200 reply is a transport failure ('unreadable_reply'), never an empty success.
    class CutOffReply(io.BytesIO):
        status = 200
        def __enter__(self): return self
        def __exit__(self, *exc): return False

    c_cut = BridgeClient("http://127.0.0.1:9501")
    with patch.object(client_module, "bridge_urlopen", return_value=CutOffReply(b'{"ok": tr')):
        cut_code, cut_reply = c_cut._request_once("POST", "http://127.0.0.1:9501/command")
    assert cut_code == 0 and cut_reply.get("reason") == "unreadable_reply"
    assert c_cut.last_http_status is None and c_cut.last_http_error


TestDeliveryOwnershipStateMachine = DeliveryOwnershipStateMachine.TestCase
TestDeliveryOwnershipStateMachine.settings = settings(max_examples=80, stateful_step_count=25, deadline=None)


from argparse import Namespace
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import sys
from types import SimpleNamespace as NS
from typing import Any
import pytest
from transcript_fakes import Fake, ProbeClient
from vnflight import (
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    lib,
    mcp,
)
from vnflight.action_outcome import action_request_fingerprint, mcp_tool_failed
from vnflight.bridge import GameState
from vnflight.cli import _cli_state_key, build_parser
from vnflight.client import BridgeClient, RESERVATION_PENDING_MESSAGE
from vnflight.credentials import CredentialError, Principal, new_session, update_session
from vnflight.format import (
    _format_inspect_result,
    _late_command_result_text,
    build_wait_data,
    format_event,
    format_state_text,
    format_wait_text,
    set_text_interface,
)
from vnflight.handlers import (
    _STORY_RENDER_SECTIONS_KEY,
    HandlerContext,
    _carry_delivery_gaps,
    _merge_newer_render,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState
from vnflight.presentation import story_section
from vnflight.session_runtime import open_session
from vnflight.shim_schema import shim_payload_error
from inmem_bridge_helpers import _inmem_bridge_client


def test_d12_late_save_receipt_survives_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 2a. Late save receipt survives CLI restart across text/quiet/json & success=True/False (zero real sleeps via virtual clock)
    vnow = [1000.0]
    fake_time = NS(
        monotonic=lambda: vnow[0],
        time=lambda: vnow[0],
        sleep=lambda s: vnow.__setitem__(0, vnow[0] + max(0.0, float(s))),
        strftime=lambda *_a: "00:00:00",
    )
    with monkeypatch.context() as mp:
        mp.setattr(client_mod, "time", fake_time)
        for fmt_l in ("text", "quiet", "json"):
            for succ in (True, False):
                mgr, client, _, _, _, mem_cls = _inmem_bridge_client(tmp_path, f"late-sv-{fmt_l}-{succ}")
                gs = mgr.get(client.credential.binding.slot_id)
                assert gs is not None
                try:
                    res_sv = client.command("save", slot="owned-checkpoint", _deadline=vnow[0] + 0.3)
                    nonce = res_sv["command_nonce"]
                    assert res_sv["mutation_may_have_applied"] is True
                    assert gs.consume_command()["nonce"] == nonce
                    cli_dir = tmp_path / f"cli_{fmt_l}_{succ}"
                    saved_st = ClientState(str(cli_dir))
                    cli._save_session(client, Namespace(), saved_st)
                    doc = ClientState(str(cli_dir)).data[_cli_state_key(client)]
                    assert doc["command_receipt_watches"] == {nonce: "save"}

                    restored = mem_cls(client.bridge_url, credential=client.credential)
                    restored.cursor = doc["cursor"]
                    restored.instance_id = doc["instance_id"]
                    restored._instance_reset_generation = doc["instance_reset_generation"]
                    restored._command_receipt_watches = dict(doc["command_receipt_watches"])
                    gs.push_event({"type": "command_result", "command": "save", "nonce": nonce, "success": succ, "slot": "owned-checkpoint", "error": None if succ else "write failed"})
                    w_res = restored.wait(timeout=0)
                    rend = format_wait_text(build_wait_data(w_res.events), fmt_l)
                    assert rend["command_results"] == [{"command": "save", "nonce": nonce, "success": succ, "slot": "owned-checkpoint", "error": None if succ else "write failed"}]
                    rtxt = render_tool_result_text(rend)
                    assert nonce in rtxt and ("succeeded" if succ else "write failed") in rtxt
                    assert not format_wait_text(build_wait_data(restored.wait(timeout=0).events), fmt_l).get("command_results")
                    assert not restored._command_receipt_watches
                finally:
                    gs._durability.close()

    # Parked receipt by another command, generation vs rebind, failed read watch retention, identity-less row, retired unconfirmed
    c_park = BridgeClient("http://127.0.0.1:1")
    c_park._command_receipt_watches["old"] = "save"
    late_ev = {"type": "command_result", "command": "save", "nonce": "old", "success": True, "_seq": 1}
    cur_ev = {"type": "command_result", "command": "progress", "nonce": "new", "success": True, "_seq": 2}
    with monkeypatch.context() as mp:
        mp.setattr(c_park, "poll", lambda **_kw: c_park._tag_late_command_receipts([late_ev, cur_ev]))
        got = c_park._wait_command_result("progress", timeout=0.1, match=lambda e: e.get("nonce") == "new")
    assert got == cur_ev and c_park._prefetched_events[0]["late_command_result"]
    assert "succeeded" in format_wait_text(build_wait_data(c_park._prefetched_events))["command_result_note"]

    c_gen = BridgeClient("http://127.0.0.1:1")
    c_gen.instance_id, c_gen._instance_reset_generation = "bridge", 1
    c_gen._command_receipt_watches["old"] = "save"
    c_gen._observe_instance({"instance_id": "bridge", "reset_generation": 2})
    assert c_gen._command_receipt_watches == {"old": "save"}
    c_gen._observe_instance({"instance_id": "replacement", "reset_generation": 1})
    assert c_gen._command_receipt_watches == {}


def test_d12_bridgeclient_old_command_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c_fail = BridgeClient("http://127.0.0.1:1")
    c_fail._command_receipt_watches["old"] = "save"
    with monkeypatch.context() as mp:
        mp.setattr(c_fail, "_command", lambda *_a, **_kw: {"command_nonce": "old", "transaction_state": "read_unavailable", "error": "Read failed"})
        c_fail.command("save", _nonce="old")
    assert c_fail._command_receipt_watches == {"old": "save"}
    assert c_fail._tag_late_command_receipts([{"type": "command_result", "success": True}]) == [{"type": "command_result", "success": True}]

    c_unc = BridgeClient("http://127.0.0.1:1")
    c_unc._command_receipt_watches = {"n-save": "save"}
    unc_rec = {"type": "command_result", "command": "save", "nonce": "n-save", "success": False, "reason": "save_write_unconfirmed", "outcome_unconfirmed": True, "command_retired": True, "pending": False, "error": "Native save failed; inspect the recovery files."}
    (tagged_u,) = c_unc._tag_late_command_receipts([unc_rec])
    assert tagged_u.get("late_command_result") is True and c_unc._command_receipt_watches["n-save"].endswith("#unconfirmed-shown")
    assert "late_command_result" not in c_unc._tag_late_command_receipts([unc_rec])[0]
    utxt = _late_command_result_text(tagged_u)
    assert "outcome unconfirmed" in utxt and "recovery files" in utxt and "succeeded" not in utxt

    c_pend = BridgeClient("http://127.0.0.1:1")
    c_pend._command_receipt_watches = {"n-save": "save"}
    (ev_p,) = c_pend._tag_late_command_receipts([{"type": "command_result", "command": "save", "nonce": "n-save", "pending": True, "execution_pending": True}])
    assert not ev_p.get("late_command_result") and "n-save" in c_pend._command_receipt_watches

    # 2b. Zero-wait single /state read & CLI poll deferred story preservation across restart
    mgr_z, client_z, _, _, _, mem_z = _inmem_bridge_client(tmp_path, "zero-wait")
    gs_z = mgr_z.get(client_z.credential.binding.slot_id)
    try:
        gs_z.push_event({"type": "narration", "text": "Already available."})
        reads_z: list[str] = []
        orig_get_z = client_z._get
        client_z._get = lambda path, **kw: (reads_z.append(path), orig_get_z(path, **kw))[1]
        res_z = client_z.wait(timeout=0)
        client_z._get = orig_get_z
        assert any(e.get("text") == "Already available." for e in res_z.events) and reads_z.count("/state") == 1

        for all_hist in (False, True):
            mgr_pl, client_pl, _, _, _, mem_pl = _inmem_bridge_client(tmp_path, f"poll-pres-{all_hist}")
            gs_pl = mgr_pl.get(client_pl.credential.binding.slot_id)
            try:
                gs_pl.push_event({"type": "narration", "text": "Earlier."})
                client_pl.poll()
                gs_pl.push_event({"type": "narration", "text": "Next story."})
                p_dir = tmp_path / f"poll_st_{all_hist}"
                st_pl = ClientState(str(p_dir))
                args_pl = Namespace(wait_timeout=0, all=all_hist, json=True, quiet=False, verbose=False)
                with monkeypatch.context() as mp:
                    mp.setattr(cli, "_make_session", lambda *_a: client_pl)
                    assert cli.cmd_poll(args_pl, st_pl) == 0
                    saved_pl = ClientState(str(p_dir)).data[_cli_state_key(client_pl)]
                    rest_pl = mem_pl(client_pl.bridge_url, credential=client_pl.credential)
                    rest_pl.cursor = saved_pl["cursor"]
                    rest_pl._prefetched_events = ClientState(str(p_dir)).get_deferred_events(_cli_state_key(client_pl))
                    deliv_pl = rest_pl.wait(timeout=0).events
                    assert [r["text"] for r in deliv_pl if r.get("type") == "narration"] == ["Next story."]
                    assert cli.cmd_poll(args_pl, st_pl) == 0
                    if not all_hist:
                        assert client_pl._prefetched_events == deliv_pl
            finally:
                gs_pl._durability.close()
    finally:
        gs_z._durability.close()


def test_d12_bridgeclient_starting_wait_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _starting_client(pending_polls: int, slow_step: float = 0.01):
        cl = BridgeClient("http://127.0.0.1:1")
        cl._bridge_up = True
        clock_box = [100.0]
        polls: list[float] = []

        def _poll(*, timeout=0, **_kw):
            polls.append(timeout)
            clock_box[0] += slow_step
            if len(polls) <= pending_polls:
                cl.last_http_status, cl.last_http_error = 409, "reservation_not_claimed"
                return []
            cl.last_http_status, cl.last_http_error = 200, None
            return [{"type": "narration", "text": "The game has started.", "_seq": len(polls)}]

        cl.poll = _poll
        cl._get = lambda _p, **_kw: (200, {})
        return cl, clock_box, polls

    cl_ok, clk_ok, polls_ok = _starting_client(20)
    with monkeypatch.context() as mp:
        mp.setattr(client_mod, "time", NS(monotonic=lambda: clk_ok[0], sleep=lambda s: clk_ok.__setitem__(0, clk_ok[0] + s), strftime=lambda *_a: "00:00:00", time=lambda: clk_ok[0]))
        r_ok = cl_ok.wait(timeout=30)
    assert any(e.get("text") == "The game has started." for e in r_ok.events) and len(polls_ok) > 20

    for step_s, tout in ((0.01, 5), (0.41, 2)):
        cl_exp, clk_exp, polls_exp = _starting_client(10**6, slow_step=step_s)
        with monkeypatch.context() as mp:
            mp.setattr(client_mod, "time", NS(monotonic=lambda: clk_exp[0], sleep=lambda s: clk_exp.__setitem__(0, clk_exp[0] + s), strftime=lambda *_a: "00:00:00", time=lambda: clk_exp[0]))
            r_exp = cl_exp.wait(timeout=tout)
        assert (r_exp.transaction or {}).get("reason") == "reservation_pending"
        assert r_exp.transaction["error"] == RESERVATION_PENDING_MESSAGE

    # 2d. Rule A: restored_snapshot rows crossing foreign load boundary never enter _prefetched_events or next poll
    rows_ra = [
        {"type": "dialogue", "character": "Ann", "text": "You chose left.", "_seq": 5, "action_id": 1},
        {"type": "command_result", "command": "load", "success": True, "_seq": 6, "action_id": 2},
        {"type": "game_resumed", "reason": "load", "_seq": 7, "action_id": 2},
        {"type": "dialogue", "character": "Ann", "text": "Which way?", "_seq": 8, "restored_snapshot": True},
    ]
    pend_ra = {"type": "choice_request", "id": "m1", "choices": ["Left", "Right"], "_seq": 9}
    state_ra = {"instance_id": "inst-1", "reset_generation": 0, "event_counter": 9, "status": "waiting_for_input", "transcript_floor": 1, "pending_request": pend_ra}
    cl_ra = BridgeClient("http://127.0.0.1:1")
    cl_ra.instance_id = "inst-1"
    cl_ra.cursor = 4
    cl_ra._get = lambda _p, params=None, **_kw: (200, dict(state_ra, transcript=[r for r in rows_ra if r["_seq"] > int((params or {}).get("since", 0))] + ([dict(pend_ra)] if int((params or {}).get("since", 0)) < 9 else [])))
    cl_ra.poll(timeout=0, ordinary_action_id=1, one_shot=True)
    second_ra = cl_ra.poll(timeout=0, one_shot=True)
    assert not any(e.get("restored_snapshot") for e in cl_ra._prefetched_events)
    assert not any(e.get("restored_snapshot") for e in second_ra)


def _restart_cli_delivery_reader(reader: BridgeClient, extra=()) -> BridgeClient:
    slots: dict[str, Any] = {}
    storage = NS(set_delivered_action_events=slots.__setitem__, get_delivered_action_events=slots.__getitem__)
    cli._persist_delivered_ledger(reader, storage, "slot")
    assert "slot" in slots
    payload = slots["slot"] = json.loads(json.dumps(slots["slot"]))
    assert all(seq != 0 for _, _, seq in payload["ownership"])
    payload["ownership"][:0] = list(extra)
    fresh = BridgeClient()
    cli._restore_delivered_ledger(fresh, storage, "slot")
    return fresh


def _drain_action_page(reader: BridgeClient, rows, *, generation: int = 1, action: int = 2, cursor: int = 0, **kwargs):
    nonce = f"n-{action}"

    def get(path, *, params, **_):
        assert path == "/transaction" and params["action_nonce"] == nonce
        if "ack" in params:
            return 200, {}
        page = rows() if callable(rows) else rows
        return 200, {"transaction": {
            "action_id": action, "action_nonce": nonce, "transaction_state": "settled",
            "reset_generation": generation, "delivery_cursor": cursor,
            "delivery_end": cursor + len(page), "events": page,
        }}

    reader._get = get
    return reader._wait_action_transaction(nonce, **kwargs).events


@settings(max_examples=40, deadline=None)
@given(generation=st.integers(1, 4), action=st.integers(1, 3), seq=st.integers(1, 6))
@example(generation=1, action=1, seq=1)
def test_d_client_drain_current_and_retired_timelines_property(generation: int, action: int, seq: int) -> None:
    reader = BridgeClient()
    first = {"type": "narration", "text": "Echo", "action_id": action, "_seq": seq}
    second = dict(first, _seq=seq + 1)
    reader.claim_undelivered_action_events([first])
    reader._observe_action_delivery_generation(generation)
    assert _drain_action_page(reader, [first, second], generation=generation, action=action, timeout=0) == [second]
    reader = _restart_cli_delivery_reader(reader, extra=[[generation, action, 0], ["bad"], [generation, 0, seq]])
    assert reader._delivered_action_events == {(action, seq), (action, seq + 1)}
    assert reader._action_delivery_generation() == generation
    assert not reader.claim_undelivered_action_events([first, second])
    reader._observe_action_delivery_generation(generation + 1)
    assert not reader._delivered_action_events
    assert not _drain_action_page(reader, [first], generation=generation, action=action, timeout=0)
    assert reader.claim_undelivered_action_events([first]) == [first]
    reader._observe_action_delivery_generation(generation)
    assert reader._action_delivery_generation() == generation + 1
    assert not reader.claim_undelivered_action_events([first])
    assert reader._action_event_was_delivered((action, seq), generation)
    assert not reader._action_event_was_delivered((action, seq + 1), generation)


@settings(max_examples=30, deadline=None)
@given(cursor=st.integers(0, 6), correction=st.sampled_from(["append", "replace", "repeat"]))
@example(cursor=0, correction="append")
@example(cursor=3, correction="replace")
@example(cursor=3, correction="repeat")
def test_d_client_drain_only_new_unpositioned_receipts_property(cursor: int, correction: str) -> None:
    now = [0.0]
    clock = NS(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + float(s)))
    reader = BridgeClient()
    receipt = {"type": "command_result", "action_id": 2, "command": "act", "success": True}
    changed = dict(receipt, success=False)
    final = {"append": [receipt, changed], "replace": [changed], "repeat": [receipt, receipt]}[correction]
    with patch.object(client_mod, "time", clock):
        delivered = _drain_action_page(reader, lambda: [receipt] if now[0] < 0.2 else final, cursor=cursor, timeout=3, min_wait=0.5)
    assert delivered == ([receipt, changed] if correction == "replace" else final)
    assert 0.5 <= now[0] < 3.0 and not reader._delivered_action_events
    assert _drain_action_page(reader, [receipt], cursor=cursor, timeout=0) == [receipt]


@settings(max_examples=25, deadline=None)
@given(action=st.integers(1, 3), seq=st.integers(1, 5))
@example(action=1, seq=1)
def test_d_client_drain_held_and_receipt_share_live_key_property(action: int, seq: int) -> None:
    reader = BridgeClient()
    first = {"type": "dialogue", "action_id": action, "_seq": seq, "text": "Echo"}
    second = dict(first, _seq=seq + 1)
    reader._hold_events([first])
    assert _drain_action_page(reader, [first, second], action=action, timeout=0) == [first, second]
    assert not reader._take_held_events()
    assert not _drain_action_page(reader, [first, second], action=action, timeout=0)


def test_d_visible_prefix_fences_invalid_coordinates() -> None:
    reader = BridgeClient()
    reader._hold_events([{"type": "dialogue", "action_id": 2, "_seq": "not-an-int", "text": "Bad seq"}])
    assert reader.claim_prefetched_visible_prefix(5) == ([], True)
    reader._take_held_events()
    reader._hold_events([{"type": "dialogue", "action_id": "bad-action", "_seq": 1, "text": "Bad action"}])
    assert reader.claim_prefetched_visible_prefix(5) == ([], True)
    reader._take_held_events()
    reader._hold_events([{"type": "custom_unclassified_row", "action_id": 1, "_seq": 1}])
    assert reader.claim_prefetched_visible_prefix(5) == ([], True)


def test_d_client_unpositioned_receipt_trailing_story_and_superseded_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = BridgeClient()
    unpos_receipt = {"type": "command_result", "command": "act", "nonce": "a1", "success": True, "action_id": 1, "_seq": 0}
    trailing_story = {"type": "narration", "text": "Trailing after unpositioned receipt", "action_id": 1, "_seq": 2}
    drained = _drain_action_page(reader, [unpos_receipt, trailing_story], action=1, timeout=0)
    assert drained == [unpos_receipt, trailing_story]

    # Superseded observation during _request_once after reading HTTP body returns _superseded_reply()
    from vnflight import client as client_mod

    class _FakeResp:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def read(self):
            return b'{"ok": true}'

    with monkeypatch.context() as mp:
        mp.setattr(client_mod, "bridge_urlopen", lambda *_a, **_kw: _FakeResp())
        mp.setattr(client_mod, "observation_superseded", lambda: True)
        code, body = reader._request_once("GET", reader.bridge_url + "/state")
    assert code == 0 and body.get("superseded") or body.get("reason")


def test_d_unread_inmem_bridge_push_drain(tmp_path: Path) -> None:
    from inmem_bridge_helpers import _inmem_bridge_client
    from host_spec_helpers import ready_bridge_load as ready
    from vnflight.format import build_wait_data
    def _drain_polls(cl: BridgeClient) -> list[dict[str, Any]]:
        out_ev: list[dict[str, Any]] = []
        for _ in range(4):
            out_ev += cl.poll(timeout=0)
        return out_ev

    mgr1, cl1, _, _, _, _ = _inmem_bridge_client(tmp_path, "end-load-1")
    gs1 = mgr1.get(cl1.credential.binding.slot_id)
    assert gs1 is not None
    try:
        gs1.push_event({"type": "narration", "text": "read"})
        assert [e.get("text") for e in cl1.poll(timeout=0) if e.get("type") == "narration"] == ["read"]
        gs1.push_event({"type": "narration", "text": "unread-before-load"})
        gs1.push_event({"type": "ending", "ending_id": "death", "label": "Death", "source": "adapter"})
        gs1.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
        gs1.push_event(ready(nonce=None))
        gs1.push_event({"type": "narration", "text": "after-load"})
        evs1 = _drain_polls(cl1)
        gaps1 = [e for e in evs1 if e.get("event_gap")]
        assert len(gaps1) == 1 and "1 unread line(s) from before the load" in gaps1[0]["text"]
        clean1 = [e for e in evs1 if not e.get("event_gap")]
        assert [e.get("type") for e in clean1 if e.get("type") in {"narration", "ending", "game_resumed"}] == ["ending", "game_resumed", "narration"]
        story1 = build_wait_data(clean1)["story"]
        assert "Ending reached" in story1[0]["text"] and "Game loaded" in story1[1]["text"] and story1[-1]["text"] == "after-load"
        assert cl1.poll(timeout=0) == []
    finally:
        gs1._durability.close()

    from vnflight.client import reset_read_position
    assert reset_read_position(10, held_min_seq=6) == 5 and reset_read_position(4, held_min_seq=6) == 4 and reset_read_position(1, held_min_seq=1) is None

    mgr_hb, cl_hb, _, _, _, _ = _inmem_bridge_client(tmp_path, "end-load-hb")
    gs_hb = mgr_hb.get(cl_hb.credential.binding.slot_id)
    assert gs_hb is not None
    try:
        gs_hb.push_event({"type": "narration", "text": "read"})
        assert [e.get("text") for e in cl_hb.poll(timeout=0) if e.get("type") == "narration"] == ["read"]
        gs_hb.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
        gs_hb.push_event(ready(nonce=None))
        after_hb = gs_hb.push_event({"type": "narration", "text": "after-load"})
        cl_hb._hold_events([{"type": "narration", "text": "after-load", "_seq": after_hb}])
        cl_hb.cursor = after_hb
        evs_hb = _drain_polls(cl_hb)
        assert [e.get("text") for e in evs_hb if e.get("type") == "narration"] == ["after-load"]
    finally:
        gs_hb._durability.close()


def test_d_unread_inmem_bridge_push_poll(tmp_path: Path) -> None:
    from inmem_bridge_helpers import _inmem_bridge_client
    from host_spec_helpers import ready_bridge_load as ready
    def _drain_polls(cl: BridgeClient) -> list[dict[str, Any]]:
        out_ev: list[dict[str, Any]] = []
        for _ in range(4):
            out_ev += cl.poll(timeout=0)
        return out_ev

    mgr2, cl2, _, _, _, _ = _inmem_bridge_client(tmp_path, "end-load-2")
    gs2 = mgr2.get(cl2.credential.binding.slot_id)
    assert gs2 is not None
    try:
        gs2.push_event({"type": "narration", "text": "read"})
        cl2.poll(timeout=0)
        held_seq = gs2.push_event({"type": "narration", "text": "held story"})
        gs2.push_event({"type": "ending", "ending_id": "held-end", "source": "adapter"})
        cl2._hold_events(cl2.poll(timeout=0))
        assert cl2.cursor > held_seq
        sc_seq = gs2.push_event({"type": "ending", "ending_id": "scoped-end", "source": "adapter", "action_id": 7})
        cl2._record_delivered_action_events([(7, sc_seq)])
        gs2.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
        gs2.push_event(ready(nonce=None))
        gs2.push_event({"type": "narration", "text": "after-load"})
        evs2 = _drain_polls(cl2)
        assert [e.get("ending_id") for e in evs2 if e.get("type") == "ending"] == ["held-end"]
    finally:
        gs2._durability.close()


def test_d_wait_handler_and_agent_load_keep_unread_ending_before_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from inmem_bridge_helpers import _inmem_bridge_client
    from host_spec_helpers import load_readiness_client as load_client, load_readiness_frame as frame, load_readiness_reader as load_reader
    from host_spec_helpers import ready_bridge_load as ready
    from vnflight import handlers

    def _drain_polls(cl: BridgeClient) -> list[dict[str, Any]]:
        out_ev: list[dict[str, Any]] = []
        for _ in range(4):
            out_ev += cl.poll(timeout=0)
        return out_ev

    mgr3, cl3, _, _, _, _ = _inmem_bridge_client(tmp_path, "end-load-3")
    gs3 = mgr3.get(cl3.credential.binding.slot_id)
    assert gs3 is not None
    try:
        ctx3 = handlers.HandlerContext(cl3)
        gs3.push_event({"type": "narration", "text": "read-line"})
        assert "read-line" in handlers.handle_wait(ctx3, {"timeout": 0.5})["text"]
        gs3.push_event({"type": "narration", "text": "unread-line"})
        gs3.push_event({"type": "ending", "ending_id": "death", "source": "adapter"})
        gs3.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore-1"})
        gs3.push_event(ready(nonce=None))
        after3 = gs3.push_event({"type": "narration", "text": "after-load-line"})
        txt3 = handlers.handle_wait(ctx3, {"timeout": 1})["text"]
        assert "unread-line" not in txt3 and txt3.index("Ending reached") < txt3.index("Game loaded") < txt3.index("after-load-line")
        once_seq = gs3.push_event({"type": "narration", "text": "once-more"})
        cl3._hold_events([{"type": "narration", "text": "once-more", "_seq": once_seq}])
        cl3.cursor = once_seq
        assert [e.get("text") for e in _drain_polls(cl3) if e.get("type") == "narration"] == ["once-more"]
    finally:
        gs3._durability.close()

    lc = load_client()
    lc._prefetched_events = [{"type": "narration", "text": "old", "_seq": 3}, {"type": "ending", "ending_id": "death", "_seq": 4}]
    load_reader(
        monkeypatch,
        lc,
        [
            frame(rows=[{"type": "game_resumed", "reason": "load", "_seq": 11}]),
            frame(ready=True, rows=[{"type": "narration", "text": "fresh", "_seq": 12}, {"type": "load_ready", "_seq": 15}]),
        ],
    )
    res_ld = lc._wait_load_ready("load", 1)
    assert res_ld["success"]
    lc.reconcile_after_load(res_ld)
    held_ld = [(e["type"], e.get("text")) for e in lc._prefetched_events]
    assert ("ending", None) in held_ld and ("narration", "old") not in held_ld and ("narration", "fresh") in held_ld
    cl_ab = BridgeClient()
    cl_ab._note_abandoned_unread([{"type": "narration", "_seq": 0}, {"type": "command_result", "late_command_result": True, "_seq": 9}])
    assert not getattr(cl_ab, "_load_parked_unread", None)


def test_d_prefix_holdback_and_unknown_nonce_outcome(
    monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult
    from vnflight import handlers
    from vnflight.action_outcome import action_recovery, action_verdict

    def _receipt_cl(state_val: str, polls: list[Any]) -> BridgeClient:
        cl = BridgeClient("http://127.0.0.1:1")
        cl._get = lambda path, params=None, timeout=5.0: (
            200,
            {
                "transaction": {
                    "action_nonce": "n1", "action_id": 7, "transaction_state": state_val,
                    "pending": state_val != "settled", "delivery": "sent", "ok": True, "success": True,
                    "events": [{"type": "narration", "text": "Row", "_seq": 50, "action_id": 7}],
                    "delivery_end": 1,
                }
            },
        )
        cl.poll = lambda **kw: polls.append(kw) or []
        cl.cursor = 10
        cl._track_action_nonce("n1", 7)
        return cl

    for tout in (0, 0.3):
        p_seen: list[Any] = []
        tx_acc = _receipt_cl("accepted", p_seen)._wait_action_transaction("n1", timeout=tout, include_unowned_prefetch=True).transaction
        assert tx_acc["transaction_state"] == "accepted" and tx_acc.get("reason") is None
        assert tx_acc["pending"] is True and tx_acc["story_prefix_unavailable"] is True
        assert action_verdict(dict(tx_acc, transaction=tx_acc)).kind == "pending"
        assert bool(p_seen) == (tout > 0)
        obs = handlers._ActSettleObserver.__new__(handlers._ActSettleObserver)
        obs._settled = obs._applied = obs._post_action_sample = False
        obs._source_id = obs._source_seq = None
        obs._last_sample_at = 0.0
        obs.note_transaction(tx_acc)
        assert obs._applied is False

    for terminal in ("settled", "failed", "rejected"):
        attempts = []
        receipt = _receipt_cl(terminal, attempts)
        result = receipt._wait_action_transaction("n1", timeout=0, include_unowned_prefetch=True)
        assert attempts == [dict(timeout=0, include_prefetched=False, one_shot=True)]
        assert result.events == [] and receipt.cursor == 10
        assert "n1" in receipt._active_action_nonces

    tx_set = _receipt_cl("settled", [])._wait_action_transaction("n1", timeout=0.3, include_unowned_prefetch=True).transaction
    assert tx_set["transaction_state"] == "applied" and tx_set["pending"] is True and tx_set["reason"] == "story_prefix_unavailable"

    cl_unk = BridgeClient()
    monkeypatch.setattr(cl_unk, "_get", lambda *_a, **_kw: (404, {}))
    tx_unk = cl_unk._wait_action_transaction("lost", timeout=0.1, unknown_is_pending=False).transaction
    assert (tx_unk["transaction_state"], tx_unk["reason"]) == ("acceptance_unknown", "result_unavailable")
    mc_unk = MockClient()
    mc_unk._wait_result = MockWaitResult(events=[], transaction=tx_unk)
    res_unk = handlers.handle_wait(handlers.HandlerContext(client=mc_unk), {"timeout": 0, "action_nonce": "lost"})
    txt_unk = str(res_unk.get("error") or "") + str(res_unk.get("warning") or "")
    assert "not known as a current act transaction" not in txt_unk
    assert action_verdict(res_unk).kind == "unconfirmed" and action_recovery(res_unk) == "state"


def test_d_busy_lane_error_flag_and_local_encoding_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import json
    import types
    from credential_helpers import scripted_credential
    from host_spec_helpers import _capture_tool_arguments
    from vnflight import client as client_mod, mcp
    from vnflight.presentation_lane import _presentation_call_busy_result

    def _opened_mcp_session(*, bridge_url=None, **_kwargs):
        url = bridge_url or "http://127.0.0.1:8385"
        cred = scripted_credential(url, 1)
        rt = types.SimpleNamespace(
            path=tmp_path / "agent-session.json",
            binding=cred.binding,
            document={"active_reservation": "fixture", "reservations": {"fixture": {"slot_id": 1, "game_id": "fixture", "status": "claimed"}}},
            credentials=types.SimpleNamespace(launcher=None),
        )
        def _mk_cl(role="slot", selector=None):
            cl = BridgeClient(url, slot=str(selector or "1"), credential=cred)
            cl._request_once = lambda *_a, **_kw: (200, {})
            return cl
        rt.client = _mk_cl
        return rt

    def _sync_coro(coro):
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        finally:
            coro.close()

    with monkeypatch.context() as mp_srv:
        mp_srv.setattr(asyncio, "run", _sync_coro)
        mp_srv.setattr(mcp, "open_session", _opened_mcp_session)
        for tool_nm in ("act", "wait", "state", "save", "saves", "back", "command"):
            t_args = {"target": "Owned"} if tool_nm == "act" else ({"name": "inspect"} if tool_nm == "command" else {})
            cap = _capture_tool_arguments(
                mp_srv, mcp, tool_nm, t_args, capabilities="all",
                before_calls=[("set_format", {"format": "json"})],
                on_dispatch=lambda *_: _presentation_call_busy_result(), return_capture=True,
            )
            assert cap["result"].isError is True
            b_cap = json.loads(cap["result"].content[0].text)
            assert b_cap["reason"] == "presentation_call_in_flight" and "Retry after it returns" in b_cap["error"]

    for bad_val in ("\ud800", float("nan"), object()):
        with monkeypatch.context() as mp:
            mp.setattr(client_mod, "bridge_urlopen", lambda *_a, **_kw: pytest.fail("invalid JSON was sent"))
            code_e, body_e = BridgeClient()._post("/command", {"name": "act", "args": {"label": bad_val}})
            assert code_e == 400 and body_e["reason"] == "invalid_payload" and body_e["not_applied"] and not body_e["retryable"]


def test_d_completed_play_retirement_notes_and_adjust_nonce_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], simulated_host_time: Any
) -> None:
    from argparse import Namespace
    import copy
    import json
    from host_spec_helpers import client_wire
    from host_spec_helpers import FakeClientState, _stub_handle_tool, _wait_args
    from vnflight import cli
    from vnflight.action_outcome import action_exit_code, action_outcome, action_recovery
    from vnflight.lib import ClientState

    cl = BridgeClient()
    cl._retire_auto_action_nonce("uncertain", "outcome_unconfirmed")
    cl._retire_auto_action_nonce("earlier-timeline", "timeline_reset")
    protected = dict(cl._auto_action_nonce_retired)
    for idx in range(2500):
        n = f"completed-{idx}"
        cl._track_action_nonce(n, idx + 1)
        cl._retire_auto_action_nonce(n, ("settled", "failed", "rejected")[idx % 3])
    assert cl._auto_action_nonce_retired == protected and not cl._active_action_nonces
    assert not cl._action_ids_by_nonce and not cl._action_nonce_started and not cl._action_nonce_age_deadlines and not cl._action_nonce_unknown_streak
    cl._retire_auto_action_nonce("uncertain", "settled")
    cl._retire_auto_action_nonce("earlier-timeline", "settled")
    assert cl._auto_action_nonce_retired == {"earlier-timeline": "timeline_reset"}

    for changed in ({"value": 70}, {"target": "other"}, {"operation": "act"}):
        c_w, _, posts_w = client_wire(monkeypatch)
        base_args = {"target": "bar:power", "operation": "adjust", "value": 60, "action_nonce": "known"}
        assert c_w.act_transaction(**base_args)["transaction_state"] == "accepted"
        with monkeypatch.context() as mp:
            mp.setattr(c_w, "action_transaction", lambda *_a, **_kw: pytest.fail("Wrong payload reached lookup"))
            ans = c_w.act_transaction(**dict(base_args, **changed))
            assert ans["reason"] == "nonce_payload_mismatch" and len(posts_w) == 1

    c_d, _, posts_d = client_wire(monkeypatch)
    c_d.act_transaction("bar:power", operation="adjust", value=60, action_nonce="known")
    obs_d: list[str] = []
    monkeypatch.setattr(c_d, "action_transaction", lambda n, **_kw: (obs_d.append(n), {"action_nonce": n, "transaction_state": "settled", "applied_value": 60})[1])
    res_d = c_d.act_transaction("bar:power", operation="adjust", value=60, action_nonce="known")
    assert res_d["deduplicated"] and res_d["applied_value"] == 60 and obs_d == ["known"] and len(posts_d) == 1

    for ret_mode in ("age", "streak"):
        r_dir = tmp_path / f"ret_{ret_mode}"
        r_dir.mkdir()
        c_r, _, _ = client_wire(monkeypatch)
        c_r.act_transaction("bar:power", operation="adjust", value=60, action_nonce="known")
        c_r._action_nonce_started["known"] = simulated_host_time.time() - (601 if ret_mode == "age" else 20)
        c_r._action_nonce_unknown_streak["known"] = 3 if ret_mode == "streak" else 1
        bef_cmd = copy.deepcopy(c_r._accepted_act_commands)
        cli._save_session(c_r, Namespace(), ClientState(str(r_dir)))
        fresh_r, _, _ = client_wire(monkeypatch)
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_select_cli_session", lambda *_a: fresh_r)
            rest_r = cli._make_session(Namespace(), ClientState(str(r_dir)))
        assert rest_r._accepted_act_commands == bef_cmd and rest_r._next_auto_action_nonce() == "known"
        assert rest_r._auto_action_nonce_retired["known"] == ("age_cap" if ret_mode == "age" else "unknown_streak")
        assert "known" not in rest_r._accepted_act_commands

    c_u = BridgeClient()
    c_u._get = lambda *_a, **_kw: (404, {})
    tx_u = c_u._wait_action_transaction("not-retained", timeout=0.1, unknown_is_pending=False).transaction
    assert tx_u["transaction_state"] == "acceptance_unknown" and tx_u["pending"] is False
    assert action_outcome(tx_u) == "unconfirmed" and action_exit_code(tx_u) == 3 and action_recovery(tx_u) == "state"

    _stub_handle_tool(monkeypatch, {"ok": True, "success": True, "label": "Continue", "transaction_state": "accepted", "action_nonce": "known"})
    assert cli.cmd_act(_wait_args(target="Continue", wait=False, timeout=None), FakeClientState()) == 0
    out_nw = capsys.readouterr().out
    assert "accepted" in out_nw and "not yet confirmed" in out_nw and "Acted" not in out_nw

    for idx_m, (fld, val) in enumerate((("action_started", float("nan")), ("action_started", float("inf")), ("action_started", 10**400), ("action_started", "yesterday"), ("action_unknown_streak", -1), ("action_unknown_streak", True))):
        m_dir = tmp_path / f"mal_{idx_m}"
        m_dir.mkdir()
        p_m = m_dir / ".vnflight_state.json"
        p_m.write_text(json.dumps({"http://localhost:1": {fld: {"known": val}}}), encoding="utf-8")
        assert ClientState(str(m_dir)).data == {} and not p_m.exists()


def test_d_cancelled_unsent_act_and_lost_reply_uncertainty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    import threading
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight import call_scope, handlers
    from vnflight.action_outcome import action_verdict

    for next_call in ("wait", "act"):
        mgr, client, _, _, _, _ = _inmem_bridge_client(tmp_path, f"cancel-act-{next_call}")
        game = mgr.get(client.credential.binding.slot_id)
        assert game is not None
        try:
            game.push_event({"type": "context", "context": "in_game"})
            game.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Attack", "Leave"]})
            ctx = handlers.HandlerContext(client)
            handlers.handle_state(ctx, {"format": "json", "brief": False})
            cancelled = threading.Event()
            orig_post = client._post
            attempted: list[Any] = []

            def _cancel_post(path, body, _op=orig_post, _at=attempted, _ev=cancelled, **kw):
                if path == "/command" and body.get("name") == "act":
                    _at.append(body)
                    _ev.set()
                return _op(path, body, **kw)

            tok = call_scope._CALL_CANCELLATION.set((cancelled, True))
            try:
                with monkeypatch.context() as mp:
                    mp.setattr(client, "_post", _cancel_post)
                    res = handlers.handle_act(ctx, {"target": "1", "wait": False})
            finally:
                call_scope._CALL_CANCELLATION.reset(tok)
            assert len(attempted) == 1 and action_verdict(res).kind == "refused" and res["mutation_may_have_applied"] is False
            assert not game.pending_commands and not game._act_transactions
            assert not client._uncertain_act_commands and client._next_auto_action_nonce() is None
            if next_call == "wait":
                handlers.handle_wait(ctx, {"timeout": 0, "format": "json"})
                assert not game.pending_commands and not game._act_transactions
            else:
                handlers.handle_act(ctx, {"target": "2", "wait": False})
                cmds = [r for r in game.pending_commands if r["name"] == "act"]
                assert len(cmds) == 1 and cmds[0]["args"]["label"] == "Leave"
        finally:
            game._durability.close()

    mgr_l, cl_l, _, _, _, _ = _inmem_bridge_client(tmp_path, "cancel-lost")
    gs_l = mgr_l.get(cl_l.credential.binding.slot_id)
    assert gs_l is not None
    try:
        gs_l.push_event({"type": "context", "context": "in_game"})
        gs_l.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Attack", "Leave"]})
        ev_l = threading.Event()
        orig_pl = cl_l._post
        sent_l: list[Any] = []

        def _lose_first(path, body, **kw):
            code, ans = orig_pl(path, body, **kw)
            if code == 200 and path == "/command" and body.get("name") == "act":
                sent_l.append(body)
                ev_l.set()
                return 0, {"reason": "lost_reply"}
            return code, ans

        tok_l = call_scope._CALL_CANCELLATION.set((ev_l, True))
        try:
            with monkeypatch.context() as mp:
                mp.setattr(cl_l, "_post", _lose_first)
                res_l = cl_l.act_transaction(1, action_nonce="already-sent")
        finally:
            call_scope._CALL_CANCELLATION.reset(tok_l)
        assert len(sent_l) == 1 and len(gs_l.pending_commands) == 1
        assert res_l["mutation_may_have_applied"] is True and action_verdict(res_l).kind == "unconfirmed"
        assert cl_l._next_auto_action_nonce() == "already-sent"
    finally:
        gs_l._durability.close()


def test_d_back_receipt_withholds_pending_decision_while_story_is_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from inmem_bridge_helpers import _inmem_bridge_client
    from host_spec_helpers import back_ready_dispatch as back_dispatch
    from vnflight import handlers
    from vnflight.mcp import _mcp_result_text

    for unread in (False, True):
        mgr_b, cl_b, _, _, _, _ = _inmem_bridge_client(tmp_path, f"back-unread-{unread}")
        gs_b = mgr_b.get(cl_b.credential.binding.slot_id)
        assert gs_b is not None
        try:
            gs_b.push_event({"type": "context", "context": "in_game"})
            gs_b.push_event({"type": "narration", "text": "What will you do with the sword?"})
            gs_b.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Sell it", "Keep it"]})
            raw_b = gs_b.get_state()
            story_b = next(r for r in raw_b["transcript"] if r["type"] == "narration")
            cl_b.cursor = raw_b["event_counter"]
            cl_b._prefetched_events = [story_b] if unread else []
            rcpt_b = dict(
                ok=True, success=True, presentation_ready=True,
                screen_content=raw_b.get("screen") or {}, game_state=raw_b.get("game_state") or {},
                **{k: raw_b.get(k) for k in ("context", "pending_request", "instance_id", "reset_generation", "decision")},
            )
            with monkeypatch.context() as mp:
                mp.setattr(handlers, "_handle_story_navigation_command", lambda *_a, _r=rcpt_b, **_kw: dict(_r))
                res_b = handlers.handle_back(handlers.HandlerContext(cl_b), {"format": "json"})
            assert res_b["success"] is True
            if unread:
                assert res_b["_data"]["unread_story"] is True and not res_b.get("pending") and cl_b._prefetched_events == [story_b]
            else:
                assert [r["label"] for r in res_b["pending"]["choices"]] == ["Sell it", "Keep it"]
        finally:
            gs_b._durability.close()

    for dlv in ("held", "unread", "delivered"):
        mgr_r, cl_r, _, _, _, _ = _inmem_bridge_client(tmp_path, f"back-rec-{dlv}")
        gs_r = mgr_r.get(cl_r.credential.binding.slot_id)
        assert gs_r is not None
        try:
            gs_r.push_event({"type": "context", "context": "in_game"})
            gs_r.push_event({"type": "narration", "text": "What will you do with the sword?"})
            gs_r.push_event(back_dispatch(gs_r, nonce="completed-back"))
            raw_r = cl_r.state()
            st_r = next(r for r in raw_r["transcript"] if r["type"] == "narration")
            cl_r.cursor = st_r["_seq"] - 1 if dlv == "unread" else raw_r["event_counter"]
            cl_r._prefetched_events = [st_r] if dlv == "held" else []
            res_r = handlers.handle_back(handlers.HandlerContext(cl_r), {"command_nonce": "completed-back", "format": "json", "_transport_deadline": simulated_host_time.monotonic() + 5})
            assert res_r["success"] is True and res_r["_seq"] > st_r["_seq"]
            if dlv == "delivered":
                assert res_r.get("pending") and "_seq" not in res_r["pending_request"]
            else:
                assert res_r["_data"]["unread_story"] is True and not res_r.get("pending")
                assert "Next" not in _mcp_result_text("back", {}, res_r, "text")
                assert gs_r.get_state()["transcript"][-1]["pending_request"]["choices"] == ["Next"]
        finally:
            gs_r._durability.close()


def test_d_cancelled_generic_commands_clear_or_retain_uncertain_tracking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    import threading
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight import call_scope
    from vnflight.action_outcome import action_verdict

    for cmd_nm in ("load", "resync"):
        mgr_g, cl_g, _, _, _, _ = _inmem_bridge_client(tmp_path, f"cancel-gen-{cmd_nm}")
        gs_g = mgr_g.get(cl_g.credential.binding.slot_id)
        assert gs_g is not None
        try:
            gs_g.push_event({"type": "context", "context": "in_game"})
            ev_g = threading.Event()
            orig_pg = cl_g._post
            tok_g = call_scope._CALL_CANCELLATION.set((ev_g, True))
            try:
                with monkeypatch.context() as mp:
                    mp.setattr(cl_g, "_post", lambda p, b, _op=orig_pg, _e=ev_g, **kw: (_e.set() if p == "/command" else None, _op(p, b, **kw))[1])
                    res_g = cl_g.command(cmd_nm, **({"slot": "1-1"} if cmd_nm == "load" else {}), _fresh_nonce="cancelled", _deadline=simulated_host_time.monotonic() + 5)
            finally:
                call_scope._CALL_CANCELLATION.reset(tok_g)
            assert action_verdict(res_g).kind == "refused" and not gs_g.pending_commands and not cl_g._uncertain_command_submissions and cl_g._pending_load is None
            with monkeypatch.context() as mp:
                mp.setattr(cl_g, "_wait_command_result", lambda *_a, **_kw: {"success": True})
                cl_g.command(cmd_nm, **({"slot": "1-2"} if cmd_nm == "load" else {}), _fresh_nonce="next-command", _deadline=simulated_host_time.monotonic() + 5)
            assert [(r["nonce"], r.get("args")) for r in gs_g.pending_commands] == [("next-command", {"slot": "1-2"} if cmd_nm == "load" else None)]
        finally:
            gs_g._durability.close()

    mgr_u, cl_u, _, _, _, _ = _inmem_bridge_client(tmp_path, "cancel-gen-uncertain")
    gs_u = mgr_u.get(cl_u.credential.binding.slot_id)
    assert gs_u is not None
    try:
        gs_u.push_event({"type": "context", "context": "in_game"})
        orig_pu = cl_u._post
        with monkeypatch.context() as mp:
            mp.setattr(cl_u, "_post", lambda p, b, **kw: (0, {"error": "lost reply"}) if (p == "/command" and orig_pu(p, b, **kw)[0] == 200) else orig_pu(p, b, **kw))
            assert action_verdict(cl_u.command("resync", _fresh_nonce="uncertain", _deadline=simulated_host_time.monotonic() + 5)).kind == "unconfirmed"
        ev_u = threading.Event()
        ev_u.set()
        tok_u = call_scope._CALL_CANCELLATION.set((ev_u, True))
        try:
            sub_u = cl_u._send_command("resync", nonce="uncertain", observe_only=True)
        finally:
            call_scope._CALL_CANCELLATION.reset(tok_u)
        assert sub_u.acceptance_unknown is True and "uncertain" in cl_u._uncertain_command_submissions and len(gs_u.pending_commands) == 1
    finally:
        gs_u._durability.close()


def test_d_takeover_bridgeclient_scripted_credential_handlercont() -> None:
    import threading
    from credential_helpers import scripted_credential
    from vnflight import call_scope, presentation_lane as lane
    from vnflight.call_scope import observation_superseded
    from vnflight.client import _superseded_reply
    from vnflight.handlers import HandlerContext, _act_result_after_takeover
    url = "http://127.0.0.1:18385"
    cl = BridgeClient(url, credential=scripted_credential(url))
    ctx = HandlerContext(cl)
    ctx._presentation_preempt_wait_seconds = 0.01
    entered, release = threading.Event(), threading.Event()
    results: list[Any] = []

    def _get_tx(path, params=None, timeout=0):
        if (params or {}).get("ack"):
            entered.set()
            assert release.wait(3) and observation_superseded()
            return _superseded_reply()
        n = params["action_nonce"]
        return 200, {"transaction": {"action_nonce": n, "action_id": 1 if n == "old" else 2, "transaction_state": "settled", "delivery_end": 1, "events": [{"type": "process_exiting", "_seq": 3, "action_id": 1}] if n == "old" else []}}

    cl._get = _get_tx

    @lane.presentation_wait
    def _obs(_ctx, _params):
        got = cl.wait(timeout=2, action_nonce="old")
        return {"stream_closed": got.stream_closed, "interrupted_wait": got.interrupted}

    th = threading.Thread(target=lambda: results.append(lane.run_public_tool(ctx, "wait", {}, _obs)))
    th.start()
    assert entered.wait(2)
    tr = lane.run_presentation_transition(ctx, lambda: (cl.reset_binding(), cl.bind_credential(scripted_credential(url, slot=2)), setattr(cl, "instance_id", "replacement"), {"ok": True})[3], preemptible=True, transition_name="bridge_connect")
    assert tr["presentation_lane_preempted"]
    release.set()
    th.join(3)
    assert not th.is_alive() and results[0]["presentation_lane_superseded"] and results[0]["stream_closed"] is True
    assert cl._stream_closed_seen is False and cl.wait(timeout=1, action_nonce="new").stream_closed is False


def test_d_takeover_bridgeclient_reset_scripted_credential() -> None:
    from credential_helpers import scripted_credential
    from host_spec_helpers import MockClient
    from vnflight import call_scope, presentation_lane as lane
    from vnflight.action_outcome import finalize_action_result
    from vnflight.client import _superseded_reply
    from vnflight.handlers import HandlerContext, _act_result_after_takeover
    url = "http://127.0.0.1:18385"

    for sub_case in ("finish", "poll_pending", "down_probe", "final_wait"):
        c_s = BridgeClient(url, credential=scripted_credential(url))
        flg = [False]
        tok_s = call_scope._OBSERVATION_GUARD.set((lambda f=flg: f[0], lambda f=flg: f[0]))
        try:
            if sub_case == "finish":
                c_s._stream_closed_seen = True
                c_s._get = lambda *_a, **_kw: (200, {"transaction": {"action_nonce": "old", "action_id": 1, "transaction_state": "accepted"}})
                got_s = c_s._wait_action_transaction("old", timeout=1, on_events=lambda _e, f=flg: f.__setitem__(0, True))
                assert got_s.interrupted and not got_s.stream_closed and c_s._stream_closed_seen
            elif sub_case == "poll_pending":
                c_s._acted_request_id = "replacement-request"
                c_s._get = lambda *_a, f=flg, **_kw: (f.__setitem__(0, True), _superseded_reply())[1]
                assert c_s._poll_pending(retries=1, delay=0) is None and c_s._acted_request_id == "replacement-request"
            elif sub_case == "down_probe":
                c_s._bridge_up, c_s._down_notified = False, True
                c_s._request = lambda *_a, c=c_s, f=flg, **_kw: (f.__setitem__(0, True), setattr(c, "_bridge_up", True), setattr(c, "_reconnected", True), _superseded_reply())[3]
                assert c_s.wait(timeout=0.5, ordinary_only=True).interrupted and c_s._reconnected
            else:
                c_s._bridge_up, c_s._consecutive_failures = True, 1
                c_s._request = lambda *_a, c=c_s, f=flg, **_kw: (f.__setitem__(0, True), setattr(c, "_stream_closed_seen", True), setattr(c, "_consecutive_failures", 0), _superseded_reply())[3]
                c_s.poll = lambda *_a, **_kw: []
                got_fw = c_s.wait(timeout=0, ordinary_only=True)
                assert got_fw.interrupted and not got_fw.stream_closed
        finally:
            call_scope._OBSERVATION_GUARD.reset(tok_s)

    adm_d = {"action_nonce": "owned-drag", "transaction_state": "accepted", "operation": "drag", "execution_pending": True, "pending": True, "ok": True, "success": True, "delivery": "sent", "retry_safe": False}
    for rcpt_d, exp_st, exp_out in (
        ({"action_nonce": "owned-drag", "transaction_state": "settled", "operation": "drag", "execution_pending": False, "pending": False, "execution_applied": True, "ok": True, "success": True, "delivery": "sent", "drag_phase": "completed", "release_delivered": True}, "settled", "applied"),
        ({"action_nonce": "owned-drag", "transaction_state": "failed", "operation": "drag", "execution_pending": False, "pending": False, "execution_applied": False, "error": "Refused"}, "failed", "failed"),
        ({"action_nonce": "owned-drag", "transaction_state": "accepted", "operation": "drag"}, "accepted", "pending"),
        ({"action_nonce": "someone-else", "transaction_state": "settled", "execution_pending": False, "operation": "drag"}, "accepted", "pending"),
    ):
        r_to = finalize_action_result(lane.run_public_tool(HandlerContext(MockClient()), "drag", {}, lambda *_a, r=rcpt_d: (_ for _ in ()).throw(lane._PresentationSuperseded(_act_result_after_takeover(adm_d, {"transaction": r})))))
        assert r_to["transaction_state"] == exp_st and (r_to["action_outcome"] == "applied") is (exp_out == "applied")


def test_d_back_to_back_loads_and_carried_story_across_mcp_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from argparse import Namespace
    from credential_helpers import scripted_credential
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight import cli, handlers
    from vnflight.lib import ClientState

    def _rest(gen: int, bnd: int) -> dict[str, Any]:
        return {"instance_id": "i1", "reset_generation": gen, "restoration": {"instance_id": "i1", "reset_generation": gen, "boundary_seq": bnd, "ready": True}}

    def _row_l(s: int, k: str = "narration") -> dict[str, Any]:
        return {"type": k, "_seq": s, "text": f"line {s}"}

    c_bb = BridgeClient("http://127.0.0.1:18385", credential=scripted_credential("http://127.0.0.1:18385"))
    c_bb.instance_id, c_bb._instance_reset_generation, c_bb.cursor = "i1", 1, 870
    c_bb._observe_instance(_rest(2, 871))
    c_bb.cursor = 929
    c_bb._hold_events([_row_l(s) for s in range(871, 929)])
    assert c_bb._take_held_events()
    c_bb._observe_instance(_rest(3, 930))
    c_bb._get = lambda *_a, **_kw: (200, dict(_rest(3, 930), status="running", transcript_floor=930, transcript_floor_reason="reset", transcript=[_row_l(930), _row_l(931)]))
    evs_bb = c_bb.poll(timeout=0, one_shot=True)
    assert [e for e in evs_bb if e.get("event_gap")] == [] and [e["_seq"] for e in evs_bb] == [930, 931]

    for bnd_s, flr_s, exp_txt in ((871, 900, "no longer available"), (950, 900, "from before the load")):
        c_g = BridgeClient("http://127.0.0.1:18385", credential=scripted_credential("http://127.0.0.1:18385"))
        c_g.instance_id, c_g._instance_reset_generation, c_g.cursor = "i1", 1, 870
        c_g._observe_instance(_rest(2, bnd_s))
        c_g._get = lambda *_a, b=bnd_s, f=flr_s, **_kw: (200, dict(_rest(2, b), status="running", transcript_floor=f, transcript_floor_reason="reset", transcript=[_row_l(max(b, f))]))
        gaps_g = [e for e in c_g.poll(timeout=0, one_shot=True) if e.get("event_gap")]
        assert [(e["gap_from"], e["gap_to"]) for e in gaps_g] == [(871, 899)] and exp_txt in gaps_g[0]["text"]

    for entry in ("mcp", "cli"):
        mgr_c, cl_c, _, _, _, MemCl = _inmem_bridge_client(tmp_path, f"carry-{entry}")
        gs_c = mgr_c.get(cl_c.credential.binding.slot_id)
        assert gs_c is not None
        try:
            gs_c.push_event({"type": "context", "context": "in_game"})
            gs_c.push_event({"type": "narration", "text": "Read line one."})
            assert "Read line one." in handlers.render_tool_result_text(handlers.handle_tool(handlers.HandlerContext(cl_c), "wait", {"timeout": 1}))
            gs_c.push_event({"type": "narration", "text": "Unread closing line."})
            gs_c.push_event({"type": "notification", "text": "Achievement unlocked"})
            if entry == "cli":
                cli._save_session(cl_c, Namespace(), ClientState(str(tmp_path / "cli_carry")))
            assert gs_c.reset(source={"_shim_instance": "old", "carry_story": True})
            gs_c.push_event({"type": "game_started"})
            gs_c.push_event({"type": "narration", "text": "New cycle line."})
            if entry == "cli":
                fr_c = MemCl(cl_c.bridge_url, credential=cl_c.credential)
                with monkeypatch.context() as mp:
                    mp.setattr(cli, "_select_cli_session", lambda *_a: fr_c)
                    cl_c = cli._make_session(Namespace(), ClientState(str(tmp_path / "cli_carry")))
            ctx_c = handlers.HandlerContext(cl_c)
            shown_c = handlers.render_tool_result_text(handlers.handle_tool(ctx_c, "wait", {"timeout": 1})) + handlers.render_tool_result_text(handlers.handle_tool(ctx_c, "wait", {"timeout": 1}))
            assert "Read line one." not in shown_c and shown_c.count("Unread closing line.") == 1 and shown_c.count("Achievement unlocked") == 1 and shown_c.count("New cycle line.") == 1
        finally:
            gs_c._durability.close()


def test_d_carried_story_cap_and_rebind_forgets_reset_gap_cursor(
    simulated_host_time: Any,
) -> None:
    import json
    from vnflight.bridge import GameState
    from vnflight.client import preserve_prefetched_events, transcript_gap

    gs_p = GameState()
    try:
        cap_c = GameState._MAX_CARRIED_STORY_ROWS
        gs_p.transcript.extend([{"type": "choice_request", "id": "r1", "_seq": 1}] + [{"type": "notification" if s % 2 else "narration", "text": f"Row {s}", "_seq": s} for s in range(2, cap_c + 5)])
        gs_p.event_counter = cap_c + 4
        assert gs_p.reset(source={"_shim_instance": "old", "carry_story": True}) and len(gs_p.transcript) == cap_c
        assert transcript_gap(1, gs_p.transcript_floor, gs_p.transcript_floor_reason) == (2, gs_p.transcript[0]["_seq"] - 1)
    finally:
        gs_p._durability.close()

    gs_flt = GameState()
    try:
        gs_flt.transcript.extend([
            {"type": "screen_content", "_seq": 1},
            {"type": "narration", "text": "overlay", "passive_overlay_snapshot": True, "_seq": 2},
            {"type": "narration", "text": "unseq", "_seq": None},
            {"type": "narration", "text": "kept", "_seq": 4},
        ])
        gs_flt.event_counter = 4
        assert gs_flt.reset(source={"_shim_instance": "old", "carry_story": True})
        assert [(r["type"], r.get("text")) for r in gs_flt.transcript] == [("narration", "kept")]
    finally:
        gs_flt._durability.close()

    cl_nu = BridgeClient("http://127.0.0.1:1")
    cl_nu._note_abandoned_unread([{"type": "narration", "_seq": None}, {"type": "narration", "_seq": 4}])
    assert cl_nu._load_parked_unread == [4]
    tx_gets: list[Any] = []
    def _tx_get_once(p: str, params: Any = None, **_kw: Any) -> Any:
        tx_gets.append((p, params))
        assert len(tx_gets) == 1, "timeout=0 must perform at most one lookup"
        return (200, {"transaction": {"action_nonce": "n0", "action_id": 1, "transaction_state": "accepted"}})
    cl_nu._get = _tx_get_once
    assert cl_nu._wait_action_transaction("n0", timeout=0).transaction["transaction_state"] == "accepted" and len(tx_gets) == 1

    for rebind_kind in ("dynamic", "bridge"):
        games_r = {"/1": GameState(), "/2": GameState()}
        try:
            cl_rb = BridgeClient("http://127.0.0.1:1")
            cl_rb.slot_prefix, cl_rb._dynamic_slot_selector = "/1", "latest:synthetic"
            cl_rb._select_slot = lambda _sel: {"slot_id": 1}
            cl_rb._get = lambda p, params=None, **_kw: (200, json.loads(json.dumps(games_r[cl_rb.slot_prefix].get_state(since=int((params or {}).get("since", 0))), default=str))) if p == "/state" else (404, None)
            for i in range(4):
                games_r["/1"].push_event({"type": "narration", "text": f"A {i}"})
            assert len(cl_rb.poll(timeout=0.2, one_shot=True)) == 4
            games_r["/1"].push_event({"type": "user_choice", "choice": "Pick", "text": "Pick"})
            rows_pk = games_r["/1"].get_state(since=cl_rb.cursor)["transcript"]
            cl_rb.cursor = rows_pk[-1]["_seq"]
            preserve_prefetched_events(cl_rb, rows_pk)
            assert games_r["/1"].reset(source={"_shim_instance": "old", "carry_story": True})
            cl_rb.state()
            assert cl_rb._reset_gap_cursor == 5
            for i in range(3):
                games_r["/2"].push_event({"type": "narration", "text": f"B {i}"})
            if rebind_kind == "dynamic":
                cl_rb._select_slot = lambda _sel: {"slot_id": 2}
                cl_rb._refresh_dynamic_slot(force=True)
            else:
                cl_rb.reset_binding()
                cl_rb.slot_prefix = "/2"
            assert [e.get("text") for e in cl_rb.poll(timeout=0.2, one_shot=True)] == ["B 0", "B 1", "B 2"]
        finally:
            games_r["/1"]._durability.close()
            games_r["/2"]._durability.close()

def test_do_raw_act_preserves_prefetched_and_polled_unread_story(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as py_time
    from vnflight.client import BridgeClient, _CommandSubmission

    for retained in (False, True):
        cl1 = BridgeClient("http://127.0.0.1:9")
        story1 = {"type": "dialogue", "text": "Not yet delivered", "_seq": 10}
        cl1._prefetched_events = [story1]
        rcp1 = {"type": "command_result", "command": "act", "nonce": "raw", "success": True}
        with monkeypatch.context() as mp:
            mp.setattr(cl1, "_get", lambda *_a, **_k: (200, {}))
            mp.setattr(cl1, "_post", lambda *_a, **_k: (200, {"ok": True}))
            mp.setattr(cl1, "_send_command", lambda *_a, _ret=retained, _r=rcp1, **_k: _CommandSubmission(True, "accepted", response={"command_result": _r} if _ret else {}))
            mp.setattr(cl1, "_wait_command_result", lambda *_a, _r=rcp1, **_k: _r)
            assert cl1.command("act", _fresh_nonce="raw", target=1)["success"] is True
        assert cl1._prefetched_events == [story1]

    for succ in (False, True):
        cl2 = BridgeClient("http://127.0.0.1:9")
        story2 = {"type": "narration", "text": "Unread bridge story", "_seq": 9}
        rcp2 = {"type": "command_result", "command": "act", "nonce": "raw", "_seq": 11, "success": succ}
        with monkeypatch.context() as mp:
            mp.setattr(cl2, "_get", lambda *_a, **_k: (200, {"event_counter": 10, "reset_generation": 0}))
            mp.setattr(cl2, "_post", lambda *_a, **_k: (200, {"ok": True}))
            mp.setattr(cl2, "_send_command", lambda *_a, **_k: _CommandSubmission(True, "queued"))
            mp.setattr(cl2, "poll", lambda *_a, _s=story2, _r=rcp2, **_k: [_s, _r])
            assert cl2.command("act", _fresh_nonce="raw", _deadline=py_time.monotonic() + 1, target=1) is rcp2
        assert cl2._take_held_events() == [story2]


def test_carry_story_keeps_rendered_status_rows_and_drops_bookkeeping(tmp_path: Path) -> None:
    from vnflight.bridge import GameState
    from vnflight.client import transcript_gap

    rows = [
        {"type": "choice_request", "id": "r1", "_seq": 1},
        {"type": "request_resolved", "id": "r1", "value": "Go", "_seq": 2},
        {"type": "narration", "text": "Line one.", "_seq": 3},
        {"type": "notification", "text": "Achievement: The End", "_seq": 4},
        {"type": "stats_update", "changed": {"gold": 9}, "previous": {"gold": 4}, "_seq": 5},
        {"type": "inventory_update", "added": ["Key"], "_seq": 6},
        {"type": "command_result", "nonce": "x", "command": "save", "_seq": 7},
        {"type": "context", "context": "in_game", "_seq": 8},
        {"type": "text_overlay", "text": "THE END", "_seq": 9},
        {"type": "ending", "ending_id": "good", "_seq": 10},
        {"type": "dialogue", "character": "A", "text": "Line two.", "_seq": 11},
    ]
    game = GameState(storage_dir=str(tmp_path))
    game.transcript.extend(rows)
    game.event_counter = max(row["_seq"] for row in rows)
    try:
        assert game.reset(source={"_shim_instance": "old", "carry_story": True})
        kept = [row["_seq"] for row in game.transcript]
        assert kept == [2, 3, 4, 5, 6, 9, 10, 11]
        assert transcript_gap(1, game.transcript_floor, game.transcript_floor_reason) is None
    finally:
        game._durability.close(5)
        game._close_log()


@pytest.mark.parametrize(
    "parked",
    [
        {"type": "notification", "text": "You received: Synthetic key"},
        {"type": "user_choice", "choice": "Synthetic pick", "text": "Synthetic pick"},
        {"type": "stats_update", "stats": {"gold": 5}},
    ],
)
def test_carried_restart_shows_parked_non_story_rows_once(parked: dict[str, Any]) -> None:
    import json as py_json
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient, preserve_prefetched_events

    game = GameState()
    try:
        client = BridgeClient("http://127.0.0.1:1")

        def get(path, params=None, timeout=3.0, **kw):
            if path != "/state":
                return 404, None
            since = int((params or {}).get("since", 0))
            return 200, py_json.loads(py_json.dumps(game.get_state(since=since), default=str))

        client._get = get
        client._refresh_dynamic_slot = lambda: None
        client.poll(timeout=0.2, one_shot=True)
        game.push_event({"type": "narration", "text": "Synthetic shown line."})
        client.poll(timeout=0.2, one_shot=True)
        game.push_event(dict(parked))
        game.push_event({"type": "narration", "text": "Synthetic unread line."})
        rows = game.get_state(since=client.cursor)["transcript"]
        client.cursor = max(e["_seq"] for e in rows)
        preserve_prefetched_events(client, rows)
        assert game.reset(source={"_shim_instance": "old", "carry_story": True})
        events = client.poll(timeout=0.2, one_shot=True) + client.poll(timeout=0.2, one_shot=True)
        assert [(e.get("type"), e.get("_seq")) for e in events] == [(parked["type"], 2), ("narration", 3)]
        assert not any(e.get("event_gap") for e in events)
    finally:
        game._durability.close(5)
        game._close_log()


def _input_delivery_pair() -> tuple[Any, dict[str, Any]]:
    from vnflight.bridge import GameState

    state = GameState()
    state.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    action = {
        "type": "input",
        "request_id": "name",
        "text": "Alex",
        "instance_id": state.instance_id,
        "reset_generation": state.reset_generation,
    }
    return state, action


def test_lost_action_response_redelivers_until_correlated_native_return() -> None:
    state, action = _input_delivery_pair()
    assert state.get_input_result("name")["status"] == "available"
    assert state.submit_action(action)[0]
    first = state.consume_action("name")
    assert state.consume_action("name") == first
    assert state.get_input_result("name")["status"] == "pending"
    assert not state.get_input_result("name")["success"]
    assert state.submit_action(dict(action))[0]
    assert not state.submit_action(dict(action, text="Other"))[0]
    outcome = {
        "type": "input_resolved",
        "request_id": "name",
        "input_nonce": first["input_nonce"],
        "success": True,
        "value": "ALEX",
        "resolved_by": "external",
    }
    state.push_event(dict(outcome, input_nonce="wrong"))
    assert state.consume_action("name") == first
    state.push_event(outcome)
    assert state.consume_action("name") is None
    result = state.get_input_result("name")
    assert result["success"] and result["status"] == "resolved"
    assert result["submitted_text"] == "Alex" and result["value"] == "ALEX"
    count = state.event_counter
    state.push_event(dict(outcome))
    assert state.event_counter == count
    assert state.submit_action(dict(action))[0]
    assert state.consume_action("name") is None


def test_native_cancel_and_human_input_are_distinct_from_submitted_success() -> None:
    state, action = _input_delivery_pair()
    assert state.submit_action(action)[0]
    state.push_event(
        {
            "type": "input_resolved",
            "request_id": "name",
            "input_nonce": action["input_nonce"],
            "success": False,
            "reason": "context_abandoned",
            "resolved_by": "external",
        }
    )
    assert state.get_input_result("name")["status"] == "cancelled"
    assert state.pending_request is None and state.consume_action() is None
    state.set_pending_request({"type": "input_request", "id": "human"})
    state.push_event({"type": "input_resolved", "request_id": "human", "success": True, "value": "Sam", "resolved_by": "user"})
    assert state.get_input_result("human")["submitted_text"] is None
    assert not state.submit_action(dict(action, request_id="human", text="Sam"))[0]


def test_native_user_can_resolve_before_accepted_action_is_fetched() -> None:
    state, action = _input_delivery_pair()
    assert state.submit_action(action)[0]
    state.push_event(
        {"type": "input_resolved", "request_id": "name", "success": True, "value": "Human name", "resolved_by": "user"}
    )
    result = state.get_input_result("name")
    assert result["status"] == "resolved" and result["input_nonce"] == action["input_nonce"]
    assert result["value"] == "Human name" and result["resolved_by"] == "user"
    assert state.consume_action("name") is None


def test_native_cancellation_before_delivery_does_not_claim_execution() -> None:
    state, action = _input_delivery_pair()
    assert state.submit_action(action)[0]
    state.push_event(
        {
            "type": "input_resolved",
            "request_id": "name",
            "success": False,
            "reason": "Input context was abandoned before delivery",
        }
    )
    result = state.get_input_result("name")
    assert result["status"] == "cancelled" and not result["success"]
    assert state.consume_action("name") is None


def test_duplicate_source_identity_cannot_mutate_input_outcome() -> None:
    state, action = _input_delivery_pair()
    assert state.submit_action(action)[0]
    state.push_event({"type": "narration", "text": "Already received", "_source_id": "shim", "_source_seq": 10})
    state.push_event(
        {
            "type": "input_resolved",
            "request_id": "name",
            "success": True,
            "input_nonce": action["input_nonce"],
            "value": "Alex",
            "resolved_by": "external",
            "_source_id": "shim",
            "_source_seq": 10,
        }
    )
    assert state.get_input_result("name")["status"] == "pending"
    assert state.consume_action("name") is not None


@pytest.mark.parametrize("terminal", ["resolved", "reset", "replacement"])
def test_late_request_publication_cannot_resurrect_terminal_input(terminal: str) -> None:
    state, action = _input_delivery_pair()
    assert state.submit_action(action)[0]
    accepted = state.consume_action("name")
    assert state.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    assert state.consume_action("name") == accepted
    if terminal == "resolved":
        state.push_event(
            {
                "type": "input_resolved",
                "request_id": "name",
                "success": True,
                "input_nonce": accepted["input_nonce"],
                "value": "Alex",
                "resolved_by": "external",
            }
        )
    elif terminal == "reset":
        state.reset()
    else:
        state.set_pending_request({"type": "input_request", "id": "new"})
    pending_before = state.pending_request
    assert state.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    assert state.pending_request == pending_before
    assert state.consume_action("name") is None


@pytest.mark.parametrize("resolve", [False, True])
def test_request_history_keeps_identity_without_wide_screen_payload_or_caller_mutation(resolve: bool) -> None:
    import json as py_json
    from vnflight.bridge import GameState

    game = GameState()
    game._max_transcript = 16
    try:
        for index in range(120):
            request = {
                "type": "choice_request",
                "id": f"r{index}",
                "logical_request_id": f"l{index}",
                "choices": ["Next"],
                "inventory": [{"name": f"item-{index}-{n}", "description": "x" * 400} for n in range(64)],
            }
            game.set_pending_request(request)
            assert game.get_pending_request()["inventory"] == request["inventory"]
            if resolve:
                game.push_event({"type": "choice_resolved", "request_id": request["id"], "index": 1, "label": "Next"})
            assert len(request["inventory"]) == 64
        assert len(game.requests_by_id) == 120
        assert len(py_json.dumps(game.requests_by_id)) < 40000
        assert all("inventory" not in row["request"] and "choices" not in row["request"] for row in game.requests_by_id.values())
        assert len(game.transcript) <= 16
    finally:
        game._close_log()


@pytest.mark.parametrize("identity_field", ["logical_request_id", "reissue_root_request_id", "reissued_from_request_id"])
def test_compact_alias_accepts_late_resolution_without_reopening(identity_field: str) -> None:
    from vnflight.bridge import GameState

    game = GameState()
    old = {"type": "choice_request", "id": "old", "choices": ["Next"], identity_field: "native"}
    game.set_pending_request(dict(old))
    game.set_pending_request({"type": "choice_request", "id": "new", "logical_request_id": "native", "choices": ["Next"]})
    game.push_event({"type": "choice_resolved", "request_id": "old", "label": "Next"})
    assert game.pending_request is None
    count = game.event_counter
    game.set_pending_request({"type": "choice_request", "id": "new", "choices": ["Next"]})
    game.push_event({"type": "choice_resolved", "request_id": "new", "label": "Next"})
    assert game.pending_request is None and game.event_counter == count
