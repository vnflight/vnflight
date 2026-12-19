"""A bound menu screen proves ownership by its exact scope even with every row hidden."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


class ChoiceReturn:
    def __init__(self, label, value, location=("game/owned.rpy", 1, 7)):
        self.label, self.value, self.location = label, value, location


ITEMS = [("Friendly line", 1), ("Distanced line", 2)]


def owner_check(*, scope_items=None, previous=False, reachable=True, buttons=(), wrapped=False):
    context = object()
    runtime = NS(_vnf_menu_wrapper_active=True, active_menu_serial=5, timeline_serial=3)
    scope_items = [(label, ChoiceReturn(label, value)) for label, value in ITEMS] \
        if scope_items is None else scope_items
    screen = NS(scope=dict(items=scope_items))
    root = NS(name="nvl-root")
    binding = dict(screen="nvl", layer="screens", entered=True, items=list(ITEMS),
                   location=("game/owned.rpy", 1, 7),
                   previous_screen=screen if previous else None)
    records = [("screens", "nvl", root, screen, True, False)]
    snapshot = (records, {id(root)} if reachable else set())
    renpy = NS(game=NS(context=lambda: context, contexts=[context]),
               exports=NS(get_screen=lambda tag, layer=None: (screen if wrapped else root) if tag == "nvl" else None))
    ns = load_shim_functions("_vnf_has_modal_overlay", namespace={"renpy": renpy, "_vnf_runtime": runtime})
    # Stub the discovery seams after loading: the loader defines real ones.
    ns.update({
        "_vnf_screen_input_snapshot": lambda: snapshot,
        "_vnf_current_menu_context": [None],
        "_vnf_autoskip": NS(resolve_native_input=None),
        "_vnf_collect_button_actions": lambda node, out, tag: out.extend(buttons),
        "_vnf_choice_action_parts": lambda action: [action],
        "_vnf_request": NS(is_input=False, input_delivery={}),
        "_vnf_is_generic_game_menu_showing": lambda: False,
    })
    menu_input = (5, 3, context, 1, (), binding)
    return ns["_vnf_has_modal_overlay"](menu_input=menu_input, require_menu_owner=True)


def test_matching_scope_proves_owner_when_every_row_is_hidden():
    assert owner_check() is None


@pytest.mark.parametrize("change", ["value", "label", "length"])
def test_changed_scope_does_not_prove_owner(change):
    items = [(label, ChoiceReturn(label, value)) for label, value in ITEMS]
    if change == "value":
        items[1] = ("Distanced line", ChoiceReturn("Distanced line", 9))
    elif change == "label":
        items[0] = ("Friendly line", ChoiceReturn("Other line", 1))
    else:
        items = items[:1]
    assert owner_check(scope_items=items) == "<unproven menu owner>"


def test_previous_screen_instance_does_not_prove_owner():
    assert owner_check(previous=True) == "<unproven menu owner>"


def test_scope_owner_under_a_modal_cut_is_not_reachable():
    assert owner_check(reachable=False) == "<unproven menu owner>"


def test_transformed_menu_matches_the_inner_screen_but_obeys_the_outer_modal_cut():
    assert owner_check(wrapped=True) is None
    assert owner_check(wrapped=True, previous=True) == "<unproven menu owner>"
    assert owner_check(wrapped=True, reachable=False) == "<unproven menu owner>"
