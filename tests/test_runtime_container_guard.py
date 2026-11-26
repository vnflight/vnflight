import ast
import json
import os
from pathlib import Path

import pytest

from runtime_container_guard import runtime_container_violations
from test_shim_static import parse_rpy_python


@pytest.mark.parametrize('source', [
    '_vnf_runtime.entries = []',
    '_VNF_BOX = {}',
    '_vnf_box = [x for x in values]',
    '_vnf_box = {x: x for x in values}',
    '_vnf_box = sorted(values)',
    'def callback():\n    self.entries = []',
    'def callback():\n    entry = dict(done=False)\n    _vnf_runtime.entries.append(entry)',
    'def callback():\n    entries = []\n    alias = entries\n    self.entries = alias',
    'def callback():\n    _vnf_scan_queue[0] = []',
    '_vnf_scan_queue = _VNF_NATIVE_LIST_TYPE([[]])',
    '_vnf_box = _VNF_NATIVE_DICT_TYPE(items=[])',
    '_vnf_box = ([],)',
    'def callback():\n    child = []\n    rows = [child]\n    self.rows = _VNF_NATIVE_LIST_TYPE(rows)',
    'def callback():\n    global _vnf_box\n    _vnf_box = []',
    'def callback():\n    ctx = _vnf_box[0]\n    ctx["rows"] = []',
    'def callback():\n    if condition:\n        rows = []\n    else:\n        rows = _VNF_NATIVE_LIST_TYPE()\n    self.rows = rows',
])
def test_guard_catches_runtime_storage_boundaries(source):
    assert runtime_container_violations(ast.parse(source))


@pytest.mark.parametrize('source', [
    'def callback():\n    rows = []\n    rows.append(1)\n    return rows',
    '_vnf_runtime.entries = _VNF_NATIVE_LIST_TYPE()',
    '_vnf_box = _VNF_NATIVE_LIST_TYPE([None])',
    'def callback():\n    entry = _VNF_NATIVE_DICT_TYPE(done=False)\n    _vnf_runtime.entries.append(entry)',
    'def callback():\n    renpy.store._history_list = [x for x in rows]',
    '_vnf_label_history = ()',
    'def callback():\n    _vnf_runtime.entries[:] = []',
    'def callback():\n    _vnf_runtime.entries.extend([1, 2])',
])
def test_guard_preserves_local_temporaries_and_explicit_native_or_story_data(source):
    assert not runtime_container_violations(ast.parse(source))


def check_runtime_file(path, key):
    # Read-only lookup tables may use ordinary literals. Changing a listed
    # table during play requires reclassification, not a wider exception.
    readonly = json.loads(Path(__file__).with_name('runtime_container_readonly.json').read_text())[key]
    tree = parse_rpy_python(path)
    assert not runtime_container_violations(tree, readonly)

    def root(node):
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        return node.id if isinstance(node, ast.Name) else None

    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
                targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
                assert not any(isinstance(t, ast.Subscript) and root(t) in readonly for t in targets), (fn.name, ast.unparse(node))
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {'append', 'extend', 'insert', 'pop', 'remove', 'clear',
                                          'update', 'add', 'discard', 'setdefault', 'popitem', 'sort', 'reverse'}):
                assert root(node.func.value) not in readonly, (fn.name, ast.unparse(node))


def test_shim_runtime_storage_uses_native_containers():
    check_runtime_file(Path(__file__).parents[1] / 'vnflight.rpy', 'vnflight.rpy')


def test_paired_mods_runtime_storage_uses_native_containers():
    location = os.environ.get('VNFLIGHT_MODS_ROOT')
    if not location:
        pytest.skip('Set VNFLIGHT_MODS_ROOT for the paired adapter acceptance gate')
    root = Path(location)
    assert (root / 'manifest.json').is_file()
    paths = sorted(root.glob('*/*.rpy'))
    assert paths
    for path in paths:
        check_runtime_file(path, path.relative_to(root).as_posix())
