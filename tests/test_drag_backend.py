"""Drag ownership/evidence tests; native equivalence is gated separately."""
from types import SimpleNamespace as NS
from pathlib import Path
import re
import textwrap

import pytest

from test_shim_static import load_shim_functions
from sdk_drag_native import engine_drag


def _drag_binding_publication():
    """Actual binding/live helpers; only native tree and routing facts supplied."""
    root, widget, group, owner, context = (object() for _ in range(5))
    callback = object()
    facts = dict(widget=widget, group=group, owner=owner, roles=('drag_source',),
                 min_overlap=0, members=((widget, (100, 100, 80, 80), (callback,), True),))
    current = dict(facts)
    scope = [context]
    route = [True]
    runtime = NS(action_binding_rows={}, action_binding_serial=0, timeline_serial=1,
                 _vnf_current_interactions=[], _vnf_interaction_raw_refs={})
    tree = {id(root): [widget, group], id(widget): [], id(group): []}
    native_environment = {
            '_vnf_runtime': runtime, '_vnf_preresolve': NS(steps=[]),
            '_vnf_text': str, '_vnf_native_pending': lambda: False,
            'renpy': NS(game=NS(context=lambda: scope[0])),
            '_vnf_drag_hooks_current': lambda: True,
            '_vnf_screen_input_snapshot': lambda: ([('screens', 'board', root, owner, True)],),
            '_vnf_locator_reachable': lambda *args: True,
            '_vnf_focus_snapshot_is_current': lambda: True,
            '_vnf_displayable_children': lambda node: tree.get(id(node), []),
            '_vnf_drag_facts': lambda *args: (dict(current), None),
            '_vnf_drag_route_passive': lambda *args: True,
            '_vnf_drag_pointer_route': lambda *args: route[0],
        }
    ns = load_shim_functions('_vnf_bind_interaction_revisions', '_vnf_drag_live',
        '_vnf_drag_same', '_vnf_drag_contains', '_vnf_cmd_drag', namespace=native_environment)
    # The shared loader installs automatic dependencies after its namespace;
    # restore this explicit native environment, keeping all five helpers real.
    ns.update(native_environment)

    def row():
        captured = dict(current)
        locator = ('board', root, (0,), current['widget'], 'Gem', ('Drag',),
                   None, (), None, False, 'screens', 'board', (), ('none',),
                   ('drag', owner, scope[0], runtime.timeline_serial, captured))
        return dict(id='board:Gem', control_id='input:Gem', source='input', type='drag',
                    operations=['drag_source'], _raw_ref=(current['widget'], None, 'Gem', 'board', locator))

    def publish(*rows):
        ns['_vnf_bind_interaction_revisions'](list(rows), True)
        runtime._vnf_current_interactions = list(rows)
        runtime._vnf_interaction_raw_refs = {r['id']: r['_raw_ref'] for r in rows}
        return rows

    return NS(ns=ns, runtime=runtime, current=current, scope=scope, route=route,
              row=row, publish=publish, tree=tree, root=root)


def test_pointer_route_withdrawal_retains_identity_without_admission_authority():
    p = _drag_binding_publication()
    first = p.publish(p.row())[0]
    revision = first['binding_revision']
    p.route[0] = False
    assert p.ns['_vnf_drag_live'](first['_raw_ref'][4])[1] == 'drag_pointer_route_unproven'
    p.publish()
    assert p.runtime.action_binding_rows[first['id']][0] == revision
    assert p.runtime._vnf_current_interactions == [] and p.runtime._vnf_interaction_raw_refs == {}
    refused = p.ns['_vnf_cmd_drag'](dict(id=first['id'], target_id='board:Socket',
        expected_interaction={'control_id': 'input:Gem'},
        expected_target_interaction={'control_id': 'input:Socket'}))
    assert refused['reason'] == 'drag_endpoint_unavailable'
    assert refused['execution_applied'] is False and refused['input_started'] is False
    p.route[0] = True
    restored = p.publish(p.row())[0]
    assert restored['binding_revision'] == revision


@pytest.mark.parametrize('change', ['callback', 'geometry', 'role', 'group', 'widget', 'owner', 'context', 'timeline'])
def test_withdrawn_drag_evidence_cannot_hide_changed_native_binding(change):
    p = _drag_binding_publication()
    first = p.publish(p.row())[0]
    p.route[0] = False
    p.publish()
    member = p.current['members'][0]
    if change == 'callback':
        p.current['members'] = ((member[0], member[1], (object(),), True),)
    elif change == 'geometry':
        p.current['members'] = ((member[0], (200, 100, 80, 80), member[2], True),)
    elif change == 'role':
        p.current['roles'] = ('drag_source', 'drop_target')
    elif change in ('group', 'widget', 'owner'):
        p.current[change] = object()
    elif change == 'context':
        p.scope[0] = object()
    else:
        p.runtime.timeline_serial += 1
    # A further absent publication must discard evidence whose exact native
    # ownership/facts no longer hold, even before the route returns.
    p.publish()
    assert first['id'] not in p.runtime.action_binding_rows
    p.route[0] = True
    restored = p.publish(p.row())[0]
    assert restored['binding_revision'] != first['binding_revision']


def test_callback_changed_on_first_restored_publication_mints_new_revision():
    p = _drag_binding_publication()
    first = p.publish(p.row())[0]
    p.route[0] = False
    p.publish()
    member = p.current['members'][0]
    p.current['members'] = ((member[0], member[1], (object(),), True),)
    p.route[0] = True
    restored = p.publish(p.row())[0]
    assert restored['binding_revision'] != first['binding_revision']


def test_drag_retention_is_bounded_and_auxiliary_projection_cannot_publish_it():
    p = _drag_binding_publication()
    rows = []
    for index in range(70):
        row = p.row()
        row['id'] += str(index)
        rows.append(row)
    p.publish(*rows)
    p.route[0] = False
    p.publish()
    assert len(p.runtime.action_binding_rows) == 64
    old = dict(p.runtime.action_binding_rows)
    serial = p.runtime.action_binding_serial
    auxiliary = p.row()
    p.ns['_vnf_bind_interaction_revisions']([auxiliary], False)
    assert 'binding_revision' not in auxiliary
    assert p.runtime.action_binding_rows == old and p.runtime.action_binding_serial == serial
    assert p.runtime._vnf_current_interactions == [] and p.runtime._vnf_interaction_raw_refs == {}


