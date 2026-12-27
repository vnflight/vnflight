"""Tests for vnflight.bridge — slot manager, watchdog, and progress freezing."""

import os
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


def _play_to_menu(gs):
    """Drive a GameState through gameplay and back to the main menu."""
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.push_event({"type": "narration", "text": "Once upon a time..."})
    gs.push_event({"type": "context", "context": "main_menu"})


def _play_with_stats(gs, stats=None, inventory=None):
    """Drive a live playthrough that scrapes real stats/inventory."""
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.push_event({"type": "narration", "text": "Once upon a time..."})
    gs.push_event({
        "type": "game_state",
        "stats": stats if stats is not None else {"aria_integrity": 42,
                                                  "evidence": 7},
        "inventory": (inventory if inventory is not None
                      else [{"name": "CONVERGENCE.DAT"}]),
        "screen_buttons": [{"label": "Continue"}],
    })


_MENU_SCRAPE = {
    "type": "game_state",
    # Post-menu scrape: Ren'Py reset the store, so these are GAME DEFAULTS.
    "stats": {"aria_integrity": 100, "evidence": 0},
    "inventory": [],
    "screen_buttons": [{"label": "Start"}, {"label": "Load"}, {"label": "Quit"}],
    "interactions": [{"label": "Start"}],
}


