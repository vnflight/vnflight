"""The engine's physical slots remain discoverable without reading save pickles."""
from vnflight import lifecycle_handlers
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from engine_inventory import sdk_fact
from vnflight import cli, handlers, mcp
from vnflight.handlers import HandlerContext


def listing(slots, metadata, *, sdk="8.5.2"):
    reads, events = [], []
    def cached(slot):
        def get_json():
            reads.append(slot)
            value = metadata.get(slot)
            if isinstance(value, Exception):
                raise value
            return value
        return NS(get_json=get_json)
    native = dict(location=NS(list=lambda: list(slots)), get_cache=cached, accessed_slots=set())
    for name in ("list_slots", "slot_json"):
        exec(compile(sdk_fact(sdk, "loadsave.py:" + name), "SDK " + sdk, "exec"), native)
    ns = load_shim_functions("_vnf_cmd_saves", namespace=dict(
        renpy=NS(loadsave=NS(**{name: native[name] for name in ("list_slots", "slot_json")})),
        basestring=str, _VNF_NATIVE_DICT_TYPE=dict, _VNF_CONTROL_EXCEPTIONS=(),
        _vnf_text=str, _vnf_receipt=lambda **kw: kw,
        _vnf_client=NS(push_event=events.append)))
    def run(**args):
        ns["_vnf_cmd_saves"]("saves", args)
        return events[-1]
    return run, reads


@pytest.mark.parametrize("sdk", ["6.99.4", "7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2"])
def test_listing_uses_native_api_and_returns_physical_slot_with_display_name(sdk):
    run, reads = listing(["n-012345", "1-1", "_reload-1"],
        {"n-012345": {"_save_name": "A long named checkpoint", "private_extra": "omit"},
         "1-1": {"_save_name": "First checkpoint"}}, sdk=sdk)
    first = run(limit=1)
    assert first["saves"] == [{"slot": "1-1", "name": "First checkpoint"}]
    assert first["total"] == 2 and first["next_offset"] == 1
    assert reads == ["1-1"]  # No metadata reads outside the requested page.
    second = run(offset=1, limit=1)
    assert second["saves"] == [{"slot": "n-012345", "name": "A long named checkpoint"}]
    assert second["next_offset"] is None


def test_unreadable_metadata_keeps_the_slot_discoverable():
    run, _ = listing(["1-1", "2-1"], {"1-1": OSError("locked")})
    assert run()["saves"] == [
        dict(slot="1-1", name="", metadata_unavailable=True), dict(slot="2-1", name="")]


@pytest.mark.parametrize('sdk', ['6.99.4', '7.4.11', '7.5.2', '8.0.3', '8.2.3', '8.5.2'])
def test_unreadable_slot_directory_is_a_failure_instead_of_an_empty_success(sdk):
    class LockedSlots:
        def __iter__(self):
            raise OSError('owned directory temporarily unavailable')
    run, reads = listing(LockedSlots(), {}, sdk=sdk)
    result = run()
    assert result['success'] is False and result['reason'] == 'save_list_unavailable'
    assert 'owned directory temporarily unavailable' in result['error']
    assert 'saves' not in result and not reads


@pytest.mark.parametrize("slot", ["checkpoint", "1", "Résumé", "auto", "quick", "1-1"])
def test_every_listed_physical_slot_loads_verbatim_even_when_page_alias_exists(slot):
    from test_nativeop_load_traces import load_pipeline
    slots = [slot, "1-" + slot]
    run, _ = listing(slots, {})
    rows = run()["saves"]
    assert any(row["slot"] == slot for row in rows)
    ns, events, _, _, _, calls, _ = load_pipeline()
    ns["renpy"].loadsave.list_slots = lambda: slots
    with pytest.raises(Exception) as loaded:
        ns["_vnf_cmd_load"]("load", dict(slot=slot, nonce="physical"))
    assert ns["_vnf_is_load_success_exception"](loaded.value)
    assert calls == [("load", slot)]
    assert not events  # Transfer precedes the native after_load boundary.
    assert ns['_vnf_runtime']._vnf_load_attempt['receipt']['slot'] == slot
    ns['_vnf_after_load_callback']()
    receipts = [event for event in events if event.get('command') == 'load']
    assert len(receipts) == 1 and receipts[0]['success'] is True
    assert receipts[0]['slot'] == slot and receipts[0]['execution_pending'] is False
    assert calls == [("load", slot)]


