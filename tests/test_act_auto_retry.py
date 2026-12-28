"""act absorbs provably transient pre-dispatch refusals with one fresh attempt.

In recorded Roadwarden (RW) and Slay the Princess (StP) runs, every RW "could
not be confirmed in time" and StP "decision changed" refusal was followed by an identical agent retry that succeeded.
"""
from vnflight import act_handlers as _act_handlers
from types import SimpleNamespace

import pytest

from vnflight import handlers, presented_table


def stale_numbered():
    return {"ok": False, "reason": "stale_numbered_surface", "_stale_numeric_act": True,
            "stale_details": {"change": "menu re-registered"},
            "error": "Did not act: the displayed choices changed (menu re-registered). Read state again."}


def stale_surface(nonce, applied=False):
    transaction = {"action_nonce": nonce, "transaction_state": "failed", "reason": "stale_surface",
                   "defer_reason": "focus"}
    if applied is not None:
        transaction["execution_applied"] = applied
    return {"ok": False, "success": False, "action_nonce": nonce, "transaction_state": "failed",
            "reason": "stale_surface", "transaction": transaction,
            "error": "Did not act: the current screen could not be confirmed in time (waited on: focus)."}


def applied(nonce):
    return {"ok": True, "success": True, "action_nonce": nonce, "transaction_state": "settled",
            "transaction": {"action_nonce": nonce, "transaction_state": "settled", "resolved_label": "Go"}}


SHOWN = {"decision": {"surface_rows": []}, "controls": [{"number": 1, "label": "Go"}]}
FROZEN = {"decision": {"surface_rows": []}, "controls": [{"number": 1, "label": "Go"}], "frozen": True}


def run(monkeypatch, attempts, params=None, ctx=None, interrupt=False, rebind=True):
    calls = []
    sequence = list(attempts)
    def composed(ctx_, params_):
        calls.append(dict(params_))
        return sequence.pop(0)
    monkeypatch.setattr(_act_handlers, "_handle_act_composed", composed)
    # The private re-check is exercised separately; here it reports "unchanged".
    monkeypatch.setattr(presented_table, "retry_rebind",
                        lambda ctx_, deadline, shown, number: FROZEN if rebind else None)
    monkeypatch.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(_act_handlers, "_act_interrupt_requested", lambda ctx_: interrupt)
    for name in ("VNFLIGHT_ACT_AUTO_RETRY", "VNFLIGHT_ACT_AUTO_RETRY_LIMIT", "VNFLIGHT_ACT_RETRY_NOTES"):
        monkeypatch.delenv(name, raising=False)
    ctx = ctx or handlers.HandlerContext(client=SimpleNamespace())
    if not hasattr(ctx.client, "presented_decision"):
        ctx.client.presented_decision = SHOWN
    result = handlers._act_with_auto_retry(ctx, dict(params or {"target": "1"}))
    return result, calls, ctx


def test_pre_submission_decision_refusal_is_retried_silently(monkeypatch):
    result, calls, _ = run(monkeypatch, [stale_numbered(), applied("b")])
    assert len(calls) == 2 and result["success"] is True
    assert result["retry"] == "succeeded"
    assert [a["outcome"] for a in result["attempts"]] == ["refused", "submitted"]
    assert result["attempts"][0]["detail"] == "menu re-registered"
    assert "retry_note" not in result  # silent in normal play
    assert "auto-retry" not in handlers.render_tool_result_text(result)


def test_stale_surface_with_proven_non_execution_is_retried_and_superseded(monkeypatch):
    result, calls, ctx = run(monkeypatch, [stale_surface("a"), applied("b")])
    assert len(calls) == 2 and result["action_nonce"] == "b"
    assert ctx.client._act_superseded == {"a": "b"}
    # Recovering the refused attempt points at the retry that replaced it.
    recovered = {"action_nonce": "a", "transaction_state": "failed"}
    handlers._note_superseded_action(ctx, {"action_nonce": "a"}, recovered)
    assert recovered["superseded_by"] == "b" and '"b"' in recovered["warning"]


