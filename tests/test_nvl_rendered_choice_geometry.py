"""Actual native offset facts determine scroll placement, not menu ordinal."""
from types import SimpleNamespace as NS

import pytest

from test_action_binding_snapshot import VERSIONS, bound_surface
from test_visible_action_scrape import Button, Container
from test_nvl_choice_scroll_ownership import pipeline


def geometry(version='7.5.2', prefix=600):
    p = bound_surface(version)
    target = Button('Target', p.sdk.Return(4))
    target.window_size = (700, 100)
    before = Button('Other', p.sdk.Return(3))
    before.window_size = (700, 100)
    body = Container(before, target)
    body.offsets = [(0, 0), (0, 440)]
    content = Container(body)
    content.offsets = [(0, prefix + 10)]
    adj = NS(value=1510, range=1510, page=300)
    adj.change = lambda value: setattr(adj, 'value', value)
    vp = type('Viewport', (), {})()
    vp.child, vp.yadjustment = content, adj
    p.root.screen_name = ('nvl',)
    p.ns['renpy'].display.focus.focus_list = [NS(widget=vp, screen=p.root)]
    p.ns['renpy'].display.layout = NS(Container=Container)
    p.ns['renpy'].display.viewport = NS(Viewport=type(vp))
    p.ns['_vnf_request'].value_map = {5: 4}
    p.ns['_vnf_find_choice_scrollbar'] = lambda: adj
    writes = []
    p.ns['_vnf_change_choice_scroll'] = lambda adjustment, value: (writes.append(value), adjustment.change(value))[1]
    return NS(ns=p.ns, sdk=p.sdk, root=p.root, vp=vp, adj=adj, target=target,
              content=content, body=body, before=before, writes=writes)


def test_legacy_layout_viewport_still_scrolls_to_native_target_box():
    p = geometry()
    display = p.ns['renpy'].display
    display.layout.Viewport = display.viewport.Viewport
    del display.viewport
    p.root.child = Container(p.vp)
    bar = type('Bar', (), {})()
    bar.adjustment = p.adj
    display.focus.focus_list = [NS(widget=bar, screen=p.root)]
    assert p.ns['_vnf_choice_content_box'](p.adj, 5) == (1050, 100)
    assert p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.adj.value == 950
    bar.adjustment = object()
    assert p.ns['_vnf_choice_content_box'](p.adj, 5) is None


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('prefix,expected', [(0, 350), (600, 950), (1800, 1510)])
def test_target_native_box_includes_dialogue_and_nested_container_offsets(version, prefix, expected):
    p = geometry(version, prefix)
    assert p.ns['_vnf_choice_content_box'](p.adj, 5) == (prefix + 450, 100)
    assert p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.adj.value == expected


@pytest.mark.parametrize('problem', ['transform', 'unrendered', 'duplicate_value', 'duplicate_widget', 'other_adjustment', 'custom_return'])
def test_ambiguous_or_unsupported_geometry_never_falls_back_to_proportions(problem):
    p = geometry()
    if problem == 'transform':
        wrapper = type('Transform', (), {})()
        wrapper.child = p.body
        p.content.children = [wrapper]
    elif problem == 'unrendered':
        p.body.offsets = []
    elif problem == 'duplicate_value':
        p.before.action = p.sdk.Return(4)
    elif problem == 'duplicate_widget':
        p.body.children = [p.target, p.target]
    elif problem == 'other_adjustment':
        p.vp.yadjustment = object()
    else:
        p.target.action = type('Return', (), {'value': 4})()
    assert p.ns['_vnf_choice_content_box'](p.adj, 5) is None
    assert not p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.adj.value == 1510 and p.writes == []


def test_duplicate_viewport_for_one_adjustment_is_not_guessed():
    p = geometry()
    other = type(p.vp)()
    other.yadjustment, other.child = p.adj, p.content
    p.ns['renpy'].display.focus.focus_list.append(NS(widget=other, screen=p.root))
    assert p.ns['_vnf_choice_content_box'](p.adj, 5) is None


def test_measured_scroll_still_yields_to_player_claim_policy():
    p = pipeline()
    p.ns['_vnf_begin_observation'](5)
    p.ns['_vnf_request'].scroll_yielded = True
    p.ns['_vnf_choice_content_box'] = lambda adj, target: (1050, 100)
    assert not p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.vp.yadjustment.value == 1000


def test_geometry_stops_at_native_child_budget_without_visiting_the_large_list():
    p = geometry()
    p.body.children = [p.before] * 5000 + [p.target]
    p.body.offsets = [(0, 0)] * len(p.body.children)
    assert p.ns['_vnf_choice_content_box'](p.adj, 5) is None
    assert not p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.writes == []
