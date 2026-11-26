"""A button is reported selected only when the game draws that state.

Ren'Py calls an action selected when its effect is already in place; the
player sees it only through selected_* style properties, an ImageButton's
selected image, a [prefix_] image with a selected variant or an ATL
`on selected_*` handler. Roadwarden's opening (Nov 7 2026 probe): two buttons
whose actions show their own, shown screen were both engine-selected, drawn
identically, and both read "(selected)". The rule reads what the game
declared, through the style chain and Ren'Py's own prefix tables (built
values are copied per prefix and never compare equal). Real engines: tools/probe_selection_native.py.
"""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions

STATES = ("idle_", "hover_", "insensitive_", "activate_",
          "selected_idle_", "selected_hover_", "selected_insensitive_", "selected_activate_")
PRIORITY = dict({"": 0, "selected_": 2}, **{state: (3 if state.startswith("selected_") else 1) for state in STATES})
ALTS = {"": list(STATES), "selected_": [s for s in STATES if s.startswith("selected_")]}
ALTS.update({state: [state] + (["selected_" + state] if not state.startswith("selected_") else []) for state in STATES})

HELPERS = ('_vnf_button_is_selected', '_vnf_selection_drawn', '_vnf_style_selection_differs',
           '_vnf_selection_values_differ', '_vnf_prefix_image_name', '_vnf_prefix_resolution',
           '_vnf_drawn_selected_prefix', '_vnf_atl_handler_maps', '_vnf_engine_role_state', '_vnf_selection_atl_maps', '_vnf_atl_draws_selection',
           '_vnf_atl_reacts_to_selection')


def Style(*properties, name=None, parent=None, prefix="selected_idle_"):
    return NS(name=name, parent=parent, properties=list(properties), prefix=prefix)


class Image:
    def __init__(self, name):
        self.name = name


class Text(NS):
    pass


class Transform(NS):
    pass


class Container(NS):
    pass


class Button(NS):
    pass


TEXT_NAMES = ["color", "selected_color", "outlines", "size"]
POSITION_NAMES = ["xoffset", "yoffset", "xpos", "pos"]
EXPANSION = {"padding": ["left_padding", "right_padding"], "left_padding": ["left_padding"],
             "right_padding": ["right_padding"]}


def namespace(images=None, styles=None, version=(8, 5, 2), passed=("idle", "selected_idle")):
    def dynamic_image(name, scope=None, prefix=None):
        return NS(filename=(images or {}).get((name if isinstance(name, str) else tuple(name), prefix), name))
    renpy = NS(easy=NS(dynamic_image=dynamic_image),
               styledata=NS(stylesets=NS(prefix_priority=PRIORITY, prefix_alts=ALTS, all_properties=EXPANSION)),
               style=NS(get_full_style=lambda name: (styles or {}).get(name)), version_tuple=version,
               display=NS(behavior=NS(Button=Button), transform=NS(Transform=Transform),
                          layout=NS(Container=Container)),
               config=NS(containers_pass_transform_events=set(passed)),
               text=NS(text=NS(Text=Text)),
               sl2=NS(slproperties=NS(text_property_names=TEXT_NAMES, position_property_names=POSITION_NAMES)))
    ns = load_shim_functions(*HELPERS, namespace={'renpy': renpy})
    ns['_vnf_displayable_children'] = lambda node: list(getattr(node, 'children', ()))
    ns['_vnf_runtime'] = NS()
    return ns


def button(style, *children, selected=True, sensitive=True):
    return NS(style=style, children=list(children), action=[NS()],
              is_selected=lambda: selected, is_sensitive=lambda: sensitive)


def label(*properties, name=None, parent=None):
    return Text(style=Style(*properties, name=name, parent=parent), children=[])


def on(**blocks):
    return NS(statements=[NS(handlers=blocks)])


def test_an_engine_selected_button_drawn_like_its_peers_is_not_selected():
    ns = namespace()
    text = label({"color": "#816271", "hover_color": "#f6d6bd"})
    assert ns['_vnf_button_is_selected'](button(Style({"xpadding": 0}), text)) is False


@pytest.mark.parametrize("button_props,label_props", [
    ({}, {"color": "#816271", "selected_color": "#ffffff"}),
    ({"background": "plain", "selected_background": "highlight"}, {}),
    ({"yoffset": 0, "selected_yoffset": -8}, {}),
    ({"left_padding": 0, "selected_left_padding": 30}, {}),
])
def test_a_selected_state_the_game_draws_is_reported(button_props, label_props):
    ns = namespace()
    assert ns['_vnf_button_is_selected'](button(Style(button_props), label(label_props))) is True