@pytest.mark.parametrize('proof', [None, {}, {'control_id': 'panel:Gem'}, {'control_id': 'input:'},
                                  {'control_id': 7}, ['input:Gem']])
def test_malformed_unadmitted_drag_never_emits_invalid_control_ids(proof):
    from vnflight.shim_schema import drag_result_error
    ns = load_shim_functions('_vnf_cmd_drag', namespace={'_vnf_text': str})
    result = ns['_vnf_cmd_drag'](dict(id='panel:Gem', target_id='panel:Socket',
        expected_interaction=proof, expected_target_interaction={'control_id':'input:Socket'}))
    assert result['success'] is False and result['reason']=='invalid_drag_target'
    assert 'source_control_id' not in result and result['target_control_id']=='input:Socket'
    assert drag_result_error(result) is None


@pytest.mark.parametrize('busy', [False, True])
def test_actual_shim_refusal_closes_real_admitted_transaction_without_transport_poison(busy):
    from test_drag_bridge import scenario
    p = scenario()
    sent = p.admit()
    assert sent['args']['id']=='drag:Gem'
    assert sent['args']['expected_interaction']['control_id']=='input:Gem'
    ns = load_shim_functions('_vnf_cmd_drag', namespace={
        '_vnf_runtime': NS(_vnf_current_interactions=[]), '_vnf_preresolve': NS(steps=[]),
        '_vnf_native_pending': lambda: busy, '_vnf_text': str})
    ns['_vnf_native_pending'] = lambda: busy
    result = ns['_vnf_cmd_drag'](sent['args'])
    assert result['reason']==('action_in_flight' if busy else 'drag_endpoint_unavailable')
    p.event('command_result', command='act', nonce='one', **result)
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state']=='failed'
    assert tx['source_control_id']=='input:Gem' and tx['target_control_id']=='input:Socket'
    assert tx['execution_applied'] is False and tx['input_started'] is False
    assert p.game._active_action_nonce is None
    assert not p.game.transport_status().get('suspended')


@pytest.mark.parametrize('case,reason', [
    ('cross_group', 'drag_group_mismatch'), ('cross_owner', 'drag_group_mismatch'),
    ('protected_row', 'drag_endpoint_unavailable'),
    ('forged_control_id', 'drag_endpoint_unavailable'),
    ('forged_locator', 'binding_unproven'), ('stale_revision', 'binding_unproven'),
])
def test_command_admission_refuses_unowned_pair_before_pointer_or_claim(case, reason):
    group, owner = object(), object()
    rows, refs, bindings, facts = [], {}, {}, {}
    for name, role in [('source', 'drag_source'), ('target', 'drop_target')]:
        identity = 'input:' + name
        row = dict(id=identity, control_id=identity, source='input', type='drag',
                   operations=[role], binding_revision=1)
        locator = tuple([None] * 14 + [('drag',)])
        rows.append(row)
        refs[identity] = (object(), None, None, None, locator)
        bindings[identity] = (1, 5, locator)
        facts[id(locator)] = dict(group=group, owner=owner)
    if case == 'cross_group': facts[id(refs['input:target'][4])]['group'] = object()
    elif case == 'cross_owner': facts[id(refs['input:target'][4])]['owner'] = object()
    elif case == 'protected_row': rows[1]['operations'] = []
    elif case == 'forged_control_id': rows[1]['control_id'] = 'input:unpublished'
    elif case == 'forged_locator':
        refs['input:target'] = refs['input:target'][:4] + (tuple([None] * 15),)
    elif case == 'stale_revision': bindings['input:target'] = (2, 5, refs['input:target'][4])
    # No pointer or claim fields are supplied: touching them before refusing
    # would fail this actual command helper, not quietly pass a mocked motor.
    runtime = NS(_vnf_current_interactions=rows, _vnf_interaction_raw_refs=refs,
                 action_binding_rows=bindings, timeline_serial=5)
    ns = load_shim_functions('_vnf_cmd_drag', namespace={
        '_vnf_runtime': runtime, '_vnf_preresolve': NS(steps=[]),
        '_vnf_native_pending': lambda: False,
        '_vnf_act_decision_is_current': lambda *args: True,
        '_vnf_drag_live': lambda locator, **kwargs: (facts[id(locator)], None),
    })
    result = ns['_vnf_cmd_drag'](dict(id='input:source', target_id='input:target',
        expected_interaction={'id': 'input:source', 'control_id': 'input:source'},
        expected_target_interaction={'id': 'input:target', 'control_id': 'input:target'}))
    assert result['reason'] == reason
    assert result['execution_applied'] is False and result['input_started'] is False
    assert result['release_delivered'] is False and result['cleanup_status'] == 'not_needed'


