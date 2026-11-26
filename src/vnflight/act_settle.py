"""Pure post-act settling policy.

``handle_act`` follows a successful submission with a bounded settle loop.
What that loop DOES is I/O — polling waits and state reads — but what it
CONCLUDES is a decision over a fixed evidence record: has the transaction
reached an outcome, does a positive verdict already hold, and is the story
still arriving fast enough that the agent should be handed back a wait().

Keeping the verdict rules here makes them testable on their own, and keeps a
future poll-scheduling change from quietly rewriting when an act is done.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any


# The bridge calls an applied transaction settled after _ACTION_SETTLE_GRACE
# (0.75 s) of quiet and holds trailing attribution open for
# _ACTION_POST_SETTLE_GRACE (5.0 s).  QUIET_SECONDS is the client-side mirror
# of the short grace, widened for scheduling jitter under parallel games: output newer than
# this is still the same burst, so the act is not finished.
_ACT_SETTLE_QUIET_SECONDS = 2.0


# WALL CLOCK, measured from the moment the tool call was ISSUED.
#
# "act() / wait() returns within this many seconds of being called whenever a
# story is still arriving at that point."  Nothing is consumed early: whatever
# has been rendered is returned with ``story_continues`` and the hint, and the
# caller's next wait() continues from the same cursor.
#
# The bound is approximate in ONE direction only: the hand-back fires at the
# first observation at-or-after the due time at which output is still flowing
# (see _ACT_SETTLE_QUIET_SECONDS), so a burst whose next line lands a second
# late returns a second late.  It is NOT "20 s of qualified story on top of
# however long the receipt took to settle" -- that reading put multi-agent
# test runs' hand-backs at a median ~32 s against this constant, because the
# clock only started once the act's scoped receipt drain had already returned.
# Both the observer's clock and wait()'s own hand-back are anchored to the
# call's issue time so the documented bound and the measured wall time agree.
#
# One story window for act() and wait() (owner decision): at 20 s half the Slay
# the Princess / Echoes waits returned 6-10 lines and agents spent their turns
# re-calling wait().  Flowing story is now read up to the call's hard maximum
# (VNFLIGHT_CALL_SECONDS, default 5 minutes); a caller's wait() also returns
# after VNFLIGHT_WAIT_IDLE_SECONDS without new output, and a decision or an
# ending returns at once.  VNFLIGHT_STORY_WINDOW_SECONDS overrides the window;
# each call caps it by its own deadline (story_handback_seconds).
def _seconds_from_env(name, default, low, high):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    return min(high, max(low, value))


CALL_BUDGET_SECONDS = _seconds_from_env("VNFLIGHT_CALL_SECONDS", 300.0, 60.0, 600.0)
WAIT_IDLE_SECONDS = _seconds_from_env("VNFLIGHT_WAIT_IDLE_SECONDS", 60.0, 10.0, CALL_BUDGET_SECONDS)
_ACT_STORY_HANDBACK_SECONDS = _seconds_from_env(
    "VNFLIGHT_STORY_WINDOW_SECONDS", CALL_BUDGET_SECONDS - 15.0, 20.0, CALL_BUDGET_SECONDS - 10.0)
STORY_WINDOW_LIMITS = (20.0, CALL_BUDGET_SECONDS - 10.0)


def clamp_story_window(value) -> float | None:
    """A configured story window in seconds, within the call budget; None if invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return min(STORY_WINDOW_LIMITS[1], max(STORY_WINDOW_LIMITS[0], float(value)))


def story_handback_seconds(budget: float | None, window: float | None = None) -> float:
    """The story window for a call with *budget* seconds, leaving 5 s to reply.

    Short calls keep the old 20 s bound (which simply cannot fire inside
    them), as do internal waits that pass no budget. *window* replaces the
    default window (a session or vnflight.json setting).
    """
    window = _ACT_STORY_HANDBACK_SECONDS if window is None else window
    floor = min(window, 20.0)
    if not isinstance(budget, (int, float)) or budget != budget:
        return floor
    return max(floor, min(window, float(budget) - 5.0))


_ACT_SETTLE_POLL_CHUNK_SECONDS = 5.0


