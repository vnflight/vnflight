"""Public presentation/receipt regressions over an owned HTTP bridge.

The peer supplies protocol events, not native game execution.
"""
from vnflight import act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
import pytest

from credential_helpers import provision
from scripted_game import install_virtual_host_clock
from test_input_retirement_http import bridge
from vnflight import handlers
from vnflight.action_outcome import ACTION_SUBMISSION, action_outcome
from vnflight.client import BridgeClient
from vnflight import format as vnflight_format


@pytest.fixture(autouse=True)
def _virtual_presentation_clock(monkeypatch, request):
    srv = request.getfixturevalue("bridge") if "bridge" in request.fixturenames else None
    return install_virtual_host_clock(monkeypatch, server=srv)


def hub(bridge):
    client = provision(bridge, "owned-client-presentation")
    game = bridge.slots.get(client.credential.binding.slot_id)
    rows = [dict(id=name.lower(), source="button", type="shop",
                 display_label=name, label=name, screen="hub", enabled=True)
            for name in ("Tavern", "Market")]
    game.push_event(dict(type="context", context="in_game"))
    game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows,
                         screen_texts=["Gold: 5"]))
    return client, game, rows, handlers.HandlerContext(client)


def act_with_peer(ctx, game, rows, *, target="1", event_type=None):
    sent = []
    original_post = ctx.client._post

    def post(path, body, **kwargs):
        answer = original_post(path, body, **kwargs)
        if path == "/command" and answer[0] == 200:
            command = game.consume_command()
            if command is not None:
                assert command["name"] == "act", command
                sent.append(command)
                game.push_event(dict(type="command_result", command="act",
                    nonce=command["nonce"], success=True, resolved_as="button",
                    interaction_type="shop", screen="hub", label="Tavern"))
                if event_type:
                    game.push_event(dict(type=event_type, text="Obtained: Rusty Key"))
                game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows,
                                     screen_texts=["Gold: 4"]))
        return answer

    ctx.client._post = post
    try:
        result = handlers.handle_tool(ctx, "act", dict(target=target, wait=True, timeout=5))
    finally:
        ctx.client._post = original_post
    assert len(sent) == 1, handlers.render_tool_result_text(result)
    assert sent[0]["args"]["id"] == "tavern"
    return result


@pytest.mark.parametrize("event_type", ["notification", "narration", "screen_text"])
@pytest.mark.parametrize("rescrape", [False, True])
def test_presented_hub_accepts_numeric_reply_after_ambient_text(bridge, event_type, rescrape):
    client, game, rows, ctx = hub(bridge)
    shown = handlers.handle_tool(ctx, "wait", dict(timeout=1))
    assert "1: Tavern" in handlers.render_tool_result_text(shown)
    game.push_event(dict(type=event_type, text="A bell rings in town."))
    if rescrape:
        game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows,
                             screen_texts=["Gold: 5"]))
    else:
        # The stream tail moves beyond the toast without presenting controls.
        game.push_event(dict(type="context", context="in_game"))
        observed = handlers.handle_tool(ctx, "state", {})
        assert not observed.get("unread_story")
        assert "Tavern" in handlers.render_tool_result_text(observed)
    acted = act_with_peer(ctx, game, rows)
    waited = handlers.handle_tool(ctx, "wait", dict(timeout=.1))
    assert action_outcome(acted) == "applied"
    if event_type != "screen_text":
        # Screen text is a replaceable snapshot; these two are occurrences.
        assert "A bell rings in town." in (
            handlers.render_tool_result_text(acted) + handlers.render_tool_result_text(waited))


@pytest.mark.parametrize("prefetch", [False, True])
@pytest.mark.parametrize("event_type", ["notification", "narration"])
def test_public_screen_action_delivers_semantic_text_once(bridge, monkeypatch, prefetch, event_type):
    client, game, rows, ctx = hub(bridge)
    handlers.handle_tool(ctx, "state", {})
    client.poll()
    if prefetch:
        discard = client.discard_rendered_action_transaction

        def prefetch_before_retiring(*args, **kwargs):
            client._hold_events(client.poll(include_prefetched=False))
            return discard(*args, **kwargs)

        monkeypatch.setattr(client, "discard_rendered_action_transaction", prefetch_before_retiring)
    screen_settles = []
    settle_screen = handlers._settle_state_after_screen_action
    monkeypatch.setattr(_act_settle_handlers, "_settle_state_after_screen_action",
                        lambda *a, **k: screen_settles.append(1) or settle_screen(*a, **k))
    acted = act_with_peer(ctx, game, rows, event_type=event_type)
    waited = handlers.handle_tool(ctx, "wait", dict(timeout=.1))
    assert screen_settles == [1], acted
    text = handlers.render_tool_result_text(acted) + handlers.render_tool_result_text(waited)
    assert text.count("Obtained: Rusty Key") == 1
    assert any(event.get("type") == event_type and event.get("text") == "Obtained: Rusty Key"
               for event in game.transcript)


