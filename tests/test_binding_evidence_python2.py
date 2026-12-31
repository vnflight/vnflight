"""Execute captured SDK contracts under actual Python 2, including keyword bytes."""
import ast
import json
import os
from pathlib import Path
import subprocess

import pytest

from test_shim_static import parse_shim_python
from python_runtime_helpers import python_script_command


def enforced_assertions(source):
    # The shipped SDK Python2 executable uses optimize=2 even with -E.
    # Preserve every assertion (including its side effects) as explicit code.
    class Enforce(ast.NodeTransformer):
        def visit_Assert(self, node):
            return ast.copy_location(ast.If(
                test=ast.UnaryOp(op=ast.Not(), operand=node.test),
                body=[ast.Raise(exc=ast.Call(func=ast.Name(id='AssertionError', ctx=ast.Load()),
                    args=[node.msg or ast.Constant(value='binding probe assertion failed')], keywords=[]), cause=None)],
                orelse=[]), node)
    tree = ast.fix_missing_locations(Enforce().visit(ast.parse(source)))
    return '# -*- coding: utf-8 -*-\n' + ast.unparse(tree)


def python2():
    executable = Path(os.environ.get('VNFLIGHT_PYTHON2',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'renpy-7.5.2-sdk/lib/py2-windows-x86_64/python.exe')))
    if not executable.is_file():
        pytest.skip('Set VNFLIGHT_PYTHON2 to run the actual Python 2 fixture gate')
    return executable


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2'])
def test_binding_evidence_in_real_python2(tmp_path, version):
    executable = python2()
    names = {'_vnf_capture_sdk_action_types', '_vnf_capture_sdk_recovery_functions', '_vnf_binding_type_name', '_vnf_action_binding_fields',
             '_vnf_binding_container_kind', '_vnf_binding_instance_dict', '_vnf_binding_reduce',
             '_vnf_binding_uses_sdk_dict_equality', '_vnf_binding_scalar_key',
             '_vnf_stored_field', '_vnf_dotted_owners', '_vnf_key_class_attr',
             '_vnf_unread_binding_value', '_vnf_capture_binding_value', '_vnf_capture_binding_header', '_vnf_capture_action_binding',
             '_vnf_is_lasting_callable', '_vnf_is_c_method', '_vnf_names_another_callable', '_vnf_names_another_value',
             '_vnf_binding_value_assessment', '_vnf_compare_action_binding_records',
             '_vnf_assess_action_binding', '_vnf_is_sequence', '_vnf_is_mapping', '_vnf_is_list'}
    source = '\n\n'.join(ast.unparse(node) for node in parse_shim_python().body
                         if isinstance(node, ast.FunctionDef) and node.name in names)
    fixture = json.loads((Path(__file__).parent / 'fixtures/engine_action_bindings.json').read_text(encoding='utf-8'))[version]
    recovery = json.loads((Path(__file__).parent / 'fixtures/engine_recovery_bindings.json').read_text(encoding='utf-8'))[version]
    payload = tmp_path / 'binding.json'
    payload.write_text(json.dumps({'source': source, 'fixture': fixture, 'recovery': recovery}), encoding='utf-8')
    runner = tmp_path / 'probe.py'
    runner.write_text(enforced_assertions(PY2_PROBE), encoding='utf-8')
    result = subprocess.run(python_script_command(executable, runner, payload), cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'binding cases passed:' in result.stdout
    assert 'assertion enforcement passed' in result.stdout


PY2_PROBE = r'''
from __future__ import unicode_literals, print_function
import functools
import json
import sys
import types
import collections

try:
    assert False, 'Assertions must survive SDK optimization'
except AssertionError:
    print('assertion enforcement passed')
else:
    raise RuntimeError('SDK stripped the test assertions')

class NS(object):
    def __init__(self, **kw): self.__dict__.update(kw)

payload = json.load(open(sys.argv[1], 'rb'))
engine = NS(object=NS(Object=object), restart_interaction=lambda: None,
            config=NS(fix_rollback_without_choice=False), game=NS(persistent=NS(_chosen={})))
env = dict(renpy=engine, functools=functools, config=NS(debug_equality=False),
           _type=type, PY2=True, Accessor=object, Manager=object, store=NS(),
           _ShowMenu__NoShowTransition=object())
for definition in payload['fixture']['definitions']:
    exec(compile(definition['source'], definition['path'], 'exec'), env)
engine.store = NS(**env)
engine.ui = NS(ChoiceReturn=env['ChoiceReturn'], ChoiceJump=env['ChoiceJump'])
shim = dict(renpy=engine, _vnf_types=types, _VNF_NATIVE_OBJECT_TYPE=object,
            _VNF_NATIVE_LIST_TYPE=list, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_SET_TYPE=set,
            _vnf_runtime=NS(), _VNF_CONTROL_EXCEPTIONS=())
exec(compile(payload['source'], '<actual-shim-binding>', 'exec'), shim)
runtime = shim['_vnf_runtime']; runtime.action_binding_types = shim['_vnf_capture_sdk_action_types']()
runtime.action_binding_recovery_functions = shim['_vnf_capture_sdk_recovery_functions']()
for name in ('Partial', 'Curry'):
    if name in env: runtime.action_binding_types[(False, id(env[name]))] = (env[name], name)
cap, assess = shim['_vnf_capture_action_binding'], shim['_vnf_assess_action_binding']
Function, Return, SetField = env['Function'], env['Return'], env['SetField']
def use(*args, **kwargs): pass
calls = []
class Item(object):
    def __init__(self, name): self.name = name
    def __eq__(self, other): calls.append('eq'); return False
    def __ne__(self, other): calls.append('ne'); return True
cases = [0]
def check(old, new, expected):
    actual = assess(cap(old), new)
    assert actual == expected, (actual, expected)
    cases[0] += 1
check(Function(use, item=1), Function(use, item=1), 'matched')
check(Function(use, item=1), Function(use, item=2), 'changed')
check(Function(use, ['Potion']), Function(use, ['Herb']), 'changed')
check(Function(use, ['Potion']), Function(use, ['Potion']), 'unverified')
check(Return(['buy', 1]), Return(['buy', 1]), 'matched')
check(Return({'item':'Potion'}), Return({'item':'Herb'}), 'changed')
check(Function(use, Item('Potion')), Function(use, Item('Herb')), 'changed')
check(Function(use, Item('Potion')), Function(use, Item('Potion')), 'unverified')
obj = NS()
check(SetField(obj, 'a', 1), SetField(obj, 'b', 1), 'changed')
obj = NS(selected=NS(used=False))
action = SetField(obj, 'selected.used', True)
record = cap(action)
assert assess(record, action) == 'matched'
obj.selected = NS(used=False)
assert assess(record, action) == ('changed' if hasattr(action, 'kind') else 'matched')
check(functools.partial(use, 'Potion'), functools.partial(use, 'Herb'), 'changed')
partial_item = 'Potion'
check(functools.partial(use, partial_item), functools.partial(use, partial_item), 'matched')
check(functools.partial(use, partial_item), functools.partial(use, partial_item, **{}), 'matched')
check(functools.partial(use), functools.partial(use, item=1), 'changed')
value = ['Potion']; old = Function(use, value); record = cap(old); value[0] = 'Herb'
assert assess(record, old) == 'changed'
def factory(item):
    def buy(): return item
    return buy
check(Function(factory('Potion')), Function(factory('Herb')), 'changed')
items, spare = [1], [1]
class OldStyle:
    def one(self): pass
    def two(self): pass
class NewStyle(object):
    def one(self): pass
    def two(self): pass
o, n = OldStyle(), NewStyle()
def other_use(*args, **kwargs): pass
for make, swap in ((lambda: items.append, lambda: items.remove), (lambda: items.append, lambda: spare.append),
                   (lambda: items.__len__, lambda: items.__iter__), (lambda: len, lambda: abs),
                   (lambda: use, lambda: other_use), (lambda: o.one, lambda: o.two), (lambda: n.one, lambda: n.two),
                   (lambda: OldStyle, lambda: NewStyle), (lambda: OldStyle.one, lambda: OldStyle.two),
                   (lambda: list.append, lambda: list.remove)):
    for hold in (lambda f: f, Function, lambda f: Function(functools.partial(f))):
        assert assess(cap(hold(make())), hold(make())) != 'changed', make()
        check(hold(make()), hold(swap()), 'changed')
    big = [[i] * 5 for i in range(150)]  # Reading stops before the callable.
    check(Function(use, big, make()), Function(use, big, make()), 'unverified')
    # As an argument, a new owner of the same method proves nothing.
    moved = make().__name__ == swap().__name__
    for args in ((), (big,)):
        check(Function(use, *(args + (make(),))), Function(use, *(args + (swap(),))), 'unverified' if moved else 'changed')
class Custom(env['Action'], env['DictEquality']):
    def __init__(self, item): self.item = item
check(Custom('Potion'), Custom('Herb'), 'changed')
check(Custom('Potion'), Custom('Potion'), 'unverified')
class Override(Custom):
    def __eq__(self, other): calls.append('eq'); return False
check(Override('Potion'), Override('Herb'), 'unverified')
obj = Item('Potion'); action = Function(use, obj); record = cap(action)
obj.hovered = True
assert assess(record, action) == 'unverified'
check(Return(dict((str(i), i) for i in range(300))),
      Return(dict((str(i), i) for i in range(300))), 'unverified')
check(Return(float('nan')), Return(float('nan')), 'matched')
check(Function(use, dict((str(i), i) for i in range(300)), 'Potion'),
      Function(use, dict((str(i), i) for i in range(300)), 'Herb'), 'changed')
class Meta(type):
    def __eq__(cls, other): calls.append('meta_eq'); return False
    def __hash__(cls): calls.append('meta_hash'); return type.__hash__(cls)
class Opaque(object):
    __metaclass__ = Meta
opaque = Opaque()
check(Function(use, opaque), Function(use, opaque), 'unverified')
check(Return(float('nan')), Return(1.0), 'changed')
check(Return({float('nan'): 'same'}), Return({float('nan'): 'same'}), 'matched')
check(Return({float('nan'): 1, float('nan'): 2}),
      Return({float('nan'): 1, float('nan'): 2}), 'unverified')
check(Return({True: 1}), Return({1: 1}), 'changed')
check(Return({b'item': 1}), Return({u'item': 1}), 'changed')
registry = runtime.action_binding_types
try:
    runtime.action_binding_types = {(False, id(Opaque)): (Opaque, 'Return')}
    assert shim['_vnf_binding_type_name'](Opaque) == 'Return'
    runtime.action_binding_types[(False, id(Opaque))] = (Opaque, 'Jump')
    assert shim['_vnf_binding_type_name'](Opaque) == 'Jump'
    runtime.action_binding_types = {}
    assert shim['_vnf_binding_type_name'](Opaque) is None
finally:
    runtime.action_binding_types = registry
Point = collections.namedtuple('Point', 'item count')
check(Function(use, Point('Potion', 1)), Function(use, Point('Herb', 1)), 'changed')
check(Function(use, Point('Potion', 1)), Function(use, Point('Potion', 1)), 'unverified')
world = [[i, i, i, i] for i in range(130)]
check(Function(use, world, 'Potion'), Function(use, world, 'Herb'), 'changed')
check(Function(use, world, 'Potion'), Function(use, world, 'Potion'), 'unverified')
check(Function(use, world, item='Potion'), Function(use, world, item='Herb'), 'changed')
for name in ('Jump', 'Hide', 'SetVariable', 'Call', 'Confirm'):
    if name not in env:
        continue
    def late(value):
        if name == 'SetVariable': return env[name](value, 1)
        if name == 'Confirm': return env[name]('Continue?', env['Jump'](value))
        return env[name](value)
    check([Function(use, world), late('a')], [Function(use, world), late('b')], 'changed')
    check([Function(use, world), late('a')], [Function(use, world), late('a')], 'unverified')
def other_use(*args, **kwargs): pass
for name in ('Function', 'Partial', 'Curry'):
    if name not in env: continue
    wrapper = env[name]
    check([Function(use, world), wrapper(use, 'a')],
          [Function(use, world), wrapper(use, 'b')], 'changed')
    check([Function(use, world), wrapper(use, item='a')],
          [Function(use, world), wrapper(use, item='b')], 'changed')
    check([Function(use, world), wrapper(use, 'a')],
          [Function(use, world), wrapper(other_use, 'a')], 'changed')
    check([Function(use, world), wrapper(use, 'a')],
          [Function(use, world), wrapper(use, 'a')], 'unverified')
class OpaqueTuple(tuple):
    def __iter__(self): calls.append('iter'); raise AssertionError()
    def __len__(self): calls.append('len'); raise AssertionError()
    def __getitem__(self, key): calls.append('getitem'); raise AssertionError()
    def __eq__(self, other): calls.append('eq'); raise AssertionError()
check(Return(OpaqueTuple(('Potion', 1))), Return(OpaqueTuple(('Herb', 1))), 'changed')
check(Return(OpaqueTuple(('Potion', 1))), Return(OpaqueTuple(('Potion', 1))), 'unverified')
check(env['FileLoad']('checkpoint', confirm=False, page='private'),
      env['FileLoad']('checkpoint', confirm=False, page='private'), 'matched')
check(env['FileLoad']('checkpoint', confirm=False, page='private'),
      env['FileLoad']('other', confirm=False, page='private'), 'changed')
recovery_env = dict(Action=env['Action'], renpy=engine)
for definition in payload['recovery']:
    exec(compile(definition['source'], definition['path'], 'exec'), recovery_env)
engine.display = NS(error=NS(rollback_action=recovery_env['rollback_action']))
engine.exports = NS(utter_restart=recovery_env['utter_restart'])
engine.store._m1__errorhandling__ErrorQuit = recovery_env['__ErrorQuit']
runtime.action_binding_types = shim['_vnf_capture_sdk_action_types']()
runtime.action_binding_recovery_functions = shim['_vnf_capture_sdk_recovery_functions']()
check(recovery_env['rollback_action'], recovery_env['rollback_action'], 'matched')
check(recovery_env['utter_restart'], recovery_env['utter_restart'], 'matched')
check(recovery_env['__ErrorQuit'](), recovery_env['__ErrorQuit'](), 'matched')
retained = recovery_env['rollback_action']; record = cap(retained)
retained.func_code = (lambda: None).func_code
assert assess(record, retained) == 'changed'
assert assess(cap(retained), retained) == 'unverified'
assert calls == [], calls
print('binding cases passed:', cases[0])
'''


def test_a_countdown_in_an_old_style_class_is_read_in_real_python2(tmp_path):
    executable = python2()
    names = {'_vnf_key_class_attr', '_vnf_code_reads', '_vnf_code_class', '_vnf_code_class_attr', '_vnf_function_may_end'}
    source = '\n\n'.join(ast.unparse(node) for node in parse_shim_python().body
                         if isinstance(node, ast.FunctionDef) and node.name in names)
    payload = tmp_path / 'countdown.json'
    payload.write_text(json.dumps(source), encoding='utf-8')
    runner = tmp_path / 'probe.py'
    runner.write_text(enforced_assertions(PY2_COUNTDOWNS), encoding='utf-8')
    result = subprocess.run(python_script_command(executable, runner, payload), cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'countdowns passed: 7' in result.stdout


PY2_COUNTDOWNS = r'''
from __future__ import print_function
import json
import sys
import types
class NS(object): pass
shim = dict(_vnf_types=types, _vnf_runtime=NS(), _vnf_bi_type=type, _vnf_bi_id=id, _vnf_bi_any=any,
            _VNF_NATIVE_DICT_TYPE=dict)
exec(compile(json.load(open(sys.argv[1], 'rb')), '<shim>', 'exec'), shim)
class Puzzle:
    def tick(self): self.lose()
    def lose(self): pass
    def __getattr__(self, name): raise SystemError('a game hook ran for ' + name)
class Oven(Puzzle):
    def lose(self): renpy.jump('lost')
class Modern(Puzzle, object):
    def lose(self): renpy.jump('lost')
oven, puzzle = Oven(), Puzzle()
def through_an_object(): oven.tick()
def imported():
    import renpy
    renpy.jump('lost')
def redraw(): renpy.restart_interaction()
cases = [(oven.tick, True), (puzzle.tick, False), (Modern().tick, True), (through_an_object, True),
         (imported, True), (redraw, False), (oven, False)]
for function, ends in cases:
    assert shim['_vnf_function_may_end'](function) is ends, function
print('countdowns passed:', len(cases))
'''


def test_the_auto_forward_field_is_read_in_either_text_type_in_real_python2(tmp_path):
    # Ren'Py compiles the shim with unicode_literals: a plain "" there is
    # unicode, while an engine action may name its field in bytes.
    source = ast.unparse(next(node for node in parse_shim_python().body
                              if isinstance(node, ast.FunctionDef) and node.name == '_vnf_fact_moves_story'))
    runner = tmp_path / 'probe.py'
    runner.write_text('import __future__\nSOURCE = ' + ascii(source) + PY2_MOVES_STORY, encoding='utf-8')
    result = subprocess.run(python_script_command(python2(), runner), cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.split() == ['True', 'True', 'False', 'False'] * 2


PY2_MOVES_STORY = """
class Holder(object): pass
class Field(str):
    def __eq__(self, other): raise RuntimeError("the game's comparison ran")
prefs = Holder()
for flag in (0, __future__.unicode_literals.compiler_flag):
    renpy = Holder(); renpy.store = Holder(); renpy.store._preferences = prefs
    space = dict(renpy=renpy, _vnf_bi_type=type, _vnf_binding_instance_dict=vars)
    exec(compile(SOURCE, "shim", "exec", flag, True), space)
    for field in (b"afm_enable", u"afm_enable", Field("afm_enable"), u"skip_unseen"):
        part = Holder(); part.object, part.field = prefs, field
        print(space["_vnf_fact_moves_story"](dict(native="SetField", part=part)))
"""
