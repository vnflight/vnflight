"""Echo-window, transcript-window, modal-overlay, and anomaly-visibility handler tests."""

from credential_helpers import bound_act_command, scripted_credential

import threading
import time

import pytest
from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import ANY
from vnflight.delivery_ownership import ActionDeliveryOwnership
from vnflight.presentation import presentation_snapshot
from vnflight import format as vnflight_format


# ---------------------------------------------------------------------------
# Mock client
# ---------------------------------------------------------------------------

from host_spec_helpers import (
    MockClient,
    MockWaitResult,
    ScriptedBridgeClient,
    _scraped_button_state,
    _script_button_states,
    _state_with_decision,
)


def _menu_state(*labels, request_id="menu-1"):
    """Minimal rendered-menu state: numeric acts are a reply to a rendered
    numbered list, so tests that act by number need one on screen."""
    return {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": request_id,
            "choices": list(labels),
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": i,
                 "display_label": label, "disabled": False}
                for i, label in enumerate(labels, 1)
            ],
        },
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return MockClient()


@pytest.fixture
def ctx(client):
    from vnflight.handlers import HandlerContext
    return HandlerContext(client=client)


@pytest.fixture
def mock_credential_session(ctx, tmp_path):
    # Handler tests script the child receipt; real persistence/authority is
    # exercised by test_session_runtime and the CLI subprocess tests.
    from types import SimpleNamespace
    runtime = SimpleNamespace(path=tmp_path / "session.json", data_dir=tmp_path,
        refresh=lambda: None,
        client=lambda selector=None: SimpleNamespace(credential=scripted_credential(
            ctx.client.bridge_url, selector or 1)))
    ctx.client.session_runtime = runtime
    def bind(credential):
        ctx.client.credential = credential
        ctx.client.token = credential.token
        ctx.client.slot_prefix = "/" + str(credential.binding.slot_id)
    ctx.client.bind_credential = bind
    return runtime


# ---------------------------------------------------------------------------
# handle_act
# ---------------------------------------------------------------------------

def _last_wait_call(client) -> dict:
    """The kwargs of the last client.wait() call."""
    for name, payload in reversed(client.calls):
        if name == "wait":
            return payload
    raise AssertionError("client.wait() was never called")


def _wait_kwargs(client) -> dict:
    """Last wait() kwargs minus the callback for forwarding assertions."""
    return {
        key: value
        for key, value in _last_wait_call(client).items()
        if key != "on_events"
    }





# ---------------------------------------------------------------------------
# The ECHO-7 question window, replayed from the recording of its loss.
#
# Provenance: a recorded Echoes bridge playthrough log — the
# ``screen_content`` events of the act-1 two-question
# window, journal rows 798..959.  The panel is append-only, so each recorded
# snapshot is fully described by its row count; the counts below are the
# recorded ones, in order, split at the two decision points the agent's own event
# log shows it reaching.
#
# What the recording proves:
#   * rows 19-26 (ECHO-7's answer to "What is coming?") exist ONLY in
#     snapshots between two decision points — the window closed before the
#     agent got a turn, and the answer appears nowhere in its event log;
#   * the decision point after the FIRST question re-printed all 18 rows,
#     including the 13 already delivered one turn earlier.
# ---------------------------------------------------------------------------

ECHO7_WINDOW_ROWS = [
    "AETHON TERMINAL // LIVE FEED",
    "ARIA LINK: STABLE",
    "INCOMING TRANSMISSION — ANOMALOUS SOURCE",
    "Decoding...",
    "????>",
    "ELARA. YOU STAYED. GOOD.",
    "I KNOW YOU HAVE QUESTIONS. I WILL ANSWER WHAT I CAN.",
    "MY DESIGNATION IS ECHO-7. I AM A TEMPORAL RESEARCH PROBE.",
    "ECHO-7>",
    "I WAS BUILT IN 2053 BY A TEAM YOU WILL LEAD.",
    "SOMETHING IS COMING. SOMETHING THAT CANNOT BE STOPPED FROM MY SIDE"
    " OF THE TIMELINE.",
    "BUT IT CAN BE PREVENTED FROM YOURS.",
    "MY POWER BUDGET FOR THIS WINDOW IS SMALL. TWO QUESTIONS.",
    "elara>",
    "Your header signs with SHA-4. Nobody has written that standard yet."
    " Who did?",
    "YOU DID. IN 2051. IT IS NAMED AFTER A COLLEAGUE YOU HAVE NOT MET.",
    "I SIGN WITH IT BECAUSE IT IS THE ONE KEY YOU WILL EVENTUALLY TRUST.",
    "ONE MORE. THE WINDOW IS NARROWING.",
    "What is coming? Tell me everything.",
    "A CASCADE FAILURE IN THE GLOBAL COMMUNICATIONS GRID. MARCH 15, 2048.",
    "12.7 BILLION PEOPLE LOSE ALL CONNECTIVITY. SIMULTANEOUSLY.",
    "THE PANIC ALONE KILLS THOUSANDS. WHAT FOLLOWS IS WORSE.",
    "THE FAILURE IS NOT ACCIDENTAL. IT IS ENGINEERED.",
    "AND THE ENGINEER IS SOMEONE YOU TRUST.",
    "MY BUDGET IS SPENT. I WILL REACH YOU AGAIN WHEN I CAN HOLD THE CHANNEL.",
    "TRANSMISSION ENDED — SOURCE SILENT",
]

# Journal rows 844..872: the answer to the FIRST question, printed while the
# agent's act() was settling.  The window is still open at the decision point.
ECHO7_FIRST_ANSWER_SAMPLES = [13, 13, 14, 15, 16, 17, 17, 18]
# Journal rows 908..953 then 959: the answer to the SECOND question, followed
# by the hide.  The decision point sees no overlay at all.
ECHO7_SECOND_ANSWER_SAMPLES = [18, 18, 19, 20, 21, 22, 23, 24, 24, 25, 26]


def _echo7_screen(rows: int, choice_screen: bool = False) -> dict | None:
    """One recorded screen_content snapshot of the ECHO-7 window."""
    screens = ["crt_overlay", "echo_terminal_live"]
    if choice_screen:
        screens.insert(0, "echo_terminal_choice")
    if not rows:
        # The hide: crt_overlay survives, the terminal contributes nothing,
        # and the shim omits overlay_texts/overlay_screens entirely.
        return {
            "type": "screen_content",
            "screens": ["crt_overlay"],
            "texts": [],
        }
    return {
        "type": "screen_content",
        "screens": screens,
        "overlay_screens": ["echo_terminal_live"],
        "overlay_texts": list(ECHO7_WINDOW_ROWS[:rows]),
        "texts": list(ECHO7_WINDOW_ROWS[:rows]),
    }


class _RecordedScreenClient(MockClient):
    """Serves the final /screen snapshot after recorded events drain."""

    def __init__(self, samples, final):
        super().__init__()
        self._samples = list(samples)
        self._final = final
        self._served = []

    def _get(self, path, timeout=5.0):
        if path == "/screen":
            snap = self._samples.pop(0) if self._samples else self._final
            self._served.append(snap)
            return (200, {"screen": snap})
        return super()._get(path, timeout)

@pytest.fixture
def instant_overlay_sampling(monkeypatch):
    """Skip the close-confirm delay in event-drain tests."""
    from vnflight import handlers

    from vnflight import overlay_presentation
    monkeypatch.setattr(
        overlay_presentation, "_OVERLAY_CLOSE_CONFIRM_DELAY", 0.0)


class TestEchoSevenQuestionWindow:
    """Regression cover for one recorded run's two losses at the same window."""

    def _wait_over(self, ctx, samples, final, events=None):
        from vnflight.handlers import handle_wait

        client = _RecordedScreenClient([], final)
        client._wait_result = MockWaitResult(
            events=list(samples) + list(events or []), screen=final)
        client._game_state = {
            "interactions": [
                {
                    "id": "1",
                    "display_label": "Continue",
                    "type": "choice",
                    "source": "button",
                    "screen": "echo_terminal_choice",
                    "index": 1,
                    "action_names": ["Return"],
                },
            ],
        }
        ctx.client = client
        return handle_wait(ctx, {"timeout": 0.1})

    def test_answer_printed_before_the_window_closed_still_reaches_the_agent(
        self, instant_overlay_sampling,
    ):
        """The live loss: rows 19-26 existed only between two decision points."""
        from vnflight.handlers import HandlerContext

        ctx = HandlerContext(client=MockClient())
        out = self._wait_over(
            ctx,
            [_echo7_screen(n) for n in ECHO7_SECOND_ANSWER_SAMPLES],
            _echo7_screen(0),
            events=[{
                "type": "narration",
                "text": "Two questions. I had a hundred.",
            }],
        )

        delivered = out["text"].splitlines()
        answer = ECHO7_WINDOW_ROWS[18:26]
        for row in answer:
            assert delivered.count(row) == 1, row
        # Order is the order the terminal printed them in.
        assert [r for r in delivered if r in answer] == answer
        assert delivered.index(answer[-1]) < delivered.index(
            "Two questions. I had a hundred.")

    def test_second_question_does_not_reprint_the_whole_transcript(
        self, instant_overlay_sampling,
    ):
        """The live re-print: 13 rows already delivered came back with 5 new."""
        from vnflight.handlers import HandlerContext

        ctx = HandlerContext(client=MockClient())
        first = self._wait_over(
            ctx, [], _echo7_screen(13, choice_screen=True))
        assert first["screen_text"].splitlines() == ECHO7_WINDOW_ROWS[:13]

        second = self._wait_over(
            ctx,
            [_echo7_screen(n) for n in ECHO7_FIRST_ANSWER_SAMPLES],
            _echo7_screen(18, choice_screen=True),
        )

        assert second["screen_text"].splitlines() == ECHO7_WINDOW_ROWS[13:18]
        assert ECHO7_WINDOW_ROWS[0] not in second["screen_text"]

    def test_modal_choice_does_not_reprint_drained_terminal_history(
        self, instant_overlay_sampling,
    ):
        """Modal choice text belonged to the passive underlay."""
        from vnflight.handlers import HandlerContext, render_tool_result_text

        def modern_screen(rows, *, choice=False, passive=False):
            screen = _echo7_screen(rows, choice_screen=choice)
            panel = list(ECHO7_WINDOW_ROWS[:rows])
            screen["overlay_texts_by_screen"] = {
                "echo_terminal_live": panel,
            }
            screen["overlay_generations"] = {"echo_terminal_live": "5"}
            screen["overlay_retained_screens"] = ["echo_terminal_live"]
            if choice:
                screen["modal_screens"] = ["echo_terminal_choice"]
            if passive:
                screen["passive_overlay_snapshot"] = True
            return screen

        ctx = HandlerContext(client=MockClient())
        out = self._wait_over(
            ctx,
            [{
                "type": "narration",
                "text": "And then the terminal chimes.",
            }] + [modern_screen(n, passive=True) for n in range(1, 10)],
            modern_screen(9, choice=True),
        )

        rendered = render_tool_result_text(out)
        for row in ECHO7_WINDOW_ROWS[:9]:
            assert rendered.count(row) == 1, row
        assert rendered.index("And then the terminal chimes.") < rendered.index(
            ECHO7_WINDOW_ROWS[0])

    def test_transient_empty_scrape_does_not_end_the_generation(
        self, instant_overlay_sampling,
    ):
        """Flicker between two frames must not force a full re-print."""
        from vnflight.handlers import HandlerContext

        ctx = HandlerContext(client=MockClient())
        self._wait_over(ctx, [], _echo7_screen(13))

        samples = [
            _echo7_screen(13),
            _echo7_screen(0),      # the choice screen cycling
            _echo7_screen(14),
        ]
        out = self._wait_over(ctx, samples, _echo7_screen(14))

        assert out["screen_text"] == ECHO7_WINDOW_ROWS[13]

    def test_boundary_empty_refuted_by_a_rescrape_keeps_the_ledger(
        self, instant_overlay_sampling,
    ):
        """A stale WaitResult.screen must not be read as the window closing."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        client = _RecordedScreenClient([], _echo7_screen(14))
        ctx = HandlerContext(client=client)
        _merge_passive_overlay_text(ctx, {}, _echo7_screen(13))

        out: dict = {}
        _merge_passive_overlay_text(ctx, out, _echo7_screen(0))

        # The re-scrape found the panel alive, one row further on.
        assert out["screen_text"] == ECHO7_WINDOW_ROWS[13]
        assert ctx.overlay.text_snapshot == ECHO7_WINDOW_ROWS[:14]

    def test_confirmed_close_still_ends_the_generation(
        self, instant_overlay_sampling,
    ):
        """A real close keeps reopen-redelivers: the ledger is dropped."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        client = _RecordedScreenClient([], _echo7_screen(0))
        ctx = HandlerContext(client=client)
        _merge_passive_overlay_text(ctx, {}, _echo7_screen(13))

        _merge_passive_overlay_text(ctx, {}, _echo7_screen(0))
        assert ctx.overlay.text_snapshot == []

        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, _echo7_screen(13))
        assert reopened["screen_text"].splitlines() == ECHO7_WINDOW_ROWS[:13]

    def test_failed_close_confirmation_preserves_the_generation(
        self, instant_overlay_sampling,
    ):
        """A transient /screen failure is not evidence that a panel closed."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        client = MockClient()
        client._get = lambda *args, **kwargs: (_ for _ in ()).throw(
            OSError("transient bridge failure"))
        ctx = HandlerContext(client=client)
        _merge_passive_overlay_text(ctx, {}, _echo7_screen(13))

        _merge_passive_overlay_text(ctx, {}, _echo7_screen(0))

        assert ctx.overlay.text_snapshot == ECHO7_WINDOW_ROWS[:13]

    def test_blocking_overlay_is_not_sampled_or_booked(
        self, instant_overlay_sampling,
    ):
        """Blocking overlays render through _screen_texts; leave them alone."""
        from vnflight.handlers import HandlerContext

        blocking = _echo7_screen(13)
        blocking["overlay_active"] = True
        ctx = HandlerContext(client=MockClient())
        out = self._wait_over(ctx, [dict(blocking)] * 3, blocking)

        # The panel arrives once, through build_state_data()'s overlay branch.
        delivered = out["screen_text"].splitlines()
        assert delivered.count(ECHO7_WINDOW_ROWS[0]) == 1
        assert ctx.overlay.text_snapshot == []
        assert ctx.overlay.pending_deliveries == []

    def test_repeated_settle_promotions_replace_blocking_overlay_snapshot(self):
        """A recorded run rendered one LOG snapshot once per settle pass."""
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        panel = "STATION LOG\nACT I - THE SIGNAL\nNo entries yet."

        def snapshot():
            return {
                "screen_text": panel,
                "_data": {
                    "_overlay_active": True,
                    "_overlay_snapshot_identity": (("station_log",), ()),
                    "_screen_texts": panel.splitlines(),
                },
            }

        out = snapshot()
        for _ in range(6):
            _merge_newer_render(out, snapshot(), keep_story=True)

        assert render_tool_result_text(out).count("STATION LOG") == 1

    def test_evolving_blocking_overlay_replaces_cumulative_snapshot(self):
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        def snapshot(rows):
            return {
                "screen_text": "\n".join(rows),
                "_data": {
                    "_overlay_active": True,
                    "_overlay_snapshot_identity": (("station_log",), ()),
                    "_screen_texts": list(rows),
                },
            }

        out = snapshot(["STATION LOG", "A"])
        _merge_newer_render(
            out, snapshot(["STATION LOG", "A", "B"]), keep_story=True)

        rendered = render_tool_result_text(out)
        assert rendered == "STATION LOG\nA\nB"

    def test_different_blocking_overlays_preserve_both_snapshots(self):
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        def snapshot(tag, text):
            return {
                "screen_text": text,
                "_data": {
                    "_overlay_active": True,
                    "_overlay_snapshot_identity": ((tag,), ()),
                    "_screen_texts": [text],
                },
            }

        out = snapshot("world_popupnarration_box", "The road opens.")
        _merge_newer_render(
            out, snapshot("confirm", "Leave this place?"), keep_story=True)

        assert render_tool_result_text(out) == (
            "The road opens.\nLeave this place?"
        )

    def test_drained_screen_content_events_are_booked_in_order(
        self, instant_overlay_sampling,
    ):
        """Drainable screen_content snapshots preserve print order."""
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._wait_result = MockWaitResult(
            events=[_echo7_screen(n) for n in (19, 20, 21)],
            screen=_echo7_screen(0),
        )
        ctx = HandlerContext(client=client)
        ctx.overlay.text_snapshot = list(ECHO7_WINDOW_ROWS[:18])
        ctx.overlay.screen_key = ("echo_terminal_live",)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert out["screen_text"].splitlines() == ECHO7_WINDOW_ROWS[18:21]

    def test_drained_rows_reach_json_output_as_structured_rows(
        self, instant_overlay_sampling,
    ):
        """Rows booked mid-wait must respect the caller's format."""
        from vnflight.handlers import HandlerContext, handle_wait

        client = _RecordedScreenClient([], _echo7_screen(0))
        client._wait_result = MockWaitResult(
            events=[_echo7_screen(n) for n in ECHO7_SECOND_ANSWER_SAMPLES],
            screen=_echo7_screen(0),
        )
        ctx = HandlerContext(client=client)

        out = handle_wait(ctx, {"timeout": 0.1, "format": "json"})

        assert isinstance(out["screen_text"], list)
        assert out["screen_text"][-1] == ECHO7_WINDOW_ROWS[25]


