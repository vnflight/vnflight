"""Native restart ownership and real HTTP transport review regressions."""
import ast
import io
import json
import socket
import ssl
import time
from types import SimpleNamespace as NS
from concurrent.futures import ThreadPoolExecutor
import urllib.request
import urllib.error

import pytest

from test_session_runtime import running_bridge, sleepers
from test_session_launch import launch_fixture
from test_shim_static import load_shim_functions, parse_shim_python
from vnflight import client, session_runtime
from vnflight.bridge import BridgeHandler


def test_http_opener_never_builds_ssl_and_handles_concurrent_requests(running_bridge, monkeypatch):
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: pytest.fail("HTTP loaded SSL"))
    opener = client._make_bridge_opener()
    assert not any(isinstance(h, urllib.request.HTTPSHandler) for h in opener.handlers)
    monkeypatch.setattr(client, "_BRIDGE_OPENER", opener)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    url = "http://127.0.0.1:" + str(running_bridge.server_port)
    def request(_):
        with client.bridge_urlopen(url + "/status") as response:
            return json.load(response)["bridge_launch_id"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(request, range(12))) == [running_bridge.bridge_launch_id] * 12
    with pytest.raises(urllib.error.HTTPError) as error:
        client.bridge_urlopen(url + "/slots")
    assert error.value.code == 403


def test_cached_opener_does_not_follow_redirects():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    paths = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/destination")
            self.send_header("Content-Length", "0")
            self.end_headers()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request("http://127.0.0.1:%d/redirect" % server.server_port,
                                         headers={"X-Slot-Token": "fixture-secret"})
        with pytest.raises(urllib.error.HTTPError) as error:
            client.bridge_urlopen(request)
        assert error.value.code == 302 and paths == ["/redirect"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_delayed_click_is_cancelled_before_full_restart_and_admission_reopens():
    events, restarted = [], []
    runtime = NS(_vnf_button_observation_target=(None, lambda: pytest.fail("old click ran"),
        "Buy", "shop", None, "old-click"), _vnf_button_observation_start=100.0,
        _vnf_button_observation_focus_applied=True)
    ns = load_shim_functions("_vnf_diag_full_restart", "_vnf_execute_button_observation",
        "_vnf_queue_native_command", namespace={"_vnf_runtime": runtime,
        "vnf_player": NS(enabled=True, debug=False), "_vnf_unblock_mouse": lambda: None,
        "_vnf_client": NS(push_event=events.append),
        "_vnf_orig_full_restart": lambda **kw: restarted.append(list(events))})
    ns["_vnf_diag_full_restart"]()
    ns["_vnf_execute_button_observation"]()
    assert len(events) == 1 and events[0]["nonce"] == "old-click"
    assert events[0]["success"] is False and "full restart" in events[0]["error"]
    assert restarted == [events]
    assert not ns["_vnf_native_pending"]()
    action = lambda: None
    assert ns["_vnf_queue_native_command"]("advance", {"nonce": "new"}, action) is None
    assert runtime._vnf_native_action_queue is action
    # clean_stores cannot split these fields: none remains a store global.
    fields = {"_vnf_button_observation_start", "_vnf_button_observation_focus_applied"}
    assert not any(isinstance(n, ast.Name) and n.id in fields for n in ast.walk(parse_shim_python()))


def test_missing_observation_timer_fails_once_instead_of_wedging():
    events = []
    ns = load_shim_functions("_vnf_execute_button_observation", namespace={
        "vnf_player": NS(enabled=True), "_vnf_unblock_mouse": lambda: None,
        "_vnf_client": NS(push_event=events.append)})
    ns["_vnf_runtime"]._vnf_button_observation_target = (None, None, "Old", "panel", None, "old")
    ns["_vnf_execute_button_observation"]()
    ns["_vnf_execute_button_observation"]()
    assert len(events) == 1 and events[0]["success"] is False
    assert not ns["_vnf_native_pending"]()


@pytest.mark.parametrize("size", [200_000, 2_000_000])
@pytest.mark.parametrize("ended", [False, True])
def test_large_refused_posts_receive_http_error_without_reset(running_bridge, size, ended):
    route, token, expected = "/slots/assign", "wrong", b"403"
    if ended:
        from credential_helpers import provision
        bound = provision(running_bridge, "ended-body")
        assert bound.free_slot(bound.credential.binding.slot_id)[0]
        route, token, expected = bound.slot_prefix + "/event", bound.fixture_shim_token, b"410"
    for _ in range(3):
        with socket.create_connection(running_bridge.server_address, timeout=3) as stream:
            body = b"x" * size
            stream.sendall(("POST %s HTTP/1.0\r\nHost: localhost\r\n"
                "Content-Type: application/json\r\nX-VNFlight-Shim-Token: %s\r\n"
                "Content-Length: %d\r\n\r\n" % (route, token, size)).encode() + body)
            response = bytearray()
            while True:
                chunk = stream.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
            assert expected in response.split(b"\r\n", 1)[0]
            assert b"Connection: close" in response


def test_body_deadline_does_not_shorten_response_timeout():
    handler = object.__new__(BridgeHandler)
    settings = [5.0]
    handler.connection = NS(gettimeout=lambda: settings[-1], settimeout=settings.append)
    handler.headers = {"Content-Length": "2"}
    handler.rfile = io.BytesIO(b"{}")
    assert handler._read_json() == {}
    assert settings[-1] == 5.0 and len(settings) >= 3


def test_replace_keeps_terminal_unknown_process_claim_without_signalling(launch_fixture, monkeypatch):
    fixture = launch_fixture
    fixture.launch()
    old_id, old_record = fixture.runtime.selected()
    old_process = fixture.process
    assert fixture.runtime.client().free_slot(old_record["slot_id"])[0]
    original = session_runtime.owned_process_state
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda record:
        "unknown" if record["pid"] == old_process.pid else original(record))
    from vnflight.credentials import CredentialError
    # Our own earlier game, not another session.
    with pytest.raises(CredentialError, match="Installation is exclusive and still claimed by this session's other game"):
        fixture.launch(replace=True)
    assert old_process.poll() is None
    from pathlib import Path
    retained = fixture.runtime.refresh()["reservations"][old_id]
    assert Path(retained['launch_resources']['claim']).is_file()
    assert fixture.runtime.selected()[0] == old_id
    assert len(fixture.spawns) == 1
    # The fixture owns this sleeper and can still clean it up normally.
    monkeypatch.setattr(session_runtime, "owned_process_state", original)


