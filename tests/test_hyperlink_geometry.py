"""Execute SDK69912's Render hit/enumeration methods and Text focus setup.

The frozen SDK functions retain the differing coordinate contracts that caused
the native failure. Only Cython signatures and renderer allocation are scaffolded;
no game, drawing backend, focus dispatch or hyperlink callback is run.
"""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_hyperlink_controls import environment


CONTRACT = json.loads((Path(__file__).parent / 'fixtures/engine_hyperlink_geometry.json').read_text())


@pytest.mark.parametrize('legacy,scale', [(False, 1), (True, 1), (True, 1.5)])
@pytest.mark.parametrize('edge', ['left', 'right', 'top', 'bottom', 'none'])
@pytest.mark.parametrize('strip', [1, 3])
def test_narrow_exposed_link_edges_use_native_hit_authority(legacy, scale, edge, strip):
    p = sdk_geometry(scale=scale, origin=(0, 0))
    p.ns['_vnf_is_renpy6'] = legacy
    p.leaf.focuses = None
    p.leaf.add_focus(p.widget, 1, 0, 0, 400, 40)
    rectangles = {'left': (strip, 0, 400 - strip, 40), 'right': (0, 0, 400 - strip, 40),
                  'top': (0, strip, 400, 40 - strip), 'bottom': (0, 0, 400, 40 - strip), 'none': (0, 0, 400, 40)}
    cover = p.Render(p.owner)
    cover.add_focus(object(), None, *rectangles[edge])
    p.render.children.append((cover, 0, 0, True, True))
    p.draw()
    assert bool(p.facts()) is (edge != 'none')
    assert [r['label'] for r in p.rows()] == ([] if edge == 'none' else ['Nova'])
    assert not p.called


def sdk_geometry(scale=1.5, origin=(6, 456)):
    p = environment(legacy=True)
    p.ns['_vnf_is_renpy6'] = True
    env = dict(renpy=p.renpy, IMAGEDISSOLVE=99, Modal=object())
    class Matrix2D:
        pass
    env['Matrix2D'] = Matrix2D
    methods = CONTRACT['methods']
    for name, target in [('matrix_init', '__init__'), ('transform', 'transform'), ('__mul__', '__mul__')]:
        # These are Cython type annotations only; bodies execute verbatim.
        source = methods[name].replace('cpdef tuple transform', 'def transform')
        source = source.replace('Matrix2D self', 'self').replace('Matrix2D other', 'other').replace('double ', '')
        exec(compile(source, 'SDK69912/render.pyx:' + name, 'exec'), env)
        setattr(Matrix2D, target, env[target])
    class Render:
        def __init__(self, owner=None):
            self.focus_screen = owner
            self.focuses = self.pass_focuses = None
            self.children = []
            self.forward = self.reverse = None
            self.modal = self.clipping = False
            self.operation = 0
            self.width = self.height = 1000
    env['Render'] = Render
    for name in ('add_focus', 'take_focuses', 'focus_at_point'):
        exec(compile(methods[name], 'SDK69912/render.pyx:' + name, 'exec'), env)
        setattr(Render, name, env[name])
    exec(compile(methods['unscale_pair'], 'SDK69912/text.py:unscale_pair', 'exec'), env)
    class Layout:
        unscale_pair = env['unscale_pair']
    layout = Layout()
    layout.oversample = scale
    layout.forward, layout.reverse = Matrix2D(scale, 0, 0, scale), Matrix2D(1 / scale, 0, 0, 1 / scale)
    layout.xoffset = layout.yoffset = 0
    # Virtual rectangles reconstructed from the retained native DPI1.5 trace.
    rects = [(132, 0, 164 / 3, 76 / 3), (230, 0, 466 / 3, 76 / 3)]
    layout.hyperlinks = [(index, *(value * scale for value in rect)) for index, rect in enumerate(rects, 1)]
    leaf = Render()
    exec(compile(methods['text_focus_setup'], 'SDK69912/text.py:Text.render', 'exec'),
         dict(env, self=p.widget, rv=leaf, layout=layout))
    root = Render(p.owner)
    root.children = [(leaf, *origin, True, True)]
    p.renpy.display.render = NS(Render=Render, screen_render=root)
    p.renpy.display.focus.Focus = lambda widget, arg, x, y, w, h, screen: NS(
        widget=widget, arg=arg, x=x, y=y, w=w, h=h, screen=screen)
    class Snapshot(tuple):
        pass
    p.snapshot = Snapshot(p.snapshot)
    p.snapshot.indexes = {}
    p.ns['_vnf_screen_input_snapshot'] = lambda: p.snapshot
    p.rows = lambda: p.ns['_vnf_hyperlink_rows'](p.snapshot)
    def draw():
        focuses = []
        p.renpy.display.render.screen_render.take_focuses(0, 0, 1000, 1000,
            Matrix2D(1, 0, 0, 1), 0, 0, None, focuses)
        p.focus.focus_list = focuses
    p.draw, p.render, p.leaf, p.Render, p.Matrix = draw, root, leaf, Render, Matrix2D
    p.points = lambda: p.ns['_vnf_hyperlink_render_points'](p.snapshot, p.renpy.display.render.screen_render)
    p.facts = lambda: p.ns['_vnf_hyperlink_facts'](p.widget, 1, p.owner, p.snapshot)
    draw()
    return p