# While the handback clock is running the loop polls in short chunks.  The
# 5 s chunk above is a quiet-bridge economy; spending it here is what put
# a multi-agent test run's handbacks at a median 31 s against a 20 s constant.
_ACT_SETTLE_HANDBACK_POLL_CHUNK_SECONDS = 1.0


# How long a story entry may sit in the pre-gameplay lull (the bridge's own
# gameplay_seen is still False) before the ordinary DONE rules are allowed to
# end it anyway.  A bound, not a target: the opening normally starts within a
# second or two, and this only stops "the title screen went away and the
# bridge is quiet" being mistaken for "the opening is over".
_ACT_PRE_GAMEPLAY_WAIT_SECONDS = 15.0


# Insurance only.  "The post-action scrape has landed" is proved by E2, not by
# a timer; this floor exists so a single mid-transition frame is not mistaken
# for the outcome when no provenance is available at all.
_ACT_POST_ACTION_MIN_WAIT_FLOOR = 1


# Every caller hands back only with no decision on screen ("may" left
# agents guessing whether a choice was coming). Built per call: the tool name
# follows the reading interface.
def act_story_handback_hint() -> str:
    from .format import tool_ref
    return "No choice yet; call {} to continue.".format(tool_ref("wait"))


_ACT_SETTLE_DONE = "done"


_ACT_SETTLE_STORY_HANDBACK = "story_handback"


_ACT_SETTLE_CONTINUE = "continue"


# Start-like entries: the click runs script and owns the whole opening.
_STORY_ENTRY_LABELS = frozenset({
    "start", "new game", "newgame", "continue", "load", "load game",
})


def navigation_receipt_is_nonstory(receipt: Any) -> bool:
    """Whether native navigation completion may finish this button action.

    Annotations are three-state: only True asserts a story/rescrape
    expectation. False and unannotated (None or absent) navigation can finish
    on the explicit native completion signal, without a changed screen.
    This does not itself prove execution or a rendered story successor.
    """
    return bool(isinstance(receipt, dict)
        and receipt.get("resolved_as") == "button"
        and receipt.get("interaction_type") == "nav"
        and receipt.get("wait_after_action") is not True
        and receipt.get("story_entry") is not True)


def navigation_receipt_completed(receipt: Any) -> bool:
    """The bridge recorded the explicit post-execution navigation signal."""
    return bool(navigation_receipt_is_nonstory(receipt)
        and receipt.get("transaction_state") == "settled"
        and receipt.get("settled_by") == "navigation_completed")


def drag_receipt_completed(receipt: Any) -> bool:
    """A native release plus its correlated terminal observation, never motion."""
    return bool(isinstance(receipt, dict) and receipt.get("operation") == "drag"
        and receipt.get("gesture_completed") is True and receipt.get("release_delivered") is True
        and receipt.get("transaction_state") == "settled"
        and receipt.get("settled_by") == "drag_render_completed"
        and receipt.get("observation_unconfirmed") is not True)


@dataclass
class _ActSettleEvidence:
    """Named evidence about one act's outcome.  See the table above."""

    bridge_settled: bool = False      # E1
    navigation_completed: bool = False  # Explicit post-execution nav receipt
    post_action_sample: bool = False  # E2
    decision: bool = False            # E3
    surface_changed: bool = False     # E4
    story_flowing: bool = False       # E5
    terminal: bool = False            # E6
    # E1': the receipt says the click was APPLIED -- weaker than E1, which
    # additionally requires the bridge's post-action quiet.
    action_applied: bool = False
    # Is a decision surface rendered at all, stale one included?  Only the
    # handback reads this; see _act_settle_positive_verdict.
    pending_surface: bool = False
    # The bridge says this run has not reached gameplay yet, and the act is
    # still inside the bounded pre-gameplay window.  Nothing that happens in
    # that lull is the act's outcome.
    pre_gameplay: bool = False
    # The rendered pending is a sole option the game takes by itself
    # (_auto_advancing): not the act's outcome, which follows the take
    # (settle_proven reads it the same way).
    auto_advancing: bool = False
    # How long E1' and E5 have held together, for the story handback.
    settled_story_seconds: float = 0.0
    # This call's story window (story_handback_seconds); None = the default.
    handback_seconds: float | None = None
    # Context the CONTINUE guard needs: what this act still expects.
    story_boundary: bool = False
    story_entry: bool = False
    rescrape_expected: bool = False
    empty_probe_pending: bool = False


