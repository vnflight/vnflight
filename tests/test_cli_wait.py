from vnflight import navigation_handlers
import pytest
import os
import sys
import json
from argparse import Namespace
from unittest.mock import ANY

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from vnflight import cli, handlers
from vnflight.client import drain_stale_pending_request
from test_session_runtime import running_bridge, sleepers, runtime_for


@pytest.fixture
def owned_cli_stop(running_bridge, tmp_path, sleepers):
    from credential_helpers import provision
    from vnflight.lib import ClientState
    process = sleepers()
    client = provision(running_bridge, "owned_game", game_pid=process.pid)
    runtime = runtime_for(client, tmp_path / "agent", process)
    state = ClientState(str(tmp_path / "state"))
    args = Namespace(game=str(client.credential.binding.slot_id), target_slot=None,
                     bridge=client.bridge_url, json=False, _credential_runtime=runtime)
    return args, state, runtime, process, client


class FakeScreenSession:
    def __init__(self, screen):
        self.screen = screen

    def _get(self, path, timeout=2.0):
        if path == "/screen":
            return 200, {"screen": self.screen}
        return 404, {}

    def get_transcript(self, last_n=30):
        return []


class FakeClientState:
    def set_cursor(self, key, cursor):
        pass

    def set_last_request_id(self, key, request_id):
        pass

    def save(self):
        pass


class FakeResetState(FakeClientState):
    def set_continuation_metadata(self, key, values):
        self.data = getattr(self, 'data', {})
        self.data.setdefault(key, {}).update(values)


def test_cmd_launch_binds_followup_display_to_created_slot(monkeypatch, capsys):
    class FakeSession:
        bridge_url = "http://bridge"
        slot_prefix = "/42"

        def state(self):
            return {"context": {"context": "main_menu", "buttons": []}}

    seen_slots = []

    def fake_make_session(args, state):
        seen_slots.append(getattr(args, "target_slot", None))
        return FakeSession()

    monkeypatch.setattr(
        cli,
        "launch_game",
        lambda *args, **kwargs: (True, "Launched 'game' (slot 42)", 42),
    )
    monkeypatch.setattr(cli, "_make_session", fake_make_session)
    monkeypatch.setattr(cli, "_auto_apply_default_profile", lambda *args: None)
    monkeypatch.setattr(cli, "_save_session", lambda *args: None)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    args = Namespace(
        game="game",
        bridge="http://bridge",
        games_dir=None,
        fast_forward=False,
        auto=True,  # the parser default (no --no-auto)
        timeout=1,
        save_slot=None,
        quiet=False,
        json=True,
        wait=False,
        target_slot=None,
    )

    assert cli.cmd_launch(args, FakeClientState()) == 0
    assert seen_slots == ["42"]
    assert args.target_slot == "42"


def test_cmd_launch_quiet_applies_profile_without_cosmetic_state_poll(
    monkeypatch, capsys,
):
    monkeypatch.setattr(
        cli,
        "launch_game",
        lambda *args, **kwargs: (True, "Launched 'game' (slot 42)", 42),
    )
    session = object()
    profile_calls = []
    monkeypatch.setattr(cli, "_make_session", lambda *args, **kwargs: session)
    monkeypatch.setattr(cli, "_has_default_profile", lambda args: True)
    monkeypatch.setattr(
        cli,
        "_auto_apply_default_profile",
        lambda args, seen_session, state, emit=True: (
            profile_calls.append((seen_session, emit))
            or {"profile_applied": "turbo"}
        ),
    )
    args = Namespace(
        game="game",
        bridge="http://bridge",
        games_dir=None,
        fast_forward=False,
        auto=True,  # the parser default (no --no-auto)
        timeout=1,
        save_slot=None,
        quiet=True,
        json=True,
        wait=False,
        target_slot=None,
        token=None,
    )

    assert cli.cmd_launch(args, FakeClientState()) == 0
    assert args.target_slot == "42"
    assert profile_calls == [(session, False)]
    assert json.loads(capsys.readouterr().out) == {
        "success": True,
        "message": "Launched 'game' (slot 42)",
        "slot_id": 42,
        "profile_applied": "turbo",
    }


def test_cmd_launch_quiet_wait_applies_default_profile_once(monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "launch_game",
        lambda *args, **kwargs: (True, "Launched 'game' (slot 42)", 42),
    )
    session = object()
    profile_calls = []
    monkeypatch.setattr(cli, "_make_session", lambda *args: session)
    monkeypatch.setattr(
        cli, "_auto_apply_default_profile",
        lambda *args, **kwargs: (
            profile_calls.append(kwargs.get("emit", True))
            or {"profile_applied": "turbo"}
        ),
    )
    monkeypatch.setattr(cli, "_perform_wait", lambda *args: 0)
    monkeypatch.setattr(cli, "_has_default_profile", lambda args: True)
    args = Namespace(
        game="game", bridge="http://bridge", games_dir=None,
        fast_forward=False, auto=True, timeout=1, save_slot=None,
        quiet=True, json=True, wait=True, target_slot=None, token=None,
    )

    assert cli.cmd_launch(args, FakeClientState()) == 0
    assert profile_calls == [False]
    # A --wait launch now prints a second, trailing JSON object carrying
    # first_choice_after_s (the --wait phase's own elapsed time) after the
    # launch receipt -- decode just the receipt here.
    receipt = json.JSONDecoder().raw_decode(capsys.readouterr().out)[0]
    assert receipt["profile_applied"] == "turbo"


