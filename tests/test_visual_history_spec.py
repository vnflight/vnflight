"""Executable specification for visual delivery, reader continuation, and overlay boundary contracts.

Split from ``tests/test_visual_overlay_spec.py`` (move-only Wave T1).
"""
from __future__ import annotations
from vnflight import lifecycle_handlers
import base64
import copy
import hashlib
import io
import json
import os
import random
import struct
import types
import zlib
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch
import pytest
from hypothesis import strategies as st
from vnflight import handlers, mcp, overlay_presentation as op, visual_history as vh
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialRole
from vnflight.presentation import set_presentation
from vnflight.presentation_lane import run_public_tool
from vnflight.reader_continuation import attach_reader
from vnflight.visual_history import VisualHistory, visual_content_token
from vnflight.visual_motion import defer_reply_frames
from host_spec_helpers import _frame, _synthetic_png_bytes


def test_op6_overlay_snapshot_shrink_confirm_absent_and_callback_mirrors() -> None:
    t_clock = [50.0]
    t_sleeps: list[float] = []
    screens_q: list[Any] = []
    client = NS(
        cursor=10,
        _prefetched_events=[],
        _state_poll_serial=1,
        _get=lambda path, timeout=2.0: (200, {"screen": screens_q.pop(0) if screens_q else {}}),
    )
    ctx = handlers.HandlerContext(client)
    ctx.overlay.clock = lambda: t_clock[0]
    ctx.overlay.sleep = lambda s: (t_sleeps.append(s), t_clock.__setitem__(0, t_clock[0] + s))[1]

    assert op._story_render_sections({"text": "", "screen_text": "Kept"}) == [{"channel": "screen_text", "text": "Kept"}]
    op._book_passive_overlay_snapshot(ctx, {"overlay_texts": ["A", "B"], "overlay_screens": ["s"]})
    assert op._book_passive_overlay_snapshot(ctx, {"overlay_texts": ["A"], "overlay_screens": ["s"]}) == []
    assert ctx.overlay.text_snapshot == ["A", "B"]
    ctx.overlay.reset()
    assert ctx.overlay.retain_generation is False

    op._book_passive_overlay_snapshot(ctx, {
        "overlay_screens": ["ret", "gone"],
        "overlay_texts_by_screen": {"ret": ["R1"], "gone": ["G1"]},
        "overlay_retained_screens": ["ret"],
    })
    assert ctx.overlay.retain_generation is True
    assert op._book_passive_overlay_snapshot(ctx, {
        "overlay_screens": ["ret", "gone"],
        "overlay_texts_by_screen": {"ret": ["R1"], "gone": ["G1", "G2"]},
        "overlay_retained_screens": ["ret"],
    })
    assert op._book_passive_overlay_snapshot(ctx, {
        "overlay_screens": ["ret", "gone"],
        "overlay_texts_by_screen": {"ret": ["R1"], "gone": ["G1"]},
        "overlay_retained_screens": ["ret"],
    }) == []
    screens_q.append({"overlay_active": True})
    op._book_passive_overlay_snapshot(ctx, {"overlay_screens": ["ret"], "overlay_texts_by_screen": {"ret": ["R1"]}, "overlay_retained_screens": ["ret"]}, confirm_absent=True)
    assert "gone" in ctx.overlay.contributor_snapshots
    screens_q.append({"overlay_screens": ["ret", "gone"], "overlay_texts_by_screen": {"ret": ["R1"], "gone": ["G1", "G2", "G3"]}})
    d_late = op._book_passive_overlay_snapshot(ctx, {"overlay_screens": ["ret"], "overlay_texts_by_screen": {"ret": ["R1"]}, "overlay_retained_screens": ["ret"]}, confirm_absent=True)
    assert [r["text"] for r in d_late] == ["G3"] and "gone" in ctx.overlay.contributor_snapshots
    screens_q.append({})
    op._book_passive_overlay_snapshot(ctx, {"overlay_screens": ["ret"], "overlay_texts_by_screen": {"ret": ["R1"]}, "overlay_retained_screens": ["ret"]}, confirm_absent=True)
    assert "gone" not in ctx.overlay.contributor_snapshots and "ret" in ctx.overlay.contributor_snapshots
    op._close_absent_overlay_contributors(ctx)
    assert ctx.overlay.retain_generation is True and ctx.overlay.text_snapshot == ["R1"]

    t_clock[0] = 100.0
    assert op._confirm_passive_overlay_closed(ctx, deadline=100.0) is op._OVERLAY_CLOSE_UNKNOWN
    assert op._confirm_passive_overlay_closed(ctx, deadline=100.05) is op._OVERLAY_CLOSE_UNKNOWN

    ctx_cb = handlers.HandlerContext(client)
    op._remember_presented_callback_lines(ctx_cb, {
        "Echo": [{"overlay_delivery_id": 1, "_seq": 1}, {"passive_overlay_snapshot": True, "_seq": 2}, {"_seq": 10}, {"_seq": 4}],
    })
    assert len(ctx_cb.overlay.presented_callback_lines) == 2 and ctx_cb.overlay.presented_callback_lines[0]["aged"] is False
    assert op._claim_presented_callback_mirror(ctx_cb, {"text": "Echo", "_bridge_seq": 5}) is True
    assert [e["seq"] for e in ctx_cb.overlay.presented_callback_lines] == [10]
    ctx_cb.overlay.presented_callback_lines.insert(0, {"line": "Old", "seq": 1, "aged": True})
    op._age_presented_callback_lines(ctx_cb)
    assert len(ctx_cb.overlay.presented_callback_lines) == 1 and ctx_cb.overlay.presented_callback_lines[0]["aged"] is True
    op._remember_presented_callback_lines(ctx_cb, {"Fill": [{"_seq": i} for i in range(128)]})
    assert len(ctx_cb.overlay.presented_callback_lines) == 128 and ctx_cb.overlay.presented_callback_lines[0]["line"] == "Fill"


def test_op6_durable_delta_reconciliation_fencing_and_drained_relocation() -> None:
    client = NS(cursor=10, _prefetched_events=[], _state_poll_serial=1, _get=lambda path, timeout=2.0: (200, {"screen": {}}))
    ctx_dur = handlers.HandlerContext(client)
    d0 = op._book_durable_passive_overlay_delta(ctx_dur, {
        "overlay_screens": ["t1", "t2"],
        "overlay_texts_by_screen": {"t1": ["A1"], "t2": ["B1"]},
        "overlay_generations": {"t1": 1, "t2": 1},
        "passive_overlay_row_seqs_by_screen": {"t1": [1], "t2": [1]},
        "passive_overlay_delta": ["", "A1", "B1"],
        "_source_id": "src", "_source_seq": 0, "_seq": 1,
    })
    assert [r["text"] for r in (d0 or [])] == ["A1", "B1"] and d0[0]["id"] < 0
    d_rec = op._book_durable_passive_overlay_delta(ctx_dur, {
        "overlay_screens": ["t1", "t2"],
        "overlay_texts_by_screen": {"t1": ["A1", "A2", "A3"], "t2": ["B_new"]},
        "overlay_generations": {"t1": 1, "t2": 2},
        "passive_overlay_row_seqs_by_screen": {"t1": [1, 2, 3], "t2": [3]},
        "passive_overlay_delta": ["A3"],
        "_source_id": "src", "_source_seq": 3, "_seq": 3,
    })
    assert [r["text"] for r in (d_rec or [])] == ["A2", "A3"] and (2, "A2", 0) in ctx_dur.overlay.recovered_occurrences
    ctx_dur.overlay.pending_deliveries.append([r for r in (d_rec or []) if r["text"] == "A2"][0])
    d_reconcile = op._book_durable_passive_overlay_delta(ctx_dur, {
        "overlay_screens": ["t1"], "overlay_texts_by_screen": {"t1": ["A1", "A2"]}, "overlay_generations": {"t1": 1},
        "passive_overlay_delta": ["A2"], "_source_id": "src", "_source_seq": 2, "_seq": 2,
    }, authoritative_drain=True)
    assert [r["text"] for r in (d_reconcile or [])] == ["A2"] and (2, "A2", 0) not in ctx_dur.overlay.recovered_occurrences

    ctx_pv = handlers.HandlerContext(client)
    ctx_pv.overlay.provisional_deliveries = [{"id": 10, "text": "P", "_bridge_seq": 99, "screen_key": ("s",)}, {"id": 11, "text": "P", "_bridge_seq": 5, "screen_key": ("s",)}]
    ctx_pv.overlay.pending_deliveries = [{"id": 11, "text": "P", "_bridge_seq": 5, "_cursor_fenced": True}]
    d_pv = op._book_durable_passive_overlay_delta(ctx_pv, {
        "overlay_texts": ["P"], "overlay_screens": ["s"], "passive_overlay_delta": ["P"], "_source_id": "src", "_source_seq": 5, "_seq": 5,
    }, authoritative_drain=True)
    assert len(d_pv or []) == 1
    assert d_pv[0]['id'] == 11
    assert '_cursor_fenced' not in d_pv[0]
    assert [p['id'] for p in ctx_pv.overlay.provisional_deliveries] == [10]

    c_f = NS(cursor=5, _prefetched_events=["bad", {"_seq": 7, "type": "narration"}, {"type": "heartbeat"}], _state_poll_serial=2)
    ctx_f = handlers.HandlerContext(c_f)
    assert op._passive_overlay_ahead_of_presentation(ctx_f, 5) is False and op._passive_overlay_ahead_of_presentation(ctx_f, 6) is True
    c_f._prefetched_events.append({"type": "narration"})
    assert op._passive_overlay_ahead_of_presentation(ctx_f, 5) is True
    c_f._prefetched_events = [{"_seq": 5, "type": "narration"}]
    assert op._passive_overlay_ahead_of_presentation(ctx_f, 5) is True
    assert op._passive_overlay_fence_still_active(ctx_f, {'_bridge_seq': 5}, release_owner_fences=True) is True
    c_f._prefetched_events = []
    assert op._passive_overlay_fence_still_active(ctx_f, {"_bridge_seq": 5}, release_owner_fences=False) is True
    assert op._passive_overlay_fence_still_active(ctx_f, {"_bridge_seq": 5}, release_owner_fences=True) is False

    ctx_dr = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    ctx_dr.overlay.last_bridge_seq = 5
    dr_events: list[Any] = [
        "non_dict",
        {"type": "game_resumed", "reason": "load", "_seq": 4},
        {"type": "dialogue", "who": "AI", "what": "Hello", "_seq": 6, "_source_id": "sh", "_source_seq": 11},
        {"type": "narration", "text": "After8", "_seq": 8, "action_id": "act1"},
        {"type": "dialogue", "who": "AI", "what": "Hello", "_seq": 9, "_source_id": "sh", "_source_seq": 14},
        {"type": "screen_content", "overlay_screens": ["term"], "overlay_texts_by_screen": {"term": ["[AI] Hello", "Mid7"]}, "passive_overlay_row_seqs_by_screen": {"term": [6, 7]}, "passive_overlay_snapshot": True, "_seq": 10},
    ]
    res_dr = NS(events=dr_events, transaction={"action_id": "act1", "_source_id": "sh", "_source_seq": 10})
    assert len(op._book_drained_overlay_events(ctx_dr, res_dr)) == 2
    dict_evs = [e for e in res_dr.events if isinstance(e, dict)]
    cb6 = [e for e in dict_evs if e.get("_seq") == 6][0]
    cb9 = [e for e in dict_evs if e.get("_seq") == 9][0]
    assert "overlay_delivery_id" in cb6 and "overlay_delivery_id" not in cb9
    assert [e.get("_seq") for e in dict_evs if e.get("type") in {"dialogue", "narration", "screen_text"}] == [6, 7, 8, 9]


def test_op6_overlay_throw_assertionerror_handlercontext_merge() -> None:
    c_mg = NS(cursor=10, _prefetched_events=[], _state_poll_serial=1, _get=lambda path, timeout=2.0: (_ for _ in ()).throw(AssertionError("should not poll live screen")))
    ctx_mg = handlers.HandlerContext(c_mg, allow_live_overlay_lookahead=False)
    out_mg: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx_mg, out_mg, screen={"overlay_texts": ["Ignored"]}, fmt="json")
    assert "screen_text" not in out_mg

    ctx_mg2 = handlers.HandlerContext(c_mg, allow_live_overlay_lookahead=True)
    ctx_mg2.overlay.clock = lambda: 50.0
    op._merge_passive_overlay_text(ctx_mg2, out_mg, screen=None, fmt="json", deadline=50.0, sample_live=True)
    assert "screen_text" not in out_mg
    # already_drained (screen_seq == client_cursor == 10): synchronizes ledger without emitting stale cached panel!
    op._merge_passive_overlay_text(ctx_mg2, out_mg, screen={"overlay_texts": ["AlreadyDrained"], "overlay_screens": ["s"], "_seq": 10}, fmt="json", sample_live=False)
    assert "screen_text" not in out_mg and ctx_mg2.overlay.text_snapshot == ["AlreadyDrained"]

    # _claim_prefetched_screen_text_snapshot & _drop_rendered_screen_occurrence_events: >4096 trim + ordered multi-row subset!
    c_pf2 = NS(
        cursor=10,
        _prefetched_events=[
            "non_dict",
            {"type": "screen_text", "texts": "not_a_list", "_seq": 11},
            {"type": "screen_text", "texts": ["Row3", "Row1"], "_seq": 11},  # wrong order -> NOT claimed!
            {"type": "screen_text", "texts": ["Row1", "Row3"], "_source_id": "sh", "_source_seq": 21},  # ordered subset -> claimed!
        ],
    )
    ctx_pf2 = handlers.HandlerContext(c_pf2)
    for idx_r in range(4096):
        ctx_pf2.overlay.rendered_screen_event_receipts[("old", "", idx_r)] = ("x",)
    op._claim_prefetched_screen_text_snapshot(ctx_pf2, {"_source_id": "sh", "_source_seq": 20, "_seq": 10}, "Row1\nRow2\nRow3")
    assert len(ctx_pf2.overlay.rendered_screen_event_receipts) == 4096
    assert ('old', '', 0) not in ctx_pf2.overlay.rendered_screen_event_receipts
    assert len(c_pf2._prefetched_events) == 3  # only the ordered subset was claimed!
    res_drop = NS(events=[
        {"type": "narration", "text": "keep"},
        {"type": "screen_text", "texts": "bad"},
        {"type": "screen_text", "texts": ["   "]},
        {"type": "screen_text", "texts": ["Row1", "Row3"], "_seq": 999},  # unknown receipt -> kept!
        {"type": "screen_text", "texts": ["Row3", "Row1"], "_seq": 11},   # wrong order -> kept!
        {"type": "screen_text", "texts": ["Row1", "Row3"], "_seq": 11},   # bridge_seq+1 ordered subset -> dropped!
    ])
    op._drop_rendered_screen_occurrence_events(ctx_pf2, res_drop)
    assert len(res_drop.events) == 5


def test_ov3_vh8_numeric_replace_post_common_equal(tmp_path: Path) -> None:
    from vnflight import overlay as ov, visual_history as vh

    # --- OVERLAY L103, L106, L118, L120, L132, L133 ---
    # L103: numeric 2-row replace with NO post-common equal anchor MUST emit [1, 2] (not [] as L135 would if L103 And->Or!)
    assert ov.passive_row_delta_indices(["T", "HP 1", "MP 2"], ["T", "HP 9", "MP 8"]) == [1, 2]
    # L118: unequal replace BEFORE the 2-row equal anchor (with a 1-row equal or 2-row replace before it) MUST return full divergence!
    assert ov.passive_row_delta_indices(
        ["T", "HP 1", "MP 2", "S1", "Row 10", "A1", "A2"],
        ["T", "HP 9", "MP 8", "S1", "Row 20", "Extra", "A1", "A2"],
    ) == [1, 2, 3, 4, 5, 6, 7]
    # L106: 1-row post-common equal + similar aligned unequal replace ("Row 10" -> "Row 20", "Extra") MUST return [1, 2, 3, 4] (not [1, 4]!)
    assert ov.passive_row_delta_indices(
        ["T", "HP 1", "S1", "Row 10"],
        ["T", "HP 9", "S1", "Row 20", "Extra"],
    ) == [1, 2, 3, 4]
    # L132/L133: low-similarity (<0.5) multi-digit numeric refresh at old_start >= 1 with appended row!
    assert ov.passive_row_delta_indices(
        ["TITLE", "HP 1", "MP 2", "A1", "A2"],
        ["TITLE", "HP 999999999999", "MP 888888888888", "A1", "A2", "NEW"],
    ) == [5]

    # --- VISUAL_HISTORY L44, L171, L207, L220/230/235, snapshot, _restore, _save, begin, attach, interleave ---
    # L44: stat(follow_symlinks=False) explicitly checked on regular file
    class _StrictStatEntry:
        name = "a" * 64 + ".png"
        path = "ok"
        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            assert follow_symlinks is False
            return True
        def stat(self, *, follow_symlinks: bool = True) -> Any:
            assert follow_symlinks is False
            return NS(st_size=77, st_mtime=100.0)
    class _Sc:
        def __enter__(self) -> list[Any]:
            return [_StrictStatEntry()]
        def __exit__(self, *a: Any) -> None:
            pass
    vh._HANDOFF_SCANS.clear()
    with patch("vnflight.visual_history.os.scandir", return_value=_Sc()):
        assert vh._handoff_bytes(tmp_path, clock=lambda: 10.0, wall_clock=lambda: 100.0) == 77

    # L171: _handoff_bytes + len(raw) > limit prevents calling _publish_if_absent at all (not staged then withdrawn!)
    raw_a = _synthetic_png_bytes(4, 4, seed=11)
    raw_b = _synthetic_png_bytes(4, 4, seed=12)
    dir_171 = tmp_path / "h171"
    vh._HANDOFF_SCANS.clear()
    with patch.dict(os.environ, {"VNFLIGHT_VISUAL_HANDOFF_DIR": str(dir_171), "VNFLIGHT_VISUAL_HANDOFF_BYTES": str(len(raw_a))}):
        vh.image_content_kwargs(base64.b64encode(raw_a).decode("ascii"), clock=lambda: 1.0, wall_clock=lambda: 100.0)
        with patch("vnflight.visual_history._publish_if_absent", side_effect=AssertionError("must not stage over budget")):
            vh.image_content_kwargs(base64.b64encode(raw_b).decode("ascii"), clock=lambda: 1.0, wall_clock=lambda: 100.0)

    # L207: non-image part without .data returns early without entering loop
    no_img_opaque = [NS(type="resource")]
    assert vh._bound_image_reply(no_img_opaque, 1) is no_img_opaque


