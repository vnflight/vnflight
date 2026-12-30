"""Shared host state changes under its owner's lock and only once committed."""
from argparse import Namespace

import pytest
from credential_helpers import provision
from host_spec_helpers import FakeClientState, MockClient
from test_input_retirement_http import bridge  # noqa: F401

from vnflight import cli, handlers, presentation_lane


def test_a_claim_edits_the_slot_maps_under_the_managers_lock(bridge, monkeypatch):  # noqa: F811
    manager, owned = bridge.slots, []
    refresh = manager._refresh_game_mapping_locked

    def observed(game_id):
        owned.append(manager._lock._is_owned())
        return refresh(game_id)
    monkeypatch.setattr(manager, "_refresh_game_mapping_locked", observed)
    peer = provision(bridge, "synthetic-game")
    assert peer.credential.binding.slot_id in manager.slots
    assert owned and all(owned)


def test_a_planned_reset_leaves_the_live_rewind_landing(tmp_path):
    from vnflight.bridge import GameState
    game = GameState(storage_dir=str(tmp_path))
    try:
        game._rewind_awaiting = "rewind-1"
        changes, _ = game._plan_reset()
        assert changes["_rewind_landings"]["rewind-1"]["abandoned"] is True
        assert not game._rewind_landings and game._rewind_awaiting == "rewind-1"
    finally:
        game._durability.close(5)


@pytest.mark.parametrize("tokens, change", [
    (["action=add", "item=rope", "quantity=5"], dict(action="add", item="rope", quantity=5)),
    (["action=clear"], dict(action="clear", item="")),
])
def test_an_inventory_change_keeps_every_field(monkeypatch, tokens, change):
    sent = []

    def capture(ctx, args, tool, params):
        sent.append(params["args"])
        return {"ok": True}
    monkeypatch.setattr(cli, "_make_session", lambda args, state: None)
    monkeypatch.setattr(cli, "_cli_context", lambda session, args: None)
    monkeypatch.setattr(cli, "_save_session", lambda *args: None)
    monkeypatch.setattr(cli, "_composite_action", capture)
    cli.cmd_cmd(Namespace(command_name="inventory_modify", command_args=tokens, json=True, quiet=True,
                          wait=False), FakeClientState())
    assert sent == [{"changes": [change]}]


@pytest.mark.parametrize("name", ["rewind", "advance"])
def test_a_landing_read_releases_its_deferred_overlay_rows(monkeypatch, name):
    released = []
    monkeypatch.setattr(presentation_lane, "_flush_public_presentation_rows",
                        lambda ctx, result, params: released.append(result))
    ctx = handlers.HandlerContext(client=MockClient())
    presentation_lane.run_public_tool(ctx, name, {}, lambda context, params: {"ok": True, "wait": {}})
    assert len(released) == 1


@pytest.mark.parametrize("name", ["save", "load", "rewind"])
def test_a_raw_command_folds_as_the_tool_it_runs(monkeypatch, name):
    folded = []

    def publish(context, result, *, fold_as, **kwargs):
        folded.append(fold_as)
        return result
    monkeypatch.setattr(handlers, "publish", publish)
    monkeypatch.setitem(handlers._HANDLERS, "command", lambda ctx, params: {"ok": True})
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "command", {"name": name, "args": {}})
    assert folded == [name]
