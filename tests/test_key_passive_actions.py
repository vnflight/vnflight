"""Exact sibling periodic facts grant no authority to invoke those actions."""
from types import SimpleNamespace as NS

import pytest

from test_key_descriptors import setup, VERSIONS
from test_key_scan_routing import Button, register


def passive_environment(version='8.5.2'):
    p = setup(version)

    class Action:
        def periodic(self, st):
            raise AssertionError('discovery called periodic')

    classes = {name: type(name, (Action,), {
        '__call__': lambda self: pytest.fail('discovery called action')})
        for name in ('Return', 'ShowMenu', 'ToggleField', 'FileLoad',
                     'Rollback', 'Skip', 'FileSave', 'FileTakeScreenshot', 'Notify',
                     'FilePage', 'FilePageNext', 'FilePagePrevious')}
    p.renpy.ui = NS(Action=Action)
    p.renpy.store = NS(**classes)
    p.runtime.action_binding_types = {(False, id(classes[name])): (classes[name], name)
        for name in ('Return', 'ShowMenu', 'ToggleField', 'FileLoad')}
    prelude = p.runtime.key_route_prelude
    p.runtime.key_route_prelude = prelude[:4] + (
        p.ns['_vnf_key_function'](Action.periodic),) + prelude[5:]
    p.runtime.key_action_contracts = {}
    p.runtime.key_periodic_types = p.ns['_vnf_capture_key_periodic_types']()
    register(p, Button)
    p.renpy.config.keymap.update({name: [] for name in
        ('button_ignore', 'button_select', 'button_alternate', 'button_alternate_ignore')})
    p.Action, p.classes = Action, classes
    p.passive = p.ns['_vnf_key_periodic_passive']
    return p


@pytest.mark.parametrize('version', VERSIONS)
def test_quick_menu_siblings_are_passive_but_never_callable_keys(version):
    p = passive_environment(version)
    actions = [p.classes[name]() for name in p.classes]
    actions.append([p.classes['FileTakeScreenshot'](), p.classes['FileSave']()])
    buttons = []
    for action in actions:
        button = Button()
        button.action = action
        buttons.append(button)
        assert p.passive(action)
        assert not p.ns['_vnf_key_action_supported'](action)
    key = p.key('7')
    owner = p.frame(key, *buttons)
    assert p.consumer('7') == ((key, owner), None)


@pytest.mark.parametrize('change', ['subclass', 'instance', 'class_method', 'method_code',
                                  'getattribute', 'getattr', 'alias'])
def test_unknown_or_modified_periodic_facts_never_execute_lookup_or_callback(change, monkeypatch):
    p = passive_environment()
    cls = p.classes['Rollback']
    action = cls()
    def fail(*args):
        pytest.fail('untrusted callback or lookup ran')
    if change == 'subclass':
        action = type('Custom', (cls,), {})()
    elif change == 'instance':
        action.periodic = fail
    elif change == 'class_method':
        monkeypatch.setattr(cls, 'periodic', fail)
    elif change == 'method_code':
        monkeypatch.setattr(p.Action.periodic, '__code__', fail.__code__)
    elif change == 'getattribute':
        monkeypatch.setattr(cls, '__getattribute__', fail)
    elif change == 'getattr':
        monkeypatch.setattr(cls, '__getattr__', fail, raising=False)
    elif change == 'alias':
        replacement = type('Rollback', (p.Action,), {})
        p.renpy.store.Rollback = replacement
        action = replacement()
    assert not p.passive(action)
    button = Button()
    button.action = action
    p.frame(p.key('7'), button)
    assert p.consumer('7') == (None, 'unknown_key_routing')


@pytest.mark.parametrize('field', ['__getattribute__', '__getattr__', 'periodic'])
def test_capture_refuses_non_native_lookup_or_periodic_without_evaluating_it(field, monkeypatch):
    p = passive_environment()
    cls = p.classes['Skip']
    monkeypatch.setattr(cls, field, lambda *args: pytest.fail('capture evaluated custom method'), raising=False)
    captured = p.ns['_vnf_capture_key_periodic_types']()
    assert id(cls) not in captured


