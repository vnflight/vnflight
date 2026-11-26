"""Construct the shim's rewind action using actual SDK inheritance and signatures."""
import ast
import subprocess
from types import SimpleNamespace as NS

import pytest

from python_runtime_helpers import sdk_directory, sdk_python, python_script_command
from test_shim_static import function_node, parse_shim_python


def class_source(path, name):
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(('class ' + name + '(', 'class ' + name + ':')):
            indent = len(line) - len(stripped)
            selected = [stripped]
            for following in lines[index + 1:]:
                if following.strip() and len(following) - len(following.lstrip()) <= indent:
                    break
                selected.append(following[indent:])
            return '\n'.join(selected)
    raise AssertionError('Missing SDK class: ' + name)


def sdk_sources(version):
    root = sdk_directory(version) / 'renpy'
    if not root.is_dir():
        import os
        if os.environ.get('VNFLIGHT_SDK_ROOT'):
            pytest.fail('Configured SDK is missing: ' + str(root))
        pytest.skip('SDK integration fixture is not installed: ' + str(root))
    return [class_source(root / path, name) for path, name in (
        ('object.py', 'Object'), ('ui.py', 'Action'),
        ('common/00library.rpy', 'DictEquality'), ('common/00action_other.rpy', 'Rollback'))]


@pytest.mark.parametrize('version', ['6.99.4', '7.4.11', '7.5.2', '8.0.3', '8.2.3', '8.5.2'])
def test_shim_constructs_sdk_rollback_without_changing_modern_force(version):
    definitions = sdk_sources(version)
    queued, errors = [], []
    ns = dict(renpy=NS(object=NS()), __name__='owned_sdk_contract')
    exec(definitions[0], ns)
    ns['renpy'].object.Object = ns['Object']
    for source in definitions[1:]:
        exec(source, ns)
    ns.update(_vnf_is_renpy6=version.startswith('6.'),
              _vnf_rewind_refusal_reason=lambda: None,
              _vnf_queue_native_command=lambda *args, **kwargs: queued.append((args, kwargs)),
              _vnf_client=NS(push_event=errors.append), _vnf_receipt=lambda **kw: kw,
              _vnf_text=str, _vnf_runtime=NS())
    for name in ('_vnf_rewind_without_force', '_vnf_cmd_rewind', '_vnf_command_phase'):
        exec(ast.unparse(function_node(parse_shim_python(), name)), ns)
    ns['_vnf_cmd_rewind']('rewind', {'nonce': 'once'})
    assert not errors and len(queued) == 1
    action = queued[0][0][2]
    assert action is ns['_vnf_rewind_without_force'] if version.startswith('6.') else type(action) is ns['Rollback']
    calls = []
    ns['renpy'].rollback = lambda *args, **kwargs: calls.append((args, kwargs))
    action()
    assert calls == [((), {'force': False})]


def test_sdk6_shim_constructor_under_its_own_python(tmp_path):
    definitions = sdk_sources('6.99.4')
    script = tmp_path / 'sdk6_rewind.py'
    script.write_text('# -*- coding: utf-8 -*-\n'
        'class Box(object):\n    pass\nrenpy = Box()\nrenpy.object = Box()\n'
        + definitions[0] + '\nrenpy.object.Object = Object\n'
        + '\n'.join(definitions[1:]) + '\n'
        + ast.unparse(function_node(parse_shim_python(), '_vnf_rewind_without_force')) + '\n'
        + ast.unparse(function_node(parse_shim_python(), '_vnf_cmd_rewind')) + '\n'
        + ast.unparse(function_node(parse_shim_python(), '_vnf_command_phase')) + '\n'
        + '''
_vnf_is_renpy6 = True
_vnf_runtime = Box()
_vnf_rewind_refusal_reason = lambda: None
queued = []
_vnf_queue_native_command = lambda *args, **kw: queued.append(args)
_vnf_client = Box()
def failed(row):
    raise AssertionError(row)
_vnf_client.push_event = failed
_vnf_receipt = lambda **kw: kw
_vnf_text = unicode
_vnf_cmd_rewind('rewind', {'nonce': 'once'})
if len(queued) != 1 or queued[0][2] is not _vnf_rewind_without_force:
    raise AssertionError('Native rewind action was not queued')
print('SDK6 rewind queued')
''', encoding='utf-8')
    result = subprocess.run(python_script_command(sdk_python('6.99.4'), script),
        capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'SDK6 rewind queued' in result.stdout


@pytest.mark.parametrize('version', ['6.99.4', '6.99.12.4.2187'])
@pytest.mark.parametrize('disabled', ['store', 'context', 'config'])
def test_sdk6_rewind_rechecks_permissions_when_the_queued_action_executes(version, disabled):
    from test_shim_static import load_shim_functions
    if version == '6.99.4':
        root = sdk_directory(version)
    else:
        root = sdk_directory('6.99.4').parent / '.vnflight/runtime-engines' / ('renpy-' + version)
    source = root / 'renpy/exports.py'
    if not source.is_file():
        pytest.skip('SDK engine source not installed: ' + str(source))
    text = source.read_text(encoding='utf-8-sig')
    start = text.index('def rollback(')
    end = text.index('\ndef ', start + 1)
    calls = []
    context = NS(rollback=True)
    engine = NS(store=NS(_rollback=True), config=NS(rollback_enabled=True, skipping=None),
        game=NS(contexts=[context], context=lambda: context,
                log=NS(complete=lambda: None, rollback=lambda *a, **kw: calls.append((a, kw)))))
    engine_ns = {'renpy': engine}
    exec(text[start:end], engine_ns)
    engine.rollback = engine_ns['rollback']
    queued = []
    ns = load_shim_functions('_vnf_rewind_without_force', '_vnf_cmd_rewind', namespace={
        'renpy': engine, '_vnf_is_renpy6': True,
        '_vnf_rewind_refusal_reason': lambda: None,
        '_vnf_text': str, '_vnf_receipt': lambda **kw: kw,
        '_vnf_client': NS(push_event=lambda row: pytest.fail(str(row)))})
    ns['_vnf_rewind_refusal_reason'] = lambda: None
    ns['_vnf_queue_native_command'] = lambda name, args, action, **kw: queued.append(action)
    ns['_vnf_cmd_rewind']('rewind', {'nonce': 'owned'})
    assert len(queued) == 1
    owner, field = {'store': (engine.store, '_rollback'), 'context': (context, 'rollback'),
                    'config': (engine.config, 'rollback_enabled')}[disabled]
    setattr(owner, field, False)
    queued[0]()
    assert calls == []
    setattr(owner, field, True)
    queued[0]()
    assert len(calls) == 1 and calls[0][1]['force'] is False
