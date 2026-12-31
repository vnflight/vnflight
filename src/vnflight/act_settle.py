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

import math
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


# A public story read stops on a decision, inactivity or its absolute cap.
# The same limits apply when the read spans several transport calls.
STORY_CAP_SECONDS = 240.0
# The final screen, unread-story check and number binding share this reserve.
STORY_COMPOSITION_SECONDS = 3.0
STORY_IDLE_SECONDS = 20.0


def _real_number(value: Any) -> float | None:
    """Convert non-boolean int/float values, rejecting NaN while preserving +/-inf for clamping."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value):
        return None
    return float(value)


def _seconds_from_env(name, default, low, high):
    try:
        parsed = _real_number(float(os.environ.get(name, default)))
    except ValueError:
        return default
    if parsed is None:
        return default
    return min(high, max(low, parsed))


CALL_BUDGET_SECONDS = _seconds_from_env("VNFLIGHT_CALL_SECONDS", 300.0, 60.0, 600.0)
WAIT_IDLE_SECONDS = _seconds_from_env(
    "VNFLIGHT_WAIT_IDLE_SECONDS", STORY_IDLE_SECONDS, 10.0, STORY_IDLE_SECONDS)
ACT_STORY_PAUSE_SECONDS = WAIT_IDLE_SECONDS
STORY_WINDOW_LIMITS = (STORY_IDLE_SECONDS, min(STORY_CAP_SECONDS, CALL_BUDGET_SECONDS - 10.0))
STORY_READ_SECONDS = STORY_WINDOW_LIMITS[1] - STORY_COMPOSITION_SECONDS
_ACT_STORY_HANDBACK_SECONDS = _seconds_from_env(
    "VNFLIGHT_STORY_WINDOW_SECONDS", STORY_WINDOW_LIMITS[1], *STORY_WINDOW_LIMITS)


def clamp_story_window(value) -> float | None:
    """A configured story window in seconds, within the call budget; None if invalid."""
    num = _real_number(value)
    if num is None:
        return None
    return min(STORY_WINDOW_LIMITS[1], max(STORY_WINDOW_LIMITS[0], num))


def story_handback_seconds(budget: float | None, window: float | None = None) -> float:
    """Effective cap. The calling transport may impose an earlier deadline."""
    window = _ACT_STORY_HANDBACK_SECONDS if window is None else window
    floor = min(window, STORY_IDLE_SECONDS)
    num = _real_number(budget)
    return floor if num is None else max(floor, min(window, num))


# Text that follows its decision surface. A game adapter may declare a
# surface whose controls are drawn one interaction before the text that
# belongs to them (_vnf_expect_text_after); the shim then marks the
# game_state with the declared hold (``_text_follows``, seconds) while the
# interaction shows no text. An act or a wait that reaches that surface keeps
# reading until the text, any new story row or a game_state without the mark
# arrives, and for at most the hold, counted from when this client first saw
# the surface. Cost: a reply on a declared surface can come up to the hold
# later (at most TEXT_FOLLOWS_MAX_SECONDS); undeclared surfaces are unchanged.
TEXT_FOLLOWS_MAX_SECONDS = 5.0

# How many surfaces a client remembers having held (oldest dropped first).
_TEXT_FOLLOWS_REMEMBERED = 32


def _is_nvl_choice_preview_row(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    actions = row.get("action_names")
    return (
        row.get("source") == "button"
        and row.get("screen") == "nvl"
        and row.get("type") == "choice"
        and isinstance(actions, (list, tuple))
        and len(actions) > 1
        and "ChoiceReturn" in actions
    )


def _is_nvl_choice_preview(game_state: dict) -> bool:
    """NVL can draw a composite ChoiceReturn button before the menu callback
    publishes its question and request ID."""
    rows = game_state.get("interactions")
    return (
        not game_state.get("choice_request_id")
        and not game_state.get("publication_refused")
        and type(game_state.get("interaction_serial")) is int
        and isinstance(rows, (list, tuple))
        and any(_is_nvl_choice_preview_row(row) for row in rows)
    )


def text_follows_marker(game_state: Any) -> dict | None:
    """The shim text hold or the native NVL preview before menu publication."""
    if not isinstance(game_state, dict):
        return None
    raw_seconds = game_state.get("_text_follows")
    if raw_seconds is None and _is_nvl_choice_preview(game_state):
        raw_seconds = TEXT_FOLLOWS_MAX_SECONDS
    seconds = _real_number(raw_seconds)
    if seconds is None or seconds <= 0:
        return None
    seq = game_state.get("_seq")
    return {
        "seconds": min(seconds, TEXT_FOLLOWS_MAX_SECONDS),
        "key": [str(game_state.get("_shim_instance") or ""), game_state.get("interaction_serial")],
        "seq": seq if type(seq) is int else None,
    }


def text_follows_remaining(marker: Any, seen: dict, now: float) -> float:
    """Seconds this surface may still be held for its text; 0 once released.

    *seen* is the client's record of surfaces it has held, so a later act or
    wait never holds the same surface again once its bound has passed.
    """
    if not isinstance(marker, dict):
        return 0.0
    key = tuple(marker.get("key") or ())
    if key not in seen:
        text_follows_note(seen, key, now)
    remaining = max(0.0, seen[key] + float(marker.get("seconds") or 0.0) - now)
    if remaining <= 0.0:
        # Expired as observed here: released for good, so no later clock
        # (a restored CLI checkpoint, a corrected wall clock) revives it.
        seen[key] = float("-inf")
    return remaining


def text_follows_release(marker: Any, seen: dict) -> None:
    """The text (or other story) arrived: never hold this surface again."""
    if isinstance(marker, dict):
        text_follows_note(seen, tuple(marker.get("key") or ()), float("-inf"))


def text_follows_note(seen: dict, key: tuple, first_seen: float) -> None:
    """Record a surface (first seen, or -inf once released), oldest dropped first."""
    seen[key] = first_seen
    while len(seen) > _TEXT_FOLLOWS_REMEMBERED:
        seen.pop(next(iter(seen)))


# Story event types whose arrival after a marked game_state releases its hold.
TEXT_FOLLOWS_STORY_TYPES = frozenset({"dialogue", "narration", "screen_text", "notification"})


def text_follows_hold_for_state(
    seen: dict,
    game_state: Any,
    story_rows: Any = (),
    *,
    now: float,
) -> float:
    """Seconds a reply may still wait for *game_state*'s trailing text."""
    marker = text_follows_marker(game_state)
    if marker is None:
        return 0.0
    marker_seq = marker["seq"]
    if marker_seq is not None and any(
        isinstance(row, dict)
        and row.get("type") in TEXT_FOLLOWS_STORY_TYPES
        and type(row.get("_seq")) is int
        and row["_seq"] > marker_seq
        for row in story_rows or ()
    ):
        text_follows_release(marker, seen)
    return text_follows_remaining(marker, seen, now)


