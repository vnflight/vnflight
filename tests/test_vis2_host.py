"""More visual capture fixes (host): synthetic slots, frames and replies only."""
import base64
import io
import os
import re
import time
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from vnflight import handlers
from vnflight.reader_continuation import attach_reader
from vnflight.visual_history import VisualDelivery, VisualHistory, interleaved_visual_items
from test_reader_continuation import context, state_with, row, reply
from test_visual_history import frame, visual_story_result
from test_visual_delivery_restart import reader
from test_visual_motion_delivery import run_mcp, install_wait, report_reply_bytes
from test_mcp_capabilities import provisioned_mcp_runtime
from test_ended_wait_delivery import _quit
from session_fixtures import agent_sessions


def noise_png(size):
    stream = io.BytesIO()
    Image.frombytes('RGB', size, os.urandom(size[0] * size[1] * 3)).save(stream, format='PNG', compress_level=0)
    return base64.b64encode(stream.getvalue()).decode('ascii')


def eligibility():
    return dict(anchors=[], consumed=[], current_view='')


def bridge_state(client, state, phase):
    """Real _get over a transport answering 409 until the game registers."""
    def request(method, url, data=None, timeout=5.0, deadline=None, **kw):
        if not phase['registered']:
            client.last_http_status, client.last_http_error = 409, 'reservation_not_claimed'
            return 409, {'error': 'reservation_not_claimed'}
        client.last_http_status, client.last_http_error = 200, None
        data = deepcopy(state)
        found = re.search('[?&]since=([0-9]+)', url)
        since = int(found.group(1)) if found else 0
        data['transcript'] = [r for r in data['transcript'] if r['_seq'] > since]
        return 200, data
    vars(client).pop('_get', None)
    client._request = request


# A failed attach with nothing to protect is the ordinary attach.

@pytest.mark.parametrize('earlier_game_checkpoint', [False, True])
def test_launch_before_register_delivers_opening_story(tmp_path, earlier_game_checkpoint):
    if earlier_game_checkpoint:
        # Visuals were on for an earlier game of this session.
        old = context(tmp_path, state_with(row(1, 'Synthetic earlier game.')), game='game-old')
        attach_reader(old)
        reply(old)
        assert (tmp_path / 'agent.reader.json').exists()
    state = state_with(row(1, 'Synthetic opening one.'), row(2, 'Synthetic opening two.'))
    state['see_visuals'] = False
    ctx = context(tmp_path, state)
    phase = {'registered': False}
    bridge_state(ctx.client, state, phase)
    attach_reader(ctx)
    assert ctx.reader_attach_pending is None
    pending = handlers.handle_tool(ctx, 'state', {'brief': True, 'format': 'json'})
    assert pending['reason'] == 'reservation_pending' and pending['retry_safe'] is True
    phase['registered'] = True
    assert [r['text'] for r in reply(ctx)] == ['Synthetic opening one.', 'Synthetic opening two.']


# A frame larger than the MCP reply budget goes alone.

def test_frame_over_mcp_budget_goes_alone_and_later_frames_follow(monkeypatch, provisioned_mcp_runtime):
    history = VisualHistory()
    big = noise_png((120, 120))
    small = noise_png((8, 8))
    history.append(frame(1, image=big, before_story=True))
    history.append(frame(2, image=small, before_story=True))
    report_reply_bytes(monkeypatch, history, 30000)
    install_wait(monkeypatch, history)
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    for _ in range(3):
        run_mcp(monkeypatch, once)
    delivered = [p.meta['vnflight/visual-sequence'] for r in replies for p in r.content if p.type == 'image']
    assert delivered == [1, 2]


# Rebinding the same session re-applies its reading checkpoint.

def test_rebind_same_session_with_visuals_does_not_replay(tmp_path):
    state = state_with(row(1, 'Synthetic one.'), row(2, 'Synthetic two.'))
    from vnflight.reader_continuation import forget_reader_attachment
    ctx = context(tmp_path, state)
    ctx.client.on_binding_reset(lambda: forget_reader_attachment(ctx))
    attach_reader(ctx)
    assert reply(ctx) == []
    credential = ctx.client.credential
    ctx.client.reset_binding()  # mcp.switch_bridge_credential, same session
    ctx.client.bind_credential(credential)
    assert attach_reader(ctx)
    assert ctx.client.cursor == 2
    assert reply(ctx) == []


def test_mcp_registers_reader_reset_on_binding_reset():
    import inspect
    from vnflight import mcp
    assert 'forget_reader_attachment' in inspect.getsource(mcp.run_server)


# Unexpected 1: ending pictures arrive with the final narration.