def test_cmd_launch_deferred_profile_does_not_create_session(monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "launch_game",
        lambda *args, **kwargs: (True, "Launched 'game' (slot 42)", 42),
    )
    monkeypatch.setattr(
        cli, "_make_session",
        lambda *args: (_ for _ in ()).throw(
            AssertionError("deferred profile must not create a session")
        ),
    )
    args = Namespace(
        game="game", bridge="http://bridge", games_dir=None,
        fast_forward=False, auto=True, timeout=1, save_slot=None,
        quiet=True, json=True, wait=False, target_slot=None, token=None,
        defer_default_profile=True,
    )

    assert cli.cmd_launch(args, FakeClientState()) == 0
    assert json.loads(capsys.readouterr().out)["slot_id"] == 42


def test_cmd_launch_preserves_explicit_zero_timeout(monkeypatch):
    seen = []

    def fake_launch_game(*args, **kwargs):
        seen.append(kwargs.get("connect_timeout"))
        return False, "Launch timeout must be greater than zero.", None

    monkeypatch.setattr(cli, "launch_game", fake_launch_game)
    args = Namespace(
        game="game",
        bridge="http://bridge",
        games_dir=None,
        fast_forward=False,
        auto=True,  # the parser default (no --no-auto)
        timeout=0,
        save_slot=None,
        quiet=True,
        json=True,
        wait=False,
        target_slot=None,
        token=None,
    )

    assert cli.cmd_launch(args, FakeClientState()) == 1
    assert seen == [0]


def test_cmd_wait_marks_current_events_seen_for_explicit_slot(monkeypatch):
    class FakeSession:
        def __init__(self):
            self.mark_calls = 0

        def mark_current_events_seen(self):
            self.mark_calls += 1
            return True

        def attach_to_running_slot(self, *, warn=None):
            return self.mark_current_events_seen()

    session = FakeSession()
    calls = []
    monkeypatch.setattr(cli, "_make_session", lambda args, state: session)
    monkeypatch.setattr(
        cli,
        "_perform_wait",
        lambda session, args, state, timeout: calls.append((session, timeout)) or 0,
    )

    args = Namespace(target_slot="23", timeout=5)

    assert cli.cmd_wait(args, FakeClientState()) == 0
    assert session.mark_calls == 1
    assert calls == [(session, 5)]


def test_cmd_wait_does_not_mark_current_events_seen_without_explicit_slot(
    monkeypatch,
):
    class FakeSession:
        def __init__(self):
            self.mark_calls = 0

        def mark_current_events_seen(self):
            self.mark_calls += 1
            return True

        def attach_to_running_slot(self, *, warn=None):
            return self.mark_current_events_seen()

    session = FakeSession()
    monkeypatch.setattr(cli, "_make_session", lambda args, state: session)
    monkeypatch.setattr(cli, "_perform_wait", lambda *args: 0)

    args = Namespace(target_slot=None, timeout=5)

    assert cli.cmd_wait(args, FakeClientState()) == 0
    assert session.mark_calls == 0


def test_cmd_wait_traces_failed_mark_current_events_seen(
    monkeypatch,
    capsys,
):
    class FakeSession:
        def mark_current_events_seen(self):
            return False

        def attach_to_running_slot(self, *, warn=None):
            if warn:
                warn("returned_false")
            return False

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())
    monkeypatch.setattr(cli, "_perform_wait", lambda *args: 0)

    args = Namespace(target_slot="23", timeout=5, trace_wait=True)

    assert cli.cmd_wait(args, FakeClientState()) == 0
    err = capsys.readouterr().err
    assert "mark_current_events_seen_failed" in err
    assert "returned_false" in err


def test_cmd_wait_traces_mark_current_events_seen_exception(
    monkeypatch,
    capsys,
):
    class FakeSession:
        def mark_current_events_seen(self):
            raise RuntimeError("bridge unavailable")

        def attach_to_running_slot(self, *, warn=None):
            if warn:
                warn("bridge unavailable")
            return False

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())
    monkeypatch.setattr(cli, "_perform_wait", lambda *args: 0)

    args = Namespace(target_slot="23", timeout=5, trace_wait=True)

    assert cli.cmd_wait(args, FakeClientState()) == 0
    err = capsys.readouterr().err
    assert "mark_current_events_seen_failed" in err
    assert "bridge unavailable" in err


def test_public_screen_payload_filters_focus_chrome_but_keeps_real_actions():
    buttons = [
        {"label": "History", "screen": "_focus_list", "actions": ["ShowMenu"]},
        {"label": "Talk", "screen": "_focus_list", "actions": ["ShowMenu"]},
        {"label": "Back", "screen": "_focus_list", "actions": ["Return"]},
        {"label": "Raw", "screen": "modal", "_displayable": object()},
    ]
    interactions = [
        {
            "display_label": "Skip",
            "screen": "_focus_list",
            "action_names": ["Skip"],
        },
        {
            "display_label": "Talk",
            "screen": "_focus_list",
            "action_names": ["ShowMenu"],
            "_raw": "hidden",
        },
        {
            "display_label": "Back",
            "screen": "_focus_list",
            "action_names": ["Return"],
        },
    ]

    assert [b["label"] for b in cli._public_screen_buttons(buttons)] == [
        "Talk",
        "Back",
        "Raw",
    ]
    assert "_displayable" not in cli._public_screen_buttons(buttons)[2]
    public_interactions = cli._public_interactions(interactions)
    assert [i["display_label"] for i in public_interactions] == ["Talk", "Back"]
    assert "_raw" not in public_interactions[0]


