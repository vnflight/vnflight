"""Bounded models for bridge-created rows and their durable action history.

The oracles track event order, ownership and acknowledged prefixes without
calling bridge lifecycle/attribution helpers. No native engine or concurrency
is modeled here.
"""
from contextlib import ExitStack
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from vnflight.bridge import GameState


def make_state(stack, directory):
    state = GameState(storage_dir=directory)
    state.configure_identity(1, "synthetic-events", 0)
    stack.callback(state._close_log)
    return state


def dispatch_choice(state, nonce):
    state.set_pending_request(dict(type="choice_request", id="menu", choices=["Go", "Stay"]))
    ok, message, _ = state.submit_command_with_ack(dict(
        name="act", nonce=nonce, reset_generation=state.reset_generation,
        args=dict(index=1, decision=state.get_state()["decision"])))
    assert ok, message
    assert state.consume_command()["nonce"] == nonce


@settings(max_examples=60, deadline=None)
@given(rows=st.integers(0, 8), memory_limit=st.integers(1, 4),
       acknowledged=st.integers(0, 10), success=st.booleans(),
       retirement=st.sampled_from(["reset", "rollback"]))
def test_late_confirmation_live_and_durable_prefix_model(
    rows, memory_limit, acknowledged, success, retirement,
):
    with TemporaryDirectory() as directory, ExitStack() as stack:
        state = make_state(stack, directory)
        state._MAX_ACT_TRANSACTION_EVENTS = memory_limit
        dispatch_choice(state, "late")
        # Request is sequence 1. Only emitted action-owned rows enter this
        # independent ledger; a reset discards transcript, not action history.
        expected = []
        sequence = 1
        for i in range(rows):
            sequence += 1
            state.push_event(dict(type="narration", text=str(i)))
            expected.append(("narration", sequence))
        if retirement == "reset":
            assert state.reset()
        else:
            sequence += 1
            state.push_event(dict(type="game_resumed", reason="rollback"))
            expected.append(("game_resumed", sequence))
            assert state.consume_command() is None
        prefix = min(acknowledged, len(expected))
        assert state.acknowledge_action_events("late", prefix) == "ok"
        # An unchanged zero cursor is a no-op; only a real drain creates a
        # tombstone, even when no story rows preceded the late receipt.
        compacted = prefix > 0 and prefix == len(expected)
        active_before = state._active_action_nonce
        receipt = dict(type="command_result", command="act", nonce="late",
                       success=success, _source_id="receipt", _source_seq=1)
        state.push_event(dict(receipt))
        sequence += 1
        if not compacted:
            expected.append(("command_result", sequence))
        state.push_event(dict(receipt))  # Outbox replay must not add a row.
        live = state.get_action_transaction("late")
        assert [(e["type"], e["_seq"]) for e in live["events"]] == expected[prefix:]
        assert live["success"] is success
        assert live["outcome_unconfirmed"] is False
        assert state.consume_command() is None
        assert state._active_action_nonce == active_before
        restored = make_state(stack, directory)
        durable = restored.get_action_transaction("late")
        assert durable["events"] == live["events"]
        assert durable["delivery_end"] == live["delivery_end"]
        assert durable["success"] is success
        assert durable["outcome_unconfirmed"] is False
        assert all(e["action_id"] == live["action_id"] for e in live["events"])


@pytest.mark.parametrize("inferred", [False, True])
@pytest.mark.parametrize("interaction_type", ["choice", "nav"])
def test_title_return_has_same_action_ownership_and_structural_grace(inferred, interaction_type):
    with TemporaryDirectory() as directory, ExitStack() as stack:
        stack.enter_context(patch("vnflight.bridge.time.time", return_value=1000.0))
        stack.enter_context(patch("vnflight.bridge.time.monotonic", return_value=1000.0))
        state = make_state(stack, directory)
        dispatch_choice(state, "ending")
        state.push_event(dict(type="command_result", command="act", nonce="ending",
                              success=True, resolved_as="choice"))
        # Exercise both settlement policies against the same published choice.
        state._act_transactions["ending"]["interaction_type"] = interaction_type
        state.push_event(dict(type="choice_resolved", request_id="menu", index=0))
        if inferred:
            # The shim's inferred ending precedes the title transition; it is
            # information only and settles nothing by itself.
            state.push_event(dict(type="ending", basis="inferred", adapter_declared=False))
        state.push_event(dict(type="left_to_title"))
        state.push_event(dict(type="game_state", interactions=[dict(kind="button", label="Start")]))
        live = state.get_action_transaction("ending")
        returns = [e for e in live["events"] if e["type"] == "left_to_title"]
        assert len(returns) == 1
        assert returns[0]["action_id"] == live["action_id"]
        endings = [e for e in live["events"] if e["type"] == "ending"]
        assert len(endings) == int(inferred)
        assert all(e["action_id"] == live["action_id"] for e in endings)
        assert live["ended"] is True
        record = state._act_transactions["ending"]
        assert record["settle_observed"] is True
        assert record.get("settle_observed_by") != "attributed_state_change"
        with patch("vnflight.bridge.time.monotonic", return_value=1000.74):
            assert state._transaction_holds_admission_locked(record)
        with patch("vnflight.bridge.time.monotonic", return_value=1000.76):
            assert not state._transaction_holds_admission_locked(record)
        restored = make_state(stack, directory)
        assert restored.get_action_transaction("ending")["events"] == live["events"]
        assert restored.get_action_transaction("ending")["ended"] is True


