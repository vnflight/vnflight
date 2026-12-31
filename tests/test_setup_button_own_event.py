"""Adapter setup clicks respect a button that handles clicks in its own event()."""
from types import SimpleNamespace as NS

import pytest

from test_action_binding_revision import surface
from test_shim_static import exec_shim_nodes, load_shim_functions, shim_nodes


@pytest.mark.parametrize("custom", ["none", "subclass", "global"])
@pytest.mark.parametrize("button_only", [False, True])
def test_setup_click_never_bypasses_the_buttons_own_event(monkeypatch, custom, button_only):
    e, _, root, _, effects = surface()
    ns = load_shim_functions("_vnf_execute_pre_resolve_steps", "_vnf_match_step_button", namespace=e.ns)
    exec_shim_nodes(shim_nodes("_vnf_autoskip_request_blocker", "_vnf_hidden_menu_indices",
        "_vnf_button_event_overridden", "_vnf_key_function", "_vnf_key_same_function", "_vnf_key_class_attr",
        classes=("_VNFPreResolveState",)), ns)
    state = ns["_vnf_preresolve"] = ns["_VNFPreResolveState"]()
    ns["vnf_player"].strict_action_bindings = True
    ns["vnf_player"].pre_resolve_step_delay = 1
    ns["_vnf_time_module"] = NS(time=lambda: e.p.env["now"])
    ns["_vnf_highlight_button"] = lambda *args: True
    widget, cls = root.child, type(root.child)

    def native(self, event, x, y, st):
        return self.action()

    def confirm(self, event, x, y, st):
        return None

    monkeypatch.setattr(cls, "event", native, raising=False)
    ns["renpy"].display.behavior.Button = cls
    ns["_vnf_runtime"].native_button_event = ns["_vnf_key_function"](native)
    if custom == "subclass":
        widget.__class__ = type("ConfirmButton", (cls,), {"event": confirm})
    elif custom == "global":
        monkeypatch.setattr(cls, "event", confirm)
    state.steps = [dict(type="click_button", label="Use", delay=1)]
    state.button_only, state.final_target = button_only, 1
    request = ns["_vnf_request"]
    request.action_nonce, request.choice_attempt = "setup-act", {}

    ns["_vnf_execute_pre_resolve_steps"]()
    e.p.env["now"] += 2
    ns["_vnf_execute_pre_resolve_steps"]()

    if custom == "none":
        assert effects == ["Potion"] and state.step_idx == 1
        assert request.choice_attempt == ({} if button_only else {"setup_applied": True})
        return
    result = e.p.events[-1]
    assert effects == [] and not state.steps and request.choice_attempt == {}
    assert result["type"] == "command_result" and result["nonce"] == "setup-act" and not result["success"]
    assert result["reason"] == "control_unavailable" and "Click that button yourself" in result["error"]
    assert not result.get("outcome_unconfirmed")


def test_reload_keeps_the_engine_button_event_when_a_game_patches_it():
    import ast
    from shim_loader import parse_shim_python

    class Button:
        def event(self, *args):
            return "engine"

    ns = load_shim_functions("_vnf_button_event_overridden", "_vnf_key_function",
                             "_vnf_key_class_attr", "_vnf_key_same_function",
                             "_vnf_binding_instance_dict")
    ns.update(renpy=NS(display=NS(behavior=NS(Button=Button))), _vnf_runtime=NS())
    # Shift+R re-executes init in the same interpreter.
    init = [node for node in parse_shim_python().body
            if isinstance(node, (ast.Assign, ast.If)) and any(
                isinstance(n, ast.Attribute) and n.attr == "native_button_event"
                and isinstance(n.ctx, ast.Store) for n in ast.walk(node))]
    assert len(init) == 1
    exec_shim_nodes(init, ns)
    assert not ns["_vnf_button_event_overridden"](Button())
    Button.event = lambda self, *args: "game"
    assert ns["_vnf_button_event_overridden"](Button())
    exec_shim_nodes(init, ns)
    assert ns["_vnf_button_event_overridden"](Button())
