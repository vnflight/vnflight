"""First attachment and delayed screen catch-up have different ownership."""
from argparse import Namespace
import json
import sys

import pytest

from vnflight import cli
from vnflight.lib import ClientState


from session_fixtures import agent_sessions


@pytest.mark.parametrize("hint", ["missing", None])
def test_unresolved_slot_stops_before_restoring_session(monkeypatch, tmp_path, agent_sessions, hint):
    runtime = agent_sessions[0].runtime
    runtime.mutate(lambda doc: doc.update(active_reservation=None, reservations={}))
    state = ClientState(str(tmp_path / "continuation"))
    monkeypatch.setattr(state, "get_cursor", lambda *args: pytest.fail("Unscoped session must not be used"))
    args = Namespace(bridge=runtime.binding.bridge_url, target_slot=hint, _credential_runtime=runtime)
    with pytest.raises(ValueError, match="reservation"):
        cli._make_session(args, state)


@pytest.mark.parametrize("command", [["state"], ["act", "Start"]])
@pytest.mark.parametrize("json_mode", [False, True])
def test_missing_explicit_slot_is_a_cli_error(monkeypatch, tmp_path, capsys, command, json_mode, agent_sessions):
    fixture = agent_sessions[0]
    for key, value in fixture.environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli, "default_state_dir", lambda: str(tmp_path / "continuation"))
    monkeypatch.setattr(sys, "argv", ["vnflight", "--slot", "missing"]
                        + (["--json"] if json_mode else []) + command)
    assert cli.main() == 1
    output = capsys.readouterr().out
    message = json.loads(output)["error"] if json_mode else output
    assert "No unique reservation in the selected session" in message
    assert fixture.server.slots.get(fixture.client.credential.binding.slot_id).pending_command is None


@pytest.mark.parametrize("cursor", [0, 40])
def test_saved_cursor_is_not_fast_forwarded(monkeypatch, tmp_path, cursor, agent_sessions):
    fixture = agent_sessions[0]
    args = Namespace(bridge=fixture.client.bridge_url, target_slot="1", _credential_runtime=fixture.runtime)
    state = ClientState(str(tmp_path / "continuation"))
    # The continuation row is per session (see cli._cli_state_key).
    state.set_cursor(cli._cli_state_key(cli._select_cli_session(args, None)), cursor)
    state.save()
    restored = cli._make_session(args, ClientState(str(tmp_path / "continuation")))
    monkeypatch.setattr(restored, "attach_to_running_slot",
                        lambda **kwargs: pytest.fail("Continuation cannot skip unread rows"))
    cli._mark_current_events_seen_for_explicit_wait(restored, args)
    assert restored.cursor == cursor


def test_main_menu_state_does_not_rescue_ending_or_query_gameplay_stats(monkeypatch, capsys):
    class Session:
        def state(self):
            return {
                "status": "ended", "context": {"context": "main_menu"},
                "transcript": [
                    {"type": "screen_content", "texts": ["Old room"]},
                    {"type": "narration", "text": "Old ending passage"}],
            }

        def _get(self, path, **kwargs):
            assert path == "/screen"
            return 200, {"screen": {"main_menu": True, "texts": ["Title"], "buttons": []}}

        def poll(self, **kwargs):
            pytest.fail("Main menu must not poll for gameplay stats")

    monkeypatch.setattr(cli, "_make_session", lambda *args: Session())
    monkeypatch.setattr(cli, "_save_session", lambda *args: None)
    assert cli.cmd_state(Namespace(json=False, verbose=False), object()) == 0
    output = capsys.readouterr().out
    assert "Old ending passage" not in output
    assert "Recent:" not in output


def test_cli_guidance_does_not_rewrite_story_or_mutate_result():
    # Host guidance is worded for the CLI already and shim guidance
    # arrives in its CLI wording: the CLI rewrites no text.
    original = {
        "warning": "No choice yet; call wait() to continue.",
        "pending": 'Choices\nUse act <N> or act "<label>" to respond.',
        "text": "She wrote wait() in her notebook.",
    }
    result = cli._cli_result_guidance(original)
    assert result["warning"] == original["warning"]
    # One hint form everywhere now; the CLI passes it through untouched.
    assert result["pending"] == original["pending"]
    assert result["text"] == original["text"]
    assert "wait()" in original["warning"]
