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
from vnflight import act_binding_handlers as _act_binding_handlers, act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
from vnflight import navigation_handlers

import json
import runpy
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("simulated_host_time")
from hypothesis import example, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from host_spec_helpers import MockClient, MockWaitResult
from vnflight import act_settle, handlers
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
import copy
import json
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    bridge as bridge_mod,
    cli,
    format as fmt_mod,
    handlers,
    mcp,
)
from vnflight.act_settle import act_story_handback_hint
from vnflight.action_outcome import action_outcome
from vnflight.bridge import GameState
from vnflight.client import BridgeClient, input_continuation_metadata
from vnflight.credentials import Credential, CredentialBinding
from vnflight.format import (
    build_wait_data,
    format_state_text,
    format_wait_text,
    set_text_interface,
    tool_ref,
)
from vnflight.handlers import (
    HandlerContext,
    _with_input_guidance,
    handle_tool,
    render_tool_result_text,
)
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
import json
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
import pytest
from transcript_fakes import Fake, ProbeClient
from vnflight import (
    cli,
    format as fmt_mod,
    handlers,
    mcp,
)
from vnflight.action_outcome import mcp_tool_failed
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import (
    build_wait_data,
    format_state_text,
    format_wait_text,
    set_text_interface,
)
from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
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
