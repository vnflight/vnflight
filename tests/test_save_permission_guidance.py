"""Save trust stays a player decision, and a pending load names that decision."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_shim_startup_context import context_env
from engine_inventory import sdk_fact
from test_command_eviction_http import CounterPeer
from test_command_recovery_contract_http import fresh, load_command
from test_input_retirement_http import bridge, shim
from test_load_observer_boundary_http import observe, ready


@pytest.mark.parametrize("sdk", ["8.2.3", "8.5.2"])
def test_native_save_trust_question_is_observed_without_approving(sdk):
    ns, events, clock, screens, ctx, renpy, runtime = context_env()
    renpy.store.gui = NS(UNKNOWN_TOKEN="Owned translated save warning",
                        TRUST_TOKEN="Owned translated trust warning")
    helper = load_shim_functions("_vnf_save_permission_prompt", namespace={
        "renpy": renpy, "basestring": str})["_vnf_save_permission_prompt"]
    ns["_vnf_save_permission_prompt"] = helper
    callbacks = []
    def ask(_unused, prompt):
        callbacks.append(prompt)
        screens["confirm"] = NS(scope={"message": prompt})
        ns["_vnf_detect_context"]()
        assert events[-1]["save_permission"] == "unknown_token"
        # The engine receives the operator's refusal, never a shim-generated Yes.
        return False
    renpy.store.layout = NS(yesno_prompt=ask)
    renpy.exports.invoke_in_new_context = lambda fn, *args: fn(*args)
    renpy.emscripten = False
    native = dict(renpy=renpy, token_dir="/owned", signing_keys=[object()],
                  verify_data=lambda *a: False)
    exec(compile(sdk_fact(sdk, "savetoken.py:check_load"), "SDK " + sdk, "exec"), native)
    assert native["check_load"](b"not a pickle", b"not signatures") is False
    assert callbacks == [renpy.store.gui.UNKNOWN_TOKEN]
    count = len(events)
    clock[0] += 1
    ns["_vnf_detect_context"]()
    assert len(events) == count
    screens.clear()
    clock[0] += 1
    ns["_vnf_detect_context"]()
    assert "save_permission" not in events[-1]
    screens["confirm"] = NS(scope={"message": "An ordinary game confirmation"})
    assert helper() is None


@pytest.mark.parametrize("kind", ["unknown_token", "trust_token"])
def test_real_http_load_returns_permission_guidance_and_then_resumes(bridge, monkeypatch, kind):
    peer = CounterPeer(bridge)
    command = load_command(peer)
    assert peer.client._post("/command", command)[0] == 200
    assert shim(peer.client, "GET", "command")[1]["command"] == command
    assert shim(peer.client, "POST", "event", dict(type="context", context="game_menu",
        save_permission=kind, current_screen="confirm"))[0] == 200
    observer = fresh(peer)
    monkeypatch.setattr(observer, "_post_continuation",
                        lambda *a, **kw: pytest.fail("The observer submitted another load"))
    pending = observe(observer, command, "handler")
    assert pending["reason"] == "load_permission_required"
    assert "operator" in pending["error"] and "do not auto-confirm" in pending["error"]
    assert observer._pending_load["nonce"] == command["nonce"]
    ready(peer, command)
    result = observe(observer, command, "handler")
    assert result["success"] and result["presentation_ready"]
    assert observer._pending_load is None


@pytest.mark.parametrize("answer", ["restored", "failed"])
def test_wait_does_not_report_a_load_handoff_as_a_restore(bridge, answer):
    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
    peer = CounterPeer(bridge)
    command = load_command(peer)
    nonce = command["nonce"]
    assert peer.client._post("/command", command)[0] == 200
    assert shim(peer.client, "GET", "command")[1]["command"] == command
    def send(kind, **fields):
        assert shim(peer.client, "POST", "event", dict(type=kind, **fields))[0] == 200

    send("context", context="game_menu", save_permission="trust_token", current_screen="confirm")
    observer = fresh(peer)
    assert observe(observer, command, "handler")["reason"] == "load_permission_required"
    send("command_result", command="load", nonce=nonce, success=True, slot="1-owned",
         execution_pending=answer == "failed", restore_id="restore")
    send("narration", text="Permission requested.")
    ctx = HandlerContext(observer)

    def read():
        result = handle_tool(ctx, "wait", {"timeout": .8})
        return render_tool_result_text(result), result

    text, result = read()
    assert "Permission requested." in text
    assert "succeeded" not in text and not result.get("command_results"), result
    assert observer._pending_load["nonce"] == nonce
    if answer == "failed":
        send("command_result", command="load", nonce=nonce, success=False, error="Cancelled")
        text, _ = read()
        assert "failed" in text and "Cancelled" in text, text
        assert observer._pending_load is None
        assert "Cancelled" not in read()[0]
    else:
        send("context", context="in_game")
        send("game_resumed", reason="load", restore_id="restore", command_nonce=nonce)
        send("load_ready", restore_id="restore", command_nonce=nonce,
             screen_content={}, game_state={}, pending_request=None)
        restored = observe(observer, command, "handler")
        assert restored["presentation_ready"], restored
    assert nonce not in observer._command_receipt_watches


def test_prior_load_success_is_not_announced_beside_the_next_trust_prompt(bridge):
    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
    peer = CounterPeer(bridge)
    observer = fresh(peer)
    ctx = HandlerContext(observer)

    def send(kind, **fields):
        assert shim(peer.client, "POST", "event", dict(type=kind, **fields))[0] == 200

    def request(nonce):
        command = load_command(peer, nonce=nonce)
        assert peer.client._post("/command", command)[0] == 200
        assert shim(peer.client, "GET", "command")[1]["command"] == command
        send("context", context="game_menu", save_permission="trust_token", current_screen="confirm")
        assert observe(observer, command, "handler")["reason"] == "load_permission_required"
        return command

    first = request("first")
    send("context", context="in_game")
    ready(peer, first)
    assert observer.state()["restoration"]["ready"]
    # Ordinary observation can span a completed restore and another prompt.
    # The first command must not manufacture a success for that read.
    second = request("second")
    send("narration", text="A new confirmation.")
    result = handle_tool(ctx, "wait", {"timeout": 1})
    text = render_tool_result_text(result)
    assert "A new confirmation." in text
    assert "[Late result] load" not in text and not result.get("command_results"), result
    assert observer._pending_load["nonce"] == second["nonce"]
