"""Synthetic frames only; no SDK processes or game assets required."""
import ast
import threading
from types import SimpleNamespace as NS

import pytest

from vnflight.visual_history import VisualHistory
from test_shim_static import (parse_shim_python, exec_shim_nodes,
    _screenshot_namespace, _screenshot_player, _FakeClock, _RecordingClient)
from test_mcp_capabilities import provisioned_mcp_runtime
from test_bridge_http import provisioned_bridge, _assign_slot


PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=='


def frame(seq, image=PNG, source='capture-source', **context):
    if not context:
        context['before_story'] = True
    return dict(type='screenshot', image=image, _source_id=source,
                visual=dict(sequence=seq, captured_at=float(seq), timeline_serial=1,
                            say_serial=2, triggers=['scene_change'], **context))


def test_capture_ignores_stale_edit_state_without_a_published_visual_anchor():
    player, clock, client = _screenshot_player(), _FakeClock(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b'pixels')
    runtime = NS(timeline_serial=1, last_story=(1, {'story_id': 'occurrence-a'}))
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=runtime, _vnf_presented_say=lambda: None)
    ns['_vnf_capture_screenshot'](triggers=['scene_change'])
    history = VisualHistory()
    event = dict(client.pushes[0], _source_id='capture')
    event['visual']['sequence'] = 1
    history.append(event)
    assert history.snapshot()['visual_frames'][0]['after_story_id'] == 'occurrence-a'
    runtime.timeline_serial = 2
    ns['_vnf_capture_screenshot'](triggers=['initial_view'])
    assert 'after_story_id' not in client.pushes[-1]['visual']
    assert client.pushes[-1]['visual']['before_story'] is True


def visual_story_result():
    from vnflight.format import build_wait_data
    from vnflight.presentation import story_section
    rows = build_wait_data([
        dict(type='dialogue', character='Narrator', text='Same words.',
             story_id=identity, _source_id='shim-source', _source_seq=n, _seq=n)
        for n, identity in enumerate(('first', 'second'), 1)
    ])['story']
    return dict(text='[Narrator] Same words.\n[Narrator] Same words.',
        pending='--- CHOICE REQUIRED ---\n1: Continue',
        _story_render_sections=[story_section(row) for row in rows])


@pytest.mark.parametrize('new_story', [False, True])
def test_title_capture_follows_published_narration_across_timeline_reset(new_story):
    from vnflight.format import build_wait_data
    from vnflight.presentation import story_section
    from vnflight.visual_history import interleaved_visual_items
    player, clock, client = _screenshot_player(), _FakeClock(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b'pixels')
    runtime = NS(timeline_serial=1, last_story=None)
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=runtime,
              _vnf_presented_say=lambda: None, _VNF_CONTROL_EXCEPTIONS=(),
              _vnf_story_edit_metadata=lambda event, parent, allow_edit: None)
    publisher = next(n for n in parse_shim_python().body
                     if isinstance(n, ast.FunctionDef) and n.name == '_vnf_publish_story_event')
    exec_shim_nodes([publisher], ns)
    # The ending and title can be captured before the host delivers either.
    ns['_vnf_publish_story_event'](dict(type='dialogue', character='Narrator',
        text='The last light fades.', story_id='ending-line'))
    runtime.timeline_serial = 2
    runtime.last_story = None
    if new_story:
        ns['_vnf_publish_story_event'](dict(type='dialogue', character='Narrator',
            text='Another day begins.', story_id='new-line'))
    ns['_vnf_capture_screenshot'](triggers=['initial_view'])
    capture = client.pushes[-1]
    if not new_story:
        assert runtime.last_story is None
    expected_id = client.pushes[-2]['story_id']
    assert capture['visual'].get('after_story_id') == expected_id
    assert 'before_story' not in capture['visual']
    history = VisualHistory()
    capture.update(_source_id='capture')
    capture['visual']['sequence'] = 1
    history.append(capture)
    rows = build_wait_data([dict(row, _seq=i, _source_seq=i, _source_id='shim')
                           for i, row in enumerate(client.pushes[:-1], 1)])['story']
    sections = [story_section(row) for row in rows]
    text = '\n'.join(section['text'] for section in sections)
    result = dict(text=text, _story_render_sections=sections)
    parts = interleaved_visual_items(text, result, history.snapshot())
    assert parts == [('text', text), ('image', capture['image'])]