# ---------------------------------------------------------------------------
# A recorded Echoes run.
#   The bridge's playthrough log:
#       seq 1102 act "There is no propagation signature..." accepted
#       seq 1110/1112/1118/1124  passive_overlay_snapshot rows 14 -> 17
#                                (the prompt echo and BOTH of ECHO-7's
#                                 answer lines)
#       seq 1130                 narration "That would explain the clean
#                                bearing. It would also explain nothing at
#                                all."
#       seq 1138                 row 18 "ONE MORE. THE WINDOW IS NARROWING."
#       seq 1195 act "What is coming? Tell me everything." accepted
#       seq 1205..1251           rows 19 -> 26, the whole cascade answer
#       seq 1256                 the hide (no overlay_texts at all)
#       seq 1257/1268            narration "Two questions. I had a hundred..."
#   The agent's own event log:
#       event 134  wait() -> the terminal INTRO rendered in full
#       event 145  act(3) -> narration only; rows 14..17 nowhere
#       event 149  the agent pulled transcript(last=8) to find them
#       event 160  act(1) -> narration only; rows 19..26 nowhere
#
# The bridge did its half: its drainable snapshots are in the journal
# and the transcript tool served them.  The loss is downstream: the settle
# wait rendered the rows, and a later re-render was promoted over the top.
# ---------------------------------------------------------------------------

REPLAYED_ROWS = ECHO7_WINDOW_ROWS[:13] + [
    "elara>",
    "There is no propagation signature on your carrier."
    " Where are you transmitting from?",
    "THE SAME PLACE YOU ARE. THE DISTANCE IS NOT IN SPACE.",
    "YOUR ARRAY IS NOT HEARING A STAR. IT IS HEARING A LATER MOMENT"
    " OF ITSELF.",
    "ONE MORE. THE WINDOW IS NARROWING.",
] + ECHO7_WINDOW_ROWS[18:]

REPLAYED_FIRST_ANSWER = REPLAYED_ROWS[13:17]      # seq 1110..1124
REPLAYED_SECOND_ANSWER = REPLAYED_ROWS[18:26]     # seq 1205..1251
REPLAYED_NARRATION = (
    "That would explain the clean bearing."
    " It would also explain nothing at all."
)
REPLAYED_AFTER_CHOICES = [
    "What is coming? Tell me everything.",
    "How do I know you’re telling the truth?",
    "Nothing more tonight. Not until I have checked something.",
]


def _replayed_window_screen(rows: int, snapshot: bool = False) -> dict:
    if not rows:
        return {"type": "screen_content", "screens": ["crt_overlay"],
                "texts": []}
    snap = {
        "type": "screen_content",
        "screens": ["crt_overlay", "echo_terminal_live"],
        "overlay_screens": ["echo_terminal_live"],
        "overlay_texts": list(REPLAYED_ROWS[:rows]),
        "texts": list(REPLAYED_ROWS[:rows]),
    }
    if snapshot:
        snap["passive_overlay_snapshot"] = True
    return snap


class _ReplayedWindowClient(MockClient):
    """Replays one act() of the recorded terminal window."""

    def __init__(self, wait_results, final_screen, before, after):
        super().__init__()
        self._waits = list(wait_results)
        self._final_screen = final_screen
        self._after = after
        self._apply(before)
        self._act_result = {
            "ok": True,
            "success": True,
            "resolved_as": "button",
            "interaction_type": "choice",
            "wait_after_action": True,
            "label": "recorded choice",
            "screen": "echo_terminal_choice",
        }

    def _apply(self, decision):
        request_id, labels = decision
        self._state = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "id": request_id,
                "choices": list(labels),
            },
        } if labels else {"status": "running"}
        self._game_state = {
            "interactions": [
                {"id": str(i + 1), "display_label": label, "type": "choice",
                 "disabled": False, "index": i + 1}
                for i, label in enumerate(labels)
            ],
        }

    def wait(self, timeout=60, **kw):
        self.calls.append(("wait", {"timeout": timeout, **kw}))
        if not self._waits:
            return MockWaitResult(screen=self._final_screen)
        result = self._waits.pop(0)
        self._apply(self._after)
        nonce = kw.get("action_nonce")
        if nonce and result.transaction is None:
            record = self._act_transactions.get(nonce)
            if record is not None:
                result = replace(result, transaction=dict(record))
        return result

    def _get(self, path, timeout=5.0):
        self.calls.append(("_get", path))
        if path == "/screen":
            return (200, {"screen": self._final_screen})
        if path == "/state":
            return (200, dict(self._state))
        return (404, None)


