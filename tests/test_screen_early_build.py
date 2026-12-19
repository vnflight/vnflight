"""A screen the shim builds early fails as the game's own error, not on the ui stack."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import SHIM, load_shim_functions


class ControlFlow(BaseException):
    pass


def early_build(failure):
    ui = NS(stack=['transient'], at_stack=[], imagemap_stack=[])
    ns = load_shim_functions('_vnf_build_screen_early', namespace=dict(
        _VNF_CONTROL_EXCEPTIONS=(ControlFlow,), _vnf_is_sequence=lambda value: isinstance(value, list)))
    ns['renpy'].ui = ui

    class Screen:
        child = None

        def update(self):
            # Ren'Py 6.99: the screen function opens containers, then raises.
            ui.stack.extend(['fixed', 'vbox'])
            ui.at_stack.append('at')
            raise failure
    return ns, ui, Screen()


def test_a_screen_that_fails_to_build_leaves_the_ui_stacks_as_they_were():
    # On 6.99 the next interaction died with "ui.interact called with
    # non-empty widget/layer stack" instead of the game's NameError.
    ns, ui, screen = early_build(NameError("name 'missing' is not defined"))
    ns['_vnf_build_screen_early'](screen)
    assert ui.stack == ['transient'] and ui.at_stack == [] and ui.imagemap_stack == []


def test_a_native_jump_from_the_build_still_propagates():
    ns, ui, screen = early_build(ControlFlow())
    with pytest.raises(ControlFlow):
        ns['_vnf_build_screen_early'](screen)


def test_every_early_screen_build_goes_through_the_helper():
    source = SHIM.read_text(encoding='utf-8')
    assert source.count('root.update()') == 1 and 'scr.update()' not in source
