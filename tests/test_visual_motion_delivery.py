"""Owned motion records through history, restart and actual MCP content models."""
import base64
import io
import sys
from pathlib import Path

import pytest
from PIL import Image

from vnflight.visual_history import VisualHistory, interleaved_visual_items
from vnflight.visual_motion import motion_metadata, motion_caption
from test_visual_history import frame, visual_story_result
from test_visual_delivery_restart import reader, deliver
from test_mcp_capabilities import provisioned_mcp_runtime
from test_bridge_http import provisioned_bridge, _assign_slot


def motion_frame(n, total=3, **kwargs):
    value = frame(n, **kwargs)
    value['_shim_instance'] = 'owned-runtime'
    value['visual']['motion'] = dict(version=1, segment='a'*32,
        kind='sampled_motion', frame=n, frames=total, at=n*.5,
        observed_seconds=total*.5, last_observed=n == total,
        transform_completed=n == total)
    return value


def eligibility():
    return dict(anchors=[], consumed=[], current_view='')


def test_bridge_page_defers_motion_tail_without_losing_endpoint():
    history = VisualHistory()
    for n in range(1, 4): history.append(motion_frame(n))
    first = history.snapshot(automatic=True, limit=1, eligibility=eligibility())
    assert [f['capture_sequence'] for f in first['visual_frames']] == [1]
    assert first['deferred_frames'] == 2
    second = history.snapshot(after=first['next_cursor'], automatic=True, limit=1, eligibility=eligibility())
    third = history.snapshot(after=second['next_cursor'], automatic=True, limit=1, eligibility=eligibility())
    assert third['visual_frames'][0]['motion']['transform_completed']
    assert not third['has_more']


@pytest.mark.parametrize('change', ['load', 'restart'])
def test_old_motion_is_not_delivered_as_new_scene(change):
    history = VisualHistory()
    history.append(motion_frame(1, after_story_id='abandoned'))
    event = motion_frame(2, before_story=True)
    event['visual']['timeline_serial'] = 2
    if change == 'restart': event['_shim_instance'] = 'new-runtime'
    history.append(event)
    page = history.snapshot(automatic=True, eligibility=eligibility(), current_timeline=dict(
        shim_instance=event['_shim_instance'], timeline_serial=2))
    assert [f['capture_sequence'] for f in page['visual_frames']] == [2]
    assert not page['held_frames']


def test_reader_restart_continues_deferred_sequence(tmp_path):
    history = VisualHistory()
    history.reply_images = 1
    for n in range(1, 4): history.append(motion_frame(n))
    seen = []
    for _ in range(3):
        feed, ctx = reader(tmp_path, history)
        seen.extend(f['capture_sequence'] for f in deliver(feed, ctx)['_visual_observations']['visual_frames'])
    assert seen == [1, 2, 3]
    feed, ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(feed, ctx)


def test_wait_crossing_same_binding_reset_keeps_delivered_story_anchor(tmp_path):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    deliver(feed, ctx)
    before = feed.scope(ctx.client)
    ctx.client.reset_binding()
    ctx.client.see_visuals = True
    ctx.client.instance_id = 'new-stream'
    history.append(motion_frame(1, after_story_id='first'))
    result = visual_story_result()
    # The reset call delivers it using the exact narration it returned,
    # without inventing or repeating text (not one call late).
    attached = feed.attach(ctx, result, before, {})
    assert attached['_visual_observations']['visual_frames'][0]['motion']
    assert {k: v for k, v in attached.items() if k != '_visual_observations'} == result
    assert '_visual_observations' not in deliver(feed, ctx)


def test_changed_binding_does_not_credit_old_result_anchors(tmp_path):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    before = feed.scope(ctx.client)
    ctx.client.reset_binding()
    ctx.client.bridge_url = 'http://127.0.0.1:9999'
    feed.attach(ctx, visual_story_result(), before, {})
    assert not feed.story_ids


@pytest.mark.parametrize('restart', [False, True])
def test_new_history_epoch_keeps_reset_response_anchors_for_later_capture(tmp_path, restart):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    deliver(feed, ctx)
    before = feed.scope(ctx.client)
    ctx.client.reset_binding()
    ctx.client.see_visuals = True
    ctx.client.instance_id = 'new-stream'
    ctx.client._instance_reset_generation = 1
    fresh = VisualHistory()
    def read(**options):
        options.pop('timeout', None)
        return fresh.snapshot(**options)
    ctx.client.visual_history = read
    feed.attach(ctx, visual_story_result(), before, {})
    if restart:
        feed, ctx = reader(tmp_path, fresh)
        ctx.client.instance_id = 'new-stream'
        ctx.client._instance_reset_generation = 1
    fresh.append(motion_frame(1, after_story_id='first'))
    assert deliver(feed, ctx)['_visual_observations']['visual_frames'][0]['motion']
    # Second capture arrives after the epoch-changing reply, tied to another
    # line delivered by the SAME initial wait. It must not be stranded.
    fresh.append(motion_frame(2, after_story_id='second'))
    assert deliver(feed, ctx)['_visual_observations']['visual_frames'][0]['motion']['frame'] == 2


