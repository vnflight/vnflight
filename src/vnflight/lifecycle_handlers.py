"""Lifecycle (launch, stop, games, profile) and operator/debug tool handlers."""

from __future__ import annotations

from typing import Any, List, Set
from typing import List, Set
from .action_outcome import refusal
from .render_text import (
    display_number, render_game_label,
)
from .shim_schema import transport_health
from .presented_table import publish
import inspect
import json
import re
import time
from typing import Any
from .lib import (
    OPERATOR_SETTING_REASONS, LAUNCH_AUTO_ADVANCE_REASON, playback_profile_settings,
    BRIDGE_READINESS_TIMEOUT_S, _load_config, _validated_setting_application_receipt,
)
from .format import tool_ref
from .act_resolution import _coerce_bool


from .read_handlers import (
    HandlerContext,
    _bridge_unavailable_reply,
    _reconcile_applied_timeline_jump,
    _run_transport_bounded_command,
    _transport_timeout_before_submission,
)
from .wait_handlers import _result_succeeded

import os
from .lib import _single_file_artifact

def handle_launch(ctx: HandlerContext, params: dict) -> dict:
    """Launch a visual novel game."""
    game_id = params.get("game_id")
    if not game_id:
        return refusal("invalid_arguments", "Missing 'game_id' parameter")
    raw_timeout = params.get("timeout")
    try:
        timeout = (
            max(0.0, float(raw_timeout))
            if raw_timeout is not None else None
        )
    except (TypeError, ValueError):
        timeout = None
    if timeout is not None and timeout <= 0:
        return refusal("invalid_arguments", "Launch timeout must be greater than zero.")
    deadline = params.get("_transport_deadline")
    # Keep the receipt-producing child and the parent-owned profile command
    # inside one transport budget. The child needs the startup reserve
    # (bridge readiness + setup) beyond its connect window; the parent needs
    # one bounded profile POST. Without a transport deadline (CLI, tests)
    # the budget is simply what the requested connect window needs.
    parent_profile_headroom = _LAUNCH_PARENT_HEADROOM_S
    startup_reserve = _launch_startup_reserve(ctx)
    remaining = (
        float(deadline) - time.monotonic()
        if isinstance(deadline, (int, float))
        else (
            (timeout if timeout is not None else _LAUNCHER_DEFAULT_CONNECT_S)
            + startup_reserve + 5.0 + parent_profile_headroom
        )
    )
    if remaining <= _LAUNCH_SETUP_RESERVE_S + parent_profile_headroom:
        return _transport_timeout_before_submission()
    # A child killed during bridge readiness never prints its receipt, and
    # a connect bound cannot protect that phase: refuse up front when the
    # startup reserve the launch actually needs cannot fit the budget.
    if remaining - parent_profile_headroom < startup_reserve + 1.0:
        return refusal(
            "launch_startup_reserve_exceeds_budget",
            f"Only {display_number(remaining)}s of response budget remain and this "
            f"launch needs about {display_number(startup_reserve)}s of startup before "
            "it can even connect. Retry with a fresh call, or ask the operator to "
            "launch the game from the CLI and delegate its session to you, "
            "then restart this MCP server with that session file.")
    stop_result = None
    if params.get("_stop_existing") and ctx.client.slot_prefix:
        if timeout is not None and timeout > remaining - parent_profile_headroom - startup_reserve:
            return refusal("launch_timeout_exceeds_transport_window",
                           "Requested launch timeout exceeds the remaining synchronous transport window.")
        # The private MCP replaces its selected game. Validate with the same
        # local preflight as CLI launch before surrendering that live process.
        from .session_runtime import check_install_handoff, prepare_session_launch, prepare_launch_options
        from .credentials import CredentialError
        try:
            runtime = getattr(ctx.client, "session_runtime", None)
            if runtime is None:
                raise CredentialError("Private replacement requires its provisioned session")
            prepared = prepare_session_launch(game_id, ctx.games_dir, timeout, isolated=bool(params.get("save_slot")))
            prepare_launch_options(prepared, ctx.client.bridge_url,
                save_slot=params.get("save_slot"), debug=params.get("debug"),
                isolation_root=runtime.data_dir)
            # Launch checks again after stop. An existing refusal must not
            # cost the user the game currently bound to this session.
            check_install_handoff(runtime, prepared.get("install_root"))
        except (CredentialError, OSError, ValueError, TypeError) as exc:
            return refusal("launch_preflight_failed", str(exc))
        if startup_reserve > _LAUNCH_SETUP_RESERVE_S:
            # The readiness probe already failed. Preserve the current game
            # and binding; replacing it cannot repair a dead private bridge.
            return _bridge_unavailable_reply()
        # Stop the bound game: only the call's internal deadlines pass on,
        # not the launch's own arguments.
        stop_result = handle_stop(ctx, {key: value for key, value in params.items()
                                        if str(key).startswith("_")})
        from .action_outcome import action_verdict
        stop_kind = action_verdict(stop_result).kind
        cleanup_unconfirmed = isinstance(stop_result, dict) and stop_result.get("cleanup_unconfirmed") is True
        if stop_kind != "applied" or not _result_succeeded(stop_result) or cleanup_unconfirmed:
            stop_summary = (
                "The prior game's exit is unconfirmed; it may still be running. Stop it again "
                "once it has exited before launching."
                if cleanup_unconfirmed else
                "The prior game's stop is not confirmed; it may already have stopped."
                if stop_kind in {"pending", "unconfirmed"} else
                "The prior game's stop failed or was refused."
            )
            return {
                **stop_result,
                "ok": False,
                "success": False,
                "prior_stop": dict(stop_result),
                "reason": stop_result.get("reason") or "launch_pre_stop_failed",
                "error": (
                    "Did not launch the new game. {} {}"
                ).format(
                    stop_summary,
                    stop_result.get("error")
                    or stop_result.get("output")
                    or "unknown stop failure"
                ),
            }
        _reconcile_applied_timeline_jump(ctx, detach_slot=True)
        # Stopping the old game can take its bridge down too, and it spent
        # budget: measure the startup reserve again and re-check it.
        startup_reserve = _launch_startup_reserve(ctx)
        if isinstance(deadline, (int, float)):
            remaining = float(deadline) - time.monotonic()
            if remaining <= _LAUNCH_SETUP_RESERVE_S + parent_profile_headroom:
                return {
                    "ok": False,
                    "success": False,
                    "prior_stop": dict(stop_result),
                    "reason": "transport_timeout_after_pre_stop",
                    "error": (
                        "The prior game was stopped, but the response budget "
                        "expired before the new game could be launched."
                    ),
                }
    # The child must finish slot registration before its subprocess timeout,
    # and the subprocess must return before the MCP transport deadline. This
    # keeps a timeout unambiguous: it cannot kill the CLI after the game was
    # launched but before the successful launch receipt was printed.
    if remaining - parent_profile_headroom < startup_reserve + 1.0:
        # Reached only after a pre-stop (the first check refused earlier
        # otherwise): the stop consumed budget or took the bridge down.
        return {
            "ok": False,
            "success": False,
            "prior_stop": dict(stop_result),
            "reason": "launch_startup_reserve_exceeds_budget_after_pre_stop",
            "error": (
                f"The prior game was stopped, but only {display_number(remaining)}s of "
                f"response budget remain and the new launch needs about "
                f"{display_number(startup_reserve)}s of startup before it can connect. "
                "Retry with a fresh call."
            ),
        }
    launch_timeout = min(
        (timeout if timeout is not None else _LAUNCHER_DEFAULT_CONNECT_S)
        + startup_reserve + 5.0,
        remaining - parent_profile_headroom,
    )
    # launch_game's connect timer starts after bridge/game startup (up to
    # BRIDGE_READINESS_TIMEOUT_S for the bridge alone when it must be
    # started) and is followed by a bounded setup phase. Reserve enough
    # child process time for all of it instead of making the connect and
    # subprocess deadlines coincide under a slow bridge bootstrap.
    max_connect_timeout = max(0.0, launch_timeout - startup_reserve)
    if timeout is not None and timeout > max_connect_timeout:
        error = (
            f"Requested launch timeout {display_number(timeout)}s exceeds the "
            f"{display_number(int(max_connect_timeout * 1000) / 1000)}s remaining synchronous transport window. "
            "Request a shorter timeout, or ask the operator to launch the game "
            "from the CLI and delegate its session to you, "
            "then restart this MCP server with that session file.")
        if stop_result is None:
            return refusal("launch_timeout_exceeds_transport_window", error)
        # The prior game's stop ran: this call did part of its work.
        return {"ok": False, "success": False, "prior_stop": dict(stop_result),
                "reason": "launch_timeout_exceeds_transport_window",
                "error": "The prior game was stopped. The new game was not launched. " + error}
    # An omitted timeout keeps the launcher's own default connect window
    # unless a transport deadline makes that window longer than the child
    # may live; then the child gets the bounded window explicitly (floored
    # at one second, so a short budget still starts the game and returns
    # its slot receipt instead of being killed mid-connect).
    game_timeout = timeout
    if (
        timeout is None
        and isinstance(deadline, (int, float))
        and max_connect_timeout < _LAUNCHER_DEFAULT_CONNECT_S
    ):
        game_timeout = max(1.0, max_connect_timeout)
    # Pass the client's bridge URL so the game connects to the right bridge.
    ba = _bridge_args(ctx)
    cli_args = [
        "--yes", "--quiet", "--json", *ba,
        "launch",
        # The parent owns all MCP profile work. The child must publish its
        # slot receipt before a potentially slow profile command.
        "--defer-default-profile",
    ]
    if game_timeout is not None:
        cli_args.extend(("--timeout", str(game_timeout)))
    if params.get("save_slot") is not None:
        cli_args.append("--save-slot=" + str(params["save_slot"]))
    debug_flag = params.get("debug")
    if debug_flag is True:
        cli_args.append("--debug")
    elif debug_flag is False:
        cli_args.append("--no-debug")
    cli_args.extend(("--", game_id))
    result = _run_cli(ctx, *cli_args, timeout=launch_timeout, bridge_authority=True)

    def with_prior_stop(failure: dict) -> dict:
        # A replacement's completed stop stays reported when the new launch fails.
        if stop_result is None:
            return failure
        prefix = "The prior game was stopped. "
        if not (failure.get("partial_launch") or failure.get("mutation_may_have_applied")):
            prefix += "The new game was not launched. "
        return {**failure, "prior_stop": dict(stop_result),
                "error": (prefix + str(failure.get("error") or "")).strip()}

    def attach_slot(slot) -> tuple[str, str] | None:
        """Point this client at the child's slot and adopt that launch's
        exact credential; the failure's reason and text when it cannot."""
        _reconcile_applied_timeline_jump(ctx, detach_slot=True)
        # Bind locally to the exact slot named by the child receipt. This
        # performs no bridge read and cannot race another game's registration.
        ctx.client.slot_prefix = f"/{slot}"
        try:
            ctx.client._dynamic_slot_selector = None
            ctx.client._dynamic_slot_resolved_at = None
        except Exception:
            pass
        if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
            return ("launch_attachment_timeout",
                    "the client attachment budget expired")
        # Token resolution is local persistent-state I/O; a failure is
        # reported rather than falling through to a possibly wrong token.
        try:
            # The child persists the exact reservation before publishing its receipt.
            runtime = ctx.client.session_runtime
            runtime.refresh()
            ctx.client.bind_credential(runtime.client(selector=str(slot)).credential)
        except Exception as exc:
            return "launch_token_adoption_failed", f"its token could not be adopted: {exc}"
        return None

    import json
    raw_receipt = result.get("output") or result.get("error")
    try:
        receipt = json.loads(raw_receipt) if raw_receipt else None
    except (TypeError, ValueError):
        receipt = None
    if isinstance(receipt, dict):
        if receipt.get("success"):
            result = {"ok": True, **receipt}
        else:
            partial_slot = receipt.get("slot_id")
            attach_error = None
            if receipt.get("partial_launch") and partial_slot is not None:
                attached = attach_slot(partial_slot)
                receipt = {**receipt, "recovery_attached": attached is None}
                if attached is not None:
                    attach_error = f"This session could not attach to slot {partial_slot}: {attached[1]}."
                    receipt["attachment_error"] = attach_error
            if isinstance(receipt.get("slow_start"), dict) and isinstance(receipt.get("error"), str):
                # The launch child words this for the CLI; say it in this
                # interface's syntax, keeping any later lines.
                from .session_runtime import slow_start_message
                rest = receipt["error"].split("\n")[1:]
                first = slow_start_message(receipt["slow_start"], attached=attach_error is None)
                receipt = {**receipt, "error": "\n".join([first] + rest)}
            if attach_error:
                receipt["error"] = (str(receipt.get("error") or "") + " " + attach_error).strip()
            return with_prior_stop(receipt)
    if not result.get("ok"):
        if result.get("reason") == "cli_timeout":
            return with_prior_stop({
                "ok": False,
                "success": False,
                "partial_launch": True,
                "slot_id": None,
                "game_id": game_id,
                "mutation_may_have_applied": True,
                "retry_safe": False,
                "reason": "launch_acceptance_unknown",
                "session_file": str(ctx.client.session_runtime.path),
                "error": (
                    "The launch process exceeded its response budget after "
                    "it may have started the game. Do not retry launch yet: "
                    "{} ends that launch and its reservation; then launch again."
                ).format(tool_ref("stop", game=game_id)),
            })
        return with_prior_stop(result)

    slot_id = result.get("slot_id")
    if slot_id is None:
        return {
            "error": "Launch succeeded without a slot receipt.",
            "reason": "launch_slot_receipt_missing",
        }

    def partial_launch(error: str, reason: str) -> dict:
        return with_prior_stop({
            "ok": False,
            "success": False,
            "partial_launch": True,
            "slot_id": slot_id,
            "error": error,
            "reason": reason,
        })

    # Adopt the exact launch credential before any profile command.
    attached = attach_slot(slot_id)
    if attached is not None:
        reason, text = attached
        return partial_launch(
            f"Game launched in slot {slot_id}, but {text}.", reason)

    if result.get("profile_error"):
        profile_name = result.get("profile_name") or "default"
        return partial_launch(
            f"Game launched in slot {slot_id}, but profile {profile_name!r} "
            f"failed: {result['profile_error']}",
            "launch_profile_failed",
        )

    profile = params.get("profile")
    if not profile:
        config = ctx.config if ctx.config is not None else (
            _load_config(ctx.games_dir) if ctx.games_dir is not None else _load_config()) or {}
        game_config = (config.get("games") or {}).get(game_id) or {}
        profile = game_config.get("default_profile")
    if profile and result.get("profile_applied") == profile:
        # The quiet JSON child applied the default before emitting its single
        # launch receipt. Do not send the same profile a second time.
        result["profile"] = profile
    elif profile:
        profile_params = {"profile": profile}
        if not params.get("profile"):
            # Like CLI launch: the game's default profile must not switch off
            # the auto-advance this launch turns on. An explicitly
            # requested profile still wins.
            profile_params["_profile_skip_keys"] = {
                "auto_advance": LAUNCH_AUTO_ADVANCE_REASON,
                "auto_advance_on_start": LAUNCH_AUTO_ADVANCE_REASON}
        if isinstance(deadline, (int, float)):
            if time.monotonic() >= deadline:
                return partial_launch(
                    f"Game launched in slot {slot_id}, but profile "
                    f"{profile!r} was not applied before timeout.",
                    "launch_profile_timeout",
                )
            profile_params["_transport_deadline"] = deadline
        pr = handle_set_profile(ctx, profile_params)
        if pr.get("ok"):
            result["profile"] = profile
        else:
            return partial_launch(
                f"Game launched in slot {slot_id}, but profile {profile!r} "
                f"failed: {pr.get('error', 'unknown error')}",
                "launch_profile_failed",
            )
    return result


