"""Native input delivery follows SDK Enter semantics and its original owner."""
from types import SimpleNamespace as N

import pytest

from native_input_submission_helpers import (
    Container, EndInteraction, IgnoreEvent, ScreenDisplayable, Text, load_shim, make_model,
    screen_input_properties,
)


VERSIONS = ('6.99.4', '7.5.2', '8.5.2')

def scenario(version='8.5.2', kind='plain', result='validated-result', layer=False,
             shim=True, exercise=None, masked=False, screen_properties=None, default=None, prepare=None):
    p = make_model(version)
    p.calls, p.changed, p.widgets, p.deliveries = [], [], {}, []
    def submit():
        p.calls.append('submit')
        if isinstance(result, BaseException):
            raise result
        return result
    def show_screen(name, prompt, _widget_properties, _layer='screens', **kwargs):
        properties = (_widget_properties['input'] if screen_properties is None else
                      screen_input_properties(_widget_properties, **screen_properties))
        widget = p.Input(properties)
        if kind == 'action':
            widget.action = submit
        elif kind == 'value':
            widget.value = N(enter=submit)
        elif kind == 'changed':
            def changed(value):
                p.changed.append(value)
                if isinstance(result, BaseException):
                    raise result
            widget.changed = changed
        root = ScreenDisplayable()
        root.child = Container()
        root.child.children = [Text(prompt), widget]
        root.scope, root.screen_name = {'prompt': prompt}, (name,)
        root.copied_from = None
        root.layer, root.tag, root.modal, root.screen = _layer, name, False, N()
        root.widgets = {'input': widget}
        p.widgets['owned'] = widget
        p.current.scene_lists.screens[_layer, name] = root
        if layer:
            wrong = p.Input(dict(_widget_properties['input'], length=2, allow='0123456789'))
            wrong.changed = lambda value: p.changed.append('wrong:' + value)
            background = ScreenDisplayable()
            background.__dict__.update(root.__dict__)
            background.layer, background.widgets = 'screens', {'input': wrong}
            background.child = Container()
            background.child.children = [wrong]
            p.current.scene_lists.screens = {('screens', name): background, (_layer, name): root}
            p.widgets['background'] = wrong
    p.renpy.exports.show_screen = show_screen
    p.sdk_ns['show_screen'] = show_screen

    def answer(text='abc123', nonce='once'):
        p.ns['_vnf_input_after_draw']()
        assert p.ns['_vnf_request'].request_id is not None
        owner = p.runtime.request_poll_owner
        p.ns['_vnf_publish_polled_action'](owner, {'text': text, 'input_nonce': nonce}, 0)
        p.ns['_vnf_periodic_action_poll']()
        delivery = p.ns['_vnf_request'].input_delivery
        p.deliveries.append(delivery)
        return owner, delivery
    p.answer = answer

    def interact(**kwargs):
        widget = p.widgets['owned']
        if shim:
            if prepare:
                prepare(p)
            p.answer()
            if exercise:
                return exercise(p)
            try:
                p.ns['_vnf_execute_observation']()
            except EndInteraction as ended:
                return ended.value
        else:
            # The oracle is the actual SDK event/update_text code, not a
            # second implementation of the shim's submission decision tree.
            widget.update_text('abc123', True, check_size=True)
            try:
                value = widget.event(N(binding='input_enter', type=0), 0, 0, 0)
            except IgnoreEvent:
                value = None
            except EndInteraction as ended:
                return ended.value
            if value is not None:
                return value
        p.stayed_open = True
        return 'user-confirmed'  # A later, explicit game confirm control.
    p.renpy.ui = N(interact=interact)
    kwargs = {} if version == '6.99.4' else {'screen': 'custom_input'}
    if layer:
        kwargs['show__layer'] = 'overlay'
    if masked:
        kwargs['mask'] = '*'
    if default is not None:
        kwargs['default'] = default
    p.run = lambda: (p.ns['_vnf_input_wrapper'] if shim else p.sdk_ns['input'])('Name?', **kwargs)
    return p


@pytest.mark.parametrize("version", VERSIONS)
def test_enter_replacing_native_field_allows_a_fresh_answer(version):
    def prepare(p):
        screen = p.renpy.exports.get_screen("input" if version == "6.99.4" else "custom_input")

        def swap():
            p.calls.append("entered")
            replacement = p.Input(dict(vars(p.widgets["owned"]), default=""))
            screen.widgets["input"] = screen.child.children[1] = replacement

        p.widgets["owned"].action = swap

    def exercise(p):
        old = p.runtime.request_poll_owner
        p.ns["_vnf_execute_observation"]()
        assert p.client.events[-1]["outcome_unconfirmed"]
        for _ in range(3):
            p.ns["_vnf_input_after_draw"]()
        first, second = p.client.requests
        assert first["id"] != second["id"]
        assert second.get("default", "") == ""
        p.ns["_vnf_publish_polled_action"](old, {"text": "old", "input_nonce": "once"}, 0)
        p.ns["_vnf_periodic_action_poll"]()
        p.answer("fresh", "twice")
        with pytest.raises(EndInteraction) as end:
            p.ns["_vnf_execute_observation"]()
        return end.value.value

    p = scenario(version, prepare=prepare, exercise=exercise)
    assert p.run() == "fresh"
    assert p.calls == ["entered"]
    assert p.client.events[-1]["input_nonce"] == "twice"


def test_native_input_redraw_reoffers_changed_rendered_question_before_polling():
    transformed = []
    def prepare(p):
        screen = p.renpy.exports.get_screen('custom_input')
        label = screen.child.children[0]
        label.text = ['Name for Alice?']
        draw = p.ns['_vnf_input_after_draw']
        draw()
        draw()
        assert transformed == ['Name for Alice?']
        label.text = ['Name for Bob?']
        draw()
        assert p.ns['_vnf_request'].request_id is None
        assert not p.client.events[-1]['success']
        assert p.widgets['owned'].content == ''
        # scenario.answer will draw and answer the replacement question.

    p = scenario(prepare=prepare)
    p.ns['_vnf_transform_input_prompt'] = lambda prompt, *args: (
        transformed.append(prompt) or prompt.upper())
    assert p.ns['_vnf_input_wrapper']('Name for [role]?', screen='custom_input') == 'abc123'
    assert transformed == ['Name for Alice?', 'Name for Bob?']
    first, second = p.client.requests
    assert first['prompt'] == 'NAME FOR ALICE?' and second['prompt'] == 'NAME FOR BOB?'
    assert first['id'] != second['id'] == p.client.events[-1]['request_id']


