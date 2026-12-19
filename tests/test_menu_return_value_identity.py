"""Native menu discovery must not compare game-defined return values."""
import pytest
from test_visible_action_scrape import Button, ChoiceReturn, ShowIf, shim


class Other:
    def __eq__(self, value):
        raise AssertionError("evaluated an unchosen value")


@pytest.mark.parametrize("captured", [False, True])
def test_planning_checks_the_original_before_its_value(captured):
    ns = shim()
    earlier = ChoiceReturn(Other())
    selected = ChoiceReturn("leave")
    widget = Button("Leave", selected)
    items = [("Stay", earlier), ("Leave", selected)]
    menu = dict(value_map={1: earlier.value, 2: "leave"},
                choices=[dict(index=2, label="Leave", _native_choice_ordinal=1)],
                frame=dict(sdk_renderer=True, items=items),
                native_input=(None, None, None, None, [earlier, selected], None))
    ns.update(_vnf_focus_snapshot_is_current=lambda: True,
              _vnf_pointer_snapshot=lambda snapshot: {"cuts": []},
              _vnf_action_is_sensitive=lambda action: True,
              _vnf_button_is_sensitive=lambda button, action: True,
              _vnf_menu_pointer_targets=lambda *a: [] if captured else [
                  (action.value, "reachable", widget, action, None) for _, action in items])
    plan = ns["_vnf_plan_choice"](menu, 2, snapshot={})
    assert plan["action"] is selected and plan["error"] is None


def test_visibility_of_a_different_value_never_calls_game_equality():
    ns = shim()
    action = ChoiceReturn(Other())
    action.label = "Stay"
    root = ShowIf(False, Button("Stay", action))
    ns["renpy"].exports.get_screen = lambda tag: root if tag == "choice" else None
    ns["_vnf_get_showing_screens"] = lambda: []
    menu = dict(value_map={1: action.value, 2: "leave"},
                choices=[dict(index=1, label="Stay"), dict(index=2, label="Leave")])
    assert ns["_vnf_hidden_menu_indices"](menu) == {1}


def test_autoskip_cannot_swallow_a_different_control():
    ns = shim()
    button = Button("Leave", ChoiceReturn("leave"))
    ns.update(_vnf_button_alternate=lambda *a: None,
              _vnf_button_is_decision_control=lambda *a: True,
              _vnf_screen_input_snapshot=lambda: {},
              _vnf_menu_pointer_targets=lambda *a: [("leave", "reachable", button, button.action, None)])
    screens = [dict(buttons=[dict(_displayable=button)])]
    assert ns["_vnf_autoskip_other_controls"](screens, (Other(),), None)
    assert not ns["_vnf_autoskip_other_controls"](screens, ("leave",), None)


def test_classifying_an_opaque_value_does_not_call_its_metaclass():
    class Meta(type):
        def __eq__(cls, other):
            raise AssertionError("evaluated an unchosen value's class")

    class Opaque(metaclass=Meta):
        pass

    value = Opaque()
    same = shim()["_vnf_same_return_value"]
    assert same(value, value)
    assert not same((value,), ("leave",))
