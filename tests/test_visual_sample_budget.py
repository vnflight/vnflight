"""Count sampling never consumes a chosen still the byte budget deferred.

With an integer sample and a small reply budget, the sampler once skipped maps that did not fit and the cursor moved past them.
"""
import base64
import io
import os
import random
from unittest.mock import patch

import pytest
from PIL import Image

from vnflight.bridge import GameState


def owned_png(seed):
    pixels = random.Random(seed).randbytes(96 * 96 * 3)
    stream = io.BytesIO()
    Image.frombytes("RGB", (96, 96), pixels).save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


def read_pages(sample, budget, count):
    anchors = ["%032x" % n for n in range(1, count + 1)]
    settings = {"VNFLIGHT_VISUAL_REPLY_IMAGES": sample, "VNFLIGHT_VISUAL_REPLY_BYTES": budget,
                "VNFLIGHT_VISUAL_BUFFER_BYTES": "1536 MiB"}
    pages = []
    with patch.dict(os.environ, settings):
        slot = GameState()
        slot.push_event({"type": "game_state", "interactions": [], "see_visuals": True})
        for sequence, anchor in enumerate(anchors, 1):
            slot.push_event({"type": "screenshot", "image": owned_png(41 + sequence),
                             "_source_id": "owned-test-fixture", "visual": {
                                 "sequence": sequence, "before_story": True, "view_anchor": anchor,
                                 "view_kind": "map", "view_stage": "settled", "triggers": ["selected_view"]}})
        eligibility = {"anchors": ["view:" + a for a in anchors], "current_view": anchors[-1], "consumed": []}
        cursor = None
        for _ in range(count + 1):
            page = slot.get_visual_history(after=cursor, automatic=True, eligibility=eligibility)
            cursor = page["next_cursor"]
            eligibility["consumed"] = page["consumed_sequences"]
            pages.append(([f["seq"] for f in page["visual_frames"] if f.get("image")], page["has_more"]))
    return pages


@pytest.mark.parametrize("sample,budget,count,expected", [
    ("all", "4 KiB", 1, [([1], False), ([], False)]),
    ("1", "128 KiB", 1, [([1], False), ([], False)]),
    # One map larger than the whole budget still goes alone.
    ("1", "4 KiB", 1, [([1], False), ([], False)]),
    # Both maps are chosen; the second waits for the next reply, not lost.
    ("2", "48 KiB", 2, [([1], True), ([2], False), ([], False)]),
])
def test_sampled_stills_wait_for_the_next_reply_instead_of_being_skipped(sample, budget, count, expected):
    assert read_pages(sample, budget, count) == expected


def map_event(number):
    return {"type": "screenshot", "image": owned_png(41 + number), "_source_id": "owned-test-fixture",
            "visual": {"sequence": number, "before_story": True, "view_anchor": "%032x" % number,
                       "view_kind": "map", "view_stage": "settled", "triggers": ["selected_view"]}}


@pytest.mark.parametrize("arrivals,expected", [
    (0, [[1], [2], []]),
    (1, [[1], [2], [3], []]),
    # Two newer maps arrive before the next read; the deferred map 2 still goes
    # first, and the count-2 sample then keeps the current map 4.
    (2, [[1], [2], [4], []]),
])
def test_deferred_still_is_not_displaced_by_later_arrivals(arrivals, expected):
    settings = {"VNFLIGHT_VISUAL_REPLY_IMAGES": "2", "VNFLIGHT_VISUAL_REPLY_BYTES": "48 KiB",
                "VNFLIGHT_VISUAL_BUFFER_BYTES": "16 MiB"}
    with patch.dict(os.environ, settings):
        slot = GameState()
        slot.push_event({"type": "game_state", "interactions": [], "see_visuals": True})
        count = 0
        for _ in range(2):
            count += 1
            slot.push_event(map_event(count))
        cursor, consumed, deferred, pages = None, [], [], []
        for index in range(len(expected)):
            if index == 1:
                for _ in range(arrivals):
                    count += 1
                    slot.push_event(map_event(count))
            anchors = ["view:%032x" % n for n in range(1, count + 1)]
            page = slot.get_visual_history(after=cursor, automatic=True, eligibility={
                "anchors": anchors, "current_view": "%032x" % count, "consumed": consumed, "deferred": deferred})
            cursor, consumed = page["next_cursor"], page["consumed_sequences"]
            deferred = page.get("deferred_sequences", [])
            pages.append([f["seq"] for f in page["visual_frames"] if f.get("image")])
    assert pages == expected


def test_reader_checkpoint_carries_a_deferred_still_across_restarts(tmp_path):
    from vnflight.visual_history import VisualHistory
    from test_visual_delivery_restart import reader, deliver
    from test_visual_history import frame

    def still(number):
        event = map_event(number)
        return frame(number, image=event["image"], **{k: v for k, v in event["visual"].items()
                                                      if k not in ("sequence", "triggers")})

    history = VisualHistory(max_response_bytes=48 * 1024)
    history.reply_images = 2
    history.append(still(1))
    history.append(still(2))
    seen = []
    for index in range(4):
        if index == 1:
            history.append(still(3))
            history.append(still(4))
        feed, ctx = reader(tmp_path, history)  # A restarted reader each time.
        observed = deliver(feed, ctx).get("_visual_observations", {})
        seen.append([f["seq"] for f in observed.get("visual_frames", [])])
    assert seen == [[1], [2], [4], []]


