"""Execute the production wrapper under both real Python exception runtimes."""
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

from sdk_drag_native import engine_drag


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('runtime', ['current_python', 'python2'])
def test_native_exception_consumption_preserves_propagation_and_exact_finish(runtime, tmp_path):
    executable = sys.executable if runtime == 'current_python' else os.environ.get('VNFLIGHT_TEST_PYTHON2')
    if executable is None:
        pytest.skip('VNFLIGHT_TEST_PYTHON2 not configured; current Python remains covered')
    python = Path(executable)
    assert python.is_file(), 'Configured test interpreter does not exist: ' + str(python)
    expected_major = sys.version_info[0] if runtime == 'current_python' else 2
    runtime_guard = 'import sys\nassert sys.version_info[0] == %d, sys.version\n' % expected_major
    shim = (ROOT / 'vnflight.rpy').read_text(encoding='utf-8-sig')
    match = re.search(r'^    def _vnf_drag_native_event\(.*?(?=^    def )', shim, re.M | re.S)
    helper = re.search(r'^    def _vnf_agent_callback\(.*?(?=^    def )', shim, re.M | re.S)
    wrapper = textwrap.dedent(helper.group(0)) + textwrap.dedent(match.group(0))
    for name in ('_vnf_native_control_transfer', '_vnf_native_exit', '_vnf_native_exit_ran'):
        node = re.search(r'^    def ' + name + r'\(.*?(?=^    (?:def |#))', shim, re.M | re.S)
        wrapper += textwrap.dedent(node.group(0))
    fixture = engine_drag('752')
    classes = [fixture[name]['source'] for name in ('IgnoreEvent', 'JumpException', 'CallException')]
    harness = r'''
import json
import sys
class NS(object):
    def __init__(self, **values): self.__dict__.update(values)
_vnf_sys_mod = sys
_VNF_NATIVE_LIST_TYPE = list
class _VNFExternalLinkReturned(Exception): pass
_VNF_CONTROL_EXCEPTIONS = (JumpException, CallException)
_vnf_EndInteraction = JumpException
_VNF_LOAD_SUCCESS_EXCEPTIONS = ()
_VNF_INTERRUPTED_EXITS = ('KeyboardInterrupt', 'ParseErrorException')
_vnf_bi_type = type
class RollbackException(BaseException): pass
results = []
cases = ('down_ignore', 'up_ignore', 'up_jump', 'up_call',
         'up_rollback', 'up_error', 'down_error', 'up_normal_inside_outer_except')
for case in cases:
    source = NS(x=100, y=100)
    event = NS(type=1 if case.startswith('down_') else 3)
    grab = [None if event.type == 1 else source]
    calls, finishes = [], []
    operation = dict(source=source, pending={}, pressed=event.type == 3,
        moved=False, released=False, terminal=False, initial_position=(100,100))
    if case.endswith('ignore'): thrown = IgnoreEvent()
    elif case == 'up_rollback': thrown = RollbackException()
    elif case == 'up_jump': thrown = JumpException('owned_label')
    elif case == 'up_call': thrown = CallException('owned_label', (), {})
    elif case.endswith('error'): thrown = ValueError('owned callback failure')
    else: thrown = None
    def native(widget, delivered, x, y, st):
        calls.append(delivered)
        grab[0] = source if delivered.type == 1 else None
        if thrown is not None: raise thrown
        return False
    def finish(op, reason=None, retained=True):
        assert op is operation and not op['terminal']
        finishes.append((reason, retained))
        op['terminal'] = True
    _vnf_runtime = NS(drag_operation=operation, drag_originals={'drag_event':native},
        drag_pygame=NS(MOUSEBUTTONDOWN=1, MOUSEMOTION=2, MOUSEBUTTONUP=3))
    renpy = NS(display=NS(core=NS(IgnoreEvent=IgnoreEvent), focus=NS(get_grab=lambda:grab[0])))
    _vnf_drag_event_current = lambda ev, op: ev is event and op is operation
    _vnf_drag_finish = finish
    caught = None
    result = None
    try:
        if thrown is None:
            try: raise RuntimeError('unrelated caller exception')
            except RuntimeError:
                result = _vnf_drag_native_event(source, event, 0, 0, 0)
        else:
            result = _vnf_drag_native_event(source, event, 0, 0, 0)
    except BaseException as error:
        caught = error
    assert caught is thrown, (case, caught, thrown)
    assert calls == [event] and operation['pending']['acknowledged'] is True
    assert operation['dispatching'] is False
    if event.type == 1:
        assert operation['pressed'] is True and operation['released'] is False
    else:
        assert operation['released'] is True and grab[0] is None
    expected = ([] if case == 'down_ignore' else
        [('drag_native_exception', False)] if case == 'down_error' else
        [('drag_control_flow', False)] if case in ('up_jump','up_call','up_rollback') else
        [('drag_callback_exception', False)] if case == 'up_error' else [(None, True)])
    assert finishes == expected, (case, finishes, expected)
    if thrown is None: assert result is False
    results.append(case)
print(json.dumps(results))
'''
    script = tmp_path / 'native_wrapper_probe.py'
    # SDK Python starts with optimize=2, even with -E. Preserve every proof
    # (and any operation inside it) instead of silently stripping assertions.
    class EnforceAssertions(ast.NodeTransformer):
        def visit_Assert(self, node):
            return ast.copy_location(ast.If(test=ast.UnaryOp(op=ast.Not(), operand=node.test),
                body=[ast.Raise(exc=ast.Call(func=ast.Name(id='AssertionError', ctx=ast.Load()),
                    args=[node.msg or ast.Constant(value='native wrapper assertion failed')],
                    keywords=[]), cause=None)], orelse=[]), node)
    source = runtime_guard + '\n'.join(classes) + '\n' + wrapper + '\n' + textwrap.dedent(harness)
    enforced = ast.fix_missing_locations(EnforceAssertions().visit(ast.parse(source)))
    script.write_text(ast.unparse(enforced), encoding='utf-8')
    completed = subprocess.run(python_script_command(python, script), capture_output=True, text=True, timeout=15)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert json.loads(completed.stdout) == ['down_ignore', 'up_ignore', 'up_jump', 'up_call',
        'up_rollback', 'up_error', 'down_error', 'up_normal_inside_outer_except']
