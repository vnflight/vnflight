"""A staged hover leaves before a live Jump/Call scope unwinds, never after load."""
import pytest

from test_autoskip_handover import Button, Container
from test_modal_reachability import controls
from test_target_hover_activation import RECORDS, setup


def retained_hover(version):
    p = setup(version)
    p.owner.scope['tip'] = None
    p.owner.child.hovered = p.sdk.SetScreenVariable('tip', 'Sword tip')
    p.queue()
    p.ns['_vnf_execute_native_action_once']()
    p.frame()
    p.ns['_vnf_execute_native_action_once']()
    assert p.owner.scope['tip'] == 'Sword tip'
    assert p.ns['_vnf_runtime'].target_hover_claim is not None
    return p


def queue_leave(p, action):
    original = p.owner.child
    p.owner.child = Container(original, Button('Leave', action))
    p.owner.children = [p.owner.child]
    p.frame()
    shown = p.e.publish()
    rows = [iid for text, iid in controls(shown) if text == 'Leave']
    if rows:
        assert len(rows) == 1
        target = dict(id=rows[0])
    else:
        # Compact navigation is published with act-by-label guidance, outside
        # the numbered controls table. Still prove the agent saw the label.
        assert shown['buttons']['navigation'].count('Leave') == 1
        target = dict(label='Leave')
    p.ns['_vnf_cmd_act']('act', dict(target, nonce='leave'))


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('operation', ['Jump', 'Call', 'JumpOut'])
@pytest.mark.parametrize('cleanup_raises', [False, True])
def test_native_control_exit_releases_retained_hover_without_replacing_exception(
        monkeypatch, version, operation, cleanup_raises):
    p = setup(version)
    calls = []
    original = type(operation + 'Exception', (Exception,), {})('destination')

    def leave_hover():
        assert p.ns['renpy'].current_screen() is p.owner
        calls.append('unhover')
        p.owner.scope['tip'] = None
        if cleanup_raises:
            raise RuntimeError('cleanup must not replace the engine exception')

    p.owner.child.hovered = p.sdk.SetScreenVariable('tip', 'Sword tip')
    p.owner.child.unhovered = leave_hover
    p.queue()
    p.ns['_vnf_execute_native_action_once']()
    p.frame()
    p.ns['_vnf_execute_native_action_once']()
    assert p.owner.scope['tip'] == 'Sword tip' and calls == []

    def transfer(*args, **kwargs):
        raise original

    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (type(original),)
    if operation == 'JumpOut':
        p.ns['renpy'].game.JumpOutException = type(original)
        p.ns['renpy'].store.main_menu = True
        action = p.sdk.Function(transfer)
    else:
        monkeypatch.setattr(p.sdk.renpy, operation.lower(), transfer, raising=False)
        # SDK6 has renpy.call but no screen-language Call action in the fixture.
        action = (getattr(p.sdk, operation)('destination') if hasattr(p.sdk, operation)
                  else p.sdk.Function(transfer, 'destination'))
    queue_leave(p, action)
    with pytest.raises(type(original)) as caught:
        p.ns['_vnf_execute_native_action_once']()
    assert caught.value is original
    assert calls == ['unhover'] and p.owner.scope['tip'] is None
    assert p.ns['_vnf_runtime'].target_hover_claim is None
    p.ns['_vnf_leave_target_hover_claim']()
    assert calls == ['unhover']
    receipt = [e for e in p.e.p.events if e.get('nonce') == 'leave'
               and e.get('execution_pending') is False]
    assert len(receipt) == 1 and receipt[0]['success'] is True
    assert receipt[0]['click_executed'] is True


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('boundary', ['load', 'rollback', 'context', 'owner'])
def test_control_exit_never_calls_old_hover_after_scope_replacement(monkeypatch, version, boundary):
    p = retained_hover(version)
    calls = []
    p.ns['_vnf_runtime'].target_hover_claim['unhovered'] = lambda: calls.append('stale')
    original = type('JumpException', (Exception,), {})('destination')
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (type(original),)

    def transfer(*args, **kwargs):
        if boundary in ('load', 'rollback'):
            p.ns['_vnf_remember_command_result'] = lambda *a: None
            p.ns['_vnf_cancel_unexecuted_native_actions'](boundary)
            p.ns['_vnf_runtime'].timeline_serial += 1
        elif boundary == 'context':
            p.e.p.contexts[-1].current = 'restored-node'
        else:
            p.e.layers['screens'].clear()
        raise original

    monkeypatch.setattr(p.sdk.renpy, 'jump', transfer, raising=False)
    queue_leave(p, p.sdk.Jump('destination'))
    with pytest.raises(type(original)) as caught:
        p.ns['_vnf_execute_native_action_once']()
    assert caught.value is original and calls == []
    p.ns['_vnf_retire_target_hover_claim']()
    assert p.ns['_vnf_runtime'].target_hover_claim is None