def test_cmd_act_uses_shared_handler(monkeypatch, capsys):
    calls = []

    class FakeSession:
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = 7
        last_request_id = "request-1"

    def fake_handle_tool(ctx, name, params):
        calls.append((ctx, name, params))
        return {
            "ok": True,
            "resolved_as": "button",
            "label": "Travel",
            "wait": {"text": "ignored nested copy"},
            "text": "You travel east.",
            "pending": "CHOICE REQUIRED\n1. Continue",
            "_footer": "Day 1 | HP 4/4",
        }

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())
    monkeypatch.setattr(cli, "handle_tool", fake_handle_tool)

    args = Namespace(
        target="Travel",
        wait=True,
        timeout=12,
        json=False,
        quiet=False,
    )

    assert cli.cmd_act(args, FakeClientState()) == 0

    out = capsys.readouterr().out
    assert "You travel east." in out
    assert "CHOICE REQUIRED" in out
    assert "Day 1 | HP 4/4" in out
    assert "Acted" not in out
    assert len(calls) == 1
    assert isinstance(calls[0][0].client, FakeSession)
    assert calls[0][0].allow_live_overlay_lookahead is False
    assert calls[0][1] == "act"
    assert calls[0][2] == {
        "target": "Travel",
        "wait": True,
        "timeout": 12,
        "format": "text",
    }


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("event_type", ["narration", "screen_content"])
def test_cli_act_withholds_menu_until_real_poll_drains_queued_story(
        monkeypatch, capsys, json_mode, event_type):
    from vnflight.client import BridgeClient, preserve_prefetched_events

    session = BridgeClient("http://127.0.0.1:18386")
    earlier = {"type": event_type, "_seq": 20, "action_id": 6,
               "text": "Earlier story", "texts": ["Earlier story"],
               "passive_overlay_delta": ["Earlier story"]}
    monkeypatch.setattr(session, "_get", lambda *a, **kw: (
        200, {"event_counter": 30,
              "transcript": [earlier] if session.cursor < 20 else []}))
    # A command-observation poll records ownership and advances the cursor,
    # but parks the event rather than delivering it to the CLI user.
    preserve_prefetched_events(session, session.poll())
    assert session.cursor == 20
    original = {"ok": True, "text": "Already delivered prefix",
                "pending": "HABITAT ROOM CHOICES", "buttons": "STATION MAP",
                "wait": {"pending": "HABITAT ROOM CHOICES",
                         "buttons": "STATION MAP"},
                "transaction": {"pending": False, "transaction_state": "settled"}}
    monkeypatch.setattr(cli, "_make_session", lambda *a: session)
    monkeypatch.setattr(cli, "handle_tool", lambda *a: original)
    args = Namespace(target="HABITAT", wait=True, timeout=5,
                     json=json_mode, debug_json=json_mode, quiet=False)
    saved = {}
    state = FakeClientState()
    state.set_deferred_events = lambda key, events: saved.update(events=events)
    assert cli.cmd_act(args, state) == 0
    output = capsys.readouterr().out
    assert "HABITAT ROOM CHOICES" not in output
    assert "STATION MAP" not in output
    assert "Earlier story is queued" in output
    assert "Already delivered prefix" in output
    assert session._prefetched_events == [earlier]
    assert saved["events"] == [earlier]
    assert original["wait"]["buttons"] == "STATION MAP"
    if json_mode:
        rendered = json.loads(output)
        assert rendered["transaction"]["pending"] is False
        assert rendered["story_continues"] is True
    # The normal poll, not the guard, consumes the parked row exactly once.
    assert session.poll() == [earlier]
    assert session.poll() == []
    assert cli._cli_withhold_queued_story_decision(session, original) is original


def test_cli_act_bookkeeping_does_not_withhold_menu():
    from types import SimpleNamespace
    session = SimpleNamespace(_prefetched_events=[
        {"type": "command_result", "_seq": 20},
        {"type": "game_state", "_seq": 21},
    ])
    result = {"ok": True, "pending": "Choose"}
    assert cli._cli_withhold_queued_story_decision(session, result) is result


def test_cmd_act_json_strips_nested_internal_wait_fields(monkeypatch, capsys):
    class FakeSession:
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = 7
        last_request_id = "request-1"

    def fake_handle_tool(ctx, name, params):
        assert name == "act"
        assert ctx.allow_live_overlay_lookahead is False
        return {
            "ok": True,
            "resolved_as": "choice",
            "label": "Continue",
            "_data": {"internal": True},
            "wait": {
                "pending": {"type": "choice", "choices": []},
                "_data": {"internal": True},
                "_pending_raw": {"type": "choice_request"},
                "_footer": "Day 1",
            },
        }

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())
    monkeypatch.setattr(cli, "handle_tool", fake_handle_tool)

    args = Namespace(
        target="Continue",
        wait=True,
        timeout=12,
        json=True,
        debug_json=True,
        quiet=False,
    )

    assert cli.cmd_act(args, FakeClientState()) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "_data" not in payload
    assert "_data" not in payload["wait"]
    assert "_pending_raw" not in payload["wait"]
    assert payload["wait"]["_footer"] == "Day 1"


def test_cmd_act_no_wait_prints_confirmation(monkeypatch, capsys):
    class FakeSession:
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = 0
        last_request_id = None

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())
    monkeypatch.setattr(
        cli,
        "handle_tool",
        lambda ctx, name, params: {
            "ok": True,
            "resolved_as": "choice",
            "label": "Friendly",
        },
    )

    args = Namespace(
        target="friendly",
        wait=False,
        timeout=None,
        json=False,
        quiet=False,
    )

    assert cli.cmd_act(args, FakeClientState()) == 0
    assert "Acted (choice): Friendly" in capsys.readouterr().out


