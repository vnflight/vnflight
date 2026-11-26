"""Expanded descriptors retain route authority; use verbatim SDK matchers."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_key_actions import Keymap, MultiBox, ScreenDisplayable, Timer
from test_shim_static import load_shim_functions


VERSIONS = ('6.99.12', '7.5.2', '8.5.2')
FIXTURES = json.loads((Path(__file__).parent / 'fixtures/engine_key_matchers.json').read_text())['engines']
SUPPORTED = tuple('abcdefghijklmnopqrstuvwxyz0123456789') + (';',)
SYMBOLS = tuple('K_' + key for key in 'abcdefghijklmnopqrstuvwxyz0123456789') + ('K_SEMICOLON',)


def setup(version='8.5.2'):
    def no_effect(*args, **kwargs):
        raise AssertionError('prediction must not run an event/prelude callback')

    pg = NS(KEYDOWN=2, KEYUP=3, MOUSEBUTTONDOWN=4, MOUSEBUTTONUP=5,
            KMOD_ALT=0x300, KMOD_META=0xc00, KMOD_CTRL=0xc0,
            KMOD_SHIFT=3, KMOD_CAPS=0x2000, KMOD_NUM=0x1000)
    for char in 'abcdefghijklmnopqrstuvwxyz0123456789':
        setattr(pg, 'K_' + char, ord(char))
    pg.K_SEMICOLON = ord(';')
    # SDL key codes: ASCII for these, scancode-masked for the rest.
    for name, code in (('RETURN', 13), ('SPACE', 32), ('ESCAPE', 27), ('TAB', 9), ('COLON', 58),
                       ('KP_ENTER', 0x40000058), ('F1', 0x4000003a), ('UP', 0x40000052),
                       ('LSHIFT', 0x400000e1), ('CAPSLOCK', 0x40000039)):
        setattr(pg, 'K_' + name, code)
    pg.constants = pg
    pg.event = NS(Event=lambda typ, **fields: NS(type=typ, **fields), post=no_effect)
    behavior = NS(pygame=pg, event_cache={}, skipping=no_effect)
    context = object()
    renpy = NS(config=NS(keymap={'game_menu': ['K_q']}, default_keymap={}, key_aliases={}, developer=False),
               macintosh=False, game=NS(context=lambda: context),
               display=NS(behavior=behavior, interface=NS(event_time=100, restart_interaction=False, touch=False),
                          screen=NS(OLD=4, HIDE=3), emulator=NS(emulator=no_effect),
                          controller=NS(event=no_effect), focus=NS(mouse_handler=no_effect, get_focused=lambda: None)))
    compiled = {'renpy': renpy, 'pygame': pg}
    exec(FIXTURES[version]['compile_event'], compiled)
    behavior.compile_event = compiled['compile_event']
    ns = load_shim_functions('_vnf_key_consumer_checked', namespace={'renpy': renpy})
    ns['vnf_player'] = NS(enabled=True)
    runtime = ns['_vnf_runtime']
    runtime.key_route_types = {id(cls): (cls, cls.__name__, ns['_vnf_key_function'](cls.event))
                               for cls in (MultiBox, ScreenDisplayable, Keymap, Timer)}
    runtime.key_matchers = {}
    runtime.timeline_serial = 4
    runtime.key_route_functions = ()
    runtime.key_route_prelude = (no_effect, no_effect, no_effect, no_effect,
                                  (None, None), frozenset(renpy.config.keymap))

    def frame(*widgets):
        owner = ScreenDisplayable(MultiBox(*widgets))
        root = MultiBox(owner, layer=True)
        root.start_times = [90]
        runtime.key_event_frame = root, context, 4
        return owner

    def key(binding):
        widget = Keymap()
        widget.keymap = {binding: object()}
        return widget

    return NS(ns=ns, pg=pg, renpy=renpy, runtime=runtime, frame=frame, key=key,
              event=ns['_vnf_key_event'], match=ns['_vnf_key_match'],
              consumer=ns['_vnf_key_consumer'])


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('character,symbol', list(zip(SUPPORTED, SYMBOLS)))
def test_descriptors_match_both_native_spellings_without_injecting(version, character, symbol):
    p = setup(version)
    for spelling in (character, symbol):
        event = p.event(spelling)
        assert vars(event) == dict(type=p.pg.KEYDOWN, key=ord(character), unicode=character,
                                   mod=0, scancode=0, repeat=0)
        assert p.match(event, character) is True
        assert p.match(event, symbol) is True
        # A keycode is not a text alias: the SDK matcher still owns that distinction.
        event.unicode = 'different'
        assert p.match(event, character) is False
        assert p.match(event, symbol) is True


@pytest.mark.parametrize('descriptor', ['shift_K_7', 'ctrl_K_7', 'alt_K_SEMICOLON',
    'meta_K_z', 'osctrl_K_z', 'keydown_K_7', 'keyup_K_7', 'repeat_K_7', 'anyrepeat_K_7',
    'Z', 'K_Z', ':', 'K_COLON', ' ', 'shift_K_RETURN', 'K_LSHIFT', 'K_CAPSLOCK', 'K_NOSUCHKEY',
    'mousedown_1', '77', 'K_77', '', '\u00e9'])
def test_unproven_descriptors_stay_information_only(descriptor):
    p = setup()
    p.frame(p.key(descriptor))
    assert p.event(descriptor) is None
    assert p.consumer(descriptor) == (None, 'unsupported_key_syntax')


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('descriptor', ['7', 'K_7', ';', 'K_SEMICOLON'])
def test_expansion_uses_whole_rendered_root_order_not_the_requested_binding(version, descriptor):
    p = setup(version)
    first, last = p.key(descriptor), p.key('K_7' if descriptor in ('7', 'K_7') else ';')
    owner = p.frame(first, last)
    assert p.consumer(descriptor) == ((last, owner), None)
    owner.child.style.order_reverse = True
    assert p.consumer(descriptor) == ((first, owner), None)
    owner.child.children.append(object())
    owner.child.offsets.append((0, 0))
    owner.child.start_times.append(None)
    owner.child.style.order_reverse = False
    assert p.consumer(descriptor) == (None, 'unknown_key_routing')


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('descriptor', ['7', 'K_7', ';', 'K_SEMICOLON'])
def test_remapped_engine_owned_key_refuses_before_game_action(version, descriptor):
    p = setup(version)
    key = p.key(descriptor)
    p.frame(key)
    # Skipping reads the event before any screen does (behavior.skipping).
    p.renpy.config.keymap['skip'] = [descriptor]
    p.runtime.key_route_prelude = p.runtime.key_route_prelude[:5] + (frozenset(p.renpy.config.keymap),)
    assert p.consumer(descriptor) == (None, 'engine_owned_key')


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('descriptor', ['7', 'K_SEMICOLON', 'K_RETURN', 'K_ESCAPE'])
def test_engine_keys_handled_below_the_screen_do_not_hide_its_binding(version, descriptor):
    # The game menu key belongs to the underlay keymap, below every screen:
    # natively the screen's capturing binding takes the press first.
    p = setup(version)
    key = p.key(descriptor)
    owner = p.frame(key)
    p.renpy.config.keymap['game_menu'] = [descriptor]
    assert p.consumer(descriptor) == ((key, owner), None)


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('change,reason', [
    ('timer', 'unknown_key_routing'), ('insensitive', 'unknown_key_routing'),
    ('noncapturing', 'unknown_key_routing'), ('multiple', 'unknown_key_routing'),
    ('restart', 'key_frame_unavailable'), ('timeline', 'key_frame_unavailable'),
    ('prelude', 'unknown_key_prelude'), ('touch', 'unknown_key_prelude')])
def test_new_descriptors_do_not_relax_existing_route_guards(version, change, reason):
    p = setup(version)
    key = p.key('7')
    owner = p.frame(key, Timer(9)) if change == 'timer' else p.frame(key)
    if change == 'insensitive': owner.screen.sensitive = False
    if change == 'noncapturing': key.capture = False
    if change == 'multiple': key.keymap[';'] = object()
    if change == 'restart': p.renpy.display.interface.restart_interaction = True
    if change == 'timeline': p.runtime.timeline_serial += 1
    if change == 'prelude': p.renpy.display.emulator.emulator = object()
    if change == 'touch': p.renpy.display.interface.touch = True
    assert p.consumer('7') == (None, reason)


@pytest.mark.parametrize('version', VERSIONS)
def test_native_modifier_repeat_and_release_semantics_are_not_collapsed(version):
    p = setup(version)
    event = p.event('7')
    event.mod = p.pg.KMOD_CTRL
    assert p.match(event, 'K_7') is False
    assert p.match(event, 'ctrl_K_7') is True
    event.mod = 0
    event.repeat = 1
    assert p.match(event, 'K_7') is False
    assert p.match(event, 'repeat_K_7') is True
    event.repeat = 0
    event.type = p.pg.KEYUP
    assert p.match(event, 'K_7') is False
    assert p.match(event, 'keyup_K_7') is (version != '6.99.12')
