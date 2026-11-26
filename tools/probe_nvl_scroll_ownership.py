"""Optimized Python2/3 scroll probe; engine Adjustment source is licensed fixture data.

No game is launched. --observe-only allows measuring an immutable older shim.
"""
from __future__ import print_function
import io
import json
import os
import sys
import textwrap

class NS(object):
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

source_path = sys.argv[1]
lines = io.open(source_path, encoding='utf-8').read().splitlines()
names = ('_VNFRequestState', '_VNFScrollState', '_vnf_begin_observation',
    '_vnf_find_choice_scrollbar', '_vnf_prescroll_to_choice', '_vnf_find_nvl_viewport_adj',
    '_vnf_nvl_auto_scroll_tick', '_vnf_nvl_scroll_in_progress',
    '_vnf_rebase_nvl_scroll', '_vnf_choice_scroll_live', '_vnf_release_choice_scroll',
    '_vnf_choice_scroll_active', '_vnf_change_choice_scroll')
parts = []
for name in names:
    starts = [i for i, line in enumerate(lines)
              if line.startswith('    def ' + name + '(') or line.startswith('    class ' + name + '(')]
    if not starts:
        continue
    start, end = starts[0], starts[0] + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith('        ')):
        end += 1
    parts.append(textwrap.dedent('\n'.join(lines[start:end])))
compiled = compile('\n\n'.join(parts), source_path, 'exec')
fixture = os.path.join(os.path.dirname(__file__), '..', 'tests', 'fixtures', 'engine_nvl_adjustments.json')
sdk = json.loads(io.open(fixture, encoding='utf-8').read())
results = []
for version in sorted(sdk):
    engine = dict(renpy=NS(object=NS(Object=object), display=NS(render=NS(
        redraw=lambda *a: None, invalidate=lambda *a: None)),
        exports=NS(restart_interaction=lambda: None)), adj_registered={})
    exec(compile(sdk[version]['Adjustment'], sdk[version]['path'], 'exec'), engine)
    adj = engine['Adjustment'](range=1000.0, value=1000, page=500.0)
    viewport, bar = type('Viewport', (object,), {})(), type('Bar', (object,), {})()
    viewport.yadjustment, bar.adjustment = adj, adj
    screen = NS(screen_name=('nvl',), widgets={'owned_nvl_viewport': viewport})
    clock, context = [100.0], object()
    namespace = dict(_VNF_NATIVE_OBJECT_TYPE=object, _VNF_NATIVE_DICT_TYPE=dict,
        _vnf_time=NS(time=lambda: clock[0]), _vnf_stop_request_acquisition=lambda: None,
        _vnf_runtime=NS(timeline_serial=1),
        vnf_player=NS(enabled=True, debug=False, action_timeout=90, nvl_auto_scroll=True,
            nvl_auto_scroll_delay=4, nvl_auto_scroll_speed=20, reading_cps=35),
        renpy=NS(game=NS(context=lambda: context), display=NS(focus=NS(focus_list=[
            NS(screen=screen, widget=viewport), NS(screen=screen, widget=bar)])),
            exports=NS(restart_interaction=lambda: None)))
    exec(compiled, namespace)
    namespace['_vnf_scroll'] = namespace['_VNFScrollState']()
    namespace['_vnf_request'] = namespace['_VNFRequestState']()
    tick, busy = namespace['_vnf_nvl_auto_scroll_tick'], namespace['_vnf_nvl_scroll_in_progress']
    tick(); busy()
    clock[0] = 180.0
    if busy():
        raise RuntimeError('fixture page was not settled')
    namespace['_vnf_begin_observation'](5)
    if not namespace['_vnf_prescroll_to_choice'](5, 11, []) or adj.value != 400:
        raise RuntimeError('actual shared adjustment prescroll did not occur')
    for step in range(1, 451):
        clock[0] = 180.0 + step * .2
        tick()
        if not busy():
            break
    elapsed = round(clock[0] - 180., 3)
    adj.change(100)
    tick()
    viewer_busy = busy()
    results.append(dict(sdk=version, own_scroll_gate_seconds=elapsed, viewer_scroll_busy=viewer_busy))
    if '--observe-only' not in sys.argv and (elapsed > .2 or not viewer_busy):
        raise RuntimeError('own scroll delayed act or viewer pacing was waived: %r' % results[-1])
print(json.dumps(dict(python=sys.version.split()[0], optimize=sys.flags.optimize,
    compiled_definitions=len(parts), results=results), sort_keys=True))