def test_cmd_act_reports_handler_error(monkeypatch, capsys):
    class FakeSession:
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = 0
        last_request_id = None

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())
    monkeypatch.setattr(
        cli,
        "handle_tool",
        lambda ctx, name, params: {
            "error": "Interaction is disabled: 'Sleep'"
        },
    )

    args = Namespace(
        target="Sleep",
        wait=True,
        timeout=None,
        json=False,
        quiet=False,
    )

    assert cli.cmd_act(args, FakeClientState()) == 1
    assert "Interaction is disabled" in capsys.readouterr().out


def test_act_parser_defaults_to_wait_and_supports_no_wait():
    parser = cli.build_parser()

    args = parser.parse_args(["act", "friendly"])
    assert args.command == "act"
    assert args.target == "friendly"
    assert args.wait is True

    args = parser.parse_args(["act", "friendly", "--no-wait"])
    assert args.wait is False


def test_cmd_slots_reap_stale_frees_ended_and_dead_pid(monkeypatch, capsys):
    freed = []

    class FakeSlotsClient:
        def __init__(self, bridge):
            self.bridge = bridge

        def list_slots(self):
            return [
                {
                    "slot_id": 1,
                    "game_id": "ended_game",
                    "status": "ended",
                    "event_counter": 10,
                    "game_pid": 111,
                },
                {
                    "slot_id": 2,
                    "game_id": "dead_game",
                    "status": "idle",
                    "event_counter": 20,
                    "game_pid": 222,
                },
                {
                    "slot_id": 3,
                    "game_id": "live_game",
                    "status": "idle",
                    "event_counter": 30,
                    "game_pid": 333,
                },
            ]

        def free_slot(self, slot_id):
            freed.append(slot_id)
            return True, {"message": f"Slot {slot_id} freed."}

    from types import SimpleNamespace
    monkeypatch.setattr(cli, "_cli_runtime", lambda args: SimpleNamespace(client=lambda role: FakeSlotsClient(args.bridge)))
    monkeypatch.setattr(cli, "_is_process_alive", lambda pid: pid == 333)

    args = Namespace(
        bridge="http://bridge",
        reap_stale=True,
        admin_override=True,
        json=False,
    )

    assert cli.cmd_slots(args, FakeClientState()) == 0
    assert freed == [1, 2]
    out = capsys.readouterr().out
    assert "slot 1 ended_game (ended)" in out
    assert "slot 2 dead_game (dead_pid)" in out
    assert "live_game" not in out


def test_cmd_slots_reap_stale_reports_free_failures(monkeypatch, capsys):
    class FakeSlotsClient:
        def __init__(self, bridge):
            self.bridge = bridge

        def list_slots(self):
            return [
                {
                    "slot_id": 1,
                    "game_id": "stale_game",
                    "status": "ended",
                    "event_counter": 10,
                    "game_pid": 111,
                },
            ]

        def free_slot(self, slot_id):
            return False, {"error": "forbidden"}

    from types import SimpleNamespace
    monkeypatch.setattr(cli, "_cli_runtime", lambda args: SimpleNamespace(client=lambda role: FakeSlotsClient(args.bridge)))

    args = Namespace(
        bridge="http://bridge",
        reap_stale=True,
        admin_override=True,
        json=False,
    )

    assert cli.cmd_slots(args, FakeClientState()) == 1
    out = capsys.readouterr().out
    assert "kept: slot 1 stale_game (ended): forbidden" in out


def test_cmd_slots_reap_treats_already_gone_as_success(monkeypatch, capsys):
    class FakeSlotsClient:
        def __init__(self, bridge):
            self.bridge = bridge

        def list_slots(self):
            return [
                {
                    "slot_id": 1,
                    "game_id": "stale_game",
                    "status": "ended",
                    "event_counter": 10,
                    "game_pid": 111,
                },
            ]

        def free_slot(self, slot_id):
            return False, {"error": "No slot '1' to free."}

    from types import SimpleNamespace
    monkeypatch.setattr(cli, "_cli_runtime", lambda args: SimpleNamespace(client=lambda role: FakeSlotsClient(args.bridge)))

    args = Namespace(
        bridge="http://bridge",
        reap_stale=True,
        admin_override=True,
        json=False,
    )

    assert cli.cmd_slots(args, FakeClientState()) == 0
    out = capsys.readouterr().out
    assert "freed: slot 1 stale_game (ended)" in out


def test_cmd_stop_reports_slot_free_failure(owned_cli_stop, monkeypatch):
    from vnflight.client import BridgeClient
    args, state, runtime, process, client = owned_cli_stop
    monkeypatch.setattr(BridgeClient, "free_slot", lambda *a: (False, {"error": "fixture free refused"}))
    # The owned game was terminated before the free failed: unconfirmed.
    assert cli.cmd_stop(args, state) == 3
    process.wait(timeout=5)
    assert "process" in runtime.selected()[1]
    assert client.state() is not None


def test_cmd_stop_warns_and_releases_slot_when_process_survives_kill(owned_cli_stop, monkeypatch, capsys):
    from vnflight import session_runtime
    args, state, runtime, process, client = owned_cli_stop
    monkeypatch.setattr(session_runtime, "terminate_owned_process", lambda record: False)
    # Signalled but not confirmed: the unconfirmed stop result.
    assert cli.cmd_stop(args, state) == 3
    assert "may still be running" in capsys.readouterr().out
    assert process.poll() is None
    assert runtime.reservation_status(client.credential.binding.game_launch_id)[1]['state'] == 'ended'
    assert "process" in runtime.selected()[1]


