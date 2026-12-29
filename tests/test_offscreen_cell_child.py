"""An off-screen vpgrid cell must publish its current child, not the last drawn one.

Window.current_child is refreshed only on render. A screen-language button
reused with new content while scrolled out of view kept its old child, so the
agent saw the old label and the act-time check compared the same stale facts:
acting on "Shield" sold the Potion. Real shim walker and label code on an
engine model of 8.5.2 layout.py / viewport.py / sl2 reuse (same in 7.4.11-8.2.3).
"""
import io, os, textwrap
from test_shim_static import SHIM as _SHIM_PATH
SHIM = str(_SHIM_PATH)
LINES = io.open(SHIM, encoding="utf-8").read().split("\n")


def load(ns, name):
    s = [i for i, l in enumerate(LINES) if l.startswith("    def %s(" % name)][0]
    e = s + 1
    while e < len(LINES) and (not LINES[e].strip() or LINES[e].startswith("        ")):
        e += 1
    exec(compile("\n" * s + textwrap.dedent("\n".join(LINES[s:e])), SHIM, "exec"), ns)


class NS(object):
    def __init__(self, **kw):
        self.__dict__.update(kw)


class Displayable(object):
    _location = None


class Container(Displayable):
    child = None

    def __init__(self):
        self.children = []

    def add(self, d):                      # layout.py:197-210
        self.children.append(d)
        self.child = d

    def _clear(self):                      # layout.py:214-218
        self.child = None
        self.children = []


class Window(Container):
    current_child = None

    def __init__(self, child=None):
        Container.__init__(self)
        self.style = NS(child=None, alt=None)
        if child is not None:
            self.add(child)

    def get_child(self):                   # layout.py:1360
        return self.style.child or self.child

    def render(self):                      # layout.py:1418-1441 (state part)
        child = self.get_child()
        if child is not self.current_child:
            self.current_child = child


class Button(Window):
    def __init__(self, child, action):
        Window.__init__(self, child)
        self.action = action
        self.clicked = action


class Text(Displayable):
    def __init__(self, s):
        self.text = [s]
        self.start = None


class VPGrid(Container):
    def render(self, first_visible, last_visible):   # only visible cells render
        for i, c in enumerate(self.children):
            if first_visible <= i <= last_visible:
                c.render()


class Function(object):                    # FieldEquality on (callable, args)
    def __init__(self, f, *args):
        self.callable, self.args = f, args

    def __eq__(self, o):
        return type(o) is Function and (self.callable, self.args) == (o.callable, o.args)

    def __call__(self):
        return self.callable(*self.args)


bought = []
inventory = ["Bread", "Rope", "Torch", "Sword", "Shield", "Potion"]


def buy(i):
    bought.append(inventory[i])


renpy = NS(display=NS(layout=NS(Window=Window), behavior=NS(Button=Button, ImageButton=type("IB", (Button,), {}),
                                                            Input=type("In", (Text,), {}), DismissBehavior=None),
                      transform=NS(Transform=type("T", (Container,), {})),
                      transition=NS(Transition=None)),
           text=NS(text=NS(Text=Text, Input=type("In2", (Text,), {}))))
ns = dict(renpy=renpy, basestring=str, unicode=str,
          vnf_player=NS(debug=False, infer_control_labels=False),
          _VNF_CONTROL_EXCEPTIONS=(KeyboardInterrupt,),
          _vnf_author_group=lambda d: None, _vnf_discover_input_widget=lambda *a: None,
          _vnf_author_text=lambda *a, **k: {}, _vnf_button_is_sensitive=lambda w, a: True,
          _vnf_button_is_selected=lambda w, **kwargs: False, _vnf_action_metadata_detail=lambda a, n: None,
          _vnf_text=lambda v, default=u"": u"%s" % (v,), _vnf_plain_text=lambda s, **k: s,
          _vnf_substitute=lambda s: s, _vnf_rendered_text_tokens=lambda d: None,
          _vnf_is_sequence=lambda v: isinstance(v, (list, tuple)),
          _vnf_is_mapping=lambda v: isinstance(v, dict),
          # No exact SDK action classes: Function(buy, i) is not a return.
          _VNF_NATIVE_DICT_TYPE=dict, _vnf_runtime=NS(action_binding_types={}), _vnf_bi_id=id, _vnf_bi_type=type, _vnf_bi_any=any)
for name in ("_vnf_displayable_children", "_vnf_is_displayable", "_vnf_screen_depth_exceeded", "_vnf_walk_screen",
             "_vnf_button_subtree", "_vnf_button_label", "_vnf_is_action_widget",
             "_vnf_visual_input_masked", "_vnf_masked_form", "_vnf_action_descriptions", "_vnf_describe_screen_buttons",
             "_vnf_choice_action_parts", "_vnf_control_flow_end", "_vnf_choice_action_facts", "_vnf_button_idle_image"):
    load(ns, name)

# Screen: vpgrid cols 1: for i, it in enumerate(inventory): button action Function(buy, i): text it
grid = VPGrid()
for i, item in enumerate(inventory):
    grid.add(Button(Text(item), Function(buy, i)))

# Player/agent scrolled to the bottom once (cells 3-5 drawn), then back to the top.
grid.render(3, 5)
grid.render(0, 2)

# The player sells "Bread": inventory shifts; SL reuses each Button (equal
# action keywords) and replaces only its Text child.
inventory.pop(0)
for i, b in enumerate(list(grid.children)):
    if i < len(inventory):
        b._clear(); b.add(Text(inventory[i]))
grid.children.pop()                         # last row removed
grid.render(0, 2)                           # only visible cells draw again


def scrape():
    data = {"texts": [], "choices": [], "value_map": {}, "buttons": []}
    ns["_vnf_walk_screen"](grid, data)
    return [b["label"] for b in data["buttons"]]




def test_offscreen_reused_cell_publishes_current_label_and_binds_its_action():
    labels = scrape()
    assert labels == inventory
    row = labels.index("Shield")
    widget = grid.children[row]
    assert ns["_vnf_button_label"](widget, widget.action, "Button") == "Shield"
    del bought[:]
    widget.action()
    assert bought == ["Shield"]
