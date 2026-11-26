"""The observation pause shows its target in the game's native hover style.

Style only: the shim never focuses the target or runs its hover code, and the
yellow outline follows the `selection_outline` setting.
"""
from types import SimpleNamespace as NS

import pytest

from test_passive_click_highlight import fixture
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python


class Button:
    """Ren'Py's Button contract: per_interact sets role + idle_, focus runs hover code."""
    def __init__(self, role='', calls=None):
        self.role = role
        self.style = NS(prefix=role + 'idle_')
        self.calls = calls if calls is not None else []
        self.hovered = lambda: self.calls.append('hovered')

    def set_style_prefix(self, prefix, root):
        if root:
            self.style.prefix = prefix

    def focus(self, default=False):  # What change_focus would run.
        self.calls.append('hovered')

    def per_interact(self):
        self.style.prefix = self.role + 'idle_'


class Child:
    """An SDK child (Text/Image) the prefix propagates to."""
    def __init__(self, calls):
        self.calls = calls
        self.style = NS(prefix='idle_')

    def set_style_prefix(self, prefix, root):
        self.style.prefix = prefix


def hover_fixture(role='', mode=None, focused=None):
    f = fixture()
    calls = []
    widget = Button(role, calls)
    f.focus.widget = widget
    f.runtime._vnf_button_observation_target = (widget, object(), 'Use Sword', 'panel', None, 'owned')
    f.ns['renpy'].display.behavior = NS(Button=Button)
    # The SDK functions the shim captured at init, by identity.
    f.runtime.style_prefix_methods = {
        id(Button.set_style_prefix): Button.set_style_prefix, id(Child.set_style_prefix): Child.set_style_prefix}
    f.ns['renpy'].display.focus.get_focused = lambda: focused
    if mode is not None:
        f.ns['vnf_player'].selection_outline = mode
    return f, widget


def frame(f):
    return f.ns['_vnf_button_outline_frame'](0, 0)


@pytest.mark.parametrize('role', ['', 'selected_'])
def test_hover_applied_each_frame_then_restored_to_role_idle(role):
    f, widget = hover_fixture(role)
    shown, delay = frame(f)
    assert widget.style.prefix == role + 'hover_'
    assert shown.children == [] and delay == .05  # fallback: no outline needed
    widget.per_interact()  # A restarted interaction resets the button.
    frame(f)
    assert widget.style.prefix == role + 'hover_'
    f.runtime._vnf_button_observation_target = None
    shown, delay = frame(f)  # The trailing frame the last active one scheduled.
    assert widget.style.prefix == role + 'idle_'
    assert shown.children == [] and delay is None
    assert widget.calls == []  # No hovered action, no focus.


def test_restore_leaves_ren_py_hover_on_the_really_focused_target():
    f, widget = hover_fixture()
    frame(f)
    f.ns['renpy'].display.focus.get_focused = lambda: widget
    f.runtime._vnf_button_observation_target = None
    frame(f)
    assert widget.style.prefix == 'hover_'


def test_replaced_target_restores_the_previous_widget():
    f, first = hover_fixture()
    frame(f)
    second = Button('', first.calls)
    f.focus.widget = second
    f.runtime._vnf_button_observation_target = (second,)
    frame(f)
    assert (first.style.prefix, second.style.prefix) == ('idle_', 'hover_')


@pytest.mark.parametrize('retire', ['disabled', 'client_closed'])
def test_disabled_or_closed_shim_restores(retire):
    f, widget = hover_fixture()
    frame(f)
    if retire == 'disabled':
        f.ns['vnf_player'].enabled = False
    else:
        f.ns['_vnf_client']._closed = True
    frame(f)
    assert widget.style.prefix == 'idle_'


def test_non_button_and_insensitive_or_custom_prefix_fall_back_to_outline():
    f, widget = hover_fixture()
    other = object()
    f.focus.widget = other
    f.runtime._vnf_button_observation_target = (other,)
    assert len(frame(f)[0].children) == 4
    for prefix in ('insensitive_', 'custom_'):
        f, widget = hover_fixture()
        widget.style.prefix = prefix
        assert len(frame(f)[0].children) == 4
        assert widget.style.prefix == prefix


@pytest.mark.parametrize('mode, button, outlined', [
    ('fallback', True, False), ('fallback', False, True),
    ('always', True, True), ('always', False, True),
    ('off', True, False), ('off', False, False)])
def test_selection_outline_values(mode, button, outlined):
    f, widget = hover_fixture(mode=mode)
    if not button:
        other = object()
        f.focus.widget = other
        f.runtime._vnf_button_observation_target = (other,)
    shown, _ = frame(f)
    assert bool(shown.children) is outlined
    assert widget.style.prefix == ('hover_' if button else 'idle_')


def test_fallback_outlines_while_another_control_holds_real_hover():
    real = Button()
    f, widget = hover_fixture(focused=real)
    assert len(frame(f)[0].children) == 4
    assert widget.style.prefix == 'hover_' and real.calls == [] and widget.calls == []


def test_choice_target_uses_the_same_native_hover():
    f, widget = hover_fixture()
    f.runtime._vnf_button_observation_target = None
    f.runtime.choice_outline_widget = widget
    frame(f)
    assert widget.style.prefix == 'hover_'
    f.runtime.choice_outline_widget = None
    frame(f)
    assert widget.style.prefix == 'idle_' and widget.calls == []


def test_setting_schema_and_default_are_python2_plain_strings():
    tree = parse_shim_python()
    ns = exec_shim_nodes([function_node(tree, '_vnf_setting_schema')], {})
    assert ns['_vnf_setting_schema']()['selection_outline'] == (
        'enum', ('fallback', 'always', 'off'), None, True)
    from vnflight.setting_types import SETTING_TYPES
    assert SETTING_TYPES['selection_outline'] == 'enum'
    source = parse_shim_python()
    assert 'self.selection_outline = "fallback"' in __import__('ast').unparse(source).replace("'", '"')