def test_cmd_stop_frees_slot_before_reporting_success(owned_cli_stop, capsys):
    args, state, runtime, process, client = owned_cli_stop
    assert cli.cmd_stop(args, state) == 0
    process.wait(timeout=5)
    code, final = client._get("/state")
    assert code == 200 and final["reservation_ended"] is True
    assert final["status"] == "ended" and final["has_pending_command"] is False
    assert client._post("/command", {"name": "quit", "nonce": "after-stop"})[0] == 410
    assert runtime.selected()[1]["status"] == "ended"
    assert "Stopped" in capsys.readouterr().out


def test_cmd_stop_accepts_native_exit_during_force_stop_check(owned_cli_stop, monkeypatch):
    from vnflight import session_runtime
    args, state, runtime, process, client = owned_cli_stop
    original = session_runtime.terminate_owned_process
    def late_native_exit(record):
        process.terminate()
        process.wait(timeout=30)
        return original(record)
    monkeypatch.setattr(session_runtime, "terminate_owned_process", late_native_exit)
    assert cli.cmd_stop(args, state) == 0
    assert runtime.selected()[1]["status"] == "ended"


def test_cmd_stop_uses_slot_session_not_shared_admin(owned_cli_stop):
    args, state, runtime, process, client = owned_cli_stop
    state.set_continuation_metadata(client.bridge_url, {"admin_token": "stale-shared-admin"})
    state.save()
    assert cli.cmd_stop(args, state) == 0
    process.wait(timeout=5)
    code, final = client._get("/state")
    assert code == 200 and final["reservation_ended"] is True
    assert final["status"] == "ended" and final["has_pending_command"] is False
    assert client._post("/command", {"name": "quit", "nonce": "after-stop"})[0] == 410


def test_cmd_reset_bridge_uses_token_before_clearing_state(monkeypatch):
    calls = []

    class TokenState(FakeResetState):
        def __init__(self):
            self.cleared = False

        def clear(self, bridge_url):
            self.cleared = True

    class FakeResetClient:
        from vnflight.client import BridgeClient
        prepare_reset = BridgeClient.prepare_reset
        slot_prefix = ''
        last_reset_result = None
        def list_slots(self): return []

        def __init__(self, bridge, token=None):
            calls.append((bridge, token))

        def reset_bridge(self, **kw):
            return True

    from types import SimpleNamespace
    monkeypatch.setattr(cli, "_cli_runtime", lambda args: SimpleNamespace(client=lambda role: FakeResetClient(args.bridge, token="admin-secret")))

    args = Namespace(bridge="http://bridge", bridge_reset=True, json=True)
    state = TokenState()

    assert cli.cmd_reset(args, state) == 0
    assert calls == [("http://bridge", "admin-secret")]
    assert state.cleared is True


def test_cmd_reset_bridge_failure_keeps_client_state(monkeypatch):
    calls = []

    class TokenState(FakeResetState):
        def __init__(self):
            self.cleared = False

        def clear(self, bridge_url):
            self.cleared = True

    class FakeResetClient:
        from vnflight.client import BridgeClient
        prepare_reset = BridgeClient.prepare_reset
        slot_prefix = ''
        last_reset_result = None
        def list_slots(self): return []

        def __init__(self, bridge, token=None):
            calls.append((bridge, token))

        def reset_bridge(self, **kw):
            return False

    from types import SimpleNamespace
    monkeypatch.setattr(cli, "_cli_runtime", lambda args: SimpleNamespace(client=lambda role: FakeResetClient(args.bridge, token="admin-secret")))

    args = Namespace(bridge="http://bridge", bridge_reset=True, json=True)
    state = TokenState()

    assert cli.cmd_reset(args, state) == 1
    assert calls == [("http://bridge", "admin-secret")]
    assert state.cleared is False


def test_cli_reset_restart_recovers_the_first_identity(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from vnflight.lib import ClientState
    identities = []
    class ResetClient:
        from vnflight.client import BridgeClient
        prepare_reset = BridgeClient.prepare_reset
        slot_prefix = ''
        last_reset_result = None
        def list_slots(self): return []

        def reset_bridge(self, **kw):
            identities.append(self._pending_reset_id)
            return len(identities) == 2
    monkeypatch.setattr(cli, '_cli_runtime', lambda args: SimpleNamespace(client=lambda role: ResetClient()))
    args = Namespace(bridge='http://bridge', bridge_reset=True, json=True)
    assert cli.cmd_reset(args, ClientState(str(tmp_path))) == 1
    assert cli.cmd_reset(args, ClientState(str(tmp_path))) == 0
    assert identities[0] == identities[1]
    assert 'pending_reset_id' not in ClientState(str(tmp_path)).data.get(args.bridge, {})


def test_cmd_stop_treats_already_freed_slot_as_success(owned_cli_stop):
    args, state, runtime, process, client = owned_cli_stop
    assert client.free_slot(client.credential.binding.slot_id)[0]
    assert cli.cmd_stop(args, state) == 0
    process.wait(timeout=5)
    assert runtime.selected()[1]["status"] == "ended"


def test_cmd_choices_keeps_pending_request_after_disabled_normalization(monkeypatch, capsys):
    pending = {
        "type": "choice_request",
        "choices": ["Go"],
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "Go",
                "disabled": False,
            },
            {
                "source": "button",
                "type": "info",
                "display_label": "Help",
                "action_names": ["NullAction"],
                "disabled": False,
            },
        ],
    }

    class FakeChoicesSession(FakeScreenSession):
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = None
        last_request_id = None

        def pending(self):
            return pending

        def state(self):
            return {"context": {"context": "in_game"}, "pending_request": pending, "screen": self.screen}

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeChoicesSession({}))
    monkeypatch.setattr(cli, "_save_session", lambda session, args, state: None)

    args = Namespace(bridge="http://bridge", json=False, quiet=False)

    assert cli.cmd_choices(args, object()) == 0
    out = capsys.readouterr().out
    assert "--- CHOICE REQUIRED ---" in out
    assert "--- OTHER ---" not in out


