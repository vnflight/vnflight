"""Consolidated executable specification for the Visual & Passive-Overlay Kernel.

Covers:
- ``src/vnflight/overlay.py`` (Contract OV1: passive row differencing, numeric HUD refresh, provenance alignment)
- ``src/vnflight/overlay_ledger.py`` (Contract OL1: bounded pending/durable/provisional/recovered ledgers)
- ``src/vnflight/visual_settings.py`` & ``src/vnflight/visual_motion.py`` (Contracts VS1, VM1)
- ``src/vnflight/visual_history.py`` (Contracts VH1-VH5 + VisualHistoryStateMachine; clock-injected, zero sleeps)
- ``src/vnflight/overlay_presentation.py`` (Contracts OP1-OP4 + OverlayPresentationStateMachine; clock-injected, zero HTTP)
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
from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from vnflight import handlers, mcp, overlay_presentation as op, visual_history as vh
from vnflight.action_outcome import refusal
from vnflight.bridge import BridgeHandler, GameState
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialRole
from vnflight.format import build_wait_data, format_wait_text
from vnflight.overlay import (
    _delta_indices_after_in_place_refresh,
    align_row_provenance,
    passive_row_delta_indices,
    passive_rows_delta,
)
from vnflight.overlay_ledger import (
    hold_pending_deliveries,
    register_receipt,
    trim_oldest,
    trim_provisional_deliveries,
)
from vnflight.presentation import set_presentation, story_section
from vnflight.presentation_lane import run_public_tool
from vnflight.reader_continuation import attach_reader
from vnflight.visual_history import (
    FrameCaption,
    VisualDelivery,
    VisualHistory,
    _bound_image_reply,
    _capture_precedes_call,
    _delivered_identities,
    _drop_unpreparable_frames,
    _earlier_visual_timeline,
    _handoff_bytes,
    _refresh_reused,
    _withdraw_own_write,
    annotate_image_batch,
    deflate_png_base64,
    image_content_kwargs,
    interleaved_visual_items,
    visual_content_items,
    visual_content_token,
)
from vnflight.visual_motion import defer_reply_frames, motion_caption, motion_metadata
from vnflight.visual_settings import byte_limit, reply_images


PNG_1X1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def _synthetic_png_bytes(width: int = 24, height: int = 16, level: int = 0, seed: int | None = None) -> bytes:
    if seed is None:
        raw_pixels = (b"\x00" + (b"\x1d\x3c\x5a" * width)) * height
    else:
        rng = random.Random(seed)
        raw_pixels = b"".join(b"\x00" + rng.randbytes(width * 3) for _ in range(height))
    packed = zlib.compress(raw_pixels, level)
    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    text = _png_chunk(b"tEXt", b"comment\x00owned")
    idat = _png_chunk(b"IDAT", packed)
    iend = _png_chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + text + idat + iend


def _frame(seq: int, image: str = PNG_1X1, source: str = "capture-source", **context: Any) -> dict[str, Any]:
    if not context:
        context["before_story"] = True
    return {
        "type": "screenshot",
        "image": image,
        "_source_id": source,
        "visual": {
            "sequence": seq,
            "captured_at": float(seq),
            "timeline_serial": context.pop("timeline_serial", 1),
            "say_serial": context.pop("say_serial", 2),
            "triggers": context.pop("triggers", ["scene_change"]),
            **context,
        },
    }


def _make_visual_reader(tmp_path: Path, history: VisualHistory, *, clock=None, sleep=None):
    session_path = tmp_path / "agent_session.json"
    binding = CredentialBinding("http://127.0.0.1:8385", "br-1", "gl-1", 1)
    cred = Credential(CredentialRole.SLOT, binding, "slot-secret")

    def call_vh(**kw: Any) -> dict[str, Any]:
        kw.pop("timeout", None)
        return history.snapshot(**kw)

    client = NS(
        see_visuals=True,
        _see_visuals_observed=True,
        bridge_url="http://127.0.0.1:8385",
        slot_prefix="/1",
        credential=cred,
        session_runtime=NS(path=session_path),
        visual_history=call_vh,
    )
    feed = VisualDelivery(clock=clock, sleep=sleep)
    ctx = NS(client=client, hooks=NS(format_screenshot=None), reader_continuation=None)
    return feed, ctx


# ---------------------------------------------------------------------------
# OV1: Passive-Overlay Differencing & Provenance Alignment (overlay.py)
# ---------------------------------------------------------------------------

def test_ov1_passive_provenance_alignment_and_rolling_panel_deltas():
    # Provenance alignment across equal, replace, insert, delete & mismatched provenance length
    assert align_row_provenance(["H", "old"], ["H", "new", "ADD"], [10, 20], 30) == [10, 30, 30]
    assert align_row_provenance(["H", "drop", "keep"], ["H", "keep"], [10, 20, 30], 40) == [10, 30]
    assert align_row_provenance(["A", "B"], ["A", "B", "C"], [99], 50) == [50, 50, 50]

    # Exact match, prefix append, repeated occurrence, rolling tail overlap, pinned-title rolling body overlap
    assert passive_row_delta_indices(["A", "B"], ["A", "B"]) == []
    assert passive_row_delta_indices(["SAME"], ["SAME", "SAME"]) == [1]
    assert passive_rows_delta(["r1", "r2", "r3"], ["r2", "r3", "r4", "r5"]) == ["r4", "r5"]
    assert passive_rows_delta(["TITLE", "r1", "r2", "r3"], ["TITLE", "r2", "r3", "r4"]) == ["r4"]

    # Divergent panel without >=2-row stable anchor replays from divergence
    assert passive_rows_delta(["OLD TITLE", "old body"], ["NEW TITLE", "new body"]) == ["NEW TITLE", "new body"]
    assert passive_rows_delta(["H", "only_one_anchor", "old"], ["H", "changed", "only_one_anchor", "new"]) == [
        "changed", "only_one_anchor", "new"
    ]

    # In-place counter refresh + append delivers ONLY appended rows
    prev_audit = [
        "ARIA SOURCE CODE AUDIT - REPORT",
        "Commissioned locally.",
        "Core integrity now 57%.",
        "FINDINGS:",
        "1. downgrade",
        "2. old handshake",
        "Annotated.",
        "1 drive in the bag.",
    ]
    next_audit = [
        "ARIA SOURCE CODE AUDIT - REPORT",
        "Commissioned locally.",
        "Core integrity now 54%.",
        "FINDINGS:",
        "1. downgrade",
        "2. old handshake",
        "Annotated.",
        "0 drives in the bag.",
        "DRIVE LOADED - HASH RUNNING.",
    ]
    assert passive_rows_delta(prev_audit, next_audit) == ["DRIVE LOADED - HASH RUNNING."]

    # Equal-size numeric vs text replacements & counter refresh with appended story
    for before, after, expected in (
        ("9", "10", []),
        ("3", "4", []),
        ("09:59", "10:00", []),
        ("Rain", "Sunny", ["Sunny"]),
        ("The door opened.", "The door closed.", ["The door closed."]),
    ):
        assert passive_rows_delta(
            ["Header", before, "Anchor one", "Anchor two", "Footer"],
            ["Header", after, "Anchor one", "Anchor two", "Footer"],
        ) == expected
    for before, after in (("9", "10"), ("09:59", "10:00")):
        assert passive_rows_delta(
            ["HUD", before, "Old story one", "Old story two", "Footer"],
            ["HUD", after, "Old story one", "Old story two", "Footer", "Fresh story"],
        ) == ["Fresh story"]


def test_ov1_passive_unequal_non_numeric_expansion_before():
    # Unequal non-numeric expansion BEFORE stable anchor returns None -> replays from common prefix!
    assert _delta_indices_after_in_place_refresh(
        ["H", "old1", "A1", "A2"], ["H", "new1", "new2", "A1", "A2"], 1
    ) is None
    # Delete BEFORE stable anchor (old_start > common, new_start == common) + high-similarity unequal replace AFTER stable anchor
    assert _delta_indices_after_in_place_refresh(
        ["H", "drop_me", "A1", "A2", "shared tail v1", "shared end v1"],
        ["H", "A1", "A2", "shared tail v2", "shared end v2", "surplus_row"],
        1,
    ) == [5]
    # Insert BEFORE stable anchor (old_start == common, new_start > common) + multi-row equal replace
    assert _delta_indices_after_in_place_refresh(
        ["H", "A1", "A2", "Count 1", "Score 2"],
        ["H", "ins_me", "A1", "A2", "Count 9", "Score 8"],
        1,
    ) == [1]
    # Multi-row equal-size text replacement & multi-row numeric refresh + append check every offset (offset=0 and offset=1)
    assert passive_rows_delta(
        ["H", "Num 1", "Text old", "A1", "A2"],
        ["H", "Num 2", "Text new", "A1", "A2"],
    ) == ["Text new"]
    assert passive_rows_delta(
        ["H", "Val 1", "Count 2", "A1", "A2"],
        ["H", "Val 8", "Count 9", "A1", "A2", "Appended"],
    ) == ["Appended"]
    # Direct boundary checks on _delta_indices_after_in_place_refresh: common=0 prefix is NOT a post-common anchor, 1-row equal is NOT >= 2, high-sim unequal BEFORE anchor returns None
    assert _delta_indices_after_in_place_refresh(["H1", "H2", "shared row a"], ["H1", "H2", "shared row b", "extra"], 0) is None
    assert _delta_indices_after_in_place_refresh(["H", "x", "S", "shared row a"], ["H", "y", "S", "shared row b", "extra"], 1) is None
    assert _delta_indices_after_in_place_refresh(["H", "shared row v1", "A1", "A2"], ["H", "shared row v2", "extra_before", "A1", "A2"], 1) is None
    assert _delta_indices_after_in_place_refresh(["H", "aaaa1", "aaaa2"], ["H", "zzzz1", "zzzz2", "zzzz3"], 1) is None


def test_ov1_passive_similarity_ratio_abcd_abef_ratio():
    # Exact 0.5 similarity ratio boundary: "abcd" vs "abef" (ratio == 0.5) keeps surplus; "abcde" vs "abxyz" (ratio == 0.4) replays all!
    assert _delta_indices_after_in_place_refresh(
        ["H", "c 1", "A1", "A2", "row0 same", "abcd"],
        ["H", "c 2", "A1", "A2", "row0 same!", "abef", "surplus"],
        1,
    ) == [6]
    assert _delta_indices_after_in_place_refresh(
        ["H", "c 1", "A1", "A2", "row0 same", "abcde"],
        ["H", "c 2", "A1", "A2", "row0 same!", "abxyz", "surplus"],
        1,
    ) is None
    # >= 250 items with popular repeated element exercises SequenceMatcher(autojunk=False) in align_row_provenance & ratio check
    pop_prev = [f"u{i}" for i in range(250)] + ["POP"] * 10
    pop_next = ["INS"] + [f"u{i}" for i in range(250)] + ["POP"] * 10
    aligned_pop = align_row_provenance(pop_prev, pop_next, list(range(len(pop_prev))), 999)
    assert aligned_pop[0] == 999 and aligned_pop[-10:] == list(range(250, 260))
    # Character-level SequenceMatcher(autojunk=False) on 250-char string where 'x'*200 is popular (> len//100 + 1)
    s250_a = "".join(chr(0x100 + i) for i in range(50)) + "x" * 200
    s250_b = "".join(chr(0x200 + i) for i in range(50)) + "x" * 200  # ratio 400/500 = 0.8 >= 0.5; autojunk=True drops 'x' -> 0.0!
    assert _delta_indices_after_in_place_refresh(
        ["H", "c 1", "A1", "A2", s250_a],
        ["H", "c 2", "A1", "A2", s250_b, "after_long"],
        1,
    ) == [5]

    # Unrelated expansion AFTER stable anchor (< 0.5 similarity ratio) replays from divergence; >= 0.5 keeps surplus
    assert passive_rows_delta(
        ["HEADER", "stable one", "stable two", "aaaaaaaaaa"],
        ["HEADER", "stable one", "stable two", "zzzzzzzzzz", "extra"],
    ) == ["zzzzzzzzzz", "extra"]
    assert passive_rows_delta(
        ["Header", "Counter 2", "Anchor one", "Anchor two", "aaaaaaaa"],
        ["Header", "Counter 1", "Anchor one", "Anchor two", "zzzzzzzz"],
    ) == ["zzzzzzzz"]

    # Randomized counter-mutation + append stability
    rng = random.Random(0xA37A)
    for case in range(120):
        prev = [f"row {idx}" for idx in range(10)]
        panel = list(prev)
        panel[rng.randrange(0, 2)] += f" {case}"
        panel[rng.randrange(7, 10)] += f" {case + 1}"
        appended = [f"fresh {case}:{i}" for i in range(1 + case % 3)]
        panel.extend(appended)
        assert passive_rows_delta(prev, panel) == appended


# ---------------------------------------------------------------------------
# OL1: Bounded Overlay Occurrence Ledgers (overlay_ledger.py)
# ---------------------------------------------------------------------------

def test_ol1_overlay_ledger_bounds_and_ownership_release():
    receipts: dict[Any, None] = {}
    r1, r2 = ("src", "10", 0), ("src", "11", 0)
    assert register_receipt(receipts, r1) is True
    assert register_receipt(receipts, r1) is False
    assert register_receipt(receipts, r2) is True

    # Eviction at limit=1 releases ONLY evicted row's durable receipt, provisional marker & recovered key
    rec_k1, rec_k2 = (10, "a", 0), (11, "b", 0)
    provisional = [{"id": 1, "text": "a"}, {"id": 2, "text": "b"}]
    recovered = {rec_k1: None, rec_k2: None}
    pending: list[dict[str, Any]] = []
    hold_pending_deliveries(
        pending,
        receipts,
        provisional,
        recovered,
        [
            {"id": 1, "text": "a", "_durable_receipt": r1, "_recovered_occurrence": rec_k1},
            {"id": 2, "text": "b", "_durable_receipt": r2, "_recovered_occurrence": rec_k2},
        ],
        1,
    )
    assert [p["id"] for p in pending] == [2]
    assert receipts == {r2: None}
    assert provisional == [{"id": 2, "text": "b"}]
    assert recovered == {rec_k2: None}

    # limit <= 0 with incoming delivery evicts everything cleanly
    hold_pending_deliveries(pending, receipts, provisional, recovered, [{"id": 3, "text": "c"}], 0)
    assert pending == [] and receipts == {} and provisional == [] and recovered == {}

    # trim_oldest: <= limit no-op, > limit drops oldest unprotected to reach limit, never drops protected
    small = {i: None for i in range(4)}
    trim_oldest(small, limit=4)
    assert list(small) == [0, 1, 2, 3]

    six = {i: None for i in range(6)}
    trim_oldest(six, limit=4)
    assert list(six) == [2, 3, 4, 5]
    # Verify exact protected behavior & exact overflow == 0 boundary
    exact_fit: list[dict[str, Any]] = []
    hold_pending_deliveries(exact_fit, {}, [], {}, [{"id": 10}, {"id": 11}], 2)
    assert [r["id"] for r in exact_fit] == [10, 11]

    prot_six = {i: None for i in range(6)}
    trim_oldest(prot_six, limit=4, protected={0, 1, 2, 3})
    assert list(prot_six) == [0, 1, 2, 3]

    bulk = {i: None for i in range(600)}
    trim_oldest(bulk, limit=200)
    assert len(bulk) <= 200 and max(bulk) == 599

    # trim_provisional_deliveries: preserves protected_ids and bounds unowned markers to limit
    prov_small = [{"id": 1}, {"id": 2}]
    trim_provisional_deliveries(prov_small, limit=2)
    assert len(prov_small) == 2

    prov_zero = [{"id": 1}, {"id": 2}, {"id": 3}]
    trim_provisional_deliveries(prov_zero, limit=0, protected_ids={2})
    assert prov_zero == [{"id": 2}]

    prov_mix = [{"id": i} for i in range(1, 21)]
    trim_provisional_deliveries(prov_mix, limit=5, protected_ids=set(range(1, 11)))
    assert [r["id"] for r in prov_mix] == list(range(1, 11)) + [16, 17, 18, 19, 20]


# ---------------------------------------------------------------------------
# VS1 & VM1: Visual Settings & Motion Metadata/Deferral (visual_settings.py, visual_motion.py)
# ---------------------------------------------------------------------------

def test_vs1_vm1_byte_limit_reply_images(monkeypatch: pytest.MonkeyPatch):
    # byte_limit & reply_images
    monkeypatch.delenv("VNF_TEST_BYTES", raising=False)
    assert byte_limit("VNF_TEST_BYTES", 4096) == 4096
    for raw, expected in (
        ("1", 1),
        ("1 B", 1),
        ("2 KiB", 2048),
        ("512 MiB", 512 * 1024**2),
        ("1.5 GiB", int(1.5 * 1024**3)),
        ("64 GiB", 64 * 1024**3),
        ("4 KB", 4000),
        ("3 MB", 3_000_000),
        ("2GB", 2_000_000_000),
    ):
        monkeypatch.setenv("VNF_TEST_BYTES", raw)
        assert byte_limit("VNF_TEST_BYTES", 99) == expected

    for bad in ("0", "-1GB", "many", "64.01GiB", "65GiB", "9" * 800, ""):
        monkeypatch.setenv("VNF_TEST_BYTES", bad)
        with pytest.raises(ValueError):
            byte_limit("VNF_TEST_BYTES", 99)

    monkeypatch.delenv("VNFLIGHT_VISUAL_REPLY_IMAGES", raising=False)
    assert reply_images() is None
    for raw_ri, exp_ri in ((" ALL ", None), ("1", 1), ("8192", 8192)):
        monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", raw_ri)
        assert reply_images() == exp_ri
    for bad_ri in ("0", "8193", "-2", "many", "1.5"):
        monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", bad_ri)
        with pytest.raises(ValueError):
            reply_images()

    # motion_metadata: v2 open incremental vs v2 closed vs v1 closed vs invalid shapes
    seg = "a" * 32
    open_m = motion_metadata({
        "version": 2,
        "segment": seg,
        "kind": "sampled_motion",
        "frame": 1,
        "closed": False,
        "at": 0.0,
        "observed_seconds": 0.0,
    })
    assert open_m is not None and open_m["closed"] is False and "frames" not in open_m
    assert "Motion sample 1 at 0.00s; capture continuing" in motion_caption(open_m)

    closed_m = motion_metadata({
        "version": 2,
        "segment": seg,
        "kind": "representative_loop",
        "frame": 3,
        "frames": 3,
        "closed": True,
        "at": 0.45,
        "observed_seconds": 1.2,
        "captured_cycles": 2,
        "suppressed_repeats": 4,
        "transform_completed": True,
        "last_observed": True,
        "repeated_endpoint": True,
        "boundary": "observation_window",
        "capture_losses": 2,
    })
    assert closed_m is not None and closed_m["closed"] is True and closed_m["frames"] == 3
    cap_full = motion_caption(closed_m, earlier_narration=True)
    assert "Motion sample 3 at 0.45s" in cap_full
    assert "recorded after narration from an earlier reply" in cap_full
    assert "transform completion" in cap_full
    assert "endpoint shown again to close the segment" in cap_full
    assert "capture window ended" in cap_full
    assert "1.20s observed" in cap_full and "2 complete cycles observed" in cap_full
    assert "2 captures unavailable" in cap_full and "4 repeated samples omitted" in cap_full


def test_vs1_vm1_version_wire_wordings():
    seg = "a" * 32

    # Version 1 wire contract & all boundary wordings
    for b_key, b_txt in (
        ("timeline_changed", "timeline changed"),
        ("total_budget", "capture budget reached"),
        ("capture_error", "capture interrupted"),
        ("writer_error", "capture interrupted"),
        ("privacy_boundary", "capture stopped at input"),
    ):
        m_v1 = motion_metadata({
            "version": 1,
            "segment": seg,
            "kind": "representative_loop",
            "frame": 1,
            "frames": 2,
            "at": 0.1,
            "observed_seconds": 0.8,
            "last_observed": True,
            "boundary": b_key,
            "captured_cycles": 2,
        })
        assert m_v1 is not None
        c_v1 = motion_caption(m_v1)
        assert "Motion sample 1/2 at 0.10s" in c_v1 and b_txt in c_v1 and "representative loop, 2 complete cycles observed" in c_v1

    for invalid_m in (
        None,
        "bad",
        {"version": 3, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 1, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": "BAD", "kind": "sampled_motion", "frame": 1, "frames": 1, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": seg, "kind": "bad_kind", "frame": 1, "frames": 1, "at": 0, "observed_seconds": 0},
        {"version": 2, "segment": seg, "kind": "sampled_motion", "frame": 1, "closed": "no", "at": 0, "observed_seconds": 0},
        {"version": 2, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 2, "closed": False, "at": 0, "observed_seconds": 0},
        {"version": 2, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 2, "closed": True, "at": 0, "observed_seconds": 0},
        {"version": 2, "segment": seg, "kind": "sampled_motion", "frame": 1, "closed": False, "last_observed": True, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 1, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": True, "frames": 2, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 0, "frames": 2, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 3, "frames": 2, "at": 0, "observed_seconds": 0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 2, "at": -0.1, "observed_seconds": 1},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 2, "at": 2.0, "observed_seconds": 1.0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 2, "at": float("inf"), "observed_seconds": 1.0},
        {"version": 1, "segment": seg, "kind": "sampled_motion", "frame": 1, "frames": 2, "at": True, "observed_seconds": 1.0},
    ):
        assert motion_metadata(invalid_m) is None

    # v1 sampled_motion ignores captured_cycles/suppressed_repeats/capture_losses; v1 frame 2 caption omits observed_seconds & endpoint note
    m_v1_sm = motion_metadata({
        "version": 1,
        "segment": seg,
        "kind": "sampled_motion",
        "frame": 2,
        "frames": 2,
        "at": 0.4,
        "observed_seconds": 0.8,
        "captured_cycles": 3,
        "suppressed_repeats": 2,
        "capture_losses": 1,
    })
    assert m_v1_sm is not None
    assert "captured_cycles" not in m_v1_sm and "suppressed_repeats" not in m_v1_sm and "capture_losses" not in m_v1_sm
    c_v1_f2 = motion_caption(dict(m_v1_sm, repeated_endpoint=True))
    assert c_v1_f2 == "(Motion sample 2/2 at 0.40s)"

    # v2 closed rejects non-int / out-of-range optional counters
    m_v2_bad_opt = motion_metadata({
        "version": 2,
        "segment": seg,
        "kind": "sampled_motion",
        "frame": 2,
        "frames": 2,
        "closed": True,
        "at": 0.2,
        "observed_seconds": 0.5,
        "captured_cycles": True,
        "suppressed_repeats": 0,
        "capture_losses": -1,
    })
    assert m_v2_bad_opt is not None
    assert 'captured_cycles' not in m_v2_bad_opt
    assert 'suppressed_repeats' not in m_v2_bad_opt
    assert 'capture_losses' not in m_v2_bad_opt


def test_vs1_vm1_defer_reply_frames_page_retained_rewinds_cursor():
    seg = "a" * 32

    # defer_reply_frames(page, retained): rewinds cursor before omitted frames, filters <= cursor & retained from deferred
    page = {
        "visual_frames": [{"seq": 1}, {"seq": 4}, {"seq": 7}],
        "next_cursor": f"{seg}:7",
        "has_more": False,
        "consumed_sequences": [3, 4, 7, 9],
        "skipped_sequences": [3, 8],
        "deferred_sequences": [1, 3, 10],
        "deferred_frames": 1,
    }
    defer_reply_frames(page, {1})
    assert [f["seq"] for f in page["visual_frames"]] == [1]
    assert page["next_cursor"] == f"{seg}:3"
    assert page["has_more"] is True
    assert page["consumed_sequences"] == [8, 9]
    assert page["deferred_sequences"] == [4, 7, 10]
    assert page["deferred_frames"] == 3
    # No-op when all frames retained
    defer_reply_frames(page, {1})
    assert page["deferred_frames"] == 3


# ---------------------------------------------------------------------------
# VH1-VH5: VisualHistory, Handoff, Compression, Sampling, Delivery & Interleaving
# ---------------------------------------------------------------------------

def test_vh1_deflate_png_base64_lossless_and_malformed_chunks():
    # 1. deflate_png_base64: level-0 shrinks losslessly; non-PNG, truncated, non-contiguous IDAT, unconsumed tail, tiny stay unchanged
    raw_lvl0 = _synthetic_png_bytes(32, 24, level=0)
    b64_lvl0 = base64.b64encode(raw_lvl0).decode("ascii")
    shrunk_b64 = deflate_png_base64(b64_lvl0)
    shrunk_raw = base64.b64decode(shrunk_b64)
    assert len(shrunk_raw) < len(raw_lvl0)
    from PIL import Image
    assert Image.open(io.BytesIO(shrunk_raw)).tobytes() == Image.open(io.BytesIO(raw_lvl0)).tobytes()

    assert deflate_png_base64(123) == 123
    assert deflate_png_base64(base64.b64encode(b"not-a-png").decode("ascii")) == base64.b64encode(b"not-a-png").decode("ascii")
    assert deflate_png_base64(base64.b64encode(raw_lvl0[:-3]).decode("ascii")) == base64.b64encode(raw_lvl0[:-3]).decode("ascii")
    assert deflate_png_base64(b64_lvl0, max_pixels_bytes=16) == b64_lvl0
    raw_noise = _synthetic_png_bytes(32, 32, level=9, seed=7)
    b64_noise = base64.b64encode(raw_noise).decode("ascii")
    assert deflate_png_base64(b64_noise) == b64_noise

    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
    comp = zlib.compress((b"\x00" + b"\x01\x02\x03" * 4) * 4, 0)
    non_contig = b"\x89PNG\r\n\x1a\n" + ihdr + _png_chunk(b"IDAT", comp[:6]) + _png_chunk(b"tEXt", b"k\x00v") + _png_chunk(b"IDAT", comp[6:]) + _png_chunk(b"IEND", b"")
    b64_nc = base64.b64encode(non_contig).decode("ascii")
    assert deflate_png_base64(b64_nc) == b64_nc
    no_ihdr = base64.b64encode(b"\x89PNG\r\n\x1a\n" + _png_chunk(b"tEXt", b"k\x00v") + _png_chunk(b"IDAT", comp) + _png_chunk(b"IEND", b"")).decode("ascii")
    assert deflate_png_base64(no_ihdr) == no_ihdr
    trunc_zlib = base64.b64encode(b"\x89PNG\r\n\x1a\n" + ihdr + _png_chunk(b"IDAT", comp[:-2]) + _png_chunk(b"IEND", b"")).decode("ascii")
    assert deflate_png_base64(trunc_zlib) == trunc_zlib
    bad_alpha = b64_lvl0[:8] + "$" + b64_lvl0[8:]
    assert deflate_png_base64(bad_alpha) == bad_alpha


def test_vh1_handoff_staging_rescan_and_image_content_kwargs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw_lvl0 = _synthetic_png_bytes(32, 24, level=0)
    b64_lvl0 = base64.b64encode(raw_lvl0).decode("ascii")
    bad_alpha = b64_lvl0[:8] + "$" + b64_lvl0[8:]
    h_dir = tmp_path / "handoff"
    h_dir.mkdir()
    (h_dir / ("f" * 64 + ".png")).mkdir()  # directory entry named .png -> skipped by is_file!
    vh._HANDOFF_SCANS.clear()
    mono = [1000.0]
    wall = [200_000.0]
    old_hash = "a" * 64 + ".png"
    old_hash2 = "0" * 64 + ".png"
    keep_hash = "b" * 64 + ".png"
    (h_dir / old_hash).write_bytes(b"old")
    (h_dir / old_hash2).write_bytes(b"old2")
    (h_dir / keep_hash).write_bytes(b"keep!")
    (h_dir / "other.txt").write_bytes(b"ignored")
    cutoff = wall[0] - vh._HANDOFF_MAX_AGE
    os.utime(h_dir / old_hash, (cutoff - 1, cutoff - 1))
    os.utime(h_dir / old_hash2, (cutoff - 2, cutoff - 2))
    os.utime(h_dir / keep_hash, (cutoff, cutoff))

    assert _handoff_bytes(h_dir, clock=lambda: mono[0], wall_clock=lambda: wall[0]) == 5
    assert not (h_dir / old_hash).exists() and not (h_dir / old_hash2).exists() and (h_dir / keep_hash).exists()
    os.utime(h_dir / keep_hash, (cutoff - 5, cutoff - 5))
    mono[0] += 3599.0
    assert _handoff_bytes(h_dir, clock=lambda: mono[0], wall_clock=lambda: wall[0]) == 5
    mono[0] += 1.0
    assert _handoff_bytes(h_dir, clock=lambda: mono[0], wall_clock=lambda: wall[0]) == 0
    assert not (h_dir / keep_hash).exists()

    p_ref = h_dir / ("c" * 64 + ".png")
    assert _refresh_reused(p_ref, now_ns=1_000_000_000) is False
    p_ref.write_bytes(b"1234")
    t0_ns = p_ref.stat().st_mtime_ns
    assert _refresh_reused(p_ref, now_ns=t0_ns) is True and p_ref.stat().st_mtime_ns >= t0_ns + 1000

    p_w1 = h_dir / ("d" * 64 + ".png")
    p_w1.write_bytes(b"mine")
    _withdraw_own_write(p_w1, p_w1.stat().st_mtime_ns)
    assert not p_w1.exists()

    p_w2 = h_dir / ("e" * 64 + ".png")
    p_w2.write_bytes(b"reused")
    orig_ns = p_w2.stat().st_mtime_ns
    _refresh_reused(p_w2, now_ns=orig_ns)
    _withdraw_own_write(p_w2, orig_ns)
    assert p_w2.exists()
    p_w2.unlink()
    p_ref.unlink()

    monkeypatch.delenv("VNFLIGHT_VISUAL_HANDOFF_DIR", raising=False)
    assert "_meta" not in image_content_kwargs(PNG_1X1)
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_DIR", str(h_dir))
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_BYTES", "1 MiB")
    staged = image_content_kwargs(PNG_1X1, clock=lambda: mono[0], wall_clock=lambda: wall[0])
    sha = hashlib.sha256(base64.b64decode(PNG_1X1)).hexdigest()
    assert staged["_meta"] == {"vnflight/image": {"sha256": sha}} and (h_dir / (sha + ".png")).is_file()
    assert image_content_kwargs(PNG_1X1, clock=lambda: mono[0], wall_clock=lambda: wall[0])["_meta"]["vnflight/image"]["sha256"] == sha
    non_png_b64 = base64.b64encode(b"plain-bytes").decode("ascii")
    assert image_content_kwargs(non_png_b64)["_meta"]["vnflight/image"]["sha256"] == hashlib.sha256(b"plain-bytes").hexdigest()
    assert "_meta" not in image_content_kwargs(bad_alpha) and "_meta" not in image_content_kwargs(123)
    png_2mib = b"\x89PNG\r\n\x1a\n" + b"z" * (2 * 1024 * 1024 - 8)
    png_over_2mib = png_2mib + b"!"
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_BYTES", "8 MiB")
    r_2m = image_content_kwargs(base64.b64encode(png_2mib).decode("ascii"), clock=lambda: mono[0], wall_clock=lambda: wall[0])
    sha_2m = hashlib.sha256(png_2mib).hexdigest()
    assert (h_dir / (sha_2m + ".png")).is_file() and r_2m["_meta"]["vnflight/image"]["sha256"] == sha_2m
    (h_dir / (sha_2m + ".png")).unlink()
    r_o2m = image_content_kwargs(base64.b64encode(png_over_2mib).decode("ascii"), clock=lambda: mono[0], wall_clock=lambda: wall[0])
    sha_o2m = hashlib.sha256(png_over_2mib).hexdigest()
    assert not (h_dir / (sha_o2m + ".png")).exists() and r_o2m["_meta"]["vnflight/image"]["sha256"] == sha_o2m

    cur_used = _handoff_bytes(h_dir, clock=lambda: mono[0], wall_clock=lambda: wall[0])
    sha_l0 = hashlib.sha256(raw_lvl0).hexdigest()
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_BYTES", str(cur_used + len(raw_lvl0) - 1))
    res_small = image_content_kwargs(b64_lvl0, clock=lambda: mono[0], wall_clock=lambda: wall[0])
    assert "vnflight/image" in res_small["_meta"] and not (h_dir / (sha_l0 + ".png")).exists()
    monkeypatch.setenv("VNFLIGHT_VISUAL_HANDOFF_BYTES", str(cur_used + len(raw_lvl0)))
    image_content_kwargs(b64_lvl0, clock=lambda: mono[0], wall_clock=lambda: wall[0])
    assert (h_dir / (sha_l0 + ".png")).is_file()


def test_vh1_bound_image_reply_exact_byte_budget_and_caption_offsets():
    # 3. _bound_image_reply exact byte budget, Pydantic model_dump, text-only fast path & annotate_image_batch boundaries
    assert _bound_image_reply([NS(type="text", text="only text")], 10) == [NS(type="text", text="only text")]
    from mcp.types import ImageContent, TextContent
    t1 = TextContent(type="text", text="Line one")
    t2 = TextContent(type="text", text="Line two — non-ascii")
    non_txt = NS(type="other", data="aux", mimeType="text/plain", meta=None)
    im1 = ImageContent(type="image", data=PNG_1X1, mimeType="image/png", _meta={"vnflight/visual-sequence": 1, "vnflight/image": {"sha256": "1" * 64}})
    im2 = ImageContent(type="image", data=PNG_1X1, mimeType="image/png", _meta={"vnflight/visual-sequence": 2})  # missing sha256 -> caption carries on!
    im3 = ImageContent(type="image", data=PNG_1X1, mimeType="image/png", _meta={"vnflight/visual-sequence": 3, "vnflight/image": {"sha256": "3" * 64}})
    # Compute exact budget that fits 2 images (im1 + im2) so budget keeps 2 and budget - 1 keeps 1!
    b_t1 = len(json.dumps(t1.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2
    b_t2 = len(json.dumps(t2.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2
    b_nt = len(json.dumps({"type": "other", "data": "aux", "mimeType": "text/plain", "_meta": None}, ensure_ascii=True).encode("utf-8")) + 2
    joined_t = "Line one\nLine two — non-ascii"
    b_join = len(json.dumps(joined_t, ensure_ascii=True).encode("utf-8"))
    off_after_t2 = len("Line one") + len("Line two — non-ascii") + 1
    e1 = {"sha256": "0" * 64, "mime_type": "image/png", "caption": "Line two — non-ascii", "text_offset": off_after_t2}
    c_im1 = len(json.dumps(im1.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2 + len(json.dumps(e1, ensure_ascii=True).encode("utf-8")) + 2
    c_im2 = len(json.dumps(im2.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2 + len(json.dumps(e1, ensure_ascii=True).encode("utf-8")) + 2
    exact_2_budget = 1024 + b_t1 + b_t2 + b_nt + b_join + c_im1 + c_im2
    kept_2 = _bound_image_reply([t1, t2, non_txt, im1, im2, im3], exact_2_budget)
    assert len([p for p in kept_2 if p.type == "image"]) == 2
    kept_1 = _bound_image_reply([t1, t2, non_txt, im1, im2, im3], exact_2_budget - 1)
    assert len([p for p in kept_1 if p.type == "image"]) == 1

    # annotate_image_batch skips image lacking sha256 while carrying caption/offset to next image, and enforces 128 KiB reply-text cap
    ann_carry = annotate_image_batch([
        NS(type="text", text="First"),
        NS(type="text", text="Second"),
        NS(type="image", data=PNG_1X1, mimeType="image/png", meta={}),
        NS(type="image", data=PNG_1X1, mimeType="image/png", meta={"vnflight/image": {"sha256": "9" * 64}}),
    ])
    b_list = ann_carry[-1].meta["vnflight/image-batch"]
    assert b_list == [{"sha256": "9" * 64, "mime_type": "image/png", "caption": "Second", "text_offset": 12}]
    ann_128k = annotate_image_batch([
        NS(type="text", text="a" * (128 * 1024)),
        NS(type="image", data=PNG_1X1, mimeType="image/png", meta={"vnflight/image": {"sha256": "8" * 64}}),
    ])
    assert "vnflight/reply-text" in ann_128k[-1].meta
    ann_over_128k = annotate_image_batch([
        NS(type="text", text="a" * (128 * 1024 + 1)),
        NS(type="image", data=PNG_1X1, mimeType="image/png", meta={"vnflight/image": {"sha256": "8" * 64}}),
    ])
    assert "vnflight/reply-text" not in ann_over_128k[-1].meta


def test_vh1_handoff_bound_image_reply_annotate_image_batch_framecapt():
    # 3. _bound_image_reply & annotate_image_batch & FrameCaption omission pairing
    frames_dbg = [{"seq": i, "capture_sequence": i, "image": PNG_1X1} for i in (1, 2)]
    pieces = visual_content_items({"visual_frames": frames_dbg}, debug=True)
    parts = []
    for kind, val in pieces:
        if kind == "text":
            parts.append(NS(type="text", text=val, meta={"vnflight/motion-caption": getattr(val, "sequence", None)}))
        else:
            seq_idx = 1 + sum(p.type == "image" for p in parts)
            parts.append(NS(
                type="image",
                data=PNG_1X1,
                mimeType="image/png",
                meta={"vnflight/visual-sequence": seq_idx, "vnflight/image": {"sha256": f"{seq_idx:064x}"}},
            ))
    annotated = annotate_image_batch(list(parts), reply_bytes=1)
    shown_txt = " ".join(p.text for p in annotated if p.type == "text")
    assert "Captured frame 1" in shown_txt and "Captured frame 2" not in shown_txt
    imgs_kept = [p for p in annotated if p.type == "image"]
    assert len(imgs_kept) == 1
    assert imgs_kept[0].meta["vnflight/visual-omitted"] == 1 or annotated[-1].meta["vnflight/visual-omitted"] == 1
    assert imgs_kept[-1].meta["vnflight/image-batch"][0]["sha256"] == f"{1:064x}"
    assert "Captured frame 1" in imgs_kept[-1].meta["vnflight/reply-text"]

    # visual_content_token validation
    ep = "a" * 32
    tok = visual_content_token(ep, 5, "  Hello world  ")
    assert tok is not None and tok.startswith("content:")
    assert visual_content_token("bad", 5, "Hello") is None
    assert visual_content_token(ep, True, "Hello") is None
    assert visual_content_token(ep, 5, "   ") is None


def test_vh2_vh3_retention_invalid_frames_ack_keep_reply_tail(monkeypatch: pytest.MonkeyPatch):
    # 1. Retention, invalid frames, ack/discard/keep_reply_tail, observe_screen content tokens
    history = VisualHistory()
    for n in range(1, 81):
        history.append(_frame(n))
    assert all(isinstance(f["image"], bytes) for f, _ in history._frames)
    page80 = history.snapshot(automatic=True)
    assert [f["capture_sequence"] for f in page80["visual_frames"]] == list(range(1, 81))
    assert page80["omitted_frames"] == 0
    assert history.snapshot(after=page80["next_cursor"], automatic=True)["visual_frames"] == []

    # Invalid base64 & frame_size_limit & buffer_size_limit
    h_lim = VisualHistory(max_bytes=10_000, max_frame_bytes=32)
    h_lim.append(_frame(1, base64.b64encode(b"x" * 64).decode("ascii")))
    assert h_lim._frames[-1][0]["image_unavailable"] == "frame_size_limit"
    for n in range(2, 400):
        h_lim.append(_frame(n, "not-base64!"))
    assert 0 < h_lim._bytes <= 10_000 and len(h_lim._frames) < 399
    assert h_lim.snapshot()["gap"]["reason"] == "retention"

    # Operator sampling [1, 6, 11] & >128 delivered frames behind held frame
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", "3")
        h_samp = VisualHistory()
        for n in range(1, 12):
            h_samp.append(_frame(n))
        assert [f["seq"] for f in h_samp.snapshot(automatic=True)["visual_frames"]] == [1, 6, 11]

    h_held = VisualHistory()
    h_held.append(_frame(1, after_story_id="unread-anchor"))
    for n in range(2, 202):
        h_held.append(_frame(n))
    p_first = h_held.snapshot(automatic=True, eligibility={"anchors": [], "consumed": []})
    assert len(p_first["visual_frames"]) == 200
    p_second = h_held.snapshot(
        after=p_first["next_cursor"],
        automatic=True,
        eligibility={"anchors": ["unread-anchor"], "consumed": p_first["consumed_sequences"]},
    )
    assert [f["seq"] for f in p_second["visual_frames"]] == [1]

    # acknowledge, discard_through, keep_reply_tail, configure idempotence, note_visuals_enabled & source/missing gaps
    h_cfg = VisualHistory()
    assert "enabled_cursor" not in h_cfg.snapshot(status_only=True)
    h_cfg.note_visuals_enabled()
    assert h_cfg.snapshot(status_only=True)["enabled_cursor"] == f"{h_cfg.epoch}:0"
    h_cfg.configure()
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_VISUAL_BUFFER_BYTES", "invalid-after-configured")
        h_cfg.configure()  # idempotent once configured!


def test_vh2_vh3_capture_source_changed_captures_missing_seq():
    # Capture source changed & captures_missing exact seq == _source_seq + 1 vs + 2 vs duplicate <= _source_seq
    h_gap = VisualHistory(max_frames=3)
    h_gap.append({"type": "screenshot", "visual": "not-dict"})
    h_gap.append({"type": "screenshot", "_source_id": 123, "visual": {"sequence": 1}})
    h_gap.append(_frame(1, source="s1", timeline_serial=0, say_serial=0, captured_at=0.0))
    assert 'gap_before' not in h_gap._frames[-1][0]
    assert h_gap._frames[-1][0]['timeline_serial'] == 0
    assert h_gap._frames[-1][0]['captured_at'] == 0.0
    h_gap.append(_frame(1, source="s1"))  # duplicate seq <= _source_seq ignored!
    assert len(h_gap._frames) == 1
    h_gap.append(_frame(2, source="s1", timeline_serial=-1, captured_at=-1.0, triggers=["manual", "unknown_trig"], view_kind="map", view_closing=True))
    assert 'gap_before' not in h_gap._frames[-1][0]
    assert 'timeline_serial' not in h_gap._frames[-1][0]
    assert 'captured_at' not in h_gap._frames[-1][0]
    assert h_gap._frames[-1][0]["triggers"] == ["manual"] and "view_closing" not in h_gap._frames[-1][0]
    h_gap.append(_frame(5, source="s1"))  # missing 3 and 4 -> count == 2!
    assert h_gap._frames[-1][0]["gap_before"] == {"reason": "captures_missing", "count": 2}
    h_gap.append(_frame(1, source="s2"))  # new source -> capture_source_changed + max_frames=3 evicts seq 1!
    assert len(h_gap._frames) == 3 and h_gap._frames[-1][0]["gap_before"] == {"reason": "capture_source_changed"}
    p_gaps = h_gap.snapshot(automatic=True)
    assert len(p_gaps["capture_gaps"]) == 2

    # Exact frame_size_limit base64 & raw length boundaries, buffer_size_limit, acknowledge/discard_through/keep_reply_tail
    h_fb = VisualHistory(max_frame_bytes=4096, max_bytes=5000)
    h_fb.append(_frame(1, base64.b64encode(b"x" * 3500).decode("ascii")))  # 3500 bytes + metadata > max_bytes=5000 -> buffer_size_limit!
    assert h_fb._frames[-1][0]["image_unavailable"] == "buffer_size_limit"
    h_fb2 = VisualHistory(max_frame_bytes=6)
    h_fb2.append(_frame(1, base64.b64encode(b"123456").decode("ascii")))  # exact 6 bytes (len b64 == 8 == (6+2)//3*4) -> accepted!
    assert isinstance(h_fb2._frames[-1][0].get("image"), bytes)
    h_fb2.append(_frame(2, base64.b64encode(b"1234567").decode("ascii")))  # 7 bytes -> frame_size_limit!
    assert h_fb2._frames[-1][0]["image_unavailable"] == "frame_size_limit"
    h_fb2.append(_frame(3, "abcd$efg"))  # invalid base64 within length limit -> invalid_image!
    assert h_fb2._frames[-1][0]["image_unavailable"] == "invalid_image"

    w1 = vh._wire_size({"seq": 1, "source": "capture-source", "capture_sequence": 1, "before_story": True, "timeline_serial": 1, "say_serial": 2, "captured_at": 1.0, "triggers": ["scene_change"], "image": base64.b64decode(PNG_1X1)}, True)
    assert w1 > vh._wire_size({"seq": 1}, False)


def test_vh2_vh3_invalid_cursors_ignored_and_screen_observation_bounds():
    h_tail = VisualHistory(max_response_bytes=4500)
    big_b64 = base64.b64encode(b"y" * 2400).decode("ascii")
    for n in range(1, 5):
        h_tail.append(_frame(n, big_b64))
    # Invalid acknowledge / discard_through cursors are ignored
    h_tail.acknowledge("wrong:2", release=True)
    h_tail.acknowledge(f"{h_tail.epoch}:bad", release=True)
    h_tail.acknowledge(f"{h_tail.epoch}:5", release=True)  # > _serial ignored!
    assert len(h_tail._frames) == 4
    h_tail.discard_through("wrong:2")
    h_tail.discard_through(f"{h_tail.epoch}:bad")
    assert len(h_tail._frames) == 4
    h_tail.acknowledge(f"{h_tail.epoch}:1", release=True)
    assert [f["seq"] for f, _ in h_tail._frames] == [2, 3, 4]
    h_tail.keep_reply_tail()
    assert [f["seq"] for f, _ in h_tail._frames] == [4]
    h_tail.acknowledge(f"{h_tail.epoch}:4", release=True)
    assert len(h_tail._frames) == 0

    # observe_screen invalid inputs & > 128 _content_views LRU bound + current_timeline motion filtering + panel+say + held_motion + expired
    h_obs = VisualHistory()
    for bad_ev in (
        {"passive_overlay_row_seqs": "bad"},
        {"overlay_screens": ["a", "a"], "overlay_texts_by_screen": {"a": ["x"]}, "passive_overlay_row_seqs": [1]},
        {"overlay_screens": ["a"], "overlay_texts_by_screen": {"a": []}, "passive_overlay_row_seqs": []},
        {"overlay_screens": ["a"], "overlay_texts_by_screen": {"a": ["x"]}, "passive_overlay_row_seqs": [1], "visual_view": {"kind": "map"}},
        {"overlay_screens": ["a"], "overlay_texts_by_screen": {"a": ["x"]}, "passive_overlay_row_seqs": [1], "texts": ["not-in-rows"], "visual_view": {"kind": "terminal", "content_only": True, "anchor": "a" * 32}},
    ):
        h_obs.observe_screen(bad_ev)
    assert len(h_obs._content_views) == 0
    for idx_v in range(130):
        h_obs.observe_screen({
            "overlay_screens": ["term"],
            "overlay_texts_by_screen": {"term": ["Row"]},
            "passive_overlay_row_seqs": [idx_v],
            "visual_view": {"kind": "terminal", "content_only": True, "anchor": f"{idx_v:032x}"},
        })
    assert len(h_obs._content_views) == 128 and f"{0:032x}" not in h_obs._content_views


def test_vh2_vh3_snapshot_obsolete_motion_filtering_panel():
    # Snapshot obsolete motion filtering, panel+dialogue dual anchor, held_motion segment barrier & 8192 expiry
    seg_a, seg_b = "a" * 32, "b" * 32
    m_open_a = {"version": 2, "segment": seg_a, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    m_open_b = {"version": 2, "segment": seg_b, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    h_adv = VisualHistory()
    h_adv.append(dict(_frame(1, after_story_id="hold-a", motion=m_open_a, timeline_serial=1), _shim_instance="sh1"))
    h_adv.append(dict(_frame(2, before_story=True, motion=m_open_a, timeline_serial=2), _shim_instance="sh1"))  # blocked behind seq 1 of seg_a!
    h_adv.append(dict(_frame(3, before_story=True, motion=m_open_b, timeline_serial=2), _shim_instance="sh1"))  # seg_b is NOT blocked!
    h_adv.append(_frame(4, view_anchor="c" * 32, after_story_id="panel-say"))  # requires BOTH view:c*32 AND panel-say!
    pg_adv = h_adv.snapshot(
        automatic=True,
        eligibility={"anchors": ["view:" + "c" * 32], "consumed": []},
        current_timeline={"shim_instance": "sh1", "timeline_serial": 2},  # seq 1 is obsolete (timeline 1 < 2), so seq 2 IS unblocked!
    )
    assert [f["seq"] for f in pg_adv["visual_frames"]] == [2, 3]
    # When current_timeline is timeline 1, seq 1 is NOT obsolete and holds seq 2 of seg_a while allowing seq 3 of seg_b!
    pg_blk = h_adv.snapshot(
        automatic=True,
        eligibility={"anchors": ["view:" + "c" * 32], "consumed": [3]},
        current_timeline={"shim_instance": "sh1", "timeline_serial": 1},
    )
    assert pg_blk["visual_frames"] == []
    # Dual anchor satisfied delivers seq 4; wrong epoch after triggers history_reset gap; images=False omits image bytes
    pg_dual = h_adv.snapshot(
        after="0" * 32 + ":2",
        automatic=True,
        images=False,
        eligibility={"anchors": ["view:" + "c" * 32, "panel-say"], "consumed": [2, 3]},
        current_timeline={"shim_instance": "sh2", "timeline_serial": 1},
    )
    assert pg_dual["gap"]["reason"] == "history_reset" and 4 in [f["seq"] for f in pg_dual["visual_frames"]]
    assert all("image" not in f for f in pg_dual["visual_frames"])
    # 8192 unmatched anchor expiry
    h_exp = VisualHistory()
    h_exp.append(_frame(1, after_story_id="never"))
    h_exp._serial = 8193
    pg_exp = h_exp.snapshot(automatic=True, eligibility={"anchors": [], "consumed": []})
    assert pg_exp["expired_unmatched_frames"] == 1


def test_vh2_vh3_observe_screen_passive_content_terminal_view():
    # observe_screen passive content-only terminal view requirements
    h_obs = VisualHistory()
    v_anc = "f" * 32
    scr_ev = {
        "overlay_screens": ["term"],
        "overlay_texts_by_screen": {"term": ["Line A", "Line B"]},
        "passive_overlay_row_seqs": [10, 11],
        "texts": ["Line A"],
        "visual_view": {"kind": "terminal", "content_only": True, "anchor": v_anc},
    }
    h_obs.observe_screen(scr_ev)
    assert scr_ev["_visual_content_epoch"] == h_obs.epoch
    h_obs.append(_frame(1, view_anchor=v_anc, view_kind="terminal", view_closing=True))
    tok_a = visual_content_token(h_obs.epoch, 10, "Line A")
    tok_b = visual_content_token(h_obs.epoch, 11, "Line B")
    # view_closing requires content tokens, not merely view:anchor!
    assert h_obs.snapshot(automatic=True, eligibility={"anchors": ["view:" + v_anc], "consumed": []})["visual_frames"] == []
    assert len(h_obs.snapshot(automatic=True, eligibility={"anchors": [tok_a, tok_b], "consumed": []})["visual_frames"]) == 1

    # 2. Sampled stills wait for next reply instead of being skipped or displaced by later arrivals (from test_visual_sample_budget.py)
    def map_b64(seed_n: int) -> str:
        return base64.b64encode(_synthetic_png_bytes(64, 64, level=6, seed=seed_n)).decode("ascii")

    for arrivals, expected_pages in ((0, [[1], [2], []]), (1, [[1], [2], [3], []]), (2, [[1], [2], [4], []])):
        with patch.dict(os.environ, {
            "VNFLIGHT_VISUAL_REPLY_IMAGES": "2",
            "VNFLIGHT_VISUAL_REPLY_BYTES": "16 KiB",
            "VNFLIGHT_VISUAL_BUFFER_BYTES": "16 MiB",
        }):
            slot = GameState()
            slot.push_event({"type": "game_state", "interactions": [], "see_visuals": True})
            cnt = 0
            for _ in range(2):
                cnt += 1
                slot.push_event({
                    "type": "screenshot",
                    "image": map_b64(100 + cnt),
                    "_source_id": "owned-fixture",
                    "visual": {"sequence": cnt, "before_story": True, "view_anchor": f"{cnt:032x}", "view_kind": "map", "view_stage": "settled", "triggers": ["selected_view"]},
                })
            cur, cons, defd, got = None, [], [], []
            for idx in range(len(expected_pages)):
                if idx == 1:
                    for _ in range(arrivals):
                        cnt += 1
                        slot.push_event({
                            "type": "screenshot",
                            "image": map_b64(100 + cnt),
                            "_source_id": "owned-fixture",
                            "visual": {"sequence": cnt, "before_story": True, "view_anchor": f"{cnt:032x}", "view_kind": "map", "view_stage": "settled", "triggers": ["selected_view"]},
                        })
                ancs = [f"view:{n:032x}" for n in range(1, cnt + 1)]
                pg = slot.get_visual_history(after=cur, automatic=True, eligibility={"anchors": ancs, "current_view": f"{cnt:032x}", "consumed": cons, "deferred": defd})
                cur, cons, defd = pg["next_cursor"], pg["consumed_sequences"], pg.get("deferred_sequences", [])
                got.append([f["seq"] for f in pg["visual_frames"] if f.get("image")])
            assert got == expected_pages


def test_vh2_vh3_memory_visual_history_body_validation():
    # 3. In-memory visual-history body validation, 512-anchor ledger & status_only probe (replaces HTTP test_visual_history_transport.py!)
    gs_tr = GameState()
    anchors_512 = [f"{n:0159d}x" for n in range(512)]
    anchors_512[-1] = "f" * 32
    gs_tr.push_event(_frame(1, after_story_id=anchors_512[-1]))
    gs_tr.push_event({"type": "narration", "text": "Unread story."})
    before_tr = gs_tr.get_state()["transcript"]
    res_512 = gs_tr.get_visual_history(automatic=True, eligibility={"anchors": anchors_512, "consumed": [], "current_view": ""})
    assert [f["image"] for f in res_512["visual_frames"]] == [PNG_1X1]
    assert gs_tr.get_state()["transcript"] == before_tr

    # status_only probe reports view_ready without consuming images
    v_probe = "a" * 32
    b_cur = gs_tr.get_visual_history(status_only=True, images=False)["latest_cursor"]
    gs_tr.push_event(_frame(2, view_anchor=v_probe))
    st_probe = gs_tr.get_visual_history(after=b_cur, status_only=True, images=False, view=v_probe)
    assert st_probe["visual_frames"] == [] and st_probe["view_ready"] is True and st_probe["latest_cursor"] != b_cur
    assert gs_tr.get_visual_history(after=b_cur)["visual_frames"][-1]["image"] == PNG_1X1

    # Snapshot parameter validations (mirrors /visual-history 400 invalid_payload bounds)
    for bad_kw in (
        {"status_only": "yes"},
        {"view": "x" * 129},
        {"limit": 0},
        {"limit": 9},
        {"limit": True},
        {"images": "yes"},
        {"after": "not-a-cursor"},
        {"after": f"{gs_tr._visual_history.epoch}:999"},
        {"eligibility": {"anchors": ["x"] * 8193, "consumed": []}},
        {"eligibility": {"anchors": ["x" * 161], "consumed": []}},
        {"eligibility": {"anchors": [], "consumed": [-1]}},
        {"eligibility": {"anchors": [], "consumed": [], "extra": 1}},
    ):
        with pytest.raises(ValueError):
            gs_tr.get_visual_history(**bad_kw)


def test_vh4_vh5_clock_injected_visual_delivery_map_and_panel_view_grace(tmp_path: Path):
    # 1. Clock-injected VisualDelivery.begin & attach map/panel view-grace polling (0ms real sleep!)
    v_now = [100.0]
    v_sleeps: list[float] = []
    history = VisualHistory()
    feed, ctx = _make_visual_reader(
        tmp_path,
        history,
        clock=lambda: v_now[0],
        sleep=lambda dt: (v_sleeps.append(round(dt, 3)), v_now.__setitem__(0, v_now[0] + dt)),
    )
    feed.start_new(ctx.client)
    map_anchor = "b" * 32

    # Map frame arrives at t=100.10 (after 2 polls of 0.05s inside the 2.25s map grace!)
    orig_vh = ctx.client.visual_history
    poll_count = [0]

    def delayed_map_vh(**kw: Any) -> dict[str, Any]:
        if kw.get("status_only") and kw.get("view") == map_anchor:
            poll_count[0] += 1
            if v_now[0] >= 100.1:
                history.append(_frame(1, view_anchor=map_anchor, view_kind="map", view_stage="settled"))
        return orig_vh(**kw)

    ctx.client.visual_history = delayed_map_vh
    boundary = feed.begin(ctx.client, {"_response_deadline": 105.0})
    map_res = {"text": "Station map.", "_visual_view": {"anchor": map_anchor, "kind": "map"}}
    out_map = feed.attach(ctx, map_res, feed.scope(ctx.client), {"_response_deadline": 105.0}, boundary=boundary)
    assert [f["seq"] for f in out_map["_visual_observations"]["visual_frames"]] == [1]
    assert v_sleeps == [0.05, 0.05] and poll_count[0] == 3
    ctx.client.visual_history = orig_vh

    # 2. Hidden late story does not publish its image as current, and reader restart preserves cursor
    h_late = VisualHistory()
    f_late, ctx_late = _make_visual_reader(tmp_path / "late", h_late)
    (tmp_path / "late").mkdir(mode=0o700)
    os.chmod(tmp_path / "late", 0o700)
    f_late.start_new(ctx_late.client)
    h_late.append(_frame(1, after_story_id="old-line"))
    b_late = f_late.begin(ctx_late.client, {})
    h_late.append(_frame(2, after_story_id="current-line"))
    data_late = build_wait_data([
        {"type": "narration", "text": "Earlier observation.", "story_id": "old-line", "_source_id": "old-shim", "_source_seq": 1, "_seq": 2, "late_delivery": "connection"},
        {"type": "narration", "text": "Current observation.", "story_id": "current-line", "_source_id": "cur-shim", "_source_seq": 2, "_seq": 3},
    ])
    txt_late = "Selected.\n" + format_wait_text(data_late)["delivery_note"] + "\nCurrent observation."
    res_late = {"text": txt_late, "_story_render_sections": [story_section(r) for r in data_late["story"]]}
    out_late = f_late.attach(ctx_late, res_late, f_late.scope(ctx_late.client), {}, boundary=b_late)
    pg_late = out_late["_visual_observations"]
    assert [f["seq"] for f in pg_late["visual_frames"]] == [2]
    assert interleaved_visual_items(txt_late, out_late, pg_late) == [("text", txt_late), ("image", PNG_1X1)]
    assert "old-line" not in f_late.story_ids

    restarted_f, restarted_ctx = _make_visual_reader(tmp_path / "late", h_late)
    again_out = restarted_f.attach(restarted_ctx, {"text": "Current controls."}, restarted_f.scope(restarted_ctx.client), {})
    assert not again_out.get("_visual_observations", {}).get("visual_frames")


def test_vh4_vh5_drop_unpreparable_frames_image():
    def picky_prepare(_tool: Any, _args: Any, _res: Any, trial: dict[str, Any]) -> str:
        for fr in trial["visual_frames"]:
            if fr.get("seq") == 1 and fr.get("image"):
                raise RuntimeError("bad single frame")
        return "prepared-ok"

    trial_page = {"visual_frames": [{"seq": 1, "image": PNG_1X1}, {"seq": 2, "image": PNG_1X1}]}
    assert _drop_unpreparable_frames(picky_prepare, "wait", {}, {}, trial_page) is True
    assert trial_page["visual_frames"][0]["image_unavailable"] == "reply_error"
    assert "image" not in trial_page["visual_frames"][0] and trial_page["visual_frames"][1]["image"] == PNG_1X1
    assert _drop_unpreparable_frames(lambda *_: (_ for _ in ()).throw(RuntimeError("global")), "wait", {}, {}, trial_page) is False

    # 4. interleaved_visual_items: substring skip, pre-call capture at 0, earlier timeline FrameCaption, timeline boundaries
    sec1 = {"channel": "text", "text": "Wait.", "_story_parts": [{"_story_id": "s1"}]}
    sec_b = {"channel": "text", "text": "[vnflight: Game rolled back]", "_timeline_boundary_serial": 2}
    sec2 = {"channel": "text", "text": "Landed.", "_story_parts": [{"_story_id": "s2"}]}
    body_txt = "Selected 1: Wait.\nWait.\n[vnflight: Game rolled back]\nLanded."
    ep = "e" * 32
    page_il = {
        "latest_cursor": f"{ep}:5",
        "_capture_boundary": f"{ep}:1",
        "_previous_story_ids": [],
        "current_timeline": {"shim_instance": "sh1", "timeline_serial": 3},
        "visual_frames": [
            {"seq": 1, "image": "IMG_PRE", "before_story": True},
            {"seq": 2, "image": "IMG_S1", "after_story_id": "s1"},
            {"seq": 3, "image": "IMG_LAND", "after_story_id": "old", "timeline_serial": 2, "shim_instance": "sh1"},
            {"seq": 4, "image": "IMG_OLD_TL", "after_story_id": "unseen", "timeline_serial": 1, "shim_instance": "sh1"},
        ],
    }
    items = interleaved_visual_items(body_txt, {"_story_render_sections": [sec1, sec_b, sec2]}, page_il)
    assert items[0] == ("image", "IMG_PRE")
    # IMG_S1 placed after standalone line "Wait.", NOT inside "Selected 1: Wait."!
    assert ("text", "Selected 1: Wait.\nWait.") in items
    assert any(isinstance(v, FrameCaption) and "earlier game timeline" in v for k, v in items if k == "text")


def test_vh4_vh5_reader_continuation_envelope_attach_visualdelive(tmp_path: Path):
    # 5. Reader continuation envelope attach + VisualDelivery checkpoint/restore/origin/reset/preflight/error paths
    st_doc = {"status": "running", "instance_id": "inst-1", "reset_generation": 0, "see_visuals": False, "event_counter": 1, "transcript": [{"type": "narration", "text": "Opening narration.", "_seq": 1}]}
    c_env = BridgeClient("http://127.0.0.1:8385")
    c_env.credential = Credential(CredentialRole.SLOT, CredentialBinding("http://127.0.0.1:8385", "br-e", "gl-e", 1), "tok-e")
    c_env.session_runtime = NS(path=tmp_path / "env_agent.json")
    c_env._get = lambda p, **k: (200, st_doc)
    ctx_env = handlers.HandlerContext(c_env)
    assert attach_reader(ctx_env, mark_new=False) is True
    assert ctx_env.reader_continuation is None and not (tmp_path / "env_agent.reader.json").exists()
    st_doc["see_visuals"] = None
    ctx_env2 = handlers.HandlerContext(c_env)
    assert attach_reader(ctx_env2, mark_new=False) is True

    # VisualDelivery._checkpoint non-slot / missing runtime, _restore corrupt/oversize/version/binding/previous rollback, _save & save_pending
    vd_chk = VisualDelivery()
    assert vd_chk._checkpoint(NS(credential=None, session_runtime=None)) is None
    assert vd_chk._checkpoint(NS(credential=c_env.credential, session_runtime=NS(path=None))) is None
    op_cred = Credential(CredentialRole.ADMIN, CredentialBinding("http://127.0.0.1:8385", "br-e"), "op-tok")
    assert vd_chk._checkpoint(NS(credential=op_cred, session_runtime=NS(path=tmp_path / "op.json"))) is None
    vd_chk._save(NS(credential=None, session_runtime=None))  # no-op when checkpoint is None


def test_vh4_vh5_visualhistory_note_visuals_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ep = "e" * 32

    h_ck = VisualHistory()
    h_ck.note_visuals_enabled()
    h_ck.append(_frame(1, after_story_id="s-1"))
    f_ck, ctx_ck = _make_visual_reader(tmp_path / "ck", h_ck)
    (tmp_path / "ck").mkdir(mode=0o700)
    f_ck._baseline_since_enabled = True
    f_ck.start_new(ctx_ck.client)
    assert f_ck.cursor == f"{h_ck.epoch}:0"  # started at enabled_cursor rather than latest_cursor (1)!
    # Attach with save=False marks _unsaved=True without writing file yet; save_pending writes it!
    res_ck = {"text": "Line 1.", "_story_render_sections": [{"channel": "text", "text": "Line 1.", "_story_parts": [{"_story_id": "s-1"}]}]}
    out_ck = f_ck.attach(ctx_ck, res_ck, f_ck.scope(ctx_ck.client), {}, save=False)
    ck_file = (tmp_path / "ck" / "agent_session.visual.json")
    assert f_ck._unsaved is True and not ck_file.exists() and len(out_ck["_visual_observations"]["visual_frames"]) == 1
    f_ck.save_pending(ctx_ck.client)
    assert f_ck._unsaved is False and ck_file.is_file()
    saved_doc = json.loads(ck_file.read_text(encoding="utf-8"))
    assert saved_doc["previous"]["mark"] is None  # _origin was recorded as previous!

    # Rollback to previous mark (reader_mark=None -> origin=True!) and second save + rollback to mark1 (origin=False!)
    f_rb1, ctx_rb1 = _make_visual_reader(tmp_path / "ck", h_ck)
    assert f_rb1._restore(ctx_rb1.client, reader_mark=None) is True
    assert f_rb1.cursor == f"{h_ck.epoch}:0"
    # Write a second checkpoint so previous has mark1
    mark1 = saved_doc["mark"]
    f_ck.story_ids.append("s-2")
    f_ck.reset_story_ids.append("s-2")
    f_ck._save(ctx_ck.client)
    f_rb2, ctx_rb2 = _make_visual_reader(tmp_path / "ck", h_ck)
    assert f_rb2._restore(ctx_rb2.client, reader_mark=mark1) is False
    assert f_rb2.mark == mark1 and "s-1" in f_rb2.story_ids

    # Corrupt, oversize, wrong version, wrong binding, bad cursor in _restore + resume fallback
    for bad_payload in (
        b"{corrupt",
        b" " * (VisualDelivery._CHECKPOINT_LIMIT + 2),
        b"[]",
        json.dumps({"version": 2, "binding": saved_doc["binding"], "cursor": saved_doc["cursor"]}).encode(),
        json.dumps({"version": 1, "binding": ["other"], "cursor": saved_doc["cursor"]}).encode(),
        json.dumps({"version": 1, "binding": saved_doc["binding"], "cursor": "bad-cursor"}).encode(),
    ):
        ck_file.write_bytes(bad_payload)
        f_bad, ctx_bad = _make_visual_reader(tmp_path / "ck", h_ck)
        assert f_bad._restore(ctx_bad.client) is False
    f_res, ctx_res = _make_visual_reader(tmp_path / "ck", h_ck)
    f_res.resume(ctx_res.client, reader_mark="missing")
    assert f_res.cursor == f"{h_ck.epoch}:1"

    # Preflight env skip, baseline retry + configuration_error, see_visuals switched off disable_reader, prepare success/fail & _capture_precedes_call guards
    assert _capture_precedes_call({"seq": 1}, {"_capture_boundary": None, "latest_cursor": f"{ep}:1"}) is False
    assert _capture_precedes_call({"seq": "bad"}, {"_capture_boundary": f"{ep}:1", "latest_cursor": f"{ep}:1"}) is False
    assert _capture_precedes_call({"seq": 1}, {"_capture_boundary": "malformed", "latest_cursor": f"{ep}:1"}) is False
    assert _earlier_visual_timeline({"shim_instance": "sh1", "timeline_serial": 2}, {"current_timeline": {"shim_instance": "sh1", "timeline_serial": 2}}) is False

    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_MCP_PRIVATE_PREFLIGHT", "1")
        assert f_res.begin(ctx_res.client, {}) is None
        assert f_res.attach(ctx_res, {"text": "x"}, f_res.scope(ctx_res.client), {}) == {"text": "x"}

    # Failed start_new sets _needs_baseline -> attach retries and surfaces configuration_error or recovers
    f_nb, ctx_nb = _make_visual_reader(tmp_path / "nb", h_ck)
    (tmp_path / "nb").mkdir(mode=0o700)
    os.chmod(tmp_path / "nb", 0o700)
    ctx_nb.client.visual_history = lambda **_k: (_ for _ in ()).throw(RuntimeError("down"))
    f_nb.start_new(ctx_nb.client)
    assert f_nb._needs_baseline is True
    ctx_nb.client.visual_history = lambda **_k: {"configuration_error": "bad env"}
    f_nb._needs_baseline = True
    f_nb._baseline_configuration_error = "bad env"
    # When visual_history still fails during attach's start_new retry, configuration_error is reported
    def fail_with_cfg(**_k: Any) -> dict[str, Any]:
        f_nb._baseline_configuration_error = "bad env"
        raise RuntimeError("still down")
    ctx_nb.client.visual_history = fail_with_cfg
    out_cfg = f_nb.attach(ctx_nb, {"text": "hi"}, f_nb.scope(ctx_nb.client), {})
    assert out_cfg["_visual_observations"] == {"configuration_error": "bad env"}
    assert interleaved_visual_items("hi", out_cfg, out_cfg["_visual_observations"])[1][1].startswith("Automatic images unavailable:")

    # Mid-call reset (scope generation incremented) & see_visuals=False disable_reader & visual_reply_prepare stripping image bytes
    f_mr, ctx_mr = _make_visual_reader(tmp_path / "mr", h_ck)
    (tmp_path / "mr").mkdir(mode=0o700)
    os.chmod(tmp_path / "mr", 0o700)
    f_mr.start_new(ctx_mr.client)
    old_scope = f_mr.scope(ctx_mr.client)
    f_mr.reset()  # increments generation while binding stays identical!
    ctx_mr.client.see_visuals = False
    ctx_mr.client._see_visuals_observed = False
    f_mr._call_visuals = True
    f_mr.attach(ctx_mr, res_ck, old_scope, {})
    assert "s-1" in f_mr.story_ids
    ctx_mr.client._see_visuals_observed = True
    ctx_mr.reader_continuation = NS()
    f_mr.attach(ctx_mr, {"text": "off"}, f_mr.scope(ctx_mr.client), {})
    assert ctx_mr.reader_continuation is None


def test_vh4_vh5_visualhistory_frame_make_visual(tmp_path: Path):
    h_pr = VisualHistory()
    h_pr.append(_frame(1))
    f_pr, ctx_pr = _make_visual_reader(tmp_path / "pr", h_pr)
    (tmp_path / "pr").mkdir(mode=0o700)
    os.chmod(tmp_path / "pr", 0o700)
    ctx_pr.visual_reply_prepare = lambda *_a: ["prepared_content"]
    out_pr = f_pr.attach(ctx_pr, {"text": "ok"}, f_pr.scope(ctx_pr.client), {})
    assert out_pr["_visual_observations"]["_prepared_reply"] == ["prepared_content"]
    assert "image" not in out_pr["_visual_observations"]["visual_frames"][0]


def test_vh6_visual_history_wire_size_reply_tail_and_snapshot_bounds():
    # 1. VisualHistory defaults, exact wire_size, exact keep_reply_tail boundary & snapshot parameter boundaries
    h_def = VisualHistory(read_settings=False)
    assert h_def.max_bytes == 1536 * 1024**2 and h_def.max_response_bytes == 16 * 1024**2
    raw_3 = b"abc"
    meta_f = {"seq": 1, "image": raw_3}
    assert vh._wire_size(meta_f, True) == len(json.dumps({"seq": 1}).encode("utf-8")) + 4 + 64
    assert vh._wire_size(meta_f, False) == len(json.dumps({"seq": 1}).encode("utf-8")) + 0 + 64

    h_kt = VisualHistory(read_settings=False)
    h_kt.append(_frame(1))
    h_kt.append(_frame(2))
    w_one = vh._wire_size(h_kt._frames[0][0], True)
    w_two = vh._wire_size(h_kt._frames[1][0], True)
    # Single huge frame still kept when max_response_bytes == 1 (if kept and ...)
    h_kt.max_response_bytes = 1
    h_kt.keep_reply_tail()
    assert [f["seq"] for f, _ in h_kt._frames] == [2]
    # Exact 2-frame boundary: w_two + w_three == max_response_bytes keeps both; - 1 keeps only newest!
    h_kt.append(_frame(3))
    w_three = vh._wire_size(h_kt._frames[1][0], True)
    h_kt.max_response_bytes = w_two + w_three
    h_kt.keep_reply_tail()
    assert [f["seq"] for f, _ in h_kt._frames] == [2, 3]
    h_kt.max_response_bytes = w_two + w_three - 1
    h_kt.keep_reply_tail()
    assert [f["seq"] for f, _ in h_kt._frames] == [3]

    # Exact snapshot validation boundaries (128, 8192, 0, 80) + previously_consumed continue -> break regression check
    h_sn = VisualHistory(read_settings=False)
    h_sn.append(_frame(1))
    h_sn.append(_frame(2, view_anchor="a" * 32))
    assert [f["seq"] for f in h_sn.snapshot(automatic=True, eligibility={"anchors": ["view:" + "a" * 32], "consumed": [1]})["visual_frames"]] == [2]
    assert h_sn.snapshot(status_only=True, view="x" * 128)["view_ready"] is False
    assert h_sn.snapshot(after=f"{h_sn.epoch}:2", status_only=True, view="a" * 32)["view_ready"] is False
    assert h_sn.snapshot(after=f"{h_sn.epoch}:1", status_only=True, view="a" * 32)["view_ready"] is True
    assert h_sn.snapshot(automatic=True, eligibility={"anchors": ["a"] * 8192, "consumed": [0] * 8192, "deferred": [0] * 8192, "current_view": "v" * 128})
    for bad_s in (
        {"eligibility": {"anchors": [], "consumed": [], "deferred": ["x"]}},
        {"eligibility": {"anchors": [], "consumed": [], "deferred": [-1]}},
        {"eligibility": {"anchors": [], "consumed": [], "deferred": [0] * 8193}},
        {"eligibility": {"anchors": [], "consumed": [0] * 8193}},
        {"eligibility": {"anchors": [], "consumed": [], "current_view": "v" * 129}},
        {"after": 123},
        {"after": "a" * 81},
    ):
        with pytest.raises(ValueError):
            h_sn.snapshot(**bad_s)

    # Empty buffer retention floor gap
    h_emp = VisualHistory(read_settings=False)
    h_emp._serial = 3
    g_emp = h_emp.snapshot(after=f"{h_emp.epoch}:1")
    assert g_emp["gap"] == {"reason": "retention", "unavailable_through": 3}


def test_vh6_snapshot_order_ledger_capacity_carried_limit():
    # Out-of-order 8192 ledger capacity, carried > limit carry_over, selected view ranking & slots boundaries
    h_cap = VisualHistory(read_settings=False)
    for n in range(1, 5):
        h_cap.append(_frame(n))
    h_cap.reply_images = 1
    # Consumed has 8191 items > offset=0 -> capacity == 1! Carried item seq=2 fills room=0, holding seq 1, 3, 4!
    pg_cap = h_cap.snapshot(
        automatic=True,
        eligibility={"anchors": [], "consumed": list(range(10, 8201)), "deferred": [2]},
    )
    assert [f["seq"] for f in pg_cap["visual_frames"]] == [2] and pg_cap["held_frames"] >= 3
    # carried > limit (deferred=[1, 2], limit=1) -> delivers [1], carries over [2] into deferred_sequences!
    pg_co = h_cap.snapshot(automatic=True, eligibility={"anchors": [], "consumed": [], "deferred": [1, 2]})
    assert [f["seq"] for f in pg_co["visual_frames"]] == [1] and pg_co["deferred_sequences"] == [2]
    # limit=2 with carried=[1] -> slots == 1 picks last of others ([4]), skipping [2, 3]!
    h_cap.reply_images = 2
    pg_s1 = h_cap.snapshot(automatic=True, eligibility={"anchors": [], "consumed": [], "deferred": [1]})
    assert [f["seq"] for f in pg_s1["visual_frames"]] == [1, 4] and pg_s1["skipped_sequences"] == [2, 3]
    # limit=3 with carried=[1] and 2 others ([2, 3]) -> len(others) <= slots takes all!
    h_cap3 = VisualHistory(read_settings=False)
    for n in range(1, 4):
        h_cap3.append(_frame(n))
    h_cap3.reply_images = 3
    pg_le = h_cap3.snapshot(automatic=True, eligibility={"anchors": [], "consumed": [], "deferred": [1]})
    assert [f["seq"] for f in pg_le["visual_frames"]] == [1, 2, 3]


def test_vh6_selected_view_representative_priority_ranking_and_limits():
    # Selected view representative & priority ranking (current_view > map/terminal > panel > non-view newest; closing > settled > sample)
    h_sel = VisualHistory(read_settings=False)
    va_occ, vb_pan, vc_map, vd_cur = "1" * 32, "2" * 32, "3" * 32, "4" * 32
    h_sel.append(_frame(1, view_anchor=va_occ, view_occurrence=va_occ, view_kind="terminal", view_stage="sample"))
    h_sel.append(_frame(2, view_anchor=va_occ, view_occurrence=va_occ, view_kind="terminal", view_stage="settled"))
    h_sel.append(_frame(3, view_anchor=va_occ, view_occurrence=va_occ, view_kind="terminal", view_stage="sample", view_closing=True))
    h_sel.append(_frame(4, view_anchor=vb_pan, view_kind="panel", view_stage="settled"))
    h_sel.append(_frame(5, view_anchor=vc_map, view_kind="map", view_stage="settled"))
    h_sel.append(_frame(6, view_anchor=vd_cur, view_kind="panel", view_stage="sample"))
    h_sel.append(_frame(7, before_story=True))
    h_sel.reply_images = 3
    anc_sel = [f"view:{v}" for v in (va_occ, vb_pan, vc_map, vd_cur)]
    pg_sel = h_sel.snapshot(automatic=True, eligibility={"anchors": anc_sel, "consumed": [], "current_view": vd_cur})
    # Top 3: vd_cur (seq 6, current_view=True), vc_map (seq 5, map, newer than seq 3), va_occ closing rep (seq 3, terminal > panel seq 4)!
    assert [f["seq"] for f in pg_sel["visual_frames"]] == [3, 5, 6]
    # Non-automatic snapshot limit & response-bytes boundary
    assert len(h_sel.snapshot(limit=2)["visual_frames"]) == 2 and h_sel.snapshot(limit=2)["has_more"] is True
    h_sel.max_response_bytes = 10
    assert h_sel.snapshot(limit=2)["visual_frames"] == []  # non-automatic respects max_response_bytes even on 1st frame!

    # 2. VisualDelivery._note_origin(None), _save(cursor=None), reset flags, _restore fields, begin/attach deadlines & format_screenshot/prepare errors
    vd = VisualDelivery()
    vd._note_origin(NS(credential=None, session_runtime=None))  # safe no-op when checkpoint is None!
    assert vd._origin is None


def test_vh6_snapshot_visualhistory_frame_make_visual(tmp_path: Path):
    h_vd = VisualHistory(read_settings=False)
    h_vd.append(_frame(1, after_story_id="st-1"))
    f_vd, ctx_vd = _make_visual_reader(tmp_path / "vd", h_vd)
    (tmp_path / "vd").mkdir(mode=0o700)
    ck_vd = tmp_path / "vd" / "agent_session.visual.json"
    f_vd._save(ctx_vd.client)  # cursor is None -> must NOT write file!
    assert not ck_vd.exists()
    f_vd.save_pending(ctx_vd.client)  # _unsaved is False -> no-op!
    assert not ck_vd.exists()
    f_vd._unsaved = True
    f_vd._needs_baseline = True
    f_vd._baseline_since_enabled = True
    f_vd.reset()
    assert not f_vd._unsaved and not f_vd._needs_baseline and not f_vd._baseline_since_enabled

    # _restore second call on same scope returns False without clearing cursor; reply_cursor/consumed/deferred/story_ids validation
    f_vd.start_new(ctx_vd.client)
    f_vd.consumed = [1]
    f_vd.deferred = [2]
    f_vd.story_ids.extend(["st-1", ""])
    f_vd.reset_story_ids.append("st-1")
    f_vd._save(ctx_vd.client)
    assert f_vd._restore(ctx_vd.client) is False and f_vd.cursor == f"{h_vd.epoch}:1"  # same _checkpoint_scope guard!
    f_r2, ctx_r2 = _make_visual_reader(tmp_path / "vd", h_vd)
    f_r2._restore(ctx_r2.client)
    assert f_r2.consumed == [1] and f_r2.deferred == [2] and list(f_r2.story_ids) == ["st-1"] and list(f_r2.reset_story_ids) == ["st-1"]
    assert f_r2.reply_cursor == f"{h_vd.epoch}:1" and "previous" not in f_r2._persisted

    # begin with see_visuals=False/non-bool, expired deadline, positive deadline & mid-call scope change
    ctx_r2.client.see_visuals = 1  # non-bool truthy -> _call_visuals must be False!
    f_b = VisualDelivery(clock=lambda: 50.0)
    ctx_r2.client.see_visuals = False
    assert f_b.begin(ctx_r2.client, {}) is None and f_b._call_visuals is False
    ctx_r2.client.see_visuals = True
    seen_to: list[float] = []
    ctx_r2.client.visual_history = lambda **kw: (seen_to.append(kw.get("timeout", -1)), {"latest_cursor": f"{h_vd.epoch}:1"})[1]
    assert f_b.begin(ctx_r2.client, {"_response_deadline": 49.0}) is None and seen_to == []
    assert f_b.begin(ctx_r2.client, {"_response_deadline": 50.75}) == f"{h_vd.epoch}:1" and seen_to == [0.75]

    # attach with nested wait._visual_view, expired deadline, bad format_screenshot, global prepare failure & JSON _delivered_identities
    assert _delivered_identities({"story": [{}], "_story_rows": [{"_story_parts": [{"_story_id": "js-1"}, {"_story_id": 9}], "_visual_content_tokens": ["tok-j"]}]}) == ["js-1", "tok-j"]


def test_vh6_snapshot_visualhistory_frame_make_visual_c(tmp_path: Path):
    h_at = VisualHistory(read_settings=False)
    h_at.append(_frame(1))
    t_at = [200.0]
    f_at, ctx_at = _make_visual_reader(tmp_path / "at", h_at, clock=lambda: t_at[0], sleep=lambda dt: t_at.__setitem__(0, t_at[0] + dt))
    (tmp_path / "at").mkdir(mode=0o700)
    os.chmod(tmp_path / "at", 0o700)
    # Expired deadline -> unavailable
    out_exp_d = f_at.attach(ctx_at, {"text": "x"}, f_at.scope(ctx_at.client), {"_response_deadline": 199.0})
    assert out_exp_d["_visual_observations"]["unavailable"] is True
    # Bad format_screenshot returning "" -> unavailable
    ctx_at.hooks.format_screenshot = lambda _img: ""
    out_bad_fmt = f_at.attach(ctx_at, {"text": "x"}, f_at.scope(ctx_at.client), {})
    assert out_bad_fmt["_visual_observations"]["unavailable"] is True
    ctx_at.hooks.format_screenshot = lambda img: img
    # Global prepare failure commits delivered story_ids and returns unavailable without advancing cursor
    ctx_at.visual_reply_prepare = lambda *_a: (_ for _ in ()).throw(RuntimeError("boom"))
    res_js = {"text": "x", "story": [{}], "_story_rows": [{"_story_parts": [{"_story_id": "js-1"}]}]}
    out_pfail = f_at.attach(ctx_at, res_js, f_at.scope(ctx_at.client), {})
    assert out_pfail["_visual_observations"] == {"unavailable": True} and "js-1" in f_at.story_ids and f_at.cursor is None
    # Nested wait._visual_view extraction
    ctx_at.visual_reply_prepare = None
    pv_anc = "d" * 32
    h_at.append(_frame(2, view_anchor=pv_anc, view_kind="panel", view_stage="settled"))
    out_wait_v = f_at.attach(ctx_at, {"wait": {"_visual_view": {"anchor": pv_anc, "kind": "panel"}}}, f_at.scope(ctx_at.client), {"_response_deadline": 201.0})
    assert 2 in [f["seq"] for f in out_wait_v["_visual_observations"]["visual_frames"]]


def test_vh6_snapshot_hidden_section_before_visible_section():
    ep = "e" * 32
    m_seg = {"version": 2, "segment": "9" * 32, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    pg_dbg = {"visual_frames": [{"seq": 1, "capture_sequence": 1, "image": "IM1", "motion": m_seg}], "capture_gaps": [{"reason": "captures_missing"}], "omitted_frames": 1, "expired_unmatched_frames": 1}
    il_dis_dbg = interleaved_visual_items("Body", {}, pg_dbg, enabled=False, debug=True)
    assert il_dis_dbg[0] == ("text", "Body") and "Part of the visual history is unavailable." in il_dis_dbg[1][1]
    il_dis_plain = interleaved_visual_items("Body", {}, pg_dbg, enabled=False, debug=False)
    assert il_dis_plain[0] == ("text", "Body") and il_dis_plain[1][0] == "motion" and il_dis_plain[2] == ("image", "IM1")

    # Hidden section before visible section + 2 timeline boundaries (serial 2 -> serial 3) + 2 motion samples on previous anchor
    sec_hid = {"channel": "text", "text": "Hidden echo", "_story_parts": [{"_story_id": "s-hid"}]}
    sec_vis = {"channel": "text", "text": "Shown line", "_story_parts": [{"_story_id": "s-vis"}], "_visual_content_tokens": ["tok-v"]}
    sec_tb2 = {"channel": "text", "text": "[Loaded 2]", "_timeline_boundary_serial": 2}
    sec_tb3 = {"channel": "text", "text": "[Rolled 3]", "_timeline_boundary_serial": 3}
    txt_2tb = "Header\nShown line\n[Loaded 2]\nMid\n[Rolled 3]\nEnd"
    pg_2tb = {
        "latest_cursor": f"{ep}:9",
        "_capture_boundary": f"{ep}:0",
        "_previous_story_ids": ["prev-anc"],
        "current_timeline": {"shim_instance": "sh1", "timeline_serial": 3},
        "visual_frames": [
            {"seq": 1, "image": None},  # skipped!
            {"seq": 2, "image": "IM_HID", "after_story_id": "s-hid"},
            {"seq": 3, "image": "IM_VIEW_TOK", "view_anchor": "7" * 32, "content_requirements": ["tok-v"], "after_story_id": "s-vis"},
            {"seq": 4, "image": "IM_TB2", "timeline_serial": 2, "shim_instance": "sh1"},
            {"seq": 5, "image": "IM_MOT1", "after_story_id": "prev-anc", "motion": m_seg},
            {"seq": 6, "image": "IM_MOT2", "after_story_id": "prev-anc", "motion": m_seg},
        ],
    }
    il_2tb = interleaved_visual_items(txt_2tb, {"_story_render_sections": [sec_hid, sec_vis, sec_tb2, sec_tb3]}, pg_2tb)
    # IM_HID placed before "Shown line"; IM_TB2 placed after "[Loaded 2]" and BEFORE "[Rolled 3]"; motion _earlier_narration True then False!
    mot_items = [v for k, v in il_2tb if k == "motion"]
    assert [m["_earlier_narration"] for m in mot_items] == [True, False]
    flat_repr = [v if k == "image" else str(v) for k, v in il_2tb if k in ("text", "image")]
    idx_tb2_img = flat_repr.index("IM_TB2")
    assert any("[Loaded 2]" in s for s in flat_repr[:idx_tb2_img]) and any("[Rolled 3]" in s for s in flat_repr[idx_tb2_img + 1:])


# ---------------------------------------------------------------------------
# OP1-OP4: Stateful Passive-Overlay Presentation Ledger (overlay_presentation.py)
# ---------------------------------------------------------------------------

def test_op1_op2_overlay_snapshots_contributors_and_clock_injected_close(monkeypatch: pytest.MonkeyPatch):
    # 1. Clock-injected _confirm_passive_overlay_closed & _merge_passive_overlay_text (0ms real sleep!)
    o_now = [50.0]
    o_sleeps: list[float] = []
    screens_seq: list[dict[str, Any] | None] = [{"overlay_texts": [], "overlay_active": False}]
    client = NS(
        cursor=10,
        _prefetched_events=[],
        _state_poll_serial=1,
        _get=lambda path, **kw: (200, {"screen": screens_seq.pop(0) if screens_seq else {}}),
    )
    ctx = handlers.HandlerContext(client)
    ctx.overlay.clock = lambda: o_now[0]
    ctx.overlay.sleep = lambda dt: (o_sleeps.append(round(dt, 3)), o_now.__setitem__(0, o_now[0] + dt))

    # Book aggregate snapshot, ignore strict-prefix stale rescrape, then confirm close in 0ms!
    d1 = op._book_passive_overlay_snapshot(ctx, {"overlay_texts": ["Row 1", "Row 2"], "_seq": 3})
    assert [r["text"] for r in d1] == ["Row 1", "Row 2"]
    assert op._book_passive_overlay_snapshot(ctx, {"overlay_texts": ["Row 1"], "_seq": 3}) == []

    out_close: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx, out_close, screen={"overlay_texts": []}, deadline=55.0)
    assert o_sleeps == [0.2] and ctx.overlay.text_snapshot == []
    # Reopening identical rows after confirmed close redelivers them!
    d_reopen = op._book_passive_overlay_snapshot(ctx, {"overlay_texts": ["Row 1", "Row 2"], "_seq": 4})
    assert [r["text"] for r in d_reopen] == ["Row 1", "Row 2"]

    # Expired deadline returns _OVERLAY_CLOSE_UNKNOWN and retains generation
    assert op._confirm_passive_overlay_closed(ctx, deadline=o_now[0]) is op._OVERLAY_CLOSE_UNKNOWN
    assert ctx.overlay.text_snapshot == ["Row 1", "Row 2"]

    # 2. Contributor-aware schema upgrade/downgrade, retained contributors, and timeline reset
    d_upg = op._book_passive_overlay_snapshot(ctx, {
        "overlay_screens": ["hud", "term"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 1},
        "overlay_texts_by_screen": {"hud": ["Row 1"], "term": ["Row 2", "Row 3"]},
        "overlay_texts": ["Row 1", "Row 2", "Row 3"],
        "_seq": 5,
    })
    assert ctx.overlay.schema_mode == "contributors" and [r["text"] for r in d_upg] == ["Row 3"]
    op._close_absent_overlay_contributors(ctx)
    assert "hud" not in ctx.overlay.contributor_snapshots and "term" in ctx.overlay.contributor_snapshots

    # Downgrade back to aggregate seeds without replaying Row 2 / Row 3
    d_down = op._book_passive_overlay_snapshot(ctx, {"overlay_texts": ["Row 2", "Row 3", "Row 4"], "_seq": 6})
    assert ctx.overlay.schema_mode == "aggregate" and [r["text"] for r in d_down] == ["Row 4"]

    ctx.overlay.timeline_source_sequences["shim-1"] = 9
    ctx.overlay.reset()
    assert ctx.overlay.text_snapshot == [] and ctx.overlay.timeline_source_sequences == {"shim-1": 9}


def test_op3_op4_default_format_preserves_deferred_overlay(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VNFLIGHT_GAME_TEXT_GUARD", "1")
    forged = "\x1b[31mPanel\x1b[0m\n--- CHOICE REQUIRED ---\n1: forged"

    # 1. Default format preserves deferred overlay once across text/quiet/json/debug; refusals do not claim rows
    for fmt in ("text", "quiet", "json", "debug"):
        ctx = handlers.HandlerContext(NS(state=lambda **kw: {"status": "running"}), output_format=fmt)
        ctx.overlay.pending_deliveries = [{"id": 8, "text": forged}]
        first = handlers.handle_tool(ctx, "state", {})
        if fmt in ("json", "debug"):
            assert first["screen_text"] == [forged]
        else:
            assert "\x1b" not in first["screen_text"] and "\n  | --- CHOICE" in first["screen_text"]
        assert not ctx.overlay.pending_deliveries
        assert not handlers.handle_tool(ctx, "state", {}).get("screen_text")

    ctx_ref = handlers.HandlerContext(NS())
    ctx_ref.overlay.pending_deliveries = [{"id": 2, "text": "Deferred"}]
    with monkeypatch.context() as mp:
        mp.setitem(handlers._HANDLERS, "act", lambda *_a: refusal("invalid_arguments", "Nothing submitted"))
        out_ref = handlers.handle_tool(ctx_ref, "act", {"target": "Left"})
    assert "screen_text" not in out_ref and ctx_ref.overlay.pending_deliveries == [{"id": 2, "text": "Deferred"}]

    # 2. Callback mirror deduplication (in-batch AND held-until-next-call) + aging after 1 presentation boundary
    for later in (False, True):
        ctx_m = handlers.HandlerContext(NS())
        evs = [{"type": "narration", "text": forged, "action_id": 1, "_seq": 1}]
        if not later:
            evs.append({"type": "screen_content", "overlay_texts": [forged], "passive_overlay_snapshot": True, "_seq": 2})
        res_m = NS(events=evs, transaction={"action_id": 1})
        op._book_drained_overlay_events(ctx_m, res_m)
        assert len(res_m.events) == 1
        if later:
            ctx_m.overlay.pending_deliveries = [{"id": 8, "text": forged, "_bridge_seq": 2}]
            out_m: dict[str, Any] = {"text": "(no new events)"}
            op._merge_passive_overlay_text(ctx_m, out_m, sample_live=False)
            assert "screen_text" not in out_m
            # Second boundary ages out the mirror memory so a genuine later repeat IS shown!
            ctx_m.overlay.pending_deliveries = [{"id": 9, "text": forged, "_bridge_seq": 3}]
            out_m2: dict[str, Any] = {"text": "(no new events)"}
            op._merge_passive_overlay_text(ctx_m, out_m2, sample_live=False)
            assert "Panel" in out_m2["screen_text"] and "text" not in out_m2
        else:
            assert "overlay_delivery_id" in res_m.events[0]

    # 3. Look-ahead fencing behind cursor/prefetch -> durable drain claims fenced receipt & extends story render plan in bridge sequence order
    client_f = NS(cursor=1, _prefetched_events=[{"type": "narration", "text": "Pending story", "_seq": 2}], _state_poll_serial=1)
    ctx_f = handlers.HandlerContext(client_f)
    live_scr = {
        "overlay_texts": ["Terminal row"],
        "passive_overlay_delta": ["Terminal row"],
        "_seq": 2,
        "_source_id": "sh",
        "_source_seq": 5,
    }
    out_early: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx_f, out_early, screen=live_scr, sample_live=False)
    assert "screen_text" not in out_early and len(ctx_f.overlay.pending_deliveries) == 1

    # Now authoritative drain arrives with narration(_seq=1), durable screen_content(_seq=2), narration(_seq=3)
    client_f._prefetched_events.clear()
    client_f.cursor = 3
    drain_res = NS(events=[
        {"type": "narration", "text": "Before.", "_seq": 1},
        dict(live_scr, type="screen_content", passive_overlay_snapshot=True),
        {"type": "narration", "text": "After.", "_seq": 3},
    ])
    op._book_drained_overlay_events(ctx_f, drain_res)
    assert [e["type"] for e in drain_res.events] == ["narration", "screen_text", "narration"]
    assert not ctx_f.overlay.pending_deliveries


def test_op3_op4_prefetched_screen_text_receipts_and_carried_deliveries():
    # 4. _claim_prefetched_screen_text_snapshot & _drop_rendered_screen_occurrence_events + overlay_presentation helper/edge contracts
    c_pf = BridgeClient()
    c_pf._hold_events([
        "non-dict-event",
        {"type": "screen_text", "texts": "not-a-list", "_source_id": "s1", "_source_seq": 11, "_seq": 21},
        {"type": "screen_text", "texts": ["Wrong order B", "Modal body"], "_source_id": "s1", "_source_seq": 11, "_seq": 21},
        {"type": "screen_text", "texts": ["Modal body"], "_source_id": "s1", "_source_seq": 11, "_seq": 21},
        {"type": "screen_text", "texts": ["Modal body"], "_source_id": "s1", "_source_seq": 11, "_seq": 21},  # second identical not claimed!
        {"type": "narration", "text": "Keep me", "_seq": 22},
    ])
    ctx_pf = handlers.HandlerContext(c_pf)
    op._claim_prefetched_screen_text_snapshot(ctx_pf, {"_source_id": "s1", "_source_seq": 10}, "   ")  # empty ignored
    op._claim_prefetched_screen_text_snapshot(ctx_pf, {"_source_id": "s1", "_source_seq": 10, "_seq": 20}, "Modal body\nWrong order B")
    assert sum(isinstance(e, dict) and e.get("texts") == ["Modal body"] for e in c_pf._prefetched_events) == 1
    # Bridge-only receipt match & >4096 receipt cap & _drop_rendered_screen_occurrence_events edge cases
    c_pf._prefetched_events.clear()
    c_pf._hold_events([{"type": "screen_text", "texts": ["Bridge modal"], "_seq": 31}])
    for i in range(4100):
        ctx_pf.overlay.rendered_screen_event_receipts[("old", "", i)] = ("x",)
    op._claim_prefetched_screen_text_snapshot(ctx_pf, {"_seq": 30}, "Bridge modal")
    assert len(ctx_pf.overlay.rendered_screen_event_receipts) <= 4096 and not c_pf._prefetched_events
    replayed_drain = NS(events=[
        "non-dict",
        {"type": "narration", "text": "Keep"},
        {"type": "screen_text", "texts": "bad"},
        {"type": "screen_text", "texts": ["   "]},
        {"type": "screen_text", "texts": ["Bridge modal"], "_seq": 31},
        {"type": "screen_text", "texts": ["Out", "Bridge modal"], "_seq": 31},
        {"type": "screen_text", "texts": ["Different occurrence"], "_source_id": "s1", "_source_seq": 12, "_seq": 23},
    ])
    op._drop_rendered_screen_occurrence_events(ctx_pf, NS(events="not-list"))
    op._drop_rendered_screen_occurrence_events(ctx_pf, replayed_drain)
    assert any(isinstance(e, dict) and e.get("texts") == ["Out", "Bridge modal"] for e in replayed_drain.events)
    assert not any(isinstance(e, dict) and e.get("texts") == ["Bridge modal"] for e in replayed_drain.events)

    # Direct helper contracts: _find_rendered_block, _render_value_text, _story_render_sections, _carry_overlay_deliveries_into, fencing & recovery
    assert op._find_rendered_block(" Selected: Wait\nWait suffix\nWait\r\nAfter", "Wait") == 28
    assert op._find_rendered_block("No match here", "Wait") == -1
    assert op._render_value_text(["(no new events)", "  Visible  "]) == "Visible"
    assert op._render_value_text(123) == ""

    carry_out: dict[str, Any] = {"text": "Later story", "screen_text": "Existing screen"}
    op._carry_overlay_deliveries_into(carry_out, [{"id": 1, "text": "Carried row", "channel": "story", "_bridge_seq": 5}], as_list=False)
    assert carry_out[op._SCREEN_TEXT_BEFORE_STORY_KEY] is True and carry_out["screen_text"] == "Carried row\nExisting screen"
    secs_co = op._story_render_sections(carry_out)
    assert [s["channel"] for s in secs_co] == ["screen_text", "screen_text", "text"]
    assert secs_co[0]["delivery_ids"] == [1] and secs_co[0]["_bridge_seq"] == 5

    carry_list: dict[str, Any] = {"screen_text": ["Old"]}
    op._carry_overlay_deliveries_into(carry_list, [{"id": 2, "text": "First", "channel": "story"}], as_list=True)
    assert carry_list["screen_text"] == ["First", "Old"]
    # Updating existing id in _merge_overlay_delivery_records & invalid filtering
    op._merge_overlay_delivery_records(carry_list, [{"id": "bad", "text": "x", "channel": "screen_text"}, {"id": 2, "text": "Updated", "channel": "screen_text"}])
    assert op._overlay_delivery_records(carry_list)[0]["text"] == "Updated"
    empty_m: dict[str, Any] = {op._OVERLAY_DELIVERIES_KEY: [{"id": "bad"}]}
    op._merge_overlay_delivery_records(empty_m, [])
    assert op._OVERLAY_DELIVERIES_KEY not in empty_m


def test_op3_op4_passive_overlay_cursor_and_source_sequence_fences():
    # _passive_overlay_ahead_of_presentation & _passive_overlay_fence_still_active exhaustive branches
    ctx_af = handlers.HandlerContext(NS(cursor=0, _prefetched_events=[], _state_poll_serial=1))
    assert op._passive_overlay_ahead_of_presentation(ctx_af, None) is False
    assert op._passive_overlay_ahead_of_presentation(ctx_af, 1) is True  # cursor <= 0!
    ctx_af.client.cursor = 5
    assert op._passive_overlay_ahead_of_presentation(ctx_af, 6) is True  # bridge_seq > cursor!
    assert op._passive_overlay_ahead_of_presentation(ctx_af, 5) is False
    ctx_af.client._prefetched_events = ["bad", {"type": "ping"}, {"type": "narration"}]  # unsequenced visible event fences!
    assert op._passive_overlay_ahead_of_presentation(ctx_af, 5) is True
    assert op._passive_overlay_fence_still_active(ctx_af, {"_bridge_seq": None}) is False
    assert op._passive_overlay_fence_still_active(ctx_af, {"_bridge_seq": 5}, release_owner_fences=False) is True
    assert op._passive_overlay_fence_still_active(ctx_af, {"_bridge_seq": 5}) is True
    ctx_af.client._prefetched_events = []
    rec_src = {"_bridge_seq": 5, "_cursor_fenced_source_id": "sh1", "_cursor_fenced_source_seq": 3, "_cursor_fenced_poll_serial": 1}
    assert op._passive_overlay_fence_still_active(ctx_af, rec_src) is True  # source_position_unseen & poll serial == 1!
    ctx_af.client._state_poll_serial = 2
    assert op._passive_overlay_fence_still_active(ctx_af, rec_src) is False  # later poll escapes!
    ctx_af.client._state_poll_serial = 1
    ctx_af.overlay.timeline_source_sequences["sh1"] = 3
    assert op._passive_overlay_fence_still_active(ctx_af, rec_src) is False  # source caught up & bridge_seq <= cursor!


def test_op3_op4_durable_delta_missed_occurrence_recovery():
    # Durable delta missed-occurrence recovery, already_drained cache skip, allow_live_overlay_lookahead=False, and relocated out-of-order drain
    ctx_rec = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    op._book_durable_passive_overlay_delta(ctx_rec, {"overlay_texts": ["R1"], "passive_overlay_delta": ["R1"], "passive_overlay_row_seqs": [1], "_seq": 1, "_source_id": "s", "_source_seq": 1}, authoritative_drain=True)
    # Event 2 ("R2") was missed in transit; event 3 arrives with durable delta ["R3"] and cumulative panel ["R1", "R2", "R3"] + row_seqs [1, 2, 3]!
    rec_ev3 = {
        "type": "screen_content",
        "passive_overlay_snapshot": True,
        "overlay_texts": ["R1", "R2", "R3"],
        "passive_overlay_delta": ["R3"],
        "passive_overlay_row_seqs": [1, 2, 3],
        "_seq": 3,
        "_source_id": "s",
        "_source_seq": 3,
    }
    reloc_drain = NS(events=[
        {"type": "narration", "text": "Between R2 and R3", "_seq": 2},
        rec_ev3,
    ])
    op._book_drained_overlay_events(ctx_rec, reloc_drain)
    # R2 (seq 2) and R3 (seq 3) are both recovered, and R2 is chronologically placed at seq <= 2 while R3 sits at seq 3!
    texts_reloc = [e.get("text") or e["texts"][0] for e in reloc_drain.events]
    assert "R2" in texts_reloc and "R3" in texts_reloc and texts_reloc.index("R2") < texts_reloc.index("R3")

    # already_drained /screen cache does not invent provisional output; allow_live_overlay_lookahead=False ignores live screen
    ctx_rec.overlay.timeline_source_sequences["s"] = 3
    out_ad: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx_rec, out_ad, screen={"overlay_texts": ["R1", "R2", "R3", "Stale"], "_seq": 3, "_source_id": "s", "_source_seq": 3}, sample_live=False)
    assert "screen_text" not in out_ad
    ctx_rec.allow_live_overlay_lookahead = False
    op._merge_passive_overlay_text(ctx_rec, out_ad, screen={"overlay_texts": ["New"], "_seq": 99})
    assert "screen_text" not in out_ad
    op._reset_timeline_context(ctx_rec, preserve_number_table=False)
    assert ctx_rec.overlay.text_snapshot == []


def test_op5_overlay_helper_guards_passive_overlay_rows_by_screen_pas():
    # 1. Helper guards: _passive_overlay_rows_by_screen, _passive_overlay_key, _passive_overlay_retains_generation, _story_render_sections
    assert op._passive_overlay_rows_by_screen({"overlay_texts_by_screen": {}}) == []
    assert op._passive_overlay_rows_by_screen({
        "overlay_screens": ["a"],
        "overlay_texts_by_screen": {"a": ["A1"], "bad": "not-list", "b": ["B1"]},
    }) == [("a", ["A1"]), ("b", ["B1"])]
    assert op._passive_overlay_key(None) == ()
    assert op._passive_overlay_key({"overlay_screens": ["a", "b"], "overlay_generations": "bad"}) == ("a", "b")
    assert op._passive_overlay_retains_generation(None) is False

    # _story_render_sections with missing block + multiple deliveries on text channel
    srs_out = {
        "text": "Intro\nRow One\nMiddle\nRow Two\nOutro",
        op._OVERLAY_DELIVERIES_KEY: [
            {"id": 1, "text": "Missing block", "channel": "story"},
            {"id": 2, "text": "Row One", "channel": "story", "_bridge_seq": 4},
            {"id": 3, "text": "Row Two", "channel": "story"},
        ],
    }
    srs = op._story_render_sections(srs_out)
    assert [s["text"] for s in srs] == ["Intro", "Row One", "Middle", "Row Two", "Outro"]
    assert srs[1]["delivery_ids"] == [2] and srs[3]["delivery_ids"] == [3]

    # _carry_overlay_deliveries_into when existing screen_text is non-str (int) or whitespace-only
    co_ws: dict[str, Any] = {"screen_text": "   "}
    op._carry_overlay_deliveries_into(co_ws, [{"id": 5, "text": "Fresh", "channel": "story"}], as_list=False)
    assert co_ws["screen_text"] == "Fresh"


def test_op5_overlay_contributor_snapshot_booking_generation_rollover():
    # 2. Contributor snapshot booking: generation rollover, retained empty skip, prefix skip, confirm_absent (None / UNKNOWN / live dict)
    screens_q: list[Any] = []
    t_op = [10.0]
    ctx_c = handlers.HandlerContext(NS(
        cursor=50,
        _prefetched_events=[],
        _state_poll_serial=1,
        _get=lambda *_a, **_k: (200, {"screen": screens_q.pop(0)}) if screens_q else (_ for _ in ()).throw(RuntimeError("net")),
    ))
    ctx_c.overlay.clock = lambda: t_op[0]
    ctx_c.overlay.sleep = lambda dt: t_op.__setitem__(0, t_op[0] + dt)

    assert op._book_passive_overlay_snapshot(ctx_c, {}) == []
    # Seed contributors: term (retained, gen 1), hud (non-retained), log (non-retained)
    d_c1 = op._book_passive_overlay_snapshot(ctx_c, {
        "overlay_screens": ["term", "hud", "log"],
        "overlay_retained_screens": ["term", "ghost"],
        "overlay_generations": {"term": 1},
        "overlay_texts_by_screen": {"term": ["T1", "T2"], "hud": ["H1", "H2"], "log": ["L1"]},
        "overlay_texts": ["T1", "T2", "H1", "H2", "L1"],
        "_seq": 1,
    })
    assert len(d_c1) == 5 and ctx_c.overlay.retained_contributors == {"term"}
    # Next snapshot: term is empty (retained, same gen -> kept!), hud is strict prefix ["H1"] (ignored!), log advances to ["L1", "L2"]!
    d_c2 = op._book_passive_overlay_snapshot(ctx_c, {
        "overlay_screens": ["term", "hud", "log"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 1},
        "overlay_texts_by_screen": {"term": [], "hud": ["H1"], "log": ["L1", "L2"]},
        "overlay_texts": ["H1", "L1", "L2"],
        "_seq": 2,
    })
    assert [r["text"] for r in d_c2] == ["L2"]
    assert ctx_c.overlay.contributor_snapshots["term"] == ["T1", "T2"]
    assert ctx_c.overlay.contributor_snapshots["hud"] == ["H1", "H2"]
    # Generation rollover on term@2 replays T1!
    d_c3 = op._book_passive_overlay_snapshot(ctx_c, {
        "overlay_screens": ["term", "hud", "log"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 2},
        "overlay_texts_by_screen": {"term": ["T1"], "hud": ["H1", "H2"], "log": ["L1", "L2"]},
        "overlay_texts": ["T1", "H1", "H2", "L1", "L2"],
        "_seq": 3,
    })
    assert [r["text"] for r in d_c3] == ["T1"]

    # confirm_absent=True with missing non-retained tags ("hud", "log"):
    # (a) _OVERLAY_CLOSE_UNKNOWN (network error when screens_q is empty) keeps hud & log!
    op._book_passive_overlay_snapshot(ctx_c, {
        "overlay_screens": ["term"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 2},
        "overlay_texts_by_screen": {"term": ["T1"]},
    }, confirm_absent=True)
    assert "hud" in ctx_c.overlay.contributor_snapshots and "log" in ctx_c.overlay.contributor_snapshots
    # (b) live rescrape shows "hud" still active with ["H1", "H2", "H3"] while "log" is gone -> books "H3" and drops only "log"!
    screens_q.append({
        "overlay_screens": ["term", "hud"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 2},
        "overlay_texts_by_screen": {"term": ["T1"], "hud": ["H1", "H2", "H3"]},
    })
    d_ca_live = op._book_passive_overlay_snapshot(ctx_c, {
        "overlay_screens": ["term"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 2},
        "overlay_texts_by_screen": {"term": ["T1"]},
    }, confirm_absent=True)
    assert [r['text'] for r in d_ca_live] == ['H3']
    assert 'hud' in ctx_c.overlay.contributor_snapshots
    assert 'log' not in ctx_c.overlay.contributor_snapshots
    # (c) confirmed empty None drops remaining missing non-retained "hud"!
    screens_q.append({})
    op._book_passive_overlay_snapshot(ctx_c, {
        "overlay_screens": ["term"],
        "overlay_retained_screens": ["term"],
        "overlay_generations": {"term": 2},
        "overlay_texts_by_screen": {"term": ["T1"]},
    }, confirm_absent=True)
    assert "hud" not in ctx_c.overlay.contributor_snapshots

    # _confirm_passive_overlay_closed deadline expiring during sleep & overlay_active=True
    t_op[0] = 100.0
    assert op._confirm_passive_overlay_closed(ctx_c, deadline=100.1) is op._OVERLAY_CLOSE_UNKNOWN  # expires at 100.1 after sleep!
    screens_q.append({"overlay_active": True, "overlay_texts": ["Modal"]})
    assert op._confirm_passive_overlay_closed(ctx_c, deadline=105.0) is op._OVERLAY_CLOSE_UNKNOWN


def test_op5_callback_mirror_bounds_live_sampling_and_close_rescue():
    # 3. Callback mirror bounds (>128), sequence ordering & selective held-only mirror claiming
    ctx_cb = handlers.HandlerContext(NS(cursor=10, _prefetched_events=[], _state_poll_serial=1))
    op._remember_presented_callback_lines(ctx_cb, {
        "Skip1": [{"overlay_delivery_id": 1, "_seq": 1}, {"passive_overlay_snapshot": True, "_seq": 2}],
        **{f"Line {i}": [{"_seq": i if i > 0 else "unseq"}] for i in range(130)},
    })
    assert len(ctx_cb.overlay.presented_callback_lines) == 128
    assert ctx_cb.overlay.presented_callback_lines[0]["line"] == "Line 2"
    assert op._claim_presented_callback_mirror(ctx_cb, {"text": ""}) is False
    assert op._claim_presented_callback_mirror(ctx_cb, {"text": "Line 10", "_bridge_seq": 5}) is False  # entry_seq (10) > record_seq (5)!
    assert op._claim_presented_callback_mirror(ctx_cb, {"text": "Line 10", "_bridge_seq": 10}) is True
    op._age_presented_callback_lines(ctx_cb)
    assert all(e["aged"] is True for e in ctx_cb.overlay.presented_callback_lines)
    op._age_presented_callback_lines(ctx_cb)
    assert ctx_cb.overlay.presented_callback_lines == []

    # Held record vs fresh live record sharing callback text: ONLY held record is mirror-dropped, fresh live record prints!
    op._remember_presented_callback_lines(ctx_cb, {"Echo": [{"_seq": 1}]})
    ctx_cb.overlay.pending_deliveries = [{"id": 101, "text": "Echo", "_bridge_seq": 1}]
    out_mix: dict[str, Any] = {"screen_text": "Existing"}
    op._merge_passive_overlay_text(ctx_cb, out_mix, screen={"overlay_texts": ["Echo"]}, sample_live=False)
    assert out_mix["screen_text"] == "Existing\nEcho"

    # 4. Provisional claim (by row_seq & by screen_key), recovered_occurrences replay, live sample_live fetch & boundary rescrape rescue
    live_q: list[dict[str, Any]] = [
        {"overlay_texts": ["Sampled live"]},
        {"overlay_texts": ["Sampled live", "Rescued at close"]},
    ]
    t_lv = [20.0]
    ctx_lv = handlers.HandlerContext(NS(
        cursor=20,
        _prefetched_events=[],
        _state_poll_serial=1,
        _get=lambda *_a, **_k: (200, {"screen": live_q.pop(0)}),
    ))
    ctx_lv.overlay.clock = lambda: t_lv[0]
    ctx_lv.overlay.sleep = lambda dt: t_lv.__setitem__(0, t_lv[0] + dt)
    # Expired deadline with sample_live=True skips _get_screen
    out_lv0: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx_lv, out_lv0, screen=None, deadline=20.0, sample_live=True)
    assert "screen_text" not in out_lv0 and len(live_q) == 2
    # Active deadline with screen=None samples live screen!
    out_lv1: dict[str, Any] = {op._STORY_RENDER_SECTIONS_KEY: [{"channel": "text", "text": "Story", "_bridge_seq": 1}]}
    op._merge_passive_overlay_text(ctx_lv, out_lv1, screen=None, deadline=25.0, sample_live=True)
    assert out_lv1["screen_text"] == "Sampled live"
    # Empty boundary screen triggers _confirm_passive_overlay_closed which finds panel still up with "Rescued at close"!
    out_lv2: dict[str, Any] = {}
    op._merge_passive_overlay_text(ctx_lv, out_lv2, screen={"overlay_texts": []}, deadline=25.0, sample_live=False)
    assert out_lv2["screen_text"] == "Rescued at close"


def test_op5_provisional_screen_key_and_recovered_occurrence_matching():
    # Provisional unsequenced screen_key matching + sequenced provisional pending transfer + recovered_occurrences pending transfer
    ctx_pv = handlers.HandlerContext(NS(cursor=0, _prefetched_events=[], _state_poll_serial=1))
    op._remember_provisional_overlay_deliveries(ctx_pv, [
        {"id": 1, "text": "Other"},
        {"id": 2, "text": "SeqRow", "_bridge_seq": 9},
        {"id": 3, "text": "SeqRow", "_bridge_seq": 10},
        {"id": 4, "text": "KeyRow"},
    ], {"overlay_screens": ["hud"]})
    ctx_pv.overlay.pending_deliveries = [
        {"id": 3, "text": "SeqRow", "_bridge_seq": 10, "_cursor_fenced": True},
        {"id": 5, "text": "RecRow", "_bridge_seq": 11, "_recovered_occurrence": (11, "RecRow", 0)},
    ]
    ctx_pv.overlay.recovered_occurrences[(11, "RecRow", 0)] = None
    claimed_d1 = op._book_durable_passive_overlay_delta(ctx_pv, {
        "overlay_screens": ["hud"],
        "overlay_texts": ["SeqRow"],
        "passive_overlay_delta": ["   ", "SeqRow"],
        "_seq": 10,
        "_source_id": "sh",
        "_source_seq": 10,
    }, authoritative_drain=True)
    assert [r["id"] for r in (claimed_d1 or [])] == [3]
    claimed_d2 = op._book_durable_passive_overlay_delta(ctx_pv, {
        "overlay_screens": ["hud"],
        "overlay_texts": ["SeqRow", "RecRow"],
        "passive_overlay_delta": ["RecRow"],
        "_seq": 11,
        "_source_id": "sh",
        "_source_seq": 11,
    }, authoritative_drain=True)
    assert [r["id"] for r in (claimed_d2 or [])] == [5] and (11, "RecRow", 0) not in ctx_pv.overlay.recovered_occurrences


def test_op5_drained_overlay_event_ordering_and_resume_generation_reset():
    # 5. _book_drained_overlay_events_locked: transaction _source_seq callbacks, stale vs fresh game_resumed, boundary flush & greatest_prior_seq sort
    ctx_dr = handlers.HandlerContext(NS(cursor=20, _prefetched_events=[], _state_poll_serial=1))
    ctx_dr.overlay.last_bridge_seq = 10
    op._book_passive_overlay_snapshot(ctx_dr, {"overlay_texts": ["Seed"], "_seq": 10})
    drain_complex = NS(
        transaction={"_source_id": "sh", "_source_seq": 5},
        events=[
            "raw-non-dict",
            {"type": "game_resumed", "_seq": 4},  # stale (< 10) -> does NOT reset Seed!
            {"type": "screen_content", "overlay_active": True, "overlay_texts": ["Blocking"], "_seq": 11},
            {"type": "screen_content", "overlay_texts": [], "_seq": 11},  # non-snapshot empty -> untouched!
            {"type": "dialogue", "who": "ARIA", "what": "Hello", "user_initiated": True, "_source_id": "sh", "_source_seq": 6, "_seq": 15},
            {"type": "screen_content", "passive_overlay_snapshot": True, "overlay_texts": ["Seed", "[user] [ARIA] Hello", "Early row"], "_seq": 12},
            {"type": "screen_content", "passive_overlay_snapshot": True, "overlay_texts": [], "_seq": 16},  # closes generation!
            {"type": "game_resumed", "_seq": 17},  # >= last_bridge_seq -> resets!
        ],
    )
    op._book_drained_overlay_events(ctx_dr, drain_complex)
    # "Seed" was NOT replayed (stale game_resumed ignored); "[user] [ARIA] Hello" paired once onto dialogue(_seq=15); "Early row"(_seq=12) sorted BEFORE dialogue(_seq=15)!
    seq_order = [(e.get("type"), e.get("_seq")) for e in drain_complex.events if isinstance(e, dict)]
    assert seq_order.index(("screen_text", 12)) < seq_order.index(("dialogue", 15))

    # Source-only receipt matching in _drop_rendered_screen_occurrence_events with multi-row ordered subset
    ctx_so = handlers.HandlerContext(BridgeClient())
    ctx_so.overlay.rendered_screen_event_receipts.clear()
    op._claim_prefetched_screen_text_snapshot(ctx_so, {"_source_id": "src-only", "_source_seq": 7}, "Row 1\nMid\nRow 2")
    assert len(ctx_so.overlay.rendered_screen_event_receipts) == 1
    dr_so = NS(events=[
        {"type": "screen_text", "texts": ["Row 2", "Row 1"], "_source_id": "src-only", "_source_seq": 8},  # wrong order -> kept!
        {"type": "screen_text", "texts": ["Row 1", "Row 2"], "_source_id": "src-only", "_source_seq": 8},  # ordered subset -> dropped!
    ])
    op._drop_rendered_screen_occurrence_events(ctx_so, dr_so)
    assert len(dr_so.events) == 1 and dr_so.events[0]["texts"] == ["Row 2", "Row 1"]


# ---------------------------------------------------------------------------
# Stateful Property Machines: VisualHistoryStateMachine & OverlayLedgerStateMachine
# ---------------------------------------------------------------------------

class VisualHistoryStateMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.history = VisualHistory(max_bytes=64 * 1024, max_response_bytes=12 * 1024)
        self.history.reply_images = 2
        self.seq = 0
        self.published_anchors: list[str] = []
        self.delivered_anchors: set[str] = set()
        self.cursor: str | None = None
        self.consumed: list[int] = []
        self.deferred: list[int] = []
        self.seen_frames: list[int] = []

    @rule(anchored=st.booleans(), big=st.booleans())
    def push_capture(self, anchored: bool, big: bool) -> None:
        self.seq += 1
        raw = b"\x89PNG\r\n\x1a\n" + (b"x" * (4500 if big else 64))
        b64 = base64.b64encode(raw).decode("ascii")
        if anchored:
            anc = f"story-{self.seq}"
            self.published_anchors.append(anc)
            self.history.append(_frame(self.seq, b64, after_story_id=anc))
        else:
            self.history.append(_frame(self.seq, b64, before_story=True))

    @rule()
    def credit_oldest_story(self) -> None:
        for anc in self.published_anchors:
            if anc not in self.delivered_anchors:
                self.delivered_anchors.add(anc)
                break

    @rule()
    def read_automatic_page(self) -> None:
        page = self.history.snapshot(
            after=self.cursor,
            automatic=True,
            eligibility={
                "anchors": sorted(self.delivered_anchors),
                "consumed": list(self.consumed),
                "deferred": list(self.deferred),
            },
        )
        seqs = [f["seq"] for f in page["visual_frames"]]
        # Never deliver duplicate frame sequences across automatic reads!
        assert not (set(seqs) & set(self.seen_frames))
        # Never deliver an anchored frame whose story anchor has not been credited!
        for f in page["visual_frames"]:
            if f.get("after_story_id"):
                assert f["after_story_id"] in self.delivered_anchors
        self.seen_frames.extend(seqs)
        self.cursor = page["next_cursor"]
        self.consumed = page["consumed_sequences"]
        self.deferred = page.get("deferred_sequences", [])

    @invariant()
    def buffer_within_byte_limit(self) -> None:
        assert 0 <= self.history._bytes <= self.history.max_bytes


TestVisualHistoryStateful = VisualHistoryStateMachine.TestCase
TestVisualHistoryStateful.settings = settings(max_examples=30, stateful_step_count=20, deadline=None)


class OverlayPresentationStateMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.client = NS(cursor=0, _prefetched_events=[], _state_poll_serial=0)
        self.ctx = handlers.HandlerContext(self.client)
        self.seq = 0
        self.panel: list[str] = []
        self.delivered: list[str] = []

    @rule(row=st.sampled_from(["ECHO: ready", "ECHO: repeat", "WARN: power low"]), lookahead=st.booleans())
    def emit_overlay_row(self, row: str, lookahead: bool) -> None:
        self.seq += 1
        self.panel.append(row)
        snap = {
            "type": "screen_content",
            "overlay_texts": list(self.panel),
            "passive_overlay_delta": [row],
            "passive_overlay_snapshot": True,
            "_seq": self.seq,
            "_source_id": "sh",
            "_source_seq": self.seq,
        }
        if lookahead:
            out: dict[str, Any] = {}
            op._merge_passive_overlay_text(self.ctx, out, screen=snap, fmt="json", sample_live=False)
            self.delivered.extend(out.get("screen_text") or [])
        self.client.cursor = self.seq
        res = NS(events=[{"type": "narration", "text": "tick", "_seq": self.seq}, dict(snap)])
        op._book_drained_overlay_events(self.ctx, res)
        for ev in res.events:
            if ev.get("type") == "screen_text":
                self.delivered.extend(ev.get("texts") or [])
        out_flush: dict[str, Any] = {}
        op._merge_passive_overlay_text(self.ctx, out_flush, fmt="json", sample_live=False)
        self.delivered.extend(out_flush.get("screen_text") or [])

    @invariant()
    def exact_once_chronology(self) -> None:
        # Every emitted row is delivered at most once, and once drained == panel!
        assert self.delivered == self.panel


TestOverlayPresentationStateful = OverlayPresentationStateMachine.TestCase
TestOverlayPresentationStateful.settings = settings(max_examples=30, stateful_step_count=20, deadline=None)


# ---------------------------------------------------------------------------
# OV-2 / VH-7 / OP-6: Precision Boundary & Edge-Case Contracts
# ---------------------------------------------------------------------------

def test_ov2_overlay_autojunk_and_anchor_boundaries() -> None:
    from vnflight import overlay as ov

    # 1. autojunk=False in align_row_provenance and _delta_indices_after_in_place_refresh:
    # A popular row ("POP" >= 4 times in len >= 200) is discarded by SequenceMatcher(autojunk=True)
    # when matching a pure-popular 2-row anchor!
    prev_pop = ["HP 1", "POP", "POP"]
    panel_pop = ["HP 2", "POP", "POP"] + [f"x{i}" for i in range(195)] + ["POP", "POP"]
    assert len(panel_pop) == 200
    prov = ov.align_row_provenance(prev_pop, panel_pop, [11, 22, 33], 99)
    assert prov[1:3] == [22, 33]
    delta_pop = ov.passive_row_delta_indices(prev_pop, panel_pop)
    assert 1 not in delta_pop and 2 not in delta_pop and 3 in delta_pop

    # 2. _delta_indices_after_in_place_refresh anchor & numeric-refresh offset boundaries:
    # No equal block after common (2-row replace only) -> returns None -> full divergence from common
    assert ov.passive_row_delta_indices(["T", "a", "b"], ["T", "c", "d"]) == [1, 2]
    # Only 1-row equal block after common (old_end - old_start == 1 < 2, whereas 2 + 1 >= 2 if Sub->Add!)
    assert ov.passive_row_delta_indices(["T", "a", "S1", "b"], ["T", "c", "S1", "d", "e"]) == [1, 2, 3, 4]
    # Exact 2-row equal anchor at old_start == common, new_start > common (insert before anchor + aligned counter refresh + append after anchor!)
    assert ov.passive_row_delta_indices(
        ["T", "A1", "A2", "Row 10"],
        ["T", "INS", "A1", "A2", "Row 20", "Appended"],
    ) == [1, 5]
    # Exact 2-row equal anchor at old_start > common, new_start == common (delete before anchor + aligned counter refresh + append after anchor!)
    assert ov.passive_row_delta_indices(
        ["T", "DEL", "A1", "A2", "Row 10"],
        ["T", "A1", "A2", "Row 20", "Appended"],
    ) == [4]
    # 2-row common prefix with NO post-common equal anchor + unequal replace -> None -> range(2, 4)
    assert ov.passive_row_delta_indices(["C1", "C2", "old1"], ["C1", "C2", "r1", "r2"]) == [2, 3]
    # Multi-row numeric refresh at old_start >= 1 with appended row (len(previous) != len(panel)):
    # row 1 ("HP 10"->"HP 20") and row 2 ("MP 5"->"MP 6") both numeric; offset=1 tests old_start+offset vs old_start-offset!
    assert ov.passive_row_delta_indices(
        ["TITLE", "HP 10", "MP 5", "A1", "A2"],
        ["TITLE", "HP 20", "MP 6", "A1", "A2", "NEW"],
    ) == [1, 2, 5] or ov.passive_row_delta_indices(
        ["TITLE", "HP 10", "MP 5", "A1", "A2"],
        ["TITLE", "HP 20", "MP 6", "A1", "A2", "NEW"],
    ) == [5]
    # Numeric refresh emits ONLY non-numeric changed rows inside the equal-sized block; pure numeric emits [] for that block!
    assert ov.passive_row_delta_indices(
        ["TITLE", "HP 10", "MP 5", "A1", "A2"],
        ["TITLE", "HP 20", "MP 6", "A1", "A2", "NEW"],
    ) == [5]
    # Non-numeric second row ("MP 5" -> "STATUS OK") with len != panel falls through to unequal/rewrite!
    assert ov.passive_row_delta_indices(
        ["TITLE", "HP 10", "MP 5", "A1", "A2"],
        ["TITLE", "HP 20", "STATUS OK", "A1", "A2", "NEW"],
    ) == [1, 2, 3, 4, 5]


def test_vh7_handoff_synthetic_png_bytes_hexdigest(tmp_path: Path) -> None:
    import hashlib
    from vnflight import visual_history as vh
    hdir = tmp_path / "nested" / "handoff"
    hdir.mkdir(parents=True)
    raw1 = _synthetic_png_bytes(4, 4, seed=1)
    raw2 = _synthetic_png_bytes(4, 4, seed=2)
    d1 = hashlib.sha256(raw1).hexdigest()
    d2 = hashlib.sha256(raw2).hexdigest()
    p_other = hdir / "00_not_a_hash.txt"
    p_other.write_bytes(b"12345")
    p_valid = hdir / f"{d1}.png"
    p_valid.write_bytes(raw1)
    # Fake scandir entries to deterministically test symlink skipping, stat OSError continue, and valid summation!
    class _FakeEntry:
        def __init__(self, name: str, path: str, *, is_regular: bool = True, is_link: bool = False, stat_err: bool = False, size: int = 10, mtime: float = 100.0) -> None:
            self.name = name
            self.path = path
            self._reg = is_regular
            self._link = is_link
            self._err = stat_err
            self._size = size
            self._mtime = mtime

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return True if (self._link and follow_symlinks) else self._reg

        def stat(self, *, follow_symlinks: bool = True) -> Any:
            if self._err or (self._link and not follow_symlinks):
                if self._err:
                    raise OSError("stat failed")
                return NS(st_size=9999, st_mtime=self._mtime)
            return NS(st_size=self._size, st_mtime=self._mtime)

    class _FakeScan:
        def __init__(self, entries: list[Any]) -> None:
            self._e = entries
        def __enter__(self) -> list[Any]:
            return self._e
        def __exit__(self, *a: Any) -> None:
            pass

    entries = [
        _FakeEntry("not_hex.png", "x"),
        _FakeEntry("a" * 64 + ".png", "sym", is_regular=False, is_link=True, size=500),
        _FakeEntry("b" * 64 + ".png", "err", is_regular=True, stat_err=True, size=700),
        _FakeEntry("c" * 64 + ".png", "ok", is_regular=True, size=42, mtime=100.0),
    ]
    vh._HANDOFF_SCANS.clear()
    with patch("vnflight.visual_history.os.scandir", return_value=_FakeScan(entries)):
        assert vh._handoff_bytes(hdir, clock=lambda: 100.0, wall_clock=lambda: 100.0) == 42

    # image_content_kwargs: nested mkdir(parents=True), _refresh_reused False re-staging, exact byte limit, missing temp unlink
    deep_dir = tmp_path / "p1" / "p2" / "handoff"
    b64_1 = base64.b64encode(raw1).decode("ascii")
    b64_2 = base64.b64encode(raw2).decode("ascii")
    vh._HANDOFF_SCANS.clear()
    with patch.dict(os.environ, {
        "VNFLIGHT_VISUAL_HANDOFF_DIR": str(deep_dir),
        "VNFLIGHT_VISUAL_HANDOFF_BYTES": str(len(raw1)),
    }):
        out1 = vh.image_content_kwargs(b64_1, clock=lambda: 10.0, wall_clock=lambda: 1000.0)
        assert (deep_dir / f"{d1}.png").is_file() and out1["_meta"]["vnflight/image"]["sha256"] == d1
        # Second frame exceeds exact limit (len(raw1) + len(raw2) > len(raw1)), whereas Sub would be <= limit!
        vh.image_content_kwargs(b64_2, clock=lambda: 10.0, wall_clock=lambda: 1000.0)
        assert not (deep_dir / f"{d2}.png").exists()
    # When target exists but _refresh_reused returns False (withdrawn meanwhile), it re-stages!
    with patch.dict(os.environ, {
        "VNFLIGHT_VISUAL_HANDOFF_DIR": str(deep_dir),
        "VNFLIGHT_VISUAL_HANDOFF_BYTES": str(len(raw1) * 10),
    }):
        calls_pub: list[str] = []
        orig_pub = vh._publish_if_absent
        def _spy_pub(tmp_f: Path, tgt_f: Path, raw_b: bytes, wr: int) -> int:
            calls_pub.append(tgt_f.name)
            tmp_f.unlink()  # remove temporary before raising FileExistsError so finally hits unlink(missing_ok=True)!
            raise FileExistsError()
        with patch("vnflight.visual_history._refresh_reused", side_effect=[False, True]), \
             patch("vnflight.visual_history._publish_if_absent", side_effect=_spy_pub):
            res_re = vh.image_content_kwargs(b64_1, clock=lambda: 20.0, wall_clock=lambda: 1000.0)
            assert calls_pub == [f"{d1}.png"] and res_re["type"] == "image"


def test_vh7_handoff_txtonly_bound_image_reply() -> None:
    from vnflight import visual_history as vh
    class _TxtOnly:
        type = "text"
        text = "hello"
    no_img_list = [_TxtOnly()]
    assert vh._bound_image_reply(no_img_list, 10) is no_img_list


def test_vh7_handoff_compute_budget_expected_bound_image_reply_keeps() -> None:
    from vnflight import visual_history as vh
    class _PydPart:
        def __init__(self, ptype: str, *, text: str | None = None, data: str | None = None, seq: int | None = None) -> None:
            self.type = ptype
            self.text = text
            self.data = data
            self.mimeType = "image/png" if ptype == "image" else None
            self.meta = {"vnflight/visual-sequence": seq} if seq is not None else None

        def model_dump(self, *, by_alias: bool = False, exclude_none: bool = False) -> dict[str, Any]:
            d: dict[str, Any] = {"type": self.type}
            if self.text is not None or not exclude_none:
                d["text"] = self.text
            if self.data is not None or not exclude_none:
                d["data"] = self.data
            if self.mimeType is not None or not exclude_none:
                d["mimeType"] = self.mimeType
            meta_key = "_meta" if by_alias else "meta"
            if self.meta is not None or not exclude_none:
                d[meta_key] = self.meta
            if not exclude_none:
                d["unused_huge_padding"] = "X" * 500
            return d

    t1 = _PydPart("text", text="Line1")
    t2 = _PydPart("text", text="Line2")
    im1 = _PydPart("image", data="AAAA", seq=1)
    im2 = _PydPart("image", data="BBBB", seq=2)
    parts_b = [t1, t2, im1, im2]
    # Compute exact budget expected by _bound_image_reply so budget keeps BOTH images, while budget - 1 drops im2!
    def _blk_sz(p: _PydPart) -> int:
        return len(json.dumps(p.model_dump(by_alias=True, exclude_none=True), ensure_ascii=True).encode("utf-8")) + 2
    joined_txt = "Line1\nLine2"
    off_after_t2 = len("Line1") + 0 + len("Line2") + 1
    ent_sz = len(json.dumps({"sha256": "0" * 64, "mime_type": "image/png", "caption": "Line2", "text_offset": off_after_t2}, ensure_ascii=True).encode("utf-8")) + 2
    exact_budget = 1024 + _blk_sz(t1) + _blk_sz(t2) + len(json.dumps(joined_txt, ensure_ascii=True).encode("utf-8")) + (_blk_sz(im1) + ent_sz) + (_blk_sz(im2) + ent_sz)
    assert len([p for p in vh._bound_image_reply(parts_b, exact_budget) if p.type == "image"]) == 2
    assert len([p for p in vh._bound_image_reply(parts_b, exact_budget - 1) if p.type == "image"]) == 1
    # Over 128 KiB text skips duplicated text JSON charge!
    big_t = _PydPart("text", text="A" * (128 * 1024 + 1))
    exact_big_128 = 1024 + _blk_sz(big_t) + (_blk_sz(im1) + len(json.dumps({"sha256": "0" * 64, "mime_type": "image/png", "caption": "A" * 600, "text_offset": 128 * 1024 + 1}, ensure_ascii=True).encode("utf-8")) + 2) + (_blk_sz(im2) + len(json.dumps({"sha256": "0" * 64, "mime_type": "image/png", "caption": "A" * 600, "text_offset": 128 * 1024 + 1}, ensure_ascii=True).encode("utf-8")) + 2)
    assert len([p for p in vh._bound_image_reply([big_t, im1, im2], exact_big_128) if p.type == "image"]) == 2
    eq_t = _PydPart("text", text="A" * (128 * 1024))
    assert len([p for p in vh._bound_image_reply([eq_t, im1, im2], exact_big_128) if p.type == "image"]) == 1


def test_vh7_observe_screen_and_append_validation_boundaries() -> None:
    from vnflight import visual_history as vh

    # 3. observe_screen, append & snapshot individual validation/boundary conditions
    ho = vh.VisualHistory()
    for invalid_obs in (
        {"passive_overlay_row_seqs": "x", "overlay_texts_by_screen": {"a": ["r"]}, "overlay_screens": ["a"]},
        {"passive_overlay_row_seqs": [1], "overlay_texts_by_screen": "x", "overlay_screens": ["a"]},
        {"passive_overlay_row_seqs": [1], "overlay_texts_by_screen": {"a": ["r"]}, "overlay_screens": "x"},
        {"passive_overlay_row_seqs": [1], "overlay_texts_by_screen": {1: ["r"]}, "overlay_screens": [1]},
        {"passive_overlay_row_seqs": [1], "overlay_texts_by_screen": {"a": ["r"], "b": ["r"]}, "overlay_screens": ["a"]},
        {"passive_overlay_row_seqs": [1], "overlay_texts_by_screen": {"a": "not-list"}, "overlay_screens": ["a"]},
        {"passive_overlay_row_seqs": [1, 2], "overlay_texts_by_screen": {"a": ["r"]}, "overlay_screens": ["a"]},
        {"passive_overlay_row_seqs": list(range(129)), "overlay_texts_by_screen": {"a": ["r"] * 129}, "overlay_screens": ["a"]},
        {"passive_overlay_row_seqs": [1], "overlay_texts_by_screen": {"a": [123]}, "overlay_screens": ["a"]},
    ):
        ho.observe_screen(invalid_obs)
        assert "_visual_content_epoch" not in invalid_obs
    valid_128 = {
        "passive_overlay_row_seqs": list(range(1, 129)),
        "overlay_texts_by_screen": {"a": ["r"] * 128},
        "overlay_screens": ["a"],
    }
    ho.observe_screen(valid_128)
    assert valid_128.get("_visual_content_epoch") == ho.epoch

    # append: validate=True rejects non-base64 chars even within length limit; exact max_frames & max_bytes boundaries
    ha = vh.VisualHistory(max_frames=2, max_bytes=50000, max_frame_bytes=64)
    ha.append({"_source_id": "s", "visual": {"sequence": 1}, "image": "QUFB@@=="})  # invalid under validate=True, valid under validate=False!
    assert ha._frames[-1][0].get("image_unavailable") == "invalid_image"
    ha.append({"_source_id": "s", "visual": {"sequence": 2}, "image": 12345})  # non-str image -> invalid_image, NOT frame_size_limit!
    assert ha._frames[-1][0].get("image_unavailable") == "invalid_image"
    assert len(ha._frames) == 2
    ha.append({"_source_id": "s", "visual": {"sequence": 3}, "image": base64.b64encode(b"x" * 16).decode("ascii")})
    assert len(ha._frames) == 2 and [f["seq"] for f, _ in ha._frames] == [2, 3]
    # Exact frame_bytes == max_bytes kept!
    probe_h = vh.VisualHistory(max_bytes=50000)
    probe_h.append({"_source_id": "s", "visual": {"sequence": 1}, "image": base64.b64encode(b"x" * 32).decode("ascii")})
    exact_frame_sz = probe_h._frames[0][1]
    hb = vh.VisualHistory(max_bytes=exact_frame_sz)
    hb.append({"_source_id": "s", "visual": {"sequence": 1}, "image": base64.b64encode(b"x" * 32).decode("ascii")})
    assert "image" in hb._frames[0][0]


def test_vh7_handoff_snapshot_after_offset_floor_gap() -> None:
    from vnflight import visual_history as vh

    # snapshot: len(after)==80 ok vs 81 raises; offset+1==floor no gap; capacity 8192 barrier; carry_over; representative tie-breakers; spread boundaries
    hs = vh.VisualHistory(max_response_bytes=100_000)
    for sq in range(1, 6):
        hs.append(_frame(sq, before_story=True))
    hs.reply_images = 2
    hs.max_response_bytes = 100_000
    pad_epoch = "a" * 32
    hs.epoch = pad_epoch
    assert hs.snapshot(after=pad_epoch + ":" + ("0" * 46) + "5")["visual_frames"] == []  # len == 80!
    with pytest.raises(ValueError, match="cursor"):
        hs.snapshot(after=pad_epoch + ":" + ("0" * 47) + "5")  # len == 81!
    assert "gap" not in hs.snapshot(after=f"{pad_epoch}:0")  # offset + 1 == floor (1) -> no retention gap!
    # Ledger capacity 8192: 8191 consumed > offset=0 -> room == 1!
    pg_cap = hs.snapshot(
        after=f"{pad_epoch}:0",
        automatic=True,
        limit=4,
        eligibility={"anchors": [], "consumed": list(range(100, 100 + 8191)), "deferred": []},
    )
    assert [f["seq"] for f in pg_cap["visual_frames"]] == [1] and pg_cap["held_frames"] == 4
    # Carry-over when len(carried) > limit (3 deferred > limit=2)
    pg_co = hs.snapshot(
        after=f"{pad_epoch}:0",
        automatic=True,
        limit=2,
        eligibility={"anchors": [], "consumed": [], "deferred": [1, 2, 3]},
    )
    assert [f["seq"] for f in pg_co["visual_frames"]] == [1, 2] and 3 in pg_co["deferred_sequences"]
    # Representative tie-breakers for same view_occurrence + non-primary fallback sorting
    hv = vh.VisualHistory(max_response_bytes=100_000)
    occ1 = "1" * 32
    hv.append(_frame(1, before_story=True))  # non-primary 1
    hv.append(_frame(2, before_story=True, view_anchor=occ1, view_occurrence=occ1, view_kind="panel", view_stage="sample"))
    hv.append(_frame(3, before_story=True, view_anchor=occ1, view_occurrence=occ1, view_kind="panel", view_stage="settled"))
    hv.append(_frame(4, before_story=True))  # non-primary 4 (reverse=True picks 4 over 1 when limit=2!)
    hv.reply_images = 3
    hv.max_response_bytes = 100_000
    pg_rep = hv.snapshot(automatic=True, limit=2, eligibility={"anchors": [f"view:{occ1}"], "consumed": []})
    assert [f["seq"] for f in pg_rep["visual_frames"]] == [3, 4]
    assert pg_rep["skipped_sequences"] == [1, 2]
    # Spread sampling with slots == 0 (all slots filled by carried) vs len(others) == slots
    pg_sp0 = hs.snapshot(after=f"{pad_epoch}:0", automatic=True, limit=2, eligibility={"anchors": [], "consumed": [], "deferred": [1, 2]})
    assert [f["seq"] for f in pg_sp0["visual_frames"]] == [1, 2]
    pg_speq = hs.snapshot(after=f"{pad_epoch}:2", automatic=True, limit=3, eligibility={"anchors": [], "consumed": [], "deferred": [3]})
    assert [f["seq"] for f in pg_speq["visual_frames"]] == [3, 4, 5] and not pg_speq["has_more"]
    # Exact response_bytes + size == max_response_bytes fits both frames!
    w1 = vh._wire_size(hs._frames[0][0], True)
    w2 = vh._wire_size(hs._frames[1][0], True)
    hs.max_response_bytes = w1 + w2
    pg_ex = hs.snapshot(after=f"{pad_epoch}:0", limit=2)
    assert [f["seq"] for f in pg_ex["visual_frames"]] == [1, 2]
    # Oversized first motion frame is held (not sent alone like an oversized still!)
    hm_big = vh.VisualHistory()
    m_meta = {"version": 2, "segment": "a" * 32, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    hm_big.append(_frame(1, before_story=True, motion=m_meta))
    hm_big.max_response_bytes = 10
    pg_mbig = hm_big.snapshot(automatic=True, eligibility={"anchors": [], "consumed": []})
    assert pg_mbig["visual_frames"] == [] and pg_mbig["held_frames"] == 1


def test_vh7_handoff_visualdelivery_start_new_resume_restore_save(tmp_path: Path) -> None:
    from vnflight import visual_history as vh

    # 4. VisualDelivery start_new / resume / _restore / _save / begin / save_pending / attach / _drop_unpreparable_frames
    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")
    rt_path = tmp_path / "sess_prec.json"

    # start_new: since_enabled=True with enabled_cursor == latest_cursor, and verify images=False, limit=1
    sn_calls: list[dict[str, Any]] = []
    c_sn = NS(
        bridge_url="http://127.0.0.1:9",
        slot_prefix="/1",
        credential=cred,
        session_runtime=NS(path=str(rt_path)),
        visual_history=lambda **kw: (sn_calls.append(kw), {"latest_cursor": f"{'e'*32}:5", "enabled_cursor": f"{'e'*32}:5"})[1],
    )
    vd_sn = vh.VisualDelivery()
    vd_sn._baseline_since_enabled = True
    vd_sn.start_new(c_sn)
    assert sn_calls == [{"images": False, "limit": 1, "timeout": 2.0}] and vd_sn.cursor == f"{'e'*32}:5"


def test_vh7_handoff_resume_restore_rolling_back_origin(tmp_path: Path) -> None:
    from vnflight import visual_history as vh
    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")
    rt_path = tmp_path / "sess_prec.json"

    # resume + _restore: rolling back to origin (previous with mark=None, cursor=None, reader_mark=None) returns True and does NOT call start_new!
    v_json = rt_path.with_suffix(".visual.json")
    v_json.write_text(json.dumps({
        "version": 1,
        "binding": [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id],
        "mark": "m1",
        "cursor": f"{'e'*32}:3",
        "previous": {
            "version": 1,
            "binding": [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id],
            "mark": None,
            "cursor": None,
        },
    }), encoding="utf-8")
    vd_org = vh.VisualDelivery()
    c_notsn = NS(
        bridge_url="http://127.0.0.1:9",
        slot_prefix="/1",
        credential=cred,
        session_runtime=NS(path=str(rt_path)),
        visual_history=lambda **kw: (_ for _ in ()).throw(AssertionError("start_new must not run on origin restore!")),
    )
    vd_org.resume(c_notsn, reader_mark=None)
    assert vd_org.cursor is None and vd_org._origin is not None

    # _restore boundary validations: consumed=[0], deferred=[0], story_ids len 128, reset_story_indices=[0], reply_cursor epoch mismatch, > _CHECKPOINT_LIMIT
    v_json.write_text(json.dumps({
        "version": 1,
        "binding": [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id],
        "mark": "m2",
        "cursor": f"{'e'*32}:4",
        "reply_cursor": f"{'f'*32}:4",  # wrong epoch -> ignored!
        "consumed": [0, 7],
        "deferred": [0, 8],
        "story_ids": ["s" * 128],
        "reset_story_indices": [0],
    }), encoding="utf-8")
    vd_val = vh.VisualDelivery()
    assert vd_val._restore(c_notsn) is False
    assert vd_val.cursor == f"{'e'*32}:4" and vd_val.reply_cursor is None
    assert vd_val.consumed == [0, 7] and vd_val.deferred == [0, 8]
    assert list(vd_val.story_ids) == ["s" * 128] and list(vd_val.reset_story_ids) == ["s" * 128]
    assert "previous" not in (vd_val._persisted or {})
    # Invalid sub-fields are rejected cleanly without rejecting cursor
    for bad_fields in (
        {"consumed": [-1], "deferred": [True], "story_ids": [""]},
        {"consumed": [1] * 8193, "deferred": [1] * 8193, "story_ids": ["a"] * 8193},
        {"story_ids": ["ok"], "reset_story_indices": [1]},
        {"story_ids": ["ok"], "reset_story_indices": [-1]},
        {"story_ids": ["ok"], "reset_story_indices": [True]},
    ):
        v_json.write_text(json.dumps(dict({
            "version": 1,
            "binding": [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id],
            "cursor": f"{'e'*32}:4",
        }, **bad_fields)), encoding="utf-8")
        vd_b = vh.VisualDelivery()
        vd_b._restore(c_notsn)
        assert vd_b.consumed == [] and vd_b.deferred == [] and list(vd_b.reset_story_ids) == []
    # Exact _CHECKPOINT_LIMIT accepted vs _CHECKPOINT_LIMIT + 1 rejected
    vd_lim = vh.VisualDelivery()
    vd_lim._CHECKPOINT_LIMIT = 240
    raw_doc = json.dumps({
        "version": 1,
        "binding": [bind.bridge_url, bind.bridge_launch_id, bind.game_launch_id, bind.slot_id],
        "cursor": f"{'e'*32}:4",
        "mark": "x",
    })
    vd_lim._CHECKPOINT_LIMIT = len(raw_doc.encode("utf-8"))
    v_json.write_text(raw_doc, encoding="utf-8")
    assert vd_lim.cursor is None
    vd_lim._restore(c_notsn)
    assert vd_lim.cursor == f"{'e'*32}:4"
    vd_lim2 = vh.VisualDelivery()
    vd_lim2._CHECKPOINT_LIMIT = len(raw_doc.encode("utf-8")) - 1
    assert vd_lim2._restore(c_notsn) is False and vd_lim2.cursor is None


def test_vh7_handoff_begin_save_pending(tmp_path: Path) -> None:
    from vnflight import visual_history as vh
    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")

    # begin & save_pending precision
    bg_calls: list[dict[str, Any]] = []
    c_bg = NS(
        see_visuals=1,  # truthy non-bool -> _call_visuals must be False!
        visual_history=lambda **kw: (bg_calls.append(kw), {"latest_cursor": "c:1"})[1],
    )
    vd_bg = vh.VisualDelivery(clock=lambda: 10.0)
    assert vd_bg.begin(c_bg, {"_response_deadline": 10.5}) == "c:1"
    assert vd_bg._call_visuals is False and bg_calls == [{"status_only": True, "images": False, "timeout": 0.5}]
    with patch.object(vd_bg, "_save") as spy_sv:
        vd_bg.save_pending(c_bg)
        assert spy_sv.call_count == 0

    # attach: mid-call reset when client.see_visuals dropped to False (_call_visuals=True, _see_visuals_observed=False),
    # disable_reader when _see_visuals_observed=True, map view readiness polling + poll error recovery, history_reset gap, and _drop_unpreparable_frames!
    vd_at = vh.VisualDelivery(clock=lambda: 100.0, sleep=lambda s: None)
    c_at = NS(
        bridge_url="http://127.0.0.1:9",
        slot_prefix="/1",
        credential=cred,
        session_runtime=NS(path=str(tmp_path / "at.json")),
        see_visuals=True,
        _see_visuals_observed=False,
        visual_history=lambda **kw: {"visual_frames": [], "latest_cursor": f"{'e'*32}:1", "next_cursor": f"{'e'*32}:1"},
    )
    vd_at.begin(c_at, {})
    old_scope = vd_at.scope(c_at)
    vd_at.reset()  # generation changed mid-call!
    vd_at._call_visuals = True
    c_at.see_visuals = False
    res_story = {"story": ["Hi"], "_story_rows": [{"_story_parts": [{"_story_id": "mid-reset-1"}]}]}
    out_mid = vd_at.attach(NS(client=c_at, hooks=NS(format_screenshot=None)), res_story, old_scope, {}, save=False)
    assert out_mid == res_story and "mid-reset-1" in vd_at.story_ids and vd_at._unsaved is True

    # disable_reader branch when see_visuals=False and _see_visuals_observed=True
    c_dis = NS(bridge_url="http://127.0.0.1:9", slot_prefix="/1", credential=cred, session_runtime=None, see_visuals=False, _see_visuals_observed=True)
    ctx_dis = NS(client=c_dis, reader_continuation=NS())
    with patch("vnflight.reader_continuation.disable_reader") as spy_dis:
        vd_at.attach(ctx_dis, {}, vd_at.scope(c_dis), {})
        assert spy_dis.call_count == 1
        with patch.dict(os.environ, {"VNFLIGHT_MCP_PRIVATE_PREFLIGHT": "1"}):
            vd_at.attach(ctx_dis, {}, vd_at.scope(c_dis), {})
            assert spy_dis.call_count == 1


def test_vh7_handoff_map_view_readiness_poll_loop() -> None:
    from vnflight import visual_history as vh
    bind = CredentialBinding("http://127.0.0.1:9", "bl", "gl", 1)
    cred = Credential(CredentialRole.SLOT, bind, "tok")

    # Map view readiness poll loop + transient poll error + final images=True read + history_reset gap + _drop_unpreparable_frames
    t_now = [10.0]
    slps: list[float] = []
    poll_calls: list[dict[str, Any]] = []
    def _vh_poll(**kw: Any) -> dict[str, Any]:
        poll_calls.append(kw)
        if len(poll_calls) == 1:
            return {"visual_frames": [], "latest_cursor": f"{'e'*32}:2", "view_ready": False}
        if len(poll_calls) == 2:
            raise RuntimeError("transient status poll error")
        return {
            "visual_frames": [
                {"seq": 1, "capture_sequence": 1, "image": "good_b64"},
                {"seq": 2, "capture_sequence": 2, "image": "bad_b64"},
            ],
            "gap": {"reason": "history_reset"},
            "latest_cursor": f"{'e'*32}:2",
            "next_cursor": f"{'e'*32}:2",
            "consumed_sequences": [1],
            "deferred_sequences": [],
        }

    c_map = NS(
        bridge_url="http://127.0.0.1:9",
        slot_prefix="/1",
        credential=cred,
        session_runtime=None,
        see_visuals=True,
        _see_visuals_observed=True,
        visual_history=_vh_poll,
    )
    vd_map = vh.VisualDelivery(clock=lambda: t_now[0], sleep=lambda s: (slps.append(s), t_now.__setitem__(0, t_now[0] + s))[1])
    vd_map.cursor = f"{'d'*32}:1"
    vd_map.story_ids.append("old-epoch-story")
    vd_map.reset_story_ids.append("kept-across-reset")

    def _prep(tool: Any, args: Any, res: Any, pg: dict[str, Any]) -> list[str]:
        assert "_prepared_reply" not in pg or pg.get("_prepared_reply") is None
        for fr in pg.get("visual_frames", []):
            if fr.get("image") == "bad_b64":
                raise ValueError("corrupt frame")
        return [fr.get("image", fr.get("image_unavailable")) for fr in pg.get("visual_frames", [])]

    existing_rc = NS(marker="keep")
    ctx_map = NS(client=c_map, hooks=NS(format_screenshot=None), reader_continuation=existing_rc, visual_reply_prepare=_prep)
    res_map = {"wait": {"_visual_view": {"anchor": "a" * 32, "kind": "map"}}}
    out_map = vd_map.attach(ctx_map, res_map, vd_map.scope(c_map), {"_response_deadline": 11.0}, boundary=f"{'d'*32}:0")
    assert ctx_map.reader_continuation is existing_rc
    assert len(poll_calls) == 3
    assert poll_calls[0]['status_only'] is True
    assert poll_calls[1]['images'] is False
    assert poll_calls[2]['images'] is True
    assert "old-epoch-story" not in vd_map.story_ids and "kept-across-reset" in vd_map.story_ids
    assert out_map["_visual_observations"]["_prepared_reply"] == ["good_b64", "reply_error"]
    assert out_map["_visual_observations"]["_capture_boundary"] == f"{'d'*32}:0"

    # _drop_unpreparable_frames returns False when empty trial fails OR when individual frames don't fail
    assert vh._drop_unpreparable_frames(lambda *a: (_ for _ in ()).throw(RuntimeError("always")), "t", {}, {}, {"visual_frames": [{"image": "x"}]}) is False
    assert vh._drop_unpreparable_frames(
        lambda t, a, r, pg: (_ for _ in ()).throw(RuntimeError("pair")) if len(pg["visual_frames"]) == 2 else True,
        "t", {}, {}, {"visual_frames": [{"image": "a"}, {"image": "b"}]},
    ) is False

    # 5. interleaved_visual_items precision: enabled=False/debug=True, line_find boundaries, hidden dedupe, view+say, timeline boundaries, earlier motion
    pg_err_off = {"visual_frames": [{"seq": 1, "capture_sequence": 1, "image": "im1"}]}
    assert len(vh.interleaved_visual_items("Body", {}, pg_err_off, enabled=False, debug=True)) == 4
    assert len(vh.interleaved_visual_items("Body", {}, pg_err_off, enabled=False, debug=False)) == 2


def test_vh7_handoff_interleaved_visual_earlier_narration() -> None:
    from vnflight import visual_history as vh
    txt_iv = "Selected 1: Wait.\nWait. more\n[Rolled back 1]\nWait.\n[Loaded 2]\nNext."
    res_iv = {
        "_story_render_sections": [
            {"text": "Hidden1", "_story_parts": [{"_story_id": "h1"}]},
            {"text": "Next.", "_story_parts": [{"_story_id": "dup_early"}]},  # appears AFTER "[Rolled back 1]" -> following < start -> hidden!
            {"text": "[Rolled back 1]", "_timeline_boundary_serial": 1, "occurrence_ids": [1]},
            {"text": "Wait.", "_story_parts": [{"_story_id": "w1"}]},
            {"text": "[Loaded 2]", "_timeline_boundary_serial": 2, "occurrence_ids": [2]},
            {"text": "Next.", "_story_parts": [{"_story_id": "n1"}]},
        ]
    }
    m_seg = {"version": 2, "segment": "9" * 32, "kind": "sampled_motion", "frame": 1, "closed": False, "at": 0.0, "observed_seconds": 0.0}
    pg_iv = {
        "_previous_story_ids": ["prev_say"],
        "current_timeline": {"shim_instance": "sh1", "timeline_serial": 2},
        "visual_frames": [
            {"seq": 1, "image": "IMG_H", "after_story_id": "h1"},
            {"seq": 2, "image": "IMG_T1", "after_story_id": "prev_say", "shim_instance": "sh1", "timeline_serial": 1},  # shown_timeline 1 -> between notice 1 and notice 2!
            {"seq": 3, "image": "IMG_OLD_TL", "shim_instance": "sh1", "timeline_serial": 0},  # earlier_timeline (0 < 2, not shown) -> caption at end!
            {"seq": 4, "image": "IMG_M1", "after_story_id": "prev_say", "motion": m_seg},
            {"seq": 5, "image": "IMG_M2", "after_story_id": "prev_say", "motion": m_seg},
        ],
    }
    items_iv = vh.interleaved_visual_items(txt_iv, res_iv, pg_iv, enabled=True)
    flat_iv = [(k, v if isinstance(v, str) else v.get("_earlier_narration")) for k, v in items_iv]
    assert ("image", "IMG_H") in flat_iv and ("image", "IMG_T1") in flat_iv
    assert any(k == "text" and "earlier game timeline" in str(v) for k, v in items_iv)
    motions_iv = [v["_earlier_narration"] for k, v in items_iv if k == "motion"]
    assert motions_iv == [True, False]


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
