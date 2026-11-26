"""Execute SDK unfreeze failures through the shim's real containment layers."""
from types import SimpleNamespace as NS
import types

import pytest

from test_nativeop_load_traces import load_pipeline
from test_shim_static import load_shim_functions
from engine_inventory import sdk_fact


@pytest.mark.parametrize("engine", [
    ("6.99.4", "python.py"),
    ("7.5.2", "rollback.py"),
    ("8.2.3", "rollback.py"),
])
@pytest.mark.parametrize("delivery_fails", [False, True])
def test_partial_unfreeze_keeps_native_exception_and_one_terminal_receipt(engine, delivery_fails):
    ns, events, *_ = load_pipeline()
    ns.update(load_shim_functions("_vnf_engine_entry", namespace=ns))
    for name, fn in tuple(ns.items()):
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith("_vnf_"):
            ns[name] = types.FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)
    renpy = ns["renpy"]
    class Store(dict):
        ever_been_changed = set()
        def iteritems(self):
            return iter(self.items())
    store = Store(value="before")
    roots = Store(value="loaded")
    stores = {"store": store}
    renpy.game.log = object()
    renpy.display.screen = NS(before_restart=lambda: None)
    renpy.python = NS(store_dicts=stores, clean_stores=lambda: store.clear())
    renpy.translation = NS(init_translation=lambda: None)
    renpy.session = {}
    env = dict(renpy=renpy, deleted=object(), store_dicts=stores, clean_stores=renpy.python.clean_stores)
    exec(compile(sdk_fact(engine[0], engine[1] + ':unfreeze'), engine[0], "exec"), env)
    native_error = RuntimeError("saved statement no longer exists")
    load_calls, resets = [], []
    def fail_rollback(*a, **kw):
        raise native_error
    loaded_log = NS(rollback=fail_rollback)
    def native_load(slot):
        load_calls.append(slot)
        env["unfreeze"](loaded_log, roots)
    renpy.exports.load = native_load
    ns["_vnf_client"].reset_bridge = lambda **kw: resets.append(True)
    ns["_vnf_pending_command_box"] = [None]
    ns["_vnf_command_result_cache"] = {}
    ns["_vnf_command_causal_boundaries"] = {}
    ns["_vnf_remember_command_result"] = lambda nonce, event: ns["_vnf_command_result_cache"].update({nonce: event})
    ns["_vnf_command_handlers"] = {"load": ns["_vnf_cmd_load"]}
    ns["_vnf_command_refusal"] = lambda name: None
    ns["_vnf_flow_command_refusal"] = lambda *a: None
    ns["_vnf_pending_command_box"][0] = dict(name="load", nonce="bad-load", args=dict(slot="checkpoint"))
    def delivery(event):
        events.append(event)
        if delivery_fails:
            raise OSError("receipt transport unavailable")
    ns["_vnf_client"].push_event_sync = delivery
    with pytest.raises(RuntimeError) as raised:
        ns["_vnf_engine_entry"](ns["_vnf_execute_pending_command"])
    assert raised.value is native_error
    assert renpy.game.log is loaded_log and store["value"] == "loaded"
    assert resets == [] and len(events) == 1
    receipt = events[0]
    assert receipt["reason"] == "load_state_changed" and receipt["mutation_may_have_applied"]
    assert receipt["pending"] is False and receipt["retry_safe"] is False
    assert receipt["nonce"] == "bad-load" and not receipt["success"]
    # A retry observes the cached unsafe outcome, never a second unfreeze.
    ns["_vnf_client"].push_event_sync = events.append
    ns["_vnf_pending_command_box"][0] = dict(name="load", nonce="bad-load", args=dict(slot="checkpoint"))
    ns["_vnf_execute_pending_command"]()
    assert len(load_calls) == 1 and len(events) == 2 and events[1] == receipt


def test_pre_unfreeze_read_failure_stays_clean_and_other_observers_stay_contained():
    ns, events, *_ = load_pipeline()
    ns.update(load_shim_functions("_vnf_engine_entry", namespace=ns))
    old_log = ns["renpy"].game.log = object()
    def broken(*a):
        raise ValueError("invalid pickle")
    ns["renpy"].exports.load = broken
    ns["_vnf_cmd_load"]("load", dict(slot="checkpoint"))
    assert ns["renpy"].game.log is old_log
    assert len(events) == 1 and events[0]["mutation_may_have_applied"] is False
    assert events[0]["execution_applied"] is False
    assert ns["_vnf_engine_entry"](broken) is None
