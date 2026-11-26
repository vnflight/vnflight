"""Real HTTP boundary: a slot capability never becomes a shim capability."""
import hashlib
import http.client
import json
import os

import pytest

from test_session_runtime import running_bridge
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
from vnflight.session_runtime import open_session


def wire(server, method, path, body=None, *, role=None, token=None):
    connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    headers = {'Content-Type': 'application/json', 'X-VNFlight-Shim-Protocol': str(SHIM_PROTOCOL_VERSION)}
    if role:
        headers[{'slot': 'X-Slot-Token', 'shim': 'X-VNFlight-Shim-Token',
                 'admin': 'X-VNFlight-Admin-Token', 'launcher': 'X-VNFlight-Launcher-Token'}[role]] = token
    try:
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


@pytest.fixture
def peers(running_bridge):
    server = running_bridge
    code, launcher = wire(server, 'POST', '/launchers', {}, role='admin', token=server.slots.admin_token)
    assert code == 201
    code, reservation = wire(server, 'POST', '/reservations', dict(game_id='rw', game_launch_id='launch',
        slot_token='agent-secret', shim_token_hash=hashlib.sha256(b'shim-secret').hexdigest()),
        role='launcher', token=launcher['launcher_token'])
    assert code == 201
    claim = dict(game_id='rw', game_pid=os.getpid(), launch_id='launch', shim_instance='original',
                 shim_protocol_version=SHIM_PROTOCOL_VERSION)
    assert wire(server, 'POST', '/slots/assign', claim, role='shim', token='shim-secret')[0] == 200
    return server, reservation['slot_id'], claim


def test_agent_cannot_reload_or_silence_real_shim(peers):
    server, slot, claim = peers
    assert wire(server, 'GET', f'/{slot}/state', role='slot', token='agent-secret')[0] == 200
    forged = dict(claim, shim_instance='forged', replaces=['original'])
    assert wire(server, 'POST', '/slots/assign', forged, role='slot', token='agent-secret')[0] == 403
    game = server.slots.get(slot)
    assert game._shim_transport.instance == 'original'
    for kind in ('narration', 'game_ended'):
        event = dict(type=kind, text='forged', _shim_instance='original', _source_lane='story', _source_seq=1)
        assert wire(server, 'POST', f'/{slot}/event', event, role='slot', token='agent-secret')[0] == 403
    assert server.slots.get(slot) is game and not game.transcript
    event = dict(type='narration', text='real', _shim_instance='original', _source_lane='story', _source_seq=1)
    assert wire(server, 'POST', f'/{slot}/event', event, role='shim', token='shim-secret')[0] == 200
    assert game.transcript[-1]['text'] == 'real'


@pytest.mark.parametrize('method,route,body', [
    ('GET', 'command', None), ('GET', 'action', None),
    ('POST', 'request', {}), ('POST', 'transport', {}),
    ('POST', 'reset', {'_shim_instance': 'original', 'cause_nonce': 'forged'}),
])
def test_agent_cannot_use_shim_routes(peers, method, route, body):
    server, slot, _ = peers
    assert wire(server, method, f'/{slot}/{route}', body, role='slot', token='agent-secret')[0] == 403


def test_real_reload_retains_agent_binding_and_retires_old_incarnation(peers):
    server, slot, claim = peers
    assert wire(server, 'POST', '/slots/assign', dict(claim, shim_instance='replacement', replaces=['original']),
                role='shim', token='shim-secret')[0] == 200
    game = server.slots.get(slot)
    assert game.credential_hash == hashlib.sha256(b'agent-secret').hexdigest()
    assert wire(server, 'GET', f'/{slot}/state', role='slot', token='agent-secret')[0] == 200
    assert wire(server, 'POST', f'/slots/free/{slot}', {}, role='shim', token='shim-secret')[0] == 403


@pytest.mark.parametrize('route', ['state', 'status', 'transcript', 'transaction', 'input-result'])
def test_shim_cannot_read_or_consume_agent_evidence(peers, route):
    server, slot, _ = peers
    assert wire(server, 'GET', f'/{slot}/{route}', role='shim', token='shim-secret')[0] == 403
    assert wire(server, 'GET', f'/{slot}/pending', role='shim', token='shim-secret')[0] == 200


def test_shim_cannot_bypass_incarnation_with_client_reset(peers):
    server, slot, claim = peers
    assert wire(server, 'POST', '/slots/assign', dict(claim, shim_instance='replacement', replaces=['original']),
                role='shim', token='shim-secret')[0] == 200
    game = server.slots.get(slot)
    generation = game.reset_generation
    assert wire(server, 'POST', f'/{slot}/reset', dict(origin='client', request_id='forged'),
                role='shim', token='shim-secret')[0] == 403
    assert game.reset_generation == generation


def test_launcher_handoff_is_not_in_agent_session(running_bridge, tmp_path):
    url = 'http://127.0.0.1:' + str(running_bridge.server_port)
    from vnflight.credentials import CredentialBinding
    from vnflight.session_runtime import persist_operator_bridge
    persist_operator_bridge(tmp_path, CredentialBinding(url, running_bridge.bridge_launch_id), running_bridge.slots.admin_token)
    runtime = open_session(bridge_url=url, environment={'VNFLIGHT_DATA_DIR': str(tmp_path)})
    identity, agent_secret, client = runtime.reserve_game('configured-alias')
    environment = runtime.shim_environment(identity)
    shim_secret = environment['VNFLIGHT_SHIM_TOKEN']
    assert shim_secret != agent_secret and 'VNFLIGHT_SLOT_TOKEN' not in environment
    assert json.loads(environment['VNFLIGHT_GAME_ID']) == 'configured-alias'
    assert shim_secret not in runtime.path.read_text(encoding='utf-8')
    assert runtime.document['reservations'][identity]['shim_token_hash'] == hashlib.sha256(shim_secret.encode()).hexdigest()