def test_mcp_interleaves_by_occurrence_before_live_controls(monkeypatch, provisioned_mcp_runtime):
    from vnflight import mcp
    from test_mcp_capabilities import _capture_tool_arguments
    history = VisualHistory()
    history.append(frame(1, after_story_id='first'))
    history.append(frame(2, after_story_id='second'))
    output = _capture_tool_arguments(monkeypatch, mcp, 'wait', {},
        on_dispatch=lambda *_: dict(visual_story_result(), _visual_observations=history.snapshot()),
        return_capture=True)['result']
    parts = output.content
    assert [p.type for p in parts] == ['text', 'image', 'text', 'image', 'text']
    assert parts[0].text == '[Narrator] Same words.'
    assert parts[2].text == '\n[Narrator] Same words.'
    assert 'CHOICE REQUIRED' in parts[4].text
    from vnflight.handlers import render_tool_result_text
    assert ''.join(p.text for p in parts if p.type == 'text') == render_tool_result_text(visual_story_result())


def test_unplaced_frames_remain_in_capture_order_and_json_is_not_split():
    from vnflight.visual_history import interleaved_visual_items
    from vnflight.handlers import render_tool_result_text
    result = visual_story_result()
    text = render_tool_result_text(result)
    page = {'visual_frames': [dict(after_story_id='hidden', image='one'),
                              dict(after_story_id='second', image='two')]}
    assert interleaved_visual_items(text, result, page) == [('text', text), ('image', 'one'), ('image', 'two')]
    page['visual_frames'][0]['after_story_id'] = 'first'
    assert interleaved_visual_items('{}', result, page, enabled=False) == [
        ('text', '{}'), ('image', 'one'), ('image', 'two')]


def test_initial_background_precedes_first_story_in_new_timeline():
    from vnflight.visual_history import interleaved_visual_items
    history = VisualHistory()
    history.append(frame(1, before_story=True))
    result = dict(text='[Narrator] A new scene.', _story_render_sections=[
        dict(channel='text', text='[Narrator] A new scene.', occurrence_ids=['story:start'])])
    text = 'Selected Start\n\n[Narrator] A new scene.'
    assert interleaved_visual_items(text, result, history.snapshot()) == [
        ('text', 'Selected Start\n\n'), ('image', PNG), ('text', '[Narrator] A new scene.')]


def test_capture_after_previous_reply_precedes_new_story_and_reset_forgets_it():
    from vnflight.visual_history import VisualDelivery, interleaved_visual_items
    delivery = VisualDelivery()
    page = {'visual_frames': [dict(after_story_id='second', image=PNG, seq=1)], 'next_cursor': 'x:1', 'latest_cursor': 'x:1'}
    client = NS(see_visuals=True, visual_history=lambda **kw: dict(page))
    ctx = NS(client=client, hooks=NS(format_screenshot=None))
    delivery.attach(ctx, visual_story_result(), delivery.scope(client), {})
    output = delivery.attach(ctx, {'text': 'Next scene.'}, delivery.scope(client), {})
    parts = interleaved_visual_items('Next scene.', output, output['_visual_observations'])
    assert parts == [('image', PNG), ('text', 'Next scene.')]
    delivery.reset()
    output = delivery.attach(ctx, {'text': 'Next scene.'}, delivery.scope(client), {})
    assert interleaved_visual_items('Next scene.', output, output['_visual_observations'])[0] == ('text', 'Next scene.')


def test_pages_are_repeatable_and_independent_of_image_inclusion():
    history = VisualHistory()
    for n in range(1, 6):
        history.append(frame(n))
    first = history.snapshot(limit=2)
    assert [f['capture_sequence'] for f in first['visual_frames']] == [1, 2]
    assert first['has_more']
    assert history.snapshot(limit=2) == first
    second = history.snapshot(after=first['next_cursor'], images=False)
    assert [f['capture_sequence'] for f in second['visual_frames']] == [3, 4, 5]
    assert all('image' not in f for f in second['visual_frames'])
    assert not second['has_more']
    assert history.snapshot(after=second['next_cursor'])['visual_frames'] == []
    first['visual_frames'][0]['triggers'].clear()
    assert history.snapshot()['visual_frames'][0]['triggers'] == ['scene_change']


