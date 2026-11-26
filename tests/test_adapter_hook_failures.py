"""Adapter failures stay observable without swallowing native control flow."""
import ast
import json
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


def hook_fixture(kind, callback, controls=()):
    logs, dumps = [], []
    ns = load_shim_functions(
        "_vnf_fire_event_hooks", "_vnf_fire_menu_hooks", "_vnf_fire_anomaly",
        "_vnf_get_progress", "_vnf_resolve_graph_state", "_vnf_periodic_progress_check", "_vnf_check_progress_nodes", "_vnf_transform_input_prompt",
        "_vnf_collect_inspect_data", namespace={
            "_vnf_runtime": NS(_vnf_progress_interpreter=None),
            "vnf_player": NS(debug=False, input_prompt_transform=None),
            "_vnf_log": logs.append, "_vnf_dump_log_ring": dumps.append,
            "_vnf_event_hooks": [], "_vnf_menu_hooks": [], "_vnf_anomaly_callbacks": [],
            "_vnf_progress_checkers": [], "_vnf_progress_graph": {}, "_vnf_progress_emitted": set(),
            "_VNF_CONTROL_EXCEPTIONS": controls, "_vnf_mod_command_names": lambda: [],
            "_vnf_client": NS(push_event_sync=lambda row: None),
        })
    ns["renpy"].config = NS(screen_width=800, screen_height=600)
    if kind in ("event", "menu", "anomaly"):
        ns["_vnf_" + kind + ("_callbacks" if kind == "anomaly" else "_hooks")].append(callback)
        call = lambda: ns["_vnf_fire_" + kind + ("" if kind == "anomaly" else "_hooks")](
            *(["entry", {}] if kind == "menu" else [{}]))
    elif kind == "input_prompt":
        ns["vnf_player"].input_prompt_transform = callback
        call = lambda: ns["_vnf_transform_input_prompt"]("Question")
    else:
        if kind == "progress_checker":
            ns["_vnf_progress_checkers"].append(callback)
        elif kind in ("progress_graph", "progress_periodic"):
            ns["_vnf_progress_graph"]["owned"] = dict(check=callback)
        else:
            ns["_vnf_runtime"]._vnf_progress_interpreter = callback
        call = ns["_vnf_periodic_progress_check" if kind == "progress_periodic" else "_vnf_get_progress"]
    return ns, call, logs, dumps


KINDS = ("event", "menu", "anomaly", "input_prompt", "progress_checker",
         "progress_graph", "progress_interpreter", "progress_periodic")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("modern", [False, True])
def test_native_hook_exit_is_never_swallowed_or_logged_as_adapter_failure(kind, modern):
    signal_type = type("RestartContext", (BaseException if modern else Exception,), {})
    signal = signal_type("native control")
    def callback(*args):
        raise signal
    ns, call, logs, _ = hook_fixture(kind, callback, () if modern else (signal_type,))
    with pytest.raises(signal_type) as caught:
        call()
    assert caught.value is signal
    assert not getattr(ns["_vnf_runtime"], "adapter_hook_failures", {})
    assert not logs


@pytest.mark.parametrize("kind", KINDS)
def test_bad_hook_is_contained_and_has_one_inspectable_diagnostic_without_debug(kind):
    def callback(*args):
        raise ValueError("owned callback fault")
    ns, call, logs, dumps = hook_fixture(kind, callback)
    for _ in range(3):
        call()
    rows = ns["_vnf_collect_inspect_data"]()["adapter_hook_failures"]
    assert rows == [dict(hook="progress_graph" if kind == "progress_periodic" else kind,
                         callback="callback", reason="ValueError")]
    assert dumps.count("adapter_hook_failure") == 1
    assert any("failed" in line for line in logs)


def test_one_failed_observer_does_not_skip_later_observers_or_leak_arguments():
    def callback(event):
        raise ValueError(event["secret"])
    ns, _, logs, dumps = hook_fixture("event", callback)
    later = []
    ns["_vnf_event_hooks"].append(lambda event: later.append(event))
    event = {"secret": "FAKE-private-value"}
    ns["_vnf_fire_event_hooks"](event)
    assert later == [event]
    assert event["secret"] not in json.dumps([logs, dumps,
        list(ns["_vnf_runtime"].adapter_hook_failures.values())])


