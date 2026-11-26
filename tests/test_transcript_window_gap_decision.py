"""A decision whose unread question left the transcript window waits for the gap notice."""
import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge  # noqa: F401
from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text


@pytest.mark.parametrize('evicted', [True, False])
def test_lost_question_blocks_numbered_answer_until_wait_reports_the_gap(bridge, evicted):
    client = provision(bridge, 'window-gap-' + str(evicted))
    game = bridge.slots.get(client.credential.binding.slot_id)
    game._max_transcript = 20
    game.push_event(dict(type='context', context='in_game'))
    ctx = HandlerContext(client)
    handle_tool(ctx, 'state', {})
    game.push_event(dict(type='narration', text='Which boat should we take?'))
    if evicted:
        for _ in range(game._max_transcript):
            game.push_event(dict(type='pause', duration=0.1))
    game.set_pending_request(dict(type='choice_request', id='boat', choices=['Red', 'Blue']))
    assert (game.get_state()['transcript_floor'] > 2) is evicted

    if evicted:
        seen = handle_tool(ctx, 'state', {})
        text = render_tool_result_text(seen)
        assert seen['_data'].get('status') == 'unread_story'
        assert 'Red' not in text and 'wait' in text
        refused = handle_tool(ctx, 'act', dict(target='1', wait=False))
        assert refused.get('reason') == 'unread_story'
        assert refused.get('action_outcome') == 'refused'
        assert refused.get('delivery') == 'not_sent'
        assert game.consume_command() is None

        read = handle_tool(ctx, 'wait', dict(timeout=1))
        text = render_tool_result_text(read)
        assert 'transcript gap' in text and 'no longer available' in text
        assert 'Red' in text

    seen = handle_tool(ctx, 'state', {})
    if not evicted:
        # Control: the question is still retained, so the ordinary
        # unread-story path applies and wait shows it without a gap.
        assert seen['_data'].get('status') == 'unread_story'
        read = render_tool_result_text(handle_tool(ctx, 'wait', dict(timeout=1)))
        assert 'Which boat' in read and 'transcript gap' not in read
        seen = handle_tool(ctx, 'state', {})
    assert 'Red' in render_tool_result_text(seen)
    act = handle_tool(ctx, 'act', dict(target='1', wait=False))
    assert act.get('action_outcome') == 'pending'
    assert (game.consume_command() or {}).get('name') == 'act'
