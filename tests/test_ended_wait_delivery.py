"""An already-read ending remains visible to a bounded wait."""
from session_fixtures import agent_sessions
from credential_helpers import provision
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
import json
import urllib.request
import time
import sys
import pytest
from vnflight import cli


def _quit(fixture):
    client = fixture.client
    fixture.server.keep_alive = True
    transport = fixture.server.slots.get(client.credential.binding.slot_id)._shim_transport
    request = urllib.request.Request(client._url("/event"),
        data=json.dumps({"type": "process_exiting", "reason": "quit",
            "_shim_instance": transport.instance, "_source_lane": "story",
            "_source_seq": transport.positions.get("story", 0) + 1}).encode(),
        headers={"Content-Type": "application/json", "X-VNFlight-Shim-Token": fixture.shim_client.fixture_shim_token,
                 "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION)})
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
    deadline = time.monotonic() + 5
    while fixture.server.slots.get(client.credential.binding.slot_id) is not None:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_empty_ended_poll_yields_to_wait_lifecycle_check(monkeypatch, agent_sessions):
    client = agent_sessions[0].client
    reads = []

    def get(path, **kwargs):
        reads.append(path)
        return 200, {"status": "ended", "transcript": [], "event_counter": 0}

    monkeypatch.setattr(client, "_get", get)
    client.poll(timeout=0.3)
    assert reads == ["/state"]


def test_timed_wait_reports_previously_delivered_closure(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "context", "context": "in_game"})
    game.push_event({"type": "narration", "text": "The last line."})
    game.push_event({"type": "ending", "basis": "inferred"})
    _quit(fixture)
    events = client.poll()
    assert [event.get("type") for event in events][-3:] == ["ending", "process_exiting", "reservation_ended"]

    # The rows were read once; the closure stays known to a bounded wait.
    result = client.wait(timeout=2)
    assert result.stream_closed is True
    assert result.events == []


def test_final_story_survives_quit_without_any_act(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "narration", "text": "A final farewell."})
    assert not game._act_transactions
    _quit(fixture)

    result = client.wait(timeout=2)
    assert result.stream_closed
    assert any(event.get("text") == "A final farewell." for event in result.events)
    state = client.state()
    assert state["reservation_ended"]
    assert state["pending_request"] is None
    assert state["screen"] is None
    assert fixture.server.slots.get(client.credential.binding.slot_id) is None
    assert client._post("/act", {"target": "1", "nonce": "late"})[0] == 410
    for route in ("/action", "/command"):
        assert client._get(route)[0] == 403  # Agent credentials never consume shim work.
        from credential_helpers import shim_request
        assert shim_request(fixture.shim_client, 'GET', client._url(route))[0] == 410
    assert client._post("/reset", {})[0] == 410

    other = provision(fixture.server, "other")
    assert other._request("GET", client._url("/state"))[0] == 403
    assert other.state().get("reservation_ended") is not True
    assert client.wait(timeout=2).events == []


def test_pruned_final_story_refuses_instead_of_empty_success(agent_sessions):
    fixture = agent_sessions[0]
    client = fixture.client
    fixture.server.slots.get(client.credential.binding.slot_id).push_event(
        {"type": "narration", "text": "Final."})
    _quit(fixture)
    fixture.server.slots._MAX_TRANSACTION_ARCHIVES = 0
    fixture.server.slots._prune_transaction_archives()
    code, body = client._get("/state")
    assert code == 410
    assert body["error"] == "result_unavailable"


def test_cli_wait_after_process_exit_delivers_final_story(monkeypatch, capsys, agent_sessions):
    from vnflight import diagnostics
    # The real bridge has a separate process/output stream. This fixture embeds
    # it beside the CLI, so route its asynchronous diagnostics to a separate sink.
    messages = []
    monkeypatch.setattr(diagnostics, 'write_line', messages.append)
    fixture = agent_sessions[0]
    for key, value in fixture.environment.items():
        monkeypatch.setenv(key, value)
    game = fixture.server.slots.get(fixture.client.credential.binding.slot_id)
    game.push_event({"type": "narration", "text": "Goodbye from the closing game."})
    _quit(fixture)
    monkeypatch.setattr(sys, "argv", ["vnflight", "--json", "wait", "--timeout", "2"])
    capsys.readouterr()  # Discard the in-process bridge's startup/quit log.
    assert cli.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert "Goodbye from the closing game." in json.dumps(result)
    assert "owner session for cleanup" not in json.dumps(result)


@pytest.mark.parametrize("field", ["bridge_launch_id", "registration_launch_id"])
def test_final_story_requires_matching_archive_identity(agent_sessions, field):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "narration", "text": "Private final line."})
    _quit(fixture)
    setattr(game, field, "different-launch")
    code, body = client._get("/state")
    assert code == 410
    assert "Private final line." not in json.dumps(body)


@pytest.mark.parametrize('fmt', ['text', 'json'])
def test_closed_menu_never_offers_dead_controls(agent_sessions, fmt):
    from vnflight.handlers import HandlerContext, handle_state, handle_wait, handle_act
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.set_pending_request({'type': 'choice_request', 'id': 'final-menu',
                       'choices': ['Open the door'], 'full_items': [['Open the door', True]]})
    game.game_state = {'choices': ['Open the door'], 'controls': [{'label': 'Open the door'}],
                       'interactions': [{'id': 'dead-control', 'label': 'Open the door'}]}
    ctx = HandlerContext(client=client)
    handle_state(ctx, {'format': fmt, 'brief': False})
    _quit(fixture)
    assert client._get('/game_state')[1]['game_state'] == {}
    for operation in ('state', 'wait', 'state', 'wait'):
        if operation == 'state':
            result = handle_state(ctx, {'format': fmt, 'brief': False})
            assert result['reservation_ended']
        else:
            result = handle_wait(ctx, {'format': fmt, 'timeout': .5})
        assert result.get('stream_closed'), result
        assert not result.get('pending'), result
        assert not result.get('controls'), result
        assert 'CHOICE REQUIRED' not in json.dumps(result)
    refusal = handle_act(ctx, {'target': '1', 'wait': False})
    assert refusal['reason'] == 'reservation_ended'
    assert not refusal['success']
    assert 'read state' not in refusal['error'].lower()


def test_fresh_numeric_act_reports_ended_without_an_observation(agent_sessions):
    from vnflight.client import BridgeClient
    from vnflight.handlers import HandlerContext, handle_act
    fixture = agent_sessions[0]
    _quit(fixture)
    fresh = BridgeClient(fixture.client.bridge_url, credential=fixture.client.credential)
    result = handle_act(HandlerContext(client=fresh), {'target': '1', 'wait': False})
    assert result['reason'] == 'reservation_ended'
    assert result['stream_closed'] and not result['success']


def test_rebinding_an_ended_client_clears_the_terminal_marker(agent_sessions):
    from vnflight.handlers import HandlerContext, handle_act
    fixture = agent_sessions[0]
    client = fixture.client
    _quit(fixture)
    assert client.state()['reservation_ended']
    new = provision(fixture.server, 'replacement')
    client.bind_credential(new.credential)
    assert not client.reservation_ended
    result = handle_act(HandlerContext(client=client), {'target': '1', 'wait': False})
    assert result['reason'] == 'numbered_surface_not_presented'
