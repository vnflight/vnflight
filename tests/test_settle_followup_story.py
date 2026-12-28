"""An act's follow-up waits add to the story already collected.

The first scoped wait carried narration and the settled receipt; a follow-up
for the next menu then promoted later narration over it, and the earlier
lines were missing from the public result. Waits deliver journal
occurrences, so every follow-up is additive. Story text replaced.
"""
from vnflight import act_settle_handlers as _act_settle_handlers
import time
from unittest.mock import patch

import pytest

from vnflight import handlers as h
from vnflight.client import BridgeClient
from vnflight.format import build_wait_data, format_wait_text

MENU = dict(type='choice_request', id='next', choices=['Next', 'Stay'])


def _render(events, pending=None):
    data = build_wait_data(events, pending)
    rendered = format_wait_text(data)
    rendered['_data'] = data
    return rendered


def _act(waits):
    queue = list(waits)
    transaction = dict(action_nonce='owned', action_id=1, transaction_state='settled')
    queue[0]['transaction'] = dict(transaction)
    client = BridgeClient('http://127.0.0.1:1')
    client.action_transaction = lambda *a, **kw: dict(transaction)
    result = dict(success=True, action_nonce='owned', action_id=1)

    def wait(ctx, params):
        assert queue, 'unexpected extra wait'
        return queue.pop(0)

    from vnflight import wait_handlers as _wait_handlers
    with patch.object(_act_settle_handlers, 'handle_wait', wait), patch.object(_wait_handlers, 'handle_wait', wait):
        h._settle_wait_after_action(
            h.HandlerContext(client), result,
            dict(timeout=1, action_nonce='owned', _result_deadline=time.monotonic() + 1),
            button_context=False, pre_state_sig=None, pre_rendered=None, pre_visible_sig=None,
            pre_pending_id='old', pre_was_button_only=False, acted_request_id='old')
    return h.render_tool_result_text(result)


@pytest.mark.parametrize('later', [True, False])
def test_story_from_the_first_wait_survives_follow_ups(later):
    third = ([dict(type='narration', text='The second passage arrives.', _seq=12)] if later else [])
    public = _act([
        _render([dict(type='narration', text='The first passage arrives.', _seq=10)]),
        _render([], MENU),
        _render(third, MENU),
    ])
    assert public.count('The first passage arrives.') == 1
    assert ('The second passage arrives.' in public) is later
    if later:
        assert public.index('The first passage arrives.') < public.index('The second passage arrives.')
    assert '--- CHOICE REQUIRED ---' in public and '1: Next' in public


def test_a_load_slot_click_reads_on_into_the_loaded_save():
    """A load page's slot (FileLoad) enters the story like Start(): its
    click's render settles before the load's story arrives, and the act
    reads on to the load notice and the loaded decision instead of
    answering "Nothing new since your last action"."""
    empty = _render([])
    empty['transaction'] = dict(action_nonce='owned', action_id=1, transaction_state='settled',
                                settled_by='click_render_completed', resolved_as='button',
                                click_executed=True)
    loaded = _render([dict(type='narration', text='The loaded save opens here.', _seq=12)], MENU)
    queue = [empty, loaded, _render([], MENU), _render([], MENU)]
    client = BridgeClient('http://127.0.0.1:1')
    client.action_transaction = lambda *a, **kw: dict(empty['transaction'])
    result = dict(success=True, action_nonce='owned', action_id=1, resolved_as='button',
                  label='Thursday, 14:37', action_names=['FileLoad'], _story_entry=True)

    def wait(ctx, params):
        return queue.pop(0) if queue else _render([], MENU)

    from vnflight import wait_handlers as _wait_handlers
    with patch.object(_act_settle_handlers, 'handle_wait', wait), patch.object(_wait_handlers, 'handle_wait', wait):
        h._settle_wait_after_action(
            h.HandlerContext(client), result,
            dict(timeout=3, action_nonce='owned', _result_deadline=time.monotonic() + 3),
            button_context=True, pre_state_sig=None, pre_rendered=None, pre_visible_sig=None,
            pre_pending_id=None, pre_was_button_only=True, acted_request_id=None)
    public = h.render_tool_result_text(result)
    assert 'The loaded save opens here.' in public, public
    assert '1: Next' in public, public
