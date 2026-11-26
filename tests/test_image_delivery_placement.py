"""Images arrive where their narration was delivered (host reader)."""
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from vnflight import handlers
from vnflight.format import build_wait_data
from vnflight.presentation import story_section
from vnflight.reader_continuation import attach_reader
from vnflight.visual_history import VisualDelivery, VisualHistory, _wire_size

from test_reader_continuation import context, row, state_with
from test_visual_delivery_restart import deliver, reader
from test_visual_history import frame


def lines(*ids):
    rows = build_wait_data([dict(type='dialogue', character='N', text='Line %s.' % i, story_id=i,
                                 _source_id='src', _source_seq=n, _seq=n)
                            for n, i in enumerate(ids, 1)])['story']
    return dict(text='\n'.join('[N] Line %s.' % i for i in ids),
                _story_render_sections=[story_section(r) for r in rows])


def seqs(result):
    return [f['capture_sequence'] for f in (result.get('_visual_observations') or {}).get('visual_frames', [])]


def bridge_reader(tmp_path, state, history):
    ctx = context(tmp_path, state)
    ctx.client.instance_id = 'stream-a'
    def get(path, params=None, **kw):
        if path != '/state':
            return 404, {}
        data = deepcopy(state)
        since = int((params or {}).get('since', 0) or 0)
        data['transcript'] = [r for r in data['transcript'] if r['_seq'] > since]
        return 200, data
    def read(**options):
        options.pop('timeout', None)
        return history.snapshot(**options)
    ctx.client._get = get
    ctx.client._post = lambda path, body, **kw: (404, {})
    ctx.client.visual_history = read
    ctx.visual_delivery = VisualDelivery()
    return ctx


# Item 1: every format credits the story it delivers.

@pytest.mark.parametrize('fmt', ['text', 'quiet', 'json', 'debug'])
def test_story_anchored_frame_arrives_in_every_format(tmp_path, fmt):
    state = state_with()
    history = VisualHistory()
    ctx = bridge_reader(tmp_path, state, history)
    attach_reader(ctx)
    state['transcript'] = [row(1, 'The door opens.', story_id='s1', _source_id='shim', _source_seq=1),
                           row(2, 'A stranger enters.', story_id='s2', _source_id='shim', _source_seq=2)]
    state['event_counter'] = 2
    history.append(frame(1, after_story_id='s2'))
    result = handlers.handle_tool(ctx, 'wait', {'format': fmt, 'timeout': 0.3})
    assert seqs(result) == [1]
    assert 's2' in ctx.visual_delivery.story_ids


# Item 2: a load keeps the record of narration already delivered.

def _load_during_next_call(feed, ctx, result):
    scope = feed.scope(ctx.client)
    feed.begin(ctx.client, {})
    ctx.client.reset_binding()  # what _observe_instance does on a same-stream load
    ctx.client.instance_id, ctx.client._instance_reset_generation, ctx.client.see_visuals = 'stream-a', 1, True
    return feed.attach(ctx, result, scope, {})


def test_late_frame_of_delivered_line_survives_a_load(tmp_path):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    assert seqs(deliver(feed, ctx, lines('L'))) == []
    history.append(frame(1, after_story_id='L'))  # reached the bridge after that reply's read
    # The same binding reads its pictures in the load's own reply.
    loaded = _load_during_next_call(feed, ctx, lines('M'))
    assert seqs(loaded) == [1]
    assert 'L' in loaded['_visual_observations']['_previous_story_ids']  # placed before the receipt
    assert seqs(deliver(feed, ctx, lines('N'))) == []


def test_byte_deferred_frames_survive_a_load(tmp_path):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    for n in (1, 2, 3):
        history.append(frame(n, after_story_id='L'))
    history.max_response_bytes = _wire_size(history._frames[0][0], True) + 1  # one frame per reply
    first = deliver(feed, ctx, lines('L'))
    assert seqs(first) == [1] and first['_visual_observations']['has_more']
    got = seqs(_load_during_next_call(feed, ctx, lines('M')))
    for _ in range(3):
        got += seqs(deliver(feed, ctx, lines('N')))
    assert got == [2, 3]


# Item 3: images start where narration starts.

def _unknown_setting_reader(tmp_path, history, *, attached):
    feed, ctx = reader(tmp_path, history)
    client = ctx.client
    client.see_visuals = False
    client._get = lambda *a, **k: (409, {'error': 'reservation_not_claimed'})
    calls = []
    client.attach_to_running_slot = lambda **k: calls.append(1) or attached
    hctx = NS(client=client, hooks=ctx.hooks, visual_delivery=feed, reader_continuation=None,
              reader_attach_pending=None)
    return feed, client, hctx, calls


@pytest.mark.parametrize('mark_new', [True, False], ids=['failed-attach', 'session-start'])
def test_opening_images_arrive_when_narration_starts_at_the_beginning(tmp_path, mark_new):
    history = VisualHistory()
    feed, client, hctx, _ = _unknown_setting_reader(tmp_path, history, attached=False)
    attach_reader(hctx, mark_new=mark_new)
    assert client.cursor == 0 and not feed._needs_baseline
    history.append(frame(1, before_story=True))
    history.append(frame(2, after_story_id='O1'))
    client.see_visuals = True  # the first read reports the opt-in
    assert seqs(feed.attach(hctx, lines('O1'), feed.scope(client), {})) == [1, 2]
    assert hctx.reader_continuation is not None  # narration checkpoints with the images


def test_fast_forwarded_narration_still_skips_old_images(tmp_path):
    history = VisualHistory()
    history.append(frame(1, before_story=True))
    feed, client, hctx, calls = _unknown_setting_reader(tmp_path, history, attached=True)
    assert attach_reader(hctx) is True and calls
    assert feed._needs_baseline
    client.see_visuals = True
    assert seqs(feed.attach(hctx, lines('O1'), feed.scope(client), {})) == []


# Item 4: a raw load command releases images like the load tool.

def test_command_load_releases_images(tmp_path, monkeypatch):
    state = state_with()
    history = VisualHistory()
    ctx = bridge_reader(tmp_path, state, history)
    attach_reader(ctx)
    history.append(frame(1, after_story_id='R1'))
    loaded = []
    monkeypatch.setattr(handlers, 'handle_load', lambda c, p: loaded.append(p) or lines('R1'))
    result = handlers.handle_tool(ctx, 'command', {'name': 'load', 'args': {'slot': '1'}})
    assert loaded and seqs(result) == [1]
