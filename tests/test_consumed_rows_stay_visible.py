"""Rows a read consumes reach the agent, whatever that read was for."""
from __future__ import annotations

import argparse
import copy
import json
import threading
import time
from types import SimpleNamespace

import pytest

from host_spec_helpers import ScriptedBridgeClient, _state_with_decision, tree_session
from vnflight import handlers, presented_table, surface_format
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format_primitives import _shell_quoted


@pytest.fixture
def scripted(monkeypatch):
    from scripted_game import install_virtual_host_clock
    clock = install_virtual_host_clock(monkeypatch)
    client = ScriptedBridgeClient()
    return SimpleNamespace(clock=clock, client=client, ctx=handlers.HandlerContext(client=client))


def _text(result):
    return handlers.render_tool_result_text(result)


@pytest.mark.parametrize("state_first", [False, True])
def test_a_load_after_a_restart_keeps_the_unread_ending(state_first):
    game = GameState()
    game._transaction_log_path = None
    serial = iter(range(1, 100))

    def push(**row):
        game.push_event(dict(row, _source_id="s", _source_seq=next(serial)))
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, params=None, timeout=5.0):
        params = params or {}
        if path != "/state":
            return 404, {}
        return 200, copy.deepcopy(game.get_state(since=int(params.get("since", 0)),
                                                 include_transcript=params.get("transcript") != "none"))
    client._get, client._bridge_up = get, True
    client._refresh_dynamic_slot = lambda *a, **k: None
    push(type="narration", text="read line")
    client.poll()
    push(type="narration", text="unread final line")
    push(type="ending", name="Bad end", basis="explicit")
    game.reset(source={"carry_story": True, "_shim_instance": "s"})
    if state_first:
        client.state()  # Reads, but does not poll: the position must survive it.
    push(type="game_resumed", reason="load", restore_id="r1")
    push(type="narration", text="after load")
    client.state()
    rows = client.poll() + client.poll()
    assert "read line" not in [row.get("text") for row in rows]
    assert [row["type"] for row in rows].count("ending") == 1
    assert any("1 unread line(s) from before the load" in str(row.get("text")) for row in rows)
    assert rows[-1]["text"] == "after load"


def test_a_load_after_a_restart_keeps_an_ending_when_nothing_was_shown():
    game, client = GameState(), BridgeClient("http://127.0.0.1:1")
    game._transaction_log_path = None

    def push(serial, **row):
        game.push_event(dict(row, _source_id="s", _source_seq=serial))

    def get(path, params=None, timeout=5.0):
        params = params or {}
        return (404, {}) if path != "/state" else (200, copy.deepcopy(game.get_state(
            since=int(params.get("since", 0)), include_transcript=params.get("transcript") != "none")))
    client._get, client._bridge_up = get, True
    client._refresh_dynamic_slot = lambda *a, **k: None
    push(1, type="narration", text="held line")
    push(2, type="ending", name="Bad end", basis="explicit")
    client._hold_events(client.poll())
    game.reset(source={"carry_story": True, "_shim_instance": "s"})
    client.state()
    assert client._reset_gap_cursor and not client.cursor
    push(3, type="game_resumed", reason="load", restore_id="r1")
    push(4, type="narration", text="after load")
    client.state()
    rows = client.poll() + client.poll()
    assert [row["type"] for row in rows].count("ending") == 1
    assert rows[-1]["text"] == "after load"


_ONCE = {
    "user_choice": (dict(type="user_choice", label="KEEP-ME"), "KEEP-ME"),
    "timer": (dict(type="timed_choice_elapsed", request_id="r1"), "timer ran out"),
    "closed_screen": (dict(type="screen_text", texts=["KEEP-ME"], screens=["notice"]), "KEEP-ME"),
    "one_of_two_closed": (dict(type="screen_text", texts=["KEEP-ME"], screens=["map", "notice"]), "KEEP-ME"),
}


