"""Small declared-layout renderer for extracted shim tests.

Keeps modal cuts separate from viewport clipping, as native Render does. The
production reachability code is always executed, never replaced by a boolean.
Transforms and engine-specific behavior remain covered by the native runners.
"""
from types import SimpleNamespace as NS

import pytest

MODAL = object()
# Facts from each SDK's Window.render, Render.take_focuses/focus_at_point.
ENGINE_FOCUS = {
    '699': dict(window=False, legacy=True),
    '741': dict(window=True, legacy=True),
    '752': dict(window='window', legacy=False),
    '852': dict(window='window', legacy=False),
}


def focus_cases(versions=tuple(ENGINE_FOCUS)):
    """Run each distinct fake renderer once; native SDK runs remain separate.

    7.5/8.5 have identical facts and branches in this declared-layout model.
    Keep the grouping explicit so a changed or added model requires review.
    """
    groups = (('699',), ('741',), ('752', '852'))
    assert {v for group in groups for v in group} == set(ENGINE_FOCUS)
    assert set(versions) <= set(ENGINE_FOCUS)
    cases = []
    for group in groups:
        assert all(ENGINE_FOCUS[v] == ENGINE_FOCUS[group[0]] for v in group)
        selected = [v for v in group if v in versions]
        if selected:
            cases.append(pytest.param(selected[0], id='+'.join(selected)))
    return cases


def inside(x, y, rect):
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


class Render:
    def __init__(self, widget=None, *, rect=(0, 0, 100, 20), children=(), modal=False,
                 clip=None, focus=False, mask=None, engine='852'):
        self.render_of = [widget] if widget is not None else []
        self.focuses = [(widget, None, *rect, None, None, mask)] if focus else []
        self.children = [(child, 0, 0, True, True) for child in children]
        self.pass_focuses = []
        self.modal, self.rect, self.clip, self.mask = modal, rect, clip, mask
        self.engine = engine
        self.width, self.height = rect[2:]
        self.forward = self.reverse = None

    def focus_at_point(self, x, y, screen):
        if self.clip and not inside(x, y, self.clip):
            return None
        for child, xo, yo, *_ in reversed(self.children):
            found = child.focus_at_point(x - xo, y - yo, screen)
            if found is not None:
                return found
        for widget, arg, fx, fy, w, h, *_ in self.focuses:
            if fx is not None and inside(x, y, (fx, fy, w, h)) and (not self.mask or self.mask(x, y)):
                return widget, arg, screen
        if self.modal:
            if self.engine == '699':
                blocked = True
            elif callable(self.modal):
                rx, ry, rw, rh = self.rect
                blocked = self.modal(None, x - rx, y - ry, rw, rh)
            else:
                blocked = (self.modal == 'default' or self.engine == '699'
                           or inside(x, y, self.rect))
            if blocked:
                return MODAL
        return None

    def take_focuses(self, rows, clip=None):
        if self.modal:
            if self.modal == 'window':
                x, y, w, h = self.rect
                rows[:] = [f for f in rows if f.x is None or not (
                    x <= f.x and y <= f.y and f.x + f.w <= x + w and f.y + f.h <= y + h)]
            elif ENGINE_FOCUS[self.engine]['legacy'] or not callable(self.modal):
                rows[:] = []
        for widget, arg, x, y, w, h, *_ in self.focuses:
            if x is not None and clip:
                cx, cy, cw, ch = clip
                right, bottom = min(x + w, cx + cw), min(y + h, cy + ch)
                x, y = max(x, cx), max(y, cy)
                w, h = right - x, bottom - y
                if w <= 0 or h <= 0:
                    continue
            rows.append(NS(widget=widget, x=x, y=y, w=w, h=h, screen=None))
        for child, *_ in self.children:
            child.take_focuses(rows, self.clip or clip)


def install_layout(ns, root):
    """A complete drawn layout, with clipping and modal cuts applied."""
    rows = []
    root.take_focuses(rows)
    ns['renpy'].display.focus.focus_list = rows
    ns['renpy'].display.render = NS(screen_render=root, take_focuses=root.take_focuses)


def install_fixture_renderer(ns):
    """Render the existing fixture's declared visible tree when no SDK is used."""
    display = getattr(ns['renpy'], 'display', None)
    if display is None:
        display = ns['renpy'].display = NS()
    if not hasattr(display, 'focus'):
        display.focus = NS(focus_list=[])
    if not hasattr(display.focus, 'focus_list'):
        display.focus.focus_list = []
    if getattr(getattr(display, 'render', None), '_vnf_fixture_renderer', False):
        display.render.namespace = ns
        return
    if hasattr(display, 'render'):
        return

    class FixtureRenderer:
        _vnf_fixture_renderer = True

        def __init__(self, namespace):
            self.namespace = namespace

        @property
        def screen_render(self):
            ns = self.namespace
            roots, seen = [], set()
            def build(widget):
                seen.add(id(widget))
                children = ns['_vnf_displayable_children'](widget)
                modal = getattr(widget, 'modal', False)
                if getattr(getattr(widget, 'style', None), 'modal', False):
                    modal = 'window'
                return Render(widget, children=[build(c) for c in children], modal=modal,
                              focus=hasattr(widget, 'action') or hasattr(widget, 'clicked'),
                              rect=getattr(widget, 'rect', (0, 0, 100, 20)),
                              clip=getattr(widget, 'clip', None))
            try:
                records = ns['_vnf_screen_input_snapshot']()[0]
            except (AttributeError, KeyError, RuntimeError):
                records = []
            for record in records:
                roots.append(build(record[2]))
            for focus in ns['renpy'].display.focus.focus_list:
                if id(focus.widget) not in seen:
                    roots.append(Render(focus.widget, focus=True))
            return Render(children=roots)

        def take_focuses(self, rows):
            self.screen_render.take_focuses(rows)
    display.render = FixtureRenderer(ns)
