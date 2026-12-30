"""Silence is not absence, and a once-sent row, note or receipt survives a merge."""
import json
import socket
import threading
from types import SimpleNamespace as NS

import pytest

from handler_suite_helpers import mock_credential_session  # noqa: F401  (autouse)
from host_spec_helpers import MockWaitResult
from test_handlers import MockClient
from vnflight import handlers, launch_execution, session_runtime as sr
from vnflight.credentials import Principal
from vnflight.wait_format import _format_wait_text_core
from vnflight.wait_handlers import _mark_rendered_receipt, _merge_newer_render
from vnflight.wait_reconcile import _carry_outage_note

URL = "http://127.0.0.1:9"


def silent(*args, **kw):
    raise sr.BridgeUnanswered("silent")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(sr.time, "sleep", lambda seconds: None)


@pytest.mark.parametrize("partial", [b"", b"HTTP/1.1 "])
def test_a_dropped_reply_is_not_an_absent_bridge(partial):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = "http://127.0.0.1:" + str(listener.getsockname()[1])

        def drop():
            peer = listener.accept()[0]
            peer.recv(4096)
            peer.sendall(partial)
            peer.close()
        worker = threading.Thread(target=drop, daemon=True)
        worker.start()
        with pytest.raises(sr.BridgeUnanswered):
            sr.probe_bridge(url)
        worker.join(5)
    assert sr.probe_bridge(url) is None


def test_a_closing_bridge_is_gone_on_the_next_try(monkeypatch):
    replies = iter([silent, lambda: None])
    monkeypatch.setattr(sr, "probe_bridge", lambda url: next(replies)())
    assert sr._probe_patiently(URL) is None
    monkeypatch.setattr(sr, "probe_bridge", silent)
    with pytest.raises(sr.BridgeUnanswered):
        sr._probe_patiently(URL)


@pytest.mark.parametrize("private", [False, True])
def test_only_a_private_silent_bridge_is_ended(monkeypatch, tmp_path, private):
    record = tmp_path / "owner.json"
    record.write_text(json.dumps(dict(version=1, bridge_url=URL, bridge_launch_id="bridge", private=private,
                                      process=dict(pid=1, created_at=1))), encoding="utf-8")
    ended, empty = [], dict(reservations={})
    monkeypatch.setattr(sr, "_bridge_owner_path", lambda path: record)
    monkeypatch.setattr(sr, "probe_bridge", silent)
    monkeypatch.setattr(sr, "terminate_owned_process", lambda process: ended.append(process) or True)
    monkeypatch.setattr(sr, "cleanup_private_runtime", lambda *args: True)
    runtime = NS(path=tmp_path / "session.json", binding=NS(bridge_url=URL, bridge_launch_id="bridge"),
                 credentials=NS(admin=None), principal=Principal.OPERATOR,
                 reconcile_reservations=lambda: empty, refresh=lambda: empty)
    if private:
        sr.stop_session_bridge(runtime)
    else:
        with pytest.raises(sr.BridgeUnanswered):
            sr.stop_session_bridge(runtime)
    assert len(ended) == private


def test_cleanup_is_not_abandoned_while_the_bridge_is_silent(monkeypatch):
    record = dict(cleanup_pending=True, status="ended", slot_id=1)
    monkeypatch.setattr(sr, "probe_bridge", silent)
    monkeypatch.setattr(launch_execution, "abandon_plan", lambda *args, **kw: None)
    runtime = NS(principal=Principal.OPERATOR, selected=lambda key: ("one", record),
                 reconcile_reservations=lambda **kw: None, binding=NS(bridge_url=URL, bridge_launch_id="bridge"),
                 mutate=lambda change: pytest.fail("Recorded an abandonment"))
    with pytest.raises(sr.BridgeUnanswered):
        sr.abandon_unverified_cleanup(runtime, "one")


def test_no_bridge_is_started_beside_a_silent_one(monkeypatch, tmp_path):
    monkeypatch.setattr(sr, "probe_bridge", silent)
    monkeypatch.setattr(sr, "start_session_bridge", lambda *args: pytest.fail("Started a second bridge"))
    with pytest.raises(sr.BridgeBusy):
        sr.open_session(bridge_url=URL, create=True, environment=dict(VNFLIGHT_DATA_DIR=str(tmp_path)))