@pytest.mark.parametrize("refusal", [
    stale_surface("a", applied=None),   # no authoritative non-execution evidence
    stale_surface("a", applied=True),   # effects applied
    dict(stale_surface("a"), transaction_state="acceptance_unknown",
         transaction=dict(stale_surface("a")["transaction"], transaction_state="acceptance_unknown")),
    {"ok": False, "reason": "binding_changed", "error": "Did not act."},
    dict(stale_numbered(), action_nonce="a"),  # a submitted attempt is not pre-submission
])
def test_unproven_or_other_refusals_reach_the_agent(monkeypatch, refusal):
    result, calls, _ = run(monkeypatch, [refusal, applied("b")])
    assert len(calls) == 1 and "attempts" not in result


@pytest.mark.parametrize("story", [{"text": "[Robin] Hm."}, {"wait": {"story": [{"text": "x"}]}},
                                   {"unread_story": True}])
def test_a_refusal_that_carries_story_is_not_retried(monkeypatch, story):
    result, calls, _ = run(monkeypatch, [dict(stale_numbered(), **story), applied("b")])
    assert len(calls) == 1


def test_explicit_nonce_recovery_never_retries(monkeypatch):
    result, calls, _ = run(monkeypatch, [stale_surface("a"), applied("b")],
                           params={"target": "1", "action_nonce": "a"})
    assert len(calls) == 1


@pytest.mark.parametrize("how", ["context", "env", "param", "limit0"])
def test_auto_retry_can_be_turned_off(monkeypatch, how):
    ctx = handlers.HandlerContext(client=SimpleNamespace())
    params = {"target": "1"}
    if how == "context":
        ctx.act_auto_retry = False
    elif how == "param":
        params["auto_retry"] = False
    elif how == "limit0":
        ctx.act_auto_retry_limit = 0
    if how == "env":
        sequence = [stale_numbered(), applied("b")]
        calls = []
        monkeypatch.setattr(_act_handlers, "_handle_act_composed",
                            lambda c, p: calls.append(p) or sequence.pop(0))
        monkeypatch.setenv("VNFLIGHT_ACT_AUTO_RETRY", "0")
        result = handlers._act_with_auto_retry(ctx, params)
    else:
        result, calls, _ = run(monkeypatch, [stale_numbered(), applied("b")], params=params, ctx=ctx)
    assert len(calls) == 1 and result["reason"] == "stale_numbered_surface"


def test_cancellation_during_backoff_stops_the_retry(monkeypatch):
    result, calls, _ = run(monkeypatch, [stale_numbered(), applied("b")], interrupt=True)
    assert len(calls) == 1 and result["retry"] == "skipped"
    assert result["reason"] == "stale_numbered_surface"


def test_no_retry_without_enough_of_the_original_deadline(monkeypatch):
    import time
    result, calls, _ = run(monkeypatch, [stale_numbered(), applied("b")],
                           params={"target": "1", "_result_deadline": time.monotonic() + 1.0})
    assert len(calls) == 1 and result["retry"] == "skipped"


def test_a_second_refusal_is_reported_with_both_attempts(monkeypatch):
    result, calls, _ = run(monkeypatch, [stale_numbered(), stale_numbered()])
    assert len(calls) == 2 and result["retry"] == "refused"
    assert [a["outcome"] for a in result["attempts"]] == ["refused", "refused"]


def test_lost_response_after_the_retry_reports_the_retry(monkeypatch):
    unknown = {"ok": False, "success": False, "action_nonce": "b", "transaction_state": "acceptance_unknown",
               "outcome_unconfirmed": True, "error": "The action was submitted, but its result could not be observed."}
    result, calls, ctx = run(monkeypatch, [stale_surface("a"), unknown])
    assert result["action_nonce"] == "b" and ctx.client._act_superseded == {"a": "b"}
    assert result["retry"] == "unconfirmed"
    assert result["attempts"][-1] == dict(result["attempts"][-1], nonce="b", outcome="unconfirmed")


