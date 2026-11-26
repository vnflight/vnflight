"""adjust offers the by= its digit refusals advise; shim failure records reach inspect output."""
from types import SimpleNamespace as NS

from vnflight import handlers
from vnflight.cli import build_parser
from vnflight.format import _format_inspect_result
from vnflight.mcp import _TOOLS as TOOLS


def _tool(name):
    return next(tool for tool in TOOLS if tool["name"] == name)


def test_adjust_declares_by_in_mcp_and_cli():
    by = _tool("adjust")["parameters"]["properties"]["by"]
    assert by["enum"] == ["auto", "number", "label"]
    args = build_parser().parse_args(["adjust", "4", "60", "--by", "number"])
    assert args.by == "number"


def test_adjust_refuses_unknown_target_mode_before_submission():
    submitted = []
    ctx = NS(client=NS(command=lambda *a, **k: submitted.append(a)))
    result = handlers.handle_adjust(ctx, {"target": "4", "value": 60, "by": "bogus"})
    assert result["reason"] == "invalid_argument" and not submitted
    result = handlers.handle_adjust(ctx, {"target": "Volume", "value": 60, "by": "number"})
    assert result["reason"] == "invalid_target" and not submitted


def test_text_inspect_lists_shim_failures():
    text = _format_inspect_result({
        "success": True,
        "observer_failures": [{"name": "_vnf_scrape_visible_screens", "count": 50, "last_error": "ValueError"}],
        "adapter_hook_failures": [{"hook": "event", "callback": "on_event", "reason": "raised"}],
        "adapter_api_failures": [{"adapter": "demo", "required": 9, "available": 6, "reason": "shim_api_mismatch"}],
    }, colour=False)
    assert "observer _vnf_scrape_visible_screens: failed 50 time(s), last ValueError" in text
    assert "adapter event on_event: raised" in text
    assert "adapter demo disabled: shim_api_mismatch (requires shim API 9, available 6)" in text


def test_mcp_inspect_includes_shim_failure_records():
    sent = []

    def command(name, **kwargs):
        sent.append(name)
        return {"success": True, "observer_failures": [{"name": "record", "count": 3, "last_error": "KeyError"}],
                "adapter_hook_failures": []}
    client = NS(state=lambda **k: {"status": "running"}, state_error=None, command=command,
                slot_prefix=None, bridge_url=None, last_request_id=None)
    out = handlers.handle_inspect(NS(client=client), {})
    assert sent == ["inspect"]
    assert out["observer_failures"] == [{"name": "record", "count": 3, "last_error": "KeyError"}]
    assert "adapter_hook_failures" not in out
