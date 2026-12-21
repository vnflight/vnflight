"""Independent live bridges and explicitly provisioned agent sessions."""
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from credential_helpers import agent_environment, provision
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from vnflight.session_runtime import open_session


def command_without_receipt(client, name, **args):
    """Let the real HTTP bridge accept the command, then expire its receipt wait."""
    wait = client._wait_command_result

    def expired(command, **kwargs):
        assert command == name
        return wait(command, **dict(kwargs, timeout=0, caller_timeout=0))

    with patch.object(client, "_wait_command_result", side_effect=expired) as receipt:
        result = client.command(name, **args)
        receipt.assert_called_once()
    assert result.get("reason") == "command_result_timeout_after_submission", result
    return result


@pytest.fixture
def agent_sessions(tmp_path):
    servers = []
    sessions = []
    try:
        for name in ("a", "b"):
            manager = SlotManager(storage_dir=str(tmp_path / name / "bridge"), admin_token="admin-" + name)
            server = ThreadedHTTPServer(("127.0.0.1", 0), BridgeHandler, manager=manager)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            servers.append((server, thread))
            client = provision(server, name)
            env = agent_environment(client, tmp_path / name / "data", {})
            runtime = open_session(environment=env)
            sessions.append(SimpleNamespace(server=server, client=runtime.client(), shim_client=client, runtime=runtime, environment=env))
        yield sessions
    finally:
        for server, thread in servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