def test_debug_notes_show_the_retry(monkeypatch):
    ctx = handlers.HandlerContext(client=SimpleNamespace())
    ctx.act_retry_notes = True
    result, _, _ = run(monkeypatch, [stale_surface("a"), applied("b")], ctx=ctx)
    shown = handlers.render_tool_result_text(result)
    assert "(auto-retry succeeded: first attempt refused as stale_surface; focus)" in shown


def test_no_retry_when_the_decision_changed_or_story_arrived(monkeypatch):
    # A label act must not be re-resolved on a menu the agent never saw.
    result, calls, _ = run(monkeypatch, [stale_surface("a"), applied("b")], rebind=False)
    assert len(calls) == 1 and result["retry"] == "skipped"
    assert result["attempts"][0]["skip"] == "decision changed or story arrived"


def test_retry_is_pinned_to_the_frozen_table_and_never_publishes(monkeypatch):
    # The retry carries its own frozen table and a
    # number resolved on the shown table; the published binding is untouched.
    result, calls, ctx = run(monkeypatch, [stale_numbered(), applied("b")], params={"target": "Go"})
    assert calls[1]["target"] == "1" and calls[1]["by"] == "number"
    assert calls[1]["_retry_presented"] is FROZEN
    assert ctx.client.presented_decision is SHOWN


def test_label_not_unique_in_the_shown_table_is_not_retried(monkeypatch):
    ctx = handlers.HandlerContext(client=SimpleNamespace(presented_decision={
        "decision": {}, "controls": [{"number": 1, "label": "Go"}, {"number": 2, "label": "Go"}]}))
    result, calls, _ = run(monkeypatch, [stale_numbered(), applied("b")], params={"target": "Go"}, ctx=ctx)
    assert len(calls) == 1 and result["attempts"][0]["skip"] == "target not unique in the shown table"


def test_a_pending_retry_is_reported_as_pending(monkeypatch):
    pending = {"ok": True, "success": True, "action_nonce": "b", "transaction_state": "accepted",
               "transaction": {"action_nonce": "b", "transaction_state": "accepted"}}
    result, _, _ = run(monkeypatch, [stale_numbered(), pending])
    assert result["retry"] == "pending"


def test_no_new_events_placeholder_is_not_story(monkeypatch):
    # The shim refusal under wait=True carries "(no new events)".
    result, calls, _ = run(monkeypatch, [dict(stale_surface("a"), text="(no new events)"), applied("b")])
    assert len(calls) == 2 and result["retry"] == "succeeded"


def _binding(bridge, labels, owner="1:1"):
    rows = [dict(id=str(i), display_label=label, type="choice", source="choice",
                 action_strs=["ChoiceReturn value=%d" % i]) for i, label in enumerate(labels, 1)]
    bridge.push_event(dict(type="game_state", interactions=rows, choice_request_id=None,
                           interaction_owner=owner, timeline_serial=1))
    with bridge._lock:
        return bridge._decision_binding_locked()


def test_identity_equivalence_uses_real_bridge_bindings():
    from vnflight.bridge import GameState
    bridge = GameState()
    shown = _binding(bridge, ["[Take the chalk.]", "[Enter the workshop.]"])
    assert presented_table.decisions_equivalent(shown, _binding(bridge, ["[Take the chalk.]", "[Enter the workshop.]"]))
    assert not presented_table.decisions_equivalent(shown, _binding(bridge, ["[Take the chalk.]", "[Enter the workshop.]"], owner="2:1"))
    assert not presented_table.decisions_equivalent(shown, dict(shown, target_occurrences={"k": 2}))
    assert not presented_table.decisions_equivalent(shown, dict(shown, timeline_serial=9))


