"""A shown unconfirmed receipt keeps its watch for a correction, and is never shown twice."""
import threading
import time

from session_fixtures import agent_sessions  # noqa: F401
from vnflight.format import build_wait_data, format_wait_text


def _render(client):
    data = format_wait_text(build_wait_data(client.wait(timeout=0).events), "text")
    return data.get("command_results"), data.get("command_result_note")


def _final_unconfirmed_shim(state):
    def shim():
        for _ in range(200):
            cmd = state.consume_command()
            if cmd:
                state.push_event(dict(type="command_result", command="save", nonce=cmd["nonce"],
                    success=False, slot="owned-checkpoint", reason="save_write_unconfirmed",
                    outcome_unconfirmed=True, mutation_may_have_applied=True, command_retired=True,
                    pending=False, execution_pending=False, retry_safe=False,
                    error="Native save failed; inspect the recovery files."))
                return
            time.sleep(.02)
    thread = threading.Thread(target=shim)
    thread.start()
    return thread


def test_correction_after_retired_receipt_is_reported(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    state = fixture.server.slots.get(client.credential.binding.slot_id)
    result = client.command("save", slot="owned-checkpoint", _deadline=time.monotonic() + .3)
    nonce = result["command_nonce"]
    assert state.consume_command()["nonce"] == nonce
    state.push_event(dict(type="game_resumed", reason="rollback"))
    _results, note = _render(client)
    assert "outcome unconfirmed" in note
    # The bridge accepts the dispatched command's real receipt as a correction.
    state.push_event(dict(type="command_result", command="save", nonce=nonce,
                          success=True, slot="owned-checkpoint"))
    _results, note = _render(client)
    assert note and "succeeded" in note and "unconfirmed" not in note
    assert _render(client) == (None, None)
    assert nonce not in client._command_receipt_watches


def test_own_final_unconfirmed_result_is_not_repeated(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    state = fixture.server.slots.get(client.credential.binding.slot_id)
    thread = _final_unconfirmed_shim(state)
    result = client.command("save", slot="owned-checkpoint", _deadline=time.monotonic() + 4)
    thread.join()
    assert result.get("reason") == "save_write_unconfirmed"
    assert _render(client) == (None, None)
    # A later load rescans watched receipts; the shown one stays quiet.
    client._wait_load_ready("unrelated-load-nonce", 0.3)
    assert not [e for e in client._prefetched_events if e.get("late_command_result")]
    assert _render(client) == (None, None)


def test_shim_read_commands_match_the_shim_table():
    from test_shim_static import _builtin_table
    from vnflight.shim_schema import SHIM_READ_COMMANDS
    assert SHIM_READ_COMMANDS == {name for name, kind in _builtin_table().items() if kind == "read"}


def test_late_receipt_of_a_read_is_not_a_story_row(agent_sessions):
    from vnflight.shim_schema import SHIM_READ_COMMANDS
    fixture = agent_sessions[0]
    client = fixture.client
    state = fixture.server.slots.get(client.credential.binding.slot_id)
    for name in sorted(SHIM_READ_COMMANDS):
        result = client.command(name, _deadline=time.monotonic() + .3)
        nonce = result["command_nonce"]
        assert state.consume_command()["nonce"] == nonce
        assert nonce not in client._command_receipt_watches
        state.push_event(dict(type="command_result", command=name, nonce=nonce, success=True))
        assert _render(client) == (None, None), name
