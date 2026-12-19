"""Typed text goes only to the text prompt the input check saw.

The input handler first checks that the live prompt's lead-up was read. If the
game replaces that prompt (behind narration the reader has not seen yet)
before the text is sent, the text must not answer the replacement.
"""
import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401 (fixture)
from vnflight import handlers
from vnflight.client import BridgeClient


def _replace_after_first_read(client, replace):
    read_state = client.state
    seen = []

    def state(*args, **kwargs):
        current = read_state(*args, **kwargs)
        seen.append((current.get("pending_request") or {}).get("id"))
        if len(seen) == 1:
            replace()
        return current
    client.state = state
    return seen


def test_text_for_a_replaced_prompt_is_not_sent_over_http(running_bridge):  # noqa: F811
    client = provision(running_bridge, "input-turnover")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    context = handlers.HandlerContext(client)
    assert game.set_pending_request(dict(type="input_request", id="name", prompt="Your name?"))
    client.poll(timeout=0)
    assert "Your name?" in str(handlers.handle_tool(context, "state", {}))

    def replace():
        game.push_event(dict(type="narration", text="Name entry has closed."))
        assert game.set_pending_request(dict(type="input_request", id="destination", prompt="Destination?"))
    seen = _replace_after_first_read(client, replace)
    answer = handlers.handle_tool(context, "input_text", {"text": "Alex", "wait": False})
    assert seen[:2] == ["name", "destination"]
    assert answer.get("reason") == "input_prompt_changed", answer
    assert answer.get("accepted") is False and answer.get("retry_safe") is True, answer
    assert "wait" in answer["error"], answer
    assert game.consume_action("destination") is None and game.consume_action() is None
    assert client._pending_input is None  # Nothing in progress blocks the next answer.
    # The reader goes on from the narration it has not seen, then the new prompt.
    text = handlers.render_tool_result_text(handlers.handle_tool(context, "wait", {"timeout": 1}))
    assert "Name entry has closed." in text and "Destination?" in text, text
    answer = handlers.handle_tool(context, "input_text", {"text": "Home", "wait": False})
    assert answer.get("accepted") is True, answer
    assert game.consume_action("destination")["text"] == "Home"


def test_text_for_the_prompt_the_check_saw_is_still_sent():
    client = BridgeClient("http://localhost:1")
    client.instance_id, client._instance_reset_generation, client.cursor = "bridge", 2, 10
    client.last_request_id = "name"
    posts = []

    def get(path, params=None, **kwargs):
        state = dict(instance_id="bridge", reset_generation=2)
        if path == "/state":
            prompt = dict(type="input_request", id="name", prompt="Your name?", _seq=10)
            return 200, dict(state, pending_request=prompt, transcript=[prompt], event_counter=10)
        assert path == "/input-result"
        return 200, dict(state, current_instance_id="bridge", current_reset_generation=2,
                         status="pending" if posts else "available", request_id=params["request_id"],
                         **({"submitted_text": "Alex"} if posts else {}))

    def post(path, body, **kwargs):
        assert path == "/act"
        posts.append((body["request_id"], body["text"]))
        return 200, dict(ok=True, accepted=True)
    client._get, client._post = get, post
    answer = handlers.handle_input_text(handlers.HandlerContext(client), {"text": "Alex", "wait": False})
    assert posts == [("name", "Alex")], answer
    assert answer.get("reason") != "input_prompt_changed", answer


@pytest.mark.parametrize("first_read", ["timeout", "empty"])
def test_unverified_preflight_cannot_answer_a_replacement_prompt(running_bridge, first_read):
    client = provision(running_bridge, "prompt-check")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    context = handlers.HandlerContext(client)
    assert game.set_pending_request(dict(type="input_request", id="name", prompt="Your name?"))
    client.poll(timeout=0)
    assert "Your name?" in str(handlers.handle_tool(context, "state", {}))
    read_state = client.state

    def interrupted(*args, **kwargs):
        client.state = read_state
        game.push_event(dict(type="narration", text="Name entry has closed."))
        assert game.set_pending_request(dict(type="input_request", id="destination", prompt="Destination?"))
        if first_read == "timeout":
            raise TimeoutError("prompt check timed out")
        return {"pending_request": None}

    client.state = interrupted
    answer = handlers.handle_tool(context, "input_text", {"text": "Alex", "wait": False})
    assert answer["reason"] == "input_identity_unavailable"
    assert answer["accepted"] is False and answer["retry_safe"] is True, answer
    assert game.consume_action("destination") is None
    assert client._pending_input is None