@pytest.mark.parametrize('change', ['keymap', 'keysym', 'longpress', 'modal'])
def test_inert_periodic_does_not_relax_other_button_guards(change):
    p = passive_environment()
    button = Button()
    button.action = p.classes['Skip']()
    if change == 'keymap':
        # Button.event reads its keymap only while focused (keysyms always), as
        # the shim's route does since 79932ff; the guard applies to a focused one.
        button.keymap = {'7': p.classes['Return']()}
        p.renpy.display.focus.get_focused = lambda: button
    elif change == 'keysym': button.keysym = '7'
    elif change == 'longpress': button.longpress_start = 1
    elif change == 'modal': button.style.modal = True
    p.frame(p.key('7'), button)
    assert p.consumer('7') == (None, 'unknown_key_routing')


def test_unfocused_button_keymap_leaves_the_key_to_the_screen():
    p = passive_environment()
    button = Button()
    button.action = p.classes['Skip']()
    button.keymap = {'7': p.classes['Return']()}
    screen_key = p.key('7')
    p.frame(screen_key, button)
    consumer, reason = p.consumer('7')
    assert reason is None and consumer[0] is screen_key


def test_execution_builds_fresh_periodic_evidence_instead_of_reusing_publication(monkeypatch):
    p = passive_environment()
    button = Button()
    button.action = p.classes['Rollback']()
    key = p.key('7')
    owner = p.frame(key, button)
    assert p.consumer('7', {}) == ((key, owner), None)
    monkeypatch.setattr(p.classes['Rollback'], 'periodic', lambda *a: pytest.fail('periodic executed'))
    assert p.consumer('7') == (None, 'unknown_key_routing')


def test_nested_optional_actions_preserve_one_bad_sibling(monkeypatch):
    p = passive_environment()
    action = p.classes['Rollback']()
    assert p.passive([None, [p.classes['FileTakeScreenshot'](), None, action]])
    monkeypatch.setattr(action, 'periodic', lambda *a: pytest.fail('periodic executed'))
    assert not p.passive([None, [p.classes['FileTakeScreenshot'](), None, action]])


@pytest.mark.parametrize('name', ['FilePage', 'FilePageNext', 'FilePagePrevious', 'Notify'])
@pytest.mark.parametrize('override', ['instance', 'class', 'subclass'])
def test_native_page_actions_get_only_unchanged_periodic_passivity(name, override, monkeypatch):
    p = passive_environment()
    cls = p.classes[name]
    action = cls()
    assert p.passive(action)
    assert not p.ns['_vnf_key_action_supported'](action)
    fail = lambda *a: pytest.fail('page callback executed')
    if override == 'instance': monkeypatch.setattr(action, 'periodic', fail)
    elif override == 'class': monkeypatch.setattr(cls, 'periodic', fail)
    else: action = type('CustomPage', (cls,), {})()
    assert not p.passive(action)


@pytest.mark.parametrize('nested', [False, True])
@pytest.mark.parametrize('method', ['function', 'descriptor'])
def test_registered_sdk_list_iteration_override_has_no_periodic_authority(nested, method, monkeypatch):
    p = passive_environment()
    class RevertableList(list):
        pass
    p.runtime.action_binding_types[(True, id(RevertableList))] = (RevertableList, 'list')
    sdk_list = RevertableList([p.classes['FileTakeScreenshot'](), p.classes['FileSave'](), p.classes['Notify']()])
    action = [None, sdk_list] if nested else sdk_list
    assert p.passive(action)
    calls = []
    def hostile(*args):
        calls.append('iteration')
        raise AssertionError('discovery ran patched SDK iteration')
    class Descriptor:
        def __get__(self, *args):
            calls.append('descriptor')
            raise AssertionError('discovery bound patched SDK iterator')
    monkeypatch.setattr(RevertableList, '__iter__', hostile if method == 'function' else Descriptor())
    assert not p.passive(action)
    assert calls == []
    button = Button()
    button.action = action
    p.frame(p.key('7'), button)
    assert p.consumer('7') == (None, 'unknown_key_routing')
    assert calls == []
