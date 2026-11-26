"""Exact owned SDK hyperlink functions; only engine IO is scaffolded."""
import json
from pathlib import Path
from types import SimpleNamespace as NS


RECORDS = json.loads((Path(__file__).parent / 'fixtures/engine_hyperlink_contracts.json').read_text())


def execute(version, name, namespace):
    record = RECORDS[version][name]
    exec(compile(record['source'], record['path'], 'exec'), namespace)


def install(p, version='8.5.2'):
    """Install the SDK default callback and handlers with bounded IO stubs."""
    renpy = p.renpy
    renpy.call_in_new_context = lambda name: p.called.append(name)
    renpy.jump = lambda name: p.called.append('jump:' + name)
    renpy.call = lambda name: p.called.append('call:' + name)
    renpy.run = lambda action: action()
    renpy.open_url = p.called.append
    if not hasattr(renpy, 'exports'):
        renpy.exports = NS()
    renpy.exports.play = lambda sound: None
    env = dict(renpy=renpy, config=renpy.config,
        Show=lambda name: lambda: p.called.append('show:' + name),
        ShowMenu=lambda name: lambda: p.called.append('showmenu:' + name))
    if RECORDS[version]['protocol_settings']:
        renpy.config.hyperlink_protocol = 'call_in_new_context'
        renpy.config.hyperlink_handlers = {}
        for name in ('jump', 'call', 'call_in_new_context', 'show', 'showmenu'):
            execute(version, name + '_handler', env)
            renpy.config.hyperlink_handlers[name] = env[name + '_handler']
    else:
        for name in ('hyperlink_protocol', 'hyperlink_handlers'):
            if hasattr(renpy.config, name): delattr(renpy.config, name)
    execute(version, 'callback', env)
    execute(version, 'event', env)
    type(p.widget).event = env['event']
    if not hasattr(renpy, 'store'):
        renpy.store = NS()
    renpy.store.hyperlink_function = env['hyperlink_function']
    p.widget.style.hyperlink_functions = (None, env['hyperlink_function'], None)
    p.widget.style.activate_sound = None
    p.runtime.hyperlink_defaults = p.ns['_vnf_capture_hyperlink_defaults']()
    return env
