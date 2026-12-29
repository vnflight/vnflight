"""Input delivery may be pending; public observation must not disclose masks."""
import json
from types import SimpleNamespace as NS

import pytest

from vnflight.bridge import GameState
from vnflight.format import build_wait_data, format_pending_text
from vnflight.handlers import _latest_pending_request_event
from vnflight.cli import _emit_cli_result
from vnflight.format import build_state_data, format_state_text
from test_shim_static import load_shim_functions
from test_input_delivery_client import wire


@pytest.mark.parametrize('live', [None, dict(type='input_request', id='next', prompt='Next?')])
@pytest.mark.parametrize('expired', [True, False])
def test_wait_does_not_restore_historical_input_when_resolution_was_already_delivered(live, expired):
    from test_handlers import MockClient, MockWaitResult
    from vnflight.handlers import HandlerContext, handle_wait
    client = MockClient()
    old = dict(type='input_request', id='finished', prompt='Old password?', masked=True)
    client._wait_result = MockWaitResult(events=[old], pending=None)
    client._state = dict(status='running', pending_request=live)
    # No composition time remains for the old late reconciliation path.
    params = dict(timeout=0, format='json')
    if expired:
        params['_result_deadline'] = 0
    result = handle_wait(HandlerContext(client=client), params)
    assert (result.get('pending') or {}).get('prompt') != 'Old password?'
    if not expired and live:
        assert result['pending']['id'] == live['id']


def test_covered_accepted_input_is_pending_not_an_error(wire):
    client, state, result, posts, now = wire
    result["blocked"] = "Close Preferences to resume the accepted input."
    answer = client.input_text("Alex")
    assert answer["ok"] and answer["accepted"] and answer["input_pending"]
    assert not answer["confirmed"] and not answer["success"]
    assert "error" not in answer
    assert answer["message"] == result["blocked"]
    assert len(posts) == 1


def test_cli_accepted_pending_input_exits_zero_without_claiming_completion(wire, capsys):
    client, state, result, posts, now = wire
    result["blocked"] = "Close Preferences to resume the accepted input."
    answer = client.input_text("Alex")
    assert _emit_cli_result(NS(json=True, debug_json=True, quiet=False), answer) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["accepted"] and not printed["confirmed"] and not printed["success"]


@pytest.mark.parametrize('failure', ['input_attempt_mismatch', 'input_outcome_mismatch'])
def test_cli_pending_prompt_is_not_evidence_a_refused_input_was_accepted(monkeypatch, capsys, failure):
    from vnflight import cli
    from vnflight.client import BridgeClient
    state = GameState()
    state.set_pending_request(dict(type='input_request', id='pin', masked=True))
    assert state.submit_action(dict(type='input', request_id='pin', text='fixture-pin',
        instance_id=state.instance_id, reset_generation=state.reset_generation,
        attempt_id='a' * 32))[0]
    state.consume_action('pin')
    client = BridgeClient()
    client.last_request_id = 'pin'
    # Model a continuation: a consumed prompt is no longer a current input.
    # A fresh call without this identity correctly refuses before receipt lookup.
    client._pending_input = dict(body=dict(type='input', request_id='pin',
        instance_id=state.instance_id, reset_generation=state.reset_generation,
        attempt_id='b' * 32))
    def get(path, params=None, **kwargs):
        if path == '/state':
            return 200, state.get_state()
        assert path == '/input-result'
        result = state.get_input_result(params['request_id'], params.get('attempt_id'))
        if failure == 'input_outcome_mismatch':
            result = dict(result, request_id='another-prompt')
        return 200, result
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Refused input was sent'))
    monkeypatch.setattr(cli, '_make_session', lambda *a: client)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    args = cli.build_parser().parse_args(['--json', '--debug-json', 'input', 'different-fixture-pin'])
    assert cli.cmd_input(args, None) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['reason'] == failure and result['input_pending']
    # A mismatched attempt was never sent; only the receipt mismatch is a failure.
    assert result['action_outcome'] == ('refused' if failure == 'input_attempt_mismatch' else 'failed')
    assert result['ok'] is False


def test_resolved_prompt_is_not_reintroduced_from_a_drain():
    request = dict(type="input_request", id="password", prompt="Password?")
    events = [request, dict(type="input_resolved", request_id="password", success=True)]
    assert _latest_pending_request_event(events) is None
    assert "pending" not in build_wait_data(events, pending=request)
    successor = dict(type="input_request", id="next", prompt="Name?")
    assert _latest_pending_request_event(events + [successor]) == successor