def test_motion_stays_between_its_narration_and_next_line():
    history = VisualHistory()
    history.append(motion_frame(1, after_story_id='first'))
    result = visual_story_result()
    parts = interleaved_visual_items(result['text'], result, history.snapshot())
    assert [kind for kind, _ in parts] == ['text', 'motion', 'image', 'text']
    assert parts[0][1] == '[Narrator] Same words.'
    assert '0.50s' in motion_caption(parts[1][1]['motion'])


@pytest.mark.parametrize('in_current_reply', [False, True])
def test_delayed_motion_names_earlier_narration_without_calling_scene_old(in_current_reply):
    history = VisualHistory()
    history.append(motion_frame(1, after_story_id='first'))
    result = visual_story_result() if in_current_reply else {'text': 'Selected 2.'}
    page = history.snapshot()
    page['_previous_story_ids'] = ['first']
    pieces = interleaved_visual_items(result['text'], result, page)
    motion = next(value for kind, value in pieces if kind == 'motion')
    assert motion['_earlier_narration'] is (not in_current_reply)
    caption = motion_caption(motion['motion'], earlier_narration=motion['_earlier_narration'])
    assert ('narration from an earlier reply' in caption) is (not in_current_reply)
    assert 'old scene' not in caption
    assert '_earlier_narration' not in page['visual_frames'][0]


def test_earlier_narration_notice_occurs_once_per_segment_in_a_reply():
    history = VisualHistory()
    for n in range(1, 4):
        history.append(motion_frame(n, after_story_id='first'))
    page = history.snapshot()
    page['_previous_story_ids'] = ['first']
    parts = interleaved_visual_items('No new story.', {}, page)
    assert [value['_earlier_narration'] for kind, value in parts if kind == 'motion'] == [True, False, False]


@pytest.mark.parametrize('invalid', [dict(at=float('nan')), dict(at=99), dict(frame=0),
    dict(segment='bad'), dict(frames=True), dict(kind='arbitrary')])
def test_invalid_motion_annotation_does_not_break_screenshot(invalid):
    event = motion_frame(1)
    event['visual']['motion'].update(invalid)
    history = VisualHistory()
    history.append(event)
    assert 'motion' not in history.snapshot()['visual_frames'][0]


def test_selection_adapter_requires_observed_identity_and_keeps_completion():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    try:
        from visual_motion.delivery import selected_events
    finally:
        sys.path.pop(0)
    selection = dict(kind='sampled_motion', observed_seconds=1, deferred=[], loop=None,
        frames=[dict(sequence=5, file='frame.png', at=1, reasons=['last_observed', 'transform_completed:1'])])
    with pytest.raises(ValueError, match='narration'):
        selected_events(selection, lambda _: b'png', contexts={5:dict(timeline_serial=1)}, source='s', shim_instance='r')
    events = selected_events(selection, lambda _: b'png', contexts={5:dict(timeline_serial=1, after_story_id='owned-line')}, source='s', shim_instance='r')
    assert events[0]['visual']['after_story_id'] == 'owned-line'
    assert motion_metadata(events[0]['visual']['motion'])['transform_completed']


def run_mcp(monkeypatch, callback):
    """Real content validation/serialization; only stdio and server scheduling fake."""
    import mcp.server
    import mcp.server.stdio
    from vnflight import mcp as module
    captured = {}
    class Server:
        def __init__(self, *a, **kw): pass
        def list_tools(self): return lambda fn: fn
        def call_tool(self):
            def register(fn): captured['call'] = fn; return fn
            return register
        def create_initialization_options(self): return {}
        async def run(self, *args): await callback(captured['call'])
    class Stdio:
        async def __aenter__(self): return None, None
        async def __aexit__(self, *a): pass
    monkeypatch.setattr(mcp.server, 'Server', Server)
    monkeypatch.setattr(mcp.server.stdio, 'stdio_server', Stdio)
    module.run_server(bridge_url='http://127.0.0.1:9', capabilities='play')


