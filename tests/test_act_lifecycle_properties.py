"""Generated bridge histories; the oracle does not call decision validators.

One act per history keeps the model independent and small. Real GameState
methods handle admission, polling, timeline events, receipts and deduplication.
This does not model Ren'Py callback ordering, concurrent writes or transport.
No clocks or production sleeps are patched.

Run normally with pytest (150 histories, up to 30 steps). For a larger,
reproducible experiment and deliberate-bug sensitivity checks, respectively:
    python tools/check_act_property_sensitivity.py --baseline --examples 2000
    python tools/check_act_property_sensitivity.py

The model asserts both acceptance of current decisions and refusal of stale
ones. It permits lease re-delivery and applied-but-not-yet-settled results;
neither is evidence of duplicate execution. It does not prove shim at-most-once
execution or exercise the public frontend's presentation-copying paths.
"""
from copy import deepcopy

import pytest
from hypothesis import event, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from vnflight.bridge import GameState

PNG = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/'
       'ScLbtAAAAABJRU5ErkJggg==')


class ActLifecycle(RuleBasedStateMachine):
    @initialize(numbered=st.booleans(), choice=st.booleans(),
                stage=st.sampled_from(["selected", "queued", "dispatched", "retired-drained"]))
    def begin(self, numbered, choice, stage):
        self.state = GameState()
        self.numbered = numbered
        self.choice = choice
        self.timeline = self.menu = self.hud = self.occurrence = 0
        self.serial = 1
        self.present = True
        self.phase = "selected"
        self.ever_dispatched = False
        self.receipt = None
        self.state.push_event(dict(type="narration", text="Playing", timeline_serial=1))
        self.publish_menu()
        self.publish_surface()
        # Treat the bridge binding as opaque wire data, never as the oracle.
        self.command = dict(name="act", nonce="chosen", reset_generation=0,
            args=dict(id="target", decision=deepcopy(self.state.get_state()["decision"]),
                decision_kind="numbered" if numbered else "label",
                expected_interaction=self.target()))
        self.selected = (self.timeline, self.menu, self.hud, self.occurrence)
        self.action_id = None
        # Reach the later stages through real admission/polling. Without these
        # starting scenarios, random early mutations mostly produce stale acts
        # and hardly exercise the post-dispatch contract.
        if stage in ("queued", "dispatched", "retired-drained"):
            self.submit()
        if stage in ("dispatched", "retired-drained"):
            self.poll()
        if stage == "retired-drained":
            self.timeline_changes("rollback")
            self.poll()
            self.drain_and_acknowledge()
            assert self.state._act_transactions["chosen"].get("compacted")

    def target(self):
        return dict(id="target", display_label="Leave", type="choice" if self.choice else "button",
                    source="choice" if self.choice else "screen", screen="choice" if self.choice else "map",
                    choice_index=1 if self.choice else None)

    def publish_menu(self):
        if self.choice:
            self.state.set_pending_request(dict(type="choice_request", id="menu-%d" % self.menu,
                choices=["Leave"], timeline_serial=self.serial))

    def publish_surface(self):
        rows = ([self.target()] if self.present else []) + [dict(id="hud", type="button",
            source="screen", screen="hud", display_label="Clock %d" % self.hud)]
        self.state.push_event(dict(type="game_state", interactions=rows,
            screen_buttons=[r for r in rows if r["source"] == "screen"],
            choices=["Leave"] if self.choice and self.present else []))

    def selection_valid(self):
        timeline, menu, hud, occurrence = self.selected
        # A story choice selects a request-owned row, not a scrape occurrence.
        # Reappearance of that same row in the same live request is valid;
        # screen buttons expire on it. Numbers additionally require the same
        # presentation (the independent HUD check below).
        occurrence_valid = self.choice or occurrence == self.occurrence
        return (timeline == self.timeline and self.present and occurrence_valid
                and (not self.choice or menu == self.menu)
                and (not self.numbered or hud == self.hud))

    def cancel_invalid_queued_selection(self):
        # Admission is revoked when a queued target first becomes invalid.
        # A later reappearance can make a fresh selection valid, but cannot
        # resurrect the cancelled transaction. Derive this only from model
        # history, never from the production transaction or validator.
        if self.phase == "queued" and not self.selection_valid():
            self.phase = "cancelled"

    @rule()
    def unrelated_control_changes(self):
        self.hud += 1
        self.publish_surface()
        self.cancel_invalid_queued_selection()

    @rule()
    def target_leaves_or_returns(self):
        self.present = not self.present
        self.occurrence += 1
        self.publish_surface()
        self.cancel_invalid_queued_selection()

    @precondition(lambda self: self.choice)
    @rule()
    def menu_reissued(self):
        self.menu += 1
        self.publish_menu()
        self.cancel_invalid_queued_selection()

    @rule(reason=st.sampled_from(["rollback", "load"]))
    def timeline_changes(self, reason):
        self.timeline += 1
        self.serial += 1
        self.menu += 1
        self.state.push_event(dict(type="game_resumed", reason=reason,
                                  timeline_serial=self.serial,
                                  restore_id="load-%d" % self.timeline if reason == "load" else None))
        self.publish_menu()
        self.publish_surface()
        self.cancel_invalid_queued_selection()

    @rule(old_frame_serial=st.integers(0, 100))
    def shim_reloads(self, old_frame_serial):
        # Reload retains GameState but explicitly resets the bridge generation.
        # The shim producer restarts at zero, independently of story history.
        assert self.state.reset()
        self.timeline += 1
        self.menu += 1
        self.serial = 0
        if self.phase in ("queued", "dispatched"):
            self.phase = "retired"
        self.state.push_event(dict(type="mod_loaded", timeline_serial=0))
        self.publish_menu()
        self.publish_surface()
        # The screenshot lane can deliver a HIGHER serial from the old run too.
        self.state.push_event(dict(type="screenshot", image=PNG, timeline_serial=old_frame_serial))
        event("shim reload")

    @rule(lag=st.integers(min_value=0, max_value=20))
    def delayed_screenshot(self, lag):
        self.state.push_event(dict(type="screenshot", image=PNG, timeline_serial=max(0, self.serial - lag)))

    @invariant()
    def serial_tracks_current_shim_run(self):
        assert self.state.get_state()["decision"]["timeline_serial"] == self.serial

    @precondition(lambda self: self.action_id is not None)
    @rule()
    def drain_and_acknowledge(self):
        result = self.state.get_action_transaction("chosen")
        assert self.state.acknowledge_action_events("chosen", result["delivery_end"]) == "ok"

    @precondition(lambda self: self.phase == "selected")
    @rule()
    def submit(self):
        ok, message, ack = self.state.submit_command_with_ack(deepcopy(self.command))
        event("submission: %s" % ("current" if self.selection_valid() else "stale"))
        assert ok == self.selection_valid(), (message, ack, self.selected,
                                             self.timeline, self.menu, self.hud, self.occurrence)
        self.phase = "queued" if ok else "rejected"
        self.action_id = ack.get("action_id")

    @precondition(lambda self: self.phase in ("queued", "dispatched", "cancelled", "retired", "finished"))
    @rule()
    def poll(self):
        expected = (self.selection_valid() if self.phase == "queued" else
                    self.phase == "dispatched" and self.selected[0] == self.timeline)
        command = self.state.consume_command()
        if self.phase == "queued" and expected:
            # Positive guarantee: an unchanged, accepted act must be deliverable.
            assert command and command["nonce"] == "chosen"
            self.phase = "dispatched"
            self.ever_dispatched = True
        elif not expected:
            assert command is None, command
            if self.phase not in ("finished", "cancelled"):
                self.phase = "retired"
        elif command is not None:
            # Lease re-delivery is allowed; it is not a second execution.
            assert command["nonce"] == "chosen"
        if expected and self.phase == "dispatched":
            assert self.state.get_action_transaction("chosen")["transaction_state"] == "accepted"

    @precondition(lambda self: self.ever_dispatched and self.receipt is None)
    @rule(success=st.booleans())
    def result_arrives(self, success):
        self.receipt = dict(type="command_result", command="act", nonce="chosen", success=success,
                            error=None if success else "Unavailable")
        self.state.push_event(deepcopy(self.receipt))
        event("receipt: %s timeline" % ("same" if self.selected[0] == self.timeline else "changed"))
        record = self.state.get_action_transaction("chosen")
        assert record["success"] is success, record
        assert not record.get("outcome_unconfirmed"), record
        self.phase = "finished"

    @precondition(lambda self: self.receipt is not None)
    @rule()
    def duplicate_receipt(self):
        before = self.state.get_action_transaction("chosen")
        self.state.push_event(deepcopy(self.receipt))
        after = self.state.get_action_transaction("chosen")
        assert after["success"] == before["success"]
        assert self.state.consume_command() is None

    @precondition(lambda self: self.action_id is not None)
    @rule()
    def retry_same_nonce(self):
        _, _, ack = self.state.submit_command_with_ack(deepcopy(self.command))
        assert ack.get("deduplicated"), ack
        assert ack.get("action_id") == self.action_id, ack
        if self.receipt is not None:
            assert ack.get("success") is self.receipt["success"], ack


