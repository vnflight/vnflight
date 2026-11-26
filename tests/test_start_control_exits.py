"""Start must preserve native control flow and retain an honest command receipt."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from vnflight.action_outcome import action_verdict


@pytest.mark.parametrize("exit_name,modern", [
    ("JumpOutException", False), ("FullRestartException", False),
    ("UtterRestartException", False), ("QuitException", False),
    ("RestartContext", False), ("RestartContext", True),
    ("Interrupted", True),
])
@pytest.mark.parametrize("delivery_fails", [False, True])
def test_start_retains_native_exit_even_when_receipt_delivery_fails(exit_name, modern, delivery_fails):
    class JumpOutException(Exception):
        pass
    exit_type = JumpOutException if exit_name == "JumpOutException" else type(
        exit_name, (BaseException if modern else Exception,), {})
    signal = exit_type("owned start control exit")
    calls, events, cache = [], [], {}
    def run(action):
        calls.append(action)
        raise signal
    def publish(row):
        if delivery_fails:
            raise OSError("owned receipt failure")
        events.append(row)
    ns = load_shim_functions("_vnf_cmd_start", namespace={
        "vnf_player": NS(start_labels=("start", "owned")),
        "renpy": NS(store=NS(main_menu=True, Start=lambda label: ("start", label)),
                    exports=NS(has_label=lambda label: True), run=run,
                    game=NS(JumpOutException=JumpOutException)),
        "_VNF_CONTROL_EXCEPTIONS": (JumpOutException,) + (() if modern else (exit_type,)),
        "_vnf_client": NS(reset_bridge=lambda **kw: None, push_event_sync=publish),
        "_vnf_remember_command_result": lambda nonce, row: cache.update({nonce: dict(row)}),
    })
    with pytest.raises(exit_type) as caught:
        ns["_vnf_cmd_start"]("start", {"label": "owned", "nonce": "start-once"})
    assert caught.value is signal and calls == [("start", "owned")]
    receipt = cache["start-once"]
    assert receipt["nonce"] == "start-once" and receipt["execution_pending"] is False
    assert action_verdict(receipt).kind == ("applied" if exit_name == "JumpOutException" else "unconfirmed")
    if exit_name != "JumpOutException":
        assert receipt["retry_safe"] is False and receipt["mutation_may_have_applied"]
    assert events == ([] if delivery_fails else [receipt])


def test_start_game_error_after_entry_is_not_a_retryable_refusal():
    effects, events, cache = [], [], {}
    class JumpOutException(Exception):
        pass
    def run(action):
        effects.append("native side effect")
        raise ValueError("owned game failure")
    ns = load_shim_functions("_vnf_cmd_start", namespace={
        "vnf_player": NS(start_labels=("start",)),
        "renpy": NS(store=NS(main_menu=True, Start=lambda label: label),
                    exports=NS(has_label=lambda label: True), run=run,
                    game=NS(JumpOutException=JumpOutException)),
        "_VNF_CONTROL_EXCEPTIONS": (JumpOutException,),
        "_vnf_client": NS(reset_bridge=lambda **kw: None, push_event_sync=events.append),
        "_vnf_remember_command_result": lambda nonce, row: cache.update({nonce: dict(row)}),
    })
    ns["_vnf_cmd_start"]("start", {"nonce": "failed-start"})
    assert effects == ["native side effect"]
    assert events == [cache["failed-start"]]
    assert action_verdict(events[0]).kind == "unconfirmed"
    assert events[0]["retry_safe"] is False
