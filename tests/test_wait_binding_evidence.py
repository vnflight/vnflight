"""A numbered wait response owns the same selected-row proof as state."""
import copy
from types import SimpleNamespace

import pytest

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.client import WaitResult
from vnflight.decision import interaction_fingerprint
from test_selected_binding_surface import public_client


@pytest.mark.parametrize("save_first", [False, True])
@pytest.mark.parametrize("change", ["none", "neighbor", "selected"])
def test_wait_screen_choices_preserve_selected_binding_through_save(save_first, change):
    bridge = GameState()
    rows = [dict(id=str(index), source="button", type="choice", category="choices",
                 screen="specialization", display_label=label, index=index,
                 disabled=False, binding_revision=16 + index,
                 action_names=["Return"], action_strs=["Return value={}".format(index)])
            for index, label in enumerate(["Signal analysis", "Spacetime equations"], 1)]
    buttons = [dict(id=row["id"], label=row["display_label"], screen=row["screen"],
                    actions=["Return"], is_disabled=False, index=row["index"],
                    action_strs=row["action_strs"], category="choices") for row in rows]
    bridge.push_event(dict(type="screen_content", screens=["specialization"],
                           modal_screens=["specialization"], buttons=copy.deepcopy(buttons),
                           interactions=copy.deepcopy(rows), timeline_serial=1))
    def publish():
        bridge.push_event(dict(type="game_state", interactions=copy.deepcopy(rows),
                              screen_buttons=copy.deepcopy(buttons), timeline_serial=1))
    publish()
    ctx, commands = public_client(SimpleNamespace(p=SimpleNamespace(bridge=bridge)))
    original_get = ctx.client._get
    def get(path, **kwargs):
        if path == "/game_state":
            return 200, bridge.get_state()
        return original_get(path, **kwargs)
    ctx.client._get = get
    def wait(**kwargs):
        # BridgeClient.wait samples authoritative state while polling. Preserve
        # that cache side effect without introducing sockets or wait timers.
        ctx.client.state()
        return WaitResult(events=[dict(type="narration", text="Choose a specialization.")])
    ctx.client.wait = wait

    result = handlers.handle_tool(ctx, "wait", {"timeout": 1})
    assert "1: Signal analysis" in handlers.render_tool_result_text(result)
    presented = copy.deepcopy(ctx.client.presented_decision)
    assert presented is not None, (result, ctx.client.last_presentation)

    if save_first:
        # Saving neither changes the screen nor creates a timeline boundary.
        # Keep the real public save handler/presentation scope; only replace
        # its transport, since this test has no running game to write a save.
        ctx.client.command = lambda command, **kwargs: dict(
            success=True, command=command, causal_boundary=False, overwritten=False)
        saved = handlers.handle_tool(ctx, "save", {"name": "agent-checkpoint", "overwrite": False})
        assert saved["success"] and not saved["overwritten"]
        assert ctx.client.presented_decision == presented

    if change != "none":
        rows[0 if change == "selected" else 1]["binding_revision"] += 10
        publish()

    acted = handlers.handle_tool(ctx, "act", {"target": "1", "wait": False})
    if change == "selected":
        assert acted.get("reason") == "stale_numbered_surface", acted
        assert commands == []
    else:
        assert acted.get("ok"), acted
        assert len(commands) == 1
        assert commands[0]["args"]["expected_interaction"] == interaction_fingerprint(rows[0])
