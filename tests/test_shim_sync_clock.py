"""Only shim-owned legacy waits may substitute their duration clock."""
import ast
import threading
import types
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


def legacy_method(name, scope):
    marker = object()

    def method(self, timeout=7):
        return _time(), timeout, marker

    return types.FunctionType(method.__code__, scope, name, method.__defaults__, method.__closure__)


@pytest.mark.parametrize('kind', ['condition', 'event', 'thread'])
def test_legacy_factory_rebinds_only_owned_waits(kind):
    wall, elapsed = lambda: 1700000000.0, lambda: 2.5
    scope = {'_time': wall}
    wait, join = legacy_method('wait', scope), legacy_method('join', scope)
    condition_type = type('LegacyCondition', (), {'wait': wait})

    class LegacyEvent:
        def __init__(self):
            self._Event__cond = condition_type()

    class LegacyThread:
        def __init__(self, **kwargs):
            self._Thread__block = condition_type()
            self.arguments = kwargs

    LegacyThread.join = join
    module = NS(Condition=condition_type, Event=LegacyEvent, Thread=LegacyThread)
    ns = load_shim_functions('_vnf_condition', '_vnf_event', '_vnf_thread',
        '_vnf_bind_elapsed_wait', namespace={
            '_vnf_threading_module': module, '_vnf_time_module': NS(time=wall),
            '_vnf_elapsed_time': elapsed,
        })
    unowned = condition_type()
    factory = ns['_vnf_' + kind]
    owned = factory(name='owned') if kind == 'thread' else factory()
    waiting = (owned if kind == 'condition' else
               owned._Event__cond if kind == 'event' else owned._Thread__block)
    assert waiting.wait()[:2] == (2.5, 7)
    assert waiting.wait()[2] is unowned.wait()[2]  # Native closure survives.
    assert waiting.wait(.25)[:2] == (2.5, .25)
    assert unowned.wait()[:2] == (1700000000.0, 7)
    assert scope == {'_time': wall} and condition_type.wait is wait
    previous = waiting.wait.__func__
    ns['_vnf_bind_elapsed_wait'](waiting, 'wait')
    assert waiting.wait.__func__ is previous  # A second bind cannot change origins.
    ns['_vnf_elapsed_time'] = lambda: pytest.fail('Read a replaced store binding')
    assert waiting.wait()[0] == 2.5  # Cleanup may outlive the store that created it.
    if kind == 'thread':
        assert owned.arguments == {'name': 'owned'}
        assert owned.join()[:2] == (2.5, 7)
        assert LegacyThread.join is join
        assert LegacyThread().join()[:2] == (1700000000.0, 7)


def test_modern_sync_objects_keep_the_native_methods():
    ns = load_shim_functions('_vnf_condition', '_vnf_event', '_vnf_thread',
                            '_vnf_bind_elapsed_wait')
    condition, event, thread = ns['_vnf_condition'](), ns['_vnf_event'](), ns['_vnf_thread']()
    assert type(condition) is threading.Condition
    assert condition.wait.__func__ is threading.Condition.wait
    assert event._cond.wait.__func__ is threading.Condition.wait
    assert thread.join.__func__ is threading.Thread.join


def test_non_wall_clock_wait_is_not_rewritten():
    wall, supplied_clock = lambda: 1700000000.0, lambda: 42.0
    original = legacy_method('wait', {'_time': supplied_clock})
    owner = type('CustomClockCondition', (), {'wait': original})()
    ns = load_shim_functions('_vnf_bind_elapsed_wait', namespace={'_vnf_time_module': NS(time=wall)})
    ns['_vnf_bind_elapsed_wait'](owner, 'wait')
    assert owner.wait.__func__ is original and owner.wait()[0] == 42.0


def test_shim_sync_creation_is_routed_through_its_owned_factories():
    """Covers all event, condition and worker sites, including early init."""
    tree = parse_shim_python()
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    expected = {'Condition': '_vnf_condition', 'Event': '_vnf_event', 'Thread': '_vnf_thread'}
    seen = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {'_vnf_threading_module', '_vnf_threading'}
                and node.func.attr in expected):
            continue
        owner = parents[node]
        while not isinstance(owner, ast.FunctionDef):
            assert owner in parents, 'A synchronization primitive bypasses its factory at init'
            owner = parents[owner]
        assert owner.name == expected[node.func.attr]
        seen.add(node.func.attr)
    assert seen == set(expected)
