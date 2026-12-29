"""Executable specification for post-act settling policy, story-window clocks, and receipt continuations.

Contracts covered (consolidating ``test_act_story_budget.py``,
``test_wait_story_window.py``, ``test_story_window_setting.py``,
``test_settle_interruption_followup.py``, and ``test_receipt_line_once.py``):

- S1 (Budgets & story-window configuration): ``_seconds_from_env``, ``clamp_story_window``,
  and ``story_handback_seconds`` enforce finite bounds within ``CALL_BUDGET_SECONDS``;
  ``handlers._story_window`` resolves session > ``VNFLIGHT_STORY_WINDOW_SECONDS`` >
  per-game config > top-level config.
- S2 (Text-follows surface hold): ``text_follows_marker`` validates explicit holds and
  detects native NVL ``ChoiceReturn`` composite previews; ``text_follows_remaining``,
  ``text_follows_release``, and ``text_follows_note`` enforce one-time monotonic holds
  up to ``TEXT_FOLLOWS_MAX_SECONDS`` (5 s), permanent ``-inf`` release across clock
  jumps, and 32-entry FIFO capacity.
- S3 (Wait-again notes & story hand-back): ``note_wait_again``, ``strip_wait_again_notes``,
  and ``_mark_act_story_continues`` attach and strip continuation prompts cleanly.
- S4 (Navigation & drag completion receipts): ``navigation_receipt_is_nonstory``,
  ``navigation_receipt_completed``, and ``drag_receipt_completed`` require explicit
  post-execution terminal settlement evidence.
- S5 (Pure post-act settle verdict table): ``_act_settle_verdict`` combines
  ``_act_settle_positive_verdict``, ``_act_settle_story_handback``, and
  ``_act_settle_awaits_outcome`` over ``_ActSettleEvidence``.
- S6 (Post-action sample provenance): ``_post_action_sample_is_after`` requires strict
  shim ``(_source_id, _source_seq)`` ordering when anchored to the same source, or
  strict bridge ``_seq > admission_seq`` otherwise.
- S7 (Monotonic settle deadline): ``_act_settle_deadline`` honors ``_result_deadline``
  up to ``CALL_BUDGET_SECONDS``, bounds by explicit ``timeout``, falls back to a 60 s
  cap without ``_result_deadline``, and clamps overflow/negative timestamps safely.
- S8 (Story-window clock & idle exits): ``_WaitStoryHandback`` and
  ``_settle_act_until_verdict`` share one 20 s idle / 240 s cap contract, immune to
  system wall-clock jumps, button-only churn, answered-choice aliases, and post-settle
  interrupts (verified deterministically with a fake clock, zero ``time.sleep``).
- S9 (Once-only receipt headline & continuation target): ``_mark_rendered_receipt``
  prints ``Selected ...`` once on text delivery, and ``_plain_settling_continuation``
  chooses ``wait()`` vs ``wait(action_nonce=...)`` accurately below the story.
"""
from __future__ import annotations
from vnflight import act_binding_handlers as _act_binding_handlers, act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
from vnflight import navigation_handlers

import json
import runpy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.usefixtures("simulated_host_time")
from hypothesis import example, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from host_spec_helpers import MockClient, MockWaitResult
from vnflight import act_settle, format as vnflight_format, handlers
from vnflight.act_settle import (
    CALL_BUDGET_SECONDS,
    STORY_CAP_SECONDS,
    STORY_COMPOSITION_SECONDS,
    STORY_IDLE_SECONDS,
    STORY_READ_SECONDS,
    STORY_WINDOW_LIMITS,
    TEXT_FOLLOWS_MAX_SECONDS,
    WAIT_AGAIN_NOTES_KEY,
    WAIT_IDLE_SECONDS,
    _ACT_SETTLE_CONTINUE,
    _ACT_SETTLE_DONE,
    _ACT_SETTLE_STORY_HANDBACK,
    _ACT_STORY_HANDBACK_SECONDS,
    _ActSettleEvidence,
    _act_settle_awaits_outcome,
    _act_settle_deadline,
    _act_settle_positive_verdict,
    _act_settle_story_handback,
    _act_settle_verdict,
    _mark_act_story_continues,
    _post_action_sample_is_after,
    _seconds_from_env,
    act_story_handback_hint,
    clamp_story_window,
    drag_receipt_completed,
    navigation_receipt_completed,
    navigation_receipt_is_nonstory,
    note_wait_again,
    story_handback_seconds,
    strip_wait_again_notes,
    text_follows_marker,
    text_follows_note,
    text_follows_release,
    text_follows_remaining,
)


# ---------------------------------------------------------------------------
# S1: Budgets, clamping, and story-window configuration precedence
# ---------------------------------------------------------------------------


def test_s1_default_budget_constants_and_env_parsing(monkeypatch):
    assert CALL_BUDGET_SECONDS == 300.0
    assert STORY_CAP_SECONDS == 240.0
    assert STORY_COMPOSITION_SECONDS == 3.0
    assert STORY_IDLE_SECONDS == 20.0
    assert WAIT_IDLE_SECONDS == 20.0
    assert STORY_WINDOW_LIMITS == (20.0, 240.0)
    assert STORY_READ_SECONDS == 237.0
    assert _ACT_STORY_HANDBACK_SECONDS == 240.0

    for raw, expected in [("bad", 50.0), ("nan", 50.0), ("5", 10.0), ("999", 100.0), ("42.5", 42.5)]:
        monkeypatch.setenv("VNFLIGHT_TEST_SEC", raw)
        assert _seconds_from_env("VNFLIGHT_TEST_SEC", 50.0, 10.0, 100.0) == expected
    monkeypatch.delenv("VNFLIGHT_TEST_SEC", raising=False)
    assert _seconds_from_env("VNFLIGHT_TEST_SEC", 50.0, 10.0, 100.0) == 50.0

    monkeypatch.setenv("VNFLIGHT_CALL_SECONDS", "60")
    reloaded = runpy.run_path(act_settle.__file__, run_name="vnflight._test_s1_clock")
    assert reloaded["STORY_READ_SECONDS"] == 47.0


