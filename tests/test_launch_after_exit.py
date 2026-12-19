"""Launch after a cancelled call, when the bound game quits between MCP calls."""
import threading

from credential_helpers import provision
from test_input_retirement_http import bridge
from test_mcp_cancellation import recovered
from test_mcp_stdio_outcomes import mcp_peer, retire


def test_launch_after_game_quits_between_mcp_calls(bridge, tmp_path, monkeypatch):
    peer = provision(bridge, "owned-before-exit")
    game = bridge.slots.get(peer.credential.binding.slot_id)
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    (catalog / "vnflight.json").write_text('{"games": {}}', encoding="utf-8")
    args = {"game_id": "unconfigured-game", "format": "json"}
    with mcp_peer(peer, tmp_path / "mcp", capabilities="play,lifecycle", games_dir=catalog) as call:
        call("set_format", {"format": "json"})
        call("state", {})
        entered = threading.Event()
        release = threading.Event()
        original = game.get_state

        def delayed(*a, **k):
            data = original(*a, **k)
            entered.set()
            assert release.wait(6)
            return data

        with monkeypatch.context() as patch:
            patch.setattr(game, "get_state", delayed)
            request_id = call.start("state", {})
            try:
                assert entered.wait(4)
                call.cancel(request_id)
                assert "cancel" in call.receive(request_id)["error"]["message"].lower()
            finally:
                release.set()
            assert recovered(call, name="launch", arguments=args)[0]["tool"] == "state"

        # A live game must still be protected. It quits between calls.
        _, live = call("launch", args)
        assert live.get("reason") == "cancelled_state_refresh_required", live
        assert retire(peer)["reservation_ended"] is True
        _, exited = call("launch", args)
        call("state", {})
        _, after_read = call("launch", args)
        assert after_read.get("reason") != "cancelled_state_refresh_required", after_read
        assert exited.get("reason") != "cancelled_state_refresh_required", (exited, after_read)
