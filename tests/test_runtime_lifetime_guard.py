import ast
import textwrap

import pytest

from runtime_lifetime_guard import runtime_attribute_writes


def writes(source):
    return runtime_attribute_writes(ast.parse(textwrap.dedent(source)))


@pytest.mark.parametrize('source,expected', [
    ('_vnf_runtime.direct = None', {'direct'}),
    ('''def f():
            runtime = _vnf_runtime
            other = runtime
            other.chained = None
        ''', {'chained'}),
    ('''def factory():
            runtime = _vnf_runtime
            def callback():
                runtime.captured = None
            return callback
        ''', {'captured'}),
    ('''def f():
            runtime = _vnf_runtime
            runtime.before = None
            runtime = object()
            runtime.unrelated = None
        ''', {'before'}),
    ('''def factory():
            runtime = _vnf_runtime
            runtime = object()
            def callback():
                runtime.unrelated = None
        ''', set()),
    ('''def factory():
            runtime = _vnf_runtime
            def callback(runtime):
                runtime.shadowed_argument = None
        ''', set()),
    ('''def factory():
            runtime = _vnf_runtime
            def callback():
                runtime.unbound_local = None
                runtime = object()
                runtime.shadowed_local = None
        ''', set()),
    ('''def f(runtime):
            runtime.not_an_alias = None
        ''', set()),
    ('''def f():
            runtime = _vnf_runtime
            del runtime
            runtime.not_an_alias = None
        ''', set()),
    ('''def f(flag):
            runtime = _vnf_runtime
            if flag:
                runtime = object()
            else:
                runtime = object()
            runtime.neither_path = None
        ''', set()),
    ('''def f(flag):
            if flag:
                runtime = _vnf_runtime
            else:
                runtime = object()
            runtime.possible_write = None
        ''', {'possible_write'}),
    ('''def f(runtime):
            if runtime is None:
                runtime = _vnf_runtime
            runtime.fallback = None
        ''', {'fallback'}),
    ('''def factory():
            def callback():
                runtime.later_bound = None
            runtime = _vnf_runtime
            return callback
        ''', {'later_bound'}),
    ('''class C:
            runtime = _vnf_runtime
            def method(self):
                runtime.not_a_closure = None
                _vnf_runtime.direct = None
        ''', {'direct'}),
    ('''def f():
            _vnf_runtime = object()
            _vnf_runtime.shadowed_root = None
        ''', set()),
    ('''def factory():
            runtime = _vnf_runtime
            def callback():
                runtime = _vnf_runtime
                runtime.local_alias = None
        ''', {'local_alias'}),
    ('''def factory():
            runtime = _vnf_runtime
            def callback():
                global runtime
                runtime.unrelated_global = None
        ''', set()),
    ('''
        runtime = _vnf_runtime
        def callback():
            global runtime
            runtime.module_alias = None
        ''', {'module_alias'}),
])
def test_lexical_runtime_provenance(source, expected):
    assert writes(source) == expected


@pytest.mark.parametrize('expression', [
    'tuple(_vnf_runtime for _vnf_runtime in ())',
    '[_vnf_runtime for _vnf_runtime in ()]',
    '{_vnf_runtime for _vnf_runtime in ()}',
    '{_vnf_runtime: None for _vnf_runtime in ()}',
    'lambda _vnf_runtime: _vnf_runtime',
])
def test_implicit_scope_does_not_hide_outer_direct_write(expression):
    assert writes('def f():\n    ' + expression +
                  '\n    _vnf_runtime.undeclared = None') == {'undeclared'}


def test_generator_target_does_not_hide_captured_outer_alias():
    assert writes('''
        def factory():
            runtime = _vnf_runtime
            def callback():
                tuple(runtime for runtime in ())
                runtime.undeclared = None
            return callback
    ''') == {'undeclared'}


def test_unsupported_walrus_binding_fails_closed():
    with pytest.raises(ValueError, match='Assignment expressions'):
        writes('def f():\n    [(runtime := _vnf_runtime) for item in ()]\n    runtime.x = None')


def test_undeclared_captured_write_still_fails_lifetime_equality():
    attrs = writes('''
        def factory():
            runtime = _vnf_runtime
            def callback():
                runtime.known = None
                runtime.new_undeclared_field = None
            return callback
    ''')
    with pytest.raises(AssertionError):
        assert attrs == {'known'}
    assert attrs == {'known', 'new_undeclared_field'}


def test_real_load_safe_factory_retains_declared_scope_write():
    from test_shim_static import parse_shim_python
    tree = parse_shim_python()
    factory = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == '_vnf_wrap_interact_rewind_hold')
    assert runtime_attribute_writes(ast.Module(body=[factory], type_ignores=[])) == {
        'rewind_interact_scope'}
