"""Malformed mod receipts must not reach the legacy SDK's unsafe JSON decoder."""
import ast
import json
import os
from pathlib import Path
import subprocess

import pytest

from test_binding_evidence_python2 import enforced_assertions
from test_shim_static import parse_shim_python
from python_runtime_helpers import _ALIAS_BOOTSTRAP


def test_producer_json_boundary_in_actual_sdk_python2(tmp_path):
    executable = Path(os.environ.get('VNFLIGHT_PYTHON2',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'renpy-7.5.2-sdk/lib/py2-windows-x86_64/python.exe')))
    if not executable.is_file():
        pytest.skip('Set VNFLIGHT_PYTHON2 for the actual Python 2 JSON boundary check')
    module = parse_shim_python()
    names = {'_vnf_validate_json_strings', '_vnf_validate_wire_json', '_vnf_repair_wire_surrogates', '_vnf_is_mapping', '_vnf_is_list',
             '_vnf_is_sequence', '_vnf_receipt', '_vnf_encode_wire', '_vnf_text', '_vnf_stringify'}
    functions = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
    client = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == 'VNFBridgeClient')
    functions.append(next(node for node in client.body if isinstance(node, ast.FunctionDef) and node.name == '_prepare_event'))
    payload = tmp_path / 'producer.json'
    payload.write_text(json.dumps('\n\n'.join(ast.unparse(node) for node in functions)), encoding='utf-8')
    runner = tmp_path / 'probe.py'
    runner.write_text(enforced_assertions(PY2_PROBE), encoding='utf-8')
    stdlib = executable.parent.parent / 'pythonlib2.7'
    command = ([str(executable), '-E', '-OO', '-S', '-c',
        'import sys; sys.path[:0] = sys.argv[1:3]; p=sys.argv[3]; sys.argv=sys.argv[3:]; '
        + _ALIAS_BOOTSTRAP + 'execfile(p)',
        str(stdlib), str(executable.parent / 'Lib'), str(runner), str(payload)]
        if stdlib.is_dir() else [str(executable), '-E', '-c',
            'import sys; p=sys.argv[1]; sys.argv=sys.argv[1:]; ' + _ALIAS_BOOTSTRAP + 'execfile(p)',
            str(runner), str(payload)])
    result = subprocess.run(command, cwd=tmp_path,
                            text=True, encoding='utf-8', capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '24 JSON boundary cases passed' in result.stdout


PY2_PROBE = r'''
from __future__ import unicode_literals, print_function
import json
import sys
class NS(object):
    def __init__(self, **kwargs): self.__dict__.update(kwargs)
_vnf_json_module = json
_VNF_NATIVE_DICT_TYPE, _VNF_NATIVE_LIST_TYPE = dict, list
_vnf_runtime = NS(timeline_serial=1)
remembered = []
def _vnf_remember_command_result(nonce, event): remembered.append(event)
with open(sys.argv[1], 'rb') as stream:
    exec(compile(json.load(stream), '<production shim>', 'exec'), globals())
import threading
client = NS(_outbox_condition=threading.Condition(), _dedup_event=lambda event: event)
cycle = []
cycle.append(cycle)
try:
    ESCAPES = (u'' + b'\xff') == u'\udcff'
except UnicodeError:
    ESCAPES = False
class BadFloat(float):
    def __format__(self, spec): return u'\ud800'
cases = [('ascii', 'abc', True), ('unicode', u'\u0111\u00e0l\u1ea1t', True),
    ('astral', u'\U0001f600', True), ('utf8bytes', u'\u0111'.encode('utf-8'), True),
    # Ren'Py 7.4+ Python 2 decodes bytes with surrogateescape, so invalid
    # bytes become a repaired lone surrogate there; 6.99 still refuses them.
    ('bad-byte', b'\xff', ESCAPES), ('bad-byte-key', {b'\xff': 'v'}, ESCAPES),
    ('tuple-key', {(1, 2): 'v'}, False), ('nan', float('nan'), True), ('cycle', cycle, False),
    ('set', set(['sword']), True), ('object', NS(), True), ('infinity', float('inf'), True),
    # Lone surrogates are repaired to U+FFFD on the wire.
    ('high-surrogate', u'\ud800', True), ('low-surrogate', u'\udcff', True),
    ('surrogate-key', {u'\ud800': 'v'}, True), ('nested-bad', {'a': [{'b': u'\ud800'}]}, True),
    ('nonfinite-custom-text', BadFloat('nan'), True),
    ('escaped-surrogate-text', u'\\ud800', True),
    ('escaped-pair-text', u'\\ud800\\udc00', True),
    ('double-high', u'\ud800\ud800', True),
    ('separated-pair', u'\ud800!\udc00', True),
    ('pair-key', {u'\U0001f600': 'valid'}, True),
    ('nan-key', {float('nan'): 'text-key'}, True),
    ('infinity-key', {float('inf'): 'text-key'}, True)]
for name, value, expected in cases:
    result = _prepare_event(client, dict(type='command_result', command='owned-mod',
                                        nonce='same', success=True, value=value))
    assert result['success'] is expected, name
    assert result['nonce'] == 'same' and result['command'] == 'owned-mod', name
    assert expected or result.get('reason') == 'unserializable_payload', name
    assert remembered[-1] == result, name
print('24 JSON boundary cases passed')
'''
