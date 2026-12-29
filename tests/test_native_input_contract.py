"""Input callback screen scope and monotonic native-completion privacy."""
import ast
import json
from types import SimpleNamespace as N

import pytest

from native_input_submission_helpers import (
    Container, EndInteraction, IgnoreEvent, FIXTURES, ScreenDisplayable, Text,
    execute_sdk, install_input_dispatch, load_shim, make_model,
)
from credential_helpers import shim_request
from test_native_input_submission import scenario
from test_native_input_masking import ANSWER, connect_http
from test_session_runtime import running_bridge
import test_shim_static


def periodic(p):
    load_shim(['_register_periodic', '_vnf_guard_hook', '_vnf_observer_hook',
               '_vnf_install_hook', '_vnf_engine_entry'], p.ns)
    p.ns['_vnf_clock'] = lambda: 42
    p.renpy.config.periodic_callbacks = []
    registration = next(node for node in test_shim_static.parse_shim_python().body
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name) and node.value.func.id == '_register_periodic'
        and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id == '_vnf_observation_tick')
    exec(compile(ast.Module(body=[registration], type_ignores=[]), '<registration>', 'exec'), p.ns)
    return p.renpy.config.periodic_callbacks[0]


def screen_variable(p, name):
    version = '6.99.12' if p.version == '6.99.4' else p.version
    row = json.loads((FIXTURES / 'engine_button_execution_context.json').read_text())[version]['set_screen_variable_call']
    ns = dict(renpy=p.renpy)
    execute_sdk(row, ns)
    action = type('SetScreenVariable', (), {'__call__': ns['__call__'],
        'value_to_set': lambda self: True})()
    action.name, action.value = name, True
    return action


def synthetic_privacy_model(version, server, initial_mask):
    """Actual SDK Input methods, shim discovery and dispatch, and HTTP receipts."""
    p = make_model(version)
    p.answer = lambda *args: None
    peer, _ = connect_http(p, server)
    ns = p.ns
    load_shim(['_vnf_refresh_screen_inputs', '_vnf_input_screen_still_filled',
               '_vnf_input_field_key', '_vnf_screen_input_eligible',
               '_vnf_called_screen_owner'], ns)
    ns.update(_vnf_screen_input_key=[None], _vnf_screen_input_context=[None])
    p.renpy.exports.current_interact_type = lambda: 'screen'
    p.runtime.called_screen_owner = (p.current, {'screen': 'form', 'layer': 'screens'})
    selected = p.Input(dict(default='', editable=True, allow=None, exclude='{}',
        length=None, pixel_width=None, mask=initial_mask, multiline=False))
    writes = []
    selected.changed, selected._location = writes.append, ('owned-form.rpy', 10)
    owner = ScreenDisplayable()
    owner.child = Container()
    owner.child.children = [Text('Owned privacy form'), selected]
    owner.widgets, owner.scope = {'username': selected}, {}
    owner.screen_name, owner.layer, owner.tag, owner.modal = ('form',), 'screens', 'form', False
    owner.phase, owner.copied_from, owner.screen = 1, None, N()
    p.current.scene_lists.screens['screens', 'form'] = owner

    def refresh():
        return ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens',
            modal=False, texts=['Owned privacy form'], _input_widgets=[((1,), selected)])])

    def accept(text, request_id):
        # The synthetic player first reads the field it is answering.
        assert peer.pending()["id"] == request_id
        result = peer.input_text(text, request_id=request_id, wait=False, timeout=2)
        assert result['accepted'], result
        code, lease = shim_request(peer, 'GET', peer._url('/action') + '?request_id=' + request_id)
        assert code == 200 and lease['action'] is not None, lease
        assert ns['_vnf_publish_polled_action'](p.runtime.request_poll_owner, lease['action'], 0)
        ns['_vnf_periodic_action_poll']()
        assert ns['_vnf_request'].input_delivery['accepted']

    return N(p=p, peer=peer, ns=ns, selected=selected, writes=writes,
             refresh=refresh, accept=accept)


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('initial_mask,next_mask,refresh_at', [
    (None, None, 'after-accept'), ('*', '*', 'after-accept'),
    (None, '*', 'dispatch-only'), (None, '*', 'after-accept'),
    ('*', None, 'after-accept'), (None, '*', 'before-accept'),
], ids=('plain', 'masked', 'new-mask-dispatch', 'new-mask-after-accept',
        'unmask-remains-private', 'new-mask-before-accept'))