def test_retention_and_new_bridge_cannot_silently_reuse_a_cursor():
    history = VisualHistory(max_frames=2)
    initial = history.snapshot()['next_cursor']
    for n in range(1, 5):
        history.append(frame(n))
    page = history.snapshot(after=initial)
    assert page['gap'] == {'reason': 'retention', 'unavailable_through': 2}
    assert [f['seq'] for f in page['visual_frames']] == [3, 4]
    replacement = VisualHistory()
    page = replacement.snapshot(after=page['next_cursor'])
    assert page['gap']['reason'] == 'history_reset'
    assert page['visual_frames'] == []


def test_bytes_are_bounded_and_oversize_frame_is_an_explicit_loss():
    import base64
    history = VisualHistory(max_bytes=5500, max_frame_bytes=2000)
    raw = base64.b64encode(b'a' * 1800).decode('ascii')
    history.append(frame(1, raw))
    history.append(frame(2, raw))
    assert history._bytes <= history.max_bytes
    page = history.snapshot()
    assert page['gap']['reason'] == 'retention'
    history.append(frame(3, base64.b64encode(b'x' * 2001).decode('ascii')))
    assert history._bytes <= history.max_bytes
    missing = history.snapshot()['visual_frames'][-1]
    assert missing['image_unavailable'] == 'frame_size_limit'
    assert 'image' not in missing


def test_response_budget_pages_without_dropping_frames():
    import base64
    history = VisualHistory(max_response_bytes=1800)
    for n in range(1, 4):
        history.append(frame(n, base64.b64encode(b'x' * 1000).decode('ascii')))
    first = history.snapshot()
    assert len(first['visual_frames']) == 1
    second = history.snapshot(after=first['next_cursor'])
    assert second['visual_frames'][0]['capture_sequence'] == 2
    assert len(history.snapshot(images=False)['visual_frames']) == 3


def test_source_losses_and_process_clock_boundaries_are_explicit():
    history = VisualHistory()
    history.append(frame(3))
    history.append(frame(3))  # replay cannot invent a second observation
    history.append(frame(5))
    history.append(frame(1, source='new-process'))
    frames = history.snapshot()['visual_frames']
    assert len(frames) == 3
    assert frames[0]['gap_before'] == {'reason': 'captures_missing', 'count': 2}
    assert frames[1]['gap_before'] == {'reason': 'captures_missing', 'count': 1}
    assert frames[2]['gap_before'] == {'reason': 'capture_source_changed'}
    assert frames[2]['captured_at'] == 1
    assert all('duration' not in f for f in frames)


@pytest.mark.parametrize('options', [dict(limit=0), dict(limit=9), dict(limit=True),
    dict(images='false'), dict(after='broken'), dict(after='epoch:-1')])
def test_invalid_options_refused(options):
    with pytest.raises(ValueError):
        VisualHistory().snapshot(**options)


def test_bridge_history_does_not_enter_story_or_survive_reset():
    from vnflight.bridge import GameState
    gs = GameState()
    gs.push_event({'type': 'screenshot', 'image': PNG})
    assert gs.get_visual_history()['visual_frames'] == []
    gs.push_event(frame(1))
    page = gs.get_visual_history()
    assert page['visual_frames'][0]['image'] == PNG
    assert not gs.transcript
    assert gs.get_screenshot_snapshot()['screenshot'] == PNG
    gs.reset()
    assert gs.get_visual_history(after=page['next_cursor'])['gap']['reason'] == 'history_reset'


def test_show_changes_within_one_say_bypass_interval_but_identical_pixels_dedupe():
    player, clock, client = _screenshot_player(), _FakeClock(), _RecordingClient()
    player.see_visuals = True
    images = iter([b'first', b'second', b'second'])
    ns, _ = _screenshot_namespace(clock, client, player, lambda: next(images))
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=NS(timeline_serial=5),
              _vnf_presented_say=lambda: {'serial': 9})
    capture = ns['_vnf_capture_screenshot']
    capture(triggers=['scene_change'])
    clock.now += .02
    capture(triggers=['scene_change'])
    clock.now += .02
    capture(triggers=['scene_change'])
    assert len(client.pushes) == 2
    assert [e['visual']['say_serial'] for e in client.pushes] == [9, 9]
    assert client.pushes[1]['visual']['captured_at'] > client.pushes[0]['visual']['captured_at']
    assert all(e['visual']['timeline_serial'] == 5 for e in client.pushes)


