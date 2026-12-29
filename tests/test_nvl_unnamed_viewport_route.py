"""Unnamed native viewport rebuilds preserve only a uniquely scoped SL claim."""
import ast
from types import SimpleNamespace as NS

import pytest

from test_nvl_choice_scroll_ownership import pipeline, arm, scroll, rebuild
from test_nvl_scroll_origin import SDK, _MODULE
from test_visible_action_scrape import Container


def route_pipeline(version='7.5.2'):
    p = pipeline(version)
    p.screen.widgets.clear()
    p.screen.screen = object()
    p.screen.child = Container(p.vp)
    p.vp._location = ('owned-nvl.rpy', 12)
    p.ns['renpy'].display.layout = NS(Container=Container)
    p.ns['renpy'].display.viewport = NS(Viewport=type(p.vp))
    p.ns['_vnf_displayable_source_location'] = lambda node: getattr(node, '_location', None)
    return p


def native_rebuild(p):
    cls = type(p.vp)
    rebuild(p, named=False)
    p.vp.__class__ = cls
    p.vp._location = ('owned-nvl.rpy', 12)
    p.screen.child = Container(p.vp)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('grid', [False, True])
def test_post_highlight_scroll_claim_survives_on_viewport_subclasses(version, grid):
    p = route_pipeline(version)
    if grid:
        p.vp.__class__ = type('VPGrid', (type(p.vp),), {})
    arm(p)
    p.vp.yadjustment.change(400)
    # The native focus rectangle straddles the bottom margin. A correction
    # creates a claim, which must remain valid through the next rendered tick.
    p.ns['_vnf_ensure_choice_visible'](NS(y=460, h=40))
    claim = p.ns['_vnf_request'].scroll_claim
    assert claim is not None and p.vp.yadjustment.value == 440
    assert p.ns['_vnf_find_nvl_viewport_adj']() is p.vp.yadjustment
    assert p.ns['_vnf_choice_scroll_live'](claim) is p.vp.yadjustment
    assert p.ns['_vnf_choice_scroll_guard']()
    p.clock[0] += .7
    assert p.ns['_vnf_choice_scroll_guard']()
    assert p.ns['_vnf_request'].scroll_claim is claim
    assert not p.events


@pytest.mark.parametrize('grid', [False, True])
def test_native_scrollbar_composite_retains_unnamed_route_across_rebuild(grid):
    p = route_pipeline()
    if grid:
        p.vp.__class__ = type('VPGrid', (type(p.vp),), {})
    # SDK sl2viewport/sl2vpgrid put the SL location on _main, while Side
    # contains both that viewport and its scrollbar. Use the production
    # source resolver so a hand-written label cannot manufacture this proof.
    resolver = next(n for n in _MODULE.body if isinstance(n, ast.FunctionDef)
                    and n.name == '_vnf_displayable_source_location')
    exec(compile(ast.Module(body=[resolver], type_ignores=[]), '<source resolver>', 'exec'), p.ns)
    class Side(Container):
        def __init__(self, main):
            super().__init__(main)
            self._main = main
            self._composite_parts = (main,)
    p.ns['renpy'].display.layout.Side = Side
    p.screen.child = Container(Side(p.vp))
    before = p.ns['_vnf_choice_viewport_route'](p.screen, p.vp)
    native_rebuild(p)
    p.screen.child = Container(Side(p.vp))
    after = p.ns['_vnf_choice_viewport_route'](p.screen, p.vp)
    assert p.ns['_vnf_choice_viewport_route_matches'](before, after)
    p.vp._location = ('owned-nvl.rpy', 99)
    changed = p.ns['_vnf_choice_viewport_route'](p.screen, p.vp)
    assert not p.ns['_vnf_choice_viewport_route_matches'](before, changed)


@pytest.mark.parametrize('version', SDK)
def test_unique_native_rebuild_keeps_claim_and_does_not_reintroduce_reading_wait(version):
    p = route_pipeline(version)
    arm(p); scroll(p)
    claim = p.ns['_vnf_request'].scroll_claim
    assert claim['route'] is not None
    native_rebuild(p)
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_request'].scroll_claim is claim
    assert not p.ns['_vnf_nvl_scroll_in_progress']()
    p.ns['_vnf_release_choice_scroll']()
    assert p.ns['_vnf_scroll'].adj is p.vp.yadjustment


@pytest.mark.parametrize('problem', ['duplicate_statement', 'different_source', 'missing_source',
    'different_definition', 'different_screen', 'transform', 'different_position'])