@pytest.mark.parametrize('when', ('before_edit', 'after_edit', 'hidden'))
@pytest.mark.parametrize('masked', (True, False))
def test_changed_native_question_stops_accepted_answer_before_enter(when, masked):
    def exercise(p):
        screen = p.renpy.exports.get_screen('custom_input')
        label = screen.child.children[0]
        if when == 'hidden':
            screen.child.children.remove(label)
        elif when == 'before_edit':
            label.text = ['Home?']
        p.ns['_vnf_execute_observation']()
        assert p.calls == []
        assert p.widgets['owned'].content == ('abc123' if when == 'after_edit' else '')
        event = p.client.events[-1]
        assert not event['success'] and event['input_nonce'] == 'once'
        assert 'prompt changed' in event['reason']
        assert ('Enter was not pressed' in event['reason']) == (when == 'after_edit')
        p.ns['_vnf_input_after_draw']()
        first, second = p.client.requests
        assert first['id'] != second['id']
        if when == 'hidden':
            assert second['prompt_unverified']
        else:
            assert second['prompt'] == 'Home?'
        if masked:
            assert event['masked'] and second['masked']
            assert 'abc123' not in repr([p.client.events, p.client.requests])
        return 'local answer'

    def changed(text):
        p.renpy.exports.get_screen('custom_input').child.children[0].text = ['Home?']

    def prepare(p):
        if when == 'after_edit':
            p.widgets['owned'].changed = changed

    p = scenario(kind='action', prepare=prepare, exercise=exercise, masked=masked)
    assert p.run() == 'local answer'


CASES = [(version, kind, result) for version in VERSIONS
         for kind in (('plain', 'changed') if version == '6.99.4'
                      else ('plain', 'changed', 'value') if version == '7.5.2'
                      else ('plain', 'changed', 'value', 'action'))
         for result in ((None, 'validated-result') if kind in ('action', 'value') else (None,))]


@pytest.mark.parametrize('version,kind,result', CASES)
def test_native_submit_matches_actual_sdk_enter_and_preserves_attribution(version, kind, result):
    native = scenario(version, kind, result, shim=False)
    patched = scenario(version, kind, result)
    assert patched.run() == native.run()
    assert patched.calls == native.calls
    assert patched.changed == native.changed
    assert patched.widgets['owned'].content == native.widgets['owned'].content == 'abc123'
    outcomes = [e for e in patched.client.events if e['type'] == 'input_resolved']
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome['success'] is True and outcome['resolved_by'] == 'external'
    assert outcome['input_nonce'] == 'once'
    assert outcome.get('screen_open', False) == getattr(native, 'stayed_open', False)
    assert outcome['value'] == ('abc123' if getattr(native, 'stayed_open', False)
                                else result if kind in ('action', 'value') else 'abc123')
    assert patched.deliveries[0]['text'] == 'abc123'


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
def test_explicit_native_layer_never_types_into_same_named_background(version):
    p = scenario(version, layer=True)
    assert p.run() == 'abc123'
    assert p.widgets['owned'].content == 'abc123'
    assert p.widgets['background'].content == ''
    assert p.changed == []
    assert p.client.events[-1]['value'] == 'abc123'


@pytest.mark.parametrize('version', VERSIONS)
def test_accepted_answer_waits_through_real_sdk_nested_context_entry(version):
    def exercise(p):
        delivery = p.deliveries[0]
        observation_start = p.ns['_vnf_request'].obs_start
        def child():
            p.renpy.exports.current_interact_type = lambda: 'pause'
            p.ns['_vnf_execute_observation']()
            assert p.ns['_vnf_request'].obs_start == observation_start
            assert delivery.get('submitted') is False
            assert p.widgets['owned'].content == ''
            assert p.calls == [] and p.changed == []
            assert not [e for e in p.client.events if e['type'] == 'input_resolved']
            return 'child-dismissed'
        options = {'_clear_layers': False} if version == '8.5.2' else {}
        assert p.renpy.config.context_clear_layers == []
        assert p.sdk_ns['invoke_in_new_context'](child, **options) == 'child-dismissed'
        p.renpy.exports.current_interact_type = lambda: 'input'
        with pytest.raises(EndInteraction) as ended:
            p.ns['_vnf_execute_observation']()
        assert delivery['text'] == 'abc123'
        return ended.value.value
    p = scenario(version, exercise=exercise)
    assert p.run() == 'abc123'
    assert len([e for e in p.client.events if e['type'] == 'input_resolved']) == 1


@pytest.mark.parametrize('kind,version', [('action', '8.5.2'), ('value', '7.5.2'), ('value', '8.5.2')])
def test_none_submit_reoffers_fresh_attempt_and_retried_get_never_submits_again(kind, version):
    def exercise(p):
        old_owner = p.runtime.request_poll_owner
        old_delivery = p.deliveries[0]
        p.ns['_vnf_execute_observation']()
        assert p.calls == ['submit']
        assert p.ns['_vnf_request'].request_id is None
        first_receipt = dict(p.client.events[-1])
        assert first_receipt['screen_open'] is True
        p.ns['_vnf_publish_polled_action'](old_owner, {'text': 'evil-retry', 'input_nonce': 'once'}, 0)
        p.ns['_vnf_periodic_action_poll']()
        p.ns['_vnf_execute_observation']()
        assert p.calls == ['submit']
        p.ns['_vnf_input_after_draw']()
        assert len(p.client.requests) == 2
        assert p.client.requests[1]['id'] != p.client.requests[0]['id']
        assert p.client.requests[1]['logical_request_id'] == p.client.requests[0]['id']
        new = p.ns['_vnf_request'].input_delivery
        assert new is not old_delivery
        assert not any(new.get(key) for key in ('accepted', 'submitted', 'outcome_reported'))
        p.ns['_vnf_publish_polled_action'](old_owner, {'text': 'evil-retry', 'input_nonce': 'once'}, 0)
        p.ns['_vnf_periodic_action_poll']()
        assert not new.get('accepted') and p.calls == ['submit']
        p.answer('second', 'twice')
        p.ns['_vnf_execute_observation']()
        p.ns['_vnf_execute_observation']()
        assert p.calls == ['submit', 'submit']
        assert old_delivery['text'] == 'abc123' and old_delivery['outcome_reported']
        assert first_receipt in p.client.events
        assert p.widgets['owned'].content == 'second'
        return 'confirmed-by-visible-button'
    p = scenario(version, kind, None, exercise=exercise)
    assert p.run() == 'confirmed-by-visible-button'
    outcomes = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert len(outcomes) == 2
    assert [e['input_nonce'] for e in outcomes] == ['once', 'twice']
    assert all(e['screen_open'] and e['success'] for e in outcomes)


