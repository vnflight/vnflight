"""input_text answers the prompt state() shows; a withheld prompt is not answered."""
from credential_helpers import provision
from test_input_retirement_http import bridge, shim  # noqa: F401 (fixture)
from vnflight.handlers import HandlerContext, handle_tool


def test_input_without_request_id_waits_for_the_story_before_the_prompt(bridge):
    client = provision(bridge, 'owned-input-unread')
    ctx = HandlerContext(client, output_format='json')
    assert shim(client, 'POST', 'event', dict(type='game_state', custom_commands=[]))[0] == 200
    assert shim(client, 'POST', 'event', dict(type='narration', text='A stranger asks your name.'))[0] == 200
    assert shim(client, 'POST', 'request', dict(type='input_request', id='name', prompt='Your name?'))[0] == 200
    assert handle_tool(ctx, 'state', {}).get('pending') is None  # withheld behind the story
    refused = handle_tool(ctx, 'input_text', dict(text='Alice', wait=False, timeout=1))
    assert refused['reason'] == 'unread_story' and refused.get('accepted') is not True
    assert not shim(client, 'GET', 'action?request_id=name')[1].get('action')
    # Once the story is read, the same call answers the prompt.
    assert 'A stranger asks your name.' in str(handle_tool(ctx, 'wait', dict(timeout=.2, _min_wait=0)))
    typed = handle_tool(ctx, 'input_text', dict(text='Alice', wait=False, timeout=1))
    assert typed.get('reason') != 'unread_story', typed
    assert shim(client, 'GET', 'action?request_id=name')[1].get('action')
