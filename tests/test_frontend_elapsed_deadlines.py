"""One elapsed budget survives the frontend, lane, handler and client hops."""
import json

import pytest

from vnflight import act_settle, cli, client, handlers, mcp, overlay_presentation, presentation_lane
from test_client_elapsed_clock import Clock
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    for module in (act_settle, cli, client, handlers, mcp, overlay_presentation, presentation_lane):
        monkeypatch.setattr(module, 'time', clock)
    return clock


def scripted_transport(peer, clock, monkeypatch, family):
    posts, budgets = [], []
    story = dict(type='narration', text='Delivery during the bounded call.', _seq=1)
    polled = False

    def spend(timeout):
        budgets.append(timeout)
        # The call's one-second budget started at elapsed 1000. A read before
        # the dispatch delay (input_text's preflight, ahead of before_action)
        # may use all of it; none may outlast it.
        remaining = 1001 - clock.elapsed
        assert 0 < timeout <= remaining + .001, 'The dispatch hop increased the caller budget'
        clock.sleep(min(.05, timeout))

    def get(path, *, timeout, **kwargs):
        spend(timeout)
        if path == '/input-result':
            return 200, dict(request_id='prompt', instance_id='owned', reset_generation=1,
                             status='pending' if posts else 'available')
        assert path == '/state'
        return 200, dict(instance_id='owned', reset_generation=1, command_replay_epoch=0,
                         transcript=[], event_counter=0,
                         pending_request=dict(type='input_request', id='prompt')
                         if family == 'input_text' else None)

    def post(path, body, *, timeout):
        spend(timeout)
        assert path == ('/act' if family == 'input_text' else '/command')
        posts.append(dict(body))
        return 200, dict(accepted=True)

    def poll(*, timeout, include_prefetched):
        nonlocal polled
        assert include_prefetched is False
        spend(timeout)
        if polled:
            return []
        polled = True
        return [story]

    monkeypatch.setattr(peer, '_get', get)
    monkeypatch.setattr(peer, '_post', post)
    monkeypatch.setattr(peer, 'poll', poll)
    return posts, budgets, story


def assert_observed(peer, clock, result, evidence, family):
    posts, budgets, story = evidence
    assert 1 <= clock.elapsed - 1000 < 1.15, (result, budgets)
    assert len(posts) == 1 and budgets
    assert not result['confirmed']
    if family == 'input_text':
        assert result['input_pending'] and result['accepted']
        assert peer._pending_input['body'] == posts[0]
    else:
        assert result['mutation_may_have_applied']
        assert result['command_nonce'] == posts[0]['nonce']
        assert peer._take_held_events() == [story]


@pytest.mark.parametrize('clock_step', [-3600, 0, 3600])
def test_cli_command_budget_includes_dispatch_delay(clock, monkeypatch, clock_step):
    peer = client.BridgeClient()
    evidence = scripted_transport(peer, clock, monkeypatch, 'command')

    def dispatch(ctx, name, params):
        clock.sleep(.1)
        clock.wall += clock_step
        return handlers.handle_tool(ctx, name, params)

    monkeypatch.setattr(cli, 'handle_tool', dispatch)
    ok, _, result = cli._send_and_wait_command_result(peer, 'owned_counter', {'amount': 1}, timeout=1)
    assert not ok
    assert_observed(peer, clock, result, evidence, 'command')


@pytest.mark.parametrize('clock_step', [-3600, 0, 3600])
@pytest.mark.parametrize('family', ['command', 'input_text'])
def test_mcp_budget_survives_queue_and_presentation(clock, monkeypatch, clock_step, family):
    monkeypatch.setattr(mcp, '_MCP_TOOL_MUTATION_BUDGET_S', 1)
    monkeypatch.setattr(mcp, '_MCP_TOOL_RESPONSE_BUDGET_S', 1.5)
    observed = {}

    def step():
        clock.sleep(.1)
        clock.wall += clock_step

    def dispatch(ctx, name, params):
        observed['peer'] = ctx.client
        observed['evidence'] = scripted_transport(ctx.client, clock, monkeypatch, family)
        if family == 'input_text':
            ctx.hooks.before_action = lambda *_: step()
        else:
            step()
        return handlers.handle_tool(ctx, name, params)

    arguments = ({'name': 'owned_counter', 'args': {'amount': 1}} if family == 'command'
                 else {'text': 'Owned name'})
    capture = _capture_tool_arguments(monkeypatch, mcp, family, arguments,
        capabilities='play,admin', on_dispatch=dispatch, return_capture=True,
        before_calls=[('set_format', {'format': 'debug'})])
    result = json.loads(capture['result'].content[0].text)
    assert_observed(observed['peer'], clock, result, observed['evidence'], family)
