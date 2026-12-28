"""Owned offline fixtures for 68a1411: load-skip notices and repeated waits. Transport is a sequence-filtering fake."""
from format_helpers import patch_text_interface
from argparse import Namespace
from unittest.mock import patch

import pytest

from vnflight import cli
from vnflight.client import BridgeClient
from vnflight.format import build_wait_data, format_wait_text
from test_session_runtime import running_bridge  # noqa: F401


def test_load_wait_text_keeps_distinct_story_occurrences(capsys):
    def story(seq, text):
        data = build_wait_data([dict(type="narration", text=text, _seq=seq)], None, False)
        response = format_wait_text(data, fmt="text")
        response["_data"] = data
        return response

    client = BridgeClient("http://127.0.0.1:1")
    client.is_up = lambda: True
    args = Namespace(json=False, quiet=False, verbose=False, wait=True, slot="synthetic",
                     timeout=0)
    # The successful load carries an initial line from its coherent frame.
    # The following wait consumes a second occurrence with different text.
    first = dict(story(4, "A lighthouse."), success=True, slot="synthetic")
    second = story(5, "A light")
    assert cli._render_cli_tool_result_text(second).strip() in cli._render_cli_tool_result_text(first)
    assert "_story_render_sections" in second
    with patch.object(cli, "_make_session", return_value=client), \
            patch.object(cli, "_save_session"), \
            patch.object(cli, "handle_tool", side_effect=[first, second]):
        assert cli.cmd_load(args, None) == 0
    printed = capsys.readouterr().out
    assert printed.count("A light") == 2, printed


def load_and_poll(initial_cursor, *, held=(), already_shown=(), rows=()):
    client = BridgeClient("http://127.0.0.1:1")
    client.instance_id, client._instance_reset_generation, client.cursor = "game", 1, initial_cursor
    client._hold_events(list(held))
    # The scoped transaction path uses this ledger and leaves the ordinary cursor in place.
    assert client.claim_undelivered_action_events(list(already_shown)) == list(already_shown)
    restored = dict(instance_id="game", reset_generation=2, status="running",
                    restoration=dict(instance_id="game", reset_generation=2, boundary_seq=10, ready=True))
    def get(path, params=None, **kwargs):
        assert path == "/state"
        since = int((params or {}).get("since", 0))
        return 200, dict(restored, transcript=[row for row in rows if row["_seq"] > since])
    client._get = get
    client._observe_instance(restored)
    return client.poll(timeout=0, one_shot=True)


def test_load_gap_excludes_line_already_delivered_by_scoped_read():
    line = dict(type="narration", _seq=8, action_id=3, text="Already shown.")
    marker = dict(type="game_resumed", reason="load", _seq=10)
    events = load_and_poll(7, already_shown=[line], rows=[line, marker])
    assert events == [marker], events


def test_load_gap_includes_parked_unread_line():
    line = dict(type="narration", _seq=8, text="Never shown.")
    marker = dict(type="game_resumed", reason="load", _seq=10)
    events = load_and_poll(8, held=[line], rows=[line, marker])
    assert any(event.get("event_gap") and "1 unread line" in event["text"] for event in events), events


def test_load_gap_counts_unfetched_unread_line():
    line = dict(type="narration", _seq=8, text="Never shown.")
    marker = dict(type="game_resumed", reason="load", _seq=10)
    events = load_and_poll(7, rows=[line, marker])
    assert any(event.get("event_gap") and "1 unread line" in event["text"] for event in events), events


def test_wait_loop_prints_a_repeated_identical_story_line_each_time(capsys):
    # The CLI loop's "same round again" check must not hide story: the same
    # words on a new line (an "..." twice) are two lines.
    def story(seq, text):
        data = build_wait_data([dict(type="narration", text=text, _seq=seq)], None, False)
        response = format_wait_text(data, fmt="text")
        response["_data"] = data
        response["_ended_by"] = "idle"
        return response

    client = BridgeClient("http://127.0.0.1:1")
    args = Namespace(json=False, quiet=False, verbose=False)
    rounds = [story(4, "..."), story(5, "...")]
    with patch.object(cli, "_cli_context", return_value=None), \
            patch.object(cli, "_save_session"), \
            patch.object(cli, "_slot_access_denied", return_value=None), \
            patch.object(cli, "_bridge_is_up", return_value=True), \
            patch.object(cli, "handle_tool", side_effect=lambda *a: rounds.pop(0) if rounds else {}):
        cli._perform_wait(client, args, None, 1.0)
    assert capsys.readouterr().out.count("...") == 2


