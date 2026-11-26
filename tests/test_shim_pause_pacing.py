"""Execute the shim's pause/auto-advance hooks against a controlled clock."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


@pytest.mark.parametrize('positional', [False, True])
@pytest.mark.parametrize('fast_forward', [False, True])
@pytest.mark.parametrize('audio_delay', [None, 1.2])
@pytest.mark.parametrize('timer_metadata', [False, True])
def test_music_pause_observes_native_timer_once(positional, fast_forward, audio_delay, timer_metadata):
    runtime, observed = NS(), []
    ns = load_shim_functions('_vnf_pause_wrapper', '_vnf_wrap_interact_rewind_hold',
        '_vnf_observe_pausebehavior', '_vnf_pause_is_timed', namespace={
        '_vnf_runtime': runtime,
        '_vnf_is_renpy6': not timer_metadata,
        'renpy': NS(store=NS(_dismiss_pause=True), game=NS(context=lambda: None)),
        'vnf_player': NS(enabled=True, fast_forward=fast_forward,
                         allow_user_override=False, pause_timeout=None),
        '_vnf_log': lambda message: None, '_vnf_client': NS(push_event=lambda event: None),
        '_vnf_observe_rollback_resume': lambda: None,
        '_vnf_claim_interact_rewind_hold': lambda: None,
        '_vnf_release_rewind_hold': lambda hold: None,
        '_VNFPublicCallable': lambda callback, *args: callback,
    })
    def interact(**kwargs):
        observed.append((ns['_vnf_pause_is_timed'](ns['_vnf_current_pause']()), kwargs))
        return False
    native_interact = ns['_vnf_wrap_interact_rewind_hold'](interact)
    ns['renpy'].ui = NS(pausebehavior=lambda delay, *args: ns['_vnf_observe_pausebehavior'](delay))
    def pause(delay=None, music=None):
        if music is not None and audio_delay is not None:
            delay = audio_delay
        if not timer_metadata and delay is not None:
            ns['_vnf_observe_pausebehavior'](delay, False)
        return native_interact(type='pause', **({'pause': delay} if timer_metadata else {}))
    ns['_vnf_original_pause'] = pause
    call = ns['_vnf_pause_wrapper']
    assert (call(None, 3.0) if positional else call(music=3.0)) is False
    # Fast-forward gets its own PauseBehavior; the native bare pause still
    # reaches interact with no timer, retaining its checkpoint semantics.
    expected_delay = None if fast_forward else audio_delay
    expected = [(not fast_forward and audio_delay is not None,
                 dict(type='pause', **({'pause': expected_delay} if timer_metadata else {})))]
    assert observed == expected
    assert runtime.pause_scopes == []


@pytest.mark.parametrize('delay', [None, 1.0])
def test_pause_native_exit_clears_runtime_without_writing_game_store(delay):
    class NativeExit(BaseException):
        pass
    store, runtime = NS(player_value='kept'), NS()
    def original(*args, **kwargs):
        assert args == (delay,) and kwargs == {}
        assert ns['_vnf_current_pause']() is not None
        assert ns['_vnf_pause_is_timed'](ns['_vnf_current_pause']()) is (delay is not None)
        raise NativeExit()
    ns = load_shim_functions('_vnf_pause_wrapper', '_vnf_current_pause', '_vnf_pause_is_timed', namespace={
        '_vnf_runtime': runtime, 'renpy': NS(store=store, game=NS(context=lambda: None)),
        'vnf_player': NS(enabled=True, fast_forward=False,
                         allow_user_override=True, pause_timeout=None),
        '_vnf_log': lambda message: None,
        '_vnf_client': NS(push_event=lambda event: None),
        '_vnf_original_pause': original,
    })
    with pytest.raises(NativeExit):
        ns['_vnf_pause_wrapper'](delay)
    assert runtime.pause_scopes == []
    assert vars(store) == {'player_value': 'kept'}


@pytest.mark.parametrize("main_menu", [False, True])
def test_save_refuses_main_menu_before_serialization(main_menu):
    # Exercise admission using the shared save backend contract. Actual staged
    # archives and failed native renames have their own SDK writer tests.
    from test_save_path_budget import save_system
    system = save_system()
    system.ns["renpy"].store.main_menu = main_menu
    result = system.save(slot="test-checkpoint")
    assert [slot for slot, _ in system.calls] == ([] if main_menu else ["test-checkpoint"])
    assert result["success"] is (not main_menu)
    if main_menu:
        assert "Start or load" in result["error"]


@pytest.mark.parametrize("mode", ["text", "afm", "external"])
def test_auto_advance_setting_reconciles_runtime_even_when_unchanged(mode):
    player = NS(enabled=True, auto_advance=True, auto_advance_delay=0.05)
    prefs = NS(afm_enable=False, afm_time=0)
    wakes = []
    ns = load_shim_functions(
        "_vnf_set_config_key",
        "_vnf_enable_auto_advance", "_vnf_disable_auto_advance",
        namespace={
            "vnf_player": player,
            "renpy": NS(game=NS(preferences=prefs, persistent=NS(_vnf_stashed_prefs=None)),
                        config=NS(auto_forward_time=None),
                        restart_interaction=lambda: wakes.append(True)),
            "_vnf_auto_advance_active": False,
            "_vnf_afm_intentionally_off": [True],
            "_vnf_effective_dialogue_advance_mode": lambda: mode,
            "_vnf_compute_afm_time": lambda: 1.0,
            "_vnf_stash_pref": lambda *args: None,
            "_vnf_log": lambda message: None,
        })
    assert ns["_vnf_set_config_key"]("auto_advance", True) == (True, True)
    assert ns["_vnf_auto_advance_active"] is True
    assert prefs.afm_enable is (mode == "afm")
    assert ns["_vnf_afm_intentionally_off"] == [False]
    assert wakes == ([True] if mode == "afm" else [])
    # Repeating an already-active setting must not restart the interaction.
    assert ns["_vnf_set_config_key"]("auto_advance", True) == (True, True)
    assert wakes == ([True] if mode == "afm" else [])
    ns["_vnf_set_config_key"]("auto_advance", False)
    assert ns["_vnf_auto_advance_active"] is False
    assert prefs.afm_enable is False
    assert wakes == ([True] if mode == "afm" else [])


@pytest.mark.parametrize("mode", ["text", "external"])
@pytest.mark.parametrize("delay", [None, 2.0])
@pytest.mark.parametrize("cap", [None, 5.0])
@pytest.mark.parametrize("protection", ["none", "hard", "undismissable"])
def test_pause_pacing_owns_its_timer_and_resets_stale_dialogue(mode, delay, cap, protection):
    dismissed = []
    clock = [100.0]
    state = NS(_last_say_what="Previous dialogue", main_menu=False,
               _dismiss_pause=protection != 'undismissable')
    state_before = vars(state).copy()
    player = NS(enabled=True, auto_advance=True, fast_forward=False,
                allow_user_override=True, pause_timeout=cap, reading_cps=32,
                text_cps=45, post_reveal_hold=1.0, auto_advance_delay=0.3)
    ns = load_shim_functions(
        "_vnf_pause_wrapper", "_vnf_periodic_auto_advance", "_vnf_wrap_interact_rewind_hold",
        namespace={
            "renpy": NS(store=state, get_screen=lambda tag: None,
                        game=NS(context=lambda: None, preferences=NS(afm_enable=False),
                                persistent=NS(_vnf_stashed_prefs=None)),
                        config=NS(auto_forward_time=None),
                        ui=NS(pausebehavior=lambda *args, **kw: None),
                        exports=NS(end_interaction=dismissed.append,
                                   current_interact_type=lambda: "pause")),
            "vnf_player": player,
            "_vnf_effective_dialogue_advance_mode": lambda: mode,
            "_vnf_auto_advance_active": True,
            "_vnf_auto_advance_last_what": "Previous dialogue",
            "_vnf_auto_advance_say_time": 0.0,
            "_vnf_has_modal_overlay": lambda: False,
            "_vnf_has_transient_custom_screen": lambda: False,
            "_vnf_stash_pref": lambda *args: None,
            "_vnf_request": NS(request_id=None),
            "_vnf_autoskip": NS(pause_reasons=[]),
            "_vnf_current_menu_context": [None],
            "_vnf_refresh_transform_pause_reasons": lambda: False,
            "_vnf_auto_advanced_flag": [False],
            "_vnf_log": lambda message: None,
            "_vnf_get_showing_screens": lambda: [],
            "_vnf_observe_rollback_resume": lambda: None,
            "_vnf_claim_interact_rewind_hold": lambda: None,
            "_vnf_release_rewind_hold": lambda hold: None,
            "_VNFPublicCallable": lambda callback, *args: callback,
            "_vnf_client": NS(push_event=lambda event: None),
            "time": NS(time=lambda: clock[0]),
            "_vnf_time": NS(time=lambda: clock[0]),
            "_vnf_elapsed_time": lambda: clock[0],
        })

    def interact(**kwargs):
        assert ns['_vnf_current_pause']() is not None
        assert ns['_vnf_pause_is_timed'](ns['_vnf_current_pause']()) == (delay is not None)
        assert vars(state) == state_before
        assert ns["_vnf_auto_advance_last_what"] is None
        tick = ns["_vnf_periodic_auto_advance"]
        tick()
        assert not dismissed  # An expired previous line cannot dismiss this pause.
        clock[0] += 0.1
        tick()
        if mode == "external":
            assert dismissed == ([] if delay is not None or protection != 'none' else [True])
            return
        assert not dismissed
        clock[0] += 1.25
        tick()
        assert dismissed == ([] if delay is not None or protection != 'none' else [True])

    native_interact = ns['_vnf_wrap_interact_rewind_hold'](interact)
    ns["_vnf_original_pause"] = lambda delay=None, **kw: native_interact(type='pause', pause=delay)
    ns["_vnf_pause_wrapper"](delay, hard=protection == 'hard')
    assert ns["_vnf_runtime"].pause_scopes == []
    assert vars(state) == state_before
    assert ns["_vnf_auto_advance_last_what"] is None