@pytest.mark.parametrize('kind', ('changed', 'action', 'value'))
@pytest.mark.parametrize('masked', (False, True))
def test_game_callback_error_propagates_exactly_once_and_masked_receipt_is_redacted(kind, masked):
    error = RuntimeError('secret abc123')
    p = scenario(kind=kind, result=error, masked=masked)
    with pytest.raises(RuntimeError) as raised:
        p.run()
    assert raised.value is error
    assert len(p.changed if kind == 'changed' else p.calls) == 1
    outcomes = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert len(outcomes) == 1 and outcomes[0]['success'] is False
    assert outcomes[0]['input_nonce'] == 'once'
    if masked:
        assert outcomes[0]['masked'] is True
        assert 'abc123' not in repr(outcomes) and 'secret' not in repr(outcomes)


@pytest.mark.parametrize('kind', ('changed', 'action', 'value'))
def test_end_interaction_from_game_callback_preserves_value_and_external_owner(kind):
    control = EndInteraction('game-ended')
    p = scenario(kind=kind, result=control)
    assert p.run() == 'game-ended'
    assert p.client.events[-1]['resolved_by'] == 'external'
    assert p.client.events[-1]['value'] == 'game-ended'
    assert len(p.changed if kind == 'changed' else p.calls) == 1


@pytest.mark.parametrize('result', (False, 19, object()))
def test_custom_nontext_return_preserves_native_object_and_cancellation_receipt(result):
    p = scenario(kind='action', result=result)
    assert p.run() is result
    outcome = p.client.events[-1]
    assert outcome['success'] is False and outcome['reason'] == 'cancelled'
    assert outcome['input_nonce'] == 'once'
    assert len(p.calls) == 1


@pytest.mark.parametrize('boundary', ('screen_replaced', 'location', 'timeline', 'disabled'))
def test_lost_native_owner_runs_no_changed_or_submit_callbacks(boundary):
    def exercise(p):
        if boundary == 'screen_replaced':
            p.current.scene_lists.screens['screens', 'custom_input'] = ScreenDisplayable()
        elif boundary == 'location':
            p.current.current = object()
        elif boundary == 'timeline':
            p.runtime.timeline_serial += 1
        else:
            p.ns['vnf_player'].enabled = False
        p.ns['_vnf_execute_observation']()
        assert p.calls == [] and p.changed == []
        assert p.widgets['owned'].content == ''
        assert not p.deliveries[0].get('submitted')
        return 'user-finished'
    p = scenario(kind='action', exercise=exercise)
    assert p.run() == 'user-finished'
    assert p.client.events[-1]['resolved_by'] == 'user'


@pytest.mark.parametrize('base', (Exception, BaseException))
@pytest.mark.parametrize('kind', ('changed', 'action', 'value'))
def test_game_control_exception_identity_is_preserved_without_second_submission(base, kind):
    class Jump(base):
        pass
    control = Jump('game control')
    p = scenario(kind=kind, result=control)
    p.ns['_VNF_CONTROL_EXCEPTIONS'] += (Jump,)
    with pytest.raises(Jump) as raised:
        p.run()
    assert raised.value is control
    assert len(p.changed if kind == 'changed' else p.calls) == 1
    outcomes = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert len(outcomes) == 1 and outcomes[0]['success'] is False


def test_changed_callback_losing_owner_cannot_submit_or_end_replacement_interaction():
    def prepare(p):
        def changed(value):
            p.changed.append(value)
            p.current.current = object()
        p.widgets['owned'].changed = changed

    def exercise(p):
        p.ns['_vnf_execute_observation']()
        assert p.calls == [] and p.changed == ['abc123']
        assert not p.deliveries[0].get('submitted')
        return 'user-finished'
    p = scenario(kind='action', prepare=prepare, exercise=exercise)
    assert p.run() == 'user-finished'
    assert p.client.events[-1]['success'] is False


def test_reentrant_game_submit_does_not_repeat_callback():
    def prepare(p):
        def action():
            p.calls.append('submit')
            p.ns['_vnf_execute_observation']()
            p.ns['_vnf_finish_observation']()
            return 'game-ended'
        p.widgets['owned'].action = action

    def exercise(p):
        with pytest.raises(EndInteraction) as ended:
            p.ns['_vnf_execute_observation']()
        assert p.calls == ['submit']
        return ended.value.value
    p = scenario(kind='action', prepare=prepare, exercise=exercise)
    assert p.run() == 'game-ended'


@pytest.mark.parametrize('input_mode', (False, True))
@pytest.mark.parametrize('enabled', (False, True))
def test_registered_observation_tick_exposes_game_execution_errors(input_mode, enabled):
    import ast
    import test_shim_static
    p = make_model()
    load_shim(['_register_periodic', '_vnf_guard_hook', '_vnf_observer_hook',
               '_vnf_install_hook', '_vnf_engine_entry'], p.ns)
    p.ns['_vnf_clock'] = lambda: 42
    p.renpy.config.periodic_callbacks = []
    p.ns['_vnf_request'].is_input = input_mode
    p.ns['vnf_player'].enabled = enabled
    error = RuntimeError('game callback')
    calls = []
    def execute():
        calls.append('execute')
        raise error
    p.ns['_vnf_execute_observation'] = execute
    # Execute the real registration statement too, so observer wrapping
    # cannot silently reappear at the outer periodic boundary.
    registration = next(node for node in test_shim_static.parse_shim_python().body
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name) and node.value.func.id == '_register_periodic'
        and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id == '_vnf_observation_tick')
    exec(compile(ast.Module(body=[registration], type_ignores=[]), '<registration>', 'exec'), p.ns)
    if enabled:
        with pytest.raises(RuntimeError) as raised:
            p.renpy.config.periodic_callbacks[0]()
        assert raised.value is error
    else:
        p.renpy.config.periodic_callbacks[0]()
    assert calls == (['execute'] if enabled else [])


