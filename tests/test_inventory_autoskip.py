"""A menu's automatic pick must leave the player other usable controls."""
import pytest

from test_autoskip_handover import Button, ChoiceReturn
from test_modal_reachability import engine
from test_shim_static import load_shim_functions
from test_input_discovery import environment, Bar, Drag, Keymap, FieldValue
from test_inventory_rendered_children import Input, Text
from types import SimpleNamespace as NS


@pytest.mark.parametrize("kind, usable", [
    ("input", True), ("readonly-input", False), ("bar", True),
    ("display-bar", False), ("disabled-bar", False),
    ("drag", True), ("disabled-drag", False),
])
def test_other_controls_follow_native_player_usability(kind, usable):
    ns = environment()
    ns["renpy"].display.behavior.Input = Input
    ns["renpy"].text.text = NS(Text=Text)
    if "input" in kind:
        widget = Input("")
        widget.editable = kind == "input"
    elif "bar" in kind:
        widget = Bar()
        widget.adjustment.adjustable = kind != "disabled-bar"
        if kind == "display-bar":
            class StaticValue:
                pass
            ns["_vnf_runtime"].input_discovery_types[id(StaticValue)] = (StaticValue, "StaticValue")
            widget.value = StaticValue()
    else:
        widget = Drag()
        widget.draggable = kind == "drag"
    data = dict(texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
    ns["_vnf_walk_screen"](widget, data)
    ns = load_shim_functions("_vnf_autoskip_other_controls", namespace=ns)
    assert ns["_vnf_autoskip_other_controls"]([data], (10,), None) is usable


@pytest.mark.parametrize("other", ["shop", "same-value", "disabled", "none", "alternate"])
@pytest.mark.parametrize("adapter_lists_menu", [False, True])
def test_only_the_native_menu_widgets_are_exempt_from_the_other_control_hold(other, adapter_lists_menu):
    e = engine()
    e.ns["vnf_player"].auto_skip_single_choice = True
    action = ChoiceReturn(10)
    action.label, action.location = "Leave shop", e.p.contexts[-1].current
    outcomes = []

    def native(items):
        menu = e.add("owned_choice", modal=False)
        menu.children = [Button(label, value) for label, value in items]
        menu.child = menu.children[-1]
        if other == "alternate":
            menu.child.alternate = ChoiceReturn(20)
        elif other != "none":
            shop = e.add("shop", modal=False, label="Buy rope")
            if other == "same-value":
                # Even the same ChoiceReturn value outside the captured action
                # identity belongs to a different player decision.
                shop.child.action = ChoiceReturn(10)
            if other == "disabled":
                shop.child.is_sensitive = lambda: False
        e.ns["vnf_player"].scrape_visible_list = (
            ["owned_choice", "shop"] if adapter_lists_menu else None)
        state = e.ns["_vnf_autoskip"]
        outcomes.append(e.ns["_vnf_autoskip_ready"](
            state.resolve_choices, state.resolve_value_map,
            menu_input=state.resolve_native_input))
        assert ("other_live_controls" in state.pause_reasons) is (
            other in ("shop", "same-value", "alternate"))
        return 10

    assert e.ns["_vnf_make_menu_wrapper"](native)([("Leave shop", action)]) == 10
    assert outcomes == [other in ("disabled", "none")]


@pytest.mark.parametrize("screen,actions,category,held", [
    ("quick_menu", ["FileSave"], None, False),
    ("quick_menu", ["Function"], "navigation", False),
    ("hud", ["ShowMenu"], None, False),
    ("hud", ["Show"], "navigation", False),
    ("shop", ["Function"], "shop", True),
    ("map", ["Jump"], "map", True),
    ("save", ["FileSave"], None, True),
    ("quick_menu", ["Return"], None, True),
])
def test_autoskip_holds_decisions_but_not_permanent_navigation(screen, actions, category, held):
    from sdk_action_bindings import install
    ns = load_shim_functions("_vnf_button_is_decision_control")
    sdk = install(ns, "8.5.2")
    # A Return row is the exact SDK class: a class name grants nothing.
    button = dict(
        label="Owned fixture", actions=actions, _category=category,
        _action_obj=sdk.Return("owned") if actions == ["Return"] else object(), _displayable=object())
    assert ns["_vnf_button_is_decision_control"](button, screen) is held


def test_key_only_hud_does_not_hold_a_single_choice():
    ns = environment()
    data = dict(texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
    ns["_vnf_walk_screen"](Keymap(), data)
    assert [row["kind"] for row in data["_input_controls"]] == ["key"]
    assert not ns["_vnf_autoskip_other_controls"]([data], (), None)


@pytest.mark.parametrize("provider,held", [
    ("XScrollValue", False), ("YScrollValue", False), ("MixerValue", False),
    ("_CharacterVolumeValue", False), ("preference", False),
    ("ScreenVariableValue", True), ("LocalVariableValue", True), ("unknown", True),
])
def test_discovered_bars_hold_only_game_decisions(provider, held):
    ns = environment()
    if provider == "preference":
        value = FieldValue(ns["renpy"].store._preferences)
    else:
        cls = type(provider, (), {})
        ns["_vnf_runtime"].input_discovery_types[id(cls)] = (cls, provider)
        value = cls()
    data = dict(texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
    ns["_vnf_walk_screen"](Bar(value), data)
    assert len(data["_input_controls"]) == 1
    assert ns["_vnf_autoskip_other_controls"]([data], (), None) is held


@pytest.mark.parametrize("action", ["Rollback", "RollForward", "Skip", "HideInterface", "Help"])
def test_quick_menu_actions_embedded_in_say_are_chrome(action):
    ns = load_shim_functions("_vnf_button_is_decision_control")
    ns["renpy"].store = NS()
    row = dict(label="HUD", actions=[action], _action_obj=object())
    assert not ns["_vnf_button_is_decision_control"](row, "say")
    # A game action attached to a chrome button is still a decision.
    row["actions"].append("Function")
    assert ns["_vnf_button_is_decision_control"](row, "say")


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("kind", ["SetField", "ToggleField"])
def test_native_preference_factory_actions_are_chrome_only_for_preferences(version, kind):
    from sdk_action_bindings import install
    ns = load_shim_functions("_vnf_button_is_decision_control")
    sdk = install(ns, version)
    preferences = NS(afm_enable=False)
    ns["renpy"].store._preferences = preferences
    for owner, held in ((preferences, False), (NS(afm_enable=False), True)):
        action = (sdk.SetField(owner, "afm_enable", True) if kind == "SetField"
                  else sdk.ToggleField(owner, "afm_enable"))
        row = dict(label="Auto", actions=[kind], _action_obj=action)
        assert ns["_vnf_button_is_decision_control"](row, "say") is held
        assert owner.afm_enable is False  # Classification never runs the setter.