@pytest.mark.parametrize('scale', [1, 1.5, 2])
@pytest.mark.parametrize('origin', [(0, 0), (6, 456), (173, 87)])
def test_sdk_scaled_links_remain_native_reachable_with_translated_origin(scale, origin):
    p = sdk_geometry(scale, origin)
    if scale == 1.5 and origin == (6, 456):
        # The retained failure is reproduced, not invented by the shim stub:
        # Nova's enumerated rectangle misses, while Continue's left edge hits Nova.
        first, second = p.focus.focus_list
        assert (first.x, first.y, first.w, first.h) == pytest.approx((94, 456, 328 / 9, 152 / 9))
        assert p.render.focus_at_point(112, 464, None) is None
        assert p.render.focus_at_point(169, 457, None) == (p.widget, 1, p.owner)
        assert p.render.focus_at_point(252, 457, None) == (p.widget, 2, p.owner)
    rows = p.rows()
    assert [row['label'] for row in rows] == ['Nova', 'Visit']
    assert not p.called
    assert p.rows()[0]['_native_locator'] is rows[0]['_native_locator']
    rows[0]['_action_obj']()
    assert p.called == ['glossary']


@pytest.mark.parametrize('route', ['translated_child', 'rotated_child', 'pass_focuses'])
def test_sdk_ancestor_input_transform_is_inverted_only_for_children(route):
    p = sdk_geometry()
    parent = p.Render()
    class absolute(float):
        pass  # The SDK's absolute class is a slotless float subclass.
    if route == 'rotated_child':
        parent.forward, parent.reverse = p.Matrix(0, 2, -2, 0), p.Matrix(0, -.5, .5, 0)
        expected = (350 - (76 / 3) * .25, 100 + (132 + (164 / 3) * .5) * .5)
    else:
        parent.forward, parent.reverse = p.Matrix(2, 0, 0, 2), p.Matrix(.5, 0, 0, .5)
        expected = (350 + (132 + (164 / 3) * .5) * .5, 100 + (76 / 3) * .25)
    parent.children = [(p.leaf, absolute(300), absolute(60), True, True)]
    if route == 'pass_focuses':
        parent.children = []
        parent.pass_focuses = [p.leaf]
        expected = (50 + 132 + (164 / 3) * .5, 40 + (76 / 3) * .5)
    p.render.children = [(parent, 50, 40, True, True)]
    p.draw()
    points = p.points()[(id(p.widget), 1, id(p.owner))]
    assert points[0] == tuple(map(int, expected))
    assert p.render.focus_at_point(*points[0], None) == (p.widget, 1, p.owner)
    assert [row['label'] for row in p.rows()] == ['Nova', 'Visit']


