"""MCP session-envelope startup without --slot, as used by playing agents."""
from vnflight import mcp
from vnflight.presentation_lane import run_public_tool
from vnflight.reader_continuation import attach_reader
from test_mcp_capabilities import provisioned_mcp_runtime, _capture_tool_arguments
from test_reader_continuation import context, state_with, row, reply


def test_session_envelope_mcp_restarts_do_not_repeat_delivered_story(monkeypatch, tmp_path, provisioned_mcp_runtime):
    state = state_with(row(1, 'First delivered line.'))
    read = context(tmp_path, state).client._get
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda self, *a, **k: read(*a, **k))
    delivered = []
    def dispatch(ctx, name, args):
        result = run_public_tool(ctx, name, args, lambda ctx, _: {'story': ctx.client.poll(timeout=0)})
        delivered.append([r['text'] for r in result.get('story', [])])
        return result
    # No slot/game selector: the session envelope itself owns the binding.
    _capture_tool_arguments(monkeypatch, mcp, 'wait', {}, on_dispatch=dispatch)
    state.update(transcript=[row(1, 'First delivered line.'), row(2, 'During restart.')], event_counter=2)
    _capture_tool_arguments(monkeypatch, mcp, 'wait', {}, on_dispatch=dispatch)
    _capture_tool_arguments(monkeypatch, mcp, 'wait', {}, on_dispatch=dispatch)
    assert delivered == [['First delivered line.'], ['During restart.'], []]


def test_unknown_setting_without_checkpoint_keeps_fresh_slot_read_policy(tmp_path):
    # No reading checkpoint to protect: the ordinary attach, never a refusal.
    state = state_with(row(1, 'Opening narration.'))
    state['see_visuals'] = None
    ctx = context(tmp_path, state)
    assert attach_reader(ctx, mark_new=False) is True
    state['see_visuals'] = True
    assert [r['text'] for r in reply(ctx)] == ['Opening narration.']


def test_bound_images_off_keeps_fresh_slot_read_policy(tmp_path):
    state = dict(state_with(row(1, 'Opening narration.')), see_visuals=False)
    ctx = context(tmp_path, state)
    assert attach_reader(ctx, mark_new=False)
    assert [r['text'] for r in reply(ctx)] == ['Opening narration.']
    assert ctx.reader_continuation is None
    assert not (tmp_path/'agent.reader.json').exists()