def _click_cellar(scripted, row):
    button = {"id": "b1", "label": "Cellar", "display_label": "Cellar", "type": "nav", "interaction_type": "nav",
              "category": "nav", "screen": "map", "source": "button", "index": 1, "disabled": False,
              "actions": ["Function"]}
    other = dict(button, id="b2", label="Attic", display_label="Attic", index=2)
    surface = {"texts": ["MAP"], "buttons": [button, other], "screens": ["map"], "_seq": 5}
    client = scripted.client
    client.script_state.update(status="playing", screen=surface, instance_id="i", reset_generation=1,
                               game_state={"interactions": [button, other], "_seq": 5})
    client.set_screen(surface)
    own = dict(type="stats_update", changed={"gold": 3}, _seq=11, action_id=1)

    def post(path, body):
        if path == "/command" and body.get("name") == "act":
            nonce = body["nonce"]
            client.push_events(dict(row, _seq=10), own)
            common = dict(action_nonce=nonce, action_id=1, resolved_as="button", interaction_type="nav",
                          label="Cellar", screen="map")
            client.set_transaction(dict(
                common, transaction_state="settled", pending=False, delivery="sent", ok=True, success=True,
                execution_applied=True, click_executed=True, events=[dict(own)], reset_generation=1,
                delivery_cursor=0, delivery_end=1), nonce=nonce)
            return 200, dict(common, ok=True, accepted=True, transaction_state="accepted", pending=True)
    client.post_handler = post
    handlers.handle_tool(scripted.ctx, "state", {})
    return _text(handlers.handle_tool(scripted.ctx, "act", {"target": "Cellar"}))


@pytest.mark.parametrize("kind", sorted(_ONCE))
def test_a_navigation_click_reports_rows_its_state_does_not_repeat(scripted, kind):
    row, expected = _ONCE[kind]
    assert _click_cellar(scripted, row).count(expected) == 1


@pytest.mark.parametrize("state", [None, {}, {"_data": {}}, {"_data": {"_visible_screens": []}}])
def test_a_state_without_a_screen_repeats_no_screen_text(state):
    from vnflight.act_settle_handlers import _state_screens
    from vnflight.client_decisions import filter_rendered_action_receipt_events
    row = dict(type="screen_text", texts=["KEEP-ME"], screens=["notice"])
    assert filter_rendered_action_receipt_events([row], _state_screens(state)) == [row]


def test_awaited_text_names_only_the_screens_that_said_it():
    from types import SimpleNamespace as NS

    from shim_loader import load_shim_functions

    rows, current, showings = [], object(), {"map": object(), "notice": object()}
    emit = load_shim_functions("_vnf_emit_prompt_story", "_vnf_prompt_body_due_tags",
                               "_vnf_modal_delta_texts", "_vnf_prompt_screen_tags", namespace=dict(
        _vnf_called_screen_owner=lambda: "map", _vnf_prompt_showing=showings.get,
        _vnf_client=NS(push_event=rows.append), _vnf_prompt_bodies_shown=[], _vnf_runtime=NS(),
        _vnf_prompt_drawn_action=lambda: 1, _vnf_prompt_context=lambda: (current, [current]),
        _vnf_in_game_menu_context=lambda: False, _VNF_NATIVE_LIST_TYPE=list))["_vnf_emit_prompt_story"]
    shown = [dict(_tag="map", texts=["MAP"]), dict(_tag="notice", texts=["KEEP-ME"])]
    emit(shown[:1], [], ["MAP"], ["map"], [])
    emit(shown, ["notice"], ["MAP", "KEEP-ME"], ["map", "notice"], [("map", "MAP")])
    assert [(row["texts"], row["screens"]) for row in rows] == [(["KEEP-ME"], ["notice"])]


def test_a_navigation_click_does_not_repeat_the_text_of_the_shown_screen(scripted):
    row = dict(type="screen_text", texts=["PANEL-ROW"], screens=["map"])
    assert "PANEL-ROW" not in _click_cellar(scripted, row)


_CONSUMED = {
    "late_save": (dict(type="command_result", command="save", nonce="save-1", success=False,
                       error="Save was NOT written: disk full"), "disk full"),
    "gap": (dict(type="delivery_gap", reason="delivery_rejected", count=137), "137"),
    "late_story": (dict(type="narration", text="KEEP-ME", late_delivery="connection"), "KEEP-ME"),
    "timer": (dict(type="timed_choice_elapsed", request_id="r1"), "timer ran out"),
}


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("kind", sorted(_CONSUMED))
def test_a_refused_number_reports_what_its_wait_consumed(scripted, kind, fmt):
    row, expected = _CONSUMED[kind]
    client = scripted.client
    client._command_receipt_watches["save-1"] = "save"
    client.last_request_id = "menu-1"
    client.presented_decision = dict(request_id="menu-1", choices=None, snapshot=None)
    scripted.clock.after(0.5, lambda: client.push_events(dict(row, _seq=501)))
    result = handlers.handle_tool(scripted.ctx, "act", {"target": "4", "format": fmt})
    assert result["reason"] == "nothing_numbered" and result["ok"] is False
    shown = _text(result) if fmt == "text" else json.dumps(handlers.strip_internal_result_fields(result))
    assert expected in shown
    assert expected not in _text(handlers.handle_tool(scripted.ctx, "wait", {"timeout": 5}))


