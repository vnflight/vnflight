"""Adapter compatibility failures remain diagnostic, never game-init failures."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python, function_node


@pytest.mark.parametrize("required,enabled,allowed,reason", [
    (9, True, True, None), (8, True, True, None), (10, True, False, "shim_api_mismatch"),
    (9, False, False, "shim_disabled"), (10, False, False, "shim_api_mismatch"),
    (True, True, False, "invalid_requirement"), ("9", True, False, "invalid_requirement"),
    (-1, True, False, "invalid_requirement"), (None, True, False, "invalid_requirement"),
])
def test_adapter_guard_is_boolean_and_retains_one_diagnostic(required, enabled, allowed, reason):
    logs, dumps = [], []
    ns = load_shim_functions("_vnf_require_shim_api", "_vnf_collect_inspect_data", namespace={
        "_vnf_shim_api": 9, "vnf_player": NS(enabled=enabled),
        "_vnf_log": logs.append, "_vnf_dump_log_ring": dumps.append,
        "_vnf_mod_command_names": lambda: []})
    ns["renpy"].config = NS(screen_width=1280, screen_height=720)
    check = ns["_vnf_require_shim_api"]
    assert check(required, "Owned adapter") is allowed
    assert check(required, "Owned adapter") is allowed
    rows = ns["_vnf_collect_inspect_data"]()["adapter_api_failures"]
    if allowed:
        assert rows == [] and logs == dumps == []
    else:
        assert len(rows) == len(logs) == 1
        assert len(dumps) == (0 if reason == 'shim_disabled' else 1)
        assert rows[0] == dict(adapter="Owned adapter", required=required if type(required) is int and required >= 0 else None,
                               available=9, reason=reason)


def test_anomaly_write_failure_cannot_escape_adapter_guard():
    def failed_log(reason): raise OSError("owned full disk")
    ns = load_shim_functions("_vnf_require_shim_api", namespace={"_vnf_shim_api": 9,
        "vnf_player": NS(enabled=True), "_vnf_dump_log_ring": failed_log})
    assert ns["_vnf_require_shim_api"](10, "Owned adapter") is False
    assert len(ns["_vnf_runtime"].adapter_api_failures) == 1


def test_guard_is_defined_in_the_early_public_api_block():
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding="utf-8")
    assert source.index("def _vnf_require_shim_api") < source.index("init 999 python:")
    assert function_node(parse_shim_python(), "_vnf_require_shim_api")