def test_synthetic_mask_transition_preserves_published_contract_over_http(
        running_bridge, version, initial_mask, next_mask, refresh_at):
    m = synthetic_privacy_model(version, running_bridge, initial_mask)
    m.refresh()
    old_id = m.ns['_vnf_request'].request_id
    assert old_id and m.p.client.requests[-1]['masked'] is (initial_mask is not None)
    text = 'owned-first-answer'
    if refresh_at != 'before-accept':
        m.accept(text, old_id)
    m.selected.mask = next_mask
    if refresh_at != 'dispatch-only':
        m.refresh()
    if refresh_at == 'before-accept':
        refused = m.peer.input_text(text, request_id=old_id, wait=False, timeout=2)
        assert not refused.get('accepted') and not refused.get('input_pending'), refused
    m.ns['_vnf_execute_observation']()
    code, old = m.peer._get('/input-result', params={'request_id': old_id})
    assert code == 200, old
    changed_to_private = initial_mask is None and next_mask is not None
    if changed_to_private:
        # The old public attempt must terminate before any game mutation.
        assert m.writes == [] and m.selected.content == ''
        assert old['status'] == 'cancelled' and old['success'] is False, old
        assert old.get('value') is None
        assert (m.peer.state().get('pending_request') or {}).get('id') != old_id
        if refresh_at != 'before-accept':
            assert old['masked'] is False  # The accepted identity stays public.
            replay = m.peer.input_text(text, request_id=old_id, wait=False, timeout=2)
            assert not replay.get('confirmed') and not replay.get('input_pending'), replay
            assert replay['submitted_text'] == text and replay['masked'] is False
        m.refresh()
        request_id = m.ns['_vnf_request'].request_id
        assert request_id and request_id != old_id
        assert m.p.client.requests[-1]['masked'] is True
        assert m.p.client.requests[-1]['default'] == ''
        text = 'owned-fresh-private-answer'
        m.accept(text, request_id)
        m.ns['_vnf_execute_observation']()
    else:
        request_id = old_id
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    replay = m.peer.input_text(text, request_id=request_id, wait=False, timeout=2)
    assert code == 200 and receipt['status'] == 'resolved' and receipt['success'], receipt
    assert replay['confirmed'] and replay['screen_open'] and not replay.get('input_pending'), replay
    assert m.writes == [text] and m.selected.content == text
    private = initial_mask is not None or next_mask is not None
    assert receipt['masked'] is private
    outcome = [row for row in m.p.client.events if row['type'] == 'input_resolved'
               and row['request_id'] == request_id]
    assert len(outcome) == 1 and outcome[0]['success']
    if private:
        assert text not in json.dumps(dict(receipt=receipt, replay=replay, outcome=outcome))
    else:
        assert receipt['value'] == text
    m.refresh()
    assert m.ns['_vnf_request'].request_id is None  # No duplicate filled-field request.


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
def test_synthetic_mask_refresh_during_callback_preserves_inflight_attempt_over_http(
        running_bridge, version):
    m = synthetic_privacy_model(version, running_bridge, None)
    seen = []

    def changed(text):
        m.writes.append(text)
        delivery = m.ns['_vnf_request'].input_delivery
        m.selected.mask = '*'
        m.refresh()
        assert m.ns['_vnf_request'].request_id == request_id
        assert m.ns['_vnf_request'].input_delivery is delivery
        assert delivery['callback_in_flight'] and not delivery.get('outcome_reported')
        assert not any(row['type'] == 'input_resolved' for row in m.p.client.events)
        m.ns['_vnf_execute_observation']()  # A nested tick must not invoke us again.
        seen.append('returned')

    m.selected.changed = changed
    m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    text = 'already-public-agent-answer'
    m.accept(text, request_id)
    m.ns['_vnf_execute_observation']()
    assert seen == ['returned'] and m.writes == [text] and m.selected.content == text
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    replay = m.peer.input_text(text, request_id=request_id, wait=False, timeout=2)
    assert code == 200 and receipt['status'] == 'cancelled', receipt
    assert not replay.get('confirmed') and not replay.get('input_pending'), replay
    assert replay['submitted_text'] == text and replay['masked'] is False
    outcome = [row for row in m.p.client.events if row['type'] == 'input_resolved']
    assert len(outcome) == 1 and outcome[0]['success'] is False
    assert outcome[0]['masked'] is True and 'value' not in outcome[0]
    assert m.ns['_vnf_request'].request_id is None


