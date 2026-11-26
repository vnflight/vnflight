"""Queued clicks execute in the exact native screen observed by their gate."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from native_screen_context import install_native_screen_context
from test_shim_static import load_shim_functions
from test_modal_reachability import engine, controls
from test_visible_action_scrape import Button


@pytest.mark.parametrize('version', ['6.99.12', '7.4.11', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('outcome', ['normal', 'exception', 'control', 'bare'])
def test_real_sdk_screen_action_and_stack_unwind(version, outcome):
    records = json.loads((Path(__file__).parent / 'fixtures/engine_button_execution_context.json').read_text())[version]
    poller, owner = NS(scope={}, copied_from=None), NS(scope={}, copied_from=None)
    r = NS(display=NS(screen=NS()), restart_interaction=lambda: None, run=lambda action: action())
    ns = load_shim_functions('_vnf_run_button_action', namespace={'renpy': r})
    context = install_native_screen_context(ns, version, poller)
    for row in records.values():
        assert hashlib.sha256(row['source'].encode()).hexdigest() == row['source_sha256']
    exec(compile(records['set_screen_variable_call']['source'], 'sdk-set-screen-variable', 'exec'), context)
    action = NS(name='hov', value='Sword', value_to_set=lambda: 'Sword')
    callback = lambda: context['__call__'](action)
    # Before the correction, plain renpy.run under the poller writes there.
    callback()
    assert poller.scope == {'hov': 'Sword'} and owner.scope == {}
    poller.scope.clear()
    observed = []
    class NativeUnwind(BaseException): pass
    def execute():
        observed.append(r.current_screen())
        if outcome == 'exception': raise ValueError('game callback')
        if outcome == 'control': raise NativeUnwind()
        return callback()
    wanted = None if outcome == 'bare' else owner
    if outcome in ('exception', 'control'):
        with pytest.raises(ValueError if outcome == 'exception' else NativeUnwind):
            ns['_vnf_run_button_action'](execute, wanted)
    else:
        ns['_vnf_run_button_action'](execute, wanted)
    assert observed == [wanted]
    assert r.current_screen() is poller and context['current_screen_stack'] == []
    assert poller.scope == {}
    assert owner.scope == ({'hov': 'Sword'} if outcome == 'normal' else {})


def test_actual_public_producer_queue_writes_selected_screen_not_poller():
    e = engine(); ns = e.ns
    screen = e.add('selection', label='Sword')
    record = json.loads((Path(__file__).parent / 'fixtures/engine_button_execution_context.json').read_text())['7.5.2']
    context = install_native_screen_context(ns, current=NS(scope={}, copied_from=None))
    poller = ns['renpy'].current_screen()
    exec(record['set_screen_variable_call']['source'], context)
    Action = type('SetScreenVariable', (), {'__call__': context['__call__']})
    action = Action(); action.name, action.value = 'hov', 'Sword'
    screen.child.action = action
    published = controls(e.publish())
    iid = next(iid for label, iid in published if label == 'Sword')
    ns['_vnf_cmd_act']('act', {'id': iid, 'nonce': 'scope-proof'})
    ns['_vnf_execute_native_action_once']()
    assert screen.scope['hov'] == 'Sword' and poller.scope == {}
    assert ns['renpy'].current_screen() is poller
    endings = [ev for ev in e.p.events if ev.get('nonce') == 'scope-proof' and ev.get('execution_pending') is False]
    assert len(endings) == 1 and endings[0]['success'] is True


@pytest.mark.parametrize('control', [False, True])
def test_cleanup_failure_does_not_replace_executed_control_flow(control):
    previous, owner = NS(scope={}, copied_from=None), NS(scope={}, copied_from=None)
    r = NS(display=NS(screen=NS()), run=lambda action: action())
    ns = load_shim_functions('_vnf_run_button_action', namespace={'renpy': r})
    context = install_native_screen_context(ns, current=previous)
    pop = r.display.screen.pop_current_screen
    def broken_pop():
        pop()
        raise ValueError('cleanup')
    r.display.screen.pop_current_screen = broken_pop
    class NativeControl(BaseException): pass
    def action():
        if control: raise NativeControl()
    with pytest.raises(NativeControl if control else ValueError):
        ns['_vnf_run_button_action'](action, owner)
    assert r.current_screen() is previous and context['current_screen_stack'] == []


@pytest.mark.parametrize('change', ['same', 'other', 'to_bare', 'from_bare', 'missing', 'insensitive', 'covered'])
def test_opaque_focus_owner_is_captured_and_cannot_rebind(change):
    e = engine(); ns = e.ns
    first = e.add('first'); second = e.add('second')
    widget = Button('Opaque', lambda: None)
    original_owner = None if change == 'from_bare' else first
    focus = NS(widget=widget, screen=original_owner)
    ns['renpy'].display.focus.focus_list = [focus]
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    locator = ns['_vnf_button_locator'](widget, '_focus_list')
    assert locator[1] is None
    if change == 'other': focus.screen = second
    elif change == 'to_bare': focus.screen = None
    elif change == 'from_bare': focus.screen = first
    elif change == 'missing': del focus.screen
    elif change == 'insensitive': first.screen.sensitive = False
    elif change == 'covered': e.add('cover', modal=True)
    owners = []
    result = ns['_vnf_live_button_action'](widget.action, '_focus_list', locator, screen_owner=owners)
    assert result is (widget.action if change == 'same' else None)
    assert owners == ([first] if change == 'same' else [])


def test_explicit_bare_ui_none_owner_and_missing_capture_are_distinct():
    e = engine(); ns = e.ns
    widget = Button('Bare', lambda: None)
    ns['renpy'].display.focus.focus_list = [NS(widget=widget, screen=None)]
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    locator = ns['_vnf_button_locator'](widget, '_focus_list')
    owners = []
    assert ns['_vnf_live_button_action'](widget.action, '_focus_list', locator, screen_owner=owners) is widget.action
    assert owners == [None]
    owners = []
    assert ns['_vnf_live_button_action'](widget.action, '_focus_list', locator[:-1], screen_owner=owners) is None
    assert owners == []


def test_explicit_root_without_widget_ancestry_cannot_supply_execution_owner():
    e = engine(); ns = e.ns
    unrelated = e.add('unrelated'); actual = e.add('actual')
    widget = Button('Opaque', lambda: None)
    ns['renpy'].display.focus.focus_list = [NS(widget=widget, screen=actual)]
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    locator = ns['_vnf_button_locator'](widget, 'unrelated', root=unrelated)
    assert locator[1] is unrelated and locator[2] is None
    owners = []
    assert ns['_vnf_live_button_action'](widget.action, 'unrelated', locator, screen_owner=owners) is None
    assert owners == []


@pytest.mark.parametrize('change', ['same', 'other', 'to_bare', 'from_bare', 'missing'])
def test_published_opaque_owner_change_retires_admission_binding(change):
    from vnflight.decision import interaction_fingerprint
    e = engine(); ns = e.ns
    first, second = e.add('first'), e.add('second')
    widget = Button('Opaque', lambda: None)
    focus = NS(widget=widget, screen=None if change == 'from_bare' else first)
    ns['renpy'].display.focus.focus_list = [focus]
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    def publish():
        locator = ns['_vnf_button_locator'](widget, '_focus_list')
        return ns['_vnf_build_interactions']([dict(source='button', label='Opaque',
            screen='_focus_list', actions=['Function'], _displayable=widget,
            _action_obj=widget.action, _native_locator=locator)])[0]
    old = publish()
    if change == 'other': focus.screen = second
    elif change == 'to_bare': focus.screen = None
    elif change == 'from_bare': focus.screen = first
    elif change == 'missing': del focus.screen
    new = publish()
    assert old['id'] == new['id'] and old['index'] == new['index']
    if change == 'same':
        assert old['binding_revision'] == new['binding_revision']
    else:
        assert new['binding_revision'] > old['binding_revision']
        result = ns['_vnf_cmd_act']('act', dict(id=old['id'], nonce='old-owner',
            expected_interaction=interaction_fingerprint(old)))
        assert result['reason'] == 'stale_interaction'
        assert ns['_vnf_runtime']._vnf_native_action_queue is None