def _table(labels, ids=None):
    ids = ids or ["r%d" % i for i in range(1, len(labels) + 1)]
    return {"decision": {}, "controls": [dict(number=i, label=l, source="button", section="other", id=ids[i - 1])
                                         for i, l in enumerate(labels, 1)],
            "interactions": [dict(id=ids[i - 1], display_label=l, type="button", source="button",
                                  action_strs=["Return(%d)" % i], binding_revision=1)
                             for i, l in enumerate(labels, 1)]}


def test_full_table_comparison_has_no_length_cap_and_pins_the_selected_row():
    labels = ["b%d" % i for i in range(1, 63)]
    shown = _table(labels)
    assert presented_table.tables_equivalent(shown, _table(labels, ids=["x%d" % i for i in range(1, 63)]), 61)
    swapped = labels[:-2] + [labels[-1], labels[-2]]
    assert not presented_table.tables_equivalent(shown, _table(swapped), 61)
    rebound = _table(labels)
    rebound["interactions"][60] = dict(rebound["interactions"][60], binding_revision=2)
    assert not presented_table.tables_equivalent(shown, rebound, 61)
    assert not presented_table.tables_equivalent(shown, _table(labels), 99)  # no such row


@pytest.mark.parametrize("target", ["Yes", "1"])
def test_real_pipeline_never_resubmits_onto_a_changed_menu(monkeypatch, target):
    # Through the real handle_act: the surface changes under the
    # act and the bridge refuses with proven non-execution; the menu the agent
    # saw ("Yes"/"No") is gone, so no second submission may happen.
    from test_handlers import MockClient
    monkeypatch.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
    client = MockClient()
    client._state = {"pending_request": {"type": "choice_request", "id": "req-1", "choices": ["Yes", "No"]}}
    _ = client.presented_decision
    count = {"n": 0}
    def act(t, _nonce=None):
        client.calls.append(("act", t))
        count["n"] += 1
        if count["n"] == 1:
            client._state = {"pending_request": {"type": "choice_request", "id": "req-2",
                                                 "choices": ["Yes", "Sell the horse"]}}
            return {"ok": False, "success": False, "transaction_state": "failed", "reason": "stale_surface",
                    "execution_applied": False, "action_nonce": "nonce-A", "pending": False,
                    "error": "The interaction changed while the action was being accepted"}
        return {"ok": True, "success": True, "resolved_as": "choice"}
    client.act = act
    result = handlers.handle_act(handlers.HandlerContext(client=client), {"target": target, "wait": False})
    # A label resolved against a request-only menu is submitted as its row id.
    assert [call for call in client.calls if call[0] == "act"] == [("act", int(target) if target.isdigit() else "1")]
    assert result.get("success") is not True


