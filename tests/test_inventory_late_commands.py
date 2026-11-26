"""A timed-out command's eventual receipt reaches the ordinary wait frontend."""
from vnflight.cli import _cli_state_key
from argparse import Namespace
import time

import pytest

from session_fixtures import agent_sessions
from vnflight import cli, handlers
from vnflight.client import BridgeClient
from vnflight.format import build_wait_data, format_wait_text
from vnflight.lib import ClientState


@pytest.mark.parametrize("fmt", ["text", "quiet", "json"])
@pytest.mark.parametrize("success", [True, False])
def test_late_save_receipt_is_delivered_once_and_survives_cli_restart(
        agent_sessions, monkeypatch, tmp_path, fmt, success):
    fixture = agent_sessions[0]
    client = fixture.client
    state = fixture.server.slots.get(client.credential.binding.slot_id)
    result = client.command("save", slot="owned-checkpoint", _deadline=time.monotonic() + .3)
    nonce = result["command_nonce"]
    assert result["mutation_may_have_applied"] is True
    assert state.consume_command()["nonce"] == nonce
    saved = ClientState(str(tmp_path / "cli"))
    cli._save_session(client, Namespace(), saved)
    document = ClientState(str(tmp_path / "cli")).data[_cli_state_key(client)]
    assert document["command_receipt_watches"] == {nonce: "save"}
    restored = BridgeClient(client.bridge_url, credential=client.credential)
    restored.cursor = document["cursor"]
    restored.instance_id = document["instance_id"]
    restored._instance_reset_generation = document["instance_reset_generation"]
    restored._command_receipt_watches = document["command_receipt_watches"]
    state.push_event(dict(type="command_result", command="save", nonce=nonce,
                          success=success, slot="owned-checkpoint",
                          error=None if success else "write failed"))
    result = restored.wait(timeout=0)
    rendered = format_wait_text(build_wait_data(result.events), fmt)
    assert rendered["command_results"] == [dict(command="save", nonce=nonce,
        success=success, slot="owned-checkpoint", error=None if success else "write failed")]
    text = handlers.render_tool_result_text(rendered)
    assert nonce in text
    assert ("succeeded" if success else "write failed") in text
    assert not format_wait_text(build_wait_data(restored.wait(timeout=0).events), fmt).get("command_results")
    assert not restored._command_receipt_watches


def test_late_receipt_parked_by_another_command_is_not_discarded(monkeypatch):
    client = BridgeClient("http://127.0.0.1:1")
    client._command_receipt_watches["old"] = "save"
    late = dict(type="command_result", command="save", nonce="old", success=True, _seq=1)
    current = dict(type="command_result", command="progress", nonce="new", success=True, _seq=2)
    monkeypatch.setattr(client, "poll", lambda **kw: client._tag_late_command_receipts([late, current]))
    result = client._wait_command_result("progress", timeout=.1, match=lambda e: e.get("nonce") == "new")
    assert result == current
    assert client._prefetched_events[0]["late_command_result"]
    assert "succeeded" in format_wait_text(build_wait_data(client._prefetched_events))["command_result_note"]


def test_generation_boundary_keeps_receipt_watch_but_rebind_retires_it():
    client = BridgeClient("http://127.0.0.1:1")
    client.instance_id, client._instance_reset_generation = "bridge", 1
    client._command_receipt_watches["old"] = "save"
    client._observe_instance({"instance_id": "bridge", "reset_generation": 2})
    assert client._command_receipt_watches == {"old": "save"}
    client._observe_instance({"instance_id": "replacement", "reset_generation": 1})
    assert client._command_receipt_watches == {}


def test_failed_receipt_read_does_not_retire_a_late_result_watch(monkeypatch):
    client = BridgeClient("http://127.0.0.1:1")
    client._command_receipt_watches["old"] = "save"
    monkeypatch.setattr(client, "_command", lambda *a, **kw: dict(
        command_nonce="old", transaction_state="read_unavailable", error="Read failed"))
    client.command("save", _nonce="old")
    assert client._command_receipt_watches == {"old": "save"}


def test_receipt_without_an_identity_is_not_a_correction():
    client = BridgeClient("http://127.0.0.1:1")
    row = dict(type="command_result", success=True)
    assert client._tag_late_command_receipts([row]) == [row]
