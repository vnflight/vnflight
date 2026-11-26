"""The CLI's persisted read position follows the client's one timeline rule.

Held story belongs to its game and stream; a diagnostic full read never moves
the read position; an external load keeps an unread ending for the CLI as it
does for a connected client. A recovered back receipt shows its controls only
while its decision is still the live one.
"""

import contextlib
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from vnflight import cli
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import ENDING_ROW_TYPE, format_events
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.lib import ClientState
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def _row(seq, text, kind="narration"):
    return dict(type=kind, _seq=seq, text=text)


def _frame(identity, generation, rows, **extra):
    return 200, dict(instance_id=identity, reset_generation=generation, status="connected",
                     transcript=rows, event_counter=max([r["_seq"] for r in rows] or [0]), **extra)


class _Cli:
    """A real client and session file; scripted /state answers (the last repeats)."""

    def __init__(self, tmp_path, held, frames):
        self.args = SimpleNamespace(json=True, quiet=False, all=True, wait_timeout=0)
        self.client = BridgeClient()
        self.state = ClientState(str(tmp_path), disabled=True)
        self.key = cli._cli_state_key(self.client)
        self.state.set_cursor(self.key, 12)
        self.state.set_deferred_events(self.key, held)
        self.state.set_continuation_metadata(self.key, dict(instance_id="old-run", instance_reset_generation=1))
        self.frames = list(frames)

    def get(self, path, params=None, **kwargs):
        assert path == "/state", path
        code, response = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        if code != 200:
            return code, response
        since = int((params or {}).get("since", 0))
        return code, dict(response, transcript=[r for r in response["transcript"] if r["_seq"] > since])

    @contextlib.contextmanager
    def bound(self):
        with patch.object(cli, "_select_cli_session", return_value=self.client), \
                patch.object(self.client, "_get", self.get):
            yield

    def poll_all(self):
        out = io.StringIO()
        with self.bound(), contextlib.redirect_stdout(out):
            rc = cli.cmd_poll(self.args, self.state)
        return rc, json.loads(out.getvalue())

    def next_read(self):
        with patch.object(self.client, "_get", self.get):
            return [r["text"] for r in self.client.poll()]


def test_game_change_during_full_read_does_not_carry_old_held_story(tmp_path):
    old = _frame("old-run", 1, [_row(12, "OLD deferred story")])
    new = _frame("new-run", 1, [_row(1, "NEW opening story")])
    f = _Cli(tmp_path, [_row(12, "OLD deferred story")], [old, new])
    rc, shown = f.poll_all()
    assert rc == 0 and [r["text"] for r in shown["events"]] == ["NEW opening story"]
    # The new game's stream starts with its own opening; the old game's held
    # row is dropped exactly as a connected client drops it on a new game.
    assert f.next_read() == ["NEW opening story"]
    assert f.state.data[f.key]["instance_id"] == "new-run"


def test_game_replaced_between_full_read_and_poll_shows_the_new_game(tmp_path):
    old = _frame("old-run", 1, [_row(12, "old game")])
    new = _frame("new-run", 1, [_row(1, "new opening")])
    # Binding probe and full read see the old game; the poll sees its replacement.
    f = _Cli(tmp_path, [], [old, old, new])
    rc, shown = f.poll_all()
    texts = [r["text"] for r in shown["events"]]
    assert rc == 0 and "old game" not in texts
    assert "game restarted" in texts[0] and texts[1:] == ["new opening"]
    # JSON readers can tell the notice from story; text output still shows it.
    assert shown["events"][0]["type"] == "game_restarted"
    assert shown["events"][1]["type"] == "narration"
    assert "game restarted" in format_events(shown["events"], colour=False)
    assert f.client.instance_id == "new-run" and f.state.get_cursor(f.key) == 1
    assert f.next_read() == ["new opening"]


def test_full_read_and_poll_of_one_game_merge(tmp_path):
    old = _frame("old-run", 1, [_row(12, "old game")])
    later = _frame("old-run", 1, [_row(12, "old game"), _row(13, "new line")])
    f = _Cli(tmp_path, [], [old, old, later])
    rc, shown = f.poll_all()
    assert (rc, [r["text"] for r in shown["events"]]) == (0, ["old game", "new line"])
    assert f.state.get_cursor(f.key) == 13


def test_failed_full_read_keeps_the_read_position(tmp_path):
    old = _frame("old-run", 1, [_row(11, "already read"), _row(12, "also already read")])
    f = _Cli(tmp_path, [], [old, (503, {"error": "temporarily unavailable"}), old])
    rc, shown = f.poll_all()
    assert rc == 1 and shown["http_status"] == 503
    assert f.state.get_cursor(f.key) == 12
    assert f.next_read() == []


def test_external_load_keeps_an_unread_ending_for_the_cli_as_for_a_connected_client(tmp_path):
    ending = _row(12, "unread ending", ENDING_ROW_TYPE)
    loaded = _frame("old-run", 2, [ending, _row(13, "abandoned"), _row(21, "restored")],
                    timeline_boundary=dict(instance_id="old-run", reset_generation=2, boundary_seq=20))
    f = _Cli(tmp_path, [ending], [loaded])
    with f.bound():
        cli._make_session(f.args, f.state)
        cli_first = [r["text"] for r in f.client.poll()]

    connected = BridgeClient()
    connected.instance_id, connected._instance_reset_generation = "old-run", 1
    connected.cursor, connected._prefetched_events = 12, [ending]
    with patch.object(connected, "_get", return_value=loaded):
        connected.state()
        reference = [r["text"] for r in connected.poll()]
    assert cli_first == reference == ["unread ending"]


