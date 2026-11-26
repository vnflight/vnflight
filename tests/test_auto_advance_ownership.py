"""Say scopes, not retained engine type/text, authorize auto-advance."""
from types import SimpleNamespace as NS
import pytest
from hypothesis import given, settings, strategies as st
from test_shim_static import exec_shim_nodes, load_shim_functions, shim_nodes


def harness(mode="text", cps=0):
    now, ended, kind = [100.0], [], ["say"]
    context = object()
    renpy = NS(game=NS(context=lambda: context, interface=NS(trans_pause=False)),
               store=NS(_last_say_what="stale script line"),
               config=NS(say_allow_dismiss=None),
               exports=NS(current_interact_type=lambda: kind[0], end_interaction=ended.append))
    ns = load_shim_functions("_vnf_wrap_display_say", "_vnf_character_callback",
        "_vnf_periodic_auto_advance", namespace=dict(
            vnf_player=NS(enabled=True, auto_advance=True, reading_cps=cps, text_cps=0,
                          auto_advance_delay=0, post_reveal_hold=0),
            _vnf_auto_advance_active=True, _vnf_auto_advance_last_what=None,
            _vnf_auto_advance_say_time=0, _vnf_auto_advanced_flag=[False],
            _vnf_time_module=NS(time=lambda: now[0]), _vnf_time=NS(time=lambda: now[0]),
            _vnf_elapsed_time=lambda: now[0],
            _vnf_effective_dialogue_advance_mode=lambda: mode,
            _vnf_refresh_transform_pause_reasons=lambda: False, renpy=renpy))
    ns["_vnf_interaction_owner"] = lambda: {}
    ns["_vnf_pref_sync_auto_advance"] = lambda: None
    return ns, now, ended, kind


def show(ns):
    ns["_vnf_character_callback"]("show_done", interact=True)


@pytest.mark.parametrize('script_history', [None, 'old script line'])
@pytest.mark.parametrize('kind', ['say', 'nvl', 'owned_custom_type'])
def test_explicit_advance_uses_the_same_live_dialogue_scope(script_history, kind):
    ns, _, _, current = harness()
    current[0] = kind
    exec_shim_nodes(shim_nodes('_vnf_story_advance_block_reason', '_vnf_cmd_advance'), ns)
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    owner = dict.fromkeys(('error_screen', 'main_menu', 'game_menu', 'menu_screen',
                          'modal', 'menu', 'held', 'choice_screen', 'input_screen',
                          'called_screen', 'overlay'), False)
    owner['request'] = None
    ns['_vnf_interaction_owner'] = lambda: owner
    ns['_vnf_current_pause'] = lambda: None
    ns['renpy'].store._last_say_what = script_history
    ns['Return'] = lambda value: ('Return', value)
    queued, receipts = [], []
    ns['_vnf_queue_native_command'] = lambda *args, **kwargs: queued.append((args, kwargs))
    ns['_vnf_client'] = NS(push_event=receipts.append)

    def advance(allowed):
        before = len(queued)
        ns['_vnf_cmd_advance']('advance', {})
        assert len(queued) == before + int(allowed), receipts

    def original(*args, **kwargs):
        advance(False)
        show(ns)
        advance(True)
        for field in ('error_screen', 'main_menu', 'game_menu', 'menu_screen', 'modal',
                      'menu', 'held', 'choice_screen', 'input_screen', 'called_screen', 'overlay'):
            owner[field] = True
            advance(False)
            owner[field] = False
        for request in ('choice', 'input'):
            owner['request'] = request
            advance(False)
        owner['request'] = None
        live_context = ns['renpy'].game.context
        ns['renpy'].game.context = lambda: object()
        advance(False)
        ns['renpy'].game.context = live_context
        ns['renpy'].game.interface.trans_pause = True
        advance(False)
        ns['renpy'].game.interface.trans_pause = False
        current[0] = 'screen'
        advance(False)
        current[0] = kind
        ns['_vnf_character_callback']('end', interact=True)
        advance(False)

    ns['_vnf_wrap_display_say'](original)('Python speaker', 'Python-called line', interact=True, type=kind)
    advance(False)
    assert len(queued) == 1