class TestPostTerminalProgressFreeze:
    """Once the playthrough-terminal state latches, the game has returned to
    the main menu and Ren'Py has reset its store — later scrapes report game
    DEFAULTS.  Serving those as "final stats" made two playthrough agents file
    false story-continuity bugs ("unearned reset"), so stats/inventory freeze
    at the last pre-terminal snapshot until a new run un-latches the flag."""

    def test_stats_frozen_after_menu_return_latch(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        assert gs._title_hold is True

        gs.push_event(dict(_MENU_SCRAPE))

        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 42, "evidence": 7}
        assert served["inventory"] == [{"name": "CONVERGENCE.DAT"}]
        assert served["progress_frozen"] is True

    def test_stats_sampling_time_is_frozen_with_progress(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 42},
            "inventory": [],
            "_stats_ts": 100.0,
        })
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        menu = dict(_MENU_SCRAPE)
        menu["_stats_ts"] = 200.0
        gs.push_event(menu)

        served = gs.get_game_state()
        assert served["stats"] == {"aria_integrity": 42}
        assert served["_stats_ts"] == 100.0

    def test_frozen_state_does_not_mutate_stored_event(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))

        gs.get_state()
        # The raw event keeps the honest live scrape (JSONL log parity).
        assert gs.current_game_state["stats"] == {"aria_integrity": 100,
                                                  "evidence": 0}
        assert "progress_frozen" not in gs.current_game_state

    def test_ui_surface_stays_live_after_terminal(self):
        # Only the VALUES freeze: the menu must stay navigable after an ending
        # (return_to_menu deliberately keeps the slot alive).
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))

        served = gs.get_state()["game_state"]
        assert [b["label"] for b in served["screen_buttons"]] == [
            "Start", "Load", "Quit"]
        assert served["interactions"] == [{"label": "Start"}]

    def test_menu_scrape_before_context_latch_does_not_poison_snapshot(self):
        # The shim pushes screen_content immediately before game_state, while
        # the context event that latches the terminal is rate-limited (<=0.5s
        # later).  A defaults scrape that beats the latch must not be captured.
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "screen_content", "texts": [],
                       "screens": ["main_menu"], "main_menu": True})
        gs.push_event(dict(_MENU_SCRAPE))
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})

        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 42, "evidence": 7}
        assert served["progress_frozen"] is True

    def test_get_game_state_accessor_serves_frozen(self):
        # GET /game_state is a separate read path used by act/wait.
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))

        served = gs.get_game_state()
        assert served["stats"] == {"aria_integrity": 42, "evidence": 7}

    def test_unfreeze_on_new_playthrough_from_menu(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))
        assert gs.get_state()["game_state"]["progress_frozen"] is True

        # A fresh run begins from the menu -> live state resumes once
        # gameplay is confirmed (a bare in_game context is not enough).
        gs.push_event({"type": "context", "context": "in_game"})
        assert gs._title_hold is True
        gs.push_event({"type": "narration", "text": "A new run."})
        assert gs._title_hold is False
        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 100, "evidence": 0},
            "inventory": [],
        })
        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 100, "evidence": 0}
        assert "progress_frozen" not in served
        assert "game_terminal" not in served

    def test_unfreeze_only_after_game_started_confirms_gameplay(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))

        gs.push_event({"type": "game_started"})
        assert gs._title_hold is True
        assert gs.get_state().get("game_state") is None
        # Releasing the hold is what restores live values; it takes gameplay
        # evidence, not a bare in_game context.
        gs.push_event({"type": "context", "context": "in_game"})
        assert gs._title_hold is True
        gs.push_event({"type": "narration", "text": "A new run."})
        assert gs._title_hold is False
        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 100, "evidence": 0},
            "inventory": [],
        })
        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 100, "evidence": 0}
        assert "progress_frozen" not in served

    def test_unfreeze_on_load_recovery(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.submit_command({"name": "load", "nonce": "test-load", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation})
        gs.consume_command()
        gs.push_event({"type": "left_to_title"})
        assert gs._title_hold is True

        # Restored story proves the episode is live again.
        gs.push_event({"type": "dialogue", "character": "A", "text": "Back."})
        assert gs._title_hold is False
        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 88},
            "inventory": [],
        })
        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 88}
        assert "progress_frozen" not in served

    def test_reset_clears_frozen_progress(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.reset()
        assert gs._live_progress is None
        assert gs._title_hold is False

    def test_terminal_without_snapshot_serves_live_state(self):
        # No pre-terminal scrape was ever captured: behave exactly as before
        # (live game_state + the latched game_terminal flag).
        gs = GameState()
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({"type": "narration", "text": "The end."})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))

        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 100, "evidence": 0}
        assert "progress_frozen" not in served

    def test_an_adapter_ending_node_holds_nothing(self):
        # An adapter's ending is information; its epilogue stays live.
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "progress_change", "node": "ending_aurora", "game_terminal": True})
        gs.push_event({"type": "game_state", "stats": {"aria_integrity": 43, "evidence": 7}, "inventory": []})
        served = gs.get_state()["game_state"]
        assert served["stats"] == {"aria_integrity": 43, "evidence": 7}
        assert "progress_frozen" not in served

    @pytest.mark.parametrize("reason", ["load", "rollback"])
    def test_native_resume_clears_progress_terminal_latch(self, reason):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))
        assert gs.status == "running"
        assert gs.get_game_state()["progress_frozen"] is True

        gs.pending_request = {"id": "abandoned-choice"}
        gs.pending_action = {"choice": 1}
        gs.pending_commands.append({"name": "abandoned-command"})
        gs.push_event({"type": "game_resumed", "reason": reason})

        assert gs.status == "running"
        assert gs._title_hold is False
        assert gs.current_screen is None
        assert gs.current_game_state is None
        assert gs.pending_request is None
        assert gs.pending_action is None
        assert not gs.pending_commands
        assert gs.current_context["context"] == "in_game"
        assert gs.current_context["inferred"] == f"{reason}_resume"

        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 73, "evidence": 4},
            "inventory": [{"name": "restored"}],
        })
        served = gs.get_game_state()
        assert served["stats"] == {"aria_integrity": 73, "evidence": 4}
        assert served["inventory"] == [{"name": "restored"}]
        assert "progress_frozen" not in served
        assert "game_terminal" not in served