def test_ending_frames_arrive_after_the_game_closes(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({'type': 'game_state', 'see_visuals': True, 'interactions': []})
    game.push_event(frame(1, after_story_id='second'))
    _quit(fixture)
    client.see_visuals = True
    feed = VisualDelivery()
    ctx = NS(client=client, hooks=NS(format_screenshot=None))
    result = feed.attach(ctx, visual_story_result(), feed.scope(client), {})
    frames = result['_visual_observations']['visual_frames']
    assert [f['capture_sequence'] for f in frames] == [1] and frames[0]['image']
    # The next read acknowledges them, and a closed slot releases them.
    assert '_visual_observations' not in feed.attach(ctx, {'text': 'After.'}, feed.scope(client), {})
    assert not game._visual_history._frames


def test_closed_slot_keeps_only_one_reply_of_newest_frames():
    from vnflight.visual_history import _wire_size
    history = VisualHistory()
    for n in range(1, 5):
        history.append(frame(n, image=noise_png((16, 16))))
    history.max_response_bytes = 2 * _wire_size(history._frames[-1][0], True) + 10
    history.keep_reply_tail()
    assert [f['seq'] for f, _ in history._frames] == [3, 4]
    history.max_response_bytes = 10
    history.keep_reply_tail()
    assert [f['seq'] for f, _ in history._frames] == [4]


# The handoff clean-up removes only names it wrote.

def test_handoff_clean_up_keeps_foreign_png(tmp_path, monkeypatch):
    from vnflight import visual_history
    from vnflight.visual_history import image_content_kwargs
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    ours, foreign = tmp_path / ('a' * 64 + '.png'), tmp_path / 'holiday.png'
    for path in (ours, foreign):
        path.write_bytes(b'old')
        os.utime(path, (time.time() - 3 * 86400,) * 2)
    assert image_content_kwargs(noise_png((4, 4)))['_meta']
    assert foreign.exists() and not ours.exists()


# Per-call debug keeps its details; JSON text comes first.

@pytest.mark.parametrize('fmt', ['debug', 'json'])
def test_per_call_structured_reply_puts_text_before_images(monkeypatch, provisioned_mcp_runtime, fmt):
    history = VisualHistory()
    install_wait(monkeypatch, history)
    replies = []
    async def calls(call):
        replies.append(await call('wait', {'format': fmt}))
        history.append(frame(1, before_story=True))  # captured before the next call
        replies.append(await call('wait', {'format': fmt}))
    run_mcp(monkeypatch, calls)
    content = replies[1].content
    assert [p.type for p in content][0] == 'text' and any(p.type == 'image' for p in content)
    details = any('Visual observations captured during play' in p.text for p in content if p.type == 'text')
    assert details is (fmt == 'debug')


def test_json_mode_places_pre_call_frame_after_text():
    page = {'visual_frames': [dict(seq=1, image='x', before_story=True)],
            '_capture_boundary': 'e' * 32 + ':1', 'latest_cursor': 'e' * 32 + ':1'}
    items = interleaved_visual_items('{"text": "x"}', {'text': 'x'}, page, enabled=False)
    assert [kind for kind, _ in items] == ['text', 'image']


# A call that crosses a load still records its delivered story.

@pytest.mark.parametrize("first_setting", [None, True])
def test_story_delivered_across_a_load_anchors_later_frames(tmp_path, first_setting):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    client = ctx.client
    state = state_with(row(1, 'Synthetic.'))
    phase = {'registered': True}
    bridge_state(client, state, phase)
    client.state()
    scope = feed.scope(client)
    feed.begin(client, {})
    state['instance_id'] = 'stream-b'  # a load observed inside this call
    state['see_visuals'] = first_setting
    client.state()
    # Discard the previous instance's mode, but honor a new explicit setting.
    assert client.see_visuals is (first_setting is True)
    assert client._see_visuals_observed is (first_setting is not None)
    feed.attach(ctx, visual_story_result(), scope, {})
    state['see_visuals'] = True
    history.append(frame(1, after_story_id='second'))
    client.state()
    scope = feed.scope(client)
    feed.begin(client, {})
    result = feed.attach(ctx, {'text': 'Synthetic next.'}, scope, {})
    assert [f['capture_sequence'] for f in result['_visual_observations']['visual_frames']] == [1]


# The archive keeps only frames the reader has not acknowledged, and a
# closed slot releases only what a later read acknowledges.

def _archived(fixture, client):
    return fixture.server.slots.transaction_archives.get(client.credential.binding.slot_id)


def test_archive_drops_frames_the_reader_acknowledged(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({'type': 'game_state', 'see_visuals': True, 'interactions': []})
    game.push_event(frame(1))
    game.push_event(frame(2))
    first = client.visual_history(automatic=True, eligibility=eligibility())
    assert [f['capture_sequence'] for f in first['visual_frames']] == [1, 2]
    game.push_event(frame(3))
    # The next read acknowledges the first reply (its after cursor) and
    # serves frame 3, which stays until a later read acknowledges it.
    client.visual_history(after=first['next_cursor'], automatic=True, eligibility=eligibility())
    game.push_event(frame(4))
    _quit(fixture)
    assert [f['seq'] for f, _ in _archived(fixture, client)._visual_history._frames] == [3, 4]


def test_closed_slot_frames_survive_a_read_that_is_not_acknowledged(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({'type': 'game_state', 'see_visuals': True, 'interactions': []})
    game.push_event(frame(1, after_story_id='second'))
    _quit(fixture)
    lost = client.visual_history(automatic=True, eligibility=dict(eligibility(), anchors=['second']))
    assert [f['capture_sequence'] for f in lost['visual_frames']] == [1]  # e.g. this reply failed
    again = client.visual_history(automatic=True, eligibility=dict(eligibility(), anchors=['second']))
    assert [f['capture_sequence'] for f in again['visual_frames']] == [1]
    client.visual_history(after=again['next_cursor'], automatic=True, eligibility=eligibility())
    assert not _archived(fixture, client)._visual_history._frames


# A corrupt checkpoint protects nothing.

def test_corrupt_reader_checkpoint_does_not_defer_attach(tmp_path):
    (tmp_path / 'agent.reader.json').write_text('{not json')
    state = state_with(row(1, 'Synthetic opening.'))
    state['see_visuals'] = False
    ctx = context(tmp_path, state)
    phase = {'registered': False}
    bridge_state(ctx.client, state, phase)
    attach_reader(ctx)
    assert ctx.reader_attach_pending is None
    phase['registered'] = True
    assert [r['text'] for r in reply(ctx)] == ['Synthetic opening.']
