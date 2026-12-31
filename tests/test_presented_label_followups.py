"""Fuzzy labels retain the decision shown to the caller across live rereads."""
import copy
import time

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight import handlers
from vnflight.decision import DecisionRef, decision_still_valid, interaction_fingerprint


def menu(state, request_id, labels, *, scrape=True, full_items=None):
    state.push_event(dict(type='context', context='in_game'))
    request = dict(type='choice_request', id=request_id, choices=list(labels), timeline_serial=1)
    if full_items:
        request['full_items'] = full_items
    state.set_pending_request(request)
    if scrape:
        state.push_event(dict(type='game_state', choices=list(labels), screen_buttons=[],
            interactions=[dict(id='choice:' + str(i), index=i, choice_index=i,
                               source='choice', type='choice', screen='choice', display_label=label)
                          for i, label in enumerate(labels, 1)]))


def context(running_bridge):
    client = provision(running_bridge, 'presented-label')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    return state, handlers.HandlerContext(client)


@pytest.mark.parametrize('new_labels', [
    ['Leave town forever', 'Stay'], ['Stay', 'Sneak out and leave']])
@pytest.mark.parametrize('target', ['Leave', '2'])
@pytest.mark.parametrize('request_id', ['menu-0', 'menu-1'])
def test_stale_menu_cannot_redirect_a_label_or_number(running_bridge, new_labels, target, request_id):
    # The original J11 probe, including its substring variant and numeric control.
    state, ctx = context(running_bridge)
    menu(state, 'menu-0', ['Ask about work', 'Leave'])
    handlers.handle_tool(ctx, 'state', {'brief': False})
    presented = copy.deepcopy(ctx.client.presented_decision)
    if request_id != 'menu-0':
        state.push_event(dict(type='choice_resolved', request_id='menu-0'))
    menu(state, request_id, new_labels)
    result = handlers.handle_tool(ctx, 'act', {'target': target, 'wait': False})
    assert not result.get('ok'), result
    if target.isdigit():
        assert result['reason'] in ('stale_numbered_surface', 'unread_story')
        assert result.get('_stale_numeric_act') is True
    else:
        assert 'the displayed choices changed' in result['error']
    assert state.consume_command() is None and not state._act_transactions
    assert ctx.client.presented_decision == presented


@pytest.mark.parametrize('target', ['Leave', 'leave!', 'choice:2'])
@pytest.mark.parametrize('presented', [False, True])
def test_exact_labels_and_ids_keep_live_resolution(running_bridge, target, presented):
    state, ctx = context(running_bridge)
    menu(state, 'old', ['Ask about work', 'Stay'])
    if presented:
        handlers.handle_tool(ctx, 'state', {})
    menu(state, 'new', ['Stay', 'Leave'])
    result = handlers.handle_tool(ctx, 'act', {'target': target, 'wait': False})
    assert result.get('ok'), result
    command = state.consume_command()
    assert command['args']['id'] == 'choice:2'
    assert command['args']['decision']['request_id'] == 'new'


@pytest.mark.parametrize('target', ['Leave', 'Leav'])
def test_duplicate_current_labels_are_not_guessed(running_bridge, target):
    state, ctx = context(running_bridge)
    menu(state, 'menu', ['Leave', 'Leave'])
    handlers.handle_tool(ctx, 'state', {})
    result = handlers.handle_tool(ctx, 'act', {'target': target, 'wait': False})
    assert not result.get('ok'), result
    assert 'matches more than one thing' in result['error']
    assert state.consume_command() is None and not state._act_transactions


def test_ambiguous_label_list_keeps_each_label_apart(running_bridge):
    # Once read: "2: To ask her later.. Send its number or id instead."
    state, ctx = context(running_bridge)
    menu(state, 'menu', ['To ask her right away.', 'To ask her later.'])
    handlers.handle_tool(ctx, 'state', {})
    result = handlers.handle_tool(ctx, 'act', {'target': 'To ask her', 'wait': False})
    assert not result.get('ok'), result
    assert '"To ask her right away." (id choice:1); "To ask her later." (id choice:2).' in result['error']
    assert '..' not in result['error']


def test_ambiguous_label_list_numbers_quoted_labels():
    candidates = [dict(id='choice:1', source='choice', display_label='To ask her right away.'),
                  dict(id='choice:2', source='choice', display_label='To ask her later.')]
    controls = [dict(number=i, id=c['id'], source='choice', label=c['display_label'])
                for i, c in enumerate(candidates, 1)]
    error = handlers._ambiguous_act_target_refusal('To ask her', candidates, controls)['error']
    assert error.endswith('1: "To ask her right away."; 2: "To ask her later.". '
                          'Send its number or id instead.'), error