def _menu_state(request_id, labels):
    from test_handlers import _state_with_decision
    from vnflight.action_surface import (actionable_request_surface, decision_surface_rows,
                                         project_presented_actionable_items)
    raw = _state_with_decision({"pending_request": {"type": "choice_request", "id": request_id,
                                                    "choices": labels}})
    raw["decision"]["surface_rows"] = decision_surface_rows(
        {}, actionable_request_surface(raw["pending_request"]), project_presented_actionable_items)
    return raw


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("race,target", [(False, "Yes"), (True, "Yes"), (True, "1")])
def test_public_and_direct_routes_retry_only_onto_the_shown_menu(monkeypatch, public, race, target):
    # Through handle_tool (CLI/MCP) an
    # unchanged menu is retried, pinned by number; a menu that changes right
    # after the private check receives nothing, for labels and numbers.
    from test_handlers import MockClient
    monkeypatch.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
    for name in ("VNFLIGHT_ACT_AUTO_RETRY", "VNFLIGHT_ACT_AUTO_RETRY_LIMIT", "VNFLIGHT_ACT_RETRY_NOTES"):
        monkeypatch.delenv(name, raising=False)
    client = MockClient()
    client._state = _menu_state("req-1", ["Yes", "No"])
    _ = client.presented_decision
    submitted = []
    def act(t, _nonce=None):
        submitted.append((str(t), client._state["pending_request"]["id"]))
        if len(submitted) == 1:
            return {"ok": False, "success": False, "transaction_state": "failed", "reason": "stale_surface",
                    "execution_applied": False, "action_nonce": "A", "pending": False, "error": "frame unavailable"}
        return {"ok": True, "success": True, "resolved_as": "choice"}
    client.act = act
    real = presented_table.retry_rebind
    def rebind(ctx, deadline, shown, number):
        frozen = real(ctx, deadline, shown, number)
        if frozen is not None and race:
            client._state = _menu_state("req-2", ["Yes", "Sell the horse"])
        return frozen
    monkeypatch.setattr(presented_table, "retry_rebind", rebind)
    ctx = handlers.HandlerContext(client=client)
    params = {"target": target, "wait": False}
    result = handlers.handle_tool(ctx, "act", params) if public else handlers.handle_act(ctx, params)
    if race:
        assert all(menu == "req-1" for _, menu in submitted), submitted
        assert result.get("retry") == "refused"
    else:
        assert submitted == [("1", "req-1"), ("1", "req-1")]  # the resolved row id, then the pinned retry
        assert result.get("retry") in ("succeeded", "pending")


@pytest.mark.parametrize("count", [2, 62])
def test_reordered_native_buttons_beyond_any_diagnostic_cap_are_not_retried(monkeypatch, count):
    # A probe, kept as written: native buttons keep stable ids and
    # revisions, so swapping 61 and 62 leaves the occurrence map equal and
    # passed the bounded diagnostic comparison; the retry submitted b62 for
    # the agent's b61. The complete ordered table refuses.
    from test_handlers import MockClient, _state_with_decision
    from vnflight.action_surface import decision_surface_rows, project_presented_actionable_items
    monkeypatch.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
    for name in ("VNFLIGHT_ACT_AUTO_RETRY", "VNFLIGHT_ACT_AUTO_RETRY_LIMIT", "VNFLIGHT_ACT_RETRY_NOTES"):
        monkeypatch.delenv(name, raising=False)
    def screen(rows):
        rows = [dict(row, index=i) for i, row in enumerate(rows, 1)]
        raw = _state_with_decision({"game_state": {
            "interactions": rows,
            "screen_buttons": [dict(row, label=row["display_label"]) for row in rows]}})
        raw["decision"]["surface_rows"] = decision_surface_rows(
            raw["game_state"], {}, project_presented_actionable_items)
        return raw
    rows = [dict(id="b%d" % i, display_label="Button %d" % i, source="button", type="button", screen="hub",
                 enabled=True, binding_revision=1, binding_support="native", action_strs=["Return(%d)" % i])
            for i in range(1, count + 1)]
    before = screen(rows)
    after = screen(rows[:-2] + [rows[-1], rows[-2]])
    assert presented_table.decisions_equivalent(before["decision"], after["decision"])
    client = MockClient()
    client._state = before
    client.presented_decision["interactions"] = before["game_state"]["interactions"]
    submitted = []
    def act(t, _nonce=None):
        submitted.append(str(t))
        if len(submitted) == 1:
            client._state = after
            return {"ok": False, "success": False, "transaction_state": "failed", "reason": "stale_surface",
                    "execution_applied": False, "action_nonce": "A", "pending": False, "error": "frame unavailable"}
        return {"ok": True, "success": True, "resolved_as": "button"}
    client.act = act
    result = handlers.handle_tool(handlers.HandlerContext(client=client), "act",
                                  {"target": str(count - 1), "wait": False})
    assert submitted == ["b%d" % (count - 1)], submitted
    assert result.get("retry") == "skipped"


