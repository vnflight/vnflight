"""Elapsed clocks ignore wall corrections; unsupported hosts disable the shim."""
import ast
import ctypes
from copy import deepcopy
import sys
from types import SimpleNamespace

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


def clock_factory():
    return load_shim_functions('_vnf_make_elapsed_clock')['_vnf_make_elapsed_clock']


def forbidden_clock():
    pytest.fail('An elapsed interval read a wall or CPU clock')


@pytest.mark.parametrize('platform', ['win32', 'linux2', 'darwin'])
def test_builtin_monotonic_needs_no_legacy_os_library(monkeypatch, platform):
    monkeypatch.setattr(sys, 'platform', platform)
    monkeypatch.setattr(ctypes, 'CDLL', lambda *a, **kw: forbidden_clock())
    now = [0.0]
    clock = clock_factory()(SimpleNamespace(
        monotonic=lambda: now[0], clock=forbidden_clock, time=forbidden_clock))
    assert clock() == 0.0
    now[0] = 123.5
    assert clock() == 123.5


def test_python2_windows_uses_elapsed_performance_counter(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(ctypes, 'CDLL', lambda *a, **kw: forbidden_clock())
    elapsed = [0.0]
    clock = clock_factory()(SimpleNamespace(clock=lambda: elapsed[0], time=forbidden_clock))
    assert clock() == 0.0
    elapsed[0] = 5.5
    assert clock() == 5.5


class CFunction:
    """A native function whose ctypes declaration remains observable."""
    def __init__(self, function):
        self.function = function

    def __call__(self, *args):
        return self.function(*args)


@pytest.mark.parametrize('legacy_libc', [False, True])
def test_python2_linux_uses_monotonic_timespec(monkeypatch, legacy_libc):
    monkeypatch.setattr(sys, 'platform', 'linux2')
    observed, opened = [], []
    seconds, nanoseconds = [0], [0]

    def gettime(clock_id, pointer):
        observed.append(clock_id)
        assert [name for name, typ in type(pointer._obj)._fields_] == ['tv_sec', 'tv_nsec']
        assert all(typ is ctypes.c_long for name, typ in type(pointer._obj)._fields_)
        pointer._obj.tv_sec = seconds[0]
        pointer._obj.tv_nsec = nanoseconds[0]
        return 0

    function = CFunction(gettime)

    def open_library(name, **kwargs):
        opened.append(name)
        assert kwargs == {'use_errno': True}
        if legacy_libc and name is None:
            return SimpleNamespace()  # glibc before 2.17 exports it from librt.
        return SimpleNamespace(clock_gettime=function)

    monkeypatch.setattr(ctypes, 'CDLL', open_library)
    clock = clock_factory()(SimpleNamespace(clock=forbidden_clock, time=forbidden_clock))
    assert clock() == 0
    seconds[0], nanoseconds[0] = 4000000, 125000000
    assert clock() == 4000000.125
    assert set(observed) == {1}  # CLOCK_MONOTONIC, never CLOCK_REALTIME or CPU time.
    assert opened == ([None, 'librt.so.1'] if legacy_libc else [None])
    assert function.restype is ctypes.c_int
    assert function.argtypes[0] is ctypes.c_int
    assert function.argtypes[1]._type_._fields_[0][1] is ctypes.c_long


def test_python2_linux_clock_error_does_not_turn_into_wall_time(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'linux2')
    failure = [False]

    def gettime(clock_id, pointer):
        ctypes.set_errno(22)
        return -1 if failure[0] else 0

    monkeypatch.setattr(ctypes, 'CDLL', lambda *a, **kw:
                        SimpleNamespace(clock_gettime=CFunction(gettime)))
    clock = clock_factory()(SimpleNamespace(time=forbidden_clock, clock=forbidden_clock))
    assert clock() == 0
    failure[0] = True
    with pytest.raises(OSError) as error:
        clock()
    assert error.value.errno == 22


@pytest.mark.parametrize('numer,denom', [(1, 1), (125, 3)])
def test_python2_macos_scales_absolute_ticks(monkeypatch, numer, denom):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    ticks = [0]
    opened = []

    def timebase(pointer):
        assert [name for name, typ in type(pointer._obj)._fields_] == ['numer', 'denom']
        assert all(typ is ctypes.c_uint32 for name, typ in type(pointer._obj)._fields_)
        pointer._obj.numer, pointer._obj.denom = numer, denom
        return 0

    info, absolute = CFunction(timebase), CFunction(lambda: ticks[0])

    def open_library(name):
        opened.append(name)
        return SimpleNamespace(mach_timebase_info=info, mach_absolute_time=absolute)

    monkeypatch.setattr(ctypes, 'CDLL', open_library)
    clock = clock_factory()(SimpleNamespace(clock=forbidden_clock, time=forbidden_clock))
    assert clock() == 0
    ticks[0] = 2 ** 60  # Catch a truncated C int return or integer division.
    assert clock() == pytest.approx(2 ** 60 * numer / denom / 1e9)
    assert opened == ['/usr/lib/libSystem.B.dylib']
    assert absolute.restype is ctypes.c_uint64
    assert absolute.argtypes == []
    assert info.restype is ctypes.c_int
    assert info.argtypes[0]._type_._fields_[0][1] is ctypes.c_uint32


@pytest.mark.parametrize('status,denom', [(1, 1), (0, 0)])
def test_macos_invalid_timebase_is_not_used(monkeypatch, status, denom):
    monkeypatch.setattr(sys, 'platform', 'darwin')

    def timebase(pointer):
        pointer._obj.numer, pointer._obj.denom = 1, denom
        return status

    monkeypatch.setattr(ctypes, 'CDLL', lambda *a, **kw: SimpleNamespace(
        mach_timebase_info=CFunction(timebase), mach_absolute_time=CFunction(lambda: 1)))
    with pytest.raises(OSError):
        clock_factory()(SimpleNamespace(time=forbidden_clock, clock=forbidden_clock))


def test_engine_boundary_throttle_does_not_use_epoch_time():
    elapsed, wall, logs = [0.0], [100.0], []
    ns = load_shim_functions('_vnf_engine_entry', '_vnf_clock', namespace={
        '_vnf_elapsed_time': lambda: elapsed[0],
        '_vnf_time_module': SimpleNamespace(time=lambda: wall[0]),
        '_vnf_log': logs.append,
    })

    def broken_observer():
        raise ValueError('fixture')

    invoke = ns['_vnf_engine_entry']
    invoke(broken_observer)
    assert len(logs) == 1
    for step in [-3600, 7200]:
        wall[0] += step
        invoke(broken_observer)
        assert len(logs) == 1
    elapsed[0] = 10.0
    invoke(broken_observer)
    assert len(logs) == 2


def test_all_elapsed_aliases_are_installed_before_engine_hooks():
    """Execute actual init assignments; do not substitute a fake late alias."""
    module = parse_shim_python()
    selected = []
    names = {'_vnf_make_elapsed_clock', '_vnf_safe_elapsed_clock', '_vnf_clock'}
    aliases = {'_vnf_elapsed_time', '_vnf_time_monotonic', '_time_monotonic'}
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            selected.append(deepcopy(node))
        elif isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in aliases for target in node.targets):
            selected.append(deepcopy(node))
    now = [0.0]
    ns = {'_vnf_time_module': SimpleNamespace(monotonic=lambda: now[0])}
    exec(compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])),
                 '<clock init>', 'exec'), ns)
    clocks = [ns[name] for name in ('_vnf_clock', '_vnf_time_monotonic', '_time_monotonic')]
    for value in [0.0, 12.5]:
        now[0] = value
        assert [clock() for clock in clocks] == [value] * 3
    early_alias = next(node for node in selected if isinstance(node, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id == '_vnf_time_monotonic'
                               for t in node.targets))
    boundary = next(node for node in module.body
                    if isinstance(node, ast.FunctionDef) and node.name == '_vnf_engine_entry')
    assert early_alias.lineno < boundary.lineno


