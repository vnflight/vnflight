"""Visual capture fixes: outbox admission, selected-view budget, rollback anchor."""
import ast
import threading
from types import SimpleNamespace as NS

from test_shim_static import (SHIM, parse_shim_python, exec_shim_nodes, _screenshot_namespace,
                              _screenshot_player, _FakeClock, _RecordingClient)
from test_visual_capture_policy import model, observe, draw
from test_dialogue_timeline_dedup import dialogue_runtime

BIG = 1024 * 1024 + 1


def outbox(mb=1):
    tree = parse_shim_python()
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VNFBridgeClient')
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_queue_screenshot')
    native = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_vnf_native_str')
    ns = exec_shim_nodes([native, method], dict(_vnf_event=threading.Event))
    client = NS(_screenshot_outbox_condition=threading.Condition(), _screenshot_source_serial=0,
                _source_id='shim', _screenshot_source_id='captures', _screenshot_outbox=[],
                _cfg=NS(screenshot_outbox_mb=mb))
    return client, lambda data: ns['_queue_screenshot'](client, '/event', data)


def images(client):
    return [item['data']['image'][:16] for item in client._screenshot_outbox]


def test_lone_large_visual_frame_is_admitted():
    client, queue = outbox()
    queue(dict(type='screenshot', image='L' * (4 * BIG), visual={}))
    assert images(client) == ['L' * 16]
    assert client._screenshot_outbox[0]['data']['visual']['sequence'] == 1


def test_large_frame_evicts_older_automatic_frames_but_never_an_explicit_capture():
    client, queue = outbox()
    queue(dict(type='screenshot', image='old-visual', visual={}))
    queue(dict(type='screenshot', image='owned-manual', _explicit_capture=True))
    queue(dict(type='screenshot', image='older-visual', visual={}))
    queue(dict(type='screenshot', image='N' * BIG, visual={}))
    assert images(client) == ['owned-manual', 'N' * 16]
    assert all('_explicit_capture' not in item['data'] for item in client._screenshot_outbox)
    # Sequences 1 and 2 are missing: the bridge accounts for them as a gap.
    assert client._screenshot_outbox[-1]['data']['visual']['sequence'] == 3


def test_many_automatic_frames_never_evict_an_explicit_capture():
    client, queue = outbox()
    image = 'x' * (256 * 1024)
    queue(dict(type='screenshot', image='owned-manual', _explicit_capture=True))
    for n in range(30):
        queue(dict(type='screenshot', image=image, visual={}))
    assert images(client)[0] == 'owned-manual'
    assert [i['data']['visual']['sequence'] for i in client._screenshot_outbox[1:]] == [28, 29, 30]


def test_default_limit_keeps_many_large_frames_without_a_count_cap():
    source = SHIM.read_text(encoding='utf-8')
    assert 'self.screenshot_outbox_mb = 512' in source
    client, queue = outbox(512)
    image = 'x' * (4 * 1024 * 1024 + 1)  # one 1024x768 frame, base64
    for n in range(40):
        queue(dict(type='screenshot', image=image, visual={}))
    assert [i['data']['visual']['sequence'] for i in client._screenshot_outbox] == list(range(1, 41))


def test_newer_stream_frame_does_not_replace_an_explicit_capture():
    client, queue = outbox()
    queue(dict(type='screenshot', image='owned-manual', _explicit_capture=True))
    queue(dict(type='screenshot', image='stream-1'))
    queue(dict(type='screenshot', image='stream-2'))
    assert images(client) == ['owned-manual', 'stream-2']


def test_only_the_screenshot_command_marks_its_frame_explicit():
    clock, client = _FakeClock(), _RecordingClient()
    frames = iter([b'requested', b'automatic'])
    ns, _ = _screenshot_namespace(clock, client, _screenshot_player(), lambda: next(frames))
    assert ns['_vnf_capture_screenshot'](force=True, capture_id='owned') is True
    clock.now += 10
    ns['_vnf_capture_screenshot']()
    assert [e.get('_explicit_capture') for e in client.pushes] == [True, None]


def visual_capture(pixels=b'same-pixels'):
    player, client = _screenshot_player(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(_FakeClock(), client, player, lambda: pixels)
    ns.update(_VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=NS(timeline_serial=1, last_story=None),
              _vnf_presented_say=lambda: None)
    return ns, client


def view(anchor):
    return dict(anchor=anchor, occurrence='owned-occurrence', kind='panel', stage='settled')


def test_new_view_anchor_gets_a_frame_even_with_identical_pixels():
    ns, client = visual_capture()
    capture = ns['_vnf_capture_screenshot']
    assert capture(triggers=['scene_change'])
    assert capture(triggers=['selected_view'], view=view('owned-a'))
    assert not capture(triggers=['selected_view'], view=view('owned-a'))
    assert [p['visual'].get('view_anchor') for p in client.pushes] == [None, 'owned-a']


def test_selected_view_budget_is_spent_only_by_a_pushed_frame():
    ns, rt, now, captures, visible, redraws = model()
    pushed = [None]
    ns['_vnf_client'] = NS(_visual_last_anchor=None)
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw) or pushed[0]
    ns['_vnf_register_visual_screen']('owned', kind='map')
    observe(ns)
    now[0] = .4
    assert not draw(ns) and rt.visual_candidate['sent'] == 0 and len(captures) == 1
    pushed[0] = True
    now[0] = .6
    assert draw(ns) and rt.visual_candidate['sent'] == 1 and len(captures) == 2
    now[0] = 1
    assert not draw(ns) and len(captures) == 2


def test_rollback_clears_the_visual_story_anchor_but_start_keeps_it():
    runtime = dialogue_runtime()
    client = runtime.ns['_vnf_client']
    client._visual_last_story_id = 'owned-line-before-rollback'
    runtime.ns['_vnf_reset_timeline_state']('rollback')
    assert client._visual_last_story_id is None
    client._visual_last_story_id = 'owned-ending-line'
    runtime.transition('start')
    assert client._visual_last_story_id == 'owned-ending-line'