# The same accounting through a reset-generation
# change, for parked and unfetched rows, and the ledger of scoped reads.

def _generation_change_poll(cursor, held=()):
    transcript = [dict(type="narration", text="parked unread line 13", _seq=13),
                  dict(type="narration", text="parked unread line 14", _seq=14),
                  dict(type="narration", text="game_resumed etc", _seq=20),
                  dict(type="dialogue", who="B", text="after load", _seq=21)]
    state = dict(instance_id="I1", reset_generation=3, transcript_floor=1, event_counter=21,
                 timeline_boundary=dict(boundary_seq=20, instance_id="I1", reset_generation=3))
    client = BridgeClient("http://127.0.0.1:1")
    client._refresh_dynamic_slot = lambda: None
    client.instance_id, client._instance_reset_generation, client.cursor = "I1", 2, cursor
    client._hold_events([dict(row) for row in transcript[:2] if row["_seq"] in held])
    client._get = lambda path, params=None, timeout=None: (200, dict(
        state, transcript=[r for r in transcript if r["_seq"] > int((params or {}).get("since", 0))]))
    return client.poll(timeout=0, include_prefetched=True, one_shot=True)


def test_parked_and_unfetched_rows_before_a_load_are_both_reported():
    for events in (_generation_change_poll(14, held=(13, 14)), _generation_change_poll(12)):
        gaps = [e for e in events if e.get("event_gap")]
        assert len(gaps) == 1 and "2 unread line(s)" in gaps[0]["text"], events
        assert [e["_seq"] for e in events if not e.get("event_gap")] == [20, 21]


def test_rows_a_scoped_read_delivered_are_not_counted_as_skipped():
    client = BridgeClient("http://127.0.0.1:1")
    client._refresh_dynamic_slot = lambda: None
    client.instance_id, client._instance_reset_generation, client.cursor = "I1", 2, 10
    client._record_delivered_action_events([(5, 11), (5, 12)])
    client._abandoned_story_floor = 20
    transcript = [dict(type="dialogue", who="A", text="seen line one", _seq=11, action_id=5),
                  dict(type="narration", text="seen line two", _seq=12, action_id=5),
                  dict(type="dialogue", who="B", text="after load", _seq=20)]
    client._get = lambda path, params=None, timeout=None: (200, dict(
        instance_id="I1", reset_generation=2, transcript=transcript, transcript_floor=1, event_counter=20))
    client._observe_instance = lambda data: False
    events = client.poll(timeout=0, include_prefetched=False, one_shot=True)
    assert [e.get("text") for e in events] == ["after load"], events


# Notices are not lines, loads accumulate, the CLI keeps
# the count between calls.


_URL = 'http://127.0.0.1:18385'


def _row(seq, kind="narration", **extra):
    return dict(type=kind, _seq=seq, text="line {}".format(seq), **extra)


def _restored(generation, boundary):
    return {"instance_id": "i1", "reset_generation": generation,
            "restoration": {"instance_id": "i1", "reset_generation": generation,
                            "boundary_seq": boundary, "ready": True}}


def _poll_after(client, generation, boundary, floor, rows):
    state = dict(_restored(generation, boundary), status="running",
                 transcript_floor=floor, transcript_floor_reason="reset", transcript=rows)
    client._get = lambda path, params=None, timeout=0: (200, state)
    return client.poll(timeout=0, one_shot=True)


def _bound_client(cursor):
    from credential_helpers import scripted_credential
    from vnflight.client import BridgeClient
    client = BridgeClient(_URL, credential=scripted_credential(_URL))
    client.instance_id, client._instance_reset_generation, client.cursor = "i1", 1, cursor
    return client

def _gaps(events):
    return [e["text"] for e in events if e.get("event_gap")]