def test_cmd_choices_ignores_stale_main_menu_screen(monkeypatch, capsys):
    pending = {
        "type": "choice_request",
        "choices": ["Go inside"],
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "Go inside",
                "disabled": False,
            },
        ],
    }
    stale_menu = {
        "type": "screen_content",
        "screens": ["menu"],
        "buttons": [
            {"label": "Start", "actions": ["Start"], "screen": "menu"},
        ],
        "interactions": [
            {
                "source": "button",
                "type": "nav",
                "display_label": "Start",
                "disabled": False,
            },
        ],
    }

    class FakeChoicesSession(FakeScreenSession):
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = None
        last_request_id = None

        def pending(self):
            return pending

        def state(self):
            return {"context": {"context": "in_game"}, "pending_request": pending, "screen": self.screen}

    monkeypatch.setattr(
        cli,
        "_make_session",
        lambda args, state: FakeChoicesSession(stale_menu),
    )
    monkeypatch.setattr(cli, "_save_session", lambda session, args, state: None)

    args = Namespace(bridge="http://bridge", json=False, quiet=False)

    assert cli.cmd_choices(args, object()) == 0
    out = capsys.readouterr().out
    assert "--- CHOICE REQUIRED ---" in out
    assert "Go inside" in out
    assert "--- NAVIGATION ---" not in out


def test_cmd_choices_respects_empty_live_interactions(monkeypatch, capsys):
    pending = {
        "type": "choice_request",
        "choices": ["Stale choice."],
        "interactions": [
            {
                "source": "button",
                "type": "other",
                "display_label": "[spell]",
                "promoted": True,
            },
        ],
    }
    live_screen = {
        "type": "screen_content",
        "interactions": [],
    }

    class FakeChoicesSession(FakeScreenSession):
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = None
        last_request_id = None

        def pending(self):
            return pending

        def state(self):
            return {"context": {"context": "in_game"}, "pending_request": pending, "screen": self.screen}

    monkeypatch.setattr(
        cli,
        "_make_session",
        lambda args, state: FakeChoicesSession(live_screen),
    )
    monkeypatch.setattr(cli, "_save_session", lambda session, args, state: None)

    args = Namespace(bridge="http://bridge", json=False, quiet=False)

    assert cli.cmd_choices(args, object()) == 0
    out = capsys.readouterr().out
    assert "No enabled choices are currently available." in out
    assert "Stale choice." not in out
    assert "[spell]" not in out


def test_cmd_input_uses_longer_story_grace(monkeypatch):
    captured = {}

    class FakeInputSession:
        last_request_id = "name-input"

        def state(self, **kwargs):
            return {"custom_commands": []}

        def pending(self):
            return {
                "type": "input_request",
                "id": "name-input",
                "prompt": "What is your name?",
            }

        def input_text(self, text):
            return {"ok": True, "success": True, "confirmed": True}

    def fake_wait(ctx, params):
        captured.update(params)
        return {"text": "Input consequence"}

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeInputSession())
    monkeypatch.setattr(cli, "_save_session", lambda session, args, state: None)
    monkeypatch.setattr(navigation_handlers, "handle_wait", fake_wait)

    args = Namespace(
        text=["Alex"],
        wait=True,
        timeout=120,
        json=False,
        quiet=False,
    )

    assert cli.cmd_input(args, FakeClientState()) == 0
    assert captured["_min_wait"] == 5.0
    assert captured["timeout"] == 120


def test_cmd_input_saves_the_story_the_post_input_hook_held(monkeypatch):
    """Mystic Cafe's opening narration arrives while the post-input hook
    polls; the hook holds it in _prefetched_events.  The session used to be
    saved BEFORE the hook ran, so the held rows died with the process and
    the next `wait` printed only navigation."""
    saves = []

    class FakeInputSession:
        last_request_id = "name-input"
        _prefetched_events = []

        def pending(self):
            return {"type": "input_request", "id": "name-input",
                    "prompt": "What is your name?"}

        def input_text(self, text):
            return {"ok": True, "success": True, "confirmed": True}

    def fake_hook(ctx, result, text, **kwargs):
        ctx.client._prefetched_events.append(
            {"type": "dialogue", "character": "Narrator",
             "text": "The city felt different tonight."})

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeInputSession())
    monkeypatch.setattr(navigation_handlers, "_run_after_input_text_hook", fake_hook)
    monkeypatch.setattr(
        cli, "_save_session",
        lambda session, args, state: saves.append(list(session._prefetched_events)))

    args = Namespace(text=["Mira"], wait=False, timeout=None, json=False, quiet=False)
    assert cli.cmd_input(args, FakeClientState()) == 0

    assert saves, "the session was never saved"
    assert saves[-1] and saves[-1][0]["text"] == "The city felt different tonight."