@pytest.mark.parametrize('case', ['admit', 'missing_row', 'forged_control', 'stale_binding'])
def test_distinct_interaction_and_input_ids_survive_native_drag_receipts(case):
    from vnflight.shim_schema import drag_result_error
    source, target = NS(x=100, y=100), NS(x=500, y=100)
    group, owner = object(), object()
    rows, refs, bindings, facts, expected = [], {}, {}, {}, []
    for name, widget, role in [('Gem', source, 'drag_source'), ('Socket', target, 'drop_target')]:
        row = dict(id='panel:' + name, control_id='input:' + name, type='drag', source='input',
                   operations=[role], binding_revision=7)
        fact = dict(widget=widget, group=group, owner=owner, members=[])
        locator = tuple([None] * 14 + [('drag', None, None, None, fact)])
        facts[id(locator)] = fact
        refs[row['id']] = (widget, None, None, None, locator)
        bindings[row['id']] = (7, 5, locator)
        rows.append(row)
        expected.append(dict(row))
    if case == 'missing_row': rows.pop()
    elif case == 'forged_control': rows[1]['control_id'] = 'input:Other'
    elif case == 'stale_binding': rows[1]['binding_revision'] = 8
    receipts, claims = [], []
    runtime = NS(_vnf_current_interactions=rows, _vnf_interaction_raw_refs=refs,
        action_binding_rows=bindings, timeline_serial=5, poll_enabled_token=object(), drag_event_type=99,
        drag_mouse=NS(mouse_pos=None, mouse_buttons=[0, 0, 0]), drag_pointer_types=(1, 2, 3),
        drag_pygame=NS(event=NS(get_blocked=lambda kind: kind!=99, set_allowed=lambda kind: None)),
        drag_operation=None, drag_frame_serial=4, drag_render_pending=None)
    client = NS(push_event=lambda receipt: receipts.append(receipt))
    def receipt(**values):
        values.pop('_owner', None)
        return values
    ns = load_shim_functions('_vnf_cmd_drag', '_vnf_drag_progress', '_vnf_drag_finish', namespace={
        '_vnf_runtime': runtime, '_vnf_client': client, '_vnf_preresolve': NS(steps=[]),
        '_vnf_native_pending': lambda: False, '_vnf_act_decision_is_current': lambda *args: True,
        '_vnf_drag_live': lambda locator, **kw: (facts[id(locator)], None),
        '_vnf_time_monotonic': lambda: 10, '_vnf_claim_mouse_events': lambda *args: claims.append(args),
        '_vnf_receipt': receipt, '_vnf_remember_command_result': lambda *args: None,
        '_vnf_drag_cleanup': lambda *args: 'owner_gone',
        '_vnf_drag_readback': lambda op: dict(source_control_id=op['source_control_id'],
            target_control_id=op['target_control_id'], readback_status='unavailable',
            computed_target_status='unavailable', callback_observations=[], callback_observation_status='unavailable'),
        'renpy': NS(game=NS(context=lambda: owner), redraw=lambda *args: None,
            display=NS(focus=NS(get_grab=lambda: None), core=NS(ALL_EVENTS=set()), dragdrop=NS()))})
    ns['_vnf_remember_command_result'] = lambda *args: None
    ns['_vnf_claim_mouse_events'] = lambda *args: claims.append(args)
    ns['_vnf_receipt'] = receipt
    result = ns['_vnf_cmd_drag'](dict(id='panel:Gem', target_id='panel:Socket', nonce='owned',
        expected_interaction=expected[0], expected_target_interaction=expected[1]))
    if case != 'admit':
        assert not claims and runtime.drag_operation is None
        receipts.append(result)
        assert result['success'] is False
    else:
        assert result is None and len(claims)==1
        operation = runtime.drag_operation
        assert operation['source_locator'] is refs['panel:Gem'][4]
        assert operation['control_ids'] == [(source, 'input:Gem'), (target, 'input:Socket')]
        operation.update(input_started=True, pressed=True, moved=True, released=True)
        ns['_vnf_drag_progress'](operation, 'released')
        ns['_vnf_drag_finish'](operation)
        assert [row['drag_phase'] for row in receipts] == ['admitted', 'released', 'completed']
    for result in receipts:
        assert result['source_control_id']=='input:Gem' and result['target_control_id']=='input:Socket'
        assert drag_result_error(result) is None


@pytest.mark.parametrize('family', ['69912', '752', '852'])
def test_native_drag_child_storage_is_not_container_storage(family):
    """Run the SDK's actual add/prefix methods, rather than inventing children."""
    native = engine_drag(family)
    declaration = native['drag_declaration']['source']
    assert 'Displayable' in declaration and 'Container' not in declaration
    path = native['drag_declaration']['path']
    methods = [textwrap.dedent(native['drag_' + name]['source'])
               for name in ('add', 'set_style_prefix')]
    calls = []
    class Displayable:
        def set_style_prefix(self, prefix, root):
            calls.append(('base', prefix, root))
    namespace = {'renpy': NS(easy=NS(displayable=lambda value: value),
                            display=NS(render=NS(invalidate=lambda value: None)))}
    for method in methods:
        exec(compile(method, str(path), 'exec'), namespace)
    Drag = type('Drag', (Displayable,), {name: namespace[name] for name in ('add', 'set_style_prefix')})
    namespace['Drag'] = Drag
    widget = Drag()
    widget.child = None
    child = NS(set_style_prefix=lambda prefix, root: calls.append(('child', prefix, root)))
    widget.add(child)
    assert vars(widget) == {'child': child}
    with pytest.raises(Exception, match='zero or one'):
        widget.add(object())
    widget.set_style_prefix('hover_', True)
    assert calls == [('base', 'hover_', True), ('child', 'hover_', False)]
    ns = load_shim_functions('_vnf_drag_endpoint_child', '_vnf_drag_single_child')
    assert ns['_vnf_drag_endpoint_child'](vars(widget)) is True
    assert ns['_vnf_drag_single_child'](vars(widget)) is False
    # A Window/Container must still prove every style-propagated child.
    hidden = dict(child=child, children=[object(), child])
    assert ns['_vnf_drag_single_child'](hidden) is False
    assert ns['_vnf_drag_endpoint_child'](hidden) is False


