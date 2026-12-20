"""An act's "Selected ..." receipt line is shown once per action."""
from types import SimpleNamespace

from vnflight.handlers import _mark_rendered_receipt, render_tool_result_text
from vnflight import format as vnflight_format


def receipt(nonce, number=None):
    result = {"transaction": {"action_nonce": nonce, "resolved_as": "choice", "operation": "act",
                              "transaction_state": "applied", "success": True,
                              "resolved_label": "I was hoping you'd tell me."}}
    if number is not None:
        result["presented_number"] = number
    return result


def test_continuation_waits_do_not_repeat_the_receipt():
    ctx = SimpleNamespace(client=SimpleNamespace())
    first, again, other = receipt("a", 3), receipt("a"), receipt("b", 1)
    for result in (first, again, other):
        _mark_rendered_receipt(ctx, result)
    assert "Selected 3: I was hoping you'd tell me." in render_tool_result_text(first)
    assert "Selected" not in render_tool_result_text(again)
    assert "Selected 1:" in render_tool_result_text(other)


def test_pending_receipt_is_not_consumed_before_it_can_render():
    ctx = SimpleNamespace(client=SimpleNamespace())
    pending = receipt("a")
    pending["transaction"]["transaction_state"] = "accepted"
    _mark_rendered_receipt(ctx, pending)
    applied = receipt("a")
    _mark_rendered_receipt(ctx, applied)
    assert "Selected" in render_tool_result_text(applied)


def test_json_response_does_not_consume_the_receipt(monkeypatch):
    from vnflight import handlers, presented_table
    marked = []
    monkeypatch.setattr(handlers, "_mark_rendered_receipt", lambda ctx, result: marked.append(result))
    monkeypatch.setattr(presented_table, "publish_binding", lambda *args, **kwargs: None)
    monkeypatch.setattr(handlers, "run_public_tool",
                        lambda ctx, name, params, handler: handler(ctx, params))
    monkeypatch.setitem(handlers._HANDLERS, "state", lambda ctx, params: receipt("a"))
    ctx = SimpleNamespace(output_format="text", _presentation_lane_epoch=0, client=SimpleNamespace())
    handlers._dispatch_tool(ctx, "state", {"format": "json"})
    assert marked == []
    handlers._dispatch_tool(ctx, "state", {})
    assert len(marked) == 1


def test_settling_note_says_plain_wait_when_it_continues_this_action(monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    from vnflight.handlers import _plain_settling_continuation
    def result():
        return {"transaction": {"action_nonce": "a", "transaction_state": "applied", "pending": True},
                "warning": 'The transaction is still settling. Call wait(action_nonce="a") again to continue it.'}
    only = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=["a"]))
    shown = result()
    _plain_settling_continuation(only, {}, shown)
    assert shown["warning"] == "No choice yet; call wait() to continue."
    # An older action in flight would be selected by a plain wait: keep the nonce.
    older = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=["old", "a"]))
    kept = result()
    _plain_settling_continuation(older, {}, kept)
    assert 'wait(action_nonce="a")' in kept["warning"]
    # A nonce-scoped call keeps its exact continuation.
    scoped = result()
    _plain_settling_continuation(only, {"action_nonce": "a"}, scoped)
    assert 'wait(action_nonce="a")' in scoped["warning"]
    # Accepted or acceptance-unknown acts may not have run: keep the exact form.
    for state in ("accepted", "acceptance_unknown"):
        pending = result()
        pending["transaction"]["transaction_state"] = state
        _plain_settling_continuation(only, {}, pending)
        assert 'wait(action_nonce="a")' in pending["warning"]
    # With choices on screen, "No choice yet" would contradict them.
    for surface in ("pending", "buttons"):
        shown = dict(result(), **{surface: "1: Leave"})
        _plain_settling_continuation(only, {}, shown)
        assert shown["warning"] == "The action ran. Do not repeat it. Call wait() for the result before choosing again."


def test_no_choice_yet_follows_the_story_it_hands_back():
    # Above the story, "No choice yet" read as "nothing happened".
    shown = dict(receipt("a", 15), text="[The Narrator] The bell! Move.",
                 _footer="Day 1", warning="No choice yet; call wait() to continue.")
    text = render_tool_result_text(shown)
    assert text.index("Selected 15:") < text.index("The bell!") < text.index(
        "Note: No choice yet") < text.index("Day 1")
    # A settling instruction also follows the story. Other alerts lead.
    shown["warning"] = "The action ran. Do not repeat it. Call wait() for the result before choosing again."
    text = render_tool_result_text(shown)
    assert text.index("The bell!") < text.index("Note: The action ran")
    shown["warning"] = "Action refused."
    assert render_tool_result_text(shown).startswith("Note: Action refused.")


def test_story_window_keeps_one_continuation_for_the_right_transaction(monkeypatch):
    from vnflight import handlers
    from vnflight.act_settle import _mark_act_story_continues, strip_wait_again_notes
    monkeypatch.setattr(vnflight_format, "_TEXT_INTERFACE", ["mcp"])
    for active, params, expected in [
            (["a"], {}, "wait()"),
            (["old", "a"], {}, 'wait(action_nonce="a")'),
            (["a"], {"action_nonce": "a"}, 'wait(action_nonce="a")')]:
        ctx = SimpleNamespace(client=SimpleNamespace(_active_action_nonces=active))
        result = receipt("a")
        result["text"] = "One more page."
        handlers._ensure_transaction_recovery_guidance(result)
        _mark_act_story_continues(result)
        handlers._plain_settling_continuation(ctx, params, result)
        text = render_tool_result_text(result)
        assert text.count("wait(") == 1 and expected in text, text
        assert result["story_continues"] and result["_ended_by"] == "story_window"
        strip_wait_again_notes(result)
        assert not result.get("warning")