def test_dynamic_widget_mask_reoffers_before_redacted_success_and_resolution_log():
    logs = []
    def exercise(p):
        p.widgets['owned'].mask = '*'
        p.ns['_vnf_execute_observation']()
        assert p.calls == [] and p.changed == []
        assert p.client.events[-1]['success'] is False
        assert p.client.events[-1]['masked'] is True
        p.answer('second-secret', 'second-nonce')
        with pytest.raises(EndInteraction) as ended:
            p.ns['_vnf_execute_observation']()
        return ended.value.value
    p = scenario(kind='action', result='secret-result', exercise=exercise)
    p.ns['_vnf_log'] = logs.append
    assert p.run() == 'secret-result'
    outcome = p.client.events[-1]
    assert outcome['success'] and outcome['masked']
    assert outcome['input_nonce'] == 'second-nonce'
    assert 'value' not in outcome
    assert 'secret-result' not in repr(outcome) + repr(logs)
    assert '[masked]' in logs[-1]


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('masked', (False, True))
@pytest.mark.parametrize('debug', (False, True))
def test_input_diagnostic_never_formats_the_native_return_object(version, masked, debug):
    import ast
    from test_shim_static import parse_shim_python, function_node

    formatted = []
    class Sentinel:
        def __format__(self, spec):
            formatted.append('format')
            raise ValueError('This game result has no display representation')
        def __str__(self):
            formatted.append('str')
            raise ValueError('This game result has no display representation')
    result = Sentinel()
    for enabled in (False, True):
        p = scenario(version, kind='value', result=result, shim=enabled, masked=masked)
        p.ns['vnf_player'].debug = debug
        tree = parse_shim_python()
        nodes = [function_node(tree, '_vnf_guard_hook'), next(node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == '_VNFPublicCallable')]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), '<public input>', 'exec'), p.ns)
        p.ns['_vnf_input_wrapper'] = p.ns['_VNFPublicCallable'](
            p.ns['_vnf_input_wrapper'], 'renpy.input', p.sdk_ns['input'])
        assert p.run() is result
        assert formatted == []
        outcomes = [event for event in p.client.events if event['type'] == 'input_resolved']
        assert len(outcomes) == int(enabled)
        if enabled:
            assert outcomes[0]['success'] is False and outcomes[0]['reason'] == 'cancelled'
            assert 'value' not in outcomes[0]
        assert p.runtime.native_input_scope is None


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('case', ['unavailable', 'late-reenable', 'partial', 'rearm', 'partial-rearm', 'instant', 'instant-rearm'])
def test_uneditable_input_expires_without_replaying_the_accepted_text(version, case):
    def exercise(p):
        partial = case.startswith('partial')
        request = p.ns['_vnf_request']
        field = p.widgets['owned']
        deadline = request.obs_deadline
        if partial:
            p.ns['_vnf_clock'] = lambda: request.obs_start + .11
            p.ns['_vnf_execute_observation']()
            assert p.changed == ['a']
        field.editable = False
        for stamp in (deadline - 1, deadline, deadline + 3600):
            # A partial edit fails on the first observation of a changed
            # field. Restart polling before that draw, while it is pending.
            if case.startswith('instant') and stamp == deadline:
                p.ns['vnf_player'].allow_user_override = False
                p.ns['_vnf_reconcile_request_input_policy']()
                assert request.external_mode
            if ((case == 'partial-rearm' and stamp == deadline - 1)
                    or (case in ('rearm', 'instant-rearm') and stamp == deadline)):
                delivery = request.input_delivery
                p.ns['vnf_player'].enabled = False
                p.runtime.poll_enabled_token = object()
                p.ns['_vnf_retire_request_poll']()
                p.ns['vnf_player'].enabled = True
                p.ns['_vnf_arm_request_poll']()
                assert request.input_delivery is delivery
                assert p.runtime.request_poll_owner['acquired']
            if (case in ('late-reenable', 'instant') or case.endswith('rearm')) and stamp >= deadline:
                field.editable = True
            p.ns['_vnf_clock'] = lambda: stamp
            p.ns['_vnf_input_after_draw']()
            p.ns['_vnf_periodic_action_poll']()
            p.ns['_vnf_execute_observation']()
        field.editable = True
        p.ns['_vnf_execute_observation']()
        receipt, = [e for e in p.client.events if e.get('input_nonce') == 'once']
        assert not receipt['success']
        assert p.changed == (['a'] if partial else [])
        assert field.content == ('a' if partial else '')
        if partial:
            assert "received 'a'" in receipt['reason'] and 'Enter was not pressed' in receipt['reason']
        else:
            assert 'Nothing was entered' in receipt['reason']
        p.ns['_vnf_input_after_draw']()
        assert len(p.client.requests) == 2 and not request.input_delivery.get('accepted')
        return 'still open'

    p = scenario(version, kind='changed', exercise=exercise)
    p.ns['vnf_player'].allow_user_override = True
    p.ns['vnf_player'].typing_speed = 10.0
    assert p.run() == 'still open'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('hybrid', (False, True), ids=('external', 'hybrid'))
@pytest.mark.parametrize('covered', (False, True), ids=('baseline', 'covered'))
def test_modal_blocks_typing_callback_and_resumes_same_accepted_answer(version, hybrid, covered):
    def exercise(p):
        delivery = p.deliveries[0]
        observation_start = p.ns['_vnf_request'].obs_start
        # Complete the delay deterministically; modal refusal must preserve
        # both this observation and its immutable accepted delivery.
        deadline = p.ns['_vnf_request'].obs_deadline
        p.ns['_vnf_clock'] = lambda: deadline + 3600
        if covered:
            modal = ScreenDisplayable()
            modal.tag, modal.layer, modal.modal, modal.screen = 'cover', 'overlay', True, N()
            modal.child = Container()
            modal.child.children = []
            p.current.scene_lists.screens['overlay', 'cover'] = modal
            p.ns['_vnf_execute_observation']()
            p.ns['_vnf_execute_observation']()
            assert p.changed == [] and p.widgets['owned'].content == ''
            assert p.ns['_vnf_request'].obs_start == observation_start
            assert p.ns['_vnf_request'].input_delivery is delivery
            assert delivery['text'] == 'abc123' and not delivery.get('submitted')
            assert not [e for e in p.client.events if e['type'] == 'input_resolved']
            blocked = [e for e in p.client.events if e['type'] == 'input_blocked']
            assert len(blocked) == 1 and blocked[0]['modal'] == 'cover'
            assert blocked[0]['input_nonce'] == 'once'
            del p.current.scene_lists.screens['overlay', 'cover']
        p.ns['_vnf_execute_observation']()
        p.ns['_vnf_execute_observation']()
        assert p.changed == ['abc123']
        assert p.widgets['owned'].content == 'abc123'
        assert delivery['text'] == 'abc123' and delivery['submitted']
        outcomes = [e for e in p.client.events if e['type'] == 'input_resolved']
        assert len(outcomes) == 1 and outcomes[0]['screen_open']
        assert outcomes[0]['input_nonce'] == 'once' and outcomes[0]['success']
        return 'visible-confirm'
    p = scenario(version, kind='changed', exercise=exercise)
    p.ns['vnf_player'].allow_user_override = hybrid
    assert p.run() == 'visible-confirm'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('change', ['constraint', 'callback'])
