"""More visual capture fixes (shim): failed views, masked input, outbox bytes, new-game anchor."""
import ast
import itertools
import json
import subprocess
from types import SimpleNamespace as NS

import pytest

from test_shim_static import parse_shim_python, _screenshot_namespace, _screenshot_player, _FakeClock
from test_visual_capture_policy import model, observe, draw
from test_vis1_shim import outbox, images, BIG
from test_dialogue_timeline_dedup import dialogue_runtime
from python_runtime_helpers import sdk_python, python_script_command


def test_failed_selected_view_capture_gives_up_and_withdraws_its_anchor():
    ns, rt, now, captures, visible, redraws = model()
    ns['_vnf_client'] = NS(_visual_last_anchor=None)
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw) or None  # never pushes
    ns['_vnf_register_visual_screen']('owned', kind='panel')
    observe(ns)
    assert rt.visual_view['anchor']
    for i in range(1, 201):
        now[0] = i * 0.15
        draw(ns)
    assert len(captures) == 3
    assert rt.visual_view is None and rt.visual_candidate['sent'] == rt.visual_candidate['stages']
    # Later scrapes neither republish the anchor nor schedule redraws for it.
    scheduled = len(redraws)
    observe(ns)
    for i in range(201, 221):
        now[0] = i * 0.15
        draw(ns)
    assert rt.visual_view is None and len(redraws) == scheduled and len(captures) == 3
    # A new opening of the screen is a new view with its own attempts.
    ns['_vnf_visual_observe_screens']([])
    observe(ns)
    assert rt.visual_view['anchor']


def test_masked_input_schedules_no_redraw_and_resumes_when_unmasked():
    ns, rt, now, captures, visible, redraws = model()
    scope = NS(input_masked=True)
    ns['_vnf_request'] = NS(poll_scope=scope, input_delivery=None)
    ns['_vnf_register_visual_screen']('owned', kind='map')
    observe(ns)
    for i in range(1, 50):
        now[0] = i * 0.15
        assert not draw(ns)
    assert not redraws and not captures
    scope.input_masked = False
    observe(ns)
    assert redraws
    now[0] += .4
    assert draw(ns) and len(captures) == 1


def test_eviction_drops_stream_only_frames_before_visual_ones():
    client, queue = outbox()
    queue(dict(type='screenshot', image='V' * (BIG // 2), visual={}))
    queue(dict(type='screenshot', image='S' * (BIG // 4)))
    queue(dict(type='screenshot', image='N' * (BIG // 2), visual={}))
    assert images(client) == ['V' * 16, 'N' * 16]


PY2_PROBE = r'''
from __future__ import print_function
import json, sys, threading, time
class NS(object):
    def __init__(self, **kwargs): self.__dict__.update(kwargs)
with open(sys.argv[1], 'rb') as stream:
    source = json.load(stream)
scope = dict(_vnf_event=threading.Event, _vnf_time_module=time, _VNF_NATIVE_DICT_TYPE=dict,
             _VNF_NATIVE_LIST_TYPE=list, _vnf_is_mapping=lambda value: isinstance(value, dict))
exec(compile(source, '<production shim>', 'exec', 0, True), scope)
client = NS(_screenshot_outbox_condition=threading.Condition(), _screenshot_source_serial=0,
            _source_id='shim', _screenshot_source_id='captures', _screenshot_outbox=[],
            _cfg=NS(screenshot_outbox_mb=1))
image = json.loads(json.dumps('A' * 4096))  # the wire round trip yields unicode
assert isinstance(image, unicode)
scope['_queue_screenshot'](client, '/event', dict(type='screenshot', image=image, visual={}))
held = client._screenshot_outbox[0]['data']['image']
print('held', type(held).__name__, len(held))
'''


def test_python2_outbox_holds_base64_as_bytes(tmp_path):
    python = sdk_python('7.5.2')
    tree = parse_shim_python()
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VNFBridgeClient')
    nodes = [next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_vnf_native_str'),
             next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_queue_screenshot')]
    payload = tmp_path / 'outbox.json'
    payload.write_text(json.dumps('\n\n'.join(ast.unparse(n) for n in nodes)), encoding='utf-8')
    script = tmp_path / 'probe.py'
    script.write_text(PY2_PROBE, encoding='utf-8')
    result = subprocess.run(python_script_command(python, script, payload), cwd=tmp_path,
                            text=True, encoding='utf-8', capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'held str 4096' in result.stdout


PIXELS = itertools.count()


def title_capture(client, runtime, on_title):
    player = _screenshot_player()
    player.see_visuals = True
    shot, _ = _screenshot_namespace(_FakeClock(), client, player, lambda: b'frame-%d' % next(PIXELS))
    shot.update(_vnf_runtime=runtime, _VNF_NATIVE_DICT_TYPE=dict, _vnf_presented_say=lambda: None)
    shot['renpy'].store = NS(main_menu=on_title)
    return shot['_vnf_capture_screenshot']


def test_new_game_frames_do_not_follow_the_previous_runs_last_line():
    runtime = dialogue_runtime()
    client = runtime.ns['_vnf_client']
    client._visual_last_story_id = 'owned-ending-line'
    runtime.transition('start')
    state = runtime.ns['_vnf_runtime']
    # The title after an ending still follows that ending's last line.
    assert title_capture(client, state, True)(triggers=['initial_view'])
    assert runtime.events[-1]['visual'].get('after_story_id') == 'owned-ending-line'
    # A new game left the title before saying anything: nothing to follow.
    assert title_capture(client, state, False)(triggers=['scene_change'])
    visual = runtime.events[-1]['visual']
    assert visual.get('before_story') is True and 'after_story_id' not in visual
    # A line of the new run is followed as usual.
    client._visual_last_story_id = 'owned-new-line'
    assert title_capture(client, state, False)(triggers=['scene_change'])
    assert runtime.events[-1]['visual'].get('after_story_id') == 'owned-new-line'