@pytest.mark.parametrize('version,kind', [('7.5.2', 'value'), ('8.5.2', 'value'), ('8.5.2', 'action')])
@pytest.mark.parametrize('disabled', (False, True), ids=('stays-editable', 'changed-disables'))
@pytest.mark.parametrize('native', (False, True), ids=('shim-http', 'sdk-enter-control'))
def test_input_callback_can_disable_enter_without_losing_text_receipt(
        running_bridge, version, kind, disabled, native):
    m = synthetic_privacy_model(version, running_bridge, None)
    effects = []
    text = 'owned-disabled-answer'

    def changed(value):
        m.writes.append(value)
        m.selected.editable = not disabled

    def submit():
        effects.append('submit')
        return 'owned-enter-result'

    m.selected.changed = changed
    if kind == 'action':
        m.selected.action = submit
    else:
        m.selected.value = N(enter=submit)
    m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    if native:
        screen_api = m.p.renpy.display.screen
        screen_api.push_current_screen(m.ns['_vnf_screen_input_owner'][0])
        try:
            m.selected.update_text(text, True, check_size=True)
            entered = m.selected.event(N(binding='input_enter', type=0), 0, 0, 0)
        finally:
            screen_api.pop_current_screen()
        assert entered == (None if disabled else 'owned-enter-result')
    else:
        m.accept(text, request_id)
        if disabled:
            m.ns['_vnf_execute_observation']()
        else:
            with pytest.raises(EndInteraction) as ended:
                m.ns['_vnf_execute_observation']()
            assert ended.value.value == 'owned-enter-result'
        code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
        replay = m.peer.input_text(text, request_id=request_id, wait=False, timeout=2)
        assert code == 200 and receipt['success'] and receipt['status'] == 'resolved', receipt
        assert replay['confirmed'] and receipt['value'] == text, replay
        assert bool(receipt.get('screen_open')) is disabled
        assert m.ns['_vnf_request'].request_id is None
    assert m.writes == [text] and m.selected.content == text
    assert effects == ([] if disabled else ['submit'])