def test_still_open_input_receipt_reports_effective_widget_text(version, change):
    def prepare(p):
        widget = p.widgets['owned']
        if change == 'constraint':
            widget.length = 3
        else:
            def changed(value):
                widget.content = value.upper()
            widget.changed = changed

    def exercise(p):
        widget = p.widgets['owned']
        p.ns['_vnf_execute_observation']()
        outcomes = [row for row in p.client.events if row.get('type') == 'input_resolved']
        assert len(outcomes) == 1 and outcomes[0]['screen_open'] is True
        assert outcomes[0]['success'] is True
        assert outcomes[0]['value'] == widget.content == ('abc' if change == 'constraint' else 'ABC123')
    p = scenario(version, kind='changed', prepare=prepare, exercise=exercise)
    p.run()


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_a_modal_opened_by_typing_blocks_enter_like_one_opened_before(version):
    # The field's changed callback opened a covering modal during delivery;
    # Enter then submitted the covered field. It is checked again after typing.
    changes, submissions = [], []
    def prepare(p):
        widget = p.widgets['owned']
        def changed(text):
            changes.append(text)
            modal = ScreenDisplayable()
            modal.tag, modal.layer, modal.modal, modal.screen = 'cover', 'overlay', True, N()
            modal.child = Container()
            modal.child.children = []
            p.current.scene_lists.screens['overlay', 'cover'] = modal
        def submit():
            submissions.append(True)
            return 'confirmed'
        widget.changed = changed
        if version == '8.5.2':
            widget.action = submit
        else:
            widget.value = N(enter=submit)

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        return 'still open'
    p = scenario(version, prepare=prepare, exercise=exercise)
    assert p.run() == 'still open'
    assert changes and not submissions  # Typed, never submitted.
    resolved, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert resolved['success'] is False
    assert "modal screen 'cover'" in resolved['reason'] and 'nothing was submitted' in resolved['reason']


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_a_field_that_cannot_be_confirmed_after_typing_names_no_modal(version):
    # Modal discovery that fails after typing (a changed callback hiding the
    # input screen, say) returns a placeholder, which is not a screen name.
    submissions = []
    def prepare(p):
        widget = p.widgets['owned']
        def changed(text):
            p.ns['_vnf_has_modal_overlay'] = lambda *args, **kwargs: '<input screen unavailable>'
        widget.changed = changed
        if version == '8.5.2':
            widget.action = lambda: submissions.append(True) or 'confirmed'
        else:
            widget.value = N(enter=lambda: submissions.append(True) or 'confirmed')

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        return 'still open'
    p = scenario(version, prepare=prepare, exercise=exercise)
    assert p.run() == 'still open' and not submissions
    resolved, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert resolved['success'] is False and 'nothing was submitted' in resolved['reason']
    assert 'could no longer be confirmed as the active control' in resolved['reason']
    assert 'modal' not in resolved['reason'] and '<' not in resolved['reason']


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('change', ('modal', 'allow', 'exclude', 'length', 'editable'))
def test_fallback_typing_rechecks_field_after_each_edit(version, change):
    changes = []

    def prepare(p):
        widget = p.widgets['owned']
        widget.pixel_width = 3
        widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)

        def changed(text):
            changes.append(text)
            if change == 'modal':
                modal = ScreenDisplayable()
                modal.tag, modal.layer, modal.modal, modal.screen = 'cover', 'overlay', True, N()
                modal.child = Container()
                modal.child.children = []
                p.current.scene_lists.screens['overlay', 'cover'] = modal
            else:
                setattr(widget, change, dict(allow='a', exclude='bcdef', length=1, editable=False)[change])

        widget.changed = changed

    def exercise(p):
        p.ns['_vnf_execute_observation']()
        return 'still open'

    p = scenario(version, prepare=prepare, exercise=exercise)
    answer = p.answer
    p.answer = lambda: answer('abcdef')
    p.run()
    assert changes == ['a']
    receipt, = [e for e in p.client.events if e['type'] == 'input_resolved']
    if change in ('modal', 'editable'):
        assert not receipt['success'] and 'Enter was not pressed' in str(receipt)
    else:
        assert receipt['success'] and receipt['value'] == 'a'


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('change', ('resume', 'mask', 'disable', 'relax'))
def test_callbacks_cannot_restart_a_partial_answer_or_submit_after_a_privacy_change(version, change):
    def prepare(p):
        widget = p.widgets['owned']
        if change != 'mask':
            widget.pixel_width = 3
            widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)
        if change == 'relax':
            widget.exclude = 'b'

        def changed(text):
            p.changed.append(text)
            if change == 'mask':
                widget.mask = '*'
            elif change == 'disable':
                widget.editable = False
            elif change == 'relax':
                widget.exclude = ''
            else:
                widget.content = text.upper()
                if text == 'a':
                    modal = ScreenDisplayable()
                    modal.tag, modal.layer, modal.modal, modal.screen = 'cover', 'overlay', True, N()
                    modal.child = Container()
                    modal.child.children = []
                    p.current.scene_lists.screens['overlay', 'cover'] = modal

        widget.changed = changed

    def exercise(p):
        start = p.ns['_vnf_request'].obs_start
        p.ns['_vnf_elapsed_time'] = lambda: start + 10
        try:
            p.ns['_vnf_execute_observation']()
            if change == 'resume':
                assert p.changed == ['a']
                del p.current.scene_lists.screens['overlay', 'cover']
                p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        return 'still open'

    p = scenario(version, kind='value', prepare=prepare, exercise=exercise)
    answer = p.answer
    p.answer = lambda: answer('abcdef')
    p.ns['vnf_player'].allow_user_override = change != 'mask'
    p.run()
    event, = [e for e in p.client.events if e['type'] == 'input_resolved']
    if change in ('mask', 'disable'):
        assert not p.calls and not event['success']
    else:
        assert p.calls == ['submit'] and event['success']
        assert p.changed == (['a', 'Ab', 'ABc'] if change == 'resume' else ['a', 'ab', 'abc'])


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('target', ['Xabc', 'aXbc', 'abc'])
def test_filtered_prefix_survives_width_fallback(version, target):
    def prepare(p):
        widget = p.widgets['owned']
        widget.exclude = 'X'
        widget.pixel_width = 2
        widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)

        def changed(text):
            p.changed.append(text)
            if not text:
                widget.editable = False

        widget.changed = changed

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value

    p = scenario(version, kind='value', default='a', prepare=prepare, exercise=exercise)
    answer = p.answer
    p.answer = lambda: answer(target)
    assert p.run() == 'validated-result'
    assert p.changed == ['ab'] and p.calls == ['submit']


@pytest.mark.parametrize('version,change', [
    ('7.5.2', 'writer'), ('8.5.2', 'writer'), ('8.5.2', 'enter'),
    ('8.5.2', 'enter-in-place'), ('8.5.2', 'enter-list')])