def test_mcp_byte_guard_records_omitted_stills_as_deferred_selections():
    from vnflight.visual_motion import defer_reply_frames
    page = {"visual_frames": [{"seq": 5}, {"seq": 6}], "next_cursor": "e:6", "consumed_sequences": [],
            "deferred_sequences": [], "_previous_consumed": [], "_previous_deferred": []}
    defer_reply_frames(page, {5})
    assert page["next_cursor"] == "e:5"
    assert page["deferred_sequences"] == [6]
    assert [f["seq"] for f in page["visual_frames"]] == [5]


def test_mcp_byte_guard_without_count_sampling_leaves_the_cursor_in_charge():
    from vnflight.visual_motion import defer_reply_frames
    page = {"visual_frames": [{"seq": 5}, {"seq": 6}], "next_cursor": "e:6", "consumed_sequences": [],
            "_previous_consumed": [], "_previous_deferred": []}
    defer_reply_frames(page, {5})
    assert page["next_cursor"] == "e:5" and "deferred_sequences" not in page


def test_all_sampling_drains_a_backlog_beyond_the_ledger_through_one_reader(tmp_path):
    # 8,200 eligible stills with a reply budget of one
    # frame each must not produce reader state the next read refuses.
    from vnflight.visual_history import VisualHistory
    from test_visual_delivery_restart import reader, deliver
    from test_visual_history import frame

    history = VisualHistory(max_response_bytes=512)
    assert history.reply_images is None
    for n in range(1, 8201):
        history.append(frame(n))
    feed, ctx = reader(tmp_path, history)
    seen = []
    for _ in range(3):
        observed = deliver(feed, ctx)["_visual_observations"]
        assert not observed.get("unavailable")
        seen.append([f["seq"] for f in observed["visual_frames"]])
    assert seen == [[1], [2], [3]] and feed.deferred == []


def test_count_sampling_keeps_the_skip_ledger_readable_behind_a_deferred_map(tmp_path):
    # A deferred map holds the cursor while a count sample
    # skips a large backlog; the next read must still accept the reader state.
    from vnflight.visual_history import VisualHistory
    from test_visual_delivery_restart import reader, deliver
    from test_visual_history import frame

    with patch.dict(os.environ, {"VNFLIGHT_VISUAL_REPLY_IMAGES": "2"}):
        history = VisualHistory(max_response_bytes=512)
    assert history.reply_images == 2
    for n in range(1, 8201):
        view = ({"view_kind": "map", "view_stage": "settled", "view_anchor": "%032x" % n} if n <= 2 else {})
        history.append(frame(n, before_story=True, **view))
    feed, ctx = reader(tmp_path, history)
    seen = []
    for _ in range(3):
        observed = deliver(feed, ctx)["_visual_observations"]
        assert not observed.get("unavailable")
        assert len(feed.consumed) <= 8192 and len(feed.deferred) <= 8192
        seen.append([f["seq"] for f in observed["visual_frames"]])
    # Map 1, then the deferred map 2; frames the sample skipped stay skipped.
    assert seen[:2] == [[1], [2]] and seen[2][0] > 8192


# MCP reply assembly: the real MCP handler and reply guard;
# a tight budget must not turn the sample's skipped frames into later images.
from test_mcp_capabilities import provisioned_mcp_runtime  # noqa: E402,F401 (fixture)
from test_visual_motion_delivery import run_mcp, install_wait  # noqa: E402
from vnflight.visual_history import VisualHistory  # noqa: E402
from test_visual_history import frame  # noqa: E402


@pytest.mark.parametrize("budget, expected", [("16 KiB", [[1, 2], [], [], [], []]), ("1350", [[1], [2], [], [], []])])
def test_count_skips_survive_mcp_byte_deferral(monkeypatch, provisioned_mcp_runtime, budget, expected):
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_BYTES", budget)
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", "2")
    history = VisualHistory()
    for n in range(1, 7):
        view = {"view_kind": "map", "view_stage": "settled", "view_anchor": "%032x" % n} if n <= 2 else {}
        history.append(frame(n, before_story=True, **view))
    initial = history.snapshot(automatic=True, eligibility={"anchors": [], "consumed": []})
    assert [f["seq"] for f in initial["visual_frames"]] == [1, 2]
    assert not initial["has_more"]
    install_wait(monkeypatch, history)
    pages = []
    async def read(call):
        for _ in range(5):
            reply = await call("wait", {})
            assert not reply.isError
            pages.append([part.meta["vnflight/visual-sequence"] for part in reply.content if part.type == "image"])
    run_mcp(monkeypatch, read)
    assert pages == expected
