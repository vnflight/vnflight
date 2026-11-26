"""Use native child selection and explicit SDK inheritance, not name guesses."""
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_visible_action_scrape import Container, Return, Text, scrape, shim


class Window(Container):
    current_child = None


class Button(Window):
    def __init__(self, text, action=None):
        super().__init__(Text(text))
        self.action = action
    def is_sensitive(self):
        return True


class ImageButton(Button):
    pass


class Input(Text):
    pass


def model():
    ns = shim()
    ns["renpy"].display.layout = NS(Window=Window)
    ns["renpy"].display.behavior.Button = Button
    ns["renpy"].display.behavior.ImageButton = ImageButton
    ns["renpy"].display.behavior.Input = Input
    ns["renpy"].text.text = NS(Text=Text)
    return ns


def sdk_method(version, key, method):
    namespace = {}
    exec(compile(sdk_fact(version, key), 'SDK ' + version, "exec"), namespace)
    return namespace[method]


@pytest.mark.parametrize("version", ["6.99.4", "7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2"])
@pytest.mark.parametrize("kind", ["window", "button", "image"])
def test_observation_follows_the_child_selected_by_the_sdk(version, kind):
    ns = model()
    selected = Text("Visible replacement")
    selected._duplicatable = False
    effects = []
    selected.per_interact = lambda: effects.append("native per_interact")
    node = Window(Text("Concealed original")) if kind == "window" else (
        ImageButton("Concealed original", Return(1)) if kind == "image" else
        Button("Concealed original", Return(1)))
    node.style = NS(child=selected if kind != "image" else None, prefix="idle_", alt=None)
    if kind == "image":
        node.state_children = {"idle_": selected}
        choose = sdk_method(version, 'display/behavior.py:ImageButton.get_child', "get_child")
        if version != "6.99.4":
            node.imagebutton_child = node.imagebutton_raw_child = None
    else:
        choose = sdk_method(version, 'display/layout.py:Window.get_child', "get_child")
    # Execute the actual native render selection, including its cache assignment
    # where present. SDK 6.99 does not assign a current_child at all.
    node.get_child = lambda: choose(node)
    render_scope = {"self": node}
    exec(sdk_fact(version, 'display/layout.py:Window.select_child'), {}, render_scope)
    assert render_scope["child"] is selected
    assert ("current_child" in vars(node)) == (version != "6.99.4")
    # Discovery must not call a selector again: modern ImageButton.get_child
    # can invoke a game's per_interact.
    node.get_child = lambda: pytest.fail("observation executed a selector")
    before = list(effects)
    data = scrape(ns, node)
    observed = data["texts"] if kind == "window" else [row["label"] for row in data["buttons"]]
    assert observed == ["Visible replacement"]
    assert effects == before
    if kind != "window":
        native = []
        ns["_vnf_collect_button_actions"](node, native, "panel")
        assert [row[2] for row in native] == observed


def test_undrawn_window_never_falls_back_to_its_concealed_original():
    ns = model()
    visible = Text("Visible")
    node = Window(Text("Concealed"))
    node.style = NS(child=visible)
    assert scrape(ns, node)["texts"] == ["Visible"]
    node.current_child = Text("Last drawn")
    node.style.child = Text("Not drawn yet")
    # The render cache is stale once the child changes before the next
    # render (an off-screen vpgrid cell): read what get_child() gives.
    assert scrape(ns, node)["texts"] == ["Not drawn yet"]
    node.current_child = node.style.child
    assert scrape(ns, node)["texts"] == ["Not drawn yet"]


def test_widget_inheritance_and_rendered_labels_agree_in_discovery_and_execution():
    ns = model()
    class TextButton(Button):
        pass
    class CustomControl(Button):
        pass
    class ButtonRow(Container):
        pass
    class HotspotLayer(Container):
        pass
    # This object has the tempting name and an action, but no native ancestry.
    PretendButton = type("Button", (Container,), {})
    pretend = PretendButton(Text("Decoration"))
    pretend.action = Return("must not execute")
    root = ButtonRow(HotspotLayer(TextButton("One", Return(1))),
        CustomControl("Two", Return(2)), pretend)
    data = scrape(ns, root)
    actions = []
    ns["_vnf_collect_button_actions"](root, actions, "panel")
    assert [row["label"] for row in data["buttons"]] == ["One", "Two"]
    assert [row[2] for row in actions] == ["One", "Two"]
    assert data["texts"] == ["Decoration"]


def test_native_input_is_not_scraped_as_text_despite_its_text_inheritance():
    ns = model()
    class RenamedInput(Input):
        pass
    field = RenamedInput("masked value must not leak")
    field.password = "*"
    data = scrape(ns, Container(field))
    assert data["texts"] == []
    assert data["_input_widget"] is field
