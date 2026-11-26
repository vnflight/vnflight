"""Choice receipts distinguish a refused plan from an action that already ran."""
import pytest

from test_autoskip_handover import pipeline
from vnflight.action_outcome import action_verdict


@pytest.mark.parametrize("exit_kind", ["game_error", "RollbackException", "RestartContext",
                                      "UnfreezeException", "interrupted"])
@pytest.mark.parametrize("entry", ["finish", "periodic"])
def test_native_choice_exit_is_reported_once_and_preserved_for_the_engine(exit_kind, entry):
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    store = ns["renpy"].store
    store.gold = 100
    error_type = (ValueError if exit_kind == "game_error" else
                  type(exit_kind, (BaseException,), {}))
    error = error_type("owned native action exit")
    def debit():
        store.gold -= 10
    def fail():
        raise error
    def run(action):
        if isinstance(action, (list, tuple)):
            result = None
            for part in action:
                value = run(part)
                if value is not None:
                    result = value
            return result
        return action()
    ns["renpy"].run = run
    def native(items):
        p.render()
        p.screens["nvl"].children[0].action = [debit, fail, p.action]
        request = ns["_vnf_request"]
        request.action_nonce, request.obs_target = "owned-choice-error", 1
        if entry == "periodic":
            from test_shim_static import exec_shim_nodes, shim_nodes
            exec_shim_nodes(shim_nodes('_vnf_observation_ready', '_vnf_execute_observation',
                                      '_vnf_observation_tick', '_vnf_engine_entry'), ns)
            request.obs_start, request.external_mode = 1.0, True
            ns['_vnf_observation_tick']()
        else:
            ns["_vnf_finish_observation"]()
        pytest.fail("The shim swallowed the game's exception")
    with pytest.raises(error_type) as caught:
        p.run(native)
    assert caught.value is error and store.gold == 90
    receipts = [row for row in p.events if row.get("nonce") == "owned-choice-error"
                and row.get("type") == "command_result"]
    assert len(receipts) == 1 and receipts[0]["execution_pending"] is False
    receipt = receipts[0]
    assert receipt["execution_applied"] is True and receipt["retry_safe"] is False
    applied = exit_kind not in {"game_error", "interrupted"}
    assert receipt["success"] is applied
    assert action_verdict(receipt).kind == ("applied" if applied else "unconfirmed")
    # Transport ordering is stamped after the terminal result is cached.
    assert ns["_vnf_command_result_cache"]["owned-choice-error"] == {
        key: value for key, value in receipt.items()
        if key not in {"_seq", "_source_id", "_source_seq"}
    }
    assert ns["_vnf_request"].action_nonce is None


def test_a_choice_refused_before_native_execution_still_has_no_effect():
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    calls = []
    ns["renpy"].run = lambda action: calls.append(action)
    def native(items):
        p.render()
        p.action.get_sensitive = lambda: False
        p.screens["nvl"].children[0].sensitive = False
        request = ns["_vnf_request"]
        request.action_nonce, request.obs_target = "owned-refusal", 1
        ns["_vnf_finish_observation"]()
        return None
    p.run(native)
    receipt = next(row for row in p.events if row.get("nonce") == "owned-refusal"
                   and row.get("type") == "command_result")
    assert receipt["success"] is False and not receipt.get("mutation_may_have_applied")
    assert not calls and not p.ends


def test_a_native_action_returning_none_reports_uncertainty_without_a_game_exception():
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    calls = []
    # The native executor can return None without raising, e.g. an action
    # declines after a callback changes its sensitivity.
    ns["renpy"].run = lambda action: calls.append(action)
    def native(items):
        p.render()
        request = ns["_vnf_request"]
        request.action_nonce, request.obs_target = "owned-declined", 1
        ns["_vnf_finish_observation"]()
        return None
    p.run(native)
    receipt = next(row for row in p.events if row.get("nonce") == "owned-declined"
                   and row.get("type") == "command_result")
    assert len(calls) == 1 and not p.ends
    assert receipt["success"] is False and action_verdict(receipt).kind == "unconfirmed"
    assert receipt["retry_safe"] is False


