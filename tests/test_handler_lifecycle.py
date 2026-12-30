"""Lifecycle, input-retry identity, tool-result rendering, and CLI invocation handler tests."""

from vnflight import lifecycle_handlers
import time
import pytest
from handler_suite_helpers import (
    client,
    ctx,
    mock_credential_session,
)


class TestLifecycleHandlers:

    @pytest.fixture(autouse=True)
    def provisioned_handler(self, mock_credential_session):
        pass

    def test_run_cli_keeps_json_stdout_when_stderr_has_diagnostics(
        self, ctx, monkeypatch,
    ):
        from types import SimpleNamespace
        import subprocess
        from vnflight import handlers, lifecycle_handlers

        monkeypatch.setattr(
            lifecycle_handlers, "_cli_invocation", lambda: (["python", "vnflight.py"], None),
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_args, **_kwargs: SimpleNamespace(
                returncode=1,
                stdout='{"success": false, "slot_id": 4}',
                stderr="waiting for launcher",
            ),
        )

        result = handlers._run_cli(ctx, "--json", "launch", "game")

        assert result["output"] == '{"success": false, "slot_id": 4}'
        assert result["stderr"] == "waiting for launcher"
        assert result["error"] == "waiting for launcher"

    def test_launch_missing_game(self, ctx):
        from vnflight.handlers import handle_launch
        result = handle_launch(ctx, {})
        assert "error" in result

    def test_launch_success_without_slot_receipt_cannot_change_the_binding(self, ctx):
        from vnflight import handlers
        ctx.client.slot_prefix = '/old'
        ctx.client.cursor = 88
        ctx.client.last_request_id = 'old-request'
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append(args) or {'ok': True, 'output': '{"success": true}'})
        result = handlers.handle_launch(ctx, {'game_id': 'owned'})
        assert result.get('reason') == 'launch_slot_receipt_missing', result
        assert len(calls) == 1 and 'launch' in calls[0]
        assert ctx.client.slot_prefix == '/old'
        assert ctx.client.cursor == 88 and ctx.client.last_request_id == 'old-request'

    @pytest.mark.parametrize('game', ['test_game', '--bridge-only', '-h'])
    def test_stop_via_cli_hook(self, ctx, game):
        from vnflight.handlers import handle_stop
        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (cli_calls.append(args), {"ok": True})[1]
        result = handle_stop(ctx, {"game": game})
        assert result["ok"] is True
        assert "--yes" in cli_calls[0]
        assert "stop" in cli_calls[0]
        assert cli_calls[0][-2:] == ('--', game)

    @pytest.mark.parametrize('selector,identity,ok', [
        ('game', 'bound-launch', True), ('latest:game', 'bound-launch', True),
        ('bound-launch', 'bound-launch', True), ('test', 'bound-launch', True),
        ('other-game', 'other-launch', True), ('old-game', 'old-ended-launch', True),
        ('game', 'bound-launch', False)])
    @pytest.mark.parametrize('prefix', ['', 'Stop diagnostic\n'])
    def test_stop_detaches_only_the_exact_stopped_reservation(self, ctx, monkeypatch, selector, identity, ok, prefix):
        import json
        from types import SimpleNamespace as NS
        from vnflight import handlers
        ctx.client.credential = NS(binding=NS(game_launch_id='bound-launch'))
        detached = []
        monkeypatch.setattr(lifecycle_handlers, '_reconcile_applied_timeline_jump',
                            lambda *a, **kw: detached.append(kw))
        # Even an old reservation can report the currently bound slot number.
        ctx.hooks.run_cli = lambda *a, **kw: dict(ok=ok, output=prefix + json.dumps(
            dict(success=ok, slot_id='test', game_launch_id=identity)))
        result = handlers.handle_stop(ctx, {'game': selector})
        assert result['ok'] == ok
        assert bool(detached) == (ok and identity == 'bound-launch')

    def test_expired_transport_deadline_blocks_command_and_cli_mutations(
        self, ctx, monkeypatch,
    ):
        import time
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.hooks.run_cli = lambda *_args, **_kwargs: pytest.fail(
            "expired CLI mutation started")
        ctx.client.calls.clear()
        deadline = time.monotonic() - 1.0
        cases = [
            ("save", {}),
            ("load", {}),
            ("auto_skip", {"enabled": True}),
            ("command", {"name": "set", "args": {"key": "x"}}),
            ("launch", {"game_id": "echoes_of_tomorrow"}),
            ("stop", {}),
            ("set_profile", {"profile": "turbo"}),
        ]

        for name, arguments in cases:
            result = handlers.handle_tool(ctx, name, {
                **arguments, "_transport_deadline": deadline,
            })
            assert result.get("reason") == (
                "transport_timeout_before_submission"), name

        assert not [call for call in ctx.client.calls if call[0] == "command"]

    def test_launch_rejects_timeout_larger_than_transport_window(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        clock = {"now": 100.0}
        calls = []
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(
            handlers.time, "sleep",
            lambda seconds: clock.__setitem__("now", clock["now"] + seconds),
        )

        def run_cli(*args, timeout=90):
            calls.append((args, timeout))
            clock["now"] += timeout
            return {"ok": True, "output": "launched"}

        ctx.hooks.run_cli = run_cli
        ctx.client.calls.clear()
        ctx.client.cursor = 88
        ctx.client.last_request_id = "old-request"
        ctx.client.slot_prefix = "/old"
        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "timeout": 600,
            "_transport_deadline": 210.0,
        })

        assert result["reason"] == "launch_timeout_exceeds_transport_window"
        assert calls == []
        # The refusal names a window that leaves the child its startup
        # reserve: bridge readiness plus the setup phase.
        from vnflight.lib import BRIDGE_READINESS_TIMEOUT_S
        assert handlers._LAUNCH_STARTUP_RESERVE_S == BRIDGE_READINESS_TIMEOUT_S + 15.0
        assert ctx.client.cursor == 88
        assert ctx.client.last_request_id == "old-request"
        assert ctx.client.slot_prefix == "/old"

    def test_launch_pre_stop_failure_preserves_existing_binding(self, ctx, monkeypatch, tmp_path):
        from vnflight import handlers, session_runtime
        ctx.client.is_up = lambda timeout=2.0: True
        (tmp_path / 'fixture-game.exe').touch()
        (tmp_path / 'game').mkdir()
        monkeypatch.setattr(session_runtime, "prepare_session_launch",
                            lambda *a, **kw: {"canonical": "fixture", "game": {}, "command": "fixture-game.exe", "root": tmp_path})

        calls = []
        ctx.client.slot_prefix = "/old"
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs))
            or {"ok": False, "error": "stop refused"}
        )

        result = handlers.handle_tool(ctx, "launch", {
            "game_id": "echoes_of_tomorrow",
            "_stop_existing": True,
        })

        assert result["reason"] == "launch_pre_stop_failed"
        assert "stop refused" in result["error"]
        assert len(calls) == 1
        assert "stop" in calls[0][0]
        assert ctx.client.slot_prefix == "/old"

    def test_launch_rejects_nonpositive_timeout_before_cli(self, ctx):
        from vnflight import handlers

        ctx.hooks.run_cli = lambda *args, **kwargs: pytest.fail(
            "nonpositive launch reached the CLI")

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "timeout": 0,
        })

        assert result["error"] == "Launch timeout must be greater than zero."
        assert result["reason"] == "invalid_arguments" and result["execution_applied"] is False

    def test_launch_preserves_omitted_timeout_for_launcher_default(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )

        result = handlers.handle_launch(ctx, {"game_id": "launcher_game"})

        assert result == {"error": "not launched"}
        assert "--quiet" in calls[0][0]
        assert "--timeout" not in calls[0][0]
        # No transport deadline: the child gets the launcher's default
        # connect window plus the whole startup reserve.
        assert calls[0][1]["timeout"] == pytest.approx(
            handlers._LAUNCHER_DEFAULT_CONNECT_S
            + handlers._LAUNCH_STARTUP_RESERVE_S + 5.0)

    def test_launch_explicit_timeout_without_deadline_is_accepted(
        self, ctx, monkeypatch,
    ):
        """With no MCP deadline every explicit timeout was once
        refused ('exceeds the 10s window') because the budget formula
        predated the startup reserve."""
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        result = handlers.handle_launch(ctx, {"game_id": "g", "timeout": 30})
        assert result == {"error": "not launched"}
        assert ("--timeout", "30.0") == tuple(
            calls[0][0][calls[0][0].index("--timeout"):][:2])
        assert calls[0][1]["timeout"] == pytest.approx(
            30.0 + handlers._LAUNCH_STARTUP_RESERVE_S + 5.0)

    def test_launch_omitted_timeout_under_a_deadline_is_bounded(
        self, ctx, monkeypatch,
    ):
        """An omitted timeout under an MCP deadline used to
        leave the child on the launcher's 90 s default inside a ~100 s
        subprocess budget; it now receives the bounded window."""
        import time as _time
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 110.0,
        })
        args = calls[0][0]
        assert "--timeout" in args
        forwarded = float(args[args.index("--timeout") + 1])
        assert forwarded < handlers._LAUNCHER_DEFAULT_CONNECT_S
        assert forwarded + handlers._LAUNCH_STARTUP_RESERVE_S <= calls[0][1]["timeout"] + 1e-6

    def test_launch_short_budget_bounds_the_child_connect_window(
        self, ctx, monkeypatch,
    ):
        """With 40 s remaining the child once ran 30 s without
        --timeout, i.e. on the launcher's 90 s default, and was killed
        before its receipt. The window is now explicit (floored at 1 s)."""
        import time as _time
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        ctx.client.is_up = lambda timeout=2.0: True
        handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 40.0,
        })
        args = calls[0][0]
        assert "--timeout" in args
        forwarded = float(args[args.index("--timeout") + 1])
        # Bridge up: 30 s of child time minus the 15 s setup reserve.
        assert forwarded == pytest.approx(15.0, abs=0.5)
        assert calls[0][1]["timeout"] < 40.0

    @pytest.mark.parametrize('elapsed,bridge_up,reason', [
        (15.0, False, 'launch_startup_reserve_exceeds_budget_after_pre_stop'),
        (30.0, True, 'transport_timeout_after_pre_stop'),
    ])
    def test_launch_rechecks_the_startup_reserve_after_a_pre_stop(
        self, ctx, monkeypatch, tmp_path, elapsed, bridge_up, reason,
    ):
        """55 s initially with the bridge up passed the
        first check; stopping the old game took 15 s and the bridge with
        it, and a 30 s child then started against a 40 s startup need."""
        from vnflight import handlers, session_runtime
        (tmp_path / 'fixture-game.exe').touch()
        (tmp_path / 'game').mkdir()
        monkeypatch.setattr(session_runtime, "prepare_session_launch",
                            lambda *a, **kw: {"canonical": "fixture", "game": {}, "command": "fixture-game.exe", "root": tmp_path})
        clock = {"now": 100.0}
        monkeypatch.setattr(handlers.time, "monotonic", lambda: clock["now"])
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        up = {"value": True}
        ctx.client.is_up = lambda timeout=2.0: up["value"]
        ctx.client.slot_prefix = "/7"

        def fake_stop(ctx_, params_):
            clock["now"] += elapsed
            up["value"] = bridge_up
            return {"ok": True, "success": True}

        monkeypatch.setattr(lifecycle_handlers, "handle_stop", fake_stop)
        result = handlers.handle_launch(ctx, {
            "game_id": "g", "_stop_existing": True,
            "_transport_deadline": 155.0,
        })
        assert result["reason"] == reason
        assert calls == []

    def test_launch_refuses_when_startup_cannot_fit_the_budget(
        self, ctx, monkeypatch,
    ):
        """30 s remaining once gave the child 20 s while bridge
        readiness alone may take 25 s; the connect bound cannot protect
        startup, so the launch is refused before anything is started."""
        import time as _time
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        ctx.client.is_up = lambda timeout=2.0: False
        result = handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 30.0,
        })
        assert result["reason"] == "launch_startup_reserve_exceeds_budget"
        assert calls == []
        # The same budget with the bridge already up proceeds.
        ctx.client.is_up = lambda timeout=2.0: True
        handlers.handle_launch(ctx, {
            "game_id": "g", "_transport_deadline": _time.monotonic() + 30.0,
        })
        assert len(calls) == 1

    def test_launch_forwards_debug_override(self, ctx, monkeypatch):
        from vnflight import handlers
        calls = []
        ctx.hooks.run_cli = lambda *args, **kwargs: (
            calls.append((args, kwargs)) or {"error": "not launched"}
        )
        handlers.handle_launch(ctx, {"game_id": "g", "debug": True})
        assert "--debug" in calls[0][0]
        handlers.handle_launch(ctx, {"game_id": "g", "debug": False})
        assert "--no-debug" in calls[1][0]
        handlers.handle_launch(ctx, {"game_id": "g"})
        assert "--debug" not in calls[2][0] and "--no-debug" not in calls[2][0]

    def test_launch_timeout_preserves_client_token_and_returns_safe_id(
        self, ctx, monkeypatch,
    ):
        import hashlib
        import secrets
        from vnflight import handlers

        monkeypatch.setattr(
            secrets, "token_urlsafe", lambda _n: "reserved-secret",
        )
        ctx.client.token = "existing-admin"
        ctx.hooks.run_cli = lambda *_args, **_kwargs: {
            "error": "timed out", "reason": "cli_timeout",
        }

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
        })

        assert result["reason"] == "launch_acceptance_unknown"
        assert result["retry_safe"] is False
        assert result["session_file"] == str(ctx.client.session_runtime.path)
        assert "reservation_id" not in result
        assert "reservation_token" not in result
        assert ctx.client.token == "existing-admin"

    def test_launch_parses_structured_stdout_on_nonzero_cli_exit(
        self, ctx, monkeypatch,
    ):
        import json
        import secrets
        from vnflight import handlers

        monkeypatch.setattr(
            secrets, "token_urlsafe", lambda _n: "partial-slot-token",
        )
        ctx.hooks.run_cli = lambda *_args, **_kwargs: {
            "error": "launcher warning on stderr",
            "stderr": "launcher warning on stderr",
            "output": json.dumps({
                "success": False,
                "partial_launch": True,
                "slot_id": 7,
                "error": "registered but not ready",
            }),
        }
        ctx.client._dynamic_slot_selector = "echoes"
        ctx.client._dynamic_slot_resolved_at = 123.0

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
        })

        assert result["partial_launch"] is True
        assert result["slot_id"] == 7
        assert result["error"] == "registered but not ready"
        assert result["recovery_attached"] is True
        assert ctx.client.slot_prefix == "/7"
        assert ctx.client.token == "scripted-secret"
        assert ctx.client._dynamic_slot_selector is None
        assert ctx.client._dynamic_slot_resolved_at is None

    def test_launch_deadline_after_child_reports_explicit_partial_slot(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        clock = {"now": 100.0}
        monkeypatch.setattr(handlers.time, "monotonic", lambda: clock["now"])

        def run_cli(*_args, **_kwargs):
            clock["now"] = 130.0
            return {
                "ok": True,
                "output": json.dumps({
                    "success": True,
                    "slot_id": 9,
                    "message": "launched",
                }),
            }

        ctx.hooks.run_cli = run_cli
        # Bridge already up: only the setup reserve applies, so a 30 s
        # budget still starts the child (and gets its late receipt).
        ctx.client.is_up = lambda timeout=2.0: True
        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "_transport_deadline": 130.0,
        })

        assert result["partial_launch"] is True
        assert result["slot_id"] == 9
        assert result["reason"] == "launch_attachment_timeout"
        assert ctx.client.slot_prefix == "/9"

    def test_successful_load_reconciles_locally_after_deadline(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        clock = {"now": 100.0}
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"])

        def command(name, **kwargs):
            assert name == "load"
            clock["now"] = 101.0
            return {"ok": True, "success": True}

        ctx.client.command = command
        ctx.client.cursor = 88
        ctx.client.last_request_id = "old-request"
        ctx.client._prefetched_events = [{"type": "narration"}]
        ctx.overlay.timeline_source_sequences = {"old": 5}
        confirmed = []
        ctx.hooks.after_command = lambda name, result: confirmed.append(name) or result

        result = handlers.handle_load(ctx, {
            "slot": "quick", "_transport_deadline": 101.0,
        })

        assert result["success"] is True
        assert ctx.client.cursor == 88
        assert ctx.client.last_request_id is None
        assert ctx.client._prefetched_events == [{"type": "narration"}]
        assert ctx.overlay.timeline_source_sequences == {}
        assert confirmed == ["load"]

    def test_games_via_cli_hook(self, ctx):
        from vnflight.handlers import handle_games
        import json
        ctx.hooks.run_cli = lambda *args, **kw: {"ok": True, "output": json.dumps(["game1", "game2"])}
        result = handle_games(ctx, {})
        assert result["games"] == ["game1", "game2"]

    def test_set_profile_missing(self, ctx):
        from vnflight.handlers import handle_set_profile
        result = handle_set_profile(ctx, {})
        assert "error" in result

    def test_set_profile_uses_live_client_token_path(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {
                "turbo": {
                    "auto_advance": True,
                    "auto_advance_delay": 0.05,
                    "fast_forward": True,
                }
            }
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "auto_advance", "old_value": False, "value": True},
                {"key": "auto_advance_delay", "old_value": 0.5, "value": 0.05},
                {"key": "fast_forward", "old_value": False, "value": True},
            ],
        }
        result = handle_set_profile(ctx, {"profile": "turbo"})
        assert result["ok"] is True
        assert ("command", ("set", {"changes": {
            "auto_advance": True,
            "auto_advance_delay": 0.05,
            "fast_forward": True,
        }})) in ctx.client.calls
        assert not any(call[0] == "set_auto_advance" for call in ctx.client.calls)

    def test_set_profile_reports_live_client_set_failure(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}}
        })
        ctx.client._command_results["set"] = {
            "ok": False,
            "error": "Invalid or missing token for this slot",
        }

        result = handle_set_profile(ctx, {"profile": "turbo"})

        assert "error" in result
        assert "Invalid or missing token" in result["error"]

    def test_set_profile_preserves_acceptance_unknown_nonce(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.client._command_results["set"] = {
            "ok": False,
            "success": False,
            "acceptance_unknown": True,
            "mutation_may_have_applied": True,
            "command_nonce": "profile-attempt-1",
            "reason": "command_result_timeout_after_submission",
            "error": "Command 'set' was submitted but not confirmed",
        }

        result = handlers.handle_set_profile(ctx, {"profile": "turbo"})

        assert result["acceptance_unknown"] is True
        assert result["mutation_may_have_applied"] is True
        assert result["command_nonce"] == "profile-attempt-1"
        assert result["profile"] == "turbo"

    def test_set_profile_reuses_supplied_command_nonce(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "fast_forward", "old_value": False, "value": True},
            ],
        }

        result = handlers.handle_set_profile(ctx, {
            "profile": "turbo", "command_nonce": "profile-attempt-1",
        })

        assert result["ok"] is True
        assert (
            "command",
            ("set", {
                "changes": {"fast_forward": True},
                "_nonce": "profile-attempt-1",
            }),
        ) in ctx.client.calls

    def test_set_profile_confirmed_at_deadline_needs_no_followup(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        clock = {"now": 100.0}
        monkeypatch.setattr(
            handlers.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {
                "auto_advance": True,
                "auto_advance_delay": 0.05,
            }},
        })

        def command(name, **kwargs):
            assert name == "set"
            clock["now"] = 101.0
            return {
                "success": True,
                "applied": [
                    {"key": "auto_advance", "old_value": False,
                     "value": True},
                    {"key": "auto_advance_delay", "old_value": 0.5,
                     "value": 0.05},
                ],
            }

        ctx.client.command = command
        result = handlers.handle_set_profile(ctx, {
            "profile": "turbo", "_transport_deadline": 101.0,
        })

        assert result["ok"] is True
        assert "warning" not in result
        assert not [
            call for call in ctx.client.calls
            if call[0] == "set_auto_advance"
        ]

    def test_set_profile_reports_shim_errors_list(self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}}
        })
        ctx.client._command_results["set"] = {
            "success": False,
            "errors": ["Unknown key: 'fast_forward'", "boom"],
        }

        result = handle_set_profile(ctx, {"profile": "turbo"})

        assert "error" in result
        assert "Unknown key" in result["error"]
        assert "boom" in result["error"]

    def test_set_profile_default_restores_profile_relevant_defaults(
            self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {
                "turbo": {
                    "fast_forward": True,
                    "auto_advance_delay": 0.05,
                }
            }
        })
        ctx.client._command_results["get_defaults"] = {
            "success": True,
            "defaults": {
                "fast_forward": False,
                "auto_advance_delay": 0.5,
                "unrelated_mod_key": "keep",
            },
        }
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "fast_forward", "old_value": True, "value": False},
                {"key": "auto_advance_delay", "old_value": 0.05, "value": 0.5},
            ],
        }

        result = handle_set_profile(ctx, {"profile": "default"})

        assert result["ok"] is True
        assert result["profile"] == "default"
        assert ("command", ("get_defaults", {})) in ctx.client.calls
        assert ("command", ("set", {"changes": {
            "fast_forward": False,
            "auto_advance_delay": 0.5,
        }})) in ctx.client.calls
        assert all(
            call[0] != "set_auto_advance"
            for call in ctx.client.calls
        )

    def test_set_profile_default_reserves_retry_nonce_for_mutation(
            self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"turbo": {"fast_forward": True}},
        })
        ctx.client._command_results["get_defaults"] = {
            "success": True,
            "defaults": {"fast_forward": False},
        }
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "fast_forward", "old_value": True, "value": False},
            ],
        }

        result = handlers.handle_set_profile(ctx, {
            "profile": "default",
            "command_nonce": "default-profile-attempt-1",
        })

        assert result["ok"] is True
        assert ("command", ("get_defaults", {})) in ctx.client.calls
        assert (
            "command",
            ("set", {
                "changes": {"fast_forward": False},
                "_nonce": "default-profile-attempt-1",
            }),
        ) in ctx.client.calls

    # --- turbo profile <-> shim turbo key -----------------------------------
    #
    # set_profile("turbo") is the single UX for turbo mode, so the shipped
    # bundle has to carry the shim key. These drive the shipped default
    # profiles (not a fixture) — the wiring only pays off if the file itself
    # is right.

    @staticmethod
    def _real_profiles():
        import json
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        template = root / "release_assets" / "vnflight.release.json"
        if not template.exists():
            template = root / "vnflight.default.json"
        data = json.loads(template.read_text(encoding="utf-8"))
        return data

    @staticmethod
    def _set_changes(ctx):
        for name, args in ctx.client.calls:
            if name == "command" and args[0] == "set":
                return args[1]["changes"]
        raise AssertionError("no set command issued")

    def test_turbo_profile_bundle_turns_the_shim_turbo_key_on(
            self, ctx, monkeypatch):
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        real = self._real_profiles()
        assert real["profiles"]["turbo"]["turbo"] is True
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: real)
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": key, "old_value": value, "value": value}
                for key, value in real["profiles"]["turbo"].items()
            ],
        }

        result = handle_set_profile(ctx, {"profile": "turbo"})

        assert result["ok"] is True
        assert self._set_changes(ctx)["turbo"] is True

    def test_viewer_profiles_turn_the_shim_turbo_key_back_off(
            self, ctx, monkeypatch):
        """Switching turbo -> a hybrid profile must restore normal
        rendering, the same way those profiles clear fast_forward."""
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        real = self._real_profiles()
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: real)
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": key, "old_value": value, "value": value}
                for key, value in real["profiles"]["hybrid_text"].items()
            ],
        }

        handle_set_profile(ctx, {"profile": "hybrid_text"})

        assert self._set_changes(ctx)["turbo"] is False
        for name in ("hybrid", "hybrid_text", "hybrid_audio"):
            assert real["profiles"][name]["turbo"] is False

    def test_set_profile_default_restores_turbo_via_the_key_union(
            self, ctx, monkeypatch):
        """The "default" branch filters get_defaults through the union of
        keys appearing in ANY bundle — so putting `turbo` in the turbo
        bundle is what makes set_profile("default") restore it."""
        from vnflight import handlers
        from vnflight.handlers import handle_set_profile
        real = self._real_profiles()
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: real)
        ctx.client._command_results["get_defaults"] = {
            "success": True,
            "defaults": {
                "turbo": False,
                "auto_advance_delay": 0.3,
                "unrelated_mod_key": "keep",
            },
        }
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "turbo", "old_value": True, "value": False},
                {"key": "auto_advance_delay", "old_value": 0.05,
                 "value": 0.3},
            ],
        }

        result = handle_set_profile(ctx, {"profile": "default"})

        assert result["ok"] is True
        changes = self._set_changes(ctx)
        assert changes["turbo"] is False
        assert "unrelated_mod_key" not in changes

    def test_launch_with_profile(self, ctx, monkeypatch):
        import json
        from vnflight import handlers
        from vnflight.handlers import handle_launch
        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args),
            {"ok": True, "output": json.dumps({
                "success": True, "slot_id": 3, "message": "launched",
            })},
        )[1]
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {
                "turbo": {
                    "auto_advance": True,
                    "auto_advance_delay": 0.05,
                }
            }
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "auto_advance", "old_value": False, "value": True},
                {"key": "auto_advance_delay", "old_value": 0.5, "value": 0.05},
            ],
        }

        def auto_select_slot(game_hint=None):
            ctx.client._dynamic_slot_selector = game_hint
            ctx.client._dynamic_slot_resolved_at = 99.0
            ctx.client.slot_prefix = "/3"
            return True

        ctx.client.auto_select_slot = auto_select_slot

        result = handle_launch(ctx, {"game_id": "test", "profile": "turbo"})
        # Launch still uses the CLI; profile apply uses the live client so it
        # keeps the MCP server's slot token.
        assert len(cli_calls) == 1
        assert "launch" in cli_calls[0]
        assert ("command", ("set", {"changes": {
            "auto_advance": True,
            "auto_advance_delay": 0.05,
        }})) in ctx.client.calls
        assert not any(call[0] == "set_auto_advance" for call in ctx.client.calls)
        assert result["profile"] == "turbo"
        assert ctx.client.slot_prefix == "/3"
        assert ctx.client._dynamic_slot_selector is None
        assert ctx.client._dynamic_slot_resolved_at is None

    def test_set_profile_reports_only_actual_changes(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"hybrid_text": {
                "auto_advance": True,
                "text_cps": 45,
            }}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "auto_advance", "old_value": True, "value": True},
                {"key": "text_cps", "old_value": 30, "value": 45},
            ],
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "hybrid_text"})

        assert result["message"] == (
            "Applied profile 'hybrid_text' (1 setting changed)"
        )

    def test_set_profile_reports_already_applied(self, ctx, monkeypatch):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"hybrid_text": {"text_cps": 45}}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "text_cps", "old_value": 45, "value": 45},
            ],
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "hybrid_text"})

        assert result["message"] == "Profile 'hybrid_text' already applied"

    def test_set_profile_accepts_values_coerced_to_live_setting_types(
        self, ctx, monkeypatch,
    ):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"string_config": {
                "text_cps": "45",
                "auto_advance": "false",
                "post_action_delay": "0.5",
            }}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "text_cps", "old_value": 30, "value": 45},
                {"key": "auto_advance", "old_value": True, "value": False},
                {"key": "post_action_delay", "old_value": 0.2, "value": 0.5},
            ],
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "string_config"})

        assert result["ok"] is True
        assert len(result["applied"]) == 3

    @pytest.mark.parametrize("applied", [
        None,
        [],
        [{"key": "text_cps", "value": 45}],
        [{"key": "text_cps", "old_value": 30, "value": 40}],
    ])
    def test_set_profile_rejects_invalid_success_receipt(
            self, ctx, monkeypatch, applied):
        from vnflight import handlers

        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "profiles": {"hybrid_text": {"text_cps": 45}}
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": applied,
        }

        result = handlers.handle_set_profile(
            ctx, {"profile": "hybrid_text"})

        assert result["ok"] is False
        assert result["reason"] == "invalid_application_receipt"
        assert result["mutation_may_have_applied"] is True

    def test_launch_applies_game_default_profile(self, ctx, monkeypatch):
        import json
        from vnflight import handlers

        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args)
            or {"ok": True, "output": json.dumps({
                "success": True, "slot_id": 4, "message": "launched",
            })}
        )
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
            "profiles": {"turbo": {"turbo": True}},
        })
        ctx.client._command_results["set"] = {
            "success": True,
            "applied": [
                {"key": "turbo", "old_value": False, "value": True},
            ],
        }

        result = handlers.handle_launch(
            ctx, {"game_id": "echoes_of_tomorrow"})

        assert "--defer-default-profile" in cli_calls[0]
        assert result["profile"] == "turbo"
        assert ("command", ("set", {"changes": {"turbo": True}})) \
            in ctx.client.calls

    def test_launch_does_not_reapply_default_profile_from_child_receipt(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True,
            "output": json.dumps({
                "success": True,
                "slot_id": 4,
                "message": "launched",
                "profile_applied": "turbo",
                "profile_skipped_keys": [
                    {"key": "auto_advance", "reason": "the launch's auto-advance"},
                ],
            }),
        }
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
            "profiles": {"turbo": {"turbo": True}},
        })

        result = handlers.handle_launch(
            ctx, {"game_id": "echoes_of_tomorrow"},
        )

        assert result["profile"] == "turbo"
        assert result["profile_applied"] == "turbo"
        assert not [
            call for call in ctx.client.calls
            if call[0] == "command" and call[1][0] == "set"
        ]

    def test_launch_explicit_profile_defers_child_default(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args)
            or {"ok": True, "output": json.dumps({
                "success": True, "slot_id": 4, "message": "launched",
            })}
        )
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
        })
        applied = []
        monkeypatch.setattr(
            lifecycle_handlers, "handle_set_profile",
            lambda seen_ctx, params: applied.append(params["profile"])
            or {"ok": True},
        )

        result = handlers.handle_launch(ctx, {
            "game_id": "echoes_of_tomorrow",
            "profile": "cinematic",
        })

        assert "--defer-default-profile" in cli_calls[0]
        assert applied == ["cinematic"]
        assert result["profile"] == "cinematic"

    def test_launch_does_not_retry_failed_child_default_profile(
        self, ctx, monkeypatch,
    ):
        import json
        from vnflight import handlers

        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True,
            "output": json.dumps({
                "success": True,
                "slot_id": 4,
                "message": "launched",
                "profile_error": "acceptance unknown",
                "profile_name": "turbo",
            }),
        }
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {
            "games": {
                "echoes_of_tomorrow": {"default_profile": "turbo"},
            },
        })
        monkeypatch.setattr(
            lifecycle_handlers, "handle_set_profile",
            lambda *args: (_ for _ in ()).throw(
                AssertionError("ambiguous child profile must not be retried")
            ),
        )

        result = handlers.handle_launch(
            ctx, {"game_id": "echoes_of_tomorrow"},
        )

        assert result["partial_launch"] is True
        assert result["slot_id"] == 4
        assert result["reason"] == "launch_profile_failed"
        assert "acceptance unknown" in result["error"]

    def test_launch_clears_dynamic_slot_selector_before_rebinding(
            self, ctx, monkeypatch):
        import json
        from vnflight import handlers
        from vnflight.handlers import handle_launch

        selected = []

        def auto_select_slot(game_hint=None):
            selected.append(game_hint)
            ctx.client._dynamic_slot_selector = game_hint
            ctx.client._dynamic_slot_resolved_at = 456.0
            ctx.client.slot_prefix = "/3"
            return True

        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True,
            "output": json.dumps({
                "success": True, "slot_id": 7, "message": "launched",
            }),
        }
        monkeypatch.setattr(lifecycle_handlers, "_load_config", lambda: {"games": {}})
        ctx.client.slot_prefix = "/2"
        ctx.client._dynamic_slot_selector = "latest:owned_game"
        ctx.client._dynamic_slot_resolved_at = 123.0
        ctx.client.auto_select_slot = auto_select_slot

        result = handle_launch(ctx, {"game_id": "echoes_of_tomorrow"})

        assert result["ok"] is True
        assert selected == []
        assert ctx.client.slot_prefix == "/7"
        assert ctx.client._dynamic_slot_selector is None
        assert ctx.client._dynamic_slot_resolved_at is None


