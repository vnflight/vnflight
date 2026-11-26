"""A button holding a text field never publishes the field's text through speech.

Text._tts joins self.text and ignores mask (Input inherits it), so the SDK
Button speech of `button: input value v mask "*"` carries the typed password.
"""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


class Displayable(object):
    style = NS(alt=None)


class Text(Displayable):
    def __init__(self, text, mask=None):
        self.text, self.mask = text, mask


class Input(Text):
    pass


class Button(Displayable):
    def __init__(self, *children):
        self.children = list(children)
        self.action = None

    def _tts_all(self):
        return ": ".join(child.text for child in self.children if isinstance(child, Text))


@pytest.fixture
def shim():
    renpy = NS(display=NS(behavior=NS(Input=Input, Button=None, alt=lambda action: None)),
               text=NS(text=NS(Text=Text)))
    ns = load_shim_functions(
        "_vnf_is_list", "_vnf_is_sequence", "_vnf_is_displayable", "_vnf_displayable_children",
        "_vnf_holds_text_input", "_vnf_author_text", namespace=dict(
        renpy=renpy, basestring=str, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
        _VNF_CONTROL_EXCEPTIONS=(KeyboardInterrupt,), _vnf_plain_text=lambda text, **kw: text,
        _vnf_author_text_string=lambda value, label="": value or None))
    ns["renpy"] = renpy
    ns["_vnf_plain_text"] = lambda text, **kw: text
    # The fixture loader installs SDK-like Window types; these plain test
    # widgets keep their children in `children`, as Fixed/Button do.
    renpy.display.layout = NS(Window=type("NotAWindow", (), {}))
    return ns


def test_masked_field_text_is_not_published_as_description(shim):
    button = Button(Text("Password:"), Input("hunter2", mask="*"))
    assert shim["_vnf_holds_text_input"](button)
    assert "hunter2" not in repr(shim["_vnf_author_text"](button, None, "Password:"))


def test_unmasked_field_text_is_not_published_either(shim):
    button = Button(Input("my notes"))
    assert shim["_vnf_author_text"](button, None, "") == {}


def test_masked_plain_text_counts_as_a_field(shim):
    assert shim["_vnf_holds_text_input"](Button(Text("1234", mask="*")))


def test_ordinary_button_speech_is_still_published(shim):
    button = Button(Text("Open"), Text("the door"))
    assert not shim["_vnf_holds_text_input"](button)
    assert shim["_vnf_author_text"](button, None, "Open")["description"] == "Open: the door"


def test_multiline_newline_bypasses_allow_and_exclude():
    ns = load_shim_functions("_vnf_constrain_input_text")
    constrain = ns["_vnf_constrain_input_text"]
    widget = dict(allow="abcd", exclude=None, length=None, multiline=True)
    assert constrain("ab\ncd", widget) == "ab\ncd"
    assert constrain("ab\ncd", dict(widget, allow=None, exclude="\n")) == "ab\ncd"
    assert constrain("ab\ncd", dict(widget, multiline=False)) == "abcd"


def test_multiline_length_counts_newlines_but_never_drops_them():
    constrain = load_shim_functions("_vnf_constrain_input_text")["_vnf_constrain_input_text"]
    widget = dict(allow=None, exclude=None, length=5, multiline=True)
    assert constrain("abcde\n", widget) == "abcde\n"       # Enter past the limit is kept
    assert constrain("ab\ncdef", widget) == "ab\ncd"        # the newline counts toward length
    assert constrain("abcdefg", dict(widget, multiline=False)) == "abcde"


class SpeechButton(Button):
    """Native Window.visit() also yields the original children behind a
    style.child replacement (8.5.2 layout.py Window.visit), and
    Displayable._tts_common speaks every visited child."""

    def __init__(self, drawn, original):
        Button.__init__(self, drawn)
        self.original = original

    def visit(self):
        return [self.children[0], self.original]

    def _tts_all(self):
        return ": ".join(child.text for child in self.visit() if isinstance(child, Text))


def test_style_child_replacement_cannot_hide_a_masked_field(shim):
    button = SpeechButton(Text("Click to edit"), Input("FAKE_PRIVATE_VALUE", mask="*"))
    assert shim["_vnf_holds_text_input"](button)
    assert "FAKE_PRIVATE_VALUE" not in repr(shim["_vnf_author_text"](button, None, "Click to edit"))


def test_exhausted_or_failed_scan_suppresses_speech(shim):
    wide = Button(*([Text("x")] * 300 + [Input("FAKE_PRIVATE_VALUE", mask="*")]))
    wide.children = [Text("x %d" % i) for i in range(300)] + [Input("FAKE_PRIVATE_VALUE", mask="*")]
    assert shim["_vnf_holds_text_input"](wide)

    class Broken(Displayable):
        def visit(self):
            raise RuntimeError("custom displayable")
    assert shim["_vnf_holds_text_input"](Button(Text("Open"), Broken()))
