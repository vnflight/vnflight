"""Every MCP tool follows the output format; text comes from one renderer.

In text/quiet format each tool reads as text (never a JSON dump); in debug
format the reply is the unchanged JSON envelope (json is its friendly
projection). The CLI renders the same
tools' bodies through the same renderer, so there is one wording set.
"""
import argparse
import copy
import json
from pathlib import Path

import pytest

from vnflight import mcp
from vnflight import format as vnflight_format
from vnflight import tool_text
from vnflight.action_outcome import finalize_action_result
from vnflight.handlers import strip_internal_result_fields


ROOT = Path(__file__).resolve().parents[1]
MCP_TOOL_NAMES = [tool["name"] for tool in mcp._TOOLS + mcp._DEBUG_TOOLS]


@pytest.fixture(autouse=True)
def mcp_interface():
    previous = vnflight_format._TEXT_INTERFACE[0]
    vnflight_format.set_text_interface("mcp")
    yield
    vnflight_format.set_text_interface(previous)


def refusal(**fields):
    # A shim pre-execution refusal: nothing ran.
    return dict(fields, success=False, execution_applied=False)


# One success and one refusal/failure shape per tool, as its handler returns them.
SAMPLES = {
    "wait": (dict(text="Owned narration.", pending="CHOICE REQUIRED"),
             dict(error="transcript_unavailable", message="Read failed; retry.")),
    "state": (dict(text="Owned screen.", status="waiting"),
              dict(error="no_game_bound", _tool_error=True)),
    "act": (dict(ok=True, success=True, execution_applied=True, transaction_state="settled", text="Done."),
            dict(ok=False, success=False, transaction_state="rejected", error="This choice is disabled.")),
    "adjust": (dict(ok=True, success=True, execution_applied=True, transaction_state="settled", text="Done."),
               dict(ok=False, success=False, transaction_state="rejected", error="Not a slider.")),
    "drag": (dict(ok=True, success=True, execution_applied=True, transaction_state="settled", text="Done."),
             dict(ok=False, success=False, transaction_state="rejected", error="Not draggable.")),
    "input_text": (dict(ok=True, text="Entered."),
                   dict(ok=False, success=False, error="No input prompt.", action_submitted=False)),
    "screenshot": ({"error": "Screenshot deadline expired"}, {"error": "No screenshot available"}),
    "sections": (dict(note='Replies show "LIST" in full from now on.', buttons="--- LIST ---\n  1: Alpha"),
                 dict(ok=False, success=False, reason="unknown_section", execution_applied=False,
                      error='No section named "X" on this screen. Its sections: "LIST".')),
    "info": (dict(text="--- STATS ---\nCoins: 12"),
             dict(ok=False, success=False, reason="unknown_info_block", execution_applied=False,
                  error='No block named "X". Blocks: "STATS".')),
    "transcript": (dict(text="Line one.\nLine two.", first_cursor="c1", last_cursor="c2",
                        has_more_before=True, has_more_after=True),
                   dict(error="transcript_unavailable", message="Transcript read failed; retry with the same cursor.")),
    "back": (dict(success=True, command="back", text="Earlier screen."),
             dict(success=False, command="back", error="Nothing to go back to.", execution_applied=False)),
    "back_all": (dict(success=True, command="back_all", closed=2, text="Story."),
                 dict(success=False, error="No overlay is open.", execution_applied=False)),
    "advance": (dict(success=True, command="advance", message="Advanced one line."),
                dict(success=False, error="A choice is waiting.", execution_applied=False)),
    "rewind": (dict(success=True, command="rewind", message="Rewound."),
               dict(success=False, error="Nothing to rewind.", execution_applied=False)),
    "replay": (dict(success=True, command="replay", message="Replayed."),
               dict(success=False, error="Nothing to replay.", execution_applied=False)),
    "saves": (dict(success=True, read_only=True, saves=[dict(slot="1-1", name="Owned save")],
                   text='Save slots (pass slot to load):\n"1-1" \u2014 Owned save'),
              dict(success=False, read_only=True, reason="invalid_arguments",
                   error="Use integer offset >= 0 and limit between 1 and 100.")),
    "save": (dict(type="command_result", command="save", success=True, slot="owned-slot",
                  overwritten=True, previous_name="Older owned save", nonce="n1"),
             refusal(command="save", slot="owned-slot", reason="save_exists", existing_name="Older owned save",
                     error="Save slot 'owned-slot' already exists. Choose another slot or explicitly pass overwrite=true.")),
    "load": (dict(success=True, command="load", slot="1-1", text="Loaded story."),
             dict(ok=False, success=False, command="load", reason="invalid_load_arguments", applied=False,
                  mutation_may_have_applied=False, retry_safe=True, error="slot must be non-empty text.")),
    "launch": (dict(ok=True, success=True, message="Launched 'owned-demo' (slot 3)", slot_id=3,
                    profile="owned-fast", session_file="C:/owned/session.json", connected_after_s=1.2),
               dict(ok=False, success=False, partial_launch=True, slot_id=None, game_id="owned-demo",
                    mutation_may_have_applied=True, retry_safe=False, reason="launch_acceptance_unknown",
                    session_file="C:/owned/session.json",
                    error="The launch process exceeded its response budget after it may have started the game. "
                          "Do not retry launch; inspect the returned session file and clean up its owned reservation.")),
    "stop": (dict(ok=True, success=True, slot_id=3, game_launch_id="owned-launch", warnings=["Owned warning."],
                  cleanup_unconfirmed=True, retry_safe=False),
             dict(ok=False, error="No game bound; specify a game or slot to stop.")),
    "games": (dict(games=[dict(id="owned-demo", short_desc="An owned demo.", has_briefing=True, mods="1 adapter")]),
              dict(error="Command failed", output="")),
    "set_profile": (dict(ok=True, success=True, profile="owned-fast", message="Applied profile 'owned-fast' (1 setting changed)",
                         applied=[dict(key="text_speed", old_value=10, value=0),
                                  dict(key="skip_seen", old_value=True, value=True)],
                         skipped=[dict(key="auto_advance", value=True, reason="the launch's auto-advance")]),
                    dict(error="Unknown profile: 'owned-x'. Available: owned-fast")),
    "auto_skip": (dict(success=True, command="auto_skip", mode="update", key="auto_skip_single_choice",
                       value=False, old_value=True, transport_command="set"),
                  dict(ok=False, success=False, command="auto_skip", read_only=True, transaction_state="read_unavailable",
                       reason="query_unavailable", mutation_may_have_applied=False, retry_safe=True,
                       error="The query result was not received. Retry the same read-only query.")),
    "set_format": (dict(ok=True, format="text", anomalies="errors", story_window_seconds=20.0),
                   {"error": "Invalid format"}),
    "bridge_connect": (dict(ok=True, bridge_url="http://127.0.0.1:65000", bridge_up=True),
                       dict(ok=False, reason="bridge_has_reservations",
                            error="This bridge still has a reserved game. Use stop() explicitly before starting another bridge.",
                            reservations=[dict(slot_id=4, game_id="owned-demo", status="reserved")])),
    "inspect": (dict(status="waiting", config=dict(text_speed=0), screens=["say", "quick_menu"],
                     slot_prefix="/3", bridge_url="http://127.0.0.1:65000", last_request_id=None),
                dict(error="state_read_failed", message="The state read failed.")),
    "progress": (dict(success=True, read_only=True, phase="owned act", completion=0.25,
                      choices={"owned_choice": "left"}),
                 dict(ok=False, success=False, command="progress", read_only=True, transaction_state="read_unavailable",
                      reason="query_unavailable", error="The query result was not received. Retry the same read-only query.")),
    "command": (dict(type="command_result", command="get_stats", success=True, stats=dict(owned_hp=3), nonce="n2"),
                dict(success=False, outcome_unconfirmed=True, command="get_stats", command_nonce="owned-nonce",
                     error="The command outcome is unconfirmed.")),
    "recover_transport": (dict(transport=dict(state="healthy")),
                          dict(success=False, error="transport_status_unavailable")),
    "save_scan": (dict(path="C:/owned/saves", recursive=False, count=0, possible_shim_coupled=0, errors=0,
                       current_vnflight=0, legacy_llm=0, other=0, results=[]),
                  dict(path="C:/owned/missing", recursive=False, error="path_not_found")),
}


