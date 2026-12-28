"""Native-confirmed input continuation and lost transport recovery."""
from format_helpers import patch_text_interface
from vnflight import navigation_handlers
import copy
import pytest
from vnflight.client import BridgeClient
from vnflight import format as vnflight_format
from vnflight.presented_table import set_binding

@pytest.fixture
def wire(monkeypatch):
    c = BridgeClient()
    now = [100.0]
    import vnflight.client as module
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    monkeypatch.setattr(module.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    state = {"instance_id": "game", "reset_generation": 1,
             "pending_request": {"type": "input_request", "id": "name", "prompt": "Name?"}}
    result = {"instance_id": "game", "reset_generation": 1, "current_instance_id": "game",
              "current_reset_generation": 1, "request_id": "name", "status": "available"}
    posts = []
    def get(path, params=None, timeout=3):
        if path == "/state": return 200, copy.deepcopy(state)
        assert path == "/input-result" and params['request_id'] == 'name'
        public = copy.deepcopy(result)
        if state['pending_request'].get('masked') and posts:
            public.pop('submitted_text', None)
            public.update(masked=True, attempt_matches=params.get('attempt_id') == posts[0]['attempt_id'])
        return 200, public
    def post(path, body, timeout=3):
        assert path == "/act"
        posts.append(copy.deepcopy(body))
        result.update(status="pending", input_nonce="native-1", submitted_text=body["text"])
        return 200, {"ok": True, "accepted": True, "confirmed": False, "success": False}
    monkeypatch.setattr(c, "_get", get)
    monkeypatch.setattr(c, "_post", post)
    return c, state, result, posts, now

def resolve(result):
    result.update(status="resolved", success=True, value="Alex", resolved_by="external")


def test_modal_block_keeps_original_input_until_native_completion(wire):
    c, state, result, posts, now = wire
    result["blocked"] = "Dismiss KIT first"
    answer = c.input_text("Alex")
    assert answer["reason"] == "input_blocked" and not answer["success"]
    assert answer["message"] == "Dismiss KIT first" and c._pending_input
    assert "error" not in answer and answer["ok"]
    resolve(result)
    assert c.input_text("Alex")["confirmed"]
    assert len(posts) == 1

def test_acceptance_never_becomes_native_success(wire):
    c, state, result, posts, now = wire
    answer = c.input_text("Alex", timeout=.5)
    assert answer["input_pending"] and not answer["success"] and not answer["confirmed"]
    assert len(posts) == 1 and c._pending_input
    assert c._acted_request_id is None

def test_native_confirmation_and_repeated_outcome(wire):
    c, state, result, posts, now = wire
    assert not c.input_text("Alex", wait=False)["success"]
    resolve(result)
    first = c.input_text("Alex", request_id="name")
    assert first["success"] and first["confirmed"] and not first["_input_outcome_replayed"]
    assert c._pending_input is None and c._acted_request_id == "name"
    again = c.input_text("Alex", request_id="name")
    assert again["success"] and again["_input_outcome_replayed"]
    assert len(posts) == 1

@pytest.mark.parametrize("accept_before_loss", [False, True])
def test_lost_post_uses_original_pinned_request(monkeypatch, wire, accept_before_loss):
    c, state, result, posts, now = wire
    base = c._post
    calls = []
    def post(path, body, timeout):
        calls.append(copy.deepcopy(body))
        if len(calls) == 1:
            if accept_before_loss:
                base(path, body, timeout)
                resolve(result)
            return 503, {"error": "lost response"}
        reply = base(path, body, timeout)
        resolve(result)
        return reply
    monkeypatch.setattr(c, "_post", post)
    answer = c.input_text("Alex", timeout=3)
    assert answer["confirmed"] and len(posts) == 1
    assert len(calls) == (1 if accept_before_loss else 2)
    assert all(body == calls[0] for body in calls)
    assert calls[0]["instance_id"] == "game" and calls[0]["reset_generation"] == 1

def test_changed_payload_cannot_replace_pending_input(wire):
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    assert c.input_text("Alice", wait=False)["reason"] == "input_in_progress"
    assert len(posts) == 1


@pytest.mark.parametrize('old_status', ['resolved', 'pending', 'unknown', 'wrong_timeline'])
@pytest.mark.parametrize('same_text', [False, True])
def test_new_visible_prompt_distinguishes_terminal_unknown_and_still_pending(monkeypatch, wire, old_status, same_text):
    c, state, old, posts, now = wire
    c.input_text('Alex', wait=False)
    if old_status == 'resolved': resolve(old)
    elif old_status == 'wrong_timeline':
        resolve(old)
        old['reset_generation'] = 2
    else: old['status'] = old_status
    state['pending_request'] = dict(type='input_request', id='next', prompt='Next?')
    next_result = dict(old, status='available', request_id='next', reset_generation=1)
    next_result.pop('submitted_text', None)
    def get(path, params=None, timeout=3):
        if path == '/state': return 200, copy.deepcopy(state)
        assert path == '/input-result'
        return 200, copy.deepcopy(old if params['request_id'] == 'name' else next_result)
    def post(path, body, timeout=3):
        assert path == '/act'
        posts.append(copy.deepcopy(body))
        next_result.update(status='pending', submitted_text=body['text'], input_nonce='native-2')
        return 200, dict(accepted=True, success=False)
    monkeypatch.setattr(c, '_get', get)
    monkeypatch.setattr(c, '_post', post)
    # The agent has actually been presented with the successor prompt: the
    # reply that showed it bound it (a read alone binds nothing).
    set_binding(c, 'next')
    answer = c.input_text('Alex' if same_text else 'Next value', wait=False)
    if old_status == 'resolved':
        assert answer['request_id'] == 'next' and answer['input_pending']
        assert len(posts) == 2 and posts[-1]['request_id'] == 'next'
    elif old_status == 'unknown':
        assert answer['reason'] == 'input_outcome_unknown' and answer['next_request_id'] == 'next'
        assert answer['input_pending'] is False and answer['retry_safe'] is False
        assert c._pending_input is None and len(posts) == 1
        # Retirement never transfers the old text. A second explicit call
        # supplies the new prompt's value and owns a new attempt identity.
        retry = c.input_text('New value', request_id='next', wait=False)
        assert retry['request_id'] == 'next' and len(posts) == 2
        assert posts[-1]['text'] == 'New value' and posts[-1]['attempt_id'] != posts[0]['attempt_id']
    else:
        assert answer['reason'] == 'input_in_progress'
        assert len(posts) == 1 and c._pending_input['body']['request_id'] == 'name'


def test_unknown_input_cannot_be_retired_by_an_unobserved_request_id(wire):
    c, state, old, posts, now = wire
    c.input_text('Alex', wait=False)
    old['status'] = 'unknown'
    result = c.input_text('New text', request_id='not-the-live-prompt', wait=False)
    assert result['reason'] == 'input_in_progress'
    assert c._pending_input['body']['request_id'] == 'name' and len(posts) == 1

@pytest.mark.parametrize("status", ["cancelled", "superseded"])
def test_native_cancellation_is_terminal_not_success(wire, status):
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    result.update(status=status, success=False)
    answer = c.input_text("Alex")
    assert not answer["success"] and not answer["confirmed"]
    assert c._pending_input is None and len(posts) == 1

def test_unknown_evicted_record_is_not_permission_to_mutate(wire):
    c, state, result, posts, now = wire
    result["status"] = "unknown"
    assert c.input_text("Alex")["reason"] == "input_outcome_unknown" and not posts


@pytest.mark.parametrize('explicit', [False, True])
def test_input_on_current_choice_is_a_refusal_not_unknown_delivery(wire, explicit, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    c, state, result, posts, now = wire
    state['pending_request'] = {'type': 'choice_request', 'id': 'choice', 'choices': ['Continue']}
    c.last_request_id = 'choice'
    answer = c.input_text('Alex', **({'request_id': 'choice'} if explicit else {}))
    assert answer['reason'] == 'input_not_requested'
    assert 'act()' in answer['error']
    assert answer['accepted'] is False and answer['retry_safe'] is False
    assert not posts and c._pending_input is None


def test_new_choice_does_not_hide_retained_old_input_confirmation(wire):
    c, state, result, posts, now = wire
    c.input_text('Alex', wait=False)
    resolve(result)
    assert c.input_text('Alex', request_id='name')['confirmed']
    state['pending_request'] = {'type': 'choice_request', 'id': 'choice', 'choices': ['Continue']}
    c.last_request_id = 'choice'
    answer = c.input_text('Alex', request_id='name')
    assert answer['confirmed'] and answer['_input_outcome_replayed']
    assert len(posts) == 1

def test_replaced_game_cannot_receive_old_pending_text(wire):
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    result.update(status="available", current_instance_id="replacement")
    assert c.input_text("Alex")["reason"] == "input_superseded"
    assert len(posts) == 1

def test_state_reads_do_not_consume_consequence_rows(wire):
    c, state, result, posts, now = wire
    c.cursor = 17
    c.input_text("Alex", wait=False)
    state["transcript"] = [{"type": "dialogue", "_seq": 18, "text": "Welcome Alex"}]
    resolve(result)
    assert c.input_text("Alex")["confirmed"] and c.cursor == 17


def test_actual_bridge_lost_get_recovers_before_native_confirmation(monkeypatch):
    from vnflight.bridge import GameState
    gs = GameState()
    gs.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    c = BridgeClient()
    deliveries = []
    executed = []
    def get(path, params=None, timeout=3):
        if path == "/state": return 200, gs.get_state()
        assert path == "/input-result"
        action = gs.consume_action("name")
        if action:
            deliveries.append(action)
            if len(deliveries) > 1:
                executed.append(action)
                gs.push_event({"type": "input_resolved", "request_id": "name",
                               "input_nonce": action["input_nonce"], "success": True,
                               "value": "Alex", "resolved_by": "external"})
        return 200, gs.get_input_result("name")
    def post(path, body, timeout=3):
        ok, msg = gs.submit_action(body)
        return (200 if ok else 409), {"accepted": ok, "message": msg}
    monkeypatch.setattr(c, "_get", get)
    monkeypatch.setattr(c, "_post", post)
    answer = c.input_text("Alex", timeout=2)
    assert answer["confirmed"] and answer["value"] == "Alex"
    assert len(deliveries) == 2 and deliveries[0] == deliveries[1]
    assert len(executed) == 1 and gs.consume_action("name") is None


def test_changed_retained_outcome_identity_is_not_confirmation(wire):
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    resolve(result)
    result["instance_id"] = "different-game"
    answer = c.input_text("Alex")
    assert not answer["confirmed"] and answer["reason"] == "input_superseded"


@pytest.mark.parametrize("accepted", [False, True])
def test_native_user_return_is_not_claimed_as_submitted_input(wire, accepted):
    c, state, result, posts, now = wire
    if accepted:
        c.input_text("Alex", wait=False)
    result.update(status="resolved", success=True, value="Alice", resolved_by="user")
    answer = c.input_text("Alex")
    assert answer["confirmed"] and not answer["success"] and answer["value"] == "Alice"
    assert answer["reason"] == "input_resolved_by_user"
    assert len(posts) == int(accepted) and c._pending_input is None


def test_handler_does_not_run_hook_or_quiet_wait_on_acceptance(monkeypatch, wire):
    from vnflight import handlers
    c, state, result, posts, now = wire
    monkeypatch.setattr(navigation_handlers, "_run_after_input_text_hook", lambda *a, **k: pytest.fail("Premature hook"))
    monkeypatch.setattr(navigation_handlers, "handle_wait", lambda *a, **k: pytest.fail("Premature generic wait"))
    answer = handlers.handle_input_text(handlers.HandlerContext(c), {"text": "Alex", "timeout": .3})
    assert not answer["confirmed"] and "wait" not in answer


def test_handler_delivers_native_consequence_once(monkeypatch, wire):
    from vnflight import handlers
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    resolve(result)
    hooks, waits = [], []
    monkeypatch.setattr(navigation_handlers, "_run_after_input_text_hook", lambda *a, **k: hooks.append(True))
    monkeypatch.setattr(navigation_handlers, "handle_wait", lambda *a, **k: waits.append(True) or {"text": "Welcome Alex"})
    ctx = handlers.HandlerContext(c)
    first = handlers.handle_input_text(ctx, {"text": "Alex"})
    again = handlers.handle_input_text(ctx, {"text": "Alex", "request_id": "name"})
    assert first["wait"]["text"] == "Welcome Alex"
    assert "wait" not in again and again["_input_outcome_replayed"]
    assert hooks == waits == [True]


@pytest.mark.parametrize('masked', [False, True])
def test_cli_persists_pending_input_and_delivered_outcome(monkeypatch, tmp_path, wire, masked):
    import json
    from argparse import Namespace
    from vnflight import cli
    from vnflight.lib import ClientState
    c, state, result, posts, now = wire
    state['pending_request']['masked'] = masked
    c.input_text("Alex", wait=False)
    store = ClientState(str(tmp_path))
    cli._save_session(c, Namespace(), store)
    saved = ClientState(str(tmp_path)).data[c.bridge_url]
    assert saved["pending_input"]["body"] == {k: v for k, v in posts[0].items() if k != 'text'}
    assert 'Alex' not in json.dumps(saved)
    assert set(saved['pending_input']) <= {'body', 'submitted', 'submission_unknown'}
    monkeypatch.setattr(BridgeClient, "auto_select_slot", lambda *a, **k: True)
    monkeypatch.setattr(BridgeClient, "_get", lambda self, *a, **k: c._get(*a, **k))
    monkeypatch.setattr(BridgeClient, "_post", lambda *a, **k: pytest.fail("Input resubmitted after native completion"))
    monkeypatch.setattr(cli, "_select_cli_session", lambda *args: BridgeClient(c.bridge_url))
    restored = cli._make_session(Namespace(bridge=c.bridge_url, target_slot=None, token=None), ClientState(str(tmp_path)))
    if masked:
        # A resumed masked attempt observes its original outcome, irrespective
        # of retry text. It neither compares that text nor sends it again.
        assert restored.input_text('Different', wait=False)['input_pending']
    else:
        assert restored.input_text('Different', wait=False)['reason'] == 'input_payload_mismatch'
    resolve(result)
    observed = restored.input_text("Alex")
    if masked:
        assert observed['previous_input_confirmed'] and not observed['confirmed']
    else:
        assert observed['confirmed']
    cli._save_session(restored, Namespace(), store)
    saved = ClientState(str(tmp_path)).data[c.bridge_url]
    assert saved["pending_input"] is None and saved["delivered_input_results"] == ["native-1"]


@pytest.mark.parametrize("changed", [{"instance_id": "new", "reset_generation": 1},
                                     {"instance_id": "game", "reset_generation": 2}])
def test_observed_epoch_change_retires_input_continuation(wire, changed):
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    assert c._pending_input
    assert c._observe_instance(changed)
    assert c._pending_input is None


def test_explicit_rebind_retires_input_continuation(wire):
    c, state, result, posts, now = wire
    c.input_text("Alex", wait=False)
    c._delivered_input_results = ["previous"]
    c.reset_binding()
    assert c._pending_input is None and c._delivered_input_results == []


def test_masked_attempt_survives_exit_after_post_before_cli_final_save(monkeypatch, tmp_path, wire):
    import json
    from argparse import Namespace
    from vnflight import cli
    from vnflight.lib import ClientState
    c, state, result, posts, now = wire
    state['pending_request']['masked'] = True
    monkeypatch.setattr(cli, '_select_cli_session', lambda *args: c)
    args = Namespace(bridge=c.bridge_url)
    cli._make_session(args, ClientState(str(tmp_path)))
    original = c._post
    def exit_after_post(*args, **kwargs):
        original(*args, **kwargs)
        raise SystemExit('simulated process exit after acceptance')
    monkeypatch.setattr(c, '_post', exit_after_post)
    with pytest.raises(SystemExit):
        c.input_text('secret PIN', wait=False)
    saved = ClientState(str(tmp_path)).data[c.bridge_url]
    assert saved['pending_input']['body']['attempt_id'] == posts[0]['attempt_id']
    assert 'secret PIN' not in json.dumps(saved)
    restored = BridgeClient(c.bridge_url)
    monkeypatch.setattr(restored, '_get', c._get)
    monkeypatch.setattr(restored, '_post', lambda *args, **kwargs: pytest.fail('resubmitted'))
    monkeypatch.setattr(cli, '_select_cli_session', lambda *args: restored)
    cli._make_session(args, ClientState(str(tmp_path)))
    resolve(result)
    result['value'] = None
    observed = restored.input_text('irrelevant')
    assert observed['previous_input_confirmed'] and not observed['confirmed']
    assert len(posts) == 1


def test_continuation_write_failure_prevents_input_submission(wire):
    c, state, result, posts, now = wire
    def unavailable(): raise OSError('state disk unavailable')
    c._continuation_writer = unavailable
    with pytest.raises(OSError): c.input_text('Alex')
    assert not posts


@pytest.mark.parametrize('code', [401, 403, 404, 410])
@pytest.mark.parametrize('selected', ['name', 'next'])
def test_unavailable_confirmation_retires_attempt_without_resend(monkeypatch, wire, code, selected):
    c, state, result, posts, now = wire
    c.input_text('Alex', wait=False)
    queries = []
    def unavailable(path, params=None, timeout=3):
        assert path == '/input-result' and params['request_id'] == 'name'
        queries.append(params)
        return code, {'error': 'result_unavailable'}
    monkeypatch.setattr(c, '_get', unavailable)
    answer = c.input_text('Alex', request_id=selected)
    assert answer['reason'] == 'input_confirmation_unavailable'
    assert answer['request_id'] == 'name' and answer['outcome_unconfirmed'] is True
    assert answer['success'] is False and answer['confirmed'] is False
    assert answer['input_pending'] is False and answer['retry_safe'] is False
    assert c._pending_input is None and len(posts) == 1
    assert queries[0]['attempt_id'] == posts[0]['attempt_id']


def test_missing_archived_attempt_does_not_transfer_text_to_selected_successor(wire):
    c, state, result, posts, now = wire
    c.input_text('Alex', wait=False)
    result.update(status='unknown', reservation_ended=True)
    answer = c.input_text('New text', request_id='next')
    assert answer['reason'] == 'input_outcome_unknown' and answer['request_id'] == 'name'
    assert answer['input_pending'] is False and answer['retry_safe'] is False
    assert c._pending_input is None and len(posts) == 1


@pytest.mark.parametrize("cancel", [True, False])
def test_call_ending_before_any_post_leaves_no_continuation(monkeypatch, wire, cancel):
    """A cancel or GET outage before the first POST sends nothing."""
    import vnflight.client as module
    c, state, result, posts, now = wire
    if cancel:
        monkeypatch.setattr(module, "cancellation_requested", lambda: True)
    else:
        real_get = c._get
        monkeypatch.setattr(c, "_get", lambda path, params=None, timeout=3: (
            real_get(path, params, timeout) if path == "/state" else (0, None)))
    answer = c.input_text("Alex", wait=False)
    assert answer["reason"] == ("call_cancelled_before_submission" if cancel
                                else "transport_timeout_before_submission")
    assert not answer["ok"] and not answer["input_pending"] and answer["retry_safe"]
    assert posts == [] and c._pending_input is None
    # Different text is not refused as input_in_progress afterwards.
    if cancel:
        monkeypatch.setattr(module, "cancellation_requested", lambda: False)
    else:
        monkeypatch.setattr(c, "_get", real_get)
    c.input_text("Alice", wait=False)
    assert [post["text"] for post in posts] == ["Alice"]