def test_game_button_subclass_override_is_never_called_and_keeps_the_outline():
    """The preview must not dispatch to game code."""
    changes = []

    class GameButton(Button):
        def set_style_prefix(self, prefix, root):
            changes.append(prefix)
            super().set_style_prefix(prefix, root)

    f, _ = hover_fixture()
    widget = GameButton()
    f.focus.widget = widget
    f.runtime._vnf_button_observation_target = (widget,)
    assert len(frame(f)[0].children) == 4
    frame(f)
    f.runtime._vnf_button_observation_target = None
    frame(f)
    assert changes == [] and widget.style.prefix == 'idle_'


def test_instance_level_override_is_untrusted():
    f, widget = hover_fixture()
    widget.set_style_prefix = lambda prefix, root: widget.calls.append(prefix)
    assert len(frame(f)[0].children) == 4
    assert widget.calls == [] and widget.style.prefix == 'idle_'


@pytest.mark.parametrize('nesting', ['child', 'children', 'grandchild'])
def test_child_override_reached_by_propagation_keeps_the_outline(nesting):
    calls = []

    class GameText(Child):
        def set_style_prefix(self, prefix, root):
            calls.append(prefix)

    f, widget = hover_fixture()
    game = GameText(calls)
    if nesting == 'child':
        widget.child = game
    elif nesting == 'children':
        widget.children = [Child(calls), game]
    else:
        holder = Child(calls)
        holder.children = [game]
        widget.children = [holder]
    assert len(frame(f)[0].children) == 4
    f.runtime._vnf_button_observation_target = None
    frame(f)
    assert calls == [] and widget.style.prefix == 'idle_'


def test_sdk_children_keep_the_native_hover():
    f, widget = hover_fixture()
    widget.children = [Child([]), Child([])]
    widget.child = widget.children[-1]
    assert frame(f)[0].children == []
    assert widget.style.prefix == 'hover_'


def test_capture_trusts_only_methods_defined_in_renpy_modules():
    import types

    def sdk_method(self, prefix, root):
        pass

    def game_method(self, prefix, root):
        pass

    sdk_method.__module__ = 'renpy.fake_layout'
    sdk = types.ModuleType('renpy.fake_layout')
    sdk.Container = type('Container', (object,), dict(
        __module__='renpy.fake_layout', set_style_prefix=sdk_method))
    game = types.ModuleType('store')
    game.Mine = type('Mine', (object,), dict(__module__='store', set_style_prefix=game_method))
    # A game function assigned onto an SDK class later is not SDK code either.
    sdk.Patched = type('Patched', (object,), dict(
        __module__='renpy.fake_layout', set_style_prefix=game_method))
    tree = parse_shim_python()
    ns = exec_shim_nodes([function_node(tree, '_vnf_capture_style_prefix_methods')], {})
    ns['_vnf_sys_mod'] = NS(modules={'renpy.fake_layout': sdk, 'store': game})
    trusted = ns['_vnf_capture_style_prefix_methods']()
    assert list(trusted.values()) == [sdk_method]


def restart_hook(f, original=lambda roots: None):
    """The before_interact wrappers and the hook they run after the focus pass."""
    f.ns.update(_vnf_original_before_interact=original)
    f.ns['vnf_player'].suppress_default_focus = False
    f.ns['_VNF_CONTROL_EXCEPTIONS'] = (KeyboardInterrupt, SystemExit)
    names = ('_vnf_keep_native_hover_after_restart', '_vnf_patched_before_interact',
             '_vnf_suppressing_before_interact', '_vnf_renpy6_before_interact')
    exec_shim_nodes([function_node(parse_shim_python(), name) for name in names], f.ns)
    return f.ns


@pytest.mark.parametrize('wrapper', ['_vnf_patched_before_interact', '_vnf_renpy6_before_interact'])
@pytest.mark.parametrize('role', ['', 'selected_'])
def test_a_restarted_interaction_shows_the_target_hovered_before_its_first_frame(wrapper, role):
    # A repeating screen timer restarts the interaction: per_interact resets
    # the button to idle, then the focus pass runs, then the screen renders.
    # The preview is re-shown in that pass, not one outline frame later.
    f, widget = hover_fixture(role)
    ns = restart_hook(f)
    frame(f)
    widget.per_interact()
    assert widget.style.prefix == role + 'idle_'
    ns[wrapper]([])
    assert widget.style.prefix == role + 'hover_' and widget.calls == []


@pytest.mark.parametrize('wrapper', ['_vnf_patched_before_interact', '_vnf_renpy6_before_interact'])
def test_the_hover_is_kept_even_when_the_game_focus_code_raises(wrapper):
    f, widget = hover_fixture()
    def failing(roots):
        raise ValueError('game focus error')
    ns = restart_hook(f, failing)
    frame(f)
    widget.per_interact()
    with pytest.raises(ValueError, match='game focus error'):
        ns[wrapper]([])
    assert widget.style.prefix == 'hover_'


@pytest.mark.parametrize('state', ['not_previewed', 'retired', 'disabled'])
def test_the_restart_hook_touches_only_a_target_already_shown_hovered(state):
    f, widget = hover_fixture()
    ns = restart_hook(f)
    if state != 'not_previewed':
        frame(f)
        widget.per_interact()
        if state == 'retired':
            f.runtime._vnf_button_observation_target = None
        else:
            f.ns['vnf_player'].enabled = False
    ns['_vnf_keep_native_hover_after_restart']()
    assert widget.style.prefix == 'idle_' and widget.calls == []