@pytest.mark.parametrize('family', ['69912', '752', '852'])
@pytest.mark.parametrize('mutation', ['native', 'subclass', 'instance_shadow', 'class_replaced', 'code_changed'])
def test_native_image_tile_root_route_requires_exact_inert_sdk_methods(family, mutation):
    """Use SDK inheritance and actual event body; never infer Tile from its name."""
    native = engine_drag(family)
    module = 'displayable' if family == '852' else 'core'
    for name, parent in (('ImageBase', 'renpy.display.' + module + '.Displayable'), ('Tile', 'ImageBase')):
        source = native[name]['source']
        match = re.search(r'^class ' + name + r'\(([^\n]+)\):', source, re.M)
        assert match is not None and match.group(1) == parent
        for method in ('event', 'visit', 'focus', 'unfocus', 'set_style_prefix'):
            assert not re.search(r'^    def ' + method + r'\(', source, re.M)
    namespace = {}
    exec(compile('from __future__ import annotations\n' + textwrap.dedent(native['displayable_event']['source']),
                 native['displayable_event']['path'], 'exec'), namespace)
    native_event = namespace['event']
    Displayable = type('Displayable', (), {'event': native_event})
    ImageBase = type('ImageBase', (Displayable,), {})
    Tile = type('Tile', (ImageBase,), {})
    assert Tile().event(object(), 0, 0, 0) is None
    classes = {name: type(name, (), {}) for name in (
        'Drag', 'DragGroup', 'Window', 'MultiBox', 'LiveTile', 'Solid', 'Frame',
        'Text', 'ImageReference', 'Image', 'Button')}
    engine_model = NS(display=NS(
        dragdrop=NS(Drag=classes['Drag'], DragGroup=classes['DragGroup']),
        layout=NS(**{key: classes[key] for key in ('Window', 'MultiBox', 'LiveTile')}),
        imagelike=NS(Solid=classes['Solid'], Frame=classes['Frame']),
        image=NS(ImageReference=classes['ImageReference']), im=NS(Image=classes['Image'], Tile=Tile),
        behavior=NS(Button=classes['Button'])), text=NS(text=NS(Text=classes['Text'])))
    runtime = NS()
    environment = {'renpy': engine_model, '_vnf_runtime': runtime,
        '_vnf_sys_mod': NS(_vnf_patch_originals={}),
        '_vnf_key_class_attr': lambda cls, name: getattr(cls, name, None),
        '_vnf_binding_instance_dict': vars, '_vnf_drag_passive': lambda value: False,
        '_vnf_key_route_type': lambda value: None}
    ns = load_shim_functions('_vnf_capture_drag_methods', '_vnf_drag_methods_native',
        '_vnf_drag_pointer_tree', '_vnf_key_function', '_vnf_key_same_function', namespace=environment)
    ns.update(environment)
    runtime.drag_methods = ns['_vnf_capture_drag_methods']()
    assert runtime.drag_methods[id(Tile)][0] is Tile
    def forbidden(*args):
        pytest.fail('route proof must not invoke replacement image code')
    widget = Tile()
    if mutation == 'subclass': widget = type('CustomTile', (Tile,), {})()
    elif mutation == 'instance_shadow': widget.event = forbidden
    elif mutation == 'class_replaced': Tile.event = forbidden
    elif mutation == 'code_changed': native_event.__code__ = forbidden.__code__
    assert ns['_vnf_drag_pointer_tree'](widget, object(), ()) is (mutation == 'native')


@pytest.mark.parametrize('variant,allowed', [
    ('native', True), ('owned_wrapper', True), ('wrapper_code_changed', False),
    ('wrapper_replaced', False), ('native_code_changed', False), ('instance_shadow', False),
])
def test_button_unfocus_accepts_only_exact_owned_wrapper_and_native_original(variant, allowed):
    def native(widget):
        raise AssertionError('proof must not unfocus')
    def wrapper(widget):
        raise AssertionError('proof must not call wrapper')
    def replacement(widget):
        return None
    original_key, wrapper_key = (native, native.__code__), (wrapper, wrapper.__code__)
    Button = type('Button', (), {'unfocus': native})
    runtime = NS(drag_methods={id(Button): (Button, {'unfocus': (native, original_key, ())})},
                 drag_button_unfocus_function=wrapper_key)
    widget = Button()
    if variant != 'native':
        Button.unfocus = wrapper
    if variant == 'wrapper_code_changed':
        wrapper.__code__ = replacement.__code__
    elif variant == 'wrapper_replaced':
        Button.unfocus = replacement
    elif variant == 'native_code_changed':
        native.__code__ = replacement.__code__
    elif variant == 'instance_shadow':
        widget.unfocus = replacement
    ns = load_shim_functions('_vnf_drag_methods_native', '_vnf_key_function', '_vnf_key_same_function',
        namespace={'_vnf_runtime': runtime, '_vnf_button_unfocus': wrapper,
            '_vnf_original_button_unfocus': native,
            '_vnf_key_class_attr': lambda cls, name: getattr(cls, name),
            'renpy': NS(display=NS(behavior=NS(Button=Button),
                dragdrop=NS(Drag=type('Drag', (), {}), DragGroup=type('DragGroup', (), {}))))})
    ns['_vnf_binding_instance_dict'] = vars
    assert ns['_vnf_drag_methods_native'](widget) is allowed


@pytest.mark.parametrize('saved_bound', [False, True])
def test_reload_drag_method_capture_uses_native_original_not_prior_wrapper(saved_bound):
    def native(widget):
        raise AssertionError('capture cannot execute native unfocus')
    def old_wrapper(widget):
        raise AssertionError('capture cannot execute prior wrapper')
    def fresh_wrapper(widget):
        raise AssertionError('proof cannot execute fresh wrapper')
    classes = {name: type(name, (), {}) for name in (
        'Drag', 'DragGroup', 'Window', 'MultiBox', 'LiveTile', 'Solid', 'Frame',
        'Text', 'ImageReference', 'Image', 'ImageTile', 'Button')}
    Button = classes['Button']
    Button.unfocus = old_wrapper
    saved = native.__get__(Button(), Button) if saved_bound else native
    engine = NS(display=NS(
        dragdrop=NS(Drag=classes['Drag'], DragGroup=classes['DragGroup']),
        layout=NS(**{key: classes[key] for key in ('Window', 'MultiBox', 'LiveTile')}),
        imagelike=NS(Solid=classes['Solid'], Frame=classes['Frame']),
        image=NS(ImageReference=classes['ImageReference']), im=NS(Image=classes['Image'], Tile=classes['ImageTile']),
        behavior=NS(Button=Button)), text=NS(text=NS(Text=classes['Text'])))
    runtime = NS()
    ns = load_shim_functions('_vnf_capture_drag_methods', '_vnf_drag_methods_native',
        '_vnf_key_function', '_vnf_key_same_function', namespace={
            'renpy': engine, '_vnf_runtime': runtime,
            '_vnf_sys_mod': NS(_vnf_patch_originals={'button_unfocus': saved}),
            '_vnf_key_class_attr': lambda cls, name: getattr(cls, name, None),
            '_vnf_button_unfocus': fresh_wrapper, '_vnf_original_button_unfocus': saved})
    ns['_vnf_binding_instance_dict'] = vars
    runtime.drag_methods = ns['_vnf_capture_drag_methods']()
    assert runtime.drag_methods[id(Button)][1]['unfocus'][0] is native
    Button.unfocus = fresh_wrapper
    runtime.drag_button_unfocus_function = (fresh_wrapper, fresh_wrapper.__code__)
    assert ns['_vnf_drag_methods_native'](Button()) is True


