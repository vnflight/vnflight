"""One request's shown choice/button identities before and after its scrape."""
import json
import threading
import uuid

import pytest

from credential_helpers import agent_environment, provision, shim_request
from test_modal_reachability import engine
from test_session_runtime import running_bridge  # noqa: F401
from test_shim_static import exec_shim_nodes, shim_nodes
from test_visible_action_scrape import Button, ChoiceReturn
from vnflight import handlers
from vnflight.decision import decision_target_key, interaction_fingerprint
from vnflight.session_runtime import open_session


@pytest.mark.parametrize('surface,target', [('native_menu', 'Return'),
                                           ('native_menu_late_context', 'Return'),
                                           ('raw_screen', '1'), ('raw_screen', 'Inspect artifact'),
                                           ('raw_covered', '1'), ('raw_covered', 'Inspect artifact')])
def test_current_panel_control_keeps_its_identity_through_http(running_bridge, surface, target):
    """An outer request or absent canonical scrape cannot erase the shown binding."""
    peer = provision(running_bridge, 'current-panel')
    state = running_bridge.slots.get(peer.credential.binding.slot_id)
    native_menu = surface.startswith('native_menu')
    label = 'Return' if native_menu else 'Inspect artifact'
    control = dict(id='panel:Return', source='button', type='other',
                   display_label=label, screen='panel', index=1,
                   action_strs=['Return None'])
    button = dict(id=control['id'], label=label, screen='panel',
                  index=1, category='item')
    state.push_event(dict(type='context', context=(
        'game_menu' if surface == 'native_menu' else 'in_game')))
    if native_menu or surface == 'raw_covered':
        state.set_pending_request(dict(type='choice_request', id='outer',
            choices=['Hidden choice'], interactions=[dict(id='outer-choice',
                source='choice', type='choice', index=1, choice_index=1,
                display_label='Hidden choice')]))
    screen = dict(type='screen_content', screens=['panel'],
                  buttons=[button], interactions=[control])
    if surface == 'raw_covered':
        screen.update(choices_covered=True, overlay_active=True,
                      modal_screens=['panel'], modal_overlay_screens=['panel'])
    state.push_event(screen)
    if native_menu:
        state.push_event(dict(type='game_state', interactions=[control],
                             screen_buttons=[button]))
    if surface == 'native_menu_late_context':
        state.push_event(dict(type='context', context='game_menu'))
    ctx = handlers.HandlerContext(peer)
    shown = handlers.handle_state(ctx, {'brief': False})
    assert label in handlers.render_tool_result_text(shown)
    if surface == 'raw_screen':
        assert '1: Inspect artifact' in handlers.render_tool_result_text(shown)
    if native_menu:
        assert 'pending' not in shown['_data']
        refused = handlers.handle_act(ctx, {'target': 'Hidden choice', 'wait': False})
        assert not refused.get('ok') and state.consume_command() is None
    else:
        # A raw screen can be displayed before its canonical game_state. It
        # does not yet grant the complete act capability; preserve that guard.
        refused = handlers.handle_act(ctx, {'target': target, 'wait': False})
        assert not refused.get('ok') and state.consume_command() is None
        state.push_event(dict(type='game_state', interactions=[control],
                             screen_buttons=[button]))
        handlers.handle_state(ctx, {'brief': False})
    result = handlers.handle_act(ctx, {'target': target, 'wait': False})
    command = state.consume_command()
    assert result.get('ok') and command, result
    assert command['args'].get('id') == control['id']
    assert command['args']['expected_interaction'] == interaction_fingerprint(control)


def test_live_main_menu_store_keeps_new_request_binding_through_http(running_bridge):
    """A game whose live screens run with store.main_menu set (rule D1:
    the shim reports title_showing=False) keeps the new request's binding."""
    peer = provision(running_bridge, 'menu-return-opt-out')
    state = running_bridge.slots.get(peer.credential.binding.slot_id)
    state.push_event(dict(type='context', context='in_game'))
    button = dict(id='panel:Return', label='Return', screen='panel', index=1,
                  category='item')
    panel = dict(id=button['id'], display_label='Return', source='button',
                 type='other', screen='panel', index=1, action_strs=['Return None'])
    state.push_event(dict(type='screen_content', main_menu=True, title_showing=False, screens=['panel'],
                         buttons=[button], interactions=[panel]))
    state.push_event(dict(type='game_state', interactions=[panel], screen_buttons=[button]))
    choice = dict(id='outer-choice', display_label='Continue story', source='choice',
                  type='choice', index=1, choice_index=1)
    state.set_pending_request(dict(type='choice_request', id='new-choice',
                                  choices=['Continue story'], interactions=[choice]))
    ctx = handlers.HandlerContext(peer)
    shown = handlers.handle_state(ctx, {'brief': False})
    assert 'Continue story' in handlers.render_tool_result_text(shown)
    result = handlers.handle_act(ctx, {'target': 'Continue story', 'wait': False})
    command = state.consume_command()
    assert result.get('ok') and command, result
    assert command['args'].get('id') == choice['id']
    assert command['args']['expected_interaction'] == interaction_fingerprint(choice)