def _act_settle_awaits_outcome(evidence: _ActSettleEvidence) -> bool:
    """Does this act still expect an observable outcome?  Pure.

    This is the CONTINUE guard, and it is deliberately NOT "nothing has
    arrived yet".  An act with no declared expectation and no evidence has
    already produced everything it is going to produce; polling it would spend
    the caller's whole budget on silence, the stall this guard was added for.
    """
    if evidence.decision or evidence.terminal:
        return False
    if evidence.auto_advancing:
        # A chain of auto-taken options ends in story or a real decision;
        # the act's deadline and the story handback still bound the wait.
        return True
    if evidence.story_flowing:
        # The story-entry / story-gap drains' stop condition, stated as
        # evidence: keep going until the story reaches a real boundary.
        return not evidence.story_boundary
    if evidence.story_entry:
        # A Start-like entry owns its whole opening.  Only the bridge's own
        # settle plus a surface that is NOT the menu we clicked ends it --
        # returning the pre-act surface would re-present a consumed menu.
        #
        # Both of those hold the INSTANT the title menu is replaced, which is
        # before the opening has emitted a line: in a twelve-agent test run
        # act('Start') returned the bare token "starting" in 7.6 s for every agent and
        # moved the whole opening onto the caller's next wait().  While the
        # bridge itself still says the run has not reached gameplay, the pair
        # describes the start of the opening, not its end.
        if evidence.pre_gameplay:
            return True
        return not (evidence.bridge_settled and evidence.surface_changed)
    if evidence.rescrape_expected:
        # `_wait_after_action` means "re-scrape after the frame".  That is a
        # sample expectation (E2), never a story expectation.  It still needs
        # E1: without the bridge's own settle, a changed surface may be an
        # intermediate frame and the successor may still be rendering.
        return not (
            evidence.bridge_settled
            and (evidence.post_action_sample or evidence.surface_changed)
        )
    return evidence.empty_probe_pending


def _act_settle_positive_verdict(evidence: _ActSettleEvidence) -> str | None:
    """The three rules that POSITIVELY prove the act is done.  Pure.

    Separated from the CONTINUE guard because only positive evidence may cut a
    story drain short: "this act expects nothing more" is the drain's own
    knowledge, while "the bridge settled and the successor is on screen" is
    not.
    """
    if evidence.auto_advancing and not evidence.terminal:
        # Only the story handback may end an act on a pending the game is
        # about to take; it is not the successor, whatever else settled.
        return _act_settle_story_handback(evidence)
    if (evidence.bridge_settled and evidence.navigation_completed
            and not evidence.story_entry and not evidence.story_flowing):
        # Pagination can finish without changing a single scraped label,
        # including at the title before gameplay has ever started.
        return _ACT_SETTLE_DONE
    if evidence.bridge_settled and (
        evidence.decision
        or evidence.terminal
        # A surface change during the pre-gameplay lull is the title screen
        # going away, not the act's outcome.  A decision or a terminal still
        # counts there: those ARE outcomes whenever they appear.
        or (evidence.surface_changed and not evidence.pre_gameplay)
    ):
        return _ACT_SETTLE_DONE
    if (
        evidence.bridge_settled
        and evidence.post_action_sample
        and not evidence.story_flowing
        # "Quiet after a post-action sample" means nothing more is coming.
        # In the boot lull it means the opening has not started yet, which is
        # the opposite claim.
        and not evidence.pre_gameplay
    ):
        return _ACT_SETTLE_DONE
    return _act_settle_story_handback(evidence)


