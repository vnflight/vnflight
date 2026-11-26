"""The agent sees the live launch policy, without gaining authority to change it."""
import pytest

from vnflight.format import build_state_data, format_state_text
from vnflight.handlers import render_tool_result_text
from vnflight.shim_schema import shim_payload_error


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("external", ["return", "open"])
@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("verbose", [False, True])
def test_live_operator_policy_survives_public_state_projection(strict, external, fmt, verbose):
    policy = {"strict_action_bindings": strict, "external_links": external}
    event = {"type": "game_state", "operator_policy": policy, "interactions": []}
    assert shim_payload_error(event) is None
    result = format_state_text(build_state_data({"status": "running", "game_state": event}),
                               verbose=verbose, fmt=fmt)
    assert result["operator_policy"] == policy
    text = render_tool_result_text(result)
    # Defaults are silent in text (driver view); a non-default policy is named.
    assert ("strict (unverified bindings refuse)" in text) is strict
    assert "default (unverified bindings may execute)" not in text
    assert ("opening enabled by the operator" in text) is (external == "open")
    assert "URLs returned without opening" not in text


@pytest.mark.parametrize("policy", [None, {}, {"strict_action_bindings": "false"},
                                    {"strict_action_bindings": 1},
                                    {"strict_action_bindings": False, "extra": True}])
def test_operator_policy_ingress_refuses_malformed_values(policy):
    assert shim_payload_error({"type": "game_state", "operator_policy": policy})


def test_absent_live_policy_is_not_invented_from_client_defaults():
    result = format_state_text(build_state_data({"status": "running"}))
    assert "operator_policy" not in result
    assert "Action binding policy:" not in render_tool_result_text(result)
