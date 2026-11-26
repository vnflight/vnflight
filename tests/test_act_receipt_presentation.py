"""Receipts name the executed control without borrowing engine value keys."""
import json
import threading

import pytest

from credential_helpers import provision
from test_looping_menu_settlement import MenuStream
from test_session_runtime import running_bridge
from vnflight import handlers, mcp
from vnflight import format as vnflight_format


@pytest.mark.parametrize('fmt', ['text', 'quiet', 'json'])
def test_pending_text_and_json_keep_the_explicit_action_continuation(fmt, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    result = dict(ok=True, success=True, action_nonce='owned-nonce', action_id=1,
                  transaction_state='accepted', resolved_as='choice', label='Go', index=1)
    shown = mcp._mcp_result_text('act', {'format': fmt, 'wait': False}, result, fmt)
    if fmt == 'json':
        assert json.loads(shown)['action_nonce'] == 'owned-nonce'
    else:
        assert 'wait(action_nonce="owned-nonce")' in shown
        assert 'Selected ' not in shown


@pytest.mark.parametrize('kind,verb', [('choice', 'Selected'), ('button', 'Clicked')])
def test_native_value_key_is_never_presented_as_a_ui_number(kind, verb):
    result = dict(transaction=dict(transaction_state='settled', resolved_as=kind,
                                   label='Owned row', index=91, success=True))
    shown = handlers.render_tool_result_text(result)
    assert verb + ' Owned row' in shown
    assert '91' not in shown


@pytest.mark.parametrize('state', ['accepted', 'failed', 'rejected'])
@pytest.mark.parametrize('kind', ['choice', 'button'])
def test_unexecuted_rows_never_receive_a_completion_echo(state, kind):
    result = dict(transaction_state=state, resolved_as=kind, label='Owned row', index=3)
    shown = handlers.render_tool_result_text(result)
    assert 'Selected ' not in shown and 'Clicked ' not in shown


def test_intercepted_url_is_not_reported_as_a_native_click():
    result = dict(transaction_state='settled', success=True, resolved_as='button',
                  label='External documentation', click_executed=False,
                  external_link_returned=True, opened=False, urls=['https://example.invalid/'])
    shown = handlers.render_tool_result_text(result)
    assert 'External URL (not opened)' in shown and 'Clicked ' not in shown


class SparseMenu(MenuStream):
    choices = [dict(index=9, label='Alpha'), dict(index=21, label='Beta')]

    def request(self):
        self.menu_id += 1
        self.game.set_pending_request(dict(type='choice_request', id='menu-' + str(self.menu_id),
            choices=self.choices, timeline_serial=1))

    def frame(self):
        return self.event('game_state', choice_request_id='menu-' + str(self.menu_id),
            choices=self.choices, screen_buttons=[], interaction_owner='owned-context',
            interactions=[dict(id='choice-' + str(index), source='choice', type='choice',
                index=index, display_label=label, screen='choice')
                for index, label in [(9, 'Alpha'), (21, 'Beta')]])


@pytest.mark.parametrize('fmt', ['text', 'quiet', 'json'])
@pytest.mark.parametrize('target', ['2', 'Beta'])
def test_sparse_menu_echo_uses_the_verified_presented_number_including_replay(running_bridge, fmt, target):
    client = provision(running_bridge, 'owned-sparse-menu')
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    stream = SparseMenu(game, client.fixture_shim_instance)
    stream.request(); stream.frame()
    stop, commands, errors = threading.Event(), [], []
    def engine():
        try:
            while not stop.wait(.01):
                command = game.consume_command()
                if command is None: continue
                commands.append(command)
                stream.event('command_result', command='act', nonce=command['nonce'],
                    success=True, resolved_as='choice', interaction_type='choice',
                    label='Beta', index=21, request_id='menu-1', execution_pending=True)
                stream.event('command_result', command='act', nonce=command['nonce'],
                    success=True, resolved_as='choice', interaction_type='choice',
                    label='Beta', index=21, request_id='menu-1', execution_pending=False)
                stream.event('choice_resolved', request_id='menu-1')
                stream.request(); stream.frame()
        except Exception as error:
            errors.append(error)
    worker = threading.Thread(target=engine, daemon=True)
    worker.start()
    try:
        ctx = handlers.HandlerContext(client, output_format=fmt)
        handlers.handle_state(ctx, dict(format=fmt, brief=False))
        controls = client.presented_decision['controls']
        assert [(row['number'], row['label']) for row in controls] == [(1, 'Alpha'), (2, 'Beta')]
        result = handlers.handle_act(ctx, dict(target=target, timeout=5, format=fmt))
        assert result.get('transaction_state') == 'settled', result
        assert not errors and len(commands) == 1
        expected = 'Selected 2: Beta' if target == '2' else 'Selected Beta'
        assert expected in handlers.render_tool_result_text(result)
        assert 'Selected 21' not in handlers.render_tool_result_text(result)
        shown = mcp._mcp_result_text('act', {'target': target, 'format': fmt}, result, fmt)
        if fmt == 'json':
            assert json.loads(shown).get('presented_number') == (2 if target == '2' else None)
        else:
            assert expected in shown and 'Selected 21' not in shown
        replay = handlers.handle_act(ctx, dict(target=target, action_nonce=result['action_nonce'],
                                              wait=False, format=fmt))
        assert replay['deduplicated'] is True
        assert expected in handlers.render_tool_result_text(replay)
        assert len(commands) == 1
    finally:
        stop.set(); worker.join(3)
        assert not worker.is_alive()


def test_literal_digit_receipt_does_not_claim_a_presented_position():
    result = dict(transaction_state='settled', resolved_as='button', label='7', success=True)
    shown = handlers._with_act_receipt_number(result, '7', 'act')
    assert 'presented_number' not in shown
    assert 'Clicked 7' in handlers.render_tool_result_text(shown)
    assert 'Clicked 7:' not in handlers.render_tool_result_text(shown)


def test_receipt_splits_proven_story_chronology_without_duplicate_lines():
    from vnflight.presentation import story_section
    from vnflight.handlers import _STORY_RENDER_SECTIONS_KEY
    rows = [dict(type='narration', text=text, _bridge_seq=seq, _occurrence_id=str(seq))
            for seq, text in [(10, 'Before the click'), (12, 'After the click')]]
    result = dict(transaction=dict(transaction_state='settled', resolved_as='button',
                  label='Go', success=True, accepted_event_seq=11),
                  text='Before the click\nAfter the click')
    result[_STORY_RENDER_SECTIONS_KEY] = [story_section(row) for row in rows]
    shown = handlers.render_tool_result_text(result)
    assert shown.index('Before the click') < shown.index('Clicked Go') < shown.index('After the click')
    assert shown.count('Before the click') == shown.count('After the click') == 1
