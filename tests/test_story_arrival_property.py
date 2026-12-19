"""Story arrival, idle and total limits across nested reader callbacks."""
from unittest.mock import patch

from hypothesis import example, given, strategies as st

from vnflight import handlers


@given(st.lists(st.tuples(st.integers(1, 21), st.sampled_from(
    ["speech", "late", "ticker", "echo", "status", "nested"])), max_size=30))
@example([(1, "ticker"), (10, "echo"), (10, "ticker")])
@example([(10, "late"), (10, "status")])
@example([(15, "speech")] * 16)
@example([(10, "ticker"), (4, "nested"), (15, "ticker")])
def test_idle_window_tracks_arrivals_across_nested_reads(steps):
    now = last = 0
    heard = []
    tick_seen = False
    with patch.object(handlers, "time") as clock:
        clock.monotonic.side_effect = lambda: now
        window = handlers._StoryWindow(0, 237, 20)
        token = handlers._STORY_READ.set(window)
        try:
            def reader():
                return handlers._WaitStoryHandback(
                    heard.extend, seconds=237, since=now, idle_seconds=20, armed=True)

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
                    # A new nested read with no story can also end at its caller's deadline.
                    if kind == "speech":
                        assert stopped
                    return
                assert not stopped
        finally:
            handlers._STORY_READ.reset(token)
    raise AssertionError("The closing silence should have ended the read")


@given(headings=st.integers(1, 4), start=st.integers(0, 100))
@example(headings=2, start=9)
def test_independent_panels_count_additions_and_scrolls_but_ignore_ticks(headings, start):
    window = handlers._StoryWindow(0, 237, 20)

    def update(owner, prior, last):
        return window.new_story(dict(type="screen_text", overlay_screens=[owner],
                                     passive_overlay_delta=[last], overlay_texts=prior + [last]))

    for tick in range(3):
        value = f"Count {start + tick}"
        assert update("compact", [], value) == (tick == 0)
        assert update("expanded", ["Heading"] * headings, value) == (tick == 0)

    assert update("terminal", ["Opening"], "Again.")
    # Both the growing panel and the later shift contain added occurrences
    # even when the appended line has exactly the same spelling.
    assert update("terminal", ["Opening", "Again."], "Again.")
    assert update("terminal", ["Again.", "Again."], "Again.")
