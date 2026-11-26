"""Startup readiness is explicit through real HTTP and the shared handlers."""
import threading
import time

import pytest

from credential_helpers import provision
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from vnflight.handlers import HandlerContext, handle_tool


@pytest.mark.parametrize("tool,timeout", [("state", 30), ("wait", 2)])
def test_unclaimed_reservation_reports_startup_without_waiting_full_budget(tmp_path, tool, timeout, monkeypatch):
    # state answers at once; wait keeps polling a starting game for its own
    # timeout (a GOG game took 13.7 s to register) and then reports pending.
    manager = SlotManager(storage_dir=str(tmp_path / "bridge"), admin_token="test-admin")
    server = ThreadedHTTPServer(("127.0.0.1", 0), BridgeHandler, manager=manager, keep_alive=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = provision(server, "booting", claim=False)
        requests = []
        request = client._request
        def counted(*args, **kwargs):
            requests.append(args)
            return request(*args, **kwargs)
        monkeypatch.setattr(client, "_request", counted)
        started = time.monotonic()
        result = handle_tool(HandlerContext(client=client), tool, {"timeout": timeout})
        elapsed = time.monotonic() - started
        assert elapsed < 10 and (tool == "state" or elapsed >= timeout - 0.75)
        assert result.get("ok") is False or result.get("error")
        assert "Reservation still pending" in result.get("text", "")
        assert "not registered" in result["text"]
        assert "restart" in result["text"]
        assert client._bridge_up
        assert len(requests) <= (3 if tool == "state" else 3 * (timeout / 0.5 + 1)), requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
