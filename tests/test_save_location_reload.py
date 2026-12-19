"""Retained engine save hook across the real legacy cleared-store boundary."""
import ast
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_shim_static import parse_shim_python


def install(renpy, enabled=True):
    """Execute the actual definitions and complete save-hook installation."""
    tree = parse_shim_python()
    public = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                  and n.name == '_VNFPublicCallable')
    start = next(i for i, n in enumerate(tree.body) if isinstance(n, ast.Assign)
                 and ast.unparse(n.targets[0]) == '_vnf_runtime._vnf_original_savedir')
    end = next(i for i in range(start, len(tree.body))
               if isinstance(tree.body[i], ast.Assign)
               and ast.unparse(tree.body[i].targets[0]) == 'renpy.savelocation.init')
    ns = {'renpy': renpy, '_VNF_NATIVE_OBJECT_TYPE': object,
          '_vnf_runtime': SimpleNamespace(), 'vnf_player': SimpleNamespace(enabled=enabled)}
    exec(compile(ast.Module(body=[public] + tree.body[start:end + 1], type_ignores=[]),
                 '<actual-save-hook>', 'exec'), ns)
    return ns


def engine():
    calls = []
    class Location:
        def __init__(self):
            self.paths = []
        def add(self, path):
            self.paths.append(path)
        def scan(self):
            calls.append(('scan', list(self.paths)))
    class Thread:
        def __init__(self, target):
            self.target = target
        def start(self):
            calls.append('start')
    renpy = SimpleNamespace(config=SimpleNamespace(savedir='private', gamedir='owned'),
        loadsave=SimpleNamespace(clear_cache=lambda: calls.append('clear')),
        mobile=False, macapp=False, emscripten=False,
        python=SimpleNamespace(py_eval=lambda name: name))
    fixture = json.loads((Path(__file__).parent / 'fixtures/engine_legacy_save_init.json').read_text())
    source = fixture['source']
    assert hashlib.sha256(source.encode()).hexdigest() == fixture['source_sha256']
    ns = dict(renpy=renpy, os=os, MultiLocation=Location, FileLocation=lambda path: path,
              threading=SimpleNamespace(Thread=Thread), run_scan_thread=lambda: None)
    exec(compile(source, '<actual-sdk6-savelocation.init>', 'exec'), ns)
    renpy.savelocation = SimpleNamespace(**ns, quit=lambda: calls.append('quit'))
    return renpy, calls


@pytest.mark.parametrize('enabled', [False, True])
def test_actual_sdk_init_retained_across_cleared_globals_and_new_init(enabled):
    renpy, calls = engine()
    original = renpy.savelocation.init
    ns = install(renpy, enabled)
    retained = renpy.savelocation.init
    assert retained._vnf_original_init is original
    assert retained.__reduce__() == (renpy.python.py_eval, ('renpy.savelocation.init',))
    # Active unredirected init still has the complete native search policy.
    retained()
    assert renpy.loadsave.location.paths == ['private', os.path.join('owned', 'saves')]
    # Disabled agent features do not disable save isolation.
    ns['_vnf_runtime']._vnf_original_savedir = 'original'
    ns['_vnf_runtime'].private_savedir = 'private'  # As _vnf_apply_save_slot records it.
    calls.clear()
    retained()
    assert renpy.loadsave.location.paths == ['private']
    assert calls == ['quit', ('scan', ['private']), 'clear', 'start']
    # R6 invokes the engine-retained public callable before game init reruns.
    ns.clear()
    retained()
    assert renpy.loadsave.location.paths == ['private', os.path.join('owned', 'saves')]
    successor = install(renpy, enabled)
    assert renpy.savelocation.init._vnf_original_init is original
    successor['_vnf_runtime']._vnf_original_savedir = 'original'
    successor['_vnf_runtime'].private_savedir = 'private'  # As _vnf_apply_save_slot records it.
    renpy.savelocation.init()
    assert renpy.loadsave.location.paths == ['private']
    successor.clear()
    renpy.savelocation.init()
    assert renpy.loadsave.location.paths == ['private', os.path.join('owned', 'saves')]


@pytest.mark.parametrize('raises', [False, True])
def test_cleared_public_wrapper_preserves_native_arguments_result_and_control_exception(raises):
    renpy, _ = engine()
    calls, result = [], object()
    class Control(BaseException):
        pass
    failure = Control()
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        if raises:
            raise failure
        return result
    renpy.savelocation.init = original
    ns = install(renpy)
    retained = renpy.savelocation.init
    ns.clear()
    if raises:
        with pytest.raises(Control) as exc:
            retained(result, marker=result)
        assert exc.value is failure
    else:
        assert retained(result, marker=result) is result
    assert calls == [((result,), {'marker': result})]


def test_active_isolated_failure_is_not_retried_as_native_init():
    renpy, calls = engine()
    ns = install(renpy)
    ns['_vnf_runtime']._vnf_original_savedir = 'original'
    ns['_vnf_runtime'].private_savedir = 'private'  # As _vnf_apply_save_slot records it.
    def fail():
        calls.append('failed-quit')
        raise RuntimeError('scanner failed')
    renpy.savelocation.quit = fail
    with pytest.raises(RuntimeError, match='scanner failed'):
        renpy.savelocation.init()
    assert calls == ['failed-quit']
