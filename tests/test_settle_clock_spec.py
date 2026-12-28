"""Contract specification and state-machine tests for ``vnflight.settle``.

Covers every stabilization, signature, and story-clock contract in ``settle.py``
with virtual monotonic clocks (zero ``time.sleep``, zero HTTP servers):

- C1: ``button_labels``, ``is_single_enter_screen``, ``poll_preserving_events``,
  and ``restore_prefetched_events`` fault containment.
- C2: ``_utility_selection_signature``, ``screen_signature``,
  ``rendered_state_signature``, ``rendered_action_surface_signature``
  (including state-vs-wait parity with/without modal overlays), and
  ``rendered_ended``.
- C3: ``wait_for_stable_change`` virtual-clock stabilization, A->B->A
  reversion reset, ``accept`` rejection reset, ``return_initial_when_stable``
  (only without ``accept``), ``initial_signature`` override, ``None`` fetches,
  and cooperative interruption / ``call_scope`` cancellation.
- C4: ``StoryWindow`` arrival deduplication, digit-run ticker normalization,
  passive-overlay growth vs scrolling vs static-heading rejection, FIFO eviction
  at 32 panels and 1024 screen lines, and idle/cap/deadline boundaries.
- C5: ``WaitStoryHandback`` + ``STORY_READ`` nested callback sharing,
  caller-batch-first delivery, inner callback short-circuit, answered &
  batch-spent request suppression, ``_auto_advancing`` pass-through,
  ``caption_probe`` ("first" vs steady), ``poll_budget`` clamping, and
  ``handlers._StoryWindow`` / ``handlers._WaitStoryHandback`` clock bridging.
- C6: Hypothesis ``RuleBasedStateMachine``s for ``wait_for_stable_change`` and
  ``StoryWindow`` / ``WaitStoryHandback``.
"""
from __future__ import annotations
from vnflight import act_settle_handlers as _act_settle_handlers

import time
from types import SimpleNamespace
from typing import Any

from hypothesis import example, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight import call_scope, handlers
from vnflight.settle import (
    STORY_READ,
    StoryWindow,
    WaitStoryHandback,
    _utility_selection_signature,
    button_labels,
    is_single_enter_screen,
    poll_preserving_events,
    rendered_action_surface_signature,
    rendered_ended,
    rendered_state_signature,
    restore_prefetched_events,
    screen_signature,
    wait_for_stable_change,
)


# ---------------------------------------------------------------------------
# C1: Button labels, single Enter shell, and non-consuming event polls
# ---------------------------------------------------------------------------


def test_c1_button_labels_and_single_enter_screen(monkeypatch: pytest.MonkeyPatch):
    from vnflight import settle as sm

    slept_c1: list[float] = []
    monkeypatch.setattr(sm.time, "sleep", lambda _s: pytest.fail("explicit sleep callback must be used"))
    t_c1 = [0.0]
    vals_c1 = iter(["a", "b", "b"])
    assert (
        wait_for_stable_change(
            fetch=lambda: next(vals_c1, "b"),
            signature=lambda v: (v,),
            initial="a",
            timeout=1.0,
            settle_delay=0.2,
            poll_interval=0.25,
            clock=lambda: t_c1[0],
            sleep=lambda s: (slept_c1.append(s), t_c1.__setitem__(0, t_c1[0] + s))[0],
        )
        == "b"
    )
    assert slept_c1
    monkeypatch.undo()

    assert button_labels(None) == []
    assert button_labels({}) == []
    assert is_single_enter_screen(None) is False
    assert is_single_enter_screen({"buttons": []}) is False
    assert is_single_enter_screen({"buttons": [{"label": "   "}, {"label": "  Enter  "}]}) is True
    assert button_labels({"buttons": [{"label": ""}, {"label": "  Enter  "}, {}]}) == ["Enter"]
    assert is_single_enter_screen({"buttons": [{"label": "Enter"}, {"label": "Cancel"}]}) is False
    assert is_single_enter_screen({"buttons": [{"label": "enter"}]}) is False


def test_c1_poll_preserving_events_and_restore_fault_isolation():
    class FakeClient:
        def __init__(self):
            self._prefetched_events = [{"type": "narration", "text": "older", "_seq": 1}]
            self.calls = []

        def poll(self, timeout=0.0, include_prefetched=True):
            self.calls.append((timeout, include_prefetched))
            return [{"type": "narration", "text": "newer", "_seq": 2}]

    client = FakeClient()
    events = poll_preserving_events(client, timeout=0.25, include_prefetched=False)
    assert events == [{"type": "narration", "text": "newer", "_seq": 2}]
    assert client.calls == [(0.25, False)]
    assert [e["text"] for e in client._prefetched_events] == ["newer", "older"]

    # Empty list is a no-op; broken target swallows exception cleanly.
    class ReadOnlyClient:
        @property
        def _prefetched_events(self):
            raise RuntimeError("boom")

    restore_prefetched_events(ReadOnlyClient(), [])
    restore_prefetched_events(ReadOnlyClient(), [{"type": "narration"}])


# ---------------------------------------------------------------------------
# C2: Utility selection, screen/state/action-surface signatures & rendered_ended
# ---------------------------------------------------------------------------


def test_c2_utility_selection_signature_filters_choices_inputs_and_story_actions():
    items = [
        "not-a-dict",
        {"screen": "prefs", "label": "No is_selected"},
        {"screen": "prefs", "display_label": "Mute", "label": "RawMute", "is_selected": 1, "type": "toggle"},
        {"screen": "prefs", "label": "FallbackLabel", "is_selected": 0, "type": "button"},
        {"screen": "choice", "display_label": "Pick A", "is_selected": True, "type": "choice"},
        {"screen": "input", "display_label": "Name", "is_selected": True, "type": "input"},
    ]
    for nav_action in ("Return", "ChoiceReturn", "Jump", "Call", "Start"):
        items.append({"screen": "hud", "display_label": nav_action, "is_selected": True, "action_names": [nav_action]})
        items.append({"screen": "hud", "display_label": nav_action + "2", "is_selected": True, "actions": [nav_action]})

    sig = _utility_selection_signature(items)
    assert sig == (
        ("prefs", "Mute", True),
        ("prefs", "FallbackLabel", False),
    )


def test_c2_screen_signature_distinguishes_every_tracked_dimension():
    assert screen_signature(None) == ()
    assert screen_signature({}) == ()

    base = {
        "screens": ["inv"],
        "overlay_active": False,
        "modal_screens": [],
        "buttons": [{"label": "Use", "screen": "inv", "actions": ["SetField"], "action_strs": ["x=1"], "is_selected": False}],
        "interactions": [{"display_label": "Use", "type": "item", "category": "bag", "disabled": False, "is_selected": False}],
        "texts": ["  Gold: 5  "],
    }
    base_sig = screen_signature(base)

    variants = [
        dict(base, screens=["inv", "hud"]),
        dict(base, overlay_active=True),
        dict(base, modal_screens=["confirm"]),
        dict(base, buttons=[{"label": "Drop", "screen": "inv", "actions": ["SetField"], "action_strs": ["x=1"], "is_selected": False}]),
        dict(base, buttons=[{"label": "Use", "screen": "other", "actions": ["SetField"], "action_strs": ["x=1"], "is_selected": False}]),
        dict(base, buttons=[{"label": "Use", "screen": "inv", "actions": ["ToggleField"], "action_strs": ["x=1"], "is_selected": False}]),
        dict(base, buttons=[{"label": "Use", "screen": "inv", "actions": ["SetField"], "action_strs": ["x=2"], "is_selected": False}]),
        dict(base, buttons=[{"label": "Use", "screen": "inv", "actions": ["SetField"], "action_strs": ["x=1"], "is_selected": True}]),
        dict(base, interactions=[{"display_label": "Drop", "type": "item", "category": "bag", "disabled": False, "is_selected": False}]),
        dict(base, interactions=[{"display_label": "Use", "type": "nav", "category": "bag", "disabled": False, "is_selected": False}]),
        dict(base, interactions=[{"display_label": "Use", "type": "item", "category": "nav", "disabled": False, "is_selected": False}]),
        dict(base, interactions=[{"display_label": "Use", "type": "item", "category": "bag", "disabled": True, "is_selected": False}]),
        dict(base, interactions=[{"display_label": "Use", "type": "item", "category": "bag", "disabled": False, "is_selected": True}]),
        dict(base, texts=["Gold: 6"]),
    ]
    for variant in variants:
        assert screen_signature(variant) != base_sig
    # Surrounding whitespace on texts is stripped.
    assert screen_signature(dict(base, texts=["Gold: 5"])) == base_sig


def test_c2_rendered_ended_signature_action():
    assert rendered_ended(None) is False
    assert rendered_ended("bad") is False
    assert rendered_ended({"_data": "bad"}) is False
    assert rendered_ended({"stream_closed": True}) is True
    assert rendered_ended({"_data": {"stream_closed": True}}) is True
    assert rendered_ended({"_data": {"_closure_pending": True}}) is True
    assert rendered_ended({"_data": {"status": "ended"}}) is True
    assert rendered_ended({"_data": {"status": "running"}}) is False

    base_state = {
        "text": "Story",
        "pending": "1. Go",
        "buttons": "2. Map",
        "brief": "In town",
        "_footer": "HP 10",
        "_data": {
            "status": "waiting_for_input",
            "pending": {"id": "req-1", "choices": [{"label": "Go", "disabled": False}, "Plain"]},
            "buttons": [{"label": "Map", "screen": "hud", "disabled": False, "is_selected": False}],
            "_interactions": [{"display_label": "Map", "screen": "hud", "is_selected": False}],
            "_modal_overlay_screens": ["map_modal"],
        },
    }
    s_sig = rendered_state_signature(base_state)
    for field, val in [
        ("text", "Other"),
        ("pending", "1. Stay"),
        ("buttons", "2. Bag"),
        ("brief", "Elsewhere"),
        ("_footer", "HP 9"),
    ]:
        assert rendered_state_signature(dict(base_state, **{field: val})) != s_sig
    assert rendered_state_signature(None) != s_sig

    # Action-surface signature ignores story text, brief, status, and footer (state vs wait parity),
    # while tracking request id (_pending_raw overrides pending), choice labels/disabled, button
    # labels/screen/disabled, utility selection, modal overlay tags, and rendered_ended.
    a_sig = rendered_action_surface_signature(base_state)
    wait_shaped = {
        "text": "Completely different narration",
        "brief": "",
        "_footer": "Different ticking clock",
        "pending": "1. Go",
        "buttons": "2. Map",
        "_data": dict(base_state["_data"], status={"auto": False}),
    }
    assert rendered_action_surface_signature(wait_shaped) == a_sig

    # _pending_raw id precedence & non-dict / None fallbacks
    assert a_sig[1] == (("Go", False), ("Plain", False))
    with_raw = dict(base_state, _pending_raw={"id": "raw-9"})
    assert rendered_action_surface_signature(with_raw)[0] == "raw-9"
    non_dict_pending = {"_data": {"pending": "not-dict", "_pending_raw": "not-dict", "buttons": ["bad", {"label": "Ok"}]}}
    sig_nd = rendered_action_surface_signature(non_dict_pending)
    assert sig_nd[0] is None and sig_nd[2] == (("Ok", "", False),)
    assert sig_nd[3] == "" and sig_nd[4] == ""


def test_c2_rendered_gamestate_configure_identity_push():
    import json
    from vnflight.bridge import GameState
    from host_spec_helpers import MockClient, MockWaitResult

    for modal in ([], ["inventory"]):
        rows = [
            {"id": label.lower(), "source": "button", "type": "shop",
             "display_label": label, "label": label, "screen": "hub", "enabled": True}
            for label in ("Tavern", "Market")
        ]
        gs = GameState()
        gs.configure_identity(1, "modal-parity")
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({
            "type": "game_state",
            "interactions": rows,
            "screen_buttons": rows,
            "screen_texts": ["Gold: 5"],
            "modal_screens": modal,
        })
        snap = json.loads(json.dumps(gs.get_state(since=0), default=str))
        client = MockClient()
        client._state = snap
        client._game_state = copy.deepcopy(snap["game_state"]) if "copy" in globals() else json.loads(json.dumps(snap["game_state"]))
        client._wait_result = MockWaitResult(events=[])
        ctx = handlers.HandlerContext(client=client)
        pre = handlers.handle_state(ctx, {"brief": False, "_suppress_details": True})
        pre_sig = rendered_action_surface_signature(pre)
        post = handlers.handle_wait(ctx, {"timeout": 1, "_min_wait": 1})
        assert rendered_action_surface_signature(post) == pre_sig
        assert handlers._rendered_surface_left_pre_act_screen(post, pre_sig) is False


# ---------------------------------------------------------------------------
# C3: wait_for_stable_change with injected virtual clock
# ---------------------------------------------------------------------------


class VirtualClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += dt


def test_c3_wait_initial_call_signature_explicit_initial_signatur():
    # initial=None must not call signature(None); explicit initial_signature overrides signature(initial).
    clk0 = VirtualClock(0.0)
    seq0 = iter(["X", "X", "X"])
    assert wait_for_stable_change(
        fetch=lambda: next(seq0, "X"),
        signature=lambda v: (_ for _ in ()).throw(AssertionError("called on None")) if v is None else (v,),
        initial=None,
        timeout=1.0,
        settle_delay=0.25,
        poll_interval=0.25,
        clock=clk0,
        sleep=clk0.sleep,
    ) == "X"
    clk_ov = VirtualClock(0.0)
    assert wait_for_stable_change(
        fetch=lambda: "A",
        signature=lambda v: (v,),
        initial="A",
        initial_signature=("CUSTOM",),
        timeout=1.0,
        settle_delay=0.25,
        poll_interval=0.25,
        clock=clk_ov,
        sleep=clk_ov.sleep,
    ) == "A"
    assert clk_ov.now == pytest.approx(0.5)

    # 1. Changed value stabilizes after settle_delay.
    clk = VirtualClock(10.0)
    seq = iter(["A", "B", "B", "B"])
    out = wait_for_stable_change(
        fetch=lambda: next(seq, "B"),
        signature=lambda v: (v,),
        initial="A",
        timeout=3.0,
        settle_delay=0.6,
        poll_interval=0.3,
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "B"
    assert clk.now == pytest.approx(11.2)

    # 2. A -> B -> A clears candidate B; on timeout returns last_observed ("A"), never "B".
    clk = VirtualClock(0.0)
    seq = iter(["B", "A", "A", "A"])
    out = wait_for_stable_change(
        fetch=lambda: next(seq, "A"),
        signature=lambda v: (v,),
        initial="A",
        timeout=1.0,
        settle_delay=0.6,
        poll_interval=0.3,
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "A"


def test_c3_wait_unstable_timeout_returns_changed_value_over():
    # 3. Unstable B at timeout returns changed_value ("B") over initial; None fetches are skipped.
    clk = VirtualClock(0.0)
    seq = iter([None, "B", None])
    out = wait_for_stable_change(
        fetch=lambda: next(seq, None),
        signature=lambda v: (v,),
        initial="A",
        timeout=0.7,
        settle_delay=0.6,
        poll_interval=0.3,
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "B"

    # 4. accept rejection clears older candidate B so timeout returns last_observed ("C_unaccepted"), not stale "B".
    clk = VirtualClock(0.0)
    seq = iter(["B_ok", "C_unaccepted", "C_unaccepted"])
    out = wait_for_stable_change(
        fetch=lambda: next(seq, "C_unaccepted"),
        signature=lambda v: (v,),
        initial="A",
        timeout=0.7,
        settle_delay=0.6,
        poll_interval=0.3,
        accept=lambda v: v.endswith("_ok"),
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "C_unaccepted"


def test_c3_wait_transient_resets_initial_stable_since():
    # 5. return_initial_when_stable returns initial once stable for settle_delay (unless accept is set,
    #    or transient B resets initial_stable_since).
    clk = VirtualClock(0.0)
    seq = iter(["B", "A", "A", "A"])
    out = wait_for_stable_change(
        fetch=lambda: next(seq, "A"),
        signature=lambda v: (v,),
        initial="A",
        timeout=3.0,
        settle_delay=0.5,
        poll_interval=0.25,
        return_initial_when_stable=True,
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "A"
    # B arrived at t=0.25 (resetting initial_stable_since to 0.25), so A is stable for 0.5s at t=0.75!
    assert clk.now == pytest.approx(0.75)

    # With accept provided, return_initial_when_stable does not exit early on initial.
    clk = VirtualClock(0.0)
    out = wait_for_stable_change(
        fetch=lambda: "A",
        signature=lambda v: (v,),
        initial="A",
        initial_signature=("A",),
        timeout=0.75,
        settle_delay=0.25,
        poll_interval=0.25,
        accept=lambda v: True,
        return_initial_when_stable=True,
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "A"
    assert clk.now == pytest.approx(0.75)

    # 6. interrupted callback & call_scope cancellation stop immediately without polling further.
    clk = VirtualClock(0.0)
    polled = []
    out = wait_for_stable_change(
        fetch=lambda: polled.append(1) or "B",
        signature=lambda v: (v,),
        initial="A",
        timeout=3.0,
        interrupted=lambda: True,
        clock=clk,
        sleep=clk.sleep,
    )
    assert out == "A" and polled == [] and clk.sleeps == []

    from threading import Event
    cancelled = Event()
    cancelled.set()
    token = call_scope._CALL_CANCELLATION.set((cancelled, True))
    try:
        clk2 = VirtualClock(0.0)
        assert wait_for_stable_change(
            fetch=lambda: "B",
            signature=lambda v: (v,),
            initial="A",
            timeout=3.0,
            clock=clk2,
            sleep=clk2.sleep,
        ) == "A"
        assert clk2.sleeps == []
    finally:
        call_scope._CALL_CANCELLATION.reset(token)


# ---------------------------------------------------------------------------
# C4: StoryWindow arrival deduplication, panel scrolling, bounds & caps
# ---------------------------------------------------------------------------


def test_c4_story_storywindow_capped_idle_approx():
    w = StoryWindow(None, 240.0, 20.0, now=5.0)
    assert w.started is None
    assert w.last_activity == 5.0
    assert w.last_story is None
    assert not w.capped(500.0)
    assert w.idle_remaining(15.0) == pytest.approx(10.0)
    assert not w.idle(24.9)
    assert w.idle(25.0)

    # First observe anchors started when started was None.
    w.observe(10.0)
    assert w.started == 10.0 and w.last_story == 10.0 and w.last_activity == 10.0
    assert w.deadline == pytest.approx(30.0)
    w.observe(235.0)
    assert w.started == 10.0 and w.deadline == pytest.approx(250.0)
    assert not w.capped(249.9) and w.capped(250.0)

    # No idle limit: idle() is always False.
    no_idle = StoryWindow(0.0, 50.0, None, now=0.0)
    assert no_idle.idle(1000.0) is False

    # Late delivery is never new story; repeated dialogue/narration IS new story.
    assert w.new_story({"type": "dialogue", "text": "Hi", "late_delivery": True}) is False
    assert w.new_story({"type": "dialogue", "text": "Hi"}) is True
    assert w.new_story({"type": "dialogue", "text": "Hi"}) is True

    # Digit-run ticker normalization across screen_text & screen_content, including scalar text fallback.
    w2 = StoryWindow(0.0, 100.0, 20.0, now=0.0)
    assert w2.new_story({"type": "screen_content", "text": "  Timer 10:00  "}) is True
    assert w2.new_story({"type": "screen_text", "texts": ["Timer 09:59"]}) is False
    assert w2.new_story({"type": "screen_text", "texts": ["   ", None]}) is False

    # Passive overlay delta: growth, rolling scroll, static heading over ticker, blank delta.
    assert w2.new_story({
        "type": "screen_text",
        "overlay_screens": ["term"],
        "passive_overlay_delta": ["Boot"],
        "overlay_texts": ["Boot"],
    }) is True
    # Without passive_overlay_delta, overlay_texts alone does not trigger panel-growth freshness.
    assert w2.new_story({
        "type": "screen_content",
        "overlay_screens": ["term"],
        "texts": ["Boot"],
        "overlay_texts": ["Boot", "Boot", "Boot"],
    }) is False
    # Appending an identical spelling grows the panel -> counts as fresh!
    assert w2.new_story({
        "type": "screen_text",
        "overlay_screens": ["term"],
        "passive_overlay_delta": ["Boot"],
        "overlay_texts": ["Boot", "Boot"],
    }) is True
    # Fixed-height scroll of distinct lines ("A", "B" -> "B", "B") moves content -> fresh!
    w3 = StoryWindow(0.0, 100.0, 20.0, now=0.0)
    assert w3.new_story({"type": "screen_text", "screens": ["log"], "passive_overlay_delta": ["A", "B"], "overlay_texts": ["A", "B"]}) is True
    assert w3.new_story({"type": "screen_text", "screens": ["log"], "passive_overlay_delta": ["B"], "overlay_texts": ["B", "B"]}) is True


def test_c4_story_unchanged_heading_hdr_count_scroll():
    # Unchanged heading ("Hdr", "Hdr" -> "Hdr", "Count 2") is NOT a scroll when previous[:1] == previous[-1:]!
    w4 = StoryWindow(0.0, 100.0, 20.0, now=0.0)
    assert w4.new_story({"type": "screen_text", "screens": ["hud"], "passive_overlay_delta": ["Hdr", "Count 1"], "overlay_texts": ["Hdr", "Count 1"]}) is True
    assert w4.new_story({"type": "screen_text", "screens": ["hud"], "passive_overlay_delta": ["Count 2"], "overlay_texts": ["Hdr", "Count 2"]}) is False
    # Blank delta never marks panel fresh even when overlay_texts grows.
    assert w4.new_story({"type": "screen_text", "screens": ["hud"], "passive_overlay_delta": ["   "], "overlay_texts": ["Hdr", "Count 2", "   "]}) is False

    # Panel cache FIFO eviction at 32 owners and screen-line cache FIFO eviction at 1024 keys.
    w_evict = StoryWindow(0.0, 100.0, 20.0, now=0.0)
    for i in range(35):
        assert w_evict.new_story({
            "type": "screen_text",
            "overlay_screens": [f"p{i}"],
            "passive_overlay_delta": ["same"],
            "overlay_texts": ["same"],
        }) == (i == 0 or True)
    assert len(w_evict._panels) == 32
    assert ("p0",) not in w_evict._panels and ("p34",) in w_evict._panels

    w_lines = StoryWindow(0.0, 100.0, 20.0, now=0.0)
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    words = [a + b + c for a in alphabet[:12] for b in alphabet[:10] for c in alphabet[:10]]
    for word in words[:1025]:
        assert w_lines.new_story({"type": "screen_text", "texts": [word]}) is True
    assert len(w_lines._screen_lines) == 1024
    # First key was evicted so it counts as fresh again; second key is still cached!
    assert w_lines.new_story({"type": "screen_text", "texts": [words[1]]}) is False
    assert w_lines.new_story({"type": "screen_text", "texts": [words[0]]}) is True


# ---------------------------------------------------------------------------
# C5: WaitStoryHandback, STORY_READ nesting, caption_probe & poll_budget
# ---------------------------------------------------------------------------


def test_c5_wait_virtualclock_waitstoryhandback_poll_budget():
    clk = VirtualClock(100.0)
    delivered = []
    hb = WaitStoryHandback(
        lambda batch: (delivered.extend(batch), None)[1],
        seconds=240.0,
        armed=True,
        since=100.0,
        idle_seconds=20.0,
        answered_requests=("already-answered",),
        clock=clk,
    )
    # Before story arrives, poll_budget uses last_activity + idle_seconds (clamped >= 0.1).
    assert hb.poll_budget(50.0) == pytest.approx(20.0)
    clk.now = 125.0
    assert hb.poll_budget(50.0) == pytest.approx(0.1)

    # Inner callback returning truthy short-circuits before armed/clock checks.
    short = WaitStoryHandback(lambda b: "STOP", seconds=10.0, armed=False, since=0.0, idle_seconds=5.0, clock=clk)
    assert short([{"type": "narration", "text": "x"}]) == "STOP"

    # Disarmed handback returns None and poll_budget returns remaining unchanged.
    disarmed = WaitStoryHandback(None, seconds=10.0, armed=False, since=0.0, idle_seconds=5.0, clock=clk)
    assert disarmed.poll_budget(7.5) == 7.5
    assert disarmed([{"type": "narration", "text": "x"}]) is None

    # Answered request (by id or logical_request_id) and batch-spent request do NOT disarm!
    clk.now = 105.0
    assert hb([
        "ignore-non-dict",
        {"type": "choice_request", "id": "already-answered"},
        {"type": "input_request", "id": "fresh-id", "logical_request_id": "already-answered"},
        {"type": "choice_request", "id": "auto-spent"},
        {"type": "choice_resolved", "request_id": "auto-spent"},
        {"type": "choice_request", "id": "sole", "_auto_advancing": True},
        {"type": "narration", "text": "Real passage."},
    ]) is None
    assert hb._armed is True and hb._saw_story is True
    assert len(delivered) == 7
    # Duplicate screen_text ticker followed by real story in the same batch must NOT abort the batch loop!
    clk.now = 108.0
    assert hb([
        {"type": "screen_text", "texts": ["Score 1"]},
    ]) is None
    clk.now = 112.0
    assert hb([
        {"type": "screen_text", "texts": ["Score 2"]},  # duplicate ticker -> continue, NOT break!
        {"type": "narration", "text": "Trailing real story in same batch."},
    ]) is None
    assert hb.window.last_story == pytest.approx(112.0)
    # Once _saw_story is True, poll_budget uses window.deadline.
    assert hb.poll_budget(50.0) == pytest.approx(20.0)

    # Idle WITH story sets fired=True, idle_fired=False.
    clk.now = 132.0
    assert hb([]) is True
    assert hb.fired is True and hb.idle_fired is False


def test_c5_wait_idle_without_story_sets_idle_fired():
    # Idle WITHOUT story sets idle_fired=True, fired=False.
    clk2 = VirtualClock(0.0)
    hb_quiet = WaitStoryHandback(None, seconds=240.0, armed=True, since=0.0, idle_seconds=20.0, clock=clk2)
    clk2.now = 20.0
    assert hb_quiet([]) is True
    assert hb_quiet.idle_fired is True and hb_quiet.fired is False

    # Capped WITHOUT story returns None; capped WITH story fires.
    clk3 = VirtualClock(0.0)
    hb_cap = WaitStoryHandback(None, seconds=30.0, armed=True, since=0.0, idle_seconds=100.0, clock=clk3)
    clk3.now = 35.0
    assert hb_cap([{"type": "stats_update"}]) is None
    assert hb_cap([{"type": "narration", "text": "Late arrival at cap."}]) is True
    assert hb_cap.fired is True

    # Real decision disarms and returns None so wait ends on the decision itself.
    hb_dec = WaitStoryHandback(None, seconds=240.0, armed=True, since=0.0, idle_seconds=20.0, clock=clk3)
    assert hb_dec([{"type": "choice_request", "id": "live-menu"}]) is None
    assert hb_dec._armed is False


def test_c5_wait_caption_probe_modes_first_steady(monkeypatch):
    # caption_probe modes ("first" vs "steady").
    hb_probe = WaitStoryHandback(
        None, seconds=10.0, armed=True, since=0.0, idle_seconds=1.0,
        answered_requests=("old-req",), clock=VirtualClock(50.0),
    )
    assert hb_probe.caption_received({"id": "new-req"}) is False
    hb_probe.caption_probe = "first"
    assert hb_probe.poll_budget(9.0) == 9.0
    assert hb_probe.caption_received(None) is False
    assert hb_probe.caption_received({"id": "old-req"}) is False
    assert hb_probe.caption_received({"id": "new-req", "_auto_advancing": True}) is False
    assert hb_probe.caption_received({"id": "new-req"}) is True
    # Even past idle edge, caption_probe suppresses __call__ idle return, and first story satisfies "first".
    assert hb_probe([{"type": "narration", "text": "Caption line."}]) is None
    assert hb_probe.caption_received(None) is True
    hb_probe.caption_probe = "steady"
    assert hb_probe.caption_received(None) is False
    hb_probe([{"type": "left_to_title"}])  # disarms
    assert hb_probe.caption_received(None) is True

    # handlers._StoryWindow and handlers._WaitStoryHandback forward handlers.time.monotonic.
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

    fake_now = [42.0]
    install_clock(monkeypatch, SimpleNamespace(monotonic=lambda: fake_now[0]), HANDLER_CLOCK_MODULES)
    hw = handlers._StoryWindow(42.0, 100.0, 10.0)
    assert hw.last_activity == 42.0
    token = handlers._STORY_READ.set(hw)
    try:
        assert STORY_READ.get() is hw
        hhb = handlers._WaitStoryHandback(None, seconds=100.0, armed=True, since=42.0, idle_seconds=10.0)
        assert hhb.window is hw
        fake_now[0] = 52.0
        assert hhb([]) is True and hhb.idle_fired is True
    finally:
        handlers._STORY_READ.reset(token)


# ---------------------------------------------------------------------------
# C6: Hypothesis property & state-machine suites (absorbs test_story_arrival_property.py)
# ---------------------------------------------------------------------------


@given(st.lists(st.tuples(st.integers(1, 21), st.sampled_from(
    ["speech", "late", "ticker", "echo", "status", "nested"])), max_size=30))
@example([(1, "ticker"), (10, "echo"), (10, "ticker")])
@example([(10, "late"), (10, "status")])
@example([(15, "speech")] * 16)
@example([(10, "ticker"), (4, "nested"), (15, "ticker")])
def test_c6_story_clock_property_across_nested_reads(steps):
    now = last = 0
    heard = []
    tick_seen = False
    window = StoryWindow(0, 237, 20, now=0)
    token = STORY_READ.set(window)
    try:
        def reader():
            return WaitStoryHandback(
                heard.extend, seconds=237, since=now, idle_seconds=20,
                armed=True, clock=lambda: now,
            )

        read = reader()
        opening = dict(type="dialogue", text="Again.")
        assert not read([opening])
        expected = [opening]
        for gap, kind in steps + [(21, "status")]:
            now += min(gap, last + 20 - now, 237 - now)
            if kind == "nested":
                read = reader()
                assert read.window is window
            event = {
                "speech": opening,
                "late": dict(opening, late_delivery=True),
                "ticker": dict(type="screen_content", texts=[f"Count {now}"]),
                "echo": dict(type="screen_text", texts=[f"Count {now}"]),
            }.get(kind, dict(type="stats_update"))
            expected.append(event)
            if kind == "speech" or (kind in ("ticker", "echo") and not tick_seen):
                last = now
            tick_seen |= kind in ("ticker", "echo")
            stopped = read([event])
            assert heard == expected
            assert window.deadline == min(237, last + 20)
            assert window.idle(now) == (now == last + 20)
            assert window.capped(now) == (now == 237)
            if now == last + 20:
                assert stopped
                return
            if now == 237:
                if kind == "speech":
                    assert stopped
                return
            assert not stopped
    finally:
        STORY_READ.reset(token)
    raise AssertionError("Closing silence must end the read")


@given(headings=st.integers(1, 4), start=st.integers(0, 100))
@example(headings=2, start=9)
def test_c6_independent_panels_count_additions_and_scrolls_not_ticks(headings, start):
    window = StoryWindow(0, 237, 20, now=0)

    def update(owner, prior, last):
        return window.new_story(dict(
            type="screen_text",
            overlay_screens=[owner],
            passive_overlay_delta=[last],
            overlay_texts=prior + [last],
        ))

    for tick in range(3):
        value = f"Count {start + tick}"
        assert update("compact", [], value) == (tick == 0)
        assert update("expanded", ["Heading"] * headings, value) == (tick == 0)

    assert update("terminal", ["Opening"], "Again.")
    assert update("terminal", ["Opening", "Again."], "Again.")
    assert update("terminal", ["Again.", "Again."], "Again.")


class StabilizationOracleMachine(RuleBasedStateMachine):
    """Oracle checking wait_for_stable_change against arbitrary fetch sequences."""

    def __init__(self) -> None:
        super().__init__()
        self.samples: list[str | None] = []

    @rule(sample=st.sampled_from([None, "A", "B", "C", "bad"]))
    def push_sample(self, sample: str | None) -> None:
        self.samples.append(sample)

    @invariant()
    def matches_reference_stabilization(self) -> None:
        for use_accept in (False, True):
            for ret_initial in (False, True):
                clk = VirtualClock(0.0)
                idx = 0

                def fetch():
                    nonlocal idx
                    val = self.samples[idx] if idx < len(self.samples) else "A"
                    idx += 1
                    return val

                accept_fn = (lambda v: v != "bad") if use_accept else None
                actual = wait_for_stable_change(
                    fetch=fetch,
                    signature=lambda v: (v,),
                    initial="A",
                    timeout=1.25,
                    settle_delay=0.5,
                    poll_interval=0.25,
                    accept=accept_fn,
                    return_initial_when_stable=ret_initial,
                    clock=clk,
                    sleep=clk.sleep,
                )
                # Reference simulation over exact binary fractions (0.25s ticks).
                ref_now = 0.0
                ref_last = "A"
                ref_cand = None
                ref_cand_at = None
                ref_init_since = 0.0
                ref_out = None
                for step in range(5):
                    ref_now += 0.25
                    val = self.samples[step] if step < len(self.samples) else "A"
                    if val is None:
                        continue
                    ref_last = val
                    if val == "A":
                        ref_cand = ref_cand_at = None
                        if ret_initial and accept_fn is None and ref_now - ref_init_since >= 0.5:
                            ref_out = val
                            break
                        continue
                    ref_init_since = ref_now
                    if accept_fn is not None and not accept_fn(val):
                        ref_cand = ref_cand_at = None
                        continue
                    if val != ref_cand:
                        ref_cand = val
                        ref_cand_at = ref_now
                        continue
                    if ref_now - ref_cand_at >= 0.5:
                        ref_out = val
                        break
                if ref_out is None:
                    ref_out = ref_cand if ref_cand is not None else ref_last
                assert actual == ref_out


TestStabilizationOracleMachine = StabilizationOracleMachine.TestCase
TestStabilizationOracleMachine.settings = settings(max_examples=50, stateful_step_count=12, deadline=None)


# ---------------------------------------------------------------------------
# C7: Timeout forwarding, rendered surface predicates & successor detection
# ---------------------------------------------------------------------------


def test_c7_call_with_timeout_and_rendered_surface_predicates() -> None:
    from vnflight import settle as sm

    assert sm._call_with_timeout(lambda timeout=1.0: timeout, -2.0) == 0.0
    assert sm._call_with_timeout(lambda **kw: kw["timeout"], 3.5) == 3.5
    assert sm._call_with_timeout(lambda: "no-timeout", 5.0) == "no-timeout"

    btn_topic = {"label": "Ask", "_category": "topics", "enabled": True}
    btn_nav = {"label": "Save", "_category": "navigation", "enabled": True}
    assert sm._is_story_decision_button(btn_topic) is True
    assert sm._is_story_decision_button(dict(btn_topic, disabled=True)) is False
    assert sm._is_story_decision_button(dict(btn_topic, enabled=False)) is False
    assert sm._is_story_decision_button(btn_nav) is False

    pre_r = {"_data": {"buttons": [btn_topic]}}
    post_r = {"_data": {"buttons": [{"label": "Leave", "_category": "choices"}]}}
    assert sm._decision_button_labels(pre_r) == frozenset({"ask"})
    assert sm._button_decision_successor(pre_r, pre_r, pre_left=False) is False
    assert sm._button_decision_successor(pre_r, pre_r, pre_left=True) is True
    assert sm._button_decision_successor(post_r, pre_r, pre_left=False) is True

    assert sm._has_actionable_rendered_state({"_data": {"pending": {"type": "input"}}}) is True
    assert sm._has_actionable_rendered_state(
        {"_data": {"pending": {"type": "choice", "choices": [{"label": "A", "disabled": True}]}}}
    ) is False
    assert sm._has_actionable_rendered_state(
        {"_data": {"buttons": [{"label": "Save", "screen": "quick_menu"}]}}
    ) is False
    assert sm._has_actionable_rendered_state(
        {"_data": {"buttons": [{"label": "Buy", "screen": "shop"}]}}
    ) is True

    assert sm._rendered_numbered_controls({"_data": {"pending": {"type": "input"}}}) is True
    succ_r = {
        "buttons": "1. Buy",
        "_data": {
            "buttons": [{"id": "b1", "label": "Buy", "screen": "shop", "_category": "shop"}],
            "_decision_interactions": [
                {"id": "b1", "source": "button", "type": "shop", "display_label": "Buy"}
            ],
        },
    }
    assert sm._rendered_successor_controls(succ_r) is True
    idless_succ = {
        "_data": {
            "buttons": [],
            "_decision_interactions": [
                {"source": "button", "screen": "hub", "display_label": "Camp", "type": "shop"}
            ],
        }
    }
    assert sm._rendered_successor_controls(idless_succ) is True


def test_c7_meaningful_output_signatures_and_choice_button_helpers() -> None:
    from vnflight import settle as sm

    assert sm._meaningful_rendered_output({"text": "(no new events)"}) is False
    assert sm._meaningful_rendered_output({"status": "ended"}) is True
    assert sm._meaningful_rendered_output({"story": [{"text": "Hi"}]}) is True
    assert sm._meaningful_rendered_output({"text": "Hello"}) is True
    assert sm._meaningful_rendered_output({"screen_text": "Gold: 5"}) is True

    assert sm._rendered_has_story_text({"text": "(no new events)"}) is False
    assert sm._rendered_has_story_text({"text": "Line"}) is True
    assert sm._rendered_has_story_text({"screen_text": "HUD"}) is True
    assert sm._rendered_has_script_story(None) is False
    assert sm._rendered_has_script_story(
        {"_data": {"story": [{"type": "narration", "source": "screen_text", "text": "HUD"}]}}
    ) is False
    assert sm._rendered_has_script_story(
        {"_data": {"story": [{"type": "dialogue", "text": "Real line"}]}}
    ) is True

    base_vis = sm._visible_output_signature({"text": "A"})
    for key, val in [("pending", "1. X"), ("buttons", "1. Y"), ("stream_closed", True)]:
        assert sm._visible_output_signature({"text": "A", key: val}) != base_vis

    gm_r = {"_data": {"buttons": [{"label": "Prefs", "screen": "menu", "disabled": False}]}}
    assert sm._has_game_menu_controls(gm_r) is True
    pre_sig = rendered_action_surface_signature({"_data": {}})
    assert sm._action_surface_changed(None, pre_sig) is False
    assert sm._action_surface_changed(gm_r, None) is False
    assert sm._action_surface_changed(gm_r, pre_sig, game_menu=False) is False
    assert sm._action_surface_changed(gm_r, pre_sig, game_menu=True) is True
    assert sm._rendered_surface_left_pre_act_screen(gm_r, pre_sig, game_menu=True) is True

    raw_only = {"_data": {"_pending_raw": {"choices": [{"caption": "North"}, "South"]}}}
    assert sm._rendered_choice_labels(raw_only) == ["north", "south"]
    btn_r = {"_data": {"buttons": [{"label": "North", "screen": "world_map"}, "South"]}}
    assert sm._rendered_button_labels(btn_r) == ["north", "south"]
    assert sm._rendered_has_map_buttons(btn_r) is True
    assert sm._rendered_buttons_repeat_pre_choices(btn_r, raw_only) is True


# ---------------------------------------------------------------------------
# C8: Playback, passage, boundary, start-action & receipt predicates
# ---------------------------------------------------------------------------


def test_c8_playback_passage_boundary_and_start_predicates() -> None:
    from vnflight import settle as sm

    held = {
        "text": "Line",
        "playback_status": {
            "auto_advance_requested": False,
            "native_afm_enabled": False,
            "pause_reason": None,
            "line_awaits_click": True,
        },
    }
    assert sm._auto_advance_off(held) is True
    assert sm._line_awaits_click(held) is True
    assert sm._line_held_for_click(held) is True
    assert sm._story_tail_has_boundary(held) is True

    rollback_held = {
        "playback_status": {"pause_reason": "held_for_advance"},
        "lifecycle": [{"type": "game_resumed", "reason": "rollback"}],
    }
    assert sm._delivered_rollback_hold(rollback_held) is True
    assert sm._story_tail_has_boundary(rollback_held) is True

    auto_p = {
        "_data": {
            "_pending_raw": {"type": "choice_request", "_auto_advancing": True},
            "pending": {"choices": ["Sole"]},
        }
    }
    assert sm._pending_auto_advancing(auto_p) is True
    assert sm._pending_auto_advancing({"_sole_option_auto_advancing": True}) is True
    assert sm._story_tail_has_boundary(auto_p) is False

    lone_menu = {
        "_data": {
            "_interactions": [
                {
                    "source": "button",
                    "action_names": ["ShowMenu"],
                    "screen": "_focus_list",
                    "enabled": True,
                }
            ]
        },
        "playback_status": {
            "line_awaits_click": False,
            "native_afm_enabled": True,
            "playback_phase": "reading",
            "line_in_progress": True,
        },
    }
    assert sm._only_menu_shortcut(lone_menu) is True
    assert sm._automatic_passage_frame(lone_menu) is True
    assert sm._owned_passage_continues(lone_menu) is True
    assert sm._before_first_line(
        {"_data": lone_menu["_data"]}
    ) is True

    assert sm.wait_reached_stop({"_ended_by": "decision"}) is True
    assert sm.wait_reached_stop({"pending": "1. Go"}) is True
    assert sm.wait_reached_stop({"text": "Flowing"}) is False


def test_c8_image_click_start_action_new_controls_and_text_follows() -> None:
    from vnflight import settle as sm

    tx_img = {
        "resolved_as": "button",
        "transaction_state": "settled",
        "settled_by": "click_render_completed",
        "click_executed": True,
        "resolved_label": "[image button, map_pin]",
    }
    assert sm._completed_image_click(tx_img, {}) is True
    assert sm._click_render_receipt_completed(tx_img) is True
    assert sm._button_action_is_story_entry({"story_entry": True}) is True
    assert sm._button_action_is_story_entry({"label": "New Game"}) is True
    assert sm._button_runs_start_action(
        {"resolved_as": "button", "actions": ["Start"]}, None
    ) is True
    assert sm._button_runs_start_action(
        {"label": "Begin"},
        {"_data": {"buttons": [{"label": "Begin", "action_names": ["Start"]}]}},
        button_context=True,
    ) is True

    pre_ctrl = {"_data": {"buttons": [{"label": "Save", "screen": "quick_menu"}]}}
    post_ctrl = {
        "_data": {
            "buttons": [
                {"label": "Save", "screen": "quick_menu"},
                {"label": "Craft", "screen": "craft", "_category": "shop"},
            ]
        }
    }
    assert sm._rendered_new_controls(post_ctrl, pre_ctrl) is True
    assert sm._rendered_new_controls(
        {"input_controls": [{"id": "slider", "operations": ["adjust"]}]}, pre_ctrl
    ) is True

    client_ns = SimpleNamespace()
    tf_render = {"_text_follows": {"key": ["shim-1", 4], "seconds": 1.5}}
    assert sm._rendered_text_follows(client_ns, tf_render, now=10.5) is True
    assert sm._rendered_text_follows(None, tf_render, now=10.5) is False


# ---------------------------------------------------------------------------
# C9: Drain deadlines, chunk clamping & _ActSettleObserver state transitions
# ---------------------------------------------------------------------------


def test_c9_drain_deadlines_clamping_and_observer_evidence() -> None:
    from vnflight import settle as sm

    assert sm._float_param({"a": "bad"}, "a", default=2.5) == 2.5
    assert sm._float_param({"b": "4.0"}, "a", "b", default=2.5) == 4.0
    d_hard = sm._story_transition_drain_deadline(
        {"timeout": "20", "_story_transition_hard_timeout": 10.0, "_result_deadline": 105.0},
        now=100.0,
    )
    assert d_hard == pytest.approx(105.0)
    assert sm._story_transition_idle_deadline(
        {"_story_transition_idle_timeout": 0}, 120.0, now=100.0
    ) == pytest.approx(120.0)
    assert sm._story_transition_idle_deadline(
        {"_story_transition_idle_timeout": 5.0}, 120.0, now=100.0
    ) == pytest.approx(105.0)

    wp = sm._story_transition_wait_params(
        {"_result_deadline": 110.0, "format": "json", "_ordinary_only": True, "_ordinary_action_id": "act-1"},
        110.0,
        104.0,
        now=100.0,
    )
    assert wp["timeout"] == pytest.approx(4.0) and wp["_ordinary_action_id"] == "act-1"
    assert sm.clamp_followup_timeout({"timeout": "bad"}, 8.0) == 8.0
    assert sm.clamp_followup_timeout({"timeout": 25}, 8.0) == 8.0

    samples = [{"_source_id": "shim-1", "_source_seq": 5}]
    fake_client = SimpleNamespace(
        _last_gameplay_seen=False,
        game_state=lambda timeout=1.0: samples[0],
    )
    obs = sm._ActSettleObserver(
        SimpleNamespace(client=fake_client),
        pre_surface_sig=rendered_action_surface_signature({"_data": {}}),
        story_entry=False,
        rescrape_expected=False,
        acted_request_id="req-old",
        pre_pending_id="req-old",
        pre_act_seq=2,
        allow_empty_probe=True,
        issued_at=10.0,
        handback_seconds=15.0,
        pre_rendered={"_data": {"_lifecycle": {"context": "game_menu"}}},
    )
    assert obs.pre_game_menu is True and obs.anchored is True
    obs.note_transaction(
        {
            "transaction_state": "settled",
            "settled_by": "choice_request_successor",
            "_applied_source_id": "shim-1",
            "_applied_source_seq": 4,
        }
    )
    obs.note_empty_probe(False)
    ev1 = obs.evidence(
        {
            "text": "Story arrives",
            "_data": {
                "story": [{"type": "narration", "text": "Story arrives"}],
                "pending": {"id": "req-new", "type": "choice", "choices": [{"label": "Next"}]},
            },
            "pending": "1. Next",
        },
        now=12.0,
    )
    assert ev1.post_action_sample is True and ev1.decision is True and ev1.pre_gameplay is True
    assert obs.story_handback_at == pytest.approx(25.0) and obs.handback_clock_running is True

    fp = {"timeout": 8.0}
    obs.judge({"text": "Story arrives"}, now=12.2)
    assert obs.quiet_poll is True
    sm._clamp_chunk_to_handback(fp, obs, now=24.5)
    assert fp["timeout"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# C10: Post-action wait & follow-up classification plans
# ---------------------------------------------------------------------------


def test_c10_initial_build_action_wait() -> None:
    from vnflight import settle as sm

    issued_at, act_deadline, _, wait_params = sm.build_initial_action_wait_plan(
        {"action_nonce": "n-1", "format": "json", "_result_deadline": 50.0, "_act_issued_at": 10.0},
        remaining_timeout=40.0,
        story_window_setting=20.0,
        acted_request_id="r-1",
        pre_pending_id="r-1",
        now=12.0,
    )
    assert issued_at == 10.0 and act_deadline == 50.0
    assert wait_params["_return_on_admission"] is True
    assert wait_params["format"] == "json"

    assert sm.classify_scoped_wait_outcome(
        result={},
        wait_result={},
        scoped_transaction={"transaction_state": "accepted"},
        params={},
        acted_request_id=None,
        text_follows=False,
    )[0] == "queued_only"

    tx_btn = {
        "transaction_state": "settled",
        "settled_by": "click_render_completed",
        "resolved_as": "button",
        "click_executed": True,
        "action_id": "a-1",
    }
    assert sm.classify_scoped_wait_outcome(
        result={"label": "Map"},
        wait_result={"text": "Arrived"},
        scoped_transaction=tx_btn,
        params={},
        acted_request_id=None,
        text_follows=False,
    )[0] == "completed_button"

    tx_img = dict(tx_btn, resolved_label="[image button, pin]")
    lone_wait = {
        "_data": {
            "_interactions": [
                {"source": "button", "action_names": ["ShowMenu"], "screen": "_focus_list", "enabled": True}
            ]
        }
    }
    assert sm.classify_scoped_wait_outcome(
        result={},
        wait_result=lone_wait,
        scoped_transaction=tx_img,
        params={},
        acted_request_id=None,
        text_follows=False,
    )[0] == "image_click_check"


def test_c10_initial_classify_scoped_wait_outcome() -> None:
    from vnflight import settle as sm

    assert sm.classify_scoped_wait_outcome(
        result={},
        wait_result={"_data": {"_ended_choice_request_id": "r-1"}},
        scoped_transaction={"transaction_state": "applied"},
        params={},
        acted_request_id="r-1",
        text_follows=False,
    )[0] == "ended_choice_needs_wait"

    assert sm.classify_scoped_wait_outcome(
        result={},
        wait_result={"story_continues": True},
        scoped_transaction=None,
        params={},
        acted_request_id=None,
        text_follows=False,
    )[0] == "story_continues_handback"

    obs_outcome, obs_drain = sm.classify_scoped_wait_outcome(
        result={"story_entry": True},
        wait_result={},
        scoped_transaction={"transaction_state": "settled", "action_id": "a-9"},
        params={"timeout": 5},
        acted_request_id=None,
        text_follows=False,
    )
    assert obs_outcome == "observe"
    assert obs_drain is not None and obs_drain["_ordinary_action_id"] == "a-9"


def test_c11_post_verdict_followups_and_button_probes() -> None:
    from vnflight import settle as sm

    pre_r = {
        "buttons": "1. Travel",
        "_data": {"buttons": [{"label": "Travel", "screen": "world_map", "_category": "choices"}]},
    }
    wait_stale_btn = {
        "text": "Moved",
        "buttons": "1. Travel",
        "_data": {"buttons": [{"label": "Travel", "screen": "world_map", "_category": "choices"}]},
    }
    plan = sm.classify_post_verdict_followups(
        result={"screen": "world_map", "label": "[map:town]"},
        wait_result=wait_stale_btn,
        scoped_transaction=None,
        button_context=True,
        pre_state_sig=("s1",),
        pre_rendered=pre_r,
        pre_visible_sig=sm._visible_output_signature(pre_r),
        pre_pending_id=None,
        acted_request_id=None,
        act_deadline=50.0,
        story_handback=True,
        settle_positive=False,
        pre_game_menu=False,
    )
    assert plan.story_handback_mode == "story_continues"
    assert plan.button_map_transition is True and plan.stale_scrape_risk is True
    assert plan.wait_has_stale_button_shell is True and plan.needs_button_state_probe is True

    candidate = {
        "pending": "1. Enter Inn",
        "_data": {"pending": {"id": "r-new", "choices": ["Enter Inn"]}},
    }
    assert sm.should_adopt_button_probe_render(
        candidate, wait_result=wait_stale_btn, pre_rendered=pre_r, pre_surface_left=False
    ) is True
    assert sm.should_adopt_button_probe_render(
        wait_stale_btn, wait_result=wait_stale_btn, pre_rendered=pre_r, pre_surface_left=False
    ) is False

    probe_plan = SimpleNamespace(
        settle_proven=False,
        wait_pending_id="r-old",
        wait_has_story_output=False,
        wait_has_same_empty_pending=True,
        wait_has_same_pending_after_button=True,
    )
    assert sm.classify_final_button_state_probe(
        {},
        probe_plan,
        button_context=True,
        pre_state_sig=("s1",),
        pre_pending_id="r-old",
    ) is True
    assert sm.classify_final_button_state_probe(
        {"pending": "1. New", "_data": {"pending": {"id": "r-fresh"}}},
        probe_plan,
        button_context=True,
        pre_state_sig=("s1",),
        pre_pending_id="r-old",
    ) is False


# ---------------------------------------------------------------------------
# C12: Deep predicate, observer, and classification branch coverage
# ---------------------------------------------------------------------------


def test_c12_timeout_sleep_and_rendered_control_predicates(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import settle as sm

    monkeypatch.setattr(sm.inspect, "signature", lambda _fn: (_ for _ in ()).throw(ValueError("opaque")))
    assert sm._call_with_timeout(lambda timeout=0.0: timeout, 2.5) == 2.5
    monkeypatch.undo()

    slept: list[float] = []
    tick = [0.0]

    def _fake_sleep(sec: float) -> None:
        slept.append(sec)
        tick[0] += sec

    monkeypatch.setattr(sm.time, "sleep", _fake_sleep)
    monkeypatch.setattr(sm.time, "monotonic", lambda: tick[0])
    vals = iter(["a", "b", "b", "b"])
    assert (
        sm.wait_for_stable_change(
            fetch=lambda: next(vals, "b"),
            signature=lambda v: (v,),
            initial="a",
            timeout=2.0,
            settle_delay=0.2,
            poll_interval=0.1,
        )
        == "b"
    )
    assert slept

    assert sm._has_actionable_rendered_state(
        {"_data": {"pending": {"type": "choice", "choices": [{"label": "Go"}]}}}
    ) is True
    assert sm._has_actionable_rendered_state(
        {"_data": {"buttons": [{"label": "Dis", "disabled": True}, {"label": "Act", "screen": "hub"}]}}
    ) is True

    monkeypatch.setattr(sm, "presented_controls", lambda *_a: (_ for _ in ()).throw(ValueError("bad")))
    assert sm._rendered_numbered_controls({"_data": {}}) is False
    monkeypatch.undo()

    # _rendered_successor_controls: non-button row skipped, id match in buttons vs idless match by (screen, label).
    r_succ_id = {
        "_data": {
            "buttons": [
                {"id": "b-nav", "label": "Save", "screen": "quick_menu", "_category": "navigation"},
                {"id": "b-act", "label": "Craft", "screen": "craft", "_category": "shop"},
            ],
            "_decision_interactions": [
                "not-a-dict",
                {"source": "choice", "display_label": "Skip"},
                {"id": "b-act", "source": "button", "display_label": "Craft", "type": "shop"},
            ],
        }
    }
    assert sm._rendered_successor_controls(r_succ_id) is True

    r_succ_idless = {
        "_data": {
            "buttons": [{"label": "Rest", "screen": "camp"}],
            "_decision_interactions": [
                {"source": "button", "screen": "camp", "label": "Rest", "display_label": "Rest", "type": "choice"}
            ],
        }
    }
    assert sm._rendered_successor_controls(r_succ_idless) is True
    assert sm._meaningful_rendered_output({"_data": {"buttons": [{"label": "Go", "screen": "hub"}]}}) is True
    assert sm._rendered_has_story_text({"story": [{"text": "Line"}]}) is True


def test_c12_visible_output_signature_menu() -> None:
    from vnflight import settle as sm

    empty_sig = sm._visible_output_signature({})
    assert all(isinstance(part, (str, tuple, bool)) for part in empty_sig)
    for field in ("text", "screen_text", "pending", "buttons", "brief", "status", "_footer"):
        assert sm._visible_output_signature({field: "val"}) != empty_sig

    assert sm._has_game_menu_controls({"_data": {"buttons": ["bad", {"screen": "other"}, {"screen": "menu", "disabled": True}]}}) is False
    assert sm._rendered_has_map_buttons({"_data": {"buttons": ["bad", {"label": "Talk"}]}}) is False
    assert sm._rendered_has_map_buttons({"_data": {"buttons": ["bad", {"label": "World Map"}]}}) is True
    assert sm._rendered_buttons_repeat_pre_choices({"_data": {"buttons": [{"label": "A"}]}}, {"_data": {}}) is False

    assert sm._pending_auto_advancing(
        {"pending": "1. A", "_data": {"_pending_raw": {"type": "choice_request", "_auto_advancing": False}}}
    ) is False
    assert sm._pending_auto_advancing({"_data": {"_sole_option_auto_advancing": True}}) is True
    assert sm._pending_auto_advancing(
        {"pending": "1. A", "_data": {"_pending_raw": {"type": "custom", "_auto_advancing": True}}}
    ) is True
    assert sm._pending_auto_advancing(
        {"_data": {"_pending_raw": {"type": "custom", "_auto_advancing": True}}}
    ) is False

    assert sm._only_menu_shortcut({"_data": {"_overlay_active": True}}) is False
    assert sm._only_menu_shortcut({"_data": {"_interactions": []}}, toolbar=True) is False
    tb_ok = {
        "_data": {
            "_interactions": [
                {"source": "button", "action_names": ["ShowMenu"], "screen": "quick_menu", "label": "Auto", "enabled": True}
            ]
        }
    }
    assert sm._only_menu_shortcut(tb_ok, toolbar=True) is True


def test_c12_visible_menu_shortcut_automatic_passage() -> None:
    from vnflight import settle as sm
    nav_short = {
        "_data": {
            "_interactions": [
                {"source": "button", "action_names": ["ShowMenu"], "screen": "hud_bar", "type": "nav", "enabled": True}
            ]
        }
    }
    assert sm._only_menu_shortcut(nav_short, include_navigation=False) is False
    assert sm._only_menu_shortcut(nav_short, include_navigation=True) is True

    auto_read = {
        "playback_status": {"auto_advance_requested": True, "line_awaits_click": True, "playback_phase": "reading", "line_in_progress": True},
        "_data": {"story": [{"type": "narration", "text": "Moving"}]},
    }
    assert sm._automatic_passage_frame(auto_read) is True
    owned_cont = {
        "playback_status": {"auto_advance_requested": True, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": False, "playback_phase": "reading", "line_in_progress": True},
        "_data": {"story": [{"type": "narration", "text": "Moving"}]},
    }
    assert sm._automatic_passage_frame(owned_cont) is False
    assert sm._owned_passage_continues(owned_cont) is True

    assert sm._delivered_rollback_hold(
        {"playback_status": {"pause_reason": "held_for_advance"}, "_data": {"lifecycle": [{"type": "game_resumed", "reason": "load"}]}}
    ) is False

    assert sm._rendered_game_controls({"buttons": "1. X"}, compact_only=False) is True
    assert sm._rendered_game_controls({"buttons": "1. X"}, compact_only=True) is False
    assert sm._rendered_game_controls({"_data": {"buttons": []}}) is False
    prompt_btn = {"_data": {"_live_prompt_screens": ["confirm"], "buttons": [{"label": "Yes", "screen": "confirm"}]}}
    assert sm._rendered_game_controls(prompt_btn, compact_only=False) is True

    compact_cat = {
        "playback_status": auto_read["playback_status"],
        "_data": {
            "_button_categories": {"hud_cat": {"header": "HUD", "compact": True}},
            "buttons": [{"label": "Pin", "screen": "map_hud", "_category": "hud_cat"}],
        },
    }
    assert sm._rendered_game_controls(compact_cat, compact_only=False) is False
    assert sm._rendered_game_controls(dict(compact_cat, playback_status={}), compact_only=True) is True
    bad_cat = dict(compact_cat, _data=dict(compact_cat["_data"], _button_categories={"hud_cat": ["bad"]}))
    assert sm._rendered_game_controls(bad_cat, compact_only=False) is True
    assert sm._rendered_game_controls(bad_cat, compact_only=True) is False
    assert sm._story_tail_has_boundary(dict(compact_cat, playback_status={})) is True

    nav_with_story = {
        "_data": {
            "story": [{"type": "narration", "text": "Line"}],
            "buttons": [{"label": "Menu", "screen": "hud_bar", "_category": "navigation"}],
            "_interactions": nav_short["_data"]["_interactions"],
        }
    }
    assert sm._rendered_game_controls(nav_with_story) is False


def test_c12_visible_rendered_controls() -> None:
    from vnflight import settle as sm
    nav_without_story = {
        "_data": {
            "buttons": [{"label": "Menu", "screen": "custom_nav", "_category": "navigation"}],
        }
    }
    assert sm._rendered_game_controls(nav_without_story) is True


def test_c12_new_controls_observer_pause_and_followup_classification_edges() -> None:
    from vnflight import settle as sm

    # _rendered_new_controls: navigation buttons skipped when >1 labels or quick_menu, returning False when only navigation added.
    pre_nc = {"_data": {"buttons": [{"label": "Existing", "screen": "hub", "_category": "choices"}]}}
    only_nav = {
        "_data": {
            "input_controls": ["not-dict", {"id": "ro", "operations": []}],
            "buttons": [
                {"label": "Existing", "screen": "hub", "_category": "choices"},
                {"label": "Dis", "disabled": True, "_category": "shop"},
                {"label": "Save", "screen": "quick_menu", "_category": "navigation"},
                {"label": "Stats", "screen": "hud", "_category": "info"},
            ],
        }
    }
    assert sm._rendered_new_controls(only_nav, pre_nc) is False

    client_ns = SimpleNamespace()
    tf_zero = {"_text_follows": {"key": ["shim-1", 9], "seconds": 0.0}}
    assert sm._rendered_text_follows(client_ns, tf_zero, now=5.0) is False
    assert sm._button_runs_start_action({}, None, button_context=True, target="") is False

    wp_plain = sm._story_transition_wait_params({}, 110.0, 105.0, now=100.0)
    assert "_ordinary_only" not in wp_plain
    fp_unquiet = {"timeout": 3.0}
    sm._clamp_chunk_to_handback(fp_unquiet, SimpleNamespace(quiet_poll=False, story_handback_at=None), now=10.0)
    assert fp_unquiet["timeout"] == 3.0

    # Observer anchor, sample rate limit, pre_gameplay, empty_probe exhaustion, story_pausing, preempts.
    obs0 = sm._ActSettleObserver(
        SimpleNamespace(client=SimpleNamespace(_last_gameplay_seen=True, game_state=lambda timeout=1.0: {"_source_id": "s1", "_source_seq": 2})),
        pre_surface_sig=None,
        story_entry=False,
        rescrape_expected=False,
        pre_act_seq=0,
        allow_empty_probe=True,
        issued_at=10.0,
        pre_rendered={"_data": {"buttons": [{"label": "Old", "_category": "choices"}]}},
    )
    assert obs0.anchored is False and obs0.quiet_poll is False and obs0.preempts is False
    obs0.note_transaction({"transaction_state": "accepted", "admission_open": True, "_source_id": "s1", "_source_seq": 1})
    assert obs0.anchored is True
    assert obs0.note_game_state_sample({"_source_id": "s1", "_source_seq": 1}, now=0.0) is False
    ev_early = obs0.evidence({}, now=0.2)
    assert ev_early.post_action_sample is False and ev_early.pre_gameplay is False and ev_early.empty_probe_pending is True
    obs0.note_empty_probe(False)
    obs0.note_empty_probe(False)
    ev_script = obs0.evidence(
        {
            "text": "Spoken",
            "_data": {
                "story": [{"type": "dialogue", "text": "Spoken"}],
                "buttons": [{"label": "NewChoice", "_category": "choices"}],
            },
        },
        now=11.0,
    )
    assert obs0.pre_surface_left is True and ev_script.empty_probe_pending is False and ev_script.post_action_sample is True

    # After quiet window (> 2.0s) but within ACT_STORY_PAUSE_SECONDS (20.0s), story_pausing holds True when no controls/boundary exist.
    ev_pause = obs0.evidence({"text": "(no new events)", "_data": {}}, now=15.0)
    assert ev_pause.story_flowing is False and ev_pause.story_pausing is True
    ev_expired = obs0.evidence({"text": "(no new events)", "_data": {}}, now=35.0)
    assert ev_expired.story_pausing is False

    # Source anchor rotation resets _post_action_sample.
    obs0.note_transaction({"transaction_state": "settled", "_applied_source_id": "s1", "_applied_source_seq": 99})
    assert obs0._post_action_sample is False
    v_done = obs0.judge({"pending": "1. End", "_data": {"pending": {"id": "r-end", "type": "choice", "choices": [{"label": "End"}]}}}, now=36.0)
    assert v_done != "continue" and obs0.positive is True and obs0.preempts is True


def test_c12_initial_plan_and_scoped_wait_outcome_edges() -> None:
    from vnflight import settle as sm

    # Plan & classification edge assertions.
    _, act_dl, hb_s, _ = sm.build_initial_action_wait_plan(
        {}, remaining_timeout=12.0, story_window_setting=5.0, acted_request_id=None, pre_pending_id=None, now=100.0
    )
    assert act_dl == pytest.approx(112.0) and hb_s == pytest.approx(5.0)

    sc_img_out, sc_img_dp = sm.classify_scoped_wait_outcome(
        result={},
        wait_result={"_data": {"_interactions": [{"source": "button", "action_names": ["ShowMenu"], "screen": "_focus_list", "enabled": True}]}},
        scoped_transaction={"transaction_state": "settled", "settled_by": "click_render_completed", "resolved_as": "button", "click_executed": True, "resolved_label": "[image button, x]"},
        params={},
        acted_request_id=None,
        text_follows=False,
    )
    assert sc_img_out == "image_click_check" and sc_img_dp is None

    sc_obs_out, sc_obs_dp = sm.classify_scoped_wait_outcome(
        result={"story_entry": True},
        wait_result={},
        scoped_transaction={"transaction_state": "settled", "action_id": "a1"},
        params={},
        acted_request_id=None,
        text_follows=False,
    )
    assert sc_obs_out == "observe" and sc_obs_dp == {
        "_ordinary_only": True,
        "_ordinary_action_id": "a1",
        "_allow_empty_story_tail": True,
        "_allow_derived_terminal_tail": True,
    }


def test_c12_post_classify_verdict_followups() -> None:
    from vnflight import settle as sm

    pre_menu = {
        "pending": "1. Alpha",
        "_data": {"pending": {"id": "r1", "type": "choice", "choices": [{"label": "Alpha"}]}},
    }
    repeat_btns = {
        "buttons": "1. Alpha",
        "_data": {"buttons": [{"label": "Alpha", "screen": "choice_scr", "_category": "choices"}]},
    }
    p_rep = sm.classify_post_verdict_followups(
        result={"buttons": "1. Alpha", "_data": repeat_btns["_data"]},
        wait_result=repeat_btns,
        scoped_transaction=None,
        button_context=False,
        pre_state_sig=("s1",),
        pre_rendered=pre_menu,
        pre_visible_sig=sm._visible_output_signature(pre_menu),
        pre_pending_id="r1",
        acted_request_id="r1",
        act_deadline=50.0,
        story_handback=True,
        settle_positive=True,
        pre_game_menu=False,
    )
    assert p_rep.story_handback_mode == "story_window" and p_rep.repeats_pre_action_screen is True
    assert p_rep.empty_pending_reserve > 0 and p_rep.settle_proven is True

    # Choice successor settled suppresses empty_pending_after_choice; same pending id triggers same_empty & same_no_story.
    succ_wait = {"pending": "1. Beta", "_data": {"pending": {"id": "r2", "type": "choice"}}}
    p_succ = sm.classify_post_verdict_followups(
        result={"action_nonce": "n1"},
        wait_result=succ_wait,
        scoped_transaction={"transaction_state": "settled", "settled_by": "choice_request_successor", "action_nonce": "n1"},
        button_context=False,
        pre_state_sig=("s1",),
        pre_rendered=pre_menu,
        pre_visible_sig=sm._visible_output_signature(pre_menu),
        pre_pending_id="r1",
        acted_request_id="r1",
        act_deadline=50.0,
        story_handback=False,
        settle_positive=True,
        pre_game_menu=False,
    )
    assert p_succ.empty_pending_after_choice is False and p_succ.empty_pending_reserve == 0.0

    same_wait = {"pending": "1. Alpha", "_data": {"pending": {"id": "r1"}, "_pending_raw": {"_auto_advancing": True}}}
    p_same = sm.classify_post_verdict_followups(
        result={"action_nonce": "n1"},
        wait_result=same_wait,
        scoped_transaction=None,
        button_context=False,
        pre_state_sig=None,
        pre_rendered=pre_menu,
        pre_visible_sig=None,
        pre_pending_id="r1",
        acted_request_id="r1",
        act_deadline=None,
        story_handback=False,
        settle_positive=True,
        pre_game_menu=False,
    )
    assert p_same.wait_has_same_empty_pending is True and p_same.same_pending_after_choice_no_story is True
    assert p_same.empty_pending_after_choice is True and p_same.settle_proven is False


def test_c12_raw_pending_auto_advancing_blocks_settle_proven() -> None:
    from vnflight import settle as sm

    # raw_pending._auto_advancing without wait_result["pending"] still blocks settle_proven!
    p_raw_auto = sm.classify_post_verdict_followups(
        result={},
        wait_result={"_pending_raw": {"_auto_advancing": True}},
        scoped_transaction=None,
        button_context=True,
        pre_state_sig=None,
        pre_rendered=None,
        pre_visible_sig=None,
        pre_pending_id=None,
        acted_request_id=None,
        act_deadline=None,
        story_handback=False,
        settle_positive=True,
        pre_game_menu=False,
    )
    assert p_raw_auto.settle_proven is False and p_raw_auto.needs_button_state_probe is False


# ---------------------------------------------------------------------------
# C13: Exact observer initial invariants, predicate boundaries & followup matrix
# ---------------------------------------------------------------------------


def test_c13_observer_actsettleobserver_note_transaction_judge() -> None:
    from vnflight import settle as sm

    obs = sm._ActSettleObserver(
        None,
        pre_surface_sig=None,
        story_entry=False,
        rescrape_expected=False,
        issued_at=10.0,
    )
    assert (
        obs._settled is False
        and obs._navigation_completed is False
        and obs._applied is False
        and obs._post_action_sample is False
        and obs.positive is False
        and obs.story_handback is False
        and obs._output_seen is False
    )
    # note_transaction: non-matching state leaves _applied False; partial source anchor keeps anchored False.
    obs.note_transaction({"transaction_state": "accepted", "_source_id": "s1", "_source_seq": None})
    assert obs._applied is False and obs.anchored is False
    obs.note_transaction({"transaction_state": "settled", "settled_by": "external_link_returned"})
    assert obs._settled is True and obs._applied is True and obs._successor_settled is False
    # quiet_poll requires BOTH _settled and _output_seen!
    assert obs.quiet_poll is False
    obs.judge({"text": "(no new events)"}, now=10.1)
    assert obs._output_seen is False and obs.quiet_poll is False

    # Story handback verdict sets story_handback=True!
    obs_hb = sm._ActSettleObserver(
        None,
        pre_surface_sig=None,
        story_entry=False,
        rescrape_expected=False,
        issued_at=10.0,
        handback_seconds=2.0,
    )
    obs_hb.note_transaction({"transaction_state": "applied"})
    obs_hb.judge({"text": "Line 1"}, now=10.5)
    v_hb = obs_hb.judge({"text": "Line 2"}, now=13.0)
    assert v_hb == sm._ACT_SETTLE_STORY_HANDBACK and obs_hb.story_handback is True

    # _rendered_successor_controls: non-matching id vs matching id, and idless mismatch vs match.
    r_id_miss = {
        "_data": {
            "buttons": [{"id": "b1", "label": "Buy", "screen": "shop"}],
            "_decision_interactions": [{"id": "b2", "source": "button", "display_label": "Sell", "type": "info", "disabled": True}],
        }
    }
    assert sm._rendered_successor_controls(r_id_miss) is False
    r_idless_miss = {
        "_data": {
            "buttons": [{"id": "has-id", "label": "Rest", "screen": "camp"}, {"label": "Other", "screen": "camp"}],
            "_decision_interactions": [{"source": "button", "screen": "camp", "label": "Rest", "display_label": "Rest", "type": "info", "disabled": True}],
        }
    }
    assert sm._rendered_successor_controls(r_idless_miss) is False


def test_c13_observer_ignores_lone_focus_list_button_during_auto_passage(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import settle as sm

    # _rendered_game_controls: lone _focus_list button during automatic passage -> False!
    lone_auto = {
        "playback_status": {"auto_advance_requested": True, "line_awaits_click": True, "playback_phase": "reading", "line_in_progress": True},
        "_data": {
            "buttons": [{"label": "Menu", "screen": "_focus_list", "_category": "navigation"}],
        },
    }
    assert sm._rendered_game_controls(lone_auto) is False
    # _rendered_new_controls: 1 nav label on custom screen IS new, while _focus_list automatic passage before real control continues to True!
    assert sm._rendered_new_controls({"_data": {"buttons": [{"label": "Map", "screen": "world", "_category": "navigation"}]}}, None) is True
    mixed_auto = {
        "playback_status": lone_auto["playback_status"],
        "_data": {
            "buttons": [
                {"label": "Menu", "screen": "_focus_list", "_category": "navigation"},
                {"label": "Attack", "screen": "combat", "_category": "choices"},
            ]
        },
    }
    assert sm._rendered_new_controls(mixed_auto, None) is True

    # Default now=None clock path on _rendered_text_follows and _story_transition_drain_deadline.
    monkeypatch.setattr(sm.time, "monotonic", lambda: 50.0)
    assert sm._story_transition_drain_deadline({"timeout": 5.0}) == pytest.approx(55.0)
    c_ns = SimpleNamespace()
    assert sm._rendered_text_follows(c_ns, {"_text_follows": {"key": ["k", 1], "seconds": 2.0}}) is True
    assert sm._rendered_text_follows(c_ns, {"stream_closed": True, "_text_follows": {"key": ["k", 2], "seconds": 2.0}}) is False


def test_c13_followup_visible_signature_repeat_and_map_transition_probes() -> None:
    from vnflight import settle as sm

    # 1. repeats_pre_action_screen via exact visible signature without choice labels.
    vis_r = {"buttons": "1. Custom"}
    p1 = sm.classify_post_verdict_followups(
        result={}, wait_result=vis_r, scoped_transaction=None, button_context=False, pre_state_sig=("s",),
        pre_rendered={}, pre_visible_sig=sm._visible_output_signature(vis_r), pre_pending_id=None,
        acted_request_id=None, act_deadline=10.0, story_handback=False, settle_positive=False, pre_game_menu=False,
    )
    assert p1.repeats_pre_action_screen is True and p1.wait_has_same_empty_pending is False and p1.same_pending_after_choice_no_story is False
    p1_diff = sm.classify_post_verdict_followups(
        result={}, wait_result={"buttons": "1. Other"}, scoped_transaction=None, button_context=False, pre_state_sig=("s",),
        pre_rendered={}, pre_visible_sig=sm._visible_output_signature(vis_r), pre_pending_id=None,
        acted_request_id=None, act_deadline=10.0, story_handback=False, settle_positive=False, pre_game_menu=False,
    )
    assert p1_diff.repeats_pre_action_screen is False

    # 2. input_request suppresses empty_pending_after_choice; screen_text suppresses wait_has_same_empty_pending.
    in_wait = {"pending": "Prompt", "screen_text": "HUD", "_data": {"pending": {"id": "r1"}, "_pending_raw": {"type": "input_request"}}}
    p_in = sm.classify_post_verdict_followups(
        result={}, wait_result=in_wait, scoped_transaction=None, button_context=False, pre_state_sig=("s",),
        pre_rendered=None, pre_visible_sig=None, pre_pending_id="r1", acted_request_id="r1",
        act_deadline=10.0, story_handback=False, settle_positive=False, pre_game_menu=False,
    )
    assert p_in.empty_pending_after_choice is False and p_in.wait_has_same_empty_pending is False

    # 3. Map transition via screen alone vs label alone vs neither; modal overlay & game_menu suppressing stale_button_shell.
    for res_map, expected_map in (
        ({"screen": "world_map"}, True),
        ({"label": "Go [map:east]"}, True),
        ({"screen": "hub", "label": "Talk"}, False),
    ):
        pm = sm.classify_post_verdict_followups(
            result=res_map, wait_result={"pending": "1. Old", "_data": {"pending": {"id": "r1"}}},
            scoped_transaction=None, button_context=True, pre_state_sig=None, pre_rendered=None,
            pre_visible_sig=None, pre_pending_id="r1", acted_request_id=None, act_deadline=None,
            story_handback=False, settle_positive=False, pre_game_menu=False,
        )
        assert pm.button_map_transition is expected_map
        assert pm.wait_has_same_pending_after_button is True
        assert pm.needs_button_state_probe is expected_map

    modal_btn_wait = {"text": "Line", "buttons": "1. Close", "_data": {"_modal_overlay_screens": ["prefs"]}}
    p_mod = sm.classify_post_verdict_followups(
        result={}, wait_result=modal_btn_wait, scoped_transaction=None, button_context=True, pre_state_sig=("s",),
        pre_rendered=None, pre_visible_sig=None, pre_pending_id=None, acted_request_id=None, act_deadline=None,
        story_handback=False, settle_positive=False, pre_game_menu=False,
    )
    assert p_mod.wait_has_stale_button_shell is False

    gm_btn_wait = {"text": "Line", "buttons": "1. Save", "_data": {"buttons": [{"label": "Save", "screen": "menu"}]}}
    p_gm = sm.classify_post_verdict_followups(
        result={}, wait_result=gm_btn_wait, scoped_transaction=None, button_context=True, pre_state_sig=("s",),
        pre_rendered=None, pre_visible_sig=None, pre_pending_id=None, acted_request_id=None, act_deadline=None,
        story_handback=False, settle_positive=False, pre_game_menu=True,
    )
    assert p_gm.wait_has_stale_button_shell is False


def test_c13_followup_pending_after_button_overlay_and_final_state_probe() -> None:
    from vnflight import settle as sm

    # 4. unverified_story_pending & pending_after_button_overlay & acted_request_id blocking settle_proven.
    p_ov = sm.classify_post_verdict_followups(
        result={}, wait_result={"pending": "1. P", "_data": {"pending": {"id": "r-act"}}},
        scoped_transaction=None, button_context=True, pre_state_sig=("s",), pre_rendered=None,
        pre_visible_sig=None, pre_pending_id=None, acted_request_id="r-act", act_deadline=None,
        story_handback=False, settle_positive=True, pre_game_menu=False,
    )
    assert p_ov.wait_has_pending_after_button_overlay is True and p_ov.settle_proven is False and p_ov.needs_button_state_probe is True

    # 5. classify_final_button_state_probe: wait_has_story_output=True without same_pending -> False; False -> True!
    assert sm.classify_final_button_state_probe(
        {},
        SimpleNamespace(
            settle_proven=False,
            wait_pending_id=None,
            wait_has_story_output=True,
            wait_has_same_empty_pending=False,
            wait_has_same_pending_after_button=False,
        ),
        button_context=True,
        pre_state_sig=("s",),
        pre_pending_id=None,
    ) is False
    assert sm.classify_final_button_state_probe(
        {},
        SimpleNamespace(
            settle_proven=False,
            wait_pending_id=None,
            wait_has_story_output=False,
            wait_has_same_empty_pending=False,
            wait_has_same_pending_after_button=False,
        ),
        button_context=True,
        pre_state_sig=("s",),
        pre_pending_id=None,
    ) is True


# ---------------------------------------------------------------------------
# C14: Boundary & short-circuit precision tests across settle predicates
# ---------------------------------------------------------------------------


def test_c14_predicate_rendered_successor_controls_choice_matching_butt() -> None:
    from vnflight import settle as sm

    # 1. _rendered_successor_controls choice row with matching button id -> False!
    assert sm._rendered_successor_controls(
        {
            "_data": {
                "buttons": [{"id": "b1", "label": "Buy", "screen": "shop"}],
                "_decision_interactions": [{"id": "b1", "source": "choice", "display_label": "Buy", "type": "info", "disabled": True}],
            }
        }
    ) is False

    # 2. _pending_auto_advancing choice_request with _auto_advancing=False overrides _sole_option_auto_advancing!
    assert sm._pending_auto_advancing(
        {"pending": "1. A", "_sole_option_auto_advancing": True, "_data": {"_pending_raw": {"type": "choice_request", "_auto_advancing": False}}}
    ) is False

    # 3. _only_menu_shortcut non-dict & toolbar non-button; _owned_passage_continues non-dict status; _delivered_rollback_hold None _data.
    assert sm._only_menu_shortcut({"_data": {"_interactions": ["bad"]}}) is False
    assert sm._only_menu_shortcut(
        {"_data": {"_interactions": [{"source": "choice", "action_names": ["ShowMenu"], "screen": "quick_menu", "enabled": True}]}},
        toolbar=True,
    ) is False
    assert sm._owned_passage_continues({"playback_status": "bad"}) is False
    assert sm._delivered_rollback_hold({"_data": None, "playback_status": {"pause_reason": "held_for_advance"}}) is False

    # 4. _rendered_game_controls, _story_tail_has_boundary, _completed_image_click, _before_first_line, _rendered_new_controls.
    prompt_btn = {"_data": {"_live_prompt_screens": ["confirm"], "buttons": [{"label": "Yes", "screen": "confirm"}]}}
    assert sm._rendered_game_controls(prompt_btn, compact_only=True) is False
    auto_ps = {"auto_advance_requested": True, "line_awaits_click": True, "playback_phase": "reading", "line_in_progress": True}
    assert sm._rendered_game_controls(
        {"playback_status": auto_ps, "_data": {"buttons": [{"label": "Menu", "screen": "hud", "_category": "navigation"}]}}
    ) is False
    assert sm._story_tail_has_boundary({"_data": {"_overlay_active": True}}) is False
    assert sm._story_tail_has_boundary({"_data": {"buttons": [{"label": "Menu", "screen": "custom_nav", "_category": "navigation"}]}}) is False
    assert sm._completed_image_click(
        {"resolved_as": "choice", "transaction_state": "settled", "click_executed": True, "label": "[image button, p]"}, {}
    ) is False
    nav_only = {"_data": {"_interactions": [{"source": "button", "action_names": ["ShowMenu"], "screen": "hud_bar", "type": "nav", "enabled": True}]}}
    assert sm._before_first_line(nav_only) is True
    assert sm._before_first_line({}) is False
    assert sm._rendered_new_controls(
        {"_data": {"buttons": [{"label": "Save", "screen": "quick_menu", "actions": ["ShowMenu"]}]}}, None
    ) is False
    assert sm._rendered_new_controls(
        {"_data": {"buttons": [{"label": "Menu", "screen": "_focus_list", "_category": "navigation"}]}}, None
    ) is True

    # 5. _story_transition_wait_params & _clamp_chunk_to_handback with settle=None.
    assert sm._story_transition_wait_params({"_ordinary_only": True}, 110.0, 105.0, now=100.0)["_ordinary_only"] is True
    fp = {"timeout": 5.0}
    sm._clamp_chunk_to_handback(fp, None, now=10.0)
    assert fp["timeout"] == 5.0


def test_c14_predicate_actsettleobserver_clock() -> None:
    from vnflight import settle as sm

    # 6. _ActSettleObserver exact clock & state boundaries.
    samples = [{"_source_id": "s1", "_source_seq": 0}]
    client = SimpleNamespace(_last_gameplay_seen=False, game_state=lambda timeout=1.0: samples[0])
    obs = sm._ActSettleObserver(
        SimpleNamespace(client=client),
        pre_surface_sig=None,
        story_entry=False,
        rescrape_expected=False,
        acted_request_id="r-stale",
        issued_at=10.0,
    )
    obs.note_transaction({"transaction_state": "accepted", "_source_id": 123, "_source_seq": 1})
    assert obs.anchored is False
    obs.note_transaction({"transaction_state": "settled", "settled_by": "choice_request_successor", "_source_id": "s1", "_source_seq": 1})
    # Sample at exact 0.5s boundary runs (and returns False because sample seq 0 < 1), then at 0.8s (0.3s later < 0.5s) skips!
    ev_half = obs.evidence({"text": "Line", "screen_text": None}, now=0.5)
    assert ev_half.post_action_sample is False and ev_half.pre_gameplay is True
    samples[0] = {"_source_id": "s1", "_source_seq": 5}
    assert obs.evidence({"text": "(no new events)"}, now=0.8).post_action_sample is False
    # Exact quiet boundary (0.5 + 2.0 = 2.5s -> story_flowing True; 2.51s -> False) and pre_gameplay wait_cap boundary!
    assert obs.evidence({"text": "(no new events)"}, now=2.5).story_flowing is True
    assert obs.evidence({"text": "(no new events)"}, now=0.5 + sm._ACT_PRE_GAMEPLAY_WAIT_SECONDS).pre_gameplay is False

    # Stale request_id blocks _successor_settled decision; non-script items filtered in story signature; exact ACT_STORY_PAUSE_SECONDS boundary.
    stale_succ = {
        "_data": {
            "pending": {"id": "r-stale"},
            "buttons": [{"id": "b1", "label": "Buy", "screen": "custom", "_category": "other"}],
            "_decision_interactions": [{"id": "b1", "source": "button", "display_label": "Buy", "type": "other"}],
        }
    }
    assert obs.evidence(stale_succ, now=30.0).decision is False
    obs_unapplied = sm._ActSettleObserver(None, pre_surface_sig=None, story_entry=False, rescrape_expected=False, issued_at=10.0)
    assert obs_unapplied.evidence({"text": "Unapplied"}, now=10.5).story_flowing is True
    assert obs_unapplied.handback_clock_running is False


def test_c14_scoped_wait_and_followup_short_circuit_precision() -> None:
    from vnflight import settle as sm

    # 1. build_initial_action_wait_plan budget subtraction (50 - 40 = 10s < 20s).
    _, _, hb_sub, _ = sm.build_initial_action_wait_plan(
        {"_act_issued_at": 40.0, "_result_deadline": 50.0},
        remaining_timeout=10.0, story_window_setting=None, acted_request_id=None, pre_pending_id=None, now=40.0,
    )
    assert hb_sub == sm.story_handback_seconds(10.0, None)
    assert hb_sub != sm.story_handback_seconds(90.0, None)

    # 2. classify_scoped_wait_outcome: completed_button vs deferred during boundary-less automatic passage!
    tx_btn = {"transaction_state": "settled", "settled_by": "click_render_completed", "resolved_as": "button", "click_executed": True}
    sc_done_out, _ = sm.classify_scoped_wait_outcome(
        result={"label": "Btn"}, wait_result={"text": "Done"}, scoped_transaction=tx_btn, params={}, acted_request_id=None, text_follows=False,
    )
    assert sc_done_out == "completed_button"

    auto_flow = {
        "playback_status": {"auto_advance_requested": True, "line_awaits_click": True, "playback_phase": "reading", "line_in_progress": True},
        "_data": {"story": [{"type": "narration", "text": "Flowing"}]},
    }
    sc_flow_out, _ = sm.classify_scoped_wait_outcome(
        result={"label": "Btn"}, wait_result=auto_flow, scoped_transaction=tx_btn, params={}, acted_request_id=None, text_follows=False,
    )
    assert sc_flow_out == "observe"

    # 3. classify_post_verdict_followups short-circuits & should_adopt_button_probe_render false path.
    p_ch_btn = sm.classify_post_verdict_followups(
        result={"action_nonce": "n1"},
        wait_result={"buttons": "1. B", "pending": "1. A", "_data": None},
        scoped_transaction={"transaction_state": "settled", "settled_by": "choice_request_successor", "action_nonce": "n1"},
        button_context=False, pre_state_sig=None,
        pre_rendered={"_data": {"buttons": [{"label": "World Map"}]}},
        pre_visible_sig=("diff",), pre_pending_id=None, acted_request_id=None,
        act_deadline=None, story_handback=False, settle_positive=True, pre_game_menu=False,
    )
    assert p_ch_btn.wait_has_same_pending_after_button is False
    assert p_ch_btn.wait_has_changed_buttons_after_button is False
    assert p_ch_btn.settle_proven is True and p_ch_btn.stale_scrape_risk is True

    p_btn_same_vis = sm.classify_post_verdict_followups(
        result={}, wait_result={"buttons": "1. Same"}, scoped_transaction=None,
        button_context=True, pre_state_sig=("s",), pre_rendered=None,
        pre_visible_sig=sm._visible_output_signature({"buttons": "1. Same"}),
        pre_pending_id=None, acted_request_id=None, act_deadline=None,
        story_handback=False, settle_positive=False, pre_game_menu=True,
    )
    assert p_btn_same_vis.wait_has_changed_buttons_after_button is False and p_btn_same_vis.wait_has_story_output is False

    p_unver_ok = sm.classify_post_verdict_followups(
        result={}, wait_result={"text": "S", "pending": "1. N", "_data": {"pending": {"id": "r2"}}},
        scoped_transaction=None, button_context=True, pre_state_sig=("s",), pre_rendered=None,
        pre_visible_sig=None, pre_pending_id="r1", acted_request_id=None, act_deadline=None,
        story_handback=False, settle_positive=False, pre_game_menu=False,
    )
    assert p_unver_ok.needs_button_state_probe is True
    p_unver_no_sig = sm.classify_post_verdict_followups(
        result={}, wait_result={"text": "S", "pending": "1. N", "_data": {"pending": {"id": "r2"}}},
        scoped_transaction=None, button_context=True, pre_state_sig=None, pre_rendered=None,
        pre_visible_sig=None, pre_pending_id="r1", acted_request_id=None, act_deadline=None,
        story_handback=False, settle_positive=False, pre_game_menu=False,
    )
    assert p_unver_no_sig.needs_button_state_probe is False
    assert sm.should_adopt_button_probe_render({"text": "Diff"}, wait_result={}, pre_rendered=None, pre_surface_left=False) is False


def test_sc_successor_receipt_waits_for_rendered_controls_and_ignores_unselectable_rows() -> None:
    from unittest.mock import patch
    from vnflight import handlers as h
    from vnflight.client import BridgeClient
    from vnflight.format import build_state_data, build_wait_data, format_wait_text, presented_controls
    from vnflight.presentation import copy_presentation

    menu = {"type": "choice_request", "id": "next", "choices": ["Next", "Stay"]}

    def _ren(evs: list[dict[str, Any]], pend: dict[str, Any] | None = None) -> dict[str, Any]:
        dt = build_wait_data(evs, pend)
        out = format_wait_text(dt)
        out["_data"] = dt
        return out

    def _run_reads(reads: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        rep = {"action_nonce": "owned", "action_id": 1, "transaction_state": "settled", "settled_by": "choice_request_successor"}
        cl = BridgeClient("http://127.0.0.1:9")
        cl._get = lambda *_a, **_k: (200, {})  # type: ignore[method-assign]
        cl._post = lambda *_a, **_k: (200, {"ok": True})  # type: ignore[method-assign]
        cl.action_transaction = lambda *_a, **_k: rep  # type: ignore[method-assign]
        reads[0]["transaction"] = rep
        res = {"success": True, "action_nonce": "owned", "action_id": 1}
        from unittest.mock import MagicMock
        from vnflight import wait_handlers as _wait_handlers
        mocked_wait = MagicMock(side_effect=reads)
        with patch.object(_act_settle_handlers, "handle_wait", mocked_wait), patch.object(_wait_handlers, "handle_wait", mocked_wait):
            h._settle_wait_after_action(
                h.HandlerContext(cl), res, {"timeout": 2, "action_nonce": "owned", "_result_deadline": time.monotonic() + 2},
                button_context=False, pre_state_sig=None, pre_rendered=None, pre_visible_sig=None,
                pre_pending_id="old", pre_was_button_only=False, acted_request_id="old",
            )
        return res, mocked_wait.call_count

    r1, c1 = _run_reads([_ren([{"type": "narration", "text": "Owned passage.", "_seq": 10}]), _ren([], menu), _ren([], menu)])
    assert c1 >= 2 and "1: Next" in h.render_tool_result_text(r1)
    r2, c2 = _run_reads([_ren([{"type": "narration", "text": "Owned passage.", "_seq": 10}], menu), _ren([], menu)])
    assert c2 == 1 and "1: Next" in h.render_tool_result_text(r2)

    pnl = {"_data": {"buttons": [{"label": "Owned red door", "screen": "ask"}]}, "buttons": "x", "text": "Owned door four?"}
    obs = h._ActSettleObserver(
        SimpleNamespace(client=SimpleNamespace(_last_gameplay_seen=False)),
        pre_surface_sig=None, pre_rendered=pnl, story_entry=False, rescrape_expected=False,
        pre_act_seq=5, issued_at=1.0, pre_gameplay_wait_seconds=1.5,
    )
    assert obs.needs_post_action_sample(2.0) is True
    assert obs.evidence({"text": "[N] Owned passage.", "_data": {}}, now=2.0, sampled_game_state={"_seq": 5}).post_action_sample is False
    assert obs.evidence({"text": "[N] Owned passage.", "_data": {}}, now=2.6, sampled_game_state={"_seq": 6}).post_action_sample is True
    assert obs.needs_post_action_sample(3.5) is False
    assert obs.evidence({"text": "[N] Owned passage.", "_data": {}}, now=2.2).pre_gameplay is True
    assert obs.evidence({"text": "[N] Owned passage.", "_data": {}}, now=4.0).pre_gameplay is False
    obs.note_transaction({"transaction_state": "settled", "settled_by": "interaction_successor"})
    assert obs.evidence({"text": "[N] Owned passage.", "_data": {}}, now=4.1).decision is False
    assert obs.evidence(pnl, now=4.1).decision is True
    dial_row = {"id": "dial:Turn left", "display_label": "Turn left", "screen": "dial", "source": "button", "type": "choice"}
    assert obs.evidence({"text": "[N] Owned dial clicks.", "_data": {"_decision_interactions": [dial_row]}}, now=4.1).decision is True
    assert obs.evidence({"text": "[N] Owned dial clicks.", "_data": {"_decision_interactions": [dict(dial_row, type="nav", screen="quick_menu")]}}, now=4.1).decision is False

    for flag in ("hidden", "caption"):
        row = {"id": "owned", "display_label": "Owned row", "screen": "door", "source": "button", "type": "other", flag: True}
        st = build_state_data({"status": "running", "game_state": {"interactions": [row]}})
        first = _ren([{"type": "narration", "text": "Owned passage.", "_seq": 10}])
        copy_presentation(first["_data"], st)
        assert not presented_controls(first["_data"], first)
        res_f, cls_f = _run_reads([first, _ren([], menu), _ren([], menu)])
        assert (cls_f, "1: Next" in h.render_tool_result_text(res_f)) == (2, True)


def test_sc_native_afm_playback_and_unnumbered_hud_controls_do_not_terminate_settle() -> None:
    from unittest.mock import patch
    from vnflight import handlers as h
    from vnflight.action_surface import line_held_by_playback
    from vnflight.client import BridgeClient
    from vnflight.format import build_wait_data, format_wait_text, presented_controls

    paused = {"auto_advance_requested": False, "mode": None, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": True}
    native_afm = dict(paused, native_afm_enabled=True)
    assert line_held_by_playback(paused)
    assert not line_held_by_playback(native_afm)
    assert not line_held_by_playback(dict(paused, auto_advance_requested=True))
    assert not line_held_by_playback(dict(paused, pause_reason="dialogue_links"))
    assert not line_held_by_playback(None)

    ln = {"text": "[N] Owned after the door.", "playback_status": native_afm}
    assert not h._story_tail_has_boundary(ln) and not h._auto_advance_off(ln)
    res_ln: dict[str, Any] = {"ok": True, "success": True, "text": "[N] Owned after the door.", "playback_status": native_afm}
    h._mark_story_only_act_result_continues(res_ln)
    assert res_ln.get("story_continues") and h._story_tail_has_boundary(dict(ln, playback_status=paused))

    menu = {"type": "choice_request", "id": "next", "choices": ["Next", "Stay"]}

    def _ren(evs: list[dict[str, Any]], pend: dict[str, Any] | None = None) -> dict[str, Any]:
        dt = build_wait_data(evs, pend)
        out = format_wait_text(dt)
        out["_data"] = dt
        return out

    def _run_reads(reads: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        rep = {"action_nonce": "owned", "action_id": 1, "transaction_state": "settled", "settled_by": "choice_request_successor"}
        cl = BridgeClient("http://127.0.0.1:9")
        cl._get = lambda *_a, **_k: (200, {})  # type: ignore[method-assign]
        cl._post = lambda *_a, **_k: (200, {"ok": True})  # type: ignore[method-assign]
        cl.action_transaction = lambda *_a, **_k: rep  # type: ignore[method-assign]
        reads[0]["transaction"] = rep
        res = {"success": True, "action_nonce": "owned", "action_id": 1}
        from unittest.mock import MagicMock
        from vnflight import wait_handlers as _wait_handlers
        mocked_wait = MagicMock(side_effect=reads)
        with patch.object(_act_settle_handlers, "handle_wait", mocked_wait), patch.object(_wait_handlers, "handle_wait", mocked_wait):
            h._settle_wait_after_action(
                h.HandlerContext(cl), res, {"timeout": 2, "action_nonce": "owned", "_result_deadline": time.monotonic() + 2},
                button_context=False, pre_state_sig=None, pre_rendered=None, pre_visible_sig=None,
                pre_pending_id="old", pre_was_button_only=False, acted_request_id="old",
            )
        return res, mocked_wait.call_count

    for has_id in (True, False):
        for kind, lbl, numbered in (("info", "Owned counter", False), ("nav", "Owned map", False), ("choice", "Owned open", True)):
            scr = "door" if kind == "choice" else "hud"
            btn = {"screen": scr, "label": lbl, "index": 1, **({"id": f"{scr}:{lbl}"} if has_id else {})}
            row = dict(btn, display_label=lbl, source="button", type=kind)
            st = h._build_current_decision_data(gs={"interactions": [row], "screen_buttons": [btn]}, screen={}, pending=None)
            dt = _ren([{"type": "narration", "text": "Owned passage.", "_seq": 10}])["_data"]
            h._merge_decision_data(dt, st)
            assert h._rendered_successor_controls({"text": "Owned passage.", "_data": dt}) is numbered
            first = format_wait_text(dt)
            first["_data"] = dt
            assert h._story_tail_has_boundary(first) is numbered
            if not numbered:
                assert not any(c.get("number") for c in presented_controls(dt, first))
                res_h, cls_h = _run_reads([first, _ren([], menu), _ren([], menu)])
                assert (cls_h, "1: Next" in h.render_tool_result_text(res_h)) == (2, True)

        for kind_hud in ("info", "nav", "choice"):
            btn_h = {"screen": "hud", "label": "Owned control", "index": 1, **({"id": "hud:control"} if has_id else {})}
            row_h = dict(btn_h, display_label="Owned control", source="button", type=kind_hud)
            st_h = h._build_current_decision_data(gs={"interactions": [row_h], "screen_buttons": [btn_h]}, screen={}, pending=None)
            dt_h = _ren([{"type": "narration", "text": "Owned passage.", "_seq": 10}])["_data"]
            h._merge_decision_data(dt_h, st_h)
            first_h = format_wait_text(dt_h)
            first_h["_data"] = dt_h
            assert bool(presented_controls(dt_h, first_h)) == (kind_hud == "choice")
            rep_h, rds_h = _run_reads([first_h, _ren([], menu), _ren([], menu)])
            assert (rds_h, "1: Next" in h.render_tool_result_text(rep_h)) == ((1, False) if kind_hud == "choice" else (2, True))


def test_sc_standalone_observer_zero_clock_runtime_wait_cap_and_deadline_clamping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import handlers as h, settle as sm

    obs_z = sm._ActSettleObserver(
        None,
        pre_surface_sig=None,
        story_entry=True,
        rescrape_expected=False,
        pre_act_seq=5,
        issued_at=0.0,
        gameplay_seen=False,
    )
    assert obs_z.needs_post_action_sample(0.2) is True
    tf_ren = {"_text_follows": {"seconds": 2.0, "key": ["inst-z", 1], "seq": 5}, "_data": {}}
    ev_z = obs_z.evidence(tf_ren, now=0.2, sampled_game_state={"_seq": 5})
    assert ev_z.pre_gameplay is True and ev_z.text_follows is True and ev_z.post_action_sample is False
    assert obs_z.needs_post_action_sample(0.4) is False
    assert obs_z.needs_post_action_sample(0.75) is True
    assert obs_z.note_game_state_sample({"_seq": 5}, now=0.75) is False
    assert obs_z.needs_post_action_sample(0.9) is False

    monkeypatch.setattr(sm, "_ACT_PRE_GAMEPLAY_WAIT_SECONDS", 0.0)
    assert obs_z.evidence(tf_ren, now=0.3, sampled_game_state={"_seq": 6}).pre_gameplay is False

    seen_timeouts: list[float] = []
    obs_b = sm._ActSettleObserver(
        None,
        pre_surface_sig=None,
        story_entry=False,
        rescrape_expected=False,
        pre_act_seq=5,
        issued_at=10.0,
    )
    ctx_b = SimpleNamespace(client=SimpleNamespace(_last_gameplay_seen=True, game_state=lambda: {"_seq": 5}))
    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(_wait_handlers, "_call_with_timeout", lambda fn, to: (seen_timeouts.append(round(to, 3)), fn())[1])
    monkeypatch.setattr(h.time, "monotonic", lambda: 20.0)
    h._judge_act_settle(ctx_b, obs_b, {"text": "Line.", "_data": {}}, {"_result_deadline": 19.5})
    h._judge_act_settle(ctx_b, obs_b, {"text": "Line.", "_data": {}}, {"_result_deadline": 20.0})
    assert seen_timeouts == [] and obs_b.needs_post_action_sample(20.0) is True
    h._judge_act_settle(ctx_b, obs_b, {"text": "Line.", "_data": {}}, {"_result_deadline": 20.35})
    assert seen_timeouts == [0.35]
