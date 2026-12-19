"""Custom handlers own a nonce across control transfers and nested interactions."""
import pytest

from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge
from vnflight.action_outcome import action_verdict


def submit(peer, name, nonce='first'):
    command = dict(name=name, nonce=nonce, args={})
    assert peer.client._post('/command', command)[0] == 200
    return command


def redeliver(peer, command):
    ns = peer.namespace
    assert ns['_vnf_buffer_polled_command'](command, ns['_vnf_runtime'].command_poll_epoch)
    ns['_vnf_execute_pending_command']()


@pytest.mark.parametrize('modern', [False, True])
def test_control_transfer_settles_once_preserves_exception_and_releases_queue(bridge, modern):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    signal_type = type('RestartContext' if modern else 'JumpException',
                       (BaseException if modern else Exception,), {})
    signal = signal_type('owned transfer')
    ns['_VNF_CONTROL_EXCEPTIONS'] = () if modern else (signal_type,)
    calls = []
    def handler(name, args):
        calls.append(name)
        raise signal
    ns['_vnf_add_command_handler']('travel', handler)
    command = submit(peer, 'travel')
    submit(peer, 'owned_noop', 'second')
    with pytest.raises(signal_type) as caught:
        peer.dispatch()
    assert caught.value is signal
    receipt = ns['_vnf_command_result_cache'].get('first')
    assert receipt is not None
    assert receipt['execution_pending'] is False
    assert action_verdict(receipt).kind == 'unconfirmed'
    assert receipt['retry_safe'] is False
    redeliver(peer, command)
    assert calls == ['travel']
    assert peer.dispatch() and peer.dispatches[-1] == 'second'
    finals = [e for e in peer.state.transcript if e.get('nonce') == 'first'
              and e.get('execution_pending') is False]
    assert len(finals) == 1


def test_nested_handler_cannot_reenter_and_can_receive_a_followup_command(bridge):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    entries, followed = [], []
    ns['_vnf_add_command_handler']('close_panel', lambda n, a: followed.append(n) or dict(success=True))
    command = dict(name='open_panel', nonce='first', args={})
    def handler(name, args):
        entries.append(name)
        if len(entries) > 1:
            return dict(success=False, error='recursive probe guard')
        redeliver(peer, command)
        assert entries == ['open_panel']
        assert ns['_vnf_command_result_cache']['first']['execution_pending'] is True
        submit(peer, 'close_panel', 'second')
        assert peer.dispatch()
        assert followed == ['close_panel']
        return dict(success=True, message='closed')
    ns['_vnf_add_command_handler']('open_panel', handler)
    submit(peer, 'open_panel')
    assert peer.dispatch()
    assert entries == ['open_panel'] and followed == ['close_panel']
    assert ns['_vnf_command_result_cache']['first']['message'] == 'closed'


@pytest.mark.parametrize('malformed_return', [False, True])
def test_mutation_exception_and_receipt_conversion_are_unconfirmed(bridge, malformed_return):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    gold = [100]
    def handler(name, args):
        gold[0] -= 10
        if malformed_return:
            return {'success': True, 1: 'invalid keyword'}
        raise KeyError('inventory_slot')
    ns['_vnf_add_command_handler']('buy', handler)
    command = submit(peer, 'buy')
    assert peer.dispatch()
    receipt = ns['_vnf_command_result_cache']['first']
    assert gold == [90]
    assert action_verdict(receipt).kind == 'unconfirmed'
    assert receipt['mutation_may_have_applied'] is True and receipt['retry_safe'] is False
    assert receipt['execution_pending'] is False
    redeliver(peer, command)
    assert gold == [90]


