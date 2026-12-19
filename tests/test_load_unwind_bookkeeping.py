"""A shim bookkeeping error must not replace the engine's successful load exit."""
from types import SimpleNamespace as NS
import ast
import subprocess

import pytest

from test_shim_static import _SAVE_STORE_HELPERS, function_node, load_shim_functions, parse_shim_python
from python_runtime_helpers import python_script_command, sdk_python


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("fault", ["clear", "autoskip", "bridge", "restore", "log"])
def test_load_unwind_survives_bookkeeping_failure(modern, fault):
    signal_type = type("UnfreezeException" if modern else "RestartContext",
                       (BaseException if modern else Exception,), {})
    signal = signal_type("native load exit")
    calls, events, cache = [], [], {}
    game = NS(log=object())

    def native_load(slot):
        calls.append(slot)
        if not modern:
            game.log = object()  # Older SDKs have already installed the stores.
        raise signal

    def fail(*args, **kwargs):
        raise RuntimeError("injected post-load fault")

    def log(message):
        if fault == "log" and calls:
            fail()

    client = NS(push_event_sync=fail if fault == "delivery" else events.append,
                reset_bridge=fail if fault == "bridge" else lambda **kw: None)
    ns = load_shim_functions("_vnf_cmd_load", "_vnf_is_load_success_exception", namespace={
        "renpy": NS(game=game, store=NS(_in_replay=None),
                    exports=NS(load=native_load),
                    loadsave=NS(list_slots=lambda: ["1-owned"])),
        "_VNF_LOAD_SUCCESS_EXCEPTIONS": (signal_type,),
        "_VNF_CONTROL_EXCEPTIONS": () if modern else (signal_type,),
        "_vnf_client": client, "_vnf_log": log,
        "_vnf_clear_active_request": fail if fault == "clear" else lambda: None,
        "_vnf_autoskip": NS(reset=fail if fault == "autoskip" else lambda **kw: None),
        "_vnf_new_restore": fail if fault == "restore" else lambda nonce: {"restore_id": "restore-owned"},
        "_vnf_remember_command_result": lambda nonce, row: cache.update({nonce: dict(row)}),
        "_vnf_deferred_choice": [None], "_vnf_pending_vis_check": [None],
    })
    with pytest.raises(signal_type) as caught:
        ns["_vnf_cmd_load"]("load", {"slot": "1-owned", "nonce": "load-owned"})
    assert caught.value is signal and calls == ["1-owned"]
    assert cache["load-owned"]["execution_pending"] is True
    assert events == []  # Application is not certified before after_load.
    if fault != "log":
        assert cache["load-owned"]["warning"]


def test_sdk6_keeps_original_exception_after_nested_receipt_failures(tmp_path):
    python = sdk_python('6.99.4')
    body = "\n".join(ast.unparse(function_node(parse_shim_python(), name)) for name in (
        "_vnf_cmd_load", "_vnf_receipt", "_vnf_is_load_success_exception",
        "_vnf_begin_load_attempt", "_vnf_fail_load_attempt", "_vnf_finish_load_attempt",
        "_vnf_command_phase", "_vnf_page_one_slot", "_vnf_bare_number_slot") + _SAVE_STORE_HELPERS)
    harness = r'''
class Box(object):
    def __init__(self, **kw): self.__dict__.update(kw)
class RestartContext(Exception): pass
signal = RestartContext('native load exit')
def fail(*args, **kwargs): raise ValueError('bookkeeping fault')
def native_load(slot): raise signal
cache = {}
events = []
renpy = Box(store=Box(_in_replay=None), exports=Box(load=native_load),
            game=Box(log=object()), loadsave=Box(list_slots=lambda: ['1-owned']))
_VNF_LOAD_SUCCESS_EXCEPTIONS = (RestartContext,)
_VNF_CONTROL_EXCEPTIONS = (RestartContext,)
_VNF_NATIVE_LIST_TYPE = list
_VNF_NATIVE_DICT_TYPE = dict
_vnf_runtime = Box(_vnf_load_attempt=None, _vnf_restore=None)
_vnf_text = unicode
_vnf_os = __import__('os')
_vnf_engine_entry = lambda *args: None
_vnf_save_tag = lambda: None  # An isolated store: no ownership checks.
_vnf_private_saves = lambda: False
_vnf_log = fail
_vnf_clear_active_request = fail
_vnf_remember_command_result = lambda nonce, row: cache.update({nonce: dict(row)})
for delivery in (events.append, fail):
    _vnf_runtime._vnf_load_attempt = None
    _vnf_client = Box(push_event_sync=delivery)
    # The initial log precedes the engine call; fault only after entry.
    _vnf_log = lambda *args: None
    def native_load(slot):
        global _vnf_log
        _vnf_log = fail
        raise signal
    renpy.exports.load = native_load
    try:
        _vnf_cmd_load('load', {'slot': '1-owned', 'nonce': 'load-owned'})
    except BaseException as exc:
        if exc is not signal:
            raise AssertionError('Replaced native exception: ' + repr(exc))
        import sys, traceback
        if 'native_load' not in [row[2] for row in traceback.extract_tb(sys.exc_info()[2])]:
            raise AssertionError('Lost native traceback')
    else:
        raise AssertionError('Lost native load exit')
    if cache['load-owned'].get('execution_pending') is not True:
        raise AssertionError('Lost pending ownership')
if events or not cache['load-owned'].get('warning'):
    raise AssertionError('Premature result or missing bookkeeping warning')
print('SDK6 load unwind verified')
'''
    script = tmp_path / 'sdk6_load_unwind.py'
    script.write_text('# -*- coding: utf-8 -*-\n' + body + "\n" + harness, encoding='utf-8')
    # -OO is required by the SDK stdlib. The child uses explicit raises.
    result = subprocess.run(python_script_command(python, script),
        text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verified" in result.stdout
