"""Scan-local dispatch evidence: native modal boundary, invalidation and work bounds."""
from types import SimpleNamespace as NS

import pytest

from test_key_actions import MultiBox, ScreenDisplayable
from test_key_descriptors import setup, VERSIONS


class Window(MultiBox):
    def __init__(self, *children, modal=False):
        super().__init__(*children)
        self.style.modal = modal


class Button(MultiBox):
    def __init__(self, modal=False):
        super().__init__()
        self.style.modal = modal
        self.style.key_events = True
        self.action = None
        self.keymap = {}
        self.keysym = self.alternate_keysym = None
        self.longpress_start = None
        self.locked = False


def register(p, cls):
    p.runtime.key_route_types[id(cls)] = (cls, cls.__name__, p.ns['_vnf_key_function'](cls.event))


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('container', [Window, Button])
@pytest.mark.parametrize('modal', [True, 1, 'True', lambda *a: pytest.fail('modal predicate called')])
def test_modal_window_family_never_authorizes_lower_key(version, container, modal):
    p = setup(version)
    register(p, container)
    key = p.key('g')
    p.frame(key, container(modal=modal))
    assert p.consumer('g') == (None, 'unknown_key_routing')


def test_nonmodal_window_preserves_key_and_opaque_later_sibling_does_not_blind_it():
    p = setup()
    register(p, Window)
    key = p.key('g')
    owner = p.frame(Window(modal=True), key)
    # Native dispatch reaches the key before the modal sibling.
    assert p.consumer('g') == ((key, owner), None)
    owner = p.frame(key, Window(modal=False))
    assert p.consumer('g') == ((key, owner), None)
    broken = Window()
    del broken.offsets
    owner = p.frame(broken, key)
    assert p.consumer('g') == ((key, owner), None)


@pytest.mark.parametrize('version', VERSIONS)
def test_scan_compiles_each_matcher_and_reads_each_route_node_once(version):
    p = setup(version)
    register(p, Button)
    chars = tuple('abcdefghijklmnoprstuvwxyz0123456789;')
    widgets = [p.key(key) for key in chars]
    owner = p.frame(*([Button() for _ in range(60)] + widgets))
    p.renpy.config.keymap = {'engine_%d' % i: ['K_q'] for i in range(88)}
    prelude = p.runtime.key_route_prelude
    p.runtime.key_route_prelude = prelude[:5] + (frozenset(p.renpy.config.keymap),)
    p.renpy.config.keymap.update({name: [] for name in
        ('button_ignore', 'button_select', 'button_alternate', 'button_alternate_ignore')})
    counts = dict(maps=0, nodes=0, compile=0)
    for name, counter in [('_vnf_key_maps_native','maps'), ('_vnf_key_route_type','nodes'),
                          ('_vnf_key_matcher','compile')]:
        original = p.ns[name]
        def counted(*args, _original=original, _counter=counter, **kwargs):
            counts[_counter] += 1
            return _original(*args, **kwargs)
        p.ns[name] = counted
    original_cache = dict(p.renpy.display.behavior.event_cache)
    scan = {}
    for char, widget in zip(chars, widgets):
        assert p.consumer(char, scan) == ((widget, owner), None)
    before_repeats = dict(counts)
    for char, widget in zip(chars, widgets):
        assert p.consumer(char, scan) == ((widget, owner), None)
    assert counts == before_repeats
    assert counts['maps'] == 1
    assert counts['nodes'] == 3 + 60 + len(widgets)
    assert counts['compile'] <= 88 + len(widgets) + 4  # engine, rows, standard button keys
    assert p.ns['_vnf_key_scan_current'](scan)
    assert counts['maps'] == 2  # end-of-scan invalidation fence, not per row
    assert p.renpy.display.behavior.event_cache == original_cache
    assert not hasattr(p.runtime, 'key_scan')


@pytest.mark.parametrize('change', ['map_inplace','map_replace','alias','default_map','native_cache',
                                   'restart','frame','timeline','disabled'])
def test_scan_invalidates_at_publication_boundary_and_execution_reproves(change):
    p = setup()
    key = p.key('7')
    owner = p.frame(key)
    scan = {}
    assert p.consumer('7', scan) == ((key, owner), None)
    if change == 'map_inplace': p.renpy.config.keymap['game_menu'].append('K_7')
    elif change == 'map_replace': p.renpy.config.keymap = {'game_menu':['K_7'], 'skip':['K_7']}
    elif change == 'alias': p.renpy.config.key_aliases['probe'] = 'K_7'
    elif change == 'default_map': p.renpy.config.default_keymap['probe'] = ['K_7']
    elif change == 'native_cache': p.renpy.display.behavior.event_cache['7'] = lambda ev: True
    elif change == 'restart': p.renpy.display.interface.restart_interaction = True
    elif change == 'frame': p.frame(key)
    elif change == 'timeline': p.runtime.timeline_serial += 1
    elif change == 'disabled': p.ns['vnf_player'].enabled = False
    assert not p.ns['_vnf_key_scan_current'](scan)
    if change == 'map_inplace':  # The game menu key sits below the screen.
        assert p.consumer('7') == ((key, owner), None)
    if change == 'map_replace':  # Skipping reads the key before any screen.
        p.runtime.key_route_prelude = p.runtime.key_route_prelude[:5] + (frozenset(p.renpy.config.keymap),)
        assert p.consumer('7') == (None, 'engine_owned_key')
    if change == 'native_cache':
        assert p.consumer('7') == (None, 'unknown_key_routing')


def test_later_execution_does_not_reuse_published_winner_or_binding():
    p = setup()
    first, second = p.key('7'), p.key('K_7')
    owner = p.frame(first, second)
    scan = {}
    assert p.consumer('7', scan) == ((second, owner), None)
    owner.child.style.order_reverse = True
    assert p.consumer('7') == ((first, owner), None)


def test_incomplete_scan_preparation_cannot_authorize_later_row():
    p = setup()
    p.frame(p.key('7'))
    p.ns['_vnf_key_route_facts'] = lambda *a: (_ for _ in ()).throw(ValueError('broken'))
    scan = {}
    assert p.consumer('7', scan) == (None, 'unknown_key_routing')
    assert p.consumer('7', scan) == (None, 'unknown_key_routing')


def test_untrusted_native_cache_key_never_runs_equality():
    p = setup()
    p.frame(p.key('7'))
    class Hostile:
        def __hash__(self): return 19
        def __eq__(self, other): pytest.fail('custom cache key compared')
    p.renpy.display.behavior.event_cache[Hostile()] = lambda ev: False
    assert p.consumer('7') == (None, 'unknown_key_configuration')
