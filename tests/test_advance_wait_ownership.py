"""A queued Return owns the native wait that admitted it, across SDK timers."""
import json
from types import SimpleNamespace as N
from typing import Any

import pytest

from native_input_submission_helpers import FIXTURES, SDK as INPUT_SDK, execute_sdk
from test_nativeop_click_traces import pipeline
from test_shim_static import exec_shim_nodes, shim_nodes

SDK = json.loads((FIXTURES / 'engine_input_wait_ownership.json').read_text(encoding='utf-8'))


def model(version):
    ns, receipts, calls, _, contexts, _, _ = pipeline()
    exec_shim_nodes(shim_nodes('_vnf_current_pause', '_vnf_pause_wrapper',
        '_vnf_wrap_display_say', '_vnf_presented_say', '_vnf_story_advance_block_reason',
        '_vnf_wrap_dismiss_interact'), ns)
    context = contexts[0] = N(current='owned-pause', label_name='story')
    runtime, renpy = ns['_vnf_runtime'], ns['renpy']
    def record(event):
        if event.get('type') == 'command_result':
            receipts.append(event)
    ns['_vnf_client'].push_event = ns['_vnf_client'].push_event_sync = record
    runtime.pause_scopes, runtime.say_owner, runtime.say_serial = [], None, 0
    runtime.native_dismiss_scope, runtime.native_dismiss_binding = None, None
    renpy.store._dismiss_pause = True
    renpy.config.skipping, renpy.config.nw_voice = None, False
    kind, clock = ['pause'], [0.0]
    renpy.exports.current_interact_type = lambda: kind[0]
    renpy.game.interface = N(trans_pause=False, timeout=lambda *args: None,
        frame_time=0.0, restart_interaction=False)
    renpy.display = N(core=N(TIMEEVENT=10), behavior=N(run=lambda action, *a, **k: action(*a, **k)))
    player = ns['vnf_player']
    player.fast_forward, player.allow_user_override, player.pause_timeout = False, True, None
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    ns['_vnf_interaction_owner'] = lambda: dict.fromkeys(('error_screen', 'main_menu',
        'game_menu', 'menu_screen', 'modal', 'request', 'menu', 'held', 'choice_screen',
        'input_screen', 'called_screen', 'overlay'), False)
    ns['_vnf_observe_rollback_resume'] = lambda: None
    sdk = dict(renpy=renpy, Any=Any, Action=type('Action', (), {}), DictEquality=type('DictEquality', (), {}),
        get_time=lambda: clock[0], run=renpy.display.behavior.run)
    execute_sdk(SDK[version]['EndInteraction'], sdk)
    renpy.display.core.EndInteraction = ns['_vnf_EndInteraction'] = sdk['EndInteraction']
    ns['_VNF_CONTROL_EXCEPTIONS'] = (sdk['EndInteraction'],)
    execute_sdk(INPUT_SDK[version]['engine']['end_interaction'], sdk)
    renpy.end_interaction = sdk['end_interaction']
    execute_sdk(SDK[version]['Return'], sdk)
    ns['Return'] = sdk['Return']
    execute_sdk(SDK[version]['drawn_since'], sdk)
    renpy.game.interface.drawn_since = sdk['drawn_since'].__get__(renpy.game.interface)
    execute_sdk(SDK[version]['timer_event'], sdk)
    timer_event = sdk['event']
    execute_sdk(SDK[version]['pause_event'], sdk)
    pause_event = sdk['event']
    event = N(type=10, modal=False)

    def timer():
        return N(modal=False, state=N(started=False, next_event=None), delay=.01, repeat=False,
            function=ns['_vnf_execute_native_action_once'], args=(), kwargs={})

    def interact(body, interaction_kind='pause'):
        before = kind[0]
        kind[0] = interaction_kind
        def native(interface, **kwargs):
            try:
                return body()
            except sdk['EndInteraction'] as exc:
                return exc.value
        try:
            return ns['_vnf_wrap_dismiss_interact'](native)(renpy.game.interface)
        finally:
            kind[0] = before

    def expire(delay):
        assert ns['_vnf_cmd_advance']('advance', dict(nonce='owned-wait')) is None
        queued = timer()
        assert timer_event(queued, event, 0, 0, delay - .001) is None
        clock[0], renpy.game.interface.frame_time = delay + .002, delay
        assert timer_event(queued, event, 0, 0, clock[0]) is None
        pause = N(delay=delay, result=False, modal=False, self_voicing=False, voice=False)
        return pause_event(pause, event, 0, 0, clock[0])

    def execute_timer():
        queued = timer()
        assert timer_event(queued, event, 0, 0, 0) is None
        return timer_event(queued, event, 0, 0, .01)

    return N(ns=ns, receipts=receipts, calls=calls, contexts=contexts, context=context,
        runtime=runtime, renpy=renpy, kind=kind, interact=interact, expire=expire,
        execute_timer=execute_timer)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('successor', ('say', 'pause'))