def report_reply_bytes(monkeypatch, history, budget):
    """The bridge pages under its own budget; MCP assembly applies this one."""
    snapshot = history.snapshot
    monkeypatch.setattr(history, 'snapshot', lambda **kw: dict(snapshot(**kw), reply_bytes=budget))


def install_wait(monkeypatch, history, *, images=True):
    from vnflight import mcp, handlers
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *a, **kw: (200, {'see_visuals': images}))
    contexts = []
    def wait(ctx, args):
        ctx.client.see_visuals = images
        # As after any real state read: the reading checkpoint pairs with the
        # image checkpoint, so a restart neither repeats nor skips either.
        ctx.client.instance_id = ctx.client.instance_id or 'owned-instance'
        def read(**options):
            options.pop('timeout', None)
            return history.snapshot(**options)
        ctx.client.visual_history = read
        contexts.append(ctx)
        return dict(text='Owned action result remains visible.')
    monkeypatch.setitem(handlers._HANDLERS, 'wait', wait)
    return contexts


def test_actual_mcp_budget_defers_before_checkpoint_and_restart(monkeypatch, tmp_path, provisioned_mcp_runtime):
    history = VisualHistory()
    # Valid but deliberately uncompressed owned PNG; make payload dominate notes.
    stream = io.BytesIO()
    Image.new('RGB', (40, 40), 'red').save(stream, format='PNG', compress_level=0)
    png = base64.b64encode(stream.getvalue()).decode('ascii')
    for n in range(1, 4): history.append(motion_frame(n, image=png, before_story=True))
    report_reply_bytes(monkeypatch, history, 10500)
    contexts = install_wait(monkeypatch, history)
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    for _ in range(3): run_mcp(monkeypatch, once)
    observed = []
    for reply in replies:
        assert not reply.isError
        assert any('Owned action result' in p.text for p in reply.content if p.type == 'text')
        images = [p for p in reply.content if p.type == 'image']
        assert len(images) == 1
        observed.extend(p.meta['vnflight/motion']['frame'] for p in images)
        assert len(reply.model_dump_json(by_alias=True).encode()) <= 10500
    assert observed == [1, 2, 3]
    assert next(p for p in replies[-1].content if p.type == 'image').meta['vnflight/motion']['last_observed']
    saved = __import__('json').loads((tmp_path/'agent-session.visual.json').read_text())
    assert saved['cursor'].endswith(':3')


def test_images_off_does_not_fetch_or_render_motion(monkeypatch, provisioned_mcp_runtime):
    history = VisualHistory()
    history.append(motion_frame(1))
    install_wait(monkeypatch, history, images=False)
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    run_mcp(monkeypatch, once)
    assert [p.type for p in replies[0].content] == ['text']


def test_unread_anchor_does_not_reverse_a_motion_sequence():
    history = VisualHistory()
    history.append(motion_frame(1, after_story_id='unread'))
    history.append(motion_frame(2, before_story=True))
    assert not history.snapshot(automatic=True, eligibility=eligibility())['visual_frames']
    page = history.snapshot(automatic=True, eligibility=dict(eligibility(), anchors=['unread']))
    assert [f['capture_sequence'] for f in page['visual_frames']] == [1, 2]


def test_new_scene_without_a_new_line_follows_the_action():
    history = VisualHistory()
    boundary = history.snapshot(status_only=True)['latest_cursor']
    history.append(motion_frame(1, after_story_id='old-line'))
    page = history.snapshot()
    page.update(_previous_story_ids=['old-line'], _capture_boundary=boundary)
    pieces = interleaved_visual_items('Selected Leave.', {}, page)
    assert pieces[0] == ('text', 'Selected Leave.')
    assert pieces[-1][0] == 'image'


def test_failed_reply_preparation_does_not_consume_motion_or_change_action(tmp_path):
    history = VisualHistory()
    history.append(motion_frame(1))
    feed, ctx = reader(tmp_path, history)
    def fail(*args): raise ValueError('Owned formatting fault')
    ctx.visual_reply_prepare = fail
    result = deliver(feed, ctx, dict(text='Action applied.', action_outcome='applied'))
    assert result['action_outcome'] == 'applied'
    assert feed.cursor is None
    assert result['_visual_observations']['unavailable']
    ctx.visual_reply_prepare = None
    assert deliver(feed, ctx)['_visual_observations']['visual_frames'][0]['motion']


def test_final_byte_guard_keeps_previously_delivered_ledger_entries():
    from vnflight.visual_motion import defer_reply_frames
    page = dict(next_cursor='a:5', visual_frames=[dict(seq=3), dict(seq=5)],
                consumed_sequences=[], _previous_consumed=[4])
    defer_reply_frames(page, {3})
    assert page['next_cursor'] == 'a:4'
    # An earlier omitted frame can move the cursor behind a consumed sibling.
    page = dict(next_cursor='a:5', visual_frames=[dict(seq=3), dict(seq=5)],
                consumed_sequences=[], _previous_consumed=[4])
    defer_reply_frames(page, set())
    assert page['consumed_sequences'] == [4]


