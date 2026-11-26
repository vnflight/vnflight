"""Public producers and actual engine forward outcomes; no native UI launch."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st
from vnflight.handlers import handle_replay, handle_load
from test_shim_static import parse_shim_python, exec_shim_nodes

SDK = json.loads((Path(__file__).parent / 'fixtures/engine_navigation_receipts.json').read_text())
NAMES = {'_vnf_cmd_replay', '_vnf_queue_native_command', '_vnf_execute_native_action_once',
         '_vnf_finish_native_command', '_vnf_receipt', '_vnf_release_rewind_hold',
         '_vnf_wrap_roll_forward_core', '_vnf_cmd_load',
         '_vnf_engine_entry', '_vnf_record_menu_click', '_vnf_replay_refusal'}
MODULE = parse_shim_python()
NODES = [n for n in MODULE.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]


def replay_environment(version, admitted='checkpoint'):
    history, context = [admitted], NS(rollback=True)
    ended, events, cache = [], [], {}
    renpy = NS(game=NS(context=lambda: context, interface=NS(suppress_transition=False),
                      after_rollback=False, log=NS(forward_info=lambda: history[0], rolled_forward=False),
                      JumpOutException=type('JumpOutException', (Exception,), {})),
               store=NS(main_menu=False), end_interaction=ended.append)
    engine = dict(renpy=renpy, Action=type('Action', (), {}), DictEquality=type('DictEquality', (), {}))
    for name in ('roll_forward_info', 'roll_forward_core', 'run', 'RollForward'):
        row = SDK[version][name]
        exec(compile(row['code'], row['path'], 'exec'), engine)
    renpy.run = engine['run']
    # Execute screen permission discovery against an actual empty scene list;
    # omitting the API now correctly refuses before the native replay boundary.
    renpy.config = NS(layers=['screens'], top_layers=[])
    renpy.exports = NS(roll_forward_info=engine['roll_forward_info'],
                       scene_lists=lambda: NS(layers={'screens': []}))
    hold = {'claimed': True}
    runtime = NS(native_command_pending=None, _vnf_native_action_queue=None,
        _vnf_back_pending=None, _vnf_pending_click=None, _vnf_pending_click_action=None,
        rewind_hold=hold, rollforward_resume_pending=False)
    ns = dict(renpy=renpy, RollForward=engine['RollForward'], vnf_player=NS(enabled=True, auto_advance=False),
        _vnf_runtime=runtime, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list, _vnf_native_pending=lambda: False,
        _vnf_client=NS(push_event=events.append, push_event_sync=events.append),
        _vnf_remember_command_result=lambda nonce, event: cache.update({nonce: event}),
        _vnf_pref_sync_auto_advance=lambda: None, _vnf_time=NS(time=lambda: 100),
        _vnf_shim_resolved_flag=[False], _vnf_current_menu_context=[None],
        _vnf_begin_native_menu_entry=lambda *a: None,
        _vnf_EndInteraction=type('End', (Exception,), {}), _VNF_CONTROL_EXCEPTIONS=(),
        _VNF_LOAD_SUCCESS_EXCEPTIONS=(), _vnf_text=str, _VNFPublicCallable=lambda fn, *a: fn)
    # Load the production executor's dependencies too: the external-link
    # boundary and native control classification are part of this path.
    exec_shim_nodes(NODES, ns)
    renpy.exports.roll_forward_core = ns['_vnf_wrap_roll_forward_core'](engine['roll_forward_core'])
    return ns, history, context, events, ended, cache, hold


VALUES = st.one_of(st.none(), st.booleans(), st.integers(-3, 3), st.text(max_size=12))


@pytest.mark.parametrize('version', SDK)
@given(admitted=VALUES, executed=VALUES, context_allowed=st.booleans())
@settings(max_examples=60, deadline=None)
def test_public_replay_outcome_matches_native_execution_not_admission(version, admitted, executed, context_allowed):
    ns, history, context, events, ended, cache, hold = replay_environment(version, admitted)
    def command(cmd_name, **kwargs):
        ns['_vnf_cmd_replay'](cmd_name, {'nonce': kwargs['_nonce']})
        history[0] = executed
        context.rollback = context_allowed
        ns['_vnf_execute_native_action_once']()
        return events[-1]
    result = handle_replay(NS(client=NS(command=command),
        hooks=NS(before_action=None, after_command=None)), {'command_nonce': 'same'})
    applied = admitted is not None and executed is not None and context_allowed
    assert result['success'] is applied
    assert ended == ([executed] if applied else [])
    assert ns['renpy'].game.log.rolled_forward is applied
    assert (ns['_vnf_runtime'].rewind_hold is hold) is not applied
    if admitted is not None:
        assert cache['same']['success'] is applied
        # A repeated terminal executor tick cannot change/release anything.
        previous = list(events)
        ns['_vnf_execute_native_action_once']()
        assert events == previous


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('value', [None, False, 0])
def test_none_is_refusal_but_false_and_zero_are_valid_native_values(version, value):
    ns, history, _, events, ended, cache, hold = replay_environment(version)
    ns['_vnf_cmd_replay']('replay', {'nonce': 'known'})
    history[0] = value
    ns['_vnf_execute_native_action_once']()
    assert events[-1]['success'] is (value is not None)
    assert cache['known'] == events[-1]
    assert ended == ([] if value is None else [value])
    if value is None:
        assert ns['_vnf_runtime'].rewind_hold is hold
        assert not ns['_vnf_runtime'].rollforward_resume_pending


def test_a_new_hold_is_not_released_by_old_successful_scope():
    ns, history, _, events, _, _, _ = replay_environment('7.5.2')
    ns['_vnf_cmd_replay']('replay', {'nonce': 'known'})
    new_hold = {'claimed': True}
    def native_value():
        ns['_vnf_runtime'].rewind_hold = new_hold
        return False
    ns['renpy'].game.log.forward_info = native_value
    ns['_vnf_execute_native_action_once']()
    assert events[-1]['success'] is True
    assert ns['_vnf_runtime'].rewind_hold is new_hold


def test_native_forward_error_is_preserved_and_does_not_release_hold():
    ns, _, _, events, _, cache, hold = replay_environment('7.5.2')
    ns['_vnf_cmd_replay']('replay', {'nonce': 'failed'})
    failure = ValueError('native forward failed')
    def fail():
        raise failure
    ns['renpy'].game.log.forward_info = fail
    with pytest.raises(ValueError) as caught:
        ns['_vnf_execute_native_action_once']()
    assert caught.value is failure
    assert not events[-1]['success'] and cache['failed'] == events[-1]
    assert ns['_vnf_runtime'].rewind_hold is hold
    assert not ns['_vnf_runtime'].rollforward_resume_pending


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('stage', ['entry', 'metadata', 'normal'])
def test_load_replay_guard_before_preparation_and_at_native_boundary(version, stage):
    calls, events = [], []
    store = NS(_in_replay='owned-label' if stage == 'entry' else None)
    def list_slots():
        calls.append('metadata')
        if stage == 'metadata':
            store._in_replay = 'owned-label'
        return ['named-owned']
    renpy = NS(store=store, loadsave=NS(list_slots=list_slots),
               exports=NS(load=lambda slot: calls.append(('load', slot))))
    ns = dict(renpy=renpy, _vnf_text=str, _vnf_log=lambda *a: None, basestring=str,
              _VNF_NATIVE_LIST_TYPE=list,
              _vnf_client=NS(push_event_sync=events.append))
    exec_shim_nodes(NODES, ns)
    def command(cmd_name, **args):
        result = ns['_vnf_cmd_load'](cmd_name, args)
        return result if result is not None else events[-1]
    result = handle_load(NS(client=NS(command=command), hooks=NS(after_command=None)),
                         {'slot': 'named-owned'})
    if stage == 'entry':
        assert calls == []
    elif stage == 'metadata':
        assert calls == ['metadata']
    else:
        assert calls == ['metadata', ('load', 'named-owned')]
    assert result['success'] is False
    assert result.get('reason') == ('load_blocked_in_replay' if stage != 'normal' else 'load_declined')
    # Native policy is independently sourced, not a fixture boolean predicate.
    sdk = {'_in_replay': store._in_replay, 'renpy': NS(can_load=lambda *a: True),
           '_FileLoad__slotname': lambda *a: 'named-owned'}
    exec(compile(SDK[version]['fileload_sensitive']['code'], '<SDK FileLoad>', 'exec'), sdk)
    # Extracted method has no class name-mangling, unlike its original class.
    sdk['__slotname'] = lambda *a: 'named-owned'
    assert sdk['get_sensitive'](NS(name='owned', page=1, slot=True)) is (stage == 'normal')