def test_back_to_back_loads_keep_the_first_loads_skipped_lines():
    client = _bound_client(870)
    client._hold_events([_row(seq) for seq in range(860, 871)])     # 11 parked unread
    client._observe_instance(_restored(2, 871))
    client._observe_instance(_restored(3, 880))                     # no read in between
    gaps = _gaps(_poll_after(client, 3, 880, 860, [_row(880)]))
    assert gaps == ["[vnflight: 11 unread line(s) from before the load were skipped.]"], gaps


def test_an_undelivered_notice_is_delivered_not_counted_as_a_line():
    client = _bound_client(870)
    client._hold_events([_row(seq) for seq in range(860, 871)])
    client._observe_instance(_restored(2, 871))
    events = _poll_after(client, 2, 871, 860, [_row(871)])
    assert _gaps(events) == ["[vnflight: 11 unread line(s) from before the load were skipped.]"]
    client._hold_events(events)            # parked, not shown, when load 2 comes
    client.cursor = 871
    client._observe_instance(_restored(3, 880))
    gaps = _gaps(_poll_after(client, 3, 880, 860, [_row(880)]))
    assert gaps == ["[vnflight: 11 unread line(s) from before the load were skipped.]"], gaps


def test_cli_keeps_the_skipped_count_between_calls(tmp_path, monkeypatch):
    from vnflight.lib import ClientState
    state = ClientState(str(tmp_path))
    args = Namespace(bridge="http://127.0.0.1:1", slot="synthetic", session_file=None)
    first = BridgeClient("http://127.0.0.1:1")
    first.instance_id, first._instance_reset_generation, first.cursor = "game", 2, 9
    first._abandoned_story_floor, first._load_parked_unread = 10, [7, 8]
    cli._write_session(first, args, state)
    second = BridgeClient("http://127.0.0.1:1")
    monkeypatch.setattr(cli, "_select_cli_session", lambda a, s: second)
    session = cli._make_session(args, state)
    assert session._load_parked_unread == [7, 8]
    from vnflight.reader_continuation import _CLIENT_FIELDS
    assert "_load_parked_unread" in _CLIENT_FIELDS


def test_load_wait_prints_only_the_changed_note_of_a_running_timed_choice(capsys):
    # The same restored menu with a timer note
    # whose remaining time moved on printed the menu twice.
    menu = "--- CHOICE REQUIRED ---\n  1: Fight\n  2: Flee"
    data = {"pending": {"id": "m1", "type": "choice"}}
    # With --wait the load's reply defers its screen (handlers._dispatch_tool):
    # only the wait shows the menu, with its current timer note.
    first = dict(success=True, slot="synthetic")
    second = dict(pending=menu, _data=data, _ended_by="decision",
                  pacing_guidance="This decision has about 6.0 seconds remaining; the game timer is running.")
    client = BridgeClient("http://127.0.0.1:1")
    client.is_up = lambda: True
    args = Namespace(json=False, quiet=False, verbose=False, wait=True, slot="synthetic", timeout=0)
    with patch.object(cli, "_make_session", return_value=client), \
            patch.object(cli, "_save_session"), \
            patch.object(cli, "handle_tool", side_effect=[first, second]):
        assert cli.cmd_load(args, None) == 0
    printed = capsys.readouterr().out
    assert printed.count("CHOICE REQUIRED") == 1, printed
    assert "6.0 seconds" in printed, printed


# The agent's own load, through the real load
# handler and bridge, reports unread story it drops, as an external load does.

