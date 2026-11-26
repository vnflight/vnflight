"""A native menu-context entry can settle while its original call is alive."""
import pytest
from vnflight import bridge
from vnflight.bridge import GameState


@pytest.fixture
def navigation_clock(monkeypatch):
    elapsed = [1000.0]
    real_time = bridge.time
    class Clock:
        def monotonic(self):
            return elapsed[0]
        def __getattr__(self, name):
            return getattr(real_time, name)
    monkeypatch.setattr(bridge, 'time', Clock())
    state = GameState()
    try:
        yield state, elapsed
    finally:
        state._durability.close()


def enter_child(state, *, complete=True, withdrawn=True):
    state.set_pending_request(dict(type='choice_request', id='parent', choices=['One', 'Two']))
    state.push_event(dict(type='game_state', screen_buttons=[dict(label='Pointer checks', index=1)]))
    assert state.submit_command_with_ack(dict(name='act', nonce='open-child',
        reset_generation=0, args=dict(label='Pointer checks')))[0]
    assert state.consume_command()['nonce'] == 'open-child'
    state.push_event(dict(type='command_result', command='act', nonce='open-child',
        success=True, execution_pending=True, resolved_as='button', interaction_type='other'))
    if withdrawn:
        state.push_event(dict(type='choice_withdrawn', request_id='parent', reason='menu_not_current'))
    if complete:
        state.push_event(dict(type='command_result', command='act', nonce='open-child',
            success=True, execution_pending=False, navigation_entered=True,
            resolved_as='button', interaction_type='other'))
    state.push_event(dict(type='screen_content', screens=['child'],
        buttons=[dict(label='Icon', index=1)]))
    state.push_event(dict(type='game_state', screen_buttons=[dict(label='Icon', index=1)]))


@pytest.mark.parametrize('drained', [False, True])
def test_output_during_execution_uses_one_finite_settlement_clock(navigation_clock, drained):
    state, elapsed = navigation_clock
    enter_child(state)
    elapsed[0] += state._ACTION_SETTLE_GRACE / 2
    assert state.get_action_transaction('open-child')['transaction_state'] == 'applied'
    elapsed[0] += state._ACTION_SETTLE_GRACE / 2 + .01
    view = state.get_action_transaction('open-child')
    assert view['transaction_state'] == 'settled'
    if drained:
        assert state.acknowledge_action_events('open-child', view['delivery_end'])
    assert state.submit_command_with_ack(dict(name='act', nonce='child-icon',
        reset_generation=0, args=dict(label='Icon')))[0]
    assert state.consume_command()['nonce'] == 'child-icon'
    state.push_event(dict(type='command_result', command='act', nonce='open-child',
        success=False, execution_pending=False, error='Late native unwind'))
    assert state.get_action_transaction('open-child')['transaction_state'] == 'failed'
    assert state.get_action_transaction('child-icon')['transaction_state'] == 'accepted'
    assert state._active_action_nonce == 'child-icon'


@pytest.mark.parametrize('withdrawn', [False, True])
def test_pre_execution_output_never_finishes_navigation(navigation_clock, withdrawn):
    state, elapsed = navigation_clock
    enter_child(state, complete=False, withdrawn=withdrawn)
    elapsed[0] += 20
    assert state.get_action_transaction('open-child')['transaction_state'] == 'accepted'
    assert not state._act_transactions['open-child'].get('settle_observed')


@pytest.mark.parametrize("drained", [False, True])
def test_late_native_menu_failure_updates_original_not_successor(drained):
    state = GameState()
    state._ACTION_SETTLE_GRACE = 0
    command = {"name": "act", "args": {"index": 1}, "nonce": "prefs", "reset_generation": 0}
    assert state.submit_command_with_ack(command)[0]
    state.consume_command()
    state.push_event({"type": "command_result", "command": "act", "nonce": "prefs",
                      "success": True, "execution_pending": True})
    state.push_event({"type": "screen_content", "screens": ["preferences"],
                      "buttons": [{"label": "Return", "index": 1}]})
    state.push_event({"type": "command_result", "command": "act", "nonce": "prefs",
                      "success": True, "execution_pending": False, "navigation_entered": True,
                      "resolved_as": "button", "interaction_type": "nav"})
    state.push_event({"type": "game_state", "screen_buttons": [{"label": "Return", "index": 1}]})
    # Entry and a rendered successor screen constitute native evidence.
    view = state.get_action_transaction("prefs")
    assert view["transaction_state"] == "settled"
    if drained:
        assert state.acknowledge_action_events("prefs", view["delivery_end"])
    successor = dict(command, nonce="return")
    assert state.submit_command_with_ack(successor)[0]
    state.consume_command()
    state.push_event({"type": "command_result", "command": "act", "nonce": "prefs",
                      "success": False, "error": "Native menu unwound with an error"})
    failed = state.get_action_transaction("prefs")
    assert failed["transaction_state"] == "failed"
    assert failed["error"] == "Native menu unwound with an error"
    assert state._active_action_nonce == "return"
    assert state.get_action_transaction("return")["transaction_state"] == "accepted"
