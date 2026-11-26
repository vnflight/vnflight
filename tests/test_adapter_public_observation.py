"""The public adapter helpers retain authority and error/lifetime boundaries."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


@pytest.mark.parametrize('modern', [False, True])
@pytest.mark.parametrize('base_exception', [False, True])
def test_periodic_registration_contains_adapter_errors_and_preserves_control_flow(modern, base_exception):
    callbacks, logs, dumps = [], [], []
    Restart = type('Restart', (BaseException if base_exception else Exception,), {})
    ns = load_shim_functions('_vnf_register_periodic', '_register_periodic',
        '_vnf_collect_inspect_data', namespace={
        'vnf_player': NS(enabled=True, debug=False), '_VNF_CONTROL_EXCEPTIONS': (Restart,),
        '_vnf_log': logs.append, '_vnf_dump_log_ring': dumps.append,
        '_vnf_mod_command_names': lambda: [],
        '_vnf_clock': lambda: 10,
    })
    ns['renpy'].config = NS(periodic_callbacks=callbacks)
    ns['_vnf_runtime'].engine_callbacks = {}
    if modern:
        ns['renpy'].add_periodic_callback = lambda fn, interval: callbacks.append(fn)
    elif hasattr(ns['renpy'], 'add_periodic_callback'):
        del ns['renpy'].add_periodic_callback
    signal = ValueError('FAKE-private-adapter-value')
    def observer():
        raise signal
    assert ns['_vnf_register_periodic'](observer, .15)
    assert len(callbacks) == 1
    for now in (10, 11, 12):
        ns['_vnf_clock'] = lambda: now
        callbacks[0]()
    assert ns['_vnf_collect_inspect_data']()['adapter_hook_failures'] == [
        dict(hook='periodic', callback='observer', reason='ValueError')]
    assert len(logs) == 1 and dumps == ['adapter_hook_failure']
    assert 'FAKE-private-adapter-value' not in str(logs)
    signal = Restart()
    # The interval is enforced only by the older engine wrapper.
    ns['_vnf_clock'] = lambda: 13
    with pytest.raises(Restart) as caught:
        callbacks[0]()
    assert caught.value is signal
    assert len(logs) == 1 and dumps == ['adapter_hook_failure']


@pytest.mark.parametrize('interval', [-1, True, None, 'soon', float('nan'), float('inf')])
def test_invalid_periodic_declaration_does_not_install(interval):
    callbacks = []
    ns = load_shim_functions('_vnf_register_periodic')
    ns['_register_periodic'] = lambda *args: callbacks.append(args)
    ns['_vnf_note_adapter_failure'] = lambda *args: None
    assert ns['_vnf_register_periodic'](lambda: None, interval) is False
    assert not callbacks


def test_include_screen_is_available_at_adapter_init_and_does_not_change_reachability():
    ns = load_shim_functions('_vnf_include_screen', '_vnf_get_showing_screens')
    ns['_VNF_VISIBLE_SCRAPE_SKIP'] = {'quick_menu', 'say'}
    ns['_vnf_note_adapter_failure'] = lambda *args: None
    roots = [object(), object()]
    records = [('screens', name, root, root, False, True)
               for name, root in zip(('quick_menu', 'say'), roots)]
    reachability = {'covered': True}
    snapshot = (records, reachability)
    assert ns['_vnf_get_showing_screens'](input_snapshot=snapshot) == []
    assert ns['_vnf_include_screen']('quick_menu') is True
    assert ns['_vnf_get_showing_screens'](input_snapshot=snapshot) == [('quick_menu', roots[0])]
    assert reachability == {'covered': True}
    assert ns['_vnf_include_screen'](None) is False
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding='utf-8')
    assert source.index('def _vnf_include_screen') < source.index('init 999 python:')
    # The late initialization must not silently undo an adapter declaration.
    assert source.count('_VNF_VISIBLE_SCRAPE_SKIP =') == 1


def test_menu_and_debug_observation_do_not_expose_mutable_state_or_logging_authority():
    ns = load_shim_functions('_vnf_menu_active', '_vnf_pause_autoskip', '_vnf_operator_debug_enabled')
    ns['_vnf_current_menu_context'] = [None]
    ns['_vnf_autoskip'] = NS(pause_reasons=[])
    ns['vnf_player'] = NS(debug=True)
    ns['_vnf_debug_enabled'] = False
    assert ns['_vnf_menu_active']() is False
    ns['_vnf_current_menu_context'][0] = {'req_id': 'owned'}
    assert ns['_vnf_menu_active']() is True
    assert ns['_vnf_operator_debug_enabled']() is False
    ns['_vnf_debug_enabled'] = True
    assert ns['_vnf_operator_debug_enabled']() is True
    assert ns['_vnf_pause_autoskip']('overlay') is True
    assert ns['_vnf_pause_autoskip']('overlay') is True
    assert ns['_vnf_pause_autoskip'](None) is False
    assert ns['_vnf_autoskip'].pause_reasons == ['overlay']
    ns['_vnf_autoskip'].pause_reasons[:] = []
    assert not ns['_vnf_autoskip'].pause_reasons


@pytest.mark.parametrize('queued', [False, True])
def test_narration_cannot_publish_other_event_kinds_and_reports_queue_refusal(queued):
    events = []
    def push(row, return_item=False):
        assert return_item
        events.append(row)
        return object() if queued else None
    ns = load_shim_functions('_vnf_publish_narration', namespace={
        'vnf_player': NS(enabled=True), '_vnf_client': NS(push_event=push)})
    assert ns['_vnf_publish_narration']('Observed achievement') is queued
    # source='adapter' keeps the notice from counting as gameplay evidence.
    assert events == [dict(type='narration', text='Observed achievement', source='adapter')]
    assert ns['_vnf_publish_narration']({'type': 'command_result'}) is False
    assert ns['_vnf_publish_narration']('x' * 8193) is False
    ns['vnf_player'].enabled = False
    assert ns['_vnf_publish_narration']('Disabled') is False
    assert len(events) == 1


def test_narration_failure_is_contained_but_native_control_transfers_propagate():
    class Restart(Exception):
        pass
    error = ValueError('owned')
    def push(*args, **kwargs):
        raise error
    failures = []
    ns = load_shim_functions('_vnf_publish_narration', namespace={
        'vnf_player': NS(enabled=True), '_vnf_client': NS(push_event=push),
        '_VNF_CONTROL_EXCEPTIONS': (Restart,)})
    ns['_vnf_note_adapter_failure'] = lambda *args: failures.append(args)
    assert ns['_vnf_publish_narration']('Observed') is False
    assert len(failures) == 1
    error = Restart()
    with pytest.raises(Restart):
        ns['_vnf_publish_narration']('Observed')