def test_own_load_reports_parked_unread_story(running_bridge, monkeypatch):  # noqa: F811
    from vnflight import format as vf, handlers
    from scripted_game import Game
    patch_text_interface(monkeypatch, ["mcp"])
    g = Game(running_bridge, "own-load-skip", monkeypatch)
    try:
        g.ev("narration", text="Read line.")
        handlers.handle_tool(g.ctx, "wait", {"timeout": 1})
        for text in ("Unread one.", "Unread two.", "Unread three."):
            g.ev("narration", text=text)
        # An act without wait read these ahead and parked them for the next wait.
        g.client._hold_events(g.client.poll())

        def load(game, command):
            nonce = command["nonce"]
            game.ev("game_resumed", reason="load", restore_id="restore", command_nonce=nonce)
            game.ev("command_result", command="load", nonce=nonce, success=True, slot="1-first",
                    restore_id="restore", presentation_ready=False)
            game.ev("narration", text="Restored line.")
            game.ev("load_ready", restore_id="restore", command_nonce=nonce,
                    screen_content={"screens": [], "texts": [], "main_menu": False, "buttons": []},
                    game_state={}, pending_request=None)
        g.script["load"] = load
        result = handlers.handle_tool(g.ctx, "load", {"slot": "1-first"})
        text = handlers.render_tool_result_text(result)
        follow = handlers.render_tool_result_text(handlers.handle_tool(g.ctx, "wait", {"timeout": 2}))
        both = text + "\n" + follow
        assert both.count("3 unread line(s) from before the load were skipped") == 1, both
        assert "Unread one." not in both
    finally:
        g.close()


# One notice per load, counting held and unfetched
# rows, delivered with the first reply even when no new row follows.

def _own_load_client(rows, held, cursor):
    client = BridgeClient("http://127.0.0.1:1")
    client.instance_id, client._instance_reset_generation, client.cursor = "game", 1, cursor
    client._hold_events(list(held))
    restored = dict(instance_id="game", reset_generation=2, status="running",
                    restoration=dict(instance_id="game", reset_generation=2, boundary_seq=10, ready=True))
    client._get = lambda path, params=None, **kw: (200, dict(
        restored, transcript=[r for r in rows if r["_seq"] > int((params or {}).get("since", 0))]))
    return client, restored


def test_one_load_gives_one_notice_for_held_and_unfetched_rows():
    held = dict(type="narration", _seq=7, text="held unread")
    unfetched = dict(type="narration", _seq=8, text="unfetched unread")
    marker = dict(type="game_resumed", reason="load", _seq=10)
    after = dict(type="narration", _seq=11, text="after load")
    client, restored = _own_load_client([held, unfetched, marker, after], [held], 7)
    client._observe_instance(restored)
    client.reconcile_after_load({"success": True, "_load_boundary": 10})
    notice = client.take_load_skip_notice()            # handle_load's
    assert notice and "2 unread line(s)" in notice["text"], notice
    events = client._take_held_events() + client.poll(timeout=0, one_shot=True)
    assert not [e for e in events if e.get("event_gap")], events
    assert [e.get("text") or e["type"] for e in events] == ["game_resumed", "after load"]


def test_a_pending_notice_goes_out_even_when_nothing_new_is_read():
    client, restored = _own_load_client([dict(type="game_resumed", reason="load", _seq=10)], [], 10)
    client._load_parked_unread = [7, 8]
    events = client.poll(timeout=0, one_shot=True)
    assert [e["text"] for e in events if e.get("event_gap")] == [
        "[vnflight: 2 unread line(s) from before the load were skipped.]"]


# The notice's read goes past held rows (a late
# correction, rows already fetched past the boundary) and adds nothing twice.

def test_a_held_late_correction_does_not_split_the_notice():
    held7 = dict(type="narration", _seq=7, text="held unread")
    rows = [held7, dict(type="narration", _seq=8, text="unfetched unread"),
            dict(type="game_resumed", reason="load", _seq=10), dict(type="narration", _seq=11, text="after load")]
    client, restored = _own_load_client(rows, [held7], 7)
    client._observe_instance(restored)
    correction = dict(type="command_result", command="save", nonce="n1", late_command_result=True,
                      _seq=6, success=False)
    client._hold_events([correction])
    client.reconcile_after_load({"success": True, "_load_boundary": 10})
    notice = client.take_load_skip_notice()
    assert notice and "2 unread line(s)" in notice["text"], notice
    reply = client._take_held_events()
    assert correction in reply
    assert not [e for e in client.poll(timeout=0, one_shot=True) if e.get("event_gap")]