def test_after_draw_records_triggers_and_hide_requests_a_frame_only_when_enabled():
    from test_postrender_screenshots import environment
    from test_shim_static import load_shim_functions
    ns, iface, frames = environment()
    ns['vnf_player'].see_visuals = True
    ns['_vnf_client'] = NS(_visual_last_context=(1, 4))
    captures = []
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw)
    ns['_vnf_request_screenshot']('scene_change')
    ns['_vnf_request_screenshot']('interaction')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [{'triggers': ['scene_change']}]
    calls = []
    ns = load_shim_functions('_vnf_hide_wrapper', namespace=dict(
        vnf_player=NS(enabled=True, see_visuals=True),
        _vnf_client=NS(push_event=lambda e: None), _vnf_log=lambda *a: None,
        _vnf_text=str, _vnf_request_screenshot=lambda reason: calls.append(reason),
        _vnf_original_hide=lambda *a, **kw: None))
    ns['_vnf_hide_wrapper']('synthetic')
    assert calls == ['scene_change']
    ns['vnf_player'].see_visuals = False
    ns['_vnf_hide_wrapper']('synthetic')
    assert calls == ['scene_change']


def test_ordinary_dialogue_refreshes_do_not_become_visual_history():
    from test_postrender_screenshots import environment
    ns, iface, _ = environment()
    ns['vnf_player'].see_visuals = True
    ns['_vnf_client'] = NS()
    captures = []
    def capture(**kw):
        captures.append(kw)
        if kw.get('triggers'):
            ns['_vnf_client']._visual_last_context = (ns['_vnf_runtime'].timeline_serial, 1)
    ns['_vnf_capture_screenshot'] = capture
    for _ in range(4):
        ns['_vnf_request_screenshot']('interaction')
        ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [{'triggers': ['initial_view']}, {}, {}, {}]
    ns['_vnf_request_screenshot']('scene_change')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures[-1] == {'triggers': ['scene_change']}
    ns['_vnf_runtime'].timeline_serial += 1
    ns['_vnf_request_screenshot']('interaction')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures[-1] == {'triggers': ['initial_view']}


def test_mod_presentation_hint_coalesces_and_respects_disabled_visuals():
    from test_postrender_screenshots import environment
    from test_shim_static import load_shim_functions
    ns, iface, _ = environment()
    ns.update(load_shim_functions('_vnf_request_visual_capture', namespace=ns))
    ns['vnf_player'].see_visuals = True
    ns['vnf_player'].screenshot_on = 'interaction'
    ns['_vnf_client'] = NS(_visual_last_context=(1, 4))
    captures = []
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw)
    ns['_vnf_request_visual_capture']()
    ns['_vnf_request_visual_capture']()
    assert not captures
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [{'triggers': ['presentation_change']}]
    ns['vnf_player'].see_visuals = False
    ns['_vnf_request_visual_capture']()
    ns['_vnf_screenshot_after_draw'](iface)
    assert len(captures) == 1


def test_transition_pause_keeps_visual_intent_until_new_scene_is_drawn():
    from test_postrender_screenshots import environment
    ns, iface, _ = environment()
    ns['vnf_player'].see_visuals = True
    ns['_vnf_client'] = NS(_visual_last_context=(1, 4))
    captures = []
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append((iface.surftree, kw))
    iface.trans_pause = True
    ns['_vnf_request_screenshot']('scene_change')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [('old', {})]
    assert ns['_vnf_runtime']._vnf_screenshot_pending == {'scene_change': True}
    iface.trans_pause = False
    iface.surftree = 'new-scene'
    ns['_vnf_request_screenshot']('interaction')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures[-1] == ('new-scene', {'triggers': ['scene_change']})
    assert ns['_vnf_runtime']._vnf_screenshot_pending is None


def test_identical_visual_does_not_repeat_just_because_say_owner_changed():
    player, clock, client = _screenshot_player(), _FakeClock(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b'same-pixels')
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=NS(timeline_serial=1),
              _vnf_presented_say=lambda: {'serial': 1})
    ns['_vnf_capture_screenshot'](triggers=['scene_change'])
    ns['_vnf_presented_say'] = lambda: {'serial': 2}
    ns['_vnf_capture_screenshot'](triggers=['scene_change'])
    assert len(client.pushes) == 1
    ns['_vnf_runtime'].timeline_serial = 2
    ns['_vnf_capture_screenshot'](triggers=['initial_view'])
    assert len(client.pushes) == 2


