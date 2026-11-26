"""Unbounded CLI waits must print notes before checkpointing their cursor."""
import pytest

from test_cli_shared_runtime import args
from test_handlers import MockClient
from vnflight import cli
from vnflight.format import build_wait_data, format_wait_text


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("event,phrase", [
    ({"type": "command_result", "command": "save", "nonce": "late-save",
      "success": False, "late_command_result": True, "error": "Save was NOT written"}, "NOT written"),
    ({"type": "timed_choice_elapsed", "released": True}, "timer ran out"),
    ({"type": "delivery_gap", "reason": "queue_full", "count": 2}, "transcript gap"),
])
def test_plain_wait_prints_nonstory_notice_once(monkeypatch, capsys, json_mode, event, phrase):
    client = MockClient()
    results = iter([
        format_wait_text(build_wait_data([dict(event, _seq=1)]), "json" if json_mode else "text"),
        {"text": "Next scene", "stream_closed": True},
    ])
    saved = []
    monkeypatch.setattr(cli, "_bridge_is_up", lambda *_: True)
    monkeypatch.setattr(cli, "handle_tool", lambda *_: next(results))
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    monkeypatch.setattr(cli, "_save_session", lambda *_: saved.append(True))
    assert cli._perform_wait(client, args(json=json_mode), object(), None) == 0
    output = capsys.readouterr().out
    assert phrase in output
    assert output.index(phrase) < output.index("Next scene")
    if not json_mode:
        assert output.count(phrase) == 1
    assert len(saved) == 2