@pytest.mark.parametrize('submitted,stage', [
    ('changed', 'enter'), ('unchanged', 'enter'), ('changed', 'filter'),
    ('changed', 'removed'), ('unchanged', 'removed'), ('changed', 'disappearing'),
])
@pytest.mark.parametrize('sibling_mask', [None, '*'])
def test_enter_link_preserves_form_privacy_over_http(running_bridge, submitted, sibling_mask, stage):
    from test_external_link_policy import RECORDS
    from vnflight.shim_schema import shim_payload_error

    m = synthetic_privacy_model('8.5.2', running_bridge, None)
    native = dict(Action=type('Action', (), {}), DictEquality=type('DictEquality', (), {}), renpy=m.p.renpy)
    row = RECORDS['8.5.2']
    exec(compile(row['source'], row['path'], 'exec'), native)
    m.p.renpy.store.OpenURL = native['OpenURL']
    m.p.runtime.action_binding_types = m.ns['_vnf_capture_sdk_action_types']()
    m.ns['vnf_player'].external_links = 'return'
    m.p.renpy.exports.open_url = lambda url: pytest.fail('blocked link opened')
    owner = m.p.current.scene_lists.screens['screens', 'form']
    sibling = m.p.Input(dict(default='', editable=False, mask=sibling_mask))
    sibling.update_text('sibling-marker', False)
    url = 'https://example.invalid/' + sibling.content
    m.selected.update_text('unchanged', True)
    m.selected.action = native['OpenURL'](url)
    m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    m.accept(submitted, request_id)
    # Even a sibling appearing after publication affects callback diagnostics.
    owner.child.children.append(sibling)
    owner.widgets['password'] = sibling
    if stage in ('filter', 'disappearing'):
        load_shim(['_vnf_guard_external_url'], m.ns)

        class Filter:
            def search(self, char):
                if stage == 'disappearing':
                    owner.child.children.remove(sibling)
                    del owner.widgets['password']
                m.ns['_vnf_guard_external_url'](url)
        m.selected.allow = Filter()
    if stage == 'removed':
        m.refresh()
        owner.child.children.remove(sibling)
        del owner.widgets['password']
    m.ns['_vnf_execute_observation']()
    event, = [e for e in m.p.client.events if e['type'] == 'input_resolved']
    assert shim_payload_error(event) is None
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and not receipt['masked'] and not receipt['success']
    assert event['urls'] == receipt['urls'] == (['[masked]'] if sibling_mask else [url])
    if sibling_mask:
        assert sibling.content not in repr((event, receipt))


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('selected_mask', (None, '*'), ids=('public-field', 'masked-field'))
@pytest.mark.parametrize('sibling_mask', (None, '*'), ids=('plain-sibling', 'masked-sibling'))
def test_synthetic_field_privacy_is_owned_by_selected_widget_over_http(
        running_bridge, version, selected_mask, sibling_mask):
    p = make_model(version)
    p.answer = lambda *args: None
    peer, _ = connect_http(p, running_bridge)
    ns = p.ns
    load_shim(['_vnf_refresh_screen_inputs', '_vnf_input_screen_still_filled',
               '_vnf_input_field_key', '_vnf_screen_input_eligible'], ns)
    ns['_vnf_called_screen_owner'] = lambda **kwargs: None
    ns['_vnf_screen_input_key'] = [None]
    ns['_vnf_screen_input_context'] = [None]
    p.renpy.exports.current_interact_type = lambda: 'screen'
    p.renpy.python = N(py_eval=lambda expression, locals=None: eval(expression, {}, locals or {}))
    props = dict(default='', editable=True, allow=None, exclude='{}', length=None,
                 pixel_width=None, mask=selected_mask, multiline=False)
    selected = p.Input(props)
    sibling = p.Input(dict(props, mask=sibling_mask, editable=False))
    writes = []
    selected.changed = writes.append
    selected._location, sibling._location = ('owned-form.rpy', 10), ('owned-form.rpy', 11)
    owner = ScreenDisplayable()
    owner.child = Container()
    owner.child.children = [Text('Owned profile form'), selected, sibling]
    owner.widgets, owner.scope = {'username': selected, 'input': sibling}, {}
    owner.screen_name, owner.layer, owner.tag, owner.modal = ('form',), 'screens', 'form', True
    owner.phase, owner.copied_from, owner.screen = 1, None, N(sensitive='True')
    p.current.scene_lists.screens['screens', 'form'] = owner
    def rows():
        return [dict(_tag='form', _layer='screens', modal=True, texts=['Owned profile form'],
                     _input_widgets=[((1,), selected), ((2,), sibling)])]
    ns['_vnf_refresh_screen_inputs'](rows())
    request_id = ns['_vnf_request'].request_id
    assert request_id and ns['_vnf_screen_input_widget'][0] is selected
    assert p.client.requests[-1]['masked'] is (selected_mask is not None)
    text = 'Owned field answer'
    assert peer.input_text(text, wait=False, timeout=2)['accepted']
    code, body = shim_request(peer, 'GET', peer._url('/action') + '?request_id=' + request_id)
    assert code == 200 and body['action'] is not None
    assert ns['_vnf_publish_polled_action'](p.runtime.request_poll_owner, body['action'], 0)
    ns['_vnf_periodic_action_poll']()
    assert ns['_vnf_input_observation_current']()
    ns['_vnf_execute_observation']()
    code, receipt = peer._get('/input-result', params={'request_id': request_id})
    assert code == 200
    public = peer.input_text(text, wait=False, timeout=2)
    ns['_vnf_refresh_screen_inputs'](rows())
    assert writes == [text] and selected.content == text and sibling.content == ''
    assert receipt['success'] is True and receipt['screen_open'] is True, receipt
    assert public['confirmed'] is True and public['screen_open'] is True, public
    assert receipt['masked'] is (selected_mask is not None)
    if selected_mask is not None:
        assert text not in json.dumps(dict(receipt=receipt, public=public, events=p.client.events))
    else:
        assert receipt['value'] == text
    assert ns['_vnf_filled_input_screen'][0]
    assert ns['_vnf_request'].request_id is None  # A completed field is not offered twice.


@pytest.mark.parametrize('version,kind', [('6.99.4', 'changed'), ('7.5.2', 'changed'),
    ('7.5.2', 'value'), ('8.5.2', 'changed'), ('8.5.2', 'value'), ('8.5.2', 'action')])