def test_unread_story_before_new_hub_stays_fenced(bridge, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    client = provision(bridge, "owned-unread-hub")
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="in_game"))
    game.push_event(dict(type="narration", text="Choose only after reading this question."))
    rows = [dict(id="enter", source="button", type="shop", display_label="Enter",
                 label="Enter", enabled=True)]
    game.push_event(dict(type="game_state", interactions=rows, screen_buttons=rows))
    ctx = handlers.HandlerContext(client)
    shown = handlers.handle_tool(ctx, "state", {})
    assert shown.get("unread_story"), shown
    refused = handlers.handle_tool(ctx, "act", dict(target="1", wait=False))
    assert refused["reason"] == "unread_story"
    assert "wait()" in refused["error"]
    assert game.consume_command() is None
    waited = handlers.handle_tool(ctx, "wait", dict(timeout=1))
    text = handlers.render_tool_result_text(waited)
    assert "Choose only after reading this question." in text and "Enter" in text


def test_a_label_from_the_shown_hub_cannot_land_on_the_next_one_behind_unread_story(bridge):
    # The agent was shown hub A; story arrived and
    # hub B (also with "Enter") was published; act("Enter") clicked B.
    client = provision(bridge, "owned-label-unread")
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="in_game"))
    first = [dict(id="enter", source="button", type="shop", display_label="Enter", label="Enter",
                  enabled=True), dict(id="leave", source="button", display_label="Leave", label="Leave",
                  enabled=True)]
    game.push_event(dict(type="game_state", interactions=first, screen_buttons=first))
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "state", {})
    game.push_event(dict(type="narration", text="A stranger blocks the next door."))
    second = [dict(id="enter2", source="button", type="shop", display_label="Enter", label="Enter",
                   enabled=True)]
    game.push_event(dict(type="game_state", interactions=second, screen_buttons=second))
    refused = handlers.handle_tool(ctx, "act", dict(target="Enter", wait=False))
    assert refused.get("reason") == "unread_story", refused
    assert game.consume_command() is None


def test_presented_number_cannot_skip_unread_story_to_a_different_hub(bridge):
    client, game, rows, ctx = hub(bridge)
    handlers.handle_tool(ctx, "state", {})
    game.push_event(dict(type="narration", text="The old tavern is closed."))
    changed = list(reversed(rows))
    game.push_event(dict(type="game_state", interactions=changed, screen_buttons=changed))
    result = handlers.handle_tool(ctx, "act", dict(target="1", wait=False))
    assert result.get("error"), result
    assert action_outcome(result) == "refused"
    assert game.consume_command() is None
    waited = handlers.handle_tool(ctx, "wait", dict(timeout=1))
    text = handlers.render_tool_result_text(waited)
    assert "The old tavern is closed." in text and "1: Market" in text


def test_resync_does_not_replace_failed_act_evidence(bridge, monkeypatch):
    client = provision(bridge, "owned-resync-evidence")
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="in_game"))
    game.set_pending_request(dict(type="choice_request", id="menu", choices=["Left", "Right"]))
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "state", {})
    sent = []
    original_post = client._post
    original_state = handlers.handle_state

    def post(path, body, **kwargs):
        answer = original_post(path, body, **kwargs)
        if path == "/command":
            assert answer[0] == 200
            command = game.consume_command()
            assert command["nonce"] == body["nonce"]
            sent.append(command)
            receipt = dict(type="command_result", command=body["name"], nonce=body["nonce"])
            if body["name"] == "act":
                receipt.update(success=False, execution_applied=False,
                               error="No active choice request for choice resolution")
            else:
                assert body["name"] == "resync"
                receipt.update(success=True)
            game.push_event(receipt)
        return answer

    def state(*args, **kwargs):
        if any(command["name"] == "resync" for command in sent):
            raise RuntimeError("owned failure before retry act")
        return original_state(*args, **kwargs)

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(_act_handlers, "handle_state", state)
    monkeypatch.setattr(_act_settle_handlers, "handle_state", state)
    result = handlers.handle_tool(ctx, "act", dict(target="1", wait=True, timeout=2))
    assert [command["name"] for command in sent] == ["act", "resync"]
    assert result["action_nonce"] == sent[0]["nonce"]
    assert result["transaction_state"] == "failed"
    # The shim stated that nothing ran: a refusal.
    assert action_outcome(result) == "refused"
    assert result["execution_applied"] is False
    assert "No active choice request" in result["error"]
    assert not client._uncertain_act_commands
    assert ACTION_SUBMISSION.get() is None


