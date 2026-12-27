"""Real advance producers carry structured ownership refusals into recovery."""
from vnflight import navigation_handlers
import time
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from vnflight import handlers


@pytest.mark.parametrize('queued', [False, True])
@pytest.mark.parametrize('owner_key,value,reason', [
    ('request', 'choice', 'choice_active'), ('menu', True, 'choice_active'),
    ('held', True, 'choice_active'), ('choice_screen', True, 'choice_active'),
    ('game_menu', True, 'game_menu_active'), ('modal', True, 'modal_active'),
    ('request', 'input', 'input_active'),
    ('hard_pause', True, 'hard_pause'),
])
def test_advance_refusal_recovers_menu_by_reason_only(monkeypatch, queued, owner_key, value, reason):
    events, ran, looked_up = [], [], []
    ns = load_shim_functions('_vnf_story_advance_block_reason', '_vnf_cmd_advance',
        '_vnf_execute_native_action_once', '_vnf_queue_native_command', namespace={
            'vnf_player': NS(enabled=True),
            '_vnf_client': NS(push_event=events.append, push_event_sync=events.append),
            '_vnf_remember_command_result': lambda *args: None,
            'Return': lambda value: ('Return', value),
        })
    owner = dict.fromkeys(('error_screen', 'main_menu', 'game_menu', 'menu_screen',
        'modal', 'menu', 'held', 'choice_screen', 'input_screen', 'called_screen',
        'overlay', 'request'), False)
    pause_refusal = []
    ns['_vnf_interaction_owner'] = lambda: owner
    ns['_vnf_flow_command_refusal'] = lambda *args: pause_refusal[0] if pause_refusal else None
    ns['renpy'].run = ran.append
    ns['renpy'].config = NS(say_allow_dismiss=None)
    context = ns['renpy'].game.context()
    say = dict(context=context, interactive=True, shown=True, shown_serial=1)
    ns['_vnf_presented_say'] = lambda: say
    ns['_vnf_current_pause'] = lambda: None
    if queued:
        ns['_vnf_cmd_advance']('advance', {'nonce': 'owned-advance'})
        assert ns['_vnf_runtime']._vnf_native_action_queue is not None, events
    if owner_key == 'hard_pause':
        pause_refusal.append(dict(success=False, reason='hard_pause', error='Owned hard pause.'))
    else:
        owner[owner_key] = value
    if queued:
        ns['_vnf_execute_native_action_once']()
    else:
        result = ns['_vnf_cmd_advance']('advance', {'nonce': 'owned-advance'})
        # Immediate flow refusals return to the command dispatcher, which owns
        # their publication; other admission refusals publish their own receipt.
        if result is not None:
            events.append(result)
    refusals = [event for event in events if event.get('success') is False]
    assert len(refusals) == 1 and refusals[0]['reason'] == reason, events
    assert ran == []
    if queued:
        assert refusals[0]['nonce'] == 'owned-advance'
        assert ns['_vnf_runtime'].native_command_pending is None
        assert ns['_vnf_runtime']._vnf_native_action_queue is None

    def current_state(ctx, params):
        looked_up.append(True)
        return dict(pending='1: Owned choice', text='1: Owned choice')
    monkeypatch.setattr(navigation_handlers, 'handle_state', current_state)
    monkeypatch.setattr(navigation_handlers, '_merge_newer_render', lambda out, state, **_: out.update(state))
    monkeypatch.setattr(navigation_handlers, 'publish', lambda *args, **kwargs: None)
    ctx = NS(client=NS(), hooks=NS(after_state=None), output_format='text', anomaly_visibility=None)
    # Display wording can change without affecting recovery, and unrelated
    # refusal reasons must not borrow a menu merely because state has one.
    receipt = dict(refusals[0], error='Localized refusal text.', ok=False)
    result = handlers._recover_advance_menu_race(ctx, receipt,
        {'_result_deadline': time.monotonic() + 2}, command_name='advance')
    # Only a choice that became active is recovered; a game menu or modal
    # panel covers the request beneath it.
    recover = reason == 'choice_active'
    assert looked_up == ([True] if recover else [])
    assert bool(result.get('_advance_menu_race_exposed')) is recover
    assert result['reason'] == reason and result['error'] == 'Localized refusal text.'
    assert result['success'] is False


