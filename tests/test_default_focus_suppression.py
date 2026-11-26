"""The suppression setting reaches each SDK's actual before_interact rule."""
import ast
import operator
import sys
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from engine_inventory import sdk_fact


@pytest.mark.parametrize("version", ["7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2"])
@pytest.mark.parametrize("suppress", [False, True])
@pytest.mark.parametrize("game_error", [False, True])
def test_native_focus_suppression_and_original_state_restoration(version, suppress, game_error, monkeypatch):
    function = ast.parse(sdk_fact(version, 'display/focus.py:before_interact')).body[0]
    supports_max_default = sdk_fact(version, 'display/focus.py:has_old_max_default')
    observed, selected = [], [None]
    class Button:
        default = 1
        full_focus_name = None
        def focus(self, **kwargs):
            observed.append("focus")
            if game_error:
                raise ValueError("game focus error")
        def unfocus(self, **kwargs):
            observed.append("unfocus")
            if game_error:
                raise ValueError("game focus error")
    button = Button()
    iface = NS(start_interact=True, last_event=None)
    uses_input_clock = any(isinstance(node, ast.Attribute) and
                           node.attr == "input_event_time" for node in ast.walk(function))
    if uses_input_clock:
        iface.input_event_time = 1
        iface.mouse_event_time = 0
    pygame = NS(MOUSEMOTION=1, MOUSEBUTTONDOWN=2, MOUSEBUTTONUP=3)
    monkeypatch.setitem(sys.modules, "pygame_sdl2", pygame)
    screen = NS(_current_screen=None, push_current_screen=lambda value: None,
                pop_current_screen=lambda: None)
    focus = NS()
    if supports_max_default:
        focus.old_max_default = 0
    renpy = NS(display=NS(interface=iface, screen=screen, focus=focus,
                         layout=NS(IgnoreLayers=type("IgnoreLayers", (Exception,), {}))),
               config=NS(always_unfocus=False), exports=NS(get_displayable=lambda **kw: None))
    namespace = dict(renpy=renpy, operator=operator, pygame=pygame, grab=None, new_grab=None,
                     override=None, replaced_by={}, old_max_default=0,
                     old_max_default_focus_name=None, screen_of_focused=None, argument=None)
    def set_focused(widget, argument, owner):
        selected[0] = widget
        namespace["screen_of_focused"] = owner
        namespace["argument"] = argument
    namespace.update(get_focused=lambda: selected[0], set_focused=set_focused, set_grab=lambda value: None)
    focus.set_focused = set_focused
    exec(compile(ast.Module(body=[function], type_ignores=[]), 'SDK ' + version, "exec"), namespace)
    ns = load_shim_functions("_vnf_patched_before_interact", "_vnf_suppressing_before_interact", namespace={
        "renpy": renpy, "vnf_player": NS(enabled=True, suppress_default_focus=suppress),
        "_vnf_original_before_interact": namespace["before_interact"],
        "_vnf_keep_native_hover_after_restart": lambda: None})
    roots = [NS(find_focusable=lambda callback, name: callback(button, "owned-button"))]
    if game_error:
        with pytest.raises(ValueError, match="game focus error"):
            ns["_vnf_patched_before_interact"](roots)
    else:
        ns["_vnf_patched_before_interact"](roots)
    assert observed == (["unfocus"] if suppress else ["focus"])
    assert selected[0] is (None if suppress else button)
    assert iface.start_interact and iface.last_event is None
    if uses_input_clock:
        assert iface.mouse_event_time == 0
