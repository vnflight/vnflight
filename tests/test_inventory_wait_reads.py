"""A raw diagnostic read and a zero-wait never silently consume story."""
from vnflight.cli import _cli_state_key
from argparse import Namespace
import time

import pytest

from session_fixtures import agent_sessions
from vnflight import cli
from vnflight.client import BridgeClient
from vnflight.lib import ClientState


def test_zero_wait_reads_the_current_bridge_once(agent_sessions, monkeypatch):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "narration", "text": "Already available."})
    reads = []
    original = client._get
    def get(path, **kw):
        reads.append(path)
        return original(path, **kw)
    monkeypatch.setattr(client, "_get", get)
    result = client.wait(timeout=0)
    assert any(event.get("text") == "Already available." for event in result.events)
    assert reads.count("/state") == 1


@pytest.mark.parametrize("all_history", [False, True])
def test_cli_poll_preserves_new_story_for_wait_across_a_restart(agent_sessions, monkeypatch, tmp_path, all_history):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "narration", "text": "Earlier."})
    client.poll()
    game.push_event({"type": "narration", "text": "Next story."})
    state = ClientState(str(tmp_path))
    args = Namespace(wait_timeout=0, all=all_history, json=True, quiet=False, verbose=False)
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    assert cli.cmd_poll(args, state) == 0
    saved = ClientState(str(tmp_path)).data[_cli_state_key(client)]
    restored = BridgeClient(client.bridge_url, credential=client.credential)
    restored.cursor = saved["cursor"]
    restored._prefetched_events = ClientState(str(tmp_path)).get_deferred_events(
        _cli_state_key(client))
    delivered = restored.wait(timeout=0).events
    assert [row["text"] for row in delivered if row.get("type") == "narration"] == ["Next story."]
    # Raw poll moves forward independently and cannot replay the parked story.
    assert cli.cmd_poll(args, state) == 0
    if not all_history:
        assert client._prefetched_events == delivered