@pytest.mark.parametrize('change', ['end', 'context', 'screen', 'transition', 'advance',
                                   'successor', 'nested_say', 'segment'])
def test_queued_explicit_advance_rechecks_the_live_say_before_execution(change):
    from test_nativeop_click_traces import pipeline
    ns, events, calls, _, contexts, _, _ = pipeline()
    exec_shim_nodes(shim_nodes('_vnf_story_advance_block_reason'), ns)
    owner = dict.fromkeys(('error_screen', 'main_menu', 'game_menu', 'menu_screen',
                          'modal', 'menu', 'held', 'choice_screen', 'input_screen',
                          'called_screen', 'overlay', 'request'), False)
    ns['_vnf_interaction_owner'] = lambda: owner
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    ns['_vnf_current_pause'] = lambda: None
    kind = ['say']
    ns['renpy'].exports.current_interact_type = lambda: kind[0]
    ns['renpy'].game.interface = NS(trans_pause=False)
    live = ns['_vnf_runtime'].say_owner = dict(context=contexts[0], interactive=True,
                                              shown=True, shown_serial=1)
    ns['_vnf_cmd_advance']('advance', {'nonce': 'owned-advance'})
    assert ns['_vnf_runtime']._vnf_native_action_queue is not None
    if change == 'end':
        live['shown'] = False
    elif change == 'context':
        contexts[0] = object()
    elif change == 'screen':
        kind[0] = 'screen'
    elif change == 'transition':
        ns['renpy'].game.interface.trans_pause = True
    elif change == 'segment':
        live['shown_serial'] += 1
    elif change == 'advance':
        live['advance'] = False
    else:
        if change == 'nested_say':
            contexts[0] = object()
        ns['_vnf_runtime'].say_owner = dict(live, context=contexts[0])
    ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert events[-1]['success'] is False and events[-1]['nonce'] == 'owned-advance'
    assert ns['_vnf_runtime'].native_command_pending is None


@pytest.mark.parametrize('mode', ['text', 'external'])
@pytest.mark.parametrize('positional', [False, True])
def test_custom_dialogue_type_is_owned_at_intake_not_guessed_from_current_type(mode, positional):
    ns, _, ended, current = harness(mode)
    current[0] = 'owned_custom_type'
    def original(*args, **kwargs):
        show(ns)
        ns['_vnf_periodic_auto_advance']()
        assert ended == [True]
        current[0] = 'another_type'
        ns['_vnf_periodic_auto_advance']()
        assert ended == [True]
    wrapped = ns['_vnf_wrap_display_say'](original)
    if positional:
        args = [None] * 12
        args[1], args[11] = True, 'owned_custom_type'
        wrapped(None, 'Custom line', *args)
    else:
        wrapped(None, 'Custom line', interact=True, type='owned_custom_type')


@settings(max_examples=50, deadline=None)
@given(st.lists(st.sampled_from(["show", "end", "transition", "tick", "screen", "say"]),
                min_size=1, max_size=25), st.sampled_from(["text", "external"]))
def test_only_live_say_lifecycle_can_dismiss_even_when_engine_type_stays_say(sequence, mode):
    ns, now, ended, kind = harness(mode)
    def original(*args, **kwargs):
        shown, transition, engine_kind = False, False, "say"
        for operation in sequence:
            if operation == "show":
                show(ns); shown = True
            elif operation == "end":
                ns["_vnf_character_callback"]("end", interact=True); shown = False
            elif operation == "transition":
                # Interface.do_with does not change current_interact_type.
                ns["renpy"].game.interface.trans_pause = True; transition = True
            elif operation in ("screen", "say"):
                kind[0] = engine_kind = operation
                ns["renpy"].game.interface.trans_pause = transition = False
            else:
                before = len(ended)
                ns["_vnf_periodic_auto_advance"]()
                assert len(ended)-before == int(shown and not transition and engine_kind == "say")
            now[0] += 1
    ns["_vnf_wrap_display_say"](original)("speaker", "actual Python-called text", interact=True)
    count = len(ended)
    kind[0] = "say"
    ns["renpy"].game.interface.trans_pause = False
    ns["_vnf_periodic_auto_advance"]()
    assert len(ended) == count