def test_ambiguous_or_different_route_retires_claim(problem):
    p = route_pipeline()
    arm(p); scroll(p)
    native_rebuild(p)
    if problem == 'duplicate_statement':
        peer = type(p.vp)()
        peer._location = p.vp._location
        p.screen.child.children.append(peer)
    elif problem == 'different_source':
        p.vp._location = ('owned-nvl.rpy', 13)
    elif problem == 'missing_source':
        del p.vp._location
    elif problem == 'different_definition':
        p.screen.screen = object()
    elif problem == 'different_screen':
        p.ns['renpy'].display.focus.focus_list[0].screen = NS(screen_name=('nvl',))
    elif problem == 'transform':
        p.screen.child = type('Transform', (), {'child': p.screen.child})()
    else:
        p.screen.child.children.insert(0, Container())
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.ns['_vnf_nvl_scroll_in_progress']()


@pytest.mark.parametrize('via_timer', [False, True])
def test_missing_viewport_without_its_screen_owner_cannot_resurrect_claim(via_timer):
    p = route_pipeline()
    p.ns['_vnf_screen_input_snapshot'] = lambda: ([], set())
    arm(p); scroll(p)
    focuses = p.ns['renpy'].display.focus.focus_list
    p.ns['renpy'].display.focus.focus_list = []
    if via_timer:
        p.ns['_vnf_nvl_auto_scroll_tick']()
    else:
        assert not p.ns['_vnf_choice_scroll_active'](p.vp.yadjustment)
    p.ns['renpy'].display.focus.focus_list = focuses
    native_rebuild(p)
    assert not p.ns['_vnf_choice_scroll_active'](p.vp.yadjustment)
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.ns['_vnf_request'].scroll_yielded
    p.vp.yadjustment.change(700)
    assert not p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    # A later deliberate act gets its own owner and may scroll normally.
    p.ns['_vnf_begin_observation'](5)
    p.vp.yadjustment.change(700)
    assert p.ns['_vnf_prescroll_to_choice'](5, 11, [])


@pytest.mark.parametrize('version', SDK)
def test_native_rebuild_with_player_adjustment_yields_and_never_reclaims(version):
    p = route_pipeline(version)
    arm(p); scroll(p)
    native_rebuild(p)
    p.vp.yadjustment.change(123)
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_request'].scroll_yielded
    assert p.ns['_vnf_request'].scroll_claim is None
    assert not p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.vp.yadjustment.value == 123


@pytest.mark.parametrize('count', [200, 5000])
def test_route_source_lookups_are_linear_and_budgeted(count):
    p = route_pipeline()
    peers = [Container() for _ in range(count)]
    for index, peer in enumerate(peers):
        peer._location = ('owned-nvl.rpy', index + 100)
    p.screen.child.children = peers + [p.vp]
    reads = []
    p.ns['_vnf_displayable_source_location'] = lambda node: (
        reads.append(node), getattr(node, '_location', None))[1]
    route = p.ns['_vnf_choice_viewport_route'](p.screen, p.vp)
    assert len(reads) <= count + 2
    assert (route is not None) is (count == 200)


def test_unsupported_sibling_never_has_its_source_properties_read():
    p = route_pipeline()
    class Opaque:
        @property
        def _location(self):
            raise AssertionError('custom source hook must not run')
    p.screen.child.children.append(Opaque())
    assert p.ns['_vnf_choice_viewport_route'](p.screen, p.vp) is not None


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('module', ['transform', 'motion'])
def test_exact_native_transform_preserves_unique_viewport_route(version, module):
    p = route_pipeline(version)
    class Transform(Container):
        def __init__(self, child):
            super().__init__(child)
            self.child = child
    display = p.ns['renpy'].display
    if module == 'motion' and hasattr(display, 'transform'):
        del display.transform
    setattr(display, module, NS(Transform=Transform))
    p.screen.child = Container(Transform(p.vp))
    arm(p); scroll(p)
    claim = p.ns['_vnf_request'].scroll_claim
    assert claim['route'] is not None
    native_rebuild(p)
    p.screen.child = Container(Transform(p.vp))
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_request'].scroll_claim is claim


def test_viewport_route_reaches_nested_layout():
    p = route_pipeline()
    for _ in range(72):
        p.screen.child = Container(p.screen.child)
    route = p.ns["_vnf_choice_viewport_route"](p.screen, p.vp)
    assert route is not None and len(route[-1]) == 73
