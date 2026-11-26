"""Activation prerequisites exercised independently of legacy client fixtures."""
import ast
import inspect
from pathlib import PureWindowsPath
import sys
import textwrap
import threading
import time

import pytest

from vnflight import bridge, credentials, reservations


def test_missing_windows_drive_refuses_without_parent_loop():
    class MissingPath:
        def __init__(self, path):
            self.path = PureWindowsPath(path)

        def exists(self):
            return False

        @property
        def parent(self):
            return MissingPath(self.path.parent)

        def __eq__(self, other):
            return self.path == other.path

        def __str__(self):
            return str(self.path)

    with pytest.raises(credentials.CredentialError, match="filesystem root: Q:"):
        credentials._session_private_directory(MissingPath("Q:/missing/data"))


def test_slot_length_bound_is_independent_of_interpreter_digit_guard():
    previous = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
    try:
        if previous is not None:
            sys.set_int_max_str_digits(0)
        for value in ("9" * 5000, "1" * 21):
            with pytest.raises(reservations.ReservationError) as caught:
                reservations._reservation_slot_id(value)
            assert caught.value.status == 400
        assert reservations._reservation_slot_id("123") == 123
    finally:
        if previous is not None:
            sys.set_int_max_str_digits(previous)


def test_identity_length_is_bounded_before_hashing():
    with pytest.raises(reservations.ReservationError) as caught:
        reservations._reservation_string("a" * 4097)
    assert caught.value.status == 400


def test_close_does_not_wait_forever_for_blocked_reap(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    manager = bridge.SlotManager(storage_dir=str(tmp_path))
    server = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler, manager=manager)

    def blocked_reap():
        entered.set()
        release.wait()

    monkeypatch.setattr(manager, "reap_dead_slots", blocked_reap)
    manager.start_pid_watchdog(interval=.001)
    try:
        assert entered.wait(5)
        start = time.monotonic()
        server.server_close()
        assert time.monotonic() - start < 3
        assert manager._pid_watchdog_stop.is_set()
        assert manager._pid_watchdog_thread.is_alive()
    finally:
        release.set()
        manager._pid_watchdog_thread.join(timeout=5)
        server.server_close()
    assert not manager._pid_watchdog_thread.is_alive()


@pytest.mark.parametrize("method,allowed", [
    ("GET", reservations.ReservationAuthority.SLOT_READS),
    ("POST", reservations.ReservationAuthority.SLOT_WRITES
             | reservations.ReservationAuthority.SLOT_BODY_READS),
])
def test_authority_routes_match_actual_handler_branches(method, allowed):
    # Compare with the dispatch code, not a second hand-copied route table.
    handler = getattr(bridge.BridgeHandler, "_authorized_" + method)
    tree = ast.parse(textwrap.dedent(inspect.getsource(handler)))
    routes = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not isinstance(node.left, ast.Name):
            continue
        if node.left.id != "route":
            continue
        for value in ast.walk(node):
            if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value.startswith("/"):
                routes.add(value.value[1:])
    assert routes == set(allowed)


def test_failed_operator_storage_closes_bound_socket(tmp_path, monkeypatch):
    import socket
    from vnflight import session_runtime
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VNFLIGHT_PRIVATE_BRIDGE", raising=False)
    def fail(*args, **kwargs):
        raise OSError("fixture credential disk failure")
    monkeypatch.setattr(session_runtime, "persist_operator_bridge", fail)
    with pytest.raises(OSError, match="credential disk failure"):
        bridge.run_bridge_server(port=port)
    replacement = bridge.ThreadedHTTPServer(("127.0.0.1", port), bridge.BridgeHandler)
    replacement.server_close()


def test_ipv6_loopback_serves_public_identity_when_supported():
    import socket
    import http.client
    import json
    try:
        server = bridge.ThreadedHTTPServer(("::1", 0), bridge.BridgeHandler)
    except OSError:
        if not socket.has_ipv6:
            pytest.skip("OS has no IPv6 support")
        raise
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = http.client.HTTPConnection("::1", server.server_port, timeout=5)
    try:
        connection.request("GET", "/status")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["bridge_launch_id"] == server.bridge_launch_id
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
