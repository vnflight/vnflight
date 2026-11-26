"""Modal input remains actionable in text and structured responses."""
import pytest
from vnflight.format import build_wait_data, format_wait_text, format_state_text
from vnflight.handlers import render_tool_result_text


@pytest.mark.parametrize('fmt', ['text', 'json'])
@pytest.mark.parametrize('overlay', [False, True])
def test_modal_input_prompt_survives_wait_and_state(fmt, overlay):
    from vnflight import format as vnflight_format
    vnflight_format._TEXT_INTERFACE[0] = 'mcp'  # the MCP tool hint; conftest resets it
    pending = dict(type='input_request', id='name', prompt='Please enter your name', default='')
    data = build_wait_data([], pending=pending)
    data.update(_overlay_active=overlay,
                _screen_texts=['Please enter your name'],
                buttons=[dict(label='OK', index=1)])
    for render in (format_wait_text, format_state_text):
        output = render(data, fmt=fmt)
        if fmt == 'json':
            assert output['pending']['type'] == 'input'
            assert output['pending']['prompt'] == pending['prompt']
        else:
            text = render_tool_result_text(output)
            assert 'INPUT REQUIRED' in text
            assert 'input_text(' in text
            assert pending['prompt'] in text


def test_covering_overlay_still_hides_a_story_choice():
    data = build_wait_data([], pending=dict(type='choice_request', id='choice',
                                           choices=['Covered choice']))
    data['_overlay_active'] = True
    assert not format_wait_text(data).get('pending')
