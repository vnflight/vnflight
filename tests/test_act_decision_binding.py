import copy
import time
from types import SimpleNamespace as NS

import pytest

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.client import interaction_fingerprint
from credential_helpers import provision
from test_session_runtime import running_bridge
from test_shim_static import load_shim_functions


def menu(state, request_id="menu"):
    state.push_event({"type": "context", "context": "in_game"})
    state.set_pending_request({"type": "choice_request", "id": request_id,
                               "choices": ["Stay", "Leave"], "timeline_serial": 1})


BOUNDARIES = [
    {"type": "game_resumed", "reason": "rollback"},
    {"type": "game_resumed", "reason": "load"},
    {"type": "game_resumed", "reason": "load", "restore_id": "native"},
    {"type": "game_started"},
    {"type": "process_exiting", "reason": "quit"},
    {"type": "process_gone", "reason": "watchdog"},
    {"type": "left_to_title"},
]


@pytest.mark.parametrize("presentation", ["menu", "screen"])
@pytest.mark.parametrize("boundary", BOUNDARIES)
@pytest.mark.parametrize("phase", ["unsent", "served", "executing", "not_accepted"])
def test_timeline_matrix_never_dispatches_old_decision(boundary, phase, presentation):
    state = GameState()
    state.push_event({'type': 'narration', 'text': 'Playing'})
    if presentation == 'menu':
        menu(state)
    else:
        state.push_event(dict(type='game_state', interactions=[
            dict(id='rest', source='button', type='other', display_label='Rest')]))
    command = {"name": "act", "nonce": "old", "reset_generation": 0,
               "args": {"index": 1, "decision": state.get_state()["decision"]}}
    if phase != "not_accepted":
        assert state.submit_command_with_ack(command)[0]
    if phase in {"served", "executing"}:
        assert state.consume_command()["nonce"] == "old"
    if phase == "executing":
        state.push_event({"type": "command_result", "command": "act", "nonce": "old",
                          "success": True, "execution_pending": True})
    state.push_event(dict(boundary))
    if phase == "not_accepted":
        assert not state.submit_command_with_ack(command)[0]
    assert state.consume_command() is None
    assert not state.pending_commands


def test_matching_decision_dispatches_and_retry_deduplicates():
    state = GameState()
    menu(state)
    command = {"name": "act", "nonce": "one", "reset_generation": 0,
               "args": {"index": 1, "decision": state.get_state()["decision"]}}
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command() == command
    state.push_event({"type": "command_result", "command": "act", "nonce": "one",
                      "success": True})
    menu(state, "next")
    assert state.submit_command_with_ack(command)[2]["deduplicated"]
    assert state.consume_command() is None


def test_public_wait_keeps_numbered_choice_authority_at_deadline(running_bridge, monkeypatch):
    client = provision(running_bridge, 'wait-binding')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    menu(state)
    state.push_event(dict(type='game_state', choices=['Stay', 'Leave'], interactions=[
        dict(id=str(i), index=i, source='choice', type='choice', display_label=label)
        for i, label in enumerate(['Stay', 'Leave'], 1)]))
    client.state()
    from test_handlers import MockWaitResult
    # The event window and live pending snapshot differ in delivery metadata,
    # while owning exactly the same menu. Deadline fallback must retain proof.
    monkeypatch.setattr(client, 'wait', lambda **kw: MockWaitResult(
        pending=dict(state.pending_request, _source_ts=123)))
    context = handlers.HandlerContext(client)
    shown = handlers.handle_tool(context, 'wait', dict(timeout=0, _result_deadline=time.monotonic()))
    assert shown.get('pending'), shown
    assert client.presented_decision, shown
    result = handlers.handle_tool(context, 'act', dict(target='2', wait=False))
    assert result.get('success') is True, result


