"""Bridge replacement refusals name the actual credential-scoped reservation."""
import json

from credential_helpers import provision
from test_input_retirement_http import bridge
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime
from vnflight import mcp


def test_refusal_uses_identity_from_real_slot_state_without_exposing_story(bridge, monkeypatch):
    owner = provision(bridge, 'owned-reservation')
    other = provision(bridge, 'other-reservation')
    game = bridge.slots.get(owner.credential.binding.slot_id)
    game.push_event(dict(type='narration', text='private owned story'))
    other_game = bridge.slots.get(other.credential.binding.slot_id)
    other_game.push_event(dict(type='narration', text='private other story'))
    # Capture the real authorized HTTP response, then feed it through the MCP
    # dispatcher fixture. No handwritten state fields can hide schema drift.
    state = owner.state()
    calls = []
    monkeypatch.setattr(mcp.BridgeClient, 'state', lambda self, **kwargs: state)
    monkeypatch.setattr(mcp, 'stop_owned_games', lambda *args: calls.append('stop'))
    monkeypatch.setattr(mcp, 'create_private_runtime', lambda *args: calls.append('spawn'))
    response = _capture_tool_arguments(monkeypatch, mcp, 'bridge_connect',
                                       {'start': True}, capabilities='all',
                                       before_calls=[('set_format', {'format': 'json'})])
    result = json.loads(response.content[0].text)
    assert result['reason'] == 'bridge_has_reservations'
    assert result['reservations'] == [dict(slot_id=owner.credential.binding.slot_id,
        game_id='owned-reservation', status=state['status'])]
    assert calls == []
    assert all(value not in response.content[0].text for value in (
        'private owned story', 'private other story', 'other-reservation'))
    assert state['slot_id'] == owner.credential.binding.slot_id
    assert state['game_id'] == 'owned-reservation'