@pytest.mark.parametrize("count", [2, 62])
def test_reordered_request_choices_are_not_retried(monkeypatch, count):
    # Request-only choices: identities include index and label, so a swap
    # changes the occurrence map and the decision check already refuses.
    from test_handlers import MockClient, _state_with_decision
    from vnflight.action_surface import (actionable_request_surface, decision_surface_rows,
                                         project_presented_actionable_items)
    monkeypatch.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
    for name in ("VNFLIGHT_ACT_AUTO_RETRY", "VNFLIGHT_ACT_AUTO_RETRY_LIMIT", "VNFLIGHT_ACT_RETRY_NOTES"):
        monkeypatch.delenv(name, raising=False)
    def menu(labels):
        raw = _state_with_decision({"pending_request": {"type": "choice_request", "id": "req",
                                                        "choices": labels}})
        raw["decision"]["surface_rows"] = decision_surface_rows(
            {}, actionable_request_surface(raw["pending_request"]), project_presented_actionable_items)
        return raw
    labels = ["b%d" % i for i in range(1, count + 1)]
    swapped = labels[:-2] + [labels[-1], labels[-2]]
    client = MockClient()
    client._state = menu(labels)
    _ = client.presented_decision
    submitted = []
    def act(t, _nonce=None):
        submitted.append(str(t))
        if len(submitted) == 1:
            client._state = menu(swapped)
            return {"ok": False, "success": False, "transaction_state": "failed", "reason": "stale_surface",
                    "execution_applied": False, "action_nonce": "A", "pending": False, "error": "frame unavailable"}
        return {"ok": True, "success": True, "resolved_as": "choice"}
    client.act = act
    target = str(count - 1)
    result = handlers.handle_tool(handlers.HandlerContext(client=client), "act", {"target": target, "wait": False})
    assert submitted == [target], submitted
    assert result.get("retry") == "skipped"


def test_a_refusal_carrying_a_late_command_correction_is_not_retried():
    # The refused act's drain had consumed a late
    # "Save was NOT written"; the retry replaced the result and lost it.
    from vnflight import handlers as h
    refused = dict(ok=False, success=False, reason='stale_surface', action_nonce='attempt-1',
                   transaction_state='failed', execution_applied=False)
    assert h._act_retryable_refusal(refused) == 'stale_surface'
    late = dict(refused, command_results=[dict(command='save', nonce='old-save', success=False,
                                               error='Save was NOT written')])
    assert h._act_retryable_refusal(late) is None
    assert h._act_retryable_refusal(dict(refused, command_result_note='[Late result] save failed')) is None


def test_a_refusal_carrying_consumed_status_ending_or_overlay_rows_is_not_retried():
    # The first list of carried rows missed stat deltas, ending and
    # lifecycle rows and once-only overlay rows; a retry lost them.
    from vnflight import handlers as h
    refused = dict(ok=False, success=False, reason='stale_surface', action_nonce='attempt-1',
                   transaction_state='failed', execution_applied=False, status='failed')
    assert h._act_retryable_refusal(refused) == 'stale_surface'  # a state string is not a delta
    for carried in (dict(_data=dict(status=dict(stats=[dict(name='coins', delta=1)]))),
                    dict(endings=[dict(name='fixture ending')]),
                    dict(_data=dict(lifecycle=[dict(kind='game_ended')])),
                    dict(_overlay_deliveries=[dict(tag='notice')]),
                    dict(wait=dict(_delivered_output=True))):
        assert h._act_retryable_refusal(dict(refused, **carried)) is None, carried


def test_promoting_a_newer_render_keeps_an_earlier_command_correction():
    # Promotion replaced command_results with the
    # newer render's, so a drained "Save was NOT written" vanished.
    from vnflight import handlers as h
    correction = dict(command='save', nonce='old-save', success=False, error='Save was NOT written')
    result = {'text': 'older', 'command_results': [correction]}
    h._merge_newer_render(result, {'text': 'newer'}, keep_story=False)
    assert result['command_results'] == [correction]
    assert 'NOT written' in result.get('command_result_note', '')
    absorbed = {'text': 'older'}
    h._merge_newer_render(absorbed, {'command_results': [correction]}, keep_story=True, adopt_state=False)
    assert absorbed['command_results'] == [correction]