def test_retained_input_cannot_redirect_an_edit_or_enter(version, change):
    def prepare(p):
        widget = p.widgets['owned']
        if change == 'writer':
            widget.pixel_width = 3
            widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)
        if change == 'enter-in-place':
            from sdk_action_bindings import install
            widget.action = install(p.ns, version).Return('first')
        elif change == 'enter-list':
            widget.action = [widget.action]

        def changed(text):
            p.changed.append(text)
            if change == 'writer':
                widget.changed = p.calls.append
            elif change == 'enter':
                widget.action = lambda: p.calls.append('other submit')
            elif change == 'enter-list':
                widget.action[0] = lambda: p.calls.append('other submit')
            else:
                widget.action.value = 'other'

        widget.changed = changed

    def exercise(p):
        p.ns['_vnf_execute_observation']()
        return 'still open'

    p = scenario(version, kind='changed' if change == 'writer' else 'action', prepare=prepare, exercise=exercise)
    p.run()
    assert p.changed == ['a' if change == 'writer' else 'abc123'] and not p.calls
    receipt, = [e for e in p.client.events if e['type'] == 'input_resolved' and e.get('input_nonce') == 'once']
    assert not receipt['success'] and 'Enter was not pressed' in receipt['reason']


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize("key", ["same", None])
def test_proven_rebuild_keeps_the_same_value_methods(version, key):
    p = make_model(version)
    delivery = {}
    check = p.ns['_vnf_input_callbacks_current']

    class Value:
        def enter(self):
            pytest.fail('Enter ran during inspection')

        def set_text(self, text):
            pytest.fail('An edit ran during inspection')

    owner = {}
    # Only the SDK's captured class proves the complete destination.
    p.runtime.input_discovery_types = {id(Value): (Value, "DictInputValue")}
    for value in (Value(), Value()):
        value.dict, value.key = owner, key
        assert check(N(value=value, changed=value.set_text, action=None), delivery)


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize("extra_target", [False, True])
def test_native_masked_input_rejects_rebuilt_opaque_writer(version, extra_target):
    from test_input_reuse_and_animation import screen_value_sdk
    first, replacement, shared = [], [], {}

    def install(p, bucket):
        w = p.widgets['owned']
        w.value = CustomValue(bucket)
        w.changed = w.value.set_text

    def exercise(p):
        install(p, replacement)
        p.ns['_vnf_input_after_draw']()
        p.ns['_vnf_execute_observation']()
        return 'stopped'

    p = scenario(version, prepare=lambda p: install(p, first), exercise=exercise, masked=True)
    sdk = screen_value_sdk(p)

    class CustomValue(sdk['InputValue']):
        def __init__(self, bucket):
            self.bucket = bucket
            if extra_target:
                self.dict, self.key = shared, "same"

        def get_text(self):
            return self.bucket[-1] if self.bucket else ''

        def set_text(self, text):
            if extra_target:
                self.dict[self.key] = text
            self.bucket.append(text)

        def enter(self):
            return self.get_text()

    p.run()
    assert first == replacement == []
    receipt, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert receipt['success'] is False
    assert 'abc123' not in repr(receipt)


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('storage', ['dict', 'namespace', 'slot', 'class', 'property'])
def test_retained_input_value_binds_enter_without_reading_game_descriptors(version, storage):
    class Value:
        def enter(self):
            return 'first'

    class Slotted:
        __slots__ = ('enter',)

    def prepare(p):
        widget = p.widgets['owned']
        if storage == 'slot':
            widget.value = Slotted()
            widget.value.enter = lambda: 'first'
        elif storage == 'dict':
            widget.value = Value()
            widget.value.enter = lambda: 'first'
        elif storage == 'class':
            widget.value = Value()
        elif storage == 'property':
            def read_enter(value):
                p.calls.append('getter')
                return lambda: 'first'
            Value.enter = property(read_enter)
            widget.value = Value()

        def changed(text):
            p.changed.append(text)
            if storage == 'class':
                Value.enter = lambda self: p.calls.append('other submit')
            elif storage != 'property':
                widget.value.enter = lambda: p.calls.append('other submit')

        widget.changed = changed

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        return 'still open'

    p = scenario(version, kind='value', prepare=prepare, exercise=exercise)
    result = p.run()
    # A property can return a different Enter on every lookup. Refuse
    # before the edit instead of calling the getter to discover its target.
    assert p.changed == ([] if storage == 'property' else ['abc123'])
    assert not p.calls and result == 'still open'
    receipt, = [e for e in p.client.events if e['type'] == 'input_resolved' and e.get('input_nonce') == 'once']
    expected = "Nothing was entered" if storage == "property" else "Enter was not pressed"
    assert not receipt["success"] and expected in receipt["reason"]


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
def test_filtered_default_does_not_clear_and_retype_the_same_answer(version):
    def prepare(p):
        widget = p.widgets['owned']
        widget.exclude = 'X'
        widget.changed = p.changed.append

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value

    p = scenario(version, kind='value', default='abc', prepare=prepare, exercise=exercise)
    answer = p.answer
    p.answer = lambda: answer('aXbc')
    assert p.run() == 'validated-result'
    assert not p.changed


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
def test_discarded_newline_in_single_line_input_is_not_a_callback_boundary(version):
    def prepare(p):
        widget = p.widgets['owned']

        def changed(text):
            p.changed.append(text)
            if text == 'a':
                widget.editable = False

        widget.changed = changed

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value

    p = scenario(version, kind='value', prepare=prepare, exercise=exercise)
    answer = p.answer
    p.answer = lambda: answer('a\nb')
    assert p.run() == 'validated-result'
    assert p.changed == ['ab']


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('redraw', ('same_value', 'new_value', 'edited', 'rebound'))
def test_interrupted_typing_on_redraw_never_replays_an_edit(version, redraw):
    from copy import copy

    def prepare(p):
        widget = p.widgets['owned']
        widget.pixel_width = 3
        widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)

        def changed(text):
            p.changed.append(text)
            p.widgets['owned'].content = text.upper()
            if len(p.changed) == 1:
                widget.allow = '12345'
                modal = ScreenDisplayable()
                modal.tag, modal.layer, modal.modal, modal.screen = 'cover', 'overlay', True, N()
                modal.child = Container()
                modal.child.children = []
                p.current.scene_lists.screens['overlay', 'cover'] = modal

        widget.changed = widget.value.set_text = changed

    def exercise(p):
        widget = p.widgets['owned']
        start = p.ns['_vnf_request'].obs_start
        p.ns['_vnf_elapsed_time'] = lambda: start + 10
        try:
            p.ns['_vnf_execute_observation']()
            assert p.changed == ['a']
            del p.current.scene_lists.screens['overlay', 'cover']
            root = p.current.scene_lists.screens['screens', 'custom_input']
            new = widget if redraw == 'rebound' else copy(widget)
            if redraw in ('new_value', 'rebound'):
                new.value = copy(widget.value)
            if redraw == 'edited':
                new.content = 'Z'
            root.widgets['input'] = p.widgets['owned'] = root.child.children[1] = new
            new.size = lambda: (len(new.rendered_text[1]) + len(new.rendered_text[4]), 1)
            p.ns['_vnf_input_after_draw']()
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        return 'still open'

    p = scenario(version, kind='value', prepare=prepare, exercise=exercise)
    answer = p.answer
    p.answer = lambda: answer('a12345')
    p.ns['vnf_player'].allow_user_override = True
    p.run()
    event, = [e for e in p.client.events if e['type'] == 'input_resolved']
    if redraw == 'same_value':
        assert event['success'] and p.calls == ['submit']
        assert p.changed == ['a', 'A1', 'A12'] and p.widgets['owned'].content == 'A12'
    else:
        assert not p.calls and p.changed == ['a'] and not event['success']
        assert 'Enter was not pressed' in event['reason']


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('chunk', (False, True))
@pytest.mark.parametrize('replace', ('value', 'widget', 'widget_over_default'))
def test_input_rebound_inside_callback_receives_no_later_keys_or_enter(version, chunk, replace):
    from copy import copy

    def prepare(p):
        widget = p.widgets['owned']
        if not chunk:
            widget.pixel_width = 3
            widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)

        def changed(text):
            p.changed.append(text)
            other = widget
            if replace != 'value':
                root = p.current.scene_lists.screens['screens', 'custom_input']
                other = copy(widget)
                other.content = 'new'
                root.widgets['input'] = p.widgets['owned'] = root.child.children[1] = other
            other.value = N(enter=lambda: p.calls.append('other submit'), set_text=p.calls.append)
            other.changed = other.value.set_text

        widget.changed = changed

    def exercise(p):
        start = p.ns['_vnf_request'].obs_start
        p.ns['_vnf_elapsed_time'] = lambda: start + 10
        try:
            p.ns['_vnf_execute_observation']()
            p.ns['_vnf_input_after_draw']()
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        return 'still open'

    p = scenario(version, kind='value', prepare=prepare, exercise=exercise, default='old' if replace == 'widget_over_default' else '')
    answer = p.answer
    p.answer = lambda: answer('abcdef')
    p.ns['vnf_player'].allow_user_override = True
    p.run()
    # A rejected over-width replacement clears the old default first.
    first_key = '' if replace == 'widget_over_default' else 'a'
    assert p.changed == ['abcdef' if chunk else first_key] and not p.calls
    # A cancellation may already have reoffered the field under a new request.
    event, = [e for e in p.client.events if e['type'] == 'input_resolved' and e.get('input_nonce') == 'once']
    assert not event['success'] and 'Typing started' in event['reason']
    assert 'Enter was not pressed' in event['reason']


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('phase', ['truth', 'descriptor'])
@pytest.mark.parametrize('change', ['binding', 'prompt'])
def test_masked_enter_rechecks_binding_after_game_lookup(version, phase, change):
    invoked = []

    def prepare(p):
        widget = p.widgets['owned']

        def redirect():
            if change == 'prompt':
                label = p.renpy.exports.get_screen('custom_input').child.children[0]
                label.text = ['Home?']
            else:
                widget.value = N(enter=lambda: invoked.append(widget.content))

        class Value:
            def __bool__(self):
                if phase == 'truth':
                    redirect()
                return True

            def enter(self):
                invoked.append(widget.content)

            if phase == 'descriptor':
                @property
                def enter(self):
                    pytest.fail("unverifiable Enter descriptor evaluated")
        widget.value = Value()

    def exercise(p):
        p.ns['_vnf_execute_observation']()
        if change == 'prompt':
            p.ns['_vnf_input_after_draw']()
            first, second = p.client.requests
            assert second['id'] != first['id']
            assert second['prompt'] == ('Home?' if phase == 'truth' else 'Name?')
            assert second['masked'] and 'abc123' not in repr(second)
        return 'local answer'

    p = scenario(version, prepare=prepare, masked=True, exercise=exercise)
    p.run()
    assert not invoked
    receipt, = [e for e in p.client.events if e['type'] == 'input_resolved'
                and e['request_id'] == p.client.requests[0]['id']]
    assert receipt['input_nonce'] == 'once'
    assert not receipt['success'] and 'abc123' not in repr(receipt)
    if change == 'prompt' and phase == 'truth':
        assert 'prompt changed' in receipt['reason']
        assert 'Enter was not pressed' in receipt['reason']


