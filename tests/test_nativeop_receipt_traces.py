"""Receipt wire shapes through real producers and the command dispatcher."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


def command_trace(name, args=None, nonce='command-1', direct=False):
    events = []
    client = NS(push_event=lambda event: events.append(dict(event)),
                push_event_sync=lambda event: events.append(dict(event)),
                has_pending_critical_events=lambda: False)
    ns = load_shim_functions('_vnf_execute_pending_command', '_vnf_cmd_set',
        '_vnf_cmd_get_stats', '_vnf_cmd_start', '_vnf_cmd_resync', namespace={
        'vnf_player': NS(enabled=True, auto_advance=False), '_vnf_client': client,
        '_vnf_pending_command_box': [dict(name=name, args=args or {}, nonce=nonce)],
        '_vnf_command_result_cache': {}, '_vnf_remember_command_result': lambda *args: None,
        '_vnf_command_causal_boundaries': {'start': True},
        '_vnf_pending_vis_check': [None], '_vnf_current_menu_context': [None],
        '_vnf_get_inventory_stats': lambda: (['key'], {'hp': 3}), '_vnf_time': NS(time=lambda: 10),
        'renpy': NS(store=NS(main_menu=False), exports=NS(has_label=lambda label: label == 'start')), '_VNF_CONTROL_EXCEPTIONS': (),
    })
    ns['_vnf_command_handlers'] = {key: ns['_vnf_cmd_' + key]
        for key in ('set', 'get_stats', 'start', 'resync')}
    ns['_vnf_command_capabilities'] = {key: ('remote', None)
        for key in ns['_vnf_command_handlers']}
    if direct:
        return ns['_vnf_command_handlers'][name](name, args or {})
    else:
        ns['_vnf_execute_pending_command']()
    return events


@pytest.mark.parametrize('name,args,result', [
    ('set', {'key': 'auto_advance'}, dict(success=True, key='auto_advance', value=False)),
    ('set', {'key': 'missing'}, dict(success=False, error="Unknown config key: 'missing'",
                                     reason='invalid_setting', execution_applied=False)),
    ('get_stats', {}, dict(success=True, _ts=10, inventory=['key'], stats={'hp': 3})),
    ('start', {}, dict(success=False, reason='not_at_main_menu', execution_applied=False,
                       error='Start is available only from the main menu.')),
    ('resync', {}, dict(success=False, reason='no_active_menu', execution_applied=False, error='No active menu')),
])
@pytest.mark.parametrize('nonce', ['command-1', None])
def test_synchronous_receipts_keep_optional_nonce_and_causal_fields(name, args, result, nonce):
    expected = dict(type='command_result', command=name, causal_boundary=name == 'start', **result)
    if nonce is not None:
        expected['nonce'] = nonce
    assert command_trace(name, args, nonce) == [expected]


def test_legacy_direct_receipt_does_not_gain_dispatcher_fields():
    assert command_trace('start', direct=True) == dict(success=False, execution_applied=False,
        reason='not_at_main_menu', error='Start is available only from the main menu.')


def test_receipt_owner_rejects_lost_or_changed_identity_without_leaking_secret():
    receipt = load_shim_functions('_vnf_receipt')['_vnf_receipt']
    owner = dict(nonce='original', instance_id='game', reset_generation=3)
    for nonce in (None, 'replacement'):
        with pytest.raises(ValueError, match='nonce') as caught:
            receipt('act', _owner=owner, nonce=nonce, success=True)
        assert 'original' not in str(caught.value) and 'replacement' not in str(caught.value)
    result = receipt('act', _owner=owner, success=True, execution_pending=False)
    assert result == dict(type='command_result', command='act', success=True,
                         execution_pending=False, **owner)
    owner['nonce'] = 'later'
    assert result['nonce'] == 'original'


def test_receipt_constructor_is_the_only_envelope_writer():
    import ast
    from test_shim_static import parse_shim_python
    module = parse_shim_python()
    writes = []
    for fn in (node for node in ast.walk(module) if isinstance(node, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'dict':
                if any(kw.arg == 'type' and isinstance(kw.value, ast.Constant)
                       and kw.value.value == 'command_result' for kw in node.keywords):
                    writes.append(fn.name)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                assert node.value.value != 'command_result', fn.name
    assert writes == ['_vnf_receipt']
