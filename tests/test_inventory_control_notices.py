"""External deadlines notify the agent without silently handing away control."""
import pytest

from vnflight.format import build_wait_data, format_event, format_wait_text
from vnflight.handlers import _merge_newer_render, _carry_delivery_gaps, render_tool_result_text


@pytest.mark.parametrize("fmt", ["text", "brief", "full", "json"])
@pytest.mark.parametrize("kind", ["external_timeout", "choices_filtered"])
def test_control_notices_survive_every_frontend_and_later_empty_settlement(fmt, kind):
    event = dict(type=kind, request_id="owned", _seq=7)
    data = build_wait_data([event])
    rendered = format_wait_text(data, fmt)
    expected = format_event(event, colour=False, quiet=True)
    assert expected and rendered["control_notice"] == expected
    assert rendered["control_notices"] == data["control_notices"]
    assert expected in render_tool_result_text(rendered)
    _merge_newer_render(rendered, {}, keep_story=False)
    assert expected in render_tool_result_text(rendered)
    _carry_delivery_gaps(rendered, format_wait_text(data, fmt))
    assert len(rendered["control_notices"]) == 1
