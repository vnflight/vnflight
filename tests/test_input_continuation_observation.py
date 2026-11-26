"""A saved masked attempt proves the old send, never a new supplied value."""
import json

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight.client import BridgeClient, input_continuation_metadata
from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text


@pytest.mark.parametrize('resolved', [False, True])
@pytest.mark.parametrize('same_text', [False, True])
def test_resumed_masked_attempt_only_confirms_its_previous_submission(running_bridge, resolved, same_text):
    original = provision(running_bridge, 'owned')
    state = running_bridge.slots.get(original.credential.binding.slot_id)
    state.set_pending_request(dict(type='input_request', id='pin', prompt='PIN?', masked=True))
    assert original.input_text('FAKE-old-value', wait=False)['input_pending']
    action = state.consume_action('pin')
    assert action['text'] == 'FAKE-old-value'
    if resolved:
        state.push_event(dict(type='input_resolved', request_id='pin', input_nonce=action['input_nonce'],
                             success=True, resolved_by='external', masked=True))
    saved = json.loads(json.dumps(input_continuation_metadata(original._pending_input)))
    assert 'FAKE-old-value' not in json.dumps(saved)
    resumed = BridgeClient(original.bridge_url, credential=original.credential)
    resumed._pending_input = saved
    posts = []
    real_post = resumed._post
    def post(*args, **kwargs):
        posts.append(args)
        return real_post(*args, **kwargs)
    resumed._post = post
    answer = handle_tool(HandlerContext(client=resumed), 'input_text', dict(
        text='FAKE-old-value' if same_text else 'FAKE-new-value', wait=False))
    assert answer['confirmed'] is False and answer['success'] is False
    assert answer['accepted'] is False and answer['execution_applied'] is False
    assert answer['action_outcome'] == 'refused'
    assert answer['previous_input_confirmed'] is resolved
    assert answer['input_pending'] is not resolved
    assert answer['reason'] == 'input_continuation_observed'
    assert 'not submitted' in answer['message']
    rendered = render_tool_result_text(answer)
    assert rendered.count(answer['message']) == 1
    assert not posts
    assert not any(value in json.dumps(answer) for value in ('FAKE-old-value', 'FAKE-new-value'))
    assert (resumed._pending_input is None) is resolved


def test_saved_but_never_sent_attempt_can_submit_the_new_supplied_text(running_bridge):
    client = provision(running_bridge, 'owned')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.set_pending_request(dict(type='input_request', id='pin', masked=True))
    client._pending_input = dict(body=dict(type='input', request_id='pin',
        instance_id=state.instance_id, reset_generation=state.reset_generation, attempt_id='a' * 32))
    answer = client.input_text('FAKE-current-value', wait=False)
    assert answer['accepted'] and answer['input_pending']
    action = state.consume_action('pin')
    assert action['text'] == 'FAKE-current-value'
    state.push_event(dict(type='input_resolved', request_id='pin', input_nonce=action['input_nonce'],
                         success=True, resolved_by='external', masked=True))
    assert client.input_text('FAKE-current-value', wait=False)['confirmed']