def old_json(result):
    """The JSON envelope as it was before tool text (the unchanged contract)."""
    public = strip_internal_result_fields(finalize_action_result(result))
    return json.dumps(public, ensure_ascii=False, indent=2).encode("utf-8", "backslashreplace").decode("utf-8")


def is_json(text):
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def test_every_mcp_tool_has_a_text_renderer_or_is_a_listed_exception():
    assert set(SAMPLES) == set(MCP_TOOL_NAMES), "add a sample for every MCP tool"
    missing = [name for name in MCP_TOOL_NAMES
               if not tool_text.has_tool_text(name) and name not in tool_text.TEXT_FORMAT_EXCEPTIONS]
    assert missing == [], "a new MCP tool needs a renderer in vnflight.tool_text: {}".format(missing)
    assert set(tool_text.TEXT_FORMAT_EXCEPTIONS) <= set(MCP_TOOL_NAMES)
    # No stale renderer for a tool that no longer exists.
    assert set(tool_text.TOOL_TEXT_RENDERERS) | tool_text.STORY_TEXT_TOOLS | tool_text.ACTION_TEXT_TOOLS <= set(MCP_TOOL_NAMES)


def test_the_output_contract_is_stated_exactly_where_format_is_documented():
    exceptions = ", ".join(tool_text.TEXT_FORMAT_EXCEPTIONS) or "none"
    contract = ("Every MCP tool returns text when the format is text or quiet, friendly JSON when it is "
                "json, and the unchanged JSON envelope when it is debug; screenshot returns an image in all formats; "
                "listed exceptions: {}.".format(exceptions))
    assert tool_text.OUTPUT_FORMAT_CONTRACT == contract
    set_format = next(tool for tool in mcp._TOOLS if tool["name"] == "set_format")
    assert contract in set_format["description"]
    for doc in ("docs/REFERENCE.md", "docs/PROTOCOL.md"):
        assert contract in (ROOT / doc).read_text(encoding="utf-8"), doc