def test_cmd_input_auto_confirms_adapter_confirm_screen(monkeypatch):
    captured = {}

    class FakeConfirmInputSession:
        last_request_id = "search-input"

        def __init__(self):
            self.calls = []

        def pending(self):
            self.calls.append(("pending", None))
            return {
                "type": "input_request",
                "id": "search-input",
                "prompt": "Which person or service are you looking for?",
            }

        def input_text(self, text):
            self.calls.append(("input_text", text))
            return {"ok": True, "success": True, "confirmed": True,
                    "input_nonce": "input-attempt"}

        def state(self):
            self.calls.append(("state", None))
            return {
                "custom_commands": ["after_input_text"],
            }

        def command(self, name, **kwargs):
            self.calls.append(("command", (name, kwargs)))
            return {
                "success": True,
                "handled": True,
                "execution_pending": False,
                "click_executed": True,
                "execution_applied": True,
                "nonce": kwargs["_fresh_nonce"],
                "resolved_as": "button",
                "label": "Confirm",
            }

        def _get(self, path, timeout=5.0):
            return 404, None

    session = FakeConfirmInputSession()

    def fake_wait(ctx, params):
        captured["wait_session"] = ctx.client
        captured["kwargs"] = params
        return {"text": "Input consequence"}

    monkeypatch.setattr(cli, "_make_session", lambda args, state: session)
    monkeypatch.setattr(cli, "_save_session", lambda session, args, state: None)
    monkeypatch.setattr(navigation_handlers, "handle_wait", fake_wait)

    args = Namespace(
        text=["Nadia"],
        wait=True,
        timeout=120,
        json=False,
        quiet=True,
    )

    assert cli.cmd_input(args, FakeClientState()) == 0
    assert ("input_text", "Nadia") in session.calls
    assert ("command", ("after_input_text", {
        "text": "Nadia", "_deadline": ANY,
        "_fresh_nonce": "input-hook-input-attempt-0",
    })) in session.calls
    assert len([call for call in session.calls if call[0] == "command"]) == 1
    assert captured["kwargs"]["_min_wait"] == 5.0


def test_cmd_state_json_uses_settled_state_not_raw_bridge_state(monkeypatch, capsys):
    screen = {
        "type": "screen_content",
        "screens": ["menu", "startbox"],
        "buttons": [
            {
                "label": "Begin the journey",
                "screen": "startbox",
                "actions": ["ToggleScreen"],
            }
        ],
    }

    class FakeStateSession:
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = 0
        last_request_id = None

        def state(self):
            return {
                # At the title the stream is open (left_to_title is not a closure).
                "status": "running",
                "context": {"context": "main_menu"},
                "pending_request": None,
                "game_state": {"screen_buttons": screen["buttons"]},
                "screen": screen,
                "transcript": [{"type": "narration", "text": "old raw history"}],
            }

        def _get(self, path, timeout=2.0):
            if path == "/screen":
                return 200, {"screen": screen}
            return 404, {}

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeStateSession())

    args = Namespace(json=True, quiet=False, verbose=False)

    assert cli.cmd_state(args, FakeClientState()) == 0
    data = json.loads(capsys.readouterr().out)
    assert "status" not in data  # MCP state json: no lifecycle value text does not print
    assert data["buttons"]["other"] == ["Begin the journey"]
    assert "transcript" not in data
    assert "_raw_status" not in data
    assert "_lifecycle" not in data
    assert "_interactions" not in data


def test_cmd_state_suppresses_input_prompt_on_screen_preamble(monkeypatch, capsys):
    prompt = "Which place are you asking about?"
    screen = {
        "type": "screen_content",
        "screens": ["input"],
        "texts": [prompt],
        "buttons": [{"label": "Confirm", "screen": "confirm"}],
    }

    class FakeStateSession:
        bridge_url = "http://bridge"
        slot_prefix = ""
        cursor = 0
        last_request_id = None

        def state(self):
            return {
                "status": "waiting_for_input",
                "pending_request": {
                    "type": "input_request",
                    "prompt": prompt,
                },
                "screen": screen,
                "transcript": [],
            }

        def _get(self, path, timeout=2.0):
            if path == "/screen":
                return 200, {"screen": screen}
            return 404, {}

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeStateSession())

    args = Namespace(json=False, quiet=False, verbose=False)

    assert cli.cmd_state(args, FakeClientState()) == 0
    out = capsys.readouterr().out
    assert "On Screen:" not in out
    assert out.count(prompt) == 1
    assert "--- INPUT REQUIRED ---" in out


def test_drain_stale_pending_request_uses_bounded_timeout():
    stale_pending = {
        "type": "choice_request",
        "id": "western-crossroads",
        "choices": ["I approach the western signpost."],
    }

    class FakeNoFreshSession:
        def __init__(self):
            self.poll_timeouts = []
            self._prefetched_events = []

        def poll(self, timeout=0):
            self.poll_timeouts.append(timeout)
            return [{"type": "narration", "text": "Still travelling."}]

        def pending(self):
            return stale_pending

    session = FakeNoFreshSession()

    result = drain_stale_pending_request(session, stale_pending, timeout=0.1)

    assert result is stale_pending
    assert session.poll_timeouts
    assert session.poll_timeouts[0] <= 0.1 + 1e-6
    assert session._prefetched_events
    assert session._prefetched_events[0] == {
        "type": "narration",
        "text": "Still travelling.",
    }


def test_stale_request_drain_preserves_new_request_and_entire_poll_tail():
    from types import SimpleNamespace
    events = [dict(type='dialogue', _seq=10, text='Before'),
              dict(type='choice_request', _seq=11, id='new', choices=['Two']),
              dict(type='game_state', _seq=12), dict(type='narration', _seq=13, text='After')]
    session = SimpleNamespace(_prefetched_events=[], poll=lambda **kw: events,
                              pending=lambda: pytest.fail('The new request was already in the poll'))
    assert drain_stale_pending_request(session, {'id': 'old'}) == events[1]
    assert session._prefetched_events == events