def test_missing_physical_name_keeps_existing_page_one_shorthand():
    from test_nativeop_load_traces import load_pipeline
    ns, _, _, _, _, calls, _ = load_pipeline()
    with pytest.raises(Exception) as loaded:
        ns["_vnf_cmd_load"]("load", dict(slot="checkpoint", nonce="alias"))
    assert ns["_vnf_is_load_success_exception"](loaded.value)
    assert calls == [("load", "1-checkpoint")]


def test_failed_listing_does_not_guess_a_different_physical_load_target():
    from test_nativeop_load_traces import load_pipeline
    ns, _, _, _, _, calls, _ = load_pipeline()
    def locked():
        raise OSError("temporarily unavailable")
    ns["renpy"].loadsave.list_slots = locked
    with pytest.raises(Exception) as loaded:
        ns["_vnf_cmd_load"]("load", dict(slot="checkpoint", nonce="physical"))
    assert ns["_vnf_is_load_success_exception"](loaded.value)
    assert calls == [("load", "checkpoint")]


@pytest.mark.parametrize("params", [
    {"offset": -1}, {"offset": True}, {"offset": "0"},
    {"limit": 0}, {"limit": 101}, {"limit": 1.5}, {"limit": False}])
def test_invalid_page_never_reaches_engine_or_bridge(params, monkeypatch):
    run, reads = listing([], {})
    assert run(**params)["reason"] == "invalid_arguments"
    assert reads == []
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command",
                        lambda *a, **kw: pytest.fail("invalid page was sent"))
    assert handlers.handle_saves(HandlerContext(client=NS()), params)["reason"] == "invalid_arguments"


def test_mcp_and_cli_expose_a_readonly_listing(monkeypatch, capsys):
    tool = next(row for row in mcp._TOOLS if row["name"] == "saves")
    assert tool["capability"] == "play"
    assert tool["parameters"]["properties"]["limit"]["maximum"] == 100
    run, _ = listing(["n-hash"], {"n-hash": {"_save_name": "A named checkpoint"}})
    sent = []
    def query(ctx, command, params, **kw):
        sent.append((command, kw))
        return dict(run(**kw), read_only=True)
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", query)
    client = NS()
    ctx = HandlerContext(client=client)
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_cli_context", lambda *a: ctx)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    # Keep the test on the actual public handler; presentation ownership itself
    # has separate concurrency coverage.
    monkeypatch.setattr(cli, "handle_tool", lambda ctx, name, params: handlers.handle_saves(ctx, params))
    args = cli.build_parser().parse_args(["saves", "--limit", "1"])
    assert cli.cmd_saves(args, object()) == 0
    output = capsys.readouterr().out
    assert "n-hash" in output and "A named checkpoint" in output
    assert sent == [("saves", {"offset": 0, "limit": 1})]


def test_lost_listing_reply_is_a_failed_read_not_an_uncertain_save(monkeypatch):
    monkeypatch.setattr(lifecycle_handlers, "_run_transport_bounded_command", lambda *a, **kw:
        dict(success=False, transaction_state="acceptance_unknown", outcome_unconfirmed=True))
    result = handlers.handle_saves(HandlerContext(client=NS()), {})
    assert result["read_only"] and result["reason"] == "query_unavailable"
    assert result["mutation_may_have_applied"] is False


@pytest.mark.parametrize("reply", [
    None, dict(success=True, saves=None), dict(success=True, saves=[{}]),
    dict(success=True, saves=[dict(slot="ok", name=12)]),
])
def test_bad_listing_reply_reports_a_failed_read(reply, monkeypatch):
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", lambda *a, **kw: reply)
    result = handlers.handle_saves(HandlerContext(client=NS()), {})
    assert result["reason"] == "invalid_save_list" and result["_tool_error"]
