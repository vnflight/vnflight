"""A lifecycle row with no line for the agent is not unread output.

In the 6.99.12 quit-safety run, after act("Leave splash") the
pre-act drain consumed only a gameplay_confirmed row, a consumer signal the
renderer gives no line, and refused act("No, keep playing") with "the
previous action has output to read first". Rows the agent reads (load,
rollback, title, closing, reservation ended) still count.
"""
import pytest

from vnflight import handlers


def test_a_silent_lifecycle_row_is_not_unread_output():
    assert handlers._consumed_delivery({"lifecycle": [{"type": "gameplay_confirmed", "seq": 7}]},
                                       snapshots=False) is False


@pytest.mark.parametrize("row", [
    {"type": "game_resumed", "reason": "load"},
    {"type": "left_to_title"},
    {"type": "process_exiting", "reason": "quit"},
    {"type": "reservation_ended", "process": "gone"},
])
def test_a_lifecycle_row_the_agent_reads_is_unread_output(row):
    rows = [{"type": "gameplay_confirmed"}, row]
    assert handlers._consumed_delivery({"lifecycle": rows}, snapshots=False) is True


@pytest.mark.parametrize("row", [{"kind": "game_resumed"}, {"type": "something_new"}, "game_resumed"])
def test_an_unrecognised_lifecycle_row_counts_as_unread(row):
    assert handlers._consumed_delivery({"lifecycle": [row]}, snapshots=False) is True
