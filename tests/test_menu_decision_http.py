"""Follow a displayed choice through the real shim, HTTP bridge and client.

Only engine scheduling/rendering is a stand-in. The menu wrapper, transforms,
publication, formatter, numbered resolution, decision binding and executor run.
The oracle is the source action's return value, never the generated ID table.
"""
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
from vnflight.session_runtime import open_session


LABELS = ('Warm greeting', 'Ask about the road', 'Ask about the village', 'Leave')
VALUES = ('warm', 'road', 'village', 'leave')


@pytest.mark.parametrize('shape', ['no_ids', 'all_ids', 'some_ids', 'hidden',
                                  'delegated', 'numeric_id', 'duplicate_ids',
                                  'blank_empty', 'blank_space', 'blank_tab',
                                  'native_empty_caption'])
@pytest.mark.parametrize('scrape', ['none', 'before_read', 'after_read'])
def test_numbered_choice_runs_the_action_the_agent_was_shown(
        running_bridge, tmp_path, shape, scrape):
    peer = provision(running_bridge, 'owned-menu')
    labels = list(LABELS)
    if shape.startswith('blank_'):
        labels[2] = {'blank_empty': '', 'blank_space': ' ', 'blank_tab': '\t'}[shape]
    if shape == 'native_empty_caption':
        labels[2] = ''
    selected_source = 3 if shape == 'native_empty_caption' else 2
    displayed = labels[selected_source] if labels[selected_source].strip() else '[unlabelled choice]'
    agent = open_session(environment=agent_environment(peer, tmp_path / 'agent', {})).client()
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
        assert code == 200, (path, reply)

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
        if shape.startswith('mismatched_'):
            # Simulate a publisher that assigns a displayed label another
            # row's ID. Canonical interactions still name the actual actions.
            event['choices'] = [dict(row) for row in event['choices']]
            a, b = event['choices'][1:3]
            if shape == 'mismatched_missing':
                b['id'] = 'not-an-interaction'
            elif shape == 'mismatched_ambiguous':
                event['interactions'] = [dict(row) for row in event['interactions']]
                event['interactions'][1]['id'] = b['id']
            else:
                a['id'], b['id'] = b['id'], a['id']
        requests.append(event)
        post('/request', event)
        return identity

    ns['_vnf_client'].push_event = ns['_vnf_client'].push_event_sync = push
    ns['_vnf_client'].push_request = request
    ns['_vnf_client']._source_id = peer.fixture_shim_instance
    push(dict(type='context', context='in_game'))

    def adapter(actions, context):
        for action in actions:
            if action['source'] != 'choice':
                continue
            index = labels.index(action['label'])
            if shape == 'all_ids':
                action['id'] = 'adapter-' + str(index)
            elif shape == 'duplicate_ids':
                action['id'] = 'shared'
            elif index == 0 and shape != 'no_ids':
                action['id'] = '2' if shape == 'numeric_id' else 'friendly'
            if shape == 'hidden' and index == 1:
                action['hidden'] = True
        return actions

    ns['_vnf_action_transforms'].append((40, adapter))
    items = []
    for label, value in zip(labels, VALUES):
        action = ChoiceReturn(value)
        action.label, action.location = label, p.contexts[-1].current
        items.append((label, action))
    report = {}

    def native(drawn):
        nonlocal executing
        root = e.add('choice')
        # SDK display_menu removes the action from a truly empty caption.
        # A custom renderer can draw an empty-label button instead. Whitespace
        # remains a legitimate native choice on both paths.
        drawn = [(label, action if label or shape == 'blank_empty' else None)
                 for label, action in drawn]
        root.scope['items'] = drawn
        root.children = [Button(label, action) for label, action in drawn if action is not None]
        root.child = root.children[-1]
        if scrape == 'before_read':
            e.publish()
        ctx = handlers.HandlerContext(agent)
        shown = handlers.handle_state(ctx, {'format': 'text', 'brief': False})
        text = handlers.render_tool_result_text(shown)
        controls = (agent.presented_decision or {}).get('controls') or []
        if shape == 'native_empty_caption':
            assert all(row['label'] != '[unlabelled choice]' for row in controls)
        selected = next(row for row in controls if row['label'] == displayed)
        assert '{}: {}'.format(selected['number'], displayed) in text
        report['shown'] = selected
        if scrape == 'after_read':
            e.publish()
        admitted = handlers.handle_act(ctx, {'target': str(selected['number']), 'wait': False})
        if shape.startswith('mismatched_'):
            assert not admitted.get('ok'), admitted
            assert admitted.get('reason') == 'numbered_identity_mismatch', admitted
            code, body = shim_request(peer, 'GET', base + '/command')
            assert code == 200 and body.get('command') is None, body
            assert p.ends == [] and not receipts
            return None
        if scrape == 'after_read' and not admitted.get('ok'):
            # A first draw may add native binding evidence. Refusal is safe;
            # it must execute nothing and a fresh read must remain actionable.
            assert admitted.get('_stale_numeric_act'), admitted
            code, body = shim_request(peer, 'GET', base + '/command')
            assert code == 200 and body.get('command') is None, body
            assert p.ends == [] and not receipts
            handlers.handle_state(ctx, {'format': 'text', 'brief': False})
            selected = next(row for row in agent.presented_decision['controls']
                            if row['label'] == displayed)
            admitted = handlers.handle_act(ctx, {'target': str(selected['number']), 'wait': False})
        report['admitted'] = admitted
        assert admitted.get('ok'), admitted
        code, body = shim_request(peer, 'GET', base + '/command')
        assert code == 200, body
        executing = body['command']
        assert executing, body
        report['command'] = executing
        result = ns['_vnf_cmd_act']('act', dict(executing['args'], nonce=executing['nonce']))
        if result:
            push(dict(result, type='command_result', command='act'))
        if ns['_vnf_request'].obs_target is not None:
            ns['_vnf_finish_observation']()
        return p.ends[-1] if p.ends else None

    if shape != 'blank_empty':
        ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    renderer = ns['_vnf_make_menu_wrapper'](native)
    if shape == 'delegated':
        def custom(rows):
            return renderer([('Drawn ' + label, action) for label, action in reversed(rows)])
        result = ns['_vnf_make_menu_wrapper'](custom, public_name='menu')(items)
    else:
        result = renderer(items)

    if shape.startswith('mismatched_'):
        assert result is None and p.ends == [] and not receipts
        return
    assert result == VALUES[selected_source] and p.ends == [VALUES[selected_source]], report
    assert report['command']['args']['expected_interaction']['display_label'] == labels[selected_source]
    finals = [row for row in receipts if not row.get('execution_pending')]
    assert finals and finals[-1].get('success') is True, receipts
    assert not any(row.get('label') not in (None, labels[selected_source], displayed) for row in receipts), receipts
    code, transaction = agent._get('/transaction', params={'action_nonce': executing['nonce']})
    assert code == 200, transaction
    assert transaction['transaction']['transaction_state'] in ('applied', 'settled'), transaction
    assert len(requests) == 1


@pytest.mark.parametrize('mismatch', ['ids', 'missing', 'ambiguous'])
def test_initial_request_label_mismatch_is_refused_before_any_screen_scrape(running_bridge, tmp_path, mismatch):
    test_numbered_choice_runs_the_action_the_agent_was_shown(
        running_bridge, tmp_path, 'mismatched_' + mismatch, 'none')