class TestInputRetryIdentity:

    def test_handler_forwards_original_input_request_id(self, ctx):
        from vnflight.handlers import handle_input_text

        result = handle_input_text(ctx, {
            "text": "Elara",
            "request_id": "input-original",
            "wait": False,
        })

        assert result["ok"] is True
        assert ("input_text_options", {
            "deadline": None,
            "request_id": "input-original",
        }) in ctx.client.calls


# ---------------------------------------------------------------------------
# render_tool_result_text — error/warning must reach the agent (not be
# swallowed into "(no new events)" in default text mode).
# ---------------------------------------------------------------------------


def test_render_tool_result_text_surfaces_error():
    from vnflight.handlers import render_tool_result_text

    out = render_tool_result_text({"error": "No active choice request"})
    assert "No active choice request" in out
    assert out != "(no new events)"


def test_render_tool_result_text_surfaces_warning_with_content():
    from vnflight.handlers import render_tool_result_text

    out = render_tool_result_text({
        "warning": "Action reported failure after the scene advanced",
        "text": "The door creaks open.",
    })
    assert "Action reported failure after the scene advanced" in out
    assert "The door creaks open." in out


def test_render_tool_result_text_empty_still_quiet():
    from vnflight.handlers import render_tool_result_text

    assert render_tool_result_text({}) == "(no new events)"