@pytest.mark.parametrize("resync_fault", [False, True])
def test_resync_cannot_replace_bridge_rejected_act_evidence(monkeypatch, resync_fault):
    client = BridgeClient("http://127.0.0.1:1")
    submitted = []

    def post(path, command, **kwargs):
        submitted.append(command["name"])
        if command["name"] == "act":
            return 409, dict(action_nonce=command["nonce"], transaction_state="rejected",
                             error="No active choice request", execution_applied=False)
        if resync_fault:
            raise OSError("owned resync transport failure")
        return 200, dict(accepted=True)

    def pipeline(ctx, params, operation="act"):
        client._post_continuation("/command", dict(name="act", nonce="original-act", args={}))
        client._send_command("resync", None, nonce="act-resync-only", timeout=1)
        raise RuntimeError("owned failure before retry act")

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(_act_handlers, "_handle_act_pipeline", pipeline)
    result = handlers._handle_act_composed(handlers.HandlerContext(client), dict(target="1"))
    assert submitted == ["act", "resync"]
    assert result["action_nonce"] == "original-act"
    assert result["transaction_state"] == "rejected"
    assert result["execution_applied"] is False
    assert action_outcome(result) == "refused"
    assert not client._uncertain_act_commands
    assert ACTION_SUBMISSION.get() is None


@pytest.mark.parametrize('event_type', ['notification', 'narration'])
def test_unread_preclick_occurrence_precedes_receipt_and_native_result(bridge, event_type):
    client, game, rows, ctx = hub(bridge)
    handlers.handle_tool(ctx, 'wait', dict(timeout=1))
    game.push_event(dict(type=event_type, text='A bell rings in town.'))
    result = act_with_peer(ctx, game, rows, event_type='narration')
    text = handlers.render_tool_result_text(result)
    assert text.index('A bell rings in town.') < text.index('Clicked') < text.index('Obtained: Rusty Key')
    assert text.count('A bell rings in town.') == text.count('Obtained: Rusty Key') == 1


def test_carried_rows_held_but_unshown_are_shown_after_reset(bridge):
    from credential_helpers import provision

    client = provision(bridge, "carry-held")
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "context", "context": "in_game"})
    game.push_event({"type": "narration", "text": "Shown line."})
    first = handlers.render_tool_result_text(handlers.handle_tool(handlers.HandlerContext(client), "wait", {"timeout": 1}))
    assert "Shown line." in first
    held = game.push_event({"type": "narration", "text": "Held line."})
    client._hold_events([{"type": "narration", "text": "Held line.", "_seq": held}])
    client.cursor = held
    assert game.reset(source={"_shim_instance": "old", "carry_story": True})
    ctx = handlers.HandlerContext(client)
    shown = (
        handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1}))
        + handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1}))
    )
    assert "Shown line." not in shown
    assert shown.count("Held line.") == 1


def test_unread_carried_notification_and_text_overlay_render_once(bridge):
    from credential_helpers import provision

    client = provision(bridge, "carry-status")
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "context", "context": "in_game"})
    game.push_event({"type": "narration", "text": "Shown line."})
    first = handlers.render_tool_result_text(handlers.handle_tool(handlers.HandlerContext(client), "wait", {"timeout": 1}))
    assert "Shown line." in first
    game.push_event({"type": "notification", "text": "Achievement unlocked"})
    game.push_event({"type": "text_overlay", "text": "THE END"})
    assert game.reset(source={"_shim_instance": "old", "carry_story": True})
    ctx = handlers.HandlerContext(client)
    shown = (
        handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1}))
        + handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1}))
    )
    assert "Shown line." not in shown
    assert shown.count("Achievement unlocked") == 1 and shown.count("THE END") == 1