class TestMenuReturnRestartKeepsFrozenProgress:
    """Live repro (Echoes of Tomorrow, 2026-08-14): the ENDING text and the
    menu NAVIGATION block rendered correctly, but the stats footer on the same
    render read the store-RESET defaults.

    Ren'Py fires config.start_callbacks — which the shim reports as
    game_started — as part of the return-to-menu RESTART, before the menu
    context re-latches the terminal.  game_started un-latches, and it used to
    drop the frozen snapshot with it, so the re-latched terminal had nothing
    left to serve and fell back to the live (defaults) scrape."""

    def _ended_run(self):
        gs = GameState()
        _play_with_stats(gs)
        # The progress mod latches the ending node while still in-game.
        gs.push_event({"type": "progress_change", "node": "ending_on_faith",
                       "game_terminal": True})
        return gs

    def test_game_started_restart_then_menu_latch_keeps_frozen_stats(self):
        gs = self._ended_run()
        # Ren'Py restarts into the menu: start_callbacks first, menu second.
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event({"type": "screen_content", "texts": [],
                       "screens": ["menu"]})
        gs.push_event(dict(_MENU_SCRAPE))

        served = gs.get_state()["game_state"]
        assert gs._title_hold is True
        assert served["stats"] == {"aria_integrity": 42, "evidence": 7}
        assert served["inventory"] == [{"name": "CONVERGENCE.DAT"}]
        assert served["progress_frozen"] is True
        # ...while the menu stays navigable.
        assert served["interactions"] == [{"label": "Start"}]

    def test_defaults_scrape_between_restart_and_latch_is_not_captured(self):
        # Same restart, but the reset-store scrape beats the menu context
        # event (which the shim rate-limits to 0.5s).  Capture is suspended
        # from game_started until gameplay is re-confirmed.
        gs = self._ended_run()
        gs.push_event({"type": "game_started"})
        gs.push_event(dict(_MENU_SCRAPE))
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})

        served = gs.get_game_state()
        assert served["stats"] == {"aria_integrity": 42, "evidence": 7}
        assert served["progress_frozen"] is True

    def test_menu_guard_recognizes_custom_menu_before_context_event(self):
        # Echoes' main menu screen is tagged `menu`. Use the store-derived bit
        # before the shim's rate-limited context event catches up, so a reset
        # scrape is already post-terminal. The lifecycle policy remains gated
        # on end_on_menu_return.
        gs = GameState()
        gs.current_screen = {"type": "screen_content", "screens": ["menu"],
                             "main_menu": True}
        assert gs._at_menu_screen_locked() is True

    def test_in_game_generic_menu_does_not_freeze_live_progress(self):
        gs = GameState()
        _play_with_stats(gs, stats={"hp": 4})
        gs.push_event({"type": "screen_content", "screens": ["menu"],
                       "main_menu": False})
        gs.push_event({"type": "game_state", "stats": {"hp": 3},
                       "inventory": []})

        assert gs._live_progress["stats"] == {"hp": 3}

    def test_in_game_generic_menu_does_not_tag_terminal_sequence_stats(self):
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "progress_change", "node": "ending",
                       "game_terminal": True})
        gs.push_event({"type": "screen_content", "screens": ["menu"],
                       "main_menu": False})
        gs.push_event({"type": "stats_update", "changed": {"evidence": 8},
                       "previous": {"evidence": 7}})

        assert "post_terminal" not in gs.get_transcript(last_n=1)[0]

    def test_game_resumed_after_restart_serves_live_values_again(self):
        # Recovery contract (native load / rollback out of an ending) is
        # unchanged: un-latching is what restores LIVE values, and the next
        # scrape is authoritative.
        gs = self._ended_run()
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))
        assert gs.get_game_state()["progress_frozen"] is True

        gs.push_event({"type": "game_resumed", "reason": "load"})
        assert gs._title_hold is False
        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 73, "evidence": 4},
            "inventory": [{"name": "restored"}],
        })
        served = gs.get_game_state()
        assert served["stats"] == {"aria_integrity": 73, "evidence": 4}
        assert "progress_frozen" not in served
        assert "game_terminal" not in served

    def test_new_run_replaces_the_surviving_snapshot(self):
        # The snapshot outlives the latch, so pin that a genuinely new run
        # cannot serve the PREVIOUS run's values at its own ending.
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        assert gs.get_game_state()["progress_frozen"] is True

        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({"type": "narration", "text": "Again, then."})
        gs.push_event({
            "type": "game_state",
            "stats": {"aria_integrity": 9, "evidence": 2},
            "inventory": [{"name": "second run"}],
        })
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event(dict(_MENU_SCRAPE))

        served = gs.get_game_state()
        assert served["stats"] == {"aria_integrity": 9, "evidence": 2}
        assert served["inventory"] == [{"name": "second run"}]
        assert served["progress_frozen"] is True

    def test_main_menu_hides_the_frozen_pre_terminal_summary(self):
        # The frozen snapshot remains available to run-history consumers, but
        # it is historical rather than live once the main menu is visible.
        from vnflight.format import build_state_data

        gs = GameState()
        _play_with_stats(gs, stats={
            "_summary": "Location: Habitat Module | Evidence: 14 | ARIA: 59%",
            "evidence": 14,
        })
        gs.push_event({"type": "progress_change", "node": "ending_on_faith",
                       "game_terminal": True})
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event({
            "type": "game_state",
            "stats": {"_summary": "Location: Lab | Evidence: 0 | ARIA: 100%",
                      "evidence": 0},
            "inventory": [],
            "screen_buttons": [{"label": "Start"}],
        })

        data = build_state_data(gs.get_state())
        assert "_stats_summary" not in data
        assert "stats" not in data

    def test_reset_drops_the_snapshot(self):
        gs = self._ended_run()
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.reset()
        assert gs._live_progress is None
        assert gs._progress_capture_suspended is False
        assert gs._title_hold is False

    def test_post_terminal_stats_scrape_is_tagged_not_dropped(self):
        # The reset store re-emits every stat as a "change" back to default.
        # The transcript keeps the honest event; the tag lets formatters skip
        # the phantom deltas.
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        gs.push_event({"type": "stats_update",
                       "changed": {"evidence": 0},
                       "previous": {"evidence": 7}})
        gs.push_event({"type": "inventory_update", "items": []})

        tail = gs.get_transcript(last_n=2)
        assert [e["type"] for e in tail] == ["stats_update", "inventory_update"]
        assert all(e["post_terminal"] is True for e in tail)

    def test_menu_scrape_tags_reset_before_context_reports_ended(self):
        # The screen scrape can beat the rate-limited context push back to the
        # bridge. Once a terminal node and the actual title menu are both
        # visible, the reset store deltas are post-terminal even while status
        # still says running.
        gs = GameState()
        _play_with_stats(gs)
        # The return-to-title restart runs start_callbacks first.
        gs.push_event({"type": "game_started"})
        # Echoes uses a custom screen literally named ``menu``; the store
        # context that confirms main_menu can arrive after this scrape.
        gs.push_event({"type": "screen_content", "screens": ["menu"],
                       "main_menu": True,
                       "buttons": [{"label": "Start"}]})
        gs.push_event({"type": "stats_update",
                       "changed": {"evidence": 0},
                       "previous": {"evidence": 7}})

        event = gs.get_transcript(last_n=1)[0]
        assert gs.status != "ended"
        assert event["post_terminal"] is True

    def test_stats_change_during_the_ending_sequence_is_not_tagged(self):
        # Gated on status=="ended" (the menu return), not the bare terminal
        # latch, so an ending SEQUENCE that still moves stats renders them.
        gs = GameState()
        _play_with_stats(gs)
        gs.push_event({"type": "progress_change", "node": "ending_on_faith",
                       "game_terminal": True})
        gs.push_event({"type": "stats_update",
                       "changed": {"evidence": 15},
                       "previous": {"evidence": 14}})

        assert "post_terminal" not in gs.get_transcript(last_n=1)[0]