def test_a_selected_look_declared_on_a_parent_style_counts():
    parent = Style({"color": "#816271", "selected_color": "#ffffff"}, name=("tab_text",))
    ns = namespace(styles={("tab_text",): parent})
    assert ns['_vnf_button_is_selected'](button(Style({}), label({}, parent=("tab_text",)))) is True


def test_a_hover_only_variant_is_not_drawn_while_idle():
    ns = namespace()
    text = label({"color": "#816271", "selected_hover_color": "#ffffff"})
    assert ns['_vnf_button_is_selected'](button(Style({}), text)) is False
    hovered = button(Style({}, prefix="selected_hover_"), text)
    assert ns['_vnf_button_is_selected'](hovered) is True


@pytest.mark.parametrize("wrap", [lambda name: name, Image, lambda name: NS(image=Image(name)),
                                  lambda name: NS(image=Image([name]))])
@pytest.mark.parametrize("variant", [True, False])
def test_prefix_images_resolve_per_state_also_inside_a_frame(wrap, variant):
    name = "gui/button/[prefix_]background.png"
    files = {(name, "idle_"): "background.png",
             (name, "selected_idle_"): "selected_background.png" if variant else "background.png"}
    files.update({((name,), prefix): value for (_, prefix), value in list(files.items())})
    ns = namespace(images=files)
    assert ns['_vnf_button_is_selected'](button(Style({"background": wrap(name)}))) is variant


def test_one_declared_transform_background_is_not_a_selected_look():
    # The engine copies duplicatable displayables per prefix; the declared
    # value is one object for every state.
    ns = namespace()
    assert ns['_vnf_button_is_selected'](button(Style({"background": NS(kind="Transform")}))) is False


@pytest.mark.parametrize("selected_image,drawn", [("on.png", True), ("off.png", False)])
def test_an_image_button_compares_its_state_images(selected_image, drawn):
    ns = namespace()
    widget = button(Style({}))
    widget.state_children = {"idle_": "off.png", "selected_idle_": selected_image}
    assert ns['_vnf_button_is_selected'](widget) is drawn


def test_a_stale_unselected_prefix_does_not_veto_the_live_selection():
    # The interact callback scrapes before per_interact
    # refreshes style.prefix; a just-selected tab still carries idle_.
    ns = namespace()
    text = label({"selected_color": "#ffffff"})
    for prefix in ("idle_", "hover_"):
        assert ns['_vnf_button_is_selected'](button(Style({}, prefix=prefix), text)) is True


@pytest.mark.parametrize("version,drawn", [((7, 5, 2), False), ((8, 0, 3), False), ((8, 5, 2), True),
                                           ((6, 99, 12), True), ((7, 7, 2), True), ((8, 1, 3), True)])
def test_an_insensitive_selected_button_follows_the_engine_version(version, drawn):
    # 7.0-7.5 and 8.0 draw insensitive_ (unselected); 7.6/8.1 added
    # selected_insensitive_.
    ns = namespace(version=version)
    text = label({"selected_color": "#ffffff"})
    insensitive = button(Style({}, prefix="insensitive_"), text, sensitive=False)
    assert ns['_vnf_button_is_selected'](insensitive) is drawn


def test_a_later_style_dict_wins_over_an_earlier_selected_property():
    # The engine ranks by dict order first.
    ns = namespace()
    recoloured = label({"idle_color": "#816271", "selected_color": "#ffffff"}, {"color": "#cccccc"})
    assert ns['_vnf_button_is_selected'](button(Style({}), recoloured)) is False
    overridden = label({"selected_idle_color": "#888888", "color": "#888888"}, {"selected_color": "#ffffff"})
    assert ns['_vnf_button_is_selected'](button(Style({}), overridden)) is True


def test_engine_unselected_stays_unselected_even_when_styled():
    ns = namespace()
    assert ns['_vnf_button_is_selected'](button(Style({"selected_color": "#fff"}), selected=False)) is False


def test_unknown_or_truncated_evidence_keeps_the_engine_answer():
    ns = namespace()
    assert ns['_vnf_button_is_selected'](button(NS(prefix="selected_idle_"))) is True
    deep = button(Style({}), *[label({}) for _ in range(40)])
    assert ns['_vnf_button_is_selected'](deep) is True