def _act_settle_story_handback(evidence: _ActSettleEvidence) -> str | None:
    """The bounded hand-back of a story that is still flowing.  Pure."""
    if (
        evidence.story_flowing
        and not evidence.decision
        and evidence.settled_story_seconds >= (
            _ACT_STORY_HANDBACK_SECONDS if evidence.handback_seconds is None
            else evidence.handback_seconds)
        and (
            evidence.bridge_settled
            # E1 is "the bridge went quiet for _ACTION_SETTLE_GRACE".  An
            # unbroken NVL page emits every ~2 s, so E1 is FALSE for exactly
            # as long as the burst lasts -- the handback could never fire in
            # the case it was written for (in a twelve-agent test run, 54 acts at the 60 s
            # deadline, deterministic on the "48 hours" beat).
            # The receipt's own "applied" is the honest evidence here: the
            # click has run, so the pre-act menu is provably consumed.
            #
            # Safe against re-presenting a stale successor because the
            # relaxed arm additionally requires that NO decision surface is
            # rendered at all: not merely "no fresh menu" (that is E3) but no
            # menu whatsoever.  The hand-back result therefore carries story
            # plus story_continues and no numbers for the agent to answer.
            or (evidence.action_applied and not evidence.pending_surface)
        )
    ):
        return _ACT_SETTLE_STORY_HANDBACK
    return None


def _act_settle_verdict(evidence: _ActSettleEvidence) -> str:
    """The one settle policy: evidence in, verdict out.  Pure."""
    positive = _act_settle_positive_verdict(evidence)
    if positive is not None:
        return positive
    if _act_settle_awaits_outcome(evidence):
        return _ACT_SETTLE_CONTINUE
    return _ACT_SETTLE_DONE


def _post_action_sample_is_after(
    sample: Any,
    *,
    source_id: str | None,
    source_seq: int | None,
    admission_seq: int | None,
) -> bool:
    """E2: is *sample* provably after the act's known source position?

    Two independent proofs, both strict:

    * the shim's own queue order -- the same ``_source_id`` with a higher
      ``_source_seq`` than the acceptance position (all story-lane events),
      or the execution receipt's stronger position once it is available;
    * the bridge's event counter -- ``_seq`` beyond the act's admission seq.

    A sample stamped at or before the anchor is the PRE-act scrape and is never
    evidence of the act's outcome; with no anchor at all there is no proof, so
    there is no evidence either.  Returning False here only costs a poll.
    """
    if not isinstance(sample, dict):
        return False
    sample_source_seq = sample.get("_source_seq")
    if (
        source_id
        and type(source_seq) is int
        and sample.get("_source_id") == source_id
        and type(sample_source_seq) is int
    ):
        return sample_source_seq > source_seq
    sample_seq = sample.get("_seq")
    if type(admission_seq) is int and type(sample_seq) is int:
        return sample_seq > admission_seq
    return False


def _mark_act_story_continues(result: dict) -> None:
    """Hand a still-running story back rather than hold the act open."""
    result["story_continues"] = True
    # Why the wait/act stopped (internal; friendly JSON's wait.ended_by).
    result["_ended_by"] = "story_window"
    warning = str(result.get("warning") or "").strip()
    hint = act_story_handback_hint()
    if hint in warning:
        return
    result["warning"] = (
        "{} {}".format(warning, hint).strip()
    )


def _act_settle_deadline(params: dict) -> float:
    """Bound settling by the caller's shared monotonic deadline.

    An act carries its call budget as ``_result_deadline``; an MCP act sends
    no ``timeout`` and a CLI act sends ``None`` unless ``--timeout`` is given.
    The old ``min(timeout, 60)`` therefore capped every act at 60 s, below the
    story window wait() gets. With a deadline the act
    now has its whole budget, and an explicit timeout bounds it without the
    60 s cap; the settle loop's idle exit (WAIT_IDLE_SECONDS without new story)
    keeps a quiet act from running to it. Without a deadline the old bound holds.
    """
    result_deadline = params.get("_result_deadline")
    timeout = params.get("timeout")
    if not isinstance(result_deadline, (int, float)):
        try:
            remaining = min(float(60 if timeout is None else timeout), 60.0)
        except (TypeError, ValueError, OverflowError):
            remaining = 60.0
        return time.monotonic() + max(0.0, remaining)
    try:
        remaining = max(0.0, float(result_deadline) - time.monotonic())
    except OverflowError:
        # An unrepresentably distant timestamp cannot add budget beyond the
        # call's own; a negative one has already expired.
        remaining = 0.0 if result_deadline < 0 else CALL_BUDGET_SECONDS
    if timeout is not None:
        try:
            remaining = min(remaining, max(0.0, float(timeout)))
        except (TypeError, ValueError, OverflowError):
            pass
    return time.monotonic() + remaining