def test_a_refused_number_with_nothing_consumed_is_a_plain_refusal(scripted):
    scripted.client.last_request_id = "menu-1"
    scripted.client.presented_decision = dict(request_id="menu-1", choices=None, snapshot=None)
    result = handlers.handle_tool(scripted.ctx, "act", {"target": "4"})
    assert result["reason"] == "nothing_numbered" and "wait" not in result


def _screen_menu(labels):
    rows = [{"id": "battle:" + label, "source": "button", "type": "choice", "category": "choices",
             "display_label": label, "label": label, "index": index, "screen": "battle",
             "action_names": ["Return"], "action_strs": ["Return(%d)" % index], "binding_revision": 1}
            for index, label in enumerate(labels, 1)]
    return _state_with_decision({
        "status": "running", "pending_request": None,
        "game_state": {"_seq": 5, "interactions": rows, "screen_buttons": [
            {"id": row["id"], "label": row["label"], "screen": "battle", "_category": "choices",
             "index": row["index"], "actions": ["Return"]} for row in rows]}})


@pytest.mark.parametrize("labels", [
    ["Attack", "Flee"], ["Attack\n(10 MP)", "Flee"], ["Attack\n2: twice", "Flee\n\n---"],
])
@pytest.mark.parametrize("guard", ["0", "1"])
def test_a_label_with_line_breaks_keeps_its_menu_numbered(labels, guard, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_GAME_TEXT_GUARD", guard)
    raw = _screen_menu(labels)
    ctx = tree_session(raw)
    ctx.client.state = lambda *a, **k: copy.deepcopy(raw)
    shown = handlers.handle_tool(ctx, "state", {"brief": False})
    assert ctx.client.presented_decision
    assert not shown.get("binding_guidance")
    assert presented_table.screen_choice_binding(handlers.handle_state(ctx, {"brief": False})) is not None


def test_a_disabled_rows_further_lines_are_not_numbered_rows():
    shown = surface_format.format_pending_text(dict(id="r1", type="choice", choices=[
        dict(index=1, label="Attack"), dict(index=None, label="Locked\n3: needs a key", disabled=True),
        dict(index=2, label="Flee\nnow")]))
    assert "    3: needs a key" in shown.splitlines()
    assert presented_table._formatted_pending_labels({"pending": shown}) == ["attack", "flee now"]


def test_different_further_lines_are_different_labels():
    def shown(*labels):
        raw = dict(id="r1", type="choice", choices=[dict(index=i, label=label) for i, label in enumerate(labels, 1)])
        return presented_table._formatted_pending_labels({"pending": surface_format.format_pending_text(raw)})
    assert shown("Attack\n(10 MP)", "Flee") != shown("Attack\n(20 MP)", "Flee")
    assert len(shown("Attack\n2: twice", "Flee")) == 2


@pytest.mark.parametrize("labels", [["Attack", "Flee"], ["Attack\n(10 MP)", "Flee"]])
def test_an_answered_menu_is_not_shown_again(labels):
    raw = dict(id="r1", type="choice", choices=[dict(index=i, label=label) for i, label in enumerate(labels, 1)])
    client = SimpleNamespace(last_request_id="r1", last_choices=None, last_actionable_snapshot=None,
                             _acted_request_id=None, state=lambda: {})
    rendered = {"pending": surface_format.format_pending_text(raw), "_data": {"_pending_raw": raw, "pending": raw}}
    handlers._bind_returned_pending(SimpleNamespace(client=client), rendered, acted_request_id="r1")
    assert "pending" not in rendered


@pytest.mark.parametrize("label", ["Pay $5", 'Say "Hello"', "a `tick`", "C:\\x", "It's fine"])
def test_a_suggested_label_is_one_shell_word(label):
    import shlex
    assert shlex.split(_shell_quoted(label)) == [label]
    assert _shell_quoted("It's $5") == '"It\'s \\$5"'
    assert _shell_quoted("It's C:\\Camp") == '"It\'s C:\\Camp"'  # The same word in PowerShell.


def test_a_final_receipt_survives_the_restart_its_act_caused():
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox
    from test_shim_input_settings_spec import (
        _snc_close_outbox_client, _snc_prepare_retired_outbox, _snc_spawn_successor_outbox)

    def receipt(nonce, pending):
        return dict(type="command_result", command="act", nonce=nonce, success=True, execution_pending=pending)
    with shim_outbox_client() as base:
        old = _snc_prepare_retired_outbox(base, [
            receipt("n1", True), "said before", receipt("n1", False),
            dict(type="game_resumed", reason="load", restore_id="r"), receipt("n2", False)])
        new, sent = _snc_spawn_successor_outbox(old)
        try:
            new._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(row["type"] == "game_started" for row in sent))
            kept = [row for row in sent if row["type"] == "command_result"]
            # Not the provisional one, nor one from beyond the boundary.
            assert [(row["nonce"], row["execution_pending"]) for row in kept] == [("n1", False)]
            assert kept[0]["_source_id"] == old._source_id and kept[0]["_shim_instance"] == new._source_id
            assert sent.index(kept[0]) < [row["type"] for row in sent].index("game_started")
            assert not new._critical_event_items
        finally:
            _snc_close_outbox_client(new)


