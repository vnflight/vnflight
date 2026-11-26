"""CLI reads: a lost `set KEY` reply is a failed read; history --json keeps story rows."""
import json
from argparse import Namespace

from vnflight import cli


def args(**values):
    return Namespace(**dict({"json": True, "quiet": False, "verbose": False}, **values))


def test_lost_set_query_reply_is_a_failed_read(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", lambda *a: object())
    monkeypatch.setattr(cli, "_cli_context", lambda *a, **k: object())
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    seen = []
    def handle(ctx, name, params):
        seen.append(params)
        return {"ok": False, "success": False, "acceptance_unknown": True,
                "mutation_may_have_applied": True, "command_nonce": "n1"}
    monkeypatch.setattr(cli, "handle_tool", handle)
    rc = cli.cmd_set(args(key="auto_skip_single_choice", value=None, profile=None, debug_json=True), object())
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["mutation_may_have_applied"] is False and out["read_only"] is True
    assert "_transport_deadline" in seen[0]


def test_history_json_last_n_counts_story_rows_not_receipts(monkeypatch, capsys):
    events = [{"type": "narration", "text": "Line one.", "_seq": 1},
              {"type": "narration", "text": "Line two.", "_seq": 2}] + [
             {"type": "command_result", "command": "set", "nonce": "n%d" % i, "success": True, "_seq": 3 + i}
             for i in range(3)]
    session = Namespace(transcript=lambda *a, **k: list(events))
    monkeypatch.setattr(cli, "_make_session", lambda *a: session)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    rc = cli.cmd_history(args(last=2, first=None, all=False), object())
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and [event.get("text") for event in out["events"]] == ["Line one.", "Line two."]


def test_history_json_all_and_diag_stay_raw(monkeypatch, capsys):
    events = [{"type": "narration", "text": "Line one.", "_seq": 1},
              {"type": "command_result", "command": "set", "nonce": "n1", "success": True, "_seq": 2}]
    session = Namespace(transcript=lambda *a, **k: list(events))
    monkeypatch.setattr(cli, "_make_session", lambda *a: session)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    monkeypatch.setattr(cli, "_diag_events_enabled", lambda args: True)
    assert cli.cmd_history(args(last=None, first=None, all=True), object()) == 0
    out = json.loads(capsys.readouterr().out)
    assert [event["type"] for event in out["diag_events"]] == ["narration", "command_result"]