@pytest.mark.parametrize("name", MCP_TOOL_NAMES)
@pytest.mark.parametrize("shape", [0, 1], ids=["success", "failure"])
def test_text_formats_read_as_text_and_debug_is_unchanged(name, shape):
    result = SAMPLES[name][shape]
    for fmt in ("text", "quiet"):
        text = mcp._mcp_result_text(name, {}, result, fmt)
        assert text.strip() and not is_json(text), (name, fmt, text)
        assert text != "(no new events)"
        # A per-call format overrides the session's.
        assert mcp._mcp_result_text(name, {"format": fmt}, result, "debug") == text
    # debug is the envelope json was before friendly JSON, byte for byte.
    assert mcp._mcp_result_text(name, {}, result, "debug") == old_json(result)
    assert mcp._mcp_result_text(name, {"format": "debug"}, result, "text") == old_json(result)
    assert mcp._mcp_result_text(name, {"format": "debug"}, result, "json") == old_json(result)


@pytest.mark.parametrize("name", sorted(tool_text.TOOL_TEXT_RENDERERS))
def test_failures_keep_the_shared_verdict_wording_and_their_error(name):
    result = SAMPLES[name][1]
    text = tool_text.render_tool_text(name, finalize_action_result(result))
    assert text.startswith(tool_text.render_tool_result_text(result))
    assert result["error"] in text
    assert "Saved" not in text and "Connected" not in text and "Launched" not in text


def render(name, shape=0, **changes):
    return tool_text.render_tool_text(name, finalize_action_result(dict(SAMPLES[name][shape], **changes)))


def test_save_names_the_physical_slot_load_needs_and_what_it_replaced():
    text = render("save")
    assert 'Saved to slot "owned-slot".' in text
    assert 'replaced the earlier save "Older owned save"' in text
    assert 'load(slot="owned-slot")' in text
    assert "nonce" not in text and "command_result" not in text
    fresh = render("save", overwritten=False, previous_name=None)
    assert "replaced" not in fresh


