"""Native bound methods name a receiver/function; custom callables do not."""
import copy

import pytest

from test_action_binding_snapshot import bound_surface, VERSIONS
from test_action_binding_revision import surface, current
from test_binding_support_guidance import public
from sdk_action_bindings import install
from vnflight import handlers


class Receiver:
    def __init__(self, name, effects): self.name, self.effects = name, effects
    def first(self, item, flag=None): self.effects.append((self.name, 'first', item, flag))
    def second(self, item, flag=None): self.effects.append((self.name, 'second', item, flag))
    def __eq__(self, other): return True


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('change', ['same', 'receiver', 'function', 'args', 'kwargs', 'metadata', 'lambda'])
def test_actual_sdk_gate_requires_exact_method_invocation(version, change):
    p = bound_surface(version)
    owner, other = Receiver('A', p.effects), Receiver('B', p.effects)
    p.widget.action = p.sdk.Function(owner.first, 'item', flag='flag')
    locator = p.ns['_vnf_button_locator'](p.widget, 'inventory')
    action = p.sdk.Function(
        other.first if change == 'receiver' else owner.second if change == 'function'
        else (lambda item, flag=None: None) if change == 'lambda' else owner.first,
        'changed' if change == 'args' else 'item', flag='changed' if change == 'kwargs' else 'flag',
        _update_screens=change != 'metadata')
    p.widget.action = action
    result = p.ns['_vnf_live_button_action'](action, 'inventory', locator)
    assert result is (action if change == 'same' else None)
    if result: result()
    assert p.effects == ([('A', 'first', 'item', 'flag')] if change == 'same' else [])


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('field', ['callable', 'args', 'kwargs'])
def test_retained_function_mutation_is_not_hidden_by_method_evidence(version, field):
    p = bound_surface(version); owner = Receiver('A', p.effects)
    action = p.sdk.Function(owner.first, 'item', flag='flag')
    record = p.ns['_vnf_capture_action_binding'](action)
    if field == 'callable': action.callable = owner.second
    elif field == 'args': action.args = ('other',)
    else: action.kwargs['flag'] = 'other'
    assert p.ns['_vnf_assess_action_binding'](record, action) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
def test_custom_callable_method_attributes_do_not_grant_native_evidence(version):
    p = bound_surface(version); owner = Receiver('A', p.effects)
    class Impostor:
        __self__ = owner
        __func__ = Receiver.first
        def __call__(self, *args, **kw): pass
        def __eq__(self, other): return True
    old, fresh = p.sdk.Function(Impostor()), p.sdk.Function(Impostor())
    record = p.ns['_vnf_capture_action_binding'](old)
    assert record[3][0][1][0] == 'opaque_callable'
    assert p.ns['_vnf_assess_action_binding'](record, fresh) == 'unverified'


def test_native_method_wrapper_around_custom_callable_is_not_native_function_evidence():
    import types
    p = bound_surface('8.5.2')
    class Custom:
        def __call__(self, receiver): pass
    custom, receiver = Custom(), object()
    old, fresh = p.sdk.Function(types.MethodType(custom, receiver)), p.sdk.Function(types.MethodType(custom, receiver))
    record = p.ns['_vnf_capture_action_binding'](old)
    assert record[3][0][1][0] == 'opaque_callable'
    assert p.ns['_vnf_assess_action_binding'](record, fresh) == 'unverified'


@pytest.mark.parametrize('field', ['args', 'kwargs', 'update_screens'])
def test_arbitrary_equality_is_not_executed_to_classify_a_method(field):
    p = bound_surface('7.5.2'); owner = Receiver('A', p.effects)
    calls = []
    class UnequalTuple(tuple):
        def __eq__(self, other): calls.append('eq'); return False
        def __ne__(self, other): calls.append('ne'); return True
    class UnequalDict(dict):
        def __eq__(self, other): calls.append('eq'); return False
        def __ne__(self, other): calls.append('ne'); return True
    class UnequalFlag:
        def __eq__(self, other): calls.append('eq'); return False
        def __ne__(self, other): calls.append('ne'); return True
    old, fresh = p.sdk.Function(owner.first, 'item', flag='flag'), p.sdk.Function(owner.first, 'item', flag='flag')
    if field == 'args': old.args, fresh.args = UnequalTuple(old.args), UnequalTuple(fresh.args)
    elif field == 'kwargs': old.kwargs, fresh.kwargs = UnequalDict(old.kwargs), UnequalDict(fresh.kwargs)
    else: old.update_screens = fresh.update_screens = UnequalFlag()
    record = p.ns['_vnf_capture_action_binding'](old)
    assert p.ns['_vnf_assess_action_binding'](record, fresh) == 'unverified'
    assert calls == []
    assert p.ns['_vnf_binding_policy_refusal']('unverified') == 'binding_unproven'
    p.ns['vnf_player'].strict_action_bindings = False
    assert p.ns['_vnf_binding_policy_refusal']('unverified') is None


def test_legacy_inherited_dictionary_equality_is_not_waived():
    p = bound_surface('6.99.12'); owner = Receiver('A', p.effects)
    old, fresh = p.sdk.Function(owner.first, 'item'), p.sdk.Function(owner.first, 'item')
    old.extra, fresh.extra = 'one', 'two'
    assert p.ns['_vnf_assess_action_binding'](p.ns['_vnf_capture_action_binding'](old), fresh) == 'changed'


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_later_custom_function_equality_is_not_waived(version, monkeypatch):
    p = bound_surface(version); owner = Receiver('A', p.effects)
    old, fresh = p.sdk.Function(owner.first, 'item'), p.sdk.Function(owner.first, 'item')
    old.extra, fresh.extra = 'one', 'two'
    record = p.ns['_vnf_capture_action_binding'](old)
    def cannot_run(a, b): raise AssertionError('Equality is not observational')
    monkeypatch.setattr(p.sdk.Function, '__eq__', cannot_run)
    assert p.ns['_vnf_assess_action_binding'](record, fresh) == 'changed'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('changed', [False, True])
def test_actual_public_rescrape_preserves_only_same_method_binding(version, changed):
    e, _, root, _, effects = surface(); sdk = install(e.ns, version)
    owner, other = Receiver('A', effects), Receiver('B', effects)
    root.child.action = sdk.Function(owner.first, 'item', flag='flag'); e.publish()
    old = copy.deepcopy(current(e))
    ctx, posts = public(e)
    handlers.handle_state(ctx, {'brief': False})
    root.child.action = sdk.Function(other.first if changed else owner.first, 'item', flag='flag')
    e.publish()
    assert (current(e)['binding_revision'] == old['binding_revision']) is (not changed)
    if not changed:
        def post(path, command, **kw):
            posts.append(command)
            result = e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
            assert not result or result.get('success') is not False
            return 200, dict(ok=True, success=True, action_id=1, transaction_state='accepted', pending=True)
        ctx.client._post = post
    result = handlers.handle_act(ctx, {'target': '1', 'wait': False})
    if changed:
        assert result['reason'] == 'stale_numbered_surface' and posts == []
    else:
        assert result.get('ok') and len(posts) == 1
        e.ns['_vnf_execute_native_action_once']()
    assert effects == ([] if changed else [('A', 'first', 'item', 'flag')])
