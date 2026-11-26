"""Retained native timer clocks are independent of current event publication."""
import re
from types import SimpleNamespace as NS

import pytest

from test_timed_choices import ENGINES, SDK_ROOT, decision_timer


def native_showif(q, engine):
    class Render:
        def __init__(self, width=0, height=0): self.size = (width, height)
        def get_size(self): return self.size
        def blit(self, *args, **kwargs): pass
    class Container:
        def __init__(self, **kwargs): pass
    q.p.renpy.display.layout.Container = Container
    q.p.renpy.display.motion = NS(Transform=type('Transform', (), {}))
    q.p.renpy.display.render = NS(Render=Render,
        render=lambda child, w, h, st, at: child.render(w, h, st, at))
    timer_type = type(q.p.timer)
    timer_type.render = q.ns['_vnf_wrap_timer_render'](lambda *args: Render())
    timer_type.event = q.ns['_vnf_wrap_timer_event'](timer_type.event)
    path = SDK_ROOT / ('renpy-' + engine + '-sdk') / 'renpy/sl2/sldisplayables.py'
    source = path.read_text(encoding='utf-8-sig')
    source = source[source.index('class ShowIf('):]
    boundary = re.search(r'\n(?=\S)', source)
    source = source[:boundary.start()] if boundary else source
    namespace = dict(renpy=q.p.renpy)
    exec(compile(source, str(path), 'exec'), namespace)
    return namespace['ShowIf']


@pytest.mark.parametrize('engine', ENGINES)
def test_hidden_retained_showif_timer_withdraws_release_and_keeps_native_clock(engine):
    q = decision_timer(engine)
    ShowIf = native_showif(q, engine)
    visible = ShowIf(True)
    visible.child = q.p.timer
    visible.render(800, 600, 0, 0)
    visible.event(q.p.event, 0, 0, 20)
    q.runtime.key_event_frame = (visible, q.context, q.runtime.timeline_serial)
    row, = q.ns['_vnf_timed_rows']()
    assert q.ns['_vnf_timed_metadata']()['remaining'] == 3

    hidden = ShowIf(False, replaces=visible)
    hidden.child = q.p.timer
    q.runtime.key_event_frame = (hidden, q.context, q.runtime.timeline_serial)
    # Even a hide animation's retained show_child cannot receive native events.
    assert hidden.show_child
    assert q.ns['_vnf_timed_metadata']() is None
    assert q.ns['_vnf_timed_rows']() == []
    with pytest.raises(ValueError, match='no longer current'):
        row['_action_obj']()
    for st in (21, 25, 100):
        hidden.render(800, 600, st, st)
        hidden.event(q.p.event, 0, 0, st)
    assert not q.p.fired and not q.events
    assert q.runtime.timer_clocks[q.p.timer.state]['remaining'] == 3

    shown = ShowIf(True, replaces=hidden)
    shown.child = q.p.timer
    shown.render(800, 600, 100, 100)
    q.runtime.key_event_frame = (shown, q.context, q.runtime.timeline_serial)
    assert q.ns['_vnf_timed_metadata']()['remaining'] == 3
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    shown.event(q.p.event, 0, 0, 100)
    shown.event(q.p.event, 0, 0, 102.9)
    assert not q.p.fired
    shown.event(q.p.event, 0, 0, 103)
    assert q.p.fired == ['native action'] and not q.faults


@pytest.mark.parametrize('frame', ['missing', 'context', 'timeline', 'removed', 'legacy'])
def test_only_current_drawn_event_tree_publishes_a_timer(frame):
    q = decision_timer('8.5.2')
    q.render(0)
    if frame == 'missing': q.runtime.key_event_frame = None
    elif frame == 'context': q.runtime.key_event_frame = (q.p.timer, object(), 1)
    elif frame == 'timeline': q.runtime.key_event_frame = (q.p.timer, q.context, 0)
    elif frame == 'removed': q.runtime.key_event_frame = (NS(children=[]), q.context, 1)
    else: q.runtime.key_event_frame = (NS(children=[q.p.timer]), q.context, 1)
    metadata = q.ns['_vnf_timed_metadata']()
    assert bool(metadata) is (frame == 'legacy')
    assert q.runtime.timer_clocks[q.p.timer.state]['remaining'] == 3