def test_a_receipt_without_a_label_does_not_hide_the_named_one():
    ctx = NS(client=NS(rendered_receipts=[]))

    def receipt(label):
        result = dict(transaction=dict(action_nonce="one", transaction_state="settled", resolved_as="choice",
                                       success=True, resolved_label=label))
        _mark_rendered_receipt(ctx, result)
        return result.get("_receipt_rendered_before")
    assert [receipt(None), receipt("East"), receipt("East")] == [None, None, True]


@pytest.mark.parametrize("text, kept", [("Yes", True), ("Are you sure? Yes or no.", False), ("Second line", False)])
def test_a_short_closed_line_is_not_mistaken_for_panel_text(text, kept):
    data = dict(_overlay_active=True, _screen_texts=["Are you sure? Yes or no.", "First line\nSecond line"],
                story=[dict(type="narration", source="screen_text", text=text, _screen_tags=["closed"])])
    assert (text in str(_format_wait_text_core(data).get("text") or "")) is kept


def rejected(newer):
    result = dict(ok=True, text="First.")
    _merge_newer_render(result, newer, keep_story=True, adopt_state=False)
    return result


@pytest.mark.parametrize("tags", [["closed"], None])
def test_a_rejected_follow_up_keeps_text_only_its_closed_screen_showed(tags):
    row = dict(type="narration", source="screen_text", text="A note.", **(dict(_screen_tags=tags) if tags else {}))
    result = rejected(dict(ok=True, text="A note.", _data=dict(story=[row])))
    assert ("A note." in result["text"]) is bool(tags) and "First." in result["text"]


@pytest.mark.parametrize("fmt", ["text", "quiet"])
@pytest.mark.parametrize("event, kept", [
    (dict(type="narration", text="Obtain the key at noon."), True),
    (dict(type="screen_text", texts=["Obtain the key at noon."], screens=["notice"]), True),
    (dict(type="screen_text", texts=["Obtain the key at noon."]), False)])
def test_an_act_keeps_a_closed_notice_when_the_next_choice_opens(monkeypatch, fmt, event, kept):
    client = MockClient()
    client._act_result = dict(ok=True, resolved_as="button", interaction_type="other", screen="map")
    rows = [dict(label=name, screen="map", actions=["Jump"]) for name in ("Mill", "Pier")]
    current = dict(status="running", screen=dict(buttons=rows))
    choice = dict(status="waiting_for_input", pending_request=dict(type="choice_request", id="mill",
                                                                   choices=["Approach", "Return"]))
    client._wait_result, wait = MockWaitResult(events=[dict(event, _seq=15)], screen=current["screen"]), client.wait

    def once(*args, **kw):
        reply = wait(*args, **kw)
        client._wait_result = MockWaitResult(screen=current["screen"])
        return reply
    client.wait = once
    states = [current] * 3 + [choice] * 2
    client._state = current
    client.state = lambda: states.pop(0) if states else choice
    result = handlers.handle_tool(handlers.HandlerContext(client=client), "act", dict(target="1", wait=True, format=fmt))
    assert "Approach" in str(result.get("pending"))
    assert handlers.render_tool_result_text(result).count("Obtain the key at noon.") == kept


def test_a_rejected_follow_up_keeps_its_outage_note():
    result = rejected(dict(ok=True, warning="Broke off.", _outage_reported=True, _outage_note="Broke off."))
    assert result["warning"] == "Broke off." and result["_outage_reported"] is True


@pytest.mark.parametrize("newer, kept", [(dict(ok=False), True), (dict(_state_unavailable=True), True), (dict(ok=True), False)])
def test_a_second_failed_read_does_not_clear_the_outage(newer, kept):
    result = dict(warning="Broke off.", _outage_reported=True, _outage_note="Broke off.")
    _carry_outage_note(result, newer)
    assert (result.get("warning") == "Broke off.") is kept