def _dead_end_menu(state, option_disabled=True, travel_disabled=False):
    item = {"label": "Time for us to go.", "is_disabled": option_disabled, "is_caption": False}
    state.push_event({"type": "narration", "text": "The beast leaps toward the rock face."})
    state.set_pending_request(
        {
            "type": "choice_request",
            "id": "nest",
            "full_items": [item],
            "choices": [] if option_disabled else [item["label"]],
            "timeline_serial": 1,
        }
    )
    choice = {"id": "1", "index": 1, "choice_index": 1, "source": "choice", "type": "choice", "display_label": item["label"], "disabled": option_disabled}
    travel = {
        "id": "quick_menu:Travel",
        "index": 2,
        "source": "button",
        "type": "nav",
        "screen": "quick_menu",
        "display_label": "Travel",
        "action_names": ["Show"],
        "action_strs": ["Show screen=map"],
        "disabled": travel_disabled,
    }
    travel_btn = {
        "id": "quick_menu:Travel",
        "screen": "quick_menu",
        "label": "Travel",
        "actions": ["Show"],
        "action_strs": ["Show screen=map"],
        "is_disabled": travel_disabled,
    }
    state.push_event(
        {
            "type": "game_state",
            "interactions": [choice, travel],
            "screen_buttons": [travel_btn],
            "choices": [] if option_disabled else [item["label"]],
            "full_items": [item],
        }
    )


def test_plain_wait_keeps_its_note_when_an_option_is_enabled(bridge):
    from credential_helpers import provision

    client = provision(bridge, "dead-end-enabled-option")
    _dead_end_menu(bridge.slots.get(client.credential.binding.slot_id), option_disabled=False, travel_disabled=False)
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    again = handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0}))
    assert "Every listed option is disabled" not in again


@pytest.mark.parametrize("interface,act_ref", [("mcp", "act()"), ("cli", "the CLI `act` command")])
def test_disabled_only_wait_keeps_late_story_prefix_before_hint(bridge, interface, act_ref):
    from credential_helpers import provision
    from vnflight import format as vnflight_format

    prev = vnflight_format._TEXT_INTERFACE[0]
    vnflight_format.set_text_interface(interface)
    try:
        client = provision(bridge, f"dead-end-prefix-{interface}")
        _dead_end_menu(bridge.slots.get(client.credential.binding.slot_id), option_disabled=True, travel_disabled=False)
        ctx = handlers.HandlerContext(client)
        first = handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0}))
        assert "Time for us to go." in first and "Travel" in first
        reply = handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
        again = handlers.render_tool_result_text(reply)
        expected_hint = f"Every listed option is disabled; use {act_ref} on one of the other controls shown."
        assert expected_hint in again and "Nothing more is coming" not in again and "to continue" not in again
        combined = handlers.render_tool_result_text(dict(reply, text="A hoofbeat."))
        assert combined.index("A hoofbeat.") < combined.index(expected_hint), combined
    finally:
        vnflight_format.set_text_interface(prev)


@pytest.mark.parametrize("output_format", ["text", "quiet", "json"])
@pytest.mark.parametrize("expired", [False, True])
def test_advance_refusal_cannot_present_cached_menu_ahead_of_story(output_format, expired):
    import json
    import time
    from test_public_play_properties import play_session
    from vnflight import format as vnflight_format

    prev = vnflight_format._TEXT_INTERFACE[0]
    vnflight_format.set_text_interface("mcp")
    try:
        with play_session() as (ctx, delivered):
            ctx.output_format = output_format
            if expired:
                ctx.client.state()
                result = handlers._recover_advance_menu_race(
                    ctx,
                    {"success": False, "error": "A choice request is active; use act().", "reason": "choice_active"},
                    {"_result_deadline": time.monotonic() - 1},
                    command_name="advance",
                )
            else:
                result = handlers.handle_tool(ctx, "advance", {"timeout": 4})
            assert result["success"] is False
            assert not result.get("pending") and not result.get("buttons") and not result.get("controls")
            assert "wait()" in result["pacing_guidance"]
            assert delivered.empty()

            story = ""
            read = {}
            for _ in range(20):
                read = handlers.handle_tool(ctx, "wait", {"timeout": 0.2, "_min_wait": 0})
                story = json.dumps(read.get("story")) if output_format == "json" else read.get("text", "")
                if "Playing" in story:
                    break
                assert read.get("unread_story") is True, read
                assert not read.get("pending") and not read.get("controls"), read
                assert delivered.empty()
            assert story.count("Playing") == 1 and len(read["controls"]) == 2
            current = handlers.handle_tool(ctx, "state", {})
            assert len(current["controls"]) == 2 and not current.get("unread_story")
            acted = handlers.handle_tool(ctx, "act", {"target": "2", "wait": False})
            assert not acted.get("error") and acted.get("ok") is not False
            assert delivered.get(timeout=5) == (1, "2")
    finally:
        vnflight_format.set_text_interface(prev)
