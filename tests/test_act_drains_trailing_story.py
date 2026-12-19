"""An act response delivers a short story tail with the next decision.

Roadwarden: after shop purchases the act response withheld the next
decision as "unread story" and the follow-up wait showed almost nothing.
"""
import time
from types import SimpleNamespace

from vnflight import handlers


def act_result():
    return {"ok": True, "unread_story": True, "status": "unread_story",
            "pacing_guidance": "There is unread story before the current decision. Call wait() "
                               "to read it and receive the controls in order.",
            "text": "Clicked 1: [close shop]"}


def run(monkeypatch, tail):
    calls = []
    monkeypatch.setattr(handlers, "handle_wait", lambda ctx, params: calls.append(params) or dict(tail))
    ctx = SimpleNamespace(output_format="text")
    result = act_result()
    handlers._drain_trailing_story_before_decision(
        ctx, result, {"_result_deadline": time.monotonic() + 10})
    return result, calls


def test_short_tail_and_decision_arrive_in_the_same_response(monkeypatch):
    result, calls = run(monkeypatch, {"text": "\u201cNeed anything?\u201d",
                                      "pending": "--- TOPICS ---\n  1: \u201cShow me your wares.\u201d",
                                      "status": "choice"})
    assert len(calls) == 1 and calls[0]["timeout"] <= 3.0
    assert "unread_story" not in result and result.get("status") != "unread_story"
    assert "pacing_guidance" not in result
    shown = handlers.render_tool_result_text(result)
    assert "Need anything?" in shown and "1: \u201cShow me your wares.\u201d" in shown


def test_tail_still_unread_keeps_the_honest_guidance(monkeypatch):
    result, _ = run(monkeypatch, {"unread_story": True, "text": ""})
    assert result["unread_story"] is True and "unread story" in result["pacing_guidance"]


def test_no_drain_without_unread_story(monkeypatch):
    calls = []
    monkeypatch.setattr(handlers, "handle_wait", lambda ctx, params: calls.append(params) or {})
    result = {"ok": True, "pending": "--- CHOICE REQUIRED ---\n  1: Go"}
    handlers._drain_trailing_story_before_decision(SimpleNamespace(output_format="text"), result, {})
    assert calls == []


def test_unpromoted_tail_keeps_the_story_it_consumed(monkeypatch):
    # The read advanced the event cursor; dropping it would lose these lines.
    story = "[Maren] The queue is long."
    result, _ = run(monkeypatch, {"unread_story": True, "text": story,
                                  "_data": {"story": [{"type": "dialogue", "text": story, "_seq": 7}]}})
    assert story in handlers.render_tool_result_text(result)
    assert result["unread_story"] is True


def test_promoted_tail_keeps_the_acts_final_transaction(monkeypatch):
    monkeypatch.setattr(handlers, "handle_wait", lambda ctx, params: {
        "text": "\u201cNeed anything?\u201d", "pending": "--- TOPICS ---\n  1: Go", "status": "choice"})
    transaction = {"action_nonce": "n1", "transaction_state": "settled", "resolved_as": "button",
                   "resolved_label": "[close shop]", "success": True}
    result = act_result()
    result["wait"] = {"unread_story": True, "transaction": transaction}
    handlers._drain_trailing_story_before_decision(
        SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 10})
    assert result["wait"]["transaction"] == transaction
    assert "unread_story" not in result


def test_tail_read_stays_on_this_actions_ordinary_lane(monkeypatch):
    calls = []
    monkeypatch.setattr(handlers, "handle_wait", lambda ctx, params: calls.append(params) or {
        "text": "", "pending": "--- TOPICS ---\n  1: Go", "status": "choice"})
    result = act_result()
    result["wait"] = {"unread_story": True,
                      "transaction": {"action_id": "a7", "transaction_state": "settled"}}
    handlers._drain_trailing_story_before_decision(
        SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 4})
    assert calls[0]["_ordinary_only"] is True and calls[0]["_ordinary_action_id"] == "a7"
    # Half the remaining budget at most: the act keeps room to render.
    assert calls[0]["timeout"] <= 2.0


def test_combined_status_drops_only_the_unread_line(monkeypatch):
    calls = []
    monkeypatch.setattr(handlers, "handle_wait", lambda ctx, params: calls.append(params) or {
        "text": "", "pending": "--- TOPICS ---\n  1: Go"})
    result = act_result()
    result["status"] = "unread_story\nHP 5/6"
    handlers._drain_trailing_story_before_decision(
        SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 10})
    assert result["status"] == "HP 5/6"


def test_no_drain_when_the_deadline_is_nearly_spent(monkeypatch):
    calls = []
    monkeypatch.setattr(handlers, "handle_wait", lambda ctx, params: calls.append(params) or {})
    result = act_result()
    handlers._drain_trailing_story_before_decision(
        SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 0.8})
    assert calls == [] and result["unread_story"] is True


def test_story_handback_does_not_spend_another_grace_period_on_a_late_menu(monkeypatch):
    result = act_result()
    handlers._mark_act_story_continues(result)
    calls = []
    monkeypatch.setattr(handlers, "handle_wait",
                        lambda ctx, params: calls.append(params) or {"pending": "1: Late choice"})
    handlers._drain_trailing_story_before_decision(
        SimpleNamespace(output_format="text"), result, {"_result_deadline": time.monotonic() + 10})
    assert not calls
    assert result["unread_story"] and result["story_continues"] and not result.get("pending")