TestActLifecycle = ActLifecycle.TestCase
TestActLifecycle.settings = settings(max_examples=150, stateful_step_count=30, deadline=None)


@pytest.mark.parametrize("numbered", [False, True])
@pytest.mark.parametrize("choice", [False, True])
def test_queued_target_disappearance_is_terminal_but_fresh_action_is_deliverable(numbered, choice):
    model = ActLifecycle()
    model.begin(numbered=numbered, choice=choice, stage="selected")
    state = model.state
    try:
        ok, message, admitted = state.submit_command_with_ack(deepcopy(model.command))
        assert ok, message
        model.phase = "queued"
        model.target_leaves_or_returns()
        assert model.phase == "cancelled"
        before = state.get_action_transaction("chosen")
        assert before["transaction_state"] == "failed"
        assert before["reason"] == "admission_revoked_before_dispatch"
        assert not state._act_transactions["chosen"].get("dispatched")
        assert state.pending_commands == []

        model.target_leaves_or_returns()
        assert model.phase == "cancelled"
        assert state.consume_command() is None
        assert state.consume_command() is None
        after = state.get_action_transaction("chosen")
        assert (after["action_id"], after["transaction_state"], after["reason"]) == (
            before["action_id"], "failed", "admission_revoked_before_dispatch")
        _, _, retry = state.submit_command_with_ack(deepcopy(model.command))
        assert retry["deduplicated"] and retry["action_id"] == admitted["action_id"]
        assert retry["transaction_state"] == "failed"
        assert state.pending_commands == [] and state.consume_command() is None

        fresh = deepcopy(model.command)
        fresh["nonce"] = "fresh"
        fresh["args"]["decision"] = deepcopy(state.get_state()["decision"])
        ok, message, _ = state.submit_command_with_ack(fresh)
        assert ok, message
        assert state.consume_command()["nonce"] == "fresh"
    finally:
        state._close_log()
        model.teardown()