@pytest.mark.parametrize("floor, trimmed", [((40, "trim"), True), ((1, None), False), ((40, "reset"), False)])
@pytest.mark.parametrize("as_json", [False, True])
def test_history_from_the_start_says_when_the_start_is_gone(monkeypatch, capsys, floor, trimmed, as_json):
    from vnflight import cli
    session = SimpleNamespace(transcript=lambda last: [dict(type="narration", text="Line forty.", _seq=40)],
                              transcript_floor=floor)
    monkeypatch.setattr(cli, "_make_session", lambda *a, **k: session)
    args = argparse.Namespace(json=as_json, quiet=False, verbose=False, last=None, first=5, all=False)
    assert cli.cmd_history(args, None) == 0
    out = capsys.readouterr().out
    assert "Line forty." in out
    assert (json.loads(out).get("history_trimmed", False) if as_json else "were trimmed" in out) is trimmed


def test_a_file_held_for_a_second_does_not_fail_the_write(tmp_path):
    from vnflight.credentials import _replace_private_file
    source, target = tmp_path / "new", tmp_path / "held"
    source.write_text("new", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    reader = open(target, encoding="utf-8")  # Blocks replacement on Windows.
    timer = threading.Timer(1.0, reader.close)
    timer.start()
    try:
        _replace_private_file(source, target)
    finally:
        timer.join()
    assert target.read_text(encoding="utf-8") == "new"


def test_an_unwritable_session_still_leaves_the_claim_naming_the_process(monkeypatch):
    from vnflight import launch_execution
    claimed = []

    def refuse(_change):
        raise PermissionError("held")
    monkeypatch.setattr(launch_execution, "_mutate_install_claim",
                        lambda runtime, identity, **changes: claimed.append(changes))
    with pytest.raises(PermissionError):
        launch_execution.record_plan_spawn(SimpleNamespace(mutate=refuse), "id", {"pid": 7})
    assert claimed == [{"launcher": {"pid": 7}}]


def test_a_briefly_unreadable_shim_is_not_reported_as_changed(tmp_path, monkeypatch):
    from vnflight import lib
    shim = tmp_path / "vnflight.rpy"
    shim.write_text("x = 1\n", encoding="utf-8")
    expected = lib._shim_fingerprint(shim)
    failures = [PermissionError("held"), PermissionError("held")]
    real = type(shim).read_text

    def read(self, *args, **kwargs):
        if self == shim and failures:
            raise failures.pop()
        return real(self, *args, **kwargs)
    monkeypatch.setattr(type(shim), "read_text", read)
    monkeypatch.setattr(lib, "time", SimpleNamespace(sleep=lambda _s: None, time=time.time))
    assert lib._shim_fingerprint(shim) == expected and not failures


def _screen(text, screen, labels=(), story=True):
    row = {"type": "narration", "text": text, "source": "screen_text", "_screen_tags": [screen]}
    return {"story": [row] if story else [], "_screen_texts": [text], "_screen_text_owners": [screen], "_live_prompt_screens": [screen],
            "buttons": [{"index": n, "label": label, "type": "choice", "screen": screen, "source": "button"}
                        for n, label in enumerate(labels, 1)]}


@pytest.mark.parametrize("read_twice", [False, True])
@pytest.mark.parametrize("line_first", [False, True])
def test_a_card_that_closed_by_itself_is_story_in_json(read_twice, line_first):
    from vnflight.format import format_wait_text
    from vnflight.wait_reconcile import _adopt_render, _adopt_render_keeping_story
    def read(data):
        return dict(format_wait_text(data, fmt="json"), _data=data)
    line = {"story": [{"type": "narration", "text": "You took the river."}], "_live_prompt_screens": []}
    fork = _screen("Which way now?", "fork", ("River", "Hill"))
    reads = [_screen("Chapter two", "card")] + [_screen("Chapter two", "card", story=False)] * read_twice
    reads += [line, fork] if line_first else [fork]
    result = {}
    _adopt_render(result, read(reads[0]))
    assert result["screen_text"] == ["Chapter two"] and not result.get("story")
    for data in reads[1:]:
        _adopt_render_keeping_story(result, read(data))
    told = [row["text"] for row in result["story"]]
    assert told == ["Chapter two"] + ["You took the river."] * line_first
    assert result["screen_text"] == ["Which way now?"]


def test_a_row_of_a_screen_that_is_still_up_is_no_closed_card():
    from vnflight.settle import _other_screen_shown
    before = {"_data": _screen("Pick a route", "fork", ("River", "Hill"))}
    now = dict(_screen("Pick a rou", "fork", ("River", "Hill")), story=_screen("Gold +2", "hud")["story"])
    assert _other_screen_shown({"_data": now}, before)
    assert not _other_screen_shown({"_data": dict(now, _live_prompt_screens=["fork", "hud"])}, before)


@pytest.mark.parametrize("ending, told", [
    ({"stream_closed": True}, True), ({"_closure_pending": True}, True), ({"_title_boundary": True}, True), ({}, False)])
def test_the_last_card_before_the_game_ends_is_story_in_json(ending, told):
    from vnflight.format import format_wait_text
    from vnflight.wait_reconcile import _adopt_render, _adopt_render_keeping_story
    card = _screen("Final chapter", "card")
    last = dict({"story": [{"type": "narration", "text": "The End."}]}, **ending)  # Names no screens.
    result = {}
    _adopt_render(result, dict(format_wait_text(card, fmt="json"), _data=card))
    _adopt_render_keeping_story(result, dict(format_wait_text(last, fmt="json"), _data=last))
    assert [row["text"] for row in result["story"]] == ["Final chapter"] * told + ["The End."]


@pytest.mark.parametrize("texts, input_open", [
    (("3 seconds", "2 seconds", "3 seconds"), False), (("  Chapter 1 ", "  Chapter 1 "), False), (("Name?", "Name?"), True)])
def test_new_text_on_an_open_screen_is_not_story_in_json(texts, input_open):
    from vnflight.format import build_state_data, build_wait_data, format_wait_text
    from vnflight.wait_handlers import _merge_newer_render
    from vnflight.wait_reconcile import _merge_decision_data
    result = {}
    for turn, text in enumerate(texts):
        request = {"type": "input_request", "id": "r1", "prompt": text} if input_open else None
        state = {"interaction_serial": 45, "awaited_screens": ["fork"], "modal_texts_by_screen": {"fork": [text]}, "_seq": 20}
        events = [{"type": "screen_text", "texts": [text], "screens": ["fork"], "_seq": 20}] if not turn else []
        data = build_wait_data(events, pending=request)
        _merge_decision_data(data, build_state_data(
            {"status": "playing", "game_state": state, "pending_request": request}), replace_pending=input_open)
        _merge_newer_render(result, dict(format_wait_text(data, fmt="json"), _data=data), keep_story=bool(turn))
    assert not result.get("story")


def _told(text, screen):
    return dict(_screen(text, screen), _screen_texts=[], _screen_text_owners=[], _live_prompt_screens=[])


@pytest.mark.parametrize("question, between, new", [
    ("Which way now?", _screen("Chapter two", "card"), True),
    ("Which way now?", _told("Chapter two", "card"), True),  # Closed before this read.
    # The answered screen redrawn while it closes, or a HUD row, is no other screen.
    ("Which way now?", _screen("Which", "fork"), False),
    ("Which way now?", _told("Loading", "fork"), False),
    ("Which way now?", _screen("", "card"), False),
    # The very question that was answered may still be the old frame.
    ("Which way?", _screen("Chapter two", "card"), False),
    ("Which way?", _told("Gold +2", "hud"), False),
])
def test_the_same_labels_after_a_card_are_a_new_question(question, between, new):
    from vnflight.settle import _ActSettleObserver, rendered_action_surface_signature
    before = {"_data": _screen("Which way?", "fork", ("River", "Hill"))}
    after = {"_data": _screen(question, "fork", ("River", "Hill"))}
    settle = _ActSettleObserver(pre_surface_sig=rendered_action_surface_signature(before), story_entry=False,
                                rescrape_expected=False, pre_rendered=before)
    assert not settle.evidence({"_data": between}, sampled_game_state=None).surface_changed
    assert settle.evidence(after, sampled_game_state=None).surface_changed is new
