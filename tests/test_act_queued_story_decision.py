"""An action reply that shows a live decision also shows the story queued before it.

The timed observation is acknowledged only by the reply that shows the
decision, so a timed choice cannot run out before the reader sees it. MCP and
CLI compose the same reply.
"""

import contextlib
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from vnflight import cli, handlers
from vnflight.client import BridgeClient
from vnflight.format import format_wait_text
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.lib import ClientState

TIMED = dict(id="timed-gate", mode="real_time", start="observed", held=True,
             observed=False, remaining=3, timer_count=1, countdown=False)


def _client(calls):
    client = BridgeClient()
    live = dict(instance_id="live", reset_generation=0, command_replay_epoch=0,
                game_state={"timed_choice": TIMED}, status="connected")
    client._get = lambda path, **kwargs: (200, live)

    def send(name, arguments, nonce, **pins):
        calls.append(name)
        return SimpleNamespace(ok=True)
    client._send_command = send
    return client


LINE = dict(type="narration", _seq=11, text="Before the choice.")
BOOKKEEPING = dict(type="command_result", _seq=12)
SCREEN_TEXT = dict(type="screen_content", _seq=10, texts=["A notice slides in."],
                   passive_overlay_delta=["A notice slides in."])
EARLIER_DECISION = dict(type="choice_request", _seq=9, id="earlier",
                        choices=[{"index": 1, "label": "Earlier"}])


def _settle(fmt, parked=(LINE, BOOKKEEPING)):
    def act(ctx, args):
        # The settle composed the successor and left these rows parked.
        ctx.client._prefetched_events = [dict(row) for row in parked]
        successor = format_wait_text({"timed_choice": TIMED}, fmt=fmt)
        successor.update(ok=True, pending={"type": "choice", "choices": [{"index": 1, "label": "Open gate"}]})
        return successor
    return act


def test_cli_act_shows_queued_story_and_the_timed_choice_it_acknowledges(tmp_path):
    calls = []
    client = _client(calls)
    args = SimpleNamespace(json=True, target="Enter", wait=True, timeout=1)
    out = io.StringIO()
    with patch.dict(handlers._HANDLERS, act=_settle("json")), \
            patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_act(args, ClientState(str(tmp_path))) == 0
    shown = json.loads(out.getvalue())
    assert calls == ["timed_observed"]
    assert [row["text"] for row in shown["story"]] == ["Before the choice."]
    assert shown["pending"]["choices"][0]["label"] == "Open gate"
    assert "wait" not in (shown.get("warning") or "")
    # Only the story moved; bookkeeping stays for the next read.
    assert [e["type"] for e in client._prefetched_events] == ["command_result"]


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_mcp_act_reply_shows_queued_story_with_the_decision(fmt):
    calls = []
    client = _client(calls)
    with patch.dict(handlers._HANDLERS, act=_settle(fmt)):
        result = handle_tool(HandlerContext(client, output_format=fmt), "act",
                             {"target": "Enter", "format": fmt})
    story = result.get("text") if fmt == "text" else json.dumps(result.get("story"))
    assert "Before the choice." in story
    assert result["pending"]
    assert calls == ["timed_observed"]


@pytest.mark.parametrize("parked", [(SCREEN_TEXT, LINE), (EARLIER_DECISION, LINE)],
                         ids=["screen_text", "earlier_decision"])
def test_cli_act_never_acknowledges_a_timed_choice_it_then_withholds(tmp_path, parked):
    calls = []
    client = _client(calls)
    args = SimpleNamespace(json=True, target="Enter", wait=True, timeout=1)
    out = io.StringIO()
    with patch.dict(handlers._HANDLERS, act=_settle("json", parked)),             patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_act(args, ClientState(str(tmp_path))) == 0
    shown = json.loads(out.getvalue())
    assert calls == []  # The timer stays held for the read that shows the choice.
    assert "pending" not in shown and shown["story_continues"] is True
    assert "wait" in shown["warning"]
    assert client._prefetched_events  # Kept for that read.


@pytest.mark.parametrize("parked", [(SCREEN_TEXT, LINE), (EARLIER_DECISION, LINE)],
                         ids=["screen_text", "earlier_decision"])