def test_unsubmitted_label_choice_can_return_in_same_request():
    model = ActLifecycle()
    model.begin(numbered=False, choice=True, stage="selected")
    try:
        model.target_leaves_or_returns()
        model.target_leaves_or_returns()
        assert model.phase == "selected" and model.selection_valid()
        ok, message, _ = model.state.submit_command_with_ack(deepcopy(model.command))
        assert ok, message
        assert model.state.consume_command()["nonce"] == "chosen"
    finally:
        model.state._close_log()
        model.teardown()


@pytest.mark.parametrize("change", ["none", "hud", "menu", "timeline"])
def test_unsubmitted_numbered_choice_reappearance_keeps_other_guards(change):
    model = ActLifecycle()
    model.begin(numbered=True, choice=True, stage="selected")
    try:
        model.target_leaves_or_returns()
        model.target_leaves_or_returns()
        if change == "hud":
            model.unrelated_control_changes()
        elif change == "menu":
            model.menu_reissued()
        elif change == "timeline":
            model.timeline_changes("rollback")
        expected = change == "none"
        assert model.selection_valid() is expected
        ok, message, _ = model.state.submit_command_with_ack(deepcopy(model.command))
        assert ok is expected, message
        command = model.state.consume_command()
        if expected:
            assert command and command["nonce"] == "chosen"
        else:
            assert command is None
    finally:
        model.state._close_log()
        model.teardown()


