"""Echo-window, transcript-window, modal-overlay, and anomaly-visibility handler tests."""
from vnflight import act_settle_handlers as _act_settle_handlers


import pytest
from dataclasses import replace


# ---------------------------------------------------------------------------
# Mock client
# ---------------------------------------------------------------------------

from host_spec_helpers import MockClient, MockWaitResult


from handler_suite_helpers import (
    client,
    ctx,
    mock_credential_session,
)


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
            _act_settle_handlers, "_wait_for_rendered_state_change",
            lambda *a, **k: dict(stale_state))
        wait_result = {
            "text": "The scene actually moved on.",
            "_data": {},
        }
        monkeypatch.setattr(
            _act_settle_handlers, "handle_wait", lambda *a, **k: dict(wait_result))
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
            _act_settle_handlers,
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

        monkeypatch.setattr(_act_settle_handlers, "handle_wait", fake_wait)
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
            _act_settle_handlers,
            "_wait_for_rendered_state_change",
            lambda *a, **k: None,
        )

        def fake_wait(_ctx, params):
            captured.update(params)
            return {"text": "The dialogue that raced the failed act.", "_data": {}}

        monkeypatch.setattr(_act_settle_handlers, "handle_wait", fake_wait)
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
