"""MCP adopts only the reservation persisted by its launch child."""
import json
import pytest
from session_fixtures import agent_sessions
from credential_helpers import provision
from vnflight import handlers, lib
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError


def test_shared_admin_state_never_authenticates_playing_client(agent_sessions, monkeypatch, tmp_path):
    fixture = agent_sessions[0]
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path))
    state = lib.ClientState(str(tmp_path))
    state.set_continuation_metadata(fixture.client.bridge_url,
        {"admin_token": fixture.server.slots.admin_token})  # legacy file must be ignored
    state.save()
    unbound = BridgeClient(fixture.client.bridge_url)
    assert unbound.state() == {}
    assert unbound.token is None
    with pytest.raises(CredentialError, match="Raw token"):
        BridgeClient(fixture.client.bridge_url, token=fixture.server.slots.admin_token)
    assert "transcript" in fixture.client.state()


def test_handle_launch_adopts_exact_session_reservation(agent_sessions, monkeypatch):
    fixture = agent_sessions[0]
    client = fixture.client
    runtime = fixture.runtime
    client.session_runtime = runtime
    monkeypatch.setattr(handlers, "_load_config", lambda: {})
    launched = []

    def child(*args, **kwargs):
        assert not any("token" in str(arg) for arg in args)
        new = provision(fixture.server, "new-game")
        launched.append(new)
        binding = new.credential.binding
        def save(document):
            document["reservations"][binding.game_launch_id] = dict(
                game_id="new-game", slot_id=binding.slot_id,
                slot_token=new.token, status="claimed")
            document["active_reservation"] = binding.game_launch_id
        runtime.mutate(save)
        return {"ok": True, "output": json.dumps({"success": True, "slot_id": binding.slot_id})}

    context = handlers.HandlerContext(client, hooks=handlers.Hooks(run_cli=child))
    result = handlers.handle_launch(context, {"game_id": "new-game"})
    assert result.get("ok"), result
    assert client.credential == launched[0].credential
    assert client.token != fixture.server.slots.admin_token
    assert "transcript" in client.state()
    assert client.last_http_status == 200
