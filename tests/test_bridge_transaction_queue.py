"""Tests for vnflight.bridge — queued act cancellation matrix, lease recovery, and transaction diagnostics."""

from credential_helpers import bound_act_command
import json
import threading
import time
from collections import OrderedDict
import pytest
from vnflight.bridge import (
    GameState,
    TransactionJournalError,
)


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


    # -- The cancellation matrix ------------------------------------------
    #
    # One test per direction of the review's matrix.  The rule under test is
    # A queued act is cancelled only when the canonical actionable surface or
    # request identity changed under it. Narration, context-only state and an
    # explicitly marked resync leave it resolvable.

    MENU_A = {
        "type": "game_state",
        "interactions": [{
            "id": "map", "display_label": "Map", "type": "nav",
            "disabled": False, "source": "button", "screen": "hud",
            "index": 1, "aliases": ["Travel", "Map"],
            "original_label": "World map",
            "action_names": ["ShowMenu"],
            "action_strs": ["ShowMenu screen=map"],
        }],
        "screen_buttons": [{
            "label": "Map", "screen": "hud", "actions": ["ShowMenu"],
            "is_disabled": False, "index": 1,
            "action_strs": ["ShowMenu screen=map"],
        }],
        "choices": ["Go north"],
        "stats": {"hp": 10},
    }
    REQUEST_A = {
        "type": "choice_request", "id": "r1",
        "choices": [{"id": "north", "label": "Go north"}],
        "full_items": [{"label": "Go north", "is_disabled": False}],
    }

    def _queued_successor(self, gs, *, request=None, menu=None):
        """A released prior plus an accepted, undispatched successor."""
        gs.push_event(dict(menu or self.MENU_A))
        if request is not None:
            gs.set_pending_request(dict(request))
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        prior["last_event_at"] -= idle
        prior["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle
        command, (ok, message, _ack) = self._act(gs, "successor")
        assert ok is True, message
        assert gs.pending_commands == [command]
        assert prior.get("gate_released") is True
        return prior, command

    def _assert_kept(self, gs, command):
        successor = gs._act_transactions["successor"]
        assert successor["transaction_state"] == "accepted", successor
        assert successor.get("reason") is None
        assert gs.pending_commands == [command]
        assert gs.consume_command() == bound_act_command(gs, command)

    def _assert_cancelled(self, gs):
        successor = gs._act_transactions["successor"]
        assert successor["transaction_state"] == "failed", successor
        assert successor["reason"] == "admission_revoked_before_dispatch"
        assert gs.pending_commands == []
        return successor

    def test_a_replaced_menu_cancels_the_queued_successor(self):
        """(a) menu A -> menu B: the act's target genuinely went away."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs)

        gs.push_event(dict(
            self.MENU_A, choices=["Go SOUTH"],
        ))

        successor = self._assert_cancelled(gs)
        # The diagnostic has to match the contract: the same revocation also
        # CLOSES admission, so "act again" on its own sent the caller into a
        # 409 (a review probed exactly that).
        error = successor["error"]
        assert "screen changed" in error and "state" in error and "wait" in error
        assert "nonce" not in error and len(error) <= 120
        _command, (ok, _message, retry) = self._act(gs, "too-soon")
        assert ok is False
        assert retry["reason"] == "action_in_flight"

    def test_an_identical_enrichment_rerender_keeps_the_successor(self):
        """(b1) same request id, byte-identical content."""
        gs = GameState()
        _prior, command = self._queued_successor(gs, request=self.REQUEST_A)

        gs.set_pending_request(dict(self.REQUEST_A))

        self._assert_kept(gs, command)

    def test_identical_menu_content_under_a_new_request_id_cancels_the_act(
        self,
    ):
        """A new id owns a new value_map, even if its labels happen to match."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs, request=self.REQUEST_A)

        gs.set_pending_request(dict(self.REQUEST_A, id="r2"))

        self._assert_cancelled(gs)

    def test_a_replaced_menu_cancels_an_ordinary_queued_act(self):
        """The accept-to-dispatch race does not require an idle predecessor."""
        gs = GameState()
        gs.push_event(dict(self.MENU_A))
        command, (ok, message, _ack) = self._act(gs, "ordinary")
        assert ok is True, message
        assert gs.pending_commands == [command]

        gs.push_event(dict(
            self.MENU_A, choices=["Go SOUTH"],
        ))

        record = gs._act_transactions["ordinary"]
        assert record["transaction_state"] == "failed"
        assert record["reason"] == "admission_revoked_before_dispatch"
        assert gs.pending_commands == []
        assert gs.consume_command() is None

    def test_an_explicit_resync_of_the_same_menu_keeps_the_successor(self):
        gs = GameState()
        _prior, command = self._queued_successor(gs, request=self.REQUEST_A)

        gs.set_pending_request(dict(
            self.REQUEST_A,
            id="r2",
            reissued_from_request_id="r1",
            reissue_root_request_id="r1",
        ))

        gs.set_pending_request(dict(
            self.REQUEST_A,
            id="r3",
            reissued_from_request_id="r2",
            reissue_root_request_id="r1",
        ))

        self._assert_kept(gs, command)

    def test_a_new_request_id_with_different_content_still_cancels(self):
        """(b2) must not weaken (a): a genuinely replaced menu still cancels."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs, request=self.REQUEST_A)

        gs.set_pending_request({
            "type": "choice_request", "id": "r2",
            "choices": [{"id": "south", "label": "Go SOUTH"}],
        })

        self._assert_cancelled(gs)

    def test_an_identical_game_state_repush_keeps_the_successor(self):
        """(b3) the scraper re-pushing the same screen is not a change."""
        gs = GameState()
        _prior, command = self._queued_successor(gs)

        gs.push_event(dict(self.MENU_A))

        self._assert_kept(gs, command)

    def test_a_stats_only_game_state_change_keeps_the_successor(self):
        """(b4) a stat ticked; the menu did not."""
        gs = GameState()
        _prior, command = self._queued_successor(gs)

        gs.push_event(dict(self.MENU_A, stats={"hp": 9}))

        self._assert_kept(gs, command)

    def test_request_context_only_change_keeps_the_successor(self):
        gs = GameState()
        request = dict(self.REQUEST_A, stats={"hp": 10}, inventory=["key"])
        _prior, command = self._queued_successor(gs, request=request)

        gs.set_pending_request(dict(
            request, stats={"hp": 9}, inventory=["key", "coin"],
        ))

        self._assert_kept(gs, command)

    def test_unknown_request_scalar_change_keeps_the_successor(self):
        """New decision-context fields do not silently widen cancellation."""
        gs = GameState()
        request = dict(self.REQUEST_A, future_context="before")
        _prior, command = self._queued_successor(gs, request=request)

        gs.set_pending_request(dict(request, future_context="after"))

        self._assert_kept(gs, command)

    @pytest.mark.parametrize("key", [
        "interactions", "screen_buttons", "promoted_buttons", "choices",
    ])
    def test_absent_and_empty_request_target_lists_match(self, key):
        """Optional fallback-list representation is not an actionable change."""
        request = {"type": "input_request", "id": "r1"}
        with_empty = dict(request, **{key: []})

        assert GameState._actionable_request_signature(request) == (
            GameState._actionable_request_signature(with_empty)
        )

    def test_request_type_change_cancels_the_successor(self):
        """The request family remains part of the actionable contract."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs, request=self.REQUEST_A)

        gs.set_pending_request(dict(self.REQUEST_A, type="input_request"))

        self._assert_cancelled(gs)

    def test_narration_under_a_stable_choice_set_keeps_the_successor(self):
        """(c) resumed story revokes the GATE but must not cancel the act.

        An earlier rule cancelled on any attributed event.  Resumed output is proof
        the prior transaction is alive — so closing admission is right — but
        it is no evidence at all that the successor's target went away.
        """
        gs = GameState()
        prior, command = self._queued_successor(gs)

        gs.push_event({"type": "narration", "text": "The prior act resumes."})

        # The revoke half of the earlier rule stays: admission is closed again...
        assert prior.get("gate_released") is None
        assert prior["transaction_state"] == "applied"
        _command, (ok, _message, blocked) = self._act(gs, "third")
        assert ok is False
        assert blocked["reason"] == "action_in_flight"
        # ...and the resumed line still belongs to the prior transaction.
        assert any(
            event.get("text") == "The prior act resumes."
            for event in gs.get_action_transaction("prior")["events"]
        )
        # ...but the already-admitted successor is still dispatchable.
        self._assert_kept(gs, command)

    def test_a_canonical_interaction_delta_cancels_the_successor(self):
        """The shim resolves against interactions, including aliases/state."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs)

        gs.push_event(dict(self.MENU_A, interactions=[
            {
                "id": "map", "display_label": "Map", "type": "nav",
                "disabled": True, "source": "button", "screen": "hud",
                "index": None, "aliases": ["Travel", "Map"],
                "original_label": "World map",
                "action_names": ["ShowMenu"],
                "action_strs": ["ShowMenu screen=map"],
            },
        ]))

        self._assert_cancelled(gs)

    def test_a_selected_interaction_annotation_delta_refuses_dispatch(self):
        """Annotations distinguish otherwise identical choices in a decision."""
        gs = GameState()
        _prior, command = self._queued_successor(gs)

        annotated = dict(self.MENU_A)
        annotated["interactions"] = [dict(
            self.MENU_A["interactions"][0],
            annotation="[roll: 8 + 3 = 11]",
        )]
        gs.push_event(annotated)

        # The legacy surface projection excludes annotations, but admission's
        # decision identity includes them. Dispatch must never reinterpret the
        # original numbered choice as the newly annotated one.
        assert gs.consume_command() is None
        successor = gs.get_action_transaction("successor")
        assert successor["transaction_state"] == "failed"
        assert successor["reason"] == "timeline_superseded"

    def test_button_and_choice_annotations_keep_the_successor(self):
        """Shim presentation metadata can appear on either fallback list."""
        gs = GameState()
        initial = dict(
            self.MENU_A,
            choices=[{"id": "north", "label": "Go north"}],
        )
        _prior, command = self._queued_successor(gs, menu=initial)

        annotated = dict(initial)
        annotated["screen_buttons"] = [dict(
            self.MENU_A["screen_buttons"][0],
            annotation="[roll: 8 + 3 = 11]",
            category="navigation",
        )]
        annotated["choices"] = [{
            "id": "north", "label": "Go north",
            "annotation": "[roll: 8 + 3 = 11]",
        }]
        gs.push_event(annotated)

        self._assert_kept(gs, command)

    def test_request_annotations_keep_the_successor(self):
        """Choice annotations in request choices/full_items are contextual."""
        gs = GameState()
        _prior, command = self._queued_successor(gs, request=self.REQUEST_A)

        gs.set_pending_request(dict(
            self.REQUEST_A,
            choices=[{
                "id": "north", "label": "Go north",
                "annotation": "[roll: 8 + 3 = 11]",
            }],
            full_items=[{
                "label": "Go north", "is_disabled": False,
                "annotation": "[roll: 8 + 3 = 11]",
            }],
        ))

        self._assert_kept(gs, command)

    def test_alias_reordering_keeps_the_successor(self):
        """Aliases are matched by membership, not provider ordering."""
        gs = GameState()
        _prior, command = self._queued_successor(gs)

        rerender = dict(self.MENU_A)
        rerender["interactions"] = [dict(
            self.MENU_A["interactions"][0], aliases=["Map", "Travel"],
        )]
        gs.push_event(rerender)

        self._assert_kept(gs, command)

    def test_original_label_delta_cancels_the_successor(self):
        """The shim uses original_label during transformed-label fallback."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs)

        rerender = dict(self.MENU_A)
        rerender["interactions"] = [dict(
            self.MENU_A["interactions"][0], original_label="Local map",
        )]
        gs.push_event(rerender)

        self._assert_cancelled(gs)

    def test_action_string_delta_cancels_the_successor(self):
        """A changed action value can execute a different target."""
        gs = GameState()
        _prior, _command = self._queued_successor(gs)

        rerender = dict(self.MENU_A)
        rerender["interactions"] = [dict(
            self.MENU_A["interactions"][0],
            action_strs=["ShowMenu screen=local_map"],
        )]
        gs.push_event(rerender)

        self._assert_cancelled(gs)

    def test_a_dispatched_successor_is_never_cancelled(self):
        """(d) after dispatch the shim owns the act; it may already have landed."""
        gs = GameState()
        _prior, command = self._queued_successor(gs)
        assert gs.consume_command() == bound_act_command(gs, command)

        gs.push_event(dict(
            self.MENU_A, choices=["Go SOUTH"],
        ))
        gs.push_event({"type": "narration", "text": "Anything at all."})

        successor = gs._act_transactions["successor"]
        assert successor["transaction_state"] == "accepted"
        assert successor["dispatched"] is True
        assert successor.get("reason") is None

    def test_a_surface_change_cancels_with_the_active_pointer_elsewhere(self):
        """The cancellers sweep the registry, as the idle reaper already does.

        A released prior can sit in the registry while `_active_action_nonce`
        is None (a failed sibling cleared it, a reconstruction rebuilt more
        than one live record).  Keying the canceller on that pointer left the
        successor accepted against a replaced menu.
        """
        gs = GameState()
        _prior, _command = self._queued_successor(gs)
        gs._active_action_nonce = None

        gs.push_event(dict(
            self.MENU_A, choices=["Go SOUTH"],
        ))

        self._assert_cancelled(gs)

    def test_post_acceptance_request_enrichment_cancels_stale_successor(self):
        gs = GameState()
        gs.set_pending_request({
            "type": "choice_request", "id": "same-choice",
            "choices": [{"id": "route", "label": "Old"}],
        })
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        prior["last_event_at"] -= idle
        prior["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle
        command, (ok, message, _ack) = self._act(gs, "successor")
        assert ok is True, message
        assert gs.pending_commands == [command]

        gs.set_pending_request({
            "type": "choice_request", "id": "same-choice",
            "choices": [{"id": "route", "label": "Changed"}],
        })

        assert gs.pending_commands == []
        successor = gs._act_transactions["successor"]
        assert successor["transaction_state"] == "failed"
        assert successor["reason"] == "admission_revoked_before_dispatch"
        _command, (ok, _message, retry) = self._act(gs, "enrichment-too-soon")
        assert ok is False
        assert retry["reason"] == "action_in_flight"

    def test_post_acceptance_button_surface_change_cancels_stale_successor(self):
        gs = GameState()
        gs.push_event({
            "type": "game_state",
            "screen_buttons": [{
                "label": "Old", "screen": "hud", "actions": ["Jump"],
                "is_disabled": False, "index": 1,
                "action_strs": ["Jump target=old"],
            }],
        })
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        prior["last_event_at"] -= idle
        prior["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle
        command, (ok, message, _ack) = self._act(gs, "successor")
        assert ok is True, message
        assert gs.pending_commands == [command]

        gs.push_event({
            "type": "game_state",
            "screen_buttons": [{
                "label": "Changed", "screen": "hud", "actions": ["Jump"],
                "is_disabled": False, "index": 1,
                "action_strs": ["Jump target=changed"],
            }],
        })

        assert gs.pending_commands == []
        successor = gs._act_transactions["successor"]
        assert successor["transaction_state"] == "failed"
        assert successor["reason"] == "admission_revoked_before_dispatch"

    def test_duplicate_prior_result_does_not_cancel_a_queued_successor(self):
        gs = GameState()
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        prior["last_event_at"] -= idle
        prior["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle
        command, (ok, message, _ack) = self._act(gs, "successor")
        assert ok is True, message

        gs.push_event({
            "type": "command_result", "command": "act", "nonce": "prior",
            "success": True, "resolved_as": "choice",
        })

        assert gs.transcript[-1]["ignored_reason"] == (
            "act_result_already_recorded"
        )
        assert gs.pending_commands == [command]
        assert gs._act_transactions["successor"]["transaction_state"] == (
            "accepted"
        )

    def test_dispatch_supersedes_a_live_prior_without_the_gate_flag(self):
        """The supersede is a defense, so it cannot depend on flag timing."""
        gs = GameState()
        self._apply(gs, "prior")
        prior = gs._act_transactions["prior"]
        ttl = GameState._ACTION_APPLIED_IDLE_TTL
        prior["last_event_at"] -= ttl + 1
        prior["applied_elapsed_at"] -= ttl + 1
        gs._last_shim_command_poll_at -= ttl + 1
        command, (ok, message, _ack) = self._act(gs, "next")
        assert ok is True, message
        # Whatever cleared the flag (a revocation the commit could not see, a
        # reconstruction that rebuilt two live records), the invariant holds.
        for key in ("gate_released", "gate_released_by", "gate_released_at"):
            prior.pop(key, None)

        assert gs.consume_command() == bound_act_command(gs, command)

        assert prior["transaction_state"] == "settled"
        assert prior["settled_by"] == "superseded_by_next_act"
        assert gs._active_action_nonce == "next"

    def test_ack_cannot_compact_a_gate_released_transaction(self):
        gs = GameState()
        self._apply(gs, "ack-before-resume")
        record = gs._act_transactions["ack-before-resume"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        record["last_event_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()
        view = gs.get_action_transaction("ack-before-resume")
        # The documented admission contract, not the internal flag.
        assert view["admission_open"] is True
        assert view["released_by"] == "idle_ttl_live_shim"
        assert "gate_released" not in view

        assert gs.acknowledge_action_events(
            "ack-before-resume", view["delivery_end"]
        ) == "ok"
        assert record.get("compacted") is not True
        gs.push_event({"type": "narration", "text": "Late after ack."})

        replay = gs.get_action_transaction("ack-before-resume")
        assert any(
            event.get("text") == "Late after ack."
            for event in replay["events"]
        )

    def test_resumed_output_durably_revokes_idle_gate_release(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "gate-revocation", 811)
        self._apply(gs, "pause")
        record = gs._act_transactions["pause"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        record["last_event_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()
        assert gs.consume_command() is None
        gs.push_event({"type": "narration", "text": "Back."})
        assert record.get("gate_released") is None

        restarted = GameState()
        restarted.configure_identity(1, "gate-revocation", 811)

        recovered = restarted._act_transactions["pause"]
        assert recovered["transaction_state"] == "applied"
        assert recovered.get("gate_released") is None

    def test_next_dispatched_act_closes_a_timeout_attribution_tail(self):
        gs = GameState()
        self._apply(gs, "timed-out")
        old = gs._act_transactions["timed-out"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        old["last_event_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()
        assert gs.consume_command() is None

        command, (ok, message, _ack) = self._act(gs, "next")
        assert ok is True, message
        assert gs.consume_command() == bound_act_command(gs, command)
        assert old["transaction_state"] == "settled"
        assert old["settled_by"] == "superseded_after_idle"
        gs.push_event({"type": "narration", "text": "New action output."})

        assert gs.transcript[-1]["action_id"] == (
            gs._act_transactions["next"]["action_id"]
        )
        assert not any(
            event.get("text") == "New action output."
            for event in gs.get_action_transaction("timed-out")["events"]
        )

    def test_restart_preserves_act_accepted_through_an_idle_gate(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "gate-accept-restart", 812)
        self._apply(gs, "old")
        old = gs._act_transactions["old"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        old["last_event_at"] -= live_budget + 1
        gs._last_shim_command_poll_at = time.monotonic()
        command, (ok, message, _ack) = self._act(gs, "new")
        assert ok is True, message
        assert old["gate_released"] is True

        restarted = GameState()
        restarted.configure_identity(1, "gate-accept-restart", 812)

        assert restarted._active_action_nonce == 'old'
        assert restarted.pending_commands == [command]
        assert restarted.consume_command() is None
        assert restarted.get_action_transaction('new')['transaction_state'] == 'failed'
        # An undispatched abandoned decision must not settle the prior act.
        assert restarted._act_transactions['old']['transaction_state'] == 'applied'

    def test_resumed_events_reset_the_idle_clock_under_a_live_shim(self):
        """Direction 4: silence just short of tier 2, then the story speaks."""
        gs = GameState()
        self._apply(gs, "long-pause")
        record = gs._act_transactions["long-pause"]
        live_budget = (
            GameState._ACTION_APPLIED_IDLE_TTL
            * GameState._ACTION_LIVE_SHIM_IDLE_MULTIPLIER
        )
        almost = time.monotonic() - live_budget * 0.975
        record["last_event_at"] = almost
        record["applied_elapsed_at"] = almost
        gs._last_shim_command_poll_at = time.monotonic()

        gs.push_event({"type": "narration", "text": "...and then it spoke."})

        assert record["transaction_state"] == "applied"
        assert record.get("settled_by") is None
        assert record["last_event_at"] > almost
        _, (ok, _message, ack) = self._act(gs, "still-blocked")
        assert ok is False
        assert ack["reason"] == "action_in_flight"

    def test_a_shim_that_never_polled_counts_as_abandoned(self):
        """Never-polled is the MOST abandoned state, not an exemption."""
        gs = GameState()
        assert GameState()._last_shim_command_poll_at is None
        self._apply(gs, "never-polled")
        record = gs._act_transactions["never-polled"]
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        record["last_event_at"] -= idle
        record["applied_elapsed_at"] -= idle
        # consume_command() in _apply is what normally stamps the heartbeat;
        # clear it back to the constructor's default.
        gs._last_shim_command_poll_at = None

        _, (ok, message, _ack) = self._act(gs, "after-never-polled")

        assert ok is True, message
        assert record["gate_released_by"] == "abandoned_shim"

    def test_slot_assignment_stamps_the_shim_heartbeat(
        self, tmp_path, monkeypatch,
    ):
        """configure_identity and consume_command are its only two stampers."""
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "heartbeat", 4321)
        assert gs._last_shim_command_poll_at > 0

    def test_idle_applied_records_are_reaped_by_the_transaction_read(self):
        """The sweep runs from the same opportunistic sites as the lease TTL."""
        gs = GameState()
        self._apply(gs, "orphan")
        record = gs._act_transactions["orphan"]
        # An applied record the active pointer no longer refers to (a restart
        # reconstruction, or an active nonce cleared by a failed sibling).
        gs._active_action_nonce = None
        idle = GameState._ACTION_APPLIED_IDLE_TTL + 1
        record["last_event_at"] -= idle
        record["applied_elapsed_at"] -= idle
        gs._last_shim_command_poll_at -= idle

        view = gs.get_action_transaction("orphan")

        assert view["transaction_state"] == "applied"
        assert view["admission_open"] is True
        assert view["released_by"] == "abandoned_shim"
        assert "gate_released" not in view
        assert "gate_released_by" not in view

    # -- HIGH-4: leases are bounded ---------------------------------------

    def test_dispatched_act_is_not_reserved_again_immediately(self):
        gs = GameState()
        command, (ok, _, _) = self._act(gs, "leased")
        assert ok is True
        assert gs.consume_command() == bound_act_command(gs, command)
        # The shim polls several times a second; re-serving every time made
        # its result cache the only thing preventing double execution.
        assert gs.consume_command() is None
        assert gs.consume_command() is None

    def test_lease_is_reserved_again_after_the_reserve_delay(self):
        gs = GameState()
        command, _ = self._act(gs, "leased")
        assert gs.consume_command() == bound_act_command(gs, command)
        gs._act_transactions["leased"]["reserved_at"] -= (
            GameState._ACTION_LEASE_RESERVE_DELAY + 1)

        assert gs.consume_command() == bound_act_command(gs, command)

    def test_expired_lease_keeps_transaction_unconfirmed_and_admission_closed(self):
        gs = GameState()
        command, _ = self._act(gs, "lost-result")
        assert gs.consume_command() == bound_act_command(gs, command)
        gs._act_transactions["lost-result"]["dispatched_at"] -= (
            GameState._ACTION_LEASE_TTL + 1)

        assert gs.consume_command() is None
        record = gs._act_transactions["lost-result"]
        assert record["transaction_state"] == "accepted"
        assert record["reason"] == "shim_result_unconfirmed"
        assert gs.pending_commands == [command]

    def test_transaction_read_expires_a_lost_shim_lease(self):
        gs = GameState()
        command, _ = self._act(gs, "lost-reader")
        assert gs.consume_command() == bound_act_command(gs, command)
        gs._act_transactions["lost-reader"]["dispatched_at"] -= (
            GameState._ACTION_LEASE_TTL + 1)

        view = gs.get_action_transaction("lost-reader")

        assert view["transaction_state"] == "accepted"
        assert view["reason"] == "shim_result_unconfirmed"
        assert gs.pending_commands == [command]

        _, (ok, message, ack) = self._act(gs, "after-expiry")
        assert ok is False
        assert ack["reason"] == "action_recovery_required"
        assert ack["recovery_required"] and not ack["retry_safe"]
        assert "ask the game owner to stop" in message

    def test_unknown_transaction_read_persists_other_expired_lease(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "unknown-expiry", 4245)
        command, _ = self._act(gs, "real")
        assert gs.consume_command() == bound_act_command(gs, command)
        gs._act_transactions["real"]["dispatched_at"] -= (
            GameState._ACTION_LEASE_TTL + 1)

        assert gs.get_action_transaction("missing") is None
        restarted = GameState()
        restarted.configure_identity(1, "unknown-expiry", 4245)

        assert restarted._act_transactions["real"]["transaction_state"] == "accepted"
        assert restarted.consume_command() is None
        assert restarted.get_action_transaction('real')['outcome_unconfirmed'] is True

    def test_acceptance_is_serialized_with_reset(self, monkeypatch):
        gs = GameState()
        entered_persist = threading.Event()
        release_persist = threading.Event()
        original_persist = gs._persist_transaction

        def persist(record):
            if record.get("action_nonce") == "racing":
                entered_persist.set()
                assert release_persist.wait(2)
            return original_persist(record)

        monkeypatch.setattr(gs, "_persist_transaction", persist)
        submitted = {}
        reset_done = threading.Event()
        submit_thread = threading.Thread(target=lambda: submitted.setdefault(
            "result", self._act(gs, "racing")[1]))
        submit_thread.start()
        assert entered_persist.wait(1)
        reset_thread = threading.Thread(target=lambda: (
            gs.reset(), reset_done.set()))
        reset_thread.start()
        time.sleep(0.05)
        assert not reset_done.is_set()

        release_persist.set()
        submit_thread.join(2)
        reset_thread.join(2)

        assert submitted["result"][0] is True
        assert reset_done.is_set()
        assert gs.reset_generation == 1
        assert gs._act_transactions["racing"]["transaction_state"] == "failed"
        assert gs.pending_commands == []

    def test_reset_meta_failure_leaves_generation_and_state_unchanged(
        self, monkeypatch,
    ):
        gs = GameState()
        monkeypatch.setattr(gs, "_persist_transaction_meta", lambda **kwargs: False)

        assert gs.reset() is False
        assert gs.reset_generation == 0
        assert gs._slot_phase == 'open'

    def test_reset_generation_barrier_survives_snapshot_failure(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "reset-barrier", 4244)
        command, (ok, _, _) = self._act(gs, "old-generation")
        assert ok is True
        assert gs.consume_command() == bound_act_command(gs, command)
        original_snapshot = gs._persist_transaction_snapshot
        monkeypatch.setattr(
            gs, "_persist_transaction_snapshot", lambda snapshot: False,
        )

        assert gs.reset() is True
        monkeypatch.setattr(gs, "_persist_transaction_snapshot", original_snapshot)
        restarted = GameState()
        restarted.configure_identity(1, "reset-barrier", 4244)

        assert restarted.reset_generation == 1
        assert restarted.consume_command() is None

    def test_next_acceptance_persists_prior_settlement(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "lifecycle", 4242)
        self._apply(gs, "old")
        gs.set_pending_request({
            "type": "choice_request", "id": "next", "choices": ["On"],
        })
        gs._act_transactions["old"]["settle_observed_at"] -= 5

        _, (ok, message, _) = self._act(gs, "new")
        assert ok is True, message

        restarted = GameState()
        restarted.configure_identity(1, "lifecycle", 4242)
        assert restarted._act_transactions["old"]["transaction_state"] == "settled"
        assert restarted._act_transactions["new"]["transaction_state"] == "accepted"

    def test_journal_rewrite_aborts_if_a_new_write_lands(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "rewrite-race", 4243)
        self._apply(gs, "old")
        monkeypatch.setattr(GameState, "_MAX_TRANSACTION_JOURNAL_BYTES", 0)
        original_dumps = json.dumps
        injected = False

        def dumps(value, *args, **kwargs):
            nonlocal injected
            if isinstance(value, dict) and value.get(
                "journal_type") == "act_transaction_meta" and not injected:
                injected = True
                gs._persist_transaction({
                    "action_nonce": "newer", "action_id": 99,
                    "reset_generation": 0, "transaction_state": "settled",
                    "revision": 1,
                })
            return original_dumps(value, *args, **kwargs)

        monkeypatch.setattr(json, "dumps", dumps)

        assert gs._maybe_rewrite_transaction_journal() is False
        with open(gs._transaction_log_path, encoding="utf-8") as stream:
            assert any(
                (json.loads(line).get("record") or {}).get("action_nonce") == "newer"
                for line in stream
            )

    def test_lease_keeps_strict_fifo_even_after_timeout(self):
        """Ordering matters: a save must not be reordered ahead of an act."""
        gs = GameState()
        command, _ = self._act(gs, "leased")
        gs.submit_command({"name": "save", "args": {"slot": "1"}})
        assert gs.consume_command() == bound_act_command(gs, command)
        assert gs.consume_command() is None  # save stays behind the lease

        gs._act_transactions["leased"]["dispatched_at"] -= (
            GameState._ACTION_LEASE_TTL + 1)
        assert gs.consume_command() is None
        gs.push_event(dict(type="command_result", command="act", nonce="leased", success=True))
        assert gs.consume_command()["name"] == "save"

    # -- MEDIUM-1: post-settle attribution is bounded ----------------------

    def test_post_settle_attribution_stops_after_the_event_cap(self):
        """50 unrelated narrations must not all carry the old action_id."""
        gs = GameState()
        self._apply(gs, "done")
        gs.set_pending_request({
            "type": "choice_request", "id": "next", "choices": ["On"],
        })
        gs._act_transactions["done"]["settle_observed_at"] -= 5.0
        gs.push_event({"type": "context", "context": "in_game"})
        assert gs._act_transactions["done"]["transaction_state"] == "settled"

        for i in range(50):
            gs.push_event({"type": "narration", "text": "Unrelated {}.".format(i)})

        tagged = [
            event for event in gs.transcript
            if event.get("type") == "narration" and event.get("action_id")
        ]
        assert len(tagged) <= GameState._ACTION_POST_SETTLE_MAX_EVENTS
        assert len(tagged) < 50
        assert gs._last_settled_action_nonce is None

    def test_post_settle_attribution_stops_after_the_time_window(self):
        gs = GameState()
        self._apply(gs, "done")
        gs.set_pending_request({
            "type": "choice_request", "id": "next", "choices": ["On"],
        })
        gs._act_transactions["done"]["settle_observed_at"] -= 5.0
        gs.push_event({"type": "context", "context": "in_game"})
        gs._last_settled_at -= GameState._ACTION_POST_SETTLE_GRACE + 1

        gs.push_event({"type": "narration", "text": "Much later."})

        assert gs.transcript[-1].get("action_id") is None
        assert gs._last_settled_action_nonce is None

    # -- MEDIUM-2: retention ----------------------------------------------

    def test_drained_transaction_compacts_to_a_tombstone(self):
        gs = GameState()
        self._apply(gs, "old")
        gs.push_event({"type": "narration", "text": "A long scene."})
        record = gs._act_transactions["old"]
        record["transaction_state"] = "settled"
        gs._active_action_nonce = None

        view = gs.get_action_transaction("old")
        assert view["events"]
        assert gs.acknowledge_action_events("old", view["delivery_end"]) == "ok"

        assert record["compacted"] is True
        assert record["events"] == []
        assert record["event_count"] >= 1
        # Identity survives so a late retry still deduplicates.
        assert record["action_id"] == 1
        assert record["transaction_state"] == "settled"
        _, (ok, message, ack) = self._act(gs, "old")
        assert ok is True, message
        assert ack["deduplicated"] is True
        assert ack["action_id"] == 1

    def test_undrained_output_is_never_compacted_away(self):
        gs = GameState()
        self._apply(gs, "undrained")
        gs.push_event({"type": "narration", "text": "Nobody read this yet."})
        record = gs._act_transactions["undrained"]
        record["transaction_state"] = "settled"

        assert gs._compact_transaction_locked(record) is False
        assert record["events"]

    def test_registry_is_bounded(self, monkeypatch):
        gs = GameState()
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTIONS", 8)
        for i in range(30):
            nonce = "act-{}".format(i)
            self._apply(gs, nonce)
            record = gs._act_transactions[nonce]
            record["transaction_state"] = "settled"
            record["events"] = []
            record["drain_index"] = 0
            gs._active_action_nonce = None
            gs._mark_settled_locked(None)
            assert gs._compact_transaction_locked(record) is True
            gs._evict_transactions_locked()
        assert len(gs._act_transactions) <= 8

    def test_registry_target_never_evicts_undrained_output(self, monkeypatch):
        gs = GameState()
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTIONS", 4)
        for i in range(8):
            nonce = "undrained-{}".format(i)
            self._apply(gs, nonce)
            record = gs._act_transactions[nonce]
            record["transaction_state"] = "settled"
            record["events"] = [{
                "type": "narration", "text": nonce, "action_id": i + 1,
                "_seq": i + 1,
            }]
            record["drain_index"] = 0
            gs._active_action_nonce = None
            gs._mark_settled_locked(None)

        assert len(gs._act_transactions) == 8
        assert all(
            gs._act_transactions["undrained-{}".format(i)]["events"]
            for i in range(8)
        )

    def test_single_transaction_keeps_all_undrained_events(self):
        gs = GameState()
        self._apply(gs, "runaway")
        for i in range(20):
            gs.push_event({"type": "narration", "text": "line {}".format(i)})
        record = gs._act_transactions["runaway"]
        assert [event["text"] for event in record["events"] if event.get(
            "type") == "narration"] == ["line {}".format(i) for i in range(20)]

    def test_without_a_journal_nothing_is_ever_offloaded(self, monkeypatch):
        """No spill target means no spill: RAM bounds never cost story text."""
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 5)
        gs = GameState()
        assert gs._transaction_log_path is None
        self._apply(gs, "no-journal")
        for i in range(40):
            gs.push_event({"type": "narration", "text": "line {}".format(i)})
        record = gs._act_transactions["no-journal"]
        assert record.get("events_offloaded", 0) == 0
        assert len(record["events"]) == 41

    # -- Two unbounded probes from a review: SPILL, never delete ---------

    def test_per_transaction_event_cap_offloads_to_the_journal(
        self, tmp_path, monkeypatch,
    ):
        """A probe: one act produced 50,001 retained events.

        Memory is bounded now, and a full drain still returns every line —
        the overflow lives in the transaction journal, not nowhere.
        """
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 200)
        gs = GameState()
        gs.configure_identity(1, "spill", 4242)
        self._apply(gs, "runaway")
        spoken = []
        for i in range(2000):
            text = "line {}".format(i)
            gs.push_event({"type": "narration", "text": text})
            spoken.append(text)
        record = gs._act_transactions["runaway"]

        # Bounded in memory ...
        assert len(record["events"]) == GameState._MAX_ACT_TRANSACTION_EVENTS
        assert record["events_offloaded"] == 2001 - 200
        # ... and complete on the drain, reloaded from the journal.
        view = gs.get_action_transaction("runaway")
        assert view["delivery_cursor"] == 0
        assert view["delivery_end"] == 2001
        assert [
            event["text"] for event in view["events"]
            if event.get("type") == "narration"
        ] == spoken
        assert view["events_reloaded"] == 2001 - 200

    def test_failed_event_write_never_advances_the_spill_watermark(
        self, tmp_path, monkeypatch,
    ):
        import builtins

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 2)
        gs = GameState()
        gs.configure_identity(1, "spill-write-failure", 4246)
        self._apply(gs, "write-failure")
        real_open = builtins.open

        def fail_transaction_append(path, mode="r", *args, **kwargs):
            if path == gs._transaction_log_path and "a" in mode:
                raise OSError("disk unavailable")
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", fail_transaction_append)
        for i in range(5):
            gs.push_event({"type": "narration", "text": "line {}".format(i)})

        record = gs._act_transactions["write-failure"]
        assert record.get("events_offloaded", 0) == 0
        assert len(record["events"]) == 6
        assert len(gs._transaction_event_backlog) == 5

        monkeypatch.setattr(builtins, "open", real_open)
        assert gs._flush_transaction_events() is True
        assert record["events_offloaded"] == 4
        assert [
            event.get("text") for event in gs.get_action_transaction(
                "write-failure")["events"] if event.get("type") == "narration"
        ] == ["line {}".format(i) for i in range(5)]

    def test_offloaded_events_survive_a_restart(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 10)
        gs = GameState()
        gs.configure_identity(1, "spill-restart", 5150)
        self._apply(gs, "restarted")
        spoken = ["line {}".format(i) for i in range(50)]
        for text in spoken:
            gs.push_event({"type": "narration", "text": text})
        assert gs._act_transactions["restarted"]["events_offloaded"] > 0

        restarted = GameState()
        restarted.configure_identity(1, "spill-restart", 5150)

        view = restarted.get_action_transaction("restarted")
        assert [
            event["text"] for event in view["events"]
            if event.get("type") == "narration"
        ] == spoken
        # Still bounded after the reload — the loader re-drops the prefix.
        assert len(restarted._act_transactions["restarted"]["events"]) <= 10

    def test_journal_rewrite_carries_spilled_events_forward(
        self, tmp_path, monkeypatch,
    ):
        """The rewrite must not garbage-collect what the spill relies on."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 10)
        monkeypatch.setattr(GameState, "_MAX_TRANSACTION_JOURNAL_BYTES", 1)
        gs = GameState()
        gs.configure_identity(1, "rewrite-spill", 909)
        self._apply(gs, "spilled")
        spoken = ["line {}".format(i) for i in range(60)]
        for text in spoken:
            gs.push_event({"type": "narration", "text": text})
        assert gs._act_transactions["spilled"]["events_offloaded"] > 0

        assert gs._maybe_rewrite_transaction_journal() is True

        view = gs.get_action_transaction("spilled")
        assert [
            event["text"] for event in view["events"]
            if event.get("type") == "narration"
        ] == spoken

    def test_journal_rewrite_keeps_evicted_offloaded_tombstones(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTIONS", 4)
        gs = GameState()
        gs.configure_identity(1, "rewrite-evicted", 910)
        for i in range(20):
            nonce = "act-{}".format(i)
            self._apply(gs, nonce)
            gs.push_event({"type": "narration", "text": "story {}".format(i)})
            gs.set_pending_request({
                "type": "choice_request", "id": "req-{}".format(i),
                "choices": ["On"],
            })
            gs._act_transactions[nonce]["settle_observed_at"] -= (
                GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
            )
        assert "act-0" not in gs._act_transactions

        monkeypatch.setattr(GameState, "_MAX_TRANSACTION_JOURNAL_BYTES", 1)
        assert gs._maybe_rewrite_transaction_journal() is True

        view = gs.get_action_transaction("act-0")
        assert view is not None
        assert any(
            event.get("text") == "story 0" for event in view["events"])

    def test_registry_bound_spills_undrained_records_instead_of_deleting(
        self, tmp_path, monkeypatch,
    ):
        """A probe: 600 records at a documented cap of 256.

        The registry is bounded again, and every one of those transactions is
        still drainable by nonce — evicting an undrained record spills it to
        the journal and rehydrates on demand.
        """
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTIONS", 32)
        gs = GameState()
        gs.configure_identity(1, "spill-registry", 606)
        for i in range(600):
            nonce = "act-{}".format(i)
            self._apply(gs, nonce)
            gs.push_event({"type": "narration", "text": "story {}".format(i)})
            gs.set_pending_request({
                "type": "choice_request", "id": "req-{}".format(i),
                "choices": ["On"],
            })
            gs._act_transactions[nonce]["settle_observed_at"] -= (
                GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
            )

        assert len(gs._act_transactions) <= GameState._MAX_ACT_TRANSACTIONS
        # Nothing was destroyed: sample across the whole run, including the
        # very first records, which were evicted hundreds of acts ago.
        for i in (0, 1, 299, 598):
            view = gs.get_action_transaction("act-{}".format(i))
            assert view is not None, i
            assert any(
                event.get("text") == "story {}".format(i)
                for event in view["events"]
            ), i

    def test_a_spilled_transaction_can_still_be_acknowledged(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTIONS", 4)
        gs = GameState()
        gs.configure_identity(1, "spill-ack", 707)
        for i in range(20):
            nonce = "act-{}".format(i)
            self._apply(gs, nonce)
            gs.push_event({"type": "narration", "text": "story {}".format(i)})
            gs.set_pending_request({
                "type": "choice_request", "id": "req-{}".format(i),
                "choices": ["On"],
            })
            gs._act_transactions[nonce]["settle_observed_at"] -= (
                GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
            )

        assert "act-0" not in gs._act_transactions
        view = gs.get_action_transaction("act-0")
        assert view["events"]
        assert gs.acknowledge_action_events(
            "act-0", view["delivery_end"]) == "ok"
        # Drained: the record compacted to a tombstone (and, being over the
        # registry target, was then evicted — identity survives in the
        # journal, which is what a late retry deduplicates against).
        drained = gs.get_action_transaction("act-0")
        assert drained["compacted"] is True
        assert drained["events"] == []

    def test_a_spilled_nonce_still_deduplicates_a_retry(
        self, tmp_path, monkeypatch,
    ):
        """The registry bound must never make a nonce reusable (criterion 6)."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTIONS", 4)
        gs = GameState()
        gs.configure_identity(1, "spill-dedup", 808)
        original_decision = gs.get_state()["decision"]
        for i in range(20):
            nonce = "act-{}".format(i)
            self._apply(gs, nonce)
            gs.push_event({"type": "narration", "text": "story {}".format(i)})
            gs.set_pending_request({
                "type": "choice_request", "id": "req-{}".format(i),
                "choices": ["On"],
            })
            gs._act_transactions[nonce]["settle_observed_at"] -= (
                GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
            )
        assert "act-0" not in gs._act_transactions

        ok, message, ack = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1, "decision": original_decision},
            "nonce": "act-0", "reset_generation": gs.reset_generation,
        })

        assert ok is True, message
        assert ack["deduplicated"] is True
        assert ack["action_id"] == 1

    def test_spilled_nonce_read_failure_is_retryable_not_reaccepted(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "spill-read-failure", 809)
        self._apply(gs, "same")
        record = gs._act_transactions.pop("same")
        gs._active_action_nonce = None
        gs._mark_settled_locked(None)
        gs._remember_offloaded_nonce_locked("same")
        next_action_id = gs._next_action_id
        monkeypatch.setattr(
            gs, "_scan_transaction_journal",
            lambda nonce=None: (_ for _ in ()).throw(
                TransactionJournalError("temporarily unreadable")
            ),
        )

        _, (ok, _message, result) = self._act(gs, "same")

        assert ok is False
        assert result["transaction_state"] == "acceptance_unknown"
        assert result["reason"] == "storage_error"
        assert gs._next_action_id == next_action_id
        assert gs.pending_commands == []
        # Keep the local variable live so the test documents what was spilled.
        assert record["action_id"] == 1

    def test_a_missing_offloaded_record_is_reported_once_per_process(
        self, capsys, monkeypatch,
    ):
        """The 503 is permanent for that nonce and invisible in the protocol."""
        # Test diagnostic selection, independently of the asynchronous sink.
        monkeypatch.setattr('vnflight.bridge.diagnostic', print)
        monkeypatch.setattr(
            GameState, "_missing_journal_record_logged", OrderedDict(),
        )
        gs = GameState()
        gs._remember_offloaded_nonce_locked("gone")
        gs._scan_transaction_journal = lambda nonce=None: ({}, {})

        for _ in range(3):
            with pytest.raises(TransactionJournalError):
                gs._rehydrate_transaction_from_journal("gone")

        errors = capsys.readouterr().err
        assert errors.count("'gone'") == 1
        assert "503" in errors

    def test_missing_record_diagnostic_is_thread_safe_and_slot_scoped(
        self, capsys, monkeypatch,
    ):
        monkeypatch.setattr('vnflight.bridge.diagnostic', print)
        monkeypatch.setattr(
            GameState, "_missing_journal_record_logged", OrderedDict(),
        )
        first = GameState()
        first.slot_id = 1
        second = GameState()
        second.slot_id = 2

        threads = [
            threading.Thread(
                target=first._log_missing_journal_record,
                args=("same", "record"),
            )
            for _ in range(12)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        second._log_missing_journal_record("same", "record")

        errors = capsys.readouterr().err
        assert errors.count("'same'") == 2

    def test_missing_spilled_record_is_retryable_not_reaccepted(self):
        gs = GameState()
        gs._remember_offloaded_nonce_locked("missing")
        next_action_id = gs._next_action_id
        gs._scan_transaction_journal = lambda nonce=None: ({}, {})

        _, (ok, _message, result) = self._act(gs, "missing")

        assert ok is False
        assert result["transaction_state"] == "acceptance_unknown"
        assert result["reason"] == "storage_error"
        assert gs._next_action_id == next_action_id
        assert gs.pending_commands == []

    def test_missing_spilled_prefix_fails_instead_of_shifting_the_cursor(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(GameState, "_MAX_ACT_TRANSACTION_EVENTS", 2)
        gs = GameState()
        gs.configure_identity(1, "spill-prefix-failure", 810)
        self._apply(gs, "prefix")
        for i in range(5):
            gs.push_event({"type": "narration", "text": "line {}".format(i)})
        assert gs._act_transactions["prefix"]["events_offloaded"] > 0
        monkeypatch.setattr(
            gs, "_read_journal_transaction_events", lambda nonce: [],
        )

        with pytest.raises(TransactionJournalError):
            gs.get_action_transaction("prefix")

    def test_offloaded_nonce_index_does_not_forget_old_transactions(self):
        gs = GameState()
        for i in range(9000):
            gs._remember_offloaded_nonce_locked("nonce-{}".format(i))

        assert len(gs._offloaded_transaction_nonces) == 9000
        assert "nonce-0" in gs._offloaded_transaction_nonces

    def test_an_unknown_nonce_never_costs_a_journal_scan(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.chdir(tmp_path)
        gs = GameState()
        gs.configure_identity(1, "no-scan", 808)
        scans = []
        real_scan = gs._scan_transaction_journal
        monkeypatch.setattr(
            gs, "_scan_transaction_journal",
            lambda nonce=None: (scans.append(nonce), real_scan(nonce))[1],
        )

        assert gs.get_action_transaction("never-existed") is None
        assert scans == []

    # -- MEDIUM-5: scoped drains must carry screen_text --------------------

    def test_scoped_drain_includes_screen_text(self):
        gs = GameState()
        self._apply(gs, "overlay")
        gs.push_event({
            "type": "screen_text", "text": "Adapter journal page.",
        })

        view = gs.get_action_transaction("overlay")

        assert any(
            event.get("type") == "screen_text" for event in view["events"]
        )

    # -- LOW: ack storage failure is not an unknown nonce ------------------

    def test_ack_persistence_failure_is_distinct_from_unknown_nonce(self, monkeypatch):
        gs = GameState()
        self._apply(gs, "storage")
        gs.push_event({"type": "narration", "text": "Text."})
        view = gs.get_action_transaction("storage")

        monkeypatch.setattr(gs, "_persist_transaction", lambda record: False)
        assert gs.acknowledge_action_events(
            "storage", view["delivery_end"]) == "persist_failed"
        assert gs.acknowledge_action_events("nope", 1) == "unknown_nonce"