@pytest.mark.parametrize('native', (False, True), ids=('shim-periodic', 'native-control'))
def test_screen_variable_input_callbacks_match_enclosing_sdk_event_over_http(
        running_bridge, version, kind, native):
    seen = []

    def prepare(p):
        owner = root()
        owner.scope['submitted'] = False
        action = screen_variable(p, 'submitted')
        def callback(*args):
            seen.append(p.renpy.current_screen())
            return action()
        widget = p.widgets['owned']
        if kind == 'changed':
            widget.changed = callback
        elif kind == 'value':
            widget.value = N(enter=callback)
        else:
            widget.action = callback

    def exercise(p):
        widget = p.widgets['owned']
        owner = root()
        if native:
            # A real typing event reaches update_text through ScreenDisplayable.event.
            p.renpy.display.screen.push_current_screen(owner)
            try:
                widget.update_text(ANSWER, True, check_size=True)
            finally:
                p.renpy.display.screen.pop_current_screen()
                p.renpy.display.screen._current_screen = outside
            try:
                owner.event(N(binding='input_enter', type=0), 0, 0, 1)
            except IgnoreEvent:
                pass
            p.renpy.display.screen._current_screen = outside  # SDK6 pop lacks global.
        else:
            tick()
        assert owner.scope['submitted'] is True
        assert seen == [owner]
        assert p.renpy.current_screen() is outside
        assert p.renpy.display.screen.current_screen_stack == []
        return 'later-user-confirmation'

    p = scenario(version=version, prepare=prepare, exercise=exercise)
    outside = N(copied_from=None)
    p.renpy.display.screen._current_screen = outside
    root, tick = install_input_dispatch(p), periodic(p)
    peer, _ = connect_http(p, running_bridge)
    assert p.run() == 'later-user-confirmation'
    result = peer.input_text(ANSWER, wait=False, timeout=2)
    if not native:
        assert result['confirmed'] and result['screen_open'], result


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('mode', ('plain', 'initial', 'draw', 'completion', 'draw_then_unmask', 'context_loss'))
def test_human_completion_privacy_is_monotonic_and_http_contract_is_truthful(
        running_bridge, version, mode):
    secret = 'fixture-human-private-result'
    ids, logs = [], []

    def exercise(p):
        owner = root()
        widget = p.widgets['owned']
        ids.append(p.ns['_vnf_request'].request_id)
        if mode not in ('plain', 'initial'):
            widget.mask = '*'
        if mode == 'context_loss':
            p.current.current = object()
        if mode in ('draw', 'draw_then_unmask'):
            p.ns['_vnf_input_after_draw']()
            p.ns['_vnf_input_after_draw']()
            ids.append(p.ns['_vnf_request'].request_id)
            assert ids[-1] != ids[0]
            assert p.client.requests[-1]['masked'] is True
            if mode == 'draw_then_unmask':
                widget.mask = None
                p.ns['_vnf_input_after_draw']()
        widget.update_text(secret, True, check_size=True)
        return owner.event(N(binding='input_enter', type=0), 0, 0, 1)

    p = scenario(version=version, exercise=exercise, masked=mode == 'initial')
    p.ns['vnf_player'].allow_user_override = True
    p.ns['_vnf_log'] = logs.append
    root = install_input_dispatch(p)
    peer, _ = connect_http(p, running_bridge)
    p.answer = lambda: p.ns['_vnf_input_after_draw']()  # No agent action is admitted.
    assert p.run() == secret
    records = []
    for request_id in ids:
        status, record = peer._get('/input-result', params={'request_id': request_id})
        assert status == 200
        assert record.get('input_nonce') is None and record.get('submitted_text') is None
        assert record['status'] != 'pending'
        records.append(record)
    events = [row for row in p.client.events if row['type'] == 'input_resolved']
    if mode == 'plain':
        assert records[-1]['success'] and records[-1]['value'] == secret
    else:
        public = json.dumps(dict(state=peer.state(), records=records, events=events, logs=logs))
        assert secret not in public
        if mode in ('completion', 'context_loss'):
            assert records[0]['success'] is False  # No masked contract was published in time.
        else:
            assert records[-1]['success'] and records[-1]['masked']
        assert '[masked]' in logs[-1]


@pytest.mark.parametrize('kind', ('changed', 'value', 'action'))
@pytest.mark.parametrize('exit_kind', ('return', 'error', 'end'))
def test_callback_mask_unwind_redacts_new_native_value_without_rewriting_accepted_text(
        running_bridge, kind, exit_kind):
    private = 'fixture-callback-private-result'
    error = RuntimeError(private)
    seen, logs = [], []

    def prepare(p):
        widget = p.widgets['owned']
        def callback(*args):
            seen.append(p.renpy.current_screen())
            widget.mask = '*'
            if exit_kind == 'error':
                raise error
            if exit_kind == 'end':
                raise EndInteraction(private)
            return private
        if kind == 'changed':
            widget.changed = callback
        elif kind == 'value':
            widget.value = N(enter=callback)
        else:
            widget.action = callback

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as result:
            return result.value
        return private

    p = scenario(prepare=prepare, exercise=exercise)
    p.ns['_vnf_log'] = logs.append
    peer, _ = connect_http(p, running_bridge)
    if exit_kind == 'error':
        with pytest.raises(RuntimeError) as raised:
            p.run()
        assert raised.value is error
    else:
        assert p.run() == private
    status, record = peer._get('/input-result', params={'request_id': p.client.requests[0]['id']})
    assert status == 200 and record['success'] is False and record['status'] != 'pending'
    assert record['submitted_text'] == ANSWER and record['masked'] is False
    assert seen == [p.current.scene_lists.screens['screens', 'custom_input']]
    public = json.dumps(dict(state=peer.state(), record=record, events=p.client.events, logs=logs))
    assert private not in public
    assert p.renpy.current_screen() is None


