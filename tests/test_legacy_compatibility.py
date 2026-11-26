"""Production legacy paths, generated contracts, and extracted SDK mechanisms.

The graphics backend and clock are controlled; these are not native UI tests.
Real tokenizer execution lives in tools/probe_legacy_compat_py2.py.
"""
import ast
import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

from hypothesis import example, given, settings, strategies as st
import pytest

from test_shim_static import load_shim_functions, parse_shim_python, exec_shim_nodes


SDK = json.loads((Path(__file__).parent / 'fixtures/engine_legacy_capture.json').read_text())


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('pointer', [False, True])
@pytest.mark.parametrize('args,kwargs', [((), {}), ((0,), {}), ((None,), {}),
                                       ((), {'duration': 0}), ((), {'duration': None})])
def test_r6_implicit_owned_park_preserves_explicit_and_disabled_calls(enabled, pointer, args, kwargs):
    calls = []
    ns = load_shim_functions('_vnf_move_mouse', namespace={
        'vnf_player': NS(enabled=enabled, move_host_pointer=pointer),
        '_vnf_is_renpy6': True, '_vnf_mouse': NS(parked=lambda *a: None),
        '_vnf_orig_set_mouse_pos': lambda *a, **kw: calls.append((a, kw)),
    })
    ns['_vnf_move_mouse'](5, 6, *args, **kwargs)
    expected = dict(kwargs)
    if enabled and not args and not kwargs:
        expected['duration'] = .001
    assert calls == ([((5, 6) + args, expected)] if pointer else [])


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_real_sdk_mouse_move_negative_clock_edge_and_owned_park(version):
    clock = [100.]
    draw = NS(get_mouse_pos=lambda: (0, 0), set_mouse_pos=lambda *a: None)
    engine = {'get_time': lambda: clock[0], 'renpy': NS(display=NS(draw=draw))}
    exec(compile(SDK[version]['mouse_move'], SDK[version]['path'], 'exec'), engine)
    direct = engine['MouseMove'](5, 6, 0)
    clock[0] -= .0005
    with pytest.raises(ZeroDivisionError):
        direct.perform()
    clock[0] = 100.
    moves = []
    ns = load_shim_functions('_vnf_move_mouse', namespace={
        'vnf_player': NS(enabled=True, move_host_pointer=True), '_vnf_is_renpy6': True,
        '_vnf_mouse': NS(parked=lambda *a: None),
        '_vnf_orig_set_mouse_pos': lambda x, y, duration=0: moves.append(engine['MouseMove'](x, y, duration)),
    })
    ns['_vnf_move_mouse'](5, 6)
    clock[0] -= .0005
    assert moves[0].perform() is True


@pytest.fixture(autouse=True)
def fake_sdl(monkeypatch):
    monkeypatch.setitem(sys.modules, 'pygame_sdl2', NS(transform=NS()))


def capture_namespace(size=(320, 180), failure=None):
    """Controlled readback/SDL/PNG; the legacy SDK scaler must not be called."""
    calls, events = [], []
    def scale(surface, dimensions):
        calls.append(dimensions)
        return NS(convert_alpha=lambda: NS(size=dimensions, rgba=True))
    def save_png(surface, stream, flags):
        assert surface.rgba
        if failure:
            raise failure
        stream.write(('frame:%sx%s' % surface.size).encode())
    sys.modules['pygame_sdl2'].transform.smoothscale = scale
    renpy = NS(exports=NS(), display=NS(
        draw=NS(screenshot=lambda tree, video: NS(size=(1280, 720), get_size=lambda: (1280, 720),
                convert_alpha=lambda: NS(size=(1280, 720), rgba=True))),
        scale=NS(smoothscale=lambda *args: pytest.fail('corrupting legacy scaler')),
        render=NS(mutated_surface=lambda s: None),
        module=NS(save_png=save_png)))
    iface = NS(started=True, surftree=object(), fullscreen_video=False,
               screenshot=object(), screenshot_surface=object())
    iface.take_screenshot = lambda *args, **kwargs: pytest.fail('save-thumbnail ownership')
    context = object()
    renpy.game = NS(interface=iface, context=lambda: context)
    renpy.display.interface = iface
    player = NS(enabled=True, screenshot_enabled=True, screenshot_size=size,
                screenshot_min_interval=1, screenshot_on='interaction', debug=False)
    ns = load_shim_functions('_vnf_legacy_screenshot_bytes', '_vnf_capture_screenshot',
                             '_vnf_screenshot_interact_callback', '_vnf_request_screenshot',
                             '_vnf_screenshot_after_draw', '_vnf_wrap_screenshot_draw', namespace={
        'renpy': renpy, 'vnf_player': player, '_vnf_client': NS(push_event=events.append),
        '_vnf_runtime': NS(_vnf_screenshot_pending=None, _vnf_screenshot_capture_active=False,
                           key_event_frame=None, timeline_serial=1),
        '_VNF_NATIVE_DICT_TYPE': dict,
        '_vnf_time': NS(time=lambda: 100.), '_vnf_hashlib': hashlib,
        '_vnf_base64_module': base64, '_vnf_os': os,
        '_vnf_screenshot_last_push': [0.], '_vnf_screenshot_last_hash': [None],
        '_vnf_screenshot_capture_id': [None], 'basestring': str,
        '_vnf_renpy_version': (6, 99, 12, 4),
    })
    return ns, iface, calls, events