def test_unresolved_dotted_destination_never_compares_equal():
    p = make_model("8.5.2")
    check = p.ns['_vnf_input_callbacks_current']

    class Model:
        @property
        def active(self):
            pytest.fail("No game getter should run while binding")

    class Field:
        def set_text(self, text):
            pytest.fail("No write should run while binding")

    p.runtime.input_discovery_types = {id(Field): (Field, "FieldInputValue")}
    value = Field()
    value.object, value.field = Model(), "active.answer"
    widget = N(value=value, changed=value.set_text, action=None)
    delivery = {}
    assert check(widget, delivery)
    assert not check(widget, delivery)


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_native_input_detects_instance_override_of_enter(version):
    check = scenario(version).ns['_vnf_input_callbacks_current']

    class Value:
        def enter(self):
            pytest.fail("must not execute Enter while checking the binding")

    value = Value()
    widget = N(value=value, changed=None, action=None)
    delivery = {}
    assert check(widget, delivery)
    assert check(widget, delivery)
    value.enter = lambda: None
    assert not check(widget, delivery)


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_open_multiword_screen_reoffers_the_same_native_prompt(version):
    def prepare(p):
        screens = p.current.scene_lists.screens
        root = screens.pop(("screens", "hero name"))
        root.screen_name = ("hero", "name")
        root.tag = "hero"
        screens["screens", "hero"] = root

    def exercise(p):
        p.ns["_vnf_execute_observation"]()
        assert p.calls == ["submit"] and p.client.events[-1]["screen_open"]
        p.ns["_vnf_input_after_draw"]()
        first, second = p.client.requests
        assert second["id"] != first["id"] and second["logical_request_id"] == first["id"]
        return "confirmed"

    p = scenario(version, "value", None, prepare=prepare, exercise=exercise)
    p.ns["_vnf_input_wrapper"]("Name?", screen="hero name")


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_native_masked_truncation_has_a_value_free_receipt(version):
    p = scenario(version, masked=True, prepare=lambda p: setattr(p.widgets["owned"], "length", 3))
    p.run()
    event, = [e for e in p.client.events if e["type"] == "input_resolved"]
    assert event["success"] and event["masked"] and event.get("text_altered"), event
    assert "value" not in event and "text" not in event


