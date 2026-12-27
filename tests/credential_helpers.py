"""Explicit reservation/session provisioning for gameplay regression fixtures."""
import os
import secrets
import time
import hashlib
import http.client
import json
from urllib.parse import urlsplit

from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, build_child_env, new_session, update_session
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def shim_request(client, method, url, data=None, timeout=5.0):
    """Explicit simulated game peer. It never uses the agent credential."""
    target = urlsplit(url)
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    try:
        conn.request(method, target.path + ('?' + target.query if target.query else ''),
            body=json.dumps(data) if data is not None else None,
            headers={'Content-Type': 'application/json',
                'X-VNFlight-Shim-Token': client.fixture_shim_token,
                'X-VNFlight-Shim-Protocol': str(SHIM_PROTOCOL_VERSION)})
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def post_shim_row(peer, url, wire):
    """Retry a busy storage lane with the identical source position, as the shim does."""
    deadline = time.monotonic() + 15
    delay = 0.25
    while True:
        code, reply = shim_request(peer, 'POST', url, wire)
        if code != 503 or reply.get('error_class') != 'retry' or time.monotonic() >= deadline:
            assert code == 200, (url, reply)
            return
        time.sleep(delay)
        delay = min(1.0, delay * 2)


def poll_shim_command(peer, url):
    """Read the next command, retrying a busy reservation as the shim does."""
    deadline = time.monotonic() + 15
    while True:
        code, reply = shim_request(peer, 'GET', url)
        if code != 503 or reply.get('error_reason') != 'reservation_busy' or time.monotonic() >= deadline:
            return code, reply
        time.sleep(.1)


def publish_shim_event(peer, event):
    """Wait for one acknowledgement, retaining the source position across retries."""
    peer.fixture_source_sequence += 1
    post_shim_row(peer, peer._url('/event'), dict(
        event, _shim_instance=peer.fixture_shim_instance,
        _source_lane='story', _source_seq=peer.fixture_source_sequence))


def scripted_credential(url, slot=1):
    """Explicit binding for fixtures that replace HTTP transport with a script."""
    slot = int(str(slot).strip("/"))
    return Credential("slot", CredentialBinding(url, "scripted-bridge", "scripted-game", slot), "scripted-secret")


def provision(server, game_id, *, token=None, game_pid=None, identity=None, claim=True):
    url = "http://127.0.0.1:" + str(server.server_port)
    binding = CredentialBinding(url, server.bridge_launch_id)
    admin = BridgeClient(url, credential=Credential("admin", binding, server.slots.admin_token))
    # Fixture setup includes journal creation and fsync. Keep a bounded setup
    # budget that tolerates disk contention in the complete Windows suite;
    # command deadline tests set and assert their own smaller budgets.
    setup_timeout = 15.0
    code, minted = admin._request("POST", url + "/launchers", {}, timeout=setup_timeout)
    assert code == 201, minted
    launcher = BridgeClient(url, credential=Credential("launcher", binding, minted["launcher_token"]))
    identity = identity or secrets.token_hex(12)
    token = token or secrets.token_urlsafe(24)
    shim_token = secrets.token_urlsafe(32)
    code, reserved = launcher._request("POST", url + "/reservations", {
        "game_id": game_id, "game_launch_id": identity, "slot_token": token,
        "shim_token_hash": hashlib.sha256(shim_token.encode()).hexdigest()}, timeout=setup_timeout)
    assert code == 201, reserved
    credential = Credential("slot", CredentialBinding(url, binding.bridge_launch_id,
        identity, reserved["slot_id"]), token)
    client = BridgeClient(url, credential=credential)
    client.fixture_launcher_token = minted["launcher_token"]
    client.fixture_shim_token = shim_token
    client.fixture_shim_instance = secrets.token_hex(16)
    client.fixture_source_sequence = 0
    client.fixture_game_id = game_id
    client.fixture_game_pid = game_pid or os.getpid()
    if not claim:
        return client
    code, claimed = shim_request(client, "POST", url + "/slots/assign", {
        "game_id": game_id, "game_pid": game_pid or os.getpid(), "launch_id": identity,
        "shim_instance": client.fixture_shim_instance,
        "shim_protocol_version": SHIM_PROTOCOL_VERSION}, timeout=setup_timeout)
    assert code == 200, claimed
    return client


def agent_environment(client, data_dir, parent=None, *, process=None):
    credential = client.credential
    document = new_session(credential.binding.bridge_only(), "agent")
    identity = credential.binding.game_launch_id
    document["active_reservation"] = identity
    record = dict(game_id=client.fixture_game_id, slot_id=credential.binding.slot_id,
                  slot_token=credential.token, status="claimed",
                  shim_token_hash=hashlib.sha256(client.fixture_shim_token.encode()).hexdigest())
    if process is not None:
        record["process"] = process
    document["reservations"][identity] = record
    path = data_dir / "sessions" / (identity + ".json")
    update_session(path, lambda _: None, initial=document)
    return build_child_env(os.environ if parent is None else parent,
        kind="agent", data_dir=data_dir, session_file=path)


def bind_cli_args(fixture, args, directory):
    """Give a CLI continuation test its fixture's explicit reservation."""
    from vnflight.session_runtime import open_session
    client = fixture.clients[int(args.target_slot)]
    environment = agent_environment(client, directory, {})
    args.session_file = environment["VNFLIGHT_SESSION_ENVELOPE"]
    args._credential_runtime = open_session(environment=environment)


def bound_act_command(state, command):
    """Expected wire envelope when a low-level fixture omits decision identity.

    Other commands and explicit bindings pass through unchanged. This checks
    the bridge-added binding as well as preserving every original argument.
    """
    if command.get('name') != 'act' or 'decision' in command.get('args', {}):
        return command
    return dict(command, args=dict(command.get('args') or {},
                                   decision=state.get_state()['decision']))


def cli_state_key_for(client, environment):
    """The CLI continuation row a subprocess with this agent environment uses."""
    from pathlib import Path
    from types import SimpleNamespace
    from vnflight.cli import _cli_state_key
    from vnflight.credentials import Principal
    runtime = SimpleNamespace(path=Path(environment["VNFLIGHT_SESSION_ENVELOPE"]).absolute(),
                              principal=Principal(environment.get("VNFLIGHT_PRINCIPAL", "agent")))
    return _cli_state_key(SimpleNamespace(bridge_url=client.bridge_url, slot_prefix=client.slot_prefix,
                                          session_runtime=runtime))
