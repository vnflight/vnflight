"""Roll-forward input is reported from the drawn widget, never old call args."""
import json

import pytest

from test_native_input_submission import scenario
from vnflight.format import _build_pending, format_pending_text


@pytest.mark.parametrize("version", ["6.99.4", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("default", ["", "Initial answer"])
@pytest.mark.parametrize("recorded", [None, "", "Restored answer"])
def test_first_input_request_matches_the_native_restored_value(version, default, recorded):
    observed = []
    for patched in (False, True):
        model = scenario(version, default=default, shim=patched)
        model.renpy.exports.roll_forward_info = lambda: recorded
        def interact(**kwargs):
            content = model.widgets["owned"].content
            observed.append(content)
            if patched:
                model.ns["_vnf_input_after_draw"]()
                pending = _build_pending(model.client.requests[0])
                assert pending["default"] == content
            return content
        model.renpy.ui.interact = interact
        assert model.run() == (default if recorded is None else recorded)
    assert observed == [default if recorded is None else recorded] * 2


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_restored_masked_values_remain_private_in_requests_and_text(version):
    model = scenario(version, default="fixture-private-default", masked=True)
    restored = "fixture-private-restored"
    model.renpy.exports.roll_forward_info = lambda: restored
    def interact(**kwargs):
        assert model.widgets["owned"].content == restored
        model.ns["_vnf_input_after_draw"]()
        request = model.client.requests[0]
        pending = _build_pending(request)
        assert pending["default"] == "" and pending["masked"] is True
        text = json.dumps(request) + json.dumps(pending) + format_pending_text(pending)
        assert "fixture-private" not in text
        return restored
    model.renpy.ui.interact = interact
    assert model.run() == restored