def follow_decision(peer, directory, *, hud, promoted, target, expected, scrape):
    agent = open_session(environment=agent_environment(peer, directory, {})).client()
    base = peer.bridge_url + peer.slot_prefix
    e = engine()
    ns, p = e.ns, e.p
    ns['vnf_player'].auto_skip_single_choice = False
    exec_shim_nodes(shim_nodes('_vnf_begin_observation', '_vnf_focus_snapshot_is_current'), ns)
    ns['_vnf_arm_request_poll'].__globals__['_vnf_start_poll_worker'] = (
        lambda kind: {'wake': threading.Event()})
    sequence, receipts, requests = 0, [], []
    executing = None

    def post(path, event):
        nonlocal sequence
        sequence += 1
        wire = json.loads(json.dumps(event))
        wire.update(_shim_instance=peer.fixture_shim_instance, _source_lane='story',
                    _source_id=peer.fixture_shim_instance, _source_seq=sequence)
        code, reply = shim_request(peer, 'POST', base + path, wire)
        assert code == 200, reply

    def push(event, return_item=False):
        if event.get('type') == 'command_result' and executing is not None:
            event = dict(event, nonce=executing['nonce'])
            for field in ('instance_id', 'reset_generation'):
                if field in executing:
                    event.setdefault(field, executing[field])
            receipts.append(event)
        post('/event', event)
        return event if return_item else None

    def request(kind, req_id=None, **fields):
        identity = req_id or uuid.uuid4().hex
        event = dict(fields, type=kind, id=identity, logical_request_id=identity,
                     timeline_serial=ns['_vnf_runtime'].timeline_serial,
                     interaction_owner=ns['_vnf_context_token']())
        requests.append(event)
        post('/request', event)
        return identity

    ns['_vnf_client'].push_event = ns['_vnf_client'].push_event_sync = push
    ns['_vnf_client'].push_request = request
    ns['_vnf_client']._source_id = peer.fixture_shim_instance
    push(dict(type='context', context='in_game'))
    for index, label in enumerate(hud):
        e.add('hud_' + str(index), label=label)
    if promoted:
        def promote(actions, context):
            for row in actions:
                if row['source'] == 'button':
                    row['promoted'] = True
            return actions
        ns['_vnf_action_transforms'].append((40, promote))
    items = []
    for label, value in [('Stay', 'stay'), ('Leave', 'leave')]:
        action = ChoiceReturn(value)
        action.label, action.location = label, p.contexts[-1].current
        items.append((label, action))

    def native(drawn):
        nonlocal executing
        root = e.add('choice')
        root.scope['items'] = list(drawn)
        root.children = [Button(label, action) for label, action in drawn]
        root.child = root.children[-1]
        if scrape:
            e.publish()
        ctx = handlers.HandlerContext(agent)
        shown = handlers.handle_state(ctx, {'format': 'text', 'brief': False})
        # Native request button ids survive the HTTP schema and projection;
        # presentation reuses their canonical interactions before any scrape.
        raw = shown['_data']['_pending_raw']
        published = raw['promoted_buttons' if promoted else 'screen_buttons']
        canonical = {row['id']: row for row in raw['interactions'] if row['source'] == 'button'}
        assert len(published) == len(hud)
        assert all(row.get('id') in canonical and
                   row['label'] == canonical[row['id']]['display_label'] for row in published)
        text = handlers.render_tool_result_text(shown)
        assert '1: Stay' in text and '2: Leave' in text
        if promoted:
            assert 'Map' in text
            assert [row['number'] for row in agent.presented_decision['controls']] == [1, 2]
        else:
            assert '3: ' + hud[0] in text
        result = handlers.handle_act(ctx, {'target': target, 'wait': False})
        code, body = shim_request(peer, 'GET', base + '/command')
        assert code == 200, body
        executing = body.get('command')
        if expected is None:
            assert not result.get('ok') and executing is None, (text, result, body)
            assert result.get('_ambiguous_act_target') or 'ambiguous' in str(result).lower(), result
            return None
        if expected == NOT_VISIBLE:
            # Whole-word matching; a mid-word fragment names nothing.
            assert not result.get('ok') and executing is None, (text, result, body)
            assert result.get('reason') == 'target_not_visible', result
            assert result.get('_target_not_visible_at_act') and result.get('delivery') == 'not_sent', result
            return None
        assert result.get('ok') and executing, (text, result, body)
        args = executing['args']
        assert args.get('id'), args  # Never send the label back for a second fuzzy resolution.
        assert args['expected_interaction']['display_label'] == expected[1], args
        outcome = ns['_vnf_cmd_act']('act', dict(args, nonce=executing['nonce']))
        if outcome:
            push(dict(outcome, type='command_result', command='act'))
        if ns['_vnf_request'].obs_target is not None:
            ns['_vnf_finish_observation']()
        if ns['_vnf_runtime']._vnf_native_action_queue is not None:
            ns['_vnf_execute_native_action_once']()
        return p.ends[-1] if p.ends else None

    ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    ns['_vnf_make_menu_wrapper'](native)(items)
    assert p.ends == (['leave'] if expected == ('choice', 'Leave') else [])
    if expected == NOT_VISIBLE:
        expected = None
    assert e.calls == ([expected[1]] if expected and expected[0] == 'button' else [])
    if expected:
        assert any(row.get('success') and not row.get('execution_pending') for row in receipts), receipts
        code, result = agent._get('/transaction', params={'action_nonce': executing['nonce']})
        assert code == 200 and result['transaction']['transaction_state'] in ('applied', 'settled'), result
    assert len(requests) == 1