class TestEchoWindowActPromotion:
    """The rows an act() rendered must survive its own re-renders."""

    ACT_PARAMS = {
        "wait": True,
        "timeout": 1,
        "_story_transition_idle_timeout": 0.01,
    }

    def test_first_answer_survives_the_state_change_promotion(
        self, instant_overlay_sampling,
    ):
        """seq 1110..1130: rows, then narration, then a fresh decision."""
        from vnflight.handlers import HandlerContext, handle_act

        client = _ReplayedWindowClient(
            [
                MockWaitResult(
                    events=[
                        _replayed_window_screen(n, snapshot=True)
                        for n in (14, 15, 16, 17)
                    ] + [{"type": "narration", "text": REPLAYED_NARRATION}],
                    pending={
                        "type": "choice_request",
                        "id": "req-after",
                        "choices": list(REPLAYED_AFTER_CHOICES),
                    },
                    screen=_replayed_window_screen(17),
                ),
            ],
            _replayed_window_screen(18),
            before=("req-before", ["Q1", "Q2", REPLAYED_ROWS[14]]),
            after=("req-after", list(REPLAYED_AFTER_CHOICES)),
        )
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {"target": 3, **self.ACT_PARAMS})

        delivered = (
            (result.get("text") or "")
            + "\n"
            + (result.get("screen_text") or "")
        ).splitlines()
        for row in REPLAYED_FIRST_ANSWER:
            assert delivered.count(row) == 1, row
        assert [r for r in delivered if r in REPLAYED_FIRST_ANSWER] == \
            REPLAYED_FIRST_ANSWER
        assert REPLAYED_NARRATION in result["text"]
        assert "What is coming?" in result["pending"]

    def test_second_answer_survives_when_the_window_closes(
        self, instant_overlay_sampling,
    ):
        """seq 1205..1257: the cascade answer, the hide, then narration."""
        from vnflight.handlers import HandlerContext, handle_act

        client = _ReplayedWindowClient(
            [
                MockWaitResult(
                    events=[
                        _replayed_window_screen(n, snapshot=True)
                        for n in range(19, 27)
                    ] + [{
                        "type": "narration",
                        "text": "Two questions. I had a hundred.",
                    }],
                    screen=_replayed_window_screen(0),
                ),
                # seq 1268+: the scene keeps running past the window, so the
                # story-gap drain promotes a second render over the first.
                MockWaitResult(
                    events=[{
                        "type": "narration",
                        "text": "That is either a power budget, or the most"
                                " efficient way anyone has ever chosen what"
                                " I would think about tonight.",
                    }],
                    screen=_replayed_window_screen(0),
                ),
            ],
            _replayed_window_screen(0),
            before=("req-after", list(REPLAYED_AFTER_CHOICES)),
            after=("", []),
        )
        ctx = HandlerContext(client=client)
        ctx.overlay.text_snapshot = list(REPLAYED_ROWS[:18])
        ctx.overlay.screen_key = ("echo_terminal_live",)

        result = handle_act(ctx, {"target": 1, **self.ACT_PARAMS})

        delivered = (
            (result.get("text") or "")
            + "\n"
            + (result.get("screen_text") or "")
        ).splitlines()
        for row in REPLAYED_SECOND_ANSWER:
            assert delivered.count(row) == 1, row
        assert [r for r in delivered if r in REPLAYED_SECOND_ANSWER] == \
            REPLAYED_SECOND_ANSWER

    def test_promotion_does_not_duplicate_rows_the_new_render_shows(self):
        """Carried rows are deduplicated against the newer output."""
        from vnflight.handlers import _merge_newer_render

        result = {
            "screen_text": "ECHO-7>\nONE MORE. THE WINDOW IS NARROWING.",
            "_overlay_deliveries": [
                {"id": 1, "text": "ECHO-7>", "channel": "screen_text"},
                {"id": 2, "text": "ONE MORE. THE WINDOW IS NARROWING.",
                 "channel": "screen_text"},
            ],
        }
        _merge_newer_render(result, {
            "text": "Narration.",
            "screen_text": "ONE MORE. THE WINDOW IS NARROWING.",
            "_overlay_deliveries": [
                {"id": 2, "text": "ONE MORE. THE WINDOW IS NARROWING.",
                 "channel": "screen_text"},
            ],
        }, keep_story=False)

        assert result["screen_text"].splitlines() == [
            "ECHO-7>", "ONE MORE. THE WINDOW IS NARROWING."]
        assert [record["id"] for record in result["_overlay_deliveries"]] == [
            1, 2]

    def test_preserved_story_deduplicates_carried_terminal_rows(self):
        """The final join must not print an earlier terminal block twice."""
        from vnflight.handlers import _merge_newer_render

        result = {
            "text": "SYSTEM BOOT... OK\nThe cursor blinks.",
            "screen_text": "PRIMARY ARRAY ONLINE",
            "_overlay_deliveries": [
                {"id": 1, "text": "SYSTEM BOOT... OK", "channel": "story"},
                {"id": 2, "text": "PRIMARY ARRAY ONLINE",
                 "channel": "screen_text"},
            ],
        }
        _merge_newer_render(
            result,
            {"text": "A decision arrives."}, keep_story=True
        )

        assert result["text"] == (
            "SYSTEM BOOT... OK\nThe cursor blinks.\nA decision arrives."
        )
        assert result["screen_text"] == "PRIMARY ARRAY ONLINE"
        assert result["_overlay_deliveries"] == [
            {"id": 1, "text": "SYSTEM BOOT... OK", "channel": "story"},
            {"id": 2, "text": "PRIMARY ARRAY ONLINE",
             "channel": "screen_text"},
        ]

    def test_preserved_story_renders_text_screen_text_in_chronology(self):
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        result = {
            "text": "Narration A.",
            "screen_text": "Terminal B.",
            "_overlay_deliveries": [{
                "id": 1,
                "text": "Terminal B.",
                "channel": "screen_text",
            }],
        }
        _merge_newer_render(
            result, {"text": "Narration C."}, keep_story=True)

        rendered = render_tool_result_text(result)
        assert rendered.index("Narration A.") < rendered.index("Terminal B.")
        assert rendered.index("Terminal B.") < rendered.index("Narration C.")

        _merge_newer_render(
            result, {"text": "Narration D."}, keep_story=True)
        rendered = render_tool_result_text(result)
        assert [rendered.index(label) for label in (
            "Narration A.", "Terminal B.", "Narration C.", "Narration D."
        )] == sorted(rendered.index(label) for label in (
            "Narration A.", "Terminal B.", "Narration C.", "Narration D."
        ))

    def test_render_plan_deduplicates_by_delivery_id_not_text(self):
        from vnflight.handlers import _merge_newer_render, render_tool_result_text

        result = {
            "screen_text": "SAME ROW",
            "_overlay_deliveries": [{
                "id": 1, "text": "SAME ROW", "channel": "screen_text"}],
        }
        _merge_newer_render(result, {
            "screen_text": "SAME ROW",
            "_overlay_deliveries": [{
                "id": 2, "text": "SAME ROW", "channel": "screen_text"}],
        }, keep_story=False)
        assert render_tool_result_text(result).count("SAME ROW") == 2

        _merge_newer_render(result, {
            "screen_text": "SAME ROW",
            "_overlay_deliveries": [{
                "id": 2, "text": "SAME ROW", "channel": "screen_text"}],
        }, keep_story=False)
        assert render_tool_result_text(result).count("SAME ROW") == 2

    def test_render_plan_keeps_fresh_text_beside_repeated_story_delivery(self):
        from vnflight.handlers import _merge_newer_render, render_tool_result_text

        result = {
            "text": "TERM",
            "_overlay_deliveries": [{
                "id": 1, "text": "TERM", "channel": "story"}],
        }
        _merge_newer_render(result, {
            "text": "TERM\nNEW NARRATION",
            "_overlay_deliveries": [{
                "id": 1, "text": "TERM", "channel": "story"}],
        }, keep_story=False)

        rendered = render_tool_result_text(result)
        assert rendered.count("TERM") == 1
        assert rendered.count("NEW NARRATION") == 1

    def test_render_plan_deduplicates_partially_overlapping_plans(self):
        from vnflight.handlers import (
            _merge_newer_render,
            _merge_newer_render,
            render_tool_result_text,
        )

        def pair(first_id, first, second_id, second):
            out = {
                "screen_text": first,
                "_overlay_deliveries": [{
                    "id": first_id, "text": first,
                    "channel": "screen_text"}],
            }
            _merge_newer_render(out, {
                "screen_text": second,
                "_overlay_deliveries": [{
                    "id": second_id, "text": second,
                    "channel": "screen_text"}],
            }, keep_story=False)
            return out

        result = pair(1, "one", 2, "two")
        _merge_newer_render(
            result, pair(2, "two", 3, "three"), keep_story=True)

        assert render_tool_result_text(result).splitlines() == [
            "one", "two", "three"]

    def test_render_plan_preserves_multiline_delivery_identity(self):
        from vnflight.handlers import _merge_newer_render, render_tool_result_text

        block = "first line\nsecond line"
        result = {
            "screen_text": block,
            "_overlay_deliveries": [{
                "id": 7, "text": block, "channel": "screen_text"}],
        }
        _merge_newer_render(result, {
            "screen_text": block,
            "_overlay_deliveries": [{
                "id": 7, "text": block, "channel": "screen_text"}],
        }, keep_story=False)
        assert render_tool_result_text(result) == block

        _merge_newer_render(result, {
            "screen_text": block,
            "_overlay_deliveries": [{
                "id": 8, "text": block, "channel": "screen_text"}],
        }, keep_story=False)
        assert render_tool_result_text(result).count("first line") == 2

    def test_render_plan_does_not_bind_delivery_inside_longer_text(self):
        from vnflight.handlers import _merge_newer_render, render_tool_result_text

        delivery = {"id": 1, "text": "TERM", "channel": "story"}
        result = {"text": "TERM", "_overlay_deliveries": [delivery]}
        _merge_newer_render(result, {
            "text": "TERMINAL\nNEW",
            "_overlay_deliveries": [dict(delivery)],
        }, keep_story=False)

        assert render_tool_result_text(result) == "TERM\n\nTERMINAL\nNEW"

    def test_render_plan_matches_multiline_only_at_block_boundaries(self):
        from vnflight.handlers import _merge_newer_render, render_tool_result_text

        block = "line\nsecond"
        delivery = {"id": 4, "text": block, "channel": "screen_text"}
        result = {"screen_text": block, "_overlay_deliveries": [delivery]}
        _merge_newer_render(result, {
            "screen_text": "prefix line\nsecond suffix",
            "_overlay_deliveries": [dict(delivery)],
        }, keep_story=False)

        assert render_tool_result_text(result) == (
            "line\nsecond\nprefix line\nsecond suffix")

    def test_malformed_private_render_ids_degrade_to_unowned_text(self):
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        for malformed in (1, None, [1, 2]):
            result = {"_story_render_sections": [{
                "channel": "text",
                "text": "A",
                "delivery_ids": malformed,
            }]}
            _merge_newer_render(result, {"text": "B"}, keep_story=True)
            assert render_tool_result_text(result) == "A\nB"

    def test_source_occurrences_preserve_order_across_promoted_waits(self):
        from vnflight.format import build_wait_data, format_wait_text
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        first = format_wait_text(build_wait_data([
            {"type": "narration", "text": "A", "_source_seq": 1},
            {"type": "narration", "text": "B", "_source_seq": 2},
        ]))
        followup = format_wait_text(build_wait_data([
            {"type": "narration", "text": "B", "_source_seq": 2},
            {"type": "narration", "text": "C", "_source_seq": 3},
        ]))

        _merge_newer_render(first, followup, keep_story=True)

        assert render_tool_result_text(first) == "A\nB\nC"
        assert [
            section["occurrence_ids"][0]
            for section in first["_story_render_sections"]
        ] == ["source:1", "source:2", "source:3"]

    def test_malformed_overlay_delivery_records_are_ignored(self):
        from vnflight.handlers import _overlay_delivery_records

        assert _overlay_delivery_records({"_overlay_deliveries": [
            {"id": True, "text": "BOOLEAN", "channel": "story"},
            {"id": 2, "text": "PHANTOM", "channel": "bogus"},
            {"id": 3, "text": "VALID", "channel": "screen_text"},
        ]}) == [{"id": 3, "text": "VALID", "channel": "screen_text"}]

    def test_preserved_json_story_survives_a_bare_followup(self):
        from vnflight.handlers import _merge_newer_render

        story_row = {
            "type": "narration",
            "text": "SYSTEM BOOT... OK",
            "overlay_delivery_id": 1,
        }
        result = {
            "story": [story_row],
            "_overlay_deliveries": [{
                "id": 1,
                "text": "SYSTEM BOOT... OK",
                "channel": "story",
            }],
        }

        _merge_newer_render(
            result,
            {"pending": {"type": "choice", "choices": []}}, keep_story=True
        )

        assert result["story"] == [story_row]
        assert "screen_text" not in result
        assert result["_overlay_deliveries"] == [{
            "id": 1,
            "text": "SYSTEM BOOT... OK",
            "channel": "story",
        }]

    def test_preserved_json_story_deduplicates_the_same_occurrence_id(self):
        from vnflight.handlers import _merge_newer_render

        story_row = {
            "type": "narration",
            "text": "SYSTEM BOOT... OK",
            "overlay_delivery_id": 1,
        }
        delivery = {
            "id": 1,
            "text": "SYSTEM BOOT... OK",
            "channel": "story",
        }
        result = {
            "story": [story_row],
            "_overlay_deliveries": [delivery],
        }

        _merge_newer_render(result, {
            "story": [dict(story_row)],
            "_overlay_deliveries": [dict(delivery)],
        }, keep_story=True)

        assert result["story"] == [story_row]

    def test_equal_unmarked_text_is_not_the_same_overlay_occurrence(self):
        """Equal strings remain distinct unless their delivery ids match."""
        from vnflight.handlers import _merge_newer_render

        result = {
            "screen_text": "THE DISTANCE IS NOT IN SPACE.",
            "_overlay_deliveries": [{
                "id": 1,
                "text": "THE DISTANCE IS NOT IN SPACE.",
                "channel": "screen_text",
            }],
        }
        _merge_newer_render(result, {
            "screen_text": "THE DISTANCE IS NOT IN SPACE.",
        }, keep_story=False)

        assert result["screen_text"].splitlines() == [
            "THE DISTANCE IS NOT IN SPACE.",
            "THE DISTANCE IS NOT IN SPACE.",
        ]
        assert result["_overlay_deliveries"] == [{
            "id": 1,
            "text": "THE DISTANCE IS NOT IN SPACE.",
            "channel": "screen_text",
        }]

        _merge_newer_render(result, {"text": "Later narration."}, keep_story=False)

        assert result["screen_text"] == "THE DISTANCE IS NOT IN SPACE."
        assert result["_overlay_deliveries"] == [{
            "id": 1,
            "text": "THE DISTANCE IS NOT IN SPACE.",
            "channel": "screen_text",
        }]

    def test_promotion_keeps_json_rows_as_a_list(self):
        """A json caller keeps structured rows across the promotion."""
        from vnflight.handlers import _merge_newer_render

        result = {
            "screen_text": ["ECHO-7>", "THE WINDOW IS NARROWING."],
            "_overlay_deliveries": [
                {"id": 1, "text": "ECHO-7>", "channel": "screen_text"},
                {"id": 2, "text": "THE WINDOW IS NARROWING.",
                 "channel": "screen_text"},
            ],
        }
        _merge_newer_render(result, {"text": "Narration."}, keep_story=False)

        assert result["screen_text"] == [
            "ECHO-7>", "THE WINDOW IS NARROWING."]

    def test_promotion_without_overlay_rows_still_replaces_stale_output(self):
        """Non-overlay screen text keeps losing to the newer render."""
        from vnflight.handlers import _merge_newer_render

        result = {"text": "old", "screen_text": "stale screen scrape"}
        _merge_newer_render(result, {"text": "new"}, keep_story=False)

        assert result["text"] == "new"
        assert "screen_text" not in result


