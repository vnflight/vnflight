"""A game's own menu renderer on Ren'Py 6.99 must not bind by value alone.

6.99 ``menu:`` passes plain AST positions (captions included), so a custom
renderer's ``Return(position)`` equals another row's value once a caption
shifts positions. An equal value is not proof of the row: the control must
also show that row's label, otherwise the choice is refused.
"""
import types

from test_shim_static import load_shim_functions


class Button:
    def __init__(self, label, value):
        self.label, self.value = label, value


def plan_for(items, renderer, index, extra_globals=None, decorate=None):
    """items: (label, value-or-None) as 6.99 passes them; renderer(n, value) -> returned value.

    extra_globals models game store variables visible to shim functions."""
    rows = [(label, value) for label, value in items if value is not None]
    buttons = [Button(decorate(n, label) if decorate else label, renderer(n, value))
               for n, (label, value) in enumerate(rows)]
    choices, value_map, idx = [], {}, 1
    for ordinal, (label, value) in enumerate(items):
        row = dict(label=label, _native_choice_label=label, _native_choice_ordinal=ordinal,
                   _choice_policy=dict(source="custom_menu", selectable_by="widget"))
        if value is None:
            choices.append(dict(row, index=None, caption=True))
            continue
        choices.append(dict(row, index=idx))
        value_map[idx] = value
        idx += 1
    menu = dict(choices=choices, value_map=value_map, pre_sets={},
                frame=dict(items=tuple(items), location="game/script.rpy:12", sdk_renderer=False),
                native_input=[1, 0, object(), 1, (), None])
    targets = [(button.value, "reachable", button, button, "pick") for button in buttons]
    namespace = {
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(get_screen=lambda *a, **k: None, is_sensitive=lambda action: True),
            display=types.SimpleNamespace(behavior=types.SimpleNamespace(is_sensitive=lambda action: True))),
        "_vnf_focus_snapshot_is_current": lambda: True,
        "_vnf_menu_pointer_targets": lambda snapshot, native=None: targets,
        "_vnf_choice_action_parts": lambda action: [action],
        "_vnf_screen_input_snapshot": lambda: object(),
        "_vnf_button_label": lambda widget, action, cls_name, *a, **k: widget.label,
        "_vnf_button_is_sensitive": lambda widget, action: True,
        "_vnf_pointer_snapshot": lambda snapshot: {"cuts": []},
        "_vnf_is_sequence": lambda value: isinstance(value, (list, tuple)),
        "_vnf_text": lambda value, default="": default if value is None else str(value),
    }
    helpers = load_shim_functions("_vnf_plan_choice", "_vnf_resolve_promoted_choice",
                                  "_vnf_resolve_widget_choice", "_vnf_resolve_captured_choice",
                                  "_vnf_resolve_legacy_choice", namespace=namespace)
    # The fixture loader may compile production dependencies over stand-ins;
    # the scan and widget facts are modelled here, the planning logic is real.
    helpers.update(namespace)
    helpers.update(extra_globals or {})
    return helpers["_vnf_plan_choice"](menu, index, object())


CAPTIONED = [("Where to?", None), ("Take the left path", 1), ("Take the right path", 2)]


def test_position_returning_renderer_is_refused_not_misbound():
    for index in (1, 2):
        plan = plan_for(CAPTIONED, lambda n, value: n, index)
        assert plan["widget"] is None
        assert plan["verdict"] == "unavailable"
        assert "no proof" in plan["error"]


def test_value_returning_renderer_still_binds_its_own_row():
    for index, label in ((1, "Take the left path"), (2, "Take the right path")):
        plan = plan_for(CAPTIONED, lambda n, value: value, index)
        assert plan["verdict"] == "reachable"
        assert plan["widget"].label == label



def test_decorated_value_returning_renderer_binds_its_own_row():
    """A renderer may number or annotate its buttons; each still names one choice."""
    items = [("Where to?", None), ("Take the left path", 1), ("Take the right path", 2)]
    for decorate in (lambda n, label: "%d. %s" % (n + 1, label), lambda n, label: label + " (seen)"):
        for index, label in ((1, "Take the left path"), (2, "Take the right path")):
            plan = plan_for(items, lambda n, value: value, index, decorate=decorate)
            assert plan["verdict"] == "reachable", plan.get("error")
            assert plan["widget"].label == decorate(index - 1, label)


def test_containment_never_binds_a_control_naming_another_choice():
    items = [("Go", 1), ("Go back", 2)]
    # The control returning 1 shows "Go back": it names another choice too.
    plan = plan_for(items, lambda n, value: 2 - n, 1)
    assert plan["widget"] is None and "no proof" in plan["error"]


def test_decorated_label_containing_a_shorter_choice_still_binds():
    items = [("Talk", 1), ("Talk to Ada", 2)]
    for decorate in (lambda n, label: "%d. %s" % (n + 1, label), lambda n, label: label + " (seen)"):
        for index, label in ((1, "Talk"), (2, "Talk to Ada")):
            plan = plan_for(items, lambda n, value: value, index, decorate=decorate)
            assert plan["verdict"] == "reachable", (label, plan.get("error"))
            assert plan["widget"].label == decorate(index - 1, label)
