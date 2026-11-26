import time
from types import SimpleNamespace

import pytest

from vnflight import handlers


@pytest.mark.parametrize('failure', [{}, None, {'game_state': {}}, RuntimeError('read failed')])
def test_label_resolution_cannot_continue_after_failed_state_read(failure):
    def state(**kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure
    ctx = SimpleNamespace(client=SimpleNamespace(state=state))
    call = handlers._ActCall(params={'_result_deadline': time.monotonic()+30},
                             target='Leave', act_deadline=time.monotonic()+30)
    call.target_str = 'Leave'
    call.pre_data = {}
    result = handlers._resolve_act_target(ctx, call)
    assert result['ok'] is False
    assert result['reason'] == 'act_state_unavailable'
    assert call.expected_interaction is None


def test_label_without_a_published_row_is_refused_with_its_decision_binding():
    ctx = SimpleNamespace(client=SimpleNamespace(state=lambda **kw: {
        'decision': {'timeline_serial': 4}, 'game_state': {'interactions': []}}))
    call = handlers._ActCall(params={'_result_deadline': time.monotonic()+30},
                             target='Leave', act_deadline=time.monotonic()+30)
    call.target_str = 'Leave'
    call.pre_data = {}
    result = handlers._resolve_act_target(ctx, call)
    assert result['ok'] is False and result['reason'] == 'target_not_visible'
    assert call.expected_decision == {'timeline_serial': 4}
    assert call.expected_interaction is None


from test_session_runtime import running_bridge
from credential_helpers import provision


@pytest.mark.parametrize('scraped,canonical', [(False, False), (False, True), (True, True)])
def test_public_text_act_accepts_request_before_screen_capture(running_bridge, scraped, canonical):
    client = provision(running_bridge, 'request-first')
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    row = dict(id='go', display_label='Go north', source='choice', type='choice',
               index=1, choice_index=1, screen='', disabled=False, caption=False, aliases=[])
    request = dict(type='choice_request', id='request-1', choices=['Go north', 'Stay'])
    if canonical:
        request['interactions'] = [row]
    if scraped:
        game.push_event(dict(type='game_state', interactions=[row]))
    game.set_pending_request(request)
    ctx = handlers.HandlerContext(client=client)
    handlers.handle_tool(ctx, 'state', {})
    result = handlers.handle_tool(ctx, 'act', {'target': 'Go north', 'wait': False, 'timeout': 3})
    assert not result.get('error'), result
    commands = [command for command in game.pending_commands if command['name'] == 'act']
    assert len(commands) == 1
    assert commands[0]['args']['decision']['request_id']
    if canonical:
        assert commands[0]['args']['id'] == 'go'
        assert commands[0]['args']['expected_interaction']['display_label'] == 'Go north'