def cleanup_environment(*, live=True, raises=False, foreign=False):
    calls = []

    class Widget:
        def __init__(self, name):
            self.name = name
            self.grab_x, self.grab_y = 7, 9
            self.drag_moved, self.click_time, self.last_drop = True, 1, None

        def set_style_prefix(self, *args):
            calls.append(('style', self.name))
            if raises:
                raise RuntimeError('native style backend unavailable')

    source, target, unrelated = (Widget(name) for name in ('source', 'target', 'unrelated'))
    source.last_drop = target
    grab = [object() if foreign else source]
    focus = NS(get_grab=lambda: grab[0], set_grab=lambda value: grab.__setitem__(0, value),
               get_focused=lambda: None)
    interface = NS(pushed_event=None, last_event=None)
    pg = NS(NOEVENT=0, event=NS(
        clear=lambda kind: calls.append(('clear', kind)),
        set_blocked=lambda kind: calls.append(('block', kind)),
        set_allowed=lambda kind: calls.append(('allow', kind)),
        Event=lambda kind: NS(type=kind)))
    mouse = NS(mouse_pos=(100, 100), mouse_buttons=[1, 0, 0])
    runtime = NS(drag_pygame=pg, drag_mouse=mouse, drag_event_type=99, drag_sdk6=False)
    operation = dict(active=True, source=source, source_locator=object(), token=object(),
        original_pointer=None, original_buttons=[0, 0, 0], claim_owner='owned',
        event_was_blocked=True, event_was_member=False)
    ns = load_shim_functions('_vnf_drag_cleanup', '_vnf_drag_cleanup_widgets', namespace={
        '_vnf_runtime': runtime,
        'renpy': NS(game=NS(interface=interface), display=NS(focus=focus, core=NS(ALL_EVENTS={99}))),
        '_vnf_drag_owner_scope_current': lambda op: True,
        '_vnf_drag_live': lambda *a, **k: (dict(members=[(source,), (target,), (unrelated,)]), None)
            if live else (None, 'drag_owner_unavailable'),
        '_vnf_release_mouse_claim': lambda owner: calls.append(('release', owner)),
    })
    # The shared loader installs its concrete claim helpers; this test isolates
    # the cleanup owner's obligation to invoke release even after another fault.
    ns['_vnf_release_mouse_claim'] = lambda owner: calls.append(('release', owner))
    return ns, operation, calls, mouse, grab


def test_retained_cleanup_reproves_owner_and_touches_only_owned_style_debt():
    ns, operation, calls, mouse, grab = cleanup_environment()
    assert ns['_vnf_drag_cleanup'](operation, True) == 'retained'
    assert [call for call in calls if call[0] == 'style'] == [('style', 'source'), ('style', 'target')]
    assert grab[0] is None and mouse.mouse_pos is None and mouse.mouse_buttons == [0, 0, 0]
    assert operation['source'].grab_x is None
    assert ('release', 'owned') in calls and ('block', 99) in calls


def test_disappeared_owner_gets_global_cleanup_without_touching_obsolete_widgets():
    ns, operation, calls, mouse, grab = cleanup_environment(live=False)
    assert ns['_vnf_drag_cleanup'](operation, True) == 'owner_gone'
    assert not any(call[0] == 'style' for call in calls)
    assert operation['source'].grab_x == 7
    assert grab[0] is None and mouse.mouse_buttons == [0, 0, 0]
    assert ('release', 'owned') in calls and ('block', 99) in calls


@pytest.mark.parametrize('focused_name', ['source', 'target'])
def test_retained_cleanup_preserves_style_owned_by_native_focus(focused_name):
    ns, operation, calls, mouse, grab = cleanup_environment()
    source = operation['source']
    focused = source if focused_name == 'source' else source.last_drop
    ns['renpy'].display.focus.get_focused = lambda: focused
    assert ns['_vnf_drag_cleanup'](operation, True) == 'retained'
    assert ('style', focused_name) not in calls
    assert source.grab_x is None and source.last_drop is None


def test_style_cleanup_failure_cannot_strand_pointer_claim_or_private_event_permit():
    ns, operation, calls, mouse, grab = cleanup_environment(raises=True)
    assert ns['_vnf_drag_cleanup'](operation, True) == 'unconfirmed'
    assert mouse.mouse_pos is None and mouse.mouse_buttons == [0, 0, 0]
    assert ('clear', 99) in calls and ('release', 'owned') in calls and ('block', 99) in calls


def test_foreign_grab_and_widgets_are_preserved_during_global_release():
    ns, operation, calls, mouse, grab = cleanup_environment(foreign=True)
    foreign = grab[0]
    assert ns['_vnf_drag_cleanup'](operation, True) == 'foreign_preserved'
    assert grab[0] is foreign and not any(call[0] == 'style' for call in calls)
    assert ('release', 'owned') in calls


@pytest.mark.parametrize('modal,allowed', [(False, True), (True, True), (None, True),
                                         (lambda *a: pytest.fail('must not execute modal'), False)])
def test_pointer_route_never_evaluates_callable_modal(modal, allowed):
    group = object()
    screen = NS(phase=1, modal=modal, screen=NS(sensitive=True), child=group)
    ns = load_shim_functions('_vnf_drag_pointer_tree', namespace={
        '_vnf_drag_passive': lambda value: False,
        '_vnf_key_route_type': lambda value: 'ScreenDisplayable',
        'renpy': NS(display=NS(screen=NS(OLD=4, HIDE=3),
            layout=NS(LiveTile=type('Tile', (), {})), im=NS(Image=type('Image', (), {}), Tile=type('ImageTile', (), {})),
            image=NS(ImageReference=type('ImageReference', (), {})))),
    })
    ns['_vnf_key_route_type'] = lambda value: 'ScreenDisplayable'
    assert ns['_vnf_drag_pointer_tree'](screen, group, ()) is allowed
    for _ in range(72):
        screen = NS(phase=1, modal=False, screen=NS(sensitive=True), child=screen)
    assert ns['_vnf_drag_pointer_tree'](screen, group, ()) is allowed
    assert not ns['_vnf_drag_pointer_tree'](screen, group, (), budget=[3])


@pytest.mark.parametrize('keys,allowed', [({'game_menu': object()}, True),
                                         ({'mousedown_1': object()}, False)])