def test_render_tool_result_text_treats_no_events_as_fallback_only():
    from vnflight.handlers import render_tool_result_text

    out = render_tool_result_text({
        "text": "(no new events)",
        "screen_text": "BUT IT CAN BE PREVENTED. TWO QUESTIONS.",
        "status": "(stats updated: evidence_count: 4)",
    })

    assert "BUT IT CAN BE PREVENTED" in out
    assert "evidence_count: 4" in out
    assert "(no new events)" not in out


def test_render_tool_result_text_keeps_no_events_as_empty_fallback():
    from vnflight.handlers import render_tool_result_text

    assert render_tool_result_text({"text": "(no new events)"}) == (
        "(no new events)"
    )


def test_render_tool_result_text_deduplicates_actions_embedded_in_pending():
    from vnflight.handlers import render_tool_result_text

    navigation = "--- NAVIGATION ---\n  Wait (disabled)  |  Settings  |  Archive"
    result = {
        "pending": (
            "--- CHOICE REQUIRED ---\n"
            "  1: Stay.\n\n"
            f"{navigation}\n"
            "Use act('number') or act('label') to respond."
        ),
        "buttons": navigation,
        "_footer": "  Day 0 | 30m before dusk",
    }

    rendered = render_tool_result_text(result)

    assert rendered.count("--- NAVIGATION ---") == 1
    assert rendered.endswith("Day 0 | 30m before dusk")