def test_mcp_act_keeps_a_timed_choice_held_while_rows_stay_queued(parked):
    calls = []
    client = _client(calls)
    with patch.dict(handlers._HANDLERS, act=_settle("json", parked)):
        result = handle_tool(HandlerContext(client, output_format="json"), "act",
                             {"target": "Enter", "format": "json"})
    assert calls == []
    assert result["timed_choice"]["observation_submitted"] is False
    assert "has not started" in result["pacing_guidance"]
    if parked[0] is EARLIER_DECISION:
        # The reply is left as composed: nothing is merged past the fence.
        assert not result.get("story")
        assert len(client._prefetched_events) == 2


def test_an_earlier_parked_decision_keeps_the_reply_unchanged():
    client = SimpleNamespace(_prefetched_events=[
        dict(type="choice_request", _seq=9, id="earlier"),
        dict(type="narration", _seq=10, text="Later line.")])
    ctx = SimpleNamespace(client=client, output_format="text")
    result = {"ok": True, "text": "Act story", "pending": "1. Open gate"}
    assert handlers._show_queued_story_before_decision(ctx, {}, result) == (result, True)
    assert len(client._prefetched_events) == 2


NOTICE = dict(type="notification", _seq=10, text="Bell sounds.")
ANSWER = dict(type="narration", _seq=11, text="You answer it.")


def _queued_story(client):
    from vnflight.format import build_wait_data
    return [row["text"] for row in build_wait_data(client._prefetched_events, None, False).get("story", [])]


def test_cli_act_takes_only_the_chronological_prefix_of_queued_rows(tmp_path):
    calls = []
    client = _client(calls)
    args = SimpleNamespace(json=True, target="Enter", wait=True, timeout=1)
    out = io.StringIO()
    with patch.dict(handlers._HANDLERS, act=_settle("json", (NOTICE, ANSWER))), \
            patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_act(args, ClientState(str(tmp_path))) == 0
    shown = json.loads(out.getvalue())
    # The notice comes first and cannot join the reply, so neither does the
    # line after it; the next wait reads both, in order, before the choice.
    assert not shown.get("story") and "pending" not in shown
    assert _queued_story(client) == ["[Notification] Bell sounds.", "You answer it."]
    assert calls == []


@pytest.mark.parametrize("parked, joined, queued", [
    ((NOTICE, ANSWER), [], ["[Notification] Bell sounds.", "You answer it."]),
    ((LINE, dict(SCREEN_TEXT, _seq=12), dict(ANSWER, _seq=13)), ["Before the choice."], ["You answer it."]),
], ids=["notice_first", "line_then_screen_text"])
def test_mcp_act_takes_only_the_chronological_prefix_of_queued_rows(parked, joined, queued):
    calls = []
    client = _client(calls)
    with patch.dict(handlers._HANDLERS, act=_settle("json", parked)):
        result = handle_tool(HandlerContext(client, output_format="json"), "act",
                             {"target": "Enter", "format": "json"})
    assert [row["text"] for row in result.get("story") or []] == joined
    assert [t for t in _queued_story(client) if t in queued] == queued
    assert calls == []  # Rows still precede the choice: its timer stays held.


def _settle_at(fmt, parked, decision_seq):
    def act(ctx, args):
        ctx.client._prefetched_events = [dict(row) for row in parked]
        successor = format_wait_text({"timed_choice": TIMED}, fmt=fmt)
        successor.update(ok=True, pending={"type": "choice", "choices": [{"index": 1, "label": "Open gate"}]},
                         _pending_raw={"type": "choice_request", "id": "gate", "_seq": decision_seq})
        return successor
    return act


AFTER_MENU = dict(type="narration", _seq=41, text="Explanation pushed after the menu.")


def test_cli_act_shows_a_decision_whose_queued_rows_come_after_it(tmp_path):
    calls = []
    client = _client(calls)
    args = SimpleNamespace(json=True, target="Enter", wait=True, timeout=1)
    out = io.StringIO()
    with patch.dict(handlers._HANDLERS, act=_settle_at("json", (AFTER_MENU,), 40)), \
            patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_act(args, ClientState(str(tmp_path))) == 0
    shown = json.loads(out.getvalue())
    assert shown["pending"]["choices"][0]["label"] == "Open gate"
    assert "Earlier story" not in (shown.get("warning") or "")
    assert calls == ["timed_observed"]
    assert client._prefetched_events == [AFTER_MENU]  # Later story, for the next read.