@given(width=st.integers(1, 8192), height=st.integers(1, 8192))
@settings(max_examples=25, deadline=None)
@example(width=1, height=8192)
@example(width=8192, height=1)
def test_real_legacy_capture_scales_emits_and_restores_thumbnail_identities(width, height):
    ns, iface, calls, events = capture_namespace((width, height))
    old = iface.screenshot, iface.screenshot_surface
    assert ns['_vnf_capture_screenshot']() is True
    # The size is a maximum: the 16:9 frame keeps its shape inside it, never enlarged.
    dims = ns['_vnf_frame_dims']((1280, 720), (width, height))
    assert dims[0] <= width and dims[1] <= height
    assert dims == (1280, 720) or dims[0] == width or dims[1] == height
    assert calls == ([] if dims == (1280, 720) else [dims])
    assert base64.b64decode(events[0]['image']) == ('frame:%sx%s' % dims).encode()
    assert iface.screenshot is old[0] and iface.screenshot_surface is old[1]


@pytest.mark.parametrize('failure', [ValueError('encoder failed'), KeyboardInterrupt('engine control')])
def test_real_legacy_capture_restores_buffers_on_all_exception_exits(failure):
    ns, iface, calls, events = capture_namespace(failure=failure)
    old = iface.screenshot, iface.screenshot_surface
    with pytest.raises(type(failure)):
        ns['_vnf_legacy_screenshot_bytes']((320, 180))
    assert iface.screenshot is old[0] and iface.screenshot_surface is old[1]
    assert not events


@pytest.mark.parametrize('size', [(0, 2), (8193, 2), (True, 2), ('2', 2), (1,), '320x180'])
def test_invalid_legacy_size_never_enters_graphics(size):
    ns, iface, calls, events = capture_namespace(size)
    assert ns['_vnf_capture_screenshot']() is None
    assert not calls and not events


@pytest.mark.parametrize('started,tree', [(False, None), (True, None), (False, object())])
def test_legacy_capture_before_first_frame_is_quiet(started, tree):
    ns, iface, calls, events = capture_namespace()
    iface.started, iface.surftree = started, tree
    assert ns['_vnf_capture_screenshot'](force=True) is None
    assert not calls and not events


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('on', ['none', 'scene_change', 'interaction', 'both'])
def test_actual_interaction_trigger_and_manual_force(enabled, on):
    ns, iface, calls, events = capture_namespace()
    ns['vnf_player'].enabled = enabled
    ns['vnf_player'].screenshot_on = on
    ns['_vnf_screenshot_interact_callback']()
    assert not events  # Trigger cannot capture the old pre-render surface.
    root = object()
    ns['_vnf_wrap_screenshot_draw'](lambda *a, **kw: None)(iface, root, False, True)
    assert ns['_vnf_runtime'].key_event_frame == ((root, ns['renpy'].game.context(), 1) if enabled else None)
    assert len(events) == int(enabled and on in ('interaction', 'both'))
    ns['vnf_player'].screenshot_enabled = False
    ns['_vnf_capture_screenshot'](force=True, capture_id='manual')
    assert len(events) == int(enabled and on in ('interaction', 'both')) + int(enabled)
    if enabled:
        assert events[-1]['capture_id'] == 'manual'


def test_none_size_encodes_the_one_full_size_readback():
    ns, iface, calls, events = capture_namespace(None)
    ns['renpy'].exports.screenshot = lambda path: pytest.fail('second readback')
    assert ns['_vnf_capture_screenshot']() is True
    assert base64.b64decode(events[0]['image']) == b'frame:1280x720'
    assert not calls


