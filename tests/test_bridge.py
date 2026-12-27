"""Tests for vnflight.bridge — GameState, log writer, and surface anomalies."""

from credential_helpers import bound_act_command
import os
import json
import threading
import time
import pytest
from vnflight.bridge import (
    GameState,
    SlotManager,
)


@pytest.fixture(autouse=True)
def isolated_bridge_storage(tmp_path, monkeypatch):
    """Default managers must never read or rewrite real playthrough journals."""
    monkeypatch.chdir(tmp_path)


class TestGameState:
    """Tests for GameState — the core game state container."""

    def test_runtime_playback_snapshot_corrects_bridge_metadata(self):
        gs = GameState()
        gs.update_config({"auto_advance": True, "auto_advance_delay": 0.05})
        gs.push_event({"type": "game_state", "playback_config": {
            "auto_advance": False, "auto_advance_delay": 0.3}})
        assert gs.auto_advance is False
        assert gs.auto_advance_delay == 0.3
        gs.push_event({"type": "game_state", "playback_config": {
            "auto_advance": True, "auto_advance_delay": 0.05}})
        assert gs.auto_advance is True
        assert gs.auto_advance_delay == 0.05

    def test_creation(self):
        gs = GameState()
        assert gs.status == "idle"
        assert gs.event_counter == 0
        assert gs.pending_request is None
        assert gs.anomaly_flag is None

    def test_push_event_increments_counter(self):
        gs = GameState()
        gs.push_event({"type": "dialogue", "text": "Hello"})
        assert gs.event_counter == 1
        gs.push_event({"type": "narration", "text": "..."})
        assert gs.event_counter == 2

    def test_push_event_adds_seq(self):
        gs = GameState()
        gs.push_event({"type": "test"})
        assert gs.transcript[-1]["_seq"] == 1

    def test_push_event_preserves_source_order_metadata(self):
        gs = GameState()
        gs.push_event({
            "type": "narration",
            "text": "Before the choice.",
            "_source_id": "process-a",
            "_source_seq": 7,
            "_source_ts": 123.5,
        })

        assert gs.transcript[-1]["_source_id"] == "process-a"
        assert gs.transcript[-1]["_source_seq"] == 7
        assert gs.transcript[-1]["_source_ts"] == 123.5

    def test_request_identity_ignores_transport_order_metadata(self):
        first = {
            "type": "choice_request",
            "id": "request-1",
            "choices": ["Continue"],
            "_source_id": "process-a",
            "_source_seq": 7,
            "_source_ts": 123.5,
        }
        replay = dict(
            first,
            _source_id="process-b",
            _source_seq=9,
            _source_ts=125.0,
        )

        assert GameState._action_request_signature(first) == (
            GameState._action_request_signature(replay)
        )

    def test_transcript_stores_events(self):
        gs = GameState()
        gs.push_event({"type": "dialogue", "character": "Alice", "text": "Hi"})
        assert len(gs.transcript) == 1
        assert gs.transcript[0]["type"] == "dialogue"

    def test_screenshot_not_in_transcript(self):
        gs = GameState()
        image = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=='
        gs.push_event({"type": "screenshot", "image": image})
        assert len(gs.transcript) == 0
        assert gs.latest_screenshot == image

    def test_screenshot_snapshot_keeps_capture_identity_with_image(self):
        gs = GameState()
        image = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=='
        gs.push_event({"type": "screenshot", "image": image, "capture_id": "capture"})
        assert gs.get_screenshot_snapshot() == {"screenshot": image, "capture_id": "capture"}
        gs.push_event({"type": "screenshot", "image": image})
        assert gs.get_screenshot_snapshot() == {"screenshot": image, "capture_id": None}

    def test_screen_content_not_in_transcript(self):
        gs = GameState()
        gs.push_event({"type": "screen_content", "texts": ["Hello"], "buttons": []})
        assert len(gs.transcript) == 0
        assert gs.current_screen is not None

    def test_changed_passive_overlay_snapshots_are_drainable(self):
        gs = GameState()
        first = {
            "type": "screen_content",
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": ["ECHO-7>", "FIRST"],
        }
        second = dict(first, overlay_texts=["ECHO-7>", "FIRST", "SECOND"])

        gs.push_event(dict(first))
        gs.push_event(dict(first))
        gs.push_event(second)

        drained = gs.get_state(since=0)["transcript"]
        assert [event["overlay_texts"] for event in drained] == [
            ["ECHO-7>", "FIRST"],
            ["ECHO-7>", "FIRST", "SECOND"],
        ]
        assert all(event["passive_overlay_snapshot"] for event in drained)
        assert [event["passive_overlay_delta"] for event in drained] == [
            ["ECHO-7>", "FIRST"],
            ["SECOND"],
        ]
        assert gs.current_screen["passive_overlay_delta"] == ["SECOND"]
        assert gs.current_screen["passive_overlay_row_seqs"] == [1, 1, 3]

    def test_unchanged_passive_latest_state_declares_empty_delta(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_texts": ["READY"],
            "overlay_texts_by_screen": {"terminal": ["READY"]},
            "overlay_generations": {"terminal": "1"},
        }

        gs.push_event(dict(shown))
        gs.push_event(dict(shown))

        assert gs.current_screen["passive_overlay_delta"] == []
        assert gs.current_screen["passive_overlay_row_seqs_by_screen"] == {
            "terminal": [1]
        }
        assert len(gs.transcript) == 1

    def test_game_resume_baselines_restored_passive_overlay_once(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_retained_screens": ["terminal"],
            "overlay_texts": ["OLD", "SCROLLBACK"],
            "overlay_texts_by_screen": {
                "terminal": ["OLD", "SCROLLBACK"],
            },
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event(dict(shown))

        restored = gs.transcript[-1]
        assert restored["passive_overlay_snapshot"] is True
        assert restored["passive_overlay_resumed_baseline"] is True
        assert restored["passive_overlay_delta"] == []

        grown = dict(
            shown,
            overlay_texts=["OLD", "SCROLLBACK", "NEW"],
            overlay_texts_by_screen={
                "terminal": ["OLD", "SCROLLBACK", "NEW"],
            },
        )
        gs.push_event(grown)

        assert gs.transcript[-1]["passive_overlay_delta"] == ["NEW"]
        assert "passive_overlay_resumed_baseline" not in gs.transcript[-1]

    def test_resume_baseline_preserves_new_first_snapshot_suffix(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_retained_screens": ["terminal"],
            "overlay_texts": ["OLD"],
            "overlay_texts_by_screen": {"terminal": ["OLD"]},
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **shown,
            "overlay_texts": ["OLD", "NEW AFTER RESUME"],
            "overlay_texts_by_screen": {
                "terminal": ["OLD", "NEW AFTER RESUME"],
            },
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == [
            "NEW AFTER RESUME"
        ]
        assert gs.transcript[-1]["passive_overlay_resumed_baseline"] is True

    def test_resume_baselines_divergent_older_overlay_generation(self):
        gs = GameState()
        future = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_retained_screens": ["terminal"],
            "overlay_texts": ["FUTURE"],
            "overlay_texts_by_screen": {"terminal": ["FUTURE"]},
            "overlay_generations": {"terminal": "8"},
        }
        past = {
            **future,
            "overlay_texts": ["PAST RESTORED"],
            "overlay_texts_by_screen": {"terminal": ["PAST RESTORED"]},
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(future)
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event(past)

        assert gs.transcript[-1]["passive_overlay_delta"] == []

        gs.push_event({
            **past,
            "overlay_texts": ["PAST RESTORED", "NEW"],
            "overlay_texts_by_screen": {
                "terminal": ["PAST RESTORED", "NEW"],
            },
        })
        assert gs.transcript[-1]["passive_overlay_delta"] == ["NEW"]

    def test_resume_changed_generation_baselines_shared_prefix_history(self):
        gs = GameState()
        future = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_retained_screens": ["terminal"],
            "overlay_texts": ["STABLE"],
            "overlay_texts_by_screen": {"terminal": ["STABLE"]},
            "overlay_generations": {"terminal": "8"},
        }
        restored = {
            **future,
            "overlay_texts": ["STABLE", "OLD RESTORED ROW"],
            "overlay_texts_by_screen": {
                "terminal": ["STABLE", "OLD RESTORED ROW"],
            },
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(future)
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event(restored)

        assert gs.transcript[-1]["passive_overlay_delta"] == []

        gs.push_event({
            **restored,
            "overlay_texts": ["STABLE", "OLD RESTORED ROW", "NEW"],
            "overlay_texts_by_screen": {
                "terminal": ["STABLE", "OLD RESTORED ROW", "NEW"],
            },
        })
        assert gs.transcript[-1]["passive_overlay_delta"] == ["NEW"]

    def test_game_resume_baselines_restored_overlay_without_prior_panel(self):
        gs = GameState()
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_texts": ["NEW SESSION"],
            "overlay_texts_by_screen": {"terminal": ["NEW SESSION"]},
            "overlay_generations": {"terminal": "9"},
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == []
        assert gs.transcript[-1]["passive_overlay_resumed_baseline"] is True

    def test_resume_empty_frame_retires_prior_overlay_baseline(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_texts": ["OLD SESSION"],
            "overlay_texts_by_screen": {"terminal": ["OLD SESSION"]},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({"type": "screen_content", "texts": ["Room"]})
        gs.push_event({
            **shown,
            "overlay_texts": ["NEW SESSION"],
            "overlay_texts_by_screen": {"terminal": ["NEW SESSION"]},
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == ["NEW SESSION"]
        assert "passive_overlay_resumed_baseline" not in gs.transcript[-1]

    def test_resume_blocking_frame_retires_prior_overlay_baseline(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_texts": ["OLD SESSION"],
            "overlay_texts_by_screen": {"terminal": ["OLD SESSION"]},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            "type": "screen_content", "overlay_active": True,
            "modal_screens": ["choice"],
        })
        gs.push_event({
            **shown,
            "overlay_texts": ["NEW SESSION"],
            "overlay_texts_by_screen": {"terminal": ["NEW SESSION"]},
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == ["NEW SESSION"]
        assert "passive_overlay_resumed_baseline" not in gs.transcript[-1]

    def test_resume_retained_empty_frame_preserves_generation_ownership(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_retained_screens": ["terminal"],
            "overlay_texts": ["OLD"],
            "overlay_texts_by_screen": {"terminal": ["OLD"]},
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **shown,
            "overlay_texts": [],
            "overlay_texts_by_screen": {"terminal": []},
        })
        gs.push_event(dict(shown))

        assert gs.transcript[-1]["passive_overlay_delta"] == []

    def test_resume_preserves_hidden_retained_contributor_ownership(self):
        gs = GameState()
        both = {
            "type": "screen_content",
            "overlay_screens": ["a", "b"],
            "overlay_retained_screens": ["a", "b"],
            "overlay_texts": ["A OLD", "B OLD"],
            "overlay_texts_by_screen": {
                "a": ["A OLD"], "b": ["B OLD"],
            },
            "overlay_generations": {"a": "1", "b": "1"},
        }
        gs.push_event(dict(both))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **both,
            "overlay_screens": ["a"],
            "overlay_texts": ["A OLD"],
            "overlay_texts_by_screen": {"a": ["A OLD"]},
        })
        gs.push_event({
            **both,
            "overlay_screens": ["b"],
            "overlay_texts": ["B OLD"],
            "overlay_texts_by_screen": {"b": ["B OLD"]},
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == []

        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **both,
            "overlay_screens": ["a"],
            "overlay_texts": ["A OLD"],
            "overlay_texts_by_screen": {"a": ["A OLD"]},
        })
        gs.push_event({
            **both,
            "overlay_screens": ["b"],
            "overlay_texts": ["B OLD"],
            "overlay_texts_by_screen": {"b": ["B OLD"]},
            "overlay_generations": {"a": "1", "b": "2"},
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == ["B OLD"]

    def test_resume_no_overlay_frame_preserves_registered_retained_tag(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_retained_screens": ["terminal"],
            "overlay_texts": ["OLD"],
            "overlay_texts_by_screen": {"terminal": ["OLD"]},
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            "type": "screen_content",
            "overlay_retained_screens": ["terminal"],
        })
        gs.push_event(dict(shown))

        assert gs.transcript[-1]["passive_overlay_delta"] == []

    def test_hidden_retained_contributor_survives_intervening_overlay(self):
        gs = GameState()
        retained_a = {
            "type": "screen_content",
            "overlay_screens": ["a"],
            "overlay_retained_screens": ["a"],
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_generations": {"a": "1"},
        }
        gs.push_event(dict(retained_a))
        gs.push_event({
            "type": "screen_content",
            "overlay_retained_screens": ["a"],
        })
        gs.push_event({
            "type": "screen_content",
            "overlay_screens": ["c"],
            "overlay_retained_screens": ["a"],
            "overlay_texts": ["C"],
            "overlay_texts_by_screen": {"c": ["C"]},
            "overlay_generations": {"c": "1"},
        })
        assert gs.transcript[-1]["passive_overlay_delta"] == ["C"]

        gs.push_event(dict(retained_a))
        assert gs.transcript[-1]["passive_overlay_delta"] == []

    def test_resume_retained_contributors_survive_intervening_frames(self):
        gs = GameState()
        both = {
            "type": "screen_content",
            "overlay_screens": ["a", "b"],
            "overlay_retained_screens": ["a", "b"],
            "overlay_texts": ["A", "B"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
            "overlay_generations": {"a": "1", "b": "1"},
        }
        gs.push_event(dict(both))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **both,
            "overlay_screens": ["a"],
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
        })
        gs.push_event({
            "type": "screen_content",
            "overlay_retained_screens": ["a", "b"],
        })
        gs.push_event({
            **both,
            "overlay_screens": ["b"],
            "overlay_texts": ["B"],
            "overlay_texts_by_screen": {"b": ["B"]},
        })
        assert gs.transcript[-1]["passive_overlay_delta"] == []

        gs.push_event({
            **both,
            "overlay_screens": ["a"],
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
        })
        assert gs.transcript[-1]["passive_overlay_delta"] == []

    def test_hidden_contributor_prunes_when_retention_is_removed(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["a"],
            "overlay_retained_screens": ["a"],
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_generations": {"a": "1"},
        }
        gs.push_event(dict(shown))
        gs.push_event({
            "type": "screen_content",
            "overlay_retained_screens": ["a"],
        })
        gs.push_event({"type": "screen_content"})
        gs.push_event({
            **shown,
            "overlay_retained_screens": [],
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == ["A"]

    def test_blocking_frame_prunes_removed_retained_contributor(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["a"],
            "overlay_retained_screens": ["a"],
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_generations": {"a": "1"},
        }
        gs.push_event(dict(shown))
        gs.push_event({
            "type": "screen_content",
            "overlay_active": True,
            "overlay_screens": ["choice"],
            "active_overlays": ["choice"],
            "overlay_texts": ["Choose"],
            "overlay_texts_by_screen": {"choice": ["Choose"]},
            "modal_screens": ["choice"],
        })
        gs.push_event({
            **shown,
            "overlay_retained_screens": [],
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == ["A"]

    def test_blocking_overlay_does_not_alias_new_passive_contributor(self):
        gs = GameState()
        gs.push_event({
            "type": "screen_content",
            "overlay_screens": ["a"],
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "overlay_generations": {"a": "1"},
        })
        gs.push_event({
            "type": "screen_content",
            "overlay_active": True,
            "overlay_screens": ["modal"],
            "active_overlays": ["modal"],
            "overlay_texts": ["Modal"],
            "overlay_texts_by_screen": {"modal": ["Modal"]},
        })
        gs.push_event({
            "type": "screen_content",
            "overlay_screens": ["c"],
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"c": ["SAME"]},
            "overlay_generations": {"c": "1"},
        })

        assert gs.transcript[-1]["passive_overlay_delta"] == ["SAME"]

    def test_blocking_visible_passive_preserves_resume_first_snapshot(self):
        gs = GameState()
        retained = {
            "type": "screen_content",
            "overlay_screens": ["a"],
            "overlay_retained_screens": ["a"],
            "overlay_texts": ["OLD"],
            "overlay_texts_by_screen": {"a": ["OLD"]},
            "overlay_generations": {"a": "8"},
        }
        restored = {
            **retained,
            "overlay_generations": {"a": "7"},
        }
        gs.push_event(dict(retained))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **restored,
            "overlay_active": True,
            "overlay_screens": ["a", "modal"],
            "active_overlays": ["modal"],
            "overlay_texts": ["OLD", "Modal"],
            "overlay_texts_by_screen": {
                "a": ["OLD"], "modal": ["Modal"],
            },
        })
        gs.push_event(restored)

        assert gs.transcript[-1]["passive_overlay_delta"] == []

    def test_blocking_visible_nonretained_preserves_resume_carry(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["a"],
            "overlay_texts": ["OLD"],
            "overlay_texts_by_screen": {"a": ["OLD"]},
            "overlay_generations": {"a": "1"},
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        gs.push_event({
            **shown,
            "overlay_active": True,
            "overlay_screens": ["a", "modal"],
            "active_overlays": ["modal"],
            "overlay_texts": ["OLD", "Modal"],
            "overlay_texts_by_screen": {
                "a": ["OLD"], "modal": ["Modal"],
            },
        })
        gs.push_event(dict(shown))

        assert gs.transcript[-1]["passive_overlay_delta"] == []

    def test_refreshed_passive_row_does_not_replay_stable_tail(self):
        """Bridge-authored deltas share the handler's refresh policy."""
        gs = GameState()
        base = {
            "type": "screen_content",
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts_by_screen": {
                "echo_terminal_live": [
                    "Core integrity now 73%.",
                    "FINDINGS // CONVERGENCE.DAT",
                    "Trust-chain downgrade confirmed.",
                    "Archive target ready.",
                ],
            },
            "overlay_generations": {"echo_terminal_live": "15"},
        }
        refreshed = dict(
            base,
            overlay_texts_by_screen={
                "echo_terminal_live": [
                    "Core integrity now 72%.",
                    "FINDINGS // CONVERGENCE.DAT",
                    "Trust-chain downgrade confirmed.",
                    "Archive target ready.",
                    "Archive copy complete.",
                ],
            },
        )
        base["overlay_texts"] = base["overlay_texts_by_screen"][
            "echo_terminal_live"
        ]
        refreshed["overlay_texts"] = refreshed["overlay_texts_by_screen"][
            "echo_terminal_live"
        ]

        gs.push_event(base)
        gs.push_event(refreshed)

        drained = gs.get_state(since=0)["transcript"]
        assert drained[-1]["passive_overlay_delta"] == [
            "Archive copy complete."
        ]

    def test_passive_overlay_delta_is_per_contributor_and_generation(self):
        gs = GameState()
        first = {
            "type": "screen_content",
            "overlay_screens": ["terminal", "status"],
            "overlay_texts": ["HEADER", "ONE", "READY"],
            "overlay_texts_by_screen": {
                "terminal": ["HEADER", "ONE"],
                "status": ["READY"],
            },
            "overlay_generations": {"terminal": "7", "status": "2"},
        }
        appended = dict(
            first,
            overlay_texts=["HEADER", "ONE", "TWO", "READY"],
            overlay_texts_by_screen={
                "terminal": ["HEADER", "ONE", "TWO"],
                "status": ["READY"],
            },
        )
        reset = dict(
            appended,
            overlay_generations={"terminal": "8", "status": "2"},
        )

        gs.push_event(first)
        gs.push_event(appended)
        gs.push_event(reset)

        drained = gs.get_state(since=0)["transcript"]
        assert [event["passive_overlay_delta"] for event in drained] == [
            ["HEADER", "ONE", "READY"],
            ["TWO"],
            ["HEADER", "ONE", "TWO"],
        ]

    def test_blocking_modal_does_not_close_passive_overlay_delta(self):
        gs = GameState()
        terminal = {
            "type": "screen_content",
            "overlay_screens": ["terminal"],
            "overlay_texts": ["ONE"],
            "overlay_texts_by_screen": {"terminal": ["ONE"]},
            "overlay_generations": {"terminal": "7"},
        }
        gs.push_event(terminal)
        gs.push_event({
            "type": "screen_content",
            "overlay_active": True,
            "overlay_screens": ["terminal", "choice"],
            "active_overlays": ["choice"],
            "overlay_texts": ["ONE", "Choose"],
            "overlay_texts_by_screen": {
                "terminal": ["ONE"], "choice": ["Choose"],
            },
            "modal_screens": ["choice"],
        })
        gs.push_event(dict(
            terminal,
            overlay_texts=["ONE", "TWO"],
            overlay_texts_by_screen={"terminal": ["ONE", "TWO"]},
        ))

        drained = gs.get_state(since=0)["transcript"]
        assert [event["passive_overlay_delta"] for event in drained] == [
            ["ONE"], ["TWO"],
        ]

    def test_passive_overlay_reopen_with_identical_text_is_drainable(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["journal"],
            "overlay_texts": ["SAME ROW"],
        }
        gs.push_event(dict(shown))
        gs.push_event({"type": "screen_content", "texts": []})
        gs.push_event(dict(shown))

        drained = gs.get_state(since=0)["transcript"]
        assert len(drained) == 3
        assert drained[1].get("overlay_texts", []) == []

    def test_explicit_empty_contributor_snapshot_is_drainable(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["journal"],
            "overlay_texts": ["SAME ROW"],
            "overlay_texts_by_screen": {"journal": ["SAME ROW"]},
        }
        empty = dict(
            shown,
            overlay_texts=[],
            overlay_texts_by_screen={"journal": []},
        )

        gs.push_event(dict(shown))
        gs.push_event(empty)
        gs.push_event(dict(shown))

        drained = gs.get_state(since=0)["transcript"]
        assert [event["overlay_texts"] for event in drained] == [
            ["SAME ROW"], [], ["SAME ROW"],
        ]

    def test_passive_overlay_generation_change_with_identical_text_is_drainable(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["journal", "status"],
            "overlay_retained_screens": ["journal"],
            "overlay_texts": ["SAME ROW"],
            "overlay_generations": {"journal": "7", "status": "2"},
        }
        reordered = dict(
            shown,
            overlay_generations={"status": "2", "journal": "7"},
        )
        next_generation = dict(
            shown,
            overlay_generations={"journal": "8", "status": "2"},
        )

        gs.push_event(dict(shown))
        gs.push_event(reordered)
        gs.push_event(next_generation)

        drained = gs.get_state(since=0)["transcript"]
        assert [event["overlay_generations"]["journal"] for event in drained] == [
            "7",
            "8",
        ]
        assert all(event["passive_overlay_snapshot"] for event in drained)

    def test_passive_overlay_retention_change_with_identical_text_is_drainable(self):
        gs = GameState()
        shown = {
            "type": "screen_content",
            "overlay_screens": ["journal", "status"],
            "overlay_retained_screens": ["status", "journal"],
            "overlay_texts": ["SAME ROW"],
        }

        gs.push_event(dict(shown))
        gs.push_event(dict(
            shown,
            overlay_retained_screens=["journal", "status"],
        ))
        gs.push_event(dict(shown, overlay_retained_screens=["journal"]))

        drained = gs.get_state(since=0)["transcript"]
        assert [event["overlay_retained_screens"] for event in drained] == [
            ["status", "journal"],
            ["journal"],
        ]

    def test_blocking_overlay_remains_state_only(self):
        gs = GameState()
        gs.push_event({
            "type": "screen_content",
            "overlay_active": True,
            "overlay_screens": ["blocking_panel"],
            "overlay_texts": ["VISIBLE THROUGH SCREEN TEXT"],
        })

        assert gs.transcript == []

    def test_game_started_sets_running(self):
        gs = GameState()
        gs.push_event({"type": "game_started"})
        assert gs.status == "running"

    def test_process_exiting_closes_the_stream(self):
        gs = GameState()
        gs.push_event({"type": "process_exiting", "reason": "quit"})
        assert gs.status == "ended"
        assert gs.end_reason == "quit"

    def test_left_to_title_retires_the_timeline_without_closing_the_stream(self):
        gs = GameState()
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.set_pending_request({"type": "choice_request", "id": "c1", "choices": ["End"]})

        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})

        assert gs.status != "ended"
        assert gs.pending_request is None
        assert gs.pending_action is None
        assert gs.transcript[-1]["type"] == "left_to_title"
        assert gs._title_hold is True
        assert "game_terminal" not in gs.get_state()

    def test_confirmed_gameplay_releases_the_title_hold(self):
        gs = GameState()
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({"type": "narration", "text": "Once upon a time..."})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        assert gs._title_hold is True
        # A bare in_game context (a splashscreen reports one too) is not enough.
        gs.push_event({"type": "context", "context": "in_game"})
        assert gs._title_hold is True
        gs.push_event({"type": "narration", "text": "A new run."})
        assert gs._title_hold is False
        assert gs.status == "running"

    def test_the_bridge_never_infers_an_ending_from_a_context_sample(self):
        # The shim owns the heuristic (left_to_title/ending rows); a context
        # sample alone ends nothing, splashscreen or not.
        gs = GameState()
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({"type": "dialogue", "character": "Narrator", "text": "..."})
        gs.push_event({"type": "context", "context": "main_menu"})
        assert gs.status != "ended"
        assert gs._title_hold is False
        assert not [row for row in gs.transcript if row["type"] in ("ending", "left_to_title")]

    def test_initial_main_menu_context_does_not_mark_ended(self):
        gs = GameState()

        gs.push_event({"type": "context", "context": "main_menu"})

        assert gs.status == "idle"
        assert gs.end_reason is None
        assert all(ev.get("type") not in ("ending", "left_to_title") for ev in gs.transcript)

    def test_anomaly_sets_flag(self):
        gs = GameState()
        anomaly = {"type": "anomaly", "kind": "renpy_exception", "details": {"message": "crash"}}
        gs.push_event(anomaly)
        assert gs.anomaly_flag is not None
        assert gs.anomaly_flag["kind"] == "renpy_exception"

    def test_anomaly_flag_persists(self):
        """Anomaly flag should NOT auto-clear on state read."""
        gs = GameState()
        gs.push_event({"type": "anomaly", "kind": "test"})
        state = gs.get_state()
        assert state.get("anomaly") is not None
        # Read again — should still be there (no auto-clear).
        state2 = gs.get_state()
        assert state2.get("anomaly") is not None

    def test_anomaly_flag_clear(self):
        gs = GameState()
        gs.push_event({"type": "anomaly", "kind": "test"})
        assert gs.anomaly_flag is not None
        gs.anomaly_flag = None
        assert gs.anomaly_flag is None

    def test_get_state_with_since(self):
        gs = GameState()
        gs.push_event({"type": "a"})
        gs.push_event({"type": "b"})
        gs.push_event({"type": "c"})
        state = gs.get_state(since=1)
        events = state["transcript"]
        assert len(events) == 2  # b and c (seq 2 and 3).

    def test_get_state_all_events(self):
        gs = GameState()
        gs.push_event({"type": "a"})
        gs.push_event({"type": "b"})
        state = gs.get_state(since=0)
        assert len(state["transcript"]) == 2

    def test_get_state_exposes_whether_gameplay_has_started(self):
        gs = GameState()
        assert gs.get_state()["gameplay_seen"] is False

        gs.push_event({"type": "dialogue", "who": "ARIA", "text": "Ready."})

        assert gs.get_state()["gameplay_seen"] is True

    def test_respond_json_swallows_client_disconnects(self):
        # A poll loop that times out its own request aborts the socket while
        # the bridge is mid-write; a live session logged 156 of these as full
        # socketserver stack dumps. One quiet line, never a raised exception.
        from vnflight.bridge import BridgeHandler

        handler = BridgeHandler.__new__(BridgeHandler)
        from types import SimpleNamespace
        logged = []
        handler.server = SimpleNamespace(log=logged.append)
        handler.path = "/transaction?action_nonce=x"
        handler.close_connection = True  # normally initialized by handle_one_request
        handler.send_response = lambda status: None
        handler.send_header = lambda *a: None
        handler.end_headers = lambda: None

        class _AbortingWfile:
            def write(self, _body):
                raise ConnectionAbortedError

        handler.wfile = _AbortingWfile()
        handler._respond_json({"ok": True})  # must not raise
        assert len(logged) == 1 and "client closed connection" in logged[0]

    def test_get_transcript_zero_explicitly_returns_retained_history(self):
        gs = GameState()
        gs.push_event({"type": "a"})
        gs.push_event({"type": "b"})

        assert gs.get_transcript(last_n=0) == gs.get_transcript()

    def test_transcript_capping(self):
        gs = GameState()
        gs._max_transcript = 10
        for i in range(40):
            gs.push_event({"type": "test", "n": i})
        # The in-memory transcript is bounded to _max_transcript so long
        # runs don't grow unbounded (durable history lives in the JSONL log).
        assert len(gs.transcript) == 10
        # The most recent events are kept; event_counter stays monotonic
        # so get_state(since=N) still works after trimming.
        assert gs.transcript[-1]["n"] == 39
        assert gs.transcript[0]["n"] == 30
        assert gs.event_counter == 40
        # A client polling from before the trimmed floor gets the window
        # from the floor onward (no crash, no duplication).
        recent = gs.get_state(since=0)
        assert len(recent["transcript"]) == 10
        # since past the floor returns only the newer slice (_seq 36-40).
        assert len(gs.get_state(since=35)["transcript"]) == 5

    def test_requests_by_id_bounded(self):
        gs = GameState()
        gs._max_transcript = 10  # cap floor for requests is max(this, 1000)
        for i in range(1100):
            gs.set_pending_request({"id": "req-%d" % i, "type": "choice_request"})
        # Bounded to the recent window; the newest request is retained.
        assert len(gs.requests_by_id) <= 1000
        assert "req-1099" in gs.requests_by_id

    def test_auto_advance_config(self):
        gs = GameState()
        assert gs.auto_advance is True  # Default.
        gs.auto_advance = False
        assert gs.auto_advance is False

    def test_story_reset_preserves_slot_runtime_configuration(self):
        gs = GameState()
        gs.update_config({
            "auto_advance": False,
            "auto_advance_delay": 0.01,
            "infer_endings": False,
        })
        gs.push_event({"type": "narration", "text": "Old run."})

        gs.reset()

        assert gs.auto_advance is False
        assert gs.auto_advance_delay == 0.01
        assert gs.infer_endings is False
        assert gs.transcript == []

    def test_mod_loaded_sets_pid(self):
        gs = GameState()
        gs.push_event({"type": "mod_loaded", "pid": 12345})
        assert gs.game_pid == 12345

    def test_get_state_lifts_custom_commands_from_game_state(self):
        gs = GameState()
        gs.push_event({
            "type": "game_state",
            "custom_commands": ["after_input_text", "progress"],
        })

        state = gs.get_state()

        assert state["game_state"]["custom_commands"] == [
            "after_input_text",
            "progress",
        ]
        assert state["custom_commands"] == ["after_input_text", "progress"]

    def test_pending_hidden_after_action_submitted(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "input_request",
            "id": "name-1",
            "prompt": "What is your name?",
        })
        ok, msg = gs.submit_action({
            "type": "input",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
            "request_id": "name-1",
            "text": "Alex",
        })

        assert ok is True
        assert msg == "Input accepted; waiting for native completion."
        assert gs.get_pending_request() is None
        state = gs.get_state()
        assert state["pending_request"] is None
        assert state["has_pending_action"] is True

    def test_input_retry_cannot_replace_accepted_text(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "input_request",
            "id": "name-1",
            "prompt": "What is your name?",
        })
        assert gs.submit_action({
            "type": "input", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "request_id": "name-1", "text": "Alex",
        })[0] is True

        same_ok, _ = gs.submit_action({
            "type": "input", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "request_id": "name-1", "text": "Alex",
        })
        changed_ok, changed_message = gs.submit_action({
            "type": "input", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "request_id": "name-1", "text": "Alice",
        })

        assert same_ok is True
        assert changed_ok is False
        assert "another submitted value" in changed_message
        assert gs.consume_action(request_id="name-1")["text"] == "Alex"

    def test_consuming_input_keeps_delivery_until_native_completion(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "input_request",
            "id": "name-1",
            "prompt": "What is your name?",
        })
        ok, _ = gs.submit_action({
            "type": "input",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
            "request_id": "name-1",
            "text": "Alex",
        })
        assert ok is True

        action = gs.consume_action(request_id="name-1")

        assert action is not None
        assert action["text"] == "Alex"
        assert gs.pending_request["id"] == "name-1"
        assert gs.get_pending_request() is None
        assert gs.status == "waiting_for_input"
        assert gs.requests_by_id["name-1"]["resolution"] is None
        assert gs.consume_action(request_id="name-1") == action

    def test_choice_resolved_event_clears_matching_pending_request(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request",
            "id": "choice-1",
            "choices": ["Done"],
        })

        gs.push_event({
            "type": "choice_resolved",
            "request_id": "choice-1",
            "label": "Done",
            "resolved_by": "shim",
        })

        assert gs.pending_request is None
        assert gs.get_pending_request() is None
        assert gs.status == "running"
        assert gs.requests_by_id["choice-1"]["resolution"]["label"] == "Done"

    def test_resolved_menu_retires_its_timer_but_keeps_independent_buttons(self):
        gs = GameState()
        gs.set_pending_request(dict(type="choice_request", id="q", choices=["East", "West"]))
        timer = dict(screen="_timed_choice", actions=["ReleaseTimer"], label="Let the time run out")
        journal = dict(screen="hud", actions=["ShowMenu"], label="Journal")
        rows = [dict(source="button", screen=b["screen"], display_label=b["label"]) for b in (timer, journal)]
        gs.push_event(dict(type="game_state", choice_request_id="q",
                           timed_choice=dict(id="t", remaining=10, held=True, mode="hold"),
                           interactions=rows, screen_buttons=[timer, journal]))
        assert gs.get_state()["game_state"]["timed_choice"]["held"]
        gs.push_event(dict(type="choice_resolved", request_id="q", label="East"))
        ended = gs.get_state()["game_state"]
        assert not ended.get("timed_choice")
        assert ended["screen_buttons"] == [journal]
        assert ended["interactions"] == rows[1:]

    def test_choice_resolved_event_ignores_mismatched_pending_request(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request",
            "id": "choice-1",
            "choices": ["Done"],
        })

        gs.push_event({
            "type": "choice_resolved",
            "request_id": "other-choice",
            "label": "Done",
        })

        assert gs.pending_request is not None
        assert gs.pending_request["id"] == "choice-1"
        assert gs.status == "waiting_for_input"

    def test_input_resolved_event_clears_matching_pending_request(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "input_request",
            "id": "input-1",
            "prompt": "Name",
        })

        gs.push_event({
            "type": "input_resolved", "success": True, "value": "Alex", "resolved_by": "user",
            "request_id": "input-1",
        })

        assert gs.pending_request is None
        assert gs.requests_by_id["input-1"]["resolution"]["type"] == (
            "input_resolved"
        )

    def test_retried_matching_resolution_is_idempotent(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "input_request",
            "id": "input-1",
            "prompt": "Name",
        })
        resolution = {
            "type": "input_resolved", "success": True, "value": "Alex", "resolved_by": "user",
            "request_id": "input-1",
        }

        first_seq = gs.push_event(dict(resolution))
        second_seq = gs.push_event(dict(resolution))

        assert second_seq == first_seq
        assert [
            event["type"] for event in gs.transcript
            if event.get("request_id") == "input-1"
        ] == ["input_resolved"]

    def test_retried_command_result_is_idempotent_per_reset_generation(self):
        gs = GameState()
        result = {
            "type": "command_result",
            "command": "set",
            "nonce": "set-1",
            "success": True,
        }

        first_seq = gs.push_event(dict(result))
        duplicate_seq = gs.push_event(dict(result))

        assert duplicate_seq == first_seq
        assert [
            event for event in gs.transcript
            if event.get("nonce") == "set-1"
        ] == [dict(result, _seq=first_seq)]

        gs.reset()
        reset_counter = gs.event_counter
        replay_seq = gs.push_event(dict(result))

        assert replay_seq == reset_counter + 1
        assert [
            event for event in gs.transcript
            if event.get("nonce") == "set-1"
        ] == [dict(result, _seq=replay_seq)]

        duplicate_replay_seq = gs.push_event(dict(result))
        assert duplicate_replay_seq == replay_seq
        assert len(gs.transcript) == 1

    def test_retried_source_occurrence_is_idempotent_for_act_result(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request",
            "id": "choice-1",
            "choices": ["Continue"],
        })
        command = {
            "name": "act",
            "args": {"index": 1},
            "nonce": "act-1",
            "reset_generation": 0,
        }
        ok, message, _ack = gs.submit_command_with_ack(command)
        assert ok is True, message
        assert gs.consume_command() == bound_act_command(gs, command)
        result = {
            "type": "command_result",
            "command": "act",
            "nonce": "act-1",
            "success": True,
            "_source_id": "shim-session",
            "_source_seq": 7,
        }

        first_seq = gs.push_event(dict(result))
        retry_seq = gs.push_event(dict(result))

        assert retry_seq == first_seq
        assert [event["type"] for event in gs.transcript] == [
            "choice_request", "command_result",
        ]
        transaction = gs.get_action_transaction("act-1")
        assert transaction["transaction_state"] == "applied"
        assert [
            event["type"] for event in transaction["events"]
            if event.get("type") == "command_result"
        ] == ["command_result"]

    # -- command queue (mailbox-loss fix) --

    def test_commands_queue_fifo(self):
        gs = GameState()
        ok1, _ = gs.submit_command({"name": "save", "args": {"slot": "a"}})
        ok2, _ = gs.submit_command({"name": "load", "args": {"slot": "b"}, "nonce": "test-load", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation})
        assert ok1 is True
        assert ok2 is True
        # Both commands survive until the shim consumes them, in order.
        for expected in ("save", "load"):
            command = gs.consume_command()
            assert command["name"] == expected
            gs.push_event(dict(type="command_result", command=expected,
                               nonce=command["nonce"], success=True))
        assert gs.consume_command() is None

    def test_command_queue_full_rejects_submission(self):
        gs = GameState()
        for i in range(gs._MAX_PENDING_COMMANDS):
            ok, _ = gs.submit_command({"name": f"cmd{i}"})
            assert ok is True
        ok, msg = gs.submit_command({"name": "overflow"})
        # The caller must SEE the failure — the old single-slot mailbox
        # overwrote the pending command and reported success.
        assert ok is False
        assert "queue is full" in msg
        # The queued commands are untouched.
        assert gs.consume_command()["name"] == "cmd0"

    def test_command_missing_name_rejected(self):
        gs = GameState()
        ok, msg = gs.submit_command({"args": {}})
        assert ok is False
        assert "name" in msg

    def test_pending_command_compat_property(self):
        gs = GameState()
        assert gs.pending_command is None
        gs.submit_command({"name": "save"})
        assert gs.pending_command["name"] == "save"
        state = gs.get_state()
        assert state["has_pending_command"] is True
        assert state["pending_command_count"] == 1

    def test_reset_clears_command_queue(self):
        gs = GameState()
        gs.submit_command({"name": "save"})
        gs.reset()
        assert gs.consume_command() is None

    # -- command nonce idempotency (transport-timeout retry double-act fix) --

    def test_command_nonce_dedups_duplicate_enqueue(self):
        """A transport-timeout retry re-sends the SAME logical command (same
        nonce) while the first is still queued.  The bridge must enqueue it
        ONCE and hand the retry the original success ack — a duplicate act
        would apply the choice twice once the shim polls."""
        gs = GameState()
        ok1, msg1 = gs.submit_command(
            {"name": "save", "args": {"index": 1}, "nonce": "N1"})
        # Simulate the lost-response retry: identical body, identical nonce,
        # first command still pending (not yet consumed by the shim).
        ok2, msg2 = gs.submit_command(
            {"name": "save", "args": {"index": 1}, "nonce": "N1"})
        assert ok1 is True and ok2 is True
        # The replay returns the SAME ack shape (success, not error)...
        assert (ok2, msg2) == (ok1, msg1)
        # ...and does NOT enqueue a second copy.
        assert len(gs.pending_commands) == 1

    def test_command_nonce_requeues_result_replay_after_consumption(self):
        gs = GameState()
        command = {
            "name": "load", "args": {"slot": "quick"}, "nonce": "N1",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
        }
        ok1, msg1 = gs.submit_command(dict(command))
        assert gs.consume_command()["nonce"] == "N1"

        ok2, msg2 = gs.submit_command(dict(command))

        assert (ok2, msg2) == (ok1, msg1)
        assert list(gs.pending_commands) == [command]

    def test_command_distinct_nonce_enqueues_normally(self):
        gs = GameState()
        gs.submit_command({"name": "save", "args": {"index": 1}, "nonce": "N1"})
        ok, _ = gs.submit_command(
            {"name": "save", "args": {"index": 2}, "nonce": "N2"})
        assert ok is True
        assert len(gs.pending_commands) == 2

    def test_command_without_nonce_is_never_deduped(self):
        """Old clients / raw curl send no nonce — behave exactly as before
        (every submission enqueues)."""
        gs = GameState()
        ok1, _ = gs.submit_command({"name": "save"})
        ok2, _ = gs.submit_command({"name": "save"})
        assert ok1 is True and ok2 is True
        assert len(gs.pending_commands) == 2

    def test_reset_preserves_command_nonce_memory_for_load_retry(self):
        gs = GameState()
        command = {"name": "load", "args": {"slot": "quick"}, "nonce": "N1",
                   "instance_id": gs.instance_id, "reset_generation": gs.reset_generation}
        gs.submit_command(dict(command))
        assert gs.consume_command()["nonce"] == "N1"
        gs.reset()

        ok, _ = gs.submit_command(dict(command))

        assert ok is True
        # Reset can be part of this load or a new timeline. Retain acceptance
        # for observation, but never enqueue execution across that ambiguity.
        assert len(gs.pending_commands) == 0

    def test_command_nonce_rejects_different_arguments(self):
        gs = GameState()
        gs.submit_command({
            "name": "save", "args": {"slot": "a"}, "nonce": "N1",
        })

        ok, message = gs.submit_command({
            "name": "save", "args": {"slot": "b"}, "nonce": "N1",
        })

        assert ok is False
        assert "different command or argument" in message
        assert len(gs.pending_commands) == 1

    def test_reset_generation_is_exposed_and_monotonic(self):
        gs = GameState()
        assert gs.get_state()["reset_generation"] == 0

        gs.reset()
        assert gs.get_state()["reset_generation"] == 1

        gs.reset()
        assert gs.get_state()["reset_generation"] == 2

    def test_transactional_act_ack_apply_settle_and_drain(self):
        gs = GameState()
        gs.slot_id = 3
        gs.set_pending_request({
            "type": "choice_request", "id": "before", "choices": ["Go"],
        })
        command = {
            "name": "act", "args": {"index": 1}, "nonce": "act-1",
            "reset_generation": 0,
            "_invocation": {
                "server_instance_id": "server-a",
                "call_id": "call-a",
                "original_target": "Go",
                "attempt_kind": "initial",
            },
        }

        ok, _, ack = gs.submit_command_with_ack(command)

        assert ok is True
        assert ack["transaction_state"] == "accepted"
        assert ack["action_id"] == 1
        assert ack["submitted_target"] == 1
        assert "invocation" not in ack
        assert "resolved_as" not in ack
        shim_command = gs.consume_command()
        assert "_invocation" not in shim_command
        assert shim_command == {
            key: value for key, value in bound_act_command(gs, command).items()
            if key != "_invocation"
        }
        assert gs._act_transactions["act-1"]["invocation"] == {
            "server_instance_id": "server-a",
            "call_id": "call-a",
            "original_target": "Go",
            "attempt_kind": "initial",
        }

        gs.push_event({"type": "dialogue", "text": "Onward."})
        gs.push_event({
            "type": "command_result", "command": "act", "nonce": "act-1",
            "success": True, "resolved_as": "choice", "resolved_label": "Go",
        })
        applied = gs.get_action_transaction("act-1")
        assert applied["transaction_state"] == "applied"
        assert applied["resolved_as"] == "choice"

        gs.set_pending_request({
            "type": "choice_request", "id": "after", "choices": ["Stay"],
        })
        gs._ACTION_SETTLE_GRACE = 0
        settled = gs.get_action_transaction("act-1")
        assert settled["transaction_state"] == "settled"
        assert settled["pending"] is False
        assert [event["type"] for event in settled["events"]] == [
            "dialogue", "command_result", "choice_request",
        ]
        assert all(event["action_id"] == 1 for event in settled["events"])
        # Reads are replay-safe; only an explicit ack consumes.
        replayed = gs.get_action_transaction("act-1")
        assert replayed["events"] == settled["events"]
        assert gs.acknowledge_action_events("act-1", replayed["delivery_end"])
        assert gs.get_action_transaction("act-1")["events"] == []

    def test_transaction_acceptance_persists_real_source_boundary(self):
        gs = GameState()
        gs.slot_id = 3
        gs.push_event({
            "type": "narration", "text": "Before.",
            "_source_id": "shim-session", "_source_seq": 91,
        })
        gs.set_pending_request({
            "type": "choice_request", "id": "before", "choices": ["Go"],
            "_source_id": "shim-session", "_source_seq": 92,
        })
        gs.push_event({"type": "screen_content", "screens": ["choice"], "buttons": [],
                       "_source_id": "shim-session", "_source_seq": 93})
        gs.push_event({"type": "game_state", "interactions": [],
                       "_source_id": "shim-session", "_source_seq": 94})
        pre_act = gs.get_game_state()

        ok, _, ack = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "source-bound",
            "reset_generation": 0,
        })

        assert ok is True
        assert ack["transaction_state"] == "accepted"
        record = gs.get_action_transaction("source-bound")
        assert record["_source_id"] == "shim-session"
        assert record["_source_seq"] == 94
        from vnflight.act_settle import _post_action_sample_is_after
        assert not _post_action_sample_is_after(pre_act, source_id=record['_source_id'],
            source_seq=record['_source_seq'], admission_seq=pre_act['_seq'])
        gs.push_event({"type": "game_state", "interactions": [],
                       "_source_id": "shim-session", "_source_seq": 95})
        assert _post_action_sample_is_after(gs.get_game_state(), source_id=record['_source_id'],
            source_seq=record['_source_seq'], admission_seq=pre_act['_seq'])
        from types import SimpleNamespace as NS
        from vnflight.handlers import _ActSettleObserver
        observer = _ActSettleObserver(NS(client=NS(game_state=lambda **kw: gs.get_game_state())),
            pre_surface_sig=None, story_entry=False, rescrape_expected=True, pre_act_seq=pre_act['_seq'])
        observer.note_transaction(record)
        assert observer._sample_is_post_action(10)
        gs.consume_command()
        gs.push_event(dict(type='command_result', command='act', nonce='source-bound', success=True,
                           _source_id='shim-session', _source_seq=96))
        applied = gs.get_action_transaction('source-bound')
        assert applied['_source_seq'] == 94 and applied['_applied_source_seq'] == 96
        observer.note_transaction(applied)
        assert not observer._sample_is_post_action(20)
        gs.push_event(dict(type='game_state', interactions=[], _source_id='shim-session', _source_seq=97))
        assert observer._sample_is_post_action(30)

    @pytest.mark.parametrize("event_type", ["game_started", "game_resumed"])
    def test_active_action_owns_lifecycle_but_native_event_does_not(
        self, event_type,
    ):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request", "id": "before", "choices": ["Go"],
        })
        command = {
            "name": "act", "args": {"index": 1}, "nonce": "boundary",
            "reset_generation": 0,
        }
        ok, message, _ack = gs.submit_command_with_ack(command)
        assert ok is True, message
        assert gs.consume_command() == bound_act_command(gs, command)
        gs.push_event({
            "type": "command_result", "command": "act",
            "nonce": "boundary", "success": True,
        })

        gs.push_event({"type": event_type})

        owned = gs.get_action_transaction("boundary")["events"][-1]
        assert owned["type"] == event_type
        assert owned["action_id"] == 1
        assert gs.transcript[-1]["action_id"] == 1

        native = GameState()
        native.push_event({"type": event_type})
        assert "action_id" not in native.transcript[-1]

    @pytest.mark.parametrize("invocation", [
        "not-a-dict",
        {"server_instance_id": "server-only"},
        {"server_instance_id": 7, "call_id": "call-a"},
    ])
    def test_transactional_act_drops_malformed_invocation(self, invocation):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request", "id": "before", "choices": ["Go"],
        })
        command = {
            "name": "act",
            "args": {"index": 1},
            "nonce": "bad-invocation",
            "reset_generation": 0,
            "_invocation": invocation,
        }

        ok, _, ack = gs.submit_command_with_ack(command)

        assert ok is True
        assert "invocation" not in ack
        assert "invocation" not in gs._act_transactions["bad-invocation"]
        assert "_invocation" not in gs.consume_command()

    def test_transactional_act_deduplicates_beyond_transport_lru(self):
        gs = GameState()
        command = {
            "name": "act", "args": {"label": "Open"}, "nonce": "durable",
            "reset_generation": 0,
        }
        _, _, first = gs.submit_command_with_ack(command)
        gs.consume_command()
        gs.push_event({
            "type": "command_result", "command": "act", "nonce": "durable",
            "success": True,
        })
        gs.set_pending_request({
            "type": "choice_request", "id": "next", "choices": ["Next"],
        })
        for index in range(40):
            gs.submit_command({"name": "save", "nonce": f"later-{index}"})
            gs.consume_command()

        ok, _, replay = gs.submit_command_with_ack(command)

        assert ok is True
        assert replay["deduplicated"] is True
        assert replay["action_id"] == first["action_id"]
        assert gs.consume_command() is None

    def test_transactional_act_rejects_stale_generation_after_reset(self):
        gs = GameState()
        gs.reset()

        ok, _, rejected = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "old",
            "reset_generation": 0,
        })

        assert ok is False
        assert rejected["transaction_state"] == "rejected"
        assert rejected["reason"] == "stale_generation"
        assert gs.consume_command() is None

    def test_transaction_journal_survives_bridge_restart(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        first = GameState()
        first.configure_identity(1, "test_game", 4321)
        command = {
            "name": "act", "args": {"index": 1}, "nonce": "resume-me",
            "reset_generation": 0,
        }
        first.submit_command_with_ack(command)
        first.consume_command()
        first.push_event({"type": "dialogue", "text": "Remember me."})

        restarted = GameState()
        restarted.configure_identity(1, "test_game", 4321)
        recovered = restarted.get_action_transaction("resume-me")

        assert recovered["action_id"] == 1
        assert recovered["transaction_state"] == "accepted"
        assert recovered["events"][0]["text"] == "Remember me."
        # The new bridge cannot establish the abandoned decision's identity.
        # Preserve the journal and outcome uncertainty, but never execute it.
        assert restarted.consume_command() is None
        retired = restarted.get_action_transaction('resume-me')
        assert retired['transaction_state'] == 'failed'
        assert retired['outcome_unconfirmed'] is True
        assert retired['events'][0]['text'] == 'Remember me.'

    def test_reset_preserves_old_transaction_output_and_generation(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "reset_game", 9876)
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "old-action",
            "reset_generation": 0,
        })
        gs.consume_command()
        gs.push_event({"type": "dialogue", "text": "Before reset."})

        gs.reset()

        recovered = gs.get_action_transaction("old-action")
        assert recovered["transaction_state"] == "failed"
        assert recovered["events"][0]["text"] == "Before reset."
        restarted = GameState()
        restarted.configure_identity(1, "reset_game", 9876)
        assert restarted.reset_generation == 1

    def test_transactional_act_records_shim_failure(self):
        gs = GameState()
        gs.submit_command_with_ack({
            "name": "act", "args": {"label": "Missing"}, "nonce": "bad-act",
            "reset_generation": 0,
        })
        gs.consume_command()
        gs.push_event({
            "type": "command_result", "command": "act", "nonce": "bad-act",
            "success": False, "error": "No interaction matching target.",
        })

        failed = gs.get_action_transaction("bad-act")
        assert failed["transaction_state"] == "failed"
        assert failed["pending"] is False
        assert "No interaction" in failed["error"]

    def test_transactional_act_rejects_when_acceptance_cannot_be_persisted(
        self, monkeypatch,
    ):
        gs = GameState()
        monkeypatch.setattr(gs, "_persist_transaction", lambda record: False)

        ok, _, rejected = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "not-durable",
            "reset_generation": 0,
        })

        assert ok is False
        assert rejected["reason"] == "persistence_error"
        assert gs.get_action_transaction("not-durable") is None
        assert gs.consume_command() is None

    def test_transaction_read_is_replay_safe_until_acknowledged(self):
        gs = GameState()
        command = {
            "name": "act", "args": {"index": 1}, "nonce": "replay-safe",
            "reset_generation": 0,
        }
        gs.submit_command_with_ack(command)
        gs.consume_command()
        gs.push_event({"type": "dialogue", "text": "Do not lose this."})

        first = gs.get_action_transaction("replay-safe")
        replay = gs.get_action_transaction("replay-safe")

        assert first["events"] == replay["events"]
        assert first["delivery_end"] == 1
        assert gs.acknowledge_action_events("replay-safe", 1) == "ok"
        assert gs.get_action_transaction("replay-safe")["events"] == []

    def test_legacy_act_without_generation_is_explicitly_refused(self):
        gs = GameState()
        command = {'name': 'act', 'args': {'index': 1}, 'nonce': 'legacy'}
        ok, message, _ = gs.submit_command_with_ack(command)
        assert ok is False
        assert 'reset_generation' in message
        assert gs.pending_commands == []
        assert gs.consume_command() is None

    def test_acceptance_is_not_visible_before_journal_commit(self, monkeypatch):
        gs = GameState()
        observed = {}

        def persist(record):
            observed["registered"] = record["action_nonce"] in gs._act_transactions
            observed["queued"] = bool(gs.pending_commands)
            return True

        monkeypatch.setattr(gs, "_persist_transaction", persist)
        ok, _, _ = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "ordered",
            "reset_generation": 0,
        })

        assert ok is True
        assert observed == {"registered": False, "queued": False}

    def test_late_story_during_settle_grace_stays_action_scoped(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request", "id": "before", "choices": ["Go"],
        })
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "late-story",
            "reset_generation": 0,
        })
        gs.consume_command()
        gs.push_event({
            "type": "command_result", "command": "act", "nonce": "late-story",
            "success": True, "resolved_as": "choice",
        })
        gs.set_pending_request({
            "type": "choice_request", "id": "after", "choices": ["Next"],
        })
        gs.push_event({"type": "dialogue", "text": "Arrived after request."})
        gs._ACTION_SETTLE_GRACE = 0

        recovered = gs.get_action_transaction("late-story")

        assert recovered["transaction_state"] == "settled"
        assert recovered["events"][-1]["text"] == "Arrived after request."
        assert recovered["events"][-1]["action_id"] == recovered["action_id"]

    def test_late_result_confirms_outcome_without_reviving_reset_timeline(self):
        gs = GameState()
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "old-result",
            "reset_generation": 0,
        })
        gs.consume_command()
        gs.reset()

        gs.push_event({
            "type": "command_result", "command": "act", "nonce": "old-result",
            "success": True, "resolved_as": "choice",
        })

        recovered = gs.get_action_transaction("old-result")
        assert recovered["transaction_state"] == "settled"
        assert recovered["late_outcome_confirmed"] is True
        assert recovered["outcome_unconfirmed"] is False
        assert recovered["events"][-1]["success"] is True
        assert gs.consume_command() is None
        assert gs._active_action_nonce is None
        assert gs.pending_request is None

    def test_freed_slot_retains_transaction_recovery_archive(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager(require_token=True)
        slot_id = manager.assign("archive_game", game_pid=7654)
        manager.reserve(str(slot_id), token="archive-secret")
        gs = manager.get(slot_id)
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "archived",
            "reset_generation": 0,
        })

        assert manager.free(slot_id) is True
        assert manager.get(slot_id) is None
        assert manager.get_transaction_archive(slot_id) is gs
        assert manager.is_empty() is True

        restarted = SlotManager(require_token=True)
        recovered = restarted.get_transaction_archive(slot_id)
        assert recovered is not None
        transaction = recovered.get_action_transaction("archived")
        assert transaction["transaction_state"] == "failed"
        assert "freed" in transaction["error"]
        assert restarted.assign("new_game") > slot_id

    def test_archive_index_failure_keeps_slot_active(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        slot_id = manager.assign("archive_failure")
        gs = manager.get(slot_id)
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "keep-active",
            "reset_generation": 0,
        })
        monkeypatch.setattr(manager, "_persist_transaction_archive", lambda *args: False)

        assert manager.free(slot_id) is False
        assert manager.get(slot_id) is gs
        assert manager.get_transaction_archive(slot_id) is None
        assert gs._slot_phase == 'open'
        assert gs._act_transactions["keep-active"]["transaction_state"] == "accepted"
        assert gs.pending_commands[0]["nonce"] == "keep-active"

    def test_archive_failure_leaves_live_journal_without_compensation(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        slot_id = manager.assign("rollback_repair")
        gs = manager.get(slot_id)
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "live",
            "reset_generation": 0,
        })
        monkeypatch.setattr(manager, "_persist_transaction_archive", lambda *args: False)
        assert manager.free_with_status(slot_id) == (False, "persistence_failed")
        assert not gs._transaction_snapshot_backlog
        restarted = GameState()
        restarted._transaction_log_path = gs._transaction_log_path
        restarted._load_transaction_journal()
        assert restarted._act_transactions["live"]["transaction_state"] == "accepted"
        assert gs.consume_command()["nonce"] == "live"

    def test_free_does_not_hold_the_manager_lock_across_slot_disk_io(
        self, tmp_path, monkeypatch,
    ):
        """One hung write on one slot must not stall every other slot.

        free_with_status takes the per-slot locks and does its journal/archive
        writes with the SlotManager lock RELEASED; ``_freeing`` keeps the
        teardown exclusive instead.
        """
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        slot_id = manager.assign("slow_free")
        other_id = manager.assign("other_game")
        gs = manager.get(slot_id)
        gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "slow",
            "reset_generation": 0,
        })

        entered = threading.Event()
        release = threading.Event()

        def hung_write(*args):
            entered.set()
            release.wait(10)
            return False

        monkeypatch.setattr(manager, "_persist_transaction_archive", hung_write)
        worker = threading.Thread(target=manager.free, args=(slot_id,))
        worker.start()
        try:
            assert entered.wait(5) is True
            observed: list[object] = []
            probe = threading.Thread(
                target=lambda: observed.append(manager.get(other_id)))
            probe.start()
            probe.join(2.0)
            assert not probe.is_alive(), (
                "SlotManager._lock is held across per-slot disk I/O")
            assert observed and observed[0] is not None
            # A second free of the same slot is refused while one is running.
            assert manager.free_with_status(slot_id) == (False, "not_found")
        finally:
            release.set()
            worker.join(10)
        assert worker.is_alive() is False
        assert manager.get(slot_id) is gs

    def test_freed_state_rejects_stale_reference_submissions(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        slot_id = manager.assign("closed_slot")
        gs = manager.get(slot_id)

        assert manager.free(slot_id) is True
        accepted, _, transaction = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "after-free",
            "reset_generation": 0,
        })

        assert accepted is False
        assert transaction["reason"] == "slot_closed"
        assert gs.submit_action({"type": "act"}) == (False, "Slot is closed.")
        assert gs.update_config({"auto_advance": False}) is None
        assert gs.reset() is False
        assert gs.push_event({"type": "dialogue", "text": "late"}) is None
        assert gs.set_pending_request({"type": "choice_request"}) is False
        # Only the sequenced closing fact remains readable.
        archive = manager.get_transaction_archive(slot_id)
        assert [row["type"] for row in archive.get_transcript()] == ["reservation_ended"]

    def test_archive_retention_compacts_index_and_journals(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        manager._MAX_TRANSACTION_ARCHIVES = 2
        journal_paths = []
        slot_ids = []
        for index in range(3):
            slot_id = manager.assign(f"archive_{index}")
            slot_ids.append(slot_id)
            gs = manager.get(slot_id)
            gs.submit_command_with_ack({
                "name": "act", "args": {"index": 1},
                "nonce": f"archive-{index}", "reset_generation": 0,
            })
            journal_paths.append(os.path.abspath(gs._transaction_log_path))
            assert manager.free(slot_id) is True

        assert manager.get_transaction_archive(slot_ids[0]) is None
        assert not os.path.exists(journal_paths[0])
        assert all(os.path.exists(path) for path in journal_paths[1:])
        with open(manager._transaction_archive_path, encoding="utf-8") as stream:
            assert len(stream.readlines()) == 2

    def test_archive_pruning_never_deletes_active_journal(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        manager._MAX_TRANSACTION_ARCHIVES = 1

        old_slot = manager.assign("shared_game")
        old_state = manager.get(old_slot)
        old_state.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "old",
            "reset_generation": 0,
        })
        shared_path = os.path.abspath(old_state._transaction_log_path)
        assert manager.free(old_slot) is True

        active_slot = manager.assign("shared_game")
        assert os.path.abspath(
            manager.get(active_slot)._transaction_log_path,
        ) == shared_path
        other_slot = manager.assign("other_game")
        other_state = manager.get(other_slot)
        other_state.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "other",
            "reset_generation": 0,
        })
        assert manager.free(other_slot) is True

        assert os.path.exists(shared_path)

    def test_later_compaction_retries_prior_failed_cleanup(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        manager = SlotManager()
        manager._MAX_TRANSACTION_ARCHIVES = 1
        paths = []

        first_slot = manager.assign("cleanup_0")
        first_state = manager.get(first_slot)
        first_state.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "cleanup-0",
            "reset_generation": 0,
        })
        paths.append(os.path.abspath(first_state._transaction_log_path))
        assert manager.free(first_slot) is True

        real_compact = manager._compact_transaction_archive_index
        monkeypatch.setattr(
            manager, "_compact_transaction_archive_index", lambda: False,
        )
        second_slot = manager.assign("cleanup_1")
        second_state = manager.get(second_slot)
        second_state.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "cleanup-1",
            "reset_generation": 0,
        })
        assert manager.free(second_slot) is True
        assert os.path.exists(paths[0])

        monkeypatch.setattr(
            manager, "_compact_transaction_archive_index", real_compact,
        )
        third_slot = manager.assign("cleanup_2")
        third_state = manager.get(third_slot)
        third_state.submit_command_with_ack({
            "name": "act", "args": {"index": 1}, "nonce": "cleanup-2",
            "reset_generation": 0,
        })
        assert manager.free(third_slot) is True
        assert not os.path.exists(paths[0])

    def test_story_after_the_title_confirms_gameplay(self):
        gs = GameState()
        gs.push_event({"type": "dialogue", "text": "Before the menu."})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        assert gs._title_hold is True

        # A programmatic load can restore story without clearing store.main_menu.
        gs.push_event({"type": "dialogue", "character": "Alex", "text": "What do you do?",
                       "main_menu_context": False})
        state = gs.get_state()

        assert state["status"] == "running"
        assert gs._title_hold is False
        assert state["context"]["context"] == "in_game"
        assert state["context"]["inferred"] == "gameplay_confirmed"
        assert [row["type"] for row in state["transcript"]][-2:] == ["gameplay_confirmed", "dialogue"]

    def test_request_after_the_title_confirms_gameplay(self):
        gs = GameState()
        gs.push_event({"type": "dialogue", "text": "Loaded dialogue."})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})

        gs.set_pending_request({"type": "choice_request", "id": "loaded-choice",
                                "choices": ["Enter", "Leave"], "main_menu_context": False})
        state = gs.get_state()

        assert state["status"] == "waiting_for_input"
        assert gs._title_hold is False
        assert state["context"]["inferred"] == "gameplay_confirmed"

    def test_a_title_side_request_keeps_the_title_hold(self):
        gs = GameState()
        gs.push_event({"type": "dialogue", "text": "The ending."})
        gs.push_event({"type": "left_to_title"})

        gs.set_pending_request({"type": "choice_request", "id": "menu-choice",
                                "choices": ["New Game", "Quit"], "main_menu_context": True})

        assert gs._title_hold is True
        assert gs.get_state()["gameplay_seen"] is False

    def test_command_nonce_not_recorded_when_queue_full(self):
        """A full queue is a retryable failure — the nonce must NOT be
        remembered, so a later retry can still enqueue once the shim drains."""
        gs = GameState()
        for i in range(gs._MAX_PENDING_COMMANDS):
            gs.submit_command({"name": f"cmd{i}"})
        ok, msg = gs.submit_command({"name": "save", "nonce": "Nfull"})
        assert ok is False and "queue is full" in msg
        # Drain one slot, then retry with the same nonce — it must enqueue now.
        command = gs.consume_command()
        gs.push_event(dict(type="command_result", command=command["name"],
                           nonce=command["nonce"], success=True))
        ok2, _ = gs.submit_command({"name": "save", "nonce": "Nfull"})
        assert ok2 is True

    # -- flush re-queue on transient write failure --

    def _install_failing_log_file(self, gs, fail_times):
        """Point gs at a fake log file whose write() raises fail_times, then
        succeeds.  Returns the fake so the test can read what landed."""
        class FailingFile:
            def __init__(self):
                self.remaining_failures = fail_times
                self.written = []

            def write(self, line):
                if self.remaining_failures > 0:
                    self.remaining_failures -= 1
                    raise IOError("simulated transient disk failure")
                self.written.append(line)

            def flush(self):
                pass

            def tell(self):
                return 0

            def close(self):
                pass

        fake = FailingFile()
        gs._open_log = lambda: setattr(gs, "_log_file", fake)  # type: ignore
        return fake

    def test_flush_requeues_unwritten_lines_in_order(self):
        gs = GameState()
        fake = self._install_failing_log_file(gs, fail_times=1)
        gs._log_buffer = ["line1\n", "line2\n"]
        # First write raises -> nothing written; both lines survive in order.
        gs._flush_log()
        assert fake.written == []
        assert gs._log_buffer == ["line1\n", "line2\n"]
        # Next flush succeeds -> lines land in original order, buffer drains.
        gs._flush_log()
        assert fake.written == ["line1\n", "line2\n"]
        assert gs._log_buffer == []

    def test_flush_caps_buffer_when_file_keeps_failing(self):
        gs = GameState()
        gs._MAX_LOG_BUFFER = 3  # shrink the cap for the test
        self._install_failing_log_file(gs, fail_times=10 ** 9)  # always fails
        gs._log_buffer = ["l1\n", "l2\n", "l3\n", "l4\n", "l5\n"]
        gs._flush_log()
        # Bounded: oldest dropped down to the cap, newest kept, noted once.
        assert gs._log_buffer == ["l3\n", "l4\n", "l5\n"]
        assert gs._log_buffer_overflow_noted is True
        # Reset clears both the buffer and the one-shot overflow latch.
        gs.reset()
        assert gs._log_buffer == []
        assert gs._log_buffer_overflow_noted is False

    def test_new_request_supersedes_unconsumed_input_visibly(self):
        """Accepted input replaced before native confirmation remains observable."""
        gs = GameState()
        gs.set_pending_request({"type": "input_request", "id": "req-1", "prompt": "Name?"})
        ok, _ = gs.submit_action({"type": "input", "request_id": "req-1", "text": "Alex",
                                 "instance_id": gs.instance_id,
                                 "reset_generation": gs.reset_generation})
        assert ok is True
        assert gs.pending_action is not None
        gs.set_pending_request({"type": "choice_request", "id": "req-2", "choices": ["Stay"]})
        assert gs.pending_action is None
        assert gs.get_input_result("req-1")["status"] == "superseded"
        assert gs.get_input_result("req-1")["reason"] == "request_replaced"
        superseded = [e for e in gs.transcript if e.get("type") == "action_superseded"]
        assert len(superseded) == 1
        assert superseded[0]["request_id"] == "req-1"
        assert superseded[0]["new_request_id"] == "req-2"

    def test_enrichment_update_does_not_drop_pending_input_lease(self):
        gs = GameState()
        gs.set_pending_request({"type": "input_request", "id": "req-1", "prompt": "Name?"})
        ok, message = gs.submit_action({"type": "input", "request_id": "req-1", "text": "Alex",
                                       "instance_id": gs.instance_id,
                                       "reset_generation": gs.reset_generation})
        assert ok is True, message
        original = gs.consume_action("req-1")
        gs.set_pending_request({"type": "input_request", "id": "req-1", "prompt": "Name?",
                                "default": "Alex", "length": 20})
        assert gs.consume_action("req-1") == original
        assert gs.get_input_result("req-1")["status"] == "pending"
        assert not [e for e in gs.transcript if e.get("type") == "action_superseded"]

    def test_exit_cancels_queued_act_with_the_process_outcome(self):
        gs = GameState()
        gs.set_pending_request({"type": "choice_request", "id": "p", "choices": ["Go"]})
        ok, message, _ = gs.submit_command_with_ack({
            "name": "act", "nonce": "queued", "reset_generation": gs.reset_generation,
            "args": {"index": 1}})
        assert ok, message
        gs.push_event({"type": "process_gone", "reason": "process_exit_unreported"})
        outcome = gs.get_action_transaction("queued")
        assert outcome["transaction_state"] == "failed"
        assert "game exited" in outcome["error"]
        assert gs.consume_command() is None

    def test_new_menu_cancels_queued_choice_without_destructive_action_poll(self):
        gs = GameState()
        gs.set_pending_request({"type": "choice_request", "id": "old", "choices": ["Go"]})
        ok, message, _ = gs.submit_command_with_ack({
            "name": "act", "nonce": "old-choice", "reset_generation": gs.reset_generation,
            "args": {"index": 1}})
        assert ok is True, message
        gs.set_pending_request({"type": "choice_request", "id": "new", "choices": ["Stay"]})
        assert gs.consume_action("old") is None
        assert gs.consume_command() is None
        outcome = gs.get_action_transaction("old-choice")
        assert outcome["transaction_state"] == "failed"
        assert outcome["reason"] == "admission_revoked_before_dispatch"
        assert gs.pending_request["id"] == "new"

    def test_resubmitting_consumed_request_is_idempotent(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "input_request",
            "id": "name-1",
            "prompt": "What is your name?",
        })
        ok, _ = gs.submit_action({
            "type": "input",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
            "request_id": "name-1",
            "text": "Alex",
        })
        assert ok is True
        assert gs.consume_action(request_id="name-1") is not None

        ok, msg = gs.submit_action({
            "type": "input",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
            "request_id": "name-1",
            "text": "Alex",
        })

        assert ok is True
        assert msg == "Input already accepted; observe its native outcome."

        ok, msg = gs.submit_action({
            "type": "input",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
            "request_id": "name-1",
            "text": "Morgan",
        })
        assert ok is False
        assert "another submitted value" in msg

    def test_action_poll_never_consumes_injected_non_input_delivery(self):
        gs = GameState()
        gs.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go"]})
        # Defensive boundary: an unsupported in-memory payload cannot resolve
        # the live menu, even if an internal producer were accidentally added.
        action = {"type": "act", "request_id": "menu", "index": 1}
        gs.pending_action = action
        assert gs.consume_action("menu") is None
        assert gs.consume_action() is None
        assert gs.pending_action is action
        assert gs.pending_request["id"] == "menu"
        assert gs.requests_by_id["menu"]["resolution"] is None

    def test_enriched_choice_id_legacy_retry_never_resolves_request(self):
        gs = GameState()
        gs.set_pending_request({"type": "choice_request", "id": "route-1",
                                "choices": [{"id": "stay", "label": "Stay"},
                                            {"id": "leave", "label": "Leave"}]})
        action = {"type": "act", "request_id": "route-1", "index": "leave"}
        for _ in range(2):
            ok, message = gs.submit_action(dict(action))
            assert ok is False and "nonce-bound act command" in message
            assert gs.consume_action(request_id="route-1") is None
            assert gs.pending_action is None
            assert gs.pending_request["id"] == "route-1"
            assert gs.requests_by_id["route-1"]["resolution"] is None
        # Native completion still resolves the menu, but does not turn a
        # later unsupported legacy POST into a successful acknowledgement.
        gs.push_event({"type": "choice_resolved", "request_id": "route-1", "index": 2})
        assert gs.pending_request is None
        assert gs.submit_action(dict(action))[0] is False