def test_old_exact_label_cannot_fall_through_to_another_presented_choice(running_bridge):
    state, ctx = context(running_bridge)
    menu(state, 'menu', ['Leave town forever', 'Leave'])
    handlers.handle_tool(ctx, 'state', {})
    menu(state, 'menu', ['Leave town forever', 'Stay'])
    result = handlers.handle_tool(ctx, 'act', {'target': 'Leave', 'wait': False})
    assert not result.get('ok'), result
    assert 'the displayed choices changed' in result['error']
    assert state.consume_command() is None and not state._act_transactions


@pytest.mark.parametrize('scrape', [False, True])
@pytest.mark.parametrize('presented', [False, True])
def test_fuzzy_choice_requires_a_presented_decision(running_bridge, scrape, presented):
    state, ctx = context(running_bridge)
    menu(state, 'menu', ['Leave town forever', 'Stay'], scrape=scrape)
    if presented:
        handlers.handle_tool(ctx, 'state', {'brief': False})
    result = handlers.handle_tool(ctx, 'act', {'target': 'Leave', 'wait': False})
    assert bool(result.get('ok')) is presented, result
    if not presented:
        # Nothing was shown, so nothing "changed".
        assert result['reason'] == 'unread_partial_label', result
        assert 'no state has been read yet' in result['error']
        assert 'changed' not in result['error']
    command = state.consume_command()
    assert bool(command) is presented
    if command:
        assert command['args']['decision']['request_id'] == 'menu'


@pytest.mark.parametrize('target,accepted', [('Stay (friendly)', True), ('Stay (friend', False)])
def test_annotated_choice_prefix_cannot_become_an_exact_live_label(running_bridge, target, accepted):
    state, ctx = context(running_bridge)
    menu(state, 'old', ['Ask about work', 'Leave'])
    handlers.handle_tool(ctx, 'state', {})
    menu(state, 'new', ['Stay', 'Leave'],
         full_items=[dict(label='Stay', annotation='friendly'), dict(label='Leave')])
    result = handlers.handle_tool(ctx, 'act', {'target': target, 'wait': False})
    assert bool(result.get('ok')) is accepted, result
    command = state.consume_command()
    assert bool(command) is accepted
    if command:
        assert command['args']['id'] == 'choice:1'
    else:
        assert 'the displayed choices changed' in result['error']


@pytest.mark.parametrize('change', ['neighbor', 'selected', 'withdraw', 'owner', 'timeline', 'ambiguity'])
def test_fuzzy_button_keeps_only_its_original_visible_binding(running_bridge, change):
    state, ctx = context(running_bridge)
    selected = dict(id='inventory', index=1, source='button', type='other', screen='hud',
                    display_label='Inventory', binding_revision=1)
    neighbor = dict(id='map', index=2, source='button', type='other', screen='hud',
                    display_label='Inventory details' if change == 'ambiguity' else 'Map')

    def publish(rows, owner='owner-1'):
        state.push_event(dict(type='game_state', interaction_owner=owner, interactions=rows,
            screen_buttons=[dict(id=row['id'], index=row['index'], label=row['display_label'],
                                 screen='hud', category='other') for row in rows]))

    state.push_event(dict(type='context', context='in_game'))
    publish([selected, neighbor])
    handlers.handle_tool(ctx, 'state', {'brief': False})
    presented = copy.deepcopy(ctx.client.presented_decision)
    assert any(row['id'] == 'inventory' for row in presented['controls'])
    if change == 'selected':
        selected = dict(selected, binding_revision=2)
    if change == 'withdraw':
        publish([neighbor])
    if change == 'timeline':
        state.push_event(dict(type='game_resumed', reason='rollback'))
    publish([selected, dict(neighbor, display_label='Journal')],
            owner='owner-2' if change == 'owner' else 'owner-1')
    result = handlers.handle_tool(ctx, 'act', {'target': 'Inven', 'wait': False})
    assert bool(result.get('ok')) is (change == 'neighbor'), result
    command = state.consume_command()
    assert bool(command) is (change == 'neighbor')
    if command:
        assert command['args']['id'] == 'inventory'
        assert command['args']['decision'] == presented['decision']
    else:
        assert not state._act_transactions


