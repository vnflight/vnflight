"""Once a transaction is retired, waiting on its nonce cannot advance observation."""
import pytest

from vnflight.action_outcome import action_verdict
from vnflight.bridge import GameState
from vnflight.shim_schema import reason_category


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("reason,flag", [
    ("click_render_unconfirmed", "observation_unconfirmed"),
    ("drag_render_unconfirmed", "observation_unconfirmed"),
    ("timeline_superseded", "outcome_unconfirmed"),
])
def test_retired_uncertainty_needs_state_but_in_flight_observation_can_wait(nested, reason, flag):
    row = dict(action_nonce="a", transaction_state="failed", pending=False, reason=reason,
               delivery="sent", **{flag: True})
    result = {"transaction": row} if nested else row
    verdict = action_verdict(result)
    assert (verdict.kind, verdict.recovery) == ("unconfirmed", "state")
    row.update(transaction_state="applied", pending=True)
    assert action_verdict(result).recovery == "wait"


def test_an_act_retired_by_journal_recovery_cannot_promise_a_later_result():
    row = dict(action_nonce="a", transaction_state="accepted", dispatched=True, reset_generation=1)
    GameState._apply_recovered_generation(row, 2)
    assert action_verdict(row).recovery == "state"
    assert reason_category(row["reason"]) is not None