@pytest.mark.parametrize('entry', ['_vnf_finish_observation', '_vnf_observation_tick'])
def test_sdk6_receipt_failure_never_replaces_the_native_choice_exception(tmp_path, entry):
    import ast
    import subprocess
    from test_shim_static import function_node, parse_shim_python
    from python_runtime_helpers import python_script_command, sdk_python

    python = sdk_python('6.99.4')
    source = '\n'.join(ast.unparse(function_node(parse_shim_python(), name))
        for name in ('_vnf_observed_external_result', '_vnf_finish_observation', '_vnf_checked_observation_preparation', '_vnf_prepare_observation',
                     '_vnf_observation_ready', '_vnf_execute_observation',
                     '_vnf_observation_tick', '_vnf_engine_entry'))
    harness = r'''
class Box(object):
    def __init__(self, **kw): self.__dict__.update(kw)
class EndInteraction(Exception): pass
class ControlSignal(Exception): pass
class Interrupted(BaseException): pass
class ExternalLink(Exception): pass
_VNF_NATIVE_DICT_TYPE = dict
_VNF_CONTROL_EXCEPTIONS = (ControlSignal,)
_vnf_EndInteraction = EndInteraction
_VNFExternalLinkReturned = ExternalLink
_vnf_menu_is_current = _vnf_choice_scroll_guard = lambda: True
_vnf_hidden_menu_indices = lambda menu: set()
_vnf_current_menu_context = [{}]
_vnf_menu_pointer_verdict = lambda *a, **kw: 'reachable'
_vnf_release_choice_scroll = _vnf_unblock_mouse = lambda: None
_vnf_autoskip_request_blocker = _vnf_has_modal_overlay = lambda: None
_VNFRequestState = Box(RESOLVING=1)
vnf_player = Box(pre_resolve_enabled=False, enabled=True)
renpy = Box(config=Box(screen_width=800, screen_height=600))
_vnf_move_mouse = lambda *a: None
_vnf_runtime = Box()
_vnf_clock = lambda: 1
_vnf_shim_resolved_flag = [False]
_vnf_finish_choice_attempt = lambda attempt, success, error: error
_vnf_receipt = lambda **kw: kw
_vnf_prepare_menu_choice = lambda *a, **kw: {}
_vnf_text = unicode
_vnf_native_control_transfer = lambda exc: isinstance(exc, (EndInteraction, ControlSignal))
_vnf_native_exit_ran = _vnf_native_control_transfer
_vnf_native_exit_reason = lambda exc, fallback: fallback
cache = []
def complete(entry, row):
    cache.append(row)
    raise IOError('receipt delivery failed')
_vnf_complete_click = complete
def native(value, nonce, execution, plan=None):
    execution.update(started=True, native_error=True)
    raise signal
_vnf_run_menu_choice = native
for kind in (ValueError, EndInteraction, ControlSignal, Interrupted):
    signal = kind('native exit')
    _vnf_request = Box(is_input=False, action_nonce='owned', choice_attempt=None,
        value_map={1: 'chosen'}, obs_target=1, input_delivery={}, request_id='menu',
        obs_start=0, obs_deadline=None, external_mode=True)
    before = len(cache)
    try:
        ENTRY()
    except BaseException as caught:
        import sys, traceback
        frames = traceback.extract_tb(sys.exc_info()[2])
        names = [frame[2] for frame in frames]
        if names[-1] != 'native' or names.count('_vnf_finish_observation') != 1:
            raise AssertionError('Native traceback was altered: ' + repr(names))
        if caught is not signal:
            raise AssertionError('Receipt replaced native exit: ' + repr(caught))
    else:
        raise AssertionError('Native exception was swallowed')
    if len(cache) != before + 1 or _vnf_request.action_nonce is not None:
        raise AssertionError('Receipt was not retained exactly once')
print('SDK6 choice exceptions verified')
'''
    harness = harness.replace('ENTRY()', entry + '()')
    script = tmp_path / 'sdk6_choice_exceptions.py'
    script.write_text('# -*- coding: utf-8 -*-\n' + source + "\n" + harness, encoding='utf-8')
    result = subprocess.run(python_script_command(python, script),
        text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verified" in result.stdout


@pytest.mark.parametrize('fault', ['hidden_indices', 'verdict_history'])
def test_shim_preclick_failure_is_contained_before_game_execution(fault):
    p = pipeline()
    ns = p.ns
    ns['vnf_player'].auto_skip_single_choice = False
    calls, logs = [], []
    ns['renpy'].run = lambda action: calls.append(action)
    ns['_vnf_log'] = logs.append
    def native(items):
        p.render()
        request = ns['_vnf_request']
        request.action_nonce, request.obs_target = 'preclick-fault', 1
        if fault == 'hidden_indices':
            original = ns['_vnf_hidden_menu_indices']
            def broken(*args):
                raise RuntimeError('owned preclick fault')
            ns['_vnf_hidden_menu_indices'] = broken
        else:
            request.choice_attempt = {'missing_verdicts': True}
        ns['_vnf_finish_observation']()
        assert calls == [] and not p.ends
        assert request.action_nonce == 'preclick-fault'
        assert logs and 'Engine observer' in logs[-1]
        if fault == 'hidden_indices':
            ns['_vnf_hidden_menu_indices'] = original
        else:
            # Corrupted attempt data remains unexecutable; do not invent a
            # replacement identity merely to force this attempt to succeed.
            return
        ns['_vnf_finish_observation']()
        assert len(calls) == 1, logs
    p.run(native)


@pytest.mark.parametrize("control, applied", [
    ("KeyboardInterrupt", False), ("ParseErrorException", False), ("JumpException", True)])
def test_a_choice_interrupted_by_a_listed_control_exception_is_not_a_success(control, applied):
    """Ren'Py lists KeyboardInterrupt and
    ParseErrorException among CONTROL_EXCEPTIONS; the choice path reported
    them as a successful selection (buttons already refused them)."""
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    error_type = type(control, (BaseException,), {})
    ns["_VNF_CONTROL_EXCEPTIONS"] = (error_type,)
    error = error_type("native control exit")
    def fail():
        raise error
    def run(action):
        if isinstance(action, (list, tuple)):
            for part in action:
                run(part)
            return None
        return action()
    ns["renpy"].run = run
    def native(items):
        p.render()
        p.screens["nvl"].children[0].action = [fail, p.action]
        request = ns["_vnf_request"]
        request.action_nonce, request.obs_target = "owned-choice-control", 1
        ns["_vnf_finish_observation"]()
        pytest.fail("The shim swallowed the engine's control exception")
    with pytest.raises(error_type):
        p.run(native)
    receipts = [row for row in p.events if row.get("nonce") == "owned-choice-control"
                and row.get("type") == "command_result"]
    assert len(receipts) == 1
    assert receipts[0]["success"] is applied


def test_one_rule_classifies_how_a_native_call_ended():
    """Button, choice, input, menu runner, released
    timer and say dismissal each had their own except chain, and only the
    button path treated an interrupt as a failure."""
    from test_shim_static import load_shim_functions
    EndInteraction = type("EndInteraction", (Exception,), {})
    JumpException = type("JumpException", (Exception,), {})
    KeyboardInterrupt_ = type("KeyboardInterrupt", (BaseException,), {})
    ParseErrorException = type("ParseErrorException", (Exception,), {})
    UnfreezeException = type("UnfreezeException", (BaseException,), {})
    RollbackException = type("RollbackException", (BaseException,), {})
    ns = load_shim_functions("_vnf_native_control_transfer", "_vnf_native_exit",
                             "_vnf_native_exit_ran", "_vnf_native_exit_reason", namespace={
        "_vnf_EndInteraction": EndInteraction,
        "_VNF_CONTROL_EXCEPTIONS": (JumpException, KeyboardInterrupt_, ParseErrorException, EndInteraction),
        "_VNF_LOAD_SUCCESS_EXCEPTIONS": (UnfreezeException,),
        "_VNF_INTERRUPTED_EXITS": ("KeyboardInterrupt", "ParseErrorException"),
        "_vnf_bi_type": type, "_vnf_text": str})
    exit_kind, ran, reason = ns["_vnf_native_exit"], ns["_vnf_native_exit_ran"], ns["_vnf_native_exit_reason"]
    for exc in (EndInteraction(), JumpException(), UnfreezeException(), RollbackException()):
        assert exit_kind(exc) == "transfer" and ran(exc)
    for exc in (KeyboardInterrupt_(), ParseErrorException()):
        assert exit_kind(exc) == "interrupted" and not ran(exc)
        assert reason(exc, "fallback") == "The action was interrupted ({}).".format(type(exc).__name__)
    assert exit_kind(ValueError()) == "error" and not ran(ValueError())
    assert reason(ValueError(), "fallback") == "fallback"
    assert exit_kind(type("Other", (BaseException,), {})()) == "unknown"
    # Propagation is a separate question: an interrupt still must propagate.
    assert ns["_vnf_native_control_transfer"](KeyboardInterrupt_())