@pytest.mark.parametrize('binding', ['full', 'dropped', 'null'])
@pytest.mark.parametrize('retired', [False, True])
@pytest.mark.parametrize('selected', [False, True])
def test_raw_http_decision_requires_occurrence_evidence(running_bridge, binding, retired, selected):
    # The original P12 probe: identical Next disappears and returns on a new page.
    state, ctx = context(running_bridge)
    row = dict(id='next', display_label='Next', type='button', source='screen', screen='page', enabled=True)
    state.push_event(dict(type='context', context='in_game'))
    state.push_event(dict(type='game_state', interactions=[row]))
    before = ctx.client.state()
    decision = dict(before['decision'])
    if retired:
        state.push_event(dict(type='game_state', interactions=[]))
        state.push_event(dict(type='game_state', interactions=[row]))
    if binding == 'dropped':
        decision.pop('target_occurrences')
    elif binding == 'null':
        decision['target_occurrences'] = None
    args = dict(label='Next', decision=decision)
    if selected:
        args['expected_interaction'] = interaction_fingerprint(row)
    command = dict(name='act', args=args, nonce='occurrence-check',
                   reset_generation=before['reset_generation'], instance_id=before['instance_id'],
                   command_replay_epoch=before['command_replay_epoch'])
    for _ in range(50):
        code, response = ctx.client._post('/command', command)
        # A slow disk may ask for a retry of the same request.
        if response.get('reason') != 'event_journal_unavailable':
            break
        time.sleep(0.1)
    accepted = binding == 'full' and not retired
    assert (code == 200) is accepted, (code, response)
    assert bool(state.consume_command()) is accepted
    if not accepted:
        assert response['reason'] == ('timeline_superseded' if binding == 'full' else 'invalid_decision')
        assert not state._act_transactions


@pytest.mark.parametrize('binding', ['dropped', 'null'])
def test_occurrence_requirement_does_not_retire_a_dispatched_lease(running_bridge, binding):
    state, ctx = context(running_bridge)
    menu(state, 'old', ['Stay', 'Leave'])
    decision = ctx.client.state()['decision']
    if binding == 'dropped':
        decision.pop('target_occurrences')
    else:
        decision['target_occurrences'] = None
    ref = DecisionRef.from_binding(decision)
    assert not decision_still_valid(ref, state.get_state()['decision'], presentation_only=True)
    menu(state, 'new', ['Continue'])
    assert decision_still_valid(ref, state.get_state()['decision'], dispatched=True)
    state.push_event(dict(type='game_resumed', reason='rollback'))
    assert not decision_still_valid(ref, state.get_state()['decision'], dispatched=True)


@pytest.mark.parametrize('read_first', [False, True])
def test_numbered_act_at_a_text_prompt_names_input_at_once(running_bridge, read_first, simulated_host_time):
    # `act 1` at INPUT REQUIRED used to wait 8 s and then say
    # "nothing is numbered right now (narration in progress ...)".
    state, ctx = context(running_bridge)
    state.push_event(dict(type='context', context='in_game'))
    state.set_pending_request(dict(type='input_request', id='name', prompt='What is your name?'))
    if read_first:
        handlers.handle_tool(ctx, 'state', {})
    started = simulated_host_time.monotonic()
    result = handlers.handle_tool(ctx, 'act', {'target': '1'})
    assert simulated_host_time.monotonic() - started < 3, result
    assert not result.get('ok') and result['reason'] == 'input_requested', result
    assert 'What is your name?' in result['error'] and 'input' in result['error']
    assert 'narration' not in result['error']
    assert state.consume_command() is None and not state._act_transactions


@pytest.mark.parametrize('target', ['Leave', '1'])
def test_refusal_does_not_reveal_a_withheld_decision(running_bridge, target):
    from argparse import Namespace
    from vnflight.cli import _cli_json_data

    game, ctx = context(running_bridge)
    menu(game, 'old', ['Leave', 'Continue'])
    handlers.handle_tool(ctx, 'state', {})
    game.push_event(dict(type='choice_resolved', request_id='old'))
    game.push_event(dict(type='narration', text='A new path opens.'))
    hidden = ['Leave by the tunnel', 'Leave by the river']
    menu(game, 'new', hidden)
    state = handlers.handle_tool(ctx, 'state', {})
    assert 'unread_story' in handlers.render_tool_result_text(state)
    result = handlers.handle_tool(ctx, 'act', dict(target=target, wait=False))
    assert game.consume_command() is None
    assert result['reason'] == 'unread_story'
    text = handlers.render_tool_result_text(result)
    public = _cli_json_data(Namespace(json=True), 'act', result, {})
    assert 'wait' in text
    for label in hidden:
        assert label not in text and label not in str(public)