def text_follows_checkpoint_rows(
    seen: dict | None,
    *,
    now_mono: float,
    now_wall: float,
) -> list:
    """Serialize held surfaces to wall-clock start times (or None once released)."""
    rows = []
    for key, first in (seen or {}).items():
        if len(key) != 2:
            continue
        released = first == float("-inf")
        rows.append([key[0], key[1], None if released else now_wall - (now_mono - first)])
    return rows


def restore_text_follows_rows(
    seen: dict,
    rows: Any,
    *,
    now_mono: float,
    now_wall: float,
) -> None:
    """Restore held surfaces serialized by ``text_follows_checkpoint_rows``."""
    if not isinstance(rows, list):
        return
    for row in rows[-_TEXT_FOLLOWS_REMEMBERED:]:
        if (not isinstance(row, list) or len(row) != 3 or not isinstance(row[0], str)
                or not (row[1] is None or type(row[1]) is int)):
            continue
        first = row[2]
        if first is None:
            text_follows_note(seen, (row[0], row[1]), float("-inf"))
        elif (type(first) in (int, float) and math.isfinite(first)
              and float(first) <= now_wall):
            text_follows_note(seen, (row[0], row[1]), now_mono - (now_wall - float(first)))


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


# Sentences of a reply's warning that only ask for the next wait (recorded
# where they are written). A looping caller that runs that wait itself, the
# CLI wait command, leaves them out instead of printing them mid-story.
WAIT_AGAIN_NOTES_KEY = "_wait_again_notes"