def test_http_motion_metadata_and_paging_do_not_consume_narration(provisioned_bridge):
    slot = _assign_slot(provisioned_bridge)
    gs, client = provisioned_bridge.manager.get(slot), provisioned_bridge.clients[slot]
    for n in range(1, 4):
        event = motion_frame(n, before_story=True)
        event['_shim_instance'] = client.fixture_shim_instance
        gs.push_event(event)
    gs.push_event(dict(type='narration', text='Owned unread line.'))
    before = gs.get_state()['transcript']
    page = client.visual_history(automatic=True, limit=1, eligibility=eligibility())
    assert page['visual_frames'][0]['motion']['frame'] == 1
    assert page['deferred_frames'] == 2
    assert gs.get_state()['transcript'] == before


def test_first_sample_goes_alone_over_a_tiny_budget(monkeypatch, provisioned_mcp_runtime):
    history = VisualHistory()
    history.append(motion_frame(1, total=2))
    history.append(motion_frame(2, total=2))
    install_wait(monkeypatch, history)
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    report_reply_bytes(monkeypatch, history, 1)
    run_mcp(monkeypatch, once)
    assert len([p for p in replies[-1].content if p.type == 'image']) == 1
    assert any('More motion samples' in p.text for p in replies[-1].content if p.type == 'text')
    run_mcp(monkeypatch, once)
    assert len([p for p in replies[-1].content if p.type == 'image']) == 1


def test_missing_endpoint_is_reported_once_without_endless_deferral(monkeypatch, provisioned_mcp_runtime):
    history = VisualHistory(max_frame_bytes=1)
    history.append(motion_frame(1, total=1))
    install_wait(monkeypatch, history)
    replies = []
    async def twice(call):
        replies.append(await call('wait', {}))
        replies.append(await call('wait', {}))
    run_mcp(monkeypatch, twice)
    first = ' '.join(p.text for p in replies[0].content if p.type == 'text')
    assert 'sample 1/1 is unavailable' in first
    assert 'More motion samples' not in first
    assert not any('unavailable' in p.text for p in replies[1].content if p.type == 'text')


@pytest.mark.parametrize('as_json', [False, True])
def test_prepared_reply_is_historical_when_recovered_after_cancellation(monkeypatch, provisioned_mcp_runtime, as_json):
    import json
    from mcp.types import CallToolResult, TextContent, ImageContent
    from vnflight import mcp
    from test_visual_history import PNG
    prepared = CallToolResult(content=[TextContent(type='text', text=(
        json.dumps(dict(surface_current=True, controls=[dict(label='Owned choice')])) if as_json else 'Owned choice.')),
        ImageContent(type='image', data=PNG, mimeType='image/png')])
    historical = mcp._cancelled_public_result(dict(
        _visual_observations={'_prepared_reply':prepared.model_dump(by_alias=True)}))
    monkeypatch.setattr(mcp, 'handle_tool', lambda *a, **kw: historical)
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *a, **kw: (200, {}))
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    run_mcp(monkeypatch, once)
    assert 'not current' in replies[0].content[0].text
    if as_json:
        assert json.loads(replies[0].content[1].text)['surface_current'] is False
    assert sum(p.type == 'image' for p in replies[0].content) == 1


@pytest.mark.parametrize("budget,expected", [("16 KiB", [[1, 2], [], [], [], []]), ("1350", [[1], [2], [], [], []])])
def test_count_skips_survive_mcp_byte_deferral(monkeypatch, provisioned_mcp_runtime, budget, expected):
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_BYTES", budget)
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", "2")
    history = VisualHistory()
    for n in range(1, 7):
        view = {"view_kind": "map", "view_stage": "settled", "view_anchor": "%032x" % n} if n <= 2 else {}
        history.append(frame(n, before_story=True, **view))
    initial = history.snapshot(automatic=True, eligibility={"anchors": [], "consumed": []})
    assert [f["seq"] for f in initial["visual_frames"]] == [1, 2] and not initial["has_more"]
    install_wait(monkeypatch, history)
    pages = []

    async def read(call):
        for _ in range(5):
            reply = await call("wait", {})
            assert not reply.isError
            pages.append([part.meta["vnflight/visual-sequence"] for part in reply.content if part.type == "image"])

    run_mcp(monkeypatch, read)
    assert pages == expected
