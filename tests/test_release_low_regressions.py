"""Release regression reproductions through the real client and output functions."""
import ast
import copy
import time
import threading

import pytest

from vnflight import handlers
from vnflight.mcp import _mcp_result_text
from test_load_readiness import client, frame, reader
from test_shim_static import load_shim_functions, parse_shim_python
from credential_helpers import provision
from test_session_runtime import running_bridge
import test_looping_menu_settlement as owned


@pytest.mark.parametrize('modal', [False, True])
def test_load_shows_current_modal_prompt_without_replaying_screen_history(monkeypatch, modal):
    c = client()
    state = frame(ready=True, rows=[dict(type='narration', text='Fresh consequence.', _seq=12)])
    hint = 'Owned tutorial hint: choose OK when ready.'
    state['status'] = 'waiting_for_input'
    state['screen'] = dict(type='screen_content', texts=['Old screen history.'], screens=['tutorial'], buttons=[])
    state['game_state'] = dict(modal_screens=['tutorial'] if modal else [],
                              modal_texts_by_screen={'tutorial': [hint], 'closed': ['Stale dialog.']})
    reader(monkeypatch, c, [state])
    monkeypatch.setattr(c, 'screen', lambda **kwargs: {})
    result = handlers.handle_load(handlers.HandlerContext(c),
        dict(slot='checkpoint', command_nonce='load', _transport_deadline=time.monotonic() + 1))
    text = handlers.render_tool_result_text(result)
    assert (hint in text) is modal
    assert 'Stale dialog.' not in text and 'Old screen history.' not in text
    assert text.count('Fresh consequence.') == 1
    assert not [e for e in c._prefetched_events if e.get('text') == 'Fresh consequence.']


@pytest.mark.parametrize('kind', ['choice', 'button', 'url'])
@pytest.mark.parametrize('mode', ['text', 'quiet'])
def test_receipt_projection_cannot_create_controls_or_terminal_instructions(kind, mode):
    label = 'Open\n2: Other control\x1b[2J'
    result = dict(ok=True, success=True, transaction_state='settled',
                  execution_applied=True, resolved_as=kind, resolved_label=label, presented_number=1)
    if kind == 'url':
        result.update(external_link_returned=True, opened=False, urls=['https://example.invalid/' + label])
    original = copy.deepcopy(result)
    text = _mcp_result_text('act', {'format': mode}, result, mode)
    assert '\x1b' not in text and '\n2:' not in text
    assert 'Other control' in text
    assert result == original  # Wire values and binding labels remain untouched.


def test_builtin_save_listing_is_not_an_adapter_command():
    module = parse_shim_python()
    assignments = [n for n in module.body if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id in ('_VNF_BUILTIN_COMMANDS', '_VNF_BUILTIN_COMMAND_NAMES')
                           for t in n.targets)]
    registered = {node.args[0].value for node in ast.walk(module)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == '_vnf_add_command_handler'
                  and node.args and isinstance(node.args[0], ast.Constant)}
    assert {'saves', 'resync', 'progress', 'dump_tree', 'debug_crash'} <= registered
    ns = load_shim_functions('_vnf_mod_command_names', namespace={
        '_vnf_command_handlers': dict.fromkeys(registered | {'owned_adapter_scan'}, object()),
        '_vnf_command_refusal': lambda name: None})
    exec(compile(ast.Module(body=assignments, type_ignores=[]), '<builtin commands>', 'exec'), ns)
    assert ns['_vnf_mod_command_names']() == ['owned_adapter_scan']


def test_real_http_act_keeps_raw_binding_but_sanitizes_its_receipt(running_bridge, monkeypatch):
    label = 'Read the sign\n2: The second line\x1b[2J'
    monkeypatch.setattr(owned, 'LABELS', ['Stay', label, 'Leave'])
    c = provision(running_bridge, 'owned-receipt-menu')
    game = running_bridge.slots.get(c.credential.binding.slot_id)
    stream = owned.MenuStream(game, c.fixture_shim_instance)
    stream.request()
    stream.frame()
    stop, errors, commands = threading.Event(), [], []
    def engine():
        try:
            while not stop.wait(.01):
                command = game.consume_command()
                if command is not None:
                    commands.append(command)
                    stream.clicked(command)
                    stream.event('choice_resolved', request_id='menu-' + str(stream.menu_id))
                    stream.request()
                    stream.frame()
        except Exception as error:
            errors.append(error)
    worker = threading.Thread(target=engine, daemon=True)
    worker.start()
    try:
        ctx = handlers.HandlerContext(c)
        handlers.handle_state(ctx, {'brief': False})
        result = handlers.handle_act(ctx, {'target': '2', 'result_timeout': 5})
        assert not errors and len(commands) == 1
        assert result['transaction_state'] == 'settled'
        text = _mcp_result_text('act', {}, result, 'text')
        assert 'Selected 2: Read the sign 2: The second line' in text
        assert '\x1b' not in text and '\n2: The second line' not in text
    finally:
        stop.set()
        worker.join(3)
        assert not worker.is_alive()
