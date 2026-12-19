"""No sleeps: real GameState reads must not count as published controls."""
import pytest
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_state, handle_act


def menu(state, identity, labels):
    state.push_event(dict(type="game_state", interactions=[
        dict(index=i+1, id=identity+str(i), display_label=label, type="choice",
             source="choice", choice_index=i, action_strs=["Return(%d)" % i])
        for i, label in enumerate(labels)]))
    state.set_pending_request(dict(type="choice_request", id=identity, choices=labels))


@pytest.mark.parametrize("reader", ["state", "poll"])
def test_internal_read_cannot_change_the_numeric_menu(monkeypatch, reader):
    state = GameState()
    client = BridgeClient()
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, state.get_state()))
    context = HandlerContext(client=client)
    menu(state, "shown", ["Spare him", "Kill him"])
    shown = handle_state(context, {"brief": False})
    assert "Spare him" in str(shown)
    menu(state, "unseen", ["Burn the village", "Walk away"])
    getattr(client, reader)()  # save/inspect/command can read without showing it.
    submitted = []
    monkeypatch.setattr(client, "act_transaction", lambda *a, **k: submitted.append((a, k)) or {})
    outcome = handle_act(context, {"target": "1", "wait": False, "result_timeout": 1})
    assert submitted == [], outcome
    assert outcome.get("reason") in ("stale_numbered_surface", "unread_story"), outcome


def test_cli_roundtrip_preserves_presented_not_last_polled_menu(tmp_path, monkeypatch):
    from argparse import Namespace
    from vnflight import cli
    from vnflight.lib import ClientState
    state = GameState()
    client = BridgeClient()
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, state.get_state()))
    context = HandlerContext(client=client)
    menu(state, "shown", ["Spare him", "Kill him"])
    handle_state(context, {"brief": False})
    menu(state, "unseen", ["Burn the village", "Walk away"])
    client.state()
    storage = ClientState(tmp_path / "state.json")
    cli._save_session(client, Namespace(), storage)
    next_client = BridgeClient()
    monkeypatch.setattr(next_client, "_get", lambda *a, **k: (200, state.get_state()))
    monkeypatch.setattr(cli, "_select_cli_session", lambda *a: next_client)
    restored = cli._make_session(Namespace(), ClientState(tmp_path / "state.json"))
    assert restored.presented_decision["request_id"] == "shown"
    # The later read observed "unseen" but showed it to no one: the saved
    # binding is the shown menu's too.
    assert restored.last_request_id == "shown"
    assert restored.last_choices == ["Spare him", "Kill him"]


def test_public_non_menu_tool_cannot_publish_its_internal_render(monkeypatch):
    from vnflight import handlers
    state, client = GameState(), BridgeClient()
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, state.get_state()))
    context = HandlerContext(client=client)
    menu(state, "shown", ["Spare him", "Kill him"])
    handlers.handle_tool(context, "state", {"brief": False})
    menu(state, "unseen", ["Burn the village", "Walk away"])
    def inspect_with_private_render(ctx, params):
        handle_state(ctx, {"brief": False})
        return {"ok": True, "text": "Inspection completed"}
    monkeypatch.setitem(handlers._HANDLERS, "inspect", inspect_with_private_render)
    handlers.handle_tool(context, "inspect", {})
    assert client.presented_decision["request_id"] == "shown"


def test_preempted_response_cannot_leave_a_numeric_capability(monkeypatch):
    from vnflight import handlers
    state, client = GameState(), BridgeClient()
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, state.get_state()))
    context = HandlerContext(client=client)
    menu(state, "old", ["Old branch"])
    def preempted_state(ctx, params):
        result = handle_state(ctx, {"brief": False})
        ctx._presentation_lane_epoch += 1
        return result
    monkeypatch.setitem(handlers._HANDLERS, "state", preempted_state)
    result = handlers.handle_tool(context, "state", {})
    assert result["presentation_lane_superseded"] is True
    assert client.presented_decision is None


def test_preempted_response_preserves_the_replacement_capability(monkeypatch):
    from vnflight import handlers
    state, client = GameState(), BridgeClient()
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, state.get_state()))
    context = HandlerContext(client=client)
    menu(state, "old", ["Old branch"])
    replacement = {"request_id": "replacement"}

    def preempted_state(ctx, params):
        result = handle_state(ctx, {"brief": False})
        ctx._presentation_lane_epoch += 1
        client.presented_decision = replacement
        return result

    monkeypatch.setitem(handlers._HANDLERS, "state", preempted_state)
    result = handlers.handle_tool(context, "state", {})
    assert result["presentation_lane_superseded"] is True
    assert client.presented_decision is replacement


def test_takeover_during_table_composition_cannot_publish_old_controls(monkeypatch):
    from vnflight import format as formatter, presented_table
    state, client = GameState(), BridgeClient()
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, state.get_state()))
    context = HandlerContext(client=client)
    menu(state, "old", ["Old branch"])
    rendered = handle_state(context, {"brief": False})
    epoch = context._presentation_lane_epoch
    replacement = {"request_id": "replacement"}
    controls = formatter.presented_controls

    def take_over(*args, **kwargs):
        with context._presentation_owner_lock:
            context._presentation_lane_epoch += 1
            client.presented_decision = replacement
        return controls(*args, **kwargs)

    monkeypatch.setattr(formatter, "presented_controls", take_over)
    presented_table.publish_binding(context, presented_table.rendered_binding(rendered),
                                    rendered, expected_epoch=epoch)
    assert client.presented_decision is replacement
