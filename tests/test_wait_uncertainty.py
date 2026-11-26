"""A lost act remains visible when ordinary waits hand back a new decision."""
import json
import time

import pytest

from session_fixtures import agent_sessions
from vnflight import cli
from vnflight.action_outcome import action_exit_code, action_outcome
from vnflight.client import BridgeClient
from vnflight.lib import ClientState
from vnflight.handlers import (
    HandlerContext, Hooks, _apply_transaction_to_output, handle_act, handle_state,
    handle_wait, render_tool_result_text,
)


def lost_action(fixture, monkeypatch):
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.push_event({"type": "context", "context": "in_game"})
    game.set_pending_request(dict(type="choice_request", id="first",
        choices=["Go left", "Go right"]))
    ctx = HandlerContext(client)
    handle_state(ctx, {"format": "text", "brief": False})
    original = client._post_continuation
    with monkeypatch.context() as patch:
        patch.setattr(client, "_post_continuation", lambda path, data, **kw:
            (0, {"error": "Connection failed: timed out"}) if path == "/command"
            else original(path, data, **kw))
        result = handle_act(ctx, {"target": "1", "wait": False})
    nonce = result["action_nonce"]
    assert result["transaction_state"] == "acceptance_unknown"
    game.push_event({"type": "narration", "text": "Someone turned the handle."})
    game.set_pending_request(dict(type="choice_request", id="next", choices=["Open the door"]))
    monkeypatch.setattr(client, "_post_continuation", lambda *a, **kw:
        pytest.fail("A retired action must never be resubmitted"))
    return ctx, nonce


@pytest.mark.parametrize("frontend", ["mcp", "cli"])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("expires_before_wait", [False, True])
def test_lost_action_verdict_and_current_decision_share_one_wait(
        agent_sessions, monkeypatch, capsys, frontend, explicit, expires_before_wait):
    ctx, nonce = lost_action(agent_sessions[0], monkeypatch)
    if expires_before_wait:
        ctx.client._uncertain_act_commands[nonce]["decision_expires_at"] = time.time() - 1
    if frontend == "cli":
        monkeypatch.setattr(cli, "_make_session", lambda *a: ctx.client)
        monkeypatch.setattr(cli, "_save_session", lambda *a: None)
        argv = ["--json", "--debug-json", "wait", "--timeout", "2"]
        if explicit:
            argv += ["--action-nonce", nonce]
        assert cli.cmd_wait(cli.build_parser().parse_args(argv), None) == 3
        result = json.loads(capsys.readouterr().out)
    else:
        params = {"format": "text", "timeout": 2}
        if explicit:
            params["action_nonce"] = nonce
        result = handle_wait(ctx, params)
    assert result["transaction_state"] == "acceptance_unknown"
    assert result["transaction"]["pending"] is False
    assert result["outcome_unconfirmed"] is True
    assert "unconfirmed" in result["warning"].lower()
    assert "state" in result["warning"] and "still settling" not in result["warning"]
    shown = json.dumps(result) if frontend == "cli" else render_tool_result_text(result)
    assert "unconfirmed" in shown.lower()
    if not explicit:
        assert "Open the door" in shown
        assert "Someone turned the handle." in shown


