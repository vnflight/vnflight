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
    q.ns.update(load_shim_functions("_vnf_action_moves_story", "_vnf_fact_moves_story", "_vnf_binding_instance_dict",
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


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.5.2"])
def test_only_a_button_that_does_nothing_else_is_marked_as_a_playback_control(engine):
    from test_timed_choices import sdk_fixture
    q = decision_timer(engine)
    sdk = install(q.ns, sdk_fixture(engine))
    kind, pause, own_event = ["say"], [None], []
    q.ns["renpy"].exports = SimpleNamespace(current_interact_type=lambda: kind[0])
    q.ns.update(load_shim_functions(
        "_vnf_fact_moves_story", "_vnf_action_is_playback_control", "_vnf_build_action_list",
        "_vnf_story_reads_on", "_vnf_button_is_playback_control",
        "_vnf_build_interactions", "_vnf_binding_instance_dict", namespace=q.ns))
    q.ns["_vnf_button_is_playback_control"].__globals__.update(
        _vnf_current_pause=lambda: pause[0],
        _vnf_pause_ends_by_itself=lambda record: bool(record and record["timed"]),
        _vnf_button_event_overridden=lambda widget: bool(own_event))
    preferences = type("Preferences", (), {})()
    q.ns["renpy"].store._preferences = preferences
    auto = sdk.SetField(preferences, "afm_enable", True)
    class Field(str):
        __hash__ = str.__hash__
        def __eq__(self, other):
            raise RuntimeError("the game's comparison ran")

    def marked(action):
        names = [type(part).__name__ for part in (action if isinstance(action, list) else [action])]
        rows, _ = q.ns["_vnf_build_action_list"](
            [], [dict(label="Auto", screen="reading", actions=names, _action_obj=action, _displayable=object())], [])
        assert rows[0].get("playback_control") in (None, True)
        return rows[0].get("playback_control") is True

    assert marked(auto) and marked([auto]) and marked(sdk.ToggleField(preferences, "afm_enable"))
    # Only beside the story. Where the game waits, it can be the answer.
    for kind[0] in ("misc", "screen", "menu", "input", None, "pause"):
        assert not marked(auto), kind
    pause[0] = dict(timed=False)
    assert not marked(auto)
    # A transition ends by itself, whatever interaction came before it.
    q.ns["renpy"].game.interface = SimpleNamespace(trans_pause=True)
    assert marked(auto)
    q.ns["renpy"].game.interface.trans_pause = False
    assert not marked(auto)
    pause[0] = dict(timed=True)
    assert marked(auto)
    kind[0] = "nvl"
    assert marked(auto)
    own_event.append(True)  # A game button whose click does something of its own.
    assert not marked(auto)
    own_event.clear()
    # Whatever else the click does is the game's: it stays a decision.
    assert not marked([auto, sdk.Jump("skip_intro")])
    assert not marked([auto, sdk.Return("automatic")])
    assert not marked([auto, sdk.SetField(SimpleNamespace(), "met", True)])
    assert not marked(sdk.SetField(SimpleNamespace(), "afm_enable", True))  # A game's own autopilot.
    assert not marked(type("Skip", (), {"__call__": lambda self: None})())  # A game class named Skip.
    assert not marked(sdk.SetField(preferences, Field("skip_unseen"), True))
    assert not marked(sdk.Return("done"))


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


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2", "8.5.2"])
def test_rebinding_auto_to_game_state_republishes_the_screen_without_the_mark(engine):
    # Label, selection and availability stay the same: only the mark changes.
    from screen_snapshot_helpers import Button, Container, snapshot_pipeline
    from test_timed_choices import sdk_fixture
    flow = snapshot_pipeline()
    sdk = install(flow.ns, sdk_fixture(engine))
    preferences = SimpleNamespace(afm_enable=True)
    flow.ns["renpy"].store._preferences = preferences
    button = Button("Auto", sdk.SetField(preferences, "afm_enable", False))
    root = Container(button)
    root.modal = False
    flow.p.screens["control"] = root
    flow.ns["renpy"].exports.current_interact_type = lambda: "say"
    for owner, expected in ((preferences, True), (SimpleNamespace(afm_enable=True), None)):
        button.action = sdk.SetField(owner, "afm_enable", False)
        flow.ns["_vnf_scrape_visible_screens"](force=True)
        state = flow.p.bridge.get_state()
        for rows in (state["screen"]["buttons"], state["screen"]["interactions"],
                     state["game_state"]["screen_buttons"], state["game_state"]["interactions"]):
            assert [row.get("playback_control") for row in rows] == [expected]