@given(
    val=st.one_of(
        st.booleans(),
        st.none(),
        st.text(max_size=4),
        st.floats(allow_nan=True, allow_infinity=True),
        st.integers(-50, 10_000),
    ),
    budget=st.one_of(
        st.none(),
        st.booleans(),
        st.just(float("nan")),
        st.floats(min_value=-20.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    ),
    window=st.one_of(st.none(), st.floats(min_value=5.0, max_value=300.0, allow_nan=False, allow_infinity=False)),
)
@example(val=True, budget=True, window=None)
@example(val=float("nan"), budget=float("nan"), window=15.0)
@example(val=5, budget=10.0, window=None)
@example(val=60, budget=300.0, window=30.0)
@example(val=10_000, budget=30.0, window=120.0)
def test_s1_clamp_story_window_and_handback_seconds_properties(val, budget, window):
    clamped = clamp_story_window(val)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val != val:
        assert clamped is None
    else:
        lo, hi = STORY_WINDOW_LIMITS
        assert clamped == min(hi, max(lo, float(val)))

    eff_win = _ACT_STORY_HANDBACK_SECONDS if window is None else window
    floor = min(eff_win, STORY_IDLE_SECONDS)
    got = story_handback_seconds(budget, window)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget != budget:
        assert got == floor
    else:
        assert got == max(floor, min(eff_win, float(budget)))


def _window_ctx(config, game="echoes", window=None):
    document = {"reservations": {"L": {"game_id": game}}}
    client = SimpleNamespace(
        credential=SimpleNamespace(binding=SimpleNamespace(game_launch_id="L")),
        session_runtime=SimpleNamespace(document=document),
    )
    ctx = handlers.HandlerContext(client=client, config=config)
    ctx.story_window = window
    return ctx


def test_s1_story_window_config_precedence_and_validation(monkeypatch, tmp_path):
    from vnflight.cli import _cli_context
    from vnflight.lib import _config_validation_error, _load_config
    from vnflight.tool_text import render_tool_text
    from host_spec_helpers import _choice_handoff_act_params, _choice_handoff_settle

    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    (tmp_path / "vnflight.json").write_text(
        json.dumps({"story_window_seconds": 90, "games": {"echoes": {"name": "Echoes", "story_window_seconds": 45}}}),
        encoding="utf-8",
    )
    assert _load_config(str(tmp_path))["story_window_seconds"] == 90
    ctx = _window_ctx(None)
    ctx.games_dir = str(tmp_path)
    assert handlers._story_window(ctx) == 45.0

    for bad in (True, "60", float("nan"), float("inf")):
        assert _config_validation_error({"story_window_seconds": bad}) == "story_window_seconds must be a number"
        assert _config_validation_error({"games": {"g": {"story_window_seconds": bad}}}) == (
            "games.g.story_window_seconds must be a number"
        )

    cli_ctx = _cli_context(SimpleNamespace(), SimpleNamespace(games_dir=str(tmp_path), json=False, quiet=False))
    assert cli_ctx.games_dir == str(tmp_path)

    cfg = {"story_window_seconds": 90, "games": {"echoes": {"story_window_seconds": 45}}}
    assert handlers._story_window(_window_ctx(cfg, window=30.0)) == 30.0
    assert handlers._story_window(_window_ctx(cfg, game="echoes")) == 45.0
    assert handlers._story_window(_window_ctx(cfg, game="roadwarden")) == 90.0
    assert handlers._story_window(_window_ctx({})) is None

    monkeypatch.setenv("VNFLIGHT_STORY_WINDOW_SECONDS", "120")
    assert handlers._story_window(_window_ctx({"story_window_seconds": 45})) is None

    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    for configured, expected in ((None, 240.0), (45.0, 45.0)):
        seen = []
        monkeypatch.setattr(_act_settle_handlers, "handle_wait", lambda _c, p: seen.append(p) or {"_interrupted": True})
        _choice_handoff_settle(
            _window_ctx({"story_window_seconds": configured} if configured else {}),
            {},
            _choice_handoff_act_params(handlers.time.monotonic(), timeout=290),
        )
        assert seen[0]["_handback_seconds"] == expected and seen[0]["_act_story_handback"]

    report = render_tool_text("set_format", dict(ok=True, story_window_seconds=285.0, act_story_window_seconds=20.0))
    assert "act 20 s" in report and "wait 285 s" in report


# ---------------------------------------------------------------------------
# S2: text_follows marker & RuleBasedStateMachine for surface holds
# ---------------------------------------------------------------------------


def test_s2_text_follows_marker_explicit_and_nvl_preview_boundaries():
    assert text_follows_marker(None) is None
    assert text_follows_marker("not-a-dict") is None
    for bad in (True, False, 0, -1.0, float("nan"), "3", None):
        assert text_follows_marker({"_text_follows": bad}) is None

    m = text_follows_marker({"_text_follows": 12.0, "_shim_instance": "s1", "interaction_serial": 4, "_seq": 9})
    assert m == {"seconds": TEXT_FOLLOWS_MAX_SECONDS, "key": ["s1", 4], "seq": 9}
    # Bool _seq is NOT type int; missing _shim_instance normalizes to "".
    m2 = text_follows_marker({"_text_follows": 2.5, "_shim_instance": None, "interaction_serial": 1, "_seq": True})
    assert m2 == {"seconds": 2.5, "key": ["", 1], "seq": None}

    nvl_row = {
        "source": "button",
        "screen": "nvl",
        "type": "choice",
        "action_names": ["ChoiceReturn", "SetField"],
    }
    base = {"interactions": [nvl_row], "interaction_serial": 7, "_shim_instance": "inst", "_seq": 5}
    assert text_follows_marker(base) == {"seconds": TEXT_FOLLOWS_MAX_SECONDS, "key": ["inst", 7], "seq": 5}

    # Every condition of the NVL preview guard is necessary:
    assert text_follows_marker(dict(base, _text_follows=0)) is None  # explicit 0 is not None -> rejected
    assert text_follows_marker(dict(base, choice_request_id="req1")) is None
    assert text_follows_marker(dict(base, publication_refused=True)) is None
    assert text_follows_marker(dict(base, interaction_serial=None)) is None
    assert text_follows_marker(dict(base, interaction_serial=True)) is None
    assert text_follows_marker(dict(base, interactions="not-a-list")) is None
    assert text_follows_marker(dict(base, interactions=["not-a-dict"])) is None
    assert text_follows_marker(dict(base, interactions=[dict(nvl_row, source="choice")])) is None
    assert text_follows_marker(dict(base, interactions=[dict(nvl_row, screen="say")])) is None
    assert text_follows_marker(dict(base, interactions=[dict(nvl_row, type="nav")])) is None
    assert text_follows_marker(dict(base, interactions=[dict(nvl_row, action_names="ChoiceReturn")])) is None
    assert text_follows_marker(dict(base, interactions=[dict(nvl_row, action_names=["ChoiceReturn"])])) is None
    assert text_follows_marker(dict(base, interactions=[dict(nvl_row, action_names=["Jump", "SetField"])])) is None


class TextFollowsStateMachine(RuleBasedStateMachine):
    """Stateful verification of text_follows_remaining / release / note & 32-LRU bound."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: dict = {}
        self.ref: dict[tuple, float] = {}

    def _ref_note(self, key: tuple, first_seen: float) -> None:
        self.ref[key] = first_seen
        while len(self.ref) > 32:
            self.ref.pop(next(iter(self.ref)))

    @rule(
        serial=st.integers(1, 45),
        seconds=st.sampled_from([0.0, 1.5, 3.0, 5.0]),
        now=st.floats(min_value=-50.0, max_value=200.0, allow_nan=False, allow_infinity=False),
    )
    def query_remaining(self, serial: int, seconds: float, now: float) -> None:
        marker = {"key": ["inst", serial], "seconds": seconds}
        key = ("inst", serial)
        if key not in self.ref:
            self._ref_note(key, now)
        exp = max(0.0, self.ref[key] + seconds - now)
        if exp <= 0.0:
            self.ref[key] = float("-inf")
        got = text_follows_remaining(marker, self.seen, now)
        assert got == pytest.approx(exp)

    @rule(serial=st.integers(1, 45))
    def release_surface(self, serial: int) -> None:
        text_follows_release({"key": ["inst", serial], "seconds": 3.0}, self.seen)
        self._ref_note(("inst", serial), float("-inf"))

    @rule()
    def invalid_inputs(self) -> None:
        before = dict(self.seen)
        assert text_follows_remaining(None, self.seen, 10.0) == 0.0
        assert text_follows_remaining({"key": None, "seconds": None}, {}, 0.0) == 0.0
        text_follows_release(None, self.seen)
        assert self.seen == before

    @invariant()
    def matches_reference_and_capacity(self) -> None:
        assert list(self.seen.items()) == list(self.ref.items())
        assert len(self.seen) <= 32


def test_s2_exact_expiry_boundary_and_32_entry_capacity():
    seen: dict = {}
    marker = {"key": ["s", 1], "seconds": 3.0}
    assert text_follows_remaining(marker, seen, 10.0) == 3.0
    # Exact boundary now == 13.0 -> remaining == 0.0 -> permanently marked -inf!
    assert text_follows_remaining(marker, seen, 13.0) == 0.0
    assert seen[("s", 1)] == float("-inf")
    # Backward clock step cannot revive an expired surface.
    assert text_follows_remaining(marker, seen, 5.0) == 0.0
    # Missing key/seconds defaults cleanly without raising.
    empty_seen: dict = {}
    text_follows_release({}, empty_seen)
    assert empty_seen == {(): float("-inf")}
    # Exactly 32 entries are retained without eviction; the 33rd evicts the 1st.
    cap_seen: dict = {}
    for i in range(32):
        text_follows_note(cap_seen, ("s", i), float(i))
    assert len(cap_seen) == 32 and ("s", 0) in cap_seen
    text_follows_note(cap_seen, ("s", 32), 32.0)
    assert len(cap_seen) == 32 and ("s", 0) not in cap_seen and ("s", 1) in cap_seen


# ---------------------------------------------------------------------------
# S3: Wait-again notes & story-continues helpers
# ---------------------------------------------------------------------------


def test_s3_wait_again_notes_and_story_continues():
    res: dict = {"warning": None}
    note_wait_again(res, "Call wait() next.")
    assert res["warning"] == "Call wait() next."
    assert res[WAIT_AGAIN_NOTES_KEY] == ["Call wait() next."]
    # Repeating the same sentence does not duplicate text in warning.
    note_wait_again(res, "Call wait() next.")
    assert res["warning"] == "Call wait() next."
    note_wait_again(res, "Second hint.")
    assert res["warning"] == "Call wait() next. Second hint."
    note_wait_again(res, "Replaced.", replace=True)
    assert res["warning"] == "Replaced." and res[WAIT_AGAIN_NOTES_KEY] == ["Replaced."]

    # Non-wait warnings survive strip_wait_again_notes; story_window also strips the default hint.
    mixed = {
        "warning": "Important prefix. " + act_story_handback_hint(),
        "_ended_by": "story_window",
    }
    strip_wait_again_notes(mixed)
    assert mixed["warning"] == "Important prefix."

    other_end = {"warning": act_story_handback_hint(), "_ended_by": "decision"}
    strip_wait_again_notes(other_end)
    assert other_end["warning"] == act_story_handback_hint()

    non_str = {"warning": None, WAIT_AGAIN_NOTES_KEY: ["x"]}
    strip_wait_again_notes(non_str)
    assert WAIT_AGAIN_NOTES_KEY not in non_str

    cont: dict = {}
    _mark_act_story_continues(cont)
    assert cont["story_continues"] is True and cont["_ended_by"] == "story_window"
    assert cont["warning"] == act_story_handback_hint()
    strip_wait_again_notes(cont)
    assert "warning" not in cont


# ---------------------------------------------------------------------------
# S4: Navigation & drag completion receipt predicates
# ---------------------------------------------------------------------------


@given(
    is_dict=st.booleans(),
    resolved_as=st.sampled_from(["button", "choice", None]),
    interaction_type=st.sampled_from(["nav", "choice", None]),
    wait_after=st.sampled_from([True, False, None, 1]),
    story_entry=st.sampled_from([True, False, None, 1]),
    tx_state=st.sampled_from(["settled", "applied", None]),
    settled_by=st.sampled_from(["navigation_completed", "quiet", None]),
)
def test_s4_navigation_receipt_predicates_match_spec(
    is_dict, resolved_as, interaction_type, wait_after, story_entry, tx_state, settled_by
):
    receipt = (
        {
            "resolved_as": resolved_as,
            "interaction_type": interaction_type,
            "wait_after_action": wait_after,
            "story_entry": story_entry,
            "transaction_state": tx_state,
            "settled_by": settled_by,
        }
        if is_dict
        else "not-a-dict"
    )
    exp_nonstory = (
        is_dict
        and resolved_as == "button"
        and interaction_type == "nav"
        and wait_after is not True
        and story_entry is not True
    )
    assert navigation_receipt_is_nonstory(receipt) is exp_nonstory
    exp_completed = exp_nonstory and tx_state == "settled" and settled_by == "navigation_completed"
    assert navigation_receipt_completed(receipt) is exp_completed


def test_s4_navigation_receipt_completed_explicit_states():
    base = {"resolved_as": "button", "interaction_type": "nav", "settled_by": "navigation_completed"}
    assert navigation_receipt_completed(dict(base, transaction_state="settled")) is True
    assert navigation_receipt_completed(dict(base, transaction_state="applied")) is False
    assert navigation_receipt_completed(dict(base, transaction_state="settled", settled_by="quiet")) is False


@given(
    is_dict=st.booleans(),
    operation=st.sampled_from(["drag", "act", None]),
    gesture=st.sampled_from([True, False, 1, None]),
    release=st.sampled_from([True, False, 1, None]),
    tx_state=st.sampled_from(["settled", "applied"]),
    settled_by=st.sampled_from(["drag_render_completed", "quiet"]),
    unconfirmed=st.sampled_from([True, False, None, 1]),
)
def test_s4_drag_receipt_completed_matches_spec(
    is_dict, operation, gesture, release, tx_state, settled_by, unconfirmed
):
    receipt = (
        {
            "operation": operation,
            "gesture_completed": gesture,
            "release_delivered": release,
            "transaction_state": tx_state,
            "settled_by": settled_by,
            "observation_unconfirmed": unconfirmed,
        }
        if is_dict
        else None
    )
    exp = (
        is_dict
        and operation == "drag"
        and gesture is True
        and release is True
        and tx_state == "settled"
        and settled_by == "drag_render_completed"
        and unconfirmed is not True
    )
    assert drag_receipt_completed(receipt) is exp


# ---------------------------------------------------------------------------
# S5: Pure post-act settle verdict decision table
# ---------------------------------------------------------------------------


def _ref_story_handback(ev: _ActSettleEvidence) -> str | None:
    threshold = _ACT_STORY_HANDBACK_SECONDS if ev.handback_seconds is None else ev.handback_seconds
    if (
        ev.story_flowing
        and not ev.decision
        and ev.settled_story_seconds >= threshold
        and (ev.bridge_settled or (ev.action_applied and not ev.pending_surface))
    ):
        return _ACT_SETTLE_STORY_HANDBACK
    return None


def _ref_positive_verdict(ev: _ActSettleEvidence) -> str | None:
    if ev.text_follows and not ev.terminal:
        return None
    if ev.auto_advancing and not ev.terminal:
        return _ref_story_handback(ev)
    if ev.bridge_settled and ev.navigation_completed and not ev.story_entry and not ev.story_flowing:
        return _ACT_SETTLE_DONE
    if ev.bridge_settled and (
        ev.decision
        or ev.terminal
        or (ev.surface_changed and not ev.pre_gameplay and not ev.story_pausing)
    ):
        return _ACT_SETTLE_DONE
    if (
        ev.bridge_settled
        and ev.post_action_sample
        and not ev.story_flowing
        and not ev.story_pausing
        and not ev.pre_gameplay
    ):
        return _ACT_SETTLE_DONE
    return _ref_story_handback(ev)


def _ref_awaits_outcome(ev: _ActSettleEvidence) -> bool:
    if ev.terminal:
        return False
    if ev.text_follows or ev.auto_advancing:
        return True
    if ev.decision:
        return False
    if ev.story_flowing:
        return not ev.story_boundary
    if ev.story_pausing:
        return True
    if ev.story_entry:
        return True if ev.pre_gameplay else not (ev.bridge_settled and ev.surface_changed)
    if ev.rescrape_expected:
        return not (ev.bridge_settled and (ev.post_action_sample or ev.surface_changed))
    return ev.empty_probe_pending


_EVIDENCE_ST = st.builds(
    _ActSettleEvidence,
    bridge_settled=st.booleans(),
    navigation_completed=st.booleans(),
    post_action_sample=st.booleans(),
    decision=st.booleans(),
    surface_changed=st.booleans(),
    story_flowing=st.booleans(),
    story_pausing=st.booleans(),
    terminal=st.booleans(),
    action_applied=st.booleans(),
    pending_surface=st.booleans(),
    pre_gameplay=st.booleans(),
    auto_advancing=st.booleans(),
    text_follows=st.booleans(),
    settled_story_seconds=st.sampled_from([0.0, 25.0, 240.0, 250.0]),
    handback_seconds=st.sampled_from([None, 25.0, 240.0]),
    story_boundary=st.booleans(),
    story_entry=st.booleans(),
    rescrape_expected=st.booleans(),
    empty_probe_pending=st.booleans(),
)


@given(ev=_EVIDENCE_ST)
@settings(max_examples=400, deadline=None)
def test_s5_settle_verdict_table_matches_reference_spec(ev: _ActSettleEvidence):
    assert _act_settle_story_handback(ev) == _ref_story_handback(ev)
    assert _act_settle_positive_verdict(ev) == _ref_positive_verdict(ev)
    assert _act_settle_awaits_outcome(ev) == _ref_awaits_outcome(ev)
    pos = _ref_positive_verdict(ev)
    exp_verdict = pos if pos is not None else (_ACT_SETTLE_CONTINUE if _ref_awaits_outcome(ev) else _ACT_SETTLE_DONE)
    assert _act_settle_verdict(ev) == exp_verdict


def test_s5_settle_verdict_explicit_corner_boundaries():
    # Exact threshold equality settled_story_seconds == handback_seconds triggers handback.
    exact = _ActSettleEvidence(story_flowing=True, action_applied=True, settled_story_seconds=25.0, handback_seconds=25.0)
    assert _act_settle_story_handback(exact) == _ACT_SETTLE_STORY_HANDBACK
    exact.pending_surface = True
    assert _act_settle_story_handback(exact) is None  # relaxed arm blocked by stale/pending surface
    exact.bridge_settled = True
    assert _act_settle_story_handback(exact) == _ACT_SETTLE_STORY_HANDBACK

    # text_follows holds even when settled+decision, unless terminal=True.
    tf = _ActSettleEvidence(bridge_settled=True, decision=True, text_follows=True)
    assert _act_settle_verdict(tf) == _ACT_SETTLE_CONTINUE
    tf.terminal = True
    assert _act_settle_verdict(tf) == _ACT_SETTLE_DONE

    # auto_advancing suppresses decision DONE, allows story_handback, and ends on terminal.
    aa = _ActSettleEvidence(bridge_settled=True, decision=True, surface_changed=True, auto_advancing=True)
    assert _act_settle_verdict(aa) == _ACT_SETTLE_CONTINUE
    aa_hb = _ActSettleEvidence(story_flowing=True, action_applied=True, auto_advancing=True,
                               settled_story_seconds=30.0, handback_seconds=25.0)
    assert _act_settle_verdict(aa_hb) == _ACT_SETTLE_STORY_HANDBACK

    # navigation_completed finishes non-story nav even during pre_gameplay, but not story_entry or story_flowing.
    nav = _ActSettleEvidence(bridge_settled=True, navigation_completed=True, pre_gameplay=True, empty_probe_pending=True)
    assert _act_settle_verdict(nav) == _ACT_SETTLE_DONE
    assert _act_settle_positive_verdict(_ActSettleEvidence(bridge_settled=True, navigation_completed=True, story_entry=True)) is None
    assert _act_settle_positive_verdict(_ActSettleEvidence(bridge_settled=True, navigation_completed=True, story_flowing=True)) is None

    # surface_changed and post_action_sample respect pre_gameplay and story_pausing.
    assert _act_settle_verdict(_ActSettleEvidence(bridge_settled=True, surface_changed=True, story_pausing=True)) == _ACT_SETTLE_CONTINUE
    assert _act_settle_verdict(_ActSettleEvidence(bridge_settled=True, surface_changed=True, pre_gameplay=True, story_entry=True)) == _ACT_SETTLE_CONTINUE
    assert _act_settle_verdict(_ActSettleEvidence(bridge_settled=True, surface_changed=True, story_entry=True)) == _ACT_SETTLE_DONE
    assert _act_settle_verdict(_ActSettleEvidence(bridge_settled=True, post_action_sample=True, pre_gameplay=True, rescrape_expected=True)) == _ACT_SETTLE_DONE
    assert _act_settle_positive_verdict(_ActSettleEvidence(bridge_settled=True, post_action_sample=True, pre_gameplay=True)) is None
    assert _act_settle_positive_verdict(_ActSettleEvidence(bridge_settled=True, post_action_sample=True, story_pausing=True)) is None
    assert _act_settle_positive_verdict(_ActSettleEvidence(bridge_settled=True, post_action_sample=True, story_flowing=True)) is None

    # story_entry awaits bridge_settled AND surface_changed (once past pre_gameplay).
    assert _act_settle_awaits_outcome(_ActSettleEvidence(story_entry=True, bridge_settled=False, surface_changed=False)) is True
    assert _act_settle_awaits_outcome(_ActSettleEvidence(story_entry=True, bridge_settled=True, surface_changed=False)) is True
    assert _act_settle_awaits_outcome(_ActSettleEvidence(story_entry=True, bridge_settled=False, surface_changed=True)) is True
    assert _act_settle_awaits_outcome(_ActSettleEvidence(story_entry=True, bridge_settled=True, surface_changed=True)) is False

    # rescrape_expected awaits bridge_settled AND (post_action_sample OR surface_changed).
    assert _act_settle_awaits_outcome(_ActSettleEvidence(rescrape_expected=True, bridge_settled=True)) is True
    assert _act_settle_awaits_outcome(_ActSettleEvidence(rescrape_expected=True, post_action_sample=True)) is True
    assert _act_settle_awaits_outcome(_ActSettleEvidence(rescrape_expected=True, bridge_settled=True, post_action_sample=True)) is False
    assert _act_settle_awaits_outcome(_ActSettleEvidence(rescrape_expected=True, bridge_settled=True, surface_changed=True)) is False


# ---------------------------------------------------------------------------
# S6: _post_action_sample_is_after provenance proofs
# ---------------------------------------------------------------------------


@given(
    is_dict=st.booleans(),
    sample_sid=st.sampled_from(["s1", "s2", None, ""]),
    sample_sseq=st.one_of(st.none(), st.booleans(), st.integers(0, 6)),
    sample_seq=st.one_of(st.none(), st.booleans(), st.integers(0, 6)),
    sid=st.sampled_from(["s1", None, ""]),
    sseq=st.one_of(st.none(), st.booleans(), st.integers(0, 6)),
    aseq=st.one_of(st.none(), st.booleans(), st.integers(0, 6)),
)
@example(is_dict=True, sample_sid="s1", sample_sseq=3, sample_seq=10, sid="s1", sseq=3, aseq=1)
@example(is_dict=True, sample_sid="s1", sample_sseq=4, sample_seq=1, sid="s1", sseq=3, aseq=10)
@example(is_dict=True, sample_sid="s2", sample_sseq=1, sample_seq=5, sid="s1", sseq=3, aseq=5)
def test_s6_post_action_sample_is_after_matches_spec(
    is_dict, sample_sid, sample_sseq, sample_seq, sid, sseq, aseq
):
    sample = {"_source_id": sample_sid, "_source_seq": sample_sseq, "_seq": sample_seq} if is_dict else None
    if not is_dict:
        exp = False
    elif sid and type(sseq) is int and sample_sid == sid and type(sample_sseq) is int:
        exp = sample_sseq > sseq
    elif type(aseq) is int and type(sample_seq) is int:
        exp = sample_seq > aseq
    else:
        exp = False
    assert _post_action_sample_is_after(sample, source_id=sid, source_seq=sseq, admission_seq=aseq) is exp


# ---------------------------------------------------------------------------
# S7: _act_settle_deadline monotonic bounds & overflow safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params,remaining",
    [
        ({"_result_deadline": 290}, 280.0),
        ({"timeout": None, "_result_deadline": 290}, 280.0),
        ({"_result_deadline": 0}, 0.0),
        ({"_result_deadline": -5}, 0.0),
        ({"_result_deadline": -(10**400)}, 0.0),
        ({"_result_deadline": 10**400}, CALL_BUDGET_SECONDS),
        ({"timeout": 5, "_result_deadline": 290}, 5.0),
        ({"timeout": -3, "_result_deadline": 290}, 0.0),
        ({"timeout": 200, "_result_deadline": 290}, 200.0),
        ({"timeout": 5, "_result_deadline": 10**400}, 5.0),
        ({"timeout": 5, "_result_deadline": -(10**400)}, 0.0),
        ({"timeout": "bad", "_result_deadline": 50}, 40.0),
        ({}, 60.0),
        ({"timeout": None}, 60.0),
        ({"timeout": 15}, 15.0),
        ({"timeout": -5}, 0.0),
        ({"timeout": 120}, 60.0),
        ({"timeout": 10**400}, 60.0),
        ({"timeout": "bad"}, 60.0),
    ],
)
def test_s7_act_settle_deadline_bounds(monkeypatch, params, remaining):
    monkeypatch.setattr(act_settle, "time", SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: 10.0))
    assert _act_settle_deadline(params) == 10.0 + remaining


# ---------------------------------------------------------------------------
# S8: Deterministic fake-clock story-window & settle-loop contracts (0 sleeps)
# ---------------------------------------------------------------------------


def test_s8_public_and_internal_wait_act_window_wiring(monkeypatch):
    seen = []
    real_hb = handlers._WaitStoryHandback

    def capture(inner, *, seconds, armed, since=None, idle_seconds=None, answered_requests=()):
        seen.append(dict(seconds=seconds, armed=armed, idle=idle_seconds))
        return real_hb(
            inner, seconds=seconds, armed=armed, since=since,
            idle_seconds=idle_seconds, answered_requests=answered_requests,
        )

    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(_wait_handlers, "_WaitStoryHandback", capture)
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "wait", {})
    assert seen[-1] == dict(seconds=237.0, armed=True, idle=20.0)
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "wait", {"timeout": 40})
    assert seen[-1]["idle"] == 20.0 and seen[-1]["armed"]
    handlers.handle_wait(handlers.HandlerContext(client=MockClient()), {"timeout": 60})
    assert seen[-1]["seconds"] == 20.0 and seen[-1]["idle"] is None

    # Decision found after a story handback is not marked _interrupted.
    class FiredHandback:
        fired, idle_fired = True, False
        def __init__(self, *_a, **_kw): pass
        def __call__(self, _b): return True

    monkeypatch.setattr(_wait_handlers, "_WaitStoryHandback", FiredHandback)
    mc = MockClient()
    mc._wait_result = MockWaitResult(
        events=[{"type": "narration", "text": "The storm passes."}],
        pending={"type": "choice_request", "id": "after-storm", "choices": ["Go on", "Rest"]},
    )
    mc._wait_result.interrupted = True
    out = handlers.handle_wait(handlers.HandlerContext(client=mc), {"timeout": 5})
    assert "Go on" in out["pending"] and "_interrupted" not in out

    # Public act defaults result_timeout to 290 s and honors explicit values including 0 and None.
    act_params: dict = {}
    monkeypatch.setitem(handlers._HANDLERS, "act", lambda _c, p: act_params.update(p) or {"ok": True})
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1"})
    assert act_params["result_timeout"] == 290.0
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1", "result_timeout": 30})
    assert act_params["result_timeout"] == 30
    act_params.clear()
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1", "timeout": None})
    assert handlers._act_result_timeout(act_params) == 290.0
    act_params.clear()
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1", "timeout": 0})
    assert handlers._act_result_timeout(act_params) == 0.0


def test_s8_wait_story_handback_clock_with_fake_time(monkeypatch):
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

    clock = [100.0]
    install_clock(
        monkeypatch,
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)),
        HANDLER_CLOCK_MODULES,
    )
    hb = handlers._WaitStoryHandback(None, seconds=285.0, armed=True, since=clock[0], idle_seconds=20.0)
    assert hb([]) is None
    clock[0] += 10.0
    hb([{"type": "narration", "text": "A line."}])
    clock[0] += 15.0
    assert hb([]) is None  # narration reset the 20 s idle timer at t=110
    clock[0] += 6.0
    assert hb([]) is True and hb.fired and not hb.idle_fired

    # Decision disarms before idle.
    hb_dec = handlers._WaitStoryHandback(None, seconds=285.0, armed=True, since=clock[0], idle_seconds=0.0)
    assert hb_dec([{"type": "choice_request", "id": "m"}]) is None and not hb_dec.idle_fired

    # Answered-request alias is skipped, while a successor choice disarms the window.
    alias = {"type": "choice_request", "logical_request_id": "first", "id": "republished"}
    successor = {"type": "choice_request", "id": "second"}
    line = {"type": "narration", "text": "Next line."}
    hb_alias = handlers._WaitStoryHandback(
        None, seconds=1.0, armed=True, since=clock[0] - 5.0, answered_requests=("first",)
    )
    assert hb_alias([alias, line]) is True
    hb_succ = handlers._WaitStoryHandback(
        None, seconds=1.0, armed=True, since=clock[0] - 5.0, answered_requests=("first",)
    )
    assert hb_succ([alias, successor, line]) is None and not hb_succ.fired


def _run_settle_loop(monkeypatch, outputs, *, budget=290.0, wall_step=0.0):
    clock = {"mono": 10.0, "wall": 10_000.0}
    fake_time = SimpleNamespace(
        time=lambda: clock["wall"],
        monotonic=lambda: clock["mono"],
        sleep=lambda s: clock.__setitem__("mono", clock["mono"] + s),
    )
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock
    from vnflight import wait_handlers as _wait_handlers

    feed = iter(outputs)
    polls = []

    def wait(_ctx, params):
        polls.append(params)
        step = min(1.0, params["timeout"]) if wall_step else params["timeout"]
        clock["mono"] += step
        clock["wall"] += wall_step
        return next(feed, {})

    observer = SimpleNamespace(
        judge=lambda *_a, **_kw: _ACT_SETTLE_CONTINUE,
        handback_clock_running=False,
        story_handback_at=None,
        note_transaction=lambda _v: None,
        note_empty_probe=lambda _m: None,
    )
    params = {"_result_deadline": 10.0 + budget}
    with monkeypatch.context() as mp:
        install_clock(mp, fake_time, (*HANDLER_CLOCK_MODULES, act_settle))
        mp.setattr(_act_settle_handlers, "_stop_failed_or_preempted_act", lambda *_a: False)
        mp.setattr(_wait_handlers, "_keep_rejected_render_occurrences", lambda *_a: None)
        mp.setattr(_act_settle_handlers, "handle_wait", wait)
        if wall_step:
            params["timeout"] = 60
        else:
            mp.setattr(_act_settle_handlers, "_merge_newer_render", lambda *_a, **_kw: None)
        handlers._settle_act_until_verdict(
            SimpleNamespace(), {}, params, {"text": "opening"}, observer
        )
    return clock["mono"] - 10.0, polls


def test_s8_settle_loop_idle_story_churn_clock_jumps_and_interruption(monkeypatch):
    # Quiet act exits after WAIT_IDLE_SECONDS, not 290 s.
    quiet_dt, _ = _run_settle_loop(monkeypatch, [])
    assert handlers.WAIT_IDLE_SECONDS <= quiet_dt < handlers.WAIT_IDLE_SECONDS + 10

    # Continuous new story and repeated identical narration both extend past the old 60 s cap.
    story_dt, _ = _run_settle_loop(monkeypatch, [{"text": f"line {n}"} for n in range(40)])
    assert story_dt > 60.0
    repeat_dt, _ = _run_settle_loop(monkeypatch, [{"text": "The wind howls."} for _ in range(40)])
    assert repeat_dt > 60.0

    # Button-only churn without story still exits at the idle window.
    churn_dt, _ = _run_settle_loop(monkeypatch, [{"buttons": f"Countdown {n}"} for n in range(200)])
    assert churn_dt < handlers.WAIT_IDLE_SECONDS + 10

    # System wall-clock jumps (-3600 / +3600) cannot extend or shrink monotonic settle budgets.
    for jump in (-3600.0, 3600.0):
        dt, polls = _run_settle_loop(monkeypatch, [], budget=3.25, wall_step=jump)
        assert len(polls) == 3 and dt == pytest.approx(3.25)


@pytest.mark.parametrize("wall_step", [0, -3600, 3600])
def test_s8_post_choice_advance_preserves_remaining_budget(monkeypatch, wall_step):
    clock = {"wall": 10000.0, "mono": 10.0}
    mc = MockClient()
    ctx = handlers.HandlerContext(client=mc)
    stale = dict(type="choice_request", id="stale", choices=["Tell him."])
    fresh = dict(type="choice_request", id="fresh", choices=["Leave."])
    mc._state = dict(status="waiting_for_input", pending_request=stale)
    mc._act_result = dict(ok=True, resolved_as="choice")
    waits = [
        MockWaitResult(events=[dict(type="narration", text="She begins.")], pending=stale),
        MockWaitResult(events=[], pending=stale),
        MockWaitResult(events=[dict(type="narration", text="Finished.")], pending=fresh),
    ]
    budgets = []

    def fake_wait(timeout=60, **_kw):
        budgets.append(timeout)
        if len(waits) == 1:
            clock["mono"] += timeout
            clock["wall"] += timeout
        r = waits.pop(0)
        mc._acted_request_id = None
        mc._state = dict(status="waiting_for_input", pending_request=r.pending)
        return r

    def fake_cmd(name, **_kw):
        assert name == "advance"
        clock["mono"] += 4.75
        clock["wall"] += 4.75 + wall_step
        return dict(ok=True, success=True)

    mc.wait, mc.command = fake_wait, fake_cmd
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

    ft = SimpleNamespace(time=lambda: clock["wall"], monotonic=lambda: clock["mono"], sleep=lambda _: None)
    install_clock(monkeypatch, ft, (*HANDLER_CLOCK_MODULES, act_settle))
    handlers.handle_act(ctx, dict(target="1", wait=True, timeout=5))
    assert clock["mono"] == pytest.approx(15.0) and budgets[-1] == pytest.approx(0.25)


def test_s8_interrupt_after_settle_prevents_followup_wait(monkeypatch):
    interrupted = False
    ctx_int = handlers.HandlerContext(client=MockClient())
    ctx_int.hooks.on_event = lambda _events: interrupted
    rendered = {"buttons": "Old button", "_data": {"buttons": [{"label": "Old button"}]}}
    calls = []
    monkeypatch.setattr(_act_settle_handlers, "handle_wait", lambda _c, p: calls.append(p) or dict(rendered))
    monkeypatch.setattr(
        _act_settle_handlers, "_ActSettleObserver",
        lambda *_a, **_kw: SimpleNamespace(
            preempts=True, story_handback=False, note_transaction=lambda _v: None, judge=lambda _v: None
        ),
    )

    def mark_interrupted(_c, _r, _p, cur, _s):
        nonlocal interrupted
        interrupted = True
        return cur

    monkeypatch.setattr(_act_settle_handlers, "_settle_act_until_verdict", mark_interrupted)
    res_int = {"ok": True, "resolved_as": "choice"}
    handlers._settle_wait_after_action(
        ctx_int, res_int, {"timeout": 10}, button_context=False, pre_state_sig=None,
        pre_rendered=rendered, pre_visible_sig=handlers._visible_output_signature(rendered),
        pre_pending_id=None, pre_was_button_only=False,
    )
    assert len(calls) == 1 and res_int.get("_interrupted") is True


# ---------------------------------------------------------------------------
# S9: Once-only receipt headline & continuation target selection
# ---------------------------------------------------------------------------


def _choice_receipt(nonce: str, number: int | None = None) -> dict:
    res: dict = {
        "transaction": {
            "action_nonce": nonce,
            "resolved_as": "choice",
            "operation": "act",
            "transaction_state": "applied",
            "success": True,
            "resolved_label": "I was hoping you'd tell me.",
        }
    }
    if number is not None:
        res["presented_number"] = number
    return res


def test_s9_receipt_headline_rendered_once_and_settling_continuation(monkeypatch):
    from vnflight import presented_table

    ctx = SimpleNamespace(client=SimpleNamespace())
    first, again, other = _choice_receipt("a", 3), _choice_receipt("a"), _choice_receipt("b", 1)
    for r in (first, again, other):
        handlers._mark_rendered_receipt(ctx, r)
    assert "Selected 3: I was hoping you'd tell me." in handlers.render_tool_result_text(first)
    assert "Selected" not in handlers.render_tool_result_text(again)
    assert "Selected 1:" in handlers.render_tool_result_text(other)

    # Accepted receipt does not consume the mark before it can render.
    ctx_pend = SimpleNamespace(client=SimpleNamespace())
    pending = _choice_receipt("a")
    pending["transaction"]["transaction_state"] = "accepted"
    handlers._mark_rendered_receipt(ctx_pend, pending)
    applied = _choice_receipt("a")
    handlers._mark_rendered_receipt(ctx_pend, applied)
    assert "Selected" in handlers.render_tool_result_text(applied)

    # JSON output format does not consume the text receipt mark.
    marked = []
    monkeypatch.setattr(handlers, "_mark_rendered_receipt", lambda _c, r: marked.append(r))
    monkeypatch.setattr(presented_table, "publish_binding", lambda *_a, **_kw: None)
    monkeypatch.setattr(handlers, "run_public_tool", lambda c, _n, p, h: h(c, p))
    monkeypatch.setitem(handlers._HANDLERS, "state", lambda _c, _p: _choice_receipt("a"))
    dctx = SimpleNamespace(output_format="text", _presentation_lane_epoch=0, client=SimpleNamespace())
    handlers._dispatch_tool(dctx, "state", {"format": "json"})
    assert marked == []
    handlers._dispatch_tool(dctx, "state", {})
    assert len(marked) == 1


def test_s9_plain_settling_continuation_and_handback_note_ordering(monkeypatch):
    patch_text_interface(monkeypatch, ["mcp"])

    def settling():
        return {
            "transaction": {"action_nonce": "a", "transaction_state": "applied", "pending": True},
            "warning": 'The transaction is still settling. Call wait(action_nonce="a") again to continue it.',
        }

    only = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=["a"]))
    shown = settling()
    handlers._plain_settling_continuation(only, {}, shown)
    assert shown["warning"] == "No choice yet; call wait() to continue."

    older = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=["old", "a"]))
    kept = settling()
    handlers._plain_settling_continuation(older, {}, kept)
    assert 'wait(action_nonce="a")' in kept["warning"]

    scoped = settling()
    handlers._plain_settling_continuation(only, {"action_nonce": "a"}, scoped)
    assert 'wait(action_nonce="a")' in scoped["warning"]

    for state in ("accepted", "acceptance_unknown"):
        unconf = settling()
        unconf["transaction"]["transaction_state"] = state
        handlers._plain_settling_continuation(only, {}, unconf)
        assert 'wait(action_nonce="a")' in unconf["warning"]

    for surface in ("pending", "buttons"):
        with_controls = dict(settling(), **{surface: "1: Leave"})
        handlers._plain_settling_continuation(only, {}, with_controls)
        assert with_controls["warning"] == (
            "The action ran. Do not repeat it. Call wait() for the result before choosing again."
        )

    # Hand-back and settling notes follow the story; refusal warnings lead.
    rendered_dict = dict(
        _choice_receipt("a", 15),
        text="[The Narrator] The bell! Move.",
        _footer="Day 1",
        warning="No choice yet; call wait() to continue.",
    )
    txt = handlers.render_tool_result_text(rendered_dict)
    assert txt.index("Selected 15:") < txt.index("The bell!") < txt.index("Note: No choice yet") < txt.index("Day 1")
    rendered_dict["warning"] = "The action ran. Do not repeat it. Call wait() for the result before choosing again."
    txt2 = handlers.render_tool_result_text(rendered_dict)
    assert txt2.index("The bell!") < txt2.index("Note: The action ran")
    rendered_dict["warning"] = "Action refused."
    assert handlers.render_tool_result_text(rendered_dict).startswith("Note: Action refused.")

    # Single continuation instruction across story-window handbacks.
    for active, params, expected in [
        (["a"], {}, "wait()"),
        (["old", "a"], {}, 'wait(action_nonce="a")'),
        (["a"], {"action_nonce": "a"}, 'wait(action_nonce="a")'),
    ]:
        c = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=active))
        r = _choice_receipt("a")
        r["text"] = "One more page."
        handlers._ensure_transaction_recovery_guidance(r)
        _mark_act_story_continues(r)
        handlers._plain_settling_continuation(c, params, r)
        out = handlers.render_tool_result_text(r)
        assert out.count("wait(") == 1 and expected in out
        strip_wait_again_notes(r)
        assert not r.get("warning")


# ---------------------------------------------------------------------------
# S10: text_follows_hold_for_state, checkpointing & ReaderContinuation parity
# ---------------------------------------------------------------------------


def test_s10_text_follows_hold_approx():
    from vnflight.act_settle import (
        TEXT_FOLLOWS_STORY_TYPES,
        _TEXT_FOLLOWS_REMEMBERED,
        restore_text_follows_rows,
        text_follows_checkpoint_rows,
        text_follows_hold_for_state,
    )

    assert TEXT_FOLLOWS_STORY_TYPES == frozenset({"dialogue", "narration", "screen_text", "notification"})
    seen = {}
    assert text_follows_hold_for_state(seen, None, now=10.0) == 0.0
    assert text_follows_hold_for_state(seen, {"interaction_serial": 1}, now=10.0) == 0.0

    gs = {"_shim_instance": "shim-1", "interaction_serial": 7, "_text_follows": 3.0, "_seq": 10}
    assert text_follows_hold_for_state(seen, gs, (), now=10.0) == pytest.approx(3.0)
    assert text_follows_hold_for_state(seen, gs, None, now=11.0) == pytest.approx(2.0)

    # Non-story rows, malformed rows, bool _seq, or story rows at/before marker seq do NOT release.
    ignored_rows = [
        "not-a-dict",
        {"type": "narration", "_seq": True},
        {"type": "narration", "_seq": 9},
        {"type": "narration", "_seq": 10},
        {"type": "stats_update", "_seq": 11},
        {"type": "screen_content", "_seq": 11},
    ]
    assert text_follows_hold_for_state(seen, gs, ignored_rows, now=11.5) == pytest.approx(1.5)

    # If marker has no seq, story rows cannot release by seq comparison.
    gs_noseq = {"_shim_instance": "shim-1", "interaction_serial": 8, "_text_follows": 4.0}
    assert text_follows_hold_for_state(seen, gs_noseq, [{"type": "narration", "_seq": 99}], now=20.0) == pytest.approx(4.0)

    # Each TEXT_FOLLOWS_STORY_TYPES with _seq > marker["seq"] releases immediately.
    for idx, kind in enumerate(sorted(TEXT_FOLLOWS_STORY_TYPES), start=20):
        local_seen = {}
        state = {"_shim_instance": "s", "interaction_serial": idx, "_text_follows": 3.0, "_seq": 5}
        assert text_follows_hold_for_state(local_seen, state, [{"type": kind, "_seq": 6}], now=1.0) == 0.0
        assert local_seen[("s", idx)] == float("-inf")


def test_s10_text_checkpoint_serialization_restoration_across_wall():
    from vnflight.act_settle import (
        TEXT_FOLLOWS_STORY_TYPES,
        _TEXT_FOLLOWS_REMEMBERED,
        restore_text_follows_rows,
        text_follows_checkpoint_rows,
        text_follows_hold_for_state,
    )

    # Checkpoint serialization & restoration across wall/monotonic clock shifts.
    src_seen = {
        ("s", 1): 100.0,           # seen 2s ago when now_mono=102
        ("bad", 3, 4): 100.0,      # non-2-tuple ignored without stopping loop
        ("s", None): 101.0,        # serial None allowed
        ("s", 2): float("-inf"),   # already released
    }
    assert text_follows_checkpoint_rows(None, now_mono=102.0, now_wall=5000.0) == []
    rows = text_follows_checkpoint_rows(src_seen, now_mono=102.0, now_wall=5000.0)
    assert rows == [["s", 1, 4998.0], ["s", None, 4999.0], ["s", 2, None]]

    # New process 0.5s later in wall time (now_wall=5000.5) with completely different monotonic base (now_mono=10.0):
    dst_seen = {}
    restore_text_follows_rows(dst_seen, "not-a-list", now_mono=10.0, now_wall=5000.5)
    assert dst_seen == {}

    noisy_rows = rows + [
        "bad",
        ["only-two", 1],
        [123, 1, 4999.0],
        ["s", "not-int", 4999.0],
        ["s", True, 4999.0],
        ["s", 10, True],
        ["s", 11, float("nan")],
        ["s", 12, float("inf")],
        ["s", 13, 5000.6],         # future wall time (clock went backward) rejected
        ["s", 14, 5000.5],         # exact boundary (first == now_wall) accepted -> now_mono
    ]
    restore_text_follows_rows(dst_seen, noisy_rows, now_mono=10.0, now_wall=5000.5)
    assert dst_seen[("s", 1)] == pytest.approx(7.5)
    assert dst_seen[("s", None)] == pytest.approx(8.5)
    assert dst_seen[("s", 2)] == float("-inf")
    assert dst_seen[("s", 14)] == pytest.approx(10.0)
    assert all(("s", k) not in dst_seen for k in (10, 11, 12, 13))

    # Tail truncation to _TEXT_FOLLOWS_REMEMBERED on restore.
    many = [["s", i, None] for i in range(_TEXT_FOLLOWS_REMEMBERED + 5)]
    bounded = {}
    restore_text_follows_rows(bounded, many, now_mono=10.0, now_wall=100.0)
    assert len(bounded) == _TEXT_FOLLOWS_REMEMBERED
    assert ("s", 4) not in bounded and ("s", 5) in bounded


def test_s10_released_text_follows_hold_stays_released_on_reattach(tmp_path):
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding
    from vnflight.reader_continuation import ReaderContinuation
    cred = Credential("slot", CredentialBinding("http://127.0.0.1:9600", "b1", "g1", 1), "tok")
    c1 = BridgeClient(cred.binding.bridge_url, credential=cred)
    c1.session_runtime = SimpleNamespace(path=tmp_path / "mcp.json")
    c1.see_visuals = True
    c1.instance_id = "inst-1"
    c1._instance_reset_generation = 0
    c1.text_follows_hold({"_shim_instance": "s1", "interaction_serial": 3, "_text_follows": 4.0, "_seq": 1},
                         [{"type": "narration", "_seq": 2}])  # releases ("s1", 3)
    ctx1 = handlers.HandlerContext(c1)
    ReaderContinuation().save(ctx1)

    c2 = BridgeClient(cred.binding.bridge_url, credential=cred)
    c2.session_runtime = c1.session_runtime
    c2._get = lambda *a, **k: (200, {"instance_id": "inst-1", "reset_generation": 0, "status": "running",
                                     "transcript": [], "event_counter": 2, "see_visuals": True})
    ctx2 = handlers.HandlerContext(c2)
    assert ReaderContinuation().attach(ctx2)
    assert c2.text_follows_hold({"_shim_instance": "s1", "interaction_serial": 3, "_text_follows": 4.0, "_seq": 1}) == 0.0


# ---------------------------------------------------------------------------
# S11: Extended Settle Contracts (game-menu entry orders, replayed choice
#      receipts, per-game story window case folding, and settle render merge)
# ---------------------------------------------------------------------------


def test_s11_game_gamestate_simplenamespace_push_close(monkeypatch):
    from vnflight import bridge as bridge_mod
    from vnflight.bridge import GameState
    from vnflight.format import build_wait_data, format_wait_text
    menu_frame = {
        "type": "game_state", "interaction_serial": 2, "awaited_screens": ["save"],
        "interactions": [
            {"id": "m1", "label": "Load", "display_label": "Load", "source": "button", "screen": "menu", "type": "nav"},
            {"id": "m2", "label": "Return", "display_label": "Return", "source": "button", "screen": "menu", "type": "nav"},
        ],
        "screen_buttons": [{"label": "Load", "index": 1}, {"label": "Return", "index": 2}],
    }
    for order in ("receipt_first", "state_first"):
        elapsed = [1000.0]
        from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock

        real_t = bridge_mod.time
        install_clock(
            monkeypatch,
            SimpleNamespace(monotonic=lambda _e=elapsed: _e[0], time=real_t.time, sleep=real_t.sleep),
            BRIDGE_CLOCK_MODULES,
        )
        gs = GameState()
        try:
            gs.push_event({
                "type": "game_state", "interaction_serial": 1,
                "interactions": [{"id": "b1", "label": "Save", "display_label": "Save", "source": "button", "screen": "hud", "type": "nav"}],
                "screen_buttons": [{"label": "Save", "index": 1}],
            })
            assert gs.submit_command_with_ack({"name": "act", "nonce": "open", "reset_generation": 0, "args": {"label": "Save"}})[0]
            assert gs.consume_command()["nonce"] == "open"
            gs.push_event({"type": "command_result", "command": "act", "nonce": "open", "success": True, "execution_pending": True, "resolved_as": "button", "interaction_type": "nav"})
            entered = {"type": "command_result", "command": "act", "nonce": "open", "success": True, "execution_pending": False, "navigation_entered": True, "resolved_as": "button", "interaction_type": "nav"}
            for ev in ([dict(menu_frame), entered] if order == "state_first" else [entered, dict(menu_frame)]):
                gs.push_event(ev)
            for _ in range(3):
                elapsed[0] += gs._ACTION_SETTLE_GRACE / 2
                gs.push_event(dict(menu_frame))
            elapsed[0] += gs._ACTION_SETTLE_GRACE
            assert gs.get_action_transaction("open")["transaction_state"] == "settled"
            assert gs.submit_command_with_ack({"name": "act", "nonce": "next", "reset_generation": 0, "args": {"label": "Load"}})[0]
        finally:
            gs._durability.close()
            install_clock(monkeypatch, real_t, BRIDGE_CLOCK_MODULES)

    # 2. Choice receipt replayed after its successor menu arrived still marks settle_observed.
    gs_rep = GameState()
    try:
        gs_rep.slot_id = 1
        gs_rep.set_pending_request({"type": "choice_request", "id": "menu1", "choices": ["Go", "Stay"]})
        assert gs_rep.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "c1", "reset_generation": 0})[0]
        gs_rep.consume_command()
        gs_rep.push_event({"type": "narration", "text": "You go."})
        gs_rep.set_pending_request({"type": "choice_request", "id": "menu2", "choices": ["Left", "Right"]})
        gs_rep.push_event({"type": "command_result", "command": "act", "nonce": "c1", "success": True, "execution_pending": False, "resolved_as": "choice", "interaction_type": "choice"})
        assert gs_rep._act_transactions["c1"].get("settle_observed")
    finally:
        gs_rep._durability.close()

    # 3. Per-game story_window_seconds matches uppercase config game IDs case-insensitively.
    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    sw_client = SimpleNamespace(
        credential=SimpleNamespace(binding=SimpleNamespace(game_launch_id="L")),
        session_runtime=SimpleNamespace(document={"reservations": {"L": {"game_id": "fixturegame"}}}),
    )
    assert handlers._story_window(SimpleNamespace(story_window=None, config={"games": {"FixtureGame": {"story_window_seconds": 40}}}, games_dir=None, client=sw_client)) == 40
    assert handlers._story_window(SimpleNamespace(story_window=None, config={"games": {"OtherGame": {"story_window_seconds": 40}}}, games_dir=None, client=sw_client)) is None

    # 4. _merge_newer_render & _adopt_settle_render contracts (stat delta dedup, rejected render, map scrape guard).
    def _mk_rendered(*evs):
        d = build_wait_data(list(evs))
        o = format_wait_text(d)
        o["_data"] = d
        return o

    with pytest.raises(ValueError):
        handlers._merge_newer_render({"text": "A."}, {"text": "B."}, keep_story=False, adopt_state=False)

    rej_base = _mk_rendered({"type": "narration", "text": "A.", "_seq": 1})
    rej_base["pending"] = "1: Go"
    rej_new = _mk_rendered({"type": "narration", "text": "B.", "_seq": 2})
    rej_new["pending"] = "1: Stale"
    handlers._merge_newer_render(rej_base, rej_new, keep_story=True, adopt_state=False)
    assert rej_base["text"].splitlines() == ["A.", "B."] and rej_base["pending"] == "1: Go"

    rep_only = _mk_rendered({"type": "narration", "text": "A.", "_seq": 1})
    handlers._merge_newer_render(rep_only, _mk_rendered({"type": "narration", "text": "B.", "_seq": 2}), keep_story=False)
    assert rep_only["text"] == "B."


def test_s11_game_build_wait_data_format():
    from vnflight.format import build_wait_data, format_wait_text
    def _mk_rendered(*evs):
        d = build_wait_data(list(evs))
        o = format_wait_text(d)
        o["_data"] = d
        return o

    kept_stat = _mk_rendered(
        {"type": "narration", "text": "A.", "_seq": 1},
        {"type": "stats_update", "_seq": 2, "changed": {"coins": 55}, "previous": {"coins": 50}},
    )
    handlers._merge_newer_render(
        kept_stat,
        _mk_rendered(
            {"type": "narration", "text": "A.", "_seq": 1},
            {"type": "stats_update", "_seq": 2, "changed": {"coins": 55}, "previous": {"coins": 50}},
            {"type": "narration", "text": "B.", "_seq": 3},
        ),
        keep_story=True,
    )
    assert kept_stat["text"].splitlines() == ["A.", "(coins +5)", "B."] and kept_stat["text"].count("+5") == 1

    kept_plain = _mk_rendered({"type": "narration", "text": "A.", "_seq": 1})
    handlers._merge_newer_render(kept_plain, _mk_rendered({"type": "narration", "text": "B.", "_seq": 2}), keep_story=True)
    assert kept_plain["text"].splitlines() == ["A.", "B."] and kept_plain["wait"]["text"] == "B."

    scrape1 = _mk_rendered({"type": "screen_text", "texts": ["Old location"], "_seq": 1})
    newer_menu = {"text": "(no new events)", "pending": "1: Go", "_data": {"pending": {"id": "r"}}}
    handlers._adopt_settle_render(scrape1, newer_menu, stale_scrape_risk=True)
    assert 'Old location' not in str(scrape1.get('text'))
    assert scrape1['wait'] is newer_menu
    assert scrape1[handlers._SCRIPT_STORY_MARKER] is False

    scrape2 = _mk_rendered({"type": "screen_text", "texts": ["Old location"], "_seq": 1})
    handlers._adopt_settle_render(scrape2, {"text": "(no new events)", "_data": {}}, stale_scrape_risk=False)
    assert "Old location" in scrape2["text"]

    scripted = _mk_rendered({"type": "narration", "text": "The scene plays.", "_seq": 1})
    handlers._adopt_settle_render(scripted, _mk_rendered({"type": "narration", "text": "Destination.", "_seq": 2}), stale_scrape_risk=True)
    assert scripted["text"].splitlines() == ["The scene plays.", "Destination."] and scripted[handlers._SCRIPT_STORY_MARKER] is True


TestTextFollowsStateMachine = TextFollowsStateMachine.TestCase
TestTextFollowsStateMachine.settings = settings(max_examples=60, stateful_step_count=40, deadline=None)


from argparse import Namespace
from contextlib import contextmanager
import copy
import email.message
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from urllib.parse import urlsplit
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    bridge as bridge_mod,
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    lib,
    mcp,
    process_ownership as proc_own,
    session_runtime,
)
from vnflight.act_settle import act_story_handback_hint
from vnflight.action_outcome import action_outcome
from vnflight.bridge import BridgeHandler, GameState, SlotManager, TransactionJournalError
from vnflight.client import BridgeClient, input_continuation_metadata
from vnflight.credentials import Credential, CredentialBinding, CredentialError, CredentialRole
from vnflight.durability import storage_error_text
from vnflight.format import (
    build_state_data,
    build_wait_data,
    format_pending_text,
    format_state_text,
    format_wait_text,
    presented_controls,
    set_text_interface,
    tool_ref,
)
from vnflight.handlers import (
    HandlerContext,
    _open_panel_note,
    _with_input_guidance,
    handle_recover_transport,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState, ContinuationInvalidated, LAUNCH_FILE_NAME
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, shim_payload_error, transport_health
from inmem_bridge_helpers import _inmem_bridge_client


def test_s12_masked_input_continuation_observation_unsent(tmp_path: Path) -> None:
    # 3a. Masked input continuation observation vs unsent attempt submission
    for resolved in (False, True):
        for same_text in (False, True):
            mgr, orig, _, _, _, mem_cls = _inmem_bridge_client(tmp_path, f"mask-{resolved}-{same_text}")
            gs = mgr.get(orig.credential.binding.slot_id)
            assert gs is not None
            try:
                gs.set_pending_request({"type": "input_request", "id": "pin", "prompt": "PIN?", "masked": True})
                assert orig.input_text("FAKE-old-value", wait=False)["input_pending"]
                act = gs.consume_action("pin")
                assert act["text"] == "FAKE-old-value"
                if resolved:
                    gs.push_event({"type": "input_resolved", "request_id": "pin", "input_nonce": act["input_nonce"], "success": True, "resolved_by": "external", "masked": True})
                saved_meta = json.loads(json.dumps(input_continuation_metadata(orig._pending_input)))
                assert "FAKE-old-value" not in json.dumps(saved_meta)
                resumed = mem_cls(orig.bridge_url, credential=orig.credential)
                resumed._pending_input = saved_meta
                posts: list[Any] = []
                real_post = resumed._post
                resumed._post = lambda *a, **k: (posts.append(a), real_post(*a, **k))[1]
                ans = handle_tool(HandlerContext(client=resumed), "input_text", {"text": "FAKE-old-value" if same_text else "FAKE-new-value", "wait": False})
                assert ans["confirmed"] is False and ans["success"] is False and ans["accepted"] is False
                assert ans["action_outcome"] == "refused" and ans["reason"] == "input_continuation_observed"
                assert ans["previous_input_confirmed"] is resolved and ans["input_pending"] is (not resolved)
                assert render_tool_result_text(ans).count(ans["message"]) == 1
                assert not posts
                assert not any(v in json.dumps(ans) for v in ("FAKE-old-value", "FAKE-new-value"))
                assert (resumed._pending_input is None) is resolved
            finally:
                gs._durability.close()

    mgr_u, client_u, _, _, _, _ = _inmem_bridge_client(tmp_path, "mask-unsent")
    gs_u = mgr_u.get(client_u.credential.binding.slot_id)
    assert gs_u is not None
    try:
        gs_u.set_pending_request({"type": "input_request", "id": "pin", "masked": True})
        client_u._pending_input = {"body": {"type": "input", "request_id": "pin", "instance_id": gs_u.instance_id, "reset_generation": gs_u.reset_generation, "attempt_id": "a" * 32}}
        ans_u = client_u.input_text("FAKE-current-value", wait=False)
        assert ans_u["accepted"] and ans_u["input_pending"]
        act_u = gs_u.consume_action("pin")
        assert act_u["text"] == "FAKE-current-value"
        gs_u.push_event({"type": "input_resolved", "request_id": "pin", "input_nonce": act_u["input_nonce"], "success": True, "resolved_by": "external", "masked": True})
        assert client_u.input_text("FAKE-current-value", wait=False)["confirmed"]
    finally:
        gs_u._durability.close()

    # 3b. Input unread-story fence & prompt turnover / preflight failure protection
    mgr_f, client_f, shim_f, _, _, _ = _inmem_bridge_client(tmp_path, "input-fence")
    gs_f = mgr_f.get(client_f.credential.binding.slot_id)
    assert gs_f is not None
    try:
        ctx_f = HandlerContext(client_f, output_format="json")
        assert shim_f("POST", "event", {"type": "game_state", "custom_commands": []})[0] == 200
        assert shim_f("POST", "event", {"type": "narration", "text": "A stranger asks your name."})[0] == 200
        assert shim_f("POST", "request", {"type": "input_request", "id": "name", "prompt": "Your name?"})[0] == 200
        assert handle_tool(ctx_f, "state", {}).get("pending") is None
        ref_in = handle_tool(ctx_f, "input_text", {"text": "Alice", "wait": False, "timeout": 1})
        assert ref_in["reason"] == "unread_story" and ref_in.get("accepted") is not True
        assert not shim_f("GET", "action?request_id=name")[1].get("action")
        assert "A stranger asks your name." in str(handle_tool(ctx_f, "wait", {"timeout": 0.2, "_min_wait": 0}))
        typed_in = handle_tool(ctx_f, "input_text", {"text": "Alice", "wait": False, "timeout": 1})
        assert typed_in.get("reason") != "unread_story"
        assert shim_f("GET", "action?request_id=name")[1].get("action")["text"] == "Alice"
    finally:
        gs_f._durability.close()


def test_s12_inmem_bridge_handlercontext_pending(tmp_path: Path) -> None:
    mgr_t, client_t, _, _, _, _ = _inmem_bridge_client(tmp_path, "input-turnover")
    gs_t = mgr_t.get(client_t.credential.binding.slot_id)
    assert gs_t is not None
    try:
        ctx_t = HandlerContext(client_t)
        assert gs_t.set_pending_request({"type": "input_request", "id": "name", "prompt": "Your name?"})
        client_t.poll(timeout=0)
        assert "Your name?" in str(handle_tool(ctx_t, "state", {}))
        orig_state = client_t.state
        seen_ids: list[Any] = []

        def _turn_over(*a, **kw):
            cur = orig_state(*a, **kw)
            seen_ids.append((cur.get("pending_request") or {}).get("id"))
            if len(seen_ids) == 1:
                gs_t.push_event({"type": "narration", "text": "Name entry has closed."})
                assert gs_t.set_pending_request({"type": "input_request", "id": "destination", "prompt": "Destination?"})
            return cur

        client_t.state = _turn_over
        ans_t = handle_tool(ctx_t, "input_text", {"text": "Alex", "wait": False})
        client_t.state = orig_state
        assert seen_ids[:2] == ["name", "destination"]
        assert ans_t.get("reason") == "input_prompt_changed" and ans_t.get("accepted") is False and ans_t.get("retry_safe") is True
        assert gs_t.consume_action("destination") is None and client_t._pending_input is None
        w_txt = render_tool_result_text(handle_tool(ctx_t, "wait", {"timeout": 1, "_min_wait": 0}))
        assert "Name entry has closed." in w_txt and "Destination?" in w_txt
        ans_home = handle_tool(ctx_t, "input_text", {"text": "Home", "wait": False})
        assert ans_home.get("accepted") is True and gs_t.consume_action("destination")["text"] == "Home"
    finally:
        gs_t._durability.close()

    for first_read in ("timeout", "empty"):
        mgr_i, client_i, _, _, _, _ = _inmem_bridge_client(tmp_path, f"prompt-check-{first_read}")
        gs_i = mgr_i.get(client_i.credential.binding.slot_id)
        assert gs_i is not None
        try:
            ctx_i = HandlerContext(client_i)
            assert gs_i.set_pending_request({"type": "input_request", "id": "name", "prompt": "Your name?"})
            client_i.poll(timeout=0)
            handle_tool(ctx_i, "state", {})
            orig_st_i = client_i.state

            def _interrupted(*_a, fr=first_read, cl=client_i, orig=orig_st_i, g=gs_i, **_kw):
                cl.state = orig
                g.push_event({"type": "narration", "text": "Name entry has closed."})
                g.set_pending_request({"type": "input_request", "id": "destination", "prompt": "Destination?"})
                if fr == "timeout":
                    raise TimeoutError("prompt check timed out")
                return {"pending_request": None}

            client_i.state = _interrupted
            ans_i = handle_tool(ctx_i, "input_text", {"text": "Alex", "wait": False})
            assert ans_i["reason"] == "input_identity_unavailable" and ans_i["accepted"] is False and ans_i["retry_safe"] is True
            assert gs_i.consume_action("destination") is None and client_i._pending_input is None
        finally:
            gs_i._durability.close()


def test_s12_input_guidance_warnings_and_silent_lifecycle_delivery_filter() -> None:
    # 3c. _with_input_guidance & silent lifecycle _consumed_delivery
    for reason in ("input_outcome_unknown", "input_outcome_unverified", "input_outcome_mismatch"):
        g_res = _with_input_guidance({"ok": False, "success": False, "confirmed": False, "request_id": "req-7", "reason": reason})
        assert "req-7" in g_res["warning"] and g_res["warning"] in render_tool_result_text(g_res)
    for extra in ({}, {"confirmed": False, "accepted": False, "acceptance_unknown": True}):
        p_res = _with_input_guidance({"ok": True, "success": False, "input_pending": True, "request_id": "req-7", "reason": "input_confirmation_pending", "message": "Input is not yet natively confirmed. Retry identical text with this request_id.", **extra})
        assert "req-7" in p_res["warning"] and p_res["warning"] in render_tool_result_text(p_res)
    assert "warning" not in _with_input_guidance({"success": True, "request_id": "r"})
    ref_g = _with_input_guidance({"success": False, "error": "Typed text refused.", "reason": "input_outcome_unknown"})
    assert "warning" not in ref_g and "message" not in ref_g
    u_res = _with_input_guidance({"ok": False, "success": False, "confirmed": True, "reason": "input_resolved_by_user", "request_id": "req-7", "message": "The user completed this input; the returned value is authoritative."})
    assert "user completed" in render_tool_result_text(u_res)

    assert handlers._consumed_delivery({"lifecycle": [{"type": "gameplay_confirmed", "seq": 7}]}, snapshots=False) is False
    for row in (
        {"type": "game_resumed", "reason": "load"},
        {"type": "left_to_title"},
        {"type": "process_exiting", "reason": "quit"},
        {"type": "reservation_ended", "process": "gone"},
        {"kind": "game_resumed"},
        {"type": "something_new"},
        "game_resumed",
    ):
        assert handlers._consumed_delivery({"lifecycle": [{"type": "gameplay_confirmed"}, row]}, snapshots=False) is True


def test_s12_base_act_wait_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def _base_act():
        return {
            "ok": True,
            "unread_story": True,
            "status": "unread_story",
            "pacing_guidance": "There is unread story before the current decision. Call wait() to read it and receive the controls in order.",
            "text": "Clicked 1: [close shop]",
        }

    with monkeypatch.context() as mp:
        calls_d: list[dict[str, Any]] = []
        mp.setattr(_act_binding_handlers, "handle_wait", lambda _ctx, p: calls_d.append(p) or {"text": "“Need anything?”", "pending": "--- TOPICS ---\n  1: “Show me your wares.”", "status": "choice"})
        r1 = _base_act()
        r1["wait"] = {"unread_story": True, "transaction": {"action_nonce": "n1", "action_id": "a7", "transaction_state": "settled", "success": True}}
        r1["status"] = "unread_story\nHP 5/6"
        handlers._drain_trailing_story_before_decision(NS(output_format="text"), r1, {"_result_deadline": handlers.time.monotonic() + 4})
        assert len(calls_d) == 1 and calls_d[0]["timeout"] <= 2.0 + 1e-6
        assert calls_d[0]["_ordinary_only"] is True and calls_d[0]["_ordinary_action_id"] == "a7"
        assert "unread_story" not in r1 and r1["status"] == "HP 5/6\nchoice" and "pacing_guidance" not in r1
        assert r1["wait"]["transaction"]["action_nonce"] == "n1"
        assert "Need anything?" in render_tool_result_text(r1)

    with monkeypatch.context() as mp:
        mp.setattr(_act_binding_handlers, "handle_wait", lambda _ctx, _p: {"unread_story": True, "text": "[Maren] The queue is long.", "_data": {"story": [{"type": "dialogue", "text": "[Maren] The queue is long.", "_seq": 7}]}})
        r2 = _base_act()
        handlers._drain_trailing_story_before_decision(NS(output_format="text"), r2, {"_result_deadline": handlers.time.monotonic() + 10})
        assert "[Maren] The queue is long." in render_tool_result_text(r2) and r2["unread_story"] is True

    with monkeypatch.context() as mp:
        no_calls: list[Any] = []
        mp.setattr(_act_binding_handlers, "handle_wait", lambda _ctx, p: no_calls.append(p) or {})
        handlers._drain_trailing_story_before_decision(NS(output_format="text"), {"ok": True, "pending": "1: Go"}, {})
        handlers._drain_trailing_story_before_decision(NS(output_format="text"), _base_act(), {"_result_deadline": handlers.time.monotonic() + 0.8})
        r_hb = _base_act()
        handlers._mark_act_story_continues(r_hb)
        handlers._drain_trailing_story_before_decision(NS(output_format="text"), r_hb, {"_result_deadline": handlers.time.monotonic() + 10})
        assert no_calls == [] and r_hb["story_continues"] is True


def test_s12_text_interface_note_story() -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        r_open = {"ok": True, "transaction_state": "settled", "text": "Clicked Yes", "_data": {}}
        handlers._note_story_left_open(r_open)
        assert act_story_handback_hint() in r_open["warning"]

        for btn_res in (
            {"ok": True, "transaction_state": "settled", "text": "Clicked Return", "buttons": "--- NAVIGATION ---\n  Start  |  Quit", "controls": [{"label": "Start", "disabled": False}], "_data": {"buttons": [{"label": "Start", "screen": "main_menu"}]}},
            {"ok": True, "transaction_state": "settled", "text": "Clicked Return", "_data": {}, "buttons": "--- NAVIGATION ---\n  Start  |  Quit"},
        ):
            handlers._note_story_left_open(btn_res)
            assert "warning" not in btn_res

        for unsettled in ("accepted", "applied", "acceptance_unknown"):
            u_act = {"ok": True, "transaction": {"transaction_state": unsettled}, "text": "", "_data": {}}
            handlers._note_story_left_open(u_act)
            assert "warning" not in u_act

        r_held = {"ok": True, "transaction_state": "settled", "text": "One line.", "playback_status": {"line_awaits_click": True, "auto_advance_requested": False}, "_data": {"playback_status": {"line_awaits_click": True, "auto_advance_requested": False}}}
        handlers._note_story_left_open(r_held)
        assert handlers._advance_hint() in r_held["warning"]

        yes_btn = {"resolved_as": "button", "label": "Yes", "action_names": ["FileLoad"]}
        assert handlers._button_runs_start_action(yes_btn, None, actions=handlers._STORY_ENTRY_ACTIONS)
        assert not handlers._button_runs_start_action(yes_btn, None)

        unobs = {"ok": True, "action_nonce": "n1"}
        handlers._apply_transaction_to_output(
            unobs,
            {
                "action_nonce": "n1",
                "transaction_state": "failed",
                "reason": "click_render_unconfirmed",
                "execution_applied": True,
                "click_executed": True,
                "observation_unconfirmed": True,
                "retry_safe": False,
                "resolved_as": "button",
                "error": "The click ran, but its result was not observed directly. Do not repeat it; read the story that follows.",
            },
        )
        assert action_outcome(unobs) == "unconfirmed" and unobs["retry_safe"] is False
        u_txt = render_tool_result_text(unobs)
        assert "ran" in u_txt and "Do not repeat" in u_txt and tool_ref("wait") in u_txt and "failed" not in u_txt.lower()
    finally:
        set_text_interface(prev_iface)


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


def test_s13_act_json_cannot_restore_unavailable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # 3a. act JSON cannot restore unavailable decision from nested wait; caption read non-row controls; CLI wait outage checkpoint
    for consumed in (False, True):
        gs = GameState()
        gs.push_event({"type": "context", "context": "in_game"})

        def _mk_menu(rid: str, q: str):
            gs.push_event({"type": "narration", "text": q})
            rows = [{"id": str(i), "source": "choice", "type": "choice", "index": i, "display_label": lbl, "action_strs": [f"Return({i})"]} for i, lbl in enumerate(["Yes", "No"], 1)]
            gs.set_pending_request({"type": "choice_request", "id": rid, "choices": ["Yes", "No"], "timeline_serial": 1, "interactions": rows})
            gs.push_event({"type": "game_state", "choices": ["Yes", "No"], "interactions": rows, "choice_request_id": rid, "timeline_serial": 1})

        _mk_menu("base", "Earlier line.")
        cl = ProbeClient(Fake())
        cl.state = lambda **_kw: gs.get_state()
        cl.game_state = lambda **_kw: cl.state().get("game_state")
        cl.cursor = gs.get_state()["event_counter"]
        ctx = HandlerContext(cl, output_format="json")
        handle_tool(ctx, "state", {})

        def _settle(c_ctx, res, _params, c_flag=consumed, **_kw):
            if c_flag:
                nested = handlers.handle_state(c_ctx, {"_suppress_details": True})
                nested.update(text="You said Yes.")
            else:
                _mk_menu("first", "Save your friend?")
                d = handlers._build_decision_state_data(cl.state())
                nested = format_state_text(d, verbose=True, fmt="json")
                nested["_data"] = d
            handlers._adopt_settle_render(res, nested, stale_scrape_risk=False)

        with monkeypatch.context() as mp:
            mp.setattr(_act_settle_handlers, "_settle_wait_after_action", _settle)
            cl.act_transaction = lambda *_a, **_kw: {"ok": True, "success": True, "transaction_state": "settled", "resolved_as": "choice", "label": "Next", "action_nonce": "n"}
            res_a = handle_tool(ctx, "act", {"target": "1", "result_timeout": 0.8})
        rep_a = json.loads(mcp._mcp_result_text("act", {}, res_a, "json"))
        assert not rep_a.get("pending") and not rep_a.get("controls") and rep_a["action_outcome"] == "applied"
        if consumed:
            assert rep_a["text"] == "You said Yes." and "No choice yet" not in rep_a["warning"] and "wait" in rep_a["warning"]
        else:
            assert rep_a["unread_story"]
        gs._durability.close()

    handlers._read_caption_at_story_window(None, {"_ended_by": "story_window", "action_nonce": "a", "transaction_state": "applied", "controls": [None, "label"]}, {})

    class _Downable(ProbeClient):
        down = False
        def _request(self, *a, **kw):
            if self.down:
                self._mark_down()
                self.last_http_status = None
                return 0, None
            return super()._request(*a, **kw)
        def is_up(self):
            return not self.down

    fk = Fake()
    fk.push(type="narration", text="Earlier line.")
    d_cl = _Downable(fk)
    d_cl.poll(timeout=0)
    fk.push(type="stats_update", changed={"courage": 3})
    real_h = fk.handle

    def _state_then_down(m, params, data):
        fk.hooks.pop("/state")
        q = "&".join(f"{k}={v}" for k, v in params.items())
        resp = real_h(m, "http://x/state?" + q, data)
        if "since" in params:
            d_cl.down = True
        else:
            fk.hooks["/state"] = _state_then_down
        return resp

    fk.hooks["/state"] = _state_then_down
    saved_c: list[int] = []
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: d_cl)
        mp.setattr(cli, "_save_session", lambda *_a: saved_c.append(d_cl.cursor))
        assert cli.cmd_wait(Namespace(json=False, quiet=False, diag=False, verbose=False, games_dir=None, no_stats=False, timeout=2), None) == 1
    out_w = capsys.readouterr().out
    assert "courage" in out_w.lower() and out_w.count("bridge did not answer") == 1 and saved_c == [2]


def test_s13_make_wire_pending_request() -> None:
    from host_spec_helpers import resolve_input_wire as resolve_in_wire
    def _make_in_wire():
        cl_w = BridgeClient("http://127.0.0.1:1")
        st_w: dict[str, Any] = {
            "instance_id": "game",
            "reset_generation": 1,
            "pending_request": {"type": "input_request", "id": "name", "prompt": "Name?"},
        }
        rec_w: dict[str, Any] = {
            "instance_id": "game",
            "reset_generation": 1,
            "current_instance_id": "game",
            "current_reset_generation": 1,
            "request_id": "name",
            "status": "available",
        }
        posts_w: list[dict[str, Any]] = []

        def _get_w(path, params=None, **_kw):
            if path == "/state":
                return 200, copy.deepcopy(st_w)
            if path == "/input-result":
                return 200, copy.deepcopy(rec_w)
            return 404, {}

        def _post_w(path, body, **_kw):
            assert path == "/act"
            posts_w.append(copy.deepcopy(body))
            rec_w.update(status="pending", input_nonce="native-1", submitted_text=body["text"])
            return 200, {"ok": True, "accepted": True, "confirmed": False, "success": False}

        cl_w._get, cl_w._post = _get_w, _post_w
        return cl_w, st_w, rec_w, posts_w

    for stale in ("name", "old-choice", None):
        cl_w, st_w, rec_w, posts_w = _make_in_wire()
        cl_w.last_request_id = stale
        st_w["pending_request"] = {}
        resolve_in_wire(rec_w)
        orig_g = cl_w._get
        cl_w._get = lambda p, **kw: (_ for _ in ()).throw(AssertionError("Borrowed old receipt")) if p == "/input-result" else orig_g(p, **kw)
        r_no = cl_w.input_text("Alex")
        assert r_no["reason"] == "input_not_requested" and r_no["confirmed"] is False and posts_w == []

    cl_w2, _, _, posts_w2 = _make_in_wire()
    cl_w2.last_request_id = "old-choice"
    r_f = cl_w2.input_text("Alex", wait=False)
    assert r_f["accepted"] and r_f["input_pending"] and posts_w2[0]["request_id"] == "name"

    cl_w3, st_w3, rec_w3, posts_w3 = _make_in_wire()
    cl_w3.input_text("Alex", wait=False)
    cl_w3.last_request_id = "different-observation"
    st_w3["pending_request"] = {}
    resolve_in_wire(rec_w3)
    r_pin = cl_w3.input_text("Alex")
    assert r_pin["confirmed"] and r_pin["request_id"] == "name" and len(posts_w3) == 1


def test_s13_make_wire_input_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from host_spec_helpers import resolve_input_wire as resolve_in_wire
    def _make_in_wire():
        cl_w = BridgeClient("http://127.0.0.1:1")
        st_w: dict[str, Any] = {
            "instance_id": "game",
            "reset_generation": 1,
            "pending_request": {"type": "input_request", "id": "name", "prompt": "Name?"},
        }
        rec_w: dict[str, Any] = {
            "instance_id": "game",
            "reset_generation": 1,
            "current_instance_id": "game",
            "current_reset_generation": 1,
            "request_id": "name",
            "status": "available",
        }
        posts_w: list[dict[str, Any]] = []

        def _get_w(path, params=None, **_kw):
            if path == "/state":
                return 200, copy.deepcopy(st_w)
            if path == "/input-result":
                return 200, copy.deepcopy(rec_w)
            return 404, {}

        def _post_w(path, body, **_kw):
            assert path == "/act"
            posts_w.append(copy.deepcopy(body))
            rec_w.update(status="pending", input_nonce="native-1", submitted_text=body["text"])
            return 200, {"ok": True, "accepted": True, "confirmed": False, "success": False}

        cl_w._get, cl_w._post = _get_w, _post_w
        return cl_w, st_w, rec_w, posts_w

    cl_w4, st_w4, rec_w4, posts_w4 = _make_in_wire()
    cl_w4.input_text("Alex", wait=False)
    resolve_in_wire(rec_w4)
    assert cl_w4.input_text("Alex")["confirmed"]
    st_w4["pending_request"] = {}
    r_hist = cl_w4.input_text("Alex", request_id="name")
    assert r_hist["confirmed"] and r_hist["_input_outcome_replayed"] and len(posts_w4) == 1

    cl_w5, _, rec_w5, _ = _make_in_wire()
    cl_w5.input_text("Alex", wait=False)
    resolve_in_wire(rec_w5)
    with monkeypatch.context() as mp:
        mp.setattr(navigation_handlers, "_run_after_input_text_hook", lambda *_a, **_kw: None)
        mp.setattr(navigation_handlers, "handle_wait", lambda *_a, **_kw: {"error": "state read failed", "_state_unavailable": True})
        r_fup = handle_tool(HandlerContext(cl_w5), "input_text", {"text": "Alex"})
    assert r_fup["confirmed"] and r_fup["action_outcome"] == "applied" and r_fup["wait"]["_state_unavailable"]
    assert mcp_tool_failed("input_text", r_fup) is False and mcp_tool_failed("state", r_fup["wait"]) is True


def test_s14_deferred_menu_screen_buttons_interactions() -> None:
    from host_spec_helpers import MockClient, ScriptedBridgeClient, _menu_state
    from vnflight.mcp import _mcp_result_text
    focus_refusal = "Did not act: the current screen could not be confirmed in time (waited on: focus), so this action did not run. Read state and choose again."
    info_row = {"id": "info:caption", "source": "button", "type": "info", "category": "info", "index": 3, "display_label": "An earlier answer.", "screen": "notifyimage", "disabled": False}

    def _mk_menu(rid: str, labels: list[str], info: bool = False) -> dict[str, Any]:
        st_m = _menu_state(*labels, request_id=rid)
        if info:
            st_m["game_state"]["interactions"].append(dict(info_row))
            st_m["game_state"]["screen_buttons"] = [{"label": info_row["display_label"], "screen": "notifyimage", "index": 3}]
        return st_m

    for auto_retry in (False, True):
        cl = ScriptedBridgeClient(state=_mk_menu("menu-1", ["Ask about the roads", "Ask about the coast", "Bye"]))
        cl.push_events({"type": "choice_request", "id": "menu-1", "choices": ["Ask about the roads", "Ask about the coast", "Bye"], "_seq": 1})
        ctx = handlers.HandlerContext(client=cl)
        ctx.act_auto_retry = auto_retry
        handlers.handle_tool(ctx, "wait", {"format": "text", "timeout": 1})
        acts: list[str] = []
        seq = [10]
        deferred_land: list[Any] = []
        orig_get = cl._get

        def _get_with_deferred_land(path: str, params: Any = None, timeout: float = 5.0, _og=orig_get, _dl=deferred_land):
            if _dl and path == "/transaction":
                fn = _dl.pop(0)
                if fn is None:
                    pass
                else:
                    fn()
            return _og(path, params=params, timeout=timeout)

        cl._get = _get_with_deferred_land

        def _post(path: str, data: dict[str, Any], _cl=cl, _acts=acts, _seq=seq, _dl=deferred_land):
            if path != "/command" or data.get("name") != "act":
                return None
            nonce = data.get("nonce")
            _acts.append(nonce)
            if len(_acts) in (1, 3):
                lbl = "Ask about the roads" if len(_acts) == 1 else "Ask about the coast"
                succ = "menu-2" if len(_acts) == 1 else "menu-3"
                lbls = ["Ask about the coast", "Bye"] if len(_acts) == 1 else ["Bye"]
                evs = [{"type": "narration", "text": "He answers.", "_seq": _seq[0], "action_id": len(_acts)}, {"type": "choice_request", "id": succ, "choices": lbls, "_seq": _seq[0] + 1}]
                _seq[0] += 2
                _cl.set_transaction({"action_nonce": nonce, "action_id": len(_acts), "transaction_state": "settled", "pending": False, "delivery": "sent", "resolved_as": "choice", "label": lbl, "index": 1, "events": evs, "delivery_cursor": 0, "delivery_end": 2, "settled_pending": {"type": "choice_request", "id": succ, "choices": lbls}}, nonce=str(nonce))
                _cl.push_events(*evs)
                _cl.script_state.update(_mk_menu(succ, lbls))
            else:
                ev_r = {"type": "command_result", "command": "act", "nonce": nonce, "success": False, "error": focus_refusal, "error_code": "stale_surface", "reason": "stale_surface", "execution_applied": False, "defer_reason": "focus", "action_id": len(_acts), "_seq": _seq[0]}
                _seq[0] += 1
                _cl.set_transaction({"action_nonce": nonce, "action_id": len(_acts), "transaction_state": "accepted", "pending": True, "delivery": "unknown", "dispatched": True, "events": [], "delivery_cursor": 0, "delivery_end": 0}, nonce=str(nonce))
                _cl.script_state.update(_mk_menu("menu-2", ["Ask about the coast", "Bye"], info=True))
                _dl.extend([None, lambda _c=_cl, _n=nonce, _e=ev_r: (_c.set_transaction({"action_nonce": _n, "action_id": _e["action_id"], "transaction_state": "failed", "pending": False, "delivery": "sent", "execution_pending": False, "execution_applied": False, "error": focus_refusal, "reason": "stale_surface", "ok": False, "success": False, "initial_request_id": "menu-2", "events": [_e], "delivery_cursor": 0, "delivery_end": 1}, nonce=str(_n)), _c.push_events(dict(_e)))])
            return 200, {"message": "Command 'act' submitted.", "action_nonce": nonce, "action_id": len(_acts), "transaction_state": "accepted", "pending": True, "delivery": "queued", "ok": True, "success": True, "status": "accepted"}

        cl.post_handler = _post
        handlers.handle_tool(ctx, "act", {"target": "1", "format": "text", "result_timeout": 10})
        refused = handlers.handle_tool(ctx, "act", {"target": "1", "format": "text", "result_timeout": 10})
        assert len(acts) == 2
        txt_ref = _mcp_result_text("act", {"target": "1"}, refused, "text")
        assert txt_ref.startswith(focus_refusal) and "1: Ask about the coast" in txt_ref and "✗ ERROR" not in txt_ref
        after = handlers.handle_tool(ctx, "act", {"target": "1", "format": "text", "result_timeout": 10})
        assert len(acts) == 3 and after.get("resolved_as") == "choice"


def test_s14_deferred_scriptedbridgeclient_track_action_nonce() -> None:
    from host_spec_helpers import MockClient, ScriptedBridgeClient, _menu_state
    from vnflight.action_outcome import action_outcome
    from vnflight.client import BridgeClient
    from vnflight.mcp import _mcp_result_text

    rows_b = [{"id": "bell", "index": 1, "source": "button", "type": "button", "display_label": "Ring bell", "screen": "shop"}]
    for prev_tx in (
        {"transaction_state": "accepted", "pending": True, "dispatched": True, "delivery": "unknown"},
        {"transaction_state": "applied", "pending": True, "delivery": "sent", "execution_applied": True},
        {"transaction_state": "failed", "pending": True, "delivery": "sent", "execution_applied": True, "outcome_unconfirmed": True, "error": "Setup already ran"},
    ):
        cl_p = ScriptedBridgeClient(state={"status": "running", "game_state": {"interactions": rows_b, "screen_buttons": rows_b, "choices": []}})
        cl_p._track_action_nonce("first", 1)
        cl_p.set_transaction(dict(action_nonce="first", action_id=1, events=[], **prev_tx), nonce="first")
        ctx_p = handlers.HandlerContext(client=cl_p)
        handlers.handle_tool(ctx_p, "state", {"format": "text"})
        res_p = handlers.handle_tool(ctx_p, "act", {"target": "Ring bell", "wait": False, "result_timeout": 0.2, "format": "text"})
        assert res_p["delivery"] == "not_sent" and action_outcome(res_p) == "refused" and "outcome_unconfirmed" not in res_p
        assert _mcp_result_text("act", {"format": "text"}, res_p, "text").startswith("Did not submit the requested action")

    for deliv, noted in (("not_sent", False), ("sent", True)):
        cl_d = BridgeClient("http://localhost:1")
        cl_d._bridge_up = False
        r_d = {"ok": False, "transaction_state": "rejected" if deliv == "not_sent" else "failed", "delivery": deliv, "error": "err"}
        assert handlers._stop_bridge_unreachable_act(handlers.HandlerContext(cl_d), r_d) and ("receipt is known" in r_d.get("warning", "")) is noted


def test_s14_release_unrun_act_mark_and_consumed_input_idle_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host_spec_helpers import MockClient
    from vnflight import cli
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient

    mk_ctx = NS(client=NS(_unconfirmed_act_mark=("n1", "m1", "m0"), _acted_request_id="m1"))
    handlers._release_unrun_act_mark(mk_ctx, {"action_nonce": "other", "transaction_state": "failed", "execution_applied": False})
    assert mk_ctx.client._unconfirmed_act_mark == ("n1", "m1", "m0") and mk_ctx.client._acted_request_id == "m1"
    handlers._release_unrun_act_mark(mk_ctx, {"action_nonce": "n1", "transaction_state": "accepted"})
    assert mk_ctx.client._unconfirmed_act_mark == ("n1", "m1", "m0")
    handlers._release_unrun_act_mark(mk_ctx, {"action_nonce": "n1", "transaction_state": "failed", "execution_applied": False})
    assert mk_ctx.client._unconfirmed_act_mark is None and mk_ctx.client._acted_request_id == "m0"
    mk_moved = NS(client=NS(_unconfirmed_act_mark=("n1", "m1", "m0"), _acted_request_id="m2"))
    handlers._release_unrun_act_mark(mk_moved, {"action_nonce": "n1", "transaction_state": "failed", "execution_applied": False})
    assert mk_moved.client._acted_request_id == "m2"

    seen_cli_in: list[dict[str, Any]] = []
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: MockClient())
        mp.setattr(cli, "_save_session", lambda *_a: None)
        mp.setattr(cli, "handle_tool", lambda _c, _n, prm: (seen_cli_in.append(dict(prm)), {"ok": True, "confirmed": True})[1])
        cli.cmd_input(NS(text="Alex", json=True, quiet=False), None)
    assert seen_cli_in[0]["wait"] is False

    gs_idle = GameState(storage_dir=str(tmp_path / "in_idle"))
    try:
        rd_idle = BridgeClient()
        rd_idle._get = lambda p, params=None, **_kw: (200, {"events": []}) if p == "/transcript" else ((200, dict(gs_idle.get_state(), transcript=[r for r in gs_idle.get_state()["transcript"] if r["_seq"] > int((params or {}).get("since", 0))])) if p == "/state" else ((200, {"pending": gs_idle.pending_request}) if p == "/pending" else ((200, gs_idle.get_input_result(params["request_id"], params.get("attempt_id"))) if p == "/input-result" else (200, {"status": "running", "game_state": {}, "screen": {}}))))
        def _post_idle(_p: str, b: dict[str, Any], **_kw):
            ok_i, msg_i = gs_idle.submit_action(b)
            act_i = gs_idle.consume_action("first")
            gs_idle.push_event({"type": "input_resolved", "request_id": "first", "input_nonce": act_i["input_nonce"], "success": True, "masked": True, "resolved_by": "external"})
            gs_idle.push_event({"type": "narration", "text": "Here we go."})
            return 200, {"accepted": ok_i, "message": msg_i}
        rd_idle._post = _post_idle
        gs_idle.set_pending_request({"type": "input_request", "id": "first", "prompt": "Code?", "masked": True})
        ctx_idle = handlers.HandlerContext(client=rd_idle)
        handlers.handle_tool(ctx_idle, "state", {})
        t_start = handlers.time.monotonic()
        res_idle = handlers.handle_tool(ctx_idle, "input_text", {"text": "test-only"})
        assert res_idle["confirmed"] and "Here we go." in handlers.render_tool_result_text(res_idle) and 20 <= handlers.time.monotonic() - t_start < 30
    finally:
        gs_idle._durability.close()


def test_s14_input_recovery_prompt_successors_and_lookup_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult
    from vnflight import cli, client as client_mod, mcp
    from vnflight.action_outcome import action_outcome
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient, input_continuation_metadata

    gs_in = GameState(storage_dir=str(tmp_path / "in_rec"))
    try:
        gs_in.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
        assert gs_in.submit_action({"type": "input", "request_id": "name", "text": "Alex", "instance_id": gs_in.instance_id, "reset_generation": gs_in.reset_generation, "attempt_id": "a" * 32})[0]
        dlv = gs_in.consume_action("name")
        gs_in.push_event({"type": "input_resolved", "request_id": "name", "success": True, "input_nonce": dlv["input_nonce"], "value": "Alex", "resolved_by": "external"})
        cl_in = BridgeClient()
        cl_in._get = lambda path, params=None, **_kw: (200, gs_in.get_state()) if path == "/state" else (200, gs_in.get_input_result(params["request_id"], params.get("attempt_id")))
        cl_in._post = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Recovery must never submit"))
        with monkeypatch.context() as mp:
            mp.setattr(navigation_handlers, "_run_after_input_text_hook", lambda *_a, **_k: None)
            ctx_in = handlers.HandlerContext(client=cl_in)
            r_mis = handlers.handle_input_text(ctx_in, {"text": "Alice", "request_id": "name", "wait": False})
            assert r_mis["reason"] == "input_payload_mismatch" and ctx_in.client._pending_input is None
            r_ok = handlers.handle_input_text(ctx_in, {"text": "Alex", "request_id": "name", "wait": False})
            assert r_ok["reason"] == "input_resolved" and r_ok["confirmed"] is True
            cl_in._pending_input = {"body": {"type": "input", "text": "Alex", "request_id": "name", "instance_id": gs_in.instance_id, "reset_generation": gs_in.reset_generation, "attempt_id": "a" * 32}, "submission_unknown": True, "submitted": True}
            cl_in.last_request_id = None
            assert cl_in.input_text("Alex", wait=False, expected_request_id="moved-on")["confirmed"] is True
        retained = {"body": {"type": "input", "text": "Alice", "request_id": "name", "instance_id": gs_in.instance_id, "reset_generation": gs_in.reset_generation, "attempt_id": "b" * 32}, "submission_unknown": True, "submitted": True}
        cl_in._pending_input = retained
        assert cl_in.input_text("Alice", request_id="name", wait=False)["reason"] == "input_payload_mismatch" and cl_in._pending_input is retained
    finally:
        gs_in._durability.close()

    for post_code, exp_unk in ((200, False), (503, True)):
        cl_to = BridgeClient("http://127.0.0.1:1")
        cl_to.state = lambda **_kw: {"instance_id": "owned", "reset_generation": 0, "pending_request": {"type": "input_request", "id": "name"}}
        cl_to._get = lambda *_a, **_kw: (200, {"status": "available", "request_id": "name", "instance_id": "owned", "reset_generation": 0})
        posts_to: list[Any] = []
        cl_to._post_continuation = lambda _p, b, pc=post_code, pt=posts_to, **_kw: (pt.append(dict(b)), (pc, None) if pc != 200 else (200, {"ok": True, "accepted": True, "status": "pending", "request_id": "name"}))[1]
        ctx_to = handlers.HandlerContext(cl_to)
        first_to = handlers.handle_input_text(ctx_to, {"text": "Alice", "wait": False, "timeout": 0.05})
        assert bool(first_to.get("acceptance_unknown")) is exp_unk
        cl_to._get = lambda *_a, **_kw: (0, {"reason": "request_timeout"})
        ret_to = handlers.handle_input_text(ctx_to, {"text": "Alice", "wait": False, "timeout": 0.05})
        assert len(posts_to) == 1 and bool(ret_to.get("acceptance_unknown")) is exp_unk
        if exp_unk:
            assert ret_to["accepted"] is False and ret_to["acceptance_unknown"] is True
            diff_to = handlers.handle_input_text(ctx_to, {"text": "Bob", "wait": False, "timeout": 0.05})
            assert diff_to["reason"] == "input_in_progress" and len(posts_to) == 1
        else:
            assert ret_to["accepted"] is True and action_outcome(ret_to) == "pending"

    for ans in ("Alex", "Gale"):
        gs_s = GameState(storage_dir=str(tmp_path / f"succ_{ans}"))
        try:
            posts_s: list[str] = []
            rd_s = BridgeClient()
            rd_s._get = lambda p, params=None, g=gs_s, **_kw: (200, {"events": []}) if p == "/transcript" else ((200, dict(g.get_state(), transcript=[r for r in g.get_state()["transcript"] if r["_seq"] > int((params or {}).get("since", 0))])) if p == "/state" else ((200, {"pending": g.pending_request}) if p == "/pending" else ((200, g.get_input_result(params["request_id"], params.get("attempt_id"))) if p == "/input-result" else (200, {"status": "running", "game_state": {}, "screen": {}}))))
            rd_s._post = lambda _p, b, g=gs_s, ps=posts_s, **_kw: (ps.append(b["request_id"]), (200, {"accepted": g.submit_action(b)[0]}))[1]
            gs_s.set_pending_request({"type": "input_request", "id": "first", "prompt": "First?"})
            rd_s.poll(timeout=0)
            assert rd_s.input_text("Alex", wait=False)["input_pending"]
            rd_s._pending_input = json.loads(json.dumps(input_continuation_metadata(rd_s._pending_input)))
            act_f = gs_s.consume_action("first")
            gs_s.push_event({"type": "input_resolved", "request_id": "first", "input_nonce": act_f["input_nonce"], "success": True, "value": "Alex", "resolved_by": "external"})
            gs_s.set_pending_request({"type": "input_request", "id": "second", "prompt": "Last?"})
            with monkeypatch.context() as mp:
                mp.setattr(cli, "_make_session", lambda *_a, r=rd_s: r)
                mp.setattr(cli, "_save_session", lambda *_a: None)
                if ans == "Alex":
                    cli.cmd_input(cli.build_parser().parse_args(["--json", "--debug-json", "input", "Alex", "--wait", "--timeout", "0.2"]), None)
                    assert posts_s == ["first"] and gs_s.consume_action("second") is None
                handlers.handle_tool(handlers.HandlerContext(client=rd_s), "state", {})
                cli.cmd_input(cli.build_parser().parse_args(["--json", "input", ans, "--wait", "--timeout", "0.2"]), None)
                assert posts_s == ["first", "second"] and gs_s.consume_action("second")["text"] == ans
        finally:
            gs_s._durability.close()

    mc_dl = MockClient()
    mc_dl._wait_result = MockWaitResult(events=[{"type": "narration", "text": "A line."}])
    mc_dl._wait_result.stop_reason = "deadline"
    r_dl = handlers.handle_tool(handlers.HandlerContext(client=mc_dl), "input_text", {"text": "test", "request_id": "first", "timeout": 1, "format": "json"})
    assert json.loads(mcp._mcp_result_text("input_text", {"text": "test", "request_id": "first", "timeout": 1, "format": "json"}, r_dl, "text"))["wait"]["ended_by"] == "deadline"


def test_s14_button_drawn_act_successors() -> None:
    from dataclasses import replace
    from host_spec_helpers import MockClient, MockWaitResult, _scraped_button_state

    def _btn(lbl: str, scr: str, cat: str) -> dict[str, Any]:
        return {"label": lbl, "screen": scr, "actions": ["Function"], "_category": cat}

    before_btns = {"status": "running", "screen": {"buttons": [_btn("Topic A", "nvl", "topics"), _btn("Topic B", "nvl", "topics"), _btn("Travel", "hud", "navigation")]}}
    auto_row = {"status": "running", "game_state": {"type": "game_state", "_auto_advancing": True, "interactions": [{"type": "choice", "source": "choice", "screen": "nvl", "index": 1, "display_label": "Option taken.", "label": "Option taken.", "id": "nvl:Option taken.", "disabled": False, "_auto_advancing": True}]}}

    class _SuccClient(MockClient):
        def __init__(self, bef: dict[str, Any], aft: dict[str, Any], secs: float | None):
            super().__init__()
            self._phases = [_scraped_button_state(s) for s in (bef, auto_row, aft)]
            self._state = self._phases[0]
            self._acted = False
            self._secs = secs
            self._t0: float | None = None
            self._waits = [
                MockWaitResult(events=[{"type": "narration", "text": "The reply begins.", "_seq": 10}]),
                MockWaitResult(events=[{"type": "auto_skipped", "label": "Option taken.", "_seq": 11}, {"type": "narration", "text": "The reply goes on.", "_seq": 12}]),
            ]
            self._w_cnt = 0

        def _cur(self):
            if not self._acted:
                return self._phases[0]
            done = self._w_cnt >= 2 or (self._secs is not None and self._t0 is not None and handlers.time.monotonic() - self._t0 >= self._secs)
            return self._phases[2 if done else 1]

        def act(self, target, _nonce=None):
            self._acted = True
            return super().act(target, _nonce)

        def state(self, *, timeout=3.0):
            return self._cur()

        def _get(self, path, timeout=5.0):
            return (200, self._cur()) if path == "/state" else super()._get(path, timeout)

        def game_state(self, *, timeout=2.0):
            return self._cur().get("game_state")

        def wait(self, timeout=60, **kw):
            res = self._waits.pop(0) if self._waits else MockWaitResult()
            self._w_cnt += 1
            if self._t0 is None:
                self._t0 = handlers.time.monotonic()
            n = kw.get("action_nonce")
            return replace(res, transaction=dict(self._act_transactions[n])) if (n and res.transaction is None and n in self._act_transactions) else res

    def _run_succ(bef: dict[str, Any], aft: dict[str, Any], secs: float | None = None, tgt: str = "Topic A") -> str:
        cl = _SuccClient(bef, aft, secs)
        cl._act_result = {"ok": True, "resolved_as": "button", "interaction_type": "topic", "screen": "nvl", "label": tgt}
        return handlers.render_tool_result_text(handlers.strip_internal_result_fields(handlers.handle_act(handlers.HandlerContext(cl), {"target": tgt, "wait": True, "timeout": 30})))

    after_topics = {"status": "running", "screen": {"buttons": [_btn("Topic C", "nvl", "topics"), _btn("Topic D", "nvl", "topics"), _btn("Travel", "hud", "navigation")]}}
    shop_btns = {"status": "running", "screen": {"buttons": [_btn("Buy rope", "shopscreen", "shop"), _btn("Buy bread", "shopscreen", "shop"), _btn("Travel", "hud", "navigation")]}}
    for txt_s in (_run_succ(before_btns, after_topics, 0.15), _run_succ(before_btns, after_topics), _run_succ(before_btns, before_btns)):
        assert "No choice yet" not in txt_s and "The reply goes on." in txt_s
    assert "Buy rope" in _run_succ(before_btns, shop_btns) and "Buy rope" in _run_succ(shop_btns, shop_btns, tgt="Buy rope")
    assert "No choice yet" in _run_succ(before_btns, {"status": "running", "screen": {"buttons": [_btn("Travel", "hud", "navigation"), _btn("Journal", "hud", "navigation")]}})

    obs_b = handlers._ActSettleObserver(handlers.HandlerContext(MockClient()), pre_surface_sig=None, story_entry=False, rescrape_expected=False, pre_rendered={"_data": {"buttons": list(before_btns["screen"]["buttons"])}, "buttons": "x"})
    assert obs_b.evidence({"_data": {"buttons": list(before_btns["screen"]["buttons"])}, "buttons": "x"}).decision is False
    assert obs_b.evidence({"_data": {"buttons": list(after_topics["screen"]["buttons"])}, "buttons": "x"}).decision is True
    ctx_at = handlers.HandlerContext(MockClient())
    ctx_at._auto_taken_labels = {"option taken."}
    handlers._forget_auto_taken_at_decision(ctx_at, {"buttons": [_btn("Buy rope", "shopscreen", "shop")]})
    assert ctx_at._auto_taken_labels == set()


def test_s14_auto_retry_request_pinning_and_rescue_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host_spec_helpers import surface_menu_state as _retry_menu_state
    from host_spec_helpers import MockClient, MockWaitResult

    with monkeypatch.context() as mp:
        mp.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
        for same_req in (False, True):
            cl_rt = MockClient()
            cl_rt._state = _retry_menu_state("req-1", ["Yes", "No"])
            _ = cl_rt.presented_decision
            sub_rt: list[tuple[str, str]] = []

            def _act_rt(t: Any, _nonce: Any = None, sr=same_req, cl=cl_rt, sb=sub_rt):
                sb.append((str(t), cl._state["pending_request"]["id"]))
                if len(sb) == 1:
                    if not sr:
                        cl._state = _retry_menu_state("req-2", ["Yes", "No"])
                    return {"ok": False, "success": False, "transaction_state": "failed", "reason": "stale_surface", "execution_applied": False, "action_nonce": "A", "pending": False, "error": "frame unavailable"}
                return {"ok": True, "success": True, "resolved_as": "choice"}

            cl_rt.act = _act_rt
            r_rt = handlers.handle_tool(handlers.HandlerContext(client=cl_rt), "act", {"target": "Yes", "wait": False})
            assert len(sub_rt) == (2 if same_req else 1) and (r_rt.get("retry") == "skipped") is (not same_req)

    menu_a = {"type": "choice_request", "id": "menu-A", "choices": ["Fight", "Flee"], "_seq": 10}
    menu_b = {"type": "choice_request", "id": "menu-B", "choices": ["Chase", "Let go"], "_seq": 13}
    for after_a, live_m, must_have, must_omit in (
        ([{"type": "choice_resolved", "request_id": "menu-A", "resolved_by": "other", "_seq": 11}, {"type": "narration", "text": "Too slow", "_seq": 12}, dict(menu_b)], menu_b, "bandit", "Too slow"),
        ([dict(menu_b, _seq=11), {"type": "narration", "text": "Newer menu line", "_seq": 12}], None, "bandit", "Newer menu line"),
        ([{"type": "narration", "text": "Answer follows menu", "_seq": 11}, dict(menu_a, _seq=12)], menu_a, "Answer follows menu", None),
    ):
        cl_rs = MockClient()
        waits_rs = [MockWaitResult(events=[{"type": "narration", "text": "A bandit appears.", "_seq": 9}, dict(menu_a)], pending=dict(menu_a)), MockWaitResult(events=[])]
        cl_rs.wait = lambda timeout=60, w=waits_rs, **_kw: w.pop(0)
        cl_rs._transcript = [{"type": "narration", "text": "A bandit appears.", "_seq": 9}, dict(menu_a)] + after_a
        if live_m is not None:
            cl_rs._pending = dict(live_m)
            cl_rs._state = {"status": "waiting_for_input", "pending_request": dict(live_m)}
        out_rs = str(handlers.handle_wait(handlers.HandlerContext(client=cl_rs), {"timeout": 0.1}).get("text"))
        assert must_have in out_rs and (must_omit is None or must_omit not in out_rs)


def test_s14_lost_cleanup_receipt_failed_shim_outcome_and_guidance_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult, _script_button_states
    from vnflight import format as fmt_mod
    from vnflight.action_outcome import action_verdict

    cl_lc = MockClient()
    cl_lc._act_result = {"ok": True, "resolved_as": "button", "interaction_type": "nav"}
    seen_lc: list[str] = []
    _script_button_states(cl_lc, {"status": "ended", "screen": {"buttons": [{"label": "Standard"}]}}, {"status": "ended", "screen": {"buttons": [{"label": "Standard"}]}}, {"status": "running", "screen": {"buttons": [{"label": "Wait"}]}})
    cl_lc.discard_rendered_action_transaction = lambda an, **_kw: (seen_lc.append(an), MockWaitResult(transaction={"action_nonce": an, "transaction_state": "acceptance_unknown", "reason": "result_unavailable"}))[1]
    cl_lc.action_transaction = lambda an, **_kw: None if (seen_lc or an not in cl_lc._act_transactions) else dict(cl_lc._act_transactions[an], transaction_state="applied", pending=True)
    res_lc = handlers.handle_act(handlers.HandlerContext(client=cl_lc), {"target": "Standard", "wait": True})
    assert seen_lc and res_lc["transaction_state"] == "settled" and action_verdict(res_lc).kind == "applied"

    for rsn in (None, "no_matching_interaction"):
        cl_fs = MockClient()
        cl_fs._state = {"status": "waiting_for_input", "pending_request": {"type": "choice_request", "id": "menu-1", "choices": ["Go north", "Go south"]}}
        cl_fs.last_request_id = "menu-1"
        orig_st = cl_fs.state
        cl_fs.state = lambda *a, _c=cl_fs, _os=orig_st, **kw: (_c.__setattr__("_state", {"status": "waiting_for_input", "pending_request": {"type": "choice_request", "id": "menu-2", "choices": ["Rest"]}}) if any(n == "act_transaction" for n, _ in _c.calls) else None, _os(*a, **kw))[1]
        orig_at = cl_fs.act_transaction

        def _fail_at(tgt, _c=cl_fs, _oa=orig_at, _r=rsn, **kw):
            ack = _oa(tgt, **kw)
            rec = _c._act_transactions[ack["action_nonce"]]
            rec.update(transaction_state="failed", ok=False, success=False, delivery="sent", error="No interaction matching 'Go north'. Available: Rest")
            rec.pop("resolved_as", None)
            if _r:
                rec["reason"] = _r
            return ack

        cl_fs.act_transaction = _fail_at
        r_fs = handlers.handle_act(handlers.HandlerContext(client=cl_fs), {"target": "Go north", "wait": True, "result_timeout": 3})
        assert r_fs["transaction_state"] == "failed" and r_fs.get("_scene_advanced") is True

    assert handlers._act_failure_reason_is({"reason": "stale_interaction", "error": "No interaction matching x"}, "no_matching_interaction") is False
    assert handlers._act_failure_reason_is({"error": "No interaction matching 'x'. Available: none"}, "no_matching_interaction") is True
    assert handlers._act_failure_reason_is({"reason": "no_matching_interaction", "_no_pending_at_act": True}, "no_matching_interaction") is False
    fail_adv = {"ok": False, "success": False, "transaction_state": "accepted", "error": "No active choice request for choice resolution"}
    with monkeypatch.context() as mp:
        mp.setattr(_act_settle_handlers, "handle_wait", lambda *_a, **_k: pytest.fail("Drained unrelated story"))
        assert handlers._recover_failed_act_after_advance(handlers.HandlerContext(client=None), fail_adv, {}, ("sig",), {"target": "1"}) is fail_adv

    for hk, ign in (
        ({"success": False, "reason": "unknown_command", "error": "Unknown command"}, True),
        ({"success": False, "error": "Unknown command"}, True),
        ({"success": False, "error": "unknown command failure"}, False),
    ):
        cl_hk = MockClient()
        cl_hk._state = {"custom_commands": ["after_input_text"]}
        cl_hk._command_results["after_input_text"] = hk
        assert ("_after_input_text_error" not in handlers.handle_input_text(handlers.HandlerContext(client=cl_hk), {"text": "Alex"})) is ign

    prev_if = fmt_mod._TEXT_INTERFACE[0]
    fmt_mod.set_text_interface("mcp")
    try:
        for pend in (None, {"id": "r2", "type": "choice_request", "choices": ["Fight", "Flee"]}):
            cl_un = MockClient()
            cl_un._wait_result = MockWaitResult(events=[{"type": "narration", "text": "A shadow moves."}], pending=pend, transaction={"action_nonce": "n1", "transaction_state": "applied", "pending": True})
            r_un = handlers.handle_tool(handlers.HandlerContext(client=cl_un), "wait", {"action_nonce": "n1", "timeout": 0})
            assert r_un["warning"].startswith("The action ran") and 'wait(action_nonce="n1")' in r_un["warning"] and ("choices are shown" in r_un["warning"]) is bool(pend)
        for act_list in (["a"], ["old", "a"]):
            w_obj = {"transaction": {"action_nonce": "a", "transaction_state": "accepted"}, "action_nonce": "a", "warning": handlers._unconfirmed_submission_warning("a")}
            handlers._plain_settling_continuation(NS(client=NS(_active_action_nonces=act_list)), {}, w_obj)
            assert 'wait(action_nonce="a")' in w_obj["warning"]
        raw_tp = {"screen": {"main_menu": True, "_seq": 5}, "transcript": [{"type": "screen_text", "_seq": 2, "texts": ["TITLE"]}, {"type": "notification", "_seq": 3, "text": "Autosaved"}]}
        ctx_tp = NS(client=NS(cursor=0, _prefetched_events=[]))
        assert handlers._decision_prefix_delivered(ctx_tp, raw_tp)
        assert not handlers._decision_prefix_delivered(ctx_tp, dict(raw_tp, transcript=raw_tp["transcript"] + [{"type": "narration", "_seq": 4, "text": "End."}]))
        assert not handlers._decision_prefix_delivered(ctx_tp, dict(raw_tp, screen={"_seq": 5}))
    finally:
        fmt_mod.set_text_interface(prev_if)


def test_s14_shared_rendered_action_surface_signature() -> None:
    import inspect
    from vnflight.settle import rendered_action_surface_signature
    def _hub(text: str = "Menu", buttons: tuple[str, ...] = ("Map", "Inn"), footer: str = "", **data: Any) -> dict[str, Any]:
        return {"text": text, "_footer": footer, "buttons": "  ".join(buttons), "_data": dict({"buttons": [{"label": lbl, "screen": "hub"} for lbl in buttons]}, **data)}

    pre_h = rendered_action_surface_signature(_hub())
    for after_h, chg in (
        (_hub(), False), (_hub(text="Menu (12:01)"), False), (_hub(footer="Gold: 4"), False),
        (dict(_hub(), brief="Day 2"), False), ({}, False), (_hub(buttons=("Map", "Market")), True),
        (_hub(buttons=("Map",)), True), (_hub(_modal_overlay_screens=["map_panel"]), True),
        (_hub(pending={"id": "r2", "type": "choice", "choices": [{"label": "Go"}]}), True),
    ):
        assert handlers._action_surface_changed(after_h, pre_h) is chg
        assert handlers._rendered_surface_left_pre_act_screen(after_h, pre_h) is (chg and handlers._has_actionable_rendered_state(after_h))
        assert handlers._screen_action_landed({"transaction_state": "accepted"}, pre_h, after_h) is chg

    for fn_s in (handlers._screen_action_landed, handlers._rendered_surface_left_pre_act_screen):
        src_s = inspect.getsource(fn_s)
        assert "_action_surface_changed(" in src_s and "_state_signature(" not in src_s and "_visible_output_signature(" not in src_s
    from module_groups import HANDLER_FILENAMES, import_modules
    for _hm in import_modules(HANDLER_FILENAMES):
        assert "_screen_action_locally_retired" not in inspect.getsource(_hm)


def test_s14_shared_hub_simplenamespace_settle_after(monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    from host_spec_helpers import _scripted_client
    from vnflight.action_outcome import action_verdict
    from vnflight.bridge import GameState
    from vnflight.settle import rendered_action_surface_signature
    def _hub(text: str = "Menu", buttons: tuple[str, ...] = ("Map", "Inn"), footer: str = "", **data: Any) -> dict[str, Any]:
        return {"text": text, "_footer": footer, "buttons": "  ".join(buttons), "_data": dict({"buttons": [{"label": lbl, "screen": "hub"} for lbl in buttons]}, **data)}

    bef_lc = _hub(buttons=("Map",))
    for st_lc, aft_lc, exp_k in (
        ("accepted", _hub(buttons=("Map",)), "unconfirmed"),
        ("accepted", _hub(text="Menu (12:01)", buttons=("Map",)), "unconfirmed"),
        ("accepted", {}, "unconfirmed"),
        ("accepted", _hub(buttons=("Town",)), "applied"),
        ("accepted", _hub(buttons=("Map",), _modal_overlay_screens=["map_panel"]), "applied"),
        ("applied", _hub(buttons=("Map",)), "applied"),
        ("settled", _hub(buttons=("Map",)), "applied"),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(_act_settle_handlers, "_wait_for_rendered_state_change", lambda *_a, _af=aft_lc, **_kw: dict(_af))
            cl_d = types.SimpleNamespace(discard_rendered_action_transaction=lambda n, **_kw: types.SimpleNamespace(events=[], transaction={"action_nonce": n, "transaction_state": "acceptance_unknown", "pending": False, "reason": "result_unavailable", "retry_safe": False, "error": "Unavailable"}))
            res_d = {"ok": True, "success": True, "action_nonce": "n1", "action_id": 7, "transaction_state": st_lc, "transaction": {"action_nonce": "n1", "action_id": 7, "transaction_state": st_lc, "pending": True, "delivery": "queued"}, "resolved_as": "button"}
            handlers._settle_state_after_screen_action(types.SimpleNamespace(client=cl_d, output_format="text"), res_d, {"timeout": 1}, pre_state_sig=handlers._state_signature(bef_lc), pre_was_button_only=True, pre_surface_sig=rendered_action_surface_signature(bef_lc))
            assert action_verdict(res_d).kind == exp_k and ("_screen_action_retirement_warning" in res_d) is (exp_k == "applied")

    rows_e = [{"id": "tavern", "source": "button", "type": "shop", "display_label": "Tavern", "label": "Tavern", "screen": "hub", "enabled": True}]
    for mode_e in ("live", "comp_both", "stream_both", "after_stream", "after_comp"):
        gs_e = GameState()
        try:
            gs_e.push_event({"type": "game_started"})
            gs_e.push_event({"type": "context", "context": "in_game"})
            gs_e.push_event({"type": "game_state", "interactions": rows_e, "screen_buttons": rows_e})
            cl_e = _scripted_client([gs_e])
            ctx_e = handlers.HandlerContext(cl_e)
            if mode_e == "live":
                pre_e = rendered_action_surface_signature(handlers.handle_state(ctx_e, {"brief": False, "_suppress_details": True}))
                w_e = handlers.handle_wait(ctx_e, {"timeout": 0})
                assert pre_e[-1] is False and rendered_action_surface_signature(w_e) == pre_e
                assert handlers._ActSettleObserver(ctx_e, pre_surface_sig=None, story_entry=False, rescrape_expected=False).evidence(w_e).terminal is False
            elif mode_e == "comp_both":
                rw = cl_e.wait
                cl_e.wait = lambda **kw: (lambda r: (gs_e.push_event({"type": "process_exiting", "reason": "quit"}), r)[1])(rw(**kw))
                w_e = handlers.handle_wait(ctx_e, {"timeout": 0})
                pre_e = rendered_action_surface_signature(handlers.handle_state(ctx_e, {"brief": False, "_suppress_details": True}))
                assert (w_e.get("_data") or {}).get("_closure_pending") and pre_e[-1] is True and rendered_action_surface_signature(w_e) == pre_e
                obs_e = handlers._ActSettleObserver(ctx_e, pre_surface_sig=None, story_entry=True, rescrape_expected=False)
                obs_e.note_transaction({"transaction_state": "settled", "action_nonce": "n"})
                assert obs_e.evidence(w_e).terminal is True and obs_e.judge(w_e) == "done"
            elif mode_e == "stream_both":
                gs_e.push_event({"type": "process_exiting", "reason": "quit"})
                pre_e = rendered_action_surface_signature(handlers.handle_state(ctx_e, {"brief": False, "_suppress_details": True}))
                assert pre_e[-1] is True and rendered_action_surface_signature(handlers.handle_wait(ctx_e, {"timeout": 0})) == pre_e
            else:
                pre_e = rendered_action_surface_signature(handlers.handle_state(ctx_e, {"brief": False, "_suppress_details": True}))
                if mode_e == "after_stream":
                    gs_e.push_event({"type": "process_exiting", "reason": "quit"})
                else:
                    rw2 = cl_e.wait
                    cl_e.wait = lambda **kw: (lambda r: (gs_e.push_event({"type": "process_exiting", "reason": "quit"}), r)[1])(rw2(**kw))
                w_e = handlers.handle_wait(ctx_e, {"timeout": 0})
                assert rendered_action_surface_signature(w_e)[-1] is True and rendered_action_surface_signature(w_e) != pre_e
        finally:
            gs_e._durability.close()


def test_s14_held_line_wait_advance_and_idle_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from inmem_bridge_helpers import _InMemScriptedGame
    from vnflight.lifecycle import line_held_for_click

    HELD = _InMemScriptedGame.HELD
    AUTO = _InMemScriptedGame.AUTO
    FLOWING_OFF = dict(HELD, line_awaits_click=False)

    def _call(ctx: Any, nm: str, prm: dict[str, Any] | None = None) -> tuple[dict[str, Any], str, float]:
        t0 = simulated_host_time.monotonic()
        res = handlers.handle_tool(ctx, nm, dict(prm or {}))
        return res, handlers.render_tool_result_text(res), simulated_host_time.monotonic() - t0

    g1 = _InMemScriptedGame(tmp_path, "hw1", monkeypatch, simulated_host_time)
    try:
        g1.ev("narration", text="A fork.")
        g1.menu("m1", ["Left", "Right"], status=HELD)
        _call(g1.ctx, "wait", {"timeout": 2})
        g1.script["act"] = lambda gm, cmd: (gm.ack_choice(cmd, "Left"), gm.ev("narration", text="You go left."), gm.frame(new=True, status=HELD))
        assert "You go left." in _call(g1.ctx, "act", {"target": "1"})[1]
        for _ in range(2):
            r_w, t_w, dt_w = _call(g1.ctx, "wait", {})
            assert dt_w < 5 and "advance()" in t_w and r_w.get("_ended_by") == "held_line"
        g1.script["advance"] = lambda gm, cmd: (gm.ev("command_result", command="advance", nonce=cmd["nonce"], success=True), gm.schedule(0.4, lambda: (gm.ev("narration", text="Second line."), gm.frame(new=True, status=HELD))))
        r_adv, t_adv, dt_adv = _call(g1.ctx, "advance", {})
        assert r_adv["success"] and t_adv.count("Second line.") == 1 and dt_adv < 5 and "advance()" not in t_adv
        r_w2, t_w2, _ = _call(g1.ctx, "wait", {})
        assert "Second line." not in t_w2 and "advance()" in t_w2 and r_w2["_ended_by"] == "held_line"
    finally:
        g1.close()

    frm_h = {"status": "running", "game_state": {"playback_status": HELD}}
    assert line_held_for_click(frm_h) and not line_held_for_click(dict(frm_h, has_pending_command=True)) and not line_held_for_click(dict(frm_h, has_pending_action=True))
    assert not line_held_for_click(dict(frm_h, pending_request={"id": "m"})) and not line_held_for_click(dict(frm_h, game_state={"playback_status": FLOWING_OFF})) and not line_held_for_click(dict(frm_h, game_state={"playback_status": AUTO}))

    with monkeypatch.context() as mp:
        from vnflight import settle as settle_mod
        mp.setattr(_act_binding_handlers, "WAIT_IDLE_SECONDS", 2.0)
        mp.setattr(_act_settle_handlers, "WAIT_IDLE_SECONDS", 2.0)
        mp.setattr(settle_mod, "WAIT_IDLE_SECONDS", 2.0)
        gi = _InMemScriptedGame(tmp_path, "idle", monkeypatch, simulated_host_time)
        try:
            gi.ev("narration", text="A line that plays on.")
            gi.frame(new=True, status=FLOWING_OFF)
            _call(gi.ctx, "wait", {"timeout": 2})
            r_id, t_id, _ = _call(gi.ctx, "wait", {})
            assert r_id.get("_ended_by") == "idle" and "No new dialogue or decision yet" in t_id
        finally:
            gi.close()


def test_s14_compact_category_decisions_disabled_options_and_duplicate_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from inmem_bridge_helpers import _InMemScriptedGame
    from scripted_game import _travel_rows

    FLOWING_OFF = dict(_InMemScriptedGame.HELD, line_awaits_click=False)

    def _call(ctx: Any, nm: str, prm: dict[str, Any] | None = None) -> tuple[dict[str, Any], str, float]:
        t0 = simulated_host_time.monotonic()
        res = handlers.handle_tool(ctx, nm, dict(prm or {}))
        return res, handlers.render_tool_result_text(res), simulated_host_time.monotonic() - t0

    for compact in (True, False):
        gc = _InMemScriptedGame(tmp_path, f"cc-{compact}", monkeypatch, simulated_host_time)
        try:
            gc.ev("narration", text="A fork.")
            gc.menu("m1", ["Left", "Right"])
            _call(gc.ctx, "wait", {"timeout": 2})
            r_tr, b_tr = _travel_rows("travel")
            gc.script["act"] = lambda gm, cmd, r=r_tr, b=b_tr, cp=compact: (gm.ack_choice(cmd, "Left"), gm.ev("narration", text="Crossroads."), gm.frame(r, b, new=True, button_categories={"travel": {"header": "TRAVEL", "compact": cp}}, awaited_screens=["travel"]))
            _call(gc.ctx, "act", {"target": "1"})
            r_cw, t_cw, _ = _call(gc.ctx, "wait", {"timeout": 3})
            assert "No new dialogue or decision yet" not in t_cw and r_cw.get("_ended_by") == "decision"
        finally:
            gc.close()

    gd = _InMemScriptedGame(tmp_path, "dis-all", monkeypatch, simulated_host_time)
    try:
        r_d, b_d = _travel_rows("travel")
        for grp in (r_d, b_d):
            grp[0].update(category="navigation", screen="quick_menu", actions=["ShowMenu"])
            grp[1].update(is_disabled=True)
        gd.ev("screen_content", screens=["travel", "quick_menu"], buttons=b_d, interactions=r_d)
        gd.frame(r_d, b_d, new=True, status=FLOWING_OFF)
        assert "No new dialogue or decision yet" in _call(gd.ctx, "wait", {"timeout": 1})[1]
        gd.menu("m_dis", ["Locked."], disabled=("Locked.",))
        _call(gd.ctx, "wait", {"timeout": 2})
        r_ad, t_ad, dt_ad = _call(gd.ctx, "act", {"target": "1"})
        assert dt_ad < 3 and "Every listed option is disabled" in t_ad and r_ad.get("reason") == "all_options_disabled" and not gd.log
    finally:
        gd.close()

    gdup = _InMemScriptedGame(tmp_path, "dup", monkeypatch, simulated_host_time)
    try:
        rows_dp = [{"id": f"shop:close#{i}", "index": i, "source": "button", "type": "other", "screen": "shop", "display_label": "close shop", "action_names": ["Hide"], "action_strs": [f"Hide screen=shop{i}"]} for i in (1, 2)]
        btns_dp = [{"id": r["id"], "screen": "shop", "label": r["display_label"], "actions": r["action_names"], "action_strs": r["action_strs"], "index": r["index"]} for r in rows_dp]
        gdup.ev("game_state", interactions=rows_dp, screen_buttons=btns_dp)
        _call(gdup.ctx, "wait", {"timeout": 1})
        rds = [0]
        orig_hs = handlers.handle_state
        with monkeypatch.context() as mp:
            mp.setattr(_act_handlers, "handle_state", lambda c, p: (rds.__setitem__(0, rds[0] + 1), orig_hs(c, p))[1])
            _, t_dp, _ = _call(gdup.ctx, "act", {"target": "close shop", "wait": False})
        assert "matches more than one thing" in t_dp and rds[0] <= 3
    finally:
        gdup.close()
    assert not handlers._rendered_game_controls({"_data": {"buttons": [{"id": "q:Map", "screen": "hud", "label": "Map", "actions": ["Show"], "index": 9, "category": "navigation"}]}, "buttons": "Map"})
    assert handlers._target_was_visible_before_act("close shop", {"_data": {"buttons": [{"id": "a", "label": "close shop"}, {"id": "b", "label": "close shop"}]}})


def test_s14_cli_wait_stops_on_held_lines_rewind_and_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    import argparse
    import contextlib
    import io
    from inmem_bridge_helpers import _InMemScriptedGame
    from vnflight import cli, format as vf

    HELD = _InMemScriptedGame.HELD
    gh = _InMemScriptedGame(tmp_path, "cli-stops", monkeypatch, simulated_host_time)
    try:
        gh.frame(new=True, status=HELD)
        with monkeypatch.context() as mp:
            patch_text_interface(mp, ["cli"])
            mp.setattr(cli, "_cli_context", lambda _s, _a: gh.ctx)
            mp.setattr(cli, "_save_session", lambda *_a, **_kw: None)
            mp.setattr(cli, "_make_session", lambda *_a: gh.client)
            out1 = io.StringIO()
            t0 = simulated_host_time.monotonic()
            with contextlib.redirect_stdout(out1):
                assert cli._perform_wait(gh.client, argparse.Namespace(json=False, quiet=False, verbose=False, format=None, all=False), None, 8.0) == 0
            assert simulated_host_time.monotonic() - t0 < 5 and out1.getvalue().count("Auto-advance is off") == 1
            gh.frame(new=True, status=dict(HELD, pause_reason="held_for_advance"))
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                assert cli._perform_wait(gh.client, argparse.Namespace(json=False, quiet=False, verbose=False, format=None, all=False), None, 2.5) == 0
            assert out2.getvalue().count("rewind landed here") == 1
            gh.script["rewind"] = lambda gm, cmd: (gm.ev("command_result", command="rewind", nonce=cmd["nonce"], success=True), gm.ev("game_resumed", reason="rollback", rewind_nonce=cmd["nonce"]), gm.ev("narration", text="A fork."), gm.frame(new=True, status=dict(HELD, pause_reason="held_for_advance", rewind_nonce=cmd["nonce"])))
            out3 = io.StringIO()
            with contextlib.redirect_stdout(out3):
                assert cli.cmd_rewind(argparse.Namespace(json=False, quiet=False, verbose=False, format=None, all=False, wait=True, timeout=None), None) == 0
            assert out3.getvalue().count("rewind landed here") == 1
    finally:
        gh.close()

    with monkeypatch.context() as mp:
        rnds: list[int] = []
        patch_text_interface(mp, ["cli"])
        mp.setattr(cli, "handle_tool", lambda *_a: (rnds.append(1), {"warning": "Hold loop.", "_ended_by": "idle"})[1])
        mp.setattr(cli, "_cli_context", lambda *_a: None)
        mp.setattr(cli, "_save_session", lambda *_a, **_kw: None)
        mp.setattr(cli, "_slot_access_denied", lambda _s: None)
        mp.setattr(cli, "_bridge_is_up", lambda _s: True)
        out_r = io.StringIO()
        with contextlib.redirect_stdout(out_r):
            cli._perform_wait(object(), argparse.Namespace(json=False, quiet=False, verbose=False, format=None, all=False), None, 1.0)
        assert len(rnds) > 2 and out_r.getvalue().count("Hold loop.") <= 2

        menu_txt = "--- CHOICE REQUIRED ---\n  1: Read\n  2: Burn"
        mp.setattr(cli, "_make_session", lambda *_a: object())
        mp.setattr(cli, "_cli_command_retry_guidance", lambda _a, _s, r, *_rest: r)
        mp.setattr(cli, "handle_tool", lambda _c, nm, _p: {"success": True, "command": "load", "text": "[Game loaded]", "pending": menu_txt} if nm == "load" else {"pending": menu_txt, "_ended_by": "decision"})
        out_ld = io.StringIO()
        with contextlib.redirect_stdout(out_ld):
            assert cli.cmd_load(argparse.Namespace(json=False, quiet=False, verbose=False, format=None, all=False, slot=None, name="letter", wait=True, timeout=None), None) == 0
        assert out_ld.getvalue().count("CHOICE REQUIRED") == 1


def test_s14_title_splash_load_history_cleared_panel_and_shown_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from inmem_bridge_helpers import _InMemScriptedGame
    from vnflight.act_settle import act_story_handback_hint

    AFM = {"auto_advance_requested": True, "mode": "afm", "native_afm_enabled": True, "pause_reason": None, "line_awaits_click": False}
    gt = _InMemScriptedGame(tmp_path, "title-splash", monkeypatch, simulated_host_time)
    try:
        gt.ev("game_started", game_name="A Game", version="1.0")
        gt.ev("screen_content", texts=[], buttons=[], choices=[], interactions=[], screens=[], main_menu=False, title_showing=False, modal_screens=[], choices_covered=False)
        gt.frame(new=True, status=AFM)
        gt.ev("context", context="in_game", available_commands=["save", "load", "quit"])
        t_btns = [{"id": f"menu:{lbl}", "screen": "menu", "label": lbl, "source": "button", "actions": [act], "action_strs": [act], "index": i + 1, "disabled": False, "is_disabled": False} for i, (lbl, act) in enumerate((("Start game", "Start"), ("Quit", "Quit")))]
        t_rows = [{"id": b["id"], "display_label": b["label"], "type": "nav", "disabled": False, "source": "button", "screen": "menu", "index": b["index"], "action_strs": b["action_strs"], "action_names": b["actions"]} for b in t_btns]
        gt.schedule(10.2, lambda: (gt.ev("screen_content", texts=[], buttons=t_btns, interactions=t_rows, screens=["menu"], main_menu=True, title_showing=True, choices_covered=False, modal_screens=[]), gt.frame(t_rows, t_btns, new=True, status=AFM, awaited_screens=["menu"]), gt.ev("context", context="main_menu", available_commands=["start", "quit"])))
        r_sp = handlers.handle_tool(gt.ctx, "wait", {})
        t_sp = handlers.render_tool_result_text(r_sp)
        assert r_sp.get("_title_boundary") and 'act(target="Start game")' in t_sp and handlers.wait_reached_stop(r_sp)
        pre_t = handlers.handle_state(gt.ctx, {"brief": False, "_suppress_details": True})
        assert handlers._button_runs_start_action({}, pre_t, button_context=True, target="Start game")
        assert not handlers._button_runs_start_action({}, pre_t, button_context=True, target="Quit")
        assert not handlers._button_runs_start_action({}, pre_t, button_context=True, target="Missing")
        assert not handlers._button_runs_start_action({}, pre_t, button_context=False, target="Start game")
        gt.ev("narration", text="Quiet morning.")
        assert gt.state.reset(source={"_shim_instance": gt.sid, "_source_id": gt.sid, "_source_seq": 99, "_source_lane": "story", "keep_history": True})
        assert any(r.get("text") == "Quiet morning." for r in gt.client.transcript(last=20))
        assert gt.state.reset(source={"_shim_instance": gt.sid, "_source_id": gt.sid, "_source_seq": 100, "_source_lane": "story"})
        assert not any(r.get("text") == "Quiet morning." for r in gt.client.transcript(last=20))
        gt.menu("m_rep", ["Left", "Right"])
        handlers.handle_tool(gt.ctx, "wait", {"timeout": 5})
        t_rep0 = simulated_host_time.monotonic()
        r_rep = handlers.handle_tool(gt.ctx, "wait", {})
        assert simulated_host_time.monotonic() - t_rep0 < 3 and r_rep.get("_ended_by") == "decision"
    finally:
        gt.close()

    gcl = _InMemScriptedGame(tmp_path, "cleared-panel", monkeypatch, simulated_host_time)
    try:
        p_btn = [{"id": "panel:Close", "screen": "panel", "label": "Close", "source": "button", "actions": ["Hide"], "action_strs": ["Hide screen=panel"], "index": 1}]
        p_row = [{"id": "panel:Close", "display_label": "Close", "type": "nav", "source": "button", "screen": "panel", "index": 1, "action_strs": ["Hide screen=panel"], "action_names": ["Hide"]}]
        gcl.ev("screen_content", texts=["OLD PANEL TEXT"], buttons=p_btn, interactions=p_row, screens=["panel"], main_menu=False, title_showing=False, modal_screens=[], choices_covered=False)
        gcl.frame(p_row, p_btn, new=True)
        gcl.schedule(1.5, lambda: (gcl.ev("game_started", game_name="A Game", version="1.0"), gcl.ev("narration", text="New run."), gcl.menu("r-new", ["Go left", "Go right"])))
        assert "OLD PANEL TEXT" not in ((gcl.client.wait(timeout=15).screen or {}).get("texts") or [])
    finally:
        gcl.close()

    cl_sh = BridgeClient("http://127.0.0.1:1")
    cl_sh.presented_decision, cl_sh._presented_action_serial = {"request_id": "m1"}, 0
    assert not cl_sh._decision_already_shown({"id": "m1", "type": "choice"}, {})
    cl_sh._caller_wait = True
    assert cl_sh._decision_already_shown({"id": "m1", "type": "choice"}, {}) and not cl_sh._decision_already_shown({"id": "m1", "type": "choice"}, {"game_state": {"timed_choice": {"held": True}}})
    cl_sh._track_action_nonce("n1")
    assert not cl_sh._decision_already_shown({"id": "m1", "type": "choice"}, {})
    for ctx_nm, scr_nm, named_m, rds_m in (("game_menu", "history", True, 1), ("in_game", "history", False, 1), ("in_game", "hud", False, 0)):
        c_seen: list[str] = []
        rep_m = {"buttons": "--- NAVIGATION --- Save", "warning": act_story_handback_hint(), "_data": {"buttons": [{"label": "Save", "screen": scr_nm}]}}
        handlers._name_menu_page_controls(NS(client=NS(_get=lambda p, c=c_seen, cn=ctx_nm, **_kw: (c.append(p), (200, {"context": {"context": cn}}))[1])), rep_m)
        assert ("game menu page" in rep_m["warning"]) is named_m and c_seen == ["/context"] * rds_m
    assert "game menu page" in handlers._nothing_numbered_refusal(1, {"_lifecycle": {"context": "game_menu"}})["error"]


def test_s14_surface_change_menu_page_rewind_budget_and_sole_option_predicates() -> None:
    from vnflight import client as client_mod
    from vnflight.settle import rendered_action_surface_signature

    assert client_mod._sole_option_auto_advancing({"game_state": {"_auto_advancing": True}}) is True
    assert client_mod._sole_option_auto_advancing({"game_state": {"_auto_advancing": False}}) is False
    assert client_mod._sole_option_auto_advancing({"game_state": {"_auto_advancing": True, "_auto_advancing_request_id": "r1"}}) is False
    assert client_mod._sole_option_auto_advancing({"game_state": None}) is False

    cl = BridgeClient("http://127.0.0.1:1")
    assert cl._live_presented_controls({"screen": {"screens": ["main_menu"]}, "game_state": None}) is False
    assert cl._live_presented_controls({"screen": {}, "game_state": {"interactions": None}}) is False

    assert handlers._has_open_menu_page([{"is_selected": True, "disabled": True, "actions": ["ShowMenu"]}]) is True
    assert handlers._has_open_menu_page([{"is_selected": True, "disabled": False, "actions": ["ShowMenu"]}]) is False
    assert handlers._has_open_menu_page([{"is_selected": False, "disabled": True, "actions": ["ShowMenu"]}]) is False
    assert handlers._has_open_menu_page([{"is_selected": True, "disabled": True, "actions": ["Start"]}]) is False
    assert handlers._has_open_menu_page([{"screen": "menu", "actions": ["Return"]}, {"screen": "menu", "actions": ["ShowMenu"]}]) is True
    assert handlers._has_open_menu_page([{"screen": "menu", "actions": ["Return"]}]) is False
    assert handlers._has_open_menu_page([{"screen": "other", "actions": ["Return"]}, {"screen": "menu", "actions": ["ShowMenu"]}]) is False
    assert handlers._has_open_menu_page([{"screen": "menu", "actions": ["Start"]}, {"screen": "menu", "actions": ["ShowMenu"]}]) is False

    assert handlers._meaningful_rendered_output({"text": "New story line."}) is True
    assert handlers._meaningful_rendered_output({"text": "(no new events)"}) is False
    assert handlers._meaningful_rendered_output({}) is False

    hub = {"text": "Hub", "buttons": "Map", "_data": {"buttons": [{"label": "Map", "screen": "hub"}]}}
    pre_sig = rendered_action_surface_signature(hub)
    assert handlers._action_surface_changed(None, pre_sig) is False
    assert handlers._action_surface_changed(hub, None) is False
    assert handlers._action_surface_changed({}, pre_sig) is False
    gm_only = {"_data": {"buttons": [{"label": "Return", "screen": "menu"}]}}
    assert handlers._action_surface_changed(gm_only, pre_sig, game_menu=False) is False
    assert handlers._action_surface_changed(gm_only, pre_sig, game_menu=True) is True
    assert handlers._rendered_surface_left_pre_act_screen(None, pre_sig) is False
    assert handlers._rendered_surface_left_pre_act_screen({"text": "Line only"}, pre_sig) is False
    assert handlers._rendered_surface_left_pre_act_screen(gm_only, pre_sig, game_menu=False) is False
    assert handlers._rendered_surface_left_pre_act_screen(gm_only, pre_sig, game_menu=True) is True

    assert handlers._kept_rewind_landing(NS(client=NS(rewind_landing=lambda _n: pytest.fail("expired"))), "n1", handlers.time.monotonic() - 1.0) is None
    got_rl = handlers._kept_rewind_landing(NS(client=NS(rewind_landing=lambda _n: {"abandoned": True}, _private_read_depth=0)), "n1", time.monotonic() + 0.5)
    assert got_rl == {"abandoned": True}


def test_as_resync_retries_within_same_clock_tick_mint_distinct_uuid4_nonces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid

    sent: list[str] = []
    monkeypatch.setattr(handlers.time, "time", lambda: 123.0)

    def _send(command: str, args: dict[str, Any], **kwargs: Any) -> tuple[bool, str]:
        sent.append(kwargs["nonce"])
        return True, "queued"

    def _wait(command: str, **kwargs: Any) -> dict[str, Any]:
        current = {"success": True, "nonce": sent[-1]}
        assert kwargs["match"](current)
        if len(sent) > 1:
            assert not kwargs["match"]({"success": True, "nonce": sent[-2]})
        return current

    ctx = handlers.HandlerContext(NS(_send_command=_send, _wait_command_result=_wait))
    for _ in range(2):
        assert handlers._run_resync_for_act_retry(ctx)["success"]
    assert len(set(sent)) == 2
    assert all(uuid.UUID(n.removeprefix("act-resync-")).version == 4 for n in sent)


def test_as_external_link_act_settles_promptly_and_replays_without_resending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport
    from vnflight.action_outcome import action_verdict

    url = "https://example.invalid/returned"
    transport = InMemoryBridgeTransport(tmp_path / "bridge_extlink").install(monkeypatch)
    try:
        for uncertain in (False, True):
            for fmt in ("text", "json"):
                cl, shim, _ = transport.provision_slot(f"owned-extlink-{uncertain}-{fmt}")
                row = {"id": "sword", "index": 1, "source": "button", "type": "nav", "display_label": "Sword", "label": "Sword", "screen": "shop", "enabled": True}
                assert shim.push_event({"type": "context", "context": "in_game"})[0] == 200
                assert shim.push_event({"type": "game_state", "interactions": [row], "screen_buttons": [row]})[0] == 200
                sent: list[dict[str, Any]] = []
                fields: dict[str, Any] = {
                    "external_link_returned": True, "urls": [url], "opened": False, "wait_after_action": False,
                    "story_entry": False, "interaction_type": "nav", "execution_applied": False, "click_executed": False,
                }
                if uncertain:
                    fields.pop("execution_applied")
                    fields.update(click_executed=True, outcome_unconfirmed=True, error="Earlier action effects may have run.")

                def _hook(m: str, p: str, s: int, _b: bytes, _sh: Any = shim, _sent: list[dict[str, Any]] = sent, _f: dict[str, Any] = fields) -> None:
                    if m == "POST" and p.endswith("/command") and s == 200:
                        cmd = _sh.poll_command()
                        if cmd and cmd.get("name") == "act":
                            _sent.append(cmd)
                            _sh.push_event({"type": "command_result", "command": "act", "nonce": cmd["nonce"], "success": True, "execution_pending": True, "resolved_as": "button", "interaction_type": "nav"})
                            _sh.push_event(dict({"type": "command_result", "command": "act", "nonce": cmd["nonce"], "success": True, "execution_pending": False, "target_hovered": True, "resolved_as": "button"}, **_f))

                transport.after_dispatch_hooks.append(_hook)
                t0 = transport.clock.monotonic()
                ctx = handlers.HandlerContext(cl)
                handlers.handle_state(ctx, {"brief": False, "format": fmt})
                res = handlers.handle_act(ctx, {"target": "Sword", "timeout": 10, "format": fmt})
                assert res["transaction_state"] == "settled" and res["urls"] == [url] and res["opened"] is False
                assert transport.clock.monotonic() - t0 < 2.0
                assert action_verdict(res).kind == ("unconfirmed" if uncertain else "applied")
                rendered_res = handlers.render_tool_result_text(res)
                assert url in rendered_res and "accepted" not in rendered_res.splitlines()
                assert ("Earlier action effects may have run" in rendered_res) is uncertain
                if uncertain:
                    assert "Earlier action effects may have run" in res.get("warning", "")
                replay = handlers.handle_act(ctx, {"target": "Sword", "action_nonce": sent[0]["nonce"], "format": fmt})
                transport.after_dispatch_hooks.pop()
                assert replay["urls"] == [url] and replay["opened"] is False and len(sent) == 1
                assert action_verdict(replay).kind == ("unconfirmed" if uncertain else "applied")
                rendered_rep = handlers.render_tool_result_text(replay)
                assert "accepted" not in rendered_rep.splitlines()
                if uncertain:
                    assert rendered_rep.count("Earlier action effects may have run") == 1
    finally:
        transport.close()


def test_as_pending_receipt_blocks_duplicate_click_and_drains_silent_predecessor(
    monkeypatch: pytest.MonkeyPatch,
    simulated_host_time: Any,
) -> None:
    import copy
    import hashlib
    from vnflight import format as vf
    from vnflight.action_surface import request_decision_id
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient
    from vnflight.decision import decision_interactions, decision_target_key

    def _button_client(tx_extra: dict[str, Any]) -> tuple[BridgeClient, list[tuple[str, Any]]]:
        rows = [{"id": "bell", "index": 1, "source": "button", "type": "button", "display_label": "Ring bell", "label": "Ring bell", "screen": "shop"}]
        raw: dict[str, Any] = {"instance_id": "g1", "reset_generation": 0, "status": "running", "transcript": [], "pending_request": None, "game_state": {"interactions": rows, "screen_buttons": rows, "choices": []}}
        sig = f"{GameState._actionable_screen_signature(raw['game_state'])}\x1f{GameState._actionable_request_signature(None)}"
        raw["decision"] = {"instance_id": "g1", "reset_generation": 0, "epoch": 0, "timeline_serial": 1, "request_id": request_decision_id(None), "target_occurrences": {decision_target_key(r): 1 for r in decision_interactions(raw)}, "surface": hashlib.sha256(sig.encode()).hexdigest()}
        tx_rec = dict({"action_nonce": "first", "action_id": 1, "events": []}, **tx_extra)
        cl = BridgeClient("http://127.0.0.1:1")
        cl._track_action_nonce("first", 1)
        posts: list[tuple[str, Any]] = []
        cl._get = lambda p, params=None, **_kw: (
            (simulated_host_time.sleep(0.1) if p == "/transaction" else None),
            (200, {"transaction": copy.deepcopy(tx_rec)} if p == "/transaction" else copy.deepcopy({"screen": {}} if p == "/screen" else ({"pending": None} if p == "/pending" else raw))),
        )[1]
        cl._post = lambda p, body, **_kw: (posts.append((p, body)), (200, {"ok": True, "success": True, "action_nonce": body.get("nonce"), "action_id": 2, "transaction_state": "accepted", "pending": True}))[1]
        return cl, posts

    patch_text_interface(monkeypatch, ["mcp"])
    for tx_state in ("accepted", "applied", "acceptance_unknown"):
        for fmt in ("text", "json"):
            cl_p, posts_p = _button_client({"transaction_state": tx_state, "pending": True})
            ctx_p = handlers.HandlerContext(client=cl_p)
            handlers.handle_tool(ctx_p, "state", {"format": fmt})
            res_p = handlers.handle_tool(ctx_p, "act", {"target": "Ring bell", "wait": False, "result_timeout": 5, "format": fmt})
            assert res_p["_act_not_submitted"] is True and not posts_p and "first" in cl_p._active_action_nonces
            if tx_state != "acceptance_unknown":
                assert res_p["reason"] == "previous_action_pending"
            else:
                assert "unconfirmed" in res_p["error"]
            guidance = res_p.get("error", "") + res_p.get("warning", "")
            assert "first" in guidance and "wait(" in guidance

    for released in ({"transaction_state": "settled", "pending": False}, {"transaction_state": "applied", "pending": True, "admission_open": True}):
        cl_r, posts_r = _button_client(released)
        ctx_r = handlers.HandlerContext(client=cl_r)
        handlers.handle_tool(ctx_r, "state", {})
        res_r = handlers.handle_tool(ctx_r, "act", {"target": "Ring bell", "wait": False, "result_timeout": 2})
        assert not res_r.get("_act_not_submitted")
        cmds_r = [b for p, b in posts_r if p == "/command"]
        assert len(cmds_r) == 1 and cmds_r[0]["nonce"] != "first"

    def _run_drain(budget: float, settle_after: int) -> tuple[Any, list[float], float]:
        reads: list[float] = []
        def _fake_wait(_ctx: Any, prm: dict[str, Any]) -> dict[str, Any]:
            reads.append(prm["_result_deadline"] - simulated_host_time.monotonic())
            if len(reads) >= settle_after:
                return {"transaction": {"transaction_state": "settled"}}
            simulated_host_time.sleep(0.05)
            return {"transaction": {"transaction_state": "applied"}}
        with monkeypatch.context() as mp:
            mp.setattr(_act_handlers, "handle_wait", _fake_wait)
            cl_d = NS(_next_auto_action_nonce=lambda: "first", _active_action_nonces=())
            call_d = NS(params={}, act_deadline=simulated_host_time.monotonic() + budget)
            t_s = simulated_host_time.monotonic()
            out_d = handlers._drain_previous_action_before_act(NS(client=cl_d, output_format="text"), call_d)
            return out_d, reads, simulated_host_time.monotonic() - t_s

    res_ok, rds_ok, _ = _run_drain(60.0, settle_after=3)
    assert res_ok is None and len(rds_ok) == 3 and all(r <= 3.05 for r in rds_ok)
    res_sh, _, dt_sh = _run_drain(5.0, settle_after=10**6)
    assert res_sh["reason"] == "previous_action_pending" and "wait(action_nonce=" in res_sh["error"] and 2.5 < dt_sh < 3.6



# ---- Plain ui.interact loop settlement, unusable row exclusions, and game-menu Confirm No return ----

def _as_act_loop(monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any, with_text: bool, modal: bool):
    from vnflight import bridge as bridge_mod, handlers, slot_transactions
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient
    from vnflight.shim_schema import shim_payload_error

    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock

    install_clock(monkeypatch, simulated_host_time, (*BRIDGE_CLOCK_MODULES, slot_transactions))
    game = GameState()
    try:
        game._shim_transport.claim("owned-shim")
        seq, serial, nonce = [0], [1], []

        def event(kind: str, **fields: Any) -> None:
            seq[0] += 1
            row = dict(
                type=kind,
                _source_id="owned-shim",
                _shim_instance="owned-shim",
                _source_lane="story",
                _source_seq=seq[0],
                timeline_serial=0,
            )
            row.update(fields)
            assert shim_payload_error(row) is None, shim_payload_error(row)
            game.push_event(row)

        rows = [
            dict(id="dial:" + label, display_label=label, screen="dial", source="button", type="choice", index=i + 1)
            for i, label in enumerate(("Turn left", "Turn right"))
        ]

        def frame(**fields: Any) -> None:
            event(
                "game_state",
                interactions=rows,
                modal_screens=["dial"] if modal else [],
                awaited_screens=["dial"],
                interaction_serial=serial[0],
                **fields,
            )

        frame()
        client = BridgeClient("http://127.0.0.1:1")
        client._refresh_dynamic_slot = lambda: None

        def get(path: str, params: dict[str, Any] | None = None, **_kw: Any):
            state = game.get_state(int((params or {}).get("since", 0)))
            if path == "/transaction":
                if "ack" in (params or {}):
                    game.acknowledge_action_events(nonce[-1], params["ack"])
                return 200, {"transaction": game.get_action_transaction(nonce[-1])}
            return 200, {
                "/state": state,
                "/screen": {"screen": state["screen"]},
                "/pending": {"pending": state["pending_request"]},
                "/game-state": {"game_state": state["game_state"]},
            }[path]

        def post(_path: str, command: dict[str, Any], **_kw: Any):
            nonce.append(command["nonce"])
            ok, error, receipt = game.submit_command_with_ack(command)
            assert ok, error
            assert game.consume_command()["nonce"] == nonce[-1]
            event(
                "command_result",
                command="act",
                nonce=nonce[-1],
                success=True,
                execution_pending=True,
                resolved_as="button",
                interaction_type="choice",
            )
            event(
                "command_result",
                command="act",
                nonce=nonce[-1],
                success=True,
                execution_pending=False,
                target_hovered=True,
                click_executed=True,
                resolved_as="button",
                interaction_type="choice",
                click_render_pending=True,
            )
            serial[0] += 1
            if with_text:
                event("screen_text", texts=["The dial clicks to %d." % serial[0]], screens=["dial"])
            frame(click_completed_nonce=nonce[-1])
            return 200, dict(receipt, ok=True, success=True)

        client._get, client._post = get, post
        ctx = handlers.HandlerContext(client)
        handlers.handle_state(ctx, {"brief": False})
        results = []
        for target in ("Turn left", "Turn right"):
            start = simulated_host_time.monotonic()
            result = handlers.handle_act(ctx, dict(target=target))
            record = game.get_action_transaction(nonce[-1])
            results.append((simulated_host_time.monotonic() - start, result, record))
        return results
    finally:
        game._durability.close()
        game._close_log()


@pytest.mark.parametrize("modal", [False, True])
@pytest.mark.parametrize("with_text", [False, True])
def test_as_answer_in_ui_interact_loop_settles_inside_act(
    monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any, with_text: bool, modal: bool
) -> None:
    results = _as_act_loop(monkeypatch, simulated_host_time, with_text, modal)
    for elapsed, result, record in results:
        assert result.get("ok") is not False and result.get("reason") != "previous_action_pending", result
        assert record["transaction_state"] == "settled", record
        assert record["settled_by"] == "interaction_successor"
        assert not result.get("transaction_pending")
        assert elapsed < 10, elapsed


@pytest.mark.parametrize(
    "row",
    [
        {"screen": "card", "type": "info", "label": "Chapter two"},
        {"screen": "card", "type": "other", "label": "Owned", "hidden": True},
        {"screen": "card", "type": "other", "label": "Owned", "promoted": True},
        {"screen": "_focus_list", "type": "choice", "label": "Back", "action_names": ["Rollback"]},
    ],
)
def test_as_unusable_rows_do_not_settle_interaction_successor(row: dict[str, Any]) -> None:
    from vnflight.action_surface import is_interaction_successor

    state = {"interaction_serial": 2, "awaited_screens": ["card"], "interactions": [row]}
    assert not is_interaction_successor(1, state)


def test_as_usable_rows_settle_interaction_successor_and_advance_excludes_unusable() -> None:
    from shim_spec_helpers import advance_called_screen_refusal
    from vnflight.action_surface import is_interaction_successor

    assert is_interaction_successor(
        1, {"interaction_serial": 2, "awaited_screens": ["card"], "interactions": [{"screen": "card", "type": "other", "label": "Next"}]}
    )
    assert is_interaction_successor(
        1, {"interaction_serial": 2, "awaited_screens": ["card"], "interactions": [{"screen": "hud", "type": "choice", "label": "Map"}]}
    )
    wait_msg = "A called screen is waiting with no control to use yet; <wait()> if it may go on by itself, or <use rewind()>."
    for row in (
        dict(screen="door", type="info", disabled=False, label="Chapter two"),
        dict(screen="door", type="other", disabled=False, hidden=True),
        dict(screen="door", type="other", disabled=False, promoted=True),
    ):
        assert advance_called_screen_refusal([row])["error"] == wait_msg


def test_as_confirm_no_in_game_menu_settles_on_returned_page() -> None:
    from vnflight import handlers
    from vnflight.handlers import HandlerContext

    def _confirm_no(context: str) -> Any:
        page = [dict(label=label, screen="menu") for label in ("History", "Save", "Main Menu", "Return")]
        pre = {
            "buttons": "Yes | No",
            "_data": {
                "_lifecycle": {"context": context},
                "buttons": [dict(label="Yes", screen="confirm"), dict(label="No", screen="confirm")] + page,
            },
        }
        after = {"buttons": "History | Save | Main Menu | Return", "_data": {"buttons": page}}
        settle = handlers._ActSettleObserver(
            HandlerContext(client=NS(_last_gameplay_seen=True)),
            pre_surface_sig=handlers.rendered_action_surface_signature(pre),
            story_entry=False,
            rescrape_expected=False,
            allow_empty_probe=True,
            pre_rendered=pre,
        )
        settle.note_transaction({"transaction_state": "settled"})
        settle.judge(after)
        return settle.preempts

    assert _confirm_no("game_menu")
    assert not _confirm_no("in_game")
# ---------------------------------------------------------------------------
# Auto-taken record deduplication on live button-act result shape
# ---------------------------------------------------------------------------


def _as_auto_taken_live_capture(case: str, *, stamp_label: bool = False) -> dict:
    import copy
    from pathlib import Path
    import re

    fixture_path = Path(__file__).parent / "fixtures" / "auto_taken_button_act.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert "story" not in fixture["taken_row"] and "_story_rows" not in fixture["taken_row"]
    result = copy.deepcopy(fixture[case])
    if stamp_label:
        taken_re = re.compile(r"\(only option, taken automatically: (.*)\)$", re.S)
        for section in result["_story_render_sections"]:
            match = taken_re.match(section["text"])
            if match and any(
                i.endswith(":auto_skipped") for i in section.get("occurrence_ids") or ()
            ):
                section["auto_taken_label"] = match.group(1)
    return result


def test_as_auto_taken_live_act_capture_drops_already_taken_pending_row_and_keeps_upcoming() -> None:
    raw_text = handlers.render_tool_result_text(_as_auto_taken_live_capture("taken_row"))
    assert "only option, taken automatically: Reply 1." in raw_text
    assert "will be taken automatically: Reply 1." in raw_text

    taken_result = _as_auto_taken_live_capture("taken_row", stamp_label=True)
    handlers._drop_auto_taken_from_act_result(handlers.HandlerContext(MockClient()), taken_result)
    settled_taken = handlers.render_tool_result_text(taken_result)
    assert "will be taken automatically" not in settled_taken
    assert "SCENE CONTINUES" not in settled_taken
    assert settled_taken.count("Reply 1.") == 1
    assert "No choice yet" in settled_taken

    upcoming_result = _as_auto_taken_live_capture("upcoming_row", stamp_label=True)
    handlers._drop_auto_taken_from_act_result(
        handlers.HandlerContext(MockClient()), upcoming_result
    )
    settled_upcoming = handlers.render_tool_result_text(upcoming_result)
    assert "(only option, will be taken automatically: Reply 3.)" in settled_upcoming
    assert "This moves on by itself" in settled_upcoming


from types import SimpleNamespace

import pytest

from host_spec_helpers import MockClient
from vnflight import handlers, settle
from vnflight.format import build_state_data, format_state_text


def _ucs_rendered_toggle(selected):
    interaction = {
        "id": "preferences:Mute All", "display_label": "Mute All",
        "screen": "preferences", "type": "nav", "source": "button",
        "action_names": ["ToggleMute"], "is_selected": selected,
    }
    data = build_state_data({
        "status": "running", "context": {"context": "game_menu"},
        "game_state": {
            "interactions": [interaction],
            "screen_buttons": [{"label": "Mute All", "screen": "preferences",
                                "actions": ["ToggleMute"], "index": 1}],
        },
        "screen": {"screens": ["preferences"], "interactions": [interaction]},
    })
    result = format_state_text(data)
    result["_data"] = data
    return result


def test_as_ucs_formatter_preserves_selection_for_settle_signature():
    before, after = _ucs_rendered_toggle(True), _ucs_rendered_toggle(False)
    assert 'Mute All (selected)' in before["buttons"]
    assert 'Mute All' in after["buttons"] and '(selected)' not in after["buttons"]
    assert settle.rendered_state_signature(before) != settle.rendered_state_signature(after)
    assert settle.screen_signature({
        "interactions": before["_data"]["_interactions"],
    }) != settle.screen_signature({
        "interactions": after["_data"]["_interactions"],
    })


@pytest.mark.parametrize("action_type, actions", [
    ("choice", []), ("other", ["ChoiceReturn"]), ("nav", ["Return"]),
])
def test_as_ucs_story_answer_highlight_is_not_a_screen_change(action_type, actions):
    def screen(selected):
        return {"interactions": [{
            "display_label": "Answer", "type": action_type,
            "action_names": actions, "is_selected": selected,
        }]}
    assert settle.screen_signature(screen(True)) == settle.screen_signature(screen(False))
    assert settle.rendered_state_signature({
        "_data": {"_interactions": screen(True)["interactions"]},
    }) == settle.rendered_state_signature({
        "_data": {"_interactions": screen(False)["interactions"]},
    })


def _ucs_install_clock(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    clock.time = lambda: clock.now
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

    install_clock(monkeypatch, clock, (*HANDLER_CLOCK_MODULES, settle))
    return clock


def test_as_ucs_screen_action_settles_on_mute_change_without_using_deadline(monkeypatch):
    before, after = _ucs_rendered_toggle(True), _ucs_rendered_toggle(False)
    clock = _ucs_install_clock(monkeypatch)
    calls = []
    monkeypatch.setattr(_act_settle_handlers, "handle_state", lambda *args: calls.append(clock.now) or after)
    result = {"ok": True}
    handlers._settle_state_after_screen_action(
        handlers.HandlerContext(client=MockClient()), result,
        {"_result_deadline": 115.0},
        pre_state_sig=settle.rendered_state_signature(before),
        pre_was_button_only=True,
    )
    assert clock.now < 102.0
    assert 2 <= len(calls) <= 5
    assert result["_data"]["_interactions"][0]["is_selected"] is False


@pytest.mark.parametrize("expire_during_fetch", [False, True])
def test_as_ucs_expiry_preserves_last_valid_preferences_snapshot(monkeypatch, expire_during_fetch):
    before = _ucs_rendered_toggle(True)
    clock = _ucs_install_clock(monkeypatch)
    calls = []

    def fetch(*args):
        calls.append(clock.now)
        if expire_during_fetch and len(calls) == 2:
            clock.now = 101.0
            return {"status": "unknown", "_data": {"status": "unknown"}}
        return before

    monkeypatch.setattr(_act_settle_handlers, "handle_state", fetch)
    result = handlers._wait_for_rendered_state_change(
        handlers.HandlerContext(client=MockClient()),
        settle.rendered_state_signature(before),
        {"_result_deadline": 101.0}, timeout=1.0,
    )
    assert result is before
    assert all(at < 101.0 for at in calls)


def _as_hub_surface(text: str = "Menu", buttons: tuple[str, ...] = ("Map",), footer: str = "") -> dict:
    return {
        "text": text,
        "_footer": footer,
        "buttons": "  ".join(buttons),
        "_data": {"buttons": [{"label": label, "screen": "hub"} for label in buttons]},
    }


@pytest.mark.parametrize(
    "rendered_after",
    [_as_hub_surface(), _as_hub_surface(text="Menu (12:01)"), _as_hub_surface(footer="Gold: 4"), {}],
    ids=["unchanged", "text_only", "footer_only", "empty"],
)
def test_lost_cleanup_without_evidence_stays_unconfirmed_including_footer_only(
    monkeypatch: pytest.MonkeyPatch, rendered_after: dict
) -> None:
    import types
    from vnflight.action_outcome import action_verdict

    before = _as_hub_surface()
    monkeypatch.setattr(_act_settle_handlers, "_wait_for_rendered_state_change", lambda *a, **k: dict(rendered_after))

    class Client:
        def discard_rendered_action_transaction(self, nonce, **kw):
            return types.SimpleNamespace(
                events=[],
                transaction={
                    "action_nonce": nonce,
                    "transaction_state": "acceptance_unknown",
                    "pending": False,
                    "reason": "result_unavailable",
                    "retry_safe": False,
                    "error": "No retained result exists for this nonce. Its outcome is unconfirmed.",
                },
            )

    ctx = types.SimpleNamespace(client=Client(), output_format="text")
    transaction = {"action_nonce": "n1", "action_id": 7, "transaction_state": "accepted", "pending": True, "delivery": "queued"}
    result = {
        "ok": True,
        "success": True,
        "action_nonce": "n1",
        "action_id": 7,
        "transaction_state": "accepted",
        "transaction": dict(transaction),
        "resolved_as": "button",
    }
    handlers._settle_state_after_screen_action(
        ctx,
        result,
        {"timeout": 1},
        pre_state_sig=handlers._state_signature(before),
        pre_was_button_only=True,
        pre_surface_sig=handlers.rendered_action_surface_signature(before),
    )
    assert action_verdict(result).kind == "unconfirmed", result
    assert result["transaction_state"] == "acceptance_unknown"
    assert "_screen_action_retirement_warning" not in result


def test_wait_reached_stop_names_every_stop_key() -> None:
    assert handlers.wait_reached_stop({"_ended_by": "held_line"})
    for key in ("pending", "buttons", "stream_closed", "error", "_title_boundary"):
        assert handlers.wait_reached_stop({key: "x"})
    assert not handlers.wait_reached_stop({"_ended_by": "idle", "warning": "No new dialogue"})


def _as_local_input_bridge(tmp_path):
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient

    reader = BridgeClient()
    game = GameState(storage_dir=str(tmp_path))
    posts: list[str] = []

    def get(path, params=None, **kw):
        if path == "/transcript":
            return 200, {"events": []}
        if path == "/state":
            snap = game.get_state()
            since = int((params or {}).get("since", 0))
            snap["transcript"] = [row for row in snap["transcript"] if row["_seq"] > since]
            return 200, snap
        if path == "/pending":
            return 200, {"pending": game.pending_request}
        if path == "/game_state":
            return 200, {"game_state": {}}
        if path == "/screen":
            return 200, {"screen": {}}
        if path == "/status":
            return 200, {"status": "running"}
        if path == "/input-result":
            return 200, game.get_input_result(params["request_id"], params.get("attempt_id"))
        pytest.fail(path)

    def post(path, body, **kw):
        assert path == "/act"
        posts.append(body["request_id"])
        ok, message = game.submit_action(body)
        return (200 if ok else 409), {"accepted": ok, "message": message}

    def offline(*_args, **_kwargs):
        pytest.fail("unexpected network call")

    reader._get, reader._post = get, post
    reader._request = reader._request_once = offline
    return reader, game, posts


def _as_resolve_first_input(game) -> None:
    action = game.consume_action("first")
    game.push_event(
        {
            "type": "input_resolved",
            "request_id": "first",
            "input_nonce": action["input_nonce"],
            "success": True,
            "masked": True,
            "resolved_by": "external",
        }
    )


@pytest.mark.parametrize("restored", [True, False])
def test_input_continuation_retry_does_not_transfer_answer_to_unseen_masked_prompt(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys, restored: bool
) -> None:
    from vnflight import cli
    from vnflight.client import input_continuation_metadata

    reader, game, posts = _as_local_input_bridge(tmp_path)
    try:
        game.set_pending_request({"type": "input_request", "id": "first", "prompt": "Code?", "masked": True})
        reader.poll(timeout=0)
        assert reader.input_text("test-only", wait=False)["input_pending"]
        if restored:
            reader._pending_input = json.loads(json.dumps(input_continuation_metadata(reader._pending_input)))
        _as_resolve_first_input(game)
        game.set_pending_request({"type": "input_request", "id": "second", "prompt": "Display name?"})
        monkeypatch.setattr(cli, "_make_session", lambda *a: reader)
        monkeypatch.setattr(cli, "_save_session", lambda *a: None)
        args = cli.build_parser().parse_args(["--json", "--debug-json", "input", "test-only", "--wait", "--timeout", "0.2"])
        cli.cmd_input(args, None)
        assert posts == ["first"]
        if restored:
            assert json.loads(capsys.readouterr().out)["previous_input_confirmed"]
        assert game.consume_action("second") is None
    finally:
        game._durability.close()
        game._close_log()


@pytest.mark.parametrize("presented", ["state", "poll"])
def test_consumed_input_row_keeps_story_idle_timer(tmp_path, monkeypatch: pytest.MonkeyPatch, presented: str) -> None:
    import time
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock
    from vnflight import client

    reader, game, posts = _as_local_input_bridge(tmp_path)
    try:
        clock = [1000.0]
        fake = SimpleNamespace(
            monotonic=lambda: clock[0],
            time=lambda: clock[0],
            strftime=time.strftime,
            sleep=lambda delay: clock.__setitem__(0, clock[0] + delay),
        )
        install_clock(monkeypatch, fake, (*HANDLER_CLOCK_MODULES, client))
        game.set_pending_request({"type": "input_request", "id": "first", "prompt": "Code?", "masked": True})
        submit = reader._post

        def post(*args, **kw):
            result = submit(*args, **kw)
            _as_resolve_first_input(game)
            game.push_event({"type": "narration", "text": "Here we go."})
            return result

        reader._post = post
        ctx = handlers.HandlerContext(client=reader)
        if presented == "state":
            handlers.handle_tool(ctx, "state", {})
        else:
            reader.poll(timeout=0)
        result = handlers.handle_tool(ctx, "input_text", {"text": "test-only"})
        assert result["confirmed"] and posts == ["first"]
        assert "Here we go." in handlers.render_tool_result_text(result)
        assert 20 <= clock[0] - 1000 < 30
    finally:
        game._durability.close()
        game._close_log()


def test_act_whose_bridge_drops_before_submission_reads_as_not_sent() -> None:
    from vnflight.client import BridgeClient
    from vnflight.mcp import _mcp_result_text

    class Dropping(MockClient):
        _bridge_up = True

        def act_transaction(self, target, **kwargs):
            real = BridgeClient("http://localhost:1")

            def gone(_path, params=None, **kw):
                self._bridge_up = real._bridge_up = False
                return 0, None

            real._get = gone
            return real.act_transaction(target, accept_timeout=5.0)

    client = Dropping()
    client._state = {"pending_request": {"type": "choice_request", "id": "r1", "choices": ["Go", "Stay"]}}
    result = handlers.handle_act(handlers.HandlerContext(client), {"target": "1", "timeout": 10})
    assert result["delivery"] == "not_sent"
    text = _mcp_result_text("act", {}, result, "text")
    assert text.startswith("Did not act")
    assert "receipt is known" not in text and "do not repeat" not in text
    assert result["action_outcome"] == "refused"


def _as_unread_act_result() -> dict:
    return {
        "ok": True,
        "unread_story": True,
        "status": "unread_story",
        "pacing_guidance": (
            "There is unread story before the current decision. Call wait() "
            "to read it and receive the controls in order."
        ),
        "text": "Clicked 1: [close shop]",
    }


def test_short_trailing_story_and_decision_arrive_in_same_act_response(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from vnflight import act_binding_handlers

    calls = []
    tail = {"text": "\u201cNeed anything?\u201d", "pending": "--- TOPICS ---\n  1: \u201cShow me your wares.\u201d", "status": "choice"}
    monkeypatch.setattr(act_binding_handlers, "handle_wait", lambda ctx, params: calls.append(params) or dict(tail))
    result = _as_unread_act_result()
    handlers._drain_trailing_story_before_decision(SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 10})
    assert len(calls) == 1 and calls[0]["timeout"] <= 3.0
    assert "unread_story" not in result and result.get("status") != "unread_story"
    assert "pacing_guidance" not in result
    shown = handlers.render_tool_result_text(result)
    assert "Need anything?" in shown and "1: \u201cShow me your wares.\u201d" in shown


def test_empty_unread_tail_keeps_honest_unread_story_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from vnflight import act_binding_handlers

    monkeypatch.setattr(act_binding_handlers, "handle_wait", lambda ctx, params: {"unread_story": True, "text": ""})
    result = _as_unread_act_result()
    handlers._drain_trailing_story_before_decision(SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 10})
    assert result["unread_story"] is True and "unread story" in result["pacing_guidance"]


def test_combined_status_drops_only_unread_line_when_tail_omits_status(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from vnflight import act_binding_handlers

    monkeypatch.setattr(act_binding_handlers, "handle_wait", lambda ctx, params: {"text": "", "pending": "--- TOPICS ---\n  1: Go"})
    result = _as_unread_act_result()
    result["status"] = "unread_story\nHP 5/6"
    handlers._drain_trailing_story_before_decision(SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 10})
    assert result["status"] == "HP 5/6"


def test_story_left_open_preserves_existing_guidance_and_excludes_hide_story_entry() -> None:
    from vnflight.format import tool_ref

    guided = {
        "ok": True,
        "transaction_state": "settled",
        "text": "Clicked Yes",
        "_data": {},
        "warning": "The action ran; more story may still follow. Call " + tool_ref("wait") + " to read it.",
    }
    before = dict(guided)
    handlers._note_story_left_open(guided)
    assert guided == before

    with_rows = {
        "ok": True,
        "transaction_state": "settled",
        "text": "Clicked Return",
        "buttons": "--- NAVIGATION ---\n  Start game  |  Quit",
        "controls": [{"label": "Start game", "disabled": False}, {"label": "Quit", "disabled": False}],
        "_data": {"buttons": [{"label": "Start game", "screen": "main_menu"}, {"label": "Quit", "screen": "main_menu"}]},
    }
    handlers._note_story_left_open(with_rows)
    assert "warning" not in with_rows and "story_continues" not in with_rows

    for state in ("accepted", "applied", "acceptance_unknown"):
        unsettled = {"ok": True, "transaction": {"transaction_state": state}, "text": "", "_data": {}}
        handlers._note_story_left_open(unsettled)
        assert "warning" not in unsettled and "story_continues" not in unsettled

    yes = {"resolved_as": "button", "label": "Yes", "action_names": ["FileLoad"]}
    close = {"resolved_as": "button", "label": "Close", "action_names": ["Hide"]}
    assert handlers._button_runs_start_action(yes, None, actions=handlers._STORY_ENTRY_ACTIONS)
    assert not handlers._button_runs_start_action(yes, None)
    assert not handlers._button_runs_start_action(close, None, actions=handlers._STORY_ENTRY_ACTIONS)


def test_action_surface_distinct_contracts_normalization_and_screen_signature_override() -> None:
    from vnflight.action_surface import (
        actionable_request_content_signature,
        actionable_request_signature,
        choice_screen_content_signature,
    )
    from vnflight.bridge import GameState

    original = {
        "id": "request-1",
        "type": "choice_request",
        "interactions": [{"id": "choice:1", "label": "Proceed", "aliases": ["go", "continue"], "action_strs": ["Return(True)"]}],
    }
    reissued = {**original, "id": "request-2", "reissue_root_request_id": "request-1"}
    successor = {**original, "id": "request-3"}
    assert actionable_request_signature(original) == actionable_request_signature(reissued)
    assert actionable_request_signature(original) != actionable_request_signature(successor)
    assert actionable_request_content_signature(original) == actionable_request_content_signature(successor)

    first = {
        "interactions": [
            {
                "id": "menu:1",
                "type": "choice",
                "label": "  Ask   about  ARIA ",
                "aliases": ["  second ", "first"],
                "screen": "menu",
                "index": 0,
                "action_strs": ["Return('aria')"],
            },
            {"id": "quick:1", "type": "button", "label": "Save"},
        ],
        "choices": [],
    }
    rebuilt = {
        "interactions": [
            {
                "id": "focus:8",
                "type": "choice",
                "label": "Ask about ARIA",
                "aliases": ["first", "second"],
                "screen": "_focus_list",
                "index": 8,
                "action_strs": ["Return('aria')"],
            }
        ],
        "choices": [],
    }
    assert choice_screen_content_signature(first) == choice_screen_content_signature(rebuilt)

    class CustomizedGameState(GameState):
        @classmethod
        def _project_actionable_items(cls, items):
            return [{"custom_items": len(items or [])}]

    projected = json.loads(
        CustomizedGameState._actionable_screen_signature({"interactions": [{"type": "choice", "label": "Continue"}]})
    )
    assert projected == {
        "interactions": [{"custom_items": 1}],
        "screen_buttons": [{"custom_items": 0}],
        "choices": [{"custom_items": 0}],
    }


def _real_shim_act_receipt(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    from vnflight.bridge import GameState

    focus_refusal = (
        "Did not act: the current screen could not be confirmed in time (waited on: focus), "
        "so this action did not run. Read state and choose again."
    )
    event: dict[str, Any] = {
        "error": focus_refusal,
        "error_code": "stale_surface",
        "reason": "stale_surface",
        "execution_applied": False,
        "defer_reason": "focus",
    }
    event.update(overrides)
    filtered = {k: v for k, v in event.items() if v is not None}
    tmp_path.mkdir(parents=True, exist_ok=True)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "g", 1234)
        state.push_event({"type": "game_started"})
        choices = [{"label": "A", "index": 1}, {"label": "B", "index": 2}]
        state.set_pending_request({"type": "choice_request", "id": "r1", "choices": choices, "full_items": choices})
        ok, _, ack = state.submit_command_with_ack(
            {"name": "act", "nonce": "n1", "reset_generation": state.reset_generation, "args": {"index": 1}}
        )
        assert ok, ack
        assert state.consume_command()["nonce"] == "n1"
        state.push_event({"type": "command_result", "command": "act", "nonce": "n1", "success": False, **filtered})
        tx = state.get_action_transaction("n1")
        return dict(tx, transaction=tx)
    finally:
        state._durability.close()
        state._close_log()


def test_shim_stale_surface_and_non_execution_receipts_via_real_gamestate(tmp_path: Path) -> None:
    from vnflight.action_outcome import action_verdict
    from vnflight.mcp import _mcp_result_text

    stale = _real_shim_act_receipt(tmp_path / "stale")
    assert stale["delivery"] == "sent" and stale["transaction_state"] == "failed"
    verdict = action_verdict(stale)
    assert verdict.kind == "refused" and verdict.exit_code == 1
    assert handlers._act_retryable_refusal(dict(stale, action_nonce="n1")) == "stale_surface"

    text = _mcp_result_text("act", {"target": "1"}, dict(stale, message="Command 'act' failed.", status="failed"), "text")
    assert text.startswith("Did not act: the current screen could not be confirmed in time")
    assert "\u2717 ERROR" not in text and "Command 'act' failed." not in text
    assert "failed" not in text.replace(stale["error"], "")

    for idx, failure_ev in enumerate(
        (
            {"error": "Native action failed", "reason": None, "error_code": None, "defer_reason": None, "execution_applied": None},
            {"execution_applied": True},
            {"execution_applied": None},
        )
    ):
        failed_receipt = _real_shim_act_receipt(tmp_path / f"fail-{idx}", **failure_ev)
        assert action_verdict(failed_receipt).kind == "failed", failure_ev
        assert handlers._act_retryable_refusal(dict(failed_receipt, action_nonce="n1")) is None, failure_ev

    non_exec = _real_shim_act_receipt(
        tmp_path / "non-exec",
        error="No interaction matching x.",
        reason="no_matching_interaction",
        error_code=None,
        defer_reason=None,
    )
    assert action_verdict(non_exec).kind == "refused"
    assert handlers._act_retryable_refusal(dict(non_exec, action_nonce="n1")) is None
    assert handlers._act_receipt_did_not_run({"transaction_state": "settled"}) is False


def _closure_parity_game(with_controls: bool = True):
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient

    rows = [{"id": "tavern", "source": "button", "type": "shop", "display_label": "Tavern", "label": "Tavern", "screen": "hub", "enabled": True}]
    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    if with_controls:
        gs.push_event({"type": "game_state", "interactions": rows, "screen_buttons": rows})
    client = BridgeClient("http://127.0.0.1:1")
    client._get = lambda path, params=None, **kw: (
        (200, gs.get_state(since=int((params or {}).get("since", 0))))
        if path == "/state"
        else (200, gs.get_screen_response())
        if path == "/screen"
        else (200, {"pending": gs.get_pending_request()})
        if path == "/pending"
        else (200, {"game_state": gs.get_game_state()})
        if path == "/game_state"
        else (200, {"status": "running"})
    )
    client._refresh_dynamic_slot = lambda: None
    return gs, client, handlers.HandlerContext(client)


@pytest.mark.parametrize("learned_by,with_controls", [("stream", True), ("stream", False), ("composition", True)])
def test_ended_only_after_act_compares_changed_including_without_controls(learned_by: str, with_controls: bool) -> None:
    from vnflight.settle import rendered_action_surface_signature

    gs, client, ctx = _closure_parity_game(with_controls)
    try:
        pre = rendered_action_surface_signature(handlers.handle_state(ctx, {"brief": False, "_suppress_details": True}))
        assert pre[-1] is False
        if learned_by == "stream":
            gs.push_event({"type": "process_exiting", "reason": "quit"})
        else:
            real_wait = client.wait

            def _wait(**kw):
                res = real_wait(**kw)
                gs.push_event({"type": "process_exiting", "reason": "quit"})
                return res

            client.wait = _wait
        post = handlers.handle_wait(ctx, {"timeout": 0})
        assert rendered_action_surface_signature(post)[-1] is True
        assert rendered_action_surface_signature(post) != pre
    finally:
        gs._durability.close()
        gs._close_log()


def test_ended_closing_wait_agrees_with_state_for_left_pre_act_screen() -> None:
    from vnflight.settle import rendered_action_surface_signature

    gs, client, ctx = _closure_parity_game(True)
    try:
        real_wait = client.wait

        def _wait(**kw):
            res = real_wait(**kw)
            gs.push_event({"type": "process_exiting", "reason": "quit"})
            return res

        client.wait = _wait
        post = handlers.handle_wait(ctx, {"timeout": 0})
        assert (post.get("_data") or {}).get("_closure_pending") and not post.get("stream_closed")
        pre = rendered_action_surface_signature(handlers.handle_state(ctx, {"brief": False, "_suppress_details": True}))
        assert pre[-1] is True and rendered_action_surface_signature(post) == pre
        assert handlers._rendered_surface_left_pre_act_screen(post, pre) is False
    finally:
        gs._durability.close()
        gs._close_log()


def test_pre_click_topics_never_adopt_as_successor_and_topic_replies_suppress_auto_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from host_spec_helpers import MockWaitResult, _scraped_button_state

    taken = "Option taken."
    auto_row = {
        "status": "running",
        "game_state": {
            "type": "game_state",
            "_auto_advancing": True,
            "interactions": [
                {
                    "type": "choice",
                    "source": "choice",
                    "screen": "nvl",
                    "index": 1,
                    "display_label": taken,
                    "label": taken,
                    "id": "nvl:" + taken,
                    "disabled": False,
                    "_auto_advancing": True,
                }
            ],
        },
    }

    def _btn(label: str, screen: str, cat: str) -> dict[str, Any]:
        return {"label": label, "screen": screen, "actions": ["Function"], "_category": cat}

    before = {"status": "running", "screen": {"buttons": [_btn("Topic A", "nvl", "topics"), _btn("Topic B", "nvl", "topics"), _btn("Travel", "hud", "navigation")]}}
    after = {"status": "running", "screen": {"buttons": [_btn("Topic C", "nvl", "topics"), _btn("Topic D", "nvl", "topics"), _btn("Travel", "hud", "navigation")]}}

    clock = _ucs_install_clock(monkeypatch)

    class _TopicClient(MockClient):
        def __init__(self, pre_s: dict[str, Any], mid_s: dict[str, Any], post_s: dict[str, Any], delay: float | None):
            super().__init__()
            self._phases = [_scraped_button_state(s) for s in (pre_s, mid_s, post_s)]
            self._state = self._phases[0]
            self._acted = False
            self._delay = delay
            self._first_wait_at: float | None = None
            self._waited = 0
            self._waits = [
                MockWaitResult(events=[{"type": "narration", "text": "The reply begins.", "_seq": 10}]),
                MockWaitResult(
                    events=[
                        {"type": "auto_skipped", "label": taken, "_seq": 11},
                        {"type": "narration", "text": "The reply goes on.", "_seq": 12},
                    ]
                ),
            ]

        def _now_state(self) -> dict[str, Any]:
            if not self._acted:
                return self._phases[0]
            settled = self._waited >= 2 or (
                self._delay is not None and self._first_wait_at is not None and clock.now - self._first_wait_at >= self._delay
            )
            return self._phases[2 if settled else 1]

        def act(self, target, _nonce=None):
            self._acted = True
            return super().act(target, _nonce)

        def state(self, *, timeout=3.0):
            return self._now_state()

        def _get(self, path, timeout=5.0):
            if path == "/state":
                return (200, self._now_state())
            return super()._get(path, timeout)

        def game_state(self, *, timeout=2.0):
            return self._now_state().get("game_state")

        def wait(self, timeout=60, **kw):
            result = self._waits.pop(0) if self._waits else MockWaitResult()
            self._waited += 1
            if self._first_wait_at is None:
                self._first_wait_at = clock.now
            nonce = kw.get("action_nonce")
            if nonce and result.transaction is None and nonce in self._act_transactions:
                result = replace(result, transaction=dict(self._act_transactions[nonce]))
            return result

    for delay in (0.15, None):
        cl = _TopicClient(before, auto_row, after, delay)
        cl._act_result = {"ok": True, "resolved_as": "button", "interaction_type": "topic", "screen": "nvl", "label": "Topic A"}
        res = handlers.handle_act(handlers.HandlerContext(cl), {"target": "Topic A", "wait": True, "timeout": 30})
        text = handlers.render_tool_result_text(handlers.strip_internal_result_fields(res))
        assert "No choice yet" not in text
        assert "Topic C" in text and "Topic D" in text
        assert "The reply begins." in text and "The reply goes on." in text
        assert "will be taken automatically" not in text

    adopted: list[Any] = []
    original = _act_settle_handlers._adopt_settle_render
    monkeypatch.setattr(
        _act_settle_handlers,
        "_adopt_settle_render",
        lambda result, rendered, **kw: (adopted.append(rendered), original(result, rendered, **kw))[1],
    )
    stale_cl = _TopicClient(before, before, before, None)
    stale_cl._act_result = {"ok": True, "resolved_as": "button", "interaction_type": "topic", "screen": "nvl", "label": "Topic A"}
    handlers.handle_act(handlers.HandlerContext(stale_cl), {"target": "Topic A", "wait": True, "timeout": 30})
    assert adopted == []


def test_alternating_counters_do_not_count_as_growing_panels() -> None:
    window = handlers._StoryWindow(0, 240, 20)

    def tick(name: str, n: int, rows: int) -> bool:
        last = f"{name} {n}"
        return window.new_story(
            {
                "type": "screen_text",
                "overlay_screens": [name],
                "passive_overlay_delta": [last],
                "overlay_texts": ["header"] * rows + [last],
            }
        )

    assert tick("health", 3, 0)
    assert tick("countdown", 10, 2)
    assert not tick("health", 4, 0)
    assert not tick("countdown", 9, 2)


def test_long_screen_read_tracks_new_lines_and_suppresses_trailing_duplicate() -> None:
    window = handlers._StoryWindow(0, 240, 20)
    for n in range(1050):
        assert window.new_story({"type": "screen_text", "text": "Chapter " + chr(0x4E00 + n)})
    assert not window.new_story({"type": "screen_text", "text": "Chapter " + chr(0x4E00 + 1049)})
    assert len(window._screen_lines) == 1024


def test_save_scan_refuses_network_and_device_paths_before_filesystem_io(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.save_scan import bounded_save_scan

    def forbidden(*_args: Any) -> bool:
        raise AssertionError("unexpected path access")

    monkeypatch.setattr(Path, "exists", forbidden)
    for raw in (r"\\example\share", "//example/share", r"\\?\C:\saves", r"\\.\C:\saves"):
        assert handlers.handle_save_scan(None, {"path": raw})["reason"] == "invalid_arguments"
    assert bounded_save_scan(Path(r"\\example\share"))["error"] == "invalid_arguments"


@pytest.mark.parametrize("nonce", ["valid", "", "  "])
def test_repeated_act_on_reusable_control_with_wait_and_simulated_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nonce: str
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, HANDLER_CLOCK_MODULES, install_clock
    from vnflight import client as client_mod
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient

    clock = SimpleNamespace(now=1000.0)
    clock.time = lambda: clock.now
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda delay: setattr(clock, "now", clock.now + delay)
    install_clock(monkeypatch, clock, (*BRIDGE_CLOCK_MODULES, *HANDLER_CLOCK_MODULES, settle, client_mod))

    g = GameState(storage_dir=str(tmp_path))
    try:
        g.configure_identity(1, "probe")
        g._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE = 0.05
        g.push_event({"type": "context", "context": "in_game"})
        g.push_event(
            {
                "type": "game_state",
                "interactions": [{"id": "go", "type": "other", "source": "button", "index": 1, "screen": "hub", "display_label": "Go", "label": "Go"}],
            }
        )
        g.push_event({"type": "screen_content", "screens": ["hub"], "buttons": [{"label": "Go", "screen": "hub"}]})
        c = BridgeClient()

        def get(path: str, params: dict[str, Any] | None = None, **_kw: Any):
            p = params or {}
            if path == "/state":
                return 200, g.get_state(since=int(p.get("since", 0)))
            if path == "/transaction":
                if "ack" in p:
                    ack = g.acknowledge_action_events(p["action_nonce"], int(p["ack"]))
                    return (200 if ack == "ok" else 500), {}
                return 200, {"transaction": g.get_action_transaction(p["action_nonce"])}
            if path == "/screen":
                return 200, g.get_screen_response()
            if path == "/pending":
                return 200, {"pending": g.get_pending_request()}
            if path == "/status":
                return 200, {"status": "running"}
            if path == "/game_state":
                return 200, {"game_state": g.get_game_state()}
            raise AssertionError(path)

        delivered: list[str] = []

        def post(path: str, body: dict[str, Any], **_kw: Any):
            assert path == "/command"
            ok, msg, ack = g.submit_command_with_ack(body)
            cmd = g.consume_command() if ok else None
            if cmd:
                delivered.append(cmd["nonce"])
                g.push_event({"type": "command_result", "command": "act", "success": True, "nonce": cmd["nonce"], "resolved_as": "button"})
                g.push_event({"type": "notification", "text": "Counter +1"})
                clock.now += 0.65
            return (200 if ok else 409), dict(ack, message=msg)

        c._get, c._post = get, post
        ctx = handlers.HandlerContext(c)
        c.poll()
        result = {}
        for _ in range(2):
            result = handlers.handle_tool(ctx, "act", {"target": "Go", "action_nonce": nonce, "wait": True, "timeout": 1.5})
        assert delivered == (["valid"] if nonce == "valid" else [])
        if not delivered:
            assert result["reason"] == "invalid_arguments"
    finally:
        g._durability.close()
        g._close_log()