@pytest.mark.parametrize("native_value", [None, "native-secret"])
def test_masked_input_public_state_and_outcome_are_redacted(native_value):
    state = GameState()
    state.set_pending_request(dict(type="input_request", id="password", prompt="Password?",
                                   masked=True, default="default-secret"))
    assert "default-secret" not in json.dumps(state.get_state())
    action = dict(type="input", request_id="password", text="submitted-secret",
                  instance_id=state.instance_id, reset_generation=state.reset_generation, attempt_id='a' * 32)
    assert state.submit_action(action)[0]
    delivery = state.consume_action("password")
    assert delivery["text"] == "submitted-secret"
    assert "submitted-secret" not in json.dumps(state.get_input_result("password"))
    outcome = dict(type="input_resolved", request_id="password", success=True,
                   input_nonce=delivery["input_nonce"], masked=True, resolved_by="external")
    if native_value is not None:
        outcome["value"] = native_value
    state.push_event(outcome)
    public = state.get_input_result("password")
    assert public["success"] and public["masked"]
    assert "value" not in public and "submitted_text" not in public
    assert "secret" not in json.dumps(state.get_state())
    # Replays compare random identity only, never a guess at the secret.
    assert state.submit_action(dict(action))[0]
    assert state.submit_action(dict(action, text="different"))[0]
    assert not state.submit_action(dict(action, attempt_id='b' * 32))[0]
    assert state.consume_action("password") is None


def test_masked_formatter_ignores_all_value_aliases():
    data = build_wait_data([], pending=dict(type="input_request", id="password", masked=True,
                                            prompt="Password?", default="secret", value="secret"))
    assert "secret" not in json.dumps(data)
    assert data["pending"]["masked"] is True
    assert "secret" not in format_pending_text(data["pending"])


@pytest.mark.parametrize('unverified', [False, True])
@pytest.mark.parametrize('masked', [False, True])
def test_prompt_verification_marker_survives_public_state_and_wait(unverified, masked):
    from vnflight.format import format_event
    raw = dict(type='input_request', id='name', prompt='Name for [hero]?',
               masked=masked, default='private-default')
    if unverified:
        raw['prompt_unverified'] = True
    state = GameState()
    state.set_pending_request(raw)
    for data in (build_state_data(state.get_state()), build_wait_data([], pending=raw)):
        pending = data['pending']
        assert pending.get('prompt_unverified', False) is unverified
        assert pending['prompt'] == raw['prompt']
        text = format_pending_text(pending)
        assert ('Prompt (unverified)' in text) is unverified
        if masked:
            assert 'private-default' not in json.dumps(data) + text
    for quiet in (False, True):
        text = format_event(raw, colour=False, quiet=quiet)
        assert ('Prompt (unverified)' in text) is unverified


def test_restarted_masked_input_uses_bridge_replay_without_a_local_password_verifier(monkeypatch):
    from vnflight.client import BridgeClient, input_continuation_metadata
    from vnflight.client_decisions import live_input_prompt
    state = GameState()
    state.set_pending_request(dict(type='input_request', id='pin', prompt='PIN?', masked=True))
    before_answer = live_input_prompt(state.get_state())
    client = BridgeClient()
    posts = []
    def get(path, params=None, **kwargs):
        return 200, state.get_state() if path == '/state' else state.get_input_result(params['request_id'], params.get('attempt_id'))
    def post(path, body, **kwargs):
        posts.append(dict(body))
        ok, message = state.submit_action(body)
        return (200 if ok else 409), dict(state.get_input_result('pin'), accepted=ok, message=message)
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    # A non-hex secret cannot accidentally occur inside a random UUID.
    secret = 'masked secret: 1234'
    client.input_text(secret, wait=False)
    action = state.consume_action('pin')
    assert action['text'] == secret
    leased_action = dict(state.pending_action)
    saved = input_continuation_metadata(client._pending_input)
    assert set(saved) <= {'body', 'submitted', 'submission_unknown'}
    assert set(saved['body']) == {'type', 'request_id', 'instance_id', 'reset_generation',
                                 'attempt_id', 'input_prompt_fingerprint'}
    assert saved['body']['input_prompt_fingerprint'] == before_answer['fingerprint']
    assert secret not in json.dumps(saved)
    # A new process has a random attempt identity, with no password verifier.
    client._pending_input = json.loads(json.dumps(saved))
    assert client.input_text('9999', wait=False)['input_pending']
    assert not client.input_text(secret, wait=False)['confirmed']
    assert state.pending_action == leased_action
    assert state.consume_action('pin')['input_nonce'] == action['input_nonce']
    state.push_event(dict(type='input_resolved', request_id='pin', input_nonce=action['input_nonce'],
                          success=True, masked=True, resolved_by='external'))
    recovered = client.input_text(secret)
    assert recovered['previous_input_confirmed'] and not recovered['confirmed']
    assert recovered['execution_applied'] is False
    assert state.consume_action('pin') is None
    assert len(posts) == 1


