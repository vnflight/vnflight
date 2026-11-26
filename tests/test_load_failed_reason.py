"""Without config.load_failed_label the receipt names the real cause."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


@pytest.mark.parametrize("label,reason", [("load_failure", "load_failed_label"),
                                          (None, "load_resume_point_missing")])
def test_load_failed_reason_follows_the_configured_label(label, reason):
    failed = []
    log = object()
    ns = load_shim_functions("_vnf_wrap_load_failed", namespace={
        "renpy": NS(config=NS(load_failed_label=label)),
        "_vnf_runtime": NS(_vnf_load_attempt={"log": log}),
        "_vnf_fail_load_attempt": lambda attempt, reason="load_failed_label": failed.append(reason),
        "_vnf_guard_hook": lambda hook, original: hook,
    })
    ns.update({"renpy": NS(config=NS(load_failed_label=label)),
               "_vnf_runtime": NS(_vnf_load_attempt={"log": log}),
               "_vnf_fail_load_attempt": lambda attempt, reason="load_failed_label": failed.append(reason),
               "_vnf_guard_hook": lambda hook, original: hook})
    wrapped = ns["_vnf_wrap_load_failed"](lambda self: "native")
    assert wrapped(log) == "native"
    assert failed == [reason]
