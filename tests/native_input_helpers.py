"""Owned materialized prompt trees for input lifecycle tests.

These do not emulate substitution. Tests provide the already-resolved text;
the SDK source probe and native acceptance exercise engine substitution.
"""
from types import SimpleNamespace as NS


class PromptText:
    def __init__(self, raw, resolved=None):
        self.text_parameter = [raw]
        self.text = [raw if resolved is None else resolved]
        self.mask = None
        self.tokenized = False


class PromptContainer:
    def __init__(self, *children):
        self.children = list(children)


class PromptScreen(PromptContainer):
    pass


class PromptInput:
    pass


def install_prompt_draw(ns):
    """Install owned engine observations; return a callable for native draw."""
    r = ns['renpy']
    r.exports = getattr(r, 'exports', NS())
    r.display = getattr(r, 'display', NS())
    r.display.screen = getattr(r.display, 'screen', NS())
    r.display.screen.ScreenDisplayable = getattr(r.display.screen, 'ScreenDisplayable', PromptScreen)
    r.display.layout = getattr(r.display, 'layout', NS(Container=PromptContainer))
    if not hasattr(r.display.layout, 'Container'):
        r.display.layout.Container = PromptContainer
    r.display.behavior = getattr(r.display, 'behavior', NS())
    r.display.behavior.Input = getattr(r.display.behavior, 'Input', PromptInput)
    r.text = getattr(r, 'text', NS())
    r.text.text = NS(Text=PromptText)
    if not hasattr(r.game, 'context'):
        fixture_context = NS(current=object())
        r.game.context = lambda: fixture_context
        r.game.contexts = [fixture_context]
    context = r.game.context()
    if not hasattr(context, 'current'):
        try:
            context.current = object()
        except AttributeError:
            context = NS(current=object())
            r.game.context = lambda: context
            r.game.contexts = [context]
    shown = [None]
    r.exports.has_screen = lambda name: True
    r.exports.get_screen = lambda name, **kwargs: shown[0]
    r.exports.current_interact_type = lambda: 'input'

    def draw(raw, resolved=None, *, duplicate=False, owner=None, observe=True):
        scope = ns['_vnf_runtime'].native_input_scope
        widget = PromptText(raw, resolved)
        input_widget = object.__new__(r.display.behavior.Input)
        input_widget.mask = '*' if scope.input_delivery.get('masked') else None
        if scope.input_delivery.get('screenless'):
            # Bare constructor ownership itself has separate caller-proof tests.
            scope.bare_prompt_widget = widget
            if getattr(scope, 'bare_input_widget', None) is None:
                scope.bare_input_widget = input_widget
        else:
            screen_type = r.display.screen.ScreenDisplayable
            owner = object.__new__(screen_type) if owner is None else owner
            owner.children = [widget]
            if duplicate:
                owner.children.append(PromptText(raw, resolved))
            owner.scope = {'prompt': raw}
            owner.widgets = {'input': input_widget}
            owner.screen_name = (scope.input_delivery['screen'],)
            owner.layer = scope.input_delivery.get('screen_layer', 'screens')
            shown[0] = owner
        if observe:
            ns['_vnf_input_after_draw']()
        return widget
    return draw