def test_ov3_vh8_asciipyd_encode_model_dump() -> None:
    from vnflight import overlay as ov, visual_history as vh
    class _AsciiPyd:
        def __init__(self, ptype: str, *, text: str | None = None, data: str | None = None, seq: int | None = None) -> None:
            self.type = ptype
            self.text = text
            self.data = data
            self.mimeType = "image/png" if ptype == "image" else None
            self.meta = {"vnflight/visual-sequence": seq} if seq is not None else None
        def model_dump(self, *, by_alias: bool = False, exclude_none: bool = False) -> dict[str, Any]:
            d: dict[str, Any] = {"type": self.type}
            if self.text is not None:
                d["text"] = self.text
            if self.data is not None:
                d["data"] = self.data
                d["mimeType"] = self.mimeType
            if self.meta is not None:
                d["_meta" if by_alias else "meta"] = self.meta
            return d
    tu = _AsciiPyd("text", text="☃☃☃")
    iu1 = _AsciiPyd("image", data="AAAA", seq=1)
    iu2 = _AsciiPyd("image", data="BBBB", seq=2)
    sz_tu = len(json.dumps(tu.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2
    sz_iu1 = len(json.dumps(iu1.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2
    sz_iu2 = len(json.dumps(iu2.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2
    sz_ent = len(json.dumps({"sha256": "0" * 64, "mime_type": "image/png", "caption": "☃☃☃", "text_offset": 3}, ensure_ascii=True).encode("utf-8")) + 2
    b_exact = 1024 + sz_tu + len(json.dumps("☃☃☃", ensure_ascii=True).encode("utf-8")) + (sz_iu1 + sz_ent) + (sz_iu2 + sz_ent)
    assert len([p for p in vh._bound_image_reply([tu, iu1, iu2], b_exact) if p.type == "image"]) == 2
    assert len([p for p in vh._bound_image_reply([tu, iu1, iu2], b_exact - 1) if p.type == "image"]) == 1


def test_ov3_vh8_len_carried_limit_limit_none() -> None:
    from vnflight import overlay as ov, visual_history as vh

    # snapshot precision: L679 history_reset ignores consumed; L737/738/742 automatic=False ignores 8192 barrier + n==offset ignored;
    # L753 len(carried)==limit; L757 limit=None with selected; L763/764 tie-breakers; L776/781/783; L804 oversized single still; L844/845/847
    h_sp = vh.VisualHistory()
    h_sp.append(_frame(1, before_story=True))
    h_sp.append(_frame(2, after_story_id="held-2"))
    h_sp.append(_frame(3, before_story=True))
    h_sp.max_response_bytes = 100_000
    # L679: wrong epoch -> history_reset -> consumed=[1] ignored so seq 1 IS delivered!
    pg_hr = h_sp.snapshot(after="0" * 32 + ":1", automatic=True, eligibility={"anchors": [], "consumed": [1]})
    assert [f["seq"] for f in pg_hr["visual_frames"]] == [1, 3]
    # L844: seq 1 == cursor (1), seq 2 held, seq 3 > cursor -> consumed_sequences == [3] (1 excluded because 1 == cursor!)
    assert pg_hr["consumed_sequences"] == [3]
    # L738/742: consumed=[1] at after=epoch:1 (n == offset NOT counted against 8192 capacity!)
    ep = h_sp.epoch
    pg_c0 = h_sp.snapshot(
        after=f"{ep}:1",
        automatic=True,
        limit=2,
        eligibility={"anchors": ["held-2"], "consumed": [1] + list(range(10, 10 + 8190)), "deferred": []},
    )
    assert [f["seq"] for f in pg_c0["visual_frames"]] == [2, 3]  # room == 2 == len(rest), NOT > room!
    # L753: len(carried) == limit (2 == 2) -> carry_over is empty -> deferred_sequences == []!
    pg_c2 = h_sp.snapshot(
        after=f"{ep}:1",
        automatic=True,
        limit=2,
        eligibility={"anchors": ["held-2"], "consumed": [], "deferred": [2, 3]},
    )
    assert [f["seq"] for f in pg_c2["visual_frames"]] == [2, 3] and pg_c2["deferred_sequences"] == []
    # L757: selected views with reply_images=None & limit=None keeps ALL occurrences without representative dedupe!
    h_v2 = vh.VisualHistory()
    oc = "a" * 32
    h_v2.append(_frame(1, before_story=True, view_anchor=oc, view_occurrence=oc, view_kind="panel", view_stage="settled"))
    h_v2.append(_frame(2, before_story=True, view_anchor=oc, view_occurrence=oc, view_kind="panel", view_stage="settled"))
    h_v2.append(_frame(3, before_story=True, view_anchor=oc, view_occurrence=oc, view_kind="terminal", view_stage="sample", view_closing=True))
    h_v2.reply_images = None
    h_v2.max_response_bytes = 100_000
    pg_vnone = h_v2.snapshot(automatic=True, limit=None, eligibility={"anchors": [f"view:{oc}"], "consumed": []})
    assert [f["seq"] for f in pg_vnone["visual_frames"]] == [1, 2, 3]
    # L763/764: view_closing=True (even sample) beats settled non-closing! And settled seq 2 beats settled seq 1!
    assert [f["seq"] for f in h_v2.snapshot(automatic=True, limit=1, eligibility={"anchors": [f"view:{oc}"], "consumed": []})["visual_frames"]] == [3]
    h_v3 = vh.VisualHistory()
    h_v3.append(_frame(1, before_story=True, view_anchor=oc, view_occurrence=oc, view_kind="panel", view_stage="settled"))
    h_v3.append(_frame(2, before_story=True, view_anchor=oc, view_occurrence=oc, view_kind="panel", view_stage="settled"))
    h_v3.max_response_bytes = 100_000
    assert [f["seq"] for f in h_v3.snapshot(automatic=True, limit=1, eligibility={"anchors": [f"view:{oc}"], "consumed": []})["visual_frames"]] == [2]
    # L804: oversized single still goes alone in automatic=True!
    h_big_still = vh.VisualHistory()
    h_big_still.append(_frame(1, before_story=True))
    h_big_still.append(_frame(2, before_story=True))
    h_big_still.max_response_bytes = 10
    pg_bs = h_big_still.snapshot(automatic=True, limit=2, eligibility={"anchors": [], "consumed": []})
    assert [f["seq"] for f in pg_bs["visual_frames"]] == [1] and pg_bs["deferred_sequences"] == [2]

    # VisualDelivery: L923 invalid enabled_cursor; L998 origin=False cursor=None; L1010-1030; L1070 _save exact limit; L1086-1087 begin see_visuals=False; attach & interleave
    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")
    for bad_en in ("wrong_epoch:1", f"{'e'*32}:abc", f"{'e'*32}:9"):
        c_ben = NS(bridge_url="http://127.0.0.1:9", slot_prefix="/1", credential=cred, session_runtime=None,
                   visual_history=lambda bad_en=bad_en, **kw: {"latest_cursor": f"{'e'*32}:5", "enabled_cursor": bad_en})
        vd_ben = vh.VisualDelivery()
        vd_ben._baseline_since_enabled = True
        vd_ben.start_new(c_ben)
        assert vd_ben.cursor == f"{'e'*32}:5"


def test_vh8_checkpoint_limit_begin_off_and_attach_grace_deadlines(tmp_path: Path) -> None:
    from vnflight import visual_history as vh
    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")
    rt_s = tmp_path / "sv.json"
    vj_s = rt_s.with_suffix(".visual.json")
    vj_s.write_text(json.dumps({
        "version": 1, "binding": [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id], "mark": "m1", "cursor": None,
    }), encoding="utf-8")
    c_sv = NS(bridge_url="http://127.0.0.1:9", slot_prefix="/1", credential=cred, session_runtime=NS(path=str(rt_s)))
    vd_sv = vh.VisualDelivery()
    assert vd_sv._restore(c_sv, reader_mark="m1") is False
    vd_sv.cursor = f"{'e'*32}:1"
    vd_sv.story_ids.append("☃")
    vd_sv._origin = vd_sv._state([bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id], None)
    probe_cur = vd_sv._state([bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id], "0" * 32)
    exact_sv_len = len(json.dumps(dict(probe_cur, previous=vd_sv._origin), ensure_ascii=True))
    vd_sv._CHECKPOINT_LIMIT = exact_sv_len
    vd_sv._save(c_sv)
    assert "previous" in json.loads(vj_s.read_text(encoding="utf-8"))
    vd_sv._CHECKPOINT_LIMIT = exact_sv_len - 1
    vd_sv._save(c_sv)
    assert "previous" not in json.loads(vj_s.read_text(encoding="utf-8"))

    c_off = NS(see_visuals=False, visual_history=lambda **kw: (_ for _ in ()).throw(AssertionError("must not call")))
    vd_off = vh.VisualDelivery()
    assert vd_off.begin(c_off, {}) is None and vd_off._call_visuals is False
    vd_ap = vh.VisualDelivery(clock=lambda: 10.0, sleep=lambda s: None)
    assert vd_ap.attach(NS(client=c_off), "plain_str", vd_ap.scope(c_off), {}) == "plain_str"

    vd_nb = vh.VisualDelivery()
    vd_nb._needs_baseline = True
    c_nb = NS(see_visuals=True, _see_visuals_observed=True, bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None)
    c_nb.visual_history = lambda **kw: (vd_nb.reset(), {"latest_cursor": f"{'e'*32}:1"})[1]
    assert vd_nb.attach(NS(client=c_nb), {"ok": True}, vd_nb.scope(c_nb), {}) == {"ok": True}

    t_ap, p_cnt = [10.0], [0]
    def _term_vh(**kw: Any) -> dict[str, Any]:
        p_cnt[0] += 1
        if kw.get("status_only"):
            return {"visual_frames": [], "latest_cursor": f"{'e'*32}:1", "view_ready": False}
        return {"visual_frames": [], "latest_cursor": f"{'e'*32}:1", "_prepared_reply": []}
    c_tm = NS(see_visuals=True, _see_visuals_observed=True, bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, visual_history=_term_vh)
    vd_tm = vh.VisualDelivery(clock=lambda: t_ap[0], sleep=lambda s: t_ap.__setitem__(0, round(t_ap[0] + s, 4)))
    vd_tm.cursor = f"{'e'*32}:0"
    out_tm = vd_tm.attach(NS(client=c_tm, hooks=NS(format_screenshot=None), reader_continuation=NS()), {"_visual_view": {"anchor": "b" * 32, "kind": "terminal"}}, vd_tm.scope(c_tm), {})
    assert p_cnt[0] == 6 and "_visual_observations" in out_tm
    p_cnt[0] = 0
    vd_tm.attach(NS(client=c_tm, hooks=NS(format_screenshot=None), reader_continuation=NS()), {"_visual_view": {"anchor": "b" * 32, "kind": "terminal"}}, vd_tm.scope(c_tm), {})
    assert p_cnt[0] == 1

    t_exp = [10.0]
    def _exp_vh(**kw: Any) -> dict[str, Any]:
        assert kw.get("status_only") is True and kw.get("timeout", 0) > 0
        t_exp[0] = 10.5
        return {"visual_frames": [], "latest_cursor": f"{'e'*32}:1", "view_ready": True}
    c_ex = NS(see_visuals=True, _see_visuals_observed=True, bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, visual_history=_exp_vh)
    vd_ex = vh.VisualDelivery(clock=lambda: t_exp[0], sleep=lambda s: None)
    vd_ex.cursor = f"{'e'*32}:0"
    vd_ex.reset_story_ids.append("keep-on-unavail")
    out_ex = vd_ex.attach(NS(client=c_ex, hooks=NS(format_screenshot=None), reader_continuation=NS()), {"_visual_view": {"anchor": "c" * 32, "kind": "map"}}, vd_ex.scope(c_ex), {"_response_deadline": 10.2}, save=False)
    assert out_ex["_visual_observations"]["unavailable"] is True and "keep-on-unavail" in vd_ex.reset_story_ids and vd_ex._unsaved is True

    res_hdr = {"_story_render_sections": [{"channel": "text", "text": "HeaderLine"}, {"channel": "text", "text": "FirstStory", "_story_parts": [{"_story_id": "fs1"}]}]}
    pg_hdr = {"visual_frames": [{"seq": 1, "capture_sequence": 1, "image": "IM_BEFORE", "before_story": True}, {"seq": 2, "capture_sequence": 2, "image": "IM_VIEW_PARTIAL", "view_anchor": "d" * 32, "content_requirements": ["fs1", "missing_req"]}]}
    iv_hdr = vh.interleaved_visual_items("HeaderLine\nFirstStory", res_hdr, pg_hdr, enabled=True, debug=True)
    assert iv_hdr[0] == ("text", "HeaderLine\n") and iv_hdr[1] == ("image", "IM_BEFORE") and iv_hdr[-1] == ("image", "IM_VIEW_PARTIAL")
    m_item = {"version": 2, "segment": "1" * 32, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    assert [k for k, _ in vh.visual_content_items({"visual_frames": [{"seq": 1, "image": "M_IMG", "motion": m_item}]}, debug=False)] == ["motion", "image"]


def test_op7_overlay_durable_delta_fencing_and_drained_boundary_booking() -> None:
    c_op = NS(cursor=0, _prefetched_events=[], _state_poll_serial=1, _get=lambda path, timeout=2.0: (_ for _ in ()).throw(AssertionError("unexpected /screen poll")))
    ctx_op = handlers.HandlerContext(c_op)
    assert [r["text"] for r in op._book_passive_overlay_snapshot(ctx_op, {"overlay_texts": ["A", "B"], "overlay_screens": ["s"]})] == ["A", "B"]
    assert [r["text"] for r in op._book_passive_overlay_snapshot(ctx_op, {"overlay_texts": ["A", "C"], "overlay_screens": ["s"]})] == ["C"]
    op._end_passive_overlay_generation(ctx_op)
    assert ctx_op.overlay.retain_generation is False
    op._book_passive_overlay_snapshot(ctx_op, {"overlay_screens": ["a", "b"], "overlay_texts_by_screen": {"a": ["1", "2"], "b": ["x"]}})
    assert [r["text"] for r in op._book_passive_overlay_snapshot(ctx_op, {"overlay_screens": ["a"], "overlay_texts_by_screen": {"a": ["1", "3"]}}, confirm_absent=False)] == ["3"]

    ctx_128 = handlers.HandlerContext(c_op)
    op._remember_presented_callback_lines(ctx_128, {"First": [{"_seq": 0}], "Rest": [{"_seq": i} for i in range(1, 128)]})
    assert len(ctx_128.overlay.presented_callback_lines) == 128 and ctx_128.overlay.presented_callback_lines[0]["line"] == "First"

    ctx_dd = handlers.HandlerContext(c_op)
    ctx_dd.overlay.durable_receipts[("src", "5", 0)] = None
    ctx_dd.overlay.pending_deliveries.append({"id": 100, "text": "DupHeld", "_durable_receipt": ("src", "5", 0), "_cursor_fenced": True})
    ctx_dd.overlay.recovered_occurrences[(5, "RecHeld", 0)] = None
    ctx_dd.overlay.pending_deliveries.append({"id": 101, "text": "RecHeld", "_recovered_occurrence": (5, "RecHeld", 0), "_cursor_fenced": True})
    ctx_dd.overlay.provisional_deliveries.extend([{"id": 201, "text": "ProvHeld", "screen_key": ("other",)}, {"id": 202, "text": "ProvHeld", "screen_key": ("s",)}])
    ctx_dd.overlay.pending_deliveries.append({"id": 202, "text": "ProvHeld", "_cursor_fenced": True})
    out_dd = op._book_durable_passive_overlay_delta(ctx_dd, {
        "overlay_texts": ["DupHeld", "RecHeld", "ProvHeld", "BrandNew"], "overlay_screens": ["s"],
        "passive_overlay_delta": ["DupHeld", "RecHeld", "ProvHeld", "BrandNew"], "_source_id": "src", "_seq": 5,
    }, authoritative_drain=True)
    assert [r["text"] for r in (out_dd or [])] == ["DupHeld", "RecHeld", "ProvHeld", "BrandNew"]
    assert [r for r in (out_dd or []) if r["text"] == "BrandNew"][0]["id"] == -(5 * 10000 + 3 + 1)

    ctx_up = handlers.HandlerContext(c_op)
    ctx_up.overlay.provisional_deliveries = [{"id": 301, "text": "U", "screen_key": ("wrong",)}, {"id": 302, "text": "U", "screen_key": ("right",)}]
    ctx_up.overlay.pending_deliveries = [{"id": 302, "text": "U"}]
    out_up = op._book_durable_passive_overlay_delta(ctx_up, {"overlay_texts": ["U", "U2"], "overlay_screens": ["right"], "passive_overlay_delta": ["U", "U2"]}, authoritative_drain=True)
    assert [r["text"] for r in (out_up or [])] == ["U", "U2"] and [p["id"] for p in ctx_up.overlay.provisional_deliveries] == [301]

    ctx_f0 = handlers.HandlerContext(NS(cursor=0, _prefetched_events=[], _state_poll_serial=1))
    assert op._passive_overlay_ahead_of_presentation(ctx_f0, 0) is True
    assert op._passive_overlay_fence_still_active(ctx_f0, {'_bridge_seq': 0}, release_owner_fences=True) is True
    ctx_f1 = handlers.HandlerContext(NS(cursor=5, _prefetched_events=[], _state_poll_serial=1))
    ctx_f1.overlay.timeline_source_sequences["sh"] = 10
    recs_f1 = [{"id": 1, "text": "Safe", "_bridge_seq": 4}, {"id": 2, "text": "Ahead", "_bridge_seq": 6}]
    op._fence_latest_passive_overlay_deliveries(ctx_f1, recs_f1, {"_source_id": "sh", "_source_seq": 10})
    assert "_cursor_fenced" not in recs_f1[0] and recs_f1[1].get("_cursor_fenced") is True and "_cursor_fenced_source_id" not in recs_f1[1]

    ctx_bd = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    ctx_bd.overlay.last_bridge_seq = 2
    ctx_bd.overlay.text_snapshot = ["Old"]
    ctx_bd.overlay.screen_key = ("s",)
    ctx_bd.overlay.schema_mode = "aggregate"
    evs_bd = [
        {"type": "screen_content", "overlay_texts": [], "passive_overlay_snapshot": True, "_seq": 2},
        {"type": "screen_content", "overlay_texts": ["Pre"], "overlay_screens": ["s"], "passive_overlay_snapshot": True, "_seq": 3},
        {"type": "screen_content", "overlay_texts": ["Pre"], "overlay_screens": ["s"], "passive_overlay_snapshot": True, "_seq": 3},
        {"type": "game_started", "_seq": 3},
        {"type": "screen_content", "overlay_texts": ["Held1"], "overlay_screens": ["s"], "passive_overlay_snapshot": True, "_seq": 4},
        {"type": "screen_content", "overlay_texts": ["Held1", "Held2"], "overlay_screens": ["s"], "passive_overlay_snapshot": True, "_seq": 5},
    ]
    deliv_bd = op._book_drained_overlay_events(ctx_bd, NS(events=evs_bd, transaction={}))
    assert [r["text"] for r in deliv_bd] == ["Pre"] and all(k not in deliv_bd[0] for k in op._OVERLAY_LEDGER_RECORD_KEYS)
    assert [r["text"] for r in ctx_bd.overlay.pending_deliveries] == ["Held1", "Held2"]


def test_op7_vh8_close_timeout_active_invocation_and_checkpoint_restore(tmp_path: Path) -> None:
    from vnflight import overlay as ov, visual_history as vh
    seen_to: list[float] = []
    seen_sl: list[float] = []
    c_to = NS(cursor=10, _prefetched_events=[], _state_poll_serial=1, _get=lambda path, timeout=2.0: (seen_to.append(round(timeout, 2)), (200, {"screen": {}}))[1])
    ctx_to = handlers.HandlerContext(c_to)
    t_to = [100.0]
    ctx_to.overlay.clock = lambda: t_to[0]
    ctx_to.overlay.sleep = lambda s: (seen_sl.append(round(s, 2)), t_to.__setitem__(0, round(t_to[0] + s, 3)))[1]
    assert op._confirm_passive_overlay_closed(ctx_to, deadline=101.0) is None and seen_to == [0.8] and seen_sl == [0.2]
    t_to[0] = 100.0
    assert op._confirm_passive_overlay_closed(ctx_to, deadline=100.1) is op._OVERLAY_CLOSE_UNKNOWN and seen_sl == [0.2, 0.1]

    c_inv = NS(cursor=10, _prefetched_events=[], _state_poll_serial=2, _get=lambda path, timeout=2.0: (200, {"screen": {}}))
    ctx_inv = handlers.HandlerContext(c_inv)
    ctx_inv.overlay.pending_deliveries = [{"id": 1, "text": "FencedRow", "_bridge_seq": 5, "_cursor_fenced": True}]
    tok_inv = op._ACTIVE_PRESENTATION_INVOCATION.set(id(ctx_inv))
    try:
        out_inv: dict[str, Any] = {}
        op._merge_passive_overlay_text(ctx_inv, out_inv, fmt="json", sample_live=False, release_owner_fences=None)
        assert "screen_text" not in out_inv and len(ctx_inv.overlay.pending_deliveries) == 1
    finally:
        op._ACTIVE_PRESENTATION_INVOCATION.reset(tok_inv)

    ctx_hm = handlers.HandlerContext(c_inv)
    ctx_hm.overlay.presented_callback_lines = [{"line": "Mirrored", "seq": 1, "aged": False}]
    ctx_hm.overlay.pending_deliveries = [{"id": 1, "text": "KeepHeld", "_bridge_seq": 1}, {"id": 2, "text": "Mirrored", "_bridge_seq": 2}]
    out_hm: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx_hm, out_hm, screen={"overlay_texts": ["FreshLive"], "overlay_screens": ["s"]}, fmt="json", sample_live=False)
    assert out_hm["screen_text"] == ["KeepHeld", "FreshLive"]

    ctx_dup = handlers.HandlerContext(c_inv)
    op._claim_prefetched_screen_text_snapshot(ctx_dup, {"_seq": 20}, "Row1\nRow2")
    res_dup = NS(events=[{"type": "screen_text", "texts": ["Row1", "Row1"], "_seq": 21}])
    op._drop_rendered_screen_occurrence_events(ctx_dup, res_dup)
    assert len(res_dup.events) == 1

    assert ov.passive_row_delta_indices(["T", "HP 1", "MP 2"], ["T", "INS", "HP 9", "MP 8"]) == [1, 2, 3]
    assert ov.passive_row_delta_indices(["T", "HP 1", "S1"], ["T", "HP 9", "S1", "INS"]) == [1, 2, 3]

    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")
    rt_s = tmp_path / "sv2.json"
    vj_s = rt_s.with_suffix(".visual.json")
    c_sv = NS(bridge_url="http://127.0.0.1:9", slot_prefix="/1", credential=cred, session_runtime=NS(path=str(rt_s)))
    b_list = [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id]
    vj_s.write_text(json.dumps({"version": 1, "binding": b_list, "mark": "m1", "cursor": f"{'e'*32}:3", "previous": {"version": 1, "binding": b_list, "mark": None, "cursor": "NOT_A_VALID_CURSOR"}}), encoding="utf-8")
    assert vh.VisualDelivery()._restore(c_sv, reader_mark=None) is False
    vj_s.write_text(json.dumps({"version": 1, "binding": b_list, "mark": "m8192", "cursor": f"{'e'*32}:3", "consumed": [1] * 8192, "deferred": [2] * 8192, "story_ids": ["a"] * 8192, "reset_story_indices": list(range(8192)), "previous": {"mark": "old"}}), encoding="utf-8")
    vd_8k = vh.VisualDelivery()
    vd_8k._restore(c_sv)
    assert len(vd_8k.consumed) == 8192
    assert len(vd_8k.deferred) == 8192
    assert len(vd_8k.story_ids) == 8192
    assert len(vd_8k.reset_story_ids) == 8192
    assert vd_8k._persisted is not None and vd_8k._persisted.get("mark") == "m8192" and "previous" not in vd_8k._persisted
    vj_s.write_text(json.dumps({"version": 1, "binding": b_list, "cursor": f"{'e'*32}:3", "story_ids": [123]}), encoding="utf-8")
    vd_badid = vh.VisualDelivery()
    vd_badid._restore(c_sv)
    assert len(vd_badid.story_ids) == 0

    vd_asc = vh.VisualDelivery()
    vd_asc.cursor = f"{'e'*32}:1"
    vd_asc.story_ids.append("☃" * 20)
    vd_asc._origin = vd_asc._state(b_list, None)
    cur_asc = vd_asc._state(b_list, "0" * 32)
    len_utf8 = len(json.dumps(dict(cur_asc, previous=vd_asc._origin), ensure_ascii=False))
    len_ascii = len(json.dumps(dict(cur_asc, previous=vd_asc._origin), ensure_ascii=True))
    assert len_utf8 < len_ascii
    vd_asc._CHECKPOINT_LIMIT = len_utf8
    vd_asc._save(c_sv)
    assert "previous" not in json.loads(vj_s.read_text(encoding="utf-8"))


def test_ov3_vh8_throw_assertionerror_visualdelivery_begin() -> None:
    from vnflight import overlay as ov, visual_history as vh
    c_bare = NS(bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None,
                visual_history=lambda **kw: (_ for _ in ()).throw(AssertionError("bare client must not fetch")))
    vd_bare = vh.VisualDelivery()
    assert vd_bare.begin(c_bare, {}) is None and vd_bare._call_visuals is False
    bare_sc = vd_bare.scope(c_bare)
    vd_bare.generation += 1  # mid-call reset on bare client with no visuals -> must NOT credit reset_story_ids!
    res_b = {"story": ["S"], "_story_rows": [{"_story_parts": [{"_story_id": "no-credit"}]}]}
    assert vd_bare.attach(NS(client=c_bare), res_b, bare_sc, {}) == res_b
    assert "no-credit" not in vd_bare.reset_story_ids
    with patch("vnflight.reader_continuation.disable_reader") as spy_d2:
        assert vd_bare.attach(NS(client=c_bare), {"x": 1}, vd_bare.scope(c_bare), {}) == {"x": 1}
        assert spy_d2.call_count == 0
    # Mid-call reset when client.see_visuals IS True continues and fetches visual_history (L1136)!
    c_mid_on = NS(bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, see_visuals=True,
                  visual_history=lambda **kw: {"visual_frames": [{"seq": 1, "image": "IM"}], "latest_cursor": f"{'e'*32}:1", "next_cursor": f"{'e'*32}:1"})
    vd_mon = vh.VisualDelivery()
    sc_mon = vd_mon.scope(c_mid_on)
    vd_mon.generation += 1
    out_mon = vd_mon.attach(NS(client=c_mid_on, hooks=NS(format_screenshot=None), reader_continuation=NS()), res_b, sc_mon, {})
    assert "_visual_observations" in out_mon

    # L1157 (slot_prefix changes during _needs_baseline), L1174 (top-level presentation beats nested wait), L1182 (non-str anchor),
    # L1199/1217/1218/1225/1226/1227/1229, L1270/1276/1278, L1307, L1360, interleave L1404/1424/1425/1450/1455/1460/1476/1477/1497
    vd_sb = vh.VisualDelivery()
    vd_sb._needs_baseline = True
    c_sb = NS(bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, see_visuals=True)
    def _rebind_vh(**kw: Any) -> dict[str, Any]:
        c_sb.slot_prefix = "/2"
        return {"latest_cursor": f"{'e'*32}:1"}
    c_sb.visual_history = _rebind_vh
    assert vd_sb.attach(NS(client=c_sb), {"k": 1}, vd_sb.scope(c_sb), {}) == {"k": 1}

    seen_kws: list[dict[str, Any]] = []
    t_kw = [20.0]
    def _kw_vh(**kw: Any) -> dict[str, Any]:
        seen_kws.append(dict(kw))
        if len(seen_kws) == 1:
            return {"visual_frames": [], "latest_cursor": f"{'e'*32}:1", "view_ready": False}
        if len(seen_kws) == 2:
            return {"visual_frames": [], "latest_cursor": f"{'e'*32}:1", "view_ready": True}
        return {"visual_frames": [{"seq": 1, "image": "X"}], "latest_cursor": f"{'e'*32}:1", "next_cursor": f"{'e'*32}:1"}
    c_kw = NS(bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, see_visuals=True, visual_history=_kw_vh)
    vd_kw = vh.VisualDelivery(clock=lambda: t_kw[0], sleep=lambda s: t_kw.__setitem__(0, round(t_kw[0] + s, 3)))
    vd_kw.cursor = f"{'e'*32}:0"
    res_top: dict[str, Any] = {"wait": {}}
    set_presentation(res_top, snapshot={}, decision={}, visual_view={"anchor": "1" * 32, "kind": "map"})
    set_presentation(res_top["wait"], snapshot={}, decision={}, visual_view={"anchor": "2" * 32, "kind": "terminal"})
    # Double-failing prepare with view_anchor vs without view_anchor/delivered!
    vd_kw.attach(NS(client=c_kw, hooks=NS(format_screenshot=None), reader_continuation=NS(),
                    visual_reply_prepare=lambda *a: (_ for _ in ()).throw(RuntimeError("fail"))),
                 res_top, vd_kw.scope(c_kw), {"_response_deadline": 20.4}, save=False)
    assert seen_kws[0]["view"] == "1" * 32 and seen_kws[1]["automatic"] is True and round(seen_kws[1]["timeout"], 2) == 0.35
    assert seen_kws[2]["automatic"] is True and round(seen_kws[2]["timeout"], 2) == 0.35 and vd_kw._unsaved is True


def test_ov3_vh8_empty_anchor_view_eligibility_anchors() -> None:
    from vnflight import overlay as ov, visual_history as vh
    # Empty str anchor ("") must NOT append 'view:' to eligibility['anchors'] (L1182 And->Or) + failing prepare without delivered/view_anchor -> _unsaved False!
    seen_elig: list[Any] = []
    c_nstr = NS(bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, see_visuals=True,
                visual_history=lambda **kw: (seen_elig.append(kw.get("eligibility")), {"visual_frames": [{"seq": 1, "image": "X"}], "latest_cursor": f"{'e'*32}:1", "next_cursor": f"{'e'*32}:1"})[1])
    vd_ns = vh.VisualDelivery()
    vd_ns.attach(NS(client=c_nstr, hooks=NS(format_screenshot=None), reader_continuation=NS(),
                    visual_reply_prepare=lambda *a: (_ for _ in ()).throw(RuntimeError("fail"))),
                 {"_visual_view": {"anchor": ""}}, vd_ns.scope(c_nstr), {}, save=False)
    assert seen_elig == [{"anchors": [], "consumed": [], "deferred": [], "current_view": ""}] and getattr(vd_ns, "_unsaved", False) is False
    # Retry prepare failing AFTER _drop_unpreparable_frames returns True (L1276, L1278)!
    prep_step = [0]
    def _fail_retry(t: Any, a: Any, r: Any, pg: dict[str, Any]) -> str:
        prep_step[0] += 1
        if prep_step[0] == 1:
            raise RuntimeError("initial")
        if any(f.get("image") == "BAD" for f in pg.get("visual_frames", [])):
            raise RuntimeError("bad frame")
        if prep_step[0] >= 5:
            raise RuntimeError("retry failed too")
        return "ok"
    c_fr = NS(bridge_url="u", slot_prefix="/1", credential=None, session_runtime=None, see_visuals=True,
              visual_history=lambda **kw: {"visual_frames": [{"seq": 1, "image": "GOOD"}, {"seq": 2, "image": "BAD"}], "latest_cursor": f"{'e'*32}:2"})
    vd_fr = vh.VisualDelivery()
    out_fr = vd_fr.attach(NS(client=c_fr, hooks=NS(format_screenshot=None), reader_continuation=NS(), visual_reply_prepare=_fail_retry),
                          {}, vd_fr.scope(c_fr), {}, save=False)
    assert out_fr["_visual_observations"] == {"unavailable": True} and getattr(vd_fr, "_unsaved", False) is False

    # L1307 & L1360
    pg_1307 = {"visual_frames": [{"seq": 1, "image": "BAD"}], "_prepared_reply": "stale"}
    assert vh._drop_unpreparable_frames(
        lambda t, a, r, tr: (_ for _ in ()).throw(RuntimeError("bad")) if ("_prepared_reply" in tr or tr["visual_frames"]) else "ok",
        "t", {}, {}, pg_1307,
    ) is True
    assert vh._section_story_ids({"_story_parts": ["bad", {"_story_id": 123}, {"_story_id": ""}, {"_story_id": "ok"}]}) == ["ok"]


def test_ov3_vh8_match_index_text_starts_wait() -> None:
    from vnflight import overlay as ov, visual_history as vh
    c_op = NS(cursor=0, _prefetched_events=[], _state_poll_serial=1,
              _get=lambda path, timeout=2.0: (_ for _ in ()).throw(AssertionError("unexpected /screen poll")))
    res_l0 = {
        "_story_render_sections": [
            {"channel": "text", "text": "B", "_story_parts": [{"_story_id": "dup_b"}]},  # appears at end, after "A" at index 0!
            {"channel": "text", "text": "Missing", "_story_parts": [{"_story_id": "miss"}]},
            {"channel": "text", "text": "A", "_visual_content_tokens": ["tok_a"]},  # at index 0 -> found == 0!
            {"channel": "text", "text": "Wait.", "_story_parts": [{"_story_id": "w_exact"}]},  # "Wait. extra" is at line 1, exact "Wait." at line 2!
            {"channel": "text", "text": "B", "_story_parts": [{"_story_id": "real_b"}]},
        ]
    }
    txt_l0 = "A\nWait. extra\nWait.\nB"
    m_cur = {"version": 2, "segment": "8" * 32, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    pg_l0 = {
        "_previous_story_ids": ["prev_only", "w_exact"],
        "visual_frames": [
            {"seq": 1, "image": "IM_PREV", "after_story_id": "prev_only"},  # anchor in previous -> placed at first_story (0)!
            {"seq": 2, "image": "IM_TOK", "content_requirements": ["tok_a"]},
            {"seq": 3, "image": "IM_W", "after_story_id": "w_exact", "motion": m_cur},  # in BOTH previous and current_ids -> _earlier_narration is False!
            {"seq": 4, "image": "IM_V_EMPTY", "view_anchor": "f" * 32, "content_requirements": []},  # empty requirements -> stays at end!
        ],
    }
    iv_l0 = vh.interleaved_visual_items(txt_l0, res_l0, pg_l0, enabled=True)
    assert iv_l0[0] == ("image", "IM_PREV") and iv_l0[-1] == ("image", "IM_V_EMPTY")
    assert [v["_earlier_narration"] for k, v in iv_l0 if k == "motion"] == [False]
    # Exact match at index 0 when text starts with "Wait.\n..."
    iv_at0 = vh.interleaved_visual_items(
        "Wait. extra\nWait.",
        {"_story_render_sections": [{"channel": "text", "text": "Wait.", "_story_parts": [{"_story_id": "w0"}]}]},
        {"visual_frames": [{"seq": 1, "image": "IM0", "after_story_id": "w0"}]},
        enabled=True,
    )
    assert iv_at0 == [("text", "Wait. extra\nWait."), ("image", "IM0")]

    # --- OVERLAY_PRESENTATION surgical kills ---
    # L190 preserve_presented_table=True vs False; L607-609/632; L825 aggregate non-prefix shorter panel; L976/985/988; L1078-1111 missed-event continues
    c_pres = NS(presented_decision={"id": "keep", "controls": [{"number": 1}]}, _last_delivered_actionable_screen=None, _last_delivered_actionable_screen_signature=(), _acted_request_id=None)
    ctx_pres = handlers.HandlerContext(c_pres)
    op._reset_timeline_context(ctx_pres, preserve_number_table=True)
    assert c_pres.presented_decision is not None
    op._reset_timeline_context(ctx_pres, preserve_number_table=False)
    assert c_pres.presented_decision is None

    assert op._passive_overlay_rows_by_screen({"overlay_texts_by_screen": "bad"}) == []
    assert op._passive_overlay_rows_by_screen({"overlay_screens": None, "overlay_texts_by_screen": {"ok": ["R"]}}) == [("ok", ["R"])]
    assert op._passive_overlay_key({"overlay_screens": ["s1"], "overlay_generations": {"s1": 3}}) != op._passive_overlay_key({"overlay_screens": ["s1"], "overlay_generations": None})
    ctx_agg = handlers.HandlerContext(c_op)
    op._book_passive_overlay_snapshot(ctx_agg, {"overlay_texts": ["A", "B"], "overlay_screens": ["s"]})
    assert [r["text"] for r in op._book_passive_overlay_snapshot(ctx_agg, {"overlay_texts": ["DIFF"], "overlay_screens": ["s"]})] == ["DIFF"]

    # L988 _source_seq=0 (not None!) + aggregate missed-event recovery continues (L1083, L1094, L1096, L1102, L1104, L1106)
    ctx_m = handlers.HandlerContext(c_op)
    op._book_durable_passive_overlay_delta(ctx_m, {
        "overlay_texts": ["Base"],
        "overlay_screens": ["s"],
        "passive_overlay_row_seqs": [1],
        "passive_overlay_delta": ["Base"],
        "_source_seq": 0,
        "_seq": 1,
    })
    assert ("", "0", 0) in ctx_m.overlay.durable_receipts
    ctx_m.overlay.provisional_deliveries.append({"id": 99, "text": "ProvSkip", "_bridge_seq": 3, "screen_key": ("s",)})
    rec_m = op._book_durable_passive_overlay_delta(ctx_m, {
        "overlay_texts": ["Base", "Dup", "Dup", "ProvSkip", "RecTail"],
        "overlay_screens": ["s"],
        "passive_overlay_row_seqs": [1, 4, 4, 3, 2],
        "passive_overlay_delta": ["Dup"],
        "_seq": 4,
    })
    # "Dup" at seq 4 (durable) + 2nd "Dup" at seq 4 (recovered) + "RecTail" at seq 2 (recovered & sorted first by _bridge_seq!)
    assert [r["text"] for r in (rec_m or [])] == ["RecTail", "Dup", "Dup"]


def test_ov3_vh8_contributor_generation_mismatch_contributor_foll() -> None:
    c_op = NS(cursor=0, _prefetched_events=[], _state_poll_serial=1,
              _get=lambda path, timeout=2.0: (_ for _ in ()).throw(AssertionError("unexpected /screen poll")))

    # Contributor generation mismatch on 1st contributor followed by missed-event recovery on 2nd contributor (L1094 continue -> break!)
    ctx_cm = handlers.HandlerContext(c_op)
    op._book_durable_passive_overlay_delta(ctx_cm, {
        "overlay_screens": ["c1", "c2"],
        "overlay_texts_by_screen": {"c1": ["X1"], "c2": ["Y1"]},
        "overlay_generations": {"c1": 1, "c2": 1},
        "passive_overlay_row_seqs_by_screen": {"c1": [1], "c2": [1]},
        "passive_overlay_delta": ["X1", "Y1"],
        "_seq": 1,
    })
    rec_cm = op._book_durable_passive_overlay_delta(ctx_cm, {
        "overlay_screens": ["c1", "c2"],
        "overlay_texts_by_screen": {"c1": ["X_gen2"], "c2": ["Y1", "Y2_missed", "Y3"]},
        "overlay_generations": {"c1": 2, "c2": 1},
        "passive_overlay_row_seqs_by_screen": {"c1": [2], "c2": [1, 2, 3]},
        "passive_overlay_delta": ["Y3"],
        "_seq": 3,
    })
    assert [r["text"] for r in (rec_cm or [])] == ["Y2_missed", "Y3"]


def test_ov3_vh8_unsequenced_callback_pairing_passive_overlay_sna() -> None:
    c_op = NS(cursor=0, _prefetched_events=[], _state_poll_serial=1,
              _get=lambda path, timeout=2.0: (_ for _ in ()).throw(AssertionError("unexpected /screen poll")))

    # _book_drained_overlay_events_locked: belongs_to_transaction (action_id mismatch excluded, source_seq == after excluded),
    # unsequenced game_started reset, overlay_active=True untouched, passive_overlay_snapshot=False with rows booked, retain_generation kept on empty,
    # unsequenced callback pairing + passive_overlay_snapshot=True, and greatest_prior_seq > event_seq sort!
    ctx_d2 = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    ctx_d2.overlay.text_snapshot = ["Stale"]
    evs_d2: list[Any] = [
        {"type": "game_started"},  # unsequenced -> resets Stale!
        {"type": "screen_content", "overlay_texts": ["Blocked"], "overlay_active": True, "_seq": 1},  # untouched!
        {"type": "dialogue", "who": "AI", "what": "Foreign", "action_id": "other", "_source_id": "sh", "_source_seq": 11},  # excluded!
        {"type": "dialogue", "who": "AI", "what": "AtBoundary", "_source_id": "sh", "_source_seq": 10},  # == 10 excluded!
        {"type": "dialogue", "who": "AI", "what": "UnseqPair", "_source_id": "sh", "_source_seq": 11},  # unsequenced callback -> paired!
        {"type": "narration", "text": "Ahead9", "_seq": 9, "action_id": "a1"},
        {"type": "screen_content", "overlay_texts": ["[AI] UnseqPair", "UnseqRow"], "overlay_retained_screens": ["s"], "overlay_screens": ["s"], "_seq": 7},  # passive_overlay_snapshot absent, inherits _seq=7 < 9 -> sorted before Ahead9!
        {"type": "screen_content", "overlay_texts": [], "passive_overlay_snapshot": True, "_seq": 10},  # retain_generation=True -> keeps snapshot!
    ]
    res_d2 = NS(events=evs_d2, transaction={"action_id": "a1", "_source_id": "sh", "_source_seq": 10})
    op._book_drained_overlay_events(ctx_d2, res_d2)
    pair_cb = [e for e in res_d2.events if e.get("what") == "UnseqPair"][0]
    assert pair_cb.get("passive_overlay_snapshot") is True
    assert [e.get("_seq") for e in res_d2.events if e.get("type") in {"screen_text", "narration"}] == [7, 9]
    assert ctx_d2.overlay.text_snapshot == ["[AI] UnseqPair", "UnseqRow"]

    # _merge_passive_overlay_text_locked: live deadline timeout math, clock expiring between L1621 and L1624, source_position_unseen overriding already_drained,
    # retain_generation skipping close poll, and _claim_prefetched_screen_text_snapshot source-only vs bridge-only!
    live_to: list[float] = []
    c_lv = NS(cursor=10, _prefetched_events=[], _state_poll_serial=1,
              _get=lambda path, timeout=2.0: (live_to.append(round(timeout, 2)), (200, {"screen": {}}))[1])
    ctx_lv = handlers.HandlerContext(c_lv, allow_live_overlay_lookahead=True)
    ctx_lv.overlay.clock = lambda: 50.25
    op._merge_passive_overlay_text(ctx_lv, {}, screen=None, fmt="json", deadline=51.0, sample_live=True)
    assert live_to == [0.75]
    ticks = iter([50.0, 51.0])
    ctx_lv.overlay.clock = lambda: next(ticks)
    op._merge_passive_overlay_text(ctx_lv, {}, screen=None, fmt="json", deadline=51.0, sample_live=True)
    assert live_to == [0.75]  # second call skipped because remaining == 0 on L1625!
    # retain_generation=True with empty screen skips _confirm_passive_overlay_closed!
    ctx_lv.overlay.clock = lambda: 10.0
    ctx_lv.overlay.text_snapshot = ["Retained"]
    ctx_lv.overlay.retain_generation = True
    op._merge_passive_overlay_text(ctx_lv, {}, screen={}, fmt="json", sample_live=False)
    assert live_to == [0.75]
    # source_position_unseen overrides already_drained (screen_seq == cursor == 10, but _source_seq=5 > seen 0 -> fenced in pending_deliveries!)
    op._merge_passive_overlay_text(ctx_lv, {}, screen={"overlay_texts": ["Retained", "UnseenSrc"], "_seq": 10, "_source_id": "sh", "_source_seq": 5}, fmt="json", sample_live=False)
    assert [r["text"] for r in ctx_lv.overlay.pending_deliveries] == ["UnseenSrc"]

    # _claim_prefetched_screen_text_snapshot: source-only vs bridge-only & non-screen_text ignored
    c_so = NS(cursor=10, _prefetched_events=[
        {"type": "narration", "texts": ["S1"], "_source_id": "sh", "_source_seq": 6},
        {"type": "screen_text", "texts": ["S1"], "_source_id": "sh", "_source_seq": 6},
    ])
    ctx_so = handlers.HandlerContext(c_so)
    op._claim_prefetched_screen_text_snapshot(ctx_so, {"_source_id": "sh", "_source_seq": 5}, "S1")
    assert len(c_so._prefetched_events) == 1 and c_so._prefetched_events[0]["type"] == "narration"
    c_bo = NS(cursor=10, _prefetched_events=[
        {"type": "screen_text", "texts": ["B1"], "_source_seq": 1},
        {"type": "screen_text", "texts": ["B1"], "_seq": 11},
    ])
    ctx_bo = handlers.HandlerContext(c_bo)
    op._claim_prefetched_screen_text_snapshot(ctx_bo, {"_seq": 10}, "B1")
    assert len(c_bo._prefetched_events) == 1 and "_seq" not in c_bo._prefetched_events[0]

    # Extra 15 overlay_presentation kills so BOTH specs individually >= 95.0% pure assertion kills!
    out_mdr: dict[str, Any] = {"_overlay_deliveries": [{"id": 1, "text": "a", "channel": "story"}]}
    op._merge_overlay_delivery_records(out_mdr, [{"id": "bad", "text": "a", "channel": "story"}, {"id": 1, "text": "a", "channel": "story"}, {"id": 2, "text": "b", "channel": "story"}])
    assert [r["id"] for r in out_mdr["_overlay_deliveries"]] == [1, 2]

    # Equal panel updates retain_generation (L825 Lt->LtE) and contributor equal rows update retained (L769 Lt->LtE)
    ctx_eq = handlers.HandlerContext(c_op)
    op._book_passive_overlay_snapshot(ctx_eq, {"overlay_texts": ["A", "B"], "overlay_screens": ["s"]})
    assert ctx_eq.overlay.retain_generation is False
    op._book_passive_overlay_snapshot(ctx_eq, {"overlay_texts": ["A", "B"], "overlay_screens": ["s"], "overlay_retained_screens": ["s"]})
    assert ctx_eq.overlay.retain_generation is True

    # L1223 unsequenced prefetched narration vs heartbeat in _passive_overlay_fence_still_active
    c_f2 = NS(cursor=10, _prefetched_events=[{"type": "heartbeat"}], _state_poll_serial=1)
    ctx_f2 = handlers.HandlerContext(c_f2)
    assert op._passive_overlay_fence_still_active(ctx_f2, {"_bridge_seq": 5}, release_owner_fences=True) is False
    c_f2._prefetched_events = [{"type": "narration"}]
    assert op._passive_overlay_fence_still_active(ctx_f2, {"_bridge_seq": 5}, release_owner_fences=True) is True

    # Assert Foreign and AtBoundary were excluded from presented_callback_lines in ctx_d2 (L1347, L1352)
    assert [e["line"] for e in ctx_d2.overlay.presented_callback_lines] == ["Ahead9"]


def test_ov3_vh8_event_seq_last_bridge_seq_resets_snapshot_unsequ() -> None:
    c_inv = NS(cursor=10, _prefetched_events=[], _state_poll_serial=2, _get=lambda path, timeout=2.0: (200, {"screen": {}}))

    # L1380 exact event_seq == last_bridge_seq resets snapshot; L1430/1459 unsequenced screen_content + sequenced callback; L1463/1464/1488 relocated_overlay_ids
    ctx_d3 = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    ctx_d3.overlay.last_bridge_seq = 5
    ctx_d3.overlay.text_snapshot = ["MustReset"]
    evs_d3: list[Any] = [
        {"type": "game_started", "_seq": 5},
        {"type": "dialogue", "who": "AI", "what": "SeqCb", "_seq": 9, "action_id": "a1"},
        {"type": "screen_content", "overlay_texts": ["[AI] SeqCb", "NoSeqRow"], "passive_overlay_snapshot": True},  # no _seq at all!
    ]
    res_d3 = NS(events=evs_d3, transaction={"action_id": "a1"})
    op._book_drained_overlay_events(ctx_d3, res_d3)
    syn_noseq = [e for e in res_d3.events if e.get("type") == "screen_text"][0]
    assert "_seq" not in syn_noseq

    ctx_rel = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    op._book_passive_overlay_snapshot(ctx_rel, {"overlay_texts": ["Old0"], "overlay_screens": ["s"], "passive_overlay_row_seqs": [0]})
    evs_rel: list[Any] = [
        {"type": "narration", "text": "At2", "_seq": 2},
        {"type": "screen_content", "overlay_texts": ["Old0", "Early1"], "overlay_screens": ["s"], "passive_overlay_row_seqs": [0, 1], "passive_overlay_snapshot": True, "_seq": 5},
    ]
    res_rel = NS(events=evs_rel, transaction={})
    op._book_drained_overlay_events(ctx_rel, res_rel)
    assert [e.get("_seq") for e in res_rel.events if e.get("type") in {"screen_text", "narration"}] == [1, 2]

    # L1612 explicit release_owner_fences=True while invocation var set; L1619 allow_live_overlay_lookahead=False with screen=None; L1621 now==deadline
    ctx_inv2 = handlers.HandlerContext(c_inv)
    ctx_inv2.overlay.pending_deliveries = [{"id": 1, "text": "RelRow", "_bridge_seq": 5, "_cursor_fenced": True}]
    tok2 = op._ACTIVE_PRESENTATION_INVOCATION.set(id(ctx_inv2))
    try:
        out_inv2: dict[str, Any] = {}
        op._merge_passive_overlay_text(ctx_inv2, out_inv2, fmt="json", sample_live=False, release_owner_fences=True)
        assert out_inv2["screen_text"] == ["RelRow"]
    finally:
        op._ACTIVE_PRESENTATION_INVOCATION.reset(tok2)

    c_nopol = NS(cursor=10, _prefetched_events=[], _state_poll_serial=1,
                 _get=lambda path, timeout=2.0: (_ for _ in ()).throw(AssertionError("must not poll")))
    ctx_nolook = handlers.HandlerContext(c_nopol, allow_live_overlay_lookahead=False)
    op._merge_passive_overlay_text(ctx_nolook, {}, screen=None, fmt="json", sample_live=True)
    ctx_eqdl = handlers.HandlerContext(c_nopol, allow_live_overlay_lookahead=True)
    ctx_eqdl.overlay.clock = lambda: 50.0
    op._merge_passive_overlay_text(ctx_eqdl, {}, screen=None, fmt="json", deadline=50.0, sample_live=True)

    # L1943 duplicate ["Row1", "Row1"] against ("Row0", "Row1", "Row2") where index==1 -> 1-1==0 finds "Row1" again if mutated!
    ctx_dup2 = handlers.HandlerContext(c_inv)
    op._claim_prefetched_screen_text_snapshot(ctx_dup2, {"_seq": 30}, "Row0\nRow1\nRow2")
    res_dup2 = NS(events=[{"type": "screen_text", "texts": ["Row1", "Row1"], "_seq": 31}])
    op._drop_rendered_screen_occurrence_events(ctx_dup2, res_dup2)
    assert len(res_dup2.events) == 1


def test_vh_image_content_kwargs_compatible_with_positional_only_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default clock calls omit optional kwargs so 1-arg _handoff_bytes/_refresh_reused stubs work."""
    import base64

    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"payload").decode("ascii")
    handoff_calls: list[Path] = []
    refresh_calls: list[Path] = []
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_DIR", str(tmp_path))
    monkeypatch.setattr(vh, "_handoff_bytes", lambda directory: (handoff_calls.append(directory), 0)[1])
    monkeypatch.setattr(vh, "_refresh_reused", lambda target: (refresh_calls.append(target), True)[1])
    assert vh.image_content_kwargs(png_b64)["data"] == png_b64
    assert len(handoff_calls) == 2 and not refresh_calls
    assert vh.image_content_kwargs(png_b64)["data"] == png_b64
    assert len(refresh_calls) == 1


def _paired_visual_reader_fixture(tmp_path: Path, name: str):
    from inmem_bridge_helpers import _inmem_bridge_client
    from host_spec_helpers import visual_frame as frame
    from vnflight.client import BridgeClient
    from vnflight.reader_continuation import attach_reader

    mgr, peer, shim_fn, _, _, _ = _inmem_bridge_client(tmp_path, name)
    game = mgr.get(peer.credential.binding.slot_id)
    assert game is not None
    runtime = NS(path=tmp_path / f"{name}.json")
    assert shim_fn("POST", "event", {"type": "game_state", "see_visuals": True, "interactions": []})[0] == 200

    def make_reader(mark_new: bool = False):
        cl = peer.__class__(peer.bridge_url, credential=peer.credential)
        cl.session_runtime = runtime
        ctx = handlers.HandlerContext(cl, visual_delivery=vh.VisualDelivery())
        assert attach_reader(ctx, mark_new=mark_new)
        return ctx

    def run_wait(ctx):
        res = handlers.handle_tool(ctx, "wait", {"format": "text", "timeout": 0.1, "_min_wait": 0})
        frames = (res.get("_visual_observations") or {}).get("visual_frames", [])
        return res.get("text", ""), [f["seq"] for f in frames if f.get("image")]

    def deliver():
        assert shim_fn("POST", "event", {"type": "narration", "text": "Owned checkpoint line.", "story_id": "owned-line"})[0] == 200
        game.push_event(frame(1, after_story_id="owned-line"))

    return game, make_reader, run_wait, deliver


@pytest.mark.parametrize("prior_wait", [True, False], ids=["established-reader", "first-reply"])
def test_vh_paired_reading_and_visual_checkpoints_replay_on_interruption_and_settle_on_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any, prior_wait: bool
) -> None:
    from vnflight.reader_continuation import ReaderContinuation

    game, make_reader, run_wait, deliver = _paired_visual_reader_fixture(tmp_path, f"paired-int-{prior_wait}")
    try:
        first = make_reader()
        if prior_wait:
            run_wait(first)
        deliver()
        with monkeypatch.context() as transient:
            transient.setattr(ReaderContinuation, "save", lambda self, ctx: None)
            text, images = run_wait(first)
        assert "Owned checkpoint line." in text and images == [1]
        assert (tmp_path / f"paired-int-{prior_wait}.visual.json").exists()
        assert (tmp_path / f"paired-int-{prior_wait}.reader.json").exists() is prior_wait
        assert [f["seq"] for f in game.get_visual_history()["visual_frames"]] == [1]
        rep_text, rep_images = run_wait(make_reader())
        assert "Owned checkpoint line." in rep_text and rep_images == [1]
    finally:
        game._durability.close()

    game2, make_reader2, run_wait2, deliver2 = _paired_visual_reader_fixture(tmp_path, f"paired-ok-{prior_wait}")
    try:
        first2 = make_reader2()
        if prior_wait:
            run_wait2(first2)
        deliver2()
        t2, im2 = run_wait2(first2)
        assert "Owned checkpoint line." in t2 and im2 == [1]
        saved = json.loads((tmp_path / f"paired-ok-{prior_wait}.reader.json").read_text(encoding="utf-8"))
        assert saved["visual_mark"] == first2.visual_delivery.mark
        rep_t2, rep_im2 = run_wait2(make_reader2())
        assert "Owned checkpoint line." not in rep_t2 and rep_im2 == []
    finally:
        game2._durability.close()


def test_vh_unnamed_visual_mark_replays_and_fresh_reader_skips_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from vnflight.reader_continuation import ReaderContinuation

    game, make_reader, run_wait, deliver = _paired_visual_reader_fixture(tmp_path, "paired-unnamed")
    try:
        first = make_reader()
        with monkeypatch.context() as transient:
            transient.setattr(vh.VisualDelivery, "_save", lambda self, client: None)
            run_wait(first)
        saved = json.loads((tmp_path / "paired-unnamed.reader.json").read_text(encoding="utf-8"))
        assert saved["visual_mark"] is None
        deliver()
        with monkeypatch.context() as transient:
            transient.setattr(ReaderContinuation, "save", lambda self, ctx: None)
            text, images = run_wait(first)
        assert "Owned checkpoint line." in text and images == [1]
        rep_text, rep_images = run_wait(make_reader())
        assert "Owned checkpoint line." in rep_text and rep_images == [1]
    finally:
        game._durability.close()

    game_f, make_reader_f, run_wait_f, deliver_f = _paired_visual_reader_fixture(tmp_path, "paired-fresh")
    try:
        first_f = make_reader_f()
        deliver_f()
        with monkeypatch.context() as transient:
            transient.setattr(ReaderContinuation, "save", lambda self, ctx: None)
            assert run_wait_f(first_f)[1] == [1]
        assert not (tmp_path / "paired-fresh.reader.json").exists()
        skip_text, skip_images = run_wait_f(make_reader_f(mark_new=True))
        assert "Owned checkpoint line." not in skip_text and skip_images == []
    finally:
        game_f._durability.close()


def test_vo_recovered_archive_reader_checkpoints_and_visual_restart_recovery(
    tmp_path: Path,
) -> None:
    from host_spec_helpers import continuation_context as rc_context, continuation_reply as rc_reply, continuation_row as rc_row, continuation_state_with as state_with
    from host_spec_helpers import visual_deliver as vd_deliver, visual_delivery_reader as vd_reader
    from host_spec_helpers import visual_frame as vh_frame, visual_story_result
    from vnflight.reader_continuation import attach_reader

    st_a = state_with(rc_row(1, "Synthetic line before restart."))
    first_a = rc_context(tmp_path / "arch1", st_a)
    attach_reader(first_a)
    rc_reply(first_a)
    st_a.update(status="ended", see_visuals=None, game_state={}, reservation_ended=True, instance_id="stream-b", transcript=[{"type": "reservation_ended", "_seq": 5, "process": "gone"}], event_counter=5, transcript_floor=5, transcript_floor_reason="archive_recovery")
    reps_a = []
    for _ in range(3):
        rst_a = rc_context(tmp_path / "arch1", st_a)
        rst_a.client.see_visuals = False
        assert attach_reader(rst_a) and rst_a.client.see_visuals
        reps_a.append([e.get("type") for e in rc_reply(rst_a)])
    assert reps_a == [["narration", "reservation_ended"], [], []]
    saved_a = json.loads((tmp_path / "arch1" / "agent.reader.json").read_text(encoding="utf-8"))
    assert (saved_a["client"]["cursor"], saved_a["client"]["instance_id"]) == (5, "stream-b")

    hist_l = vh.VisualHistory()
    st_l = state_with(rc_row(1, "Synthetic line."))
    ctx_l = rc_context(tmp_path / "arch2", st_l)
    feed_l = ctx_l.visual_delivery = vh.VisualDelivery()
    ctx_l.client.on_binding_reset(feed_l.reset)
    ctx_l.client.visual_history = lambda **opts: (opts.pop("timeout", None), hist_l.snapshot(**opts))[1]
    attach_reader(ctx_l)
    rc_reply(ctx_l)
    st_l.update(status="ended", see_visuals=None, game_state={}, reservation_ended=True, instance_id="stream-b", transcript_floor=1, transcript_floor_reason="archive_recovery", transcript=[rc_row(1, "Synthetic line."), rc_row(2, "Synthetic final line."), {"type": "reservation_ended", "_seq": 3, "process": "gone"}], event_counter=3)
    assert [(e.get("type"), e.get("_seq")) for e in rc_reply(ctx_l)] == [("narration", 2), ("reservation_ended", 3)] and ctx_l.client.see_visuals is True
    hist_l.append(vh_frame(1))
    res_l = feed_l.attach(ctx_l, {"text": "Synthetic ending."}, feed_l.scope(ctx_l.client), {})
    assert [f["seq"] for f in res_l["_visual_observations"]["visual_frames"]] == [1]
    st_l.update(instance_id="stream-c", transcript_floor=1, transcript_floor_reason="reset", transcript=[rc_row(1, "Other game.")], event_counter=1)
    rc_reply(ctx_l)
    assert ctx_l.client.see_visuals is False

    hist_f = vh.VisualHistory()
    feed_f, ctx_f = vd_reader(tmp_path / "fail_img", hist_f)
    vd_deliver(feed_f, ctx_f)
    orig_vh = ctx_f.client.visual_history
    ctx_f.client.visual_history = lambda **_kw: (_ for _ in ()).throw(TimeoutError("visual read timed out"))
    vd_deliver(feed_f, ctx_f, visual_story_result())
    ctx_f.client.visual_history = orig_vh
    hist_f.append(vh_frame(1, after_story_id="second"))
    rst_feed, rst_ctx = vd_reader(tmp_path / "fail_img", hist_f)
    assert [f["seq"] for f in vd_deliver(rst_feed, rst_ctx, {"text": "Later scene."})["_visual_observations"]["visual_frames"]] == [1]


def test_vo_visual_handoff_rescan_hidden_lines_and_profile_visual_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import hashlib
    import struct
    import time
    import types
    import zlib
    from vnflight.tool_text import render_tool_text

    def _png(seed: int) -> bytes:
        def _chk(k: bytes, b: bytes) -> bytes:
            return struct.pack(">I", len(b)) + k + b + struct.pack(">I", zlib.crc32(k + b) & 0xFFFFFFFF)
        return b"\x89PNG\r\n\x1a\n" + _chk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + _chk(b"IDAT", zlib.compress(b"\x00" + bytes([seed]) * 3)) + _chk(b"IEND", b"")

    h_dir = tmp_path / "handoff_png"
    h_dir.mkdir()
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_VISUAL_HANDOFF_DIR", str(h_dir))
        mp.setattr(vh, "_HANDOFF_SCANS", {})
        img1 = _png(1)
        tgt_png = h_dir / (hashlib.sha256(img1).hexdigest() + ".png")
        tgt_png.write_bytes(img1)
        old_ts = time.time() - 25 * 3600
        os.utime(tgt_png, (old_ts, old_ts))
        vh.image_content_kwargs(base64.b64encode(img1).decode())
        vh._HANDOFF_SCANS.clear()
        vh.image_content_kwargs(base64.b64encode(_png(2)).decode())
        assert tgt_png.exists()

    for secs, frms, exp_il in (
        ([("s1", "Yes."), ("s3", "No."), ("s4", "Yes.")], ["s1", "s3", "s4"], "[IMG_s1]No.[IMG_s3]\nYes.[IMG_s4]\n--- CHOICE ---"),
        ([("s1", "Yes."), ("s2", "Maybe."), ("s3", "No."), ("s4", "Yes.")], ["s1", "s2", "s3", "s4"], "[IMG_s1][IMG_s2]No.[IMG_s3]\nYes.[IMG_s4]\n--- CHOICE ---"),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(vh, "_visual_story_sections", lambda _r, sc=secs: [{"text": t, "_story_parts": [{"_story_id": sid}]} for sid, t in sc])
            pg = {"visual_frames": [{"seq": i + 1, "image": f"IMG_{sid}", "after_story_id": sid} for i, sid in enumerate(frms)], "latest_cursor": "e:9"}
            assert "".join(p[1] if p[0] == "text" else f"[{p[1]}]" for p in vh.interleaved_visual_items("No.\nYes.\n--- CHOICE ---", {}, pg)) == exp_il

    for with_turbo in (True, False):
        sent_p: list[Any] = []
        defs = {"see_visuals": False, "visual_scenes": True, "screenshot_size": [640, 360], "screenshot_outbox_mb": 8, **({"turbo": False} if with_turbo else {})}
        prof = {"see_visuals": True, "visual_scenes": True, "screenshot_size": [1280, 720], "screenshot_outbox_mb": 32, **({"turbo": True} if with_turbo else {})}
        with monkeypatch.context() as mp:
            mp.setattr(lifecycle_handlers, "_run_transport_bounded_command", lambda _c, nm, _p, **kw: (sent_p.append((nm, kw.get("changes"))), {"success": True, "defaults": dict(defs)} if nm == "get_defaults" else {"success": True, "applied": [{"key": "turbo", "old_value": True, "value": False}] if with_turbo else []})[1])
            res_p = handlers.handle_set_profile(types.SimpleNamespace(config={"profiles": {"hybrid": prof}}, games_dir=None), {"profile": "default"})
        kept_p = {it["key"]: it for it in res_p["skipped"]}
        assert set(kept_p) == {"see_visuals", "visual_scenes", "screenshot_size", "screenshot_outbox_mb"} and all("value" not in it for it in kept_p.values())
        if with_turbo:
            assert sent_p[-1] == ("set", {"turbo": False}) and res_p["message"] == "Restored 1 setting to defaults"
        else:
            assert [nm for nm, _ in sent_p] == ["get_defaults"] and "(the operator's visual settings)" in render_tool_text("set_profile", res_p)


_VO_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="


def _vo_frame(seq: int, image: str = _VO_PNG, source: str = "capture-source", **context: Any) -> dict[str, Any]:
    if not context:
        context["before_story"] = True
    return {
        "type": "screenshot",
        "image": image,
        "_source_id": source,
        "visual": {"sequence": seq, "captured_at": float(seq), "timeline_serial": 1, "say_serial": 2, "triggers": ["scene_change"], **context},
    }


def _vo_priv_dir(base: Path, name: str) -> Path:
    d = base / name
    d.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        os.chmod(d, 0o700)
    return d


def _vo_reader(base: Path, history: vh.VisualHistory, *, session: str = "agent") -> tuple[vh.VisualDelivery, Any]:
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding, CredentialRole

    cred = Credential(CredentialRole.SLOT, CredentialBinding("http://127.0.0.1:9600", "bridge-a", "game-a", 1), "private-token")
    cl = BridgeClient(cred.binding.bridge_url, credential=cred)
    cl.session_runtime = types.SimpleNamespace(path=base / f"{session}.json")
    cl.instance_id = "stream-a"
    cl._instance_reset_generation = 0
    cl.see_visuals = True

    def _read(**opts: Any) -> dict[str, Any]:
        opts.pop("timeout", None)
        return history.snapshot(**opts)

    cl.visual_history = _read
    feed = vh.VisualDelivery()
    cl.on_binding_reset(feed.reset)
    return feed, types.SimpleNamespace(client=cl, hooks=types.SimpleNamespace(format_screenshot=None))


def _vo_ctx(base: Path, state: dict[str, Any], *, session: str = "agent") -> Any:
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding
    from vnflight.handlers import HandlerContext

    cred = Credential("slot", CredentialBinding("http://127.0.0.1:9600", "bridge-a", "game-a", 1), "private-fixture-token")
    cl = BridgeClient(cred.binding.bridge_url, credential=cred)
    cl.session_runtime = types.SimpleNamespace(path=base / f"{session}.json")
    cl.see_visuals = state.get("see_visuals") is True

    def _get(path: str, params: dict[str, Any] | None = None, **_kw: Any) -> tuple[int, dict[str, Any]]:
        assert path == "/state"
        data = copy.deepcopy(state)
        since = int((params or {}).get("since", 0))
        data["transcript"] = [r for r in data["transcript"] if r["_seq"] > since]
        return 200, data

    cl._get = _get
    return HandlerContext(cl)


def test_vo_interleaved_whole_line_and_hidden_section_picture_anchors() -> None:
    def _sec(txt: str, ident: str) -> dict[str, Any]:
        return {"channel": "text", "text": txt, "_story_parts": [{"_story_id": ident}]}

    a, b, c = "a" * 32, "b" * 32, "c" * 32
    for full_txt, ln in (
        ("Selected 1: Wait.\n\nWait.\n\n[E] Next.", "Wait."),
        ("Clicked Door\n\nThe door is locked...\n\n...\n\n[E] Next.", "..."),
    ):
        pg = {"visual_frames": [{"seq": 1, "image": "IMG", "after_story_id": a}], "_previous_story_ids": [], "latest_cursor": "e" * 32 + ":9", "_capture_boundary": "e" * 32 + ":0"}
        items = list(vh.interleaved_visual_items(full_txt, {"_story_render_sections": [_sec(ln, a), _sec("[E] Next.", b)]}, pg))
        assert [k for k, _ in items] == ["text", "image", "text"]
        assert items[0][1].endswith(ln) and items[2][1].strip() == "[E] Next."

    res_dup = {"_story_render_sections": [_sec("Wait.", a), _sec("[E] Hm.", c), _sec("Wait.", b)]}
    pg_dup = {"visual_frames": [{"seq": 1, "image": "IMG-C", "after_story_id": c}, {"seq": 2, "image": "IMG-B", "after_story_id": b}], "_previous_story_ids": [], "latest_cursor": "e" * 32 + ":9", "_capture_boundary": "e" * 32 + ":0"}
    assert list(vh.interleaved_visual_items("Selected 1: Wait.\n\n[E] Hm.\n\nWait.", res_dup, pg_dup)) == [
        ("text", "Selected 1: Wait.\n\n[E] Hm."), ("image", "IMG-C"), ("text", "\n\nWait."), ("image", "IMG-B")
    ]

    pg_hid = {"visual_frames": [{"seq": 1, "image": "IMG-A", "after_story_id": a}, {"seq": 2, "image": "IMG-C", "after_story_id": c}, {"seq": 3, "image": "IMG-B", "after_story_id": b}], "_previous_story_ids": [], "latest_cursor": "e" * 32 + ":9", "_capture_boundary": "e" * 32 + ":0"}
    assert list(vh.interleaved_visual_items("Selected 1: Wait.\n\n[E] Hm.\n\nWait.", res_dup, pg_hid)) == [
        ("text", "Selected 1: Wait."), ("image", "IMG-A"), ("text", "\n\n[E] Hm."), ("image", "IMG-C"), ("text", "\n\nWait."), ("image", "IMG-B")
    ]

    pg_unm = {"visual_frames": [{"seq": 1, "image": "IMG-A", "after_story_id": a}, {"seq": 2, "image": "IMG-C", "after_story_id": c}], "_previous_story_ids": [], "latest_cursor": "e" * 32 + ":9", "_capture_boundary": "e" * 32 + ":0"}
    assert list(vh.interleaved_visual_items("Intro.\n\nHere.\n\nTail.", {"_story_render_sections": [_sec("Gone.", a), _sec("Here.", c)]}, pg_unm)) == [
        ("text", "Intro."), ("image", "IMG-A"), ("text", "\n\nHere."), ("image", "IMG-C"), ("text", "\n\nTail.")
    ]


def test_vo_late_session_cap1_uuid4_call1() -> None:
    import uuid
    def _session() -> tuple[vh.VisualHistory, Any, Any, Any]:
        hist = vh.VisualHistory()
        src = uuid.uuid4().hex
        cnt = [0]

        def _cap(sid: str) -> None:
            cnt[0] += 1
            hist.append({"visual": {"sequence": cnt[0], "after_story_id": sid, "timeline_serial": 1}, "_source_id": src, "image": base64.b64encode(f"png-bytes-{cnt[0]}".encode()).decode()})

        class _Cl:
            bridge_url, slot_prefix, credential, session_runtime = "http://b", "slot-1", None, None
            see_visuals, _see_visuals_observed = False, True

            def visual_history(self, **opts: Any) -> dict[str, Any]:
                opts.pop("timeout", None)
                if opts.get("limit") is None:
                    opts.pop("limit", None)
                return hist.snapshot(**opts)

        cl = _Cl()
        dlv = vh.VisualDelivery()
        ctx = types.SimpleNamespace(client=cl, hooks=types.SimpleNamespace(format_screenshot=None), reader_continuation=None, visual_reply_prepare=None, visual_delivery=dlv)

        def _call(*ids: str) -> list[int]:
            res = {"_story_render_sections": [{"channel": "text", "text": "line " + i[:4], "_story_parts": [{"_story_id": i}]} for i in ids]}
            sc = dlv.scope(cl)
            bnd = dlv.begin(cl, {})
            out = dlv.attach(ctx, res, sc, {}, boundary=bnd, tool_name="wait")
            return [f["seq"] for f in (out.get("_visual_observations") or {}).get("visual_frames", [])]

        _call.ctx = ctx  # type: ignore[attr-defined]
        return hist, cl, _cap, _call

    hist1, cl1, cap1, call1 = _session()
    cap1(uuid.uuid4().hex)
    assert call1() == []
    hist1.note_visuals_enabled()
    l1, l2, l3 = (uuid.uuid4().hex for _ in range(3))
    cap1(l1)
    cap1(l2)
    cl1.see_visuals = True
    assert call1(l1, l2) == [2, 3]
    cap1(l3)
    assert call1(l3) == [4]

    hist2, cl2, cap2, _ = _session()
    hist2.note_visuals_enabled()
    cap2(uuid.uuid4().hex)
    cl2.see_visuals = True
    fresh_dlv = vh.VisualDelivery()
    fresh_dlv.start_new(cl2)
    assert fresh_dlv.cursor == hist2.snapshot(images=False, limit=1)["latest_cursor"]


def test_vo_late_gamestate_push_enabled_cursor() -> None:
    from vnflight.bridge import GameState

    gs = GameState()
    try:
        gs.push_event({"type": "game_state", "see_visuals": False, "interactions": []})
        gs.push_event(_vo_frame(1))
        assert "enabled_cursor" not in gs.get_visual_history(status_only=True)
        gs.push_event({"type": "game_state", "see_visuals": True, "interactions": []})
        marked = gs.get_visual_history(status_only=True)["enabled_cursor"]
        gs.push_event(_vo_frame(2))
        gs.push_event({"type": "game_state", "see_visuals": True, "interactions": []})
        assert gs.get_visual_history(images=False, limit=1)["enabled_cursor"] == marked and marked.endswith(":1")
        gs.reset()
        gs.push_event({"type": "game_state", "see_visuals": True, "interactions": []})
        assert "enabled_cursor" in gs.get_visual_history(status_only=True)
    finally:
        gs._durability.close()


def test_vo_late_session_see_visuals_attach() -> None:
    import uuid
    from vnflight.reader_continuation import attach_reader
    def _session() -> tuple[vh.VisualHistory, Any, Any, Any]:
        hist = vh.VisualHistory()
        src = uuid.uuid4().hex
        cnt = [0]

        def _cap(sid: str) -> None:
            cnt[0] += 1
            hist.append({"visual": {"sequence": cnt[0], "after_story_id": sid, "timeline_serial": 1}, "_source_id": src, "image": base64.b64encode(f"png-bytes-{cnt[0]}".encode()).decode()})

        class _Cl:
            bridge_url, slot_prefix, credential, session_runtime = "http://b", "slot-1", None, None
            see_visuals, _see_visuals_observed = False, True

            def visual_history(self, **opts: Any) -> dict[str, Any]:
                opts.pop("timeout", None)
                if opts.get("limit") is None:
                    opts.pop("limit", None)
                return hist.snapshot(**opts)

        cl = _Cl()
        dlv = vh.VisualDelivery()
        ctx = types.SimpleNamespace(client=cl, hooks=types.SimpleNamespace(format_screenshot=None), reader_continuation=None, visual_reply_prepare=None, visual_delivery=dlv)

        def _call(*ids: str) -> list[int]:
            res = {"_story_render_sections": [{"channel": "text", "text": "line " + i[:4], "_story_parts": [{"_story_id": i}]} for i in ids]}
            sc = dlv.scope(cl)
            bnd = dlv.begin(cl, {})
            out = dlv.attach(ctx, res, sc, {}, boundary=bnd, tool_name="wait")
            return [f["seq"] for f in (out.get("_visual_observations") or {}).get("visual_frames", [])]

        _call.ctx = ctx  # type: ignore[attr-defined]
        return hist, cl, _cap, _call

    hist3, cl3, cap3, call3 = _session()
    rep = {"see_visuals": False}
    att: list[Any] = []
    cl3._get = lambda path, params=None, timeout=5.0: (setattr(cl3, "_see_visuals_observed", True), setattr(cl3, "see_visuals", rep["see_visuals"])) if path == "/state" else None or (200, {"status": "waiting_for_input", "see_visuals": rep["see_visuals"], "game_state": {}})  # type: ignore[attr-defined]
    cl3.attach_to_running_slot = lambda **kw: att.append(kw) or True  # type: ignore[attr-defined]
    assert attach_reader(call3.ctx) and att and call3.ctx.visual_delivery._needs_baseline and call3() == []
    rep["see_visuals"] = True
    hist3.note_visuals_enabled()
    ln3 = uuid.uuid4().hex
    cap3(ln3)
    cl3._get("/state")
    assert call3(ln3) == [1]


def test_vo_bridge_reply_budget_staging_manifest_and_missing_image_causes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image
    from credential_helpers import scripted_credential
    import mcp.server as mcp_server_mod
    import mcp.server.stdio as mcp_stdio_mod

    def _noise_png(sz: tuple[int, int]) -> str:
        buf = io.BytesIO()
        Image.frombytes("RGB", sz, os.urandom(sz[0] * sz[1] * 3)).save(buf, format="PNG", compress_level=0)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    priv = _vo_priv_dir(tmp_path, "mcp_budget")
    hist = vh.VisualHistory()
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_BYTES", "not-a-size")
    hist.append(_vo_frame(1, image=_noise_png((60, 60)), before_story=True))
    hist.append(_vo_frame(2, image=_noise_png((60, 60)), before_story=True))
    orig_snap = hist.snapshot
    monkeypatch.setattr(hist, "snapshot", lambda **kw: dict(orig_snap(**kw), reply_bytes=20000))

    def _opened(*, bridge_url: str | None = None, **_kw: Any) -> Any:
        url = bridge_url or "http://127.0.0.1:8385"
        cred = scripted_credential(url, 1)
        rt = NS(path=priv / "agent-session.json", binding=cred.binding, document={"active_reservation": "fx", "reservations": {"fx": {"slot_id": 1, "game_id": "fx", "status": "claimed"}}}, credentials=NS(launcher=None))
        def _cl(role: str = "slot", selector: Any = None) -> Any:
            cl = mcp.BridgeClient(url, slot="1", credential=cred)
            cl.session_runtime = rt
            cl._get = lambda *_a, **_k: (200, {"see_visuals": True})  # type: ignore[method-assign]
            cl._post = lambda *_a, **_k: (200, {"ok": True})  # type: ignore[method-assign]
            cl.visual_history = lambda **opts: hist.snapshot(**{k: v for k, v in opts.items() if k != "timeout"})  # type: ignore[method-assign]
            return cl
        rt.client = _cl
        return rt

    replies: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(mcp, "open_session", _opened)

        def _wait_fn(ctx: Any, _args: Any) -> dict[str, Any]:
            ctx.client.see_visuals = True
            ctx.client.instance_id = ctx.client.instance_id or "owned-instance"
            return {"text": "Owned action result remains visible."}

        mp.setitem(handlers._HANDLERS, "wait", _wait_fn)
        for _ in range(2):
            cap: dict[str, Any] = {}

            class _Srv:
                def __init__(self, *_a: Any, **_k: Any) -> None: pass
                def list_tools(self) -> Any: return lambda fn: fn
                def call_tool(self) -> Any:
                    def _r(fn: Any) -> Any: cap["call"] = fn; return fn
                    return _r
                def create_initialization_options(self) -> dict[str, Any]: return {}
                async def run(self, *_a: Any) -> None: replies.append(await cap["call"]("wait", {}))

            class _Stdio:
                async def __aenter__(self) -> tuple[Any, Any]: return None, None
                async def __aexit__(self, *_a: Any) -> bool: return False

            mp.setattr(mcp_server_mod, "Server", _Srv)
            mp.setattr(mcp_stdio_mod, "stdio_server", _Stdio)
            mcp.run_server(bridge_url="http://127.0.0.1:9", capabilities="play")

    assert [[p.meta["vnflight/visual-sequence"] for p in r.content if p.type == "image"] for r in replies] == [[1], [2]]
    assert not any("Image setting" in p.text for r in replies for p in r.content if p.type == "text")
    monkeypatch.delenv("VNFLIGHT_VISUAL_REPLY_BYTES", raising=False)
    assert vh.VisualHistory(max_response_bytes=12345).snapshot(automatic=True, eligibility={"anchors": [], "consumed": [], "current_view": ""})["reply_bytes"] == 12345

    handoff = _vo_priv_dir(tmp_path, "handoff")
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_DIR", str(handoff))
    big, small = _noise_png((900, 900)), _noise_png((8, 8))
    parts = [types.SimpleNamespace(type="image", data=d, mimeType="image/png", meta=vh.image_content_kwargs(d).get("_meta")) for d in (big, small)]
    vh.annotate_image_batch(parts)
    assert [e["sha256"] for e in parts[-1].meta["vnflight/image-batch"]] == [p.meta["vnflight/image"]["sha256"] for p in parts]
    assert len(list(handoff.glob("*.png"))) == 1

    h_cause = vh.VisualHistory(max_frame_bytes=2000)
    h_cause.append(_vo_frame(1, "not base64!"))
    h_cause.append(_vo_frame(2, base64.b64encode(b"x" * 2001).decode("ascii")))
    frms = h_cause.snapshot()["visual_frames"]
    assert [f["image_unavailable"] for f in frms] == ["invalid_image", "frame_size_limit"]
    frms.append(dict(frms[0], capture_sequence=3, image_unavailable="reply_error"))
    lbls = [t for k, t in vh.visual_content_items({"visual_frames": frms}, debug=True) if k == "text"][1:]
    assert "missing or invalid" in lbls[0] and "capture size limit" in lbls[1] and "could not be added to this reply" in lbls[2]


def test_vo_late_previous_scene_precedence_and_visual_config_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcp.types import ImageContent
    from credential_helpers import scripted_credential
    import mcp.server as mcp_server_mod
    import mcp.server.stdio as mcp_stdio_mod

    for enabled in (False, True):
        for rcpt in ("Loaded slot 3.", "Rewound.", "Closed panel."):
            for pnl in (False, True):
                old = {"image": "OLD", "after_story_id": "old-line", "seq": 1}
                prev = ["old-line"]
                if pnl:
                    old.update(view_anchor="old-panel", content_requirements=["old-content"])
                    prev.extend(["view:old-panel", "old-content"])
                res = {"_story_render_sections": [{"channel": "text", "text": "New narration.", "_story_parts": [{"_story_id": "new-line"}]}]}
                pg = {"_previous_story_ids": prev, "_capture_boundary": "history:1", "latest_cursor": "history:2", "visual_frames": [old, {"image": "NEW", "after_story_id": "new-line", "seq": 2}]}
                got = vh.interleaved_visual_items(rcpt + "\nNew narration.", res, pg, enabled=enabled)
                exp = [("image", "OLD"), ("text", rcpt + "\nNew narration."), ("image", "NEW")] if enabled else [("text", rcpt + "\nNew narration."), ("image", "OLD"), ("image", "NEW")]
                assert got == exp

    res_init = {"_story_render_sections": [{"channel": "text", "text": "New narration.", "_story_parts": [{"_story_id": "new-line"}]}]}
    assert vh.interleaved_visual_items("Loaded.\nNew narration.", res_init, {"visual_frames": [{"image": "NEW", "before_story": True}]}) == [
        ("text", "Loaded.\n"), ("image", "NEW"), ("text", "New narration.")
    ]

    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_VISUAL_REPLY_BYTES", "invalid")
        img = ImageContent(type="image", data=_VO_PNG, mimeType="image/png")
        assert vh.annotate_image_batch([img]) == [img]
        priv = _vo_priv_dir(tmp_path, "shot_cfg")
        cap: dict[str, Any] = {}

        def _opened(*, bridge_url: str | None = None, **_kw: Any) -> Any:
            url = bridge_url or "http://127.0.0.1:8385"
            cred = scripted_credential(url, 1)
            rt = types.SimpleNamespace(path=priv / "agent.json", binding=cred.binding, document={"active_reservation": "fx", "reservations": {"fx": {"slot_id": 1, "game_id": "fx", "status": "claimed"}}}, credentials=types.SimpleNamespace(launcher=None))
            cl = mcp.BridgeClient(url, slot="1", credential=cred)
            cl._get = lambda *_a, **_k: (200, {"see_visuals": False})
            cl.attach_to_running_slot = lambda **_k: True
            rt.client = lambda role="slot", selector=None: cl
            return rt

        class _Srv:
            def __init__(self, *_a: Any, **_k: Any) -> None: pass
            def list_tools(self) -> Any: return lambda fn: fn
            def call_tool(self) -> Any:
                def _r(fn: Any) -> Any: cap["call"] = fn; return fn
                return _r
            def create_initialization_options(self) -> dict[str, Any]: return {}
            async def run(self, *_a: Any) -> None: cap["res"] = await cap["call"]("screenshot", {})

        class _Stdio:
            async def __aenter__(self) -> tuple[Any, Any]: return None, None
            async def __aexit__(self, *_a: Any) -> bool: return False

        mp.setattr(mcp, "open_session", _opened)
        mp.setattr(mcp, "handle_tool", lambda *_a, **_k: {"screenshot_base64": _VO_PNG})
        mp.setattr(mcp_server_mod, "Server", _Srv)
        mp.setattr(mcp_stdio_mod, "stdio_server", _Stdio)
        mcp.run_server(bridge_url="http://127.0.0.1:8385", capabilities="play")
        assert len(cap["res"].content) == 1 and cap["res"].content[0].data == _VO_PNG

    from vnflight import diagnostics as diag_mod

    diag_mod.drain_default(timeout=1.0)
    capsys.readouterr()
    with monkeypatch.context() as mp:
        mp.setattr(diag_mod, "_default", None)
        mp.setenv("VNFLIGHT_VISUAL_BUFFER_BYTES", "invalid")
        gs = GameState()
        try:
            gs.push_event(_vo_frame(1))
            gs.push_event(_vo_frame(2))
            feed, ctx = _vo_reader(_vo_priv_dir(tmp_path, "bad_buf"), vh.VisualHistory(read_settings=False))
            ctx.client.visual_history = lambda **_k: gs.get_visual_history()
            feed.start_new(ctx.client)
            out = feed.attach(ctx, {"text": "Synthetic scene."}, feed.scope(ctx.client), {})
            pg = out["_visual_observations"]
            assert "VNFLIGHT_VISUAL_BUFFER_BYTES" in pg["configuration_error"] and "Automatic images unavailable" in vh.visual_content_items(pg)[0][1]
            assert vh.interleaved_visual_items("Action applied.", out, pg)[0] == ("text", "Action applied.")
            diag_mod.drain_default(timeout=1.0)
            assert capsys.readouterr().err.count("Automatic images unavailable") == 1 and gs.get_screenshot_snapshot()["screenshot"] == _VO_PNG
        finally:
            gs._durability.close()
            diag_mod.drain_default(timeout=1.0)
            mp.setattr(diag_mod, "_default", None)


def test_vo_reader_priv_dir_attach(tmp_path: Path) -> None:
    from vnflight.presentation_lane import run_public_tool
    from vnflight.reader_continuation import attach_reader
    def _row(seq: int, txt: str) -> dict[str, Any]:
        return {"type": "narration", "_seq": seq, "text": txt}
    def _st(*rows: dict[str, Any]) -> dict[str, Any]:
        return {"instance_id": "stream-a", "reset_generation": 0, "status": "running", "event_counter": max((r["_seq"] for r in rows), default=0), "transcript": list(rows), "transcript_floor": 1, "see_visuals": True}
    def _reply(ctx: Any) -> list[dict[str, Any]]:
        return run_public_tool(ctx, "wait", {}, lambda c, _: {"story": c.client.poll(timeout=0)})["story"]

    p1 = _vo_priv_dir(tmp_path, "unavail")
    st1 = _st(_row(1, "Seen."))
    c1 = _vo_ctx(p1, st1)
    attach_reader(c1)
    _reply(c1)
    ckpt1 = p1 / "agent.reader.json"
    before1 = ckpt1.read_bytes()
    off1 = _vo_ctx(p1, dict(st1, see_visuals=False))
    off1.client._get = lambda *_a, **_k: (503, {})
    attach_reader(off1)
    blk = run_public_tool(off1, "wait", {}, lambda *_: pytest.fail("Must not consume while pending"))
    assert blk["requested_tool_was_run"] is False and ckpt1.read_bytes() == before1


def test_vo_reader_visualhistory_frame_visual_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.bridge import GameState
    from vnflight.presentation_lane import run_public_tool
    from vnflight.reader_continuation import attach_reader
    def _row(seq: int, txt: str) -> dict[str, Any]:
        return {"type": "narration", "_seq": seq, "text": txt}
    def _st(*rows: dict[str, Any]) -> dict[str, Any]:
        return {"instance_id": "stream-a", "reset_generation": 0, "status": "running", "event_counter": max((r["_seq"] for r in rows), default=0), "transcript": list(rows), "transcript_floor": 1, "see_visuals": True}
    def _reply(ctx: Any) -> list[dict[str, Any]]:
        return run_public_tool(ctx, "wait", {}, lambda c, _: {"story": c.client.poll(timeout=0)})["story"]

    with monkeypatch.context() as mp:
        mp.delenv("VNFLIGHT_VISUAL_REPLY_BYTES", raising=False)
        mp.delenv("VNFLIGHT_VISUAL_REPLY_IMAGES", raising=False)
        h_def = vh.VisualHistory()
        assert h_def.max_response_bytes == 16 * 1024**2
        for n in range(1, 30):
            h_def.append(_vo_frame(n))
        assert len(h_def.snapshot(automatic=True)["visual_frames"]) == 29

    p2 = _vo_priv_dir(tmp_path, "off_on")
    st2 = _st(_row(1, "Seen."))
    c2 = _vo_ctx(p2, st2)
    attach_reader(c2)
    _reply(c2)
    assert (p2 / "agent.reader.json").exists()
    st2.update(see_visuals=False, transcript=[_row(1, "Seen."), _row(2, "While off.")], event_counter=2)
    c2.client.see_visuals = False
    _reply(c2)
    assert not (p2 / "agent.reader.json").exists()
    st2.update(see_visuals=True, transcript=[_row(3, "Now.")], event_counter=3)
    r2 = _vo_ctx(p2, st2)
    attach_reader(r2)
    assert _reply(r2) == [] and r2.client.cursor == 3

    p3 = _vo_priv_dir(tmp_path, "reenable")
    st3 = _st(_row(1, "Seen."))
    h3 = vh.VisualHistory()
    c3 = _vo_ctx(p3, st3)
    f3 = c3.visual_delivery = vh.VisualDelivery()
    c3.client.visual_history = lambda **opts: h3.snapshot(**{k: v for k, v in opts.items() if k != "timeout"})
    attach_reader(c3)
    _reply(c3)
    c3.client.see_visuals = False
    _reply(c3)
    assert c3.reader_continuation is None
    c3.client.see_visuals = True
    f3.attach(c3, {}, f3.scope(c3.client), {})
    assert c3.reader_continuation is not None
    st3.update(transcript=[_row(1, "Seen."), _row(2, "After enabling.")], event_counter=2)
    assert [r["text"] for r in _reply(c3)] == ["After enabling."]
    r3 = _vo_ctx(p3, st3)
    attach_reader(r3)
    assert _reply(r3) == []

    for en_sc in (False, True):
        gs = GameState()
        try:
            gs.current_game_state = {"see_visuals": en_sc}
            seen_sc: list[Any] = []
            with monkeypatch.context() as mp:
                mp.setattr(gs._visual_history, "observe_screen", seen_sc.append)
                gs.push_event({"type": "screen_content", "screens": [], "texts": []})
            assert len(seen_sc) == int(en_sc)
        finally:
            gs._durability.close()


def test_vo_lifecycle_unknown_visual_setting_and_restart_outage_recovery(tmp_path: Path) -> None:
    from vnflight.bridge import GameState
    from vnflight.presentation_lane import run_public_tool
    from vnflight.reader_continuation import attach_reader

    def _row(seq: int, txt: str) -> dict[str, Any]:
        return {"type": "narration", "_seq": seq, "text": txt}

    def _st(*rows: dict[str, Any]) -> dict[str, Any]:
        return {"instance_id": "stream-a", "reset_generation": 0, "status": "running", "event_counter": max((r["_seq"] for r in rows), default=0), "transcript": list(rows), "transcript_floor": 1, "see_visuals": True}

    def _reply(ctx: Any) -> list[dict[str, Any]]:
        return run_public_tool(ctx, "wait", {}, lambda c, _: {"story": c.client.poll(timeout=0)})["story"]

    for trans in ("game_started", "game_resumed", "reset"):
        sub = _vo_priv_dir(tmp_path, f"lc_{trans}")
        gs = GameState()
        try:
            gs.current_game_state = {"see_visuals": True}
            ctx = _vo_ctx(sub, _st())
            del ctx.client._get
            ctx.client._request = lambda *_a, **_k: (200, gs.get_state())
            ctx.client.visual_history = lambda **opts: gs.get_visual_history(**{k: v for k, v in opts.items() if k != "timeout"})
            feed = ctx.visual_delivery = vh.VisualDelivery()
            attach_reader(ctx)
            _reply(ctx)
            feed._save(ctx.client)
            pths = [sub / f"agent.{k}.json" for k in ("reader", "visual")]
            assert all(p.exists() for p in pths)
            if trans == "reset":
                gs.reset()
            else:
                gs.push_event({"type": trans, "reason": "load"})
            assert gs.get_state()["see_visuals"] is None
            ctx.client._get("/state")
            assert ctx.client.see_visuals is True and ctx.client._see_visuals_observed is False
            feed.attach(ctx, {"text": "Loaded."}, feed.scope(ctx.client), {})
            assert all(p.exists() for p in pths)
            gs.current_game_state = {"see_visuals": True}
            gs.push_event(_vo_frame(1, before_story=True))
            ctx.client._get("/state")
            res = feed.attach(ctx, {"text": "New scene."}, feed.scope(ctx.client), {})
            assert len(res["_visual_observations"]["visual_frames"]) == 1
        finally:
            gs._durability.close()

    for unavail_n in (1, 3):
        sub = _vo_priv_dir(tmp_path, f"out_{unavail_n}")
        st = _st(_row(1, "Seen before restart."))
        first = _vo_ctx(sub, st)
        attach_reader(first)
        _reply(first)
        st.update(transcript=[_row(1, "Seen before restart."), _row(2, "Unread during restart.")], event_counter=2)
        rst = _vo_ctx(sub, st)
        rst.client.see_visuals = False
        online = rst.client._get
        calls: list[int] = []
        rst.client._get = lambda *a, _c=calls, _on=online, _n=unavail_n, **k: (_c.append(1), (503, {}) if len(_c) <= _n else _on(*a, **k))[1]
        assert attach_reader(rst) is False and rst.client.cursor == 0
        for _ in range(unavail_n - 1):
            blk = run_public_tool(rst, "wait", {}, lambda *_: pytest.fail("Must not consume while pending"))
            assert blk["requested_tool_was_run"] is False and rst.client.cursor == 0
        assert [r["text"] for r in _reply(rst)] == ["Unread during restart."] and rst.reader_attach_pending is None and _reply(rst) == []


def test_vo_ended_priv_dir_attach_reader(tmp_path: Path) -> None:
    from vnflight.presentation_lane import run_public_tool
    from vnflight.reader_continuation import attach_reader
    def _row(seq: int, txt: str) -> dict[str, Any]:
        return {"type": "narration", "_seq": seq, "text": txt}
    def _st(*rows: dict[str, Any]) -> dict[str, Any]:
        return {"instance_id": "stream-a", "reset_generation": 0, "status": "running", "event_counter": max((r["_seq"] for r in rows), default=0), "transcript": list(rows), "transcript_floor": 1, "see_visuals": True}
    def _reply(ctx: Any) -> list[dict[str, Any]]:
        return run_public_tool(ctx, "wait", {}, lambda c, _: {"story": c.client.poll(timeout=0)})["story"]

    p_unk = _vo_priv_dir(tmp_path, "unk_off")
    st_unk = _st(_row(1, "Old."))
    c_unk = _vo_ctx(p_unk, st_unk)
    attach_reader(c_unk)
    _reply(c_unk)
    st_unk.update(see_visuals=None, transcript=[_row(2, "Already visible.")], event_counter=2)
    r_unk = _vo_ctx(p_unk, st_unk)
    assert attach_reader(r_unk) is False
    st_unk["see_visuals"] = False
    assert _reply(r_unk) == [] and r_unk.reader_continuation is None and not (p_unk / "agent.reader.json").exists()

    p_end = _vo_priv_dir(tmp_path, "ended_ckpt")
    st_end = _st(_row(1, "Seen before restart."))
    c_end = _vo_ctx(p_end, st_end)
    attach_reader(c_end)
    _reply(c_end)
    st_end.update(status="ended", see_visuals=None, game_state={}, reservation_ended=True, transcript=[_row(1, "Seen before restart."), _row(2, "Final narration.")], event_counter=2)
    for exp_rows in (["Final narration."], []):
        r_end = _vo_ctx(p_end, st_end)
        r_end.client.see_visuals = False
        assert attach_reader(r_end) and [r["text"] for r in _reply(r_end)] == exp_rows and r_end.reader_attach_pending is None

    for outage in (False, True):
        sub_o = _vo_priv_dir(tmp_path, f"ended_no_ckpt_{outage}")
        st_o = dict(_st(_row(1, "Old ending.")), status="ended", see_visuals=None, game_state={}, reservation_ended=True)
        c_o = _vo_ctx(sub_o, st_o)
        on_o = c_o.client._get
        cls_o: list[int] = []
        c_o.client._get = lambda *a, _c=cls_o, _on=on_o, _o=outage, **k: (_c.append(1), (503, {}) if _o and len(_c) == 2 else _on(*a, **k))[1]
        assert attach_reader(c_o) is (not outage) and c_o.reader_attach_pending is None
        assert [r["text"] for r in _reply(c_o)] == (["Old ending."] if outage else []) and not c_o.client.see_visuals


def test_vo_ended_priv_dir_visualhistory_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import handlers
    from vnflight.handlers import handle_tool
    def _st(*rows: dict[str, Any]) -> dict[str, Any]:
        return {"instance_id": "stream-a", "reset_generation": 0, "status": "running", "event_counter": max((r["_seq"] for r in rows), default=0), "transcript": list(rows), "transcript_floor": 1, "see_visuals": True}

    for new_fr in (False, True):
        for pnl in (False, True):
            sub_b = _vo_priv_dir(tmp_path, f"bnd_{new_fr}_{pnl}")
            h_b = vh.VisualHistory()
            fd_b, ct_b = _vo_reader(sub_b, h_b)
            fd_b.story_ids.append("old-line")
            fd_b.attach(ct_b, {"text": "Previous reply."}, fd_b.scope(ct_b.client), {})
            fd_b.story_ids.append("old-line")
            opts_b: dict[str, Any] = {"after_story_id": "old-line"}
            if pnl:
                opts_b["view_anchor"] = "a" * 32
                fd_b.story_ids.append("view:" + opts_b["view_anchor"])
            if not new_fr:
                h_b.append(_vo_frame(1, **opts_b))
            bnd = fd_b.begin(ct_b.client, {})
            if new_fr:
                h_b.append(_vo_frame(1, **opts_b))
            out_b = fd_b.attach(ct_b, {"text": "[user] Go outside"}, fd_b.scope(ct_b.client), {}, boundary=bnd)
            assert vh.interleaved_visual_items("[user] Go outside", out_b, out_b["_visual_observations"]) == (
                [("text", "[user] Go outside"), ("image", _VO_PNG)] if new_fr else [("image", _VO_PNG), ("text", "[user] Go outside")]
            )

    h_ld = vh.VisualHistory()
    fd_ld, ct_ld = _vo_reader(_vo_priv_dir(tmp_path, "unanc"), h_ld)
    fd_ld.start_new(ct_ld.client)
    h_ld.append(_vo_frame(1, before_story=True))
    bnd_ld = fd_ld.begin(ct_ld.client, {})
    h_ld.append(_vo_frame(2, before_story=True))
    res_ld = {"text": "Loaded.\nNew narration.", "_story_render_sections": [{"channel": "text", "text": "New narration.", "_story_parts": [{"_story_id": "new-line"}]}]}
    out_ld = fd_ld.attach(ct_ld, res_ld, fd_ld.scope(ct_ld.client), {}, boundary=bnd_ld)
    assert vh.interleaved_visual_items(res_ld["text"], out_ld, out_ld["_visual_observations"]) == [
        ("image", _VO_PNG), ("text", "Loaded.\n"), ("image", _VO_PNG), ("text", "New narration.")
    ]

    ct_act = _vo_ctx(_vo_priv_dir(tmp_path, "hdl_bnd"), _st())
    h_act = vh.VisualHistory()
    fd_act = ct_act.visual_delivery = vh.VisualDelivery()
    ct_act.client.visual_history = lambda **opts: h_act.snapshot(**{k: v for k, v in opts.items() if k != "timeout"})
    fd_act.start_new(ct_act.client)
    fd_act.story_ids.append("old-line")
    with monkeypatch.context() as mp:
        mp.setitem(handlers._HANDLERS, "act", lambda _c, _a: (h_act.append(_vo_frame(1, after_story_id="old-line")), {"text": "Selected an option."})[1])
        r_act = handle_tool(ct_act, "act", {"target": "synthetic"})
    assert vh.interleaved_visual_items(r_act["text"], r_act, r_act["_visual_observations"]) == [("text", r_act["text"]), ("image", _VO_PNG)]


def test_vo_timeline_provenance_handoff_locks_grace_polls_and_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp.types import CallToolResult, ImageContent, TextContent
    from vnflight.bridge import GameState

    for same_inst in (False, True):
        pg = {"visual_frames": [{"image": _VO_PNG, "before_story": True, "seq": 1, "shim_instance": "shim-a", "timeline_serial": 4}], "latest_cursor": "a:1", "current_timeline": {"shim_instance": "shim-a" if same_inst else "shim-b", "timeline_serial": 5}}
        res = {"_story_render_sections": [{"channel": "text", "text": "New narration.", "_story_parts": [{"_story_id": "new-line"}]}]}
        assert any("earlier game timeline" in v for k, v in vh.interleaved_visual_items("Loaded.\nNew narration.", res, pg) if k == "text") is same_inst

    pg_cur = {"_capture_boundary": "a:2", "latest_cursor": "a:2", "visual_frames": [{"image": _VO_PNG, "seq": 1, "after_story_id": "current-line", "shim_instance": "s", "timeline_serial": 1}], "current_timeline": {"shim_instance": "s", "timeline_serial": 2}}
    res_cur = {"_story_render_sections": [{"channel": "text", "text": "Current narration.", "_story_parts": [{"_story_id": "current-line"}]}]}
    assert vh.interleaved_visual_items("Selected.\nCurrent narration.", res_cur, pg_cur) == [("text", "Selected.\nCurrent narration."), ("image", _VO_PNG)]

    h_st = vh.VisualHistory()
    h_st.append(_vo_frame(1, view_anchor="a" * 32))
    with monkeypatch.context() as mp:
        mp.setattr(vh, "_wire_size", lambda *_a: pytest.fail("status probe sizes image"))
        st_pr = h_st.snapshot(status_only=True, images=False, view="a" * 32)
    assert st_pr["view_ready"] is True and st_pr["visual_frames"] == [] and st_pr["latest_cursor"].endswith(":1")

    ho1 = _vo_priv_dir(tmp_path, "ho_full")
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_VISUAL_HANDOFF_DIR", str(ho1))
        mp.setenv("VNFLIGHT_VISUAL_HANDOFF_BYTES", str(len(base64.b64decode(_VO_PNG))))
        other = base64.b64encode(base64.b64decode(_VO_PNG) + b"other").decode("ascii")
        pts = [types.SimpleNamespace(type="image", data=d, mimeType="image/png", meta=vh.image_content_kwargs(d).get("_meta")) for d in (_VO_PNG, _VO_PNG, other)]
        vh.annotate_image_batch(pts)
        b_meta = pts[-1].meta["vnflight/image-batch"]
        assert len(b_meta) == 3 and b_meta[0]["sha256"] == b_meta[1]["sha256"] != b_meta[2]["sha256"] and len(list(ho1.glob("*.png"))) == 1

    ho2 = _vo_priv_dir(tmp_path, "ho_budget")
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_VISUAL_HANDOFF_DIR", str(ho2))
        txt_c = TextContent(type="text", text="Action applied. " * 70)
        imgs_c = [ImageContent(**vh.image_content_kwargs(_VO_PNG)) for _ in range(20)]
        cnt_c = vh.annotate_image_batch([txt_c, *imgs_c], reply_bytes=5000)
        dlv_c = [p for p in cnt_c if p.type == "image"]
        assert 0 < len(dlv_c) < 20 and cnt_c[0].text == txt_c.text and len(dlv_c[-1].meta["vnflight/image-batch"]) == len(dlv_c)
        assert len(json.dumps(CallToolResult(content=cnt_c).model_dump(by_alias=True, exclude_none=True)).encode("utf-8")) <= 5000

    gs_enc = GameState()
    try:
        gs_enc._visual_history.append(_vo_frame(1))
        orig_b64 = base64.b64encode
        enc_calls: list[bool] = []
        with monkeypatch.context() as mp:
            mp.setattr(base64, "b64encode", lambda raw: (assert_unlocked := not gs_enc._lock.locked(), gs_enc._visual_history.append(_vo_frame(2)), enc_calls.append(assert_unlocked), orig_b64(raw))[3])
            pg_enc = gs_enc.get_visual_history(automatic=True)
        assert enc_calls == [True] and [f["seq"] for f in pg_enc["visual_frames"]] == [1] and pg_enc["latest_cursor"].endswith(":1")
    finally:
        gs_enc._durability.close()


def test_vo_grace_metadata_polling_expiry_and_corrupt_checkpoint_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight.bridge import GameState
    from vnflight.presentation_lane import run_public_tool
    from vnflight.reader_continuation import attach_reader

    h_gr = vh.VisualHistory()
    h_gr.append(_vo_frame(1))
    fd_gr, ct_gr = _vo_reader(_vo_priv_dir(tmp_path, "grace_ok"), h_gr)
    anc = "a" * 32
    cls_gr: list[bool] = []
    clk = [10.0]
    with monkeypatch.context() as mp:
        mp.setattr(vh.time, "monotonic", lambda: clk[0])
        mp.setattr(vh.time, "sleep", lambda n: clk.__setitem__(0, clk[0] + n))

        def _rd_gr(**kw: Any) -> dict[str, Any]:
            cls_gr.append(kw["images"])
            kw.pop("timeout", None)
            if len(cls_gr) == 3:
                h_gr.append(_vo_frame(2, view_anchor=anc, view_kind="map"))
            return h_gr.snapshot(**kw)

        ct_gr.client.visual_history = _rd_gr
        res_gr = fd_gr.attach(ct_gr, {"text": "Map", "_visual_view": {"anchor": anc, "kind": "map"}}, fd_gr.scope(ct_gr.client), {})
    assert cls_gr == [False, False, False, True] and len(res_gr["_visual_observations"]["visual_frames"]) == 2

    h_fl = vh.VisualHistory()
    h_fl.append(_vo_frame(1))
    fd_fl, ct_fl = _vo_reader(_vo_priv_dir(tmp_path, "grace_fail"), h_fl)
    cls_fl: list[bool] = []
    with monkeypatch.context() as mp:
        mp.setattr(vh.time, "sleep", lambda _: None)

        def _rd_fl(**kw: Any) -> dict[str, Any]:
            cls_fl.append(kw["images"])
            kw.pop("timeout", None)
            if len(cls_fl) == 2:
                raise OSError("transient metadata read")
            return h_fl.snapshot(**kw)

        ct_fl.client.visual_history = _rd_fl
        res_fl = fd_fl.attach(ct_fl, {"text": "Map", "_visual_view": {"anchor": anc, "kind": "map"}}, fd_fl.scope(ct_fl.client), {})
    assert cls_fl == [False, False, True] and res_fl["_visual_observations"]["visual_frames"][0]["image"] == _VO_PNG

    h_ex = vh.VisualHistory()
    h_ex.append(_vo_frame(1, after_story_id="never-rendered"))
    for n in range(2, 8194):
        h_ex.append(_vo_frame(n))
    pg_ex = h_ex.snapshot(automatic=True, eligibility={"anchors": [], "consumed": list(range(2, 8193))})
    assert [f["seq"] for f in pg_ex["visual_frames"]] == [8193] and pg_ex["expired_unmatched_frames"] == 1 and pg_ex["consumed_sequences"] == [] and not pg_ex["has_more"]
    h_ex.append(_vo_frame(8194))
    assert [f["seq"] for f in h_ex.snapshot(after=pg_ex["next_cursor"], automatic=True, eligibility={"anchors": ["never-rendered"], "consumed": []})["visual_frames"]] == [8194]

    h_fr = vh.VisualHistory()
    h_fr.append(_vo_frame(1))
    h_fr.append(_vo_frame(2, after_story_id="old-story"))
    fd_fr, ct_fr = _vo_reader(_vo_priv_dir(tmp_path, "fresh_sk"), h_fr)
    fd_fr.start_new(ct_fr.client)
    assert "_visual_observations" not in fd_fr.attach(ct_fr, {"text": "Scene."}, fd_fr.scope(ct_fr.client), {})
    h_fr.append(_vo_frame(3))
    assert [f["seq"] for f in fd_fr.attach(ct_fr, {"text": "Scene."}, fd_fr.scope(ct_fr.client), {})["_visual_observations"]["visual_frames"]] == [3]

    for ckpt_raw in (None, "{broken"):
        sub_rs = _vo_priv_dir(tmp_path, f"resume_{ckpt_raw is None}")
        if ckpt_raw is not None:
            (sub_rs / "agent.visual.json").write_text(ckpt_raw, encoding="utf-8")
        h_rs = vh.VisualHistory()
        h_rs.append(_vo_frame(1))
        fd_rs, ct_rs = _vo_reader(sub_rs, h_rs)
        fd_rs.resume(ct_rs.client)
        assert "_visual_observations" not in fd_rs.attach(ct_rs, {"text": "Scene."}, fd_rs.scope(ct_rs.client), {})
        h_rs.append(_vo_frame(2))
        assert [f["seq"] for f in fd_rs.attach(ct_rs, {"text": "Scene."}, fd_rs.scope(ct_rs.client), {})["_visual_observations"]["visual_frames"]] == [2]

    h_xb = vh.VisualHistory()
    h_xb.append(_vo_frame(1))
    fd_xb, ct_xb = _vo_reader(_vo_priv_dir(tmp_path, "cross_bind"), h_xb)
    ct_xb.client.visual_history = lambda **_k: (ct_xb.client.reset_binding(), h_xb.snapshot(automatic=True, images=False))[1]
    fd_xb.start_new(ct_xb.client)
    assert fd_xb.cursor is None and fd_xb._checkpoint_scope is None

    sub_off = _vo_priv_dir(tmp_path, "corrupt_off")
    (sub_off / "agent.reader.json").write_text("{broken", encoding="utf-8")
    ct_off = _vo_ctx(sub_off, {"instance_id": "stream-a", "reset_generation": 0, "status": "running", "event_counter": 1, "transcript": [{"type": "narration", "_seq": 1, "text": "Old narration."}], "transcript_floor": 1, "see_visuals": False})
    attach_reader(ct_off)
    assert run_public_tool(ct_off, "wait", {}, lambda c, _: {"story": c.client.poll(timeout=0)})["story"] == [] and ct_off.reader_continuation is None and not (sub_off / "agent.reader.json").exists()

    for bad_env in ("VNFLIGHT_VISUAL_REPLY_IMAGES", "VNFLIGHT_VISUAL_BUFFER_BYTES"):
        with monkeypatch.context() as mp:
            mp.setenv(bad_env, "invalid")
            gs_bad = GameState()
            try:
                assert gs_bad.get_state()["see_visuals"] is None
                gs_bad.push_event({"type": "narration", "text": "Synthetic line."})
                assert gs_bad.get_state()["transcript"][-1]["text"] == "Synthetic line." and bad_env in gs_bad.get_visual_history()["configuration_error"]
            finally:
                gs_bad._durability.close()


def test_vo_first_make_session_cap1_uuid4() -> None:
    import base64
    import uuid
    from vnflight.reader_continuation import attach_reader, disable_reader
    def _make_session() -> tuple[vh.VisualHistory, Any, Any, Any]:
        hist = vh.VisualHistory()
        src = uuid.uuid4().hex
        cnt = [0]

        def _cap(sid: str) -> None:
            cnt[0] += 1
            hist.append({
                "visual": {"sequence": cnt[0], "after_story_id": sid, "timeline_serial": 1},
                "_source_id": src,
                "image": base64.b64encode(b"png-bytes-%d" % cnt[0]).decode("ascii"),
            })

        class _Cl:
            bridge_url, slot_prefix, credential, session_runtime = "http://b", "slot-1", None, None
            see_visuals, _see_visuals_observed = False, True

            def visual_history(self, **opts: Any) -> dict[str, Any]:
                opts.pop("timeout", None)
                if opts.get("limit") is None:
                    opts.pop("limit", None)
                return hist.snapshot(**opts)

        cl = _Cl()
        dlv = vh.VisualDelivery()
        ctx = NS(
            client=cl,
            hooks=NS(format_screenshot=None),
            reader_continuation=None,
            visual_reply_prepare=None,
            visual_delivery=dlv,
        )

        def _call(*ids: str) -> list[int]:
            res = {"_story_render_sections": [{"channel": "text", "text": "line " + i[:4], "_story_parts": [{"_story_id": i}]} for i in ids]}
            sc = dlv.scope(cl)
            bnd = dlv.begin(cl, {})
            out = dlv.attach(ctx, res, sc, {}, boundary=bnd, tool_name="wait")
            return [f["seq"] for f in (out.get("_visual_observations") or {}).get("visual_frames", [])]

        return hist, cl, _cap, (ctx, _call)

    hist1, cl1, cap1, (ctx1, call1) = _make_session()
    cap1(uuid.uuid4().hex)
    disable_reader(ctx1)
    assert ctx1.visual_delivery._needs_baseline is True and ctx1.visual_delivery._baseline_since_enabled is True
    assert call1() == []
    hist1.note_visuals_enabled()
    l1, l2, l3 = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    cap1(l1)
    cap1(l2)
    cl1.see_visuals = True
    assert call1(l1, l2) == [2, 3]
    cap1(l3)
    assert call1(l3) == [4]


def test_vo_first_make_session_see_visuals() -> None:
    import base64
    import uuid
    from vnflight.reader_continuation import attach_reader, disable_reader
    def _make_session() -> tuple[vh.VisualHistory, Any, Any, Any]:
        hist = vh.VisualHistory()
        src = uuid.uuid4().hex
        cnt = [0]

        def _cap(sid: str) -> None:
            cnt[0] += 1
            hist.append({
                "visual": {"sequence": cnt[0], "after_story_id": sid, "timeline_serial": 1},
                "_source_id": src,
                "image": base64.b64encode(b"png-bytes-%d" % cnt[0]).decode("ascii"),
            })

        class _Cl:
            bridge_url, slot_prefix, credential, session_runtime = "http://b", "slot-1", None, None
            see_visuals, _see_visuals_observed = False, True

            def visual_history(self, **opts: Any) -> dict[str, Any]:
                opts.pop("timeout", None)
                if opts.get("limit") is None:
                    opts.pop("limit", None)
                return hist.snapshot(**opts)

        cl = _Cl()
        dlv = vh.VisualDelivery()
        ctx = NS(
            client=cl,
            hooks=NS(format_screenshot=None),
            reader_continuation=None,
            visual_reply_prepare=None,
            visual_delivery=dlv,
        )

        def _call(*ids: str) -> list[int]:
            res = {"_story_render_sections": [{"channel": "text", "text": "line " + i[:4], "_story_parts": [{"_story_id": i}]} for i in ids]}
            sc = dlv.scope(cl)
            bnd = dlv.begin(cl, {})
            out = dlv.attach(ctx, res, sc, {}, boundary=bnd, tool_name="wait")
            return [f["seq"] for f in (out.get("_visual_observations") or {}).get("visual_frames", [])]

        return hist, cl, _cap, (ctx, _call)

    hist2, cl2, cap2, (ctx2, call2) = _make_session()
    rep = {"see_visuals": False}
    cl2._get = lambda path, *_a, **_k: (
        setattr(cl2, "_see_visuals_observed", True) if path == "/state" else None,
        setattr(cl2, "see_visuals", rep["see_visuals"]) if path == "/state" else None,
        (200, {"status": "waiting_for_input", "see_visuals": rep["see_visuals"], "game_state": {}}),
    )[2]
    cl2.attach_to_running_slot = lambda **_k: True
    assert attach_reader(ctx2) and ctx2.visual_delivery._needs_baseline is True
    assert call2() == []
    rep["see_visuals"] = True
    hist2.note_visuals_enabled()
    ln = uuid.uuid4().hex
    cap2(ln)
    cl2._get("/state")
    assert call2(ln) == [1]

def test_vo_retained_overlay_defaults_to_single_lifetime() -> None:
    from vnflight.bridge import GameState

    def _ov_ev(rows: list[str], gen: str | None) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "type": "screen_content", "texts": [], "screens": ["say", "log"],
            "overlay_texts": rows, "overlay_texts_by_screen": {"log": rows},
            "overlay_screens": ["log"], "overlay_retained_screens": ["log"],
        }
        if gen is not None:
            ev["overlay_generations"] = {"log": gen}
        return ev

    for gen in (None, "explicit"):
        gs = GameState()
        try:
            deltas = []
            for rows in (["A"], ["A", "B"], ["A", "B", "C"]):
                ev = _ov_ev(rows, gen)
                gs.push_event(ev)
                deltas.append(ev["passive_overlay_delta"])
            assert deltas == [["A"], ["B"], ["C"]]
            gs.push_event({"type": "screen_content", "texts": [], "screens": ["say"], "overlay_retained_screens": ["log"]})
            ev_d = _ov_ev(["A", "B", "C", "D"], gen)
            gs.push_event(ev_d)
            assert ev_d["passive_overlay_delta"] == ["D"]
        finally:
            gs._durability.close()


def test_vo_archived_slot_restart_and_interrupted_checkpoint_preserve_visual_narration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport
    from vnflight import visual_history as vh
    from vnflight.client import BridgeClient
    from vnflight.handlers import HandlerContext, handle_tool
    from vnflight.reader_continuation import ReaderContinuation, attach_reader

    transport = InMemoryBridgeTransport(tmp_path / "bridge_vo_arch").install(monkeypatch)
    try:
        peer1, shim1, _ = transport.provision_slot("owned-archive-reader")
        rt1 = NS(path=tmp_path / "agent1.json")

        def _make1() -> HandlerContext:
            cl = BridgeClient(peer1.bridge_url, credential=peer1.credential)
            cl.session_runtime = rt1
            ctx = HandlerContext(cl)
            attach_reader(ctx)
            return ctx

        assert shim1.push_event({"type": "game_state", "see_visuals": True, "interactions": []})[0] == 200
        assert shim1.push_event({"type": "narration", "text": "Synthetic line already read."})[0] == 200
        handle_tool(_make1(), "wait", {"timeout": 0.1})
        assert shim1.push_event({"type": "narration", "text": "Synthetic final narration."})[0] == 200
        assert shim1.push_event({"type": "process_exiting", "reason": "quit"})[0] == 200
        c_arch, archived = peer1._get("/state")
        assert c_arch == 200 and archived.get("reservation_ended") is True
        assert archived["game_state"] == {} and archived["see_visuals"] is None
        restarted1 = _make1()
        assert restarted1.client.see_visuals is True and (tmp_path / "agent1.reader.json").exists()
        res1 = handle_tool(restarted1, "wait", {"timeout": 0.1})
        assert "Synthetic final narration." in res1["text"] and "Synthetic line already read." not in res1["text"]

        peer2, shim2, gs2 = transport.provision_slot("owned-checkpoint-crash")
        assert gs2 is not None
        rt2 = NS(path=tmp_path / "agent2.json")

        def _make2() -> HandlerContext:
            cl = BridgeClient(peer2.bridge_url, credential=peer2.credential)
            cl.session_runtime = rt2
            ctx = HandlerContext(cl, visual_delivery=vh.VisualDelivery(clock=transport.clock.monotonic, sleep=transport.clock.sleep))
            attach_reader(ctx)
            return ctx

        def _seqs(res: dict[str, Any]) -> list[int]:
            return [f["seq"] for f in (res.get("_visual_observations") or {}).get("visual_frames", [])]

        assert shim2.push_event({"type": "game_state", "see_visuals": True, "interactions": []})[0] == 200
        assert shim2.push_event({"type": "narration", "text": "Synthetic line already read."})[0] == 200
        first2 = _make2()
        handle_tool(first2, "wait", {"timeout": 0.1})
        gs2.push_event(_frame(1))
        assert shim2.push_event({"type": "narration", "text": "Synthetic line with a picture."})[0] == 200
        orig_save = ReaderContinuation.save
        monkeypatch.setattr(ReaderContinuation, "save", lambda _self, _ctx: None)
        lost = handle_tool(first2, "wait", {"timeout": 0.1})
        assert "Synthetic line with a picture." in lost["text"] and _seqs(lost) == [1]
        monkeypatch.setattr(ReaderContinuation, "save", orig_save)
        res2 = handle_tool(_make2(), "wait", {"timeout": 0.1})
        assert "Synthetic line with a picture." in res2["text"] and _seqs(res2) == [1]
        again2 = handle_tool(_make2(), "wait", {"timeout": 0.1})
        assert "Synthetic line with a picture." not in again2["text"] and _seqs(again2) == []
    finally:
        transport.close()


# ---- Closing view content requirements and acknowledged delivery retention across slot closure ----

def _vo_closing_history() -> VisualHistory:
    from host_spec_helpers import visual_terminal_screen, visual_view_frame

    anchor = "a" * 32
    history = VisualHistory()
    visual_terminal_screen(history, ("Owned A",), (10,), anchor=anchor)
    history.append(visual_view_frame(1, "terminal", anchor=anchor))
    visual_terminal_screen(history, ("Owned A", "Owned B"), (10, 20), anchor=anchor)
    closing = visual_view_frame(2, "terminal", anchor=anchor)
    closing["visual"]["view_closing"] = True
    history.append(closing)
    return history


def test_vo_closing_sample_waits_for_new_row_not_credited_anchor() -> None:
    from host_spec_helpers import visual_eligible

    anchor = "a" * 32
    history = _vo_closing_history()
    token_a = visual_content_token(history.epoch, 10, "Owned A")
    token_b = visual_content_token(history.epoch, 20, "Owned B")
    page = history.snapshot(automatic=True, eligibility=visual_eligible("view:" + anchor, token_a))
    assert [f["seq"] for f in page["visual_frames"]] == [1]
    page2 = history.snapshot(automatic=True, eligibility=visual_eligible("view:" + anchor, token_a, token_b))
    assert [f["seq"] for f in page2["visual_frames"]] == [1, 2]


def test_vo_closing_sample_without_content_rows_rides_its_view() -> None:
    from host_spec_helpers import visual_eligible, visual_view_frame

    anchor = "a" * 32
    history = VisualHistory()
    history.append(visual_view_frame(1, "terminal", anchor=anchor))
    closing = visual_view_frame(2, "terminal", anchor=anchor)
    closing["visual"]["view_closing"] = True
    history.append(closing)
    page = history.snapshot(automatic=True, eligibility=visual_eligible("view:" + anchor))
    assert [f["seq"] for f in page["visual_frames"]] == [1, 2]


def _vo_ack_eligibility(page: dict[str, Any] | None = None) -> dict[str, Any]:
    page = page or {}
    return dict(
        anchors=[],
        consumed=page.get("consumed_sequences", []),
        deferred=page.get("deferred_sequences", []),
        current_view="",
    )


def _vo_archived_kept_seqs(transport: Any, client: BridgeClient) -> list[int]:
    archived = transport.manager.transaction_archives.get(client.credential.binding.slot_id)
    return [f["seq"] for f, _ in archived._visual_history._frames]


def test_vo_frame_left_out_by_reply_guard_survives_slot_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport

    transport = InMemoryBridgeTransport(tmp_path / "vo_ack_guard").install(monkeypatch)
    try:
        client, shim_peer, game = transport.provision_slot("owned-ack-guard")
        assert game is not None
        game.push_event({"type": "game_state", "see_visuals": True, "interactions": []})
        first = client.visual_history(automatic=True, eligibility=_vo_ack_eligibility())
        for n in (1, 2, 3):
            game.push_event(_frame(n))
        page = client.visual_history(after=first["next_cursor"], automatic=True, eligibility=_vo_ack_eligibility())
        assert [f["capture_sequence"] for f in page["visual_frames"]] == [1, 2, 3]
        defer_reply_frames(page, {1, 2})
        assert shim_peer.push_event({"type": "process_exiting", "reason": "quit"})[0] == 200
        after = client.visual_history(after=page["next_cursor"], automatic=True, eligibility=_vo_ack_eligibility(page))
        assert [f["capture_sequence"] for f in after["visual_frames"]] == [3]
        assert not after.get("gap")
        assert _vo_archived_kept_seqs(transport, client) == [3]
    finally:
        transport.close()


def test_vo_archive_read_guarded_after_closure_survives_another_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport

    transport = InMemoryBridgeTransport(tmp_path / "vo_ack_archive").install(monkeypatch)
    try:
        client, shim_peer, game = transport.provision_slot("owned-ack-archive")
        assert game is not None
        game.push_event({"type": "game_state", "see_visuals": True, "interactions": []})
        for n in (1, 2):
            game.push_event(_frame(n))
        assert shim_peer.push_event({"type": "process_exiting", "reason": "quit"})[0] == 200
        page = client.visual_history(automatic=True, eligibility=_vo_ack_eligibility())
        assert [f["capture_sequence"] for f in page["visual_frames"]] == [1, 2]
        defer_reply_frames(page, {1})
        other, _, _ = transport.provision_slot("other")
        assert transport.manager.free(other.credential.binding.slot_id)
        after = client.visual_history(after=page["next_cursor"], automatic=True, eligibility=_vo_ack_eligibility(page))
        assert [f["capture_sequence"] for f in after["visual_frames"]] == [2]
        assert not after.get("gap")
    finally:
        transport.close()


def test_vo_final_reply_stays_rereadable_until_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport

    transport = InMemoryBridgeTransport(tmp_path / "vo_ack_reread").install(monkeypatch)
    try:
        client, shim_peer, game = transport.provision_slot("owned-ack-reread")
        assert game is not None
        game.push_event({"type": "game_state", "see_visuals": True, "interactions": []})
        first = client.visual_history(automatic=True, eligibility=_vo_ack_eligibility())
        game.push_event(_frame(1))
        final = client.visual_history(after=first["next_cursor"], automatic=True, eligibility=_vo_ack_eligibility())
        game.push_event(_frame(2))
        assert shim_peer.push_event({"type": "process_exiting", "reason": "quit"})[0] == 200
        assert _vo_archived_kept_seqs(transport, client) == [1, 2]
        other, _, _ = transport.provision_slot("other")
        assert transport.manager.free(other.credential.binding.slot_id)
        again = client.visual_history(after=first["next_cursor"], automatic=True, eligibility=_vo_ack_eligibility())
        assert [f["capture_sequence"] for f in again["visual_frames"]] == [1, 2]
        client.visual_history(after=final["next_cursor"], automatic=True, eligibility=_vo_ack_eligibility())
        assert _vo_archived_kept_seqs(transport, client) == [2]
    finally:
        transport.close()


def test_visual_reply_byte_cap_reports_omissions_and_counts_compressed_bytes() -> None:
    import base64
    from vnflight.visual_history import VisualHistory

    history = VisualHistory(max_bytes=12000, max_response_bytes=4500)
    raw = b"x" * 3000
    for n in range(1, 4):
        history.append(_frame(n, base64.b64encode(raw).decode("ascii")))
    assert history._bytes <= 12000
    assert history._frames[-1][0]["image"] == raw
    page = history.snapshot(automatic=True)
    assert len(page["visual_frames"]) == 1
    assert page["omitted_frames"] > 0
    assert page["visual_frames"][0]["seq"] == history._frames[0][0]["seq"]
    assert page["has_more"]


@pytest.mark.parametrize("value,size", [("512 MiB", 512 * 1024**2), ("1.5 GiB", 1536 * 1024**2), ("2GB", 2_000_000_000)])
def test_operator_byte_units_construct_visual_history_without_allocating_budget(
    monkeypatch: pytest.MonkeyPatch, value: str, size: int
) -> None:
    from vnflight.visual_history import VisualHistory

    monkeypatch.setenv("VNFLIGHT_VISUAL_BUFFER_BYTES", value)
    history = VisualHistory()
    assert history.max_bytes == size and history._bytes == 0


def test_mcp_byte_guard_without_count_sampling_leaves_cursor_in_charge() -> None:
    from vnflight.visual_motion import defer_reply_frames

    page = {
        "visual_frames": [{"seq": 5}, {"seq": 6}],
        "next_cursor": "e:6",
        "consumed_sequences": [],
        "_previous_consumed": [],
        "_previous_deferred": [],
    }
    defer_reply_frames(page, {5})
    assert page["next_cursor"] == "e:5" and "deferred_sequences" not in page


@pytest.mark.parametrize(
    "sample,budget,count,expected",
    [
        ("all", "4 KiB", 1, [([1], False), ([], False)]),
        ("1", "128 KiB", 1, [([1], False), ([], False)]),
        ("1", "4 KiB", 1, [([1], False), ([], False)]),
        ("2", "48 KiB", 2, [([1], True), ([2], False), ([], False)]),
    ],
)
def test_sampled_stills_wait_for_next_reply_all_combinations(
    monkeypatch: pytest.MonkeyPatch, sample: str, budget: str, count: int, expected: list[Any]
) -> None:
    import base64
    import io
    import random
    from PIL import Image
    from vnflight.bridge import GameState

    def _png(seed: int) -> str:
        pixels = random.Random(seed).randbytes(96 * 96 * 3)
        stream = io.BytesIO()
        Image.frombytes("RGB", (96, 96), pixels).save(stream, format="PNG")
        return base64.b64encode(stream.getvalue()).decode("ascii")

    anchors = ["%032x" % n for n in range(1, count + 1)]
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", sample)
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_BYTES", budget)
    monkeypatch.setenv("VNFLIGHT_VISUAL_BUFFER_BYTES", "1536 MiB")
    slot = GameState()
    try:
        slot.push_event({"type": "game_state", "interactions": [], "see_visuals": True})
        for seq, anchor in enumerate(anchors, 1):
            slot.push_event(
                {
                    "type": "screenshot",
                    "image": _png(41 + seq),
                    "_source_id": "owned-test-fixture",
                    "visual": {
                        "sequence": seq,
                        "before_story": True,
                        "view_anchor": anchor,
                        "view_kind": "map",
                        "view_stage": "settled",
                        "triggers": ["selected_view"],
                    },
                }
            )
        eligibility: dict[str, Any] = {"anchors": ["view:" + a for a in anchors], "current_view": anchors[-1], "consumed": []}
        cursor = None
        pages = []
        for _ in range(count + 1):
            page = slot.get_visual_history(after=cursor, automatic=True, eligibility=eligibility)
            cursor = page["next_cursor"]
            eligibility["consumed"] = page["consumed_sequences"]
            pages.append(([f["seq"] for f in page["visual_frames"] if f.get("image")], page["has_more"]))
        assert pages == expected
    finally:
        slot._durability.close()
        slot._close_log()
