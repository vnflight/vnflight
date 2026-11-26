"""Exact SDK timer replacement, driven by the real poller declarations/executor.

The screen-language adapter below translates only this poller's timer statements
to constructor arguments. It is not an engine render/event-loop simulation.
"""
import json
import re
import textwrap
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_target_hover_activation import setup
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python


RECORDS = json.loads((Path(__file__).parent / 'fixtures/engine_native_action_timer.json').read_text())
SHIM = (Path(__file__).parents[1] / 'vnflight.rpy').read_text(encoding='utf-8')


def timer_class(version, p):
    class Null:
        def __init__(self, **kwargs): pass
        def render(self, *args): return None
    engine = NS(python=NS(AlwaysRollback=object, RevertableObject=object),
                display=NS(layout=NS(Null=Null), core=NS(TIMEEVENT=1)),
                config=NS(modal_blocks_timer=False),
                game=NS(interface=NS(timeout=lambda delay: None)))
    env = dict(renpy=engine, run=p.ns['renpy'].run)
    for row in RECORDS[version]['definitions']:
        exec(compile(row['source'], RECORDS[version]['path'], 'exec'), env)
    return env['Timer']


def declared_timer(p):
    """Keep the actual conditional expressions/action factories and repeat flag."""
    screen = SHIM.split('screen vnf_command_poller():', 1)[1]
    block = screen[screen.index('    if _vnf_runtime._vnf_native_action_queue'):]
    block = block.split('    if vnf_player.enabled:', 1)[0]
    lines = []
    for index, line in enumerate(textwrap.dedent(block).splitlines()):
        match = re.match(r'(\s*)timer ([.\d]+) action (.+?)( repeat True)?$', line)
        if match:
            indent, delay, action, repeat = match.groups()
            line = '{}selected = ({}, {}, {}, {})'.format(indent, index, delay, action, bool(repeat))
        lines.append(line)
    p.ns['Function'] = p.sdk.Function
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_observation_timer_action')], p.ns)
    p.ns['selected'] = None
    exec('\n'.join(lines), p.ns)
    return p.ns['selected']


def run_initial(version):
    p = setup(version)
    clock = [0.0]
    p.ns['_vnf_time_monotonic'] = lambda: clock[0]
    restarts = []
    p.sdk.renpy.restart_interaction = lambda: restarts.append('restart')
    p.queue()
    Timer = timer_class(version, p)
    key, delay, action, repeat = declared_timer(p)
    assert repeat is False
    initial = Timer(delay, action=action, repeat=repeat)
    event = NS(type=1, modal=False)
    initial.event(event, 0, 0, 0)
    initial.event(event, 0, 0, .02)
    assert p.owner.scope['selection'] == 'Sword' and p.effects == []
    assert initial.state.next_event is None and p.ending() == []
    return p, clock, restarts, Timer, event, key, initial


@pytest.mark.parametrize('version', list(RECORDS))
def test_sdk_spent_one_shot_replacement_reproduces_original_stall(version):
    p, clock, restarts, Timer, event, key, initial = run_initial(version)
    replacement = Timer(.01, action=initial.function, replaces=initial)
    p.frame(); clock[0] = 10
    replacement.event(event, 0, 0, 10)
    assert replacement.state is initial.state
    assert p.effects == [] and p.ending() == []
    assert p.ns['_vnf_runtime']._vnf_pending_click['_target_activation'] is not None


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('outcome', ['frame', 'timeout', 'binding_changed'])
def test_staged_sdk_timer_wakes_without_restart_and_finishes_once(version, outcome):
    p, clock, restarts, Timer, event, old_key, initial = run_initial(version)
    key, delay, action, repeat = declared_timer(p)
    # A different screen-language statement owns a fresh timer cache entry.
    assert key != old_key and repeat is True and delay == .05
    stage = Timer(delay, action=action, repeat=repeat)
    assert stage.state is not initial.state
    stage.event(event, 0, 0, 0)
    before = len(restarts)
    for t in (.06, .12, .18):
        clock[0] = t
        stage.event(event, 0, 0, t)
    assert len(restarts) == before and p.effects == [] and p.ending() == []
    # Ordinary rebuild of the *stage* retains a live repeating timer.
    stage = Timer(delay, action=action, repeat=repeat, replaces=stage)
    if outcome == 'timeout':
        clock[0] = 5.1
    else:
        if outcome == 'binding_changed':
            p.owner.child.action.callable = lambda: p.effects.append('wrong-target')
        p.frame(); clock[0] = .3
    stage.event(event, 0, 0, clock[0])
    stage.event(event, 0, 0, clock[0] + .1)
    assert len(p.ending()) == 1
    assert p.ns['_vnf_runtime']._vnf_native_action_queue is None
    assert declared_timer(p) is None
    if outcome == 'frame':
        assert p.effects == [('use', 'Sword')]
        assert p.ending()[0]['success'] is True
    else:
        assert p.effects == [] and p.ending()[0]['success'] is False
        expected = 'target_activation_frame_timeout' if outcome == 'timeout' else 'binding_changed'
        assert p.ending()[0]['reason'] == expected
        assert p.ending()[0]['click_executed'] is False