def test_mcp_act_acknowledges_a_decision_whose_queued_rows_come_after_it():
    calls = []
    client = _client(calls)
    with patch.dict(handlers._HANDLERS, act=_settle_at("json", (AFTER_MENU,), 40)):
        result = handle_tool(HandlerContext(client, output_format="json"), "act",
                             {"target": "Enter", "format": "json"})
    assert calls == ["timed_observed"]
    assert result["timed_choice"]["observation_submitted"] is True
    assert "has not started" not in result["pacing_guidance"]
    assert not result.get("story")


PURSE = dict(type="narration", _seq=10, text="You find a purse.")
GOLD = dict(type="stats_update", _seq=11, changed={"gold": 15}, previous={"gold": 10}, stats={"gold": 15})
ITEM = dict(type="inventory_update", _seq=11, inventory=[{"name": "Purse"}], changed=[{"name": "Purse"}])
EYES = dict(type="narration", _seq=12, text="The merchant eyes you.")


@pytest.mark.parametrize("change", [GOLD, ITEM], ids=["stats", "inventory"])
def test_a_queued_stat_or_item_change_ends_the_prefix_in_story_order(change):
    calls = []
    client = _client(calls)
    with patch.dict(handlers._HANDLERS, act=_settle_at("text", (PURSE, change, EYES), 40)):
        result = handle_tool(HandlerContext(client, output_format="text"), "act",
                             {"target": "Enter", "format": "text"})
    assert "You find a purse." in result["text"] and "merchant" not in result["text"]
    assert [e["_seq"] for e in client._prefetched_events] == [11, 12]
    assert calls == [] and "pending" not in result  # The change and line come first.


def test_mcp_act_withholds_an_untimed_menu_behind_queued_rows_as_the_cli_does(tmp_path):
    def act(ctx, args):
        ctx.client._prefetched_events = [dict(NOTICE), dict(ANSWER)]
        reply = format_wait_text({}, fmt="json")
        reply.update(ok=True, pending={"type": "choice", "choices": [{"index": 1, "label": "Open gate"}]},
                     _pending_raw={"type": "choice_request", "id": "gate", "_seq": 40})
        return reply
    client = _client([])
    with patch.dict(handlers._HANDLERS, act=act):
        mcp = handle_tool(HandlerContext(client, output_format="json"), "act",
                          {"target": "Enter", "format": "json"})
    assert "pending" not in mcp and mcp["story_continues"] is True
    assert "Earlier story is queued" in mcp["warning"]
    assert client.presented_decision is None
    cli_client = _client([])
    out = io.StringIO()
    with patch.dict(handlers._HANDLERS, act=act), \
            patch.object(cli, "_select_cli_session", return_value=cli_client), contextlib.redirect_stdout(out):
        assert cli.cmd_act(SimpleNamespace(json=True, target="Enter", wait=True, timeout=1),
                           ClientState(str(tmp_path))) == 0
    shown = json.loads(out.getvalue())
    assert "pending" not in shown and shown["warning"] == mcp["warning"]


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_a_refused_action_leaves_queued_story_alone(tmp_path, frontend):
    def act(ctx, args):
        ctx.client._prefetched_events = [dict(LINE)]
        reply = format_wait_text({}, fmt="text")
        reply.update(ok=False, error="No choice matches 'Enter'.", transaction_state="rejected",
                     reason="no_match", pending={"type": "choice", "choices": [{"index": 1, "label": "Open gate"}]},
                     _pending_raw={"type": "choice_request", "id": "gate", "_seq": 40})
        return reply
    client = _client([])
    with patch.dict(handlers._HANDLERS, act=act):
        if frontend == "mcp":
            result = handle_tool(HandlerContext(client, output_format="text"), "act",
                                 {"target": "Enter", "format": "text"})
            shown = result.get("text") or ""
        else:
            out = io.StringIO()
            with patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
                cli.cmd_act(SimpleNamespace(json=False, quiet=False, target="Enter", wait=True, timeout=1),
                            ClientState(str(tmp_path)))
            shown = out.getvalue()
    assert "Before the choice." not in shown
    assert client._prefetched_events == [LINE]