def test_failure_diagnostics_are_bounded_and_a_broken_writer_cannot_escape():
    def callback(*args):
        raise ValueError("owned fault")
    ns, _, logs, _ = hook_fixture("event", callback)
    def fail(*args):
        raise OSError("owned full disk")
    ns["_vnf_dump_log_ring"] = fail
    for index in range(100):
        callback.__name__ = "owned_" + str(index)
        ns["_vnf_fire_event_hooks"]({})
    assert len(ns["_vnf_runtime"].adapter_hook_failures) == len(logs) == 64


@pytest.mark.parametrize("hook", ["pre_menu_callback", "auto_skip_callback", "auto_skip_event_filter"])
def test_menu_callback_control_exit_reaches_the_engine_through_the_real_wrapper(hook):
    from test_autoskip_handover import EngineSignal, pipeline
    p = pipeline()
    if hook == "pre_menu_callback":
        p.ns["vnf_player"].auto_skip_single_choice = False
    signal = EngineSignal("owned menu control exit")
    calls = []
    def callback(*args):
        calls.append(hook)
        raise signal
    setattr(p.ns["vnf_player"], hook, callback)
    with pytest.raises(EngineSignal) as caught:
        p.run(lambda items: 0)
    assert caught.value is signal and calls == [hook]
    assert not getattr(p.ns["_vnf_runtime"], "adapter_hook_failures", {})


def test_periodic_progress_error_is_not_an_observed_false_edge():
    def callback(*args):
        raise ValueError("owned predicate fault")
    ns, call, _, _ = hook_fixture("progress_periodic", callback)
    ns["_vnf_progress_emitted"].add("owned")
    call()
    assert ns["_vnf_progress_emitted"] == {"owned"}
    ns["_vnf_progress_graph"]["owned"]["check"] = lambda: False
    call()
    assert ns["_vnf_progress_emitted"] == set()


def test_transform_control_exit_survives_the_autoskip_discovery_boundary():
    from test_autoskip_handover import Container, EngineSignal, pipeline
    p = pipeline()
    p.screens["owned"] = Container()
    signal = EngineSignal("owned transform control")
    def transform(rows):
        raise signal
    p.ns["_vnf_screen_transforms"].append((99, transform))
    with pytest.raises(EngineSignal) as caught:
        p.ns["_vnf_autoskip_ready"]([], {})
    assert caught.value is signal


def test_adapter_callers_preserve_the_control_exit_boundary():
    """An outer broad catch must not undo the callback's native-exit policy."""
    boundaries = {"_vnf_fire_event_hooks", "_vnf_fire_menu_hooks", "_vnf_capture_inventory_stats",
        "_vnf_apply_screen_transforms", "_vnf_apply_action_transforms", "_vnf_apply_menu_augmenters",
        "_vnf_get_progress", "_vnf_resolve_graph_state", "_vnf_refresh_transform_pause_reasons",
        "_vnf_call_adapter_observer"}
    violations = []
    def walk(node, owner="", parents=()):
        if isinstance(node, ast.FunctionDef):
            owner, parents = node.name, ()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in boundaries:
            for parent in parents:
                caught = {part.id for handler in parent.handlers if handler.type
                          for part in ast.walk(handler.type) if isinstance(part, ast.Name)}
                if "Exception" in caught and "_VNF_CONTROL_EXCEPTIONS" not in caught:
                    violations.append((owner, node.lineno, node.func.id))
        if isinstance(node, ast.Try):
            for child in node.body:
                walk(child, owner, parents + (node,))
            for child in node.handlers + node.orelse + node.finalbody:
                walk(child, owner, parents)
        else:
            for child in ast.iter_child_nodes(node):
                walk(child, owner, parents)
    walk(parse_shim_python())
    assert violations == []


def test_shim_reload_discards_old_adapter_diagnostics_and_settings_before_registration():
    module = parse_shim_python()
    names = {"adapter_api_failures", "adapter_hook_failures", "adapter_settings"}
    resets = [node for node in module.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                and target.value.id == "_vnf_runtime" and target.attr in names for target in node.targets)]
    assert len(resets) == len(names)
    registrations = [node for node in module.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"_vnf_register_setting", "_vnf_require_shim_api"}]
    assert max(node.lineno for node in resets) < min(node.lineno for node in registrations)
    runtime = NS()
    for _ in range(3):
        for name in names:
            setattr(runtime, name, {"old shim": object()})
        exec(compile(ast.Module(body=resets, type_ignores=[]), "<adapter init>", "exec"),
             {"_vnf_runtime": runtime, "_VNF_NATIVE_DICT_TYPE": dict})
        assert all(getattr(runtime, name) == {} for name in names)