def test_rows_already_held_past_the_boundary_are_not_delivered_twice():
    held7 = dict(type="narration", _seq=7, text="held unread")
    marker = dict(type="game_resumed", reason="load", _seq=10)
    after = dict(type="narration", _seq=11, text="after load")
    client, restored = _own_load_client(
        [held7, dict(type="narration", _seq=8, text="unfetched unread"), marker, after], [held7], 7)
    client._observe_instance(restored)
    client._hold_events([marker, after])
    client.reconcile_after_load({"success": True, "_load_boundary": 10})
    notice = client.take_load_skip_notice()
    assert notice and "2 unread line(s)" in notice["text"], notice
    reply = [e.get("text") or e["type"] for e in client._take_held_events()]
    assert reply == ["game_resumed", "after load"], reply
    assert client.poll(timeout=0, one_shot=True) == []


# Dropping the repeated restored menu must not
# drop the round's other news (a retrying or suspended transport, its exit code).

@pytest.mark.parametrize("state", ["retrying", "suspended"])
def test_load_wait_reports_fresh_transport_on_an_unchanged_menu(capsys, state):
    menu = {"pending": "--- CHOICE REQUIRED ---\n  1: Continue", "_data": {"pending": {"id": "m1", "type": "choice"}}}
    load = dict(success=True, slot="owned")  # --wait: the load's reply defers its screen.
    after = dict(menu, transport={"state": state}, _ended_by="decision")
    session = BridgeClient("http://127.0.0.1:1")
    session.is_up = lambda: True
    args = Namespace(json=False, quiet=False, verbose=False, wait=True, slot="owned", timeout=0)
    with patch.object(cli, "_make_session", return_value=session), patch.object(cli, "_save_session"), \
            patch.object(cli, "handle_tool", side_effect=[load, after]):
        rc = cli.cmd_load(args, None)
    assert rc == (1 if state == "suspended" else 0)
    printed = capsys.readouterr().out
    assert "Transport:" in printed, printed
    assert printed.count("CHOICE REQUIRED") == 1, printed


# The agent's own load passes through an intermediate
# reset generation whose restoration record still describes the previous load.
# A read landing there must not drop the held unread story uncounted.

_OLD_STORY = [dict(type="narration", text="Beta line.", _seq=174, action_id=7),
              dict(type="narration", text="Tail one.", _seq=178, action_id=7),
              dict(type="narration", text="Tail two.", _seq=180, action_id=7)]
_NEW_ROWS = [dict(type="game_resumed", reason="load", _seq=188),
             dict(type="command_result", command="load", nonce="N", success=True, restore_id="R2", _seq=190),
             dict(type="choice_request", id="menu", choices=["Open gate", "Leave"], _seq=191)]
_PREVIOUS = dict(boundary_seq=143, instance_id="I1", reset_generation=6, restore_id="R1", command_nonce="old",
                 ready=True, applied=True)
_FINAL = dict(boundary_seq=188, instance_id="I1", reset_generation=8, restore_id="R2", command_nonce="N",
              ready=True, applied=True, slot="1-restored")


@pytest.mark.parametrize("steps", [
    [(6, _PREVIOUS, _OLD_STORY), (8, _FINAL, _OLD_STORY + _NEW_ROWS)],
    [(6, _PREVIOUS, _OLD_STORY), (7, _PREVIOUS, _OLD_STORY), (8, _FINAL, _OLD_STORY + _NEW_ROWS)],
], ids=["6-8", "6-7-8"])
def test_own_load_notice_survives_the_intermediate_generation(steps):
    client = BridgeClient("http://127.0.0.1:1")
    client._refresh_dynamic_slot = lambda: None
    client.instance_id, client._instance_reset_generation, client.cursor = "I1", 6, 173
    feed = list(steps)

    def get(path, params=None, timeout=None):
        generation, restoration, rows = feed.pop(0) if len(feed) > 1 else feed[0]
        since = int((params or {}).get("since", 0))
        return 200, dict(instance_id="I1", reset_generation=generation, transcript_floor=1,
                         event_counter=max(r["_seq"] for r in rows), restoration=restoration,
                         timeline_boundary=restoration, status="running",
                         transcript=[dict(r) for r in rows if r["_seq"] > since])
    client._get = get
    result = client._wait_load_ready("N", 3.0)
    assert result.get("success") and result.get("_load_boundary") == 188
    notice = client.take_load_skip_notice()
    assert notice and "3 unread line(s)" in notice["text"], notice