def test_expired_pause_advance_cannot_reach_a_successor(version, successor):
    p = model(version)
    p.ns['_vnf_original_pause'] = lambda delay: p.interact(lambda: p.expire(delay))
    assert p.ns['_vnf_pause_wrapper'](.5) is False
    retired = p.runtime.native_command_pending is None
    p.context.current = 'owned-next-' + successor
    if successor == 'say':
        def say(*args, **kwargs):
            p.runtime.say_owner.update(shown=True, shown_serial=1)
            return p.interact(p.execute_timer, 'say')
        result = p.ns['_vnf_wrap_display_say'](say)('Narrator', 'Do not skip this line', interact=True, type='say')
    else:
        p.ns['_vnf_original_pause'] = lambda delay: p.interact(p.execute_timer)
        result = p.ns['_vnf_pause_wrapper'](.5)
    assert result is None and p.calls == [], (result, p.receipts)
    assert retired and p.runtime.native_command_pending is None
    assert len(p.receipts) == 1 and p.receipts[0]['success'] is False
    assert p.receipts[0]['nonce'] == 'owned-wait'
    assert p.runtime.pause_scopes == [] and p.runtime.native_dismiss_scope is None


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('boundary', ('same', 'restart', 'nested-return', 'nested-execute',
    'same-context-nested', 'pause-owner', 'timeline'))
def test_advance_rechecks_exact_native_wait_but_preserves_its_restarts(version, boundary):
    p = model(version)
    allowed = boundary in ('same', 'restart', 'nested-return')
    def body():
        assert p.ns['_vnf_cmd_advance']('advance', dict(nonce='owned-wait')) is None
        if boundary == 'restart':
            # Interface.interact owns internal redraw/restart loops. Its scope
            # remains live while a restart requests another rendered iteration.
            p.renpy.game.interface.restart_interaction = True
        elif boundary in ('nested-return', 'nested-execute'):
            p.contexts[0] = N(current='nested', label_name='nested')
            try:
                p.interact(p.execute_timer if boundary == 'nested-execute' else lambda: None)
            finally:
                p.contexts[0] = p.context
        elif boundary == 'same-context-nested':
            p.interact(p.execute_timer)
        elif boundary == 'pause-owner':
            p.runtime.pause_scopes.append(dict(p.runtime.pause_scopes[-1]))
        elif boundary == 'timeline':
            p.runtime.timeline_serial += 1
        return p.execute_timer()
    p.ns['_vnf_original_pause'] = lambda delay: p.interact(body)
    result = p.ns['_vnf_pause_wrapper'](.5)
    assert result is (True if allowed else None)
    assert len(p.calls) == int(allowed)
    assert len(p.receipts) == 1 and p.receipts[0]['success'] is allowed
    assert p.runtime._vnf_native_action_queue is None and p.runtime.native_command_pending is None


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('receipt_fails', (False, True))
def test_pause_unwind_retires_queued_work_without_replacing_native_error(version, receipt_fails):
    p = model(version)
    error = ValueError('owned pause failure')
    if receipt_fails:
        p.ns['_vnf_client'].push_event_sync = lambda event: (_ for _ in ()).throw(OSError('owned transport failure'))
    def body():
        p.ns['_vnf_cmd_advance']('advance', dict(nonce='owned-wait'))
        raise error
    p.ns['_vnf_original_pause'] = lambda delay: p.interact(body)
    with pytest.raises(ValueError) as raised:
        p.ns['_vnf_pause_wrapper'](.5)
    assert raised.value is error and p.calls == []
    assert p.runtime._vnf_native_action_queue is None and p.runtime.native_command_pending is None
    assert p.runtime.pause_scopes == [] and p.runtime.native_dismiss_scope is None


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('replaced', (False, True))
def test_buttonless_splash_advance_retains_exact_native_interaction(version, replaced):
    p = model(version)
    p.context.label_name = 'splashscreen'
    def body():
        assert p.ns['_vnf_cmd_advance']('advance', dict(nonce='owned-wait')) is None
        return p.interact(p.execute_timer, 'misc') if replaced else p.execute_timer()
    result = p.interact(body, 'misc')
    assert result is (None if replaced else True)
    assert len(p.calls) == int(not replaced)
    assert len(p.receipts) == 1 and p.receipts[0]['success'] is (not replaced)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('allowed', [(False, False), (True, False), (True, True)])
def test_manual_advance_obeys_the_games_dismiss_veto_at_admission_and_execution(version, allowed):
    p = model(version)
    permission, consulted = [allowed[0]], []
    p.renpy.config.say_allow_dismiss = lambda: consulted.append(permission[0]) or permission[0]
    def say(*args, **kwargs):
        p.runtime.say_owner.update(shown=True, shown_serial=1)
        def body():
            result = p.ns['_vnf_cmd_advance']('advance', dict(nonce='owned-wait'))
            if not allowed[0]:
                assert result is None
                assert p.receipts[-1]['reason'] == 'dialogue_dismiss_blocked'
                return None
            assert result is None
            permission[0] = allowed[1]
            return p.execute_timer()
        return p.interact(body, 'say')
    result = p.ns['_vnf_wrap_display_say'](say)(
        'Narrator', 'Wait for the game', interact=True, type='say')
    assert result is (True if all(allowed) else None)
    assert len(p.calls) == int(all(allowed))
    assert consulted == ([False] if not allowed[0] else list(allowed))