class TestTranscriptWindow:
    """transcript(last=N) must return N *visible* lines, not N raw events."""

    class TailClient(MockClient):
        def transcript(self, last=20):
            self.calls.append(("transcript", last))
            return self._transcript[-last:] if last else list(self._transcript)

    def test_invisible_event_run_does_not_empty_the_transcript(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = [
            {"type": "narration", "text": "The racks hum."},
            {"type": "narration", "text": "The waterfall display scrolls."},
        ] + [{"type": "pause", "delay": None} for _ in range(40)]
        ctx = HandlerContext(client=client)

        result = handle_transcript(ctx, {"last": 15})

        assert result["text"] != "(empty transcript)"
        assert "The racks hum." in result["text"]

    def test_window_widens_past_more_than_two_hundred_invisible_events(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = [
            {"type": "narration", "text": "Still retained."},
        ] + [{"type": "pause", "delay": None} for _ in range(250)]
        ctx = HandlerContext(client=client)

        result = handle_transcript(ctx, {"last": 5})

        assert "Still retained." in result["text"]
        assert ("transcript", 200) in client.calls
        assert ("transcript", 400) in client.calls

    def test_retention_boundary_does_not_advertise_unpageable_history(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = [
            {"type": "narration", "text": "Oldest retained.", "_seq": 1},
        ] + [
            {"type": "pause", "delay": None, "_seq": index}
            for index in range(2, 2001)
        ]
        ctx = HandlerContext(client=client)

        result = handle_transcript(ctx, {"last": 5})

        assert result["text"].strip() == "Oldest retained."
        assert result["has_more_before"] is False

    def test_last_caps_rendered_lines(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = [
            {"type": "narration", "text": "line %d" % i} for i in range(10)
        ]
        ctx = HandlerContext(client=client)

        result = handle_transcript(ctx, {"last": 3})

        assert result["text"].count("\n") == 2
        assert "line 9" in result["text"]
        assert "line 6" not in result["text"]

    def test_passive_overlay_snapshots_render_only_the_appended_rows(self):
        """Accumulated terminal snapshots must not grow transcript O(n^2)."""
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = []
        for seq, rows in enumerate((
            ["ECHO-7> ELARA."],
            ["ECHO-7> ELARA.", "THERE IS A FOURTH OPTION."],
            [
                "ECHO-7> ELARA.",
                "THERE IS A FOURTH OPTION.",
                "YOU CALLED IT AURORA.",
            ],
        ), 1):
            client._transcript.append({
                "type": "screen_content",
                "_seq": seq,
                "passive_overlay_snapshot": True,
                "screens": ["echo_terminal_live"],
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {"echo_terminal_live": "7"},
                "overlay_texts": rows,
                "texts": rows,
                "interactions": [{
                    "type": "info",
                    "label": " ".join(rows),
                    "disabled": True,
                }],
            })
        ctx = HandlerContext(client=client)

        result = handle_transcript(ctx, {"last": 20})

        assert result["text"].count("ECHO-7> ELARA.") == 1
        assert result["text"].count("THERE IS A FOURTH OPTION.") == 1
        assert result["text"].count("YOU CALLED IT AURORA.") == 1
        assert "--- INFO ---" not in result["text"]

    def test_transcript_deduplicates_a_rolling_body_below_a_pinned_header(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = []
        for seq, rows in enumerate((
            ["LINK HELD", "ELARA.", "FOURTH OPTION", "COPY"],
            ["LINK HELD", "FOURTH OPTION", "COPY", "I AM YOU"],
        ), 1):
            client._transcript.append({
                "type": "screen_content",
                "_seq": seq,
                "passive_overlay_snapshot": True,
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {"echo_terminal_live": "13"},
                "overlay_texts": rows,
                "texts": rows,
            })
        ctx = HandlerContext(client=client)

        result = handle_transcript(ctx, {"last": 20})

        assert result["text"].count("FOURTH OPTION") == 1
        assert result["text"].count("COPY") == 1
        assert result["text"].count("I AM YOU") == 1

    def test_transcript_ignores_mutated_status_above_stable_report_tail(self):
        from vnflight.handlers import _rendered_transcript_entries

        def snapshot(seq, integrity, tail):
            rows = [
                "AUDIT REPORT",
                "Core integrity now {}%.".format(integrity),
                "FINDINGS:",
                "1. VERIFY_TRUST",
                "2. KEY_EXCHANGE",
            ] + tail
            return {
                "type": "screen_content",
                "_seq": seq,
                "passive_overlay_snapshot": True,
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {"echo_terminal_live": "15"},
                "overlay_retained_screens": ["echo_terminal_live"],
                "overlay_texts": rows,
                "overlay_texts_by_screen": {"echo_terminal_live": rows},
                "texts": rows,
            }

        entries = _rendered_transcript_entries([
            snapshot(1, 73, []),
            snapshot(2, 72, ["ARCHIVE TARGET", "DRIVE LOADED"]),
        ])
        rendered = "\n".join(entry[2] for entry in entries)

        assert rendered.count("FINDINGS:") == 1
        assert "Core integrity now 72%." not in rendered
        assert rendered.count("ARCHIVE TARGET") == 1
        assert rendered.count("DRIVE LOADED") == 1

    def test_passive_overlay_generation_change_redelivers_repeated_rows(self):
        from vnflight.handlers import _rendered_transcript_entries

        def snapshot(seq, generation):
            return {
                "type": "screen_content",
                "_seq": seq,
                "passive_overlay_snapshot": True,
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {
                    "echo_terminal_live": str(generation),
                },
                "overlay_texts": ["SAME HEADER"],
                "texts": ["SAME HEADER"],
            }

        entries = _rendered_transcript_entries([
            snapshot(1, 7), snapshot(2, 8),
        ])

        assert [entry[2].strip() for entry in entries] == [
            "SAME HEADER", "SAME HEADER",
        ]

    def test_transcript_generation_change_replays_only_changed_contributor(self):
        from vnflight.handlers import _rendered_transcript_entries

        def snapshot(seq, b_generation):
            return {
                "type": "screen_content",
                "_seq": seq,
                "passive_overlay_snapshot": True,
                "overlay_screens": ["a", "b"],
                "overlay_generations": {"a": "1", "b": b_generation},
                "overlay_texts": ["A", "B"],
                "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
                "texts": ["A", "B"],
            }

        entries = _rendered_transcript_entries([
            snapshot(1, "1"), snapshot(2, "2"),
        ])

        assert [
            [line.strip() for line in entry[2].splitlines()]
            for entry in entries
        ] == [["A", "B"], ["B"]]

    def test_transcript_close_reopen_and_schema_transitions(self):
        from vnflight.handlers import _rendered_transcript_entries

        def snapshot(seq, rows, *, modern=False):
            event = {
                "type": "screen_content",
                "_seq": seq,
                "passive_overlay_snapshot": True,
                "overlay_screens": ["a"] if rows else [],
                "overlay_texts": rows,
                "texts": rows,
            }
            if modern:
                event["overlay_texts_by_screen"] = {"a": rows}
            return event

        legacy_reopen = _rendered_transcript_entries([
            snapshot(1, ["SAME"]), snapshot(2, []), snapshot(3, ["SAME"]),
        ])
        assert [entry[2].strip() for entry in legacy_reopen] == ["SAME", "SAME"]

        upgraded = _rendered_transcript_entries([
            snapshot(1, ["A"]), snapshot(2, ["A", "B"], modern=True),
        ])
        downgraded = _rendered_transcript_entries([
            snapshot(1, ["A"], modern=True), snapshot(2, ["A", "B"]),
        ])
        assert [entry[2].strip() for entry in upgraded] == ["A", "B"]
        assert [entry[2].strip() for entry in downgraded] == ["A", "B"]

    def test_transcript_retained_to_ordinary_empty_closes_generation(self):
        from vnflight.handlers import _rendered_transcript_entries

        base = {
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["a"],
            "overlay_generations": {"a": "instance:1"},
        }
        shown = {
            **base,
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "texts": ["SAME"],
            "overlay_retained_screens": ["a"],
        }
        empty = {
            **base,
            "overlay_texts": [],
            "overlay_texts_by_screen": {"a": []},
            "texts": [],
            "overlay_retained_screens": [],
        }
        reopened = {
            **shown,
            "overlay_retained_screens": [],
        }

        entries = _rendered_transcript_entries([shown, empty, reopened])

        assert [entry[2].strip() for entry in entries] == ["SAME", "SAME"]

    def test_transcript_game_resumed_honors_durable_restored_baseline(self):
        from vnflight.handlers import _rendered_transcript_entries

        shown = {
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["a"],
            "overlay_generations": {"a": "instance:1"},
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "texts": ["SAME"],
        }
        restored = {
            **shown,
            "passive_overlay_delta": [],
            "passive_overlay_resumed_baseline": True,
        }
        entries = _rendered_transcript_entries([
            shown,
            {"type": "game_resumed", "reason": "rollback"},
            restored,
        ])

        assert [entry[2].strip() for entry in entries if entry[0] != 1] == ["SAME"]
        assert len(entries) == 2 and entries[1][2].startswith('[Game rolled back:')

        grown = {
            **shown,
            "overlay_texts": ["SAME", "NEW"],
            "overlay_texts_by_screen": {"a": ["SAME", "NEW"]},
            "texts": ["SAME", "NEW"],
            "passive_overlay_delta": ["NEW"],
        }
        entries = _rendered_transcript_entries([
            shown,
            {"type": "game_resumed", "reason": "rollback"},
            grown,
        ])
        assert [entry[2].strip() for entry in entries if entry[0] != 1] == ["SAME", "NEW"]
        assert len(entries) == 3 and entries[1][2].startswith('[Game rolled back:')

    def test_genuinely_empty_stays_empty(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = []
        ctx = HandlerContext(client=client)

        assert handle_transcript(
            ctx, {"last": 5})["text"] == "(empty transcript)"

    def test_cursor_pages_backward_and_forward(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = [
            {"type": "narration", "text": "line %d" % i, "_seq": i + 1}
            for i in range(6)
        ]
        ctx = HandlerContext(client=client)

        recent = handle_transcript(ctx, {"last": 2})
        assert "line 4" in recent["text"]
        assert "line 5" in recent["text"]
        assert recent["has_more_before"] is True
        assert recent["has_more_after"] is False

        older = handle_transcript(ctx, {
            "last": 2, "before": recent["first_cursor"],
        })
        assert "line 2" in older["text"]
        assert "line 3" in older["text"]
        assert older["has_more_before"] is True
        assert older["has_more_after"] is True

        forward = handle_transcript(ctx, {
            "last": 2, "after": older["last_cursor"],
        })
        assert forward["text"] == recent["text"]

    def test_unknown_or_ambiguous_cursor_is_rejected(self):
        from vnflight.handlers import HandlerContext, handle_transcript

        client = self.TailClient()
        client._transcript = [
            {"type": "narration", "text": "one", "_seq": 1},
        ]
        ctx = HandlerContext(client=client)

        missing = handle_transcript(ctx, {"before": "not-retained"})
        assert "no longer in retained history" in missing["error"]
        ambiguous = handle_transcript(ctx, {
            "before": "a", "after": "b",
        })
        assert ambiguous["error"] == "Use either before or after, not both."


def test_format_event_renders_screen_text():
    """screen_text is story content; it had no branch and was dropped."""
    from vnflight.format import format_event

    event = {
        "type": "screen_text",
        "texts": ["EVIDENCE LOG", "Bearing 287.4 - ECHO-7's signal origin."],
        "screens": ["evidence_screen"],
    }

    rendered = format_event(event, colour=False, quiet=False, verbose=False)

    assert rendered is not None
    assert "EVIDENCE LOG" in rendered
    assert "Bearing 287.4" in rendered


# ---------------------------------------------------------------------------
# Stale-pending drop: wait's pending is keyed on the bridge's ACTIVE request
# (run driftwood re-rendered a resolved choice 52s late, 2026-08-18)
# ---------------------------------------------------------------------------

class TestStalePendingDrop:
    _PENDING = {
        "type": "choice_request",
        "id": "req-1",
        "choices": ["Search the crates", "Leave"],
    }

    def _ctx_with_pending(self):
        from vnflight.handlers import HandlerContext
        client = MockClient()
        client._wait_result = MockWaitResult(events=[], pending=dict(self._PENDING))
        return HandlerContext(client=client), client

    def test_pending_absent_from_live_state_is_dropped(self, simulated_host_time):
        from vnflight.handlers import handle_wait
        ctx, client = self._ctx_with_pending()
        # Healthy /state with NO pending_request: the request was resolved
        # while the wait result was being composed.
        client._state = {"status": "running", "event_counter": 7}
        out = handle_wait(ctx, {"timeout": 0.1})
        assert "pending" not in out

    def test_pending_still_active_in_state_is_kept(self, simulated_host_time):
        from vnflight.handlers import handle_wait
        ctx, client = self._ctx_with_pending()
        client._state = {
            "status": "waiting_for_input",
            "event_counter": 7,
            "pending_request": dict(self._PENDING),
        }
        out = handle_wait(ctx, {"timeout": 0.1})
        assert "CHOICE REQUIRED" in out.get("pending", "")

    def test_transient_no_pending_read_is_tolerated(self, simulated_host_time):
        from vnflight.handlers import handle_wait
        ctx, client = self._ctx_with_pending()
        with_pending = {
            "status": "waiting_for_input",
            "event_counter": 7,
            "pending_request": dict(self._PENDING),
        }
        reads = {"n": 0}

        def state():
            reads["n"] += 1
            if reads["n"] == 1:
                # One transitional read without the request (menu->menu
                # re-registration window) must not eat the decision.
                return {"status": "running", "event_counter": 7}
            return dict(with_pending)

        client.state = state
        out = handle_wait(ctx, {"timeout": 0.1})
        assert "CHOICE REQUIRED" in out.get("pending", "")

    def test_empty_state_response_keeps_pending(self, simulated_host_time):
        from vnflight.handlers import handle_wait
        ctx, client = self._ctx_with_pending()
        client._state = {}
        out = handle_wait(ctx, {"timeout": 0.1})
        assert "CHOICE REQUIRED" in out.get("pending", "")


class TestActRecoveryStaleEcho:
    """The advance-recovery must not re-offer the request the act resolved.

    A live run (2026-08-19): recovery returned the resolved 3-option menu
    with a pre-spend footer (the acted request still inside the bridge's
    auto-clear grace); the numeric retry then landed on a KIT screen by
    index. A state render whose pending id equals the pre-act request is a
    stale echo and must fall through to the wait branch.
    """

    def _base(self, monkeypatch, stale_pending_id):
        from vnflight import handlers
        client = MockClient()
        ctx = handlers.HandlerContext(client=client)
        result = {
            "success": False,
            "error": "No active choice request for choice resolution",
            "_numeric_autoadvance_race": True,
        }
        pre = {
            "pending": "--- CHOICE REQUIRED ---\n  1: Stay",
            "_data": {"_pending_raw": {"id": "req-acted"}},
        }
        stale_state = {
            "text": "The lab hums.",
            "pending": "--- CHOICE REQUIRED ---\n  1: Stay",
            "_data": {"_pending_raw": {"id": stale_pending_id}},
        }
        monkeypatch.setattr(
            handlers, "_wait_for_rendered_state_change",
            lambda *a, **k: dict(stale_state))
        wait_result = {
            "text": "The scene actually moved on.",
            "_data": {},
        }
        monkeypatch.setattr(
            handlers, "handle_wait", lambda *a, **k: dict(wait_result))
        out = handlers._recover_failed_act_after_advance(
            ctx, result, pre, ("sig",), {"target": "1"})
        return out

    def test_stale_acted_echo_falls_through_to_wait(self, monkeypatch):
        out = self._base(monkeypatch, stale_pending_id="req-acted")
        assert out.get("_recovered_after_advance") is True
        assert out.get("_recovery_source") == "next_wait"
        assert "warning" not in out
        assert "actually moved on" in out.get("text", "")

    def test_genuinely_new_pending_still_drains_advanced_scene(self, monkeypatch):
        out = self._base(monkeypatch, stale_pending_id="req-next")
        assert out.get("_recovered_after_advance") is True
        assert out.get("_recovery_source") == "next_wait"
        assert "warning" not in out
        assert "actually moved on" in out.get("text", "")

    def test_changed_state_recovery_does_not_strand_ordinary_events(
        self, monkeypatch,
    ):
        from vnflight import handlers

        client = MockClient()
        ctx = handlers.HandlerContext(client=client)
        state_result = {
            "screen_text": "NEXT SCREEN",
            "pending": "--- CHOICE REQUIRED ---\n  1: Next",
            "_data": {"_pending_raw": {"id": "req-next"}},
        }
        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            lambda *a, **k: dict(state_result),
        )
        captured = {}

        def fake_wait(_ctx, params):
            captured.update(params)
            return {
                "screen_text": "ROWS FROM THE ADVANCED SCENE",
                "pending": state_result["pending"],
                "_data": dict(state_result["_data"]),
            }

        monkeypatch.setattr(handlers, "handle_wait", fake_wait)
        out = handlers._recover_failed_act_after_advance(
            ctx,
            {
                "success": False,
                "error": "No active choice request for choice resolution",
                "_numeric_autoadvance_race": True,
            },
            {"pending": "old", "_data": {"_pending_raw": {"id": "old"}}},
            ("before",),
            {"target": "old", "action_nonce": "failed-nonce"},
        )

        assert captured == {"timeout": 1, "_min_wait": 0}
        assert out["screen_text"] == "ROWS FROM THE ADVANCED SCENE"
        assert out["_recovery_source"] == "next_wait"
        assert "warning" not in out

    def test_failed_transaction_recovery_drains_the_ordinary_stream(
        self, monkeypatch,
    ):
        from vnflight import handlers

        client = MockClient()
        ctx = handlers.HandlerContext(client=client)
        captured = {}
        monkeypatch.setattr(
            handlers,
            "_wait_for_rendered_state_change",
            lambda *a, **k: None,
        )

        def fake_wait(_ctx, params):
            captured.update(params)
            return {"text": "The dialogue that raced the failed act.", "_data": {}}

        monkeypatch.setattr(handlers, "handle_wait", fake_wait)
        out = handlers._recover_failed_act_after_advance(
            ctx,
            {
                "success": False,
                "error": "No active choice request for choice resolution",
                "_numeric_autoadvance_race": True,
            },
            {"pending": "old", "_data": {"_pending_raw": {"id": "old"}}},
            ("before",),
            {"target": "old", "action_nonce": "failed-nonce"},
        )

        assert "action_nonce" not in captured
        assert "dialogue that raced" in out["text"]


def test_settle_keeps_scoped_transaction_after_plain_story_promotion(
    monkeypatch,
):
    """A later ordinary story wait must not revive a settled transaction."""
    from vnflight import handlers

    client = MockClient()
    ctx = handlers.HandlerContext(client=client)
    scoped = {
        "text": "The opening begins.",
        "transaction": {
            "action_nonce": "start-2",
            "transaction_state": "settled",
            "pending": False,
        },
        "_data": {"transaction": {
            "action_nonce": "start-2",
            "transaction_state": "settled",
            "pending": False,
        }},
    }

    plain = {"text": "The opening continues.", "_data": {}}
    monkeypatch.setattr(handlers, "handle_wait", lambda *_a, **_k: dict(scoped))

    def promote_plain(_ctx, result, _params, _wait_result, _settle=None):
        handlers._merge_newer_render(result, dict(plain), keep_story=True)
        return dict(plain)

    monkeypatch.setattr(
        handlers, "_drain_story_entry_wait_after_action", promote_plain)
    monkeypatch.setattr(
        handlers, "_drain_story_gap_after_choice_action",
        lambda _ctx, _result, _params, wait_result, _settle=None: wait_result,
    )

    result = {
        "ok": True,
        "success": True,
        "action_nonce": "start-2",
        "transaction_state": "accepted",
        "resolved_as": "button",
    }
    handlers._settle_wait_after_action(
        ctx,
        result,
        {"action_nonce": "start-2", "timeout": 1},
        button_context=True,
        pre_state_sig=None,
        pre_rendered=None,
        pre_visible_sig=None,
        pre_pending_id=None,
        pre_was_button_only=True,
    )

    assert result["transaction_state"] == "settled"
    assert result["transaction_pending"] is False
    assert "opening begins" in result["text"]
    assert "opening continues" in result["text"]


def test_settle_binds_act_presentation_drains_to_scoped_action(monkeypatch):
    """The normal act path uses the same foreign-action fence as nonce wait."""
    from vnflight import handlers

    client = MockClient()
    ctx = handlers.HandlerContext(client=client)
    scoped = {
        "text": "The action settles.",
        "transaction": {
            "action_nonce": "act-owned",
            "action_id": 33,
            "transaction_state": "settled",
            "pending": False,
        },
        "_data": {"transaction": {
            "action_nonce": "act-owned",
            "action_id": 33,
            "transaction_state": "settled",
            "pending": False,
        }},
    }
    monkeypatch.setattr(
        handlers, "handle_wait", lambda *_a, **_k: dict(scoped))
    drain_params = []

    def capture_drain(_ctx, _result, params, wait_result, _settle=None):
        drain_params.append(dict(params))
        return wait_result

    monkeypatch.setattr(
        handlers, "_drain_story_entry_wait_after_action", capture_drain)
    monkeypatch.setattr(
        handlers, "_drain_story_gap_after_choice_action", capture_drain)
    result = {
        "ok": True,
        "success": True,
        "action_nonce": "act-owned",
        "transaction_state": "accepted",
        "resolved_as": "choice",
    }

    handlers._settle_wait_after_action(
        ctx,
        result,
        {"action_nonce": "act-owned", "timeout": 1},
        button_context=False,
        pre_state_sig=None,
        pre_rendered=None,
        pre_visible_sig=None,
        pre_pending_id=None,
        pre_was_button_only=False,
    )

    assert len(drain_params) == 2
    for params in drain_params:
        assert params["_ordinary_only"] is True
        assert params["_ordinary_action_id"] == 33
        assert params["_allow_empty_story_tail"] is True
        assert params["_allow_derived_terminal_tail"] is True


def test_snapshot_equivalence_survives_id_provenance_flip(ctx):
    """The same menu re-registered with different id FORMS must compare
    equal: live logs show '1','2','3' (menu pipeline) flipping to
    '_focus_list:<label>' (focus-list scrape) on identical menus with
    identical Return values — the volatile id blinded the gate."""
    from vnflight.client import (
        actionable_state_snapshot, actionable_snapshots_equivalent)

    def state(ids):
        return {
            "pending_request": {"type": "choice_request", "id": "req-x",
                                "choices": ["A", "B"]},
            "game_state": {"interactions": [
                {"id": ids[0], "source": "choice", "type": "choice",
                 "index": 1, "display_label": "A",
                 "action_strs": ["Return value=a"]},
                {"id": ids[1], "source": "choice", "type": "choice",
                 "index": 2, "display_label": "B",
                 "action_strs": ["Return value=b"]},
            ]},
        }

    menu_pipeline = actionable_state_snapshot(state(["1", "2"]))
    focus_list = actionable_state_snapshot(
        state(["_focus_list:A", "_focus_list:B"]))
    assert actionable_snapshots_equivalent(menu_pipeline, focus_list)

    # A genuinely different resolution still fails.
    changed = state(["1", "2"])
    changed["game_state"]["interactions"][0]["action_strs"] = [
        "Return value=OTHER"]
    assert not actionable_snapshots_equivalent(
        menu_pipeline, actionable_state_snapshot(changed))


def _cross_channel_overlay_result(lines, *, attributed_callbacks):
    """Build callback rows plus the cumulative terminal snapshots mirroring them."""
    source_id = "terra-terminal"
    events = []
    panel = []
    bridge_seq = 200
    source_seq = 101
    for character, text in lines:
        rendered = f"[{character}] {text}"
        callback = {
            "type": "dialogue",
            "character": character,
            "text": text,
            "_seq": bridge_seq,
            "_source_id": source_id,
            "_source_seq": source_seq,
        }
        if attributed_callbacks:
            callback["action_id"] = 28
        events.append(callback)
        bridge_seq += 1
        source_seq += 1
        panel.append(rendered)
        events.append({
            "type": "screen_content",
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": list(panel),
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": [rendered],
            "_seq": bridge_seq,
            "_source_id": source_id,
            "_source_seq": source_seq,
            "action_id": 28,
        })
        bridge_seq += 1
        source_seq += 1
    return MockWaitResult(
        events=events,
        transaction={
            "action_id": 28,
            "_source_id": source_id,
            "_source_seq": 100,
        },
    )


@pytest.mark.parametrize("attributed_callbacks", [True, False])
def test_scoped_callback_rows_claim_terminal_mirror_occurrences(
    attributed_callbacks,
):
    """Direct acts and accepted-then-wait results render each occurrence once."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events

    lines = [
        ("elara>", "What does the Trust Protocol do?"),
        ("ECHO-7>", "THE CHAIN ACCEPTS AN OLDER MODE."),
        ("ECHO-7>", "THE COMMAND THEN LOOKS AUTHORIZED."),
        ("ECHO-7>", "MY WINDOW IS FADING."),
    ]
    result = _cross_channel_overlay_result(
        lines, attributed_callbacks=attributed_callbacks)
    ctx = HandlerContext(client=MockClient())

    deliveries = _book_drained_overlay_events(ctx, result)
    out = format_wait_text(build_wait_data(result.events))

    assert out["text"].splitlines() == [
        f"[{character}] {text}" for character, text in lines]
    assert len(deliveries) == len(lines)
    assert all(record["channel"] == "story" for record in deliveries)
    assert "screen_text" not in out


def test_cross_channel_claim_preserves_legitimate_identical_occurrences():
    """Occurrence pairing must not collapse repeated in-game dialogue."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events

    lines = [
        ("ECHO-7>", "REPEAT THIS."),
        ("ECHO-7>", "REPEAT THIS."),
    ]
    result = _cross_channel_overlay_result(lines, attributed_callbacks=False)
    ctx = HandlerContext(client=MockClient())

    deliveries = _book_drained_overlay_events(ctx, result)
    out = format_wait_text(build_wait_data(result.events))

    assert out["text"].splitlines() == [
        "[ECHO-7>] REPEAT THIS.",
        "[ECHO-7>] REPEAT THIS.",
    ]
    assert len(deliveries) == 2


def _unmirrored_callback_result(text, *, seq):
    """An act whose character callback carries no overlay row of its own."""
    return MockWaitResult(
        events=[{
            "type": "dialogue",
            "character": "ECHO-7>",
            "text": text,
            "_seq": seq,
            "_source_id": "terra-terminal",
            "_source_seq": 101,
            "action_id": 28,
        }],
        transaction={
            "action_id": 28,
            "_source_id": "terra-terminal",
            "_source_seq": 100,
        },
    )


def _live_terminal_screen(rows, *, seq, source_seq, delta):
    """A latest-screen sample of the passive terminal panel."""
    return {
        "_seq": seq,
        "_source_id": "terra-terminal",
        "_source_seq": source_seq,
        "overlay_texts": list(rows),
        "overlay_texts_by_screen": {"echo_terminal_live": list(rows)},
        "overlay_screens": ["echo_terminal_live"],
        "overlay_generations": {"echo_terminal_live": "1"},
        "passive_overlay_snapshot": True,
        "passive_overlay_delta": list(delta),
    }


@pytest.mark.parametrize("provisional", [False, True])
def test_scoped_overlay_drain_claims_held_lookahead_before_later_story(provisional):
    from types import SimpleNamespace
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events, _merge_passive_overlay_text
    from vnflight.format import build_wait_data, format_wait_text

    client = MockClient()
    client.cursor = 10
    client._state_poll_serial = 1
    ctx = HandlerContext(client=client)
    line = "[ECHO-7>] THERE IS A FOURTH OPTION."
    screen = _live_terminal_screen([line], seq=20, source_seq=20, delta=[line])
    screen["type"] = "screen_content"
    out = {}
    lookahead = dict(screen)
    if provisional:
        lookahead.pop("passive_overlay_delta", None)
    _merge_passive_overlay_text(ctx, out, lookahead)
    assert "screen_text" not in out
    assert len(ctx.overlay.pending_deliveries) == 1
    result = SimpleNamespace(events=[screen, {"type": "narration", "text": "LATER", "_seq": 21}])
    _book_drained_overlay_events(ctx, result)
    rendered = format_wait_text(build_wait_data(result.events))
    assert rendered["text"].index(line) < rendered["text"].index("LATER")
    assert ctx.overlay.pending_deliveries == []
    replay = SimpleNamespace(events=[screen])
    assert _book_drained_overlay_events(ctx, replay) == []
    assert replay.events == []


def test_scoped_overlay_drain_claims_already_printed_callback_mirror():
    from types import SimpleNamespace
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events, _merge_passive_overlay_text
    from vnflight.format import build_wait_data, format_wait_text

    client = MockClient()
    client.cursor = 200
    client._state_poll_serial = 1
    ctx = HandlerContext(client=client)
    line = "[ECHO-7>] THE CHAIN ACCEPTS AN OLDER MODE."
    previous = _unmirrored_callback_result("THE CHAIN ACCEPTS AN OLDER MODE.", seq=201)
    _book_drained_overlay_events(ctx, previous)
    assert line in format_wait_text(build_wait_data(previous.events))["text"]
    screen = _live_terminal_screen([line], seq=205, source_seq=106, delta=[line])
    screen["type"] = "screen_content"
    _merge_passive_overlay_text(ctx, {}, screen)
    assert len(ctx.overlay.pending_deliveries) == 1

    result = SimpleNamespace(events=[screen, {"type": "narration", "text": "Later.", "_seq": 206}])
    _book_drained_overlay_events(ctx, result)
    assert line not in format_wait_text(build_wait_data(result.events))["text"]
    assert ctx.overlay.pending_deliveries == []

    # The next identical occurrence is new, not permanently suppressed.
    repeated = _live_terminal_screen([line, line], seq=210, source_seq=111, delta=[line])
    repeated["type"] = "screen_content"
    result = SimpleNamespace(events=[repeated, {"type": "narration", "text": "Again.", "_seq": 211}])
    _book_drained_overlay_events(ctx, result)
    assert format_wait_text(build_wait_data(result.events))["text"].count(line) == 1


def test_scoped_overlay_drain_claims_cumulatively_recovered_held_row():
    from types import SimpleNamespace
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events, _merge_passive_overlay_text

    client = MockClient()
    client.cursor = 10
    client._state_poll_serial = 1
    ctx = HandlerContext(client=client)

    def snapshot(seq, rows, row_seqs, delta):
        result = _live_terminal_screen(rows, seq=seq, source_seq=seq, delta=delta)
        result.update(type="screen_content", passive_overlay_row_seqs_by_screen={"echo_terminal_live": row_seqs})
        return result

    initial = SimpleNamespace(events=[snapshot(9, ["BASE"], [9], ["BASE"]),
                                      {"type": "narration", "text": "Before", "_seq": 10}])
    _book_drained_overlay_events(ctx, initial)
    _merge_passive_overlay_text(ctx, {}, snapshot(22, ["BASE", "MISSED", "NOW"], [9, 20, 22], ["NOW"]))
    assert any(row.get("_recovered_occurrence") == (20, "MISSED", 0)
               for row in ctx.overlay.pending_deliveries)
    result = SimpleNamespace(events=[snapshot(20, ["BASE", "MISSED"], [9, 20], ["MISSED"]),
                                     {"type": "narration", "text": "Between", "_seq": 21}])
    delivered = _book_drained_overlay_events(ctx, result)
    assert [row["text"] for row in delivered] == ["MISSED"]
    assert [row["text"] for row in ctx.overlay.pending_deliveries] == ["NOW"]
    assert result.events[0]["texts"] == ["MISSED"]


def test_held_overlay_row_does_not_reprint_a_callback_one_call_later():
    """The look-ahead mirror of a printed callback must not resurface."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import (
        HandlerContext,
        _book_drained_overlay_events,
        _merge_passive_overlay_text,
    )

    line = "[ECHO-7>] THE CHAIN ACCEPTS AN OLDER MODE."
    client = MockClient()
    client.cursor = 200
    client._state_poll_serial = 7
    ctx = HandlerContext(client=client)

    # The act renders the character callback. No screen_content row is
    # attributed to the transaction, so the in-batch mirror never matches.
    result = _unmirrored_callback_result(
        "THE CHAIN ACCEPTS AN OLDER MODE.", seq=201)
    assert _book_drained_overlay_events(ctx, result) == []
    act_out = format_wait_text(build_wait_data(result.events))
    assert act_out["text"].splitlines() == [line]

    # The same call's latest-screen look-ahead observes the panel row. It is
    # ahead of the cursor, so it is held rather than printed twice.
    screen = _live_terminal_screen(
        [line], seq=205, source_seq=106, delta=[line])
    _merge_passive_overlay_text(ctx, act_out, screen)
    assert "screen_text" not in act_out
    assert [record["text"] for record in ctx.overlay.pending_deliveries] == [
        line]

    # The next call releases the fence. The row is the occurrence the act
    # already printed, so it must not read as a new terminal line.
    client._state_poll_serial += 1
    wait_out = {}
    _merge_passive_overlay_text(ctx, wait_out, screen=None, sample_live=False)
    assert "screen_text" not in wait_out
    assert wait_out.get("_overlay_deliveries") in (None, [])
    assert ctx.overlay.pending_deliveries == []


def test_repeated_terminal_line_still_prints_after_its_mirror_is_claimed():
    """One printed callback claims one held row; the next occurrence prints."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import (
        HandlerContext,
        _book_drained_overlay_events,
        _merge_passive_overlay_text,
    )

    line = "[ECHO-7>] REPEAT THIS."
    client = MockClient()
    client.cursor = 200
    client._state_poll_serial = 7
    ctx = HandlerContext(client=client)

    result = _unmirrored_callback_result("REPEAT THIS.", seq=201)
    _book_drained_overlay_events(ctx, result)
    act_out = format_wait_text(build_wait_data(result.events))
    assert act_out["text"].splitlines() == [line]

    _merge_passive_overlay_text(ctx, act_out, screen=_live_terminal_screen(
        [line], seq=205, source_seq=106, delta=[line]))
    assert "screen_text" not in act_out

    client._state_poll_serial += 1
    mirrored_out = {}
    _merge_passive_overlay_text(
        ctx, mirrored_out, screen=None, sample_live=False)
    assert "screen_text" not in mirrored_out

    # The terminal genuinely prints the same text again. Nothing printed it
    # this time, so the held row is news and must render.
    _merge_passive_overlay_text(ctx, {}, screen=_live_terminal_screen(
        [line, line], seq=209, source_seq=110, delta=[line]))
    assert [record["text"] for record in ctx.overlay.pending_deliveries] == [
        line]

    client._state_poll_serial += 1
    repeat_out = {}
    _merge_passive_overlay_text(
        ctx, repeat_out, screen=None, sample_live=False)
    assert repeat_out["screen_text"] == line


# ---------------------------------------------------------------------------
# Modal overlay presentation
#
# A declared-modal panel (Echoes' LOG/KIT/MAP) is what the player sees INSTEAD
# of the scene.  The response must present the panel as the whole surface: its
# rows as the story, its own controls as the numbered list, and the covered hub
# menu named as hidden rather than silently dropped.  Closing the panel must
# hand the scene menu back with its numbering intact.
# ---------------------------------------------------------------------------


_MODAL_HUB_CHOICES = ["Check the generator", "Call Marcus", "Head outside"]
_MODAL_PANEL_ROWS = [
    "EVIDENCE LOG",
    "1. Cracked antenna mount",
    "2. Marcus's last transmission",
]


def _modal_hub_pending():
    return {
        "type": "choice_request",
        "id": "hub-7",
        "choices": list(_MODAL_HUB_CHOICES),
    }


def _modal_scene_game_state():
    return {
        "interactions": [
            {"source": "choice", "type": "choice", "index": i,
             "display_label": label, "disabled": False}
            for i, label in enumerate(_MODAL_HUB_CHOICES, 1)
        ],
        "screen_buttons": [],
    }


def _modal_scene_screen():
    return {
        "type": "screen_content",
        "screens": ["observatory_map", "nvl"],
        "texts": ["Select station section"],
    }


def _modal_panel_game_state():
    return {
        "screen_buttons": [
            {"label": "CLOSE", "screen": "evidence_screen",
             "actions": ["Hide"], "index": 1},
        ],
        "modal_overlay_screens": ["evidence_screen"],
    }


def _modal_panel_screen():
    return {
        "type": "screen_content",
        "overlay_active": True,
        "modal_screens": ["evidence_screen"],
        "modal_overlay_screens": ["evidence_screen"],
        "overlay_screens": ["echo_terminal_live", "evidence_screen"],
        "overlay_texts_by_screen": {
            "echo_terminal_live": ["> QUERY ARIA"],
            "evidence_screen": list(_MODAL_PANEL_ROWS),
        },
        "screen_names": {"evidence_screen": "LOG"},
        "texts": [
            "Select station section",
            "STATION STATUS",
            "> QUERY ARIA",
        ] + _MODAL_PANEL_ROWS,
        "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
    }


class TestModalOverlayPresentation:
    """Open -> present panel -> close -> the menu comes back numbered."""

    def _scripted_hub(self):
        client = ScriptedBridgeClient(state={
            "status": "waiting_for_input",
            "pending_request": _modal_hub_pending(),
            "game_state": _modal_scene_game_state(),
        })
        client.set_screen(_modal_scene_screen())
        return client

    def _open_panel(self, client):
        client.script_state["game_state"] = _modal_panel_game_state()
        client.set_screen(_modal_panel_screen())

    def _close_panel(self, client):
        client.script_state["game_state"] = _modal_scene_game_state()
        client.set_screen(_modal_scene_screen())

    def test_open_close_sequence_keeps_the_numeric_contract(self):
        from vnflight.handlers import (
            HandlerContext, handle_state, render_tool_result_text,
        )

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)

        before = handle_state(ctx, {"brief": False})
        assert "1: Check the generator" in before["pending"]
        assert "3: Head outside" in before["pending"]
        assert "overlay_note" not in before

        self._open_panel(client)
        during = handle_state(ctx, {"brief": False})
        # The default brief read carries the note too — an agent polling
        # state() must never be told the surface is just a CLOSE button.
        assert "hidden behind LOG" in handle_state(ctx, {})["overlay_note"]

        # The panel is the whole surface.
        assert during["text"] == "\n".join(_MODAL_PANEL_ROWS)
        assert "1: CLOSE" in during["buttons"]
        assert "pending" not in during
        # The covered menu is named, not silently dropped.
        assert during["overlay_note"] == (
            "Underlying menu hidden behind LOG: 3 choices "
            "(close the panel to act)"
        )
        rendered = render_tool_result_text(during)
        assert "hidden behind LOG" in rendered
        assert "Check the generator" not in rendered
        # The note sits with the surface it describes, above the controls.
        assert rendered.index("hidden behind LOG") < rendered.index("CLOSE")

        self._close_panel(client)
        after = handle_state(ctx, {"brief": False})

        assert "overlay_note" not in after
        assert "1: Check the generator" in after["pending"]
        assert "3: Head outside" in after["pending"]
        assert after["_data"]["pending"]["choices"][0]["index"] == 1
        # Re-presented fresh: the menu is not treated as already delivered.
        assert "Check the generator" in render_tool_result_text(after)

    def test_label_act_on_a_covered_choice_is_refused(self):
        from vnflight.handlers import HandlerContext, handle_act

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        self._open_panel(client)

        result = handle_act(ctx, {"target": "Call Marcus", "wait": False})

        assert result["_modal_overlay_hides_target"] is True
        assert "hidden behind LOG" in result["error"]
        # Exact unified wording (the two refusal arms and the overlay_note
        # used to disagree on phrasing).
        assert result["error"] == (
            "Did not act — 'Call Marcus' is hidden behind LOG. Close the "
            "panel (act on CLOSE) or use the panel's own buttons."
        )
        # Fail closed: nothing was clicked through the panel.
        assert not [path for path, _ in client.http_posts if "act" in path]

    def test_hidden_choice_refusal_wins_over_ambiguity_check(self):
        """Precedence (composes with f4f64a16's exact-button-wins fix): a
        label act naming a covered choice is refused by the modal-panel
        check BEFORE ``_resolve_label_interaction`` (the ambiguity resolver)
        ever runs. The modal refusal always wins over the ambiguity refusal
        for a covered target — it fires first and unconditionally, so the
        two can never compete for the same act call.
        """
        from unittest.mock import patch
        from vnflight.handlers import HandlerContext, handle_act

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        self._open_panel(client)

        with patch(
            "vnflight.act_resolution._resolve_label_interaction"
        ) as mock_resolve:
            result = handle_act(ctx, {"target": "Call Marcus", "wait": False})

        # The ambiguity resolver never even ran.
        mock_resolve.assert_not_called()
        assert result["_modal_overlay_hides_target"] is True
        assert "_ambiguous_act_target" not in result
        assert "hidden behind LOG" in result["error"]

    def test_panel_controls_stay_actable_while_the_panel_is_open(self):
        from vnflight.handlers import (
            _modal_overlay_hidden_label_refusal, HandlerContext, handle_state,
        )

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        self._open_panel(client)
        rendered = handle_state(ctx, {"brief": False})

        assert _modal_overlay_hidden_label_refusal("CLOSE", rendered) is None

    def test_undeclared_overlay_does_not_refuse_label_acts(self):
        """an adapter game's blocking journal keeps its existing behavior."""
        from vnflight.handlers import (
            _modal_overlay_hidden_label_refusal, HandlerContext, handle_state,
        )

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        screen = _modal_panel_screen()
        screen.pop("modal_overlay_screens")
        client.script_state["game_state"] = {
            "screen_buttons": [
                {"label": "CLOSE", "screen": "journal", "index": 1},
            ],
        }
        client.set_screen(screen)
        rendered = handle_state(ctx, {"brief": False})

        assert "overlay_note" not in rendered
        assert "_hidden_menu" not in rendered["_data"]
        assert _modal_overlay_hidden_label_refusal(
            "Call Marcus", rendered) is None


# ---------------------------------------------------------------------------
# The act that OPENS a modal panel once dropped every one of
# the panel's text rows.  9/9 act('LOG') returned "1: CLOSE" and nothing else;
# 6/6 act('KIT') lost the x0 quantity rows and an agent had to guess its
# inventory; a state() on the very same open panel rendered the whole body.
#
# Mechanism, from the bridge log (playthrough_20260903_080625.jsonl, s02):
#
#   08:13:17.238 _seq=1216 command_result act LOG            (accepted)
#   08:13:17.258 _seq=1218 screen_content texts=['Evidence'] MID-CLICK frame
#   08:13:17.668 _seq=1223 screen_content overlay_active=true, the panel
#   08:13:17.668 _seq=1224 screen_text   13 station-log rows, action_id=8
#   08:13:17.668 _seq=1225 game_state    interactions=[evidence_screen:CLOSE]
#   08:13:18.922            act('LOG') RETURNS -- "1: CLOSE", no rows
#
# The bridge stamps ``settled_screen`` on the transaction when it first
# observes the action's boundary, which for a panel toggle is the MID-CLICK
# frame.  handle_wait prefers that stamped snapshot over a live /screen read,
# so build_state_data never entered its overlay branch: no _screen_texts and
# no _modal_overlay_screens, while the buttons still came from the live
# game_state.  The drained screen_text rows were then deleted outright by
# _clear_stale_screen_text_for_current_decision, which read "buttons, and no
# overlay in the state data" as a fresh underlay decision.
# ---------------------------------------------------------------------------


_KIT_PANEL_ROWS = [
    "FIELD KIT",
    "AETHON // PERSONNEL ISSUE",
    "POWER CELL x0",
    "DATA DRIVE x0",
    "COUPLING x0",
]

_LOG_PANEL_ROWS = [
    "STATION LOG",
    "EVIDENCE // PROCESS RECORD",
    "EVIDENCE ENTRIES",
    "Anomalous signal decoded - addressed to Elara by name",
]


def _panel_hub_game_state():
    """The Echoes location hub: navigation row plus the KIT/LOG toggles."""
    return {
        "interactions": [
            {"id": "observatory_map:HABITAT", "display_label": "HABITAT",
             "type": "choice", "disabled": False, "source": "button",
             "screen": "observatory_map", "index": 1,
             "category": "navigation"},
            {"id": "observatory_hud:KIT", "display_label": "KIT",
             "type": "other", "disabled": False, "source": "button",
             "screen": "observatory_hud", "index": 1,
             "wait_after_action": True},
            {"id": "observatory_hud:LOG", "display_label": "LOG",
             "type": "other", "disabled": False, "source": "button",
             "screen": "observatory_hud", "index": 2,
             "wait_after_action": True},
        ],
        "screen_buttons": [
            {"label": "HABITAT", "screen": "observatory_map", "index": 1,
             "category": "navigation"},
            {"label": "KIT", "screen": "observatory_hud", "index": 1},
            {"label": "LOG", "screen": "observatory_hud", "index": 2},
        ],
    }


def _panel_hub_screen():
    return {
        "type": "screen_content",
        "_seq": 100, "_source_id": "game-a", "_source_seq": 100,
        "screens": ["observatory_map", "observatory_hud"],
        "texts": ["AETHON OBSERVATORY", "Select station section"],
        "buttons": [
            {"label": "HABITAT", "screen": "observatory_map"},
            {"label": "KIT", "screen": "observatory_hud"},
            {"label": "LOG", "screen": "observatory_hud"},
        ],
    }


def _panel_click_frame_screen():
    """The frame the bridge stamps as the transaction's ``settled_screen``."""
    return {
        "type": "screen_content",
        "_seq": 110, "_source_id": "game-a", "_source_seq": 110,
        "screens": ["observatory_map", "observatory_hud"],
        "texts": ["Evidence"],
        "buttons": [{"label": "HABITAT", "screen": "observatory_map"}],
    }


def _open_panel_game_state(tag):
    return {
        "interactions": [
            {"id": "{}:CLOSE".format(tag), "display_label": "CLOSE",
             "type": "other", "disabled": False, "source": "button",
             "screen": tag, "index": 1, "wait_after_action": True},
        ],
        "screen_buttons": [
            {"label": "CLOSE", "screen": tag, "actions": ["Hide"], "index": 1},
        ],
        "modal_overlay_screens": [tag],
    }


def _open_panel_screen(tag, name, rows):
    return {
        "type": "screen_content",
        "_seq": 120, "_source_id": "game-a", "_source_seq": 120,
        "action_id": 8,
        "overlay_active": True,
        "modal_screens": [tag],
        "modal_overlay_screens": [tag],
        "overlay_screens": [tag],
        "overlay_generations": {tag: "instance:4"},
        "overlay_texts": list(rows),
        "overlay_texts_by_screen": {tag: list(rows)},
        "screen_names": {tag: name},
        "screens": ["observatory_map", "observatory_hud", tag],
        "texts": ["AETHON OBSERVATORY", "Select station section"] + list(rows),
        "buttons": [{"label": "CLOSE", "screen": tag}],
        "interactions": list(_open_panel_game_state(tag)["interactions"]),
    }


def _open_panel_text_event(tag, rows):
    """The durable screen_text the panel's frame emits, attributed to the act
    that opened it (``action_id`` 8 in the live trace)."""
    return {
        "type": "screen_text",
        "texts": list(rows),
        "screens": [tag],
        "_seq": 121, "_source_id": "game-a", "_source_seq": 121,
        "action_id": 8,
    }


def _panel_opening_bridge(tag, name, rows, *, panel_delay=0.0,
                          screen_lag=False, text_event=True):
    """A scripted bridge whose act(label) opens a declared modal panel.

    Sequence fidelity, all three parts taken from the live trace:

    * the accepted transaction carries ``settled_screen`` = the MID-CLICK
      frame, exactly as the bridge stamps it at the first observed boundary;
    * the panel's screen_content + screen_text land ``panel_delay`` seconds
      later, attributed to the act, and reach the handler through the
      action-scoped ``/transaction`` drain a real act uses;
    * ``/screen`` and ``/game_state`` flip to the panel at the same instant,
      because both come from the same shim frame.

    ``screen_lag`` holds ``/screen`` on the click frame forever while the
    game_state and the attributed events still carry the panel — the shape
    the ``modal_panel_open`` guard exists for.
    """
    client = ScriptedBridgeClient(state={
        "status": "running",
        "game_state": _panel_hub_game_state(),
    })
    client.set_screen(_panel_hub_screen())
    state = {"panel_at": None}
    panel_screen = _open_panel_screen(tag, name, rows)
    panel_text = _open_panel_text_event(tag, rows)

    def flip():
        if state["panel_at"] is None or time.monotonic() < state["panel_at"]:
            return
        state["panel_at"] = None
        if not screen_lag:
            client.set_screen(dict(panel_screen))
        client.script_state["game_state"] = _open_panel_game_state(tag)
        transaction = client.script_state.get("transaction")
        if isinstance(transaction, dict):
            transaction["events"] = (
                [dict(panel_screen), dict(panel_text)] if text_event
                else [dict(panel_screen)]
            )

    scripted_get = client._get
    scripted_post = client._post

    def _get(path, params=None, timeout=5.0):
        flip()
        if path == "/transaction" and (params or {}).get("ack"):
            transaction = client.script_state.get("transaction")
            if isinstance(transaction, dict):
                transaction["events"] = []
        return scripted_get(path, params=params, timeout=timeout)

    def _post(path, data, timeout=5.0):
        scripted_post(path, data, timeout=timeout)
        if path == "/command" and (data or {}).get("name") == "act":
            state["panel_at"] = time.monotonic() + panel_delay
            client.script_state["transaction"] = {
                "action_nonce": (data or {}).get("nonce"), "action_id": 8,
                "transaction_state": "settled", "pending": False,
                "resolved_as": "button", "interaction_type": "other",
                "wait_after_action": True,
                "label": ((data or {}).get("args") or {}).get("label"),
                "screen": "observatory_hud",
                "settled_screen": _panel_click_frame_screen(),
                "delivery_end": 121,
                "events": [],
                "ok": True, "success": True,
            }
            flip()
            return 200, dict(client.script_state["transaction"])
        return 200, {"ok": True}

    client._get = _get
    client._post = _post
    return client


class TestModalPanelOpeningAct:
    """The act that opens a panel must render the panel, not just its CLOSE."""

    @pytest.fixture(autouse=True)
    def _virtual_panel_clock(self, monkeypatch, simulated_host_time):
        monkeypatch.setitem(globals(), "time", simulated_host_time)

    def test_open_act_renders_the_log_panel_body(self):
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "evidence_screen", "LOG", _LOG_PANEL_ROWS)
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {"target": "LOG", "timeout": 20})
        rendered = render_tool_result_text(result)

        # This response used to be "--- OTHER ---\n  1: CLOSE" entire.
        for row in _LOG_PANEL_ROWS:
            assert row in rendered, row
        assert "1: CLOSE" in rendered
        # Panel-primary: the body reads before the controls.
        assert rendered.index("STATION LOG") < rendered.index("CLOSE")
        # Nothing is hidden behind this panel — the hub is a button row, not
        # a numbered menu — so the note must stay silent.
        assert "overlay_note" not in result
        assert "hidden behind" not in rendered

    def test_open_act_keeps_the_kit_quantity_rows(self):
        """The buttons named the items, so the loss of x0 was silent."""
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS)
        ctx = HandlerContext(client=client)

        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 20}))

        assert "POWER CELL x0" in rendered
        assert "DATA DRIVE x0" in rendered
        assert "COUPLING x0" in rendered

    def test_open_act_polls_briefly_for_a_late_panel(self):
        """Rows that land a second after the surface change still make it."""
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, panel_delay=1.0)
        ctx = HandlerContext(client=client)

        started = time.monotonic()
        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 20}))
        elapsed = time.monotonic() - started

        assert "POWER CELL x0" in rendered
        # Bounded: the old behaviour for this class of act was a 60 s hold.
        assert elapsed < 15.0

    def test_rows_that_miss_the_act_arrive_once_on_the_next_wait(self):
        """The panel never reaches /screen in time: nothing may be lost."""
        from vnflight.handlers import (
            HandlerContext, handle_act, handle_wait, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, panel_delay=60.0)
        ctx = HandlerContext(client=client)

        act_rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 6}))
        assert "POWER CELL x0" not in act_rendered

        # The panel lands after the act gave up.
        client.set_screen(_open_panel_screen(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS))
        client.script_state["game_state"] = _open_panel_game_state(
            "equipment_screen")

        first = render_tool_result_text(handle_wait(ctx, {"timeout": 2}))
        assert first.count("POWER CELL x0") == 1
        assert "1: CLOSE" in first

    def test_open_act_matches_what_state_renders_on_the_same_panel(self):
        """No attributed screen_text at all: the panel body must still come
        from the panel's own frame, exactly as state() reads it."""
        from vnflight.handlers import (
            HandlerContext, handle_act, handle_state, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, text_event=False)
        ctx = HandlerContext(client=client)

        act_rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 20}))
        state_rendered = render_tool_result_text(
            handle_state(ctx, {"brief": False}))

        for row in _KIT_PANEL_ROWS:
            assert row in act_rendered, row
            assert row in state_rendered, row

    def test_drained_panel_rows_survive_a_lagging_screen_cache(self):
        """/screen never catches up; the attributed screen_text still shows.

        This is the half of the loss that could never be recovered: the rows
        arrive as a durable, cursor-advancing ``screen_text`` event, and
        _clear_stale_screen_text_for_current_decision used to delete them
        because the composed decision data carried buttons and no overlay.
        """
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, screen_lag=True)
        ctx = HandlerContext(client=client)

        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 10}))

        assert "POWER CELL x0" in rendered
        assert rendered.count("POWER CELL x0") == 1

    def test_open_act_does_not_repoll_the_panel_as_a_stale_shell(self):
        """A panel is the settled surface, so the act must not spend six more
        seconds polling for a successor that will never come."""
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "evidence_screen", "LOG", _LOG_PANEL_ROWS)
        ctx = HandlerContext(client=client)

        started = time.monotonic()
        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "LOG", "timeout": 20}))

        assert "STATION LOG" in rendered
        assert time.monotonic() - started < 5.0

    def test_panel_naming_refusal_never_creates_a_refusal_of_its_own(self):
        """The button arm renames an act that is already being refused; it
        must stay inert on the ordinary pre-act check, where nothing has yet
        proved the target unreachable."""
        from vnflight.handlers import (
            HandlerContext, handle_act, handle_state,
            _modal_overlay_hidden_label_refusal,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS)
        ctx = HandlerContext(client=client)
        handle_act(ctx, {"target": "KIT", "timeout": 20})
        rendered = handle_state(ctx, {"brief": False})

        assert rendered["_data"]["_modal_overlay_panel"] == "KIT"
        # Default (pre-act) call: silent, exactly as before.
        assert _modal_overlay_hidden_label_refusal("LOG", rendered) is None
        # A visible panel control is never renamed away either.
        assert _modal_overlay_hidden_label_refusal(
            "CLOSE", rendered, unresolved=True) is None
        named = _modal_overlay_hidden_label_refusal(
            "LOG", rendered, unresolved=True)
        assert "KIT" in named["error"]
        assert named["_target_not_visible_at_act"] is True
        assert "hidden behind" not in named["error"]

    def test_refused_button_act_names_the_open_panel(self):
        """KIT and LOG fired in one batch — the second act was
        told LOG 'is not in the rendered choices or controls' while LOG was
        one CLOSE away."""
        from vnflight.handlers import HandlerContext, handle_act

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS)
        ctx = HandlerContext(client=client)
        handle_act(ctx, {"target": "KIT", "timeout": 20})

        result = handle_act(ctx, {"target": "LOG", "wait": False})

        assert result.get("_target_not_visible_at_act") is True
        assert "hidden behind" not in result["error"]
        assert "KIT" in result["error"]
        assert "close the panel" in result["error"].lower()
        assert "not in the rendered choices or controls" not in result["error"]
        # Fail closed: nothing was clicked through the panel.
        assert [
            body for path, body in client.http_posts
            if body.get("name") == "act"
            and (body.get("args") or {}).get("label") == "LOG"
        ] == []