@pytest.mark.parametrize('outcome', ['raise', 'control', 'return'])
def test_existing_terminal_receipt_survives_later_handler_outcome(bridge, outcome):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    signal_type = type('JumpException', (Exception,), {})
    signal = signal_type('after receipt')
    ns['_VNF_CONTROL_EXCEPTIONS'] = (signal_type,)
    def handler(name, args):
        ns['_vnf_client'].push_event_sync(dict(type='command_result', command=name,
            success=True, execution_pending=False, message='authoritative'))
        if outcome == 'raise':
            raise ValueError('after receipt')
        if outcome == 'control':
            raise signal
        return dict(success=False, error='second result')
    ns['_vnf_add_command_handler']('owned_terminal', handler)
    submit(peer, 'owned_terminal')
    if outcome == 'control':
        with pytest.raises(signal_type) as caught:
            peer.dispatch()
        assert caught.value is signal
    else:
        assert peer.dispatch()
    receipt = ns['_vnf_command_result_cache']['first']
    assert receipt['success'] is True and receipt['message'] == 'authoritative'
    finals = [e for e in peer.state.transcript if e.get('nonce') == 'first'
              and e.get('execution_pending') is False]
    assert len(finals) == 1


@pytest.mark.parametrize('modern', [False, True])
def test_failed_receipt_delivery_cannot_replace_the_native_exception(bridge, modern):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    signal_type = type('RestartContext' if modern else 'JumpException',
                       (BaseException if modern else Exception,), {})
    signal = signal_type('owned jump')
    ns['_VNF_CONTROL_EXCEPTIONS'] = () if modern else (signal_type,)
    def handler(name, args):
        raise signal
    ns['_vnf_add_command_handler']('travel', handler)
    publish = ns['_vnf_client'].push_event_sync
    def broken_terminal(event):
        if event.get('execution_pending') is False:
            raise OSError('receipt transport failed')
        return publish(event)
    ns['_vnf_client'].push_event_sync = broken_terminal
    submit(peer, 'travel')
    with pytest.raises(signal_type) as caught:
        peer.dispatch()
    assert caught.value is signal
    assert ns['_vnf_command_result_cache']['first']['execution_pending'] is False


def test_failed_receipt_delivery_after_handler_error_is_retained_and_contained(bridge):
    peer = CounterPeer(bridge)
    ns = peer.namespace
    calls = []
    def handler(name, args):
        calls.append(name)
        raise KeyError('after mutation')
    ns['_vnf_add_command_handler']('buy', handler)
    publish = ns['_vnf_client'].push_event_sync
    def broken_terminal(event):
        if event.get('execution_pending') is False:
            raise OSError('receipt transport failed')
        return publish(event)
    ns['_vnf_client'].push_event_sync = broken_terminal
    command = submit(peer, 'buy')
    assert peer.dispatch()
    receipt = ns['_vnf_command_result_cache']['first']
    assert receipt['execution_pending'] is False
    assert action_verdict(receipt).kind == 'unconfirmed'
    ns['_vnf_client'].push_event_sync = publish
    redeliver(peer, command)
    assert calls == ['buy']


@pytest.mark.parametrize('modern', [False, True])
def test_deferred_command_that_jumps_keeps_its_completion_as_the_result(bridge, modern):
    """_vnf_defer_command followed by a jump is the documented shape;
    the deferred finish() owns the result, not a control-transfer failure."""
    from test_shim_static import exec_shim_nodes, shim_nodes
    peer = CounterPeer(bridge)
    ns = peer.namespace
    ns.setdefault('_vnf_context_token', lambda: None)
    exec_shim_nodes(shim_nodes('_vnf_defer_command', classes=('_VNFDeferredCommand',)), ns)
    signal_type = type('RestartContext' if modern else 'JumpException',
                       (BaseException if modern else Exception,), {})
    ns['_VNF_CONTROL_EXCEPTIONS'] = () if modern else (signal_type,)
    handles = []
    def handler(name, args):
        handles.append(ns['_vnf_defer_command'](name, args, expected_duration=20))
        raise signal_type('travel_sequence')
    ns['_vnf_add_command_handler']('travel', handler)
    submit(peer, 'travel')
    with pytest.raises(signal_type):
        peer.dispatch()
    assert ns['_vnf_command_result_cache']['first']['execution_pending'] is True
    handles[0].finish(success=True, message='Arrived at Bracken')
    receipt = ns['_vnf_command_result_cache']['first']
    assert receipt['success'] is True and receipt['message'] == 'Arrived at Bracken'
    finals = [e for e in peer.state.transcript if e.get('nonce') == 'first'
              and e.get('execution_pending') is False]
    assert len(finals) == 1 and finals[0]['success'] is True
