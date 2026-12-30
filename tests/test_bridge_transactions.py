"""Tests for vnflight.bridge — act transaction lifecycle."""

from credential_helpers import bound_act_command
import time
import pytest
from vnflight.bridge import GameState


def native_back_result(gs, nonce="back-result"):
    assert gs.submit_command({"name": "back", "nonce": nonce})[0]
    command = gs.consume_command()
    assert command["nonce"] == nonce
    return {"type": "command_result", "command": "back", "nonce": nonce,
            "success": True, "presentation_ready": True,
            "instance_id": command["instance_id"], "reset_generation": command["reset_generation"],
            "screen_content": {}, "game_state": {}, "pending_request": None, "context": {"context": "in_game"}}


@pytest.fixture(autouse=True)
def isolated_bridge_storage(tmp_path, monkeypatch):
    """Default managers must never read or rewrite real playthrough journals."""
    monkeypatch.chdir(tmp_path)


class TestActTransactionLifecycle:
    """Lifecycle gaps found by a review of transactional acts (Aug 2026).

    Each test is one of that review's execution probes.
    """

    @staticmethod
    def _act(gs, nonce, index=1):
        command = {
            "name": "act", "args": {"index": index, "decision": gs.get_state()["decision"]}, "nonce": nonce,
            "reset_generation": gs.reset_generation,
        }
        return command, gs.submit_command_with_ack(command)

    def _apply(self, gs, nonce, index=1):
        command, (ok, _, ack) = self._act(gs, nonce, index)
        assert ok is True, ack
        assert gs.consume_command() == bound_act_command(gs, command)
        gs.push_event({
            "type": "command_result", "command": "act", "nonce": nonce,
            "success": True, "resolved_as": "choice", "label": "Go",
        })
        return ack

    def test_passive_overlay_snapshot_is_scoped_to_the_active_act(self):
        gs = GameState()
        self._apply(gs, "overlay-act")
        snapshot = {
            "type": "screen_content",
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": ["ECHO-7>", "THE WINDOW IS NARROWING."],
        }

        gs.push_event(dict(snapshot))
        gs.push_event(dict(snapshot))

        events = gs.get_action_transaction("overlay-act")["events"]
        overlay_events = [
            event for event in events
            if event.get("type") == "screen_content"
        ]
        assert len(overlay_events) == 1
        assert overlay_events[0]["action_id"] == 1
        assert overlay_events[0]["passive_overlay_snapshot"] is True

    # -- HIGH-3: finalization must not depend on a client polling ----------

    def test_unpolled_applied_transaction_does_not_block_the_next_act(self):
        """act(wait=False) never reads /transaction; the slot must not wedge."""
        gs = GameState()
        self._apply(gs, "first")
        # Story settles, but nobody ever calls get_action_transaction().
        gs.set_pending_request({
            "type": "choice_request", "id": "next", "choices": ["On"],
        })
        gs._act_transactions["first"]["settle_observed_at"] -= 5.0

        _, (ok, message, ack) = self._act(gs, "second")

        assert ok is True, message
        assert ack["transaction_state"] == "accepted"
        assert gs._act_transactions["first"]["transaction_state"] == "settled"

    def test_push_event_finalizes_a_quiet_transaction(self):
        gs = GameState()
        self._apply(gs, "quiet")
        gs.set_pending_request({
            "type": "choice_request", "id": "next", "choices": ["On"],
        })
        assert gs._act_transactions["quiet"]["transaction_state"] == "applied"
        gs._act_transactions["quiet"]["settle_observed_at"] -= 5.0

        gs.push_event({"type": "context", "context": "in_game"})

        assert gs._act_transactions["quiet"]["transaction_state"] == "settled"
        assert gs._active_action_nonce is None

    # -- The applied-record bound is a TWO-TIER IDLE TTL; all four directions --
    #
    # History (design/DESIGN_act_transactional_ack.md, revision history):
    # a fixed TTL measured from applied_at force-settled a 63-narration ending
    # sequence and lost 35 lines; removing the TTL entirely wedged the slot
    # forever when the settle boundary was never observable — both when the
    # game process died AND when an act re-rendered an identical surface.
    # An earlier fix made a live shim heartbeat a hard CONJUNCT of expiry, which
    # reopened the second wedge (the heartbeat comes from the shim's
    # background poll thread and outlives a hung main loop).  It is now a
    # MULTIPLIER: the clock runs from the last event attributed to the
    # transaction, and a live heartbeat buys _ACTION_LIVE_SHIM_IDLE_MULTIPLIER
    # times the budget for a legitimately quiet cutscene — not forever.

    def test_a_live_story_is_never_force_settled_however_long_it_runs(
        self, monkeypatch,
    ):
        """Direction 1: events keep arriving, so neither tier ever fires.

        Runs for 3x the LIVE-shim budget (the longer of the two tiers) with
        the heartbeat pinned to its most-abandoned value, so the only thing
        keeping the transaction open is the story itself.
        """
        monkeypatch.setattr(GameState, "_ACTION_APPLIED_IDLE_TTL", 0.2)
        gs = GameState()
        self._apply(gs, "long-story")
        record = gs._act_transactions["long-story"]
        assert record["transaction_state"] == "applied"
        assert not record.get("settle_observed")
        # Shim state is irrelevant while the story is speaking: even a shim
        # that never polled at all cannot cut a live playback short.
        gs._last_shim_command_poll_at = None

        spoken = []
        end = time.time() + 3 * (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        index = 0
        while time.time() < end:
            text = "line {}".format(index)
            gs.push_event({"type": "narration", "text": text})
            spoken.append(text)
            index += 1
            time.sleep(0.05)

        assert len(spoken) > 5
        assert record["transaction_state"] == "applied"
        assert record.get("settled_by") is None
        # Nothing lost: every line the story spoke is still scoped to the act.
        view = gs.get_action_transaction("long-story")
        assert [
            event["text"] for event in view["events"]
            if event.get("type") == "narration"
        ] == spoken

    def test_an_applied_transaction_expires_after_true_idleness(self):
        """Direction 2: silence + a stale shim expires at the base TTL.

        The attributed event here is a bare ``command_result``, which is the
        one attributed shape that is NOT an outcome boundary — the shim
        acknowledging a command it ran says nothing about an effect (the
        phantom ``ok: True`` of the act-stall saga).  Live evidence for the
        shape: adapter-game actions 984 and 1340-1342 each produced exactly one
        attributed command_result and nothing else, ever.  A story event here
        would settle at the outcome boundary instead and stop exercising the
        idle tier at all.
        """
        gs = GameState()
        self._apply(gs, "silent")
        record = gs._act_transactions["silent"]
        assert record["transaction_state"] == "applied"
        assert not record.get("settle_observed")
        # The game process died here: nothing observed a settle boundary and
        # nothing has been attributed to the transaction since.
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        record["last_event_at"] -= idle
        record["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle

        _, (ok, message, ack) = self._act(gs, "after-silence")

        assert ok is True, message
        assert ack["transaction_state"] == "accepted"
        assert record["transaction_state"] == "applied"
        assert record["gate_released"] is True
        assert record["gate_released_by"] == "abandoned_shim"
        # Releasing admission is not discarding: output stays drainable.
        assert gs.get_action_transaction("silent")["pending"] is True

    def test_later_command_result_does_not_refresh_active_act(self):
        """A rejected retry/back command cannot prolong its own blocker."""
        gs = GameState()
        self._apply(gs, "active")
        record = gs._act_transactions["active"]
        before = record["last_event_at"]

        event = {
            "type": "command_result", "command": "back",
            "nonce": "later-command", "success": False,
            "error": "A choice is active.",
        }
        gs.push_event(event)

        assert record["last_event_at"] == before
        assert event.get("action_id") is None
        assert all(
            item.get("command") != "back" for item in record["events"]
        )

    def test_later_successful_command_bounds_prior_act_attribution(self):
        """Queued command effects must not be stolen by the previous act."""
        gs = GameState()
        self._apply(gs, "active")
        record = gs._act_transactions["active"]
        record["gate_released"] = True
        record["gate_released_by"] = "idle_ttl_live_shim"
        record["gate_released_at"] = time.time()

        result = native_back_result(gs, "later-command")
        gs.push_event(result)
        settled_revision = record["revision"]

        assert record["transaction_state"] == "settled"
        assert record["settled_by"] == "superseded_by_command"
        assert record["superseding_command"] == "back"
        assert record.get("gate_released") is None
        assert gs._active_action_nonce is None
        assert gs._last_settled_action_nonce is None
        assert result.get("action_id") is None

        effect = {"type": "hide", "image": "preferences"}
        gs.push_event(effect)

        assert effect.get("action_id") is None
        assert record["revision"] == settled_revision
        assert not any(
            item.get("type") == "hide" for item in record["events"]
        )

    @pytest.mark.parametrize(
        "command", [
            "dump_tree", "flight_recorder", "get_defaults", "get_stats",
            "inspect", "inventory_scan", "progress", "resync", "save",
            "screenshot", "set", "set_save_slot", "watchdog_status",
        ],
    )
    def test_observational_command_does_not_end_active_act(self, command):
        gs = GameState()
        self._apply(gs, "active")
        record = gs._act_transactions["active"]

        gs.push_event({
            "type": "command_result", "command": command, "success": True,
        })

        assert record["transaction_state"] == "applied"
        assert gs._active_action_nonce == "active"

    @pytest.mark.parametrize("name", ["advance", "rewind", "mod_advance", "load"])
    @pytest.mark.parametrize("reset_again", [False, True])
    def test_late_command_completion_cannot_settle_a_new_timeline_act(self, name, reset_again):
        gs = GameState()
        command = dict(name=name, nonce="old", instance_id=gs.instance_id,
                       reset_generation=gs.reset_generation,
                       args={"slot": "1-owned"} if name == "load" else {})
        assert gs.submit_command_with_ack(command)[0]
        assert gs.consume_command()["nonce"] == "old"
        gs.push_event(dict(type="game_resumed", reason="rollback"))
        if reset_again:
            assert gs.reset()
            assert not gs.transcript and not gs._delivered_command_result_nonces
        gs.set_pending_request(dict(type="choice_request", id="new", choices=["Go"]))
        self._apply(gs, "active")

        live_timeline = gs.get_state()["decision"]["timeline_serial"]
        receipt = dict(type="command_result", command=name, nonce="old",
                       success=True, execution_pending=False, timeline_serial=42)
        if name == "mod_advance":
            receipt["causal_boundary"] = True
        if name == "load":
            receipt["restore_id"] = "old-restore"
        gs.push_event(receipt)
        assert gs.observe_command_result(command)[2]["command_result"]["success"] is True
        assert gs.get_action_transaction("active")["transaction_state"] == "applied"
        assert gs._rewind_awaiting is None
        assert gs.get_state()["decision"]["timeline_serial"] == live_timeline
        gs.push_event(dict(type="narration", text="New timeline"))
        assert gs.get_action_transaction("active")["events"][-1]["text"] == "New timeline"

    @pytest.mark.parametrize("name", ["advance", "rewind", "load", "mod_advance"])
    @pytest.mark.parametrize("corrected", [False, True])
    def test_completed_receipt_replayed_after_reset_is_only_historical(self, name, corrected):
        gs = GameState()
        command = dict(name=name, nonce="old", instance_id=gs.instance_id,
                       reset_generation=gs.reset_generation,
                       args={"slot": "1-owned"} if name == "load" else {})
        assert gs.submit_command_with_ack(command)[0]
        assert gs.consume_command()["nonce"] == "old"
        if corrected:
            gs.push_event(dict(type="game_resumed", reason="rollback"))
        receipt = dict(type="command_result", command=name, nonce="old",
                       success=True, timeline_serial=42, _source_id="shim", _source_seq=3)
        if name == "load":
            receipt["restore_id"] = "old-restore"
        if name == "mod_advance":
            receipt["causal_boundary"] = True
        gs.push_event(dict(receipt))
        assert gs.reset()
        gs.set_pending_request(dict(type="choice_request", id="new", choices=["Go"]))
        self._apply(gs, "active")
        timeline = gs.get_state()["decision"]["timeline_serial"]

        # Even the pending acknowledgment cannot reopen a finished command.
        gs.push_event(dict(receipt, _source_seq=2, execution_pending=True))
        gs.push_event(dict(receipt))
        assert [row.get("success") for row in gs.transcript if row.get("nonce") == "old"] == [True]
        assert gs.get_action_transaction("active")["transaction_state"] == "applied"
        assert gs.get_state()["decision"]["timeline_serial"] == timeline
        assert gs._rewind_awaiting is None
        assert not gs._load_applied_receipts

    @pytest.mark.parametrize("started_boundary", [True, False])
    @pytest.mark.parametrize("evicted", [False, True])
    def test_deferred_command_crosses_its_causal_boundary_only_once(self, started_boundary, evicted):
        gs = GameState()
        command = dict(name="mod_advance", nonce="outer", args={},
                       instance_id=gs.instance_id, reset_generation=gs.reset_generation)
        assert gs.submit_command_with_ack(command)[0]
        assert gs.consume_command()["nonce"] == "outer"
        gs.push_event(dict(type="command_result", command="mod_advance", nonce="outer",
                           success=True, execution_pending=True, causal_boundary=started_boundary))
        if evicted:
            for index in range(gs._MAX_COMMAND_RESULT_NONCES + 1):
                nonce = f"observe-{index}"
                assert gs.submit_command_with_ack(dict(command, name="saves", nonce=nonce))[0]
                assert gs.consume_command()["nonce"] == nonce
                gs.push_event(dict(type="command_result", command="saves", nonce=nonce, success=True))
            assert "outer" not in gs._recent_command_nonces
            assert "outer" not in gs._delivered_command_result_nonces
        gs.set_pending_request(dict(type="choice_request", id="nested", choices=["Go"]))
        self._apply(gs, "nested-act")
        gs.push_event(dict(type="command_result", command="mod_advance", nonce="outer",
                           success=True, execution_pending=False, causal_boundary=True))
        if evicted:
            assert not gs._retained_command_result_locked("outer")["execution_pending"]
        else:
            assert not gs.observe_command_result(command)[2]["command_result"]["execution_pending"]
        record = gs.get_action_transaction("nested-act")
        if started_boundary:
            assert record["transaction_state"] == "applied"
            gs.push_event(dict(type="narration", text="Choice outcome"))
            assert gs.get_action_transaction("nested-act")["events"][-1]["text"] == "Choice outcome"
        else:
            assert record["settled_by"] == "superseded_by_command"

    def test_extension_command_can_declare_a_causal_boundary(self):
        gs = GameState()
        self._apply(gs, "active")
        record = gs._act_transactions["active"]

        gs.push_event({
            "type": "command_result", "command": "mod_advance",
            "success": True, "causal_boundary": True,
        })

        assert record["transaction_state"] == "settled"
        assert record["superseding_command"] == "mod_advance"

    def test_command_boundary_closes_existing_trailing_attribution(self):
        gs = GameState()
        self._apply(gs, "active")
        record = gs._act_transactions["active"]
        gs._settle_transaction_locked(record)
        assert gs._last_settled_action_nonce == "active"

        gs.push_event(native_back_result(gs))
        effect = {"type": "hide", "image": "preferences"}
        gs.push_event(effect)

        assert gs._last_settled_action_nonce is None
        assert effect.get("action_id") is None
        assert not any(
            item.get("type") == "hide" for item in record["events"]
        )

    def test_command_boundary_survives_quiet_finalize_in_same_push(self):
        gs = GameState()
        self._apply(gs, "active")
        record = gs._act_transactions["active"]
        record["settle_observed"] = True
        record["settle_observed_at"] = (
            time.monotonic() - GameState._ACTION_SETTLE_GRACE - 1
        )

        gs.push_event(native_back_result(gs))
        effect = {"type": "show", "image": "preferences"}
        gs.push_event(effect)

        assert record["transaction_state"] == "settled"
        assert gs._last_settled_action_nonce is None
        assert effect.get("action_id") is None

    def test_idle_ttl_falls_back_to_elapsed_apply_before_any_event(self):
        gs = GameState()
        self._apply(gs, "no-events")
        record = gs._act_transactions["no-events"]
        record.pop("last_event_at", None)
        record["applied_elapsed_at"] -= GameState._ACTION_APPLIED_IDLE_TTL + 1
        gs._last_shim_command_poll_at -= GameState._ACTION_APPLIED_IDLE_TTL + 1

        _, (ok, message, _ack) = self._act(gs, "after-no-events")

        assert ok is True, message
        assert record["gate_released_by"] == "abandoned_shim"

    def test_event_silence_does_not_settle_at_the_base_ttl_while_shim_is_alive(
        self,
    ):
        """A live heartbeat BUYS TIME: past tier 1, short of tier 2."""
        gs = GameState()
        self._apply(gs, "quiet-live-screen")
        record = gs._act_transactions["quiet-live-screen"]
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        record["last_event_at"] -= idle
        record["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at = time.monotonic()

        _, (ok, _message, ack) = self._act(gs, "must-wait")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert record["transaction_state"] == "applied"

    def test_silence_under_a_live_shim_expires_at_the_multiplied_budget(self):
        """Direction 3, the wedge-freedom regression.

        The heartbeat as a hard conjunct meant an act that re-rendered an
        identical surface (no new pending request, no differing screen) never
        settled while the game process lived — the review measured the next
        act still rejected after a simulated HOUR.  The heartbeat multiplies
        the idle budget; it does not veto expiry.

        The identical re-render now settles at its OUTCOME boundary whenever
        it produced any attributed state at all (see
        ``test_a_stats_delta_under_an_identical_menu_settles_at_the_grace``);
        what remains for this tier is the harder case the same live session
        also produced — an act that emitted nothing but the shim's own
        command ack.
        """
        gs = GameState()
        self._apply(gs, "identical-rerender")
        record = gs._act_transactions["identical-rerender"]
        assert not record.get("settle_observed")
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        an_hour = 3600.0
        assert an_hour > live_budget
        record["last_event_at"] -= an_hour
        record["applied_elapsed_at"] -= an_hour
        # ...and the shim is still polling throughout, as its background
        # thread does even through a hung Ren'Py main loop.
        gs._last_shim_command_poll_at = time.monotonic()

        _, (ok, message, ack) = self._act(gs, "next-act")

        assert ok is True, message
        assert ack["transaction_state"] == "accepted"
        assert record["transaction_state"] == "applied"
        assert record["gate_released"] is True
        assert record["gate_released_by"] == "idle_ttl_live_shim"
        # Freed, not discarded: the originating act result remains drainable.
        view = gs.get_action_transaction("identical-rerender")
        assert any(
            event.get("command") == "act" for event in view["events"]
        )

    def test_story_resuming_after_live_idle_expiry_stays_scoped_to_the_act(self):
        """Timeout releases the gate without inventing an output boundary."""
        gs = GameState()
        self._apply(gs, "long-pause")
        record = gs._act_transactions["long-pause"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        record["last_event_at"] -= live_budget + 1
        record["applied_elapsed_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()

        assert gs.consume_command() is None
        assert record["gate_released_by"] == "idle_ttl_live_shim"
        # Releasing idle admission must not invent a settled attribution window.
        assert gs._last_settled_at is None
        gs.push_event({"type": "narration", "text": "The scene resumes."})

        view = gs.get_action_transaction("long-pause")
        assert any(
            event.get("text") == "The scene resumes."
            for event in view["events"]
        )
        assert gs.transcript[-1]["action_id"] == record["action_id"]
        assert record.get("gate_released") is None
        assert record["transaction_state"] == "applied"

    # -- An attributed post-apply state change IS a boundary ---------------
    #
    # Reconstructed from a long adapter-game session (2026-08-16/17):
    # 34 `action_in_flight` 409s in 2,073 acts, every one of them blocked by a
    # menu act that re-rendered an IDENTICAL surface.  Action 929 ("I'd like to
    # eat.") is the canonical timeline and the tests below replay it:
    #
    #   01:41:59.767  applied
    #   01:42:00.092  show plus2food          <- attributed
    #   01:42:00.221  narration               <- attributed
    #   01:42:01.219  stats_update Food: full <- attributed, the act's effect
    #   01:43:14      next act -> 409 action_in_flight (blocking_action_id 929)
    #   01:43:36      next act -> 409
    #   01:44:00      next act -> 409
    #   01:44:01.304  gate_released_by idle_ttl_live_shim  (120 s tier)
    #   01:44:25.772  settled_by superseded_after_idle
    #
    # No new request id and no differing screen signature were ever produced,
    # so nothing marked `settle_observed` and the whole 2.5-minute live-shim
    # tier had to run out.  The act's effect had been observed at 01:42:01.

    def test_a_stats_delta_under_an_identical_menu_settles_at_the_grace(self):
        """The live wedge, converted: 409 at 01:43:14 becomes an acceptance."""
        gs = GameState()
        self._apply(gs, "eat")
        record = gs._act_transactions["eat"]
        # Exactly what the shim attributed to action 929, in order.
        gs.push_event({"type": "show", "name": "plus2food"})
        gs.push_event({"type": "narration", "text": "She stretches out her arm"})
        gs.push_event({
            "type": "stats_update",
            "stats": {"_summary": "Food: full"},
        })
        # Nothing else ever arrives: the menu re-rendered identically, so no
        # new pending request and no differing screen signature follow.
        assert record["settle_observed"] is True
        assert record["settle_observed_by"] == "attributed_state_change"
        assert record["transaction_state"] == "applied"
        # The shim keeps polling throughout, as it did live — under the old
        # rules that only bought the record the longer of the two idle tiers.
        gs._last_shim_command_poll_at = time.monotonic()

        # 73 seconds later (01:43:14), the agent's next act.
        record["settle_observed_at"] -= 73.0
        record["last_event_at"] -= 73.0
        _, (ok, message, ack) = self._act(gs, "rest")

        assert ok is True, message
        assert ack["transaction_state"] == "accepted"
        assert record["transaction_state"] == "settled"
        # Settled at a boundary, NOT stepped over by an idle release.
        assert record.get("gate_released_by") is None
        assert record.get("settled_by") is None
        # Settling is not discarding.
        view = gs.get_action_transaction("eat")
        assert [event["type"] for event in view["events"]] == [
            "command_result", "show", "narration", "stats_update",
        ]

    def test_a_stats_update_alone_is_an_outcome_boundary(self):
        """A toggle whose only visible effect is a stat still settles.

        This is the narrower shape of the live wedge (adapter-game 942/1304 and
        the power-priority toggles): the actionable surface is byte-identical
        before and after, so the cancellation projection sees nothing — but
        something demonstrably happened.
        """
        gs = GameState()
        self._apply(gs, "toggle")
        record = gs._act_transactions["toggle"]
        record["interaction_type"] = "button"
        gs.push_event({
            "type": "stats_update", "stats": {"power_priority": "comms"},
        })

        assert record["settle_observed"] is True
        record["settle_observed_at"] -= (
            GameState._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
        )
        gs._last_shim_command_poll_at = time.monotonic()
        _, (ok, message, _ack) = self._act(gs, "confirm")

        assert ok is True, message
        assert record["transaction_state"] == "settled"

    def test_delayed_story_cannot_be_stolen_by_a_successor(self):
        """An inferred output boundary keeps the old provenance window shut.

        The live adapter-game trace had a 0.998 s gap between narration and the
        final stats event, longer than the structural 0.75 s grace. Admitting a
        successor inside that gap assigns the late event to the wrong action.
        """
        gs = GameState()
        self._apply(gs, "toggle")
        record = gs._act_transactions["toggle"]
        record["interaction_type"] = "button"
        gs.push_event({
            "type": "stats_update", "stats": {"power_priority": "comms"},
        })
        # Past the structural grace, but still inside the attribution-safe
        # outcome grace.
        record["settle_observed_at"] -= GameState._ACTION_SETTLE_GRACE + 0.1

        _, (ok, _message, ack) = self._act(gs, "too-early")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        gs.push_event({"type": "narration", "text": "The relay answers."})
        assert gs.transcript[-1]["action_id"] == record["action_id"]
        assert record["transaction_state"] == "applied"

        record["settle_observed_at"] -= (
            GameState._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
        )
        _, (ok, message, _ack) = self._act(gs, "after-quiet")
        assert ok is True, message

    # -- The hold is a WINDOW, not a treadmill -----------------------------
    #
    # The trailing-attribution grace exists to stop a successor stealing
    # DELAYED output (the test above).  It was measured from
    # `settle_observed_at`, which every attributed row deliberately pushes
    # forward so a burst can never be settled mid-playback — so an act whose
    # consequence keeps narrating held the one-act gate for the whole scene.
    # Two agents in one run each had an act rejected
    # `action_in_flight` at 10.2 s (the client's absorb cap) by a blocker that
    # had applied ~45 s earlier and was merely still talking.  Anchoring the
    # hold to the FIRST observed outcome keeps the delayed-output protection
    # and drops the treadmill.

    def test_a_running_burst_stops_holding_admission_after_its_first_outcome(
        self,
    ):
        gs = GameState()
        self._apply(gs, "48-hours")
        record = gs._act_transactions["48-hours"]
        gs.push_event({
            "type": "choice_resolved", "text": "Not yet. Give me 48 hours.",
        })
        assert record["settle_observed_by"] == "attributed_state_change"
        # Forty-five seconds of unbroken narration: the FIRST outcome is long
        # past, the LAST one is a moment ago, and the record is nowhere near
        # settling because that is exactly what the refresh is for.
        record["settle_observed_first_at"] -= (
            GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 30
        )
        gs.push_event({"type": "narration", "text": "Seven years from now."})
        assert time.monotonic() - record["settle_observed_at"] < 1.0

        _command, (ok, message, _ack) = self._act(gs, "echo-7")

        assert ok is True, message
        # Admitted, NOT settled: silence is still the only thing that settles
        # a choice receipt, and the burst has not gone silent.
        assert record["transaction_state"] == "applied"
        assert record.get("gate_released") is None

    def test_an_accepted_act_blocks_however_long_it_has_been_waiting(self):
        """Tier 1: the click has not RUN, so a second act is a double-act."""
        gs = GameState()
        _command, (ok, _message, _ack) = self._act(gs, "queued")
        assert ok is True
        record = gs._act_transactions["queued"]
        assert record["transaction_state"] == "accepted"
        # Age it past every grace there is, and hand it an outcome marker it
        # could never legitimately own.  Neither may open the gate.
        record["accepted_at"] -= 3600
        record["settle_observed"] = True
        record["settle_observed_first_at"] = time.monotonic() - 3600

        _command, (ok, _message, ack) = self._act(gs, "second")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert ack["blocking_transaction_state"] == "accepted"
        assert "admission_retry_after" not in ack

    def test_an_applied_blocker_with_no_outcome_yet_is_not_on_a_clock(self):
        """Tier 2: nothing has happened, so anything next may BE the outcome."""
        gs = GameState()
        self._apply(gs, "silent")

        _command, (ok, _message, ack) = self._act(gs, "next")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert ack["blocking_transaction_state"] == "applied"
        assert "admission_retry_after" not in ack

    def test_a_blocker_inside_its_grace_says_when_to_come_back(self):
        """Tier 3: the bridge knows the instant, so it reports it."""
        gs = GameState()
        self._apply(gs, "toggle")
        record = gs._act_transactions["toggle"]
        record["interaction_type"] = "button"
        gs.push_event({
            "type": "stats_update", "stats": {"power_priority": "comms"},
        })
        record["settle_observed_first_at"] -= (
            GameState._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE - 2.0
        )

        _command, (ok, _message, ack) = self._act(gs, "too-early")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert ack["blocking_transaction_state"] == "applied"
        assert 1.0 < ack["admission_retry_after"] <= 2.0

    def test_admitting_over_a_running_burst_loses_no_story(self):
        """Dispatch stays the handoff, and settling is still not discarding."""
        gs = GameState()
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        gs.push_event({"type": "narration", "text": "The first line."})
        prior["settle_observed_first_at"] -= (
            GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
        )

        command, (ok, message, _ack) = self._act(gs, "successor")
        assert ok is True, message

        # Admission is NOT the handoff: until the shim takes the new command
        # the burst still belongs to the act that caused it.
        gs.push_event({"type": "narration", "text": "Still the prior act."})
        assert gs.transcript[-1]["action_id"] == prior["action_id"]
        assert prior["transaction_state"] == "applied"

        assert gs.consume_command() == bound_act_command(gs, command)
        assert prior["transaction_state"] == "settled"
        assert prior["settled_by"] == "superseded_by_next_act"

        view = gs.get_action_transaction("prior")
        assert [event["type"] for event in view["events"]] == [
            "command_result", "narration", "narration",
        ]
        assert [event.get("text") for event in view["events"][1:]] == [
            "The first line.", "Still the prior act.",
        ]
        assert sum(
            1 for event in gs.transcript
            if event.get("text") == "Still the prior act."
        ) == 1

        # ...and from the handoff on, output belongs to the successor.
        gs.push_event({"type": "narration", "text": "After the handoff."})
        assert gs.transcript[-1]["action_id"] == (
            gs._act_transactions["successor"]["action_id"]
        )

    def test_choice_menu_disappearance_is_not_a_structural_boundary(self):
        """The old menu clears before the successor request is registered."""
        gs = GameState()
        self._apply(gs, "tell-him")
        record = gs._act_transactions["tell-him"]
        gs.push_event({"type": "narration", "text": "How much do I say?"})
        assert record["settle_observed_by"] == "attributed_state_change"

        gs._observe_transaction_settle_locked(screen={
            "screens": ["say"],
            "interactions": [],
        })

        assert record["settle_observed_by"] == "attributed_state_change"
        assert record.get("settled_screen") is None

        successor = {
            "type": "choice_request",
            "id": "successor-menu",
            "choices": ["Continue", "Wait"],
        }
        gs.set_pending_request(successor)

        assert "settle_observed_by" not in record
        assert record["settled_pending"]["id"] == "successor-menu"

    def test_custom_screen_choice_uses_distinct_actionable_successor(self):
        """A call-screen Return has no pending request to mark its boundary."""
        gs = GameState()
        original = {
            "screens": ["echo_topics"],
            "interactions": [{"type": "choice", "label": "Ask Marcus."}],
        }
        gs.current_game_state = {"screen": original}
        self._apply(gs, "custom-screen-choice")
        record = gs._act_transactions["custom-screen-choice"]
        record["interaction_type"] = "choice"
        record["resolved_as"] = "button"
        record["initial_request_id"] = None
        record["initial_screen_signature"] = gs._action_screen_signature(
            original
        )
        record["initial_screen_choice_content_signature"] = (
            gs._choice_screen_content_signature(original)
        )

        blank = {"screens": ["say"], "interactions": []}
        gs._observe_transaction_settle_locked(screen=blank)
        assert record.get("settled_screen") is None

        successor = {
            "screens": ["echo_topics"],
            "interactions": [{"type": "choice", "label": "Ask ARIA."}],
        }
        gs._observe_transaction_settle_locked(screen=successor)

        assert record["settled_screen"] == successor
        assert record.get("settle_observed_by") is None

    def test_custom_screen_choice_ignores_nonchoice_screen_controls(self):
        """Quick-menu chrome is not the successor decision boundary."""
        gs = GameState()
        original = {
            "screens": ["echo_topics"],
            "interactions": [{"type": "choice", "label": "Ask Marcus."}],
        }
        gs.current_game_state = {"screen": original}
        self._apply(gs, "custom-screen-chrome")
        record = gs._act_transactions["custom-screen-chrome"]
        record["interaction_type"] = "choice"
        record["resolved_as"] = "button"
        record["initial_screen_signature"] = gs._action_screen_signature(
            original
        )
        record["initial_screen_choice_content_signature"] = (
            gs._choice_screen_content_signature(original)
        )

        reissued = {
            "screens": ["echo_topics", "quick_menu"],
            "interactions": [
                {"type": "choice", "label": "Ask Marcus."},
                {"type": "navigation", "source": "info", "label": "Q.Load"},
            ],
            "screen_buttons": [{"label": "Q.Load"}],
        }
        gs._observe_transaction_settle_locked(screen=reissued)
        assert record.get("settled_screen") is None

        chrome = {
            "screens": ["say", "quick_menu"],
            "interactions": [{
                "type": "navigation", "source": "info", "label": "Q.Load",
            }],
            "screen_buttons": [{"label": "Q.Load"}],
        }
        gs._observe_transaction_settle_locked(screen=chrome)
        assert record.get("settled_screen") is None

        successor = {
            "screens": ["echo_topics"],
            "interactions": [{
                "type": "choice", "source": "choice", "label": "Ask ARIA.",
            }],
        }
        gs._observe_transaction_settle_locked(screen=successor)
        assert record["settled_screen"] == successor

    def test_custom_screen_choice_ignores_reconstructed_row_identity(self):
        """A focus-list rebuild of the same decision is not a successor."""
        gs = GameState()
        rows = [
            ("01  ARIA TRUST PROTOCOL  — READ", "trust"),
            ("02  TEMPORAL MECHANICS MODEL  — READ", "temporal"),
            ("03  DR. CHEN — PERSONNEL FILE  — READ", "chen"),
            ("04  ARIA_CORE — SOURCE AUDIT  — REPORT READY", "aria_code"),
            ("05  RECOVERED THREAD — AETHON LIAISON ’45  — READ", "liaison"),
            ("Step away from the console.", "done"),
        ]
        original = {
            "screens": ["echo_terminal_choice"],
            "interactions": [
                {
                    "id": str(index),
                    "screen": "echo_terminal_choice",
                    "index": index,
                    "type": "choice",
                    "source": "button",
                    "display_label": label,
                    "action_strs": [f"Return value={value}"],
                    "action_names": ["Return"],
                    "category": "choices",
                    "wait_after_action": True,
                }
                for index, (label, value) in enumerate(rows, 1)
            ],
        }
        gs.current_game_state = {"screen": original}
        self._apply(gs, "custom-screen-rebuild")
        record = gs._act_transactions["custom-screen-rebuild"]
        record["interaction_type"] = "choice"
        record["resolved_as"] = "button"
        record["initial_screen_signature"] = gs._action_screen_signature(
            original
        )
        record["initial_screen_choice_content_signature"] = (
            gs._choice_screen_content_signature(original)
        )

        reconstructed = {
            "screens": ["_focus_list"],
            "interactions": [
                {
                    "id": f"_focus_list:{' '.join(label.split())}",
                    "screen": "_focus_list",
                    "index": index + 3,
                    "type": "choice",
                    "source": "button",
                    "display_label": " ".join(label.split()),
                    "action_strs": [f"Return value={value}"],
                    "action_names": ["Return"],
                    "category": "choices",
                }
                for index, (label, value) in enumerate(rows, 1)
            ],
        }
        gs._observe_transaction_settle_locked(screen=reconstructed)
        assert record.get("settled_screen") is None

        successor = {
            "screens": ["menu"],
            "interactions": [{
                "id": "room:1",
                "screen": "menu",
                "index": 1,
                "type": "choice",
                "source": "choice",
                "display_label": "Talk to Marcus.",
                "action_strs": ["Return value=marcus"],
            }],
            "choices": ["Talk to Marcus."],
        }
        gs._observe_transaction_settle_locked(screen=successor)
        assert record["settled_screen"] == successor

    def test_custom_screen_choice_can_return_to_a_pending_underlay(self):
        """A modal Return may reveal the same live Ren'Py choice request."""
        gs = GameState()
        underlay = {
            "type": "choice_request",
            "id": "room-menu",
            "choices": ["Use the console.", "Leave."],
        }
        gs.set_pending_request(underlay)
        modal = {
            "screens": ["echo_topics"],
            "interactions": [{"type": "choice", "label": "Ask Marcus."}],
        }
        gs.current_game_state = {"screen": modal}
        self._apply(gs, "custom-screen-underlay")
        record = gs._act_transactions["custom-screen-underlay"]
        record["interaction_type"] = "choice"
        record["resolved_as"] = "button"
        record["initial_screen_signature"] = gs._action_screen_signature(modal)
        record["initial_screen_choice_content_signature"] = (
            gs._choice_screen_content_signature(modal)
        )

        revealed = {
            "screens": ["menu"],
            "interactions": [{
                "type": "choice", "source": "choice",
                "label": "Use the console.",
            }],
        }
        gs._observe_transaction_settle_locked(screen=revealed)

        assert record["initial_request_id"] == "room-menu"
        assert record["settled_screen"] == revealed

    def test_recovered_custom_choice_without_content_signature_defers(self):
        """A pre-field journal record must fail toward delayed settlement."""
        gs = GameState()
        original = {
            "screens": ["echo_topics"],
            "interactions": [{"type": "choice", "label": "Ask Marcus."}],
        }
        gs.current_game_state = original
        self._apply(gs, "recovered-custom-choice")
        record = gs._act_transactions["recovered-custom-choice"]
        record["interaction_type"] = "choice"
        record["resolved_as"] = "button"
        record.pop("initial_screen_choice_content_signature", None)

        successor = {
            "screens": ["echo_topics"],
            "interactions": [{"type": "choice", "label": "Ask ARIA."}],
        }
        gs._observe_transaction_settle_locked(screen=successor)

        assert record.get("settled_screen") is None

    def test_choice_menu_reregistration_is_not_the_successor_boundary(self):
        """A consumed Ren'Py menu may be registered again inside its branch."""
        gs = GameState()
        original = {
            "type": "choice_request",
            "id": "marcus-menu-1",
            "choices": [
                "Tell Marcus about the scan.",
                "Leave him to it.",
            ],
        }
        gs.set_pending_request(original)
        self._apply(gs, "tell-marcus")
        record = gs._act_transactions["tell-marcus"]
        gs.push_event({
            "type": "narration",
            "text": "There is a console within reach, and she says it anyway.",
        })

        reregistered = dict(original, id="marcus-menu-2")
        gs.set_pending_request(reregistered)

        assert record["settle_observed_by"] == "attributed_state_change"
        assert record.get("settled_pending") is None

        successor = {
            "type": "choice_request",
            "id": "lab-menu",
            "choices": ["Go to the audit console.", "Leave the lab."],
        }
        gs.set_pending_request(successor)

        assert "settle_observed_by" not in record
        assert record["settled_pending"]["id"] == "lab-menu"

    def test_identical_successor_menu_still_settles_after_outcome_grace(self):
        """Equal consecutive menus cost latency, never correctness."""
        gs = GameState()
        original = {
            "type": "choice_request",
            "id": "continue-1",
            "choices": ["Continue"],
        }
        gs.set_pending_request(original)
        self._apply(gs, "continue")
        record = gs._act_transactions["continue"]
        gs.push_event({"type": "narration", "text": "The next beat."})

        gs.set_pending_request(dict(original, id="continue-2"))
        record["settle_observed_at"] -= (
            GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
        )
        gs._last_shim_command_poll_at = time.monotonic()
        _, (ok, message, _ack) = self._act(gs, "after-continue")

        assert ok is True, message
        assert record["transaction_state"] == "settled"

    def test_choice_dialogue_uses_the_longer_inferred_quiet_window(self):
        """Recorded receipt: a Marcus reply landed 6.3 s after the prior line."""
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request",
            "id": "marcus-menu",
            "choices": ["Tell Marcus.", "Leave him to it."],
        })
        self._apply(gs, "tell-marcus")
        record = gs._act_transactions["tell-marcus"]
        gs.push_event({
            "type": "narration",
            "text": "Telling him has a price.",
        })
        record["settle_observed_at"] -= (
            GameState._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
        )

        _, (ok, _message, ack) = self._act(gs, "too-early")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        gs.push_event({
            "type": "dialogue",
            "character": "Marcus",
            "text": "Thank you for telling me.",
        })
        assert gs.transcript[-1]["action_id"] == record["action_id"]

        record["settle_observed_at"] -= (
            GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
        )
        _, (ok, message, _ack) = self._act(gs, "after-dialogue")
        assert ok is True, message

    def test_screen_button_change_remains_a_structural_boundary(self):
        gs = GameState()
        self._apply(gs, "screen-button")
        record = gs._act_transactions["screen-button"]
        record["interaction_type"] = "button"
        gs.push_event({"type": "narration", "text": "Panel opened."})

        changed = {"screens": ["preferences"], "interactions": []}
        gs._observe_transaction_settle_locked(screen=changed)

        assert "settle_observed_by" not in record
        assert record["settled_screen"] == changed

    def test_preferences_selection_change_settles_without_reissuing_menu(self):
        gs = GameState()
        initial = {"screens": ["menu"], "interactions": [{
            "id": "Mute All", "label": "Mute All", "type": "nav", "is_selected": False,
        }]}
        gs.push_event(dict(initial, type="screen_content"))
        self._apply(gs, "mute-toggle")
        record = gs._act_transactions["mute-toggle"]
        record["interaction_type"] = "nav"
        record["initial_screen_signature"] = gs._action_screen_signature(initial)
        unchanged = dict(initial)
        gs._observe_transaction_settle_locked(screen=unchanged)
        assert not record.get("settled_screen")
        changed = dict(initial, interactions=[dict(initial["interactions"][0], is_selected=True)])
        gs._observe_transaction_settle_locked(screen=changed)
        assert record["settled_screen"] == changed

    def test_the_settle_grace_still_has_to_elapse_after_an_outcome(self):
        """The boundary is supplied, never the quiet.

        Reversing this would settle an act inside the same interaction that
        produced its first line — the direction an earlier set of reverts was about.
        """
        gs = GameState()
        self._apply(gs, "mid-story")
        record = gs._act_transactions["mid-story"]
        gs.push_event({"type": "narration", "text": "The first line."})
        gs._last_shim_command_poll_at = time.monotonic()

        _, (ok, _message, ack) = self._act(gs, "too-soon")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert record["transaction_state"] == "applied"

    def test_a_state_burst_keeps_pushing_the_settle_boundary_out(self):
        """Direction 1 for the new types: stats/inventory are proof of life."""
        gs = GameState()
        self._apply(gs, "burst")
        record = gs._act_transactions["burst"]
        gs.push_event({"type": "narration", "text": "It begins."})
        first_boundary = record["settle_observed_at"]
        for index in range(5):
            time.sleep(0.02)
            gs.push_event({
                "type": "inventory_update", "inventory": [f"item {index}"],
            })
        assert record["settle_observed_at"] > first_boundary
        assert record["transaction_state"] == "applied"

    def test_a_command_result_alone_is_not_an_outcome_boundary(self):
        """The phantom-ok direction: an ack is not an effect.

        adapter-game 1896 lived this: two attributed command_results 100 s
        apart, no state event between them, four rejected acts in the gap.
        The shim acking a command it ran must never stand in for the game
        producing something, or the act-stall saga's silent no-ops become
        silent settles.
        """
        gs = GameState()
        self._apply(gs, "ack-only")
        record = gs._act_transactions["ack-only"]
        gs.push_event({
            "type": "command_result", "command": "resync", "success": True,
        })

        assert not record.get("settle_observed")
        gs._last_shim_command_poll_at = time.monotonic()
        record["last_event_at"] -= GameState._ACTION_APPLIED_IDLE_TTL + 1
        record["applied_elapsed_at"] -= GameState._ACTION_APPLIED_IDLE_TTL + 1

        _, (ok, _message, ack) = self._act(gs, "next")

        # Still inside the live-shim tier: the idle policy is untouched.
        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert ack["blocking_action_nonce"] == "ack-only"

    @pytest.mark.parametrize("override", [
        {}, {"interaction_type": "choice"}, {"wait_after_action": True},
        {"story_entry": True}, {"resolved_as": "choice"},
    ])
    def test_identical_navigation_requires_completed_native_action(self, override):
        gs = GameState()
        command, (ok, _, _) = self._act(gs, "page")
        assert ok
        assert gs.consume_command() == bound_act_command(gs, command)
        result = dict(type="command_result", command="act", nonce="page",
                      success=True, resolved_as="button", interaction_type="nav",
                      wait_after_action=False, story_entry=False, label=">", screen="menu")
        result.update(override)
        gs.push_event(result)
        record = gs._act_transactions["page"]
        assert gs._transaction_holds_admission_locked(record)
        gs.push_event(dict(type="navigation_completed", nonce="wrong"))
        assert gs._transaction_holds_admission_locked(record)
        gs.push_event(dict(type="navigation_completed", nonce="page"))
        assert gs._transaction_holds_admission_locked(record) is bool(override)
        if not override:
            assert record["settled_by"] == "navigation_completed"
            assert gs.get_action_transaction("page")["events"][0]["type"] == "command_result"
            _, (ok, message, _) = self._act(gs, "return")
            assert ok, message

    @pytest.mark.parametrize("wait_annotation", [True, False, None, "absent"])
    @pytest.mark.parametrize("story_annotation", [True, False, None, "absent"])
    def test_navigation_annotation_states_agree_with_handler(self, wait_annotation, story_annotation):
        from vnflight.handlers import navigation_receipt_completed
        gs = GameState()
        command, (ok, _, _) = self._act(gs, "page")
        assert ok
        assert gs.consume_command() == bound_act_command(gs, command)
        result = dict(type="command_result", command="act", nonce="page",
                      success=True, resolved_as="button", interaction_type="nav",
                      label=">", screen="menu")
        for key, value in (("wait_after_action", wait_annotation),
                           ("story_entry", story_annotation)):
            if value != "absent":
                result[key] = value
        gs.push_event(result)
        record = gs._act_transactions["page"]
        assert not navigation_receipt_completed(record)
        assert gs._transaction_holds_admission_locked(record)
        gs.push_event(dict(type="navigation_completed", nonce="page"))
        expected = wait_annotation is not True and story_annotation is not True
        assert navigation_receipt_completed(record) is expected
        assert (record["transaction_state"] == "settled") is expected
        assert gs._transaction_holds_admission_locked(record) is not expected
        # The shared policy reads the annotations; it never normalizes None
        # into False or changes an explicit story expectation.
        for key, value in (("wait_after_action", wait_annotation),
                           ("story_entry", story_annotation)):
            assert record.get(key) is (None if value == "absent" else value)

    def test_observation_progress_renews_admission_without_settling(self):
        """Visual pacing is live work, not a game-side outcome boundary."""
        gs = GameState()
        self._apply(gs, "scrolling")
        record = gs._act_transactions["scrolling"]
        idle = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
            + 1
        )
        record["last_event_at"] -= idle
        record["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at = time.monotonic()

        gs.push_event({
            "type": "observation_progress",
            "command": "act",
            "elapsed": 110.0,
            "phase": "nvl_scroll",
        })
        _, (ok, _message, ack) = self._act(gs, "too-soon")

        assert ok is False
        assert ack["reason"] == "action_in_flight"
        assert record["transaction_state"] == "applied"
        assert not record.get("settle_observed")
        assert record["events"][-1]["type"] == "observation_progress"

    def test_observation_lease_still_expires_after_progress_stops(self):
        gs = GameState()
        self._apply(gs, "stalled-scroll")
        record = gs._act_transactions["stalled-scroll"]
        gs.push_event({
            "type": "observation_progress",
            "command": "act",
            "elapsed": 10.0,
            "phase": "nvl_scroll",
        })
        idle = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
            + 1
        )
        record["last_event_at"] -= idle
        gs._last_shim_command_poll_at = time.monotonic()

        _, (ok, message, ack) = self._act(gs, "after-stall")

        assert ok is True, message
        assert ack["transaction_state"] == "accepted"
        assert record["gate_released_by"] == "idle_ttl_live_shim"

    def test_an_unattributed_event_never_supplies_a_boundary(self):
        """The earlier false-settle direction stays closed.

        Neither a bookkeeping event type nor story arriving with no active
        action may settle an applied record.
        """
        gs = GameState()
        self._apply(gs, "waiting")
        record = gs._act_transactions["waiting"]

        # Not an action event type at all (the shim's context/heartbeat traffic).
        gs.push_event({"type": "context", "context": "in_game"})
        assert not record.get("settle_observed")

        # A story event with the active pointer cleared and the post-settle
        # attribution window shut: attributed to nothing, so it settles nothing.
        gs._active_action_nonce = None
        gs._last_settled_action_nonce = None
        gs.push_event({"type": "narration", "text": "Somebody else's line."})

        assert not record.get("settle_observed")
        assert record["transaction_state"] == "applied"

    def test_output_before_the_apply_is_not_an_outcome(self):
        """``applied`` is the floor: pre-ack output predates the effect."""
        gs = GameState()
        command, (ok, _message, _ack) = self._act(gs, "dispatched")
        assert ok is True
        assert gs.consume_command() == bound_act_command(gs, command)
        record = gs._act_transactions["dispatched"]
        assert record["transaction_state"] == "accepted"

        gs.push_event({"type": "narration", "text": "Still the old scene."})

        assert not record.get("settle_observed")

    def test_the_outcome_marker_never_reaches_the_transaction_view(self):
        gs = GameState()
        self._apply(gs, "internal")
        gs.push_event({"type": "narration", "text": "Something happened."})

        view = gs.get_action_transaction("internal")

        assert "settle_observed_by" not in view
        assert "settle_observed" not in view

    # -- Silence never fabricates a story boundary -------------------------

    def test_a_dead_shims_released_record_stays_recoverable(self):
        gs = GameState()
        self._apply(gs, "dead-game")
        record = gs._act_transactions["dead-game"]
        ttl = GameState._ACTION_APPLIED_IDLE_TTL
        # The shim applied the act and the process then died.
        record["last_event_at"] -= ttl + 1
        record["applied_elapsed_at"] -= ttl + 1
        gs._last_shim_command_poll_at -= ttl + 1

        released = gs.get_action_transaction("dead-game")
        assert released["transaction_state"] == "applied"
        assert released["admission_open"] is True

        # Even an arbitrarily long pause is not evidence that story output is
        # complete. Process death is handled by slot reaping/free instead.
        record["gate_released_at"] -= 24 * 60 * 60
        view = gs.get_action_transaction("dead-game")

        assert view["transaction_state"] == "applied"
        assert view["pending"] is True
        assert view["admission_open"] is True
        assert [event["type"] for event in view["events"]] == ["command_result"]
        assert gs.acknowledge_action_events(
            "dead-game", view["delivery_end"]) == "ok"
        assert gs._act_transactions["dead-game"].get("compacted") is not True

    def test_late_story_after_a_long_release_remains_action_scoped(self):
        gs = GameState()
        self._apply(gs, "quiet-live")
        record = gs._act_transactions["quiet-live"]
        ttl = GameState._ACTION_APPLIED_IDLE_TTL
        live_budget = ttl * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        record["last_event_at"] -= live_budget + 1
        record["applied_elapsed_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()

        released = gs.get_action_transaction("quiet-live")
        assert released["admission_open"] is True
        assert released["released_by"] == "idle_ttl_live_shim"

        record["gate_released_at"] -= 24 * 60 * 60
        gs.push_event({"type": "narration", "text": "Still this action."})
        view = gs.get_action_transaction("quiet-live")

        assert view["transaction_state"] == "applied"
        assert "admission_open" not in view
        assert any(
            event.get("text") == "Still this action."
            for event in view["events"]
        )

    def test_story_resuming_after_release_revokes_the_gate(self):
        """Resumed output closes provisional admission without settling."""
        gs = GameState()
        self._apply(gs, "slow-scene")
        record = gs._act_transactions["slow-scene"]
        ttl = GameState._ACTION_APPLIED_IDLE_TTL
        record["last_event_at"] -= ttl + 1
        record["applied_elapsed_at"] -= ttl + 1
        gs._last_shim_command_poll_at -= ttl + 1
        assert gs.get_action_transaction("slow-scene")["admission_open"] is True

        gs.push_event({"type": "narration", "text": "It was only a pause."})

        # The record starts a fresh idle budget from this line.
        assert record.get("gate_released") is None
        assert record.get("gate_released_at") is None
        view = gs.get_action_transaction("slow-scene")
        assert view["transaction_state"] == "applied"
        assert view["pending"] is True
        assert "admission_open" not in view
        assert any(
            event.get("text") == "It was only a pause."
            for event in view["events"]
        )

    def test_undispatched_result_cannot_apply_or_drop_a_queued_act(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "undispatched-result", 917)
        command, (ok, message, _ack) = self._act(gs, "not-served")
        assert ok is True, message

        gs.push_event({
            "type": "command_result", "command": "act",
            "nonce": "not-served", "success": True,
            "resolved_as": "choice", "label": "Go",
        })

        record = gs._act_transactions["not-served"]
        assert record["transaction_state"] == "accepted"
        assert record["events"] == []
        assert gs.pending_commands == [command]
        assert gs.transcript[-1]["ignored_reason"] == "act_not_dispatched"
        assert gs.consume_command() == bound_act_command(gs, command)

    # -- The acceptance/revocation race -----------------------------------

    def test_an_event_during_acceptance_rejects_the_stale_action(
        self, tmp_path, monkeypatch,
    ):
        """A probe.

        Acceptance is decided under the state lock, persisted OFF it, then
        committed under it again.  A story event landing in that window
        revoked the idle release the acceptance had been granted on, leaving
        two live records that the gate-conditional supersede never cleaned up.
        """
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "accept-race", 918)
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        prior["last_event_at"] -= live_budget + 1
        prior["applied_elapsed_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()
        assert gs.consume_command() is None
        assert prior["gate_released"] is True
        released_at = prior["gate_released_at"]

        original_persist = gs._persist_transaction
        raced: list[bool] = []

        def racing_persist(record):
            result = original_persist(record)
            if record.get("action_nonce") == "next" and not raced:
                raced.append(True)
                gs.push_event({
                    "type": "narration", "text": "Resumed mid-acceptance.",
                })
            return result

        monkeypatch.setattr(gs, "_persist_transaction", racing_persist)
        _command, (ok, message, ack) = self._act(gs, "next")

        assert ok is False
        assert "interaction changed" in message
        assert ack["reason"] == "stale_surface"
        assert raced == [True]
        live = [
            record["action_nonce"]
            for record in gs._act_transactions.values()
            if record["transaction_state"] in {"accepted", "applied"}
            and not record.get("gate_released")
        ]
        assert live == ["prior"]
        assert prior.get("gate_released") is None
        assert released_at is not None
        assert gs._act_transactions["next"]["transaction_state"] == "failed"
        assert gs.pending_commands == []
        # The resumed line still belongs to the older transaction.
        assert any(
            event.get("text") == "Resumed mid-acceptance."
            for event in gs.get_action_transaction("prior")["events"]
        )

    def test_replacement_request_during_acceptance_rejects_stale_choice(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "choice-race", 919)
        gs.set_pending_request({
            "type": "choice_request", "id": "old-choice",
            "choices": [{"index": 1, "text": "Old"}],
        })
        original_persist = gs._persist_transaction

        def racing_persist(record):
            result = original_persist(record)
            if record.get("action_nonce") == "stale-choice":
                gs.set_pending_request({
                    "type": "choice_request", "id": "replacement",
                    "choices": [{"index": 1, "text": "New"}],
                })
            return result

        monkeypatch.setattr(gs, "_persist_transaction", racing_persist)
        _command, (ok, _message, ack) = self._act(gs, "stale-choice")

        assert ok is False
        assert ack["reason"] == "stale_surface"
        assert gs.pending_commands == []
        assert gs.pending_request["id"] == "replacement"

    def test_choice_enrichment_during_acceptance_rejects_stale_target(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "choice-enrichment-race", 921)
        gs.set_pending_request({
            "type": "choice_request", "id": "same-choice",
            "choices": [{"index": 1, "text": "Old"}],
        })
        original_persist = gs._persist_transaction

        def racing_persist(record):
            result = original_persist(record)
            if record.get("action_nonce") == "stale-enrichment":
                gs.set_pending_request({
                    "type": "choice_request", "id": "same-choice",
                    "choices": [{"index": 1, "text": "Changed"}],
                })
            return result

        monkeypatch.setattr(gs, "_persist_transaction", racing_persist)
        _command, (ok, _message, ack) = self._act(gs, "stale-enrichment")

        assert ok is False
        assert ack["reason"] == "stale_surface"
        assert gs.pending_commands == []

    def test_stale_rejection_must_reach_disk_before_deduplication(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "stale-write-retry", 920)
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        idle = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
            + 1
        )
        prior["last_event_at"] -= idle
        prior["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle
        assert gs.consume_command() is None
        original_persist = gs._persist_transaction
        injected_event = False
        failed_correction = False

        def racing_persist(record):
            nonlocal injected_event, failed_correction
            if (
                record.get("action_nonce") == "next"
                and record.get("transaction_state") == "accepted"
                and not injected_event
            ):
                result = original_persist(record)
                injected_event = True
                gs.push_event({"type": "narration", "text": "Resumed."})
                return result
            if (
                record.get("action_nonce") == "next"
                and record.get("transaction_state") == "failed"
                and not failed_correction
            ):
                failed_correction = True
                return False
            return original_persist(record)

        monkeypatch.setattr(gs, "_persist_transaction", racing_persist)
        _command, (ok, _message, ack) = self._act(gs, "next")
        assert ok is False
        assert ack["transaction_state"] == "acceptance_unknown"
        assert ack["pending"] is True

        _command, (ok, _message, retry) = self._act(gs, "next")
        assert ok is False
        assert retry["reason"] == "stale_surface"
        assert retry["deduplicated"] is True

        restarted = GameState()
        restarted.configure_identity(1, "stale-write-retry", 920)
        assert restarted._act_transactions["next"]["transaction_state"] == (
            "failed"
        )
        assert all(
            command.get("nonce") != "next"
            for command in restarted.pending_commands
        )

    def test_dispatched_abandoned_acts_never_outgrow_the_registry_bound(
        self, tmp_path, monkeypatch,
    ):
        """A registry probe, in the form the bridge accepts.

        The first version injected act RESULTS for commands the simulated
        shim had never polled; a later fix rightly made the bridge ignore
        undispatched results, which made the probe vacuous, so it was deleted.
        The finding it measured is real, though (296 records against a bound
        of 256), so this is the same probe driven through a genuine dispatch:
        300 acts, each leased by `consume_command()` and applied, and each
        then abandoned — the game stops attributing anything to it.

        Bounding depends on dispatch settling the prior as
        `superseded_after_idle`, and on a journal to spill settled-but-
        undrained records into.  Only the newest records may still be pending.
        """
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "registry-bound", 917)
        ttl = GameState._ACTION_APPLIED_IDLE_TTL
        for index in range(300):
            nonce = "act-{}".format(index)
            command, (ok, message, _ack) = self._act(gs, nonce)
            assert ok is True, message
            # A real lease: the shim polled for this command and reported it.
            assert gs.consume_command() == bound_act_command(gs, command)
            gs.push_event({
                "type": "command_result", "command": "act", "nonce": nonce,
                "success": True, "resolved_as": "choice", "label": "Go",
            })
            # ...and is then never heard from again.  Age every clock,
            # including the poll heartbeat consume_command just stamped, so
            # the next act is admitted over a genuinely idle predecessor.
            for record in gs._act_transactions.values():
                for key in ("last_event_at", "applied_elapsed_at", "gate_released_at"):
                    if record.get(key):
                        record[key] -= ttl + 1
            gs._last_shim_command_poll_at -= ttl + 1

        assert len(gs._act_transactions) <= GameState._MAX_ACT_TRANSACTIONS
        still_pending = [
            record for record in gs._act_transactions.values()
            if GameState._transaction_pending(
                str(record.get("transaction_state", "accepted")))
        ]
        assert len(still_pending) <= 2, [
            record.get("action_nonce") for record in still_pending
        ]
