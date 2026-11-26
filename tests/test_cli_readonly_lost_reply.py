"""A lost reply to a CLI read-only query is a failed read to retry (exit 1),
never an unconfirmed action (exit 3) with a nonce to chase."""
from argparse import Namespace

import pytest

from session_fixtures import agent_sessions  # noqa: F401
from vnflight import cli


@pytest.mark.parametrize("verb", ["inspect", "progress"])
@pytest.mark.parametrize("json_mode", [True, False])
def test_lost_query_reply_is_a_failed_read(agent_sessions, monkeypatch, capsys, verb, json_mode):
    client = agent_sessions[0].client
    game = agent_sessions[0].server.slots.get(client.credential.binding.slot_id)
    game.push_event({'type': 'context', 'context': 'in_game'})  # no shim consumes commands
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    rc = getattr(cli, "cmd_" + verb)(
        Namespace(json=json_mode, graph=False, verify=False, focus=False, quiet=False), object())
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "Retry" in out and "read-only" in out or "Retry this query" in out
    assert "do not submit a fresh retry" not in out.lower()
    assert verb not in dict(getattr(client, "_command_receipt_watches", {})).values()