@pytest.mark.parametrize("mode", ["text", "external"])
def test_same_type_transition_after_completed_say_is_not_dismissed(mode):
    ns, now, ended, kind = harness(mode)
    def original(*args, **kwargs):
        show(ns)
        ns["_vnf_periodic_auto_advance"]()
        ns["_vnf_character_callback"]("end", interact=True)
        ns["_vnf_periodic_auto_advance"]()
    ns["_vnf_wrap_display_say"](original)(None, "line", interact=True)
    ns["_vnf_periodic_auto_advance"]()
    assert ended == [True]


@settings(max_examples=30, deadline=None)
@given(st.integers(min_value=1, max_value=200), st.integers(min_value=1, max_value=100))
def test_python_called_and_identical_repeated_says_each_receive_their_own_reading_time(length, cps):
    ns, now, ended, _ = harness(cps=cps)
    duration = length / float(cps)
    serials = []
    def original(*args, **kwargs):
        serials.append(ns["_vnf_runtime"].say_owner["serial"])
        show(ns)
        count = len(ended)
        now[0] += duration / 2
        ns["_vnf_periodic_auto_advance"]()
        assert len(ended) == count
        now[0] += duration / 2 + .01
        ns["_vnf_periodic_auto_advance"]()
        assert len(ended) == count + 1
        ns["_vnf_character_callback"]("end", interact=True)
    wrapped = ns["_vnf_wrap_display_say"](original)
    wrapped(None, "x" * length, interact=True)
    wrapped(None, "x" * length, interact=True)
    assert serials[1] > serials[0]
    assert ns["renpy"].store._last_say_what == "stale script line"


@pytest.mark.parametrize("exit_kind", ["normal", "control"])
def test_nested_say_restores_outer_owner_and_exception_cannot_leak_it(exit_kind):
    ns, now, ended, _ = harness()
    class Control(BaseException): pass
    def inner(*args, **kwargs):
        show(ns)
        ns["_vnf_periodic_auto_advance"]()
        if exit_kind == "control": raise Control()
        ns["_vnf_character_callback"]("end", interact=True)
    def outer(*args, **kwargs):
        show(ns)
        owner = ns["_vnf_runtime"].say_owner
        try: ns["_vnf_wrap_display_say"](inner)(None, "nested", interact=True)
        except Control: pass
        assert ns["_vnf_runtime"].say_owner is owner
        ns["_vnf_periodic_auto_advance"]()
    ns["_vnf_wrap_display_say"](outer)(None, "outer", interact=True)
    assert ended == [True, True]
    assert ns["_vnf_runtime"].say_owner is None


@pytest.mark.parametrize("enabled,interactive,multiple,expected", [
    (True, True, None, True), (False, True, None, False),
    (True, False, None, False), (True, True, (1, 2), False), (True, True, (2, 2), True)])
def test_disabled_noninteractive_and_multiple_prefix_never_acquire_live_say(enabled, interactive, multiple, expected):
    ns, now, ended, _ = harness()
    ns["vnf_player"].enabled = enabled
    def original(*args, **kwargs):
        ns["_vnf_character_callback"]("show_done", interact=interactive)
        ns["_vnf_periodic_auto_advance"]()
    ns["_vnf_wrap_display_say"](original)(None, "line", interact=interactive, multiple=multiple)
    assert bool(ended) is expected


@pytest.mark.parametrize("change", ["end", "context", "transition", "replace", "show_done", "advance"])
def test_final_refresh_cannot_dismiss_a_replaced_or_ended_owner(change):
    ns, now, ended, _ = harness()
    def refresh():
        if change == "end": ns["_vnf_character_callback"]("end", interact=True)
        if change == "context": ns["renpy"].game.context = lambda: object()
        if change == "transition": ns["renpy"].game.interface.trans_pause = True
        if change == "replace": ns["_vnf_runtime"].say_owner = dict(ns["_vnf_runtime"].say_owner)
        if change == "show_done": show(ns)
        if change == "advance": ns["_vnf_runtime"].say_owner["advance"] = False
        return False
    ns["_vnf_refresh_transform_pause_reasons"] = refresh
    def original(*args, **kwargs):
        show(ns); ns["_vnf_periodic_auto_advance"]()
    ns["_vnf_wrap_display_say"](original)(None, "line", interact=True)
    assert not ended