@pytest.mark.parametrize("gameplay", [False, True])
@pytest.mark.parametrize("enabled", [None, False, True])
def test_context_samples_never_infer_an_ending(gameplay, enabled):
    with TemporaryDirectory() as directory, ExitStack() as stack:
        state = make_state(stack, directory)
        state.update_config({"infer_endings": enabled})
        state.push_event(dict(type="game_started"))
        state.push_event(dict(type="context", context="in_game"))
        if gameplay:
            state.push_event(dict(type="narration", text="Story"))
        state.push_event(dict(type="context", context="main_menu"))
        kinds = [e["type"] for e in state.get_transcript()]
        assert "ending" not in kinds and "left_to_title" not in kinds
        assert state.get_state()["status"] != "ended"
        assert state._title_hold is False


def test_late_confirmation_recovers_transient_event_journal_failure():
    from vnflight.jsonl_store import JsonlStore
    with TemporaryDirectory() as directory, ExitStack() as stack:
        state = make_state(stack, directory)
        dispatch_choice(state, "late")
        state.push_event(dict(type="narration", text="Unread"))
        assert state.reset()
        sync = JsonlStore.sync
        attempts = []

        def fail_once(stream):
            attempts.append(True)
            if len(attempts) == 1:
                raise OSError("temporary journal failure")
            sync(stream)

        with patch.object(JsonlStore, "sync", fail_once):
            state.push_event(dict(type="command_result", command="act", nonce="late", success=True))
        assert len(attempts) >= 2
        live = state.get_action_transaction("late")
        assert [e["type"] for e in live["events"]] == ["narration", "command_result"]
        assert not state._transaction_event_backlog
        restored = make_state(stack, directory)
        assert restored.get_action_transaction("late")["events"] == live["events"]


@settings(max_examples=60, deadline=None)
@given(steps=st.lists(st.sampled_from(["story", "reset", "queue_save"]),
                      min_size=1, max_size=30), memory_limit=st.integers(1, 5))
def test_reset_and_trim_sequence_gap_model(steps, memory_limit):
    with TemporaryDirectory() as directory, ExitStack() as stack:
        state = make_state(stack, directory)
        state._max_transcript = memory_limit
        counter, floor = 0, 1
        retained, queued = [], None
        for step, operation in enumerate(steps):
            if operation == "story":
                state.push_event(dict(type="narration", text=str(step)))
                counter += 1
                retained.append(counter)
                if len(retained) > memory_limit:
                    floor = retained[-memory_limit - 1] + 1
                    retained = retained[-memory_limit:]
            elif operation == "queue_save" and queued is None:
                queued = "save-%d" % step
                assert state.submit_command_with_ack(dict(
                    name="save", nonce=queued, args=dict(slot="1")))[0]
            elif operation == "reset":
                assert state.reset()
                retained = []
                floor = counter + 1
                if queued is not None:
                    counter += 1
                    retained.append(counter)
                    queued = None
            snapshot = state.get_state()
            assert snapshot["transcript_floor"] == floor
            assert [e["_seq"] for e in snapshot["transcript"]] == retained
            assert state.event_counter == counter
            # Checking all possible old cursors makes empty resets and a
            # fully caught-up caller explicit cases, without deriving the
            # expected gap from the implementation's floor value.
            for cursor in range(counter + 1):
                missing_unseen = any(seq not in retained for seq in range(cursor + 1, counter + 1))
                assert (cursor < snapshot["transcript_floor"] - 1) == missing_unseen