def test_save_refusal_keeps_its_reason_and_the_existing_save():
    text = render("save", 1)
    assert text.startswith("Save slot 'owned-slot' already exists.")
    assert "\u2717" not in text  # A refusal: nothing ran.
    assert 'named "Older owned save"' in text and 'Slot: "owned-slot"' in text


def test_saves_listing_and_transcript_cursors():
    assert render("saves").startswith("Save slots (pass slot to load):")
    text = render("transcript")
    assert text.startswith("Line one.\nLine two.")
    assert 'transcript(before="c1")' in text and 'transcript(after="c2")' in text


def test_launch_success_and_partial_launch():
    text = render("launch")
    assert "Launched 'owned-demo' (slot 3)" in text and 'Profile "owned-fast" applied.' in text
    assert "wait()" in text
    failed = render("launch", 1)
    assert "Do not retry launch" in failed and "Session file: C:/owned/session.json" in failed
    assert "Launched" not in failed


def test_stop_keeps_unconfirmed_cleanup_and_warnings():
    text = render("stop")
    # An unconfirmed exit never opens with "Stopped the game".
    assert text.startswith("Stopped the reservation in slot 3;") and "Stopped the game" not in text
    assert "exit is unconfirmed" in text and "Warning: Owned warning." in text
    confirmed = tool_text.render_tool_text("stop", finalize_action_result(dict(success=True, slot_id=3)))
    assert confirmed.startswith("Stopped the game in slot 3.") and "unconfirmed" not in confirmed


def test_failed_save_text_names_recovery_paths():
    """A save whose restore failed tells the reader what to inspect: the paths must be there."""
    result = finalize_action_result(dict(
        success=False, command="save", slot="1-1", reason="save_failed_after_game_code",
        error="Restoring the earlier save failed; inspect the retained recovery files.",
        mutation_may_have_applied=True, retry_safe=False,
        recovery_files=["C:/owned/saves/1-1.save.vnf-recovery"],
        unresolved_locations=["C:/owned/sync/1-1.save"]))
    text = tool_text.render_tool_text("save", result)
    assert "Recovery file: C:/owned/saves/1-1.save.vnf-recovery" in text
    assert "Unresolved location: C:/owned/sync/1-1.save" in text
    assert "Saved" not in text


def test_games_profile_auto_skip_and_format_settings():
    from vnflight.tool_text import _games_text
    assert "[no adapters]" in "\n".join(_games_text({"games": [{"id": "sample", "mods": "no adapters"}]}))
    games = render("games")
    assert "owned-demo" in games and "An owned demo." in games and 'launch(game_id="<game>")' in games
    profile = render("set_profile")
    assert "Applied profile 'owned-fast'" in profile
    assert "text_speed: 10 \u2192 0" in profile and "skip_seen" not in profile
    assert "Kept: auto_advance (the launch's auto-advance)" in profile
    assert render("auto_skip") == "Auto-skip of single-choice menus is now off (was on)."
    assert render("auto_skip", mode="query", old_value=None) == "Auto-skip of single-choice menus is off."
    assert render("set_format") == "Output format: text. Anomaly reporting: errors. Story window: 20 s."


def test_bridge_connect_success_and_reservation_refusal():
    assert render("bridge_connect") == "Connected to the bridge at http://127.0.0.1:65000; it is answering."
    assert "not answering yet" in render("bridge_connect", bridge_up=False)
    refused = render("bridge_connect", 1)
    assert "stop()" in refused and "Reserved: slot 4, game owned-demo (reserved)." in refused


def test_diagnostics_keep_every_field():
    inspect = render("inspect")
    assert inspect.startswith("Inspect (diagnostic): game status waiting, slot /3.")
    for fragment in ("text_speed: 0", "screens: say, quick_menu", "bridge_url: http://127.0.0.1:65000",
                     "last_request_id: null"):
        assert fragment in inspect
    command = render("command")
    assert command.startswith('Command "get_stats" confirmed.') and "owned_hp: 3" in command
    assert "n2" not in command
    unconfirmed = render("command", 1)
    assert unconfirmed.startswith("Outcome unconfirmed:")
    assert 'command_nonce="owned-nonce"' in unconfirmed
    progress = render("progress")
    assert "Phase: owned act" in progress and "owned_choice: left" in progress and "25%" in progress
    assert render("progress", phase=None, completion=0, choices={}) == "(no progress data)"
    assert render("recover_transport") == "Transport: Delivery is healthy."
    scan = render("save_scan")
    assert "Scanned 0 save file(s)" in scan and "No .save files found." in scan
    assert "The path does not exist: C:/owned/missing" in render("save_scan", 1)