@pytest.mark.parametrize("names,drawn", [({"idle", "selected_idle"}, True), ({"idle", "hover", "selected_hover"}, False),
                                         ({"idle"}, False)])
def test_an_enclosing_atl_counts_only_when_its_handlers_differ(names, drawn):
    # ATL falls back selected_idle -> idle.
    ns = namespace()
    maps = [{name: NS(statements=[]) for name in names}]
    assert ns['_vnf_button_is_selected'](button(Style({})), selection_atl=maps) is drawn


def test_a_shared_on_block_is_not_a_selected_look():
    # `on idle, selected_idle:` runs one block.
    ns = namespace()
    shared = NS(statements=[], loc=("game.rpy", 10))
    widget = button(Style({}))
    assert ns['_vnf_button_is_selected'](widget, selection_atl=[{"idle": shared, "selected_idle": shared}]) is False
    copy = NS(statements=[], loc=("game.rpy", 10))  # A compiled copy of the same block.
    assert ns['_vnf_button_is_selected'](widget, selection_atl=[{"idle": shared, "selected_idle": copy}]) is False


def test_an_atl_on_the_button_child_counts():
    # Button sends its role events to the child too.
    ns = namespace()
    child = Transform(atl=on(idle=NS(statements=[]), selected_idle=NS(statements=[])), style=Style({}), children=[])
    widget = button(Style({}), child)
    widget.child = child
    assert ns['_vnf_button_is_selected'](widget) is True


@pytest.mark.parametrize("passed,drawn", [(("idle", "selected_idle"), True), ((), False)])
def test_an_atl_inside_a_container_counts_where_the_engine_passes_events(passed, drawn):
    # 7.7/8.2+ containers pass role events on.
    ns = namespace(passed=passed)
    animated = Transform(atl=on(idle=NS(statements=[]), selected_idle=NS(statements=[])), children=[])
    box = Container(children=[animated, label({})], style=Style({}))
    widget = button(Style({}), box)
    widget.child = box
    assert ns['_vnf_button_is_selected'](widget) is drawn


def test_a_button_without_an_action_is_never_selected():
    # per_interact gives an action-less button role ''.
    ns = namespace()
    widget = button(Style({}), label({"selected_color": "#fff"}))
    widget.action = None
    widget.clicked = None
    assert ns['_vnf_button_is_selected'](widget) is False


def test_a_text_property_on_a_button_style_is_not_drawn():
    # A Button never draws its own style's color.
    ns = namespace()
    assert ns['_vnf_button_is_selected'](button(Style({"selected_color": "#fff"}), label({}))) is False
    assert ns['_vnf_button_is_selected'](button(Style({}), label({"selected_color": "#fff"}))) is True


def test_a_composite_property_is_compared_per_slot():
    # Padding sets left_padding too.
    parent = Style({"left_padding": 20}, name=("base",))
    ns = namespace(styles={("base",): parent})
    widget = button(Style({"padding": (5, 5), "selected_left_padding": 20}, parent=("base",)))
    assert ns['_vnf_button_is_selected'](widget) is True


def test_a_replaced_named_style_of_the_same_length_is_read_again():
    # Style.take replaces the property dicts.
    named = Style({"color": "#888"}, name=("tab_text",))
    ns = namespace(styles={("tab_text",): named})
    text = Text(style=named, children=[])
    assert ns['_vnf_button_is_selected'](button(Style({}), text)) is False
    named.properties = [{"color": "#888", "selected_color": "#fff"}]
    assert ns['_vnf_button_is_selected'](button(Style({}), text)) is True


def test_a_hovered_selected_button_also_reads_its_at_rest_look():
    # The marker must not depend on the OS cursor.
    ns = namespace()
    text = label({"selected_idle_color": "#fff", "hover_color": "#fff", "selected_hover_color": "#fff"})
    assert ns['_vnf_button_is_selected'](button(Style({}, prefix="selected_hover_"), text)) is True


def test_atl_reaction_detection():
    ns = namespace()
    reacts = NS(atl=on(idle=NS(statements=[]), selected_idle=NS(statements=[])))
    quiet = NS(atl=on(idle=NS(statements=[]), hover=NS(statements=[])))
    assert ns['_vnf_atl_reacts_to_selection'](reacts) is True
    assert ns['_vnf_atl_reacts_to_selection'](quiet) is False
    assert ns['_vnf_atl_reacts_to_selection'](NS()) is False
