import ast
import pytest

from test_shim_static import load_shim_functions, parse_shim_python, function_node


def test_click_publication_preserves_locator_and_optional_act_identity():
    ns = load_shim_functions('_vnf_queue_native_click')
    action = object()
    locator = ('confirm', object(), (0,), object())
    ns['_vnf_queue_native_click'](action, 'Confirm', 'confirm', native_locator=locator)
    assert ns['_vnf_pending_click'] == dict(label='Confirm', screen='confirm', native_locator=locator,
        interaction_owner=ns['_vnf_context_token']())
    assert ns['_vnf_runtime']._vnf_native_action_queue is action
    assert ns['_vnf_runtime']._vnf_pending_click_action is action
    ns = load_shim_functions('_vnf_queue_native_click')
    next_action = object()
    ns['_vnf_queue_native_click'](next_action, 'Next', 'save', nonce='new', navigation_nonce=None, native_locator=locator)
    assert ns['_vnf_pending_click'] == dict(label='Next', screen='save', nonce='new', navigation_nonce=None, native_locator=locator,
        interaction_owner=ns['_vnf_context_token']())
    assert ns['_vnf_runtime']._vnf_native_action_queue is next_action
    assert ns['_vnf_runtime']._vnf_pending_click_action is next_action


@pytest.mark.parametrize('identity', [{}, {'native_locator': None}])
@pytest.mark.parametrize('pending', [False, True])
def test_unlocated_click_refuses_before_any_queue_write(identity, pending):
    ns = load_shim_functions('_vnf_queue_native_click')
    runtime = ns['_vnf_runtime']
    action, click = object(), dict(label='previous')
    runtime._vnf_native_action_queue = action if pending else None
    runtime._vnf_pending_click_action = action if pending else None
    runtime._vnf_pending_click = click if pending else None
    before = (runtime._vnf_native_action_queue, runtime._vnf_pending_click_action,
              runtime._vnf_pending_click)
    with pytest.raises(ValueError, match='not queued: native_locator is required'):
        ns['_vnf_queue_native_click'](object(), 'Confirm', 'confirm', **identity)
    after = (runtime._vnf_native_action_queue, runtime._vnf_pending_click_action,
             runtime._vnf_pending_click)
    assert all(a is b for a, b in zip(before, after))


def test_click_producers_delegate_the_complete_publication():
    module = parse_shim_python()
    fields = {'_vnf_native_action_queue', '_vnf_pending_click_action', '_vnf_pending_click'}
    for name in ('_vnf_cmd_act_button', '_vnf_execute_button_observation'):  # The act's click.
        fn = function_node(module, name)
        assert not [node for node in ast.walk(fn)
                    if isinstance(node, (ast.Name, ast.Attribute))
                    and isinstance(node.ctx, ast.Store)
                    and getattr(node, 'id', getattr(node, 'attr', None)) in fields]
        assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                   and node.func.id == '_vnf_queue_native_click' for node in ast.walk(fn))


def test_navigation_classification_uses_the_shared_rule():
    module = parse_shim_python()
    fn = function_node(module, '_vnf_cmd_act_button')
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id == '_vnf_navigation_nonce' for node in ast.walk(fn))
    rule = load_shim_functions('_vnf_navigation_nonce')['_vnf_navigation_nonce']
    assert rule(dict(type='nav'), 'same') == 'same'
    for interaction in ({}, dict(type='choice'), dict(type='nav', story_entry=True),
                        dict(type='nav', wait_after_action=True)):
        assert rule(interaction, 'same') is None