class TestSlotManager:
    """Tests for SlotManager — multi-game slot management."""

    def test_creation(self):
        sm = SlotManager(max_slots=4)
        assert sm.max_slots == 4
        assert len(sm.slots) == 0

    def test_registration_rejections_are_bounded_and_expire(self):
        sm = SlotManager()
        sm._MAX_REGISTRATION_REJECTIONS = 2
        sm.record_registration_rejection(
            "token-a", reason="mismatch", message="a",
        )
        sm.record_registration_rejection(
            "token-b", reason="mismatch", message="b",
        )
        sm.record_registration_rejection(
            "token-c", reason="mismatch", message="c",
        )
        assert sm.registration_rejection("token-a") is None
        assert sm.registration_rejection("token-b")["message"] == "b"

        token_hash = sm._token_hash("token-b")
        token_b_record = next(
            record for record in sm._registration_rejections.values()
            if record.get("_token_hash") == token_hash
        )
        token_b_record["_recorded_at"] = (
            time.monotonic() - sm._REGISTRATION_REJECTION_TTL - 1
        )
        assert sm.registration_rejection("token-b") is None

    def test_registration_rejections_are_bounded_per_token(self, monkeypatch):
        from vnflight import bridge

        # A coarse clock (Windows on Python 3.10 ticks every ~16 ms) stamps
        # all three rejections with the same time; order must still be the
        # order they were recorded in, newest first.
        monkeypatch.setattr(bridge.time, "time", lambda: 100.0)
        sm = SlotManager()
        sm._MAX_REGISTRATION_REJECTIONS_PER_TOKEN = 2
        for pid in (1, 2, 3):
            sm.record_registration_rejection(
                "shared-token",
                reason="reservation_conflict",
                message=str(pid),
                game_id="owned_game",
                game_pid=pid,
            )

        assert [
            record["message"]
            for record in sm.registration_rejections("shared-token")
        ] == ["3", "2"]

    def test_finite_rejection_promotion_preserves_launch_provenance(
            self, monkeypatch):
        from vnflight import bridge

        clock = {"now": 100.0}
        monkeypatch.setattr(bridge.time, "time", lambda: clock["now"])
        monkeypatch.setattr(bridge.time, "monotonic", lambda: clock["now"])
        sm = SlotManager()
        sm.record_registration_rejection(
            "shared-token",
            reason="reservation_conflict",
            message="reserved elsewhere",
            game_id="owned_game",
            transient=True,
            retry_mode="finite",
            retry_until=101.0,
        )

        clock["now"] = 200.0
        promoted = sm.registration_rejection("shared-token")
        assert promoted["transient"] is False
        assert promoted["rejected_at"] == 100.0
        assert promoted["promoted_at"] == 200.0
        assert next(iter(sm._registration_rejections.values()))[
            "rejected_at"
        ] == 100.0
        assert sm.registration_rejection(
            "shared-token",
            game_id="owned_game",
            launch_id="new-launch",
            launch_started_at=150.0,
        ) is None

    def test_assign_slot(self):
        sm = SlotManager()
        slot_id = sm.assign("mystic_cafe")
        assert slot_id is not None
        assert slot_id in sm.slots

    def test_assign_returns_incremental_ids(self):
        sm = SlotManager()
        id1 = sm.assign("game_a")
        id2 = sm.assign("game_b")
        assert id1 != id2
        assert isinstance(id1, int)
        assert isinstance(id2, int)

    def test_max_slots_enforced(self):
        sm = SlotManager(max_slots=2)
        sm.assign("game_a")
        sm.assign("game_b")
        result = sm.assign("game_c")
        assert result is None  # Should fail — max reached.

    def test_free_slot(self):
        sm = SlotManager()
        slot_id = sm.assign("test")
        assert slot_id in sm.slots
        sm.free(slot_id)
        assert slot_id not in sm.slots

    def test_free_opens_space(self):
        sm = SlotManager(max_slots=1)
        id1 = sm.assign("game_a")
        sm.free(id1)
        id2 = sm.assign("game_b")
        assert id2 is not None





    def test_multiple_assigns(self):
        sm = SlotManager()
        id1 = sm.assign("mystic_cafe")
        id2 = sm.assign("owned_game")
        assert id1 is not None
        assert id2 is not None
        assert id1 != id2

    def test_duplicate_game_id_slots_require_numeric_hint(self):
        sm = SlotManager()
        id1 = sm.assign("mystic_cafe", game_pid=111)
        id2 = sm.assign("mystic_cafe", game_pid=222)

        assert id1 is not None
        assert id2 is not None
        assert id1 != id2
        assert sm.get("mystic_cafe") is None

        reserve = sm.reserve("mystic_cafe", token="stable-token")
        assert reserve["status"] == "ambiguous"
        assert reserve["matches"] == [id1, id2]
        assert "Use a numeric slot id" in reserve["error"]

        numeric = sm.reserve(str(id1), token="stable-token")
        assert numeric["slot_id"] == id1
        assert numeric["token"] == "stable-token"

    def test_case_variant_duplicate_game_id_slots_require_numeric_hint(self):
        sm = SlotManager()
        id1 = sm.assign("Mystic_Cafe", game_pid=111)
        id2 = sm.assign("mystic_cafe", game_pid=222)

        assert id1 is not None
        assert id2 is not None
        assert sm.get("MYSTIC_CAFE") is None

        reserve = sm.reserve("Mystic_Cafe", token="stable-token")
        assert reserve["status"] == "ambiguous"
        assert reserve["matches"] == [id1, id2]

    def test_free_duplicate_game_slot_preserves_survivor_mapping(self):
        sm = SlotManager()
        id1 = sm.assign("mystic_cafe", game_pid=111)
        id2 = sm.assign("mystic_cafe", game_pid=222)

        assert id1 is not None
        assert id2 is not None
        assert sm.free(id1) is True

        assert sm.get("mystic_cafe") is sm.slots[id2]

    def test_list_slots(self):
        sm = SlotManager()
        sm.assign("game_a")
        sm.assign("game_b")
        slots = sm.list_slots()
        assert len(slots) == 2

    def test_list_slots_exposes_successful_registration_provenance(self):
        sm = SlotManager()
        assigned = sm.assign_reserved(
            "game_a", game_pid=1234, token="stable-token",
            launch_id="launch-current",
        )

        slot = next(
            item for item in sm.list_slots()
            if item["slot_id"] == assigned["slot_id"]
        )
        assert slot["launch_id"] == "launch-current"
        assert slot["registered_at"] > 0

    def test_reserve_is_idempotent_with_same_token(self):
        sm = SlotManager()
        slot_id = sm.assign("game_a")
        first = sm.reserve(str(slot_id), token="stable-token")
        second = sm.reserve(str(slot_id), token="stable-token")

        assert first["token"] == "stable-token"
        assert second["token"] == "stable-token"
        assert second["slot_id"] == slot_id

    def test_reserve_rejects_different_token_when_reserved(self):
        sm = SlotManager()
        slot_id = sm.assign("game_a")
        sm.reserve(str(slot_id), token="stable-token")
        second = sm.reserve(str(slot_id), token="other-token")

        assert second["status"] == "reserved"
        assert "already reserved" in second["error"]

    def test_assign_reserved_does_not_adopt_reused_pid_from_other_game(self):
        sm = SlotManager()
        first = sm.assign_reserved("game_a", 1234, "token-a")
        second = sm.assign_reserved("game_b", 1234, "token-b")

        assert first["slot_id"] != second["slot_id"]
        assert sm.slot_to_game[first["slot_id"]] == "game_a"
        assert sm.slot_to_game[second["slot_id"]] == "game_b"

    def test_default_max_slots(self):
        sm = SlotManager()
        assert sm.max_slots == 16  # Updated default.

    # -- token semantics --



    def test_reserve_force_replaces_existing_reservation(self):
        sm = SlotManager(admin_token="admin-secret")
        slot_id = sm.assign("game_a")
        sm.reserve(str(slot_id), token="old-token")

        result = sm.reserve(str(slot_id), token="new-token", force=True)

        assert result["token"] == "new-token"

    def test_reserve_without_force_keeps_existing_reservation(self):
        sm = SlotManager(admin_token="admin-secret")
        slot_id = sm.assign("game_a")
        sm.reserve(str(slot_id), token="old-token")

        result = sm.reserve(str(slot_id), token="new-token")

        assert result.get("status") == "reserved"