class TestAnomalyVisibility:
    """A crashed game must reach the agent, not just the operator.

    In recorded runs, every agent sat on a Ren'Py exception screen: the
    bridge reported the exception, operator tooling showed it, and
    the agents' own wait()/state()/act() output showed only the exception
    screen's buttons — so they clicked Ignore/Rollback for dozens of turns.
    """

    def test_note_leads_the_rendered_output(self):
        from vnflight.handlers import render_tool_result_text

        rendered = render_tool_result_text({
            "anomaly_note": "GAME ERROR (renpy_exception): boom",
            "text": "some story",
            "buttons": "1: Rollback",
        })

        assert rendered.startswith("⚠ GAME ERROR (renpy_exception): boom")
        # It is a section of its own, above the surfaces that look normal
        # on an exception screen.
        assert rendered.index("boom") < rendered.index("some story")
        assert rendered.index("boom") < rendered.index("Rollback")

    def test_error_and_warning_still_outrank_it(self):
        from vnflight.handlers import render_tool_result_text

        rendered = render_tool_result_text({
            "error": "act failed",
            "warning": "recovery attempted",
            "anomaly_note": "GAME ERROR (renpy_exception): boom",
        })

        assert rendered.index("act failed") < rendered.index("recovery")
        assert rendered.index("recovery") < rendered.index("boom")

    def test_absent_note_changes_nothing(self):
        from vnflight.handlers import render_tool_result_text

        assert render_tool_result_text({"text": "story"}) == "story"

    def test_wait_renders_a_bridge_exception_for_the_agent(self, ctx):
        from vnflight.handlers import handle_wait, render_tool_result_text

        exception_event = {
            "type": "anomaly",
            "kind": "renpy_exception",
            "details": {
                "type": "renpy_exception",
                "message": "Ren'Py exception: While running game code",
            },
        }
        ctx.client._wait_result = MockWaitResult(events=[exception_event])

        rendered = render_tool_result_text(
            handle_wait(ctx, {"timeout": 0, "_result_deadline": 0}))

        assert "GAME ERROR" in rendered
        assert "renpy_exception" in rendered

    def test_act_promotes_the_note_from_its_settle_wait(self):
        """act() renders through _merge_newer_render; a note the nested
        wait produced must survive the promotion."""
        from vnflight.handlers import _merge_newer_render

        result = {"ok": True}
        _merge_newer_render(result, {
            "text": "story",
            "anomaly_note": "GAME ERROR (renpy_exception): boom",
        }, keep_story=False)

        assert result["anomaly_note"] == "GAME ERROR (renpy_exception): boom"

    def test_wait_carries_the_current_bridge_latch(self):
        """A wait that starts after the crash was first streamed still
        shows an unresolved latch: the merged decision snapshot carries
        it, so the exception screen is reported for as long as it is up."""
        from vnflight.handlers import _merge_decision_data

        data = {"status": {}}
        latch = {"type": "anomaly", "kind": "renpy_exception",
                 "details": {"message": "boom"}, "_latched_at": 1.0}
        _merge_decision_data(data, {"anomalies": [latch]})

        assert data["anomalies"] == [latch]

    def test_context_setting_suppresses_it(self, ctx):
        from vnflight.handlers import handle_wait, render_tool_result_text

        ctx.anomaly_visibility = "off"
        ctx.client._wait_result = MockWaitResult(events=[{
            "type": "anomaly",
            "kind": "renpy_exception",
            "details": {"type": "renpy_exception", "message": "boom"},
        }])

        rendered = render_tool_result_text(
            handle_wait(ctx, {"timeout": 0, "_result_deadline": 0}))

        assert "GAME ERROR" not in rendered