def test_screenshot_registration_uses_real_init_reload_cleanup_without_periodic_tick():
    module = parse_shim_python()
    registration = [n for n in module.body if isinstance(n, ast.If)
                    and isinstance(n.test, ast.Compare)
                    and isinstance(n.test.left, ast.Name)
                    and n.test.left.id == '_vnf_screenshot_interact_callback']
    assert len(registration) == 1  # No legacy version gate encloses registration.
    foreign = lambda: None
    config = NS(interact_callbacks=[foreign], periodic_callbacks=[])
    ns = load_shim_functions('_vnf_screenshot_interact_callback', '_vnf_request_screenshot',
        '_vnf_retire_previous_runtime', namespace={
        'renpy': NS(config=config), 'vnf_player': NS(enabled=False, screenshot_on='interaction'),
        '_vnf_runtime': NS(_vnf_screenshot_pending=None), '_VNF_NATIVE_DICT_TYPE': dict,
        '_vnf_capture_screenshot': lambda: pytest.fail('disabled capture'),
    })
    for _ in range(2):
        ns['_vnf_retire_previous_runtime'](None)
        exec(compile(ast.Module(body=registration, type_ignores=[]), 'real-init', 'exec'), ns)
        assert config.interact_callbacks == [foreign, ns['_vnf_screenshot_interact_callback']]
        config.interact_callbacks[-1]()
    assert not any(isinstance(n, ast.FunctionDef) and n.name == '_vnf_6x_screenshot_tick' for n in ast.walk(module))


TOK_TEXT, TOK_TAG, TOK_PARAGRAPH = 1, 2, 3
plain = st.text(alphabet='abc Đλ🙂{}', max_size=16)
tag = st.tuples(st.sampled_from(['b', 'i', 'color', 'custom']), st.booleans(),
                st.sampled_from(['', '=red', '=x']))
segments = st.lists(st.one_of(plain.map(lambda s: ('text', s)),
                             tag.map(lambda t: ('tag', t)), st.just(('paragraph', None))), max_size=25)


@given(parts=segments, selected=st.sets(st.sampled_from(['b', 'i', 'color', 'custom'])), allow_mode=st.booleans())
@settings(max_examples=40, deadline=None)
def test_generated_tag_document_contract(parts, selected, allow_mode):
    source, expected, tokens = [], [], []
    for kind, payload in parts:
        if kind == 'text':
            escaped = payload.replace('{', '{{')
            source.append(escaped)
            expected.append(escaped)
            tokens.append((TOK_TEXT, payload))
        elif kind == 'paragraph':
            source.append('\n'); expected.append('\n'); tokens.append((TOK_PARAGRAPH, ''))
        else:
            name, closing, attribute = payload
            text = ('/' if closing else '') + name + attribute
            literal = '{' + text + '}'
            source.append(literal)
            tokens.append((TOK_TAG, text))
            if (name in selected) == allow_mode:
                expected.append(literal)
    source = ''.join(source)
    def tokenize(value):
        assert value == source
        return tokens
    support = NS(tokenize=tokenize, TAG=TOK_TAG, PARAGRAPH=TOK_PARAGRAPH)
    ns = load_shim_functions('_vnf_filter_text_tags', namespace={
        'renpy': NS(text=NS(textsupport=support)), 'basestring': str})
    kwargs = {'allow' if allow_mode else 'deny': selected}
    assert ns['_vnf_filter_text_tags'](source, **kwargs) == ''.join(expected)


@pytest.mark.parametrize('kwargs', [{}, {'allow': set(), 'deny': set()}])
def test_filter_rejects_ambiguous_policy_before_tokenization(kwargs):
    ns = load_shim_functions('_vnf_filter_text_tags', namespace={'basestring': str})
    with pytest.raises(Exception, match='Only one'):
        ns['_vnf_filter_text_tags']('hello', **kwargs)


@pytest.mark.parametrize('value,expected', [
    (b'plain', 'plain'), (b'\xc4\x90inh', '\u0110inh'),
    (b'bad\xff', 'bad\ufffd'), ('\u0110inh', '\u0110inh'),
    (None, 'None'), (42, '42'),
])
def test_filter_normalizes_string_bytes_before_unicode_tokenizer(value, expected):
    seen = []
    def tokenize(text):
        assert type(text) is str  # The real legacy Cython boundary requires unicode.
        seen.append(text)
        return [(TOK_TEXT, text)]
    ns = load_shim_functions('_vnf_stringify', '_vnf_text', '_vnf_filter_text_tags', namespace={
        'basestring': (str, bytes),
        'renpy': NS(text=NS(textsupport=NS(tokenize=tokenize, TAG=TOK_TAG, PARAGRAPH=TOK_PARAGRAPH))),
    })
    assert ns['_vnf_filter_text_tags'](value, allow=set()) == expected
    assert seen == [expected]