def _bridge_args(ctx: HandlerContext) -> list[str]:
    """Return --bridge URL args so CLI subprocess uses the same bridge."""
    bridge_url = getattr(ctx.client, "bridge_url", None)
    if bridge_url:
        return ["--bridge", bridge_url]
    return []


def _unconfirmed_launch_identity(ctx: HandlerContext) -> str | None:
    """The session's selected launch whose reservation was never confirmed.

    It has no slot to bind, so a bare stop() names it by its launch identity.
    """
    runtime = getattr(ctx.client, "session_runtime", None)
    try:
        document = runtime.refresh() if runtime is not None else None
    except Exception:
        return None
    if not isinstance(document, dict):
        return None
    identity = document.get("active_reservation")
    record = (document.get("reservations") or {}).get(identity) if isinstance(identity, str) else None
    if isinstance(record, dict) and record.get("slot_id") is None and record.get("status") == "pending":
        return identity
    return None


def handle_stop(ctx: HandlerContext, params: dict) -> dict:
    """Stop a running game."""
    # A misspelled selector (game_id=, slot=) must not fall through to
    # stopping the bound game.
    unknown = sorted(key for key in params
                     if not str(key).startswith("_") and key not in ("game", "format"))
    if unknown:
        return refusal("invalid_arguments", "Did not stop anything: unknown argument {}; name the game "
                       "or slot with game.".format(", ".join(repr(key) for key in unknown)))
    game = params.get("game")
    if "game" in params and not (isinstance(game, str) and game.strip()):
        # Only an omitted selector means the bound game; an empty one is a
        # mistake, not a choice.
        return refusal("invalid_arguments", "Did not stop anything: game is empty; name a game or slot, "
                       "or omit game to stop the bound one.")
    if not game:
        game = getattr(ctx.client, "slot_prefix", "").strip("/") or _unconfirmed_launch_identity(ctx)
        if not game and params.get("_attach_error"):
            # The session's selection could not be bound (several games, an
            # unreadable session): its reason names what is there to stop.
            return refusal("stop_target_unresolved", "Did not stop anything: " + str(params["_attach_error"]))
        if not game:
            return refusal("no_game_bound", "No game bound; specify a game or slot to stop.")
    cmd_args = ["--yes", "--json", *_bridge_args(ctx), "stop"]
    if game:
        cmd_args.extend(("--", game))
    deadline = params.get("_transport_deadline")
    remaining = (
        float(deadline) - time.monotonic()
        if isinstance(deadline, (int, float)) else 90.0
    )
    if remaining <= 0:
        return _transport_timeout_before_submission()
    result = _run_cli(ctx, *cmd_args, timeout=min(90.0, remaining))
    if result.get('reason') == 'cli_timeout':
        # The receipt-producing child may have stopped the game before it was
        # interrupted. Keep the binding and cleanup identity for inspection.
        return dict(result, ok=False, success=False, outcome_unconfirmed=True,
            mutation_may_have_applied=True, retry_safe=False,
            warning='Stop confirmation timed out; the game may already have stopped. '
                    'Inspect the current session before launching another game.')
    output = result.get("output", "")
    receipts = []
    if isinstance(output, str):
        # A CLI diagnostic may precede the JSON receipt. Only a unique
        # successful stop result can authorize detaching this binding.
        for start in re.finditer(r'(?m)^\s*\{', output):
            try:
                body, _end = json.JSONDecoder().raw_decode(output[start.end() - 1:])
            except ValueError:
                continue
            if isinstance(body, dict) and (
                    isinstance(body.get('game_launch_id'), str)
                    or isinstance(body.get('error'), str)):
                receipts.append(body)
    receipt = receipts[0] if len(receipts) == 1 else {}
    if result.get("ok"):
        binding = getattr(getattr(ctx.client, 'credential', None), 'binding', None)
        stopped = receipt.get('game_launch_id') if isinstance(receipt, dict) else None
        if stopped and stopped == getattr(binding, 'game_launch_id', None):
            # An unconfirmed cleanup keeps the binding: its receipt says to
            # stop again, and a plain second stop() must still find the slot.
            _reconcile_applied_timeline_jump(
                ctx, detach_slot=receipt.get('cleanup_unconfirmed') is not True)
        if receipt:
            result = dict(receipt, ok=True)
    elif isinstance(receipt.get('error'), str):
        # A nonzero CLI exit remains a failure, even if a malformed body claims
        # success. Never detach a binding on this path.
        result = dict(receipt, ok=False, success=False)
    return result