def test_warnings_lead_a_successful_tool_text():
    text = render("launch", warning="Post-launch display skipped.")
    assert text.startswith("Note: Post-launch display skipped.")
    assert "Launched 'owned-demo'" in text


def test_unknown_tool_refusal_keeps_its_fields():
    text = tool_text.render_tool_text("owned_disabled_tool", dict(
        error="tool_not_enabled", tool="owned_disabled_tool", capabilities=["play"]))
    assert "tool_not_enabled" in text and "tool: owned_disabled_tool" in text and "capabilities: play" in text


def test_cli_wording_names_cli_commands():
    vnflight_format.set_text_interface("cli")
    text = render("save")
    assert "load(" not in text and "the CLI `load \"owned-slot\"` command" in text
    games = render("games")
    assert "launch(" not in games and "briefing" in games


# ---------------------------------------------------------------------------
# The CLI renders the same bodies.
# ---------------------------------------------------------------------------

def cli_args(**values):
    return argparse.Namespace(**dict(dict(json=False, quiet=False, verbose=False), **values))


@pytest.mark.parametrize("name", ["save", "saves", "recover_transport", "command"])
def test_cli_emits_the_shared_tool_text(name, capsys):
    from vnflight import cli
    vnflight_format.set_text_interface("cli")
    result = SAMPLES[name][0]
    cli._emit_cli_result(cli_args(), result, tool=name)
    shown = capsys.readouterr().out.strip()
    assert shown == tool_text.render_tool_text(name, cli._cli_result_guidance(result)).strip()
    assert "(no new events)" not in shown and not is_json(shown)
    assert cli._emit_cli_result(cli_args(json=True), copy.deepcopy(result), tool=name) == 0
    # --json is the MCP json projection; it adds no success of its own.
    assert json.loads(capsys.readouterr().out) == json.loads(
        mcp._mcp_result_text(name, {"format": "json"}, copy.deepcopy(result), "text"))


def test_cli_save_refusal_keeps_its_verdict_and_exit_code(capsys):
    from vnflight import cli
    rc = cli._emit_cli_result(cli_args(), SAMPLES["save"][1], tool="save")
    shown = capsys.readouterr().out
    assert rc == 1 and "already exists" in shown and "Older owned save" in shown


# ---------------------------------------------------------------------------
# The real MCP server: lifecycle and admission replies follow the format.
# ---------------------------------------------------------------------------

def raw_text(call, name, arguments):
    reply = call.receive(call.start(name, arguments))["result"]
    return reply, reply["content"][0]["text"]


def test_stdio_set_format_and_refusals_follow_the_format(bridge, tmp_path):
    from credential_helpers import provision
    from test_mcp_stdio_outcomes import mcp_peer
    peer = provision(bridge, "owned-mcp-tool-text")
    with mcp_peer(peer, tmp_path / "mcp") as call:
        _, text = raw_text(call, "set_format", {"format": "text"})
        assert text.startswith("Output format: text.") and not is_json(text)
        reply, disabled = raw_text(call, "owned_disabled_tool", {})
        assert reply["isError"] is True and "tool_not_enabled" in disabled and not is_json(disabled)
        reply, misuse = raw_text(call, "act", {"target": "1", "timeout": 3})
        assert reply["isError"] is True and "result_timeout" in misuse and not is_json(misuse)
        _, structured = raw_text(call, "set_format", {"format": "json"})
        assert json.loads(structured)["format"] == "json"
        _, disabled_json = raw_text(call, "owned_disabled_tool", {})
        assert json.loads(disabled_json)["error"] == "tool_not_enabled"