class TestPidWatchdog:
    """Tests for PID-based dead slot reaping."""

    def test_pid_alive_self(self):
        sm = SlotManager()
        # Our own PID is always alive.
        assert sm._pid_alive(os.getpid()) is True

    def test_pid_alive_nonexistent(self):
        sm = SlotManager()
        # PID 0 / max int range — should be reported dead.
        assert sm._pid_alive(2**31 - 1) is False

    def test_reap_dead_slots_keeps_live(self):
        sm = SlotManager()
        slot_id = sm.assign("test_game", game_pid=os.getpid())
        dead = sm.reap_dead_slots()
        assert dead == []
        assert slot_id in sm.slots

    def test_reap_dead_slots_removes_dead(self):
        sm = SlotManager()
        slot_id = sm.assign("test_game", game_pid=2**31 - 1)
        dead = sm.reap_dead_slots()
        assert slot_id in dead
        assert slot_id not in sm.slots

    def test_reaped_slot_records_an_unreported_ending(self):
        sm = SlotManager()
        slot_id = sm.assign("test_game", game_pid=2**31 - 1)
        gs = sm.slots[slot_id]
        gs.push_event({"type": "narration", "text": "Line before the crash."})
        assert slot_id in sm.reap_dead_slots()
        gone = [e for e in gs.transcript if e.get("type") == "process_gone"]
        assert [e.get("reason") for e in gone] == ["process_exit_unreported"]

    def test_reaped_slot_records_its_ending_behind_queued_writes(self, monkeypatch):
        sm = SlotManager()
        slot_id = sm.assign("test_game", game_pid=2**31 - 1)
        gs = sm.slots[slot_id]
        queued = []
        original = gs.push_event

        def push(event, *args, **kwargs):
            if event.get("type") == "process_gone":
                # A direct (unqueued) write could overtake a pending ticket.
                queued.append(gs._durability.current is not None)
            return original(event, *args, **kwargs)
        monkeypatch.setattr(gs, "push_event", push)
        assert slot_id in sm.reap_dead_slots()
        assert queued == [True]

    def test_a_full_durability_queue_defers_the_reap(self, monkeypatch):
        from contextlib import contextmanager
        from vnflight.durability import Busy
        sm = SlotManager()
        slot_id = sm.assign("test_game", game_pid=2**31 - 1)
        gs = sm.slots[slot_id]
        original = gs._durability.batch

        @contextmanager
        def full(*args, reserve=True, **kwargs):
            if reserve:
                raise Busy(not_applied=True)
            with original(*args, reserve=reserve, **kwargs) as ticket:
                yield ticket
        monkeypatch.setattr(gs._durability, "batch", full)
        assert sm.reap_dead_slots() == []
        assert slot_id in sm.slots
        assert not [e for e in gs.transcript if e.get("type") == "process_gone"]
        monkeypatch.setattr(gs._durability, "batch", original)
        assert sm.reap_dead_slots() == [slot_id]
        assert [e.get("type") for e in gs.transcript if e.get("type") == "process_gone"] == ["process_gone"]

    def test_reaped_slot_keeps_a_reported_ending_single(self):
        sm = SlotManager()
        slot_id = sm.assign("test_game", game_pid=2**31 - 1)
        gs = sm.slots[slot_id]
        gs.push_event({"type": "process_exiting", "reason": "quit"})
        sm.reap_dead_slots()
        # The quit was reported (exiting); the watchdog adds the verified gone.
        assert [e.get("type") for e in gs.transcript
                if e.get("type") in ("process_exiting", "process_gone")] == ["process_exiting", "process_gone"]

    def test_reap_skips_slots_without_pid(self):
        sm = SlotManager()
        # Slot without game_pid — watchdog shouldn't touch it.
        slot_id = sm.assign("test_game")
        dead = sm.reap_dead_slots()
        assert dead == []
        assert slot_id in sm.slots
