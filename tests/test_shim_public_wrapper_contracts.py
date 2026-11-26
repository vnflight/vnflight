"""Exercise installed pause/restart entry points against real SDK signatures."""
import ast
from types import SimpleNamespace as NS

import pytest

from test_shim_static import exec_shim_nodes, load_shim_functions, parse_shim_python


# Transcribed from Ren'Py 6.99.12 exports.py, SDK 7.5.2/8.0.3
# exports.py, and SDK 8.5.2 exports/{statementexports,restartexports}.py.
SIGNATURES = {
    '6.99.12': (
        'delay=None, music=None, with_none=None, hard=False, checkpoint=None',
        'transition=False, label="_invoke_main_menu", target="_main_menu"'),
    '7.5.2': (
        'delay=None, music=None, with_none=None, hard=False, predict=False, checkpoint=None',
        'transition=False, label="_invoke_main_menu", target="_main_menu", save=False'),
    '8.0.3': (
        'delay=None, music=None, with_none=None, hard=False, predict=False, checkpoint=None, modal=True',
        'transition=False, label="_invoke_main_menu", target="_main_menu", save=False'),
    '8.5.2': (
        'delay=None, music=None, with_none=None, hard=False, predict=False, checkpoint=None, modal=None',
        'transition=False, label="_invoke_main_menu", target="_main_menu", save=False'),
}


def installed(kind, original, enabled=True, **policy):
    """Install the real public gate and both Ren'Py aliases, including turbo."""
    player = NS(enabled=enabled, debug=True, fast_forward=False,
                allow_user_override=True, pause_timeout=None, reading_cps=0,
                turbo=False)
    vars(player).update(policy)
    events, logs, cancelled = [], [], []
    renpy = NS(exports=NS(), store=NS(_dismiss_pause=True), write_log=logs.append)
    ns = load_shim_functions('_vnf_pause_wrapper', '_vnf_diag_full_restart',
        '_vnf_install_turbo_pause_patch', namespace={
            'vnf_player': player, 'renpy': renpy,
            '_vnf_original_pause': original, '_vnf_orig_full_restart': original,
            '_vnf_client': NS(push_event=events.append), '_vnf_log': logs.append,
            '_vnf_turbo_pause_patch': [None], '_VNF_TURBO_MAX_PAUSE': 0.2,
        })
    wrapper = '_vnf_diag_full_restart' if kind == 'full_restart' else '_vnf_pause_wrapper'
    assignments = [node for node in ast.walk(parse_shim_python())
        if isinstance(node, ast.Assign) and (
            isinstance(node.targets[0], ast.Name) and node.targets[0].id == wrapper
            or isinstance(node.value, ast.Name) and node.value.id == wrapper)]
    ns = exec_shim_nodes(assignments, ns)
    ns['_vnf_cancel_button_observation'] = cancelled.append
    if kind == 'turbo':
        assert ns['_vnf_install_turbo_pause_patch']()
    name = 'full_restart' if kind == 'full_restart' else 'pause'
    public = getattr(renpy, name)
    assert public is getattr(renpy.exports, name)
    return public, ns, events, logs, cancelled