def test_passive_input_declarations_require_stored_bounded_fields():
    ns = make_model("8.5.2").ns

    load_shim(["_vnf_input_field_key"], ns)

    class Fields:
        def __bool__(self):
            pytest.fail("truth hook")
        def __iter__(self):
            pytest.fail("iterator hook")

    class Value:
        identity_fields = ("owner",)
        owner = object()
        equality_fields = ("slot",)
        slot = None
        key = None

    value = Value()
    widget = N(value=value, changed=None, action=None)
    check = ns["_vnf_input_callbacks_current"]
    delivery = {}
    assert check(widget, delivery) and check(widget, delivery)
    assert delivery["input_callbacks"][-1][2]  # None is a valid key.
    missing = object()
    assert ns["_vnf_stored_field"](Value, "unknown", missing) is missing
    for invalid in (Fields(), None, ("slot",) * 33, (Fields(),)):
        value.equality_fields = invalid
        ns["_vnf_input_field_key"]((0,), widget)
        delivery = {}
        assert check(widget, delivery) and not check(widget, delivery)


def test_dotted_input_rejects_callable_getattribute():
    ns = make_model("8.5.2").ns

    class Getter:
        def __call__(self, name):
            pytest.fail("dynamic lookup")

    class Owner:
        __getattribute__ = Getter()
        sub = object()

    assert ns["_vnf_dotted_owners"](Owner(), "sub.answer") is None


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("default", ["", "Z", "abcdef"])
@pytest.mark.parametrize("limited", [False, True])
def test_callback_restoring_prior_text_does_not_trigger_width_replay(version, default, limited):
    def compare(shim):
        p = scenario(version, kind="changed", shim=shim, default=default)
        show = p.sdk_ns["show_screen"]

        def validating_screen(*args, **kwargs):
            show(*args, **kwargs)
            widget = p.widgets["owned"]
            if limited:
                widget.pixel_width = 100
                widget.size = lambda: (10, 1)

            def validate(text):
                p.changed.append(text)
                if text != default:
                    widget.update_text(default, True)

            widget.changed = validate

        p.sdk_ns["show_screen"] = p.renpy.exports.show_screen = validating_screen
        p.run()
        return p.changed, p.widgets["owned"].content

    assert compare(True) == compare(False) == (["abc123", default], default)


@pytest.mark.parametrize('transfer', ['JumpException', 'CallException'])
@pytest.mark.parametrize('masked', [True, False])
def test_native_submit_transfer_reports_the_external_answer_once(transfer, masked):
    from collections import OrderedDict
    from vnflight.slot_ingest import record_input_outcome

    signal = type(transfer, (Exception,), {})
    error = signal()
    p = scenario(kind='action', result=error, masked=masked)
    p.ns['_VNF_CONTROL_EXCEPTIONS'] += (signal,)
    with pytest.raises(signal) as caught:
        p.run()
    assert caught.value is error and p.calls == ['submit']
    outcome, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert outcome['success'] and outcome['resolved_by'] == 'external'
    assert outcome['input_nonce'] == 'once' and 'reason' not in outcome
    if masked:
        assert outcome['masked'] and 'abc123' not in repr(outcome)

    request_id = outcome['request_id']
    slot = N(_input_results=OrderedDict([(request_id, dict(status='pending', input_nonce='once', masked=masked))]),
             pending_request=None)
    assert record_input_outcome(slot, dict(outcome))
    assert slot._input_results[request_id]['value'] == (None if masked else 'abc123')


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
@pytest.mark.parametrize("masked", [False, True])
def test_width_rejection_at_same_caret_never_submits_old_default(version, masked):
    def prepare(p):
        widget = p.widgets["owned"]
        widget.pixel_width = 3
        widget.size = lambda: (sum(2 if ch in "W*" else 1 for ch in
                                   widget.rendered_text[1] + widget.rendered_text[4]), 1)
        widget.changed = p.changed.append

    p = scenario(version, kind="value", default="ii", prepare=prepare, masked=masked)
    answer = p.answer
    p.answer = lambda: answer("WW")
    p.run()
    assert p.calls == [] and p.changed == []
    assert p.widgets["owned"].content == "ii"
    failures = [e for e in p.client.events if e.get("type") == "input_resolved"]
    assert len(failures) == 1 and not failures[0]["success"]
    assert "WW" not in str(failures)


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
def test_matching_default_while_typing_never_sends_an_empty_edit(version):
    def prepare(p):
        widget = p.widgets['owned']
        def changed(text):
            p.changed.append(text)
            if not text:
                widget.editable = False
        widget.changed = changed

    def exercise(p):
        start = p.ns['_vnf_request'].obs_start
        for offset in (0.01, 0.2, 1, 32):
            p.ns['_vnf_clock'] = lambda: start + offset
            try:
                p.ns['_vnf_execute_observation']()
            except EndInteraction as end:
                return end.value
            assert p.widgets['owned'].content == 'abc123'

    p = scenario(version, kind='value', default='abc123', prepare=prepare, exercise=exercise)
    p.ns['vnf_player'].allow_user_override = True
    p.ns['vnf_player'].typing_speed = 10.0
    assert p.run() == 'validated-result'
    assert p.changed == [] and p.calls == ['submit']


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('trigger', ['filter', 'cover', 'disable', 'replace'])
def test_recheck_after_game_lookups_before_edit_or_enter(version, trigger):
    def prepare(p):
        widget = p.widgets['owned']
        def cover():
            modal = ScreenDisplayable()
            modal.tag, modal.layer, modal.modal, modal.screen = 'cover', 'overlay', True, N()
            modal.child = Container()
            modal.child.children = []
            p.current.scene_lists.screens['overlay', 'cover'] = modal

        class Value:
            def __bool__(self):
                if trigger == 'cover':
                    cover()
                elif trigger == 'disable':
                    widget.editable = False
                elif trigger == 'replace':
                    widget.content = 'replacement'
                return True

            def enter(self):
                p.calls.append('enter')
                return 'done'

        class Filter:
            def search(self, char):
                cover()
                return True

        widget.value = Value()
        widget.changed = p.changed.append
        if trigger == 'filter':
            widget.allow = Filter()

    p = scenario(version, kind='value', prepare=prepare)
    assert p.run() == 'user-confirmed'
    assert p.calls == []
    assert p.changed == ([] if trigger == 'filter' else ['abc123'])
    resolved, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert resolved['success'] is False