@pytest.mark.parametrize('control', [False, True])  # True: KeyboardInterrupt
def test_a_faulting_advance_precheck_settles_the_queued_command(control):
    # The pre-checks run game code (say_allow_dismiss)
    # outside the try that reports execution; a fault left the advance
    # pending and refused every later native command.
    events, ran = [], []
    ns = load_shim_functions('_vnf_story_advance_block_reason', '_vnf_cmd_advance',
        '_vnf_execute_native_action_once', '_vnf_queue_native_command', namespace={
            'vnf_player': NS(enabled=True),
            '_vnf_client': NS(push_event=events.append, push_event_sync=events.append),
            '_vnf_remember_command_result': lambda *args: None,
            'Return': lambda value: ('Return', value),
        })
    owner = dict.fromkeys(('error_screen', 'main_menu', 'game_menu', 'menu_screen',
        'modal', 'menu', 'held', 'choice_screen', 'input_screen', 'called_screen',
        'overlay', 'request'), False)
    ns['_vnf_interaction_owner'] = lambda: owner
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    ns['renpy'].run = ran.append
    ns['renpy'].config = NS(say_allow_dismiss=None)
    context = ns['renpy'].game.context()
    say = dict(context=context, interactive=True, shown=True, shown_serial=1)
    ns['_vnf_presented_say'] = lambda: say
    ns['_vnf_current_pause'] = lambda: None
    ns['_vnf_cmd_advance']('advance', {'nonce': 'owned-advance'})
    assert ns['_vnf_runtime']._vnf_native_action_queue is not None, events
    error = KeyboardInterrupt if control else ValueError
    if control:
        # Ren'Py 8 lists KeyboardInterrupt among CONTROL_EXCEPTIONS.
        ns['_VNF_CONTROL_EXCEPTIONS'] = (KeyboardInterrupt,)
    def broken_dismiss():
        raise error('game dismiss check failed')
    ns['renpy'].config = NS(say_allow_dismiss=broken_dismiss)
    with pytest.raises(error):
        ns['_vnf_execute_native_action_once']()
    refusals = [event for event in events if event.get('success') is False]
    assert len(refusals) == 1 and refusals[0]['reason'] == 'precheck_failed', events
    assert refusals[0]['nonce'] == 'owned-advance' and ran == []
    assert ns['_vnf_runtime'].native_command_pending is None


@pytest.mark.parametrize('owner_key,wording,reason', [
    ('modal', 'A modal screen is open', 'modal_active'),
    ('game_menu', 'game menu is active', 'game_menu_active'),
    ('menu_screen', 'game menu is active', 'game_menu_active'),
])
def test_advance_under_a_modal_popup_names_the_popup_not_a_game_menu(owner_key, wording, reason):
    # A modal `show screen` tip over a say line
    # was refused as "Cannot advance while a game menu is active."
    ns = load_shim_functions('_vnf_story_advance_block_reason', namespace={
        'vnf_player': NS(enabled=True)})
    owner = dict.fromkeys(('error_screen', 'main_menu', 'game_menu', 'menu_screen',
        'modal', 'menu', 'held', 'choice_screen', 'input_screen', 'called_screen',
        'overlay', 'request'), False)
    owner[owner_key] = True
    ns['_vnf_interaction_owner'] = lambda: owner
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    refusal = ns['_vnf_story_advance_block_reason']()
    assert refusal['reason'] == reason
    assert wording in refusal['error'], refusal


@pytest.mark.parametrize('reason', ['modal_active', 'game_menu_active'])
def test_advance_refused_under_a_cover_does_not_render_the_covered_menu(monkeypatch, reason):
    # "A modal screen is open" used to be followed by the
    # covered menu numbered as CHOICE REQUIRED; acting on it was refused.
    looked_up = []
    monkeypatch.setattr(navigation_handlers, 'handle_state', lambda ctx, params: looked_up.append(True) or {})
    ctx = NS(client=NS(), hooks=NS(after_state=None), output_format='text', anomaly_visibility=None)
    receipt = dict(success=False, ok=False, reason=reason, error='A modal screen is open.')
    result = handlers._recover_advance_menu_race(ctx, receipt,
        {'_result_deadline': time.monotonic() + 2}, command_name='advance')
    assert looked_up == [] and not result.get('pending') and not result.get('_advance_menu_race_exposed')