def handle_games(ctx: HandlerContext, params: dict) -> dict:
    """List available games."""
    result = _run_cli(ctx, "--json", "games", timeout=10)
    if result.get("ok"):
        import json
        try:
            parsed = json.loads(result["output"])
            return parsed if isinstance(parsed, dict) and isinstance(parsed.get('games'), list) else {"games": parsed}
        except Exception:
            return {"games": result["output"]}
    # Listing games ran nothing in a game: its failure is a refusal (R1-7).
    return refusal(result.get("reason") or "games_unavailable", str(result.get("error") or "Command failed"),
                   **{key: result[key] for key in ("output", "stderr") if result.get(key)})


def handle_set_act_wait(ctx: HandlerContext, params: dict) -> dict:
    """Toggle whether act() automatically follows up with wait()."""
    if "enabled" in params:
        ctx.act_wait = _coerce_bool(params["enabled"])
    return {"act_wait": ctx.act_wait}


def handle_set_profile(ctx: HandlerContext, params: dict) -> dict:
    """Apply a timing profile to the current game."""
    profile = params.get("profile")
    if not profile:
        return refusal("invalid_arguments", "Missing 'profile' parameter")
    config = ctx.config if ctx.config is not None else (
        _load_config(ctx.games_dir) if ctx.games_dir is not None else _load_config()) or {}
    profiles = config.get("profiles") or {}
    if profile == "default":
        # A caller-supplied nonce identifies the mutating profile attempt.
        # Do not let the prerequisite query claim it: bridge idempotency binds
        # each nonce to one exact command signature, so reusing it here would
        # make the subsequent set look like a conflicting command.
        defaults_params = {
            key: value for key, value in params.items()
            if key != "command_nonce"
        }
        defaults_result = _run_transport_bounded_command(
            ctx, "get_defaults", defaults_params)
        if defaults_result.get("reason") == (
            "transport_timeout_before_submission"
        ):
            return defaults_result
        if not defaults_result.get("success") and not defaults_result.get("ok"):
            error = (
                defaults_result.get("error")
                or defaults_result.get("message")
                or "get_defaults_unsupported"
            )
            # The read-only query failed: no profile setting was sent.
            return refusal("profile_defaults_unavailable", f"Cannot query defaults: {error}",
                           profile=profile)
        defaults = defaults_result.get("defaults") or {}
        if not isinstance(defaults, dict):
            return refusal("profile_defaults_unavailable", "Invalid defaults receipt", profile=profile)
        defaults = dict(defaults)
        profile_keys = set()
        for values in profiles.values():
            if isinstance(values, dict):
                profile_keys.update(values.keys())
        if profile_keys:
            defaults = {k: v for k, v in defaults.items() if k in profile_keys}
        if not defaults:
            return {
                "ok": True,
                "profile": profile,
                "applied": [],
                "message": "No profile-relevant defaults to restore.",
            }
        changes = defaults
    elif profile not in profiles:
        available = ", ".join(sorted(profiles)) or "(none)"
        return refusal("invalid_arguments", f"Unknown profile: {profile!r}. Available: {available}")
    else:
        changes = dict(profiles.get(profile) or {})
        if not changes:
            return {
                "ok": True,
                "profile": profile,
                "applied": [],
                "message": f"Profile {profile!r} has nothing to apply.",
            }

    skip_keys = dict(params.get("_profile_skip_keys") or {})
    # The launch's auto-advance is kept only against a profile that would
    # turn it off; one that also turns it on agrees, so it is applied and
    # no "kept" note is shown (CLI and MCP launches alike).
    skip_keys = {key: reason for key, reason in skip_keys.items()
                 if not (reason == LAUNCH_AUTO_ADVANCE_REASON and changes.get(key) is True)}
    skip_keys.update(OPERATOR_SETTING_REASONS)
    if profile == "default":
        # Images (and their capture size, budget and timing) are the
        # operator's choice from a game's profile, not timing: restoring the
        # engine defaults must not switch them off or resize them.
        skip_keys.update({key: "the operator's visual settings" for key in changes
                          if key == "see_visuals" or key.startswith(("visual_", "screenshot_"))})
    # A default-profile row's value is the engine default it did not apply,
    # not the setting that was kept; leave it out there.
    skipped = [{"key": k, "reason": skip_keys[k], **({} if profile == "default" else {"value": v})}
               for k, v in changes.items() if k in skip_keys]
    changes = playback_profile_settings({k: v for k, v in changes.items() if k not in skip_keys})
    # What was kept, and why, is the result's `skipped` rows (the text
    # renders them as one "Kept:" line); the message does not repeat them.
    if not changes:
        message = ("No defaults to restore" if profile == "default"
                   else f"Profile {profile!r} has nothing to apply")
        return {"ok": True, "profile": profile, "applied": [], "skipped": skipped,
                "message": message + "."}

    # Use the live client instead of shelling out to the CLI. Provisioned
    # MCP servers already hold the per-slot token used by act()/wait(); a CLI
    # subprocess may not, which made manual set_profile fail on locked slots.
    result = _run_transport_bounded_command(
        ctx, "set", params, changes=changes)
    if result.get("reason") == "transport_timeout_before_submission":
        return result
    success = bool(result.get("success") or result.get("ok"))
    if not success:
        errors = result.get("errors")
        if isinstance(errors, list) and errors:
            error = "; ".join(str(e) for e in errors)
        else:
            error = result.get("error") or result.get("message") or "Set failed"
        from .action_outcome import action_outcome
        if result.get("reason") == "settings_partly_applied":
            # The game answered: its error names what applied and what
            # failed, and the applied rows stay. Nothing is unconfirmed.
            return {**result, "profile": profile}
        if action_outcome(result) == "unconfirmed":
            # Sent but not confirmed is not a failure: say so, and name the
            # nonce the error refers to.
            nonce = result.get("command_nonce")
            return {
                **result,
                "error": "Profile {!r} was sent, but the game did not confirm it{}: {}".format(
                    profile, " (command_nonce {})".format(nonce) if nonce else "", error),
                "profile": profile,
            }
        return {
            **result,
            "error": f"Set failed: {error}",
            "profile": profile,
        }

    # The bulk set already runs each setting's native side effects. A
    # receipt recovery must only observe it, never submit another activation.
    applied, receipt_error = _validated_setting_application_receipt(
        result.get("applied"), changes)
    if receipt_error:
        return {
            **result,
            "ok": False,
            "success": False,
            "profile": profile,
            "applied": result.get("applied"),
            "reason": "invalid_application_receipt",
            "mutation_may_have_applied": True,
            "error": (
                "Set was confirmed successful but returned an invalid "
                "application receipt: {}. Inspect current settings before "
                "retrying.".format(receipt_error)
            ),
        }
    changed = [
        entry for entry in applied
        if entry.get("old_value") != entry.get("value")
    ]
    change_label = "setting" if len(changed) == 1 else "settings"
    if profile == "default":
        message = (
            f"Restored {len(changed)} {change_label} to defaults"
            if changed else "All settings already at defaults"
        )
    else:
        message = (
            f"Applied profile {profile!r} ({len(changed)} {change_label} changed)"
            if changed
            else f"Profile {profile!r} already applied"
        )
    out = {**result, "ok": True, "profile": profile, "applied": applied,
           "skipped": skipped, "message": message}
    return out


