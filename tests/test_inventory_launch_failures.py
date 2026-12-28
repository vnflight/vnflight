"""Launch failures retain a cleanup address without sacrificing a running game."""
from format_helpers import patch_text_interface
from vnflight import lifecycle_handlers
import socket

import pytest

from vnflight import handlers, lib, session_runtime
from vnflight.action_outcome import action_verdict
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialError
from test_session_launch import launch_fixture
from test_session_runtime import running_bridge, sleepers
from vnflight import format as vnflight_format


@pytest.mark.parametrize("error_type", [RuntimeError, TypeError, ValueError, LookupError])
def test_unusual_error_after_owned_spawn_keeps_cleanup_address(launch_fixture, monkeypatch, error_type):
    fx = launch_fixture
    original = lib._launch_subprocess

    def spawned_then_failed(*args, **kwargs):
        original(*args, **kwargs)
        raise error_type("failure after spawn")

    monkeypatch.setattr(lib, "_launch_subprocess", spawned_then_failed)
    details = {}
    ok, message, slot = lib.launch_game(
        "fixture", fx.runtime.binding.bridge_url, str(fx.install), False, False,
        lib.ClientState(str(fx.runtime.data_dir)), session_runtime=fx.runtime,
        connect_timeout=1, diagnostics=details)
    identity, record = fx.runtime.selected()
    assert not ok and message == "failure after spawn"
    assert slot == record["slot_id"] == details["slot_id"]
    assert details["partial_launch"] and details["launch_id"] == identity
    assert fx.process.poll() is None and record["process"]["pid"] == fx.process.pid


def test_error_before_spawn_is_not_hidden_as_a_partial_launch(launch_fixture, monkeypatch):
    fx = launch_fixture
    monkeypatch.setattr(session_runtime, "launch_in_session",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("before spawn")))
    with pytest.raises(RuntimeError, match="before spawn"):
        fx.launch()
    assert not fx.spawns


def test_private_replacement_preserves_game_when_existing_bridge_is_unreachable(launch_fixture, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    fx = launch_fixture
    assert fx.launch()[0]
    identity, record = fx.runtime.selected()
    client = fx.runtime.client()
    client.session_runtime = fx.runtime
    # Only the readiness observation is unavailable. Real ownership/session
    # state remains in place, so a premature stop would kill this fixture.
    monkeypatch.setattr(client, "is_up", lambda **kw: False)
    ctx = handlers.HandlerContext(client)
    monkeypatch.setattr(lifecycle_handlers, "_run_cli",
                        lambda *a, **kw: pytest.fail("must not stop or spawn through CLI"))
    result = handlers.handle_launch(ctx, dict(game_id="fixture", _stop_existing=True))
    assert result["reason"] == "bridge_unavailable"
    # handle_tool words it for the session's tools.
    assert action_verdict(result).kind == "refused"
    assert fx.process.poll() is None and len(fx.spawns) == 1
    assert fx.runtime.selected()[0] == identity and client.slot_prefix == "/" + str(record["slot_id"])


@pytest.mark.parametrize("tool", ["state", "recover_transport"])
def test_dead_bridge_reads_give_cleanup_and_reconnection_guidance(tool, monkeypatch):
    # Own a bound, non-listening socket: no foreign bridge can acquire this port.
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(held.getsockname()[1])
        client = BridgeClient(url, credential=Credential(
            "slot", CredentialBinding(url, "fixture-bridge", "fixture-launch", 1), "fixture-token"))
        result = handlers.handle_tool(handlers.HandlerContext(client), tool, {})
    assert result["reason"] == "bridge_unavailable"
    assert "stop" in result["error"] and "bridge_connect(start=true)" in result["error"]
    assert "pending action or command nonce" in result["error"]
    assert result["_tool_error"] is True


def test_store_launch_without_receipt_names_the_missing_evidence(launch_fixture):
    fx = launch_fixture
    (fx.install / "game" / lib.INSTALL_RECEIPT_NAME).unlink()
    fx.game["launch_cmd"] = "steam://run/fixture"
    with pytest.raises(CredentialError, match="install receipt is missing") as error:
        session_runtime.prepare_session_launch("fixture", str(fx.install))
    assert "install-shim fixture --always-on" in str(error.value)
    assert not fx.spawns