@pytest.mark.parametrize('carried', [
    dict(command_results=[dict(command='save', nonce='s', success=False, error='Save was NOT written')]),
    dict(lifecycle=[dict(kind='game_resumed')]),
    dict(control_notices=[dict(text='notice')]),
])
def test_the_pre_action_drain_treats_corrections_and_lifecycle_rows_as_delivered(carried):
    # The drain only stopped on story/status/overlay
    # rows and went ahead, discarding a drained correction or lifecycle row.
    from vnflight import handlers as h
    assert h._consumed_delivery(carried) is True
    assert h._consumed_delivery({'text': '(no new events)'}) is False


def test_plain_promotion_keeps_a_status_from_consumed_deltas():
    # A state render promoted over a wait that had
    # consumed "[inventory updated] bread" erased it for good.
    from vnflight import handlers as h
    result = {'text': 'older', 'status': '[inventory updated] bread',
              '_data': {'status': {'inventory': ['bread']}}}
    h._merge_newer_render(result, {'text': 'newer', 'status': 'waiting_for_input', '_data': {}}, keep_story=False)
    assert 'bread' in result['status']
    live = {'text': 'older', 'status': 'waiting_for_input', '_data': {}}
    h._merge_newer_render(live, {'text': 'newer', 'status': 'Waiting for choice'}, keep_story=False)
    assert live['status'] == 'Waiting for choice'


def test_absorbing_a_consumed_wait_keeps_ending_and_lifecycle_rows():
    # The post-advance recovery dropped a consumed
    # wait that carried only such rows.
    from vnflight import handlers as h
    result = {'text': 'kept'}
    h._merge_newer_render(result, {'endings': [{'name': 'fixture'}],
                                             'lifecycle': [{'kind': 'game_ended'}]}, keep_story=True, adopt_state=False)
    assert result['endings'] == [{'name': 'fixture'}] and result['lifecycle'] == [{'kind': 'game_ended'}]


@pytest.mark.parametrize("by", ["auto", "label"])
def test_retry_cannot_turn_a_button_id_into_a_different_rows_label(monkeypatch, by):
    from test_handlers import MockClient, _state_with_decision
    from vnflight.action_surface import decision_surface_rows, project_presented_actionable_items

    rows = [dict(id=screen + ":" + label, display_label=label, source="button", type="button",
                 screen=screen, index=i, enabled=True, binding_revision=1, binding_support="native",
                 action_strs=["Return(%d)" % i])
            for i, (screen, label) in enumerate([("map", "Garden"), ("quest", "map:Garden")], 1)]
    client = MockClient()
    state = _state_with_decision({"game_state": {"interactions": rows, "screen_buttons": [
        dict(row, label=row["display_label"]) for row in rows]}})
    state["decision"]["surface_rows"] = decision_surface_rows(
        state["game_state"], {}, project_presented_actionable_items)
    client._state = state
    ctx = handlers.HandlerContext(client=client)
    handlers.handle_tool(ctx, "state", {})
    submissions = []

    def act(target, _nonce=None):
        submissions.append(target)
        if len(submissions) == 1:
            return dict(ok=False, success=False, transaction_state="failed", reason="stale_surface",
                        execution_applied=False, action_nonce="one", pending=False, error="frame unavailable")
        return dict(ok=True, success=True, resolved_as="button")

    monkeypatch.setattr(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0.0)
    client.act = act
    handlers.handle_tool(ctx, "act", dict(target="map:Garden", by=by, wait=False))
    expected = "map:Garden" if by == "auto" else "quest:map:Garden"
    assert submissions and set(submissions) == {expected}
    if by == "label":
        assert len(submissions) == 2