def test_shim_history_queue_is_bounded_and_retains_sequence_gaps():
    tree = parse_shim_python()
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VNFBridgeClient')
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_queue_screenshot')
    native = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_vnf_native_str')
    ns = exec_shim_nodes([native, method], dict(_vnf_event=threading.Event))
    client = NS(_screenshot_outbox_condition=threading.Condition(), _screenshot_source_serial=0,
                _source_id='shim', _screenshot_source_id='captures', _screenshot_outbox=[],
                _cfg=NS(screenshot_outbox_mb=1))
    queue = ns['_queue_screenshot']
    image = 'x' * (256 * 1024)
    for n in range(20):
        queue(client, '/event', dict(type='screenshot', image=image, visual={}))
    assert [item['data']['visual']['sequence'] for item in client._screenshot_outbox] == list(range(17, 21))
    history = VisualHistory()
    history.append(dict(client._screenshot_outbox[0]['data'], image='x'))
    assert history.snapshot()['visual_frames'][0]['gap_before']['count'] == 16
    queue(client, '/event', dict(type='screenshot', image='stream'))
    # A stream-only frame that does not fit goes, not an agent-visible one.
    assert [item['data']['visual']['sequence'] for item in client._screenshot_outbox] == [17, 18, 19, 20]
    queue(client, '/event', dict(type='screenshot', image='x' * (1024 * 1024 + 1), visual={}))
    # The newest frame is admitted whatever its size; older automatic frames go first.
    assert [item['data']['visual']['sequence'] for item in client._screenshot_outbox] == [21]


def test_mcp_returns_images_without_capture_chatter(monkeypatch, provisioned_mcp_runtime):
    from vnflight import mcp
    from test_mcp_capabilities import _capture_tool_arguments
    history = VisualHistory()
    history.append(frame(1))
    history.append(frame(2))
    result = _capture_tool_arguments(monkeypatch, mcp, 'wait', {},
        on_dispatch=lambda *_: dict(text='Synthetic story.', _visual_observations=history.snapshot()),
        return_capture=True)['result']
    assert [part.type for part in result.content] == ['text', 'image', 'image']
    assert 'Synthetic story.' in result.content[0].text
    assert 'Captured frame' not in result.content[0].text
    assert result.content[1].data == PNG
    assert result.content[2].data == PNG
    assert PNG not in result.content[0].text


def test_automatic_delivery_is_read_only_formats_images_and_does_not_repeat():
    from vnflight.visual_history import VisualDelivery
    history = VisualHistory()
    history.append(frame(1))
    calls = []
    def read(**options):
        calls.append(options)
        options.pop('timeout')
        return history.snapshot(**options)
    client = NS(visual_history=read, see_visuals=True, bridge_url='bridge', slot_prefix='1', credential=object())
    ctx = NS(client=client, hooks=NS(format_screenshot=lambda s: 'formatted:' + s))
    feed = VisualDelivery()
    result = feed.attach(ctx, {'text': 'Synthetic story.'}, feed.scope(client), {})
    assert result['_visual_observations']['visual_frames'][0]['image'] == 'formatted:' + PNG
    assert calls[0]['automatic'] is True
    assert '_visual_observations' not in feed.attach(ctx, {'text': 'Later.'}, feed.scope(client), {})


def test_default_off_does_not_fetch_images():
    from vnflight.visual_history import VisualDelivery
    from vnflight.client import BridgeClient
    client = BridgeClient('http://127.0.0.1:1')
    assert client.see_visuals is False
    client.visual_history = lambda **kw: pytest.fail('disabled images caused an extra read')
    ctx = NS(client=client)
    feed = VisualDelivery()
    result = {'text': 'Synthetic story.'}
    assert feed.attach(ctx, result, feed.scope(client), {}) is result


@pytest.mark.parametrize('during_read', [False, True])
def test_old_attachment_cannot_deliver_into_a_new_game(during_read):
    from vnflight.visual_history import VisualDelivery
    feed = VisualDelivery()
    history = VisualHistory()
    history.append(frame(1))
    client = NS(see_visuals=True, bridge_url='bridge', slot_prefix='1', credential=object())
    scope = feed.scope(client)
    def read(**options):
        client.slot_prefix = '2'
        feed.reset()
        return history.snapshot()
    client.visual_history = read
    if not during_read:
        read()
    ctx = NS(client=client, hooks=NS(format_screenshot=None))
    result = {'text': 'Synthetic story.'}
    assert feed.attach(ctx, result, scope, {}) is result
    assert feed.cursor is None


