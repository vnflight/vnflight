"""Long-lived synthetic screens: bounded closing capture and same-reply maps."""
from types import SimpleNamespace as NS

import pytest

from test_visual_capture_policy import model, observe, draw, view_frame
from test_shim_static import load_shim_functions
from test_visual_delivery_restart import reader
from vnflight.visual_history import VisualHistory


def closing():
    ns, rt, now, captures, visible, redraws = model()
    ns = load_shim_functions('_vnf_finish_visual_view', namespace=ns)
    interface = NS(surftree=object(), trans_pause=False)
    ns['renpy'].game = NS(interface=interface)
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw) or True
    ns['_vnf_register_visual_screen']('owned', kind='terminal', stages=2)
    observe(ns, 'Owned opening')
    now[0] = 2.1
    ns['_vnf_visual_selected_after_draw'](interface)
    now[0] = 10.1
    ns['_vnf_visual_selected_after_draw'](interface)
    assert len(captures) == 2
    now[0] = 20
    observe(ns, 'Owned final message')
    ns['_vnf_visual_selected_after_draw'](interface)
    return ns, rt, interface, captures, visible


def test_last_draw_can_close_a_terminal_after_its_sampling_deadline():
    ns, rt, interface, captures, visible = closing()
    assert ns['_vnf_finish_visual_view']('owned')
    assert captures[-1]['view']['anchor'] == rt.visual_view['anchor']
    assert captures[-1]['view']['stage'] == 'sample'
    assert not ns['_vnf_finish_visual_view']('owned')
    assert len(captures) == 3


@pytest.mark.parametrize('change', ['surface', 'screen', 'timeline', 'anchor', 'disabled', 'transition', 'not_ready', 'already_sampled'])
def test_closing_hint_never_borrows_other_pixels_or_repeats(change):
    ns, rt, interface, captures, visible = closing()
    if change == 'surface': interface.surftree = object()
    if change == 'screen': visible['owned'] = NS(slow=False)
    if change == 'timeline': rt.timeline_serial += 1
    if change == 'anchor': observe(ns, 'Undrawn later content')
    if change == 'disabled': ns['vnf_player'].see_visuals = False
    if change == 'transition': interface.trans_pause = True
    if change == 'not_ready': rt.visual_candidate['ready'] = False
    if change == 'already_sampled': rt.visual_candidate['last_capture_signature'] = rt.visual_candidate['signature']
    assert not ns['_vnf_finish_visual_view']('owned')
    assert len(captures) == 2


@pytest.mark.parametrize('kind,deadline,arrives,expected', [
    ('map', None, 2.0, True), ('panel', None, 1.8, True),
    ('map', .12, 2.0, False), ('terminal', None, 2.0, False),
    ('map', None, 8.0, False)])
def test_new_view_grace_is_bounded_and_respects_call_deadline(tmp_path, monkeypatch, kind, deadline, arrives, expected):
    import vnflight.visual_history as module
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    clock = [100.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    base_read = ctx.client.visual_history
    emitted = [False]
    def read(**kw):
        if clock[0] >= 100 + arrives and not emitted[0]:
            history.append(view_frame(1, kind=kind))
            emitted[0] = True
        return base_read(**kw)
    ctx.client.visual_history = read
    result = {'text': 'Owned current controls', '_visual_view': dict(anchor='%032x' % 1, kind=kind)}
    args = {} if deadline is None else {'_response_deadline': 100 + deadline}
    output = feed.attach(ctx, result, feed.scope(ctx.client), args)
    assert bool(output.get('_visual_observations', {}).get('visual_frames')) == expected
    assert clock[0] <= 100 + (deadline if deadline is not None else 2.25)
    # A repeat read is immediate even if the first opportunity expired.
    before = clock[0]
    feed.attach(ctx, result, feed.scope(ctx.client), {})
    assert clock[0] == before


def test_closing_sample_is_preferred_to_an_earlier_quiet_pause():
    history = VisualHistory()
    occurrence = 'f' * 32
    history.append(view_frame(1, kind='terminal', occurrence=occurrence, stage='settled'))
    last = view_frame(2, kind='terminal', occurrence=occurrence, stage='sample')
    last['visual']['view_closing'] = True
    history.append(last)
    selected = history.snapshot(automatic=True, limit=1)['visual_frames']
    assert [f['seq'] for f in selected] == [2]
    assert selected[0]['view_stage'] == 'sample'