@pytest.mark.parametrize("change", ["rollback", "request", "age"])
def test_uncertain_post_is_not_replayed_after_decision_changes(running_bridge, monkeypatch, change):
    client = provision(running_bridge, "binding")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    menu(state)
    real_post = client._post
    monkeypatch.setattr(client, "_post", lambda *a, **kw: (0, None))
    assert client.act_transaction(1, action_nonce="lost", accept_timeout=1)["pending"]
    original = copy.deepcopy(client._uncertain_act_commands["lost"])
    monkeypatch.setattr(client, "_post", real_post)
    if change == "rollback":
        state.push_event({"type": "game_resumed", "reason": "rollback"})
    elif change == "request":
        menu(state, "new")
    else:
        client._uncertain_act_commands["lost"]["decision_expires_at"] = time.time() - 1
        original["decision_expires_at"] = time.time() - 1
    result = client._wait_action_transaction("lost", timeout=.2, unknown_is_pending=False)
    assert result.transaction["reason"] == "outcome_unconfirmed"
    assert "lost" not in state._act_transactions
    assert not state.submit_command_with_ack(original)[0]
    assert "lost" not in client._uncertain_act_commands
    assert client._next_auto_action_nonce() is None
    assert client._wait_action_transaction("lost", timeout=.1, unknown_is_pending=False).transaction["transaction_state"] == "acceptance_unknown"


def test_label_resolution_pins_original_row_before_hook():
    from test_menu_numbering_end_to_end import menu_state, read_menu
    raw = menu_state()
    row = raw["game_state"]["interactions"][0]
    row.update(id="1", display_label="Go north", annotation="original")
    raw['pending_request']['choices'][0] = 'Go north'
    raw["decision"] = {"epoch": 1, "request_id": "original"}
    ctx, _ = read_menu(raw, False, "state")
    seen = {}
    original = ctx.client.act_transaction
    def spy(target, **kwargs):
        seen.update(target=target, **kwargs)
        return original(target, **kwargs)
    ctx.client.act_transaction = spy
    handlers.handle_act(ctx, {"target": "Go north", "wait": False})
    assert seen["expected_interaction"] == interaction_fingerprint(row)
    assert seen["expected_decision"] == raw["decision"]


def test_unknown_internal_id_is_not_reinterpreted_as_text():
    row = dict(id="other", display_label="Be friendly to the guard", index=1)
    ns = load_shim_functions("_vnf_resolve_act_interaction", namespace={
        "_vnf_runtime": NS(_vnf_current_interactions=[row]),
    })
    assert ns["_vnf_resolve_act_interaction"]({"id": "friendly"}) == (None, None)


def test_label_act_cannot_follow_a_renumbered_id_during_stream_hook(running_bridge):
    client = provision(running_bridge, "stream-hook")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.set_pending_request(dict(type="choice_request", id="menu", timeline_serial=1,
                                   choices=["Stay", "Go north"]))
    rows = [dict(id="1", index=1, source="choice", type="choice", display_label="Stay"),
            dict(id="2", index=2, source="choice", type="choice", display_label="Go north")]
    state.push_event(dict(type="game_state", choice_request_id="menu",
                         interactions=rows, choices=["Stay", "Go north"]))
    context = handlers.HandlerContext(client)
    shown = []
    def before_action(name, payload):
        shown.append(payload["target"])
        state.push_event(dict(type="game_state", choice_request_id="menu", interactions=[
            dict(rows[0], display_label="Go north"), dict(rows[1], display_label="Wait")],
            choices=["Go north", "Wait"]))
    context.hooks.before_action = before_action
    result = handlers.handle_act(context, {"target": "Go north", "wait": False})
    assert shown == ["Go north"]
    assert not result.get("ok")
    assert not state._act_transactions
    assert not state.pending_commands


def test_reissued_identical_menu_invalidates_presented_numbers(running_bridge):
    client = provision(running_bridge, "numbered-binding")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    menu(state)
    context = handlers.HandlerContext(client)
    handlers.handle_state(context, {})
    assert client.presented_decision["decision"]["request_id"] == "menu"
    menu(state, "new-menu")
    result = handlers.handle_act(context, {"target": "1", "wait": False})
    assert not result.get("ok")
    assert not state._act_transactions