@pytest.mark.parametrize('version', ('6.99.4', '7.5.2', '8.5.2'))
@pytest.mark.parametrize('exit_kind', ('return', 'error', 'control', 'end'))
def test_nested_callback_restores_screen_and_context_on_native_control_flow(version, exit_kind):
    class Control(BaseException):
        pass
    error = RuntimeError('fixture game error')
    control = Control('fixture control')
    outside, child_owner = N(copied_from=None), N(copied_from=None)
    observed = []

    def prepare(p):
        owner = p.current.scene_lists.screens['screens', 'input' if version == '6.99.4' else 'custom_input']
        def changed(value):
            observed.append(p.renpy.current_screen())
            def child():
                api = p.renpy.display.screen
                previous = api._current_screen
                api.push_current_screen(child_owner)
                try:
                    assert p.renpy.current_screen() is child_owner
                    if exit_kind == 'error':
                        raise error
                    if exit_kind == 'control':
                        raise control
                    if exit_kind == 'end':
                        raise EndInteraction('native-ended')
                    return 'child-return'
                finally:
                    api.pop_current_screen()
                    api._current_screen = previous
            options = {'_clear_layers': False} if version == '8.5.2' else {}
            assert p.sdk_ns['invoke_in_new_context'](child, **options) == 'child-return'
            assert p.renpy.current_screen() is owner
        p.widgets['owned'].changed = changed

    def exercise(p):
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as result:
            return result.value
        return 'later-confirm'

    p = scenario(version=version, prepare=prepare, exercise=exercise)
    p.ns['_VNF_CONTROL_EXCEPTIONS'] += (Control,)
    p.renpy.display.screen._current_screen = outside
    if exit_kind in ('error', 'control'):
        with pytest.raises(type(error if exit_kind == 'error' else control)) as raised:
            p.run()
        assert raised.value is (error if exit_kind == 'error' else control)
    else:
        assert p.run() == ('native-ended' if exit_kind == 'end' else 'later-confirm')
    assert observed == [p.current.scene_lists.screens['screens', 'input' if version == '6.99.4' else 'custom_input']]
    assert p.renpy.current_screen() is outside
    assert p.renpy.display.screen.current_screen_stack == []
    assert p.renpy.game.context() is p.current
    assert p.runtime.native_input_scope is None


def test_draw_cannot_adopt_replacement_owner_for_an_accepted_input():
    def exercise(p):
        scope = p.ns['_vnf_request'].poll_scope
        owner = scope.input_screen_owner
        replacement = type(owner)()
        replacement.__dict__.update(owner.__dict__)
        p.current.scene_lists.screens['screens', 'custom_input'] = replacement
        p.ns['_vnf_input_after_draw']()
        p.ns['_vnf_execute_observation']()
        assert scope.input_screen_owner is owner
        assert not p.deliveries[0].get('submitted')
        assert p.calls == [] and p.changed == []
        return 'user-finished'

    p = scenario(kind='action', exercise=exercise)
    assert p.run() == 'user-finished'


