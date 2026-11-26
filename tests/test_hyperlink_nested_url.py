"""Native child dispatch suspends an outer agent callback's URL authority."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from sdk_hyperlink_contracts import execute
from test_shim_static import load_shim_functions


def test_sdk_showmenu_child_human_event_and_direct_agent_effects_have_distinct_authority():
    opened, checks = [], []
    class Context:
        def __init__(self, *args, **kwargs): self._menu = False
        def goto_label(self, label):
            self.current, self._menu = label, label == '_game_menu'
        def do_deferred_rollback(self): pass
    contexts = [Context()]
    renpy = NS(config=NS(intra_transition=None, show_menu_enable={}),
        game=NS(log=NS(current=None), contexts=contexts,
            JumpOutException=type('JumpOutException', (Exception,), {}),
            JumpException=type('JumpException', (Exception,), {})),
        display=NS(interface=None, focus=NS(clear_focus=lambda: None), behavior=NS(),
            core=NS(IgnoreEvent=type('IgnoreEvent', (Exception,), {}))),
        execution=NS(Context=Context), exports=NS(play=lambda sound: None, current_interact_type=lambda: 'screen'),
        revertable=NS(RevertableDict=dict), store=NS(_game_menu_screen='about'),
        has_screen=lambda name: True, has_label=lambda name: False)
    renpy.game.context = renpy.context = lambda: contexts[-1]
    sdk = dict(renpy=renpy, contexts=contexts, interface=None,
        map_event=lambda event, key: event.key == key)
    for name in ('call_in_new_context', 'run', 'keymap_event'):
        execute('8.5.2', name, sdk)
    renpy.run = renpy.display.behavior.run = sdk['run']
    renpy.call_in_new_context = sdk['call_in_new_context']
    native = dict(renpy=renpy, config=renpy.config, store=renpy.store,
        _ShowMenu__NoShowTransition=object(), Action=type('Action', (), {}),
        DictEquality=type('DictEquality', (), {}))
    fixtures = Path(__file__).parent / 'fixtures'
    actions = json.loads((fixtures / 'engine_action_bindings.json').read_text())['8.5.2']['definitions']
    show = next(row for row in actions if row['name'] == 'ShowMenu')
    url = json.loads((fixtures / 'engine_external_actions.json').read_text())['8.5.2']
    for row in (show, url): exec(compile(row['source'], row['path'], 'exec'), native)
    renpy.store.ShowMenu, renpy.store.OpenURL = native['ShowMenu'], native['OpenURL']
    ns = load_shim_functions('_vnf_wrap_dismiss_interact', namespace=dict(renpy=renpy,
        vnf_player=NS(enabled=True, external_links='return'), _VNF_CONTROL_EXCEPTIONS=()))
    runtime = ns['_vnf_runtime']
    runtime.native_dismiss_scope, runtime.native_dismiss_binding = object(), None
    original_scope = runtime.native_dismiss_scope
    renpy.open_url = ns['_vnf_wrap_browser_opener'](opened.append)
    signal = ns['_VNFExternalLinkReturned']
    widget = NS(keymap={'human_key': native['OpenURL']('https://example.invalid/human')},
        style=NS(activate_sound=None), capture=False)

    def human_event():
        assert len(contexts) == 2 and runtime.agent_action_depth == 1
        sdk['event'](widget, NS(key='human_key'), 0, 0, 0)
        # A distinct child agent action retains the launch policy and reports
        # its own evidence, even while the outer ShowMenu callback is suspended.
        with pytest.raises(signal):
            ns['_vnf_run_agent_action'](lambda: renpy.open_url('https://example.invalid/child-agent'))
        checks.append('child agent blocked')

    interact = ns['_vnf_wrap_dismiss_interact'](lambda interface: human_event())
    def child_script(top):
        # These synchronous script effects still belong to the outer agent.
        # Entering a context alone must not grant human/browser authority.
        for phase in ('before', 'after'):
            with pytest.raises(signal):
                renpy.open_url('https://example.invalid/' + phase)
            checks.append(phase + ' blocked')
            if phase == 'before': interact(None)
    renpy.execution.run_context = child_script
    with pytest.raises(signal) as returned:
        ns['_vnf_run_agent_action'](native['ShowMenu']('about'))
    assert opened == ['https://example.invalid/human']
    assert checks == ['before blocked', 'child agent blocked', 'after blocked']
    assert returned.value.result['urls'] == ['https://example.invalid/before', 'https://example.invalid/after']
    assert runtime.native_dismiss_scope is original_scope
    assert runtime.agent_action_depth == 0 and runtime.agent_action_urls is None
    assert len(contexts) == 1