@pytest.mark.parametrize('always_on', [False, True])
def test_missing_native_clock_disables_shim_without_aborting_game_init(tmp_path, monkeypatch, always_on):
    import shim_loader
    import test_shim_static
    from vnflight.cli import _replace_installed_script
    logs = []
    def unavailable(_):
        raise OSError('owned unsupported host')
    ns = load_shim_functions('_vnf_safe_elapsed_clock', namespace={
        '_vnf_make_elapsed_clock': unavailable, '_vnf_log': logs.append})
    wall = lambda: 42.0
    assert ns['_vnf_safe_elapsed_clock'](SimpleNamespace(time=wall)) is wall
    assert ns['_vnf_elapsed_clock_error'] == 'OSError'
    assert 'shim disabled' in logs[0]
    monkeypatch.setenv('VNFLIGHT_ENABLED', '1')
    if always_on:
        installed = tmp_path / 'owned-installed-shim.rpy'
        _replace_installed_script(shim_loader.SHIM, installed, always_on=True)
        monkeypatch.setattr(shim_loader, 'SHIM', installed)
        monkeypatch.setattr(test_shim_static, 'SHIM', installed)
    config_ns, sliced = test_shim_static._launch_file_namespace(tmp_path)
    assert ('patched by install-shim --always-on' in sliced) is always_on
    config_ns['_vnf_elapsed_clock_error'] = ns['_vnf_elapsed_clock_error']
    config = config_ns['VNFPlayerConfig']()
    assert config.enabled is False
    assert config._launch_file is None


def test_startup_clock_guard_keeps_the_supported_provider():
    elapsed = lambda: 0.0
    ns = load_shim_functions('_vnf_safe_elapsed_clock', namespace={
        '_vnf_make_elapsed_clock': lambda _: elapsed,
        '_vnf_log': lambda _: pytest.fail('A supported clock was disabled')})
    assert ns['_vnf_safe_elapsed_clock'](object()) is elapsed
    assert not ns.get('_vnf_elapsed_clock_error')
