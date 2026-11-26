"""A synchronous SDK menu suspends parent hover, never stale cleanup callbacks."""
from types import SimpleNamespace as NS

import pytest

from test_hover_control_exit import queue_leave
from test_target_hover_activation import RECORDS, setup


def retained(version):
    p = setup(version)
    calls = []
    def unhover():
        assert p.ns['renpy'].game.context() is p.origin
        assert p.ns['renpy'].current_screen() is p.owner
        calls.append('parent')
    p.origin = p.e.p.contexts[-1]
    p.owner.child.unhovered = unhover
    p.queue()
    p.ns['_vnf_execute_native_action_once']()
    p.frame()
    p.ns['_vnf_execute_native_action_once']()
    p.claim = p.ns['_vnf_runtime'].target_hover_claim
    assert p.claim is not None
    p.calls = calls
    return p


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('child_hover', [False, True])
def test_showmenu_keeps_parent_separate_from_child_until_return(monkeypatch, version, child_hover):
    p = retained(version)
    ns = p.ns
    runtime = ns['_vnf_runtime']

    def show_menu(action):
        entry = runtime._vnf_native_menu_entries[-1]
        assert entry['parent_hover'] is p.claim
        assert runtime.target_hover_claim is None
        child = NS(current='game-menu', _menu=True)
        p.e.p.contexts.append(child)
        try:
            ns['_vnf_retire_target_hover_claim']()
            assert not p.claim.get('released') and p.calls == []
            if child_hover:
                owner = p.e.add('child', label='Child')
                stage = ns['_vnf_click_scope'](owner)
                def leave_child():
                    assert ns['renpy'].game.context() is child
                    p.calls.append('child')
                stage.update(widget=owner.child, hover_owned=True, hovered=None,
                             unhovered=leave_child, focus_name=None)
                runtime.target_hover_claim = stage
                # ShowMenu inside a game menu switches its screen in the same
                # context; it must not overwrite the outer suspended parent.
                assert ns['_vnf_begin_native_menu_entry'](p.sdk.ShowMenu('second'), 'nested') is None
                assert entry['parent_hover'] is p.claim
                # Native Return from the child pairs that child's hover first.
                ns['_vnf_leave_target_hover_claim']()
        finally:
            p.e.p.contexts.pop()

    monkeypatch.setattr(p.sdk.ShowMenu, '__call__', show_menu)
    queue_leave(p, p.sdk.ShowMenu('gm'))
    ns['_vnf_execute_native_action_once']()
    assert p.calls == (['child', 'parent'] if child_hover else ['parent'])
    assert p.claim['released'] and runtime._vnf_native_menu_entries == []
    assert runtime.target_hover_claim is None
    ns['_vnf_leave_target_hover_claim']()
    assert p.calls.count('parent') == 1
    receipt = [r for r in p.e.p.events if r.get('nonce') == 'leave'
               and r.get('execution_pending') is False]
    assert len(receipt) == 1 and receipt[0]['success'] and receipt[0]['click_executed']


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('boundary', ['load', 'rollback', 'epoch', 'node', 'owner', 'disabled', 'client'])
def test_menu_return_drops_suspended_hover_after_scope_replacement(monkeypatch, version, boundary):
    p = retained(version)
    ns = p.ns
    runtime = ns['_vnf_runtime']
    def show_menu(action):
        p.e.p.contexts.append(NS(current='game-menu', _menu=True))
        try:
            ns['_vnf_retire_target_hover_claim']()
            assert p.calls == []
            if boundary in ('load', 'rollback'):
                ns['_vnf_remember_command_result'] = lambda *a: None
                ns['_vnf_cancel_unexecuted_native_actions'](boundary)
                runtime.timeline_serial += 1
            elif boundary == 'epoch': runtime.command_poll_epoch = object()
            elif boundary == 'node': p.origin.current = 'new-story'
            elif boundary == 'owner': p.e.layers['screens'].clear()
            elif boundary == 'disabled': ns['vnf_player'].enabled = False
            else: ns['_vnf_client']._closed = True
        finally:
            p.e.p.contexts.pop()
    monkeypatch.setattr(p.sdk.ShowMenu, '__call__', show_menu)
    queue_leave(p, p.sdk.ShowMenu('gm'))
    ns['_vnf_execute_native_action_once']()
    assert p.calls == [] and p.claim['released']
    assert runtime._vnf_native_menu_entries == []
    assert runtime.target_hover_claim is None


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('cleanup_fails', [False, True])
def test_menu_exception_preserves_original_and_unhovers_once(monkeypatch, version, cleanup_fails):
    p = retained(version)
    original = RuntimeError('native menu failed')
    def unhover():
        p.calls.append('parent')
        if cleanup_fails:
            raise RuntimeError('cleanup must not replace native failure')
    p.claim['unhovered'] = unhover
    def show_menu(action):
        p.e.p.contexts.append(NS(current='game-menu', _menu=True))
        try:
            p.ns['_vnf_retire_target_hover_claim']()
            raise original
        finally:
            p.e.p.contexts.pop()
    monkeypatch.setattr(p.sdk.ShowMenu, '__call__', show_menu)
    queue_leave(p, p.sdk.ShowMenu('gm'))
    with pytest.raises(RuntimeError) as caught:
        p.ns['_vnf_execute_native_action_once']()
    assert caught.value is original
    assert p.calls == ['parent'] and p.claim['released']
    assert p.ns['_vnf_runtime']._vnf_native_menu_entries == []


