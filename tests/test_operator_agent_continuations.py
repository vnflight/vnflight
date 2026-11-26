"""Operator and delegated agent CLI sessions on one slot keep separate continuations.

A shared row let the operator's read consume the agent's story and replace its
presented decision, so the agent's numeric act picked a menu it never saw.
"""
import pytest
import json, sys
from session_fixtures import agent_sessions  # noqa: F401
from vnflight import cli, diagnostics
from vnflight.credentials import load_session, update_session
from vnflight.session_runtime import open_session, delegate_session


def _run(monkeypatch, capsys, env, *argv):
    for key in ("VNFLIGHT_SESSION_ENVELOPE", "VNFLIGHT_PRINCIPAL", "VNFLIGHT_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["vnflight", "--json"] + list(argv))
    capsys.readouterr()
    code = cli.main()
    return code, capsys.readouterr().out


def test_operator_read_does_not_consume_the_delegated_agents_story(monkeypatch, capsys, agent_sessions, tmp_path):
    monkeypatch.setattr(diagnostics, 'write_line', lambda *a: None)
    fx = agent_sessions[0]
    env = dict(fx.environment)
    data = env["VNFLIGHT_DATA_DIR"]
    # Operator session (owns the reservation), as tests' operator_session helper builds it.
    doc = load_session(env["VNFLIGHT_SESSION_ENVELOPE"])
    doc["principal"] = "operator"
    op_path = tmp_path / "a" / "data" / "sessions" / "operator.json"
    update_session(op_path, lambda _: None, initial=doc)
    op_env = dict(env, VNFLIGHT_SESSION_ENVELOPE=str(op_path), VNFLIGHT_PRINCIPAL="operator")
    op_runtime = open_session(environment=op_env, principal="operator")
    identity = fx.shim_client.credential.binding.game_launch_id
    agent_path = delegate_session(op_runtime, identity, tmp_path / "a" / "data" / "sessions" / "agent.json")
    ag_env = dict(env, VNFLIGHT_SESSION_ENVELOPE=agent_path, VNFLIGHT_PRINCIPAL="agent")

    game = fx.server.slots.get(fx.shim_client.credential.binding.slot_id)
    game.push_event({"type": "context", "context": "in_game"})
    game.push_event({"type": "narration", "text": "Line ONE for the agent."})
    code, out = _run(monkeypatch, capsys, ag_env, "wait", "--timeout", "1")
    game.push_event({"type": "narration", "text": "Line TWO for the agent."})
    # Operator oversight: a read with the operator's own session.
    code, out = _run(monkeypatch, capsys, op_env, "wait", "--timeout", "1")
    code, out = _run(monkeypatch, capsys, ag_env, "wait", "--timeout", "1")
    state = json.load(open(data + "/.vnflight_state.json", encoding="utf-8"))
    sys.stdout.flush()
    assert "TWO" in out, "delegated agent never saw Line TWO: the operator's read consumed it"


def _sessions(fx, tmp_path):
    env = dict(fx.environment)
    doc = load_session(env["VNFLIGHT_SESSION_ENVELOPE"])
    doc["principal"] = "operator"
    op_path = tmp_path / "a" / "data" / "sessions" / "operator.json"
    update_session(op_path, lambda _: None, initial=doc)
    op_env = dict(env, VNFLIGHT_SESSION_ENVELOPE=str(op_path), VNFLIGHT_PRINCIPAL="operator")
    op_runtime = open_session(environment=op_env, principal="operator")
    identity = fx.shim_client.credential.binding.game_launch_id
    agent_path = delegate_session(op_runtime, identity, tmp_path / "a" / "data" / "sessions" / "agent.json")
    return op_env, dict(env, VNFLIGHT_SESSION_ENVELOPE=agent_path, VNFLIGHT_PRINCIPAL="agent")


@pytest.mark.parametrize('operator_looks', [False, True])
def test_agent_numeric_act_never_uses_the_operators_presentation(operator_looks, monkeypatch, capsys, agent_sessions, tmp_path):
    monkeypatch.setattr(diagnostics, 'write_line', lambda *a: None)
    fx = agent_sessions[0]
    op_env, ag_env = _sessions(fx, tmp_path)
    game = fx.server.slots.get(fx.shim_client.credential.binding.slot_id)
    game.push_event({"type": "game_started", "game": "a"})
    game.set_pending_request({"type": "choice_request", "id": "m1", "choices": ["Go north", "Go south"]})
    code, out = _run(monkeypatch, capsys, ag_env, "state")
    # The game moves on to a new menu (e.g. human/other input); the agent has not looked yet.
    game.push_event({"type": "choice_resolved", "request_id": "m1", "index": 0})
    game.set_pending_request({"type": "choice_request", "id": "m2", "choices": ["Sign the confession", "Stay silent"]})
    if operator_looks:
        code, out = _run(monkeypatch, capsys, op_env, "wait", "--timeout", "1")
    code, out = _run(monkeypatch, capsys, ag_env, "act", "1", "--no-wait", "--timeout", "3")
    command = game.consume_command()
    # The agent saw m1 only: its numbered act is stale, never a pick on m2.
    assert command is None, command
    assert "stale_numbered_surface" in out or "unread_story" in out



def test_delegating_into_an_earlier_session_file_says_what_to_do(agent_sessions, tmp_path):
    # Repeating the documented delegate into the same file used to say
    # only "Existing session belongs to another bridge" (or "... already
    # contains a session"). The file is never overwritten; the error says
    # to pass a new --out-session-file or delete the old one.
    import copy
    from vnflight.credentials import CredentialError
    fx = agent_sessions[0]
    op_env, ag_env = _sessions(fx, tmp_path)
    op_runtime = open_session(environment=op_env, principal="operator")
    identity = fx.shim_client.credential.binding.game_launch_id
    same = tmp_path / "a" / "data" / "sessions" / "agent.json"
    before = same.read_bytes()
    with pytest.raises(CredentialError, match="already holds an earlier session.*new --out-session-file"):
        delegate_session(op_runtime, identity, same)
    assert same.read_bytes() == before
    # A file left by a delegation on an earlier bridge instance.
    stale = tmp_path / "stale.json"
    old = copy.deepcopy(load_session(ag_env["VNFLIGHT_SESSION_ENVELOPE"]))
    old["bridge"]["bridge_launch_id"] = "an-earlier-bridge"
    old["reservations"], old["active_reservation"] = {}, None
    update_session(stale, lambda _: None, initial=old)
    before = stale.read_bytes()
    with pytest.raises(CredentialError, match="delete that file once the agent using it has stopped"):
        delegate_session(op_runtime, identity, stale)
    assert stale.read_bytes() == before
    # A fresh file still works.
    assert delegate_session(op_runtime, identity, tmp_path / "agent-2.json")