def test_failure_preserves_cursor_and_action_outcome():
    from vnflight.visual_history import VisualDelivery
    feed = VisualDelivery()
    feed.cursor = 'unchanged'
    client = NS(see_visuals=True, bridge_url='bridge', slot_prefix='1', credential=object(),
                visual_history=lambda **kw: {'error': 'unreachable'})
    result = feed.attach(NS(client=client), {'success': True}, feed.scope(client), {})
    assert result['success'] is True
    assert result['_visual_observations']['unavailable']
    assert feed.cursor == 'unchanged'


def test_automatic_sampling_keeps_endpoints_and_reports_omissions_and_gaps():
    history = VisualHistory()
    for n in range(2, 12):
        history.append(frame(n))
    page = history.snapshot(automatic=True, limit=4)
    assert len(page['visual_frames']) == 4
    assert page['visual_frames'][0]['capture_sequence'] == 2
    assert page['visual_frames'][-1]['capture_sequence'] == 11
    assert page['omitted_frames'] == 6
    assert page['capture_gaps'] == [{'reason': 'captures_missing', 'count': 1}]
    assert not page['has_more']
    assert not history.snapshot(after=page['next_cursor'], automatic=True)['visual_frames']


def test_normal_mcp_wait_attaches_visuals_without_a_second_tool_call(monkeypatch, provisioned_mcp_runtime):
    # Real MCP content models: image replies are assembled inside the lane.
    from test_visual_motion_delivery import install_wait, run_mcp
    history = VisualHistory()
    history.append(frame(1))
    contexts = install_wait(monkeypatch, history)
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    run_mcp(monkeypatch, once)
    assert len(contexts) == 1
    result = replies[0]
    assert not result.isError
    assert any('Owned action result' in part.text for part in result.content if part.type == 'text')
    assert [part.type for part in result.content].count('image') == 1