def test_unknown_resend_uses_bridge_acceptance_reply(running_bridge, monkeypatch):
    client = provision(running_bridge, "resend-result")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    menu(state)
    real_post = client._post
    monkeypatch.setattr(client, "_post", lambda *a, **kw: (0, None))
    client.act_transaction(1, action_nonce="lost", accept_timeout=1)
    monkeypatch.setattr(client, "_post", real_post)
    result = client._wait_action_transaction("lost", timeout=.2)
    assert result.transaction["transaction_state"] == "accepted"
    assert len(state.pending_commands) == 1
    assert "lost" not in client._uncertain_act_commands


@pytest.mark.parametrize("field,value", [("timeline_serial", 2), ("request_id", "new")])
def test_shim_refuses_delivered_act_on_a_different_decision(field, value):
    decision = {"timeline_serial": 1, "request_id": "old"}
    live = dict(decision, **{field: value})
    ns = load_shim_functions("_vnf_act_decision_is_current", namespace={
        "_vnf_runtime": NS(timeline_serial=live["timeline_serial"]),
        "_vnf_current_menu_context": [{"req_id": live["request_id"]}],
        "_vnf_request": NS(request_id=live["request_id"]),
    })
    assert not ns['_vnf_act_decision_is_current'](decision, {'source': 'choice'})
    if field == 'request_id':
        assert ns['_vnf_act_decision_is_current'](decision, {'source': 'button'})
    else:
        assert not ns['_vnf_act_decision_is_current'](decision, {'source': 'button'})


def test_shim_keeps_explicit_resync_in_the_original_decision():
    ns = load_shim_functions("_vnf_act_decision_is_current", namespace={
        "_vnf_runtime": NS(timeline_serial=1),
        "_vnf_current_menu_context": [{"req_id": "resync-2",
                                       "reissue_root_request_id": "original"}],
        "_vnf_request": NS(request_id="resync-2"),
    })
    check = ns['_vnf_act_decision_is_current']
    assert check({"timeline_serial": 1, "request_id": "original"}, {"source": "choice"})
    assert not check({"timeline_serial": 1, "request_id": "other"}, {"source": "choice"})


def test_pending_inner_menu_cannot_borrow_outer_scrape_choices():
    from vnflight.decision import decision_interactions
    outer = [dict(type='choice', source='choice', display_label=label, id=label)
             for label in ('Deep', 'Shallow')]
    inner = dict(type='choice_request', id='inner', choices=['Deep A', 'Deep B'])
    rows = decision_interactions(dict(game_state={'interactions': outer}, pending_request=inner))
    assert [r['display_label'] for r in rows] == ['Deep A', 'Deep B']
    assert all(r['_request_only'] for r in rows)
    scrape = [dict(type='choice', source='choice', display_label=label, id=label)
              for label in inner['choices']]
    assert decision_interactions(dict(game_state={'interactions': scrape}, pending_request=inner)) == scrape
def test_disabled_choice_evidence_survives_pending_label_reconciliation():
    from vnflight.decision import decision_interactions
    rows = [dict(source='choice', type='choice', display_label='Unavailable',
                 disabled=True, binding_revision='disabled-proof'),
            dict(source='choice', type='choice', display_label='Available',
                 enabled=True, binding_revision='enabled-proof')]
    state = dict(game_state=dict(interactions=rows),
                 pending_request=dict(type='choice_request', choices=['Available']))
    assert decision_interactions(state) == rows


@pytest.mark.parametrize('projection', ['filtered', 'empty', 'different_request'])
def test_post_filter_choice_identity_replaces_only_its_own_initial_request(projection):
    from vnflight.decision import decision_interactions
    initial = [dict(id=str(i), display_label=name, source='choice', type='choice', choice_index=i)
               for i, name in enumerate(('Hidden', 'Leave'), 1)]
    visible = [dict(initial[1], id='1')]
    screen = dict(choice_request_id='menu', interactions=visible)
    if projection == 'empty': screen['interactions'] = []
    if projection == 'different_request': screen['choice_request_id'] = 'older-menu'
    state = dict(game_state=screen, pending_request=dict(id='menu', type='choice_request', interactions=initial))
    assert decision_interactions(state) == (initial if projection == 'different_request' else screen['interactions'])