@pytest.mark.parametrize('closed', [False, True])
def test_masked_replay_cannot_discriminate_secret_guesses(closed):
    state = GameState()
    state.set_pending_request(dict(type='input_request', id='pin', masked=True))
    action = dict(type='input', text='1234', request_id='pin', attempt_id='a' * 32,
                  instance_id=state.instance_id, reset_generation=0)
    assert state.submit_action(dict(action))[0]
    state._slot_phase = 'closed' if closed else 'open'
    for attempt, expected in [('a' * 32, True), ('b' * 32, False), (None, False)]:
        replies = [state.submit_action(dict(action, attempt_id=attempt, text=guess))
                   for guess in ('1234', '9999', '0000')]
        assert all(row == replies[0] for row in replies)
        assert replies[0][0] is expected
    assert 'attempt_id' not in state.get_input_result('pin')


def test_game_menu_covers_input_without_losing_the_prompt():
    data = build_state_data(dict(status="waiting_for_input", context=dict(context="game_menu"),
                                pending_request=dict(type="input_request", id="name", prompt="Name?")))
    assert data["pending"]["covered"]
    assert "INPUT COVERED" in format_pending_text(data["pending"])
    assert "input_text(" not in format_pending_text(data["pending"])


@pytest.mark.parametrize("mask", ["*", ""])
@pytest.mark.parametrize("positional", [False, True])
def test_masked_native_input_returns_to_game_without_public_values(mask, positional):
    published, events, logs = [], [], []
    request = NS(request_id=None, input_delivery={}, poll_scope=None)

    def activate(identity, scope=None):
        request.request_id = identity
        request.poll_scope = scope
        request.input_delivery = dict(submitted=True, text="submitted-secret", input_nonce="nonce")

    def clear():
        request.request_id = None
        request.poll_scope = None

    def original(*args, **kwargs):
        assert (args[1] if len(args) > 1 else kwargs["default"]) == "default-secret"
        assert (args[8] if len(args) > 8 else kwargs["mask"]) == mask
        draw(args[0])
        return "submitted-secret"

    def transform(prompt, default, screen):
        assert not published, "Prompt transformation must precede publication"
        assert default == "", "A masked default must not reach the prompt transform"
        return "Masked prompt"

    def publish(kind, **kwargs):
        assert kwargs["prompt"] == "Masked prompt"
        published.append(kwargs)
        return "password"

    ns = load_shim_functions("_vnf_input_wrapper", namespace={
        "vnf_player": NS(enabled=True, debug=True), "_vnf_original_input": original,
        "_vnf_is_legacy": False, "_vnf_request": request, "_VNF_CONTROL_EXCEPTIONS": (),
        "_vnf_set_active_input_request": activate, "_vnf_clear_active_request": clear,
        "_vnf_transform_input_prompt": transform,
        "_vnf_stringify": str, "_vnf_text": str, "_vnf_log": logs.append,
        "_vnf_time": NS(time=lambda: 12),
        "renpy": NS(text=NS(extras=NS(filter_text_tags=lambda text, **kw: text))),
        "_vnf_client": NS(push_request=publish, cancel_request_retry=lambda rid: None,
                          push_event_sync=events.append)})
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    if positional:
        value = ns["_vnf_input_wrapper"]("Password?", "default-secret", None, "{}", None, None, None, "input", mask)
    else:
        value = ns["_vnf_input_wrapper"]("Password?", default="default-secret", mask=mask)
    assert value == "submitted-secret"
    assert events[0]["success"] and events[0]["masked"] and published[0]["masked"]
    assert "secret" not in json.dumps([published, events, logs])