def test_http_history_pages_do_not_consume_story_and_validate_options(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    gs = bridge.manager.get(slot)
    assert gs.get_state()['see_visuals'] is None
    gs.push_event({'type': 'game_state', 'see_visuals': True, 'interactions': []})
    assert gs.get_state()['see_visuals'] is True
    gs.push_event(frame(1))
    gs.push_event(frame(2))
    gs.push_event({'type': 'narration', 'text': 'Synthetic observation.'})
    client = bridge.clients[slot]
    first = client.visual_history(limit=1)
    assert first['visual_frames'][0]['image'] == PNG
    second = client.visual_history(after=first['next_cursor'], images=False)
    assert second['visual_frames'][0]['seq'] == 2
    assert 'image' not in second['visual_frames'][0]
    assert gs.transcript[-1]['text'] == 'Synthetic observation.'
    assert client.visual_history(limit=100)['http_status'] == 400
    assert bridge.get('/%s/screenshot' % slot)[1]['screenshot'] == PNG


def test_client_learns_opt_in_from_existing_state_read_and_clears_on_rebind(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient('http://127.0.0.1:1')
    monkeypatch.setattr(client, '_request', lambda *a, **kw: (200, {'see_visuals': True}))
    client._get('/state')
    assert client.see_visuals is True
    client.reset_binding()
    assert client.see_visuals is False
    def moved(*a, **kw):
        client.slot_prefix = '2'
        return 200, {'see_visuals': True}
    monkeypatch.setattr(client, '_request', moved)
    client._get('/state')
    assert client.see_visuals is False


def test_same_pixels_after_load_get_a_new_timeline_context():
    player, clock, client = _screenshot_player(), _FakeClock(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b'unchanged')
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=NS(timeline_serial=1),
              _vnf_presented_say=lambda: None)
    capture = ns['_vnf_capture_screenshot']
    capture(triggers=['scene_change'])
    ns['_vnf_runtime'].timeline_serial = 2
    capture(triggers=['scene_change'])
    assert [e['visual']['timeline_serial'] for e in client.pushes] == [1, 2]


def test_optional_inspector_handoff_preserves_image_and_default_privacy(tmp_path, monkeypatch):
    from vnflight.visual_history import image_content_kwargs
    import hashlib
    import base64
    monkeypatch.delenv('VNFLIGHT_VISUAL_HANDOFF_DIR', raising=False)
    assert '_meta' not in image_content_kwargs(PNG)
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    content = image_content_kwargs(PNG)
    assert content['data'] == PNG
    digest = hashlib.sha256(base64.b64decode(PNG)).hexdigest()
    assert content['_meta'] == {'vnflight/image': {'sha256': digest}}
    assert (tmp_path / (digest + '.png')).read_bytes() == base64.b64decode(PNG)
    assert '_meta' not in image_content_kwargs('invalid base64')


def test_capture_details_remain_available_in_debug():
    from vnflight.visual_history import visual_content_items
    history = VisualHistory()
    history.append(frame(1))
    page = history.snapshot()
    normal = visual_content_items(page)
    debug = visual_content_items(page, debug=True)
    assert normal == [('image', PNG)]
    assert any(kind == 'text' and 'Captured frame 1' in value for kind, value in debug)
    assert [(kind, value) for kind, value in debug if kind == 'image'] == normal
    assert not visual_content_items({'unavailable': True})
    assert visual_content_items({'unavailable': True}, debug=True)


def test_automatic_reply_can_deliver_multiple_large_scene_changes():
    history = VisualHistory()
    # Engine PNGs may be uncompressed: ordinary 640x360 frames exceed 1 MiB
    # on the wire. A per-frame cap must not become a one-frame reply cap.
    for n in range(1, 5):
        history.append(frame(n, 'x' * (1200 * 1024)))
    page = history.snapshot(automatic=True)
    assert [f['capture_sequence'] for f in page['visual_frames']] == [1, 2, 3, 4]
    assert page['omitted_frames'] == 0
    assert sum(len(f['image']) for f in page['visual_frames']) <= history.max_response_bytes


@pytest.mark.parametrize('include_motion', [False, True])
def test_an_oversized_still_is_not_held_back_by_a_later_motion_sample(include_motion):
    import base64
    import os
    history = VisualHistory(max_response_bytes=4096)
    big = base64.b64encode(os.urandom(6000)).decode('ascii')    # larger than the whole reply budget
    small = base64.b64encode(b'm' * 50).decode('ascii')
    for seq, image in ((1, big), (2, small)):
        visual = dict(sequence=seq, before_story=True)
        if seq == 2 and include_motion:
            visual['motion'] = dict(version=1, segment='a' * 32, kind='sampled_motion', frame=1, frames=1,
                                    at=0., observed_seconds=0., last_observed=True, transform_completed=True)
        history.append(dict(type='screenshot', image=image, _source_id='fixture-capture', visual=visual))
    cursor, deliveries = None, []
    for _ in range(3):
        page = history.snapshot(after=cursor, automatic=True, eligibility=dict(anchors=[], consumed=[]))
        deliveries.append([f['capture_sequence'] for f in page['visual_frames']])
        cursor = page['next_cursor']
    # The still goes alone first; the sample behind it follows in a later reply.
    assert deliveries[0] == [1]
    assert [seq for page in deliveries for seq in page] == [1, 2]


@pytest.mark.parametrize('anchored', [True, False])
def test_a_rewind_landing_image_follows_its_rolled_back_notice(anchored):
    # Echoes: the landing's image is anchored to the last line shown before
    # the rewind (delivered earlier), so it was placed at the reply's first
    # story section: the rolled-back notice, ahead of it.
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.visual_history import interleaved_visual_items
    rows = [dict(type='game_resumed', reason='rollback', timeline_serial=3, _seq=10,
                 landed_after=dict(who=None, what='The waveform pulses on the screen.')),
            dict(type='narration', text='Her fingers fly across the keyboard.', timeline_serial=3, _seq=11)]
    result = format_wait_text(build_wait_data(rows, None, False))
    text = 'Rewound one step.\n\n' + result['text']
    context = dict(after_story_id='old') if anchored else dict(before_story=True)
    page = {'visual_frames': [dict(image=PNG, seq=1, timeline_serial=3, **context)],
            '_previous_story_ids': ['old']}
    parts = interleaved_visual_items(text, result, page)
    kinds = [kind for kind, _ in parts]
    assert kinds.index('image') > 0, parts
    before = ''.join(value for kind, value in parts[:kinds.index('image')] if kind == 'text')
    assert 'Game rolled back' in before, parts
    # An image from the timeline before the rewind keeps its place.
    page['visual_frames'][0]['timeline_serial'] = 2
    parts = interleaved_visual_items(text, result, page)
    before = ''.join(value for kind, value in parts[:[k for k, _ in parts].index('image')] if kind == 'text')
    assert 'Game rolled back' not in before, parts


@pytest.mark.parametrize('captured_before_call', [False, True])
def test_a_notice_read_later_still_precedes_its_timelines_image(captured_before_call):
    # Both the rollback notice and the landing's image were collected by a
    # later call; the image captured before that call still follows the
    # notice that starts its timeline.
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.visual_history import interleaved_visual_items
    rows = [dict(type='game_resumed', reason='rollback', timeline_serial=3, _seq=10),
            dict(type='narration', text='The clock showed eleven.', timeline_serial=3, _seq=11)]
    result = format_wait_text(build_wait_data(rows, None, False))
    page = dict(visual_frames=[dict(image=PNG, seq=1, before_story=True, timeline_serial=3)],
                latest_cursor='epoch:1', _capture_boundary='epoch:1' if captured_before_call else 'epoch:0')
    parts = interleaved_visual_items(result['text'], result, page)
    index = [kind for kind, _ in parts].index('image')
    assert 'Game rolled back' in ''.join(text for kind, text in parts[:index] if kind == 'text'), parts


def _two_rewind_reply():
    from vnflight.format import build_wait_data, format_wait_text
    rows = []
    for serial, name in [(3, 'First landing.'), (4, 'Second landing.')]:
        rows.append(dict(type='game_resumed', reason='rollback', timeline_serial=serial,
                         _seq=2 * serial, landed_after=dict(who=None, what=name)))
        rows.append(dict(type='narration', text=name, timeline_serial=serial, _seq=2 * serial + 1))
    return format_wait_text(build_wait_data(rows, None, False))


@pytest.mark.parametrize('captured_before_call', [True, False])
@pytest.mark.parametrize('image_timeline,expected_notices', [(3, 1), (4, 2)])
@pytest.mark.parametrize('context', [dict(before_story=True), dict(after_story_id='unknown')])
def test_an_image_follows_the_notice_of_its_own_timeline_among_two_rewinds(
        captured_before_call, image_timeline, expected_notices, context):
    # Two rewinds in one reply: the first landing's image was taken for the
    # latest timeline's earlier one and placed above both notices (or at the
    # end, labelled as an earlier timeline). It belongs between them. The same
    # holds whether the rewind's own reply or a later call reads the landing.
    from vnflight.visual_history import interleaved_visual_items
    result = _two_rewind_reply()
    page = dict(visual_frames=[dict(image=PNG, seq=1, shim_instance='game',
                                    timeline_serial=image_timeline, **context)],
                latest_cursor='epoch:1', _capture_boundary='epoch:1' if captured_before_call else 'epoch:0',
                current_timeline=dict(shim_instance='game', timeline_serial=4))
    parts = interleaved_visual_items(result['text'], result, page)
    kinds = [kind for kind, _ in parts]
    before = ''.join(value for kind, value in parts[:kinds.index('image')] if kind == 'text')
    assert result['text'].count('Game rolled back') == 2
    assert before.count('Game rolled back') == expected_notices, parts
    assert not any('earlier game timeline' in value for kind, value in parts if kind == 'text'), parts


@pytest.mark.parametrize('captured_before_call', [True, False])
def test_an_image_from_before_both_rewinds_keeps_its_place(captured_before_call):
    from vnflight.visual_history import interleaved_visual_items
    result = _two_rewind_reply()
    page = dict(visual_frames=[dict(image=PNG, seq=1, before_story=True, shim_instance='game',
                                    timeline_serial=2)],
                latest_cursor='epoch:1', _capture_boundary='epoch:1' if captured_before_call else 'epoch:0',
                current_timeline=dict(shim_instance='game', timeline_serial=4))
    parts = interleaved_visual_items(result['text'], result, page)
    kinds = [kind for kind, _ in parts]
    before = ''.join(value for kind, value in parts[:kinds.index('image')] if kind == 'text')
    labelled = any('earlier game timeline' in value for kind, value in parts if kind == 'text')
    if captured_before_call:
        # Captured before the call: it shows the scene before both rewinds.
        assert before.count('Game rolled back') == 0 and not labelled, parts
    else:
        # No ordering proof for a timeline the reply does not show.
        assert before.count('Game rolled back') == 2 and labelled, parts
