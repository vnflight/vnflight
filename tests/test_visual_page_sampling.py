"""Sparse openings and clear-without-hide on synthetic terminal pages."""
from types import SimpleNamespace as NS

import pytest

from test_visual_capture_policy import model, observe, draw
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('hint', ['readiness', 'sample_ready'])
def test_delayed_content_does_not_spend_budget_or_schedule_redraws(hint):
    ns, rt, now, captures, visible, redraws = model()
    ready = [False]
    ns['_vnf_register_visual_screen']('owned', kind='terminal',
                                     **{hint: lambda row: ready[0]})
    observe(ns, 'Owned sparse heading')
    for moment in (2, 10, 40):
        now[0] = moment
        observe(ns, 'Owned sparse heading')
        assert not draw(ns)
    assert not redraws and not captures
    assert rt.visual_candidate['sent'] == 0
    ready[0] = True
    observe(ns, 'Owned populated content')
    assert redraws
    now[0] += .4
    observe(ns, 'Owned populated content')
    # sample_ready is a density gate, not a claim that typing is finished.
    visible['owned'].slow = True
    if hint == 'sample_ready':
        assert not draw(ns)
        now[0] += 10
    assert draw(ns) and len(captures) == 1


def test_sparse_short_page_can_close_and_new_revision_gets_a_new_budget():
    ns, rt, now, captures, visible, _ = model()
    ns = load_shim_functions('_vnf_finish_visual_view', namespace=ns)
    interface = NS(surftree=object(), trans_pause=False)
    ns['renpy'].game = NS(interface=interface)
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw) or True
    ns['_vnf_register_visual_screen']('owned', kind='terminal',
        revision=lambda row: row['page'], sample_ready=lambda row: False)
    observe(ns, 'Owned brief page', page='one')
    now[0] = 40
    assert not ns['_vnf_visual_selected_after_draw'](interface)
    first = rt.visual_view['occurrence']
    assert ns['_vnf_finish_visual_view']('owned')
    assert not ns['_vnf_finish_visual_view']('owned')
    observe(ns, 'Owned next page', page='two')
    assert rt.visual_view['occurrence'] != first
    # No newly drawn page yet: do not attribute the old pixels to it.
    assert not ns['_vnf_finish_visual_view']('owned')
    interface.surftree = object()
    ns['_vnf_visual_selected_after_draw'](interface)
    assert ns['_vnf_finish_visual_view']('owned')
    assert len(captures) == 2
    assert captures[0]['view']['occurrence'] != captures[1]['view']['occurrence']


def test_sample_hint_cannot_override_an_explicit_capture_veto():
    ns, rt, now, captures, visible, _ = model()
    ns = load_shim_functions('_vnf_finish_visual_view', namespace=ns)
    interface = NS(surftree=object(), trans_pause=False)
    ns['renpy'].game = NS(interface=interface)
    ns['_vnf_register_visual_screen']('owned', kind='terminal',
        readiness=lambda row: False, sample_ready=lambda row: True)
    observe(ns)
    ns['_vnf_visual_selected_after_draw'](interface)
    assert not ns['_vnf_finish_visual_view']('owned')
    assert not captures


def test_bad_sample_hint_retires_previous_candidate():
    ns, rt, now, captures, visible, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='terminal')
    observe(ns)
    ns['_vnf_register_visual_screen']('owned', kind='terminal', sample_ready=lambda row: 'yes')
    with pytest.raises(ValueError):
        observe(ns)
    assert rt.visual_candidate is None