# ---------------------------------------------------------------------------
# From-zero install findings (2026-09-14): dead bridge, CLI output codec
# ---------------------------------------------------------------------------

def test_handle_state_marks_a_read_nobody_answered(ctx):
    from vnflight.handlers import handle_state

    ctx.client._state = {}
    assert handle_state(ctx, {})["_data"].get("_state_unavailable") is True

    ctx.client._state = {"status": "running"}
    assert "_state_unavailable" not in handle_state(ctx, {})["_data"]


def test_act_with_no_answering_bridge_says_so_instead_of_blaming_narration(ctx):
    """`act 1` with nothing launched used to answer "nothing is numbered
    right now (narration in progress)": the empty state read looked like
    a story screen with zero numbered items."""
    from vnflight.handlers import handle_act

    ctx.client._state = {}

    result = handle_act(ctx, {"target": "1", "wait": False})

    # An outage has its own refusal; an empty read is not a
    # reason to launch (following that on a private bridge stops the game).
    assert "could not be read" in result["error"]
    assert "launch" not in result["error"].lower()
    assert result["reason"] == "state_unavailable"
    assert "narration" not in result["error"]
    assert not any(name == "act" for name, _ in ctx.client.calls)


def test_run_cli_decodes_the_child_as_utf8(ctx, monkeypatch, mock_credential_session):
    """MCP stop output arrived as mojibake: the child printed UTF-8
    (PYTHONIOENCODING) and _run_cli decoded it with the console codec."""
    from types import SimpleNamespace
    import subprocess
    from vnflight import handlers

    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="✓ Stopped game (PID 1) — done\n", stderr="")

    monkeypatch.setattr(handlers, "_cli_invocation", lambda: (["python", "vnflight.py"], None))
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = handlers._run_cli(ctx, "--yes", "stop")

    assert result == {"ok": True, "output": "✓ Stopped game (PID 1) — done"}
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"
    assert seen["env"]["PYTHONIOENCODING"] == "utf-8"