class TestOffLockLogWriter:
    """The JSONL flush must run OUTSIDE the state lock so a stalled disk /
    AV scan can't block command traffic (the act-stall saturation root
    cause).  Ordering + seq numbering must still be preserved."""

    def test_push_event_seq_ordering_under_concurrency(self, tmp_path, monkeypatch):
        import threading

        monkeypatch.chdir(tmp_path)
        gs = GameState()

        n_threads = 8
        per_thread = 50
        barrier = threading.Barrier(n_threads)

        def worker(tid):
            barrier.wait()
            for i in range(per_thread):
                gs.push_event({"type": "dialogue",
                               "text": "t{}-{}".format(tid, i)})

        threads = [threading.Thread(target=worker, args=(t,))
                   for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        total = n_threads * per_thread
        # Counter + in-memory seqs: unique and contiguous 1..N.
        assert gs.event_counter == total
        seqs = [e["_seq"] for e in gs.transcript]
        assert seqs == list(range(1, total + 1))

        # On-disk order matches seq order (FIFO drain under the write lock).
        logs = list((tmp_path / "bridge" / "logs").glob("playthrough_*.jsonl"))
        assert logs, "playthrough JSONL should exist"
        lines = [json.loads(l) for l in
                 logs[0].read_text(encoding="utf-8").splitlines()]
        file_seqs = [e["_seq"] for e in lines if "_seq" in e]
        assert file_seqs == sorted(file_seqs)
        assert file_seqs == list(range(1, total + 1))

    def test_slow_log_write_does_not_hold_state_lock(self):
        import threading
        import time

        gs = GameState()

        write_started = threading.Event()

        class _SlowFile:
            def __init__(self):
                self.lines = []

            def write(self, s):
                write_started.set()
                time.sleep(1.0)  # simulate a stalled disk / AV scan
                self.lines.append(s)

            def flush(self):
                pass

            def tell(self):
                return 0

            def close(self):
                pass

        # Pre-open a slow log file so _open_log() no-ops and the slow write
        # runs inside _flush_log (with the state lock released).
        gs._log_file = _SlowFile()

        def pusher():
            gs.push_event({"type": "dialogue", "text": "slow"})

        t = threading.Thread(target=pusher)
        t.start()

        # Wait until the (slow) write is in progress, then time a state read.
        assert write_started.wait(timeout=2.0)
        start = time.perf_counter()
        state = gs.get_state(since=0)
        elapsed = time.perf_counter() - start

        # The read must NOT be blocked by the 1.0s write.
        assert elapsed < 0.3, (
            "get_state blocked for {:.3f}s — state lock held during file write"
            .format(elapsed))
        assert state is not None
        t.join()

    def test_reset_during_flush_does_not_write_after_close(
            self, tmp_path, monkeypatch):
        """reset() must take _log_write_lock before _lock so it can't close
        the log out from under an in-flight off-lock flush (write-after-close
        would swallow the diagnostic line).  Lock order: _log_write_lock ->
        _lock everywhere, matching _flush_log."""
        import threading
        import time

        monkeypatch.chdir(tmp_path)
        gs = GameState()

        write_started = threading.Event()
        write_after_close = []

        class _SlowFile:
            def __init__(self):
                self.lines = []
                self.closed = False

            def write(self, s):
                write_started.set()
                time.sleep(0.5)  # simulate a stalled disk / AV scan
                if self.closed:
                    write_after_close.append(s)
                self.lines.append(s)

            def flush(self):
                pass

            def tell(self):
                return 0

            def close(self):
                self.closed = True

        stub = _SlowFile()
        gs._log_file = stub
        # Queue a line so the flush actually performs a (slow) write.
        gs._log_buffer.append('{"queued": 1}\n')

        errors = []

        def flusher():
            try:
                gs._flush_log()
            except Exception as e:  # pragma: no cover - failure path
                errors.append(("flush", e))

        def resetter():
            try:
                gs.reset()
            except Exception as e:  # pragma: no cover - failure path
                errors.append(("reset", e))

        ft = threading.Thread(target=flusher)
        ft.start()

        # Once the slow write is in progress, reset concurrently.  With the
        # fix, reset blocks on _log_write_lock until the flush completes.
        assert write_started.wait(timeout=2.0)
        rt = threading.Thread(target=resetter)
        rt.start()

        ft.join(timeout=5.0)
        rt.join(timeout=5.0)
        assert not ft.is_alive() and not rt.is_alive(), "threads deadlocked"

        assert not errors, "flush/reset raised: {}".format(errors)
        assert not write_after_close, (
            "reset closed the log during an active flush — wrote after close")
        assert stub.closed, "reset should have closed the old log handle"
        assert stub.lines == ['{"queued": 1}\n']

        # Writer remains usable after reset: push_event -> flush lands in a
        # fresh real log file.
        gs.push_event({"type": "dialogue", "text": "after-reset"})
        logs = list((tmp_path / "bridge" / "logs").glob("playthrough_*.jsonl"))
        assert logs, "a fresh playthrough JSONL should exist after reset"
        content = "\n".join(p.read_text(encoding="utf-8") for p in logs)
        assert "after-reset" in content


class TestModalOverlaySurfaceSignatures:
    """A modal panel opening or closing is a surface change in itself.

    The panel owns the whole actionable surface, so a queued act must be
    cancelled and a transaction must not settle against a screen whose
    controls only *look* the same because the panel's own buttons happen to
    project identically to the scene's.
    """

    _CONTROLS = {
        "interactions": [
            {"id": "b:1", "index": 1, "type": "button",
             "display_label": "CLOSE"},
        ],
        "screen_buttons": [{"label": "CLOSE", "index": 1}],
        "choices": [],
    }

    def test_declared_modal_changes_the_action_screen_signature(self):
        gs = GameState()
        scene = dict(self._CONTROLS)
        panel = dict(self._CONTROLS, modal_overlay_screens=["evidence_screen"])

        assert gs._action_screen_signature(scene) != (
            gs._action_screen_signature(panel)
        )
        assert gs._actionable_screen_signature(scene) != (
            gs._actionable_screen_signature(panel)
        )
        assert "evidence_screen" in gs._action_screen_signature(panel)

    def test_absent_declaration_leaves_the_signature_untouched(self):
        """Every unmodified game keeps byte-identical signatures."""
        gs = GameState()
        scene = dict(self._CONTROLS)

        assert "modal_overlay_screens" not in gs._action_screen_signature(
            scene)
        assert "modal_overlay_screens" not in gs._actionable_screen_signature(
            scene)
        # An empty list is a declaration of nothing, not of a modal panel.
        assert gs._action_screen_signature(
            dict(scene, modal_overlay_screens=[])
        ) == gs._action_screen_signature(scene)

    def test_same_panel_reopened_keeps_one_signature(self):
        gs = GameState()
        first = dict(self._CONTROLS, modal_overlay_screens=["evidence_screen"])
        again = dict(
            self._CONTROLS,
            modal_overlay_screens=["evidence_screen", "evidence_screen"],
        )

        assert gs._action_screen_signature(first) == (
            gs._action_screen_signature(again)
        )


def test_anomaly_latch_records_when_it_was_set():
    """Consumers need to tell a fresh crash from an old one.

    The latch outlives the condition it describes until a later story
    event resolves it; the stamp is what identifies one occurrence.
    """
    import time

    from vnflight.bridge import GameState

    gs = GameState()
    before = time.time()
    event = {
        "type": "anomaly",
        "kind": "renpy_exception",
        "details": {"message": "boom"},
    }
    gs.push_event(event)

    assert gs.anomaly_flag["kind"] == "renpy_exception"
    assert before <= gs.anomaly_flag["_latched_at"] <= time.time()
    # The stored event is a copy: the caller's dict is not stamped.
    assert "_latched_at" not in event


def test_anomaly_latch_resolves_on_story_progress_only():
    """The latch is current until the script demonstrably runs again.

    Scrapes do not count: the exception screen itself is scraped, so
    screen_content/screen_text after the anomaly say nothing about
    recovery. A say statement or a menu does.
    """
    from vnflight.bridge import GameState

    gs = GameState()
    gs.push_event({"type": "anomaly", "kind": "renpy_exception",
                   "details": {"message": "boom"}})
    latched_seq = gs.anomaly_flag["_seq"]
    assert gs.anomaly_flag["_latched_seq"] == latched_seq

    gs.push_event({"type": "screen_content", "screens": []})
    gs.push_event({"type": "screen_text", "texts": ["traceback"]})
    gs.push_event({"type": "stats_update", "stats": {"hp": 1}})
    assert "_resolved_at" not in gs.anomaly_flag

    gs.push_event({"type": "dialogue", "who": "A", "what": "hello"})
    assert gs.anomaly_flag["_resolved_by"] == "dialogue"
    assert gs.anomaly_flag["_resolved_seq"] > latched_seq
    # The resolved record is still exposed, so diagnostics keep it.
    assert gs.anomaly_flag["kind"] == "renpy_exception"

    # A fresh anomaly replaces the resolved one and is current again.
    gs.push_event({"type": "anomaly", "kind": "duplicate_buttons",
                   "details": {"message": "menu"}})
    assert "_resolved_at" not in gs.anomaly_flag
    gs.push_event({"type": "choice_request", "request_id": "1",
                   "choices": ["a"]})
    assert gs.anomaly_flag["_resolved_by"] == "choice_request"

    # A real menu/input request arrives through set_pending_request (the
    # /request route), never through push_event: it must resolve too.
    gs.push_event({"type": "anomaly", "kind": "renpy_exception",
                   "details": {"message": "menu-recovery"}})
    assert "_resolved_at" not in gs.anomaly_flag
    assert gs.set_pending_request({"id": "m-1", "type": "choice_request",
                                   "choices": ["go"]}) is not False
    assert gs.anomaly_flag["_resolved_by"] == "choice_request"
    # An enrichment of the SAME request is not new progress.
    gs.push_event({"type": "anomaly", "kind": "renpy_exception",
                   "details": {"message": "during-menu"}})
    gs.set_pending_request({"id": "m-1", "type": "choice_request",
                            "choices": ["go", "stay"]})
    assert "_resolved_at" not in gs.anomaly_flag
    gs.set_pending_request({"id": "m-2", "type": "input_request"})
    assert gs.anomaly_flag["_resolved_by"] == "input_request"

    # Lifecycle boundaries resolve too, even though the bridge handles
    # them in its own arms of the event-type chain.
    for lifecycle in ("game_resumed", "game_started", "left_to_title", "process_exiting"):
        gs.push_event({"type": "anomaly", "kind": "renpy_exception",
                       "details": {"message": "again"}})
        assert "_resolved_at" not in gs.anomaly_flag
        gs.push_event({"type": lifecycle})
        assert gs.anomaly_flag["_resolved_by"] == lifecycle, lifecycle


# -- story-entry button retires the menu it interrupted (rw70 stale render) --

_STATION_MENU = {
    "type": "choice_request",
    "id": "station1",
    "choices": [
        "Nell, the painter.", "Rohan, the glazier.", "June, the tailor.",
        "Owen, the porter.", "Avery, the potter.",
        "Silas, the station attendant.", "Nadia, the printer.",
        "I\u2019m here to collect a parcel.",
    ],
}
_TRAVEL_LABEL = "\u2192 [map: Bracken \u2014 2h15m, food, work, water]"


def _accept_and_dispatch_travel(gs, nonce="act-travel", **overrides):
    """Accept a map-travel act against the current pending menu and hand it
    to the shim, the way handle_act does (submit_command_with_ack + poll)."""
    command = {
        "name": "act",
        "args": {"label": _TRAVEL_LABEL},
        "nonce": nonce,
        "reset_generation": gs.reset_generation,
    }
    ok, message, _ack = gs.submit_command_with_ack(command)
    assert ok is True, message
    assert gs.consume_command() == bound_act_command(gs, command)
    result = {
        "type": "command_result",
        "command": "act",
        "nonce": nonce,
        "success": True,
        "resolved_as": "button",
        "interaction_type": "other",
        "screen": "map_display",
        "label": _TRAVEL_LABEL,
        "wait_after_action": True,
        "story_entry": True,
    }
    result.update(overrides)
    return result


def test_story_entry_button_retires_the_menu_it_interrupted():
    """Map travel interrupts a menu without sending choice_resolved.
    Even before the location update and arrival narration, state() must
    stop offering the station menu."""
    from vnflight.bridge import GameState

    gs = GameState()
    gs.push_event({"type": "game_started", "game_name": "rw"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.set_pending_request(dict(_STATION_MENU))
    assert gs.status == "waiting_for_input"

    original_decision = gs.get_state()["decision"]
    result = _accept_and_dispatch_travel(gs)
    gs.push_event(result)

    # Retired on the applied result, before any stats/narration lands.
    assert gs.get_pending_request() is None
    assert gs.get_state()["pending_request"] is None
    assert gs.status == "running"
    assert gs.get_action_transaction("act-travel")["transaction_state"] == "applied"

    gs.push_event({"type": "stats_update",
                   "changed": {"location": "Bracken", "pc_area": "bracken"}})
    gs.push_event({"type": "narration",
                   "text": "The last train pulls away from the platform "
                           "while the ticket clerk locks the booth."})
    assert gs.get_state()["pending_request"] is None

    # The successor (Bracken) menu registers normally.
    gs.set_pending_request({"type": "choice_request", "id": "bracken-01",
                            "choices": ["A station guard."]})
    assert gs.get_pending_request()["id"] == "bracken-01"
    assert gs.status == "waiting_for_input"

    # A late act against the dead menu is refused, not phantom-accepted.
    ok, message, outcome = gs.submit_command_with_ack({
        "name": "act", "nonce": "late-old-menu", "reset_generation": gs.reset_generation,
        "args": {"index": 1, "decision": original_decision}})
    assert ok is False
    assert outcome["reason"] == "timeline_superseded"
    assert gs.get_pending_request()["id"] == "bracken-01"


@pytest.mark.parametrize("handoff", ["none", "alias", "successor", "alias_then_successor", "early_successor"])
def test_story_entry_retires_timed_controls_and_prevents_reopening(tmp_path, handoff):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        gs.push_event(dict(type="context", context="in_game"))
        button = dict(id="timer", screen="_timed_choice", label="Expire", actions=["ReleaseTimer"])
        rows = [dict(id="1", index=1, choice_index=1, display_label="East", type="choice", source="choice"),
                dict(id="timer", index=2, screen="_timed_choice", display_label="Expire",
                     source="button", type="other", action_names=["ReleaseTimer"])]
        owner = dict(interaction_owner="3:1", timeline_serial=3)
        request = dict(type="choice_request", id="A", interactions=rows, choices=["East"], **owner)
        frame = dict(type="game_state", choice_request_id="A", interactions=rows, choices=["East"],
                     screen_buttons=[button], timed_choice=dict(id="old", held=True, mode="auto"), **owner)
        if handoff == "early_successor":
            gs.push_event(dict(frame, choice_request_id=None, choices=[], interactions=rows[1:]))
        gs.set_pending_request(request)
        if handoff != "early_successor":
            gs.push_event(dict(frame))
        assert gs.get_state()["game_state"]["timed_choice"]["held"]
        result = _accept_and_dispatch_travel(gs)
        if handoff.startswith("alias"):
            gs.set_pending_request(dict(request, id="alias", logical_request_id="A", reissued_from_request_id="A"))
            frame["choice_request_id"] = "alias"
            gs.push_event(dict(frame))
        if handoff.endswith("successor"):
            gs.set_pending_request(dict(type="choice_request", id="B", choices=["North", "South"]))
        gs.push_event(result)
        for event in (None, dict(type="choice_withdrawn", request_id="A"), frame):
            if event:
                gs.push_event(dict(event))
            current = gs.get_state()["game_state"]
            assert not current.get("timed_choice")
            assert not current["interactions"] and not current["screen_buttons"]
        for late in (request, dict(request, id="C", logical_request_id="A", reissued_from_request_id="A")):
            gs.set_pending_request(late)
            if handoff.endswith("successor"):
                assert gs.get_pending_request()["id"] == "B" and gs.status == "waiting_for_input"
            else:
                assert gs.get_pending_request() is None
    finally:
        gs._close_log()


@pytest.mark.parametrize("shown", [1, 2, 3])
def test_story_entry_with_early_timer_from_any_retired_binding(tmp_path, shown):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        gs.push_event(dict(type="context", context="in_game"))
        owner = dict(interaction_owner="3:1", timeline_serial=3)
        timer = dict(id="timer", screen="_timed_choice", display_label="Expire",
                     source="button", type="other", action_names=["ReleaseTimer"])
        gs.push_event(dict(type="game_state", interactions=[dict(timer, binding_revision=shown)],
                           timed_choice=dict(id="early", held=True), **owner))
        request = dict(type="choice_request", id="A", choices=["East", "West"],
                       interactions=[dict(timer, binding_revision=1)], **owner)
        gs.set_pending_request(request)
        result = _accept_and_dispatch_travel(gs)
        gs.set_pending_request(dict(request, id="B", logical_request_id="A", reissued_from_request_id="A",
                                    interactions=[dict(timer, binding_revision=2)]))
        gs.push_event(result)
        assert gs.get_pending_request() is None
        current = gs.get_state()["game_state"]
        assert bool(current.get("timed_choice")) == bool(current.get("interactions")) == (shown == 3)
    finally:
        gs._close_log()


@pytest.mark.parametrize("late_receipt", [False, True])
def test_original_ending_can_find_a_menu_only_published_under_its_alias(tmp_path, late_receipt):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        gs.set_pending_request(dict(type="choice_request", id="B", choices=["East", "West"],
                                    logical_request_id="A", reissued_from_request_id="A"))
        if late_receipt:
            gs.set_pending_request(dict(type="choice_request", id="C", choices=["North", "South"]))
        gs.push_event(dict(type="choice_withdrawn", request_id="A"))
        gs.set_pending_request(dict(type="choice_request", id="A", choices=["East", "West"]))
        assert (gs.get_pending_request() or {}).get("id") == ("C" if late_receipt else None)
    finally:
        gs._close_log()


@pytest.mark.parametrize("first_seen", ["original", "alias"])
@pytest.mark.parametrize("ending", ["travel", "choice_resolved", "choice_withdrawn"])
@pytest.mark.parametrize("late_receipt", [False, True])
def test_resync_cannot_reopen_a_resolved_menu_even_when_original_never_arrived(
        tmp_path, first_seen, ending, late_receipt):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        gs.push_event(dict(type="context", context="in_game"))
        original = dict(type="choice_request", id="A", choices=["East", "West"])
        alias = dict(original, id="B", logical_request_id="A", reissue_root_request_id="A",
                     reissued_from_request_id="A")
        if first_seen == "original":
            gs.set_pending_request(dict(original))
        gs.set_pending_request(dict(alias))
        assert gs.get_pending_request()["id"] == "B"
        result = (_accept_and_dispatch_travel(gs) if ending == "travel" else
                  dict(type=ending, request_id="B", logical_request_id="A"))
        if not late_receipt:
            gs.push_event(result)
        gs.set_pending_request(dict(type="choice_request", id="C", choices=["North", "South"]))
        if late_receipt:
            gs.push_event(result)
        for late in (dict(alias, id="D", reissued_from_request_id="B"), original):
            gs.set_pending_request(late)
            assert gs.get_pending_request()["id"] == "C"
    finally:
        gs._close_log()


def _menu_with_timer(rid):
    timer = dict(id="timer", screen="_timed_choice", display_label="Expire",
                 source="button", type="other", action_names=["ReleaseTimer"])
    common = dict(interaction_owner="3:1", timeline_serial=3, interactions=[timer], choices=["East", "West"])
    return (dict(common, type="choice_request", id=rid),
            dict(common, type="game_state", choice_request_id=rid, timed_choice=dict(id="old", held=True),
                 screen_buttons=[dict(screen="_timed_choice", actions=["ReleaseTimer"])]))


@pytest.mark.parametrize("event", ["choice_resolved", "choice_withdrawn"])
@pytest.mark.parametrize("publication", ["ordinary", "early", "alias", "delayed_frame"])
def test_predecessor_ending_cannot_revoke_the_next_numbered_act(tmp_path, event, publication):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        old, frame = _menu_with_timer("old")
        if publication == "early":
            gs.push_event(dict(frame, choice_request_id=None))
        if publication in ("alias", "delayed_frame"):
            old = dict(old, id="alias", logical_request_id="old", reissued_from_request_id="old")
        gs.set_pending_request(old)
        if publication in ("ordinary", "alias"):
            gs.push_event(frame)
        gs.set_pending_request(dict(type="choice_request", id="next", choices=["North", "South"]))
        if publication == "delayed_frame":
            gs.push_event(frame)
        ok, message, _ = gs.submit_command_with_ack(dict(
            name="act", nonce="north", reset_generation=gs.reset_generation,
            args=dict(index=1, decision=gs.get_state()["decision"])))
        assert ok, message
        gs.push_event(dict(type=event, request_id="old"))
        command = gs.consume_command()
        assert command and command["nonce"] == "north", gs.get_action_transaction("north")
        assert not gs.get_state()["game_state"].get("timed_choice")
    finally:
        gs._close_log()


@pytest.mark.parametrize("frame_first", [False, True])
def test_late_alias_of_an_ended_choice_retires_its_frame(tmp_path, frame_first):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        original, _ = _menu_with_timer("A")
        alias, frame = _menu_with_timer("C")
        gs.set_pending_request(original)
        gs.push_event(dict(type="choice_resolved", request_id="A"))
        if frame_first:
            gs.push_event(frame)
        gs.set_pending_request(dict(alias, logical_request_id="A"))
        if not frame_first:
            gs.push_event(frame)
        current = gs.get_state()["game_state"]
        assert not current.get("timed_choice")
        assert not current["interactions"] and not current["screen_buttons"]
        assert gs.get_pending_request() is None
    finally:
        gs._close_log()


def test_enrichment_without_a_timer_does_not_forget_the_early_binding(tmp_path):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.push_event(dict(type="game_started"))
        request, frame = _menu_with_timer("A")
        gs.push_event(dict(frame, choice_request_id=None))
        gs.set_pending_request(request)
        gs.set_pending_request(dict(request, interactions=[]))
        gs.push_event(dict(type="choice_withdrawn", request_id="A"))
        assert not gs.get_state()["game_state"].get("timed_choice")
    finally:
        gs._close_log()


def test_exit_during_acceptance_reports_the_exit_before_the_surface_change(tmp_path, monkeypatch):
    gs = GameState(storage_dir=str(tmp_path))
    try:
        gs.set_pending_request(dict(type="choice_request", id="A", choices=["East"]))
        persist = gs._persist_transaction

        def exit_while_persisting(record):
            saved = persist(record)
            gs.push_event(dict(type="process_gone", reason="process_exit_unreported"))
            return saved

        monkeypatch.setattr(gs, "_persist_transaction", exit_while_persisting)
        ok, message, _ = gs.submit_command_with_ack(dict(
            name="act", nonce="exit", reset_generation=gs.reset_generation, args=dict(index=1)))
        assert not ok and "game exited" in message, message
        assert gs.consume_command() is None
    finally:
        gs._close_log()


def test_story_entry_retire_keeps_a_request_newer_than_the_act():
    """The request the shim registered AFTER the act was accepted is the
    live one; retiring is keyed on the id captured at acceptance."""
    from vnflight.bridge import GameState

    gs = GameState()
    gs.push_event({"type": "game_started", "game_name": "rw"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.set_pending_request(dict(_STATION_MENU))

    result = _accept_and_dispatch_travel(gs)
    gs.set_pending_request({"type": "choice_request", "id": "newer-01",
                            "choices": ["Stay", "Go"]})
    gs.push_event(result)

    assert gs.get_pending_request()["id"] == "newer-01"
    assert gs.status == "waiting_for_input"


def test_only_a_story_entry_button_retires_the_pending_menu():
    """A screen-only button (a panel toggle that merely rebuilds the UI) and
    a choice resolution leave the pending request to the existing paths."""
    from vnflight.bridge import GameState

    def fresh():
        gs = GameState()
        gs.push_event({"type": "game_started", "game_name": "rw"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.set_pending_request(dict(_STATION_MENU))
        return gs

    # One act per GameState: the bridge refuses a second act while the first
    # transaction is still in flight.
    gs = fresh()
    panel = _accept_and_dispatch_travel(
        gs, nonce="act-panel", story_entry=False, screen="quick_menu",
        label="Character")
    gs.push_event(panel)
    assert gs.get_pending_request()["id"] == "station1"

    gs = fresh()
    choice = _accept_and_dispatch_travel(
        gs, nonce="act-choice", resolved_as="choice", story_entry=True,
        screen=None, label="Nell, the painter.")
    gs.push_event(choice)
    assert gs.get_pending_request()["id"] == "station1"
