"""Portable exact SDK current-screen stack for native-shaped execution fixtures."""
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace


def install_native_screen_context(ns, version='7.5.2', current=None):
    record = json.loads((Path(__file__).parent / 'fixtures/engine_button_execution_context.json').read_text())[version]
    screen = ModuleType('owned_native_screen_context')
    screen.__dict__.update(vars(ns['renpy'].display.screen))
    ns['renpy'].display.screen = screen
    engine = screen.__dict__
    engine.update(_current_screen=current, current_screen_stack=[], renpy=ns['renpy'])
    for name in ('push_current_screen', 'pop_current_screen', 'current_screen'):
        exec(compile(record[name]['source'], record[name]['path'], 'exec'), engine)
    screen.push_current_screen = engine['push_current_screen']
    screen.pop_current_screen = engine['pop_current_screen']
    ns['renpy'].current_screen = engine['current_screen']
    # Every supported SDK has this focus module and a stable current context.
    # Click completion now captures their identity even for a no-hover action.
    renpy = ns['renpy']
    if not hasattr(renpy.display, 'focus'):
        renpy.display.focus = SimpleNamespace(focus_list=[], get_focused=lambda: None)
    if not hasattr(renpy, 'game'):
        renpy.game = SimpleNamespace()
    if not hasattr(renpy.game, 'context'):
        context = SimpleNamespace(current=object())
        renpy.game.context = lambda: context
    if not hasattr(renpy.game, 'JumpOutException'):
        renpy.game.JumpOutException = type('JumpOutException', (Exception,), {})
    if not hasattr(renpy, 'restart_interaction'):
        renpy.restart_interaction = lambda: None
    client = ns.get('_vnf_client')
    if client is not None and not hasattr(client, '_closed'):
        client._closed = False
    return engine


def install_isolated_screen_gate(ns):
    """Receipt-only tests fix a bare owner; real gate contracts live elsewhere."""
    from types import SimpleNamespace
    r = ns['renpy']
    if not hasattr(r, 'display'):
        r.display = SimpleNamespace()
    if not hasattr(r.display, 'screen'):
        r.display.screen = SimpleNamespace()
    install_native_screen_context(ns)
    def gate(action, screen, locator=None, refusal=None, screen_owner=None, binding_assessment=None, live_widget=None):
        if screen_owner is not None:
            screen_owner.append(None)
        if binding_assessment is not None:
            binding_assessment.append('unverified')  # This receipt-only fixture supplies no binding proof.
        if live_widget is not None:
            live_widget.append(SimpleNamespace(hovered=None))
        return action
    ns['_vnf_live_button_action'] = gate
