"""A click on the game's Skip or Auto button moves the story on by itself.

The click returns normally, so the shim waits for the next frame of the same
statement; skipping or auto-forward ends that statement first. That is the
click's own effect and must be reported as applied, not as an unconfirmed
failure (the skipped lines arrive in the same reply).
"""
from types import SimpleNamespace

import pytest

from sdk_action_bindings import install
from test_settlement_truth import fake_clock
from test_shim_static import load_shim_functions
from test_target_activation_settlement import scenario
from test_target_hover_activation import setup
from test_timed_choices import decision_timer


@pytest.mark.parametrize("boundary", ["context", "owner", "timeline", "disable"])
@pytest.mark.parametrize("moves_story", [False, True])
def test_a_story_moving_click_is_confirmed_by_the_next_frame_of_the_same_story(boundary, moves_story):
    p = setup(); p.queue(); p.ns["_vnf_execute_native_action_once"]()
    p.frame(); p.ns["_vnf_execute_native_action_once"]()
    stage = p.ns["_vnf_runtime"].click_render_pending
    assert stage is not None and stage["moves_story"] is False  # The fixture's own button.
    stage["moves_story"] = moves_story
    if boundary == "context": p.e.p.contexts[-1].current = "new-node"
    if boundary == "owner": p.e.layers["screens"].clear()
    if boundary == "timeline": p.ns["_vnf_runtime"].timeline_serial += 1
    if boundary == "disable": p.ns["vnf_player"].enabled = False
    p.frame()
    confirmed = p.ns["_vnf_click_render_ready"]() is not None
    # Skipping leaves the statement (and may rebuild its screens) in the same
    # story; a load, rollback or disabled shim is still a lost render.
    assert confirmed is (moves_story and boundary in ("context", "owner"))
    lost = [e for e in p.e.p.events if e.get("reason") == "click_render_unconfirmed"]
    assert bool(lost) is (not confirmed and boundary != "disable")


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.5.2"])
def test_only_the_sdk_skip_and_auto_forward_actions_move_the_story(engine):
    from test_timed_choices import sdk_fixture
    q = decision_timer(engine)
    sdk = install(q.ns, sdk_fixture(engine))
    q.ns.update(load_shim_functions("_vnf_action_moves_story", "_vnf_binding_instance_dict",
                                    namespace=q.ns))
    preferences = type("Preferences", (), {})()
    q.ns["renpy"].store._preferences = preferences
    class Skip(object):  # Stands for the SDK class the shim captured at init.
        def __call__(self):
            pass
    q.ns["_vnf_runtime"].action_binding_types[(False, id(Skip))] = (Skip, "Skip")
    moves = q.ns["_vnf_action_moves_story"]
    assert moves(Skip())
    assert moves(sdk.ToggleField(preferences, "afm_enable"))
    assert moves([sdk.SetField(preferences, "afm_enable", True)])
    assert not moves(sdk.ToggleField(preferences, "afm_after_click"))
    assert not moves(sdk.ToggleField(SimpleNamespace(), "afm_enable"))
    assert not moves(type("Skip", (), {"__call__": lambda self: None})())  # A game class named Skip.
    assert not moves(sdk.Return("done"))


def test_the_bridge_settles_a_skip_click_on_the_next_frame(monkeypatch):
    now = fake_clock(monkeypatch)
    native = setup()
    native.queue(); native.ns["_vnf_execute_native_action_once"]()
    native.frame(); native.ns["_vnf_execute_native_action_once"]()
    native.ns["_vnf_runtime"].click_render_pending["moves_story"] = True
    bridge = scenario(); bridge.admit("target-hover")
    bridge.final(nonce="target-hover", click_render_pending=True)
    native.e.p.contexts[-1].current = "new-node"  # Skipping reached the next line.
    before = len(native.e.p.events)
    native.frame()
    native.e.publish()
    frames = [e for e in native.e.p.events[before:] if e.get("click_completed_nonce") == "target-hover"]
    assert len(frames) == 1
    for event in native.e.p.events[before:]:
        bridge.event(event["type"], **{k: v for k, v in event.items()
            if k != "type" and not k.startswith("_") and k != "timeline_serial"})
    now[0] += bridge.game._CLICK_RENDER_OBSERVATION_TIMEOUT + 1
    result = bridge.game.get_action_transaction("target-hover")
    assert result["transaction_state"] != "failed", result
    assert result["click_render_pending"] is False and result.get("observation_unconfirmed") is None


@pytest.mark.parametrize("after", ["returned", "load", "rollback", "stay_in_menu_moved"])
def test_skip_from_a_game_menu_is_confirmed_back_in_the_game(after):
    # Skip() in a game menu jumps to _return_skipping and leaves the menu
    # context: the parent context it was clicked over is the same story. A
    # load (new contexts) or a rollback (new timeline) is still a lost render.
    p = setup()
    p.e.p.contexts.append(SimpleNamespace(current="menu-node", _menu=True))
    p.queue(); p.ns["_vnf_execute_native_action_once"]()
    p.frame(); p.ns["_vnf_execute_native_action_once"]()
    stage = p.ns["_vnf_runtime"].click_render_pending
    assert stage is not None and stage["parent_context"] is p.e.p.contexts[-2]
    stage["moves_story"] = True
    if after == "stay_in_menu_moved":
        p.e.p.contexts[-1].current = "other-menu-node"
    else:
        p.e.p.contexts.pop()
        if after == "load":
            p.e.p.contexts[-1] = SimpleNamespace(current="loaded-node")
        if after == "rollback":
            p.ns["_vnf_runtime"].timeline_serial += 1
    p.frame()
    confirmed = p.ns["_vnf_click_render_ready"]() is not None
    assert confirmed is (after in ("returned", "stay_in_menu_moved"))


@pytest.mark.parametrize("effect", ["skip", "auto", "nothing", "timer_after_click", "already_skipping"])
def test_a_game_function_that_sets_the_story_moving_is_confirmed_by_cause(effect):
    """A game's own skip function (a None-returning Function, as Long Live
    the Queen's "Skip Ahead") is confirmed when its action turned skipping or
    auto-forward on: the story moved on because of this click. A timer that
    starts skipping after the click returned, or skipping already on before
    it, is not this click: the render stays unobserved."""
    p = setup()
    renpy = p.ns["renpy"]
    preferences = type("Preferences", (), {"afm_enable": False})()
    renpy.store._preferences = preferences
    renpy.config.skipping = "fast" if effect == "already_skipping" else None

    def skip_ahead():
        if effect == "skip":
            renpy.config.skipping = "fast"
        if effect == "auto":
            preferences.afm_enable = True
    p.owner.child.action = p.sdk.Function(skip_ahead)
    p.queue(); p.ns["_vnf_execute_native_action_once"]()
    p.frame(); p.ns["_vnf_execute_native_action_once"]()
    stage = p.ns["_vnf_runtime"].click_render_pending
    assert stage is not None
    if effect == "timer_after_click":
        renpy.config.skipping = "fast"  # A clock callback, after the click returned.
    p.e.p.contexts[-1].current = "new-node"  # The story moved on.
    p.frame()
    confirmed = p.ns["_vnf_click_render_ready"]() is not None
    assert confirmed is (effect in ("skip", "auto"))
    lost = [e for e in p.e.p.events if e.get("reason") == "click_render_unconfirmed"]
    assert bool(lost) is (not confirmed)
    if lost:
        assert "do not repeat" in lost[0]["error"].lower() and lost[0]["retry_safe"] is False
