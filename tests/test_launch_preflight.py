"""Pre-spawn failures must not consume a slot or discard uncertain ownership."""
from vnflight import lifecycle_handlers
import json
import time
import os
import subprocess
from pathlib import Path

import pytest

from test_session_launch import launch_fixture
from test_session_runtime import running_bridge, sleepers
from vnflight import lib, session_runtime
from vnflight.credentials import CredentialError


@pytest.mark.skipif(os.name != 'nt', reason='Windows protocol handoff')
def test_ambiguous_protocol_handoff_retains_cleanup_identity(launch_fixture, monkeypatch):
    fx = launch_fixture
    fx.game['launch_cmd'] = 'steam://run/fixture'
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('protocol helper', 15)
    monkeypatch.setattr(lib, '_open_windows_protocol_url', timeout)
    ok, message, slot = fx.launch()
    assert not ok and 'outcome is unconfirmed' in message and slot is not None
    identity, record = fx.runtime.selected()
    assert record['status'] == 'pending' and record['launch_file']
    assert fx.runtime.reservation_status(identity)[1]['state'] == 'pending'


def test_bad_save_slot_does_not_replace_a_live_game(launch_fixture):
    fx = launch_fixture
    assert fx.launch()[0]
    before = fx.runtime.refresh()['reservations'].copy()
    process = fx.process
    with pytest.raises(CredentialError):
        fx.launch(save_slot='my save')
    assert fx.runtime.refresh()['reservations'] == before
    assert process.poll() is None and len(fx.spawns) == 1


@pytest.mark.parametrize('failure', ['foreign_handshake', 'log_directory'])
def test_prespawn_failure_cancels_and_allows_relaunch(launch_fixture, monkeypatch, failure):
    fx = launch_fixture
    path = fx.install / 'game' / 'vnflight_launch.json'
    with monkeypatch.context() as patch:
        if failure == 'foreign_handshake':
            fx.game['launch_cmd'] = 'steam://run/fixture'
            original = lib._write_launch_file
            def racing(*args, **kwargs):
                path.write_text(json.dumps(dict(launch_id='other', slot_token='foreign',
                    written_at=time.time(), ttl=900)), encoding='utf-8')
                return original(*args, **kwargs)
            patch.setattr(lib, '_write_launch_file', racing)
        else:
            def fail(_):
                raise OSError('log directory unavailable')
            patch.setattr(lib, '_runtime_log_dir', fail)
        with pytest.raises((CredentialError, OSError)):
            fx.launch()
    identity, record = fx.runtime.selected()
    assert record['status'] == 'cancelled'
    assert not fx.spawns
    assert not fx.server.slots.authority.pending_statuses()
    assert fx.runtime.reservation_status(identity)[1]['state'] == 'cancelled'
    if failure == 'foreign_handshake':
        assert json.loads(path.read_text(encoding='utf-8'))['launch_id'] == 'other'
        path.unlink()  # The other launch's fixture cleans up its own file.
    else:
        assert not path.exists()
    assert fx.launch()[0]


@pytest.mark.parametrize('slot', [None, 12])
def test_offline_cleanup_only_discards_an_intent_that_cannot_have_spawned(launch_fixture, monkeypatch, slot):
    runtime = launch_fixture.runtime
    identity = 'reserve-only'
    def intent(doc):
        doc['reservations'][identity] = dict(game_id='fixture', status='pending',
            slot_id=slot, slot_token='unused-token')
        doc['active_reservation'] = identity
    runtime.mutate(intent)
    with monkeypatch.context() as patch:
        patch.setattr(session_runtime, 'probe_bridge', lambda url:None)
        if slot is None:
            session_runtime.stop_reservation(runtime, identity, quit_wait=0)
            assert runtime.selected(identity)[1]['status'] == 'ended'
        else:
            with pytest.raises(CredentialError, match='offline cleanup'):
                session_runtime.stop_reservation(runtime, identity, quit_wait=0)
            assert runtime.selected(identity)[1]['status'] == 'pending'
    # This deliberately invented record never reached the fixture bridge.
    def clear(doc):
        doc['reservations'].pop(identity)
        doc['active_reservation'] = None
    runtime.mutate(clear)


@pytest.mark.parametrize("failure,expected_error", [
    ("game", "Game not found"),
    ("save_slot", "Invalid save slot"),
    ("command", "Game has no configured launch command"),
    ("timeout", "greater than zero"),
    ("budget", "transport window"),
])
def test_private_mcp_launch_validates_before_stopping_existing_game(
    monkeypatch, tmp_path, failure, expected_error,
):
    import sys
    from types import SimpleNamespace
    from vnflight import handlers
    from test_handlers import MockClient
    client = MockClient()
    client.bridge_url = "http://127.0.0.1:1"
    client.is_up = lambda **_kw: True
    client.session_runtime = SimpleNamespace(data_dir=tmp_path, refresh=lambda: {"reservations": {}})
    ctx = handlers.HandlerContext(client)
    client.slot_prefix = "/old"
    calls = []
    monkeypatch.setattr(lifecycle_handlers, "handle_stop", lambda *a: calls.append("stop") or {"ok": True})
    ctx.hooks.run_cli = lambda *a, **k: calls.append("launch") or {"error": "unexpected"}
    monkeypatch.setattr(lib, "shim_report", lambda *a: (None, None))
    monkeypatch.setattr(lib, "discover_games", lambda *a: [{
        "id": "known",
        "launch_cmd": "" if failure == "command" else f'"{sys.executable}"',
        "handoff": "environment",
    }])
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a: tmp_path)
    params = {"game_id": "missing" if failure == "game" else "known", "_stop_existing": True}
    if failure == "save_slot":
        params["save_slot"] = "bad slot"
    if failure == "timeout":
        params["timeout"] = 0
    if failure == "budget":
        params.update(timeout=600, _transport_deadline=time.monotonic() + 100)
    result = handlers.handle_tool(ctx, "launch", params)
    assert expected_error in (result.get("error") or ""), result
    assert calls == []
    assert client.slot_prefix == "/old"
