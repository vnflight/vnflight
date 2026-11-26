"""Native interaction cleanup survives SDK6's store-clear-before-unwind order."""
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap

import pytest
from python_runtime_helpers import python_script_command


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('runtime', ['current_python', 'python2'])
def test_actual_interact_cleanup_preserves_load_exception_after_store_clear(runtime, tmp_path):
    executable = sys.executable if runtime == 'current_python' else os.environ.get('VNFLIGHT_TEST_PYTHON2')
    if executable is None:
        pytest.skip('VNFLIGHT_TEST_PYTHON2 not configured; current Python remains covered')
    python = Path(executable)
    assert python.is_file(), 'Configured test interpreter does not exist: ' + str(python)
    expected_major = sys.version_info[0] if runtime == 'current_python' else 2
    runtime_guard = 'import sys\nassert sys.version_info[0] == %d, sys.version\n' % expected_major
    source = (ROOT / 'vnflight.rpy').read_text(encoding='utf-8-sig')
    definitions = []
    for name in ('_vnf_engine_entry', '_vnf_wrap_engine_call', '_vnf_abandon_rewind_hold', '_vnf_wrap_interact_rewind_hold'):
        match = re.search(r'^    def ' + name + r'\(.*?(?=^    (?:def |_[a-zA-Z]))', source, re.M | re.S)
        assert match is not None
        definitions.append(textwrap.dedent(match.group(0)))
    harness = r'''
import json
class NS(object):
    def __init__(self, **values): self.__dict__.update(values)
class LoadRestart(BaseException): pass
results = []
for case in ('no_hold', 'same_hold', 'new_hold', 'new_scope', 'rebound_runtime'):
    context, previous, calls = object(), object(), []
    hold = None if case == 'no_hold' else dict(context=context, claimed=False)
    newer_hold = dict(context=context, claimed=True)
    newer_scope = object()
    runtime = NS(rewind_hold=hold, rewind_interact_scope=previous)
    replacement = NS(rewind_hold=dict(claimed=True), rewind_interact_scope=object())
    thrown = LoadRestart(case)
    ns = {'_vnf_runtime': runtime, '_VNF_NATIVE_DICT_TYPE':dict,
        '_VNF_CONTROL_EXCEPTIONS':(LoadRestart,),
        '_vnf_current_menu_context':[None],
        '_vnf_autoskip':NS(resolve_menu=None),
        'renpy':NS(game=NS(context=lambda:context)),
        '_VNFPublicCallable':lambda callback, *args:callback,
        '_vnf_reassert_engine_callbacks':lambda:None,
        '_vnf_observe_rollback_resume':lambda:None}
    def claim():
        runtime.rewind_interact_scope['hold'] = hold
        if hold is not None: hold['claimed'] = True
    ns['_vnf_claim_interact_rewind_hold'] = claim
    eval(compile(DEFINITIONS, '<actual shim>', 'exec'), ns)
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        assert runtime.rewind_interact_scope['context'] is context
        if case == 'new_hold': runtime.rewind_hold = newer_hold
        if case == 'new_scope': runtime.rewind_interact_scope = newer_scope
        # An old Python frame survives the engine clearing its globals dict.
        builtins = ns['__builtins__']
        ns.clear()
        ns['__builtins__'] = builtins
        if case == 'rebound_runtime': ns['_vnf_runtime'] = replacement
        raise thrown
    wrapped = ns['_vnf_wrap_interact_rewind_hold'](original)
    caught = None
    try: wrapped(type='screen')
    except BaseException as error: caught = error
    assert caught is thrown, (case, caught)
    assert calls == [((), {'type':'screen'})]
    assert runtime.rewind_interact_scope is (newer_scope if case == 'new_scope' else previous)
    if case == 'new_hold':
        assert runtime.rewind_hold is newer_hold and newer_hold['claimed'] is True
        assert hold['claimed'] is True
    elif hold is not None:
        assert runtime.rewind_hold is hold and hold['claimed'] is False
    assert replacement.rewind_hold['claimed'] is True
    results.append(case)
print(json.dumps(results))
'''
    script = tmp_path / 'interact_store_clear.py'
    source = runtime_guard + 'DEFINITIONS = ' + repr('\n'.join(definitions)) + '\n' + textwrap.dedent(harness)
    # SDK Python always runs optimized; keep the assertions active there too.
    class EnforceAssertions(ast.NodeTransformer):
        def visit_Assert(self, node):
            return ast.copy_location(ast.If(
                test=ast.UnaryOp(op=ast.Not(), operand=node.test),
                body=[ast.Raise(exc=ast.Call(func=ast.Name(id='AssertionError', ctx=ast.Load()),
                    args=[node.msg or ast.Constant(value='load unwind assertion failed')],
                    keywords=[]), cause=None)], orelse=[]), node)
    enforced = ast.fix_missing_locations(EnforceAssertions().visit(ast.parse(source)))
    script.write_text(ast.unparse(enforced), encoding='utf-8')
    result = subprocess.run(python_script_command(python, script), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == ['no_hold', 'same_hold', 'new_hold', 'new_scope', 'rebound_runtime']