@pytest.mark.parametrize('version', SIGNATURES)
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('kind', ['pause', 'turbo', 'full_restart'])
def test_public_sdk_signatures_and_native_errors(version, enabled, kind):
    signature = SIGNATURES[version][kind == 'full_restart']
    marker, calls = object(), []
    native_ns = {'marker': marker, 'calls': calls}
    exec('def original(' + signature + '):\n    calls.append(locals())\n    return marker', native_ns)
    original = native_ns['original']
    public, ns, events, logs, cancelled = installed(kind, original, enabled)
    names = [part.strip().split('=')[0] for part in signature.split(',')]
    values = ([False, 'custom_label', 'custom_target', True] if kind == 'full_restart'
              else [1.0, 'music', True, True, False, True, False])[:len(names)]
    for args, kwargs in [((), {}), (tuple(values), {}),
                         ((), dict(zip(names, values))),
                         (tuple(values[:2]), dict(zip(names[2:], values[2:])) )]:
        assert original(*args, **kwargs) is marker
        expected = calls[-1]
        assert public(*args, **kwargs) is marker
        assert calls[-1] == expected
    for args, kwargs in [((), {'unsupported_option': True}),
                         ((1,), {names[0]: 2}), (tuple(values) + ('excess',), {})]:
        before = len(calls)
        with pytest.raises(TypeError) as native_error:
            original(*args, **kwargs)
        with pytest.raises(TypeError) as wrapped_error:
            public(*args, **kwargs)
        assert str(wrapped_error.value) == str(native_error.value)
        assert len(calls) == before
    if enabled and kind != 'full_restart':
        assert ns['_vnf_runtime'].pause_scopes == []


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('kind', ['pause', 'turbo', 'full_restart'])
def test_public_forwarding_preserves_omissions_kwargs_return_and_body_error(enabled, kind):
    calls, marker = [], object()
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        if kwargs.get('fail'):
            raise TypeError('original body error')
        return marker
    public, ns, events, logs, cancelled = installed(kind, original, enabled)
    for args, kwargs in [((), {}), ((None, 'music'), {'custom': marker}),
                         ((), {'delay': None, 'custom': marker})]:
        assert public(*args, **kwargs) is marker
        assert calls[-1] == (args, kwargs)
    with pytest.raises(TypeError, match='original body error'):
        public(fail=True)
    assert len(calls) == 4
    if kind == 'full_restart':
        assert cancelled == (['full restart'] * 4 if enabled else [])
        assert len(logs) == (4 if enabled else 0)
        if enabled:
            assert 'label=music, target=_main_menu' in logs[1]
    elif enabled:
        assert ns['_vnf_runtime'].pause_scopes == []


@pytest.mark.parametrize('style', ['positional', 'keyword', 'omitted'])
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('policy,delay,expected', [
    ({'fast_forward': True}, 5.0, 0.0),
    ({'allow_user_override': False}, None, 0.0),
    ({'pause_timeout': 3.0}, None, 3.0),
    ({'turbo': True}, 5.0, 0.2),
])
def test_enabled_pacing_preserves_bare_api_and_changes_only_explicit_delay(style, enabled, policy, delay, expected):
    if style == 'omitted' and 'turbo' in policy:
        expected = None  # Turbo does not cap an indefinite pause.
    calls, marker = [], object()
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        return marker
    public, ns, events, logs, cancelled = installed('turbo', original, enabled, **policy)
    kwargs = {'music': None, 'with_none': False, 'hard': False,
              'predict': True, 'checkpoint': False, 'modal': False, 'custom': marker}
    if style == 'positional':
        args = (delay, kwargs.pop('music'))
    else:
        args = ()
        if style == 'keyword':
            kwargs['delay'] = delay
    before = dict(kwargs)
    assert public(*args, **kwargs) is marker
    expected_args, expected_kwargs = args, dict(kwargs)
    explicit_delay = args[0] if args else kwargs.get('delay')
    if enabled and explicit_delay is not None and style == 'positional':
        expected_args = (expected,) + args[1:]
    elif enabled and explicit_delay is not None and expected is not None:
        expected_kwargs['delay'] = expected
    assert calls == [(expected_args, expected_kwargs)]
    assert kwargs == before
    if enabled:
        assert ns['_vnf_runtime'].pause_scopes == []


@pytest.mark.parametrize('policy', [
    {'fast_forward': True}, {'allow_user_override': False},
    {'pause_timeout': 3.0}, {'turbo': True},
])
def test_active_pacing_preserves_native_argument_errors(policy):
    def original(delay=None, music=None):
        pytest.fail('Invalid arguments must not enter the original body')
    public, ns, events, logs, cancelled = installed('turbo', original, **policy)
    for args, kwargs in [((None,), {'delay': None}),
                         ((5.0, 'music', 'excess'), {}),
                         ((), {'unsupported_option': True})]:
        with pytest.raises(TypeError) as native_error:
            original(*args, **kwargs)
        with pytest.raises(TypeError) as wrapped_error:
            public(*args, **kwargs)
        assert str(wrapped_error.value) == str(native_error.value)
        assert ns['_vnf_runtime'].pause_scopes == []