@pytest.mark.parametrize('version,kind', [('7.5.2', 'value'), ('8.5.2', 'action')])
def test_a_game_submit_that_jumps_reports_the_text_as_received(running_bridge, version, kind):
    """An Input action Jump(...) or a value.enter() that jumps took the text
    and moved the story on, yet the receipt once said
    "Input interaction was abandoned"."""
    m = synthetic_privacy_model(version, running_bridge, None)
    JumpException = type('JumpException', (Exception,), {})
    m.ns['_VNF_CONTROL_EXCEPTIONS'] += (JumpException,)
    effects = []
    text = 'owned-jumping-answer'

    def submit():
        effects.append('submit')
        raise JumpException('owned_after_input')

    if kind == 'action':
        m.selected.action = submit
    else:
        m.selected.value = N(enter=submit)
    m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    m.accept(text, request_id)
    with pytest.raises(JumpException):
        m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt['success'] and receipt['status'] == 'resolved', receipt
    assert receipt['value'] == text
    assert effects == ['submit'] and m.writes == [text]


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
@pytest.mark.parametrize("mode", ["filtered", "auto", "fault", "public-auto", "public-fault"])
def test_progressive_delivery_reports_only_the_actual_outcome(running_bridge, version, mode):
    m = synthetic_privacy_model(version, running_bridge, None if mode.startswith("public-") else "*")
    player = m.ns["vnf_player"]
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns["_vnf_time"] = N(time=lambda: now[0])
    m.ns["_vnf_clock"] = lambda: now[0]
    state = m.ns["_vnf_exception"] = N(masked_callback=False)
    m.selected.length = 4
    def changed(text):
        if len(text) == 4:
            if mode in ("auto", "public-auto"):
                raise EndInteraction("done")
            if mode in ("fault", "public-fault"):
                raise RuntimeError("private " + text)
    m.selected.changed = changed
    m.refresh()
    if mode == "public-fault":
        owner = m.ns["_vnf_screen_input_owner"][0]
        owner.child.children.extend(Container() for _ in range(300))
    key = m.ns["_vnf_request"].request_id
    m.accept("QzWx63", key)
    tick = m.ns["_vnf_observation_tick"]
    now[0] += .41
    if mode == "filtered":
        tick()
        now[0] += 3
        tick()
    else:
        with pytest.raises(EndInteraction if mode in ("auto", "public-auto") else RuntimeError):
            tick()
    code, receipt = m.peer._get("/input-result", params={"request_id": key})
    if mode == "public-fault":
        assert code == 200 and not receipt["success"] and not receipt["masked"]
        assert receipt["reason"] == "The input could not be submitted."
        assert "private QzWx" not in json.dumps(receipt)
        return
    if mode == "public-auto":
        assert code == 200 and receipt["success"] and receipt["value"] == "QzWx", receipt
        assert receipt["ended_while_typing"]
        result = m.peer.input_text("QzWx63", request_id=key, wait=False, timeout=2)
        from vnflight.handlers import render_tool_result_text
        text = render_tool_result_text(result)
        assert "ended" in text and "accepted" not in text and "Submitted." not in text
        return
    assert code == 200 and receipt["masked"], receipt
    assert "QzWx" not in json.dumps(receipt)
    if mode == "fault":
        assert state.masked_callback and not receipt["success"]
        reports = []
        load_shim(["_vnf_observe_exception"], m.ns)
        m.ns.update(_vnf_mouse=N(sync=lambda: None), _vnf_log=reports.append,
                    _vnf_append_anomaly_log=reports.append, _vnf_fire_anomaly=reports.append)
        m.ns["_vnf_observe_exception"](RuntimeError("private QzWx"))
        assert "masked form" in str(reports) and "QzWx" not in str(reports)
        assert not state.masked_callback
    else:
        assert receipt["success"] and receipt.get("text_altered"), receipt
        result = m.peer.input_text("QzWx63", request_id=key, wait=False, timeout=2)
        assert result["confirmed"] and result.get("text_altered"), result
        from vnflight.handlers import render_tool_result_text
        text = render_tool_result_text(result)
        if mode == "auto":
            assert receipt["ended_while_typing"] and "ended" in text
            assert "accepted" not in text and "Submitted." not in text
        else:
            assert "different value" in text
        from vnflight.result_json import friendly_json_result
        assert friendly_json_result("input_text", result)["text_altered"] is True
        assert "QzWx" not in json.dumps(result)


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_large_form_with_graphical_mask_does_not_hide_callback_outcomes(version, running_bridge):
    m = synthetic_privacy_model(version, running_bridge, None)
    root = Container()
    root.children = [Container() for _ in range(4100)]
    root.children[0].mask = "graphic"
    delivery = {}
    check = m.ns["_vnf_capture_input_privacy"]
    assert not check(delivery, widget=m.selected, owner=root)
    assert not delivery.get("private_callbacks")
    m.selected.mask = "*"
    root.children.append(m.selected)
    check(delivery, owner=root)
    assert delivery.get("private_callbacks")