@pytest.mark.parametrize('block', ['covered', 'ordinal', 'owner', 'clipped', 'modal', 'focus_disabled'])
def test_sdk_native_root_remains_authority_over_fallback(block):
    p = sdk_geometry()
    if block == 'clipped':
        p.leaf.clipping, p.leaf.width = True, 1
    elif block == 'focus_disabled':
        p.render.children[0] = (p.leaf, 6, 456, False, True)
    else:
        cover = p.Render(object() if block == 'owner' else p.owner)
        if block == 'modal':
            cover.modal = True
        else:
            cover.add_focus(object() if block == 'covered' else p.widget,
                            3 if block == 'ordinal' else 1, 0, 0, 1000, 1000)
        p.render.children.append((cover, 0, 0, True, True))
    p.draw()
    assert p.facts() is None
    assert p.rows() == []
    assert not p.called


def test_shared_native_render_retains_both_paths_and_only_uncovered_path_grants_hit():
    p = sdk_geometry(origin=(6, 150))
    p.render.children.append((p.leaf, 6, 300, True, True))
    cover = p.Render()
    cover.add_focus(object(), None, 0, 150, 1000, 50)
    p.render.children.append((cover, 0, 0, True, True))
    p.draw()
    points = p.points()[(id(p.widget), 1, id(p.owner))]
    assert any(y < 200 for x, y in points) and any(y > 300 for x, y in points)
    assert [row['label'] for row in p.rows()] == ['Nova', 'Visit']


def test_candidates_cache_only_current_snapshot_root_and_focus_list_and_recheck_hits():
    p = sdk_geometry()
    first = p.points()
    assert p.points() is first
    p.draw()
    second = p.points()
    assert second is not first and p.points() is second
    root = p.Render(p.owner)
    root.children = p.render.children[:]
    p.renpy.display.render.screen_render = root
    third = p.points()
    assert third is not second
    # Cached candidates do not cache permission: a later native occluder wins.
    cover = p.Render()
    cover.add_focus(object(), None, 0, 0, 1000, 1000)
    root.children.append((cover, 0, 0, True, True))
    assert p.points() is third and p.facts() is None


@pytest.mark.parametrize('invalid', ['missing_inverse', 'invalid_rectangle', 'cycle', 'stale', 'missing_focus'])
def test_incomplete_or_stale_geometry_never_grants_a_link(invalid):
    p = sdk_geometry()
    if invalid == 'missing_inverse':
        p.render.forward = p.Matrix(1, 0, 0, 1)
        assert p.render.reverse is None
    elif invalid == 'invalid_rectangle':
        row = list(p.leaf.focuses[0]); row[2] = float('nan'); p.leaf.focuses[0] = tuple(row)
    elif invalid == 'cycle':
        p.leaf.children.append((p.render, 0, 0, True, True))
        with pytest.raises(ValueError, match='render tree'):
            p.points()
        assert 'hyperlink_points' not in p.snapshot.indexes
        return
    elif invalid == 'stale':
        p.ns['_vnf_focus_snapshot_is_current'] = lambda: False
    else:
        p.focus.focus_list = []
    assert p.facts() is None
    assert not p.called


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('wrong_hit', ['missing_owner', 'wrong_owner'])
def test_exact_native_owner_is_required_even_for_fast_path(legacy, wrong_hit):
    p = environment(legacy=legacy)
    p.ns['_vnf_is_renpy6'] = legacy
    p.renpy.display.render.screen_render.focus_at_point = lambda *args: (
        (p.widget, 1) if wrong_hit == 'missing_owner' else (p.widget, 1, object()))
    # No geometry fallback can repair a different native hit owner.
    p.ns['_vnf_hyperlink_render_points'] = lambda *args: {(id(p.widget), 1, id(p.owner)): [(40, 10)]}
    assert p.rows() == []


@pytest.mark.parametrize('legacy', [False, True])
def test_valid_fast_path_never_walks_render_tree(legacy):
    p = environment(legacy=legacy)
    p.ns['_vnf_is_renpy6'] = legacy
    p.ns['_vnf_hyperlink_render_points'] = lambda *args: pytest.fail('unneeded native render walk')
    assert [row['label'] for row in p.rows()] == ['Nova', 'Visit']


def test_modern_missing_hit_does_not_use_sdk6_fallback():
    p = sdk_geometry()
    p.ns['_vnf_is_renpy6'] = False
    p.ns['_vnf_hyperlink_render_points'] = lambda *args: pytest.fail('SDK6 fallback used by modern engine')
    assert p.facts() is None