# What to do next while an action is not finished. Each is an opening that
# later passes recognize, completed by _next_step_note.
MORE_STORY = "More story might come, "
GAME_WORKING = "The game is still working, "
CHOICES_NOT_READY = "The next choices are not ready yet, "
NOT_READY = "Not ready for a choice yet, "
NEXT_STEP_NOTES = (MORE_STORY, GAME_WORKING, CHOICES_NOT_READY, NOT_READY)


def _next_step_note(opening: str, wait_ref: str) -> str:
    ending = {MORE_STORY: " to read it.", GAME_WORKING: " to continue.",
              CHOICES_NOT_READY: ".", NOT_READY: " first."}[opening]
    return opening + "call " + wait_ref + ending


def note_wait_again(result: dict, sentence: str, *, replace: bool = False) -> None:
    """Add (or with *replace*, set) a warning sentence that only asks for the next wait."""
    warning = "" if replace else str(result.get("warning") or "").strip()
    if any(note in warning for note in NEXT_STEP_NOTES):
        return  # It already says to wait: once is enough.
    if sentence not in warning:
        warning = "{} {}".format(warning, sentence).strip()
    result["warning"] = warning
    notes = [] if replace else list(result.get(WAIT_AGAIN_NOTES_KEY) or ())
    result[WAIT_AGAIN_NOTES_KEY] = notes + [sentence]


def strip_wait_again_notes(result: dict) -> None:
    """Leave out the warning sentences that only ask for the next wait."""
    warning = result.get("warning")
    notes = list(result.pop(WAIT_AGAIN_NOTES_KEY, None) or ())
    if result.get("_ended_by") == "story_window":
        notes.append(act_story_handback_hint())  # the story hand-back's own note
    if not isinstance(warning, str):
        return
    for sentence in notes:
        warning = warning.replace(sentence, "")
    warning = " ".join(warning.split())
    if warning:
        result["warning"] = warning
    else:
        result.pop("warning", None)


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
    # E5': the act's script is advancing a line or has gone quiet without
    # reaching anything to answer, within ACT_STORY_PAUSE_SECONDS. A changed
    # surface or a quiet sample does not end the act while it holds.
    story_pausing: bool = False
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
    # The decision surface is one an adapter declared as drawn before its
    # text, and its bounded hold for that text is still running.  Not the
    # act's outcome yet: the text that belongs to it is.
    text_follows: bool = False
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
    if evidence.terminal:
        return False
    if evidence.text_follows:
        return True
    if evidence.auto_advancing:
        # A chain of auto-taken options ends in story or a real decision;
        # the act's deadline and the story handback still bound the wait.
        # Checked before the decision: controls beside a sole option the
        # game is taking are not one.
        return True
    if evidence.decision:
        return False
    if evidence.story_flowing:
        # The story-entry / story-gap drains' stop condition, stated as
        # evidence: keep going until the story reaches a real boundary.
        return not evidence.story_boundary
    if evidence.story_pausing:
        return True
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
    if evidence.text_follows and not evidence.terminal:
        # The surface's text is still on its way (bounded by its hold).
        return None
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
        or (evidence.surface_changed and not evidence.pre_gameplay
            # New story text is a changed surface too; mid-pause it is not
            # the act's outcome.
            and not evidence.story_pausing)
    ):
        return _ACT_SETTLE_DONE
    if (
        evidence.bridge_settled
        and evidence.post_action_sample
        and not evidence.story_flowing
        and not evidence.story_pausing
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


def _mark_act_story_continues(result: dict, *, ended_by: str = "story_window") -> None:
    """Hand a still-running story back rather than hold the act open."""
    result["story_continues"] = True
    # Why the wait/act stopped (internal; friendly JSON's wait.ended_by).
    result["_ended_by"] = ended_by
    # Preserve a specific continuation until the public reply can tell
    # whether an unscoped wait would select the same action.
    if not any(note in (result.get("warning") or "") for note in result.get(WAIT_AGAIN_NOTES_KEY) or ()):
        note_wait_again(result, act_story_handback_hint())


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