def test_plain_cli_text_prints_uncertainty_and_the_new_menu(agent_sessions, monkeypatch, capsys):
    ctx, nonce = lost_action(agent_sessions[0], monkeypatch)
    monkeypatch.setattr(cli, "_make_session", lambda *a: ctx.client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    args = cli.build_parser().parse_args(["wait", "--timeout", "2"])
    assert cli.cmd_wait(args, None) == 3
    shown = capsys.readouterr().out
    assert "unconfirmed" in shown and "state" in shown
    assert "Open the door" in shown and "Someone turned the handle." in shown


@pytest.mark.parametrize("status", [401, 403, 410])
def test_lookup_failure_remains_an_unconfirmed_action(agent_sessions, monkeypatch, status):
    ctx, nonce = lost_action(agent_sessions[0], monkeypatch)
    original = ctx.client._get
    monkeypatch.setattr(ctx.client, "_get", lambda path, *a, **kw:
        (status, {"error": "Lookup refused by fixture"}) if path == "/transaction"
        else original(path, *a, **kw))
    result = handle_wait(ctx, {"format": "text", "timeout": 2})
    assert result["action_nonce"] == nonce
    assert result["outcome_unconfirmed"] is True
    assert result["error"]
    assert "still settling" not in result.get("warning", "")
    assert action_exit_code(result) == 3


def test_definitive_receipt_replaces_lookup_evidence_without_erasing_game_error():
    for game_error in (None, "Native action raised"):
        out = {}
        _apply_transaction_to_output(out, dict(action_nonce="same", pending=True,
            transaction_state="acceptance_unknown", reason="bridge_unreachable"))
        assert action_outcome(out) == "unconfirmed"
        if game_error:
            out["error"] = game_error
        _apply_transaction_to_output(out, dict(action_nonce="same", pending=False,
            transaction_state="failed" if game_error else "settled"))
        assert action_outcome(out) == ("failed" if game_error else "applied")
        assert out.get("error") == game_error
        assert "outcome_unconfirmed" not in out


@pytest.mark.parametrize("status", [0, 401, 403, 410])
def test_plain_cli_lookup_outage_preserves_the_original_nonce(
        agent_sessions, monkeypatch, capsys, status):
    ctx, nonce = lost_action(agent_sessions[0], monkeypatch)
    def unavailable(*a, **kw):
        ctx.client.last_http_status = status
        ctx.client._bridge_up = status != 0
        return status, {"error": "Fixture receipt unavailable"}
    monkeypatch.setattr(ctx.client, "_get", unavailable)
    monkeypatch.setattr(ctx.client, "is_up", lambda: status != 0)
    monkeypatch.setattr(cli, "_make_session", lambda *a: ctx.client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    args = cli.build_parser().parse_args(["--json", "wait", "--timeout", ".5"])
    assert cli.cmd_wait(args, None) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["action_nonce"] == nonce
    assert result["action_outcome"] == "unconfirmed"
    assert "unconfirmed" in result["warning"]


@pytest.mark.parametrize("frontend", ["mcp", "cli"])
@pytest.mark.parametrize("status", [401, 403, 410])
def test_read_refusal_without_an_action_is_not_execution_uncertainty(
        agent_sessions, monkeypatch, capsys, frontend, status):
    client = agent_sessions[0].client
    def denied(*a, **kw):
        client.last_http_status = status
        client.last_http_error = "Fixture read refusal"
        client._bridge_up = True
        return status, {"error": "Fixture read refusal"}
    monkeypatch.setattr(client, "_get", denied)
    if frontend == "cli":
        monkeypatch.setattr(cli, "_make_session", lambda *a: client)
        monkeypatch.setattr(cli, "_save_session", lambda *a: None)
        args = cli.build_parser().parse_args(["--json", "wait", "--timeout", ".1"])
        assert cli.cmd_wait(args, None) == 1
        result = json.loads(capsys.readouterr().out)
    else:
        result = handle_wait(HandlerContext(client), {"timeout": .1})
        assert action_exit_code(result) == 1
    assert result.get("error")
    assert not result.get("action_nonce")
    assert not result.get("outcome_unconfirmed")
    assert "settling" not in result.get("warning", "")
    assert "unconfirmed" not in result.get("warning", "")


def test_zero_budget_retired_wait_keeps_terminal_guidance(agent_sessions, monkeypatch, capsys):
    ctx, nonce = lost_action(agent_sessions[0], monkeypatch)
    ctx.client._uncertain_act_commands[nonce]["decision_expires_at"] = time.time() - 1
    monkeypatch.setattr(cli, "_make_session", lambda *a: ctx.client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    assert cli.cmd_wait(cli.build_parser().parse_args(["--json", "--debug-json", "wait", "--timeout", "0"]), None) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["action_nonce"] == nonce
    assert result["transaction"]["pending"] is False
    assert "state" in result["warning"] and "still settling" not in result["warning"]


def test_interruption_keeps_the_failed_lookup_evidence(agent_sessions, monkeypatch):
    ctx, nonce = lost_action(agent_sessions[0], monkeypatch)
    original = ctx.client._get
    monkeypatch.setattr(ctx.client, "_get", lambda path, *a, **kw:
        (503, {"error": "Fixture receipt outage"}) if path == "/transaction"
        else original(path, *a, **kw))
    result = handle_wait(HandlerContext(ctx.client, hooks=Hooks(on_event=lambda batch: True)),
                         {"timeout": .2})
    assert result["_interrupted"] is True
    assert result["action_nonce"] == nonce
    assert result["transaction"]["http_status"] == 503
    assert result["error"] and action_exit_code(result) == 3


@pytest.mark.parametrize("retirement", ["age_cap", "unknown_streak"])
def test_abandoning_an_accepted_action_is_visible_once(agent_sessions, monkeypatch, capsys, retirement):
    client = agent_sessions[0].client
    game = agent_sessions[0].server.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="in_game"))
    game.set_pending_request(dict(type="choice_request", id="first", choices=["Left", "Right"]))
    ctx = HandlerContext(client)
    handle_state(ctx, dict(format="text", brief=False))
    submitted = handle_act(ctx, dict(target="1", wait=False))
    assert submitted["transaction_state"] == "accepted"
    nonce = submitted["action_nonce"]
    if retirement == "age_cap":
        client._action_nonce_started[nonce] = time.time() - 601
    else:
        from vnflight.client import _AUTO_ACTION_NONCE_UNKNOWN_STREAK
        client._action_nonce_unknown_streak[nonce] = _AUTO_ACTION_NONCE_UNKNOWN_STREAK
        original = client._get
        monkeypatch.setattr(client, "_get", lambda path, *a, **kw:
            (404, {}) if path == "/transaction" else original(path, *a, **kw))
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    args = cli.build_parser().parse_args(["--json", "--debug-json", "wait", "--timeout", ".1"])
    assert cli.cmd_wait(args, None) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["action_nonce"] == nonce
    assert result["transaction"]["pending"] is False
    assert "state" in result["warning"] and "unconfirmed" in result["warning"]
    assert nonce not in client._active_action_nonces


@pytest.mark.parametrize("reason", ["age_cap", "unknown_streak"])
def test_retired_occurrence_survives_cli_persistence(agent_sessions, monkeypatch, tmp_path, reason):
    client = agent_sessions[0].client
    client.state()
    client._track_action_nonce("known", 7)
    if reason == "age_cap":
        client._action_nonce_started["known"] = time.time() - 601
    else:
        from vnflight.client import _AUTO_ACTION_NONCE_UNKNOWN_STREAK
        client._action_nonce_unknown_streak["known"] = _AUTO_ACTION_NONCE_UNKNOWN_STREAK
    original = client._get
    monkeypatch.setattr(client, "_get", lambda path, *a, **kw:
        (404, {}) if path == "/transaction" else original(path, *a, **kw))
    first = handle_wait(HandlerContext(client), dict(timeout=.1))
    assert action_exit_code(first) == 3
    state = ClientState(str(tmp_path / "cli-state.json"))
    args = cli.build_parser().parse_args(["--json", "wait", "--action-nonce", "known", "--timeout", ".1"])
    cli._save_session(client, args, state)
    fresh = agent_sessions[0].runtime.client()
    fresh_get = fresh._get
    monkeypatch.setattr(fresh, "_get", lambda path, *a, **kw:
        (404, {}) if path == "/transaction" else fresh_get(path, *a, **kw))
    monkeypatch.setattr(cli, "_select_cli_session", lambda *a: fresh)
    restored = cli._make_session(args, ClientState(str(tmp_path / "cli-state.json")))
    result = handle_wait(HandlerContext(restored), dict(action_nonce="known", timeout=.1))
    assert restored._auto_action_nonce_retired["known"] == reason
    assert action_exit_code(result) == 3
    assert result["action_nonce"] == "known"
    assert result["transaction"]["pending"] is False
    assert "state" in result["warning"] and "still settling" not in result["warning"]


@pytest.mark.parametrize("state", ["accepted", "settled"])
def test_event_callback_exit_uses_the_same_occurrence_evidence(state):
    client = BridgeClient()
    current = dict(status="running", instance_id="test", reset_generation=1,
                   event_counter=1, game_state={"_seq": 1}, transcript=[])
    client._observe_instance(current)
    def get(path, params=None, **kw):
        if path == "/transaction":
            return 200, {"transaction": dict(action_nonce="known", action_id=7,
                transaction_state=state, pending=state != "settled", reset_generation=1,
                delivery_end=1, events=[] if "ack" in (params or {}) else [dict(
                    type="narration", text="Action-owned line.", action_id=7, _seq=1)])}
        return 200, dict(current)
    client._get = get
    client.is_up = lambda: True
    client._track_action_nonce("known", 7)
    client._action_nonce_started["known"] = time.time() - 601
    result = handle_wait(HandlerContext(client, hooks=Hooks(on_event=lambda batch: bool(batch))),
                         dict(timeout=.1))
    assert result["_interrupted"] is True
    assert "Action-owned line." in render_tool_result_text(result)
    assert action_exit_code(result) == (0 if state == "settled" else 3)
    if state == "accepted":
        assert result["transaction"]["pending"] is False
        assert "state" in result["warning"] and "still settling" not in result["warning"]