def _back_receipt_state(tmp_path, later_label):
    state = GameState(storage_dir=str(tmp_path))

    def frame(label):
        control = dict(type="button", label=label, id=label, index=1, screen="map")
        return dict(screen_content=dict(screens=["map"], texts=[label], buttons=[dict(control)]),
                    game_state=dict(interactions=[control], screen_buttons=[control]))

    assert state.submit_command(dict(name="back", nonce="earlier"))[0]
    cmd = state.consume_command()
    state.push_event(dict(type="command_result", command="back", nonce=cmd["nonce"],
                          success=True, presentation_ready=True, context=dict(context="in_game"),
                          reset_generation=cmd["reset_generation"], instance_id=cmd["instance_id"],
                          pending_request=None, **frame("Enter tavern")))
    if later_label:
        for kind, data in frame(later_label).items():
            state.push_event(dict(type=kind, **data))
    client = BridgeClient()

    def get(path, params=None, timeout=3):
        if path == "/status":
            return 200, {"shim_protocol_version": SHIM_PROTOCOL_VERSION}
        if path == "/transcript":
            return 200, {"transcript": state.get_transcript()}
        return 200, state.get_state(int((params or {}).get("since", 0)))

    def post(path, body, timeout=3):
        ok, message, data = state.observe_command_result(body)
        assert ok, message
        return 200, data

    client._get, client._post = get, post
    return state, client


def test_recovered_back_does_not_present_controls_of_an_earlier_request_free_screen(tmp_path):
    state, client = _back_receipt_state(tmp_path, "Leave port")
    try:
        result = handle_tool(HandlerContext(client, output_format="text"), "back", {"command_nonce": "earlier"})
        assert result.get("success") is True
        assert not result.get("presentation_ready")
        assert "Enter tavern" not in json.dumps(result.get("screen_content") or {})
    finally:
        state._close_log()


def test_recovered_back_still_presents_its_frame_while_it_is_live(tmp_path):
    state, client = _back_receipt_state(tmp_path, None)
    try:
        result = handle_tool(HandlerContext(client, output_format="text"), "back", {"command_nonce": "earlier"})
        assert result.get("presentation_ready") is True
        assert result["screen_content"]["texts"] == ["Enter tavern"]
    finally:
        state._close_log()


def test_full_read_with_wait_shows_the_first_row_that_arrives_after_an_empty_history(tmp_path):
    empty = _frame("old-run", 1, [])
    later = _frame("old-run", 1, [_row(1, "arrived during poll")])
    f = _Cli(tmp_path, [], [empty, empty, later])
    f.state.set_cursor(f.key, 0)
    f.args.wait_timeout = 1
    with patch.object(cli, "_bridge_is_up", return_value=True):
        rc, shown = f.poll_all()
    assert rc == 0 and [e["text"] for e in shown["events"]] == ["arrived during poll"]


def test_full_read_shows_rows_that_arrived_after_its_history_once(tmp_path):
    history = _frame("old-run", 1, [_row(11, "read before"), _row(12, "read before too")])
    later = _frame("old-run", 1, [_row(11, "read before"), _row(12, "read before too"), _row(13, "new row")])
    f = _Cli(tmp_path, [], [history, history, later])
    rc, shown = f.poll_all()
    assert rc == 0
    assert [e["text"] for e in shown["events"]] == ["read before", "read before too", "new row"]
    assert f.state.get_cursor(f.key) == 13


def test_archive_recovery_continues_the_read_position_without_a_false_gap(tmp_path):
    client = BridgeClient()
    key = cli._cli_state_key(client)
    state = ClientState(str(tmp_path))
    state.set_cursor(key, 12)
    state.set_continuation_metadata(key, {"instance_id": "live", "instance_reset_generation": 0})
    state.save()
    closure = {"type": "reservation_ended", "_seq": 13, "process": "gone"}
    archive = dict(instance_id="recovered", reset_generation=0, status="ended",
                   reservation_ended=True, transcript_floor=13, event_counter=13,
                   transcript_floor_reason="archive_recovery", transcript=[closure])
    client._get = lambda path, **kwargs: (200, archive)
    connected = BridgeClient()
    connected._get = client._get
    connected.instance_id, connected._instance_reset_generation, connected.cursor = "live", 0, 12
    connected.state()
    args = SimpleNamespace(json=True, all=False, wait_timeout=0)
    out = io.StringIO()
    with patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_poll(args, ClientState(str(tmp_path))) == 0
    assert json.loads(out.getvalue())["events"] == connected.poll() == [closure]


def test_history_last_follows_story_order_after_a_late_delivery(tmp_path):
    from vnflight.handlers import handle_transcript

    def narration(seq, arrival, text, **extra):
        return dict(type="narration", text=text, _source_id="shim", _source_seq=seq, _seq=arrival, **extra)
    # The bridge accepted line 51 before a recovered backlog of earlier lines.
    rows = [narration(51, 1, "Final line.")] + [
        narration(i, i + 1, "Earlier line %d." % i, late_delivery="connection") for i in range(1, 51)]
    client = BridgeClient()

    def get(path, params=None, **kwargs):
        if path == "/state":
            return 200, dict(instance_id="live", reset_generation=0, status="connected")
        last = int(params["last"])
        return 200, {"transcript": rows[-last:] if last else rows}
    client._get = get
    args = SimpleNamespace(json=True, all=False, first=None, last=1)
    out = io.StringIO()
    with patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_history(args, ClientState(str(tmp_path))) == 0
    assert json.loads(out.getvalue())["events"][0]["text"] == "Final line."
    assert handle_transcript(HandlerContext(client), {"last": 1})["text"].strip() == "Final line."