def test_render_tool_result_text_keeps_the_alarm_glyph_for_game_errors_only():
    from vnflight.handlers import render_tool_result_text

    rendered = render_tool_result_text(
        {"warning": "No choice yet; call wait() to continue."})
    assert rendered.startswith("Note: No choice yet")
    assert "⚠" not in rendered

    rendered = render_tool_result_text({"anomaly_note": "GAME ERROR (renpy_exception): boom"})
    assert rendered.startswith("⚠ GAME ERROR")

@pytest.mark.parametrize("modal", [True, False])
def test_act_returned_console_replaces_consumed_menu_binding(ctx, modal):
    from vnflight.client import actionable_state_snapshot
    from vnflight.handlers import _bind_returned_pending, handle_act, handle_state

    interactions = [{
        "id": "1", "type": "choice", "source": "button", "index": 1,
        "display_label": "Audit records", "screen": "console",
        "action_names": ["Return"], "action_strs": ["Return value=audit"],
        "category": "choices", "story_entry": True,
    }]
    buttons = [{
        "label": "Audit records", "index": 1, "screen": "console",
        "actions": ["Return"], "action_strs": ["Return value=audit"],
        "category": "choices",
    }]
    screen = {"screens": ["console"], "buttons": buttons,
              "interactions": interactions, "choices": ["Audit records"]}
    if modal:
        screen["modal_screens"] = ["console"]
    state = {"status": "running", "screen": screen,
             "game_state": dict(screen, screen_buttons=buttons)}
    ctx.client._state = state
    ctx.client._screen = screen
    # Act composition deliberately suppresses state()/wait() cache updates:
    # only the final returned boundary authorizes the next number.
    from vnflight.handlers import _COMPOSING_ACT_RESPONSE
    composition_token = _COMPOSING_ACT_RESPONSE.set(1)
    rendered = handle_state(ctx, {"brief": False})
    ctx.client.last_request_id = "lab-menu"
    ctx.client.last_choices = ["Enter console", "Leave"]
    ctx.client.last_actionable_snapshot = actionable_state_snapshot({
        "pending_request": {"id": "lab-menu", "type": "choice_request",
                            "choices": ["Enter console", "Leave"]}})
    ctx.client._acted_request_id = "lab-menu"

    _bind_returned_pending(ctx, rendered, acted_request_id="lab-menu")
    assert ctx.client.last_request_id is None
    assert ctx.client.last_actionable_snapshot == actionable_state_snapshot(state)
    _COMPOSING_ACT_RESPONSE.reset(composition_token)
    result = handle_act(ctx, {"target": "1", "wait": False})
    assert not result.get("_stale_numeric_act"), result
    assert any(name == "act_transaction" for name, _ in ctx.client.calls)