def test_cli_invocation_package_mode_targets_current_package():
    import os
    import sys as _sys

    from vnflight import handlers

    cmd, cwd = handlers._cli_invocation()

    assert cmd[:2] == [_sys.executable, "-c"]
    assert "from vnflight.cli import main" in cmd[2]
    package_dir = os.path.dirname(os.path.abspath(handlers.__file__))
    assert os.path.isfile(os.path.join(package_dir, "cli.py"))
    assert cwd == os.path.dirname(os.path.dirname(package_dir))


def test_cli_invocation_single_file_mode_reinvokes_artifact(monkeypatch, tmp_path):
    """Flat deployment: a downloaded vnflight.py must re-invoke ITSELF.

    The old path math walked two directories up from __file__ (correct
    only for src/vnflight/handlers.py) and then fell back to
    ``python -m vnflight`` — neither exists next to a standalone
    artifact, so MCP launch/stop/games/set_profile all broke.
    """
    import sys as _sys

    from vnflight import handlers, lifecycle_handlers

    artifact = tmp_path / "vnflight.py"
    artifact.write_text("# standalone build", encoding="utf-8")
    monkeypatch.setattr(lifecycle_handlers, "_single_file_artifact", lambda: artifact)

    cmd, cwd = handlers._cli_invocation()

    assert cmd == [_sys.executable, str(artifact)]
    assert cwd == str(artifact.parent)