@settings(max_examples=60, deadline=None)
@given(history=st.lists(st.sampled_from(["reload", "rollback", "screenshot"]),
                       min_size=1, max_size=20))
def test_current_acts_work_across_shim_reloads(history):
    from types import SimpleNamespace as NS
    from test_shim_static import load_shim_functions
    state = GameState()
    serial, generation, highest = 0, 0, 0
    for step, transition in enumerate(["rollback", "reload"] + history):
        if transition == "reload":
            assert state.reset()
            generation += 1
            serial = 0
            state.push_event(dict(type="mod_loaded", timeline_serial=serial))
        elif transition == "rollback":
            serial += 1
            highest = max(highest, serial)
            state.push_event(dict(type="game_resumed", reason="rollback", timeline_serial=serial))
        else:
            state.push_event(dict(type="screenshot", image=PNG, timeline_serial=highest + 100))
        request = "menu-%d" % step
        state.set_pending_request(dict(type="choice_request", id=request,
                                       choices=["Go"], timeline_serial=serial))
        decision = state.get_state()["decision"]
        assert decision["timeline_serial"] == serial
    ns = load_shim_functions("_vnf_act_decision_is_current", namespace=dict(
        _vnf_runtime=NS(timeline_serial=serial),
        _vnf_current_menu_context=[dict(req_id=request)],
        _vnf_request=NS(request_id=request)))
    assert ns["_vnf_act_decision_is_current"](decision, dict(source="choice", type="choice"))
    nonce = "fresh-%d" % step
    ok, message, _ = state.submit_command_with_ack(dict(name="act", nonce=nonce,
        reset_generation=generation, args=dict(index=1, decision=decision)))
    assert ok, message
    assert state.consume_command()["nonce"] == nonce
    state.push_event(dict(type="command_result", command="act", nonce=nonce, success=True))
    assert state.get_action_transaction(nonce)["success"] is True


@settings(max_examples=30, deadline=None)
@given(rows=st.integers(0, 12), memory_limit=st.integers(1, 4), success=st.booleans())
def test_late_outcome_does_not_reopen_drained_journal(rows, memory_limit, success):
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(prefix="vnflight-late-receipt-") as directory:
        state = GameState(storage_dir=directory)
        restored = None
        try:
            state.configure_identity(1, "late-receipt", 0)
            state._MAX_ACT_TRANSACTION_EVENTS = memory_limit
            state.set_pending_request(dict(type="choice_request", id="menu", choices=["A", "B"]))
            assert state.submit_command_with_ack(dict(name="act", nonce="late", reset_generation=0,
                args=dict(index=1, decision=state.get_state()["decision"])))[0]
            assert state.consume_command()["nonce"] == "late"
            for i in range(rows):
                state.push_event(dict(type="narration", text="Already read %d" % i))
            state.push_event(dict(type="game_resumed", reason="rollback"))
            state.consume_command()
            before = state.get_action_transaction("late")
            assert state.acknowledge_action_events("late", before["delivery_end"]) == "ok"
            assert state._act_transactions["late"]["compacted"]
            state.push_event(dict(type="command_result", command="act", nonce="late", success=success))
            after = state.get_action_transaction("late")
            assert after["success"] is success and not after["outcome_unconfirmed"]
            assert not after["events"]  # All old rows remain acknowledged.
            assert state.consume_command() is None
            restored = GameState(storage_dir=directory)
            restored.configure_identity(1, "late-receipt", 0)
            durable = restored.get_action_transaction("late")
            assert durable["success"] is success and not durable["outcome_unconfirmed"]
            assert not durable["events"]
        finally:
            state._close_log()
            if restored is not None:
                restored._close_log()
