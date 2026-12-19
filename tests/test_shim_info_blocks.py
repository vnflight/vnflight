"""_vnf_register_info_block: adapter metadata for the info tool."""
import ast
import json
import re
from types import SimpleNamespace as NS

from test_shim_static import SHIM, load_shim_functions, parse_shim_python
from vnflight.info import build_info_tree
from vnflight.shim_schema import shim_payload_error


def registry():
    logs = []
    ns = load_shim_functions('_vnf_register_info_block', namespace={
        '_vnf_runtime': NS(), '_vnf_log': logs.append, '_vnf_dump_log_ring': lambda reason: None,
        '_VNF_CONTROL_EXCEPTIONS': (), '_VNF_BUILTIN_INFO_BLOCKS': ('STATUS', 'STATS', 'INVENTORY'),
        '_vnf_info_blocks': {},
    })
    return ns, logs


def test_registration_records_metadata_in_order():
    ns, logs = registry()
    register = ns['_vnf_register_info_block']
    assert register('skills', 'Skills', parent='STATS', keys=['_skill_a', '_skill_b', '_skill_a'],
                    labels={'_skill_a': 'Archery'}, collapse='closed') is True
    assert register('INVENTORY', 'PACK') is True
    assert register('skills', 'Skills', parent='STATS', keys=['_skill_b']) is True
    assert not logs
    blocks = ns['_vnf_info_blocks']
    assert blocks == {
        'skills': {'header': 'Skills', 'order': 0, 'parent': 'STATS', 'keys': ['_skill_b']},
        'INVENTORY': {'header': 'PACK', 'order': 1},
    }
    # What game_state publishes passes the bridge schema and builds the tree.
    published = json.loads(json.dumps(dict(blocks)))
    assert shim_payload_error({'type': 'game_state', 'info_blocks': published}) is None
    tree = build_info_tree({'stats': {'_skill_b': 2}, 'inventory': [{'name': 'Rope'}],
                            'info_blocks': published})
    assert [block['path'] for block in tree] == [('STATS',), ('PACK',)]
    assert tree[0]['children'][0]['rows'][0]['value'] == 2


def test_invalid_registrations_are_refused():
    ns, _ = registry()
    register = ns['_vnf_register_info_block']
    for args, kwargs in ((('a', ''), {}), (('a', 'A'), {'collapse': 'never'}),
                         (('a', 'A'), {'keys': 'hp'}), (('a', 'A'), {'labels': ['hp']}),
                         (('a', 'A'), {'parent': 'a'}), (('STATS', 'Stats'), {'parent': 'X'}),
                         (('a', 'A'), {'keys': ['']}), (('a', 'A'), {'labels': {'hp': ''}})):
        assert register(*args, **kwargs) is False, (args, kwargs)
    assert ns['_vnf_info_blocks'] == {}


def test_schema_refuses_malformed_info_blocks():
    for blocks in ({'a': {'header': 1}}, {'a': {'header': 'A', 'keys': 'hp'}},
                   {'a': {'header': 'A', 'collapse': 'never'}}, {'a': {'header': 'A', 'labels': {'hp': 1}}}):
        assert shim_payload_error({'type': 'game_state', 'info_blocks': blocks})


def test_registration_and_publication_are_python2_compatible():
    functions = {node.name: node for node in ast.walk(parse_shim_python())
                 if isinstance(node, ast.FunctionDef)}
    node = functions['_vnf_register_info_block']
    assert not [n for n in ast.walk(node) if isinstance(n, ast.JoinedStr)]
    assert not node.args.kwonlyargs and not node.returns
    assert not any(arg.annotation for arg in node.args.args)
    assert any(isinstance(d, ast.Name) and d.id == '_vnf_adapter_registration' for d in node.decorator_list)
    source = SHIM.read_text(encoding='utf-8')
    assert '_gs["info_blocks"] = dict(_vnf_info_blocks)' in source
    contract = json.loads((SHIM.parent / 'docs' / 'shim_adapter_api.json').read_text(encoding='utf-8'))
    assert '_vnf_register_info_block' in contract['calls']
    assert int(re.search(r'^    _vnf_shim_api = (\d+)$', source, re.M).group(1)) == contract['revision'] == 1