@pytest.mark.parametrize("flag", [dict(outcome_unconfirmed=True), dict(acceptance_unknown=True)],
                         ids=["unconfirmed", "acceptance_unknown"])
@pytest.mark.parametrize("frontend", ["mcp", "cli"])
def test_unconfirmed_replies_keep_the_withhold(tmp_path, flag, frontend):
    calls = []
    client = _client(calls)

    def act(ctx, args):
        ctx.client._prefetched_events = [dict(NOTICE), dict(ANSWER)]
        reply = format_wait_text({"timed_choice": TIMED}, fmt="json")
        reply.update(ok=True, pending={"type": "choice", "choices": [{"index": 1, "label": "Open gate"}]},
                     _pending_raw={"type": "choice_request", "id": "gate", "_seq": 40}, **flag)
        return reply
    with patch.dict(handlers._HANDLERS, act=act):
        if frontend == "mcp":
            shown = handle_tool(HandlerContext(client, output_format="json"), "act",
                                {"target": "Enter", "format": "json"})
        else:
            out = io.StringIO()
            with patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
                cli.cmd_act(SimpleNamespace(json=True, target="Enter", wait=True, timeout=1),
                            ClientState(str(tmp_path)))
            shown = json.loads(out.getvalue())
    assert "pending" not in shown and calls == []
    assert "Earlier story is queued" in shown["warning"]


def test_state_does_not_bind_or_acknowledge_a_decision_behind_a_queued_stat_change():
    calls = []
    client = _client(calls)
    live = dict(instance_id="live", reset_generation=0, command_replay_epoch=0, status="connected",
                game_state={"timed_choice": TIMED}, transcript=[], event_counter=40,
                pending_request={"type": "choice_request", "id": "gate", "_seq": 40,
                                 "choices": [{"index": 1, "label": "Open gate", "sensitive": True}]})
    client._get = lambda path, **kwargs: (200, live)
    client.cursor = 5
    client._prefetched_events = [dict(GOLD)]
    ctx = HandlerContext(client, output_format="json")
    state = handle_tool(ctx, "state", {"format": "json"})
    assert not state.get("pending") and client.presented_decision is None and calls == []
    refused = handle_tool(ctx, "act", {"target": "1", "format": "json", "timeout": 1, "result_timeout": 1})
    assert refused["reason"] == "unread_story" and "wait" in refused["error"]


@pytest.mark.parametrize("row, withheld", [
    (dict(type="delivery_gap", _seq=10, reason="fast_skip", count=3), True),
    (dict(type="stats_update", _seq=10, baseline=True, stats={"gold": 15}), False),
], ids=["delivery_gap", "stats_baseline"])
def test_act_and_state_judge_a_queued_row_by_what_wait_renders(row, withheld):
    calls = []
    live = dict(instance_id="live", reset_generation=0, command_replay_epoch=0, status="connected",
                game_state={"timed_choice": TIMED}, transcript=[], event_counter=40,
                pending_request={"type": "choice_request", "id": "gate", "_seq": 40,
                                 "choices": [{"index": 1, "label": "Open gate", "sensitive": True}]})
    act_client = _client(calls)
    with patch.dict(handlers._HANDLERS, act=_settle_at("json", (row,), 40)):
        act = handle_tool(HandlerContext(act_client, output_format="json"), "act",
                          {"target": "Enter", "format": "json"})
    state_client = _client(calls)
    state_client._get = lambda path, **kwargs: (200, live)
    state_client.cursor = 5
    state_client._prefetched_events = [dict(row)]
    state = handle_tool(HandlerContext(state_client, output_format="json"), "state", {"format": "json"})
    assert ("pending" not in act) is withheld
    assert (not state.get("pending")) is withheld
    assert (calls == []) is withheld  # Neither acknowledges a timer it withholds.