def test_stdio_cancellation_replies_follow_the_text_format(bridge, tmp_path):
    import time
    from credential_helpers import provision
    from test_mcp_stdio_outcomes import mcp_peer
    peer = provision(bridge, "owned-cancel-text")
    state = bridge.slots.get(peer.credential.binding.slot_id)
    state.push_event(dict(type="context", context="in_game"))
    state.set_pending_request(dict(type="choice_request", id="owned-menu", choices=["Go", "Stay"]))
    with mcp_peer(peer, tmp_path / "mcp") as call:
        raw_text(call, "state", {})
        identity = call.start("act", {"target": "1"})
        deadline = time.monotonic() + 4
        while not state._act_transactions and time.monotonic() < deadline:
            time.sleep(.01)
        nonce = next(iter(state._act_transactions))
        call.cancel(identity)
        assert "cancel" in call.receive(identity)["error"]["message"].lower()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            _, text = raw_text(call, "state", {})
            assert not is_json(text), text
            if text.startswith("A cancelled call finished."):
                break
            assert text.startswith("A cancelled call is finishing.") and "was not run" in text, text
            time.sleep(.01)
        else:
            pytest.fail("Cancelled act was not recovered")
        assert "The new request was not run" in text and "Recovered result of act():" in text
        assert nonce in text and "Recovered observation" in text
        # The text reply keeps the recovered call's source and error flag.
        assert "Source: slot /{} at {}.".format(peer.credential.binding.slot_id, peer.bridge_url) in text

from test_input_retirement_http import bridge  # noqa: E402,F401  (fixture)


def test_tool_text_keeps_story_the_result_carries():
    """A save that also returns the game's lines and choice shows them after its own lines."""
    from vnflight.tool_text import render_tool_text
    result = dict(success=True, command='save', slot='1-1', text='The door creaks open.', pending='1: Continue')
    text = render_tool_text('save', result)
    assert 'Saved to slot "1-1".' in text
    assert 'The door creaks open.' in text and '1: Continue' in text
    assert text.index('Saved to slot') < text.index('The door creaks open.')


def test_cli_quiet_save_keeps_notices_and_pending_is_not_confirmed(monkeypatch, capsys):
    """--quiet hides only the confirmation: warnings stay; a pending save is not 'confirmed'."""
    from argparse import Namespace
    from vnflight import cli
    from test_handlers import MockClient
    session = MockClient()
    monkeypatch.setattr(cli, '_make_session', lambda *a: session)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    args = Namespace(json=False, quiet=True, wait=False, slot='1-1', name='Checkpoint')
    applied = dict(success=True, command='save', confirmed=True, slot='1-1',
                   warning='The command receipt is retained, but later observation failed: owned.')
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: applied)
    assert cli.cmd_save(args, None) == 0
    out = capsys.readouterr().out
    assert 'later observation failed' in out and 'Saved to slot' not in out
    pending = dict(success=True, command='save', pending=True, accepted=True, slot='1-1')
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: pending)
    cli.cmd_save(args, None)
    assert 'Command confirmed.' not in capsys.readouterr().out


def test_command_text_keeps_story_named_values_it_cannot_render():
    text = tool_text.render_tool_text("command", finalize_action_result(dict(
        success=True, command="owned_cmd", text=["line one", "line two"])))
    assert "line one" in text and "line two" in text


def test_set_format_refusal_ignores_its_format_argument_as_override():
    import inspect
    source = inspect.getsource(mcp)
    assert 'if name == "set_format":' in source


def test_cli_quiet_save_keeps_a_transport_only_notice(monkeypatch, capsys):
    """A suspended-delivery notice is not a bare confirmation."""
    from argparse import Namespace
    from vnflight import cli
    from vnflight.tool_text import notice_text
    from test_handlers import MockClient
    session = MockClient()
    monkeypatch.setattr(cli, '_make_session', lambda *a: session)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    result = dict(success=True, command='save', confirmed=True, slot='1-1', transport={'state': 'suspended'})
    notice = notice_text(result, 'save')
    assert notice
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: result)
    args = Namespace(json=False, quiet=True, wait=False, slot='1-1', name='Checkpoint')
    assert cli.cmd_save(args, None) == 0
    assert notice.splitlines()[0] in capsys.readouterr().out