@pytest.mark.parametrize("mode", ["text", "external"])
@pytest.mark.parametrize("kind", ["screen", "misc", "imagemap", None])
def test_outer_pause_does_not_authorize_a_nested_non_dialogue_interaction(mode, kind):
    ns, now, ended, current = harness(mode)
    current[0] = kind
    ns["_vnf_runtime"].pause_scopes = [dict(context=ns['renpy'].game.context(),
        source='bare', hard=False, dismiss_pause=True, resolved_delay=None)]
    for _ in range(3): ns["_vnf_periodic_auto_advance"]()
    assert not ended


def test_timed_pause_in_parent_context_does_not_hold_nested_dialogue():
    ns, now, ended, current = harness('external')
    ns['_vnf_runtime'].pause_scopes = [dict(context=object(), source='script',
        hard=True, dismiss_pause=False, resolved_delay=5)]
    def original(*args, **kwargs):
        show(ns)
        ns['_vnf_periodic_auto_advance']()
    ns['_vnf_wrap_display_say'](original)(None, 'nested line', interact=True)
    assert ended == [True]


@pytest.mark.parametrize('mode', ['text', 'external'])
@pytest.mark.parametrize('positional', [False, True])
@pytest.mark.parametrize('native_advance', [False, True])
def test_say_native_advance_permission_applies_to_automatic_and_explicit_paths(
        mode, positional, native_advance):
    """SDK display_say omits SayBehavior for advance=False, even if interact=True."""
    ns, _, ended, _ = harness(mode)
    exec_shim_nodes(shim_nodes('_vnf_story_advance_block_reason', '_vnf_cmd_advance'), ns)
    ns['_vnf_pref_sync_auto_advance'] = lambda: None
    owner = dict.fromkeys(('error_screen', 'main_menu', 'game_menu', 'menu_screen',
                          'modal', 'menu', 'held', 'choice_screen', 'input_screen',
                          'called_screen', 'overlay', 'request'), False)
    ns['_vnf_interaction_owner'] = lambda: owner
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    ns['_vnf_current_pause'] = lambda: None
    ns['Return'] = lambda value: ('Return', value)
    queued, receipts = [], []
    ns['_vnf_queue_native_command'] = lambda *a, **kw: queued.append((a, kw))
    ns['_vnf_client'] = NS(push_event=receipts.append)

    def original(*args, **kwargs):
        show(ns)
        # Observation still knows this is dialogue; permission to dismiss is
        # a separate engine fact, not a claim that the line disappeared.
        assert ns['_vnf_presented_say']() is not None
        ns['_vnf_periodic_auto_advance']()
        ns['_vnf_cmd_advance']('advance', {'nonce': 'owned-permission'})

    wrapped = ns['_vnf_wrap_display_say'](original)
    if positional:
        # SDK7/8 display_say positions after who and what: interact=1,
        # type=11, advance=15. SDK6 lacks advance and uses its normal default.
        args = [None] * 16
        args[1], args[11], args[15] = True, 'say', native_advance
        wrapped(None, 'Use the game-owned continue control.', *args)
    else:
        wrapped(None, 'Use the game-owned continue control.', interact=True,
                advance=native_advance)
    assert ended == ([True] if native_advance else [])
    assert len(queued) == int(native_advance)
    if not native_advance:
        assert receipts[-1]['success'] is False


def test_nested_allowed_say_does_not_grant_advance_to_its_protected_parent():
    ns, _, ended, _ = harness('external')
    def inner(*a, **kw):
        show(ns)
        ns['_vnf_periodic_auto_advance']()
    def outer(*a, **kw):
        show(ns)
        ns['_vnf_periodic_auto_advance']()
        ns['_vnf_wrap_display_say'](inner)(None, 'ordinary nested line', advance=True)
        ns['_vnf_periodic_auto_advance']()
    ns['_vnf_wrap_display_say'](outer)(None, 'protected parent line', advance=False)
    assert ended == [True]