def test_history_json_sanitizes_transcript_events(monkeypatch, capsys):
    class FakeSession:
        def transcript(self, last=50):
            return [
                {
                    "type": "screen_content",
                    "_seq": 7,
                    "timestamp": 123.0,
                    "texts": ["A terminal hums."],
                    "screens": ["crt_overlay"],
                    "buttons": [
                        {
                            "label": "History",
                            "screen": "_focus_list",
                            "actions": ["ShowMenu"],
                        },
                        {
                            "label": "Calibrate",
                            "screen": "_focus_list",
                            "actions": ["ShowMenu"],
                            "_displayable": "raw",
                        },
                    ],
                    "interactions": [
                        {
                            "display_label": "Skip",
                            "screen": "_focus_list",
                            "action_names": ["Skip"],
                        },
                        {
                            "display_label": "Calibrate",
                            "screen": "_focus_list",
                            "action_names": ["ShowMenu"],
                            "_raw": "hidden",
                        },
                    ],
                }
            ]

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())

    args = Namespace(
        json=True,
        all=False,
        first=None,
        last=5,
        verbose=False,
        quiet=False,
    )

    assert cli.cmd_history(args, FakeClientState()) == 0
    payload = json.loads(capsys.readouterr().out)
    event = payload["events"][0]
    assert event["type"] == "screen_content"
    assert event["texts"] == ["A terminal hums."]
    assert "_seq" not in event
    assert "timestamp" not in event
    assert [button["label"] for button in event["buttons"]] == ["Calibrate"]
    assert "_displayable" not in event["buttons"][0]
    assert [i["display_label"] for i in event["interactions"]] == ["Calibrate"]
    assert "_raw" not in event["interactions"][0]


def test_history_json_diag_includes_raw_transcript_events(monkeypatch, capsys):
    raw_event = {
        "type": "screen_content",
        "_seq": 7,
        "timestamp": 123.0,
        "texts": ["A terminal hums."],
        "buttons": [
            {
                "label": "History",
                "screen": "_focus_list",
                "actions": ["ShowMenu"],
            },
        ],
    }

    class FakeSession:
        def transcript(self, last=50):
            return [raw_event]

    monkeypatch.setattr(cli, "_make_session", lambda args, state: FakeSession())

    args = Namespace(
        json=True,
        all=False,
        first=None,
        last=5,
        verbose=False,
        quiet=False,
        diag=True,
    )

    assert cli.cmd_history(args, FakeClientState()) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["diag_event_count"] == 1
    assert payload["diag_events"][0]["_seq"] == 7
    assert payload["diag_events"][0]["timestamp"] == 123.0
    assert payload["diag_events"][0]["buttons"][0]["label"] == "History"
    assert "_seq" not in payload["events"][0]
    assert payload["events"][0]["buttons"] == []


def test_cmd_launch_follow_up_owns_the_created_slot(monkeypatch, capsys):
    import contextlib
    events = []

    class LockingState(FakeClientState):
        @contextlib.contextmanager
        def invocation(self, bridge_url, *, slot=None, timeout=5.0):
            events.append(("enter", bridge_url, slot))
            yield
            events.append(("exit",))

    class FakeSession:
        bridge_url = "http://bridge"
        slot_prefix = "/42"

        def state(self):
            return {"context": {"context": "main_menu", "buttons": []}}

    def fake_make_session(args, state):
        events.append(("session",))
        return FakeSession()

    monkeypatch.setattr(cli, "launch_game", lambda *args, **kwargs: (True, "Launched (slot 42)", 42))
    monkeypatch.setattr(cli, "_make_session", fake_make_session)
    monkeypatch.setattr(cli, "_auto_apply_default_profile", lambda *args: None)
    monkeypatch.setattr(cli, "_save_session", lambda *args: events.append(("save",)))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    args = Namespace(game="game", bridge="http://bridge", games_dir=None, fast_forward=False,
                     auto=True, timeout=1, save_slot=None, quiet=False, json=True, wait=False,
                     target_slot=None)
    assert cli.cmd_launch(args, LockingState()) == 0
    # The follow-up reads and saves the session row only while owning slot 42.
    assert events[0] == ("enter", "http://bridge", "/42") and events[-1] == ("exit",)
    assert ("session",) in events and ("save",) in events


def test_cmd_launch_reports_success_when_the_follow_up_lock_is_busy(monkeypatch, capsys):
    class BusyState(FakeClientState):
        def invocation(self, bridge_url, *, slot=None, timeout=5.0):
            raise RuntimeError("Another CLI invocation owns this continuation; timed out waiting for its lock.")

    monkeypatch.setattr(cli, "launch_game", lambda *args, **kwargs: (True, "Launched (slot 42)", 42))
    monkeypatch.setattr(cli, "_make_session", lambda *args: pytest.fail("no follow-up without the lock"))
    args = Namespace(game="game", bridge="http://bridge", games_dir=None, fast_forward=False,
                     auto=True, timeout=1, save_slot=None, quiet=False, json=True, wait=True,
                     target_slot=None)
    assert cli.cmd_launch(args, BusyState()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is True and out["slot_id"] == 42 and out["follow_up_skipped"] is True


def test_busy_follow_up_lock_reports_the_unapplied_default_profile(monkeypatch, capsys):
    class BusyState(FakeClientState):
        def invocation(self, bridge_url, *, slot=None, timeout=5.0):
            raise RuntimeError("Another CLI invocation owns this continuation; timed out waiting for its lock.")

    monkeypatch.setattr(cli, "launch_game", lambda *args, **kwargs: (True, "Launched (slot 42)", 42))
    monkeypatch.setattr(cli, "_load_config",
                        lambda games_dir=None: {"games": {"game": {"default_profile": "story"}}})
    args = Namespace(game="game", bridge="http://bridge", games_dir=None, fast_forward=False,
                     auto=True, timeout=1, save_slot=None, quiet=False, json=True, wait=False,
                     target_slot=None)
    assert cli.cmd_launch(args, BusyState()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["follow_up_skipped"] is True and out["profile_skipped"] == "story"
