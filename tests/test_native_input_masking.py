"""Native widget masking must agree with the bridge's accepted input contract."""
import json
from types import SimpleNamespace as N

import pytest

from credential_helpers import provision, shim_request
from native_input_submission_helpers import EndInteraction, screen_input_properties
from test_native_input_submission import scenario
from test_session_runtime import running_bridge


# A short hex string like abc123 can occur in an unrelated random nonce,
# shim instance or surface digest. Keep checking those fields too.
ANSWER = 'mask!7'


def assert_private(public, *markers):
    """Report the fixture marker and its location without dumping the payload."""
    def check(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                check(key, path + '.<key>')
                check(child, f'{path}.{key}')
        elif isinstance(value, list):
            for index, child in enumerate(value):
                check(child, f'{path}[{index}]')
        elif isinstance(value, str):
            for marker in markers:
                if marker in value:
                    pytest.fail(f'Exposed fixture marker {marker!r} in {path}', pytrace=False)

    check(json.loads(json.dumps(public)), 'public')


def test_mask_diagnostic_identifies_the_field_without_dumping_its_contents():
    with pytest.raises(pytest.fail.Exception) as error:
        assert_private(dict(logs=[('error', 'unrelated detail ' + ANSWER)]), ANSWER)
    assert str(error.value) == f"Exposed fixture marker {ANSWER!r} in public.logs[0][1]"


def connect_http(p, server):
    """Run the source-executed shim against an actual owned HTTP bridge."""
    client = provision(server, 'native-mask-fixture')
    sequence = [0]
    responses = []

    def post(route, row):
        sequence[0] += 1
        body = dict(row, _shim_instance=client.fixture_shim_instance,
                    _source_lane='story', _source_seq=sequence[0])
        for _ in range(3):
            status, result = shim_request(client, 'POST', client._url(route), body)
            # The real shim resends a retryable refusal (a briefly busy
            # journal file) with the same source sequence; so does this one.
            if not (status == 503 and isinstance(result, dict) and result.get('error_class') == 'retry'):
                break
        responses.append((status, result))
        assert status == 200, result

    original_request, original_event = p.client.push_request, p.client.push_event

    def request(kind, **fields):
        request_id = original_request(kind, **fields)
        post('/request', p.client.requests[-1])
        return request_id

    def event(row):
        original_event(row)
        post('/event', row)

    p.client.push_request = request
    p.client.push_event = p.client.push_event_sync = event
    original_answer = p.answer

    def answer(text=ANSWER, nonce=None):
        p.ns['_vnf_input_after_draw']()
        request_id = p.ns['_vnf_request'].request_id
        assert request_id is not None
        accepted = client.input_text(text, wait=False, timeout=2)
        assert accepted['accepted'], accepted
        status, lease = shim_request(client, 'GET',
            client._url('/action') + '?request_id=' + request_id)
        assert status == 200 and lease['action'] is not None
        return original_answer(text, lease['action']['input_nonce'])

    p.answer = answer
    return client, responses


def test_sdk_screen_mask_overrides_id_properties_only_when_requested():
    properties = {'input': {'default': '', 'mask': None}}
    assert screen_input_properties(properties, mask='*', prefer_screen_to_id=True)['mask'] == '*'
    assert screen_input_properties(properties, mask='*', prefer_screen_to_id=False)['mask'] is None


def test_fallback_request_crosses_http_without_exposing_masked_input(running_bridge):
    p = scenario(masked=True, default='fixture-private-default')
    original_show = p.renpy.exports.show_screen
    def show_without_prompt(*args, **kwargs):
        original_show(*args, **kwargs)
        screen = p.current.scene_lists.screens['screens', 'custom_input']
        screen.child.children = [p.widgets['owned']]
    p.renpy.exports.show_screen = show_without_prompt
    client, responses = connect_http(p, running_bridge)
    connected_answer = p.answer
    states = []
    def answer(*args, **kwargs):
        p.ns['_vnf_input_after_draw']()
        states.append(client.state())
        return connected_answer(*args, **kwargs)
    p.answer = answer
    assert p.run() == ANSWER
    pending = states[0]['pending_request']
    assert pending['prompt'] == 'Name?' and pending['prompt_unverified'] is True
    assert pending['masked'] is True
    assert client.input_text(ANSWER, wait=False, timeout=2)['confirmed'] is True
    assert_private(dict(states=states, state=client.state(), responses=responses,
                        requests=p.client.requests, events=p.client.events),
                   'fixture-private-default', ANSWER)


@pytest.mark.parametrize('hybrid', (False, True), ids=('external', 'hybrid'))
@pytest.mark.parametrize('callback', ('plain', 'error', 'end'))
@pytest.mark.parametrize('call_masked,screen_mask', [(False, '*'), (True, None)],
                         ids=('screen-masks', 'call-remains-private'))
def test_effective_native_mask_precedes_publication_and_callbacks_over_http(
        running_bridge, hybrid, callback, call_masked, screen_mask):
    error = RuntimeError(f'rejected fixture text: {ANSWER}')
    ended = EndInteraction('fixture-private-result')

    def exercise(p):
        start = p.ns['_vnf_request'].obs_start
        p.ns['_vnf_elapsed_time'] = lambda: start + 10
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as result:
            return result.value
        return 'user-confirmed'

    p = scenario(kind='plain' if callback == 'plain' else 'changed',
        result=error if callback == 'error' else ended, exercise=exercise,
        masked=call_masked, default='fixture-private-default',
        screen_properties=dict(mask=screen_mask, prefer_screen_to_id=True))
    p.ns['vnf_player'].allow_user_override = hybrid
    hooks, logs = [], []
    p.ns['_vnf_transform_input_prompt'] = lambda prompt, default, screen: (
        hooks.append((prompt, default, screen)) or prompt)
    p.ns['_vnf_log'] = logs.append
    client, responses = connect_http(p, running_bridge)
    if callback == 'error':
        with pytest.raises(RuntimeError) as raised:
            p.run()
        assert raised.value is error
    else:
        assert p.run() == (ANSWER if callback == 'plain' else 'fixture-private-result')
    result = client.input_text(ANSWER, wait=False, timeout=2)
    snapshot = client.state()
    outcomes = [row for row in p.client.events if row['type'] == 'input_resolved']
    resolved = [row for row in snapshot['transcript'] if row['type'] == 'input_resolved']
    assert_private(dict(requests=p.client.requests, outcomes=outcomes, result=result,
                        state=snapshot, responses=responses, logs=logs, hooks=hooks),
                   ANSWER, 'fixture-private-default', 'fixture-private-result')
    # The real bridge must record the same completion, rather than returning
    # HTTP 200 while silently refusing the inconsistent unmasked success.
    assert len(resolved) == 1, result
    assert len(outcomes) == 1 and outcomes[0]['masked'] is True
    assert outcomes[0]['success'] is (callback != 'error')
    assert result.get('input_pending') is not True
    assert result.get('confirmed') is (callback != 'error'), result
    assert p.client.requests[0]['masked'] is True
    assert p.client.requests[0]['default'] == ''
    assert hooks == [('Name?', '', 'custom_input')]
    assert len(p.changed) == (0 if callback == 'plain' else 1)


@pytest.mark.parametrize('hybrid', (False, True), ids=('external', 'hybrid'))
def test_new_mask_retires_accepted_contract_before_callbacks_and_reoffers_over_http(
        running_bridge, hybrid):
    observed = {}

    def exercise(p):
        old_owner, old_delivery = p.runtime.request_poll_owner, p.deliveries[0]
        old_id = p.ns['_vnf_request'].request_id
        p.widgets['owned'].mask = '*'
        start = p.ns['_vnf_request'].obs_start
        p.ns['_vnf_elapsed_time'] = lambda: start + 10
        p.ns['_vnf_execute_observation']()
        assert p.changed == [] and p.calls == []
        assert p.widgets['owned'].content == ''
        first = client.input_text(ANSWER, wait=False, timeout=2)
        assert first.get('input_pending') is not True and not first.get('confirmed')
        # This answer was accepted under an unmasked request, so its existing
        # public record retains the agent's submitted text. The refusal must
        # not add a native result or reinterpret the accepted contract.
        assert first['submitted_text'] == ANSWER and first['masked'] is False
        assert first.get('value') is None
        assert old_delivery['text'] == ANSWER and old_delivery['outcome_reported']
        p.ns['_vnf_input_after_draw']()
        assert len(p.client.requests) == 2
        assert p.client.requests[1]['id'] != old_id
        assert p.client.requests[1]['masked'] is True
        assert p.client.requests[1]['default'] == ''
        assert p.client.requests[1]['logical_request_id'] == old_id
        p.ns['_vnf_publish_polled_action'](old_owner,
            {'text': 'stale-answer', 'input_nonce': old_delivery['input_nonce']}, 0)
        p.ns['_vnf_periodic_action_poll']()
        assert not p.ns['_vnf_request'].input_delivery.get('accepted')
        fresh = client.pending()
        assert fresh["id"] == p.client.requests[1]["id"] and fresh["masked"]
        p.answer('second-private-answer')
        assert p.deliveries[-1]['input_nonce'] != old_delivery['input_nonce']
        # Removing the visual mask cannot declassify this accepted answer.
        p.widgets['owned'].mask = None
        start = p.ns['_vnf_request'].obs_start
        p.ns['_vnf_elapsed_time'] = lambda: start + 10
        with pytest.raises(EndInteraction) as result:
            p.ns['_vnf_execute_observation']()
        observed['first'] = first
        return result.value.value

    p = scenario(kind='action', result='fixture-private-result', exercise=exercise)
    p.ns['vnf_player'].allow_user_override = hybrid
    client, responses = connect_http(p, running_bridge)
    assert p.run() == 'fixture-private-result'
    final = client.input_text('second-private-answer', wait=False, timeout=2)
    assert final.get('confirmed') is True, final
    outcomes = [row for row in p.client.events if row['type'] == 'input_resolved']
    assert_private(dict(outcomes=outcomes, final=final, responses=responses, state=client.state()),
                   ANSWER, 'second-private-answer', 'fixture-private-result', 'stale-answer')
    assert len(outcomes) == 2 and [row['success'] for row in outcomes] == [False, True]
    assert len(p.calls) == 1
    assert all(row['masked'] is True and 'value' not in row for row in outcomes)


class UninspectableInput:
    __slots__ = ()
    editable = True

    @property
    def mask(self):
        pytest.fail('Mask discovery evaluated a custom property')


def test_unproven_native_widget_never_publishes_or_prevents_native_return():
    p = scenario(exercise=lambda p: 'native-return')

    def observe_only():
        screen = p.current.scene_lists.screens['screens', 'custom_input']
        screen.widgets['input'] = UninspectableInput()
        for _ in range(3):
            p.ns['_vnf_input_after_draw']()
        assert p.client.requests == []
        assert p.ns['_vnf_request'].request_id is None

    p.answer = observe_only
    assert p.run() == 'native-return'
    assert p.calls == [] and p.changed == []
    assert not [row for row in p.client.events if row['type'] == 'input_resolved']


def test_uninspectable_replacement_retires_once_without_republication_or_callbacks():
    def exercise(p):
        screen = p.current.scene_lists.screens['screens', 'custom_input']
        screen.widgets['input'] = UninspectableInput()
        p.ns['_vnf_execute_observation']()
        for _ in range(3):
            p.ns['_vnf_input_after_draw']()
            p.ns['_vnf_execute_observation']()
        assert len(p.client.requests) == 1
        assert p.ns['_vnf_request'].request_id is None
        assert p.calls == [] and p.changed == []
        assert p.widgets['owned'].content == ''
        return 'native-return'

    p = scenario(kind='action', exercise=exercise)
    assert p.run() == 'native-return'
    outcomes = [row for row in p.client.events if row['type'] == 'input_resolved']
    assert len(outcomes) == 1 and outcomes[0]['success'] is False
    assert outcomes[0]['masked'] is True and 'value' not in outcomes[0]
    assert outcomes[0]['input_nonce'] == 'once'
