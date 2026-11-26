"""Choice authority, native row identity and completion must agree."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_modal_reachability import engine, sdk_node
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python
from test_visible_action_scrape import Return


RECORDED_SHAPES = json.loads((Path(__file__).parent / 'fixtures/recorded_choice_actions.json').read_text())


@pytest.mark.parametrize('tail', [[('at', 'force')], [('flags', ['setup'])], [('flags', {'setup': True})]])
def test_unsafe_choice_setup_refuses_before_any_write(tail):
    e = engine()
    store, attempt = e.ns['renpy'].store, {}
    store.at = 'plain'
    with pytest.raises(ValueError, match='Choice setup requires'):
        e.ns['_vnf_choice_setup_apply'](attempt, [('at', 'intermediate')] + tail)
    assert store.at == 'plain' and not hasattr(store, 'flags')
    assert 'setup' not in attempt


@pytest.mark.parametrize('partial', [False, True])
def test_choice_setup_abort_restores_only_its_writes_and_is_idempotent(partial):
    from test_shim_static import load_shim_functions
    class Store:
        existing = 'original'
        independent = 'original'
        @property
        def broken(self):
            return 'original'
        @broken.setter
        def broken(self, value):
            raise ValueError('Owned write failure')
    store, attempt = Store(), {}
    ns = load_shim_functions('_vnf_choice_setup_apply', '_vnf_finish_choice_attempt',
                             namespace={'renpy': NS(store=store)})
    settings = [('new', 1), ('existing', 'staged'), ('independent', 'staged')]
    if partial:
        with pytest.raises(ValueError, match='Owned write'):
            ns['_vnf_choice_setup_apply'](attempt, settings + [('broken', 'staged')])
    else:
        ns['_vnf_choice_setup_apply'](attempt, settings)
        ns['_vnf_choice_setup_apply'](attempt, settings)
    store.independent = 'game changed it'
    message = ns['_vnf_finish_choice_attempt'](attempt, False, 'Not selected')
    assert store.existing == 'original' and not hasattr(store, 'new')
    assert store.independent == 'game changed it'
    assert 'existing' in message and 'independent' in message
    store.existing = 'later'
    assert ns['_vnf_finish_choice_attempt'](attempt, False, 'Not selected') == message
    assert store.existing == 'later'


@pytest.mark.parametrize('outcome', ['legacy_same', 'legacy_changed', 'modern', 'corrupt', 'declined'])
def test_pending_reveal_load_preserves_loaded_store_or_keeps_failed_load_pending(outcome):
    """SDK6/7 restore before RestartContext; SDK8 unwinds before unfreeze_core."""
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    exec_shim_nodes([function_node(parse_shim_python(), name) for name in
                    ('_vnf_begin_observation', '_vnf_focus_snapshot_is_current',
                     '_vnf_cmd_load', '_vnf_is_load_success_exception', '_vnf_new_restore')], ns)
    ns['_vnf_uuid_module'] = NS(uuid4=lambda: 'owned-load')
    ns['vnf_player'].auto_skip_single_choice = False
    r.store.at, r.game.log = 'plain', object()
    original, leave = type(e.p.action)('force'), type(e.p.action)('leave')
    for action, label in ((original, 'Force'), (leave, 'Leave')):
        action.label, action.location = label, e.p.contexts[-1].current
    r.exports.has_screen = lambda name: name == 'nvl'
    r.loadsave = NS(list_slots=lambda: ['1-checkpoint'])
    ns['_vnf_client'].reset_bridge = lambda **kw: None

    class RestartContext(BaseException):
        pass

    class UnfreezeException(BaseException):
        def __init__(self, log):
            self.log = log

    ns['_VNF_LOAD_SUCCESS_EXCEPTIONS'] = (RestartContext, UnfreezeException)
    saved = 'other' if outcome == 'legacy_changed' else 'force'
    loaded_log = object()
    def restore_native_store():
        r.store.at, r.game.log = saved, loaded_log
        e.p.contexts[:] = [NS(current=('owned_loaded.rpy', 1))]
    def native_load(slot):
        assert slot == '1-checkpoint'
        if outcome.startswith('legacy'):
            restore_native_store()
            raise RestartContext()
        if outcome == 'modern':
            raise UnfreezeException(loaded_log)
        if outcome == 'corrupt':
            raise ValueError('Owned corrupt save')
        return None
    r.exports.load = native_load
    def native(items, screen='nvl'):
        root = e.add('nvl', label='Leave')
        root.scope['items'] = [('Force', original), ('Leave', leave)]
        root.child.action = leave
        menu = ns['_vnf_current_menu_context'][0]
        menu['choices'][0] = ns['_vnf_promote_choice'](
            menu['choices'][0], [('at', 'force')], 'Owned condition', reveal=True)
        req = ns['_vnf_request']
        req.action_nonce = 'pending-reveal'
        ns['_vnf_begin_observation'](1)
        ns['_vnf_finish_observation']()
        attempt = req.choice_attempt
        assert r.store.at == 'force' and attempt['setup']['state'] == 'pending'
        ns['_vnf_cmd_load']('load', {'slot': 'checkpoint', 'nonce': 'owned-load'})
        # A failed load must neither undo the reveal nor retire the accepted act.
        assert outcome in ('corrupt', 'declined')
        assert req.action_nonce == 'pending-reveal' and req.choice_attempt is attempt
        assert r.store.at == 'force' and attempt['setup']['state'] == 'pending'
        assert not any(row.get('nonce') == 'pending-reveal' for row in e.p.events)
        return 'leave'
    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    wrapper = ns['_vnf_make_menu_wrapper'](native)
    if outcome in ('corrupt', 'declined'):
        assert wrapper([('Force', 'force'), ('Leave', 'leave')], screen='nvl') == 'leave'
        assert r.store.at == 'force'  # The later native Leave consumed the revealed state.
    else:
        with pytest.raises(UnfreezeException if outcome == 'modern' else RestartContext):
            wrapper([('Force', 'force'), ('Leave', 'leave')], screen='nvl')
        if outcome == 'modern':
            restore_native_store()
        assert r.store.at == saved
        assert not any(row.get('command') == 'load' for row in e.p.events)
        attempt = ns['_vnf_runtime']._vnf_load_attempt
        assert attempt['log'] is loaded_log and attempt['receipt']['execution_pending']
        # The native after_load hook uses this exact-log settlement helper;
        # the preceding transfer alone cannot publish application.
        ns['_vnf_restore_for_loaded_log']()
        assert r.store.at == saved
    load_receipts = [row for row in e.p.events if row.get('command') == 'load']
    assert len(load_receipts) == 1
    assert load_receipts[0]['success'] is (outcome not in ('corrupt', 'declined'))
    assert load_receipts[0]['execution_pending'] is False


@pytest.mark.parametrize('outcome', ['return', 'none', 'error', 'changed_error', 'control'])
def test_native_choice_executor_retains_setup_across_nested_request_retirement(outcome):
    from test_autoskip_handover import EngineSignal
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    r.store.at, r.game.log = 'plain', object()
    attempt = ns['_vnf_request'].choice_attempt
    ns['_vnf_request'].action_nonce = 'owned-executor'
    def native_action():
        e.p.contexts.append(NS(current=('owned_child.rpy', 1)))
        try:
            ns['_vnf_clear_active_request']()
            assert ns['_vnf_request'].choice_attempt is not attempt
            assert r.store.at == 'force' and attempt['setup']['state'] == 'pending'
        finally:
            e.p.contexts.pop()
        if outcome == 'changed_error':
            r.store.at = 'native-change'
        if outcome in ('error', 'changed_error'):
            raise ValueError('Owned native failure')
        if outcome == 'control':
            raise EngineSignal()
        return None if outcome == 'none' else 'force'
    plan = dict(widget=object(), action=native_action, owner=None, kind='widget',
                error=None, value='force', pre_sets=(('at', 'force'),), frame={})
    if outcome in ('none', 'error', 'changed_error', 'control'):
        with pytest.raises(EngineSignal if outcome == 'control' else ValueError):
            ns['_vnf_run_menu_choice']('force', 'owned-executor', plan=plan)
    else:
        ns['_vnf_run_menu_choice']('force', 'owned-executor', plan=plan)
    assert r.store.at == ('force' if outcome in ('return', 'control') else
                          'native-change' if outcome == 'changed_error' else 'plain')
    assert attempt['setup']['state'] == ('committed' if outcome in ('return', 'control') else 'aborted')
    assert e.p.ends == (['force'] if outcome == 'return' else [])


@pytest.mark.parametrize('change', ['same', 'nested_child', 'root_replaced', 'owner_retired',
                                  'log_replaced', 'timeline_changed', 'store_replaced'])
def test_choice_setup_restore_requires_each_native_lifetime_owner(change):
    from test_shim_static import load_shim_functions
    root, owner = object(), object()
    contexts = [root, owner]
    store = NS(at='plain')
    r = NS(store=store, game=NS(log=object(), contexts=contexts, context=lambda: contexts[-1]))
    ns = load_shim_functions('_vnf_choice_setup_apply', '_vnf_finish_choice_attempt',
                             namespace={'renpy': r})
    attempt = {}
    ns['_vnf_choice_setup_apply'](attempt, [('at', 'force')])
    if change == 'nested_child':
        contexts.append(object())
    elif change == 'root_replaced':
        contexts[0] = object()  # A child can survive while rollback replaces the root.
    elif change == 'owner_retired':
        contexts.pop()
    elif change == 'log_replaced':
        r.game.log = object()
    elif change == 'timeline_changed':
        ns['_vnf_runtime'].timeline_serial += 1
    elif change == 'store_replaced':
        r.store = NS(at='force')
    ns['_vnf_finish_choice_attempt'](attempt, False, 'Not selected')
    assert store.at == ('plain' if change in ('same', 'nested_child') else 'force')
    if change == 'store_replaced':
        assert r.store.at == 'force'


def install_recorded_action_list(ns, original, store, shape=None):
    """Native list dispatch, including the state write after ChoiceReturn."""
    class SetField:
        def __init__(self, target, field, value):
            self.target, self.field, self.value = target, field, value
        def __call__(self):
            setattr(self.target, self.field, self.value)
    ns['_vnf_runtime'].action_binding_types[(False, id(SetField))] = (SetField, 'SetField')
    def run(action):
        if isinstance(action, (list, tuple)):
            result = None
            for part in action:
                value = run(part)
                if value is not None:
                    result = value
            return result
        return action() if action is not None else None
    ns['renpy'].run = run
    shape = RECORDED_SHAPES[0] if shape is None else shape
    factories = {'ChoiceReturn': lambda: original,
                 'SetField': lambda: SetField(store, shape['set_field'], shape['set_value'])}
    return [factories[part]() for part in shape['parts']]


@pytest.mark.parametrize('promoted', [False, True])
@pytest.mark.parametrize('shape', RECORDED_SHAPES)
def test_recorded_nvl_action_list_runs_every_part(promoted, shape):
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    ns['vnf_player'].auto_skip_single_choice = not promoted
    r.store.at, r.store.autosave_counter = 'plain', 0
    original = type(e.p.action)('force')
    original.label, original.location = 'Break the door', e.p.contexts[-1].current
    original.get_sensitive = lambda: not promoted
    actions = install_recorded_action_list(ns, original, r.store, shape)
    assert [type(a).__name__ for a in actions] == shape['parts']
    def native(items, screen='nvl'):
        root = e.add('nvl', label='Break the door')
        root.scope['items'] = [('Break the door', original)]
        root.child.action, root.child.sensitive = actions, not promoted
        menu = ns['_vnf_current_menu_context'][0] if promoted else ns['_vnf_autoskip'].resolve_menu
        if promoted:
            menu['choices'][0] = ns['_vnf_promote_choice'](dict(menu['choices'][0], disabled=True), [('at', 'force')], 'Owned class')
        plan = ns['_vnf_plan_choice'](menu, 1)
        assert plan['error'] is None, plan
        assert plan['action'] is actions
        assert r.store.at == 'plain' and r.store.autosave_counter == 0
        if promoted:
            ns['_vnf_run_menu_choice']('force', plan=plan)
        else:
            e.p.env['now'] = 12
            ns['_vnf_periodic_auto_resolve']()
        assert e.p.ends == ['force']
        assert r.store.autosave_counter == shape['set_value']
        assert r.store.at == ('force' if promoted else 'plain')
        return 'force'
    r.exports.has_screen = lambda name: name == 'nvl'
    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    ns['_vnf_make_menu_wrapper'](native)([('Break the door', 'force')], screen='nvl')


@pytest.mark.parametrize('covered', [False, True])
def test_adapter_promotion_bypasses_only_frozen_native_sensitivity(covered):
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    ns['vnf_player'].auto_skip_single_choice = False
    original = type(e.p.action)('force')
    original.label, original.location = 'Break the door', e.p.contexts[-1].current
    original.get_sensitive = lambda: False
    r.store.at = 'plain'

    def native(items, screen='choice'):
        root = e.add('choice', label='Break the door')
        root.scope['items'] = [('Break the door', original)]
        root.child.action = original
        root.child.sensitive = False
        menu = ns['_vnf_current_menu_context'][0]
        row = menu['choices'][0]
        # This is the explicit declaration made by an adapter, not permission
        # inferred from arbitrary setup flags on an ordinary row.
        menu['choices'][0] = ns['_vnf_promote_choice'](dict(row, disabled=True),
            [('at', 'force')], 'force unlocked')
        menu['pre_sets'] = {1: [('at', 'force')]}
        if covered:
            e.add('popup', modal=True)
        plan = ns['_vnf_plan_choice'](menu, 1)
        assert plan['verdict'] == ('covered' if covered else 'clipped')
        assert r.store.at == 'plain'
        if not covered:
            ns['_vnf_run_menu_choice']('force', plan=plan)
            assert r.store.at == 'force' and e.p.ends == ['force']
        return 'force'

    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    ns['_vnf_make_menu_wrapper'](native)([('Break the door', 'force')])


@pytest.mark.parametrize('defect', ['wrapped_callback', 'earlier_return', 'changed_return'])
def test_promotion_refuses_changed_or_wrapped_actions_before_setup(defect):
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    ns['vnf_player'].auto_skip_single_choice = False
    r.store.at = 'plain'
    calls = []
    original = type(e.p.action)('force')
    original.label, original.location = 'Break the door', e.p.contexts[-1].current
    original.get_sensitive = lambda: False

    def native(items):
        root = e.add('custom', label='Break the door')
        root.child.action = ([lambda: calls.append('callback'), original]
                             if defect != 'changed_return' else original)
        if defect == 'earlier_return':
            root.child.action.insert(0, Return('intermediate'))
        menu = ns['_vnf_current_menu_context'][0]
        menu['choices'][0] = ns['_vnf_promote_choice'](
            menu['choices'][0], [('at', 'force')], 'Owned unlocked class')
        if defect == 'changed_return':
            original.value = 'different branch'
        plan = ns['_vnf_plan_choice'](menu, 1)
        assert plan['error'] and plan['verdict'] == 'unavailable'
        req = ns['_vnf_request']
        req.action_nonce, req.obs_target = 'promotion-refusal', 1
        ns['_vnf_finish_observation']()
        assert r.store.at == 'plain' and calls == [] and e.p.ends == []
        return 'force'

    ns['_vnf_make_menu_wrapper'](native, public_name='menu')([('Break the door', original)])


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('block_all,selected', [(True, False), (True, True), (False, False), (False, True)])
def test_promotion_preserves_sdk_fixed_rollback_rules(version, block_all, selected):
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    ns['vnf_player'].auto_skip_single_choice = False
    r.store.at = 'plain'
    r.exports.in_fixed_rollback = lambda: True
    r.exports.roll_forward_info = lambda: 'force' if selected else 'other'
    r.game.persistent = NS(_chosen={})
    sdk = dict(renpy=r, Action=object)
    nodes = [sdk_node(version, name) for name in ('ChoiceActionBase', 'ChoiceReturn')]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<native SDK choice>', 'exec'), sdk)
    cls = sdk['ChoiceReturn']
    original = cls('Break the door', 'force', e.p.contexts[-1].current, block_all=block_all)
    # SDK6 has no frozen sensitivity attribute; its rollback rule is the same.
    original.sensitive = False
    ns['_vnf_runtime'].action_binding_types[(False, id(cls))] = (cls, 'ChoiceReturn')
    r.exports.is_sensitive = lambda action: action.get_sensitive()
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_apply_menu_augmenters')], ns)
    ns['_vnf_raw_menu_items'][0] = []
    def augment(ctx):
        row = ns['_vnf_promote_choice'](dict(ctx['choices'][0], disabled=True), [('at', 'force')], 'Owned unlocked class')
        row['index'] = 1
        ctx.update(choices=[row], value_map={1: 'force'}, next_idx=2)
        return ctx
    ns['_vnf_menu_augmenters'][:] = [(50, augment)]

    def native(items):
        root = e.add('custom', label='Break the door')
        root.child.action, root.child.sensitive = original, False
        req = ns['_vnf_request']
        req.action_nonce, req.obs_target = 'promotion-rollback', 1
        ns['_vnf_finish_observation']()
        permitted = selected and not block_all
        assert e.p.ends == (['force'] if permitted else [])
        assert r.store.at == ('force' if permitted else 'plain')
        assert bool(r.game.persistent._chosen) == permitted
        return 'force'

    ns['_vnf_make_menu_wrapper'](native, public_name='menu')([('Break the door', original)])


def test_auto_skip_does_not_trust_a_game_action_named_return():
    e = engine()
    ns = e.ns
    calls = []
    class Return:
        def __init__(self, value): self.value = value
        def __call__(self):
            calls.append('game mutation')
            return self.value
    def native(items):
        root = e.add('custom', label='Continue')
        root.child.action = Return('done')
        e.p.env['now'] = 12
        ns['_vnf_periodic_auto_resolve']()
        assert calls == [] and e.p.ends == []
        # Unknown game actions also count as other live controls. The bounded
        # observation grace must hand the menu back without running that action.
        e.p.env['now'] = 13.1
        ns['_vnf_periodic_auto_resolve']()
        assert calls == [] and e.p.ends == []
        assert ns['_vnf_request'].request_id is not None
        return 'done'
    ns['_vnf_make_menu_wrapper'](native, public_name='menu')([('Continue', 'done')])


@pytest.mark.parametrize('covered', [False, True])
def test_custom_menu_raw_returns_keep_their_rows_and_modal_cut(covered):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False

    def custom(items):
        root = e.add('custom', label='Different displayed caption')
        root.child.action = Return('shared')
        root.child.rect = (0, 0, 100, 20)
        if covered:
            e.add('popup', modal=True)
        menu = ns['_vnf_current_menu_context'][0]
        assert menu['frame']['legacy_rendered'] is False
        menu['frame']['called_screen'] = dict(screen='custom', layer=None)
        plan = ns['_vnf_plan_choice'](menu, 1)
        assert plan['verdict'] == ('covered' if covered else 'clipped')
        if not covered:
            ns['_vnf_run_menu_choice']('shared', plan=plan)
            assert e.p.ends == ['shared']
        return 'shared'

    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('Original caption', 'shared')])


def test_completion_uses_selected_row_after_projection_not_first_publish_index():
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    def custom(items):
        root = e.add('custom', label='Second')
        root.child.action = Return('second')
        menu = ns['_vnf_current_menu_context'][0]
        menu['frame']['called_screen'] = dict(screen='custom', layer=None)
        selected = dict(menu['choices'][1], index=1)
        menu.update(choices=[selected], value_map={1: 'second'})
        plan = ns['_vnf_plan_choice'](menu, 1)
        ns['_vnf_run_menu_choice']('second', plan=plan)
        return 'second'
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('First', 'first'), ('Second', 'second')])
    final = [event for event in e.p.events if event['type'] == 'choice_resolved']
    assert len(final) == 1 and final[0]['label'] == 'Second'
    assert final[0]['resolved_by'] == 'shim'


def test_index_and_raw_value_must_name_the_same_choice_before_setup():
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    def custom(items):
        root = e.add('custom', label='Second')
        root.child.action = Return('second')
        ns['_vnf_current_menu_context'][0]['frame']['called_screen'] = dict(screen='custom', layer=None)
        with pytest.raises(ValueError, match='changed'):
            ns['_vnf_prepare_menu_choice']('first', index=2)
        return 'second'
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('First', 'first'), ('Second', 'second')])


def test_generic_return_click_records_the_current_menu_completion():
    e = engine()
    ns = e.ns
    ns['renpy'].end_interaction = ns['renpy'].exports.end_interaction
    ns['vnf_player'].auto_skip_single_choice = False
    def custom(items):
        root = e.add('custom', label='Exit')
        root.child.action = Return('exit')
        e.publish()
        e.act('custom:Exit')
        assert e.p.ends == ['exit']
        return 'exit'
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('First', 'first'), ('Second', 'second')])
    final = [event for event in e.p.events if event['type'] == 'choice_resolved']
    assert len(final) == 1 and final[0]['resolved_by'] == 'shim'
    assert final[0]['label'] == 'Exit'
    assert not any(event['type'] == 'user_choice' for event in e.p.events)


@pytest.mark.parametrize('call_kind', ['positional', 'name', 'state', 'keyword_screen', 'explicit_tag', 'declared_tag'])
def test_custom_menu_observes_its_called_screen_never_a_matching_hud(call_kind):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    def custom(items):
        hud = e.add('custom', label='Unrelated')
        hud.child.action = Return('selected')
        menu = ns['_vnf_current_menu_context'][0]
        assert ns['_vnf_plan_choice'](menu, 1)['error']
        declared_tag = 'declared_choice' if call_kind == 'declared_tag' else 'custom'
        ns['renpy'].display.screen.get_screen_variant = lambda name: NS(tag=declared_tag, layer='screens')
        def called(_screen_name, **kwargs):
            assert _screen_name == 'custom'
            assert kwargs.get('name') == ('Display name' if call_kind == 'name' else None)
            assert kwargs.get('state') == ('Display state' if call_kind == 'state' else None)
            tag = kwargs.get('_tag', declared_tag)
            # show_screen replaces the previous displayable with the same tag.
            e.layers['screens'][:] = [entry for entry in e.layers['screens'] if entry.tag != tag]
            row = e.add(tag, label='Actual choice')
            row.child.action = Return('selected')
            plan = ns['_vnf_plan_choice'](menu, 1)
            assert plan['error'] is None and plan['widget'] is row.child
            ns['_vnf_run_menu_choice']('selected', plan=plan)
            return 'selected'
        wrapped = ns['_vnf_wrap_menu_call_screen'](called, 'renpy.call_screen')
        if call_kind == 'keyword_screen':
            return wrapped(_screen_name='custom')
        kwargs = {'name': 'Display name'} if call_kind == 'name' else (
            {'state': 'Display state'} if call_kind == 'state' else (
                {'_tag': 'explicit_choice'} if call_kind == 'explicit_tag' else {}))
        return wrapped('custom', **kwargs)
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('Actual choice', 'selected')])
    assert e.p.ends == ['selected']


@pytest.mark.parametrize('same_value', [False, True])
def test_completion_does_not_cross_a_second_interaction(same_value):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    # ui.interact's native entry, not a draw/restart callback, owns retirement.
    from test_shim_static import load_shim_functions
    ns = load_shim_functions('_vnf_wrap_interact_rewind_hold', namespace=ns)
    ns['_vnf_current_pause'] = lambda: None
    ns['_vnf_observe_rollback_resume'] = lambda: None
    ns['_vnf_claim_interact_rewind_hold'] = lambda: None
    def custom(items):
        menu = ns['_vnf_current_menu_context'][0]
        ns['_vnf_record_menu_click'](menu, Return('next'), 'next', 'Next')
        assert menu['frame']['resolved_by'] == 'shim'
        result = 'next' if same_value else 'picked'
        return ns['_vnf_wrap_interact_rewind_hold'](lambda **kw: result)(type='screen')
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('Pick', 'next' if same_value else 'picked')])
    final = [row for row in e.p.events if row['type'] == 'choice_resolved']
    assert len(final) == 1 and final[0]['resolved_by'] == 'user'
    assert final[0]['choice_resolver'] is None


@pytest.mark.parametrize('scope_tag,menu_tag', [('scoped', None), (None, 'menu_tag'), ('scoped', 'menu_tag')])
@pytest.mark.parametrize('delegated', [False, True])
def test_native_menu_uses_effective_scope_tag(scope_tag, menu_tag, delegated):
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    ns['vnf_player'].auto_skip_single_choice = False
    r.exports.menu_args = ()
    r.exports.menu_kwargs = {'_tag': menu_tag} if menu_tag else {}
    r.exports.get_menu_args = lambda: ((), r.exports.menu_kwargs)
    original = type(e.p.action)('selected')
    original.label, original.location = 'Pick', e.p.contexts[-1].current

    def native(items, scope=None):
        _, kwargs = r.exports.get_menu_args()
        effective = dict(scope or {})
        effective.update(kwargs)
        hud = e.add('choice', label='Pick')
        hud.child.action = type(original)('selected')
        hud.child.action.label, hud.child.action.location = original.label, original.location
        hud.scope['items'] = [('Pick', hud.child.action)]
        actual = e.add(effective['_tag'], label='Pick')
        actual.child.action = original
        actual.scope['items'] = [('Pick', original)]
        plan = ns['_vnf_plan_choice'](ns['_vnf_current_menu_context'][0], 1)
        assert plan['error'] is None and plan['widget'] is actual.child
        ns['_vnf_run_menu_choice']('selected', plan=plan)
        return 'selected'

    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    wrapped = ns['_vnf_make_menu_wrapper'](native)
    if delegated:
        def custom(items, **kwargs):
            return wrapped(items, **kwargs)
        outer = ns['_vnf_make_menu_wrapper'](custom, public_name='menu')
    else:
        outer = wrapped
    outer([('Pick', 'selected')], scope={'_tag': scope_tag})
    assert e.p.ends == ['selected']


@pytest.mark.parametrize('mode', ['reordered', 'missing', 'duplicate', 'handover', 'removed_action', 'collapsed_rows',
                                 'prefix', 'color', 'translated', 'raw_relabelled', 'raw_renumbered'])
def test_delegated_renderer_preserves_row_identity_and_late_handover(mode):
    from test_visible_action_scrape import Button
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = mode == 'handover'
    selected = []

    def native(items):
        root = e.add('choice')
        entries, buttons = [], []
        for label, value in items:
            action = value if isinstance(value, type(e.p.action)) else type(e.p.action)(value)
            action.label, action.location = label, e.p.contexts[-1].current
            entries.append((label, action))
            button = Button(label, action)
            buttons.append(button)
        root.scope['items'] = entries
        root.children, root.child = buttons, buttons[-1]
        if mode == 'handover':
            before = ns['_vnf_autoskip'].resolve_menu
            ns['_vnf_autoskip'].handover()
            assert ns['_vnf_current_menu_context'][0] is before
        menu = ns['_vnf_current_menu_context'][0]
        plan = ns['_vnf_plan_choice'](menu, 2 if mode in ('removed_action', 'collapsed_rows') else 1)
        if mode in ('missing', 'duplicate', 'removed_action', 'collapsed_rows', 'raw_relabelled', 'raw_renumbered'):
            assert plan['error'] and plan['verdict'] == 'unavailable'
        else:
            assert plan['error'] is None
            selected.append(plan['action'].label)
            ns['_vnf_run_menu_choice'](0, plan=plan)
        return 0

    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    delegate = ns['_vnf_make_menu_wrapper'](native)
    def custom(items):
        rendered = list(reversed(items))
        if mode == 'missing':
            rendered = rendered[:1]
        elif mode == 'duplicate':
            rendered.append(items[0])
        elif mode in ('removed_action', 'collapsed_rows'):
            rendered = [tuple([items[0][0], items[0][1]])]
        elif mode in ('prefix', 'color', 'translated', 'raw_relabelled'):
            labels = {'prefix': lambda text: 'Drawn ' + text,
                      'color': lambda text: '{color=#f00}' + text + '{/color}',
                      'translated': lambda text: {'Left': 'Lewo', 'Right': 'Prawo'}[text],
                      'raw_relabelled': lambda text: 'Raw ' + text}
            rendered = [(labels[mode](label), value) for label, value in rendered]
        elif mode == 'raw_renumbered':
            rendered = [(label, index) for index, (label, value) in enumerate(rendered)]
        return delegate(rendered)
    items = [('Left', 0)] if mode == 'handover' else [('Left', 0), ('Right', 0)]
    if mode == 'removed_action':
        items = [('Left', type(e.p.action)(0)), ('Left', type(e.p.action)(0))]
    elif mode == 'collapsed_rows':
        items = [('Left', 0), ('Left', 0)]
    elif mode in ('prefix', 'color', 'translated'):
        items = [('Left', type(e.p.action)(0)), ('Right', type(e.p.action)(0))]
    elif mode in ('raw_relabelled', 'raw_renumbered'):
        items = [('Left', 0), ('Right', 1)]
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')(items)
    expected = {'prefix': 'Drawn Left', 'color': '{color=#f00}Left{/color}',
                'translated': 'Lewo', 'raw_relabelled': 'Raw Left'}.get(mode, 'Left')
    assert selected == ([] if mode in ('missing', 'duplicate', 'removed_action', 'collapsed_rows',
                                      'raw_relabelled', 'raw_renumbered') else [expected])


@pytest.mark.parametrize('ending', ['other', 'same', 'jump', 'refused', 'error', 'no_nonce', 'report_error',
                                  'jump_report_error'])
def test_setup_completion_distinguishes_menu_return_from_refusal(ending):
    from test_autoskip_handover import EngineSignal
    engine_signal = EngineSignal()
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    ns['vnf_player'].auto_skip_single_choice = False
    r.store.at = 'plain'
    redraws, attempts = [], []
    r.restart_interaction = lambda: redraws.append(r.store.at)
    if ending == 'report_error':
        def broken_report(*args):
            raise ValueError('Owned receipt failure after native return')
        ns['_vnf_report_menu_outcome_for_pending_choice'] = broken_report
    if ending == 'jump_report_error':
        push = ns['_vnf_client'].push_event
        def broken_receipt(row):
            if row.get('nonce') == 'owned-attempt':
                raise RuntimeError('Owned receipt failure during Jump')
            return push(row)
        ns['_vnf_client'].push_event = broken_receipt
    def native(items):
        request = ns['_vnf_request']
        request.action_nonce, request.obs_target = 'owned-attempt', 1
        if ending == 'no_nonce':
            request.action_nonce = None
        attempt = request.choice_attempt
        attempts.append(attempt)
        ns['_vnf_choice_setup_apply'](attempt, [('at', 'force')])
        if ending in ('jump', 'jump_report_error'):
            raise engine_signal
        if ending == 'error':
            raise ValueError('Owned native error')
        if ending == 'refused':
            ns['_vnf_report_pending_choice'](False, 'Owned refusal')
            assert r.store.at == 'plain' and redraws == ['plain']
            ns['_vnf_report_pending_choice'](False, 'Repeated refusal')
            assert redraws == ['plain']
        return 'force' if ending == 'same' else 'leave'
    wrapped = ns['_vnf_make_menu_wrapper'](native)
    if ending in ('jump', 'jump_report_error', 'error'):
        with pytest.raises(ValueError if ending == 'error' else EngineSignal) as exc:
            wrapped([('Force', 'force'), ('Leave', 'leave')])
        if ending != 'error':
            assert exc.value is engine_signal
    else:
        wrapped([('Force', 'force'), ('Leave', 'leave')])
    kept = ending in ('other', 'same', 'jump', 'no_nonce', 'report_error', 'jump_report_error')
    assert r.store.at == ('force' if kept else 'plain')
    assert attempts[0]['setup']['state'] == ('kept' if kept else 'aborted')
    assert redraws == ([] if kept else ['plain'])
    receipts = [row for row in e.p.events if row.get('nonce') == 'owned-attempt']
    if ending in ('no_nonce', 'report_error', 'jump_report_error'):
        assert receipts == []
        return
    assert len(receipts) == 1
    assert receipts[0]['success'] is (ending == 'same')
    if kept and ending != 'same':
        assert 'setup kept after another input' in receipts[0]['error']


@pytest.mark.parametrize('written,later', [(True, 1), (1, True), (1, 1.0)])
def test_setup_restoration_does_not_conflate_equal_values_of_different_types(written, later):
    e = engine()
    r, attempt = e.ns['renpy'], {}
    r.store.at = 'original'
    e.ns['_vnf_choice_setup_apply'](attempt, [('at', written)])
    r.store.at = later
    message = e.ns['_vnf_finish_choice_attempt'](attempt, False, 'Refused')
    assert type(r.store.at) is type(later) and r.store.at == later
    assert 'Kept later game changes (at)' in message


@pytest.mark.parametrize('owner', ['current', 'nested_context', 'new_attempt', 'already_present'])
def test_restore_invalidates_focus_but_redraws_only_its_current_attempt(owner):
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    stale, redraws = [], []
    ns['_vnf_mark_focus_snapshot_stale'] = lambda: stale.append(True)
    r.restart_interaction = lambda: redraws.append(r.store.at)
    r.store.at = 'force' if owner == 'already_present' else 'plain'
    attempt = {}
    ns['_vnf_request'].choice_attempt = attempt
    ns['_vnf_choice_setup_apply'](attempt, [('at', 'force')])
    if owner == 'nested_context':
        e.p.contexts.append(NS(current=('nested', 1)))
    if owner == 'new_attempt':
        ns['_vnf_request'].choice_attempt = {}
    message = ns['_vnf_finish_choice_attempt'](attempt, False, 'Owned refusal')
    assert stale == ([] if owner == 'already_present' else [True])
    assert redraws == (['plain'] if owner == 'current' else [])
    if owner == 'already_present':
        assert r.store.at == 'force' and 'already present (at)' in message
        assert 'restored' not in message


@pytest.mark.parametrize('promoted', [False, True])
def test_multiple_native_returns_never_resolve_a_choice(promoted):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    original = type(e.p.action)('last')
    original.label, original.location = 'Last', e.p.contexts[-1].current
    def native(items):
        root = e.add('custom', label='Last')
        root.child.action = [Return('first'), original]
        menu = ns['_vnf_current_menu_context'][0]
        if promoted:
            menu['choices'][1] = ns['_vnf_promote_choice'](menu['choices'][1], [('at', 'force')], 'Owned class')
        for index in (1, 2):
            assert ns['_vnf_plan_choice'](menu, index)['error']
        return 'last'
    ns['_vnf_make_menu_wrapper'](native, public_name='menu')([('First', 'first'), ('Last', original)])
    assert e.p.ends == []


def test_missing_promoted_widget_cannot_bypass_validation_of_its_action_list():
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    original = type(e.p.action)('force')
    def native(items):
        menu = ns['_vnf_current_menu_context'][0]
        menu['choices'][0] = ns['_vnf_promote_choice'](menu['choices'][0], [('at', 'force')], 'Owned class')
        assert ns['_vnf_plan_choice'](menu, 1)['error']
        assert not hasattr(ns['renpy'].store, 'at')
        return 'force'
    ns['_vnf_make_menu_wrapper'](native, public_name='menu')([('Force', original)])


@pytest.mark.parametrize('after_draw', ['native_list', 'own_modal', 'lower_modal', 'callback', 'still_absent',
                                      'changed_action', 'changed_setup', 'changed_frame', 'no_draw',
                                      'context_changed', 'request_cleared', 'resync_reissued',
                                      'covered_screen', 'covered_child', 'execution_error', 'execution_changed',
                                      'no_grant', 'disabled_widget', 'insensitive_owner'])
def test_declared_reveal_waits_for_native_list_and_rechecks_its_identity(after_draw):
    from test_visible_action_scrape import Button
    e = engine()
    ns, r = e.ns, e.ns['renpy']
    exec_shim_nodes([function_node(parse_shim_python(), name) for name in
                    ('_vnf_begin_observation', '_vnf_focus_snapshot_is_current')], ns)
    ns['vnf_player'].auto_skip_single_choice = False
    r.store.at, r.store.autosave_counter = 'plain', 0
    original, leave = type(e.p.action)('force'), type(e.p.action)('leave')
    for action, label in ((original, 'Force'), (leave, 'Leave')):
        action.label, action.location = label, e.p.contexts[-1].current
    callbacks, redraws, native_calls = [], [], []
    r.restart_interaction = lambda: redraws.append(True)
    def native(items, screen='nvl'):
        if after_draw == 'lower_modal':
            e.add('below', modal=True)
        root = e.add('nvl', label='Leave', modal=after_draw == 'own_modal')
        root.scope['items'] = [('Force', original), ('Leave', leave)]
        root.child.action = leave
        menu = ns['_vnf_current_menu_context'][0]
        menu['choices'][0] = ns['_vnf_promote_choice'](
            menu['choices'][0], [('at', 'force')], 'Owned condition', reveal=after_draw != 'no_grant')
        if after_draw == 'insensitive_owner':
            root.screen.sensitive = False
        if after_draw == 'covered_screen':
            e.add('above', modal=True)
        if after_draw == 'covered_child':
            root.child.style = NS(modal=True)
        plan = ns['_vnf_plan_choice'](menu, 1)
        if after_draw.startswith('covered_') or after_draw in ('no_grant', 'insensitive_owner'):
            assert plan['error'] and plan['kind'] != 'reveal'
            assert r.store.at == 'plain' and not redraws and not e.p.ends
            return 'leave'
        assert plan['kind'] == 'reveal' and plan['error'] is None, plan
        assert r.store.at == 'plain'
        with pytest.raises(ValueError, match='revealed'):
            ns['_vnf_run_menu_choice']('force', plan=plan)
        e.publish()
        assert any(row.get('display_label') == 'Force' and not row.get('disabled')
                   for row in ns['_vnf_runtime']._vnf_current_interactions)
        req = ns['_vnf_request']
        req.action_nonce = 'reveal-act'
        ns['_vnf_begin_observation'](1)
        ns['_vnf_finish_observation']()
        assert r.store.at == 'force' and e.p.ends == [] and redraws == [True]
        assert req.obs_deadline == e.p.env['now'] + 5
        ns['_vnf_finish_observation']()  # No draw yet: never run captured actions.
        assert e.p.ends == [] and redraws == [True]
        if after_draw in ('context_changed', 'request_cleared', 'resync_reissued'):
            if after_draw == 'context_changed':
                e.p.contexts.append(NS(current=('owned_child.rpy', 1)))
                try:
                    ns['_vnf_finish_observation']()
                finally:
                    e.p.contexts.pop()
            elif after_draw == 'resync_reissued':
                ns['_vnf_client']._get = lambda path: {'pending': None}
                ns['_vnf_cmd_resync']('resync', {'nonce': 'resync-review'})
            else:
                ns['_vnf_clear_active_request']()
            receipts = [row for row in e.p.events if row.get('nonce') == 'reveal-act'
                        and row.get('execution_pending') is False]
            assert len(receipts) == 1 and receipts[0]['success'] is False
            assert 'Choice setup restored (at)' in receipts[0]['error']
            assert not e.p.ends and r.store.at == 'plain'
            return 'leave'
        if after_draw == 'no_draw':
            e.p.env['now'] += 6
        else:
            r.display.focus.focus_list = []  # take_focuses replaces it on draw.
        if after_draw != 'still_absent':
            shown = original
            if after_draw == 'changed_action':
                shown = type(original)('force')
                shown.label, shown.location = original.label, original.location
                root.scope['items'][0] = ('Force', shown)
            actions = install_recorded_action_list(ns, shown, r.store)
            if after_draw == 'callback':
                actions.insert(0, lambda: callbacks.append('bad'))
            if after_draw == 'changed_setup':
                r.store.at = 'changed'
            if after_draw == 'changed_frame':
                menu['frame'] = dict(menu['frame'])
            button = Button('Force', actions)
            button.sensitive = after_draw != 'disabled_widget'
            root.children.append(button)
            if after_draw.startswith('execution_'):
                def fail_native(action, owner, focus_plan=None, activate_widget=None, external_urls=None):
                    assert action is actions and owner is root
                    assert focus_plan is None  # This list has no focus-capture actions.
                    assert activate_widget is button
                    assert external_urls == []
                    native_calls.append(action)
                    if after_draw == 'execution_changed':
                        r.store.at = 'game-change'
                    raise ValueError('Owned native failure')
                ns['_vnf_run_button_action'] = fail_native
        # A real draw publishes the refreshed screen. The fake engine's IO
        # boundary leaves the same menu frame and gives the planner its tree.
        if after_draw.startswith('execution_'):
            with pytest.raises(ValueError, match='Owned native failure'):
                ns['_vnf_finish_observation']()
        else:
            ns['_vnf_finish_observation']()
        assert callbacks == []
        assert native_calls == ([actions] if after_draw.startswith('execution_') else [])
        accepted = after_draw in ('native_list', 'own_modal', 'lower_modal')
        assert e.p.ends == (['force'] if accepted else [])
        assert r.store.autosave_counter == (1 if accepted else 0)
        if not accepted:
            receipt = next(row for row in reversed(e.p.events)
                           if row.get('nonce') == 'reveal-act' and row.get('success') is False)
            assert ('Kept later game changes (at)' if after_draw in ('changed_setup', 'execution_changed')
                    else 'Choice setup restored (at)') in receipt['error']
            if after_draw.startswith('execution_'):
                assert 'Owned native failure' in receipt['error']
                assert receipt['mutation_may_have_applied'] is True
                assert receipt['retry_safe'] is False
        expected_at = ('changed' if after_draw == 'changed_setup' else
                       'game-change' if after_draw == 'execution_changed' else 'force' if accepted else 'plain')
        assert r.store.at == expected_at
        return 'leave'
    r.exports.has_screen = lambda name: name == 'nvl'
    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    ns['_vnf_make_menu_wrapper'](native)([('Force', 'force'), ('Leave', 'leave')], screen='nvl')


@pytest.mark.parametrize('ambiguous', [False, True])
def test_refused_choice_is_published_without_a_selectable_number(ambiguous):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    def custom(items):
        root = e.add('custom', label='Pick')
        root.child.action = Return('pick')
        root.child.sensitive = ambiguous
        menu = ns['_vnf_current_menu_context'][0]
        menu['frame']['called_screen'] = dict(screen='custom', layer=None)
        if ambiguous:
            from test_visible_action_scrape import Button
            root.children.append(Button('Another', Return('pick')))
        e.publish()
        state = e.p.bridge.get_state()['game_state']
        row = next(row for row in state['interactions'] if row['source'] == 'choice')
        assert row['disabled'] is True and row['index'] is None
        assert e.p.ends == []
        return 'pick'
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('Pick', 'pick')])


def test_legacy_ui_returns_uses_the_captured_sdk_function_identity():
    import functools
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    returns = lambda value: value
    ns['_vnf_runtime'].action_binding_types[('ui_returns',)] = returns
    ns['_vnf_runtime'].action_binding_types[(False, id(functools.partial))] = (functools.partial, 'Partial')
    def custom(items):
        root = e.add('custom', label='Pick')
        root.child.action = functools.partial(returns, 'pick')
        menu = ns['_vnf_current_menu_context'][0]
        menu['frame']['called_screen'] = dict(screen='custom', layer=None)
        plan = ns['_vnf_plan_choice'](menu, 1)
        assert plan['error'] is None
        ns['_vnf_run_menu_choice']('pick', plan=plan)
        return 'pick'
    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('Pick', 'pick')])
    assert e.p.ends == ['pick']
    impostor = functools.partial(lambda value: value, 'pick')
    assert ns['_vnf_choice_action_kinds'](impostor) == ['callback']