@pytest.mark.parametrize('version', list(RECORDS))
def test_suspended_nested_context_entries_release_in_their_own_scopes(version):
    p = retained(version)
    ns = p.ns
    outer = ns['_vnf_begin_native_menu_entry'](p.sdk.ShowMenu('outer'), None)
    child = NS(current='nested-parent', _menu=False)
    p.e.p.contexts.append(child)
    child_owner = p.e.add('nested-parent', label='Nested')
    child_claim = ns['_vnf_click_scope'](child_owner)
    def leave_child():
        assert ns['renpy'].game.context() is child
        p.calls.append('child')
    child_claim.update(widget=child_owner.child, hover_owned=True, hovered=None,
                       unhovered=leave_child, focus_name=None)
    ns['_vnf_runtime'].target_hover_claim = child_claim
    inner = ns['_vnf_begin_native_menu_entry'](p.sdk.ShowMenu('inner'), None)
    p.e.p.contexts.append(NS(current='nested-menu', _menu=True))
    ns['_vnf_retire_target_hover_claim']()
    assert not p.claim.get('released') and not child_claim.get('released')
    p.e.p.contexts.pop()
    ns['_vnf_finish_native_menu_entry'](inner)
    assert p.calls == ['child']
    p.e.p.contexts.pop()
    ns['_vnf_finish_native_menu_entry'](outer)
    assert p.calls == ['child', 'parent']
    assert ns['_vnf_runtime']._vnf_native_menu_entries == []


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('child_hover', [False, True])
def test_context_entry_without_showmenu_suspends_parent_and_releases_on_return(version, child_hover):
    p = retained(version)
    ns = p.ns
    child = NS(current='child', _menu=True)
    p.e.p.contexts.append(child)
    ns['_vnf_retire_target_hover_claim']()
    assert ns['_vnf_runtime'].target_hover_claim is None
    assert not p.claim.get('released') and not p.calls
    if child_hover:
        owner = p.e.add('child', label='Child')
        stage = ns['_vnf_click_scope'](owner)
        stage.update(widget=owner.child, hover_owned=True, hovered=None,
                     unhovered=lambda: p.calls.append('child'), focus_name=None)
        ns['_vnf_runtime'].target_hover_claim = stage
        ns['_vnf_leave_target_hover_claim']()
    p.e.p.contexts.pop()
    ns['_vnf_retire_target_hover_claim']()
    ns['_vnf_retire_target_hover_claim']()
    assert p.calls == (['child', 'parent'] if child_hover else ['parent'])
    assert p.claim['released']
    assert ns['_vnf_runtime'].suspended_target_hovers == []


@pytest.mark.parametrize('boundary', ['load', 'rollback', 'epoch', 'node', 'owner', 'disabled', 'client', 'context'])
def test_context_suspension_never_invokes_replaced_owner(boundary):
    p = retained('7.5.2')
    ns = p.ns
    p.e.p.contexts.append(NS(current='child', _menu=True))
    ns['_vnf_retire_target_hover_claim']()
    if boundary in ('load', 'rollback'): ns['_vnf_runtime'].timeline_serial += 1
    elif boundary == 'epoch': ns['_vnf_runtime'].command_poll_epoch = object()
    elif boundary == 'node': p.origin.current = 'new-story'
    elif boundary == 'owner': p.e.layers['screens'].clear()
    elif boundary == 'disabled': ns['vnf_player'].enabled = False
    elif boundary == 'client': ns['_vnf_client']._closed = True
    else: p.e.p.contexts[0] = NS(current='different')
    p.e.p.contexts.pop()
    ns['_vnf_retire_target_hover_claim']()
    assert not p.calls and p.claim['released']
    assert ns['_vnf_runtime'].suspended_target_hovers == []