@pytest.mark.parametrize("tool,params", [
    ("save", {"slot": "checkpoint"}),
    ("command", {"name": "set", "args": {"key": "auto_advance", "value": False}}),
    ("auto_skip", {"enabled": False}), ("inspect", {}),
])
def test_hidden_tools_cannot_publish_unseen_choices_over_real_http(running_bridge, monkeypatch, tool, params):
    from credential_helpers import provision
    from test_presented_binding_reads import menu
    from vnflight.handlers import HandlerContext, handle_tool
    bridge_client = provision(running_bridge, "hidden-tools")
    game = running_bridge.slots.get(bridge_client.credential.binding.slot_id)
    ctx = HandlerContext(bridge_client)
    menu(game, "shown", ["Spare him", "Kill him"])
    assert "Spare him" in str(handle_tool(ctx, "state", {}))
    menu(game, "unseen", ["Burn the village", "Walk away"])
    sent = []
    original = game.submit_command_with_ack
    def execute(command):
        sent.append(command)
        accepted = original(command)
        if accepted[0]:
            queued = game.consume_command()
            assert queued is not None
            game.push_event(dict(type="command_result", command=command["name"],
                                 nonce=command["nonce"], success=True))
        return accepted
    monkeypatch.setattr(game, "submit_command_with_ack", execute)
    handle_tool(ctx, tool, params)
    result = handle_tool(ctx, "act", {"target": "1", "wait": False})
    assert result.get("reason") == "stale_numbered_surface", result
    assert not any(c["name"] == "act" for c in sent)
