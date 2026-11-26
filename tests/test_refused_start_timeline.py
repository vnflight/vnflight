"""A refused Start is not a timeline boundary, through real bridge admission."""
from vnflight import handlers
from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401


def test_refused_start_preserves_unread_story_and_rescue_ledger(running_bridge):
    client = provision(running_bridge, 'refused-start')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.push_event(dict(type='narration', text='Mid-run story.'))
    state.push_event(dict(type='context', context='menu'))
    state.push_event(dict(type='game_state', interactions=[
        dict(id='menu:Save', source='button', type='nav', screen='menu', display_label='Save', index=1),
        dict(id='menu:Return', source='button', type='nav', screen='menu', display_label='Return', index=2)],
        screen_buttons=[dict(id='menu:Save', label='Save', screen='menu', actions=['ShowMenu']),
                        dict(id='menu:Return', label='Return', screen='menu', actions=['Return'])]))
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, 'wait', {'timeout': 1, '_min_wait': 0})
    held = [dict(type='narration', text='Unread story.', _seq=999)]
    client._prefetched_events = list(held)
    ctx.overlay.transcript_rescued_seqs.add(4242)
    result = handlers.handle_tool(ctx, 'act', {'target': 'start', 'wait': False})
    assert result.get('ok') is False
    assert not state.pending_commands
    assert client._prefetched_events == held
    assert ctx.overlay.transcript_rescued_seqs == {4242}