# ---------------------------------------------------------------------------
# Debug handlers (inspect, command)
# ---------------------------------------------------------------------------

def handle_inspect(ctx: HandlerContext, params: dict) -> dict:
    """Return raw game state for debugging."""
    deadline = params.get("_transport_deadline")
    if isinstance(deadline, (int, float)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _transport_timeout_before_submission()
        st = ctx.client.state(timeout=min(5.0, remaining))
    else:
        st = ctx.client.state()
    read_error = getattr(ctx.client, "state_error", None)
    if not st and isinstance(read_error, dict):
        return dict(read_error)
    out: dict[str, Any] = {}
    out["status"] = st.get("status", "unknown")
    out["config"] = st.get("config", {})
    pending = st.get("pending_request")
    if pending:
        out["pending_request"] = pending
    inv = st.get("inventory")
    if inv:
        out["inventory"] = inv
    screen = st.get("screen") or {}
    game_state = st.get("game_state") or {}
    # /state carries stats only inside game_state.
    stats = game_state.get("stats")
    if stats:
        out["stats"] = stats
    screens = st.get("screens") or screen.get("screens")
    if screens:
        out["screens"] = screens
    interactions = st.get("interactions") or game_state.get("interactions") or screen.get("interactions")
    if interactions:
        out["interactions"] = interactions
    # The shim's bounded failure records live only in its inspect receipt.
    # Best effort: a read-only query, skipped when time or transport is short.
    from .format import INSPECT_FAILURE_KEYS
    command = getattr(ctx.client, "command", None)
    budget = (deadline - time.monotonic()) if isinstance(deadline, (int, float)) else 5.0
    if callable(command) and budget > 0.5:
        try:
            receipt = command("inspect", _deadline=time.monotonic() + min(5.0, budget - 0.25))
        except Exception:
            receipt = None
        if isinstance(receipt, dict) and receipt.get("success"):
            for key in INSPECT_FAILURE_KEYS:
                if receipt.get(key):
                    out[key] = receipt[key]
    # Client diagnostics.
    out["slot_prefix"] = getattr(ctx.client, "slot_prefix", None)
    out["bridge_url"] = getattr(ctx.client, "bridge_url", None)
    out["last_request_id"] = getattr(ctx.client, "last_request_id", None)
    return out


def handle_recover_transport(ctx: HandlerContext, params: dict) -> dict:
    """Inspect or resume receipt delivery without submitting a game action."""
    code, state = ctx.client._get("/transport", timeout=2.0)
    if code != 200 or not isinstance(state, dict):
        if code == 0:
            return _bridge_unavailable_reply(
                detail=state.get("error") if isinstance(state, dict) else None)
        return refusal("transport_status_unavailable",
                       "Transport status could not be read; nothing was changed. Retry the read.")
    if not _coerce_bool(params.get("retry")):
        return {"transport": state}
    health = transport_health(state)
    if health["recovery"] != "manual":
        # Nothing was retried: say so, never report an applied retry.
        # A visible state's own line comes from the transport report.
        restart = health["recovery"] == "restart"
        # The restart wording (bridge restart, or fix and relaunch) is the
        # health message's own; the note only says nothing was retried.
        note = {"none": "Delivery is healthy; nothing needed a retry.",
                "automatic": "Nothing was retried here; delivery retries on its own.",
                }.get(health["recovery"], "Nothing was retried.")
        return refusal("transport_requires_restart" if restart else "transport_retry_not_needed",
                       note, transport=state, message=health["message"], recovery=health["recovery"])
    code, result = ctx.client._post("/transport/retry", {
        "suspension_id": state.get("suspension_id"),
    }, timeout=2.0)
    if code == 0:
        return _bridge_unavailable_reply(
            detail=result.get("error") if isinstance(result, dict) else None)
    if code == 409 and isinstance(result, dict):
        # The bridge refused before setting the retry flag.
        reason = str(result.get("error") or "transport_recovery_refused")
        report = result.get("transport")
        if reason == "transport_suspension_changed":
            return refusal(reason, "Transport status changed before the retry; nothing was retried. "
                                   "Call {} to read it again.".format(tool_ref("recover_transport")))
        report = report if isinstance(report, dict) else state
        return refusal(reason, transport_health(report)["message"], transport=report)
    if not isinstance(result, dict):
        result = {"error": "transport_recovery_unconfirmed"}
    return {**result, "transport": state}


def _run_readonly_command(ctx: HandlerContext, command: str, params: dict, **args) -> dict:
    """A lost query reply is a failed read, never an uncertain mutation."""
    from .action_outcome import action_verdict
    result = _run_transport_bounded_command(ctx, command, params, **args)
    if not isinstance(result, dict):
        return result
    if action_verdict(result).kind in {"pending", "unconfirmed"}:
        return dict(ok=False, success=False, command=command, read_only=True,
                    transaction_state="read_unavailable", _tool_error=True,
                    reason="query_unavailable", query_reason=result.get("reason"),
                    mutation_may_have_applied=False, retry_safe=True,
                    error="The query result was not received. Retry the same read-only query.",
                    retry_guidance="Retry this query; no command_nonce is needed.")
    return dict(result, read_only=True)


def handle_progress(ctx: HandlerContext, params: dict) -> dict:
    """Query game progress — story beats, key choices, current phase."""
    return _run_readonly_command(ctx, "progress", params)


def _save_time_text(value) -> str:
    """When the slot was saved, in local time like the game's own slots."""
    if type(value) not in (int, float):
        return ""
    try:
        return time.strftime(", saved %Y-%m-%d %H:%M:%S", time.localtime(value))
    except (OverflowError, OSError, ValueError):
        return ""


def _other_copies_note(owner) -> str:
    """A slot whose shown save is yours, but an older copy in another save folder is not."""
    whose = {"player": "the player's", "slot": "another vnflight slot's"}.get(owner)
    if whose is None:
        return ""
    return " (an older copy in another save folder is {}; {} replaces it too)".format(
        whose, tool_ref("save", slot=..., overwrite=True, other=True, phrase=False))


def handle_saves(ctx: HandlerContext, params: dict) -> dict:
    """List bounded metadata from the game's current save namespace."""
    offset, limit = params.get("offset", 0), params.get("limit", 50)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        return refusal("invalid_arguments", "Use integer offset >= 0 and limit between 1 and 100.",
                       read_only=True)
    result = _run_readonly_command(ctx, "saves", params, offset=offset, limit=limit)
    if not isinstance(result, dict):
        return dict(success=False, read_only=True, reason="invalid_save_list",
                    error="The save-list reply could not be read.", _tool_error=True)
    if result.get("success") is True:
        rows = result.get("saves", [])
        if (not isinstance(rows, list) or len(rows) > limit
                or any(not isinstance(row, dict) or not isinstance(row.get("slot"), str)
                       or not isinstance(row.get("name", ""), str) for row in rows)):
            return dict(success=False, read_only=True, reason="invalid_save_list",
                        error="The save-list reply could not be read.", _tool_error=True)
        quick_load = result.get("quick_load_slot")
        # A shared save store lists this slot's saves, then other vnflight
        # slots', then the player's; an isolated one has no such split.
        shared = type(result.get("own_total")) is int
        load_other = tool_ref("load", slot=..., other=True, phrase=False)
        headings = {"own": "Your saves (pass slot to load):",
                    "slot": "Other vnflight slots' saves (load one with {}):".format(load_other),
                    "player": "The player's saves (load one with {}):".format(load_other)}
        quick_other = shared and result.get("quick_load_owner") not in (None, "own")
        # A load without slot loads the newest quick save; another's needs other.
        bare_load = tool_ref("load", other=True) if quick_other else tool_ref("load")
        marker = " (newest quick save: {} without slot loads it)".format(bare_load)
        lines = [] if shared else ["Save slots (pass slot to load):"]
        if shared and offset == 0:
            lines.append(headings["own"])
            if result["own_total"] == 0:
                lines.append("(none yet)")
        group = "own" if shared and offset == 0 else None
        for row in rows:
            if shared and row.get("owner") in headings and row["owner"] != group:
                group = row["owner"]
                lines.append(headings[group])
            lines.append("{} — {}{}{}{}".format(json.dumps(row["slot"], ensure_ascii=False),
                                                render_game_label(row.get("name") or "(unnamed)"),
                                                _save_time_text(row.get("time")),
                                                marker if row.get("quick_load") is True else "",
                                                _other_copies_note(row.get("other_copies"))))
        if not rows:
            lines.append("(no saves on this page)")
        if isinstance(quick_load, str) and quick_load and not any(
                row.get("quick_load") is True for row in rows):
            # The slot a bare load picks, also when another page lists it.
            lines.append("Without a slot, {} loads the newest quick save, {}.".format(
                bare_load, json.dumps(quick_load, ensure_ascii=False)))
        if result.get("next_offset") is not None:
            lines.append("More saves: next page at offset {}.".format(result["next_offset"]))
        result = dict(result, text="\n".join(lines))
    return result


def handle_save_scan(ctx: HandlerContext, params: dict) -> dict:
    """Read-only scan for saves that may contain vnflight shim references."""
    path = params.get("path")
    if not path:
        return refusal("invalid_arguments", "Missing 'path' parameter")
    try:
        from .save_scan import bounded_save_scan
        from pathlib import Path
    except Exception as exc:
        return refusal("save_scan_unavailable", f"save scan unavailable: {exc}")
    if not isinstance(path, str) or path.replace("\\", "/").startswith(("//", "/??/")):
        return refusal("invalid_arguments", "Provide a local save folder without a network or device prefix.")
    root = Path(path).expanduser()
    recursive = bool(params.get("recursive", False))
    return bounded_save_scan(root, recursive)


# Child-process time reserved for the game/slot setup phase after the
# bridge answers, and for bridge readiness plus that phase when the bridge
# still has to be started (see handle_launch and _launch_startup_reserve).
_LAUNCH_SETUP_RESERVE_S = 15.0


_LAUNCH_STARTUP_RESERVE_S = BRIDGE_READINESS_TIMEOUT_S + _LAUNCH_SETUP_RESERVE_S


def _launch_startup_reserve(ctx: HandlerContext) -> float:
    """Child startup time to reserve ahead of the connect window.

    A bridge that already answers skips readiness entirely, so only the
    setup phase is reserved; otherwise the full readiness wait is. The
    probe is bounded and any failure counts as "not up".
    """
    is_up = getattr(ctx.client, "is_up", None)
    if not callable(is_up):
        return _LAUNCH_STARTUP_RESERVE_S
    try:
        up = bool(is_up(timeout=1.0))
    except Exception:
        up = False
    return _LAUNCH_SETUP_RESERVE_S if up else _LAUNCH_STARTUP_RESERVE_S


# One bounded profile POST the parent sends after the child's receipt.
_LAUNCH_PARENT_HEADROOM_S = 10.0


# Room for JSON-RPC dispatch and the 1 s readiness probe before handle_launch
# checks remaining budget, so passing the advertised integer maximum succeeds.
_LAUNCH_ADVERTISED_HEADROOM_S = 2.0


def launch_timeout_limit(budget: float) -> float:
    """The longest explicit launch timeout a call budget reliably fits, before any pre-stop.

    handle_launch's arithmetic when the bridge must still be started: the
    child needs the timeout plus the startup reserve, the parent its profile
    headroom, and the server spends a brief dispatch and readiness-probe
    slice before measuring remaining budget.
    """
    return (
        budget
        - _LAUNCH_PARENT_HEADROOM_S
        - _LAUNCH_STARTUP_RESERVE_S
        - _LAUNCH_ADVERTISED_HEADROOM_S
    )


# The CLI launcher's own connect window when no --timeout is passed.
_LAUNCHER_DEFAULT_CONNECT_S = 90.0


def _cli_invocation() -> "tuple[list[str], str | None]":
    """Base command + cwd for re-invoking the vnflight CLI as a subprocess.

    A single-file deployment invokes itself. Package mode invokes its own
    CLI module, never a neighboring build that may contain older code.
    """
    import os
    import sys
    artifact = _single_file_artifact()
    if artifact is not None:
        return [sys.executable, str(artifact)], str(artifact.parent)
    package_dir = os.path.dirname(os.path.abspath(__file__))   # src/vnflight
    source_root = os.path.dirname(package_dir)
    cwd = os.path.dirname(source_root) if os.path.basename(source_root) == "src" else None
    # Python 3.10 has no -P. Pin ahead of cwd as well as PYTHONPATH so a
    # legacy root-level vnflight.py cannot shadow this package.
    bootstrap = ("import sys; sys.path.insert(0, {!r}); "
                 "from vnflight.cli import main; raise SystemExit(main())").format(source_root)
    return [sys.executable, "-c", bootstrap], cwd


def _credential_child_environment(ctx):
    from .credentials import build_child_env, CredentialError
    import os
    runtime = getattr(ctx.client, "session_runtime", None)
    if runtime is None:
        raise CredentialError("MCP CLI calls require their provisioned session")
    environment = build_child_env(os.environ, kind="agent", data_dir=runtime.data_dir, session_file=runtime.path)
    environment["PYTHONIOENCODING"] = "utf-8"
    if _single_file_artifact() is None:
        source_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        inherited = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = source_root + (os.pathsep + inherited if inherited else "")
    return environment


def _run_cli(ctx: HandlerContext, *args: str, timeout: float = 90,
             bridge_authority: bool = False) -> dict:
    """Run a vnflight CLI command via hook or default subprocess.

    The child receives the agent's explicit session path and data root, never
    operator credentials or a secret in argv. Launch uses the session's launcher
    capability; stop uses the selected reservation and its owned process record.
    """
    if ctx.games_dir is not None:
        args = ("--games-dir", ctx.games_dir) + args
    if ctx.hooks.run_cli:
        return ctx.hooks.run_cli(*args, timeout=timeout)
    # Default: run vnflight as a subprocess.
    import os
    import subprocess
    base_cmd, cwd = _cli_invocation()
    from .format import _TEXT_INTERFACE
    # The child's errors reach this server's reader: word them for it.
    cmd = base_cmd + ["--text-interface", _TEXT_INTERFACE[0]] + list(args)
    try:
        result = subprocess.run(
            # The child prints UTF-8 (PYTHONIOENCODING below); decoding
            # with the console codec turned "✓" into mojibake on Windows.
            cmd, capture_output=True, timeout=timeout,
            encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=_credential_child_environment(ctx),
        )
        output = result.stdout.strip()
        if result.returncode == 0:
            return {"ok": True, "output": output}
        error = result.stderr.strip() if result.stderr else ""
        return {
            "error": error or output or "Command failed",
            "output": output,
            "stderr": error,
        }
    except subprocess.TimeoutExpired:
        return {
            "error": f"Command timed out after {timeout}s",
            "reason": "cli_timeout",
        }
    except Exception as e:
        return {"error": str(e)}