def test_typing_does_not_rescan_large_public_form_for_every_edit(running_bridge):
    m = synthetic_privacy_model("8.5.2", running_bridge, None)
    m.refresh()
    owner = m.ns["_vnf_screen_input_owner"][0]
    filler = [Container() for _ in range(4100)]
    owner.child.children.extend(filler)
    visits = []
    read = m.ns["_vnf_binding_instance_dict"]
    def counted(item):
        if item is filler[-1]:
            visits.append(1)
        return read(item)
    m.ns["_vnf_binding_instance_dict"] = counted
    invoke = m.ns["_vnf_input_callback"]
    delivery = m.ns["_vnf_request"].input_delivery
    for char in "abcdef":
        invoke(delivery, m.selected.changed, char)
    assert 0 < len(visits) <= 2
    assert not delivery.get("private_callbacks") and not delivery.get("masked")
    sibling = m.p.Input(dict(default="", mask="*", editable=False))
    owner.child.children.append(sibling)
    def fault():
        raise ValueError("private sibling")
    with pytest.raises(ValueError):
        invoke(delivery, fault)
    assert delivery.get("private_callbacks") and not delivery.get("masked")
    m.selected.mask = "*"
    invoke(delivery, m.selected.changed, "last")
    assert delivery["masked"]


@pytest.mark.parametrize("large", [True, False])
def test_filter_removing_masked_sibling_cannot_publish_its_error(large, running_bridge):
    m = synthetic_privacy_model("8.5.2", running_bridge, None)
    root = m.p.current.scene_lists.screens["screens", "form"]
    if large:
        root.child.children.extend(Container() for _ in range(4100))
    sibling = m.p.Input(dict(default="", editable=False, mask="*"))
    marker = "owned-synthetic-marker"
    sibling.update_text(marker, False)
    m.refresh()
    key = m.ns["_vnf_request"].request_id
    m.accept("try", key)
    root.child.children.append(sibling)

    class Filter:
        def search(self, ch):
            root.child.children.remove(sibling)
            raise ValueError(sibling.content)

    m.selected.allow = Filter()
    with pytest.raises(ValueError):
        m.ns["_vnf_execute_observation"]()
    event, = [e for e in m.p.client.events if e["type"] == "input_resolved"]
    code, result = m.peer._get("/input-result", params={"request_id": key})
    assert code == 200 and result["status"] == "cancelled" and not event["success"]
    assert marker not in repr((event, result))


@pytest.mark.parametrize("storage", ["normal", "hidden", "property", "getter", "enter"])
def test_input_rechecks_destination_before_writing(storage, running_bridge):
    m = synthetic_privacy_model("8.5.2", running_bridge, None)
    original, other = {}, {}

    class Value:
        if storage == "hidden":
            __dict__ = None
        elif storage == "property":
            __dict__ = property(lambda self: pytest.fail("unexpected dictionary lookup"))
        elif storage == "getter":
            def __getattribute__(self, name):
                return object.__getattribute__(self, name)

        def set_text(self, value):
            self.object[self.field] = value

        def enter(self):
            return None

        if storage == "enter":
            enter = property(lambda self: pytest.fail("unexpected Enter lookup"))

    value = Value()
    value.object, value.field = original, "owned"
    m.selected.value, m.selected.changed = value, value.set_text
    m.refresh()
    m.accept("sample", m.ns["_vnf_request"].request_id)
    if storage != "normal":
        value.object = other
    m.ns["_vnf_execute_observation"]()
    assert not other
    assert original == ({"owned": "sample"} if storage == "normal" else {})


@pytest.mark.parametrize("storage", ["dynamic", "owner_only", "field_only", "stored", "removed"])
def test_input_rechecks_dynamic_destination_before_writing(running_bridge, storage):
    m = synthetic_privacy_model("8.5.2", running_bridge, None)
    original, replacement = {}, {}
    accesses = []

    class DynamicValue:
        def __getattr__(self, name):
            if name in ("object", "field"):
                accesses.append(name)
                return self._target if name == "object" else "answer"
            raise AttributeError(name)

        def set_text(self, text):
            self.object[self.field] = text

        def enter(self):
            return None

    value = DynamicValue()
    if storage in ("owner_only", "stored", "removed"):
        value.object = original
    if storage in ("field_only", "stored", "removed"):
        value.field = "answer"
    value._target = original
    m.selected.value, m.selected.changed = value, value.set_text
    m.refresh()
    key = m.ns["_vnf_request"].request_id
    m.accept("sample", key)
    value._target = replacement
    if storage == "removed":
        del value.object
    m.ns["_vnf_execute_observation"]()
    assert not accesses and not replacement
    if storage == "stored":
        assert original == {"answer": "sample"}
        return
    assert not original
    code, receipt = m.peer._get("/input-result", params={"request_id": key})
    assert code == 200 and receipt["status"] == "cancelled" and not receipt["success"]