def test_console_render_binding_does_not_authorize_changed_return_target(ctx):
    from vnflight.client import actionable_state_snapshot
    from vnflight.handlers import _bind_returned_pending, handle_act, handle_state

    screen = {"screens": ["console"], "modal_screens": ["console"],
              "buttons": [{"label": "Use", "index": 1, "screen": "console",
                           "actions": ["Return"], "action_strs": ["Return value=first"]}],
              "interactions": [{"id": "1", "display_label": "Use", "index": 1,
                                "screen": "console", "source": "button", "type": "button",
                                "action_strs": ["Return value=first"]}]}
    state = {"status": "running", "screen": screen,
             "game_state": dict(screen, screen_buttons=screen["buttons"])}
    ctx.client._state = state
    ctx.client._screen = screen
    from vnflight.handlers import _COMPOSING_ACT_RESPONSE
    composition_token = _COMPOSING_ACT_RESPONSE.set(1)
    rendered = handle_state(ctx, {"brief": False})
    _bind_returned_pending(ctx, rendered)
    previous = actionable_state_snapshot(state)
    assert ctx.client.last_actionable_snapshot == previous
    screen["interactions"][0]["action_strs"] = ["Return value=second"]
    _COMPOSING_ACT_RESPONSE.reset(composition_token)
    result = handle_act(ctx, {"target": "1", "wait": False})
    assert result.get("reason") == "stale_numbered_surface"
    assert not any(name == "act_transaction" for name, _ in ctx.client.calls)

@pytest.mark.parametrize("has_story", [False, True])
def test_failed_act_drains_receipt_in_its_original_response(ctx, monkeypatch, simulated_host_time, has_story):
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)
    ctx.client._state = _menu_state('Start')

    failure = {"action_nonce": "cancelled", "transaction_state": "failed",
               "error": "Cancelled before dispatch", "ok": False}
    ctx.client._act_transaction_result = dict(failure)
    ctx.client._active_action_nonces = ["cancelled"]
    drains = []

    def scoped_wait(context, params):
        drains.append(params)
        context.client._active_action_nonces.remove("cancelled")
        return dict(transaction=failure, **({"text": "An owned consequence."}
                                           if has_story else {}))

    monkeypatch.setattr(handlers, "handle_wait", scoped_wait)
    result = handlers.handle_act(ctx, {"target": "Start"})
    assert result["transaction_state"] == "failed"
    assert "Cancelled before dispatch" in result["error"]
    assert len(drains) == 1 and drains[0]["action_nonce"] == "cancelled"
    assert "cancelled" not in ctx.client._active_action_nonces
    if has_story:
        assert "An owned consequence." in result["text"]
    # The next call no longer has an unread cancelled transaction to reject.
    ctx.client._next_auto_action_nonce = lambda: next(iter(ctx.client._active_action_nonces), None)
    assert handlers._drain_previous_action_before_act(
        ctx, handlers._ActCall(params={}, target="Start", act_deadline=time.monotonic() + 5)) is None



@pytest.mark.parametrize("fmt", ["debug", "html"])
def test_handle_tool_never_composes_for_a_format_no_reply_renders(fmt):
    from vnflight.handlers import HandlerContext, handle_tool
    client = MockClient()
    client._wait_result = MockWaitResult(events=[{"type": "narration", "text": "A line.", "_seq": 1}])
    result = handle_tool(HandlerContext(client=client), "wait", {"timeout": 0, "format": fmt})
    if fmt == "debug":
        # Composed as json, its full envelope: the line is delivered in it.
        assert "A line." in str(result.get("story"))
    else:
        assert result["reason"] == "invalid_argument" and not client.calls


def test_closed_stream_followed_by_an_outage_never_offers_cached_choices(ctx):
    from vnflight import handlers
    ctx.client._bridge_up = False
    ctx.client._stream_closed_seen = True
    ctx.client._stream_process = "gone"
    result = dict(transaction_state="applied", buttons="2: Stale", controls=[{"number": 2}],
                  _data={"buttons": [{"label": "Stale"}]})
    assert handlers._stop_bridge_unreachable_act(ctx, result)
    handlers._finish_stream_reply(ctx, result)
    text = handlers.render_tool_result_text(result)
    assert "Stale" not in text and not result.get("controls") and "wait(" not in text, text
    assert text.count("session is over") == 1, text
    later = dict(reason="bridge_unavailable", error="Please retry")
    handlers._finish_stream_reply(ctx, later)
    text = handlers.render_tool_result_text(later)
    assert "retry" not in text and text.count("session is over") == 1, text


def test_pending_closure_keeps_only_the_final_drain_instruction(ctx):
    from vnflight import handlers
    from vnflight.act_settle import act_story_handback_hint
    result = dict(warning=act_story_handback_hint(), _ended_by="story_window",
                  closure_note=handlers._closure_note(ctx))
    handlers._finish_stream_reply(ctx, result)
    text = handlers.render_tool_result_text(result)
    assert "No choice yet" not in text and text.count("wait") == 1, text
