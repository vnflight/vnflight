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
@pytest.mark.parametrize("change,focus,target", [
    (change, focus, "1")
    for change in ("none", "neighbor", "selected")
    for focus in (False, True, "duplicate", "bullet", "bullet_duplicate")
] + [(change, "bullet", "Signal") for change in ("none", "neighbor", "selected")]
  + [("neighbor", "bullet_duplicate", "Signal")]
  + [("none", "mixed", target) for target in ("Signal", "Signal analysis")])
@pytest.mark.parametrize("modal,tool,fmt", [(True, "wait", "text")] + [
    (False, tool, fmt) for tool in ("state", "wait") for fmt in ("text", "json", "debug")])
def test_wait_screen_choices_preserve_selected_binding_through_save(save_first, change, modal, tool, fmt, focus, target):
    bridge = GameState()
    rows = [dict(id="_focus_list:" + label if focus else str(index), source="button", type="choice", category="choices",
                 screen="specialization", display_label=label, index=index,
                 disabled=False, binding_revision=16 + index,
                 action_names=["Return"], action_strs=["Return value={}".format(index)])
            for index, label in enumerate(["Signal analysis", "Spacetime equations"], 1)]
    if focus == "duplicate":
        # Hidden ids and equal labels leave no proof the native interaction
        # index follows the public numbering. Here their order is reversed.
        for index, row in enumerate(rows, 1):
            row.update(id="_focus_list:" + str(index), index=3 - index,
                       display_label="Signal analysis")
    if focus in ("bullet", "bullet_duplicate", "mixed"):
        for index, row in enumerate(rows):
            label = row["display_label"] if focus == "bullet" or index == 0 else "Signal analysis"
            marker = "• " if index == 0 else ("" if focus == "mixed" else "•• ")
            raw = marker + label
            row.update(screen="_focus_list", display_label=raw, id="_focus_list:" + raw)
    buttons = [dict(id=row["id"], label=row["display_label"], screen=row["screen"],
                    actions=["Return"], is_disabled=False, index=row["index"],
                    action_strs=row["action_strs"], category="choices") for row in rows]
    bridge.push_event(dict(type="screen_content", screens=[rows[0]["screen"]],
                           modal_screens=[rows[0]["screen"]] if modal else [], buttons=copy.deepcopy(buttons),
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

    args = {"format": fmt}
    if tool == "wait":
        args["timeout"] = 1
    result = handlers.handle_tool(ctx, tool, args)
    if fmt == "text":
        assert "1: Signal analysis" in handlers.render_tool_result_text(result)
    else:
        first = result["pending"]["choices"][0]
        assert (first["index"], first["label"]) == (1, "Signal analysis")
        from vnflight.presented_table import screen_choice_binding
        for key, changed in (("id", "other"), ("label", "Unexpected"), ("index", 2)):
            altered = dict(result, pending=copy.deepcopy(result["pending"]))
            altered["pending"]["choices"][0][key] = changed
            assert screen_choice_binding(altered) is None
    presented = copy.deepcopy(ctx.client.presented_decision)
    assert presented is not None, (result, ctx.client.last_presentation)

    assert [row["id"] for row in presented["interactions"]] == [row["id"] for row in rows]
    assert len(presented["delivered"]) == 2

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

    acted = handlers.handle_tool(ctx, "act", {"target": target, "wait": False})
    if focus == "mixed":
        assert acted.get("reason") == "ambiguous_target", acted
        assert commands == []
    elif focus in ("duplicate", "bullet_duplicate") and (not modal or target == "Signal"):
        assert not acted.get("ok"), acted
        assert commands == []
    elif change == "selected":
        reason = "stale_numbered_surface" if target == "1" else "stale_presented_surface"
        assert acted.get("reason") == reason, acted
        assert commands == []
    else:
        assert acted.get("ok"), acted
        assert len(commands) == 1
        assert commands[0]["args"]["expected_interaction"] == interaction_fingerprint(rows[0])