def test_pointer_route_allows_only_nonconsuming_native_keymaps(keys, allowed):
    node = NS(keymap=keys)
    ns = load_shim_functions('_vnf_drag_pointer_tree', namespace={
        '_vnf_drag_passive': lambda value: False,
        '_vnf_key_route_type': lambda value: 'Keymap',
        '_vnf_binding_instance_dict': vars,
        '_vnf_key_match': lambda event, key: event == key,
        'renpy': NS(display=NS(layout=NS(LiveTile=type('Tile', (), {})),
            im=NS(Image=type('Image', (), {}), Tile=type('ImageTile', (), {})), image=NS(ImageReference=type('ImageReference', (), {})))),
    })
    ns['_vnf_key_route_type'] = lambda value: 'Keymap'
    ns['_vnf_key_match'] = lambda event, key: event == key
    ns['_vnf_binding_instance_dict'] = vars
    assert ns['_vnf_drag_pointer_tree'](node, object(), ('mousedown_1', 'mouseup_1')) is allowed


@pytest.mark.parametrize('change', ['none', 'instance_periodic', 'class_periodic', 'unknown_class'])
def test_exact_engine_sibling_periodic_proof_grants_no_custom_callback_authority(change):
    class Action:
        def periodic(self, st): return None
    class Rollback(Action): pass
    original = Action.periodic
    action = Rollback()
    if change == 'instance_periodic': action.periodic = lambda st: None
    elif change == 'class_periodic': Rollback.periodic = lambda self, st: None
    elif change == 'unknown_class': action = type('GameAction', (Action,), {})()
    ns = load_shim_functions('_vnf_key_periodic_passive', namespace={
        '_vnf_runtime': NS(key_periodic_types={id(Rollback): Rollback}, key_route_prelude=(None, None, None, None,
            (original, original.__code__))),
    })
    assert ns['_vnf_key_periodic_passive'](action) is (change == 'none')


@pytest.mark.parametrize('variant', ['native', 'owned', 'unknown_wrapper', 'changed_hook', 'changed_original'])
def test_keyboard_scan_preserves_native_prelude_with_proved_drag_ingress(variant):
    from test_key_descriptors import setup
    p = setup()
    native = p.renpy.display.controller.event
    def owned(event):
        pytest.fail('keyboard route proof must not execute controller')
    def foreign(event):
        pytest.fail('keyboard route proof must not execute foreign controller')
    p.ns['_vnf_drag_controller'] = owned
    p.ns['_vnf_drag_hooks_current'] = lambda: variant != 'changed_hook'
    p.runtime.drag_originals = {'controller': foreign if variant == 'changed_original' else native}
    if variant != 'native':
        p.renpy.display.controller.event = foreign if variant == 'unknown_wrapper' else owned
    key = p.key('g')
    owner = p.frame(key)
    actual = p.consumer('g')
    if variant in ('native', 'owned'):
        assert actual == ((key, owner), None)
    else:
        assert actual == (None, 'unknown_key_prelude')


@pytest.mark.parametrize('mutation', ['none', 'wrapper_code', 'original_code'])
def test_actual_drag_hook_proof_rejects_wrapper_or_original_code_mutation(mutation):
    def native(event): return event
    def wrapper(event): return event
    def interact(interface): return None
    def changed(event): raise AssertionError('proof must not execute hook')
    controller = NS(event=wrapper)
    runtime = NS(drag_backend_ready=True, drag_core_fingerprint=(interact, interact.__code__),
        drag_hooks=[('controller', controller, 'event', wrapper)],
        drag_hook_fingerprints=[(wrapper, wrapper.__code__)],
        drag_originals={'controller': native},
        drag_original_fingerprints={'controller': (native, native.__code__)})
    if mutation == 'wrapper_code': wrapper.__code__ = changed.__code__
    elif mutation == 'original_code': native.__code__ = changed.__code__
    ns = load_shim_functions('_vnf_drag_hooks_current', '_vnf_key_same_function', '_vnf_key_function',
        namespace={'_vnf_runtime': runtime,
            'renpy': NS(display=NS(core=NS(Interface=NS(interact_core=interact))))})
    assert ns['_vnf_drag_hooks_current']() is (mutation == 'none')


def test_reload_controller_baseline_keeps_native_identity_before_fresh_hook_installation():
    def native(event): return event
    def previous(event): raise AssertionError('capture must not execute prior wrapper')
    def fresh(event): raise AssertionError('capture must not execute fresh wrapper')
    controller = NS(event=previous)
    ns = load_shim_functions('_vnf_key_controller_baseline', namespace={
        '_vnf_sys_mod': NS(_vnf_patch_originals={'drag.controller': native}),
        'renpy': NS(display=NS(controller=controller))})
    identity_baseline = ns['_vnf_key_controller_baseline']()
    fingerprint_baseline = ns['_vnf_key_controller_baseline']()
    controller.event = fresh
    assert identity_baseline is fingerprint_baseline is native
    # Even with a current foreign hook, capture cannot authorize that hook;
    # the execution scan's unknown-wrapper regression above must refuse it.
    assert ns['_vnf_key_controller_baseline']() is native


@pytest.mark.parametrize('extra_child', [False, True])
def test_passive_window_cannot_hide_an_earlier_style_callback_child(extra_child):
    class Solid: pass
    class Window: pass
    class Hidden:
        def set_style_prefix(self, *args): pytest.fail('inspection must not invoke style callbacks')
    child = Solid()
    window = Window()
    window.child = child
    window.children = [Hidden(), child] if extra_child else [child]
    window.style = NS(modal=False, child=None, background=None, foreground=None)
    ns = load_shim_functions('_vnf_drag_passive', '_vnf_drag_single_child', '_vnf_drag_nonmodal_style', namespace={
        '_vnf_drag_methods_native': lambda value: True,
        'renpy': NS(display=NS(imagelike=NS(Solid=Solid, Frame=type('Frame', (), {})),
            layout=NS(Window=Window)), text=NS(text=NS(Text=type('Text', (), {}))))})
    assert ns['_vnf_drag_passive'](window) is not extra_child


