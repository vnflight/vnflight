"""Controls inside a button are controls; item objects are items."""
from types import SimpleNamespace as NS

import pytest

import shim_spec_helpers as h
from shim_loader import load_shim_functions


@pytest.mark.parametrize("nested", [False, True])
def test_a_button_inside_a_row_button_is_offered_and_clicked(nested):
    e = h.modal_engine()
    root = e.add("inventory", modal=True, label="Rope")
    row = h.Button("Rope", h._ScreenFunction("select rope", e.calls))
    use = h.Button("Use", h._ScreenFunction("use rope", e.calls))
    if nested:
        row.children = [h.Container(h.Text("Rope"), use)]
        row.child = row.children[0]
        root.children = [row]
    else:
        root.children = [row, use]
    root.child = root.children[-1]
    controls = dict(h.modal_controls(e.publish()))
    assert set(controls) == {"Rope", "Use"}
    e.act(controls["Use"])
    assert e.calls == ["use rope"]


class Item(object):
    def __init__(self, name, quantity):
        self.name, self.quantity, self.description = name, quantity, "sturdy"


def capture(**store):
    import shim_spec_helpers  # noqa: F401  (installs the built-in aliases)
    ns = load_shim_functions("_vnf_get_inventory_stats", "_vnf_is_plain_value", "_vnf_is_sequence", "_vnf_is_mapping",
                             "_vnf_stored_field", namespace=dict(renpy=NS(store=NS(**store)), _vnf_text=str, basestring=str))
    return ns["_vnf_get_inventory_stats"]()


def test_a_dict_of_item_objects_lists_the_items():
    rows, stats = capture(inventory={"rope": Item("Rope", 2), "gold": 5, "odd": object()},
                          stats=NS(might=3, owner=object()))
    assert rows == [dict(name="Rope", quantity=2, description="sturdy"), dict(name="gold", quantity=5),
                    dict(name="odd")]
    assert stats == {"might": 3}


def test_a_character_named_like_a_stat_is_not_one():
    _, stats = capture(faith=Item("Faith", 1), gold=7, energy=(2, 5), hp=None)
    assert stats == {"gold": 7, "energy": (2, 5)}


def test_item_objects_are_read_without_running_game_code():
    """A property may raise or change something: one broken item must not
    withhold the inventory and stats around it."""
    class Computed(object):
        def __init__(self, **stored):
            self.__dict__.update(stored)

        @property
        def description(self):
            raise KeyError("missing translation")

    class Named(object):
        @property
        def name(self):
            raise AssertionError("getter ran")

    rows, stats = capture(inventory={"rope": Computed(name="Rope", quantity=object()), "lamp": Named(), "gold": 5},
                          stats=NS(might=4))
    assert rows == [dict(name="Rope"), dict(name="lamp"), dict(name="gold", quantity=5)]
    assert stats == {"might": 4}