NOT_VISIBLE = 'not_visible'


@pytest.mark.parametrize('scrape', [False, True])
def test_request_buttons_share_choice_resolution_and_numbering(running_bridge, tmp_path, scrape):
    provision(running_bridge, 'keepalive')
    cases = [
        (('Leave',), False, target, None) for target in ('Leave', 'Leav')
    ] + [
        (('Leave',), False, 'eave', NOT_VISIBLE),
        (('Leave',), False, '2', ('choice', 'Leave')),
        (('Leave',), False, '3', ('button', 'Leave')),
        (('Map',), False, 'Map', ('button', 'Map')),
        (('Map',), False, '3', ('button', 'Map')),
        (('Map',), True, 'Map', ('button', 'Map')),
        (('Map', 'Map'), False, 'Map', None),
    ]
    for index, (hud, promoted, target, expected) in enumerate(cases):
        peer = provision(running_bridge, 'request-button-' + str(index))
        try:
            follow_decision(peer, tmp_path / str(index), hud=hud, promoted=promoted,
                            target=target, expected=expected, scrape=scrape)
        finally:
            peer.free_slot(peer.credential.binding.slot_id)


@pytest.mark.parametrize('change', ['first_scrape', 'replacement', 'withdrawal',
                                   'scrape_removal', 'binding', 'modal'])
def test_request_button_occurrence_survives_only_continuous_publication(
        running_bridge, change):
    client = provision(running_bridge, 'request-occurrence')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    button = dict(id='hud:Map', source='button', type='other', display_label='Map',
                  screen='hud', index=2, binding_revision=1, binding_support='snapshot')
    choice = dict(id='1', source='choice', type='choice', display_label='Stay',
                  index=1, choice_index=1)
    request = dict(type='choice_request', id='menu', choices=['Stay'],
                   interactions=[choice, button], timeline_serial=1)
    state.push_event(dict(type='context', context='in_game'))
    state.set_pending_request(dict(request))
    original = client.state()['decision']
    key = decision_target_key(button)
    assert key in original['target_occurrences']
    if change == 'first_scrape':
        state.push_event(dict(type='game_state', choice_request_id='menu',
                              interactions=[choice, dict(button)], timeline_serial=1))
    elif change == 'replacement':
        state.set_pending_request(dict(request, id='empty', interactions=[]))
        assert key not in state.get_state()['decision']['target_occurrences']
        state.set_pending_request(dict(request, id='next'))
    elif change == 'withdrawal':
        state.push_event(dict(type='choice_withdrawn', request_id='menu', success=False))
        assert key not in state.get_state()['decision']['target_occurrences']
        state.set_pending_request(dict(request, id='next'))
    elif change == 'scrape_removal':
        state.push_event(dict(type='game_state', choice_request_id='menu', interactions=[]))
        assert key not in state.get_state()['decision']['target_occurrences']
        state.push_event(dict(type='game_state', choice_request_id='menu', interactions=[choice, button]))
    elif change == 'binding':
        state.set_pending_request(dict(request, interactions=[choice, dict(button, binding_revision=2)]))
    else:
        state.push_event(dict(type='game_state', modal_overlay_screens=['modal'],
                              interactions=[], timeline_serial=1))
    current = client.state()['decision']
    if change == 'first_scrape':
        assert current['target_occurrences'][key] == original['target_occurrences'][key]
    else:
        assert current['target_occurrences'].get(key) != original['target_occurrences'][key]
    result = client.act_transaction('hud:Map', expected_decision=original,
        expected_interaction=interaction_fingerprint(button), accept_timeout=2)
    command = state.consume_command()
    if change == 'first_scrape':
        assert result.get('accepted') or result.get('ok'), result
        assert command and command['args']['id'] == 'hud:Map'
    else:
        assert result.get('ok') is False and command is None, result