@pytest.mark.parametrize('change', ['context', 'timeline', 'interaction', 'code', 'interface'])
def test_relative_carry_ledger_rejects_every_changed_scope_dimension(change):
    context, interface, code = object(), object(), object()
    runtime = NS(drag_sdk8=True, drag_core_code=code, timeline_serial=7, drag_interaction_serial=11)
    ledger = dict(context=context, timeline=7, interaction=11)
    frame = NS(f_code=code, f_locals={'self': interface})
    if change == 'context': ledger['context'] = object()
    elif change == 'timeline': ledger['timeline'] += 1
    elif change == 'interaction': ledger['interaction'] += 1
    elif change == 'code': frame.f_code = object()
    elif change == 'interface': frame.f_locals['self'] = object()
    ns = load_shim_functions('_vnf_drag_ledger_scope', namespace={
        '_vnf_runtime': runtime, 'renpy': NS(game=NS(interface=interface, context=lambda: context))})
    assert ns['_vnf_drag_ledger_scope'](frame, ledger) is False


@pytest.mark.parametrize('result', [None, False, 0, 'done'])
def test_native_callback_observer_preserves_exact_return_and_single_execution(result):
    callback = object()
    source, target = NS(dragged=callback), object()
    operation = dict(dispatching=True, source=source, computed_target=target,
        computed_target_control_id='input:target', source_control_id='input:source',
        pending={'type': 3}, callbacks=[], callback_status='complete')
    calls = []
    runtime = NS(drag_operation=operation, drag_pygame=NS(MOUSEBUTTONUP=3),
        drag_originals={'run': lambda action, *args, **kwargs: calls.append((action, args)) or result})
    ns = load_shim_functions('_vnf_drag_observe_run', '_vnf_drag_return_value', namespace={
        '_vnf_runtime': runtime, '_vnf_text': str, '_vnf_slider_number': lambda value: True})
    observed = ns['_vnf_drag_observe_run'](callback, [source], target)
    assert observed is result and len(calls) == 1
    assert operation['callbacks'][0]['name'] == 'dragged'
    assert operation['callbacks'][0]['return_value']['type'] == {
        type(None): 'none', bool: 'bool', int: 'int', str: 'str'}[type(result)]


def test_native_callback_exception_is_observed_once_and_propagated():
    class NativeControl(Exception):
        pass
    callback = object()
    operation = dict(dispatching=True, source=NS(dragged=callback), computed_target=object(),
        source_control_id='input:source', pending={'type': 3}, callbacks=[], callback_status='complete')
    calls = []
    def native_run(*args):
        calls.append(args)
        raise NativeControl('native jump')
    runtime = NS(drag_operation=operation, drag_pygame=NS(MOUSEBUTTONUP=3), drag_originals={'run': native_run})
    ns = load_shim_functions('_vnf_drag_observe_run', namespace={'_vnf_runtime': runtime})
    with pytest.raises(NativeControl):
        ns['_vnf_drag_observe_run'](callback, [operation['source']], operation['computed_target'])
    assert len(calls) == 1 and operation['callbacks'][0]['status'] == 'raised'


def test_callback_evidence_cap_does_not_skip_native_execution():
    callback = object()
    operation = dict(dispatching=True, source=NS(dragged=callback), computed_target=object(),
        source_control_id='input:source', pending={'type': 3}, callbacks=[{} for _ in range(32)],
        callback_status='complete')
    calls = []
    runtime = NS(drag_operation=operation, drag_pygame=NS(MOUSEBUTTONUP=3),
        drag_originals={'run': lambda *args: calls.append(args) or 0})
    ns = load_shim_functions('_vnf_drag_observe_run', namespace={'_vnf_runtime': runtime})
    assert ns['_vnf_drag_observe_run'](callback, [operation['source']], operation['computed_target']) == 0
    assert len(calls) == 1 and len(operation['callbacks']) == 32
    assert operation['callback_status'] == 'truncated'


@pytest.mark.parametrize('inside_motion_callback', [False, True])
def test_readback_failure_still_releases_and_publishes_unavailable_terminal_result(inside_motion_callback):
    calls = []
    client = NS(push_event=lambda row: calls.append(('receipt', row)))
    operation = dict(terminal=False, released=False, input_started=True, pressed=True,
        moved=False, nonce='drag-nonce', client=client, source_control_id='input:source',
        target_control_id='input:target')
    if inside_motion_callback:
        operation.update(dispatching=True, source=NS(x=25, y=10), initial_position=(0, 10))
    runtime = NS(drag_operation=operation, drag_render_pending=None)
    def unreadable(op):
        raise RuntimeError('render metadata unavailable')
    ns = load_shim_functions('_vnf_drag_finish', namespace={
        '_vnf_runtime': runtime, '_vnf_drag_readback': unreadable,
        '_vnf_drag_cleanup': lambda op, retained: calls.append(('cleanup', retained)) or 'retained',
        '_vnf_receipt': lambda **fields: fields,
        '_vnf_remember_command_result': lambda *args: None,
        '_vnf_slider_number': lambda value: type(value) in (float, int),
    })
    ns['_vnf_remember_command_result'] = lambda *args: None
    ns['_vnf_binding_instance_dict'] = vars
    ns['_vnf_drag_finish'](operation, 'cancelled', retained=True)
    assert calls[0] == ('cleanup', True)
    assert calls[1][0] == 'receipt'
    assert calls[1][1]['readback_status'] == 'unavailable'
    assert calls[1][1]['release_delivered'] is False
    assert calls[1][1]['movement_observed'] is inside_motion_callback
    assert runtime.drag_operation is None


@pytest.mark.parametrize('pressed,grab_kind,expected', [
    (False, 'none', True), (False, 'source', False), (False, 'foreign', False),
    (True, 'source', True), (True, 'none', False), (True, 'foreign', False),
])
def test_native_grab_must_belong_to_the_phase_owner(pressed, grab_kind, expected):
    source = object()
    grab = {'none': None, 'source': source, 'foreign': object()}[grab_kind]
    ns = load_shim_functions('_vnf_drag_grab_current', namespace={
        'renpy': NS(display=NS(focus=NS(get_grab=lambda: grab)))})
    assert ns['_vnf_drag_grab_current'](dict(source=source, pressed=pressed)) is expected


@pytest.mark.parametrize('mutation,delivered', [('source_position', True), ('source_size', False),
                                             ('target_position', False), ('target_size', False)])
def test_queued_envelope_rechecks_all_but_owned_source_translation(mutation, delivered):
    source, target = NS(x=10, y=20, w=30, h=40), NS(x=300, y=20, w=30, h=40)
    pending = dict(type=1, consumed=False, payload=dict(pos=(40, 40)), sequence=7)
    token = object()
    operation = dict(active=True, token=token, pending=pending, pressed=True, source=source,
        source_locator=object(), target_locator=object(), source_facts=dict(members=(
            (source, (10, 20, 30, 40)), (target, (300, 20, 30, 40)))))
    event = NS(type=99, _vnf_drag_token=token, _vnf_drag_sequence=7)
    interface = NS(pushed_event=event, last_event=None)
    calls = []
    mouse = NS(mouse_pos=(10, 20), mouse_buttons=[1, 0, 0])
    pg = NS(MOUSEBUTTONDOWN=2, MOUSEBUTTONUP=3, event=NS(Event=lambda kind, **kw: NS(type=kind, **kw)))
    runtime = NS(drag_pygame=pg, drag_event_type=99, drag_operation=operation, drag_mouse=mouse)
    ns = load_shim_functions('_vnf_drag_decode', '_vnf_drag_geometry_current', namespace={
        '_vnf_runtime': runtime, '_vnf_drag_event_current': lambda ev, op: True,
        '_vnf_drag_grab_current': lambda op: True, '_vnf_drag_live': lambda *a, **k: ({}, None),
        '_vnf_drag_finish': lambda op, reason, **kw: calls.append(reason),
        '_vnf_slider_number': lambda value: type(value) in (int, float),
    })
    ns['_vnf_binding_instance_dict'] = vars
    if mutation == 'source_position': source.x += 20
    elif mutation == 'source_size': source.w += 20
    elif mutation == 'target_position': target.x += 20
    else: target.w += 20
    result = ns['_vnf_drag_decode'](interface, event, True)
    assert (result is not None) is delivered
    assert pending['consumed'] is delivered
    if delivered:
        assert not calls and interface.last_event is result
    else:
        assert calls == ['drag_target_moved']
        assert interface.last_event is None and mouse.mouse_pos == (10, 20)


@pytest.mark.parametrize('changed_context', [False, True])
def test_same_context_restart_keeps_gesture_for_next_frame_validation(changed_context):
    owner, other = object(), object()
    current = other if changed_context else owner
    pending = dict(sequence=3, acknowledged=True)
    operation = dict(context=owner, timeline=7, input_started=True, pending=pending)
    runtime = NS(drag_interaction_serial=4, drag_operation=operation,
                 timeline_serial=7, drag_deferred_cleanup=[])
    calls=[]
    ns=load_shim_functions('_vnf_drag_interact', namespace={
        '_vnf_runtime':runtime, 'renpy':NS(game=NS(context=lambda:current, contexts=[owner,current])),
        '_vnf_drag_finish':lambda *args, **kwargs:calls.append((args,kwargs)),
    })
    ns['_vnf_drag_interact']()
    assert runtime.drag_interaction_serial==5
    assert operation['pending'] is pending
    if changed_context:
        assert calls[0][0][1]=='drag_context_changed'
        assert runtime.drag_deferred_cleanup==[operation]
    else:
        assert not calls and runtime.drag_operation is operation


def test_release_observes_final_dragging_and_dragged_even_with_shared_callable():
    callback=object()
    source=NS(dragging=callback, dragged=callback)
    target=object()
    operation=dict(dispatching=True,source=source,computed_target=target,
        source_control_id='input:Gem', pending={'type':3}, callbacks=[],callback_status='complete')
    calls=[]
    runtime=NS(drag_operation=operation,drag_pygame=NS(MOUSEBUTTONUP=3),
        drag_originals={'run':lambda action,*args,**kwargs:calls.append(args)})
    ns=load_shim_functions('_vnf_drag_observe_run','_vnf_drag_return_value',namespace={'_vnf_runtime':runtime})
    ns['_vnf_drag_observe_run'](callback,[source])
    ns['_vnf_drag_observe_run'](callback,[source],target)
    assert [row['name'] for row in operation['callbacks']]==['dragging','dragged']
    assert len(calls)==2 and operation['callback_status']=='complete'


@pytest.mark.parametrize("name,key", [("event", "drag_event"),
                                     ("get_best_drop", "get_best_drop"),
                                     ("get_drop_at", "get_drop_at")])
def test_drag_method_ownership_follows_exact_installed_reload_delegate(name, key):
    class Drag:
        pass
    class DragGroup:
        pass
    def original(self, *args):
        pytest.fail("ownership must not execute a method")
    cls = Drag if key == "drag_event" else DragGroup
    runtime = NS()
    ns = load_shim_functions("_vnf_drag_methods_native", "_vnf_reload_delegate",
        "_vnf_key_function", "_vnf_key_same_function", "_vnf_key_class_attr",
        "_vnf_binding_instance_dict", namespace={"_vnf_runtime": runtime,
            "renpy": NS(display=NS(behavior=NS(Button=type("Button", (), {})),
                                   dragdrop=NS(Drag=Drag, DragGroup=DragGroup)))})
    def wrapper(*args):
        pytest.fail("ownership must not call the wrapper")
    ns["_vnf_drag_native_event"] = ns["_vnf_drag_get_best_drop"] = ns["_vnf_drag_get_drop_at"] = wrapper
    fingerprint = ns["_vnf_key_function"]
    runtime.drag_methods = {id(cls): (cls, {name: (original, fingerprint(original), ())})}
    delegate = ns["_vnf_reload_delegate"](wrapper, original)
    runtime.drag_hooks = ((key, cls, name, delegate),)
    runtime.drag_hook_fingerprints = (fingerprint(delegate),)
    runtime.drag_originals = {key: original}
    setattr(cls, name, delegate)
    assert ns["_vnf_drag_methods_native"](cls())
    setattr(cls, name, ns["_vnf_reload_delegate"](wrapper, original))
    assert not ns["_vnf_drag_methods_native"](cls())
    setattr(cls, name, delegate)
    widget = cls()
    setattr(widget, name, delegate)
    assert not ns["_vnf_drag_methods_native"](widget)
